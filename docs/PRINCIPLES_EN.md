# hf-downloader Principles & Architecture (English)

> Version `0.1.0`　|　Default language: 中文　|　[中文原理说明](PRINCIPLES.md)　|　[Operation Guide (EN)](OPERATION_GUIDE_EN.md)　|　[Technical Spec](../02-technical-spec.md)

This document explains how the code actually works: the two download modes, module responsibilities, task state machine, HTTP Range chunk scheduling, source/proxy health, SQLite persistence, verification and atomic publish, credential boundaries, and observability. All names below map to real files in `src/hf_downloader/`.

---

## 1. Design trade-offs

| Decision | Implementation | Rationale |
|---|---|---|
| Single-process local tool | No daemon, no remote API | First version targets a single local user |
| Two modes | Wizard wraps `hf`; Strict CLI implements HTTP chunking | Beginners need zero-config; advanced users need precise resume and state |
| State DB location | `state.sqlite3` in the user state directory, not on the target disk | Avoid SQLite WAL/locking assumptions on SMB/exFAT |
| Connection budget | Global 8 connections (1–16), not per file | Large and small files share one queue |
| Chunk size | Fixed 16 MiB; no `--chunk-size` | Balances request overhead, retry waste, and state rows |
| Credential boundary | Token only to official or explicitly trusted sources | Prevents leakage via mirrors and cross-origin redirects |

![Dual-mode system architecture](images/01-system-overview.png)

---

## 2. Module responsibilities

Dependency direction: `cli.py → DownloadCoordinator → capability modules`; workers and file managers never call back into CLI.

| Module | Responsibility | Key entry points |
|---|---|---|
| `cli.py` | Argument parsing, command orchestration, exit codes, progress, redaction | `build_parser`, `main`, `_run_task_command`, `_ProgressReporter`, `_SecretFilter`, `_redact` |
| `config.py` | Platform paths, `RuntimeConfig`, connection parsing, `sources.json` validation | `default_paths`, `parse_max_connections`, `load_sources` |
| `models.py` | Data models | `RepoRef`, `Manifest`, `ManifestFile`, `SourceProfile`, `TaskSnapshot`, `FileSnapshot` |
| `errors.py` | Stable error codes, categories, exit-code mapping | `ExitCode`, `ErrorCategory`, `DownloaderError` |
| `metadata.py` | Repo metadata, pinned commit, manifest, 401/403 classification | `MetadataService.resolve`, `_mapped_error`, `_configured_hub_client` |
| `selection.py` | include/exclude glob and selection hash | `FileSelector`, `match_glob`, `selection_hash` |
| `preflight.py` | Filesystem capability, space margin, write probe | `run_preflight`, `calculate_space_requirement`, `detect_filesystem` |
| `paths.py` | Path-traversal defense, collision checks | `validate_repo_path`, `safe_destination_path`, `check_destination_tree` |
| `sources.py` | Source profiles, URL rules, health/cooldown/slow/switch | `build_default_sources`, `token_for`, `build_resolve_url`, `SourceManager` |
| `proxy.py` | Explicit/env/system proxy, `NO_PROXY`, URL redaction | `ProxyResolver.resolve`, `redact_proxy_url` |
| `scheduler.py` | Chunk claiming, global connection budget, re-queueing, source choice | `ChunkScheduler.run`, `_order_pending`, `_preferred_candidate` |
| `http_download.py` | HTTP 206 Range, redirects, response validation, backoff | `HttpFetcher.fetch`, `_validate_content_range`, `RetryPolicy` |
| `coordinator.py` | Task lifecycle, chunk fetch loop, verification, publish | `DownloadCoordinator.run`, `_prepare_local_files`, `_verify_downloaded_files` |
| `files.py` | `.part` random-offset writes, fsync, no-replace publish | `_PartWriter`, `FileStore.finalize`, `rename_no_replace` |
| `verification.py` | Size, SHA256, Git blob SHA1 | `verify_file`, `verify_existing_file`, `verify_recovered_file` |
| `state.py` | SQLite schema, transactions, task lock | `StateStore`, `TaskLock`, `make_identity_hash` |
| `progress.py` | Speed sampling, ETA, verification progress | `ProgressTracker`, `format_bytes`, `format_eta` |
| `output.py` | JSON / plain / human rendering | `EventWriter`, `render_task_list`, `render_paths` |
| `logging_setup.py` | Log rotation, permissions, sensitive-data redaction | `setup_logging`, `redact_sensitive_text`, `SensitiveDataFilter` |
| `power.py` | Sleep guard adapters | `SleepGuard` (macOS `caffeinate`, Linux `systemd-inhibit`, Windows `SetThreadExecutionState`) |
| `simple_downloader.py` | Wizard: input parsing, manifest, space, `hf` wrapper, check | `parse_model_input`, `fetch_repo_plan`, `check_disk_space`, `run_wizard` |

---

## 3. Simple Wizard: wrapping the official hf CLI

The wizard does not reimplement the transfer protocol. It uses official `hf` as the execution kernel and adds friendly input, space estimation, mirror fallback, token isolation, Chinese progress, and final checks:

1. **Input normalization** (`parse_model_input`): URLs yield `repo_id`, `revision`, `preferred_endpoint`; `hf download` commands are parsed via `shlex.split` with an option allowlist; bare `org/model` builds a `ModelRequest`. URL `userinfo`, `--token`, `HF_TOKEN=`, `--cache-dir`, `--format`, `--json` are rejected.
2. **Source selection** (`candidate_endpoints` / `fetch_repo_plan`): endpoint from the pasted link first, otherwise `https://huggingface.co`, falling back to `https://hf-mirror.com` on timeout/unavailability. Manifest pagination stops if the next page leaves the current origin (token protection).
3. **Space estimate** (`check_disk_space`): sum of known file sizes + 10% cache/filesystem margin − existing final files; also detects unmounted `/Volumes/<name>` external volumes.
4. **Subprocess construction** (`build_download_argv` / `build_download_env`): `hf download <repo> --repo-type ... --revision ... --local-dir ... --max-workers 8`. For non-official endpoints, sets `HF_HUB_DISABLE_IMPLICIT_TOKEN=1` and removes `HF_TOKEN` / `HUGGING_FACE_HUB_TOKEN`; Xet cache is placed under `<destination>/.cache/huggingface/xet`.
5. **Monitoring and check** (`run_download_with_monitor` / `measure_progress` / `verify_download`): every 5 seconds scans final files, `.incomplete` parts and Xet cache; `Ctrl+C` maps to `130` and preserves cache; after exit verifies file count and sizes (no SHA256).

---

## 4. Strict CLI: main flow and sequence

![Strict mode download sequence](images/06-download-sequence.png)

`DownloadCoordinator.run()` drives one task execution:

1. `cli.py` parses arguments, loads env/`sources.json`, resolves token and proxy, initializes redacted logging and `EventWriter`, acquires `TaskLock`.
2. `MetadataService.resolve()` pins `commit_sha` and builds a `Manifest`; `StateStore.create_or_reuse_task()` derives `identity_hash` from `scope_key + commit_sha`.
3. `Preflight` / `run_preflight()` checks filesystem capabilities (e.g. FAT32 4 GiB limit), path safety (`validate_repo_path`), free space (margin `min(1 GiB, max(64 MiB, 1% of selected bytes))`), and a write probe.
4. `SleepGuard.acquire()` holds a system sleep-prevention assertion; failure warns but continues.
5. Loop: `ChunkScheduler.run()` + `HttpFetcher.fetch()` + `FileStore.write_chunk()` + `StateStore.commit_chunk()` until all files complete or the task stops; `_ProgressReporter` polls on a background thread.
6. Once all chunks are committed, `verifying` phase runs `_verify_downloaded_files()` (size + digest), then `FileStore.finalize()` publishes atomically, updates state, and releases lock and sleep guard.

All exit paths (success, failure, pause, exception) must release `TaskLock` and the sleep guard via `finally`.

![Task state machine and exit codes](images/08-state-machine.png)

---

## 5. Metadata, pinned commit, and file selection

- `huggingface_hub` retrieves repo info and per-file metadata; each `ManifestFile` stores relative path, `expected_size`, `lfs.sha256`, `blob_id`, `lfs.size`, etc.
- **Pinned commit**: the first task resolves a branch/tag to a concrete `commit_sha` stored in SQLite; `resume` reuses that commit so bytes from different versions never mix. Explicitly passing a different revision triggers consistency checks rather than silent mixing.
- **Selection**: `FileSelector` applies globs to repo-relative `/` paths: `*` stays in one directory, `**` crosses directories; repeated `--include` is a union; `--exclude` takes precedence; `selection_hash` records the rule. Zero selection exits with `NO_FILES_SELECTED` / code `2` before creating a task or directory.
- **Conflict detection**: differing sizes or file sets for the same commit isolate the conflicting source; if all sources conflict, consistency error (exit `6`).

---

## 6. 16 MiB chunking, HTTP 206 Range, and global scheduling

![16 MiB chunks and HTTP Range resume](images/07-chunk-range.png)

### 6.1 Chunks and URLs

- Each file is split into `DEFAULT_CHUNK_SIZE = 16 MiB` chunks, last chunk truncated to actual length; `--chunk-size` is not exposed.
- `build_resolve_url()` builds `{resolve_base}/{datasets/}?{repo_id}/resolve/{commit_sha}/{escaped_relative_path}` with per-segment URL quoting.
- `HttpFetcher.fetch()` sends `Range: bytes=start-end`; `_validate_content_range()` verifies `Content-Range` start, end, and total against the request and `expected_size`. `416` or malformed `Content-Range` → `CONTENT_RANGE_INVALID` (exit `6`).

### 6.2 200 and unknown-size fallback

- At `offset = 0`, a `200` full response is accepted and the source/file is marked `range_unsupported`.
- **A `200` at a non-zero offset is rejected** — writing a full body from byte 0 at that offset would corrupt the file.
- If no source supports Range, the file uses a single sequential stream; after interruption/restart it must restart from byte 0, with an explicit "current source does not support resume" notice. Unknown-size files use the same single-stream mode without fabricating chunk counts or percentages.

### 6.3 Scheduling and backpressure

`ChunkScheduler` claims new chunks only while active connections < `max_connections`, prioritizing:

1. requeued in-flight chunks to reduce duplicate transfer;
2. files closest to completion to produce usable files early;
3. round-robin across files to avoid monopolization;
4. one chunk per worker at a time, with only a small read buffer in memory;
5. bounded output queue: duplicate progress frames may be dropped, but error and completion events are never dropped; slow terminals cannot deadlock network reads.

---

## 7. Source health, cooldown, slow detection, and failover

Health is keyed by `HealthKey(source_id, proxy_route)` so proxy failures are not attributed to a source (`sources.py`):

- Connect timeout 10 s; 30 s without any bytes = idle timeout.
- 30 s of effective throughput < 2 MiB/s with no completed chunk = one slow evaluation.
- Two consecutive connection failures/5xx or two slow evaluations → 60 s cooldown; after cooldown a small probe is allowed and capacity recovers gradually.
- New chunks are redirected to an alternative only if it recently succeeded and its smoothed throughput ≥ **1.5×** the current source; in-flight healthy requests are not interrupted.
- `429` honors `Retry-After`, otherwise `RetryPolicy` applies 1 s → 60 s exponential backoff with jitter.
- Explicit `--source` never auto-switches or auto-excludes; automatic exclusion uses `last_source_id` only for chunks/files of the failed generation.
- Ten consecutive rounds with no successful connection and no newly committed bytes → `failed_recoverable` (exit `5`); any committed progress resets the counter.

---

## 8. SQLite persistence, task lock, and recovery

`StateStore` persists `tasks`, `files`, `chunks`, `attempts`, `events`, `source_health` and a schema version. State changes are committed per 16 MiB chunk transaction (not per network read).

- **Identity**: `make_scope_key()` + `commit_sha` → `make_identity_hash()`; same repo/commit/destination reuses the same task.
- **Atomic commit**: `commit_chunk()` updates chunk status, file `bytes_committed`, task `bytes_committed`, and inserts an event in one transaction; SQLite busy/lock errors are classified.
- **Task lock**: `TaskLock` uses lock files with heartbeats in `locks/` to prevent concurrent execution of the same task.
- **Recovery**: `reset_interrupted_work()` resets in-flight `downloading` chunks to `pending` while committed chunks remain; crash-window injection tests cover states before/after rename, fsync, and commit.
- **No secrets stored**: the state DB never stores tokens, cookies, proxy passwords, or full auth headers.

---

## 9. Verification, retry, and no-replace atomic publish

![Verification and atomic publish](images/09-verification-publish.png)

Temporary data lives in `.hf-downloader/parts/<TASK_ID>/`; final files appear only after verification:

1. `verify_file()` checks actual bytes == `expected_size`;
2. prefers LFS `sha256` → SHA-256; for non-LFS uses `blob_id` → Git blob SHA-1 (`blob <size>\0` + content); without a content digest falls back to `verification_level=size` ("size-only verification");
3. `verifying` phase shows bytes read / total and a separate verification speed, excluded from network speed/ETA;
4. `FileStore.finalize()` calls `rename_no_replace()`: Linux `renameat2(RENAME_NOREPLACE)`, macOS `renamex_np` / `link+unlink`, Windows equivalent no-overwrite move; re-checks conflicts immediately before publish, then fsyncs the directory and updates state;
5. Filesystems lacking safe atomic publish (some SMB setups) return `RENAME_UNSUPPORTED` and keep `.part` — **copy-overwrite fallback is never used**;
6. Digest mismatch on a freshly downloaded file resets that file's chunks and recomputes `bytes_committed` in the same transaction, with at most one automatic re-download per file per run; a second mismatch raises `CHECKSUM_MISMATCH` (exit `6`);
7. Existing final files are never silently overwritten: size/digest conflicts raise `FINAL_FILE_CONFLICT` and require manual removal. If a crash occurs between rename and SQLite commit, recovery re-verifies according to the verify policy and records completion without re-downloading.

`--verify` modes: `auto` trusts completed verification records and verifies newly completed files; `full` re-reads existing final files against available digests; `size` checks only known sizes with explicitly reduced assurance.

---

## 10. Proxy routing, credential boundaries, and log redaction

![Credential and security boundary](images/10-source-proxy-security.png)

### 10.1 Proxy

`ProxyResolver.resolve()` priority: explicit `--proxy` (`none` / `system` / URL) > `HTTPS_PROXY` / `HTTP_PROXY` / `ALL_PROXY` (with `NO_PROXY` bypass) > system proxy > direct. `redact_proxy_url()` keeps only scheme, host, and port; username/password become `***`.

### 10.2 Authentication and trust

`token_for(source, token)` decides whether a source may receive credentials:

| Source | Kind / policy | Sends token |
|---|---|---|
| `official` | `official` / `official_only` | Yes (only this source) |
| `hf-endpoint` (`HF_ENDPOINT`) | `custom` / anonymous by default | No unless explicitly trusted |
| `public_mirror` | `public_mirror` | No (always anonymous) |
| Custom source | `explicit_trusted` | Only when explicitly configured |

`HttpFetcher` uses `_StatelessCookieJar` (no cookie persistence) and clears `Authorization` on cross-origin redirects; `_same_origin()` avoids trusting by suffix matching. `MetadataService` derives `allow_token` from the source policy and passes `token=False` to `huggingface_hub` when anonymous to suppress implicit credentials.

### 10.3 Log redaction

- `logging_setup.py` `redact_sensitive_text()` uses regexes for `hf_...` tokens, `Authorization`, `Cookie`, URL `userinfo`, signed query parameters (`sig`, `signature`, `token`, `credential`, `secret`, `password`, ...), and control characters.
- `cli.py` `_SecretFilter` replaces actual runtime secret values (`--token`, `--token-env`, `HF_TOKEN`) with `[REDACTED]`; error messages, JSON events, and usage text pass through `_redact()`.
- Logs rotate at 10 MiB with 5 backups and restricted permissions; progress events are not logged; there is no remote telemetry by default.

---

## 11. Progress, ETA, sleep guard, and platform adaptation

- `ProgressTracker` maintains `bytes_total`, `bytes_committed`, a 30 s sliding speed window, and `verification_bytes_read`. Percentage = `bytes_committed / bytes_total`; speed is smoothed over 5 s samples / 30 s window; ETA shows `--` until 10 s of samples and updates at most once per second. Verification has a separate context; completed events clear verification fields.
- `EventWriter` supports `auto/human/plain/json` with binary units (`1 KiB = 1024 B`); a forced final snapshot is emitted before exit to avoid ending on `verifying`.
- `SleepGuard` uses reference counting: macOS `/usr/bin/caffeinate` (system idle + disk sleep, not display sleep), Linux `systemd-inhibit`, Windows `SetThreadExecutionState`. Failure only warns; `--no-prevent-sleep` disables it.

---

## 12. Error categories and exit codes

`DownloaderError` carries a stable `code`, `category`, `exit_code`, `hint`, `retryable`, `source_id`, `file_path`, `status_code`, `request_id`.

| Category | Typical triggers | Automatic action | Exit |
|---|---|---|---:|
| `USAGE` | Invalid args, empty selection, task lock conflict | No task created | 2 |
| `AUTH` | Official 401/403, missing/invalid token, license not accepted | No credential forwarding to mirrors | 3 |
| `FILESYSTEM` | Space/ENOSPC/EROFS/EIO, path escape, `RENAME_UNSUPPORTED` | Stop claiming chunks, keep committed state | 4 |
| `NETWORK` | DNS/reset/TLS transient, 429/5xx, unreachable proxy | Backoff, failover, keep chunks | 5 |
| `CONSISTENCY` | 416/bad Content-Range, manifest conflict, digest mismatch | Stop that file, never overwrite final | 6 |
| `INTERNAL` | Unclassified exception | Log redacted diagnostics | 1 |
| Interrupt | SIGINT | Preserve committed progress, release guards | 130 |

---

## 13. Documentation vs. code audit notes

Findings from reviewing the existing manuals against the source; this guide follows **actual code behavior**:

1. `PROGRESS.md` lists an `auth.py` module, but no such file exists; authentication logic is spread across `sources.py` (`token_for`), `metadata.py` (`_mapped_error` / `allow_token`), and `cli.py` (`_resolve_token` / `_SecretFilter` / `_redact`).
2. `pyproject.toml` registers `hf-downloader` and `hf-downloader-simple`, and `cli.py` defines a `simple` subcommand, but `README.md` does not list `simple` in its command overview.
3. `README.md` install examples reference `dist/*.whl` / `dist/*.tar.gz`, which are git-ignored; after cloning, use `pip install -e '.[dev]'` or run `python -m build` first.
4. `02-technical-spec.md` mentions "verified public mirrors" and automatic multi-mirror switching, but `build_default_sources()` currently only registers `official` plus optional `hf-endpoint`; no `SRC-001`-verified mirrors are built in. Simple Wizard separately falls back to `hf-mirror.com` — the two mechanisms are distinct.
5. Localized phrases in `SIMPLE_DOWNLOAD_GUIDE.md` and account/IP/SMB/home paths in test reports have been sanitized to generic placeholders in this release.
