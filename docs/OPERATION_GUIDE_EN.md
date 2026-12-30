# hf-downloader Detailed Operation Guide (English)

> Version `0.1.0`　|　Default language: 中文　|　[中文操作说明](OPERATION_GUIDE.md)　|　[Principles (EN)](PRINCIPLES_EN.md)　|　[Project README](../README.md)

This guide covers two workflows: the **Simple Wizard** for beginners who just want to download a model, and the **Strict CLI** for advanced users who need resumable chunks, concurrency control, source/proxy routing, and persistent task state. All screenshots are captured from the real interactive output of this program using sanitized demo data; no personal accounts, IPs, or local paths are included.

---

## Table of Contents

1. [Choosing a mode](#1-choosing-a-mode)
2. [Requirements and installation](#2-requirements-and-installation)
3. [Simple Wizard: step-by-step with screenshots](#3-simple-wizard-step-by-step-with-screenshots)
4. [Simple Wizard: optional CLI flags](#4-simple-wizard-optional-cli-flags)
5. [Strict CLI: commands and step-by-step](#5-strict-cli-commands-and-step-by-step)
6. [Authentication, gated repos, and token safety](#6-authentication-gated-repos-and-token-safety)
7. [Proxy and network sources](#7-proxy-and-network-sources)
8. [Interruption, resume, and troubleshooting](#8-interruption-resume-and-troubleshooting)
9. [Output formats, state paths, and exit codes](#9-output-formats-state-paths-and-exit-codes)
10. [Verification and build](#10-verification-and-build)

---

## 1. Choosing a mode

![Dual-mode system architecture](images/01-system-overview.png)

| Aspect | Simple Wizard | Strict CLI |
|---|---|---|
| Entry point | `download_model.command` / `.bat` / `python3 download_model.py` / `hf-downloader simple` | `hf-downloader download` / `resume` / `list` / `paths` |
| Core module | `src/hf_downloader/simple_downloader.py` | `cli.py`, `coordinator.py`, `scheduler.py`, `http_download.py`, `state.py`, ... |
| Actual downloader | Official `hf` CLI subprocess | Built-in HTTP 206 Range chunk worker |
| Resume | Via official `hf` `.cache/huggingface` | SQLite-tracked 16 MiB chunks, cross-source & cross-process |
| Concurrency | `hf download --max-workers` (default 8) | Global 1–16 shared connections (default 8) |
| Post-check | File count + file sizes | Size + SHA256 / Git blob SHA1 (`auto/full/size`) |
| State database | None | `state.sqlite3` in the user state directory |
| Best for | Zero-config public model download | Large models, weak networks, task management & failover |

---

## 2. Requirements and installation

### 2.1 Requirements

- **Python 3.11+** (tested on 3.11, 3.12, 3.13).
- Core dependencies: `huggingface-hub>=0.30`, `httpx>=0.27,<1`.
- Simple Wizard additionally needs the official `hf` command; if missing, the wizard can install it into `.hf-cli/` inside the project without touching the system Python.

### 2.2 Install after cloning from GitHub (recommended)

```bash
git clone https://github.com/Peterwong666/hf-downloader.git
cd hf-downloader
python3.11 -m venv .venv
. .venv/bin/activate            # Windows: .venv\Scripts\activate
python -m pip install -e '.[dev]'
hf-downloader --version
hf-downloader --help
```

> Note: `dist/` build artifacts are git-ignored. To install from a wheel, run `python -m build` first, then `python -m pip install dist/hf_downloader-0.1.0-py3-none-any.whl`.

Two console scripts are installed: `hf-downloader` (strict CLI; `hf-downloader simple` starts the Chinese wizard) and `hf-downloader-simple` (direct wizard entry).

### 2.3 Run the wizard without installing

```bash
# macOS / Linux
python3 download_model.py

# Windows
py -3 download_model.py
```

Or double-click `download_model.command` (macOS) / `download_model.bat` (Windows). If macOS blocks the `.command` file, do **not** use `sudo`; run `python3 download_model.py` in Terminal, or `chmod u+x download_model.command` first.

---

## 3. Simple Wizard: step-by-step with screenshots

![Quickstart 5-step flow](images/02-quickstart-flow.png)

### Step 1 — Copy a model link, repo ID, or official command

Copy the full URL from the Hugging Face model page, or write `org/model`, or paste an official `hf download ...` command:

```text
https://huggingface.co/org/demo-model/tree/main
org/demo-model
hf download org/demo-model --revision main
```

Paste it at the prompt and press Enter:

![Step 1: paste model link](images/03-wizard-step1.png)

Parsing details (`parse_model_input` / `_parse_web_url` / `_parse_command` in `simple_downloader.py`):

- URLs preserve the endpoint (including mirror links); URLs containing `userinfo` (credentials) are rejected.
- From `hf download` commands, `--revision`, `--local-dir`, `--max-workers`, `--include`, `--exclude`, and `--force-download` are honored.
- For safety and accurate space accounting, `--token`, `--cache-dir`, `--format`, `--json`, and `HF_TOKEN=...` prefixes are explicitly rejected with guidance.
- Invalid input shows a friendly Chinese error and lets you paste again, without a Python traceback.

Success output: `已识别：org/demo-model（模型）` ("Recognized: org/demo-model (model)").

### Step 2 — Choose the **parent folder**

![Step 2: destination and preflight](images/04-wizard-step2.png)

| Option | Action | Result |
|---|---|---|
| A. Default | Press Enter | `<project>/models/<model-name>` |
| B. Type parent folder | Paste e.g. `/Users/<username>/model` or `/Volumes/Expansion/model` | Automatically creates `<parent>/<model-name>` |
| C. Drag from Finder | Drag the parent folder into Terminal and press Enter | Handles spaces, quotes and Finder-escaped characters |

Smart compatibility: if the folder you pick is already named after the model (e.g. `.../model/demo-model` for `demo-model`), it is used directly — no `demo-model/demo-model` nesting.

The wizard checks whether a `/Volumes/<name>` external volume is actually mounted so an unmounted path is never created on the system disk, and rejects path traversal.

### Step 3 — Confirm the preflight report

The wizard fetches the file list and prints:

- repository, revision, and the actual endpoint in use;
- number of selected files and total size;
- existing final files, estimated bytes still needed;
- recommended free space (including 10% cache/filesystem safety margin) and available disk space.

Actions:

- **Insufficient space** → stops before downloading. Press Enter to pick another location, `r` to recheck, `q` to quit.
- **Unknown-size files** → listed explicitly (up to 5) and excluded from the estimate; only typing `y` continues, otherwise you return to destination selection.
- **Unwritable / unmounted destination** → shows the reason and lets you choose again.

### Step 4 — Start the download and watch progress

Press Enter to start (`q` cancels before downloading).

![Step 3: progress and completion](images/05-wizard-progress-done.png)

- Aggregate progress refreshes every **5 seconds**:
  ```text
  进度 42.0% | 1.81 GiB/4.01 GiB | 文件 2/4 | 速度 31.20 MiB/s | 预计剩余 18分30秒 | 已用 12分05秒
  ```
- Fields: overall percentage (final files + incomplete chunks + Xet cache), completed files / total files, average speed, conditional ETA (estimate only), and elapsed time.
- Official `hf` stderr is inherited from the terminal; English warnings may appear. Wait for the command to finish — the wizard prints the final Chinese result.
- Keep the terminal open, keep the laptop plugged in, do not close the lid or unplug the external disk, and do not delete `.cache` manually.

### Step 5 — Completion and verification

- `文件检查：4/4 个文件均已找到` and every file size is compared with the manifest.
- The save path and an open-folder command are printed (`open '<path>'` on macOS, `explorer` on Windows, `xdg-open` on Linux).
- Type `o` + Enter to open the folder directly, or just Enter to finish.

> **Important**: Simple mode verifies **file presence and size only**, not SHA256 content integrity. Use Strict CLI `--verify full` for content-level verification.

---

## 4. Simple Wizard: optional CLI flags

```bash
python3 download_model.py --help
python3 download_model.py --model org/demo-model --dest /path/to/parent --yes
```

| Flag | Description |
|---|---|
| `--model` | Preset model link, ID, or official download command (skips Step 1) |
| `--dest` | Preset destination; the parent-folder rule still appends the model name |
| `--yes` | Skip the start confirmation; disk-space and unknown-size risks still block the download |
| `--allow-unknown-size` | Allow download when some manifest sizes are unknown |
| `--debug` | Show full traceback on unexpected exceptions |

If `hf` is not found:

```bash
hf version
python3 -m pip install -U "huggingface_hub[cli]"      # or: pipx install "huggingface_hub[cli]"
export HF_DOWNLOADER_HF_BIN="$HOME/.local/bin/hf"     # explicit path if installed but not on PATH
```

---

## 5. Strict CLI: commands and step-by-step

```bash
# 1) Download a model with line-by-line JSON events
hf-downloader download org/model --dest ./models --format json

# 2) Download a dataset
hf-downloader download org/dataset --repo-type dataset --dest ./datasets

# 3) Pin a revision (branch, tag, or full commit SHA)
hf-downloader download org/model --revision main --dest ./models

# 4) Select a subset of files (include = union, exclude takes precedence)
hf-downloader download org/model --dest ./models \
  --include '*.json' --include '*.safetensors' --exclude '*.fp16.*'

# 5) Inspect tasks and resume
hf-downloader list --state active
hf-downloader resume TASK_ID
```

Glob paths are repository-relative with `/`: `*` stays within one directory, `**` crosses directories. Zero selected files exits with code `2` (`NO_FILES_SELECTED`) without creating a task or destination directory.

### Concurrency, verification, and sources

```bash
hf-downloader download org/model --dest ./models --max-connections 16   # 1–16, default 8
hf-downloader download org/model --dest ./models --verify full          # auto | full | size
hf-downloader download org/model --dest ./models --source official
```

`resume` accepts per-run overrides for connections, source, proxy, format, and sleep guard, while reusing the saved repo, pinned commit, file selection, and verification mode:

```bash
hf-downloader resume TASK_ID --max-connections 4 --source auto --format plain
```

### State paths

```bash
hf-downloader paths
hf-downloader paths --format json
```

Only prints paths, never creates them. Defaults:

| Platform | State directory |
|---|---|
| macOS | `~/Library/Application Support/hf-downloader` |
| Linux | `${XDG_STATE_HOME:-~/.local/state}/hf-downloader` |
| Windows | `%LOCALAPPDATA%\hf-downloader` |

Contents: `state.sqlite3`, `locks/`, `sources.json` (optional custom sources), `logs/downloader.log` (10 MiB rotation, 5 backups). Temporary chunks live in `.hf-downloader/parts/<TASK_ID>/` under the destination.

---

## 6. Authentication, gated repos, and token safety

Three independent checks apply to gated/private repos: **logged in**, **valid token**, and **repository license accepted**. License acceptance must be done in the browser by the user.

```bash
hf auth whoami
hf auth login
```

Provide a token to Strict CLI preferably via environment variable:

```bash
export HF_TOKEN='hf_xxx'
hf-downloader download private/model --dest ./models

hf-downloader download org/model --dest ./models --token-env MY_HF_TOKEN
```

`--token TOKEN` works but may leak into shell history or process lists; prefer `--token-env` or `HF_TOKEN`. `HUGGING_FACE_HUB_TOKEN` and `huggingface_hub` saved login are also supported.

![Credential and security boundary](images/10-source-proxy-security.png)

- `official` may receive the token; `hf-endpoint` (from `HF_ENDPOINT`) is anonymous by default; `public_mirror` is always anonymous; only an explicitly configured `explicit_trusted` custom source receives credentials.
- Cross-origin redirects strip `Authorization`; cookies are not persisted.
- Simple Wizard forces `HF_HUB_DISABLE_IMPLICIT_TOKEN=1` and removes `HF_TOKEN` / `HUGGING_FACE_HUB_TOKEN` for non-official endpoints. Gated/private models therefore **require** the official endpoint plus browser license acceptance; retrying `requires approval` on a mirror will not change permissions.
- Logs and terminal output redact `hf_` tokens, Authorization, Cookie, URL userinfo, signed query parameters, and proxy passwords. Never paste tokens into chats, screenshots, logs, or public repos.

If the official endpoint is unreachable, unset the mirror and configure a local proxy:

```bash
unset HF_ENDPOINT
export HTTPS_PROXY='http://127.0.0.1:<port>'   # replace with your proxy port
export HTTP_PROXY="$HTTPS_PROXY"
python3 download_model.py
```

---

## 7. Proxy and network sources

```bash
hf-downloader download org/model --dest ./models --proxy none
hf-downloader download org/model --dest ./models --proxy system
hf-downloader download org/model --dest ./models --proxy http://127.0.0.1:<port>
```

Priority: explicit `--proxy` > `HTTP_PROXY` / `HTTPS_PROXY` / `ALL_PROXY` (with `NO_PROXY` bypass) > system proxy > direct. Proxy URLs in logs keep only scheme, host, and port; credentials are redacted.

Source health (`sources.py`): tracked per `(source_id, proxy_route)`. Two consecutive connection failures/5xx or two slow evaluations (30 s below 2 MiB/s with no completed chunk) trigger a 60 s cooldown. New chunks switch to an alternative only if it recently succeeded and its smoothed throughput is at least **1.5×** the current source. `429` honors `Retry-After`, otherwise exponential backoff with jitter.

> Validation boundary: authenticated proxies, CONNECT/407, and multiple independently verified public mirrors (`SRC-001`) are not yet end-to-end accepted.

---

## 8. Interruption, resume, and troubleshooting

| Symptom | Cause | Action |
|---|---|---|
| Pause | Manual interrupt | Press `Ctrl+C`. Simple mode stops the `hf` subprocess and keeps the cache; Strict CLI exits `130` and keeps committed chunks |
| Resume | After interruption | Simple: rerun with the **same model and same parent folder**. Strict: `hf-downloader resume TASK_ID` |
| `can't open file ... download_model.py` | Wrong working directory | `cd <project-dir>`, or type `cd ` and drag the folder into Terminal |
| "官方 hf 下载工具" not found | `hf` missing | Let the wizard install into `.hf-cli/`, or `pip install -U "huggingface_hub[cli]"`, or set `HF_DOWNLOADER_HF_BIN` |
| Stuck on "正在连接 Hugging Face" | Slow official source | Wait for automatic mirror fallback; check proxy/VPN and browser access |
| "磁盘空间可能不足" | Net size + 10% margin too large | Free/choose a larger disk, or reselect the destination at Step 2 |
| External disk write failure | Disconnected, read-only, or permission | Reconnect, check permissions, rerun with same model and path |
| "本地文件核对未通过" | File count/size mismatch | Enter `r` to retry immediately, or rerun with the same model and path |
| `401/403`, `requires approval` | Auth/license issue | Accept license in browser → `hf auth login` → ensure official endpoint (mirrors do not send tokens) |
| `RENAME_UNSUPPORTED` / `FINAL_FILE_CONFLICT` | Filesystem lacks safe atomic publish or existing file conflicts | Existing files are never overwritten; fix mount or move conflict file manually, then `resume` |
| Exit `5` | Recoverable network error | Retry with `resume`; does not mean file corruption |
| Exit `6` | Consistency / Content-Range / source conflict | Check source, revision, manifest, and existing files; do not blindly delete `.part` |

> Do not delete `.hf-downloader/` task fragments without confirmation, and redact tokens before sharing logs.

---

## 9. Output formats, state paths, and exit codes

`download` / `resume` accept `--format auto|human|plain|json` (JSON is enabled only via `--format json`; there is no `--json` flag):

- `auto`: `human` dynamic progress on a TTY, `plain` otherwise.
- `json`: line-by-line events including verification context (bytes read / total / verification speed) and a final snapshot; verification fields are cleared on completion.
- `list --format json` returns a task list object (empty: `{"tasks":[]}`).

Binary units: `1 KiB = 1024 B`, `1 MiB = 1024 KiB`, `1 GiB = 1024 MiB`. Network speed and local verification speed are shown separately; verification time is excluded from network speed and ETA.

| Exit code | Meaning |
|---:|---|
| 0 | Success |
| 1 | Unclassified internal error |
| 2 | Usage, arguments, empty selection, or task lock error |
| 3 | Authentication, authorization, or gated repo error |
| 4 | Local filesystem, space, or publish error |
| 5 | Recoverable network error; run `resume` later |
| 6 | Consistency, manifest, Content-Range, or source conflict |
| 130 | Interrupted by user; committed progress is kept |

---

## 10. Verification and build

```bash
python -m pytest
python -m pytest tests/unit
python -m pytest tests/integration
ruff check src tests
python -m build
```

Historical acceptance record: 433 tests passed on Python 3.11 / 3.12 / 3.13 with clean Ruff. Real public networks, gated accounts, physical SMB/exFAT/FAT32, Windows/Linux hosts, and full reliability stress sequences are not yet accepted. See [Acceptance Report](../04-acceptance-report.md) and [Progress](../PROGRESS.md).
