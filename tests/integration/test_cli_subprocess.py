from __future__ import annotations

import hashlib
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from hf_downloader.config import default_paths

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA = b"local-cli-download-" * 8
COMMIT = "d" * 40


class _HubHandler(BaseHTTPRequestHandler):
    requests: list[str] = []
    payload: bytes = DATA
    repo_payloads: dict[str, bytes] = {}
    resolve_started: threading.Event | None = None
    release_resolve: threading.Event | None = None
    range_requests: list[str] = []
    block_range_start: int | None = None
    range_started: threading.Event | None = None
    release_range: threading.Event | None = None
    resolve_failures: list[int | str] = []
    connect_origin: str = "http://127.0.0.1:1"

    def do_GET(self) -> None:  # noqa: N802
        type(self).requests.append(self.path)
        path_only = self.path.split("?", 1)[0]
        repo_id = "org/model"
        if path_only.startswith("/api/models/"):
            remainder = path_only[len("/api/models/") :]
            repo_id = "/".join(remainder.split("/")[:2])
        elif "/resolve/" in path_only:
            repo_id = path_only.split("/resolve/", 1)[0].strip("/")
        known_repos = {"org/model", *type(self).repo_payloads}
        data = type(self).repo_payloads.get(repo_id, type(self).payload)
        if path_only.startswith("/api/models/") and repo_id in known_repos:
            commit = "e" * 40 if "/dev" in self.path else COMMIT
            body = json.dumps(
                {
                    "id": repo_id,
                    "sha": commit,
                    "siblings": [
                        {
                            "rfilename": "weights.bin",
                            "size": len(data),
                            "blobId": "pointer-blob",
                            "lfs": {
                                "sha256": hashlib.sha256(data).hexdigest(),
                                "size": len(data),
                                "pointerSize": 130,
                            },
                        }
                    ],
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if "/resolve/" in path_only and repo_id in known_repos and path_only.endswith("/weights.bin"):
            if type(self).resolve_started is not None:
                type(self).resolve_started.set()
            if type(self).release_resolve is not None:
                type(self).release_resolve.wait(15)
            range_header = self.headers.get("Range", "")
            type(self).range_requests.append(range_header)
            if type(self).resolve_failures:
                failure = type(self).resolve_failures.pop(0)
                if failure == "connect":
                    self.send_response(302)
                    self.send_header("Location", f"{type(self).connect_origin}/unreachable")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(int(failure))
                self.send_header("Content-Length", "0")
                self.send_header("Retry-After", "0")
                self.end_headers()
                return
            status = 200
            start, end = 0, len(data) - 1
            if range_header.startswith("bytes="):
                bounds = range_header[6:].split("-", 1)
                start = int(bounds[0])
                if bounds[1]:
                    end = min(int(bounds[1]), len(data) - 1)
                status = 206
            if start == type(self).block_range_start:
                if type(self).range_started is not None:
                    type(self).range_started.set()
                if type(self).release_range is not None:
                    type(self).release_range.wait(20)
            payload = data[start : end + 1]
            self.send_response(status)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Accept-Ranges", "bytes")
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
            self.end_headers()
            self.wfile.write(payload)
            return

        body = b'{"error":"not found"}'
        self.send_response(404)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        return


def _run_cli(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "hf_downloader", *args],
        cwd=PROJECT_ROOT,
        env=env,
        text=True,
        capture_output=True,
        timeout=45,
        check=False,
    )


def _json_lines(output: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in output.splitlines() if line.strip()]


def _configure_environment(
    tmp_path: Path, base_url: str
) -> tuple[dict[str, str], Any]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    paths = default_paths(home=home)
    paths.state_dir.mkdir(parents=True, exist_ok=True)
    paths.sources_file.write_text(
        json.dumps(
            {
                "version": 1,
                "sources": [
                    {
                        "id": "local",
                        "resolve_base": base_url,
                        "metadata_base": base_url,
                        "metadata_capable": True,
                        "priority": 0,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(home),
            "USERPROFILE": str(home),
            "HF_ENDPOINT": base_url,
            "HF_HUB_DISABLE_TELEMETRY": "1",
            "HF_HUB_OFFLINE": "0",
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
            "PYTHONPATH": str(PROJECT_ROOT / "src"),
        }
    )
    env.pop("HF_TOKEN", None)
    env.pop("HUGGING_FACE_HUB_TOKEN", None)
    return env, paths


def test_real_cli_download_list_and_resume_with_local_hub(
    tmp_path: Path,
) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _HubHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    base_url = f"http://127.0.0.1:{port}"
    _HubHandler.requests = []

    env, paths = _configure_environment(tmp_path, base_url)

    try:
        dest = tmp_path / "dest"
        downloaded = _run_cli(
            [
                "download",
                "org/model",
                "--source",
                "local",
                "--dest",
                str(dest),
                "--max-connections",
                "2",
                "--proxy",
                "none",
                "--verify",
                "full",
                "--format",
                "json",
                "--no-prevent-sleep",
            ],
            env,
        )
        assert downloaded.returncode == 0, downloaded.stderr + downloaded.stdout
        events = _json_lines(downloaded.stdout)
        assert events[-1]["event"] == "completed"
        assert events[-1]["code"] == "COMPLETED"
        task_id = events[-1]["task_id"]
        assert (dest / "weights.bin").read_bytes() == DATA

        listed = _run_cli(["list", "--state", "all", "--format", "json"], env)
        assert listed.returncode == 0, listed.stderr + listed.stdout
        listing = json.loads(listed.stdout)
        assert set(listing) == {"tasks"}
        assert len(listing["tasks"]) == 1
        assert listing["tasks"][0]["id"] == task_id
        assert listing["tasks"][0]["last_error_code"] is None
        assert listing["tasks"][0]["progress_percent"] == 100.0

        metadata_requests = [
            path for path in _HubHandler.requests if path.startswith("/api/models/")
        ]
        resumed = _run_cli(
            ["resume", task_id, "--format", "json", "--no-prevent-sleep"], env
        )
        assert resumed.returncode == 0, resumed.stderr + resumed.stdout
        resume_event = _json_lines(resumed.stdout)[-1]
        assert resume_event["code"] == "COMPLETED"
        assert resume_event["status"] == "completed"
        assert (
            [path for path in _HubHandler.requests if path.startswith("/api/models/")]
            == metadata_requests
        )

        changed_revision = _run_cli(
            [
                "download",
                "org/model",
                "--revision",
                "dev",
                "--source",
                "local",
                "--dest",
                str(dest),
                "--proxy",
                "none",
                "--format",
                "json",
                "--no-prevent-sleep",
            ],
            env,
        )
        assert changed_revision.returncode == 2
        changed_event = _json_lines(changed_revision.stdout)[-1]
        assert changed_event["code"] == "REVISION_CHANGED"
        assert changed_event["exit_code"] == 2
        assert (dest / "weights.bin").read_bytes() == DATA

        paths_result = _run_cli(["paths", "--format", "json"], env)
        assert paths_result.returncode == 0, paths_result.stderr + paths_result.stdout
        assert json.loads(paths_result.stdout)["state_database"] == str(paths.state_db)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_real_cli_emits_ordered_retry_events_for_http_and_connect_failures(
    tmp_path: Path,
) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _HubHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        dead_port = probe.getsockname()[1]

    _HubHandler.payload = DATA
    _HubHandler.repo_payloads = {}
    _HubHandler.requests = []
    _HubHandler.range_requests = []
    _HubHandler.resolve_started = None
    _HubHandler.release_resolve = None
    _HubHandler.block_range_start = None
    _HubHandler.range_started = None
    _HubHandler.release_range = None
    _HubHandler.resolve_failures = [429, 500, 503, "connect"]
    _HubHandler.connect_origin = f"http://127.0.0.1:{dead_port}"
    env, _paths = _configure_environment(tmp_path, base_url)

    try:
        result = _run_cli(
            [
                "download",
                "org/model",
                "--source",
                "local",
                "--dest",
                str(tmp_path / "dest"),
                "--max-connections",
                "1",
                "--proxy",
                "none",
                "--verify",
                "full",
                "--format",
                "json",
                "--no-prevent-sleep",
            ],
            env,
        )

        assert result.returncode == 0, result.stderr + result.stdout
        events = _json_lines(result.stdout)
        retries = [event for event in events if event["event"] == "retry"]
        assert [event["code"] for event in retries] == [
            "RATE_LIMITED",
            "HTTP_5XX",
            "SOURCE_UNAVAILABLE",
            "NETWORK_IO",
        ]
        assert [event["status_code"] for event in retries] == [429, 500, 503, None]
        assert [event["attempt"] for event in retries] == [1, 2, 3, 4]
        assert all(event["source_id"] == "local" for event in retries)
        assert all(event["file_path"] == "weights.bin" for event in retries)
        assert events[-1]["event"] == "completed"
        assert (tmp_path / "dest" / "weights.bin").read_bytes() == DATA
    finally:
        _HubHandler.resolve_failures = []
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_list_stays_offline_and_same_task_second_cli_is_locked(tmp_path: Path) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _HubHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    started = threading.Event()
    release = threading.Event()
    _HubHandler.payload = DATA
    _HubHandler.range_requests = []
    _HubHandler.block_range_start = 0
    _HubHandler.range_started = started
    _HubHandler.release_range = release
    env, _paths = _configure_environment(tmp_path, base_url)
    process: subprocess.Popen[str] | None = None

    try:
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "hf_downloader",
                "download",
                "org/model",
                "--source",
                "local",
                "--dest",
                str(tmp_path / "dest"),
                "--max-connections",
                "1",
                "--proxy",
                "none",
                "--format",
                "json",
                "--no-prevent-sleep",
            ],
            cwd=PROJECT_ROOT,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert started.wait(15)

        listed = subprocess.run(
            [sys.executable, "-m", "hf_downloader", "list", "--state", "all", "--format", "json"],
            cwd=PROJECT_ROOT,
            env=env,
            text=True,
            capture_output=True,
            timeout=5,
            check=False,
        )
        assert listed.returncode == 0, listed.stderr + listed.stdout
        listing = json.loads(listed.stdout)
        assert len(listing["tasks"]) == 1
        task_id = listing["tasks"][0]["id"]

        contender = _run_cli(
            ["resume", task_id, "--format", "json", "--no-prevent-sleep"], env
        )
        assert contender.returncode == 2, contender.stderr + contender.stdout
        contender_events = _json_lines(contender.stdout)
        assert contender_events[-1]["code"] == "TASK_LOCKED"

        release.set()
        stdout, stderr = process.communicate(timeout=30)
        assert process.returncode == 0, stderr + stdout
        assert (tmp_path / "dest" / "weights.bin").read_bytes() == DATA
    finally:
        release.set()
        if process is not None and process.poll() is None:
            process.kill()
            process.communicate(timeout=5)
        _HubHandler.block_range_start = None
        _HubHandler.range_started = None
        _HubHandler.release_range = None
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_two_tasks_can_run_concurrently_and_never_overwrite_same_path(tmp_path: Path) -> None:
    other_data = b"different-repository-payload-" * 11
    server = ThreadingHTTPServer(("127.0.0.1", 0), _HubHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    started = threading.Event()
    release = threading.Event()
    _HubHandler.payload = DATA
    _HubHandler.repo_payloads = {"org/other": other_data}
    _HubHandler.block_range_start = 0
    _HubHandler.range_started = started
    _HubHandler.release_range = release
    env, _paths = _configure_environment(tmp_path, base_url)
    processes: dict[str, subprocess.Popen[str]] = {}

    try:
        for repo in ("org/model", "org/other"):
            processes[repo] = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "hf_downloader",
                    "download",
                    repo,
                    "--source",
                    "local",
                    "--dest",
                    str(tmp_path / "dest"),
                    "--max-connections",
                    "1",
                    "--proxy",
                    "none",
                    "--format",
                    "json",
                    "--no-prevent-sleep",
                ],
                cwd=PROJECT_ROOT,
                env=env,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        assert started.wait(15)

        deadline = time.monotonic() + 15
        listing = {"tasks": []}
        while time.monotonic() < deadline:
            listed = _run_cli(["list", "--state", "all", "--format", "json"], env)
            assert listed.returncode == 0, listed.stderr + listed.stdout
            listing = json.loads(listed.stdout)
            if len(listing["tasks"]) == 2 and all(
                task["status"] == "downloading" for task in listing["tasks"]
            ):
                break
            time.sleep(0.1)
        assert len(listing["tasks"]) == 2, listing
        assert len({task["id"] for task in listing["tasks"]}) == 2
        assert all(task["status"] == "downloading" for task in listing["tasks"]), listing

        release.set()
        outcomes: dict[str, tuple[int, str, str]] = {}
        for repo, process in processes.items():
            stdout, stderr = process.communicate(timeout=30)
            outcomes[repo] = (process.returncode, stdout, stderr)

        winners = [repo for repo, outcome in outcomes.items() if outcome[0] == 0]
        losers = [repo for repo, outcome in outcomes.items() if outcome[0] != 0]
        assert len(winners) == 1, outcomes
        assert len(losers) == 1, outcomes
        winner = winners[0]
        loser = losers[0]
        loser_rc, loser_stdout, loser_stderr = outcomes[loser]
        assert loser_rc == 4, loser_stderr + loser_stdout
        loser_event = _json_lines(loser_stdout)[-1]
        assert loser_event["code"] == "FINAL_FILE_CONFLICT"
        expected = DATA if winner == "org/model" else other_data
        assert (tmp_path / "dest" / "weights.bin").read_bytes() == expected
    finally:
        release.set()
        for process in processes.values():
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=5)
        _HubHandler.repo_payloads = {}
        _HubHandler.block_range_start = None
        _HubHandler.range_started = None
        _HubHandler.release_range = None
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize(
    ("task_id", "expected_code"),
    [("not-a-uuid", "INVALID_TASK_ID"), (str(uuid.uuid4()), "TASK_NOT_FOUND")],
)
def test_real_cli_rejects_invalid_and_unknown_task_ids(
    tmp_path: Path, task_id: str, expected_code: str
) -> None:
    env, _paths = _configure_environment(tmp_path, "http://127.0.0.1:9")
    result = _run_cli(
        ["resume", task_id, "--format", "json", "--no-prevent-sleep"], env
    )
    assert result.returncode == 2, result.stderr + result.stdout
    assert _json_lines(result.stdout)[-1]["code"] == expected_code


def test_first_sigint_gracefully_pauses_and_returns_130(tmp_path: Path) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _HubHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    started = threading.Event()
    release = threading.Event()
    _HubHandler.requests = []
    _HubHandler.resolve_started = started
    _HubHandler.release_resolve = release
    env, _paths = _configure_environment(tmp_path, base_url)
    process: subprocess.Popen[str] | None = None

    try:
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "hf_downloader",
                "download",
                "org/model",
                "--source",
                "local",
                "--dest",
                str(tmp_path / "dest"),
                "--proxy",
                "none",
                "--format",
                "json",
                "--no-prevent-sleep",
            ],
            cwd=PROJECT_ROOT,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert started.wait(timeout=10)
        process.send_signal(signal.SIGINT)
        deadline = time.monotonic() + 12
        while process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        if process.poll() is None:
            process.kill()
            stdout, stderr = process.communicate(timeout=5)
            pytest.fail("CLI did not stop within drain bound\n" + stderr + stdout)
        stdout, stderr = process.communicate(timeout=5)
        assert process.returncode == 130, stderr + stdout
        events = _json_lines(stdout)
        assert events[-1]["code"] == "INTERRUPTED"
        assert events[-1]["status"] == "paused"

        listed = _run_cli(["list", "--state", "all", "--format", "json"], env)
        assert listed.returncode == 0, listed.stderr + listed.stdout
        task = json.loads(listed.stdout)["tasks"][0]
        assert task["status"] == "paused"
    finally:
        if process is not None and process.poll() is None:
            process.kill()
            process.communicate(timeout=5)
        release.set()
        _HubHandler.resolve_started = None
        _HubHandler.release_resolve = None
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_abrupt_exit_after_rename_before_sqlite_completion_is_recovered(
    tmp_path: Path,
) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _HubHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    _HubHandler.requests = []
    _HubHandler.resolve_started = None
    _HubHandler.release_resolve = None
    env, paths = _configure_environment(tmp_path, base_url)
    wrapper = tmp_path / "crash_after_rename.py"
    wrapper.write_text(
        """
import os
import sys
from pathlib import Path

from hf_downloader.state import StateStore

original = StateStore.set_file_completed


def exit_before_database_completion(self, file_id, **kwargs):
    row = self._connection.execute(
        "SELECT part_path, final_path FROM file WHERE id=?", (file_id,)
    ).fetchone()
    if (
        row is not None
        and row["part_path"]
        and not Path(row["part_path"]).exists()
        and Path(row["final_path"]).exists()
    ):
        os._exit(97)
    return original(self, file_id, **kwargs)


StateStore.set_file_completed = exit_before_database_completion
from hf_downloader.cli import main

raise SystemExit(main())
""",
        encoding="utf-8",
    )

    try:
        crashed = subprocess.run(
            [
                sys.executable,
                str(wrapper),
                "download",
                "org/model",
                "--source",
                "local",
                "--dest",
                str(tmp_path / "dest"),
                "--proxy",
                "none",
                "--verify",
                "full",
                "--format",
                "json",
                "--no-prevent-sleep",
            ],
            cwd=PROJECT_ROOT,
            env=env,
            text=True,
            capture_output=True,
            timeout=45,
            check=False,
        )
        assert crashed.returncode == 97, crashed.stderr + crashed.stdout

        with sqlite3.connect(paths.state_db) as connection:
            task_id, task_status = connection.execute(
                "SELECT id, status FROM task"
            ).fetchone()
            file_status, part_path, final_path, bytes_committed = connection.execute(
                """
                SELECT status, part_path, final_path, bytes_committed
                FROM file WHERE task_id=?
                """,
                (task_id,),
            ).fetchone()
        assert task_status != "completed"
        assert file_status != "completed"
        assert bytes_committed == len(DATA)
        assert Path(final_path).is_file()
        assert not Path(part_path).exists()
        assert Path(final_path).read_bytes() == DATA

        resumed = _run_cli(
            ["resume", task_id, "--format", "json", "--no-prevent-sleep"], env
        )
        assert resumed.returncode == 0, resumed.stderr + resumed.stdout
        events = _json_lines(resumed.stdout)
        assert events[-1]["event"] == "completed"
        assert events[-1]["status"] == "completed"
        assert Path(final_path).read_bytes() == DATA

        with sqlite3.connect(paths.state_db) as connection:
            recovered_status, verification_level = connection.execute(
                "SELECT status, verification_level FROM file WHERE id=(SELECT id FROM file)"
            ).fetchone()
        assert recovered_status == "completed"
        assert verification_level == "sha256"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize(
    "point",
    [
        "pwrite_before",
        "pwrite_after",
        "fsync_before",
        "fsync_after",
        "commit_before",
        "commit_after",
        "rename_before",
        "rename_after",
    ],
)
def test_abrupt_exit_at_each_chunk_and_rename_boundary_is_recovered(
    tmp_path: Path, point: str
) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _HubHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    _HubHandler.requests = []
    _HubHandler.payload = DATA
    _HubHandler.repo_payloads = {}
    _HubHandler.resolve_started = None
    _HubHandler.release_resolve = None
    _HubHandler.block_range_start = None
    _HubHandler.range_started = None
    _HubHandler.release_range = None
    _HubHandler.resolve_failures = []
    env, paths = _configure_environment(tmp_path, base_url)
    wrapper = tmp_path / f"crash_{point}.py"
    wrapper.write_text(
        f"""
import os
import sys

point = {point!r}

if point.startswith("pwrite_"):
    original = os.pwrite

    def crash_pwrite(*args):
        if point == "pwrite_before":
            os._exit(97)
        result = original(*args)
        if point == "pwrite_after":
            os._exit(97)
        return result

    os.pwrite = crash_pwrite

if point.startswith("fsync_"):
    from hf_downloader.files import _PartWriter

    original_sync = _PartWriter.sync

    def crash_sync(self):
        if point == "fsync_before":
            os._exit(97)
        result = original_sync(self)
        if point == "fsync_after":
            os._exit(97)
        return result

    _PartWriter.sync = crash_sync

if point.startswith("commit_"):
    from hf_downloader.state import StateStore

    original_commit = StateStore.commit_chunk

    def crash_commit(self, file_id, chunk_index, length, **kwargs):
        if point == "commit_before":
            os._exit(97)
        result = original_commit(self, file_id, chunk_index, length, **kwargs)
        if point == "commit_after":
            os._exit(97)
        return result

    StateStore.commit_chunk = crash_commit

if point.startswith("rename_"):
    import hf_downloader.files as files

    original_rename = files.rename_no_replace

    def crash_rename(source, destination):
        if point == "rename_before":
            os._exit(97)
        result = original_rename(source, destination)
        if point == "rename_after":
            os._exit(97)
        return result

    files.rename_no_replace = crash_rename

from hf_downloader.cli import main

raise SystemExit(main())
""",
        encoding="utf-8",
    )

    try:
        crashed = subprocess.run(
            [
                sys.executable,
                str(wrapper),
                "download",
                "org/model",
                "--source",
                "local",
                "--dest",
                str(tmp_path / "dest"),
                "--max-connections",
                "1",
                "--proxy",
                "none",
                "--verify",
                "full",
                "--format",
                "json",
                "--no-prevent-sleep",
            ],
            cwd=PROJECT_ROOT,
            env=env,
            text=True,
            capture_output=True,
            timeout=45,
            check=False,
        )
        assert crashed.returncode == 97, crashed.stderr + crashed.stdout

        with sqlite3.connect(paths.state_db) as connection:
            task_id, task_status = connection.execute(
                "SELECT id, status FROM task"
            ).fetchone()
            file_status, part_path, final_path, bytes_committed = connection.execute(
                """
                SELECT status, part_path, final_path, bytes_committed
                FROM file WHERE task_id=?
                """,
                (task_id,),
            ).fetchone()
        assert task_status != "completed"
        assert file_status != "completed"
        committed_before_crash = point in {"commit_after", "rename_before", "rename_after"}
        assert bytes_committed == (len(DATA) if committed_before_crash else 0)
        assert Path(part_path).exists() is (point != "rename_after")
        assert Path(final_path).exists() is (point == "rename_after")

        resumed = _run_cli(
            ["resume", task_id, "--format", "json", "--no-prevent-sleep"], env
        )
        assert resumed.returncode == 0, resumed.stderr + resumed.stdout
        assert _json_lines(resumed.stdout)[-1]["status"] == "completed"
        assert Path(final_path).read_bytes() == DATA

        with sqlite3.connect(paths.state_db) as connection:
            recovered_status, verification_level = connection.execute(
                "SELECT status, verification_level FROM file WHERE id=(SELECT id FROM file)"
            ).fetchone()
        assert recovered_status == "completed"
        assert verification_level == "sha256"
    finally:
        _HubHandler.payload = DATA
        _HubHandler.repo_payloads = {}
        _HubHandler.resolve_failures = []
        _HubHandler.block_range_start = None
        _HubHandler.range_started = None
        _HubHandler.release_range = None
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("send_second_signal", [False, True], ids=["graceful", "second-forces"])
def test_sigint_during_active_chunk_preserves_committed_work(
    tmp_path: Path, send_second_signal: bool
) -> None:
    chunk_size = 16 * 1024 * 1024
    data = (DATA * (chunk_size // len(DATA) + 2))[: chunk_size + 4096]
    server = ThreadingHTTPServer(("127.0.0.1", 0), _HubHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    started = threading.Event()
    release = threading.Event()
    _HubHandler.requests = []
    _HubHandler.payload = data
    _HubHandler.resolve_started = None
    _HubHandler.release_resolve = None
    _HubHandler.range_requests = []
    _HubHandler.block_range_start = chunk_size
    _HubHandler.range_started = started
    _HubHandler.release_range = release
    env, paths = _configure_environment(tmp_path, base_url)
    process: subprocess.Popen[str] | None = None

    try:
        process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "hf_downloader",
                "download",
                "org/model",
                "--source",
                "local",
                "--dest",
                str(tmp_path / "dest"),
                "--max-connections",
                "2",
                "--proxy",
                "none",
                "--verify",
                "full",
                "--format",
                "json",
                "--no-prevent-sleep",
            ],
            cwd=PROJECT_ROOT,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert started.wait(timeout=15)

        committed = 0
        commit_deadline = time.monotonic() + 15
        while time.monotonic() < commit_deadline:
            if process.poll() is not None:
                stdout, stderr = process.communicate(timeout=5)
                pytest.fail("CLI exited before the first chunk committed\n" + stderr + stdout)
            try:
                connection = sqlite3.connect(paths.state_db, timeout=0.2)
                try:
                    row = connection.execute(
                        "SELECT bytes_committed FROM task ORDER BY created_at LIMIT 1"
                    ).fetchone()
                finally:
                    connection.close()
            except sqlite3.OperationalError:
                row = None
            committed = row[0] if row is not None else 0
            if committed >= chunk_size:
                break
            time.sleep(0.05)
        assert committed == chunk_size

        signal_started = time.monotonic()
        process.send_signal(signal.SIGINT)
        if send_second_signal:
            process.send_signal(signal.SIGTERM)
        exit_deadline = signal_started + (3 if send_second_signal else 8)
        while process.poll() is None and time.monotonic() < exit_deadline:
            time.sleep(0.02)
        if process.poll() is None:
            process.kill()
            stdout, stderr = process.communicate(timeout=5)
            pytest.fail("CLI did not exit after signal\n" + stderr + stdout)
        elapsed = time.monotonic() - signal_started
        stdout, stderr = process.communicate(timeout=5)
        assert process.returncode == 130, stderr + stdout
        assert elapsed < (3 if send_second_signal else 6.5)

        with sqlite3.connect(paths.state_db) as connection:
            task_id, task_status, committed_after = connection.execute(
                "SELECT id, status, bytes_committed FROM task"
            ).fetchone()
            part_path = connection.execute("SELECT part_path FROM file").fetchone()[0]
        assert committed_after == chunk_size
        assert Path(part_path).exists()
        if not send_second_signal:
            events = _json_lines(stdout)
            assert events[-1]["code"] == "INTERRUPTED"
            assert events[-1]["status"] == "paused"
            assert task_status == "paused"

        release.set()
        _HubHandler.block_range_start = None
        range_count_before_resume = len(_HubHandler.range_requests)
        resumed = _run_cli(
            ["resume", task_id, "--format", "json", "--no-prevent-sleep"], env
        )
        assert resumed.returncode == 0, resumed.stderr + resumed.stdout
        assert (tmp_path / "dest" / "weights.bin").read_bytes() == data
        resumed_ranges = _HubHandler.range_requests[range_count_before_resume:]
        assert resumed_ranges
        assert all(
            header.startswith(f"bytes={chunk_size}-") for header in resumed_ranges
        ), resumed_ranges
    finally:
        release.set()
        if process is not None and process.poll() is None:
            process.kill()
            process.communicate(timeout=5)
        _HubHandler.payload = DATA
        _HubHandler.range_requests = []
        _HubHandler.block_range_start = None
        _HubHandler.range_started = None
        _HubHandler.release_range = None
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.skipif(
    sys.platform == "win32" or (hasattr(os, "geteuid") and os.geteuid() == 0),
    reason="POSIX non-root read-only directory semantics",
)
def test_real_cli_read_only_destination_fails_without_final_file(tmp_path: Path) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _HubHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_address[1]}"
    _HubHandler.requests = []
    _HubHandler.resolve_started = None
    _HubHandler.release_resolve = None
    env, _paths = _configure_environment(tmp_path, base_url)
    dest = tmp_path / "read-only-dest"
    dest.mkdir()
    dest.chmod(0o555)

    try:
        result = _run_cli(
            [
                "download",
                "org/model",
                "--source",
                "local",
                "--dest",
                str(dest),
                "--proxy",
                "none",
                "--format",
                "json",
                "--no-prevent-sleep",
            ],
            env,
        )
        assert result.returncode == 4, result.stderr + result.stdout
        events = _json_lines(result.stdout)
        assert events[-1]["code"] == "READ_ONLY_FS"
        assert not (dest / "weights.bin").exists()
    finally:
        dest.chmod(0o755)
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
