from __future__ import annotations

import hashlib
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from hf_downloader.coordinator import DownloadCoordinator
from hf_downloader.errors import DownloaderError
from hf_downloader.files import FileStore
from hf_downloader.http_download import FetchResult, HttpFetcher
from hf_downloader.models import Manifest, ManifestFile, RepoRef, SourceProfile
from hf_downloader.proxy import ProxyResolver
from hf_downloader.sources import SourceManager
from hf_downloader.state import StateStore

DATA_A = b"0123456789abcdefghijklmn"
DATA_B = b"ABCDEFGHIJKLMNOP"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        data = DATA_A if self.path.endswith("a.bin") else DATA_B
        range_header = self.headers.get("Range")
        if range_header:
            start_text, end_text = range_header.removeprefix("bytes=").split("-", 1)
            start = int(start_text)
            end = min(int(end_text) if end_text else len(data) - 1, len(data) - 1)
            body = data[start : end + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format: str, *args) -> None:
        return


def test_coordinator_downloads_verifies_and_finalizes(tmp_path: Path) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    state = StateStore.open_or_create(tmp_path / "state.sqlite3", chunk_size=8)
    manifest = Manifest(
        repo=RepoRef("model", "Org/Model"),
        commit_sha="abc123",
        files=(
            ManifestFile("a.bin", size=len(DATA_A), sha256=hashlib.sha256(DATA_A).hexdigest()),
            ManifestFile("dir/b.bin", size=len(DATA_B)),
        ),
    )
    task = state.create_or_reuse_task(
        manifest=manifest,
        dest_root=tmp_path / "dest",
        requested_revision="main",
        max_connections=2,
        verify_mode="auto",
        include_patterns=(),
        exclude_patterns=(),
    )
    sources = SourceManager(
        [SourceProfile(id="local", resolve_base=base, kind="public_mirror", priority=0)]
    )
    fetcher = HttpFetcher()
    files = FileStore(task.dest_root, task.id, chunk_size=8)
    coordinator = DownloadCoordinator(
        state,
        sources,
        fetcher,
        proxy=ProxyResolver(explicit="none", environ={}),
        chunk_size=8,
    )
    try:
        finished = coordinator.run(task, files=files)
        assert finished.status == "completed"
        assert (tmp_path / "dest" / "a.bin").read_bytes() == DATA_A
        assert (tmp_path / "dest" / "dir" / "b.bin").read_bytes() == DATA_B
        by_path = {file.repo_path: file for file in finished.files}
        assert by_path["a.bin"].verification_level == "sha256"
        assert by_path["dir/b.bin"].verification_level == "size"
        assert finished.bytes_committed == 40
        assert not (tmp_path / "dest" / ".hf-downloader" / "parts" / task.id / "a.bin").exists()
    finally:
        fetcher.close()
        state.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_stop_during_redirect_does_not_become_internal_error(tmp_path: Path) -> None:
    request_entered = threading.Event()
    release_redirect = threading.Event()
    close_finished = threading.Event()

    class ClosingFetcher(HttpFetcher):
        def close(self) -> None:
            try:
                super().close()
            finally:
                close_finished.set()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/final":
            request_entered.set()
            assert release_redirect.wait(5)
            return httpx.Response(302, headers={"Location": "/final"})
        return httpx.Response(
            206,
            headers={"Content-Range": f"bytes 0-7/{len(DATA_A)}", "Content-Length": "8"},
            content=DATA_A[:8],
        )

    state = StateStore.open_or_create(tmp_path / "state.sqlite3", chunk_size=8)
    manifest = Manifest(
        repo=RepoRef("model", "Org/Stop"),
        commit_sha="abc123",
        files=(ManifestFile("a.bin", size=len(DATA_A), sha256=hashlib.sha256(DATA_A).hexdigest()),),
    )
    task = state.create_or_reuse_task(
        manifest=manifest,
        dest_root=tmp_path / "dest",
        requested_revision="main",
        max_connections=1,
        verify_mode="auto",
        include_patterns=(),
        exclude_patterns=(),
    )
    sources = SourceManager([SourceProfile(id="local", resolve_base="https://local.test", priority=0)])
    fetcher = ClosingFetcher(transport=httpx.MockTransport(handler))
    stop_event = threading.Event()
    files = FileStore(task.dest_root, task.id, chunk_size=8)
    coordinator = DownloadCoordinator(
        state,
        sources,
        fetcher,
        proxy=ProxyResolver(explicit="none", environ={}),
        chunk_size=8,
        max_connections=1,
        stop_event=stop_event,
    )
    outcome: dict[str, object] = {}

    def run() -> None:
        try:
            outcome["task"] = coordinator.run(task, files=files)
        except BaseException as exc:
            outcome["error"] = exc

    worker = threading.Thread(target=run)
    worker.start()
    try:
        assert request_entered.wait(2)
        stop_event.set()
        assert close_finished.wait(2)
        release_redirect.set()
        worker.join(8)
        assert not worker.is_alive()
        error = outcome.get("error")
        assert error is None, repr(error)
        finished = outcome["task"]
        assert finished.status == "paused"
        assert state.get_task(task.id).status == "paused"
    finally:
        release_redirect.set()
        worker.join(8)
        fetcher.close()
        state.close()


def test_unknown_size_file_uses_one_sequential_stream_and_no_chunks(tmp_path: Path) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    state = StateStore.open_or_create(tmp_path / "state.sqlite3", chunk_size=8)
    manifest = Manifest(
        repo=RepoRef("model", "Org/Unknown"),
        commit_sha="def456",
        files=(ManifestFile("unknown.bin", size=None),),
    )
    task = state.create_or_reuse_task(
        manifest=manifest,
        dest_root=tmp_path / "dest",
        requested_revision="main",
        max_connections=4,
        verify_mode="auto",
        include_patterns=(),
        exclude_patterns=(),
    )
    sources = SourceManager([SourceProfile(id="local", resolve_base=base, priority=0)])
    fetcher = HttpFetcher()
    files = FileStore(task.dest_root, task.id, chunk_size=8)
    coordinator = DownloadCoordinator(
        state,
        sources,
        fetcher,
        proxy=ProxyResolver(explicit="none", environ={}),
        chunk_size=8,
    )
    try:
        finished = coordinator.run(task, files=files)
        assert finished.status == "completed"
        assert finished.bytes_total is None
        assert finished.progress_percent is None
        assert (tmp_path / "dest" / "unknown.bin").read_bytes() == DATA_B
        file_row = finished.files[0]
        assert file_row.verification_level == "none"
        assert file_row.bytes_committed == len(DATA_B)
        assert state.pending_chunks(task.id) == []
        with state.transaction() as connection:
            assert connection.execute("SELECT COUNT(*) FROM chunk").fetchone()[0] == 0
    finally:
        fetcher.close()
        state.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_unknown_size_interruption_restarts_from_zero_after_state_reopen(tmp_path: Path) -> None:
    db_path = tmp_path / "state.sqlite3"
    state = StateStore.open_or_create(db_path, chunk_size=8)
    manifest = Manifest(
        repo=RepoRef("model", "Org/UnknownRestart"),
        commit_sha="def456",
        files=(ManifestFile("unknown.bin", size=None),),
    )
    task = state.create_or_reuse_task(
        manifest=manifest,
        dest_root=tmp_path / "dest",
        requested_revision="main",
        max_connections=1,
        verify_mode="auto",
        include_patterns=(),
        exclude_patterns=(),
    )
    part_path = Path(task.files[0].part_path)
    sources = SourceManager([SourceProfile(id="local", resolve_base="https://local.test", priority=0)])
    files = FileStore(task.dest_root, task.id, chunk_size=8)
    stop_event = threading.Event()
    entry_sizes: list[int] = []
    calls: list[tuple[int, int | None]] = []

    class InterruptingSequentialFetcher:
        def fetch(self, url, *, offset, length, write, **kwargs):
            calls.append((offset, length))
            entry_sizes.append(part_path.stat().st_size)
            if len(calls) == 1:
                write(DATA_B[:7], 0)
                stop_event.set()
                raise DownloaderError("CONNECTION_RESET", "response interrupted", category="network")
            write(DATA_B, 0)
            return FetchResult(len(DATA_B), 200, False, None)

        def close(self) -> None:
            pass

    fetcher = InterruptingSequentialFetcher()
    coordinator = DownloadCoordinator(
        state,
        sources,
        fetcher,
        proxy=ProxyResolver(explicit="none", environ={}),
        chunk_size=8,
        max_connections=1,
        stop_event=stop_event,
    )
    try:
        paused = coordinator.run(task, files=files)
        assert paused.status == "paused"
        assert part_path.stat().st_size == 7
        state.close()

        state = StateStore.open_or_create(db_path, chunk_size=8)
        resumed = state.get_task(task.id)
        assert resumed is not None
        coordinator = DownloadCoordinator(
            state,
            sources,
            fetcher,
            proxy=ProxyResolver(explicit="none", environ={}),
            chunk_size=8,
            max_connections=1,
        )
        finished = coordinator.run(resumed, files=files)

        assert finished.status == "completed"
        assert calls == [(0, None), (0, None)]
        assert entry_sizes == [0, 0]
        assert (tmp_path / "dest" / "unknown.bin").read_bytes() == DATA_B
        assert finished.files[0].verification_level == "none"
        assert state.pending_chunks(task.id) == []
        with state.transaction() as connection:
            assert connection.execute("SELECT COUNT(*) FROM chunk").fetchone()[0] == 0
    finally:
        fetcher.close()
        state.close()


class ScriptedFetcher:
    def __init__(self, data: bytes, *, fail_first: int = 0, always_fail: bool = False) -> None:
        self.data = data
        self.fail_first = fail_first
        self.always_fail = always_fail
        self.calls = 0

    def fetch(self, url, *, offset, length, expected_size, write, **kwargs):
        self.calls += 1
        if self.always_fail or self.calls <= self.fail_first:
            write(b"X" * length, offset)
        else:
            write(self.data[offset : offset + length], offset)
        return FetchResult(length, 206, True, len(self.data))

    def close(self) -> None:
        pass


def _digest_retry_setup(
    tmp_path: Path,
    fetcher: ScriptedFetcher,
    *,
    extra_data: bytes | None = None,
    selected_files: tuple[ManifestFile, ...] | None = None,
):
    data = b"0123456789abcdef"
    state = StateStore.open_or_create(tmp_path / "state.sqlite3", chunk_size=8)
    manifest_files = [
        ManifestFile("model.bin", size=len(data), sha256=hashlib.sha256(data).hexdigest())
    ]
    if extra_data is not None:
        manifest_files.append(
            ManifestFile(
                "other.bin",
                size=len(extra_data),
                sha256=hashlib.sha256(extra_data).hexdigest(),
            )
        )
    if selected_files is not None:
        manifest_files = list(selected_files)
    manifest = Manifest(
        repo=RepoRef("model", "Org/Checksum"),
        commit_sha="abc123",
        files=tuple(manifest_files),
    )
    task = state.create_or_reuse_task(
        manifest=manifest,
        dest_root=tmp_path / "dest",
        requested_revision="main",
        max_connections=1,
        verify_mode="auto",
        include_patterns=(),
        exclude_patterns=(),
    )
    sources = SourceManager([SourceProfile(id="local", resolve_base="https://local.test", priority=0)])
    files = FileStore(task.dest_root, task.id, chunk_size=8)
    coordinator = DownloadCoordinator(
        state,
        sources,
        fetcher,
        proxy=ProxyResolver(explicit="none", environ={}),
        chunk_size=8,
        max_connections=1,
    )
    return data, state, task, files, coordinator


def test_empty_file_is_finalized_without_a_network_request(tmp_path: Path) -> None:
    empty_digest = hashlib.sha256(b"").hexdigest()
    fetcher = ScriptedFetcher(b"")
    _data, state, task, files, coordinator = _digest_retry_setup(
        tmp_path,
        fetcher,
        selected_files=(ManifestFile("empty.bin", size=0, sha256=empty_digest),),
    )
    try:
        finished = coordinator.run(task, files=files)

        assert finished.status == "completed"
        assert (tmp_path / "dest" / "empty.bin").read_bytes() == b""
        assert finished.files[0].verification_level == "sha256"
        assert fetcher.calls == 0
    finally:
        coordinator.fetcher.close()
        state.close()


class FullResponseFetcher:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.calls = 0

    def fetch(self, url, *, offset, length, expected_size, write, **kwargs):
        self.calls += 1
        write(self.data, 0)
        return FetchResult(len(self.data), 200, False, len(self.data))

    def close(self) -> None:
        pass


def test_full_200_emits_visible_resume_warning(tmp_path: Path) -> None:
    data = b"0123456789abcdef"
    fetcher = FullResponseFetcher(data)
    events: list[dict] = []
    _data, state, task, files, coordinator = _digest_retry_setup(tmp_path, fetcher)
    coordinator.event = lambda event, **fields: events.append({"event": event, **fields})
    try:
        finished = coordinator.run(task, files=files)
        assert finished.status == "completed"
        warnings = [item for item in events if item.get("code") == "RANGE_UNSUPPORTED"]
        assert len(warnings) == 1
        assert warnings[0]["level"] == "warning"
        assert warnings[0]["file_path"] == "model.bin"
        assert "不支持断点续传" in warnings[0]["message"]
        with state.transaction() as connection:
            stored = connection.execute(
                "SELECT code, level FROM task_event WHERE task_id=? AND code='RANGE_UNSUPPORTED'",
                (task.id,),
            ).fetchall()
        assert [tuple(row) for row in stored] == [("RANGE_UNSUPPORTED", "warning")]
    finally:
        coordinator.fetcher.close()
        state.close()


class AbortAfterFullResponseFetcher:
    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()

    def fetch(self, url, *, offset, length, expected_size, write, on_full_response=None, **kwargs):
        if on_full_response is not None:
            on_full_response()
        self.started.set()
        self.release.wait(2)
        raise DownloaderError("CONNECTION_RESET", "response aborted", category="network")

    def close(self) -> None:
        self.release.set()


def test_interrupted_full_response_warns_file_must_restart_from_zero(tmp_path: Path) -> None:
    fetcher = AbortAfterFullResponseFetcher()
    events: list[dict] = []
    _data, state, task, files, coordinator = _digest_retry_setup(tmp_path, fetcher)
    stop = threading.Event()
    coordinator.stop_event = stop
    coordinator.event = lambda event, **fields: events.append({"event": event, **fields})
    outcome: dict[str, object] = {}

    def run() -> None:
        try:
            outcome["task"] = coordinator.run(task, files=files)
        except Exception as exc:  # noqa: BLE001
            outcome["error"] = exc

    thread = threading.Thread(target=run)
    thread.start()
    assert fetcher.started.wait(2)
    stop.set()
    fetcher.release.set()
    thread.join(5)
    assert not thread.is_alive()

    try:
        assert "error" not in outcome
        assert outcome["task"].status == "paused"
        warnings = [item for item in events if item.get("code") == "RANGE_UNSUPPORTED"]
        assert len(warnings) == 1
        assert "下次需从偏移 0 重新下载" in warnings[0]["message"]
    finally:
        coordinator.fetcher.close()
        state.close()


def test_full_response_interruption_warns_after_state_reopen(tmp_path: Path) -> None:
    data = b"0123456789abcdef"
    other_data = DATA_B
    first_fetcher = AbortAfterFullResponseFetcher()
    _data, state, task, files, coordinator = _digest_retry_setup(
        tmp_path, first_fetcher, extra_data=other_data
    )
    stop = threading.Event()
    coordinator.stop_event = stop
    outcome: dict[str, object] = {}

    def run_first() -> None:
        try:
            outcome["task"] = coordinator.run(task, files=files)
        except Exception as exc:  # noqa: BLE001
            outcome["error"] = exc

    thread = threading.Thread(target=run_first)
    thread.start()
    assert first_fetcher.started.wait(5), outcome
    stop.set()
    first_fetcher.release.set()
    thread.join(5)
    assert not thread.is_alive()
    assert "error" not in outcome
    assert outcome["task"].status == "paused"
    first_fetcher.close()
    state.close()

    class RangeFetcher:
        def fetch(self, url, *, offset, length, expected_size, write, **kwargs):
            payload = other_data if url.split("?", 1)[0].endswith("other.bin") else data
            if kwargs.get("probe"):
                return FetchResult(0, 206, True, len(payload))
            assert length is not None
            write(payload[offset : offset + length], offset)
            return FetchResult(length, 206, True, len(payload))

        def close(self) -> None:
            pass

    reopened = StateStore.open_or_create(tmp_path / "state.sqlite3", chunk_size=8)
    reopened_task = reopened.get_task(task.id)
    assert reopened_task is not None
    assert next(file for file in reopened_task.files if file.repo_path == "model.bin").bytes_committed == 0
    events: list[dict] = []
    second_fetcher = RangeFetcher()
    resumed = DownloadCoordinator(
        reopened,
        SourceManager([SourceProfile(id="local", resolve_base="https://local.test", priority=0)]),
        second_fetcher,
        proxy=ProxyResolver(explicit="none", environ={}),
        chunk_size=8,
        max_connections=1,
        event=lambda event, **fields: events.append({"event": event, **fields}),
    )
    try:
        finished = resumed.run(
            reopened_task,
            files=FileStore(reopened_task.dest_root, reopened_task.id, chunk_size=8),
        )
        assert finished.status == "completed"
        warnings = [item for item in events if item.get("code") == "RANGE_UNSUPPORTED"]
        assert len(warnings) == 1
        assert warnings[0]["file_path"] == "model.bin"
        assert "上次全量响应未完成或未提交" in warnings[0]["message"]
        assert "偏移 0" in warnings[0]["message"]
        assert "other.bin" not in warnings[0]["message"]
        assert (tmp_path / "dest" / "other.bin").read_bytes() == other_data
    finally:
        second_fetcher.close()
        reopened.close()


def test_checksum_failure_discards_committed_part_and_retries_once(tmp_path: Path) -> None:
    data = b"0123456789abcdef"
    fetcher = ScriptedFetcher(data, fail_first=2)
    _data, state, task, files, coordinator = _digest_retry_setup(tmp_path, fetcher)
    try:
        finished = coordinator.run(task, files=files)
        assert finished.status == "completed"
        assert (tmp_path / "dest" / "model.bin").read_bytes() == data
        assert fetcher.calls == 4
        with state.transaction() as connection:
            attempts = connection.execute("SELECT verification_attempts FROM file").fetchone()[0]
        assert attempts == 2
    finally:
        coordinator.fetcher.close()
        state.close()


def test_checksum_retry_avoids_the_source_that_supplied_corrupt_bytes(tmp_path: Path) -> None:
    data = b"0123456789abcdef"
    calls: dict[str, int] = {"bad": 0, "good": 0}

    class SourceScopedFetcher:
        def fetch(self, url, *, offset, length, expected_size, write, **kwargs):
            source_id = kwargs["source_id"]
            calls[source_id] += 1
            payload = b"X" * length if source_id == "bad" else data[offset : offset + length]
            write(payload, offset)
            return FetchResult(length, 206, True, len(data))

        def close(self) -> None:
            pass

    fetcher = SourceScopedFetcher()
    _data, state, task, files, coordinator = _digest_retry_setup(tmp_path, fetcher)
    coordinator.sources = SourceManager(
        [
            SourceProfile(id="bad", resolve_base="https://bad.test", priority=-10),
            SourceProfile(id="good", resolve_base="https://good.test", priority=0),
        ]
    )
    try:
        finished = coordinator.run(task, files=files)

        assert finished.status == "completed"
        assert (tmp_path / "dest" / "model.bin").read_bytes() == data
        assert calls == {"bad": 2, "good": 2}
    finally:
        coordinator.fetcher.close()
        state.close()


def test_checksum_retry_excludes_every_source_used_by_failed_generation(
    tmp_path: Path,
) -> None:
    data = b"0123456789abcdef"
    calls: dict[str, int] = {"bad": 0, "good": 0, "fresh": 0}

    class SourceScopedFetcher:
        def fetch(self, url, *, offset, length, expected_size, write, **kwargs):
            source_id = kwargs["source_id"]
            calls[source_id] += 1
            write(data[offset : offset + length], offset)
            return FetchResult(length, 206, True, len(data))

        def close(self) -> None:
            pass

    fetcher = SourceScopedFetcher()
    _data, state, task, files, coordinator = _digest_retry_setup(tmp_path, fetcher)
    files.write_chunk(1, 0, b"X" * 8)
    state.mark_chunk_downloading(1, 0, source_id="bad")
    state.commit_chunk(1, 0, 8, source_id="bad")
    files.write_chunk(1, 8, data[8:])
    state.mark_chunk_downloading(1, 1, source_id="good")
    state.commit_chunk(1, 1, 8, source_id="good")
    coordinator.sources = SourceManager(
        [
            SourceProfile(id="bad", resolve_base="https://bad.test", priority=-10),
            SourceProfile(id="good", resolve_base="https://good.test", priority=0),
            SourceProfile(id="fresh", resolve_base="https://fresh.test", priority=10),
        ]
    )
    try:
        finished = coordinator.run(task, files=files)

        assert finished.status == "completed"
        assert calls == {"bad": 0, "good": 0, "fresh": 2}
    finally:
        coordinator.fetcher.close()
        state.close()


@pytest.mark.parametrize("damage", ["short", "missing", "too_large"])
def test_damaged_part_with_committed_extent_is_reset_and_redownloaded(
    tmp_path: Path, damage: str
) -> None:
    data = b"0123456789abcdef"
    fetcher = ScriptedFetcher(data)
    _data, state, task, files, coordinator = _digest_retry_setup(tmp_path, fetcher)
    try:
        files.write_chunk(1, 0, data[:8])
        state.commit_chunk(1, 0, 8)
        part = files.part_path(1)
        if damage == "short":
            with part.open("r+b") as stream:
                stream.truncate(4)
        elif damage == "missing":
            part.unlink()
        else:
            part.write_bytes(data + b"extra")

        finished = coordinator.run(task, files=files)

        assert finished.status == "completed"
        assert (tmp_path / "dest" / "model.bin").read_bytes() == data
        assert fetcher.calls == 2
        assert state.committed_chunk_extent(1) == 16
    finally:
        coordinator.fetcher.close()
        state.close()


@pytest.mark.parametrize("layout", ["uncommitted_tail", "committed_high_chunk"])
def test_valid_non_prefix_part_layout_is_not_reset(tmp_path: Path, layout: str) -> None:
    data = b"0123456789abcdef"
    fetcher = ScriptedFetcher(data)
    _data, state, task, files, coordinator = _digest_retry_setup(tmp_path, fetcher)
    try:
        files.write_chunk(1, 0, data[:8])
        if layout == "uncommitted_tail":
            state.commit_chunk(1, 0, 8)
            files.write_chunk(1, 8, data[8:12])
        else:
            files.write_chunk(1, 8, data[8:])
            state.commit_chunk(1, 1, 8)

        finished = coordinator.run(task, files=files)

        assert finished.status == "completed"
        assert (tmp_path / "dest" / "model.bin").read_bytes() == data
        assert fetcher.calls == 1
        assert state.committed_chunk_extent(1) == 16
    finally:
        coordinator.fetcher.close()
        state.close()


def test_same_length_corruption_in_committed_part_is_caught_by_final_digest(
    tmp_path: Path,
) -> None:
    data = b"0123456789abcdef"
    fetcher = ScriptedFetcher(data)
    _data, state, task, files, coordinator = _digest_retry_setup(tmp_path, fetcher)
    try:
        files.write_chunk(1, 0, b"XXXXXXXX")
        files.write_chunk(1, 8, data[8:])
        state.commit_chunk(1, 0, 8)
        state.commit_chunk(1, 1, 8)

        finished = coordinator.run(task, files=files)

        assert finished.status == "completed"
        assert (tmp_path / "dest" / "model.bin").read_bytes() == data
        assert fetcher.calls == 2
        with state.transaction() as connection:
            assert connection.execute("SELECT verification_attempts FROM file").fetchone()[0] == 2
    finally:
        coordinator.fetcher.close()
        state.close()


def test_transient_failure_emits_and_persists_retry_event(tmp_path: Path) -> None:
    data = b"0123456789abcdef"

    class RateLimitedOnceFetcher(ScriptedFetcher):
        failed = False

        def fetch(self, *args, **kwargs):
            if not self.failed:
                self.failed = True
                error = DownloaderError(
                    "RATE_LIMITED",
                    "too many requests",
                    category="network",
                    exit_code=5,
                    retryable=True,
                    status_code=429,
                )
                error.retry_after = 0
                raise error
            return super().fetch(*args, **kwargs)

    fetcher = RateLimitedOnceFetcher(data)
    _data, state, task, files, coordinator = _digest_retry_setup(tmp_path, fetcher)
    events: list[tuple[str, dict]] = []

    def emit(name: str, **fields) -> None:
        events.append((name, fields))

    coordinator.event = emit
    try:
        finished = coordinator.run(task, files=files)

        assert finished.status == "completed"
        retries = [fields for name, fields in events if name == "retry"]
        assert len(retries) == 1
        assert retries[0]["code"] == "RATE_LIMITED"
        assert retries[0]["status_code"] == 429
        assert retries[0]["source_id"] == "local"
        assert retries[0]["file_path"] == "model.bin"
        assert retries[0]["attempt"] == 1
        with state.transaction() as connection:
            row = connection.execute(
                "SELECT level, code, source_id, message FROM task_event "
                "WHERE task_id = ? ORDER BY id DESC LIMIT 1",
                (task.id,),
            ).fetchone()
        assert tuple(row) == ("warning", "RATE_LIMITED", "local", "too many requests")
    finally:
        coordinator.fetcher.close()
        state.close()


def test_unknown_orphan_part_is_not_adopted_or_deleted(tmp_path: Path) -> None:
    data = b"0123456789abcdef"
    fetcher = ScriptedFetcher(data)
    _data, state, task, files, coordinator = _digest_retry_setup(tmp_path, fetcher)
    orphan = files.part_path(999)
    try:
        files.create_part(999)
        orphan.write_bytes(b"unrelated orphan")

        finished = coordinator.run(task, files=files)

        assert finished.status == "completed"
        assert orphan.read_bytes() == b"unrelated orphan"
        assert not files.final_path("999.part").exists()
    finally:
        coordinator.fetcher.close()
        state.close()


def test_full_verification_of_completed_task_does_not_overwrite_bad_final(
    tmp_path: Path,
) -> None:
    data = b"0123456789abcdef"
    fetcher = ScriptedFetcher(data)
    _data, state, task, files, coordinator = _digest_retry_setup(tmp_path, fetcher)
    try:
        completed = coordinator.run(task, files=files)
        final = files.final_path("model.bin")
        with final.open("r+b") as stream:
            stream.seek(0)
            stream.write(b"X")
        before = final.read_bytes()
        full_task = state.create_or_reuse_task(
            manifest=completed.manifest,
            dest_root=tmp_path / "dest",
            requested_revision="main",
            max_connections=1,
            verify_mode="full",
            include_patterns=(),
            exclude_patterns=(),
            allow_verify_change=True,
        )

        with pytest.raises(DownloaderError) as caught:
            coordinator.run(full_task, files=files)

        assert caught.value.code == "FINAL_FILE_CONFLICT"
        assert caught.value.exit_code == 6
        assert final.read_bytes() == before
        assert fetcher.calls == 2
    finally:
        coordinator.fetcher.close()
        state.close()


def test_next_resume_gets_a_fresh_checksum_retry_opportunity(tmp_path: Path) -> None:
    data = b"0123456789abcdef"
    fetcher = ScriptedFetcher(data, always_fail=True)
    _data, state, task, files, coordinator = _digest_retry_setup(tmp_path, fetcher)
    try:
        with pytest.raises(DownloaderError):
            coordinator.run(task, files=files)
        assert fetcher.calls == 4

        fetcher.always_fail = False
        resumed = state.get_task(task.id)
        finished = coordinator.run(resumed, files=files)

        assert finished.status == "completed"
        assert (tmp_path / "dest" / "model.bin").read_bytes() == data
        assert fetcher.calls == 6
        with state.transaction() as connection:
            attempts = connection.execute(
                "SELECT verification_attempts FROM file"
            ).fetchone()[0]
        assert attempts == 4
    finally:
        coordinator.fetcher.close()
        state.close()


def test_second_checksum_failure_is_terminal_and_does_not_rename(tmp_path: Path) -> None:
    data = b"0123456789abcdef"
    fetcher = ScriptedFetcher(data, always_fail=True)
    _data, state, task, files, coordinator = _digest_retry_setup(tmp_path, fetcher)
    try:
        with pytest.raises(DownloaderError) as caught:
            coordinator.run(task, files=files)
        assert caught.value.code == "CHECKSUM_MISMATCH"
        assert caught.value.exit_code == 6
        assert fetcher.calls == 4
        latest = state.get_task(task.id)
        assert latest.status == "failed_terminal"
        assert latest.last_error_code == "CHECKSUM_MISMATCH"
        with state.transaction() as connection:
            attempts = connection.execute("SELECT verification_attempts FROM file").fetchone()[0]
        assert attempts == 2
        assert not files.final_path("model.bin").exists()
        assert files.part_path(1).exists()
    finally:
        coordinator.fetcher.close()
        state.close()
