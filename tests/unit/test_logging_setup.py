from __future__ import annotations

import logging
import os
import stat
from pathlib import Path

import pytest

from hf_downloader.logging_setup import (
    DEFAULT_LOG_BACKUP_COUNT,
    DEFAULT_LOG_MAX_BYTES,
    log_event,
    redact_sensitive_text,
    setup_logging,
)


@pytest.fixture(autouse=True)
def close_hf_handlers():
    yield
    logger = logging.getLogger("hf_downloader")
    for handler in list(logger.handlers):
        if getattr(handler, "_hf_downloader_handler", False):
            handler.close()
            logger.removeHandler(handler)


def test_default_rotation_is_10_mib_by_5_files() -> None:
    assert DEFAULT_LOG_MAX_BYTES == 10 * 1024 * 1024
    assert DEFAULT_LOG_BACKUP_COUNT == 5


def test_log_event_writes_expected_fields_and_redacts_secrets(tmp_path: Path) -> None:
    logger = setup_logging(tmp_path / "state")
    log_event(
        logger,
        "error",
        code="AUTH_FAILED",
        message=(
            "token hf_verysecret123456 "
            "Authorization: Bearer bearer-secret "
            "Cookie: session=cookie-secret "
            "proxy http://user:password@proxy.example:8080 "
            "signed https://cdn.example/f?sig=signature-secret"
        ),
        task_id="task-1",
        phase="downloading",
        file_id=7,
        source_id="official",
    )

    log_path = tmp_path / "state" / "logs" / "downloader.log"
    text = log_path.read_text(encoding="utf-8")
    assert "AUTH_FAILED" in text
    assert "task_id=task-1" in text
    assert "phase=downloading" in text
    assert "file_id=7" in text
    assert "source_id=official" in text
    for secret in (
        "hf_verysecret123456",
        "bearer-secret",
        "cookie-secret",
        "password",
        "signature-secret",
    ):
        assert secret not in text


def test_exception_traceback_is_redacted(tmp_path: Path) -> None:
    logger = setup_logging(tmp_path / "state")
    try:
        raise RuntimeError("Authorization: Bearer traceback-secret")
    except RuntimeError:
        log_event(logger, "error", code="INTERNAL", message="failure", exc_info=True)

    text = (tmp_path / "state" / "logs" / "downloader.log").read_text(encoding="utf-8")
    assert "Traceback (most recent call last)" in text
    assert "RuntimeError" in text
    assert "traceback-secret" not in text
    assert "Bearer [REDACTED]" in text


def test_progress_events_are_never_written_to_file(tmp_path: Path) -> None:
    logger = setup_logging(tmp_path / "state")
    log_event(logger, "progress", code="PROGRESS", message="high frequency", task_id="task-1")
    log_event(
        logger,
        {
            "event": "progress",
            "code": "PROGRESS",
            "message": "mapping high frequency",
            "task_id": "task-1",
        },
    )
    log_event(logger, "state_changed", code="STATE_CHANGED", message="persistent")

    text = (tmp_path / "state" / "logs" / "downloader.log").read_text(encoding="utf-8")
    assert "high frequency" not in text
    assert "mapping high frequency" not in text
    assert "STATE_CHANGED" in text


def test_size_rotation_keeps_configured_history(tmp_path: Path) -> None:
    logger = setup_logging(tmp_path / "state", max_bytes=700, backup_count=2)
    for index in range(60):
        log_event(logger, "state_changed", code=f"EVENT_{index}", message="x" * 80)

    log_dir = tmp_path / "state" / "logs"
    names = {path.name for path in log_dir.glob("downloader.log*")}
    assert "downloader.log" in names
    assert "downloader.log.1" in names
    assert "downloader.log.2" in names
    assert "downloader.log.3" not in names
    assert all(path.stat().st_size <= 700 for path in log_dir.glob("downloader.log*"))


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_log_directory_and_file_are_private(tmp_path: Path) -> None:
    setup_logging(tmp_path / "state")
    log_dir = tmp_path / "state" / "logs"
    log_file = log_dir / "downloader.log"
    assert stat.S_IMODE(log_dir.stat().st_mode) & 0o077 == 0
    assert stat.S_IMODE(log_file.stat().st_mode) & 0o077 == 0


@pytest.mark.parametrize(
    ("text", "forbidden"),
    [
        ("HF_TOKEN=hf_abcdefghijklmnop", "hf_abcdefghijklmnop"),
        ("Cookie: a=secret; b=two", "secret"),
        ("http://user:passw0rd@proxy:8080", "passw0rd"),
        ("https://x/y?X-Amz-Signature=abc123&q=1", "abc123"),
        ("https://x/y?access_token=token123&q=1", "token123"),
    ],
)
def test_redact_sensitive_text_covers_common_credentials(text: str, forbidden: str) -> None:
    redacted = redact_sensitive_text(text)
    assert forbidden not in redacted
