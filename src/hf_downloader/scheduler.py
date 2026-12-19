from __future__ import annotations

import threading
import time
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field

from .errors import DownloaderError, ErrorCategory
from .http_download import FetchResult, RetryPolicy
from .models import SourceProfile, TaskSnapshot
from .sources import HealthKey, SourceManager
from .state import ChunkRecord, StateStore

PerformChunk = Callable[[ChunkRecord, SourceProfile], FetchResult]
RouteResolver = Callable[[ChunkRecord, SourceProfile], str]
CancelRequests = Callable[[], None]
MAX_NO_PROGRESS_ROUNDS = 10
STOP_DRAIN_SECONDS = 5.0
SOURCE_SPECIFIC_ERRORS = {
    "FILE_NOT_FOUND",
    "CONTENT_RANGE_INVALID",
    "INVALID_CONTENT_RANGE",
    "RANGE_UNSUPPORTED",
    "HTTP_UNEXPECTED_STATUS",
}


@dataclass(slots=True)
class SchedulerResult:
    interrupted: bool = False
    errors: dict[int, Exception] = field(default_factory=dict)
    sequential_completed: set[int] = field(default_factory=set)
    full_response_sources: dict[int, str] = field(default_factory=dict)
    fatal_error: Exception | None = None


@dataclass(slots=True)
class _Attempt:
    chunk: ChunkRecord
    source: SourceProfile
    started_at: float
    route: str


class ChunkScheduler:
    def __init__(
        self,
        state: StateStore,
        sources: SourceManager,
        *,
        max_connections: int,
        perform: PerformChunk,
        stop_event: threading.Event | None = None,
        sleep: Callable[[float], None] | None = None,
        source_id: str = "auto",
        route_resolver: RouteResolver | None = None,
        cancel_requests: CancelRequests | None = None,
        event: Callable[..., None] | None = None,
        excluded_sources: dict[int, set[str]] | None = None,
    ) -> None:
        self.state = state
        self.sources = sources
        self.max_connections = max_connections
        self.perform = perform
        self.stop_event = stop_event or threading.Event()
        self.sleep = sleep
        self.source_id = source_id
        self.route_resolver = route_resolver
        self.cancel_requests = cancel_requests
        self.event = event
        self.excluded_sources = excluded_sources or {}
        self.retry_policy = RetryPolicy()

    def run(self, task: TaskSnapshot) -> SchedulerResult:
        result = SchedulerResult()
        blocked_files: set[int] = set()
        range_confirmed: set[int] = set()
        sequential_active: set[int] = set()
        sequential_done: set[int] = set()
        missing_by_file: dict[int, dict[str, Exception]] = defaultdict(dict)
        rejected_sources: set[str] = set()
        chunk_errors: dict[tuple[int, int], Exception] = {}
        no_progress_rounds = 0
        last_received_bytes = self.sources.total_received_bytes
        last_error: Exception | None = None
        round_failures = 0
        round_committed = 0
        stop_deadline: float | None = None
        cancel_requests_called = False

        pool = ThreadPoolExecutor(max_workers=self.max_connections, thread_name_prefix="hf-download")
        active: dict[Future[tuple[FetchResult, float]], _Attempt] = {}

        def rebuild_errors() -> None:
            by_file: dict[int, Exception] = {}
            for (file_id, _chunk_index), error in chunk_errors.items():
                by_file[file_id] = error
            result.errors = by_file

        def finish_future(future: Future[tuple[FetchResult, float]], attempt: _Attempt) -> None:
            nonlocal last_error, round_failures, round_committed
            chunk = attempt.chunk
            source = attempt.source
            try:
                response, elapsed = future.result()
            except Exception as exc:
                round_failures += 1
                last_error = exc
                route = attempt.route
                error_code = exc.code if isinstance(exc, DownloaderError) else None
                anonymous_auth = (
                    isinstance(exc, DownloaderError)
                    and exc.category == ErrorCategory.AUTH
                    and source.auth_policy == "anonymous"
                )
                if anonymous_auth:
                    rejected_sources.add(source.id)
                    self.sources.cooldown(HealthKey(source.id, route), "auth")
                elif not isinstance(exc, DownloaderError) or (
                    exc.category != ErrorCategory.FILESYSTEM
                    and (
                        exc.retryable
                        or exc.status_code in {408, 429}
                        or (exc.status_code or 0) >= 500
                    )
                ):
                    self.sources.record_failure(HealthKey(source.id, route))
                if not anonymous_auth:
                    chunk_errors[(chunk.file_id, chunk.chunk_index)] = exc
                if chunk.sequential:
                    self.state.mark_sequential_failed(
                        chunk.file_id, source_id=source.id, error_code=error_code
                    )
                    sequential_active.discard(chunk.file_id)
                else:
                    self.state.mark_chunk_failed(
                        chunk.file_id, chunk.chunk_index, source_id=source.id
                    )

                if (
                    isinstance(exc, DownloaderError)
                    and exc.category != ErrorCategory.FILESYSTEM
                    and not self.stop_event.is_set()
                    and result.fatal_error is None
                    and (
                        exc.retryable
                        or exc.status_code in {408, 429}
                        or (exc.status_code or 0) >= 500
                    )
                ):
                    code = error_code or "DOWNLOAD_RETRY"
                    message = str(exc)
                    self.state.add_event(
                        task.id, "warning", code, source_id=source.id, message=message
                    )
                    if self.event is not None:
                        self.event(
                            "retry",
                            task_id=task.id,
                            code=code,
                            message=message,
                            source_id=source.id,
                            file_path=chunk.repo_path,
                            attempt=chunk.attempts + 1,
                            status_code=exc.status_code,
                            retry_after=getattr(exc, "retry_after", None),
                        )

                if not isinstance(exc, DownloaderError):
                    if not self.stop_event.is_set():
                        result.fatal_error = exc
                    return

                if isinstance(exc, DownloaderError):
                    if exc.category == ErrorCategory.FILESYSTEM or (
                        exc.category == ErrorCategory.AUTH and not anonymous_auth
                    ):
                        result.fatal_error = exc
                    elif error_code in SOURCE_SPECIFIC_ERRORS:
                        missing_by_file[chunk.file_id][source.id] = exc
                    elif not exc.retryable and not anonymous_auth:
                        blocked_files.add(chunk.file_id)
                return

            route = response.proxy_route
            bytes_per_second = response.bytes_written / max(elapsed, 0.000001)
            self.sources.record_success(
                HealthKey(source.id, route), bytes_per_second=bytes_per_second
            )
            chunk_errors.pop((chunk.file_id, chunk.chunk_index), None)
            round_committed += 1
            if chunk.sequential:
                sequential_active.discard(chunk.file_id)
                sequential_done.add(chunk.file_id)
                result.sequential_completed.add(chunk.file_id)
            elif response.status_code == 200:
                self.state.commit_all_chunks(chunk.file_id, source_id=source.id)
                result.full_response_sources[chunk.file_id] = source.id
                range_confirmed.add(chunk.file_id)
            else:
                range_confirmed.add(chunk.file_id)
                self.state.commit_chunk(
                    chunk.file_id,
                    chunk.chunk_index,
                    response.bytes_written,
                    source_id=source.id,
                )

        try:
            while True:
                current = self.state.get_task(task.id)
                if current is None:
                    raise DownloaderError("TASK_NOT_FOUND", "task disappeared", exit_code=2)

                self.sources.evaluate_slow_windows(
                    {
                        HealthKey(attempt.source.id, attempt.route)
                        for attempt in active.values()
                    }
                )

                if self.stop_event.is_set():
                    result.interrupted = True
                    if stop_deadline is None:
                        stop_deadline = time.monotonic() + STOP_DRAIN_SECONDS
                    if not cancel_requests_called and self.cancel_requests is not None:
                        cancel_requests_called = True
                        self.cancel_requests()
                    if active:
                        remaining = max(0.0, stop_deadline - time.monotonic())
                        if remaining <= 0:
                            break
                        done, _ = wait(active, timeout=min(0.1, remaining), return_when=FIRST_COMPLETED)
                        for future in done:
                            attempt = active.pop(future)
                            finish_future(future, attempt)
                        rebuild_errors()
                        continue
                    break

                if result.fatal_error is not None:
                    if active:
                        done, _ = wait(active, timeout=0.1, return_when=FIRST_COMPLETED)
                        for future in done:
                            attempt = active.pop(future)
                            finish_future(future, attempt)
                        rebuild_errors()
                        continue
                    break

                pending = [
                    chunk
                    for chunk in self.state.pending_chunks(task.id)
                    if chunk.file_id not in blocked_files
                ]
                progress_by_file = {
                    file.file_id: (
                        file.bytes_committed / file.expected_size
                        if file.expected_size
                        else 0.0,
                        file.file_index,
                    )
                    for file in current.files
                }
                for file in current.files:
                    if (
                        file.expected_size is None
                        and file.status != "completed"
                        and file.file_id not in blocked_files
                        and file.file_id not in sequential_active
                        and file.file_id not in sequential_done
                    ):
                        pending.append(
                            ChunkRecord(
                                id=0,
                                file_id=file.file_id,
                                file_index=file.file_index,
                                repo_path=file.repo_path,
                                chunk_index=0,
                                offset_bytes=0,
                                length_bytes=0,
                                status=file.status,
                                attempts=file.attempts,
                                last_source_id=file.last_source_id,
                                sequential=True,
                            )
                        )

                if not pending:
                    if active:
                        done, _ = wait(active, timeout=0.1, return_when=FIRST_COMPLETED)
                        for future in done:
                            attempt = active.pop(future)
                            finish_future(future, attempt)
                        rebuild_errors()
                        continue
                    break

                ordered = self._order_pending(pending, progress_by_file)
                probing: set[int] = {
                    attempt.chunk.file_id
                    for attempt in active.values()
                    if not attempt.chunk.sequential and attempt.chunk.file_id not in range_confirmed
                }
                source_active: dict[str, int] = defaultdict(int)
                route_active: dict[HealthKey, int] = defaultdict(int)
                for attempt in active.values():
                    source_active[attempt.source.id] += 1
                    route_active[HealthKey(attempt.source.id, attempt.route)] += 1

                submitted = 0
                for chunk in ordered:
                    if len(active) >= self.max_connections:
                        break
                    if chunk.file_id in blocked_files:
                        continue
                    if chunk.sequential:
                        if chunk.file_id in sequential_active or chunk.file_id in sequential_done:
                            continue
                    elif chunk.file_id not in range_confirmed:
                        if chunk.file_id in probing:
                            continue

                    profiles = self.sources.candidates(self.source_id, include_cooling=True)
                    if not profiles:
                        raise DownloaderError(
                            "ALL_SOURCES_UNAVAILABLE",
                            "no enabled source is available",
                            category=ErrorCategory.NETWORK,
                        )
                    checksum_excluded = (
                        self.excluded_sources.get(chunk.file_id, set())
                        if self.source_id in {None, "auto"}
                        else set()
                    )
                    file_missing = missing_by_file.get(chunk.file_id, {})
                    allow_checksum_excluded = not any(
                        profile.id not in checksum_excluded
                        and profile.id not in file_missing
                        and profile.id not in rejected_sources
                        for profile in profiles
                    )
                    candidates: list[tuple[SourceProfile, str]] = []
                    for profile in profiles:
                        if profile.id in rejected_sources:
                            continue
                        if profile.id in checksum_excluded and not allow_checksum_excluded:
                            continue
                        if profile.id in file_missing:
                            continue
                        route = self._route_for(chunk, profile)
                        key = HealthKey(profile.id, route)
                        if self.sources.is_cooling(key):
                            continue
                        recovery_limit = self.sources.recovery_limit(key)
                        if recovery_limit is not None and route_active[key] >= recovery_limit:
                            continue
                        if source_active[profile.id] >= min(
                            profile.max_connections, self.max_connections
                        ):
                            continue
                        candidates.append((profile, route))

                    if not candidates:
                        all_candidates: list[tuple[SourceProfile, str]] = []
                        for profile in profiles:
                            if profile.id in rejected_sources:
                                continue
                            if profile.id in checksum_excluded and not allow_checksum_excluded:
                                continue
                            if profile.id in file_missing:
                                continue
                            route = self._route_for(chunk, profile)
                            key = HealthKey(profile.id, route)
                            recovery_limit = self.sources.recovery_limit(key)
                            if recovery_limit is not None and route_active[key] >= recovery_limit:
                                continue
                            if source_active[profile.id] >= min(
                                profile.max_connections, self.max_connections
                            ):
                                continue
                            all_candidates.append((profile, route))
                        if not all_candidates:
                            if missing_by_file.get(chunk.file_id):
                                error = next(iter(missing_by_file[chunk.file_id].values()))
                                chunk_errors[(chunk.file_id, chunk.chunk_index)] = error
                                blocked_files.add(chunk.file_id)
                            continue
                        candidates = all_candidates

                    if not candidates:
                        continue

                    profile, route = self._preferred_candidate(
                        chunk,
                        candidates,
                        self.excluded_sources.get(chunk.file_id, set()),
                    )
                    if chunk.sequential:
                        self.state.mark_sequential_downloading(chunk.file_id, source_id=profile.id)
                        sequential_active.add(chunk.file_id)
                    else:
                        self.state.mark_chunk_downloading(
                            chunk.file_id, chunk.chunk_index, source_id=profile.id
                        )
                        probing.add(chunk.file_id)
                    source_active[profile.id] += 1
                    route_active[HealthKey(profile.id, route)] += 1
                    started_at = time.monotonic()

                    def run_attempt(
                        chunk: ChunkRecord = chunk, profile: SourceProfile = profile
                    ) -> tuple[FetchResult, float]:
                        started = time.monotonic()
                        response = self.perform(chunk, profile)
                        return response, time.monotonic() - started

                    future = pool.submit(run_attempt)
                    active[future] = _Attempt(chunk, profile, started_at, route)
                    submitted += 1

                if active:
                    done, _ = wait(active, timeout=0.1, return_when=FIRST_COMPLETED)
                    for future in done:
                        attempt = active.pop(future)
                        finish_future(future, attempt)
                    rebuild_errors()

                    if not active and not result.fatal_error:
                        received_progress = self.sources.total_received_bytes > last_received_bytes
                        if round_committed > 0:
                            no_progress_rounds = 0
                            last_error = None
                        elif round_failures > 0:
                            if received_progress:
                                no_progress_rounds = 0
                                last_error = None
                            else:
                                no_progress_rounds += 1
                                if no_progress_rounds >= MAX_NO_PROGRESS_ROUNDS:
                                    if isinstance(last_error, DownloaderError):
                                        raise last_error
                                    if last_error is not None:
                                        raise last_error
                                    raise DownloaderError(
                                        "ALL_SOURCES_UNAVAILABLE",
                                        "all source attempts failed without committing data",
                                        category=ErrorCategory.NETWORK,
                                    ) from last_error
                            retry_after = getattr(last_error, "retry_after", None)
                            delay = self.retry_policy.delay(
                                no_progress_rounds - 1,
                                retry_after=retry_after,
                            )
                            self.state.update_task_status(task.id, "retry_wait")
                            if self.sleep is None:
                                if self.stop_event.wait(delay):
                                    result.interrupted = True
                            else:
                                self.sleep(delay)
                            if self.stop_event.is_set():
                                continue
                            self.state.update_task_status(task.id, "downloading")
                        last_received_bytes = self.sources.total_received_bytes
                        round_failures = 0
                        round_committed = 0
                elif submitted == 0:
                    # All otherwise eligible files were blocked by source-specific errors.
                    if any(chunk.file_id in blocked_files for chunk in ordered):
                        continue
                    raise DownloaderError(
                        "ALL_SOURCES_UNAVAILABLE",
                        "no source connection slot is available",
                        category=ErrorCategory.NETWORK,
                    )
        finally:
            pool.shutdown(wait=not result.interrupted or stop_deadline is None and not active, cancel_futures=True)

        rebuild_errors()
        return result

    def _route_for(self, chunk: ChunkRecord, source: SourceProfile) -> str:
        if self.route_resolver is None:
            return "direct"
        return self.route_resolver(chunk, source)

    def _preferred_candidate(
        self,
        chunk: ChunkRecord,
        candidates: list[tuple[SourceProfile, str]],
        excluded_source_ids: set[str] | None = None,
    ) -> tuple[SourceProfile, str]:
        if self.source_id in {None, "auto"} and excluded_source_ids:
            preferred = [
                candidate for candidate in candidates if candidate[0].id not in excluded_source_ids
            ]
            if preferred:
                candidates = preferred
        by_id = {profile.id: (profile, route) for profile, route in candidates}
        current = by_id.get(chunk.last_source_id or "")
        if current is None and candidates:
            current = candidates[0]
        if self.source_id in {None, "auto"}:
            health_by_candidate = {
                (profile.id, route): self.sources.health(HealthKey(profile.id, route))
                for profile, route in candidates
            }
            all_slow = all(
                health.consecutive_slow > 0 or health.cooldown_reason == "slow"
                for health in health_by_candidate.values()
            )
            if all_slow:
                best = max(
                    candidates,
                    key=lambda item: (
                        health_by_candidate[(item[0].id, item[1])].throughput_ema or 0.0,
                        -item[0].priority,
                    ),
                )
                current_rate = (
                    health_by_candidate[(current[0].id, current[1])].throughput_ema or 0.0
                    if current is not None
                    else None
                )
                best_rate = health_by_candidate[(best[0].id, best[1])].throughput_ema or 0.0
                if current is None or current_rate is None or best_rate > current_rate:
                    return best
                return current
        if current is not None and self.source_id in {None, "auto"}:
            current_profile, current_route = current
            current_key = HealthKey(current_profile.id, current_route)
            best: tuple[SourceProfile, str] | None = None
            best_rate = 0.0
            for profile, route in candidates:
                if profile.id == current_profile.id:
                    continue
                key = HealthKey(profile.id, route)
                health = self.sources.health(key)
                if self.sources.should_switch_for_throughput(current_key, key):
                    rate = health.throughput_ema or 0.0
                    if rate > best_rate:
                        best = (profile, route)
                        best_rate = rate
            if best is not None:
                return best
            return current
        return candidates[0]

    @staticmethod
    def _order_pending(
        pending: list[ChunkRecord],
        progress_by_file: dict[int, tuple[float, int]],
    ) -> list[ChunkRecord]:
        groups: dict[int, list[ChunkRecord]] = defaultdict(list)
        for chunk in pending:
            groups[chunk.file_id].append(chunk)

        def file_sort_key(file_id: int) -> tuple[int, float, int]:
            ratio, file_index = progress_by_file.get(file_id, (0.0, file_id))
            retried = any(chunk.attempts > 0 for chunk in groups[file_id])
            return (0 if retried else 1, -ratio, file_index)

        for chunks in groups.values():
            chunks.sort(key=lambda chunk: (chunk.attempts == 0, chunk.chunk_index))
        order = sorted(groups, key=file_sort_key)
        result: list[ChunkRecord] = []
        position = 0
        while True:
            added = False
            for file_id in order:
                chunks = groups[file_id]
                if position < len(chunks):
                    result.append(chunks[position])
                    added = True
            if not added:
                break
            position += 1
        return result
