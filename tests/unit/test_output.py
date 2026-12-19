from __future__ import annotations

import io
import json
import sys
from datetime import UTC, datetime
from typing import Any

import pytest

from hf_downloader.output import (
    COMMON_EVENT_FIELDS,
    EventWriter,
    render_paths,
    render_task_list,
    resolve_output_format,
    sanitize_message,
    write_task_list,
)
from hf_downloader.progress import ProgressTracker


class FixedClock:
    def __init__(self) -> None:
        self.value = datetime(2026, 12, 18, 12, 0, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.value


class TTYStream(io.StringIO):
    def isatty(self) -> bool:
        return True


def task_row(**overrides: Any) -> dict[str, Any]:
    row = {
        "id": "11111111-1111-4111-8111-111111111111",
        "repo_type": "model",
        "repo_id": "org/model",
        "dest_root": "/tmp/models",
        "status": "downloading",
        "bytes_committed": 1024,
        "bytes_total": 4096,
        "progress_percent": 25.0,
        "updated_at": "2026-12-18T11:59:00+00:00",
        "last_error_code": None,
    }
    row.update(overrides)
    return row


def test_resolve_output_format_auto_uses_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    assert resolve_output_format("auto", stream=TTYStream()) == "human"
    assert resolve_output_format("auto", stream=io.StringIO()) == "plain"
    monkeypatch.setattr(sys, "stdout", TTYStream())
    assert resolve_output_format("auto") == "human"
    assert resolve_output_format("json", stream=TTYStream()) == "json"
    assert resolve_output_format("human", stream=io.StringIO()) == "human"
    with pytest.raises(ValueError):
        resolve_output_format("yaml", stream=io.StringIO())


def test_json_lines_have_every_common_field_and_terminal_exit_code() -> None:
    stream = io.StringIO()
    writer = EventWriter(format="json", stream=stream, clock=FixedClock())

    preflight = writer.emit("preflight", code="PREFLIGHT_STARTED", message="checking")
    progress = writer.emit(
        "progress",
        task_id="task-1",
        code="PROGRESS",
        message="",
        bytes_committed=10,
        bytes_total=None,
    )
    completed = writer.emit(
        "completed",
        task_id="task-1",
        code="COMPLETED",
        message="done",
        status="completed",
        files_total=2,
        files_completed=2,
        destination="/tmp/models",
    )

    lines = stream.getvalue().splitlines()
    assert len(lines) == 3
    decoded = [json.loads(line) for line in lines]
    for event in decoded:
        assert set(COMMON_EVENT_FIELDS) <= set(event)
        assert event["timestamp"] == "2026-12-18T12:00:00+00:00"
        assert event["level"] in {"info", "warning", "error"}
    assert preflight["task_id"] is None
    assert preflight["bytes_committed"] is None
    assert preflight["bytes_total"] is None
    assert preflight["file_path"] is None
    assert preflight["source_id"] is None
    assert "exit_code" not in preflight
    assert progress["task_id"] == "task-1"
    assert progress["bytes_committed"] == 10
    assert progress["bytes_total"] is None
    assert completed["exit_code"] == 0
    assert completed["status"] == "completed"
    assert completed["files_total"] == 2
    assert completed["files_completed"] == 2
    assert completed["destination"] == "/tmp/models"

    error = writer.emit("error", code="DISK_FULL", message="no space", exit_code=4)
    assert error["level"] == "error"
    assert error["exit_code"] == 4
    assert json.loads(stream.getvalue().splitlines()[-1])["exit_code"] == 4


def test_event_name_enum_and_completed_summary_fields_are_required() -> None:
    stream = io.StringIO()
    writer = EventWriter(format="json", stream=stream, clock=FixedClock())

    with pytest.raises(ValueError, match="unsupported event"):
        writer.emit("file_completed")

    completed = writer.completed(task_id="task-1")
    assert completed["status"] == "completed"
    assert completed["files_total"] is None
    assert completed["files_completed"] is None
    assert completed["destination"] is None
    assert completed["exit_code"] == 0
    assert len(stream.getvalue().splitlines()) == 1


def test_string_clock_timestamp_is_normalized_to_aware_iso_8601() -> None:
    writer = EventWriter(
        format="json",
        stream=io.StringIO(),
        clock=lambda: "2026-12-18T12:00:00",
    )
    event = writer.emit("preflight")
    assert event["timestamp"] == "2026-12-18T12:00:00+00:00"


def test_json_message_is_single_line_and_redacted() -> None:
    stream = io.StringIO()
    writer = EventWriter(format="json", stream=stream, clock=FixedClock())
    secret_message = (
        "token hf_verysecret123456\n"
        "Authorization: Bearer abc.def.token\n"
        "Cookie: session=cookie-secret\n"
        "http://user:password@proxy.example:8080\n"
        "https://cdn.example/file?X-Amz-Signature=signature-value&X-Amz-Date=20261218T000000Z\n"
        "after\x1b[2J"
    )
    event = writer.emit("error", code="AUTH_FAILED", message=secret_message, exit_code=3)
    output = stream.getvalue()
    assert len(output.splitlines()) == 1
    assert not any(char in output for char in ("\x1b", "\r"))
    for secret in (
        "hf_verysecret123456",
        "abc.def.token",
        "cookie-secret",
        "password",
        "signature-value",
    ):
        assert secret not in output
    assert event["message"] == sanitize_message(secret_message)
    assert "X-Amz-Date=20261218T000000Z" in event["message"]


def test_plain_line_has_timezone_level_code_and_no_control_sequences() -> None:
    stream = io.StringIO()
    writer = EventWriter(format="plain", stream=stream, clock=FixedClock())
    writer.emit(
        "error",
        task_id="task-1",
        code="DISK_FULL",
        message="no space\x1b[31m\nsecond line",
        exit_code=4,
    )
    line = stream.getvalue()
    assert line.startswith("2026-12-18T12:00:00+00:00 ERROR DISK_FULL")
    assert "task_id=task-1" in line
    assert "no space second line" in line
    assert "second line" in line
    assert "\n" not in line.rstrip("\n")
    assert "\x1b" not in line
    assert "\r" not in line


def test_list_json_is_one_object_and_render_table_has_required_columns() -> None:
    unknown_total = task_row(bytes_total=None, progress_percent=None, last_error_code="NETWORK_DOWN")
    json_text = render_task_list([unknown_total], output_format="json")
    parsed = json.loads(json_text)
    assert set(parsed) == {"tasks"}
    assert len(parsed["tasks"]) == 1
    assert parsed["tasks"][0]["id"] == unknown_total["id"]
    assert parsed["tasks"][0]["progress_percent"] is None
    assert "\n" not in json_text

    table = render_task_list([unknown_total], output_format="table")
    for heading in ("TASK ID", "REPO", "DEST", "STATE", "COMMITTED/TOTAL", "UPDATED", "LAST ERROR"):
        assert heading in table
    assert unknown_total["id"] in table
    assert "org/model" in table
    assert "/tmp/models" in table
    assert "downloading" in table
    assert "NETWORK_DOWN" in table

    stream = io.StringIO()
    written = write_task_list([unknown_total], output_format="json", stream=stream)
    assert written == json_text
    assert stream.getvalue() == json_text + "\n"


def test_paths_json_uses_same_field_names() -> None:
    paths = {
        "state_database": "/tmp/state/state.sqlite3",
        "log_directory": "/tmp/state/logs",
        "sources_file": "/tmp/state/sources.json",
    }
    parsed = json.loads(render_paths(paths, output_format="json"))
    assert parsed == paths
    plain = render_paths(paths, output_format="plain")
    assert "state_database: /tmp/state/state.sqlite3" in plain
    assert "log_directory: /tmp/state/logs" in plain


def test_human_progress_uses_refresh_line_and_persistent_event_lines() -> None:
    stream = TTYStream()
    clock = FixedClock()
    writer = EventWriter(format="human", stream=stream, clock=clock)
    tracker = ProgressTracker(bytes_total=4096, clock=lambda: 0.0)
    tracker.update(1024, phase="downloading", current_file="model.bin", source_id="official", connections=8)

    writer.emit("progress", task_id="task-1", progress=tracker.snapshot())
    writer.emit("retry", task_id="task-1", code="RETRY_WAIT", message="waiting for retry", level="warning")
    writer.emit(
        "completed",
        task_id="task-1",
        code="COMPLETED",
        message="finished",
        destination="/tmp/models",
    )
    writer.close()

    output = stream.getvalue()
    assert "\x1b[2K" in output
    assert "当前文件" in output
    assert "model.bin" in output
    assert "RETRY_WAIT" in output
    assert "waiting for retry" in output
    assert "COMPLETED" in output
    assert "finished" in output
    assert output.count("\n") >= 2
