from __future__ import annotations

import threading
from collections.abc import Callable

from .errors import DownloaderError
from .files import FileStore
from .http_download import FetchResult, HttpFetcher
from .models import FileSnapshot, TaskSnapshot
from .preflight import run_preflight
from .proxy import ProxyResolver
from .scheduler import ChunkScheduler, SchedulerResult
from .sources import HealthKey, SourceManager, build_resolve_url
from .state import ChunkRecord, StateStore
from .verification import verify_existing_file, verify_recovered_file


class DownloadCoordinator:
    def __init__(
        self,
        state: StateStore,
        sources: SourceManager,
        fetcher: HttpFetcher,
        *,
        proxy: ProxyResolver | None = None,
        chunk_size: int,
        max_connections: int | None = None,
        source_id: str = "auto",
        stop_event: threading.Event | None = None,
        event: Callable[..., None] | None = None,
        verification_progress: Callable[[int | None, int | None], None] | None = None,
    ) -> None:
        self.state = state
        self.sources = sources
        self.fetcher = fetcher
        self.proxy = proxy or ProxyResolver(environ={})
        self.chunk_size = chunk_size
        self.max_connections = max_connections
        self.source_id = source_id
        self.stop_event = stop_event or threading.Event()
        self.event = event
        self.verification_progress = verification_progress
        self._warned_range_files: set[int] = set()
        self._warned_verification_files: set[int] = set()
        self._range_lock = threading.Lock()
        self._observed_full_responses: dict[int, str] = {}

    def run(self, task: TaskSnapshot, *, files: FileStore) -> TaskSnapshot:
        manifest = task.manifest
        by_path = {file.path: file for file in manifest.files}
        self.state.reset_interrupted_work(task.id)
        task = self.state.get_task(task.id)
        if task is None:
            raise DownloaderError("TASK_NOT_FOUND", "task disappeared", exit_code=2)

        self.state.update_task_status(task.id, "preflight")
        try:
            run_preflight(
                task.dest_root,
                manifest.files,
                selected_bytes=task.bytes_total,
                committed_bytes=task.bytes_committed,
            )
        except DownloaderError as exc:
            self._record_failure(task.id, exc)
            raise

        try:
            self._prepare_local_files(task, by_path, files)
        except DownloaderError as exc:
            self._record_failure(task.id, exc)
            raise
        self.state.update_task_status(task.id, "downloading")
        retried_verification: set[int] = set()
        checksum_rejected_sources: dict[int, set[str]] = {}

        while True:
            task = self.state.get_task(task.id)
            if task is None:
                raise DownloaderError("TASK_NOT_FOUND", "task disappeared", exit_code=2)
            self._warn_previous_full_responses(task)
            if not self.stop_event.is_set():
                self.state.update_task_status(task.id, "downloading")
            connections = self.max_connections or task.max_connections
            scheduler = ChunkScheduler(
                self.state,
                self.sources,
                max_connections=connections,
                perform=lambda chunk, source, current_task=task: self._fetch_chunk(
                    current_task, chunk, source, files
                ),
                stop_event=self.stop_event,
                source_id=self.source_id,
                route_resolver=lambda chunk, source, current_task=task: self._route_for(
                    current_task, chunk, source
                ),
                cancel_requests=self.fetcher.close,
                event=self.event,
                excluded_sources=checksum_rejected_sources,
            )
            try:
                scheduled = scheduler.run(task)
            except DownloaderError as exc:
                self._record_failure(task.id, exc)
                raise
            with self._range_lock:
                observed_sources = self._observed_full_responses
                self._observed_full_responses = {}
            completed_sources = scheduled.full_response_sources
            self._warn_full_responses(
                task,
                {**observed_sources, **completed_sources},
                completed=completed_sources,
            )
            if scheduled.fatal_error is not None:
                error = self._as_downloader_error(scheduled.fatal_error)
                self._record_failure(task.id, error)
                raise error
            if scheduled.interrupted or self.stop_event.is_set():
                self.state.update_task_status(task.id, "paused")
                latest = self.state.get_task(task.id)
                if latest is None:
                    raise DownloaderError("TASK_NOT_FOUND", "task disappeared", exit_code=2)
                return latest

            current = self.state.get_task(task.id)
            if current is None:
                raise DownloaderError("TASK_NOT_FOUND", "task disappeared", exit_code=2)
            try:
                retry_ids = self._verify_downloaded_files(
                    current,
                    by_path,
                    files,
                    scheduled,
                    retried_verification,
                    checksum_rejected_sources,
                )
            except DownloaderError as exc:
                self._record_failure(task.id, exc)
                raise
            if retry_ids:
                retried_verification.update(retry_ids)
                continue

            current = self.state.get_task(task.id)
            if current is None:
                raise DownloaderError("TASK_NOT_FOUND", "task disappeared", exit_code=2)
            incomplete = self._first_incomplete_file(current, scheduled)
            if scheduled.errors or incomplete is not None:
                first_error = next(iter(scheduled.errors.values()), None)
                if first_error is None and incomplete is not None:
                    first_error = DownloaderError(
                        "DOWNLOAD_INCOMPLETE",
                        f"file {incomplete.repo_path} is not ready for verification",
                        category="network",
                        exit_code=5,
                        retryable=True,
                        file_path=incomplete.repo_path,
                    )
                error = self._as_downloader_error(
                    first_error
                    or DownloaderError(
                        "DOWNLOAD_INCOMPLETE",
                        "download finished without completing all files",
                        category="network",
                        exit_code=5,
                        retryable=True,
                    )
                )
                self._record_failure(task.id, error)
                raise error

            if self._all_completed(task.id):
                self.state.clear_task_error(task.id)
                self.state.update_task_status(task.id, "completed")
            latest = self.state.get_task(task.id)
            if latest is None:
                raise DownloaderError("TASK_NOT_FOUND", "task disappeared", exit_code=2)
            if latest.status != "completed":
                error = DownloaderError(
                    "DOWNLOAD_INCOMPLETE",
                    "not all files were completed",
                    category="network",
                    exit_code=5,
                    retryable=True,
                )
                self._record_failure(task.id, error)
                raise error
            return latest

    def _fetch_chunk(self, task: TaskSnapshot, chunk: ChunkRecord, source, files: FileStore) -> FetchResult:
        current = self.state.get_task(task.id)
        if current is None:
            raise DownloaderError("TASK_NOT_FOUND", "task disappeared", exit_code=2)
        file_snapshot = next(file for file in current.files if file.file_id == chunk.file_id)
        url = build_resolve_url(source, task.repo, task.commit_sha, chunk.repo_path)
        route = self.proxy.resolve(url)
        health_key = HealthKey(source.id, route.key)
        token = self.sources.token_for(source)
        authorization = f"Bearer {token}" if token else None
        try:
            if self.sources.health(health_key).recovery_successes == 0:
                expected_size = file_snapshot.expected_size
                self.fetcher.fetch(
                    url,
                    offset=0,
                    length=None if expected_size is None else min(64 * 1024, expected_size),
                    expected_size=expected_size,
                    write=lambda *_: None,
                    authorization=authorization,
                    proxy=route.url,
                    source_id=source.id,
                    proxy_route=route.key,
                    probe=True,
                )
            files.create_part(chunk.file_id, truncate=chunk.sequential)
            with files.part_writer(chunk.file_id) as writer:
                result = self.fetcher.fetch(
                    url,
                    offset=0 if chunk.sequential else chunk.offset_bytes,
                    length=None if chunk.sequential else chunk.length_bytes,
                    expected_size=file_snapshot.expected_size,
                    write=lambda data, offset: writer.write(offset, data),
                    authorization=authorization,
                    proxy=route.url,
                    source_id=source.id,
                    has_committed_chunks=file_snapshot.bytes_committed > 0,
                    proxy_route=route.key,
                    bytes_observer=lambda count: self.sources.record_bytes(health_key, count),
                    on_full_response=(
                        lambda: self._note_full_response(chunk.file_id, source.id)
                        if file_snapshot.expected_size is not None and not chunk.sequential
                        else None
                    ),
                )
                writer.sync()
            return result
        except DownloaderError as exc:
            exc.proxy_route = route.key
            raise

    def _route_for(self, task: TaskSnapshot, chunk: ChunkRecord, source) -> str:
        url = build_resolve_url(source, task.repo, task.commit_sha, chunk.repo_path)
        return self.proxy.resolve(url).key

    @staticmethod
    def _as_downloader_error(error: Exception) -> DownloaderError:
        if isinstance(error, DownloaderError):
            return error
        return DownloaderError(
            "INTERNAL_ERROR",
            str(error) or error.__class__.__name__,
            category="internal",
            exit_code=1,
            retryable=False,
        )

    def _prepare_local_files(
        self,
        task: TaskSnapshot,
        by_path: dict,
        files: FileStore,
    ) -> None:
        for file in task.files:
            item = by_path[file.repo_path]
            final_path = files.final_path(file.repo_path)
            if final_path.exists():
                if file.status == "completed" and task.verify_mode != "full":
                    continue
                all_chunks = item.size is not None and self.state.all_chunks_committed(file.file_id)
                owned_final = file.status == "completed" or (
                    all_chunks and files.part_size(file.file_id) is None
                )
                if self.verification_progress is not None:
                    self.verification_progress(None, None)
                self.state.mark_file_verifying(file.file_id)
                if owned_final:
                    verification = verify_recovered_file(
                        final_path,
                        item,
                        task.verify_mode,
                        all_chunks_committed=True,
                        progress=self.verification_progress,
                    )
                else:
                    verification = verify_existing_file(
                        final_path,
                        item,
                        task.verify_mode,
                        progress=self.verification_progress,
                    )
                if not verification.ok:
                    raise DownloaderError(
                        verification.error_code or "FINAL_FILE_CONFLICT",
                        verification.warning or f"final file already exists: {file.repo_path}",
                        category="consistency",
                        exit_code=6,
                        file_path=file.repo_path,
                    )
                self.state.adopt_existing_file(
                    file.file_id,
                    actual_size=verification.actual_size,
                    verification_level=verification.level,
                )
                self._warn_verification_limit(task.id, file, verification.warning)
                continue

            if file.status == "completed":
                self.state.reset_file_for_retry(file.file_id, error_code="COMPLETED_FILE_MISSING")

            if item.size is None:
                continue
            committed_extent = self.state.committed_chunk_extent(file.file_id)
            part_size = files.part_size(file.file_id)
            invalid_part = part_size is not None and part_size > item.size
            if committed_extent and (part_size is None or part_size < committed_extent):
                invalid_part = True
            if invalid_part:
                self.state.reset_file_for_retry(file.file_id, error_code="PART_RECOVERY_RESET")
                files.discard_part(file.file_id)
            if item.size == 0 and files.part_size(file.file_id) is None:
                files.create_part(file.file_id)

    def _verify_downloaded_files(
        self,
        task: TaskSnapshot,
        by_path: dict,
        files: FileStore,
        scheduled: SchedulerResult,
        retried: set[int],
        rejected_sources: dict[int, set[str]],
    ) -> set[int]:
        retry_ids: set[int] = set()
        for file in task.files:
            if file.status == "completed":
                continue
            item = by_path[file.repo_path]
            if item.size is None:
                if file.file_id not in scheduled.sequential_completed:
                    continue
            elif not self.state.all_chunks_committed(file.file_id):
                continue

            if self.verification_progress is not None:
                self.verification_progress(None, None)
            self.state.increment_verification_attempt(file.file_id)
            self.state.update_task_status(task.id, "verifying")
            try:
                finalized = files.finalize(
                    file.file_id,
                    item,
                    verify_mode=task.verify_mode,
                    progress=self.verification_progress,
                )
            except DownloaderError as exc:
                if exc.code not in {"SIZE_MISMATCH", "CHECKSUM_MISMATCH"} or file.file_id in retried:
                    raise
                rejected_sources.setdefault(file.file_id, set()).update(
                    self.state.file_source_ids(file.file_id)
                )
                self.state.reset_file_for_retry(file.file_id, error_code=exc.code)
                files.discard_part(file.file_id)
                retry_ids.add(file.file_id)
                continue
            self.state.set_file_completed(
                file.file_id,
                actual_size=finalized.verification.actual_size,
                verification_level=finalized.verification.level,
            )
            self._warn_verification_limit(task.id, file, finalized.verification.warning)
        return retry_ids

    def _first_incomplete_file(self, task: TaskSnapshot, scheduled: SchedulerResult) -> FileSnapshot | None:
        for file in task.files:
            if file.status == "completed":
                continue
            if file.expected_size is None:
                if file.file_id not in scheduled.sequential_completed:
                    return file
            elif not self.state.all_chunks_committed(file.file_id):
                return file
        return None

    def _all_completed(self, task_id: str) -> bool:
        task = self.state.get_task(task_id)
        return task is not None and all(file.status == "completed" for file in task.files)

    def _warn_verification_limit(
        self,
        task_id: str,
        file: FileSnapshot,
        warning: str | None,
    ) -> None:
        if not warning or file.file_id in self._warned_verification_files:
            return
        self._warned_verification_files.add(file.file_id)
        message = f"{file.repo_path}: {warning}"
        self.state.add_event(task_id, "warning", "VERIFICATION_LIMITED", message=message)
        if self.event is not None:
            self.event(
                "verification",
                task_id=task_id,
                code="VERIFICATION_LIMITED",
                message=message,
                level="warning",
                file_path=file.repo_path,
            )

    def _note_full_response(self, file_id: int, source_id: str) -> None:
        self.state.mark_full_response_seen(file_id, source_id=source_id)
        with self._range_lock:
            self._observed_full_responses.setdefault(file_id, source_id)

    def _warn_previous_full_responses(self, task: TaskSnapshot) -> None:
        previous = {
            file.file_id: file.last_source_id
            for file in task.files
            if file.status != "completed" and file.last_error_code == "RANGE_UNSUPPORTED"
        }
        if previous:
            self._warn_full_responses(task, previous, completed={}, previous=True)

    def _warn_full_responses(
        self,
        task: TaskSnapshot,
        sources: dict[int, str | None],
        *,
        completed: dict[int, str],
        previous: bool = False,
    ) -> None:
        files_by_id = {file.file_id: file for file in task.files}
        for file_id, source_id in sources.items():
            if file_id in self._warned_range_files:
                continue
            file = files_by_id[file_id]
            if previous:
                detail = "上次全量响应未完成或未提交，该文件需从偏移 0 重新下载，其他文件不受影响。"
            elif file_id in completed:
                detail = "已按顺序完整下载；若以后重新下载时中断，该文件需从偏移 0 重新开始。"
            else:
                detail = "本次全量响应未完成或未提交，该文件下次需从偏移 0 重新下载，其他文件不受影响。"
            message = f"{file.repo_path}: 来源不支持断点续传（不支持断点续传）；{detail}"
            self._warned_range_files.add(file_id)
            self.state.add_event(
                task.id,
                "warning",
                "RANGE_UNSUPPORTED",
                source_id=source_id,
                message=message,
            )
            if self.event is not None:
                self.event(
                    "state_changed",
                    task_id=task.id,
                    code="RANGE_UNSUPPORTED",
                    message=message,
                    level="warning",
                    file_path=file.repo_path,
                    source_id=source_id,
                )

    def _record_failure(self, task_id: str, error: DownloaderError) -> None:
        status = "failed_terminal" if not error.retryable else "failed_recoverable"
        self.state.record_task_error(
            task_id,
            code=error.code,
            message=error.message,
            exit_code=error.exit_code,
        )
        self.state.update_task_status(task_id, status)
