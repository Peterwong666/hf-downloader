"""Machine-readable JSONL events, plain output and human progress display."""

from __future__ import annotations

import json
import sys
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

from .logging_setup import redact_sensitive_text
from .progress import ProgressSnapshot, format_bytes, format_duration

COMMON_EVENT_FIELDS = (
    "timestamp",
    "task_id",
    "event",
    "level",
    "code",
    "message",
    "bytes_committed",
    "bytes_total",
    "file_path",
    "source_id",
)
_LIST_HEADERS = (
    "TASK ID",
    "REPO",
    "DEST",
    "STATE",
    "COMMITTED/TOTAL",
    "UPDATED",
    "LAST ERROR",
)
_LEVELS = {"debug": "debug", "info": "info", "warning": "warning", "warn": "warning", "error": "error"}
_ALLOWED_EVENTS = frozenset(
    {
        "preflight",
        "state_changed",
        "progress",
        "source_changed",
        "retry",
        "verification",
        "completed",
        "error",
    }
)
_COMPLETED_DEFAULTS = {
    "status": "completed",
    "files_total": None,
    "files_completed": None,
    "destination": None,
}


def _stream_is_tty(stream: TextIO | None) -> bool:
    if stream is None:
        return False
    try:
        return bool(stream.isatty())
    except (AttributeError, OSError, ValueError):
        return False


def resolve_output_format(
    requested: str = "auto",
    *,
    stream: TextIO | None = None,
    is_tty: bool | None = None,
) -> str:
    """Resolve ``auto`` to human on a TTY and plain otherwise."""

    value = (requested or "auto").lower()
    if value == "auto":
        target = sys.stdout if stream is None else stream
        tty = _stream_is_tty(target) if is_tty is None else is_tty
        return "human" if tty else "plain"
    if value not in {"json", "plain", "human"}:
        raise ValueError("output format must be auto, json, plain or human")
    return value


def sanitize_message(message: Any) -> str:
    """Return a single-line, credential-free event message."""

    return redact_sensitive_text("" if message is None else str(message), single_line=True)


def _json_safe(value: Any) -> Any:
    if isinstance(value, Path):
        return sanitize_message(str(value))
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC).isoformat()
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_json_safe(item) for item in value]
    if isinstance(value, str):
        return sanitize_message(value)
    if value is None or isinstance(value, (int, float, bool)):
        return value
    return sanitize_message(str(value))


def _timestamp_value(clock_value: Any) -> str:
    if isinstance(clock_value, datetime):
        value = clock_value
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC).isoformat()
    if isinstance(clock_value, (int, float)):
        return datetime.fromtimestamp(clock_value, UTC).isoformat()
    if isinstance(clock_value, str):
        value = datetime.fromisoformat(clock_value.replace("Z", "+00:00"))
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.astimezone(UTC).isoformat()
    raise TypeError("clock must return datetime, numeric epoch seconds or an ISO timestamp")


class EventWriter:
    """Write one JSON object per event line or render readable output."""

    def __init__(
        self,
        format: str = "auto",
        stream: TextIO | None = None,
        clock: Any = None,
        *,
        is_tty: bool | None = None,
        progress_interval: float = 0.1,
        output_format: str | None = None,
    ) -> None:
        if output_format is not None:
            format = output_format
        self.stream = sys.stdout if stream is None else stream
        self.clock = clock or (lambda: datetime.now(UTC))
        self.format = resolve_output_format(format, stream=self.stream, is_tty=is_tty)
        self._is_tty = _stream_is_tty(self.stream) if is_tty is None else is_tty
        self._cursor_control = self.format == "human" and self._is_tty
        self._progress_interval = progress_interval
        self._active_progress = False
        self._last_progress_at: float | None = None
        self._last_progress_line: str | None = None
        self._last_progress_phase: str | None = None

    def _now(self) -> tuple[str, float]:
        value = self.clock()
        timestamp = _timestamp_value(value)
        if isinstance(value, datetime):
            epoch = value.timestamp()
        elif isinstance(value, (int, float)):
            epoch = float(value)
        else:
            epoch = datetime.fromisoformat(timestamp).timestamp()
        return timestamp, epoch

    def emit(
        self,
        event: str,
        *,
        code: str | None = None,
        message: str = "",
        level: str | None = None,
        task_id: str | None = None,
        bytes_committed: int | None = None,
        bytes_total: int | None = None,
        file_path: str | None = None,
        source_id: str | None = None,
        exit_code: int | None = None,
        progress: ProgressSnapshot | None = None,
        force_progress: bool = False,
        **fields: Any,
    ) -> dict[str, Any]:
        """Emit an event and return its normalized JSON-compatible mapping."""

        if event not in _ALLOWED_EVENTS:
            raise ValueError(f"unsupported event: {event}")
        timestamp, now = self._now()
        if progress is not None:
            if bytes_committed is None:
                bytes_committed = progress.bytes_committed
            if bytes_total is None:
                bytes_total = progress.bytes_total
            if file_path is None:
                file_path = progress.current_file
            if source_id is None:
                source_id = progress.source_id

        if level is None:
            if event == "error":
                level = "error"
            elif event in {"retry", "source_changed"}:
                level = "warning"
            else:
                level = "info"
        level = _LEVELS.get(str(level).lower(), "info")

        if event in {"completed", "error"} and exit_code is None:
            exit_code = 0 if event == "completed" else 1
        if event == "completed":
            fields = {**_COMPLETED_DEFAULTS, **fields}

        payload: dict[str, Any] = {
            "timestamp": timestamp,
            "task_id": None if task_id is None else str(task_id),
            "event": event,
            "level": level,
            "code": sanitize_message(code or event.upper()),
            "message": sanitize_message(message),
            "bytes_committed": bytes_committed,
            "bytes_total": bytes_total,
            "file_path": None if file_path is None else sanitize_message(str(file_path)),
            "source_id": None if source_id is None else sanitize_message(str(source_id)),
        }
        if exit_code is not None or event in {"completed", "error"}:
            payload["exit_code"] = exit_code
        for key, value in fields.items():
            if key in payload or key == "exc_info":
                continue
            payload[key] = _json_safe(value)

        if self.format == "json":
            self.stream.write(json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n")
        elif self.format == "plain":
            self.stream.write(self._format_plain(payload) + "\n")
        elif event == "progress":
            self._write_progress(payload, progress, now, force=force_progress)
        else:
            self._write_persistent(payload)
        self.stream.flush()
        return payload

    def progress(
        self,
        snapshot: ProgressSnapshot,
        *,
        task_id: str | None = None,
        code: str = "PROGRESS",
        message: str = "",
        force: bool = False,
        **fields: Any,
    ) -> dict[str, Any]:
        return self.emit(
            "progress",
            task_id=task_id,
            code=code,
            message=message,
            progress=snapshot,
            force_progress=force,
            **fields,
        )

    def completed(
        self,
        *,
        code: str = "COMPLETED",
        message: str = "completed",
        exit_code: int = 0,
        task_id: str | None = None,
        status: str | None = "completed",
        files_total: int | None = None,
        files_completed: int | None = None,
        destination: str | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        return self.emit(
            "completed",
            code=code,
            message=message,
            exit_code=exit_code,
            task_id=task_id,
            status=status,
            files_total=files_total,
            files_completed=files_completed,
            destination=destination,
            **fields,
        )

    def error(
        self,
        *,
        code: str = "ERROR",
        message: str = "",
        exit_code: int = 1,
        task_id: str | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        return self.emit(
            "error",
            code=code,
            message=message,
            exit_code=exit_code,
            task_id=task_id,
            **fields,
        )

    def _format_plain(self, payload: Mapping[str, Any]) -> str:
        line = (f"{payload['timestamp']} {payload['level'].upper()} {payload['code']} {payload['message']}").rstrip()
        context: list[str] = []
        for key in ("task_id", "source_id", "file_path", "exit_code", "verify_mode", "verification_notice"):
            value = payload.get(key)
            if value is not None:
                context.append(f"{key}={value}")
        levels = payload.get("verification_levels")
        if isinstance(levels, Mapping) and levels:
            rendered = ",".join(f"{path}={level}" for path, level in levels.items())
            context.append(f"verification={rendered}")
        if context:
            line = f"{line} {' '.join(context)}"
        return line

    def _progress_line(self, payload: Mapping[str, Any], snapshot: ProgressSnapshot | None) -> str:
        if snapshot is not None:
            committed = snapshot.bytes_committed
            total = snapshot.bytes_total
            remaining = snapshot.bytes_remaining
            percent = snapshot.percent
            current = snapshot.current_bps
            average = snapshot.average_bps
            eta = snapshot.eta_text
            reason = snapshot.eta_reason
            elapsed = snapshot.elapsed_seconds
            connections = snapshot.connections
            source = snapshot.source_id
            current_file = snapshot.current_file
            phase = snapshot.phase
            verification_read = snapshot.verification_bytes_read
            verification_total = snapshot.verification_bytes_total
        else:
            committed = payload.get("bytes_committed")
            total = payload.get("bytes_total")
            remaining = None if total is None or committed is None else max(0, total - committed)
            percent = None if not total else min(100.0, committed * 100.0 / total)
            current = average = None
            eta = "--"
            reason = None
            elapsed = None
            connections = payload.get("connections")
            source = payload.get("source_id")
            current_file = payload.get("file_path")
            phase = str(payload.get("phase") or "downloading")
            verification_read = verification_total = None

        percent_text = "--" if percent is None else f"{percent:.1f}%"
        parts = [
            f"阶段：{phase}",
            f"总进度：{format_bytes(committed)} / {format_bytes(total)}（{percent_text}）",
            f"剩余：{format_bytes(remaining)}",
            f"当前文件：{current_file or '--'}",
            f"当前速度：{format_bytes(current)}/s",
            f"平均速度：{format_bytes(average)}/s",
            f"ETA：{eta}",
            f"已耗时：{format_duration(elapsed)}",
            f"连接：{connections if connections is not None else '--'}",
            f"来源：{source or '--'}",
        ]
        if payload.get("task_id") is not None:
            parts.insert(0, f"任务：{payload['task_id']}")
        if reason:
            parts.append(f"原因：{reason}")
        if verification_read is not None:
            parts.append(f"校验已读：{format_bytes(verification_read)} / {format_bytes(verification_total)}")
        verification_bps = payload.get("verification_bps")
        if verification_bps is not None:
            parts.append(f"校验速度：{format_bytes(verification_bps)}/s")
        return " | ".join(parts)

    def _write_progress(
        self,
        payload: Mapping[str, Any],
        snapshot: ProgressSnapshot | None,
        now: float,
        *,
        force: bool,
    ) -> None:
        line = self._progress_line(payload, snapshot)
        phase = snapshot.phase if snapshot is not None else payload.get("phase")
        phase_changed = phase != self._last_progress_phase
        if (
            not force
            and not phase_changed
            and self._last_progress_at is not None
            and now - self._last_progress_at < self._progress_interval
        ):
            self._last_progress_line = line
            return

        if self._cursor_control:
            self.stream.write("\r\x1b[2K" + line)
            self._active_progress = True
        else:
            self.stream.write(line + "\n")
        self._last_progress_at = now
        self._last_progress_line = line
        self._last_progress_phase = phase

    def _write_persistent(self, payload: Mapping[str, Any]) -> None:
        terminal = payload["event"] in {"completed", "error"}
        if self._cursor_control and self._active_progress:
            self.stream.write("\r\x1b[2K")
        self.stream.write(self._format_plain(payload) + "\n")
        if terminal:
            self._active_progress = False
            self._last_progress_line = None
            return
        if self._cursor_control and self._active_progress and self._last_progress_line:
            self.stream.write("\r\x1b[2K" + self._last_progress_line)

    def close(self) -> None:
        if self._cursor_control and self._active_progress:
            self.stream.write("\n")
            self._active_progress = False
        self.stream.flush()

    def __enter__(self) -> EventWriter:
        return self

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self.close()


def _task_mapping(task: Any) -> dict[str, Any]:
    if isinstance(task, Mapping):
        return dict(task)
    if hasattr(task, "list_dict"):
        return dict(task.list_dict())
    if hasattr(task, "to_dict"):
        return dict(task.to_dict())
    return {
        "id": getattr(task, "id", None),
        "repo_type": getattr(getattr(task, "repo", None), "repo_type", None),
        "repo_id": getattr(getattr(task, "repo", None), "repo_id", None),
        "dest_root": getattr(task, "dest_root", None),
        "status": getattr(task, "status", None),
        "bytes_committed": getattr(task, "bytes_committed", None),
        "bytes_total": getattr(task, "bytes_total", None),
        "progress_percent": getattr(task, "progress_percent", None),
        "updated_at": getattr(task, "updated_at", None),
        "last_error_code": getattr(task, "last_error_code", None),
    }


def _task_table_row(task: Any) -> list[str]:
    row = _task_mapping(task)
    committed = row.get("bytes_committed")
    total = row.get("bytes_total")
    progress = row.get("progress_percent")
    committed_total = f"{format_bytes(committed)} / {format_bytes(total)}"
    if progress is not None:
        committed_total += f" ({float(progress):.1f}%)"
    return [
        str(row.get("id") or "-"),
        str(row.get("repo_id") or "-"),
        str(row.get("dest_root") or "-"),
        str(row.get("status") or "-"),
        committed_total,
        str(row.get("updated_at") or "-"),
        str(row.get("last_error_code") or "-"),
    ]


def render_task_list(tasks: Iterable[Any], output_format: str = "table") -> str:
    """Render task snapshots as one JSON object or a fixed-column table."""

    fmt = (output_format or "table").lower()
    if fmt == "json":
        rows = [_json_safe(_task_mapping(task)) for task in tasks]
        return json.dumps({"tasks": rows}, ensure_ascii=False, separators=(",", ":"))
    if fmt not in {"table", "human", "plain", "auto"}:
        raise ValueError("list format must be table or json")

    body = [_task_table_row(task) for task in tasks]
    rows = [list(_LIST_HEADERS), *body]
    widths = [max(len(row[index]) for row in rows) for index in range(len(_LIST_HEADERS))]
    lines = []
    for row in rows:
        line = "  ".join(value.ljust(widths[index]) for index, value in enumerate(row)).rstrip()
        lines.append(line)
    return "\n".join(lines)


def write_task_list(
    tasks: Iterable[Any],
    output_format: str = "table",
    stream: TextIO | None = None,
) -> str:
    """Write the rendered list plus a newline and return the rendered text."""

    text = render_task_list(tasks, output_format)
    target = sys.stdout if stream is None else stream
    target.write(text + "\n")
    target.flush()
    return text


def render_paths(paths: Any, output_format: str = "plain") -> str:
    """Render AppPaths or a path mapping as JSON or ``key: value`` lines."""

    if isinstance(paths, Mapping):
        data = dict(paths)
    elif hasattr(paths, "as_dict"):
        data = dict(paths.as_dict())
    else:
        data = {
            "state_database": getattr(paths, "state_db", None),
            "log_directory": getattr(paths, "log_dir", None),
            "sources_file": getattr(paths, "sources_file", None),
        }
    data = {key: str(value) for key, value in data.items()}
    fmt = (output_format or "plain").lower()
    if fmt == "json":
        return json.dumps(_json_safe(data), ensure_ascii=False, separators=(",", ":"))
    if fmt in {"plain", "human", "auto", "table"}:
        return "\n".join(f"{key}: {value}" for key, value in data.items())
    raise ValueError("paths format must be plain or json")
