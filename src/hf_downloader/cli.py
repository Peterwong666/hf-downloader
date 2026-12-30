from __future__ import annotations

import argparse
import logging
import os
import re
import signal
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, NoReturn

from . import __version__
from .config import (
    DEFAULT_MAX_CONNECTIONS,
    AppPaths,
    RuntimeConfig,
    default_paths,
    load_sources,
    parse_max_connections,
)
from .coordinator import DownloadCoordinator
from .errors import DownloaderError, ErrorCategory, ExitCode, usage_error
from .files import FileStore
from .http_download import HttpFetcher
from .logging_setup import log_event, setup_logging
from .metadata import MetadataService
from .models import Manifest, RepoRef
from .output import EventWriter, render_paths, write_task_list
from .power import SleepGuard
from .progress import ProgressTracker
from .proxy import ProxyResolver
from .sources import SourceManager, build_default_sources
from .state import StateStore, TaskLock

_TASK_STATUSES = (
    "active",
    "paused",
    "preflight",
    "downloading",
    "retry_wait",
    "verifying",
    "failed_recoverable",
    "failed_terminal",
    "completed",
    "all",
)
_UUID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)


class _CliUsageError(Exception):
    def __init__(self, message: str, usage: str, *, code: str = "INVALID_ARGUMENT") -> None:
        super().__init__(message)
        self.message = message
        self.usage = usage
        self.code = code


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise _CliUsageError(message, self.format_usage())


class _SecretFilter(logging.Filter):
    def __init__(self, values: Sequence[str]) -> None:
        super().__init__()
        self.values = values

    def filter(self, record: logging.LogRecord) -> bool:
        if not self.values:
            return True
        if isinstance(record.msg, str):
            record.msg = _redact(record.msg, self.values)
        if record.args:
            if isinstance(record.args, dict):
                record.args = {
                    key: _redact(value, self.values) if isinstance(value, str) else value
                    for key, value in record.args.items()
                }
            elif isinstance(record.args, tuple):
                record.args = tuple(
                    _redact(value, self.values) if isinstance(value, str) else value
                    for value in record.args
                )
        if record.exc_info is not None:
            record.exc_info = None
            record.exc_text = None
        if record.exc_text:
            record.exc_text = _redact(record.exc_text, self.values)
        return True


class _SignalControl:
    def __init__(
        self,
        stop_event: threading.Event,
        guard: Any,
        force_exit: Callable[[int], None],
    ) -> None:
        self.stop_event = stop_event
        self.guard = guard
        self.force_exit = force_exit
        self.signal_received = False
        self._previous: dict[int, Any] = {}

    def install(self) -> None:
        for signum in (signal.SIGINT, signal.SIGTERM):
            try:
                self._previous[signum] = signal.getsignal(signum)
                signal.signal(signum, self._handle_signal)
            except (ValueError, OSError):
                # Signal handlers can only be installed from the main thread.
                self._previous.pop(signum, None)

    def restore(self) -> None:
        for signum, previous in self._previous.items():
            try:
                signal.signal(signum, previous)
            except (ValueError, OSError):
                pass
        self._previous.clear()

    def _handle_signal(self, signum: int, frame: Any) -> None:
        self.signal_received = True
        if self.stop_event.is_set():
            try:
                self.guard.release_all()
            finally:
                self.force_exit(int(ExitCode.INTERRUPTED))
            return
        self.stop_event.set()


class _ProgressReporter:
    def __init__(
        self,
        store: StateStore,
        task_id: str,
        writer: EventWriter,
        *,
        connections: int | None = None,
        clock: Callable[[], float] = time.monotonic,
        poll_interval: float = 0.1,
        received_bytes: Callable[[], int] | None = None,
    ) -> None:
        self.store = store
        self.task_id = task_id
        self.writer = writer
        self.connections = connections
        self.clock = clock
        self.poll_interval = poll_interval
        is_tty = bool(getattr(writer, "_is_tty", False))
        self.emit_interval = 0.1 if writer.format == "human" and is_tty else 1.0
        self._tracker: ProgressTracker | None = None
        self._last_emit: float | None = None
        self._last_emitted_phase: str | None = None
        self._received_bytes = received_bytes
        self._last_received_bytes = 0
        self._verification_lock = threading.Lock()
        self._verification_progress: tuple[int | None, int | None] = (None, None)
        self._stop_event = threading.Event()
        self._thread = threading.Thread(target=self._run, name="hf-progress", daemon=True)

    def observe_verification(self, read: int | None, total: int | None) -> None:
        with self._verification_lock:
            self._verification_progress = (read, total)

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._stop_event.set()
        if self._thread.ident is not None:
            self._thread.join(timeout=1.0)
        try:
            self.poll(force=True)
        except Exception:
            # Final progress reporting must not replace the task's outcome.
            pass

    def _run(self) -> None:
        while not self._stop_event.wait(self.poll_interval):
            try:
                self.poll()
            except Exception:
                # Progress rendering must never interrupt the download.
                continue

    def poll(self, *, force: bool = False) -> dict[str, Any] | None:
        task = self.store.get_task(self.task_id)
        if task is None:
            return None

        current_file, source_id = _progress_file(task)
        phase = str(task.status)
        now = self.clock()
        if self._tracker is None:
            self._tracker = ProgressTracker(
                bytes_total=task.bytes_total,
                bytes_committed=task.bytes_committed,
                clock=self.clock,
                phase=phase,
                current_file=current_file,
                source_id=source_id,
                connections=self.connections or task.max_connections,
            )
        received_delta: int | None = None
        if self._received_bytes is not None:
            total_received = max(0, int(self._received_bytes()))
            received_delta = max(0, total_received - self._last_received_bytes)
            self._last_received_bytes = total_received
        verification_read: int | None = None
        verification_total: int | None = None
        if phase == "verifying":
            with self._verification_lock:
                verification_read, verification_total = self._verification_progress
        snapshot = self._tracker.update(
            bytes_committed=task.bytes_committed,
            bytes_total=task.bytes_total,
            phase=phase,
            current_file=current_file,
            source_id=source_id,
            connections=self.connections or task.max_connections,
            received_bytes=received_delta,
            verification_bytes_read=verification_read,
            verification_bytes_total=verification_total,
            at=now,
        )

        phase_changed = self._last_emitted_phase is not None and phase != self._last_emitted_phase
        should_emit = (
            force
            or self._last_emit is None
            or phase_changed
            or now - self._last_emit >= self.emit_interval
        )
        if not should_emit:
            return None

        payload = self.writer.progress(
            snapshot,
            task_id=self.task_id,
            force=force or phase_changed,
            **snapshot.as_dict(),
        )
        self._last_emit = now
        self._last_emitted_phase = phase
        return payload


def _progress_file(task: Any) -> tuple[str | None, str | None]:
    files = tuple(task.files)
    active = next(
        (item for item in files if item.status in {"downloading", "verifying", "retry_wait"}),
        None,
    )
    if active is None:
        active = next((item for item in files if item.status != "completed"), files[0] if files else None)
    if active is None:
        return None, None
    return active.repo_path, active.last_source_id


def build_parser() -> argparse.ArgumentParser:
    parser = _ArgumentParser(
        prog="hf-downloader",
        description="Download Hugging Face model and dataset repositories with resumable state.",
        allow_abbrev=False,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    subparsers = parser.add_subparsers(dest="command", required=True)
    subparsers.add_parser(
        "simple",
        help="启动中文零基础下载向导",
        allow_abbrev=False,
    )

    proxy_help = (
        "proxy routing (default: auto): auto: environment variables and NO_PROXY, then system settings; "
        "none: direct connection; system: system proxy settings; URL: force that HTTP(S) proxy"
    )
    glob_help = (
        "repository-relative paths using /; * matches within one directory and ** matches across directories"
    )
    download = subparsers.add_parser(
        "download",
        help="create or resume a repository download task",
        allow_abbrev=False,
        epilog=(
            "Units: byte counts use B, KiB, MiB, GiB and larger binary units; 1 KiB = 1024 bytes. "
            "The downloader uses 16 MiB internal chunks."
        ),
    )
    download.add_argument("repo_id", help="repository ID, for example org/model")
    download.add_argument(
        "--repo-type",
        choices=("model", "dataset"),
        default="model",
        help="repository type (default: model)",
    )
    download.add_argument("--revision", help="branch, tag, or commit; an omitted revision reuses the pinned commit")
    download.add_argument(
        "--include",
        action="append",
        default=[],
        metavar="GLOB",
        help=f"include glob; repeatable union; {glob_help} (default: all files)",
    )
    download.add_argument(
        "--exclude",
        action="append",
        default=[],
        metavar="GLOB",
        help=f"exclude glob; repeatable; exclude takes precedence over include; {glob_help}",
    )
    download.add_argument("--dest", "--dest-root", dest="dest", required=True, help="destination directory")
    token_group = download.add_mutually_exclusive_group()
    token_group.add_argument("--token", metavar="TOKEN", help="explicit access token; prefer --token-env")
    token_group.add_argument(
        "--token-env",
        metavar="ENV_VAR",
        help="environment variable containing the token",
    )
    download.add_argument("--source", default="auto", help="source ID or auto (default: auto)")
    download.add_argument(
        "--max-connections",
        metavar="N",
        help="total connections shared by all files, from 1 to 16 (default: 8 for a new task)",
    )
    download.add_argument("--proxy", help=proxy_help)
    download.add_argument(
        "--verify",
        choices=("auto", "full", "size"),
        help=(
            "verification mode (default: auto for a new task; an existing task keeps its saved mode): "
            "auto trusts completed verification records and verifies new files; "
            "full re-reads existing final files; "
            "size checks only known expected sizes and lowers content assurance"
        ),
    )
    download.add_argument(
        "--format",
        choices=("auto", "json", "plain", "human"),
        default="auto",
        help="output format (default: auto: human on a TTY, plain otherwise)",
    )
    download.add_argument("--no-prevent-sleep", action="store_true", help="do not prevent system sleep")
    download.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    resume = subparsers.add_parser(
        "resume",
        help="resume a task by its full UUID",
        allow_abbrev=False,
    )
    resume.add_argument("task_id_positional", nargs="?", metavar="TASK_ID", help="full task UUID")
    resume.add_argument("--task", dest="task_id_option", metavar="TASK_ID", help="full task UUID")
    resume.add_argument("--max-connections", metavar="N", help="override total connections for this run")
    resume.add_argument("--source", default="auto", help="source ID or auto for this run")
    resume.add_argument("--proxy", help=proxy_help)
    resume.add_argument(
        "--format",
        choices=("auto", "json", "plain", "human"),
        default="auto",
        help="output format (default: auto: human on a TTY, plain otherwise)",
    )
    resume.add_argument("--no-prevent-sleep", action="store_true", help="do not prevent system sleep")
    resume.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    list_parser = subparsers.add_parser("list", help="list tasks", allow_abbrev=False)
    list_parser.add_argument(
        "--state",
        "--status",
        dest="state",
        choices=_TASK_STATUSES,
        default="active",
        help="task state filter (default: active)",
    )
    list_parser.add_argument(
        "--format",
        choices=("table", "json"),
        default="table",
        help="output format (default: table)",
    )
    list_parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    paths = subparsers.add_parser("paths", help="show local state paths without creating them", allow_abbrev=False)
    paths.add_argument("--format", choices=("plain", "json"), default="plain")
    paths.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    paths: AppPaths | None = None,
    state: StateStore | None = None,
    metadata: Any = None,
    fetcher: Any = None,
    sleep_guard: Any = None,
    coordinator_factory: Callable[..., Any] | None = None,
    force_exit: Callable[[int], None] = os._exit,
) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if not raw_argv:
        # 新手直接运行 hf-downloader 时进入中文向导，而不是只显示“缺少命令”。
        from .simple_downloader import main as simple_main

        return simple_main()
    env = dict(os.environ if environ is None else environ)
    secrets = _initial_secrets(raw_argv, env)
    context: dict[str, Any] = {"task_id": None, "logger": None}
    parser = build_parser()
    requested_format = _requested_format(raw_argv)
    writer: EventWriter | None = None

    try:
        args = parser.parse_args(raw_argv)
        if args.command == "simple":
            from .simple_downloader import main as simple_main

            return simple_main(argv=raw_argv[1:])
        if args.command in {"download", "resume"}:
            writer = EventWriter(format=args.format)

        if args.command == "paths":
            app_paths = paths or default_paths(environ=env)
            print(render_paths(app_paths, output_format=args.format))
            return int(ExitCode.SUCCESS)

        if args.command == "list":
            app_paths = paths or default_paths(environ=env)
            code = _list_tasks(args, app_paths, state)
            return code

        app_paths = paths or default_paths(environ=env)
        if args.command == "download":
            return _run_task_command(
                args,
                app_paths,
                env,
                secrets,
                context,
                writer,
                state=state,
                metadata=metadata,
                fetcher=fetcher,
                sleep_guard=sleep_guard,
                coordinator_factory=coordinator_factory,
                force_exit=force_exit,
                resume=False,
            )
        if args.command == "resume":
            return _run_task_command(
                args,
                app_paths,
                env,
                secrets,
                context,
                writer,
                state=state,
                metadata=metadata,
                fetcher=fetcher,
                sleep_guard=sleep_guard,
                coordinator_factory=coordinator_factory,
                force_exit=force_exit,
                resume=True,
            )
        raise _CliUsageError("a command is required", parser.format_usage())
    except _CliUsageError as exc:
        safe_message = _redact(exc.message, secrets)
        if requested_format == "json":
            error_writer = writer or EventWriter(format="json")
            _emit_error(
                error_writer,
                code=exc.code,
                message=safe_message,
                exit_code=int(ExitCode.USAGE),
                task_id=context.get("task_id"),
                hint="Run 'hf-downloader --help' or the relevant subcommand --help.",
                secrets=secrets,
            )
        else:
            target = sys.stderr
            target.write(_redact(exc.usage, secrets))
            target.write(f"hf-downloader: error: {safe_message}\n")
            target.write("Try 'hf-downloader --help' for more information.\n")
        return int(ExitCode.USAGE)
    except DownloaderError as exc:
        exit_code = int(exc.exit_code)
        if writer is None and requested_format == "json":
            writer = EventWriter(format="json")
        safe_message = _redact(exc.message, secrets)
        if writer is not None:
            _emit_error(
                writer,
                code=exc.code,
                message=safe_message,
                exit_code=exit_code,
                task_id=context.get("task_id"),
                hint=exc.hint,
                retryable=exc.retryable,
                category=str(exc.category),
                secrets=secrets,
            )
        else:
            print(f"hf-downloader: {exc.code}: {safe_message}", file=sys.stderr)
            if exc.hint:
                print(_redact(exc.hint, secrets), file=sys.stderr)
        _log_failure(context, exc.code, safe_message, exit_code, secrets)
        return exit_code
    except KeyboardInterrupt:
        exit_code = int(ExitCode.INTERRUPTED)
        if writer is None and requested_format == "json":
            writer = EventWriter(format="json")
        if writer is not None:
            _emit_error(
                writer,
                code="INTERRUPTED",
                message="operation interrupted; task state has been preserved",
                exit_code=exit_code,
                task_id=context.get("task_id"),
                status="paused",
                secrets=secrets,
            )
        else:
            print("hf-downloader: interrupted", file=sys.stderr)
        _log_failure(context, "INTERRUPTED", "operation interrupted", exit_code, secrets)
        return exit_code
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else int(ExitCode.SUCCESS)
        return code
    except Exception:
        exit_code = int(ExitCode.INTERNAL)
        if writer is None and requested_format == "json":
            writer = EventWriter(format="json")
        if writer is not None:
            _emit_error(
                writer,
                code="INTERNAL_ERROR",
                message="internal error",
                exit_code=exit_code,
                task_id=context.get("task_id"),
                secrets=secrets,
            )
        else:
            print("hf-downloader: INTERNAL_ERROR: internal error", file=sys.stderr)
        _log_failure(context, "INTERNAL_ERROR", "internal error", exit_code, secrets)
        return exit_code
    finally:
        if writer is not None:
            writer.close()


def _run_task_command(
    args: argparse.Namespace,
    paths: AppPaths,
    env: Mapping[str, str],
    secrets: list[str],
    context: dict[str, Any],
    writer: EventWriter | None,
    *,
    state: StateStore | None,
    metadata: Any,
    fetcher: Any,
    sleep_guard: Any,
    coordinator_factory: Callable[..., Any] | None,
    force_exit: Callable[[int], None],
    resume: bool,
) -> int:
    assert writer is not None
    guard = sleep_guard or SleepGuard(enabled=not getattr(args, "no_prevent_sleep", False))
    stop_event = threading.Event()
    signals = _SignalControl(stop_event, guard, force_exit)
    signals.install()
    exit_code: int | None = None
    try:
        logger = _configure_logging(paths, secrets)
        context["logger"] = logger
        if resume:
            exit_code = _resume(
                args,
                paths,
                env,
                context,
                writer,
                state=state,
                fetcher=fetcher,
                guard=guard,
                stop_event=stop_event,
                coordinator_factory=coordinator_factory,
                logger=logger,
            )
        else:
            exit_code = _download(
                args,
                paths,
                env,
                secrets,
                context,
                writer,
                state=state,
                metadata=metadata,
                fetcher=fetcher,
                guard=guard,
                stop_event=stop_event,
                coordinator_factory=coordinator_factory,
                logger=logger,
            )
        return exit_code
    finally:
        try:
            guard.release_all()
        finally:
            signals.restore()
        if exit_code == int(ExitCode.INTERRUPTED) and signals.signal_received:
            # The state store and fetcher are closed by the command's nested
            # finally. A timed-out request can still occupy a non-daemon
            # executor thread, so do not let interpreter shutdown wait for it.
            writer.close()
            for handler in logging.getLogger("hf_downloader").handlers:
                handler.flush()
            force_exit(int(ExitCode.INTERRUPTED))


def _download(
    args: argparse.Namespace,
    paths: AppPaths,
    env: Mapping[str, str],
    secrets: list[str],
    context: dict[str, Any],
    writer: EventWriter,
    *,
    state: StateStore | None,
    metadata: Any,
    fetcher: Any,
    guard: Any,
    stop_event: threading.Event,
    coordinator_factory: Callable[..., Any] | None,
    logger: logging.Logger,
) -> int:
    try:
        repo = RepoRef(args.repo_type, args.repo_id)
    except ValueError as exc:
        raise usage_error(str(exc), code="INVALID_REPO_ID") from None

    include = list(args.include)
    exclude = list(args.exclude)
    requested_connections = _parse_optional_connections(args.max_connections)
    token = _resolve_token(args, env, secrets)
    proxy = _build_proxy(args.proxy, env)
    sources = _build_sources(paths, env, token=token)
    sources.candidates(args.source)

    store, owns_store = _open_state(paths, state)
    active_fetcher, owns_fetcher = _open_fetcher(fetcher)
    try:
        old_task = store.get_task_by_scope(
            repo,
            _destination(args.dest),
            include_patterns=include,
            exclude_patterns=exclude,
        )
        verify = args.verify or (old_task.verify_mode if old_task is not None else "auto")
        max_connections = requested_connections or (
            old_task.max_connections if old_task is not None else DEFAULT_MAX_CONNECTIONS
        )
        config = RuntimeConfig(
            repo_type=repo.repo_type,
            revision=args.revision,
            include=tuple(include),
            exclude=tuple(exclude),
            source=args.source,
            max_connections=max_connections,
            proxy=args.proxy,
            verify=verify,
            prevent_sleep=not args.no_prevent_sleep,
            format=args.format,
            paths=paths,
        )

        if old_task is not None and args.revision is None:
            manifest = old_task.manifest
        else:
            service = metadata or _metadata_service(sources, args.source, env, proxy)
            resolved = service.resolve(repo, args.revision, token=token)
            manifest = _select_manifest(resolved, include, exclude)
            if not manifest.files:
                raise usage_error(
                    "no files matched the selection",
                    code="NO_FILES_SELECTED",
                    hint="Relax --include/--exclude or check the repository contents.",
                )

        task = store.create_or_reuse_task(
            manifest=manifest,
            dest_root=_destination(args.dest),
            requested_revision=args.revision,
            max_connections=max_connections,
            verify_mode=verify,
            include_patterns=include,
            exclude_patterns=exclude,
            allow_verify_change=args.verify is not None,
        )
        context["task_id"] = task.id
        writer.emit(
            "preflight",
            code="TASK_READY",
            message=f"selected {len(task.files)} file(s)",
            task_id=task.id,
            bytes_committed=task.bytes_committed,
            bytes_total=task.bytes_total,
            files_total=len(task.files),
            verify_mode=task.verify_mode,
            max_connections=max_connections,
            sleep_prevention=not args.no_prevent_sleep,
        )
        log_event(
            logger,
            "preflight",
            code="TASK_READY",
            message=f"selected {len(task.files)} file(s)",
            task_id=task.id,
        )
        return _execute_task(
            task,
            store=store,
            paths=paths,
            writer=writer,
            logger=logger,
            config=config,
            sources=sources,
            fetcher=active_fetcher,
            proxy=proxy,
            guard=guard,
            stop_event=stop_event,
            max_connections=requested_connections,
            source_id=args.source,
            coordinator_factory=coordinator_factory,
        )
    finally:
        if owns_fetcher:
            active_fetcher.close()
        if owns_store:
            store.close()


def _resume(
    args: argparse.Namespace,
    paths: AppPaths,
    env: Mapping[str, str],
    context: dict[str, Any],
    writer: EventWriter,
    *,
    state: StateStore | None,
    fetcher: Any,
    guard: Any,
    stop_event: threading.Event,
    coordinator_factory: Callable[..., Any] | None,
    logger: logging.Logger,
) -> int:
    task_id = _task_id_from_args(args)
    context["task_id"] = task_id
    requested_connections = _parse_optional_connections(args.max_connections)
    proxy = _build_proxy(args.proxy, env)
    sources = _build_sources(paths, env)
    sources.candidates(args.source)

    store, owns_store = _open_state(paths, state)
    active_fetcher, owns_fetcher = _open_fetcher(fetcher)
    try:
        task = store.get_task(task_id)
        if task is None:
            raise usage_error(
                f"task {task_id} was not found",
                code="TASK_NOT_FOUND",
                hint="Use 'hf-downloader list --state all' to find the full task UUID.",
            )
        context["task_id"] = task.id
        config = RuntimeConfig(
            repo_type=task.repo.repo_type,
            revision=task.requested_revision,
            include=task.include_patterns,
            exclude=task.exclude_patterns,
            source=args.source,
            max_connections=requested_connections or task.max_connections,
            proxy=args.proxy,
            verify=task.verify_mode,
            prevent_sleep=not args.no_prevent_sleep,
            format=args.format,
            paths=paths,
        )
        return _execute_task(
            task,
            store=store,
            paths=paths,
            writer=writer,
            logger=logger,
            config=config,
            sources=sources,
            fetcher=active_fetcher,
            proxy=proxy,
            guard=guard,
            stop_event=stop_event,
            max_connections=requested_connections,
            source_id=args.source,
            coordinator_factory=coordinator_factory,
        )
    finally:
        if owns_fetcher:
            active_fetcher.close()
        if owns_store:
            store.close()


def _execute_task(
    task: Any,
    *,
    store: StateStore,
    paths: AppPaths,
    writer: EventWriter,
    logger: logging.Logger,
    config: RuntimeConfig,
    sources: SourceManager,
    fetcher: Any,
    proxy: ProxyResolver,
    guard: Any,
    stop_event: threading.Event,
    max_connections: int | None,
    source_id: str,
    coordinator_factory: Callable[..., Any] | None,
) -> int:
    lock = TaskLock(paths.locks_dir, task.id)
    with lock:
        current = store.get_task(task.id) or task
        if current.status == "completed" and config.verify != "full":
            return _emit_completed(writer, logger, current, already_completed=True)

        if config.prevent_sleep:
            warning = guard.acquire(task.id, phase="downloading")
            if warning:
                writer.emit(
                    "state_changed",
                    code="SLEEP_INHIBIT_UNAVAILABLE",
                    message=str(warning),
                    task_id=task.id,
                    level="warning",
                )

        file_store = FileStore(Path(current.dest_root), current.id, chunk_size=config.chunk_size)
        factory = coordinator_factory or DownloadCoordinator
        progress = _ProgressReporter(
            store,
            task.id,
            writer,
            connections=max_connections if max_connections is not None else current.max_connections,
            received_bytes=lambda: sources.total_received_bytes,
        )
        coordinator = factory(
            store,
            sources,
            fetcher,
            proxy=proxy,
            chunk_size=config.chunk_size,
            max_connections=max_connections,
            source_id=source_id,
            stop_event=stop_event,
            event=writer.emit,
            verification_progress=progress.observe_verification,
        )
        progress.start()
        try:
            result = coordinator.run(current, files=file_store)
        finally:
            progress.close()
        snapshot = result if result is not None and hasattr(result, "status") else store.get_task(task.id)
        if snapshot is None:
            raise DownloaderError(
                "TASK_STATE_MISSING",
                f"task {task.id} disappeared while running",
                category=ErrorCategory.CONSISTENCY,
                exit_code=ExitCode.CONSISTENCY,
            )

        if snapshot.status == "completed" and not stop_event.is_set():
            return _emit_completed(writer, logger, snapshot, already_completed=False)
        if snapshot.status == "paused" or stop_event.is_set():
            message = "task paused; resume with the full task UUID"
            writer.error(
                code="INTERRUPTED",
                message=message,
                exit_code=int(ExitCode.INTERRUPTED),
                task_id=task.id,
                status="paused",
                bytes_committed=snapshot.bytes_committed,
                bytes_total=snapshot.bytes_total,
            )
            log_event(logger, "error", code="INTERRUPTED", message=message, task_id=task.id)
            return int(ExitCode.INTERRUPTED)

        exit_code = int(snapshot.last_exit_code or ExitCode.INTERNAL)
        code = snapshot.last_error_code or "TASK_FAILED"
        message = snapshot.last_error_message or f"task ended in state {snapshot.status}"
        writer.error(
            code=code,
            message=message,
            exit_code=exit_code,
            task_id=task.id,
            status=snapshot.status,
            bytes_committed=snapshot.bytes_committed,
            bytes_total=snapshot.bytes_total,
        )
        log_event(logger, "error", code=code, message=message, task_id=task.id)
        return exit_code


def _emit_completed(
    writer: EventWriter,
    logger: logging.Logger,
    task: Any,
    *,
    already_completed: bool,
) -> int:
    files_completed = sum(1 for item in task.files if item.status == "completed")
    verification_levels = {
        item.repo_path: item.verification_level or "pending" for item in task.files
    }
    size_only = sum(1 for level in verification_levels.values() if level == "size")
    unverified = sum(1 for level in verification_levels.values() if level == "none")
    notices = []
    if size_only:
        notices.append(f"仅大小校验：{size_only} 个文件的大小一致，未验证内容。")
    if unverified:
        notices.append(f"{unverified} 个文件没有可用的预期大小和摘要，未完成内容比对。")
    verification_notice = " ".join(notices) or None
    code = "ALREADY_COMPLETED" if already_completed else "COMPLETED"
    message = "task already completed" if already_completed else "download completed"
    writer.completed(
        code=code,
        message=message,
        exit_code=int(ExitCode.SUCCESS),
        task_id=task.id,
        status="completed",
        files_total=len(task.files),
        files_completed=files_completed,
        destination=task.dest_root,
        bytes_committed=task.bytes_committed,
        bytes_total=task.bytes_total,
        verify_mode=task.verify_mode,
        verification_levels=verification_levels,
        verification_notice=verification_notice,
    )
    log_event(
        logger,
        "completed",
        code=code,
        message=message,
        task_id=task.id,
        verify_mode=task.verify_mode,
        verification_notice=verification_notice,
    )
    return int(ExitCode.SUCCESS)


def _list_tasks(args: argparse.Namespace, paths: AppPaths, state: StateStore | None) -> int:
    if state is not None:
        tasks = state.list_tasks(args.state)
        write_task_list(tasks, output_format=args.format)
        return int(ExitCode.SUCCESS)
    with StateStore.open_or_create(paths.state_db) as store:
        tasks = store.list_tasks(args.state)
        write_task_list(tasks, output_format=args.format)
    return int(ExitCode.SUCCESS)


def _open_state(paths: AppPaths, state: StateStore | None) -> tuple[StateStore, bool]:
    if state is not None:
        return state, False
    return StateStore.open_or_create(paths.state_db), True


def _open_fetcher(fetcher: Any) -> tuple[Any, bool]:
    if fetcher is not None:
        return fetcher, False
    return HttpFetcher(), True


def _build_sources(paths: AppPaths, env: Mapping[str, str], *, token: str | None = None) -> SourceManager:
    custom = load_sources(paths.sources_file)
    profiles = build_default_sources(custom, environ=env)

    def token_provider() -> str | None:
        env_token = env.get("HF_TOKEN") or env.get("HUGGING_FACE_HUB_TOKEN")
        if env_token:
            return env_token
        try:
            from huggingface_hub import get_token
        except ImportError:
            return None
        return get_token()

    return SourceManager(profiles, token=token, token_provider=token_provider)


def _metadata_service(
    sources: SourceManager,
    source_id: str,
    env: Mapping[str, str],
    proxy: ProxyResolver | None = None,
) -> MetadataService:
    candidates = sources.candidates(source_id)
    profile = next((item for item in candidates if item.metadata_capable), None)
    if profile is None:
        profile = sources.get("official")
    return MetadataService(
        endpoint=profile.metadata_base or profile.resolve_base,
        allow_token=profile.auth_policy in {"official_only", "explicit_trusted"},
        metadata_source=profile.id,
        environ=env,
        proxy_resolver=proxy,
    )


def _build_proxy(value: str | None, env: Mapping[str, str]) -> ProxyResolver:
    explicit = None if value in (None, "auto") else value
    resolver = ProxyResolver(explicit=explicit, environ=env)
    if value is not None and value not in {"auto", "none", "system"}:
        # Validate the URL before metadata or network activity.
        resolver.resolve("https://huggingface.co")
    return resolver


def _resolve_token(args: argparse.Namespace, env: Mapping[str, str], secrets: list[str]) -> str | None:
    token = getattr(args, "token", None)
    env_name = getattr(args, "token_env", None)
    if token is not None:
        if not token:
            raise usage_error("--token must not be empty", code="INVALID_TOKEN")
        secrets.append(token)
        return token
    if env_name:
        token = env.get(env_name)
        if not token:
            raise usage_error(
                f"token environment variable {env_name} is not set or empty",
                code="TOKEN_ENV_MISSING",
            )
        secrets.append(token)
        return token
    env_token = env.get("HF_TOKEN") or env.get("HUGGING_FACE_HUB_TOKEN")
    if env_token:
        secrets.append(env_token)
    return env_token


def _select_manifest(manifest: Manifest, include: Sequence[str], exclude: Sequence[str]) -> Manifest:
    from .selection import FileSelector

    selector = FileSelector(include, exclude)
    selected = set(selector.select(manifest.files))
    files = tuple(item for item in manifest.files if item.path in selected)
    return Manifest(
        repo=manifest.repo,
        commit_sha=manifest.commit_sha,
        files=files,
        metadata_source=manifest.metadata_source,
    )


def _parse_optional_connections(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        return parse_max_connections(value)
    except DownloaderError as exc:
        raise usage_error(exc.message, code=exc.code, hint=exc.hint) from None


def _task_id_from_args(args: argparse.Namespace) -> str:
    positional = getattr(args, "task_id_positional", None)
    option = getattr(args, "task_id_option", None)
    if positional and option:
        raise usage_error(
            "provide the task UUID either positionally or with --task, not both",
            code="INVALID_TASK_ID",
        )
    raw = option or positional
    if not raw or not _UUID_RE.fullmatch(raw):
        raise usage_error(
            "resume requires a full canonical task UUID; ID prefixes are not supported",
            code="INVALID_TASK_ID",
            hint="Use 'hf-downloader list --state all' to find the full UUID.",
        )
    return str(uuid.UUID(raw))


def _destination(value: str | Path) -> Path:
    return Path(value).expanduser()


def _configure_logging(paths: AppPaths, secrets: list[str]) -> logging.Logger:
    try:
        logger = setup_logging(paths.state_dir)
    except OSError as exc:
        raise DownloaderError(
            "LOG_INIT_FAILED",
            "could not initialize the log directory",
            category=ErrorCategory.FILESYSTEM,
            exit_code=ExitCode.FILESYSTEM,
            hint="Check write permissions for the state directory.",
        ) from exc
    for handler in logger.handlers:
        if getattr(handler, "_hf_downloader_handler", False):
            handler.addFilter(_SecretFilter(secrets))
    return logger


def _emit_error(
    writer: EventWriter,
    *,
    code: str,
    message: str,
    exit_code: int,
    task_id: str | None,
    secrets: Sequence[str],
    hint: str | None = None,
    **fields: Any,
) -> None:
    safe_fields = {
        key: _redact(value, secrets) if isinstance(value, str) else value
        for key, value in fields.items()
    }
    writer.error(
        code=code,
        message=_redact(message, secrets),
        exit_code=exit_code,
        task_id=task_id,
        hint=_redact(hint, secrets) if hint else None,
        **safe_fields,
    )


def _log_failure(
    context: dict[str, Any],
    code: str,
    message: str,
    exit_code: int,
    secrets: Sequence[str],
) -> None:
    logger = context.get("logger")
    if logger is None:
        return
    log_event(
        logger,
        "error",
        code=code,
        message=_redact(message, secrets),
        task_id=context.get("task_id"),
        exit_code=exit_code,
    )


def _redact(value: str, secrets: Sequence[str]) -> str:
    result = value
    for secret in dict.fromkeys(item for item in secrets if item):
        result = result.replace(secret, "[REDACTED]")
    return result


def _initial_secrets(argv: Sequence[str], env: Mapping[str, str]) -> list[str]:
    values = [env[name] for name in ("HF_TOKEN", "HUGGING_FACE_HUB_TOKEN") if env.get(name)]
    for index, arg in enumerate(argv):
        if arg == "--token" and index + 1 < len(argv):
            values.append(argv[index + 1])
        elif arg.startswith("--token="):
            values.append(arg.split("=", 1)[1])
    return values


def _requested_format(argv: Sequence[str]) -> str | None:
    for index, arg in enumerate(argv):
        if arg == "--format" and index + 1 < len(argv):
            return argv[index + 1]
        if arg.startswith("--format="):
            return arg.split("=", 1)[1]
    return None


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
