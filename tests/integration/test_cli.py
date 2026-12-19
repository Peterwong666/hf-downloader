from __future__ import annotations

import hashlib
import io
import json
import signal
import sqlite3
import threading
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest

import hf_downloader.cli as cli_module
from hf_downloader.cli import _ProgressReporter, _SignalControl, main
from hf_downloader.config import default_paths
from hf_downloader.coordinator import DownloadCoordinator
from hf_downloader.errors import DownloaderError
from hf_downloader.http_download import HttpFetcher
from hf_downloader.models import Manifest, ManifestFile, RepoRef
from hf_downloader.output import EventWriter
from hf_downloader.state import StateStore, TaskLock


class FakeMetadata:
    def __init__(self, manifest: Manifest | None = None, error: Exception | None = None) -> None:
        self.manifest = manifest
        self.error = error
        self.calls: list[tuple[RepoRef, str | None, str | None]] = []

    def resolve(self, repo: RepoRef, revision: str | None = None, *, token: str | None = None) -> Manifest:
        self.calls.append((repo, revision, token))
        if self.error is not None:
            raise self.error
        assert self.manifest is not None
        return self.manifest


class FakeSleepGuard:
    def __init__(self, warning: str | None = None) -> None:
        self.warning = warning
        self.acquired: list[str] = []
        self.release_count = 0

    def acquire(self, task_id: str, *, phase: str = "downloading") -> str | None:
        self.acquired.append(task_id)
        return self.warning

    def release_all(self) -> None:
        self.release_count += 1


class FakeCoordinator:
    def __init__(self, store: StateStore, *, error: Exception | None = None) -> None:
        self.store = store
        self.error = error

    def run(self, task: Any, *, files: Any) -> Any:
        if self.error is not None:
            raise self.error
        self.store.update_task_status(task.id, "completed")
        return self.store.get_task(task.id)


def _paths(tmp_path: Path) -> tuple[dict[str, str], Any]:
    environ = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    return environ, default_paths(environ=environ)


def _manifest(repo_id: str = "org/model", *, size: int | None = 1) -> Manifest:
    return Manifest(
        repo=RepoRef("model", repo_id),
        commit_sha="a" * 40,
        files=(ManifestFile(path="model.bin", size=size, blob_id="b" * 40),),
    )


def _sha256_manifest(payload: bytes) -> Manifest:
    return Manifest(
        repo=RepoRef("model", "org/model"),
        commit_sha="a" * 40,
        files=(
            ManifestFile(
                path="model.bin",
                size=len(payload),
                sha256=hashlib.sha256(payload).hexdigest(),
            ),
        ),
    )


def _seed_completed_full_task(
    tmp_path: Path, payload: bytes
) -> tuple[str, Path]:
    _, paths = _paths(tmp_path)
    final = tmp_path / "downloads" / "model.bin"
    final.parent.mkdir(parents=True)
    final.write_bytes(payload)
    with StateStore.open_or_create(paths.state_db) as store:
        task = store.create_or_reuse_task(
            manifest=_sha256_manifest(payload),
            dest_root=tmp_path / "downloads",
            requested_revision=None,
            max_connections=8,
            verify_mode="full",
            include_patterns=[],
            exclude_patterns=[],
        )
        store.set_file_completed(
            task.files[0].file_id,
            actual_size=len(payload),
            verification_level="sha256",
        )
        store.update_task_status(task.id, "completed")
        return task.id, final


def _invoke(
    argv: list[str],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    *,
    environ: Mapping[str, str] | None = None,
    metadata: Any = None,
    sleep_guard: Any = None,
    coordinator_error: Exception | None = None,
    coordinator_factory: Any = None,
    fetcher: Any = None,
) -> tuple[int, str, str, Any]:
    env, paths = _paths(tmp_path)
    if environ:
        env.update(environ)
    captured: dict[str, Any] = {}

    def factory(store: StateStore, *args: Any, **kwargs: Any) -> FakeCoordinator:
        captured["args"] = args
        captured["kwargs"] = kwargs
        captured["store"] = store
        if coordinator_factory is not None:
            return coordinator_factory(store, *args, **kwargs)
        return FakeCoordinator(store, error=coordinator_error)

    code = main(
        argv,
        environ=env,
        paths=paths,
        metadata=metadata,
        fetcher=object() if fetcher is None else fetcher,
        sleep_guard=sleep_guard,
        coordinator_factory=factory,
    )
    output = capsys.readouterr()
    return code, output.out, output.err, captured


def _json_events(stdout: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in stdout.splitlines() if line.strip()]


def test_help_and_version_exit_zero(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    for argv in (["--help"], ["download", "--help"], ["resume", "--help"], ["list", "--help"], ["paths", "--help"]):
        code, stdout, stderr, _ = _invoke(argv, tmp_path, capsys)
        assert code == 0
        assert "usage:" in stdout
        assert stderr == ""

    code, stdout, _, _ = _invoke(["--version"], tmp_path, capsys)
    assert code == 0
    assert "0.1.0" in stdout


def test_download_help_documents_globs_units_proxy_and_verify(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, stdout, stderr, _ = _invoke(["download", "--help"], tmp_path, capsys)
    assert code == 0
    assert stderr == ""
    help_text = " ".join(stdout.split())

    assert "* matches within one directory" in help_text
    assert "** matches across directories" in help_text
    assert "repository-relative paths using /" in help_text
    assert "exclude takes precedence" in help_text
    assert "B, KiB, MiB, GiB" in help_text
    assert "1 KiB = 1024 bytes" in help_text
    assert "16 MiB internal chunks" in help_text
    assert "auto: environment variables and NO_PROXY, then system settings" in help_text
    assert "none: direct connection" in help_text
    assert "system: system proxy settings" in help_text
    assert "URL: force that HTTP(S) proxy" in help_text
    assert "auto trusts completed verification records" in help_text
    assert "full re-reads existing final files" in help_text
    assert "size checks only known expected sizes and lowers content assurance" in help_text
    assert "default: auto for a new task" in help_text


def test_unknown_command_and_missing_destination_exit_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, _, stderr, _ = _invoke(["frobnicate"], tmp_path, capsys)
    assert code == 2
    assert "invalid choice" in stderr

    code, _, stderr, _ = _invoke(["download", "org/model"], tmp_path, capsys)
    assert code == 2
    assert "--dest" in stderr


def test_empty_selection_is_usage_error_without_task_or_destination(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    destination = tmp_path / "downloads"
    code, stdout, _, captured = _invoke(
        [
            "download",
            "org/model",
            "--dest",
            str(destination),
            "--include",
            "missing/**",
            "--format",
            "json",
        ],
        tmp_path,
        capsys,
        metadata=FakeMetadata(_manifest()),
        sleep_guard=FakeSleepGuard(),
    )

    assert code == 2
    event = _json_events(stdout)[-1]
    assert event["event"] == "error"
    assert event["code"] == "NO_FILES_SELECTED"
    assert event["exit_code"] == 2
    assert captured == {}
    assert not destination.exists()


@pytest.mark.parametrize("connections", ["0", "17", "not-a-number"])
def test_invalid_max_connections_json_error(
    connections: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, stdout, _, _ = _invoke(
        [
            "download",
            "org/model",
            "--dest",
            str(tmp_path / "downloads"),
            "--max-connections",
            connections,
            "--format",
            "json",
        ],
        tmp_path,
        capsys,
    )
    assert code == 2
    event = _json_events(stdout)[-1]
    assert event["event"] == "error"
    assert event["exit_code"] == 2
    assert event["code"] == "INVALID_ARGUMENT"


@pytest.mark.parametrize("connections", ["1", "16"])
def test_max_connections_boundaries_are_accepted(
    connections: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    guard = FakeSleepGuard()
    code, stdout, _, captured = _invoke(
        [
            "download",
            "org/model",
            "--dest",
            str(tmp_path / f"downloads-{connections}"),
            "--max-connections",
            connections,
            "--no-prevent-sleep",
            "--format",
            "json",
        ],
        tmp_path,
        capsys,
        metadata=FakeMetadata(_manifest()),
        sleep_guard=guard,
    )
    assert code == 0, stdout
    assert captured["kwargs"]["max_connections"] == int(connections)
    assert guard.acquired == []
    assert guard.release_count == 1
    assert _json_events(stdout)[-1]["exit_code"] == 0


def test_download_passes_proxy_resolver_to_metadata_service(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, Any] = {}

    class MetadataFactory:
        def __init__(self, **kwargs: Any) -> None:
            captured.update(kwargs)

        def resolve(self, repo: RepoRef, revision: str | None = None, *, token: str | None = None) -> Manifest:
            return _manifest()

    monkeypatch.setattr(cli_module, "MetadataService", MetadataFactory)
    code, _, _, _ = _invoke(
        [
            "download",
            "org/model",
            "--dest",
            str(tmp_path / "downloads"),
            "--proxy",
            "none",
            "--no-prevent-sleep",
        ],
        tmp_path,
        capsys,
    )

    assert code == 0
    resolver = captured["proxy_resolver"]
    assert resolver.resolve("https://huggingface.co").url is None


def test_explicit_token_reaches_metadata_and_download_sources(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    metadata = FakeMetadata(_manifest())
    secret = "hf_explicit_secret_value"
    code, stdout, stderr, captured = _invoke(
        [
            "download",
            "org/model",
            "--dest",
            str(tmp_path / "downloads"),
            "--token",
            secret,
            "--format",
            "json",
        ],
        tmp_path,
        capsys,
        metadata=metadata,
    )

    assert code == 0, stdout
    assert metadata.calls[0][2] == secret
    sources = captured["args"][0]
    assert sources.token_for("official") == secret
    assert secret not in stdout
    assert secret not in stderr


@pytest.mark.parametrize(("verify_mode", "coordinator_called"), [("full", True), ("size", False), ("auto", False)])
def test_completed_task_only_full_verify_enters_coordinator(
    verify_mode: str,
    coordinator_called: bool,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, paths = _paths(tmp_path)
    manifest = _manifest()
    with StateStore.open_or_create(paths.state_db) as store:
        task = store.create_or_reuse_task(
            manifest=manifest,
            dest_root=tmp_path / "downloads",
            requested_revision=None,
            max_connections=8,
            verify_mode="auto",
            include_patterns=[],
            exclude_patterns=[],
        )
        store.update_task_status(task.id, "completed")

    code, stdout, _, captured = _invoke(
        [
            "download",
            "org/model",
            "--dest",
            str(tmp_path / "downloads"),
            "--verify",
            verify_mode,
            "--format",
            "json",
        ],
        tmp_path,
        capsys,
        metadata=FakeMetadata(manifest),
    )

    assert code == 0, stdout
    assert ("kwargs" in captured) is coordinator_called
    assert _json_events(stdout)[-1]["event"] == "completed"


@pytest.mark.parametrize("output_format", ["json", "plain"])
def test_completed_resume_summary_records_verify_mode_and_size_only_limit(
    output_format: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, paths = _paths(tmp_path)
    manifest = _manifest(size=12)
    with StateStore.open_or_create(paths.state_db) as store:
        task = store.create_or_reuse_task(
            manifest=manifest,
            dest_root=tmp_path / "downloads",
            requested_revision=None,
            max_connections=8,
            verify_mode="size",
            include_patterns=[],
            exclude_patterns=[],
        )
        store.set_file_completed(
            task.files[0].file_id,
            actual_size=12,
            verification_level="size",
        )
        store.update_task_status(task.id, "completed")

    code, stdout, stderr, _ = _invoke(
        ["resume", task.id, "--format", output_format],
        tmp_path,
        capsys,
    )

    assert code == 0, stdout
    assert stderr == ""
    if output_format == "json":
        completed = _json_events(stdout)[-1]
        assert completed["event"] == "completed"
        assert completed["verify_mode"] == "size"
        assert completed["verification_levels"] == {"model.bin": "size"}
        assert "仅大小校验" in completed["verification_notice"]
    else:
        assert "verify_mode=size" in stdout
        assert "model.bin=size" in stdout
        assert "仅大小校验" in stdout


def test_completed_full_resume_redownloads_missing_final_through_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    payload = b"missing-final-recovery" * 3
    task_id, final = _seed_completed_full_task(tmp_path, payload)
    final.unlink()
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        range_spec = request.headers.get("range", "bytes=0-").removeprefix("bytes=")
        start_text, _, end_text = range_spec.partition("-")
        start = int(start_text or 0)
        requested_end = int(end_text) if end_text else len(payload) - 1
        end = min(requested_end, len(payload) - 1)
        body = payload[start : end + 1]
        return httpx.Response(
            206,
            headers={"Content-Range": f"bytes {start}-{end}/{len(payload)}"},
            content=body,
        )

    guard = FakeSleepGuard()
    with HttpFetcher(transport=httpx.MockTransport(handler)) as fetcher:
        code, stdout, stderr, _ = _invoke(
            ["resume", task_id, "--proxy", "none", "--no-prevent-sleep", "--format", "json"],
            tmp_path,
            capsys,
            coordinator_factory=DownloadCoordinator,
            fetcher=fetcher,
            sleep_guard=guard,
        )

    assert code == 0, stdout
    assert stderr == ""
    assert requests
    assert final.read_bytes() == payload
    assert _json_events(stdout)[-1]["event"] == "completed"
    assert guard.acquired == []


def test_completed_full_resume_rejects_tampered_final_through_cli(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    payload = b"tampered-final-preserved" * 3
    task_id, final = _seed_completed_full_task(tmp_path, payload)
    tampered = b"X" + payload[1:]
    final.write_bytes(tampered)
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(500)

    with HttpFetcher(transport=httpx.MockTransport(handler)) as fetcher:
        code, stdout, stderr, _ = _invoke(
            ["resume", task_id, "--proxy", "none", "--format", "json"],
            tmp_path,
            capsys,
            coordinator_factory=DownloadCoordinator,
            fetcher=fetcher,
        )

    assert code == 6, stdout
    assert stderr == ""
    assert requests == []
    event = _json_events(stdout)[-1]
    assert event["code"] == "FINAL_FILE_CONFLICT"
    assert event["exit_code"] == 6
    assert final.read_bytes() == tampered


def test_conflicting_final_can_be_moved_aside_and_same_task_resumes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    payload = b"move-conflicting-final-aside" * 3
    task_id, final = _seed_completed_full_task(tmp_path, payload)
    conflicting = b"Y" + payload[1:]
    final.write_bytes(conflicting)
    moved = tmp_path / "user-moved-final.bin"
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        range_spec = request.headers.get("range", "bytes=0-").removeprefix("bytes=")
        start_text, _, end_text = range_spec.partition("-")
        start = int(start_text or 0)
        requested_end = int(end_text) if end_text else len(payload) - 1
        end = min(requested_end, len(payload) - 1)
        body = payload[start : end + 1]
        return httpx.Response(
            206,
            headers={"Content-Range": f"bytes {start}-{end}/{len(payload)}"},
            content=body,
        )

    with HttpFetcher(transport=httpx.MockTransport(handler)) as fetcher:
        first_code, first_stdout, _, _ = _invoke(
            ["resume", task_id, "--proxy", "none", "--no-prevent-sleep", "--format", "json"],
            tmp_path,
            capsys,
            coordinator_factory=DownloadCoordinator,
            fetcher=fetcher,
        )
        assert first_code == 6, first_stdout
        assert _json_events(first_stdout)[-1]["code"] == "FINAL_FILE_CONFLICT"
        assert requests == []
        assert final.read_bytes() == conflicting

        final.rename(moved)
        second_code, second_stdout, second_stderr, _ = _invoke(
            ["resume", task_id, "--proxy", "none", "--no-prevent-sleep", "--format", "json"],
            tmp_path,
            capsys,
            coordinator_factory=DownloadCoordinator,
            fetcher=fetcher,
        )

    assert second_code == 0, second_stdout
    assert second_stderr == ""
    assert requests
    assert final.read_bytes() == payload
    assert moved.read_bytes() == conflicting
    assert _json_events(second_stdout)[-1]["event"] == "completed"
    _, paths = _paths(tmp_path)
    with StateStore.open_or_create(paths.state_db) as store:
        assert store.get_task(task_id) is not None
        with store.transaction() as connection:
            assert connection.execute("SELECT COUNT(*) FROM task").fetchone()[0] == 1


def test_resume_runtime_overrides_are_not_persisted(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, paths = _paths(tmp_path)
    manifest = _manifest()
    with StateStore.open_or_create(paths.state_db) as store:
        task = store.create_or_reuse_task(
            manifest=manifest,
            dest_root=tmp_path / "downloads",
            requested_revision=None,
            max_connections=8,
            verify_mode="auto",
            include_patterns=[],
            exclude_patterns=[],
        )

    argv = ["resume", task.id, "--format", "json"]
    first_code, first_out, _, first = _invoke(
        [*argv, "--max-connections", "3", "--source", "official", "--proxy", "none"],
        tmp_path,
        capsys,
    )
    assert first_code == 0, first_out
    assert first["kwargs"]["max_connections"] == 3
    assert first["kwargs"]["source_id"] == "official"

    with StateStore.open_or_create(paths.state_db) as store:
        persisted = store.get_task(task.id)
        assert persisted.max_connections == 8
        assert persisted.verify_mode == "auto"
        store.update_task_status(task.id, "paused")

    second_code, second_out, _, second = _invoke(argv, tmp_path, capsys)
    assert second_code == 0, second_out
    assert second["kwargs"]["max_connections"] is None
    assert second["kwargs"]["source_id"] == "auto"
    with StateStore.open_or_create(paths.state_db) as store:
        assert store.get_task(task.id).max_connections == 8


def test_resume_no_prevent_sleep_does_not_acquire_guard(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, paths = _paths(tmp_path)
    with StateStore.open_or_create(paths.state_db) as store:
        task = store.create_or_reuse_task(
            manifest=_manifest(),
            dest_root=tmp_path / "downloads",
            requested_revision=None,
            max_connections=8,
            verify_mode="auto",
            include_patterns=[],
            exclude_patterns=[],
        )

    guard = FakeSleepGuard()
    code, stdout, stderr, _ = _invoke(
        ["resume", task.id, "--no-prevent-sleep", "--format", "json"],
        tmp_path,
        capsys,
        sleep_guard=guard,
    )

    assert code == 0, stdout
    assert stderr == ""
    assert guard.acquired == []


def test_resume_rejects_changed_task_parameters(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    task_id = str(uuid.uuid4())
    for option, value in (
        ("--revision", "main"),
        ("--include", "*.txt"),
        ("--exclude", "*.bin"),
        ("--verify", "full"),
        ("--dest", str(tmp_path / "other")),
    ):
        code, _, stderr, _ = _invoke(
            ["resume", "--task", task_id, option, value], tmp_path, capsys
        )
        assert code == 2
        assert "unrecognized arguments" in stderr or "not allowed" in stderr


@pytest.mark.parametrize("task_id", ["12345678", "not-a-uuid", str(uuid.uuid4())[:8]])
def test_resume_rejects_invalid_or_prefixed_uuid(
    task_id: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, stdout, _, _ = _invoke(
        ["resume", task_id, "--format", "json"], tmp_path, capsys
    )
    assert code == 2
    event = _json_events(stdout)[-1]
    assert event["code"] == "INVALID_TASK_ID"
    assert event["exit_code"] == 2


def test_resume_unknown_full_uuid_exits_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    task_id = str(uuid.uuid4())
    code, stdout, _, _ = _invoke(
        ["resume", "--task", task_id, "--format", "json"], tmp_path, capsys
    )
    assert code == 2
    event = _json_events(stdout)[-1]
    assert event["code"] == "TASK_NOT_FOUND"
    assert event["task_id"] == task_id
    assert event["exit_code"] == 2


def test_list_empty_json_and_table(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, stdout, stderr, _ = _invoke(["list", "--format", "json"], tmp_path, capsys)
    assert code == 0
    assert stderr == ""
    assert json.loads(stdout) == {"tasks": []}

    code, stdout, _, _ = _invoke(["list", "--status", "failed_terminal"], tmp_path, capsys)
    assert code == 0
    assert "TASK ID" in stdout
    assert "STATE" in stdout


def test_list_json_contains_error_and_unknown_progress(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, paths = _paths(tmp_path)
    manifest = _manifest(size=None)
    with StateStore.open_or_create(paths.state_db) as store:
        task = store.create_or_reuse_task(
            manifest=manifest,
            dest_root=tmp_path / "downloads",
            requested_revision=None,
            max_connections=8,
            verify_mode="auto",
            include_patterns=[],
            exclude_patterns=[],
        )
        store.record_task_error(task.id, "NETWORK_FAILED", "temporary", exit_code=5)

    code, stdout, _, _ = _invoke(["list", "--state", "active", "--format", "json"], tmp_path, capsys)
    assert code == 0
    payload = json.loads(stdout)
    assert len(payload["tasks"]) == 1
    item = payload["tasks"][0]
    assert item["id"] == task.id
    assert item["last_error_code"] == "NETWORK_FAILED"
    assert item["progress_percent"] is None


@pytest.mark.parametrize("output_format", ["json", "table"])
def test_list_is_offline_and_does_not_modify_state_rows(
    output_format: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, paths = _paths(tmp_path)
    statuses = ("downloading", "paused", "failed_recoverable", "failed_terminal", "completed")
    with StateStore.open_or_create(paths.state_db) as store:
        for status in statuses:
            task = store.create_or_reuse_task(
                manifest=_manifest(repo_id=f"org/model-{status}"),
                dest_root=tmp_path / "downloads",
                requested_revision=None,
                max_connections=8,
                verify_mode="auto",
                include_patterns=[],
                exclude_patterns=[],
            )
            store.update_task_status(task.id, status)

    def snapshot_rows() -> dict[str, list[tuple[Any, ...]]]:
        con = sqlite3.connect(paths.state_db)
        try:
            tables = [
                row[0]
                for row in con.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
                )
            ]
            return {
                table: con.execute(f'SELECT * FROM "{table}"').fetchall()
                for table in tables
            }
        finally:
            con.close()

    before = snapshot_rows()
    metadata = FakeMetadata()
    guard = FakeSleepGuard()
    code, stdout, stderr, captured = _invoke(
        ["list", "--state", "all", "--format", output_format],
        tmp_path,
        capsys,
        metadata=metadata,
        sleep_guard=guard,
    )

    assert code == 0, stdout
    assert stderr == ""
    assert captured == {}
    assert metadata.calls == []
    assert guard.acquired == []
    assert guard.release_count == 0
    assert snapshot_rows() == before
    if output_format == "json":
        assert len(json.loads(stdout)["tasks"]) == len(statuses)


@pytest.mark.parametrize("output_format", ["json", "plain"])
def test_progress_reporter_throttles_json_and_non_tty_text(
    output_format: str, tmp_path: Path
) -> None:
    _, paths = _paths(tmp_path)
    now = 1000.0
    stream = io.StringIO()
    writer = EventWriter(output_format, stream=stream, clock=lambda: now, is_tty=False)

    with StateStore.open_or_create(paths.state_db) as store:
        task = store.create_or_reuse_task(
            manifest=_manifest(),
            dest_root=tmp_path / "downloads",
            requested_revision=None,
            max_connections=8,
            verify_mode="auto",
            include_patterns=[],
            exclude_patterns=[],
        )
        reporter = _ProgressReporter(store, task.id, writer, clock=lambda: now)
        reporter.poll()

        for _ in range(9):
            now += 0.1
            reporter.poll()

        lines = [line for line in stream.getvalue().splitlines() if line.strip()]
        assert len(lines) == 1
        if output_format == "json":
            progress = json.loads(lines[0])
            assert progress["event"] == "progress"
            assert progress["task_id"] == task.id
            assert progress["phase"] == "preflight"
            assert progress["percent"] == 0.0
            assert progress["connections"] == 8
            assert progress["current_file"] == "model.bin"

        now += 0.2
        reporter.poll()
        lines = [line for line in stream.getvalue().splitlines() if line.strip()]
        assert len(lines) == 2


def test_progress_reporter_counts_received_network_bytes_between_polls(
    tmp_path: Path,
) -> None:
    _, paths = _paths(tmp_path)
    now = 1000.0
    received = 0
    stream = io.StringIO()
    writer = EventWriter("json", stream=stream, clock=lambda: now, is_tty=False)

    with StateStore.open_or_create(paths.state_db) as store:
        task = store.create_or_reuse_task(
            manifest=_manifest(size=10_000),
            dest_root=tmp_path / "downloads",
            requested_revision=None,
            max_connections=8,
            verify_mode="auto",
            include_patterns=[],
            exclude_patterns=[],
        )
        reporter = _ProgressReporter(
            store,
            task.id,
            writer,
            clock=lambda: now,
            received_bytes=lambda: received,
        )
        reporter.poll()
        now += 10
        received = 500
        payload = reporter.poll(force=True)

    assert payload is not None
    assert payload["event"] == "progress"
    assert payload["bytes_committed"] == 0
    assert payload["average_bps"] == pytest.approx(50.0)
    assert payload["current_bps"] == pytest.approx(50.0)


@pytest.mark.parametrize("output_format", ["json", "human"])
def test_progress_reporter_emits_verification_context_and_clears_it_on_completion(
    output_format: str, tmp_path: Path
) -> None:
    _, paths = _paths(tmp_path)
    now = 1000.0
    stream = io.StringIO()
    writer = EventWriter(output_format, stream=stream, clock=lambda: now, is_tty=False)

    with StateStore.open_or_create(paths.state_db) as store:
        task = store.create_or_reuse_task(
            manifest=_manifest(size=2_000),
            dest_root=tmp_path / "downloads",
            requested_revision=None,
            max_connections=8,
            verify_mode="full",
            include_patterns=[],
            exclude_patterns=[],
        )
        file_id = task.files[0].file_id
        store.mark_file_verifying(file_id)
        store.update_task_status(task.id, "verifying")
        reporter = _ProgressReporter(store, task.id, writer, clock=lambda: now)
        reporter.observe_verification(0, 2_000)
        first = reporter.poll(force=True)

        now += 2
        reporter.observe_verification(1_000, 2_000)
        second = reporter.poll(force=True)
        assert first is not None
        assert second is not None
        assert first["current_file"] == "model.bin"
        assert first["verification_bytes_read"] == 0
        assert first["verification_bytes_total"] == 2_000
        assert second["verification_bps"] == pytest.approx(500.0)
        if output_format == "json":
            events = _json_events(stream.getvalue())
            assert events[-2]["verification_bytes_read"] == 0
            assert events[-1]["verification_bytes_read"] == 1_000
            assert events[-1]["verification_bytes_total"] == 2_000
        else:
            assert "校验已读：0 B / 1.95 KiB" in stream.getvalue()
            assert "校验速度：500 B/s" in stream.getvalue()

        store.set_file_completed(file_id, actual_size=2_000, verification_level="sha256")
        store.update_task_status(task.id, "completed")
        reporter.close()

    if output_format == "json":
        final = _json_events(stream.getvalue())[-1]
        assert final["event"] == "progress"
        assert final["phase"] == "completed"
        assert final["verification_bytes_read"] is None
        assert final["verification_bytes_total"] is None
        assert final["verification_bps"] is None
    else:
        final_line = stream.getvalue().splitlines()[-1]
        assert "阶段：completed" in final_line
        assert "校验已读" not in final_line
        assert "校验速度" not in final_line


def test_paths_plain_and_json_do_not_create_state_directories(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, stdout, _, _ = _invoke(["paths"], tmp_path, capsys)
    assert code == 0
    assert str(default_paths(environ={"HOME": str(tmp_path)}).state_db) in stdout

    code, stdout, _, _ = _invoke(["paths", "--format", "json"], tmp_path, capsys)
    assert code == 0
    payload = json.loads(stdout)
    assert set(payload) == {"state_database", "log_directory", "sources_file"}
    paths = default_paths(environ={"HOME": str(tmp_path)})
    assert not paths.state_dir.exists()
    assert not paths.log_dir.exists()


@pytest.mark.parametrize(
    ("category", "error_code", "exit_code"),
    [
        ("usage", "BAD_SELECTION", 2),
        ("auth", "AUTH_FAILED", 3),
        ("filesystem", "DISK_FULL", 4),
        ("network", "NETWORK_FAILED", 5),
        ("consistency", "CHECKSUM_MISMATCH", 6),
    ],
)
def test_expected_error_exit_mapping(
    category: str,
    error_code: str,
    exit_code: int,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    error = DownloaderError(error_code, "safe error", category=category)
    code, stdout, _, _ = _invoke(
        [
            "download",
            "org/model",
            "--dest",
            str(tmp_path / "downloads"),
            "--format",
            "json",
        ],
        tmp_path,
        capsys,
        metadata=FakeMetadata(error=error),
    )
    assert code == exit_code
    event = _json_events(stdout)[-1]
    assert event["code"] == error_code
    assert event["exit_code"] == exit_code


def test_internal_error_maps_to_one_without_exception_details(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, stdout, _, _ = _invoke(
        ["download", "org/model", "--dest", str(tmp_path / "downloads"), "--format", "json"],
        tmp_path,
        capsys,
        metadata=FakeMetadata(error=RuntimeError("secret-internal-detail")),
    )
    assert code == 1
    assert "secret-internal-detail" not in stdout
    assert _json_events(stdout)[-1]["exit_code"] == 1


def test_interrupt_returns_130_and_releases_sleep_guard(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    guard = FakeSleepGuard()
    code, stdout, _, captured = _invoke(
        ["download", "org/model", "--dest", str(tmp_path / "downloads"), "--format", "json"],
        tmp_path,
        capsys,
        metadata=FakeMetadata(_manifest()),
        sleep_guard=guard,
        coordinator_error=KeyboardInterrupt(),
    )
    assert code == 130
    assert captured["kwargs"]["stop_event"] is not None
    assert guard.release_count == 1
    assert _json_events(stdout)[-1]["exit_code"] == 130


def test_first_signal_requests_stop_and_second_forces_exit() -> None:
    stop_event = threading.Event()
    guard = FakeSleepGuard()
    forced_exits: list[int] = []
    control = _SignalControl(stop_event, guard, forced_exits.append)

    control._handle_signal(signal.SIGINT, None)
    assert stop_event.is_set()
    assert forced_exits == []
    assert guard.release_count == 0

    control._handle_signal(signal.SIGTERM, None)
    assert forced_exits == [130]
    assert guard.release_count == 1


def test_graceful_stop_event_returns_130(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    guard = FakeSleepGuard()

    def coordinator_factory(store: StateStore, *args: Any, **kwargs: Any) -> Any:
        class InterruptedCoordinator:
            def run(self, task: Any, *, files: Any) -> Any:
                kwargs["stop_event"].set()
                store.update_task_status(task.id, "paused")
                return store.get_task(task.id)

        return InterruptedCoordinator()

    code, stdout, _, _ = _invoke(
        ["download", "org/model", "--dest", str(tmp_path / "downloads"), "--format", "json"],
        tmp_path,
        capsys,
        metadata=FakeMetadata(_manifest()),
        sleep_guard=guard,
        coordinator_factory=coordinator_factory,
    )

    assert code == 130
    assert guard.release_count == 1
    event = _json_events(stdout)[-1]
    assert event["event"] == "error"
    assert event["code"] == "INTERRUPTED"
    assert event["exit_code"] == 130


def test_token_is_redacted_from_output_and_logs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    token = "non-hf-secret-token-value"
    error = DownloaderError("AUTH_FAILED", f"rejected {token}", category="auth", hint=f"check {token}")
    code, stdout, _, _ = _invoke(
        [
            "download",
            "org/model",
            "--dest",
            str(tmp_path / "downloads"),
            "--token",
            token,
            "--format",
            "json",
        ],
        tmp_path,
        capsys,
        metadata=FakeMetadata(error=error),
    )
    assert code == 3
    assert token not in stdout
    _, paths = _paths(tmp_path)
    assert (paths.log_dir / "downloader.log").is_file()
    for log_file in paths.log_dir.rglob("*.log"):
        assert token not in log_file.read_text(encoding="utf-8")


def test_task_lock_conflict_exits_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _, paths = _paths(tmp_path)
    manifest = _manifest()
    with StateStore.open_or_create(paths.state_db) as store:
        task = store.create_or_reuse_task(
            manifest=manifest,
            dest_root=tmp_path / "downloads",
            requested_revision=None,
            max_connections=8,
            verify_mode="auto",
            include_patterns=[],
            exclude_patterns=[],
        )
    lock = TaskLock(paths.locks_dir, task.id)
    lock.acquire()
    try:
        code, stdout, _, captured = _invoke(
            ["resume", "--task", task.id, "--format", "json"],
            tmp_path,
            capsys,
            sleep_guard=FakeSleepGuard(),
        )
    finally:
        lock.release()
    assert code == 2
    assert captured == {}
    event = _json_events(stdout)[-1]
    assert event["code"] == "TASK_LOCKED"
    assert event["task_id"] == task.id
    assert event["exit_code"] == 2
