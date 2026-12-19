from __future__ import annotations

import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from hf_downloader.errors import DownloaderError, ErrorCategory
from hf_downloader.http_download import FetchResult
from hf_downloader.models import Manifest, ManifestFile, RepoRef, SourceProfile
from hf_downloader.scheduler import ChunkScheduler
from hf_downloader.sources import HealthKey, SourceManager
from hf_downloader.state import StateStore


def make_task(tmp_path: Path, *, chunk_size: int = 8):
    state = StateStore.open_or_create(tmp_path / "state.sqlite3", chunk_size=chunk_size)
    manifest = Manifest(
        repo=RepoRef("model", "Org/Model"),
        commit_sha="abc123",
        files=(
            ManifestFile("a.bin", size=24),
            ManifestFile("b.bin", size=16),
        ),
    )
    task = state.create_or_reuse_task(
        manifest=manifest,
        dest_root=tmp_path / "dest",
        requested_revision="main",
        max_connections=2,
        verify_mode="none",
        include_patterns=(),
        exclude_patterns=(),
    )
    return state, task


def source_manager() -> SourceManager:
    return SourceManager([SourceProfile(id="official", resolve_base="https://example.test", kind="official")])


def test_scheduler_enforces_global_connections_and_commits_each_chunk(tmp_path: Path) -> None:
    state, task = make_task(tmp_path)
    active = 0
    maximum = 0
    lock = threading.Lock()

    def perform(chunk, source):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
        time.sleep(0.02)
        with lock:
            active -= 1
        return FetchResult(chunk.length_bytes, 206, True, 40)

    try:
        scheduler = ChunkScheduler(
            state,
            source_manager(),
            max_connections=2,
            perform=perform,
            sleep=lambda _seconds: None,
        )
        result = scheduler.run(task)
        refreshed = state.get_task(task.id)
        assert result.interrupted is False
        assert maximum == 2
        assert refreshed is not None
        assert refreshed.bytes_committed == 40
        assert state.pending_chunks(task.id) == []
    finally:
        state.close()


def test_scheduler_cools_failed_source_and_fails_over(tmp_path: Path) -> None:
    state, task = make_task(tmp_path)
    manager = SourceManager(
        [
            SourceProfile(id="official", resolve_base="https://one.test", kind="official", priority=0),
            SourceProfile(id="mirror", resolve_base="https://two.test", kind="public_mirror", priority=10),
        ]
    )
    calls: list[str] = []

    def perform(chunk, source):
        calls.append(source.id)
        if source.id == "official":
            raise DownloaderError(
                "NETWORK_IO",
                "connection failed",
                category=ErrorCategory.NETWORK,
                source_id=source.id,
            )
        return FetchResult(chunk.length_bytes, 206, True, 40)

    try:
        scheduler = ChunkScheduler(
            state,
            manager,
            max_connections=1,
            perform=perform,
            sleep=lambda _seconds: None,
        )
        result = scheduler.run(task)
        assert result.errors == {}
        assert calls[:3] == ["official", "official", "mirror"]
        assert state.get_task(task.id).bytes_committed == 40
    finally:
        state.close()


def test_anonymous_auth_rejection_is_cooled_and_fails_over(tmp_path: Path) -> None:
    state, task = make_task(tmp_path)
    manager = SourceManager(
        [
            SourceProfile(id="mirror", resolve_base="https://mirror.test", kind="public_mirror", priority=0),
            SourceProfile(id="official", resolve_base="https://official.test", kind="official", priority=10),
        ]
    )
    calls: list[str] = []

    def perform(chunk, source):
        calls.append(source.id)
        if source.id == "mirror":
            raise DownloaderError(
                "AUTH_FORBIDDEN",
                "anonymous access denied",
                category=ErrorCategory.AUTH,
                source_id=source.id,
                status_code=403,
            )
        return FetchResult(chunk.length_bytes, 206, True, 40)

    try:
        result = ChunkScheduler(
            state,
            manager,
            max_connections=1,
            perform=perform,
            sleep=lambda _seconds: None,
        ).run(task)
        assert result.fatal_error is None
        assert result.errors == {}
        assert set(calls) == {"mirror", "official"}
        assert state.get_task(task.id).bytes_committed == 40
        health = manager.health(HealthKey("mirror", "direct"))
        assert health.cooldown_reason == "auth"
        assert manager.recovery_limit(HealthKey("mirror", "direct")) == 1
    finally:
        state.close()


def test_official_auth_error_is_fatal_without_trying_mirror(tmp_path: Path) -> None:
    state, task = make_task(tmp_path)
    manager = SourceManager(
        [
            SourceProfile(id="official", resolve_base="https://official.test", kind="official", priority=0),
            SourceProfile(id="mirror", resolve_base="https://mirror.test", kind="public_mirror", priority=10),
        ]
    )
    calls: list[str] = []

    def perform(chunk, source):
        calls.append(source.id)
        raise DownloaderError(
            "AUTH_REQUIRED",
            "token rejected",
            category=ErrorCategory.AUTH,
            source_id=source.id,
            status_code=401,
        )

    try:
        result = ChunkScheduler(
            state,
            manager,
            max_connections=1,
            perform=perform,
            sleep=lambda _seconds: None,
        ).run(task)
        assert isinstance(result.fatal_error, DownloaderError)
        assert result.fatal_error.code == "AUTH_REQUIRED"
        assert calls == ["official"]
    finally:
        state.close()


@pytest.mark.parametrize(
    ("mirror_rate", "expected_source"),
    [(149.0, "official"), (150.0, "mirror")],
    ids=["below-1.5x", "at-1.5x"],
)
def test_throughput_preference_switch_requires_1_5x_for_fresh_chunks(
    tmp_path: Path, mirror_rate: float, expected_source: str
) -> None:
    state, task = make_task(tmp_path)
    manager = SourceManager(
        [
            SourceProfile(id="official", resolve_base="https://one.test", kind="official", priority=0),
            SourceProfile(id="mirror", resolve_base="https://two.test", kind="public_mirror", priority=10),
        ]
    )
    manager.record_success(HealthKey("official", "direct"), bytes_per_second=100)
    manager.record_success(HealthKey("mirror", "direct"), bytes_per_second=mirror_rate)
    calls: list[str] = []

    def perform(chunk, source):
        calls.append(source.id)
        return FetchResult(chunk.length_bytes, 206, True, 40)

    try:
        result = ChunkScheduler(
            state,
            manager,
            max_connections=1,
            perform=perform,
            sleep=lambda _seconds: None,
        ).run(task)
        assert result.fatal_error is None
        assert calls
        assert set(calls) == {expected_source}
    finally:
        state.close()


def test_filesystem_failure_is_fatal_without_penalizing_source_health(tmp_path: Path) -> None:
    state, task = make_task(tmp_path)
    manager = source_manager()

    def perform(chunk, source):
        raise DownloaderError(
            "DISK_FULL",
            "no space left",
            category=ErrorCategory.FILESYSTEM,
            exit_code=4,
            retryable=True,
        )

    try:
        result = ChunkScheduler(
            state,
            manager,
            max_connections=1,
            perform=perform,
            sleep=lambda _seconds: None,
        ).run(task)

        assert result.fatal_error is not None
        assert result.fatal_error.code == "DISK_FULL"
        health = manager.health(HealthKey("official", "direct"))
        assert health.consecutive_failures == 0
        assert health.cooldown_reason is None
    finally:
        state.close()


def test_filesystem_fatal_does_not_cancel_or_replace_active_requests(tmp_path: Path) -> None:
    state, task = make_task(tmp_path)
    started = threading.Event()
    release = threading.Event()
    cancelled: list[None] = []
    attempted: list[tuple[int, int]] = []

    def perform(chunk, source):
        attempted.append((chunk.file_id, chunk.chunk_index))
        if chunk.file_id == 1 and chunk.chunk_index == 0:
            raise DownloaderError(
                "IO_ERROR",
                "write failed",
                category=ErrorCategory.FILESYSTEM,
                exit_code=4,
            )
        if chunk.file_id == 2 and chunk.chunk_index == 0:
            started.set()
            assert release.wait(2)
        return FetchResult(chunk.length_bytes, 206, True, 40)

    def cancel() -> None:
        cancelled.append(None)

    try:
        timer = threading.Timer(0.2, release.set)
        timer.start()
        result = ChunkScheduler(
            state,
            source_manager(),
            max_connections=2,
            perform=perform,
            sleep=lambda _seconds: None,
            cancel_requests=cancel,
        ).run(task)
        timer.join()

        assert started.is_set()
        assert result.fatal_error is not None
        assert result.fatal_error.code == "IO_ERROR"
        assert cancelled == []
        assert len(attempted) == 2
        assert state.committed_chunk_extent(2) == 8
        assert any(
            chunk.file_id == 1 and chunk.chunk_index == 0
            for chunk in state.pending_chunks(task.id)
        )
    finally:
        release.set()
        state.close()


def test_rate_limited_attempt_honors_retry_after_before_backoff(tmp_path: Path) -> None:
    state, task = make_task(tmp_path)
    attempts = 0
    sleeps: list[float] = []

    def perform(chunk, source):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            error = DownloaderError(
                "RATE_LIMITED",
                "rate limited",
                category=ErrorCategory.NETWORK,
                retryable=True,
                status_code=429,
            )
            error.retry_after = 13.0
            raise error
        return FetchResult(chunk.length_bytes, 206, True, 40)

    try:
        scheduler = ChunkScheduler(
            state,
            source_manager(),
            max_connections=1,
            perform=perform,
            sleep=sleeps.append,
        )
        result = scheduler.run(task)
        assert result.errors == {}
        assert sleeps == [13.0]
        assert state.get_task(task.id).bytes_committed == 40
    finally:
        state.close()


def test_unexpected_worker_exception_is_fatal_without_retry(tmp_path: Path) -> None:
    state, task = make_task(tmp_path)
    attempts = 0
    sleeps: list[float] = []

    def perform(chunk, source):
        nonlocal attempts
        attempts += 1
        raise TypeError("programming bug")

    try:
        scheduler = ChunkScheduler(
            state,
            source_manager(),
            max_connections=1,
            perform=perform,
            sleep=sleeps.append,
        )
        result = scheduler.run(task)
        assert attempts == 1
        assert sleeps == []
        assert isinstance(result.fatal_error, TypeError)
    finally:
        state.close()


def test_scheduler_refills_a_connection_as_soon_as_one_chunk_finishes(tmp_path: Path) -> None:
    state, task = make_task(tmp_path)
    first_started = threading.Event()
    release_first = threading.Event()
    third_started = threading.Event()
    first_chunk = True
    lock = threading.Lock()

    def perform(chunk, source):
        nonlocal first_chunk
        with lock:
            is_first = first_chunk
            first_chunk = False
        if is_first:
            first_started.set()
            if not release_first.wait(2):
                raise TimeoutError("test did not release the blocked first request")
        elif chunk.chunk_index == 1:
            third_started.set()
        return FetchResult(chunk.length_bytes, 206, True, 40)

    worker: threading.Thread | None = None
    worker_errors: list[BaseException] = []

    def run_scheduler() -> None:
        try:
            scheduler.run(task)
        except BaseException as exc:
            worker_errors.append(exc)

    try:
        scheduler = ChunkScheduler(
            state,
            source_manager(),
            max_connections=2,
            perform=perform,
            sleep=lambda _seconds: None,
        )
        worker = threading.Thread(target=run_scheduler)
        worker.start()
        assert first_started.wait(1)
        assert third_started.wait(1), f"third chunk did not start: {worker_errors!r}"
        release_first.set()
        worker.join(5)
        assert not worker.is_alive()
        assert state.get_task(task.id).bytes_committed == 40
    finally:
        release_first.set()
        if worker is not None:
            worker.join(5)
        state.close()


def test_explicit_source_is_the_only_source_used(tmp_path: Path) -> None:
    state, task = make_task(tmp_path)
    manager = SourceManager(
        [
            SourceProfile(id="official", resolve_base="https://one.test", kind="official", priority=0),
            SourceProfile(id="mirror", resolve_base="https://two.test", kind="public_mirror", priority=10),
        ]
    )
    calls: list[str] = []

    def perform(chunk, source):
        calls.append(source.id)
        return FetchResult(chunk.length_bytes, 206, True, 40)

    try:
        scheduler = ChunkScheduler(
            state,
            manager,
            max_connections=1,
            perform=perform,
            sleep=lambda _seconds: None,
            source_id="mirror",
        )
        result = scheduler.run(task)
        assert result.errors == {}
        assert set(calls) == {"mirror"}
    finally:
        state.close()


@pytest.mark.parametrize("resume_source", ["auto", "good"])
def test_explicit_source_failure_does_not_switch_but_resume_override_can(
    tmp_path: Path, resume_source: str
) -> None:
    state, task = make_task(tmp_path)
    manager = SourceManager(
        [
            SourceProfile(id="bad", resolve_base="https://bad.test", priority=0),
            SourceProfile(id="good", resolve_base="https://good.test", priority=10),
        ]
    )
    bad_calls: list[int] = []
    good_calls: list[int] = []

    def fail_bad(chunk, source):
        bad_calls.append(chunk.chunk_index)
        raise DownloaderError(
            "SOURCE_UNAVAILABLE",
            "bad source unavailable",
            category=ErrorCategory.NETWORK,
            exit_code=5,
            retryable=True,
        )

    def succeed(chunk, source):
        good_calls.append(chunk.chunk_index)
        return FetchResult(chunk.length_bytes, 206, True, 40)

    try:
        with pytest.raises(DownloaderError) as caught:
            ChunkScheduler(
                state,
                manager,
                max_connections=1,
                perform=fail_bad,
                sleep=lambda _seconds: None,
                source_id="bad",
            ).run(task)
        assert caught.value.code == "SOURCE_UNAVAILABLE"
        assert caught.value.exit_code == 5
        assert bad_calls
        assert good_calls == []
        assert state.get_task(task.id).bytes_committed == 0

        result = ChunkScheduler(
            state,
            manager,
            max_connections=1,
            perform=succeed,
            sleep=lambda _seconds: None,
            source_id=resume_source,
        ).run(state.get_task(task.id))

        assert result.fatal_error is None
        assert len(good_calls) == 5
        assert state.get_task(task.id).bytes_committed == 40
    finally:
        state.close()


def test_file_not_found_on_one_source_fails_over_without_repeating_it(tmp_path: Path) -> None:
    state, task = make_task(tmp_path)
    manager = SourceManager(
        [
            SourceProfile(id="bad", resolve_base="https://bad.test", priority=0),
            SourceProfile(id="good", resolve_base="https://good.test", priority=10),
        ]
    )
    missing_calls: list[tuple[str, int]] = []

    def perform(chunk, source):
        if source.id == "bad":
            missing_calls.append((chunk.repo_path, chunk.chunk_index))
            raise DownloaderError(
                "FILE_NOT_FOUND",
                "missing at source",
                category=ErrorCategory.NETWORK,
                exit_code=5,
                retryable=False,
            )
        return FetchResult(chunk.length_bytes, 206, True, 40, source.id)

    try:
        scheduler = ChunkScheduler(
            state, manager, max_connections=1, perform=perform, sleep=lambda _: None
        )
        result = scheduler.run(task)
        assert result.errors == {}
        assert len(missing_calls) == 2  # once per file, not once per chunk
        assert state.get_task(task.id).bytes_committed == 40
    finally:
        state.close()


def test_terminal_error_on_one_file_does_not_block_other_files(tmp_path: Path) -> None:
    state, task = make_task(tmp_path)

    def perform(chunk, source):
        if chunk.repo_path == "a.bin":
            raise DownloaderError(
                "FILE_NOT_FOUND",
                "missing everywhere",
                category=ErrorCategory.NETWORK,
                exit_code=5,
                retryable=False,
            )
        return FetchResult(chunk.length_bytes, 206, True, 40)

    try:
        scheduler = ChunkScheduler(
            state, source_manager(), max_connections=2, perform=perform, sleep=lambda _: None
        )
        result = scheduler.run(task)
        latest = state.get_task(task.id)
        by_path = {file.repo_path: file for file in latest.files}
        assert set(result.errors) == {by_path["a.bin"].file_id}
        assert state.all_chunks_committed(by_path["b.bin"].file_id)
        assert by_path["b.bin"].bytes_committed == 16
        assert by_path["a.bin"].bytes_committed == 0
    finally:
        state.close()


def test_excluded_source_waits_when_preferred_source_is_temporarily_busy(tmp_path: Path) -> None:
    state, task = make_task(tmp_path)
    manager = SourceManager(
        [
            SourceProfile(
                id="good",
                resolve_base="https://good.test",
                priority=-10,
                max_connections=1,
            ),
            SourceProfile(id="bad", resolve_base="https://bad.test", priority=0),
        ]
    )
    first_started = threading.Event()
    release_first = threading.Event()
    bad_called = threading.Event()
    calls: list[str] = []
    lock = threading.Lock()

    def perform(chunk, source):
        with lock:
            calls.append(source.id)
        if source.id == "bad":
            bad_called.set()
        elif not first_started.is_set():
            first_started.set()
            assert release_first.wait(timeout=5)
        return FetchResult(chunk.length_bytes, 206, True, 40)

    file_ids = {file.file_id for file in state.get_task(task.id).files}
    scheduler = ChunkScheduler(
        state,
        manager,
        max_connections=2,
        perform=perform,
        sleep=lambda _seconds: None,
        excluded_sources={file_id: {"bad"} for file_id in file_ids},
    )
    outcome: dict[str, object] = {}

    def run_scheduler() -> None:
        try:
            outcome["result"] = scheduler.run(task)
        except Exception as exc:  # pragma: no cover - surfaced in the main test
            outcome["error"] = exc

    thread = threading.Thread(target=run_scheduler)
    thread.start()
    try:
        assert first_started.wait(timeout=2)
        assert not bad_called.wait(timeout=0.3), "excluded source was used while good was busy"
    finally:
        release_first.set()
        thread.join(timeout=5)

    try:
        assert not thread.is_alive()
        assert "error" not in outcome, outcome.get("error")
        result = outcome["result"]
        assert result.errors == {}
        assert "bad" not in calls
        assert state.pending_chunks(task.id) == []
    finally:
        state.close()


def test_all_slow_sources_prefer_best_recent_throughput_without_1_5x_gate(tmp_path: Path) -> None:
    state, task = make_task(tmp_path)
    manager = SourceManager(
        [
            SourceProfile(id="official", resolve_base="https://official.test", priority=0),
            SourceProfile(id="mirror", resolve_base="https://mirror.test", priority=1),
        ]
    )
    official = HealthKey("official", "direct")
    mirror = HealthKey("mirror", "direct")
    manager.record_success(official, bytes_per_second=100)
    manager.record_success(mirror, bytes_per_second=120)
    manager.health(official).consecutive_slow = 1
    manager.health(mirror).consecutive_slow = 1
    chunk = state.pending_chunks(task.id)[0]
    chunk = replace(chunk, last_source_id="official")
    scheduler = ChunkScheduler(state, manager, max_connections=1, perform=lambda *_: None)
    candidates = [(profile, "direct") for profile in manager.candidates(include_cooling=True)]
    try:
        selected, _route = scheduler._preferred_candidate(chunk, candidates)
        assert selected.id == "mirror"
    finally:
        state.close()


def test_source_recovery_starts_with_one_probe_instead_of_restoring_all_connections(tmp_path: Path) -> None:
    state, task = make_task(tmp_path)
    manager = source_manager()
    key = HealthKey("official", "direct")
    manager.record_failure(key)
    manager.record_failure(key)

    first_started = threading.Event()
    second_started = threading.Event()
    release_first = threading.Event()
    calls = 0
    outcome = {}

    def perform(chunk, source):
        nonlocal calls
        calls += 1
        if calls == 1:
            first_started.set()
            assert release_first.wait(5)
        elif calls == 2:
            second_started.set()
        return FetchResult(chunk.length_bytes, 206, True, 40)

    def run_scheduler():
        try:
            outcome["result"] = ChunkScheduler(
                state,
                manager,
                max_connections=4,
                perform=perform,
                sleep=lambda _seconds: None,
            ).run(task)
        except BaseException as exc:
            outcome["error"] = exc

    worker = threading.Thread(target=run_scheduler, daemon=True)
    try:
        worker.start()
        assert first_started.wait(5)
        try:
            assert second_started.wait(0.2) is False
        finally:
            release_first.set()
        worker.join(5)
        assert worker.is_alive() is False
        if "error" in outcome:
            raise outcome["error"]
        assert outcome["result"].fatal_error is None
        assert state.get_task(task.id).bytes_committed == 40
    finally:
        release_first.set()
        worker.join(5)
        state.close()


def test_cooldown_does_not_cancel_or_requeue_healthy_active_requests(tmp_path: Path) -> None:
    state, task = make_task(tmp_path)
    manager = source_manager()
    key = HealthKey("official", "direct")
    release = threading.Event()
    cancelled: list[None] = []
    attempted: list[tuple[int, int]] = []

    def perform(chunk, source):
        attempted.append((chunk.file_id, chunk.chunk_index))
        if chunk.file_id == 1 and chunk.chunk_index == 0:
            manager.record_slow(key, bytes_per_second=1024, completed_chunks=0)
            manager.record_slow(key, bytes_per_second=1024, completed_chunks=0)
            assert manager.is_cooling(key)
            assert release.wait(2)
        return FetchResult(chunk.length_bytes, 206, True, 40)

    try:
        timer = threading.Timer(0.1, release.set)
        timer.start()
        result = ChunkScheduler(
            state,
            manager,
            max_connections=2,
            perform=perform,
            sleep=lambda _seconds: None,
            cancel_requests=lambda: cancelled.append(None),
        ).run(task)
        timer.join()

        assert result.fatal_error is None
        assert result.interrupted is False
        assert cancelled == []
        assert len(attempted) == 5
        assert state.get_task(task.id).bytes_committed == 40
    finally:
        release.set()
        state.close()


def test_scheduler_evaluates_low_speed_windows_with_active_proxy_routes(tmp_path: Path) -> None:
    state, task = make_task(tmp_path)
    manager = source_manager()
    observed: list[set[HealthKey]] = []
    active_observed = threading.Event()
    original_evaluate = manager.evaluate_slow_windows

    def capture(active_keys: set[HealthKey]) -> None:
        if active_keys:
            observed.append(set(active_keys))
            active_observed.set()
        original_evaluate(active_keys)

    manager.evaluate_slow_windows = capture  # type: ignore[method-assign]

    def perform(chunk, source):
        if not active_observed.wait(2):
            raise TimeoutError("scheduler did not evaluate the active source window")
        return FetchResult(chunk.length_bytes, 206, True, 40)

    try:
        scheduler = ChunkScheduler(
            state,
            manager,
            max_connections=1,
            perform=perform,
            sleep=lambda _seconds: None,
            route_resolver=lambda _chunk, _source: "http://proxy.example.test:8080",
        )
        result = scheduler.run(task)
        assert result.errors == {}
        assert {HealthKey("official", "http://proxy.example.test:8080")} in observed
    finally:
        state.close()


def test_ten_failed_rounds_without_any_byte_progress_abort(tmp_path: Path) -> None:
    state, task = make_task(tmp_path)
    manager = source_manager()
    attempts = 0

    def perform(chunk, source):
        nonlocal attempts
        attempts += 1
        raise DownloaderError(
            "NETWORK_IO",
            "connection failed",
            category=ErrorCategory.NETWORK,
            exit_code=5,
            retryable=True,
        )

    try:
        scheduler = ChunkScheduler(
            state,
            manager,
            max_connections=1,
            perform=perform,
            sleep=lambda _seconds: None,
        )
        with pytest.raises(DownloaderError) as exc_info:
            scheduler.run(task)
        assert exc_info.value.code == "NETWORK_IO"
        assert attempts == 10
    finally:
        state.close()


def test_received_bytes_reset_no_progress_rounds_even_without_committed_chunk(tmp_path: Path) -> None:
    state, task = make_task(tmp_path)
    manager = source_manager()
    attempts = 0

    def perform(chunk, source):
        nonlocal attempts
        if chunk.chunk_index == 0 and chunk.repo_path == "a.bin":
            attempts += 1
            if attempts < 20:
                if attempts == 10:
                    manager.record_bytes(HealthKey(source.id, "direct"), 1024)
                raise DownloaderError(
                    "NETWORK_IO",
                    "connection reset after partial response",
                    category=ErrorCategory.NETWORK,
                    exit_code=5,
                    retryable=True,
                )
        return FetchResult(chunk.length_bytes, 206, True, 40)

    try:
        scheduler = ChunkScheduler(
            state,
            manager,
            max_connections=1,
            perform=perform,
            sleep=lambda _seconds: None,
        )
        result = scheduler.run(task)
        assert result.fatal_error is None
        assert result.errors == {}
        assert state.get_task(task.id).bytes_committed == 40
        assert attempts == 20
    finally:
        state.close()


def test_full_200_response_commits_all_chunks_without_more_requests(tmp_path: Path) -> None:
    state, task = make_task(tmp_path)
    calls: list[tuple[str, int]] = []

    def perform(chunk, source):
        calls.append((chunk.repo_path, chunk.chunk_index))
        if chunk.repo_path == "a.bin" and chunk.chunk_index == 0:
            return FetchResult(24, 200, False, 24)
        return FetchResult(chunk.length_bytes, 206, True, 40)

    try:
        scheduler = ChunkScheduler(
            state,
            source_manager(),
            max_connections=2,
            perform=perform,
            sleep=lambda _seconds: None,
        )
        result = scheduler.run(task)
        assert result.errors == {}
        assert [call for call in calls if call[0] == "a.bin"] == [("a.bin", 0)]
        a_file = next(file for file in state.get_task(task.id).files if file.repo_path == "a.bin")
        assert state.all_chunks_committed(a_file.file_id)
        assert state.get_task(task.id).bytes_committed == 40
    finally:
        state.close()
