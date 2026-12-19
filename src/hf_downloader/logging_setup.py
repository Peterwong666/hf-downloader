"""File logging, rotation and credential redaction."""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

LOG_DIRECTORY_NAME = "logs"
LOG_FILE_NAME = "downloader.log"
DEFAULT_LOG_MAX_BYTES = 10 * 1024 * 1024
DEFAULT_LOG_BACKUP_COUNT = 5

_ANSI_ESCAPE_RE = re.compile(
    r"(?:\x1b\][^\x07\x1b]*(?:\x07|\x1b\\))"
    r"|\x1b\[[0-?]*[ -/]*[@-~]"
    r"|\x1b[@-Z\\-_]"
)
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_URL_USERINFO_RE = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@?#]+@")
_AUTHORIZATION_RE = re.compile(r"(?im)\b(authorization\s*[:=]\s*)(bearer|basic)?\s*[^\r\n,;]+")
_COOKIE_RE = re.compile(r"(?im)\b(set-cookie|cookie)\s*[:=]\s*[^\r\n]+")
_SENSITIVE_QUERY_RE = re.compile(
    r"(?i)([?&][a-z0-9_.-]*(?:sig|signature|token|credential|secret|password|passwd|"
    r"api[_-]?key|key|auth)[a-z0-9_.-]*=)([^&#\s\"']*)"
)
_SENSITIVE_ASSIGNMENT_RE = re.compile(
    r"(?i)\b([a-z0-9_.-]*(?:token|password|passwd|secret|api[_-]?key|cookie)[a-z0-9_.-]*)"
    r"(\s*[:=]\s*)([^\s&,;\"']+)"
)
_BEARER_RE = re.compile(r"(?i)\b(bearer\s+)[a-z0-9._~+/=-]+")
_BASIC_RE = re.compile(r"(?i)\b(basic\s+)[a-z0-9+/=]+")
_HF_TOKEN_RE = re.compile(r"\bhf_[A-Za-z0-9_-]{6,}\b")

_LEVELS = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
    "warn": logging.WARNING,
    "error": logging.ERROR,
    "critical": logging.CRITICAL,
}
_PROGRESS_EVENTS = {"progress", "file_progress"}
_LOG_CONTEXT_DEFAULTS = {
    "event_code": "-",
    "task_id": "-",
    "phase": "-",
    "file_id": "-",
    "source_id": "-",
}


def redact_sensitive_text(text: str, *, single_line: bool = True) -> str:
    """Remove credentials and terminal control sequences from text.

    ``single_line`` is used for terminal/JSON event messages.  File logging
    keeps newlines so exception tracebacks remain readable.
    """

    if not isinstance(text, str):
        text = str(text)
    text = text.replace("\r", "")

    text = _ANSI_ESCAPE_RE.sub("", text)
    text = _CONTROL_RE.sub("", text)
    text = _URL_USERINFO_RE.sub(r"\1***@", text)

    def replace_authorization(match: re.Match[str]) -> str:
        scheme = (match.group(2) or "").lower()
        if scheme == "bearer":
            return f"{match.group(1)}Bearer [REDACTED]"
        if scheme == "basic":
            return f"{match.group(1)}Basic [REDACTED]"
        return f"{match.group(1)}[REDACTED]"

    text = _AUTHORIZATION_RE.sub(replace_authorization, text)
    text = _COOKIE_RE.sub(r"\1: [REDACTED]", text)
    text = _SENSITIVE_QUERY_RE.sub(r"\1[REDACTED]", text)
    text = _SENSITIVE_ASSIGNMENT_RE.sub(r"\1\2[REDACTED]", text)
    text = _BEARER_RE.sub(r"\1[REDACTED]", text)
    text = _BASIC_RE.sub(r"\1[REDACTED]", text)
    text = _HF_TOKEN_RE.sub("hf_[REDACTED]", text)
    if single_line:
        text = text.replace("\n", " ").replace("\t", " ")
    return text


class SensitiveDataFilter(logging.Filter):
    """Redact simple log messages before formatting.

    The formatter also redacts the final rendered record, including arguments
    and exception tracebacks.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str) and not record.args:
            record.msg = redact_sensitive_text(record.msg, single_line=False)
        if record.exc_text:
            record.exc_text = redact_sensitive_text(record.exc_text, single_line=False)
        for attribute in ("task_id", "phase", "source_id", "event_code"):
            value = getattr(record, attribute, None)
            if isinstance(value, str):
                setattr(record, attribute, redact_sensitive_text(value, single_line=False))
        return True


class _TaskLogFormatter(logging.Formatter):
    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        return datetime.fromtimestamp(record.created, UTC).isoformat()

    def format(self, record: logging.LogRecord) -> str:
        for attribute, default in _LOG_CONTEXT_DEFAULTS.items():
            if not hasattr(record, attribute):
                setattr(record, attribute, default)
        rendered = super().format(record)
        return redact_sensitive_text(rendered, single_line=False)


class _PrivateRotatingFileHandler(RotatingFileHandler):
    def _open(self):  # type: ignore[override]
        stream = super()._open()
        try:
            os.chmod(self.baseFilename, 0o600)
        except OSError:
            pass
        return stream


def get_logger(name: str | None = None) -> logging.Logger:
    """Return the configured application logger or one of its children."""

    base = logging.getLogger("hf_downloader")
    return base if not name else base.getChild(name)


def setup_logging(
    state_dir: str | os.PathLike[str],
    *,
    level: str | int = logging.INFO,
    max_bytes: int = DEFAULT_LOG_MAX_BYTES,
    backup_count: int = DEFAULT_LOG_BACKUP_COUNT,
    logger_name: str = "hf_downloader",
) -> logging.Logger:
    """Configure ``<state_dir>/logs/downloader.log``.

    The handler rotates at ``max_bytes`` and retains ``backup_count`` rotated
    files.  Repeated setup calls replace only handlers previously installed by
    this function for the same logger.
    """

    if max_bytes <= 0:
        raise ValueError("max_bytes must be positive")
    if backup_count < 0:
        raise ValueError("backup_count must be >= 0")

    state_path = Path(state_dir)
    log_dir = state_path / LOG_DIRECTORY_NAME
    log_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(log_dir, 0o700)
    except OSError:
        pass

    log_path = log_dir / LOG_FILE_NAME
    handler = _PrivateRotatingFileHandler(
        log_path,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    handler._hf_downloader_handler = True  # type: ignore[attr-defined]
    handler.setLevel(level)
    handler.addFilter(SensitiveDataFilter())
    handler.setFormatter(
        _TaskLogFormatter(
            "%(asctime)s %(levelname)s event=%(event_code)s task_id=%(task_id)s "
            "phase=%(phase)s file_id=%(file_id)s source_id=%(source_id)s %(message)s"
        )
    )

    logger = logging.getLogger(logger_name)
    logger.setLevel(level)
    logger.propagate = False
    for existing in list(logger.handlers):
        if getattr(existing, "_hf_downloader_handler", False):
            existing.close()
            logger.removeHandler(existing)
    logger.addHandler(handler)
    try:
        os.chmod(log_path, 0o600)
    except OSError:
        pass
    return logger


def _level_number(level: str | int | None, event_name: str | None) -> int:
    if isinstance(level, int):
        return level
    if level is not None:
        return _LEVELS.get(level.lower(), logging.INFO)
    if event_name == "error":
        return logging.ERROR
    if event_name in {"retry", "source_changed"}:
        return logging.WARNING
    return logging.INFO


def log_event(
    logger: logging.Logger,
    event: str | Mapping[str, Any] | None = None,
    *,
    code: str | None = None,
    message: str | None = None,
    level: str | int | None = None,
    task_id: str | None = None,
    phase: str | None = None,
    file_id: int | str | None = None,
    source_id: str | None = None,
    exc_info: bool | BaseException | tuple[Any, ...] | None = None,
    **fields: Any,
) -> None:
    """Write one persistent task event; high-frequency progress is ignored."""

    data: Mapping[str, Any] = event if isinstance(event, Mapping) else {}
    event_name = data.get("event") if data else event
    if event_name is not None:
        event_name = str(event_name)
    event_code = code or data.get("code")
    if event_code is None and event_name:
        event_code = event_name.upper()
    event_code = str(event_code or "EVENT")

    if event_name and event_name.lower() in _PROGRESS_EVENTS:
        return
    if event_code.upper() in {"PROGRESS", "FILE_PROGRESS"}:
        return

    if message is None:
        message = data.get("message", "")
    if level is None:
        level = data.get("level")
    if task_id is None:
        task_id = data.get("task_id")
    if phase is None:
        phase = data.get("phase")
    if file_id is None:
        file_id = data.get("file_id")
    if source_id is None:
        source_id = data.get("source_id")

    extras: list[str] = []
    for key, value in sorted(fields.items()):
        if value is not None and key != "exc_info":
            extras.append(f"{key}={value}")
    if extras:
        message = f"{message} {' '.join(extras)}".rstrip()

    if isinstance(exc_info, BaseException):
        exc_info = (type(exc_info), exc_info, exc_info.__traceback__)

    logger.log(
        _level_number(level, event_name),
        "%s",
        message,
        exc_info=exc_info,
        extra={
            "event_code": event_code,
            "task_id": "-" if task_id is None else str(task_id),
            "phase": "-" if phase is None else str(phase),
            "file_id": "-" if file_id is None else str(file_id),
            "source_id": "-" if source_id is None else str(source_id),
        },
    )
