from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from hf_downloader.power import SleepGuard

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin" or not Path("/usr/bin/caffeinate").exists(),
    reason="requires real macOS caffeinate",
)


def _caffeinate_pids_for(parent_pid: int) -> list[int]:
    result = subprocess.run(
        ["ps", "-axo", "pid=,args="],
        check=True,
        capture_output=True,
        text=True,
    )
    pids: list[int] = []
    for line in result.stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        pid_text, _, args = stripped.partition(" ")
        if not pid_text.isdigit() or not args.startswith("/usr/bin/caffeinate"):
            continue
        argv = args.split()
        if "-w" not in argv:
            continue
        index = argv.index("-w")
        if index + 1 < len(argv) and argv[index + 1] == str(parent_pid):
            pids.append(int(pid_text))
    return pids


def _wait_for_count(parent_pid: int, *, expected: bool, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        matches = _caffeinate_pids_for(parent_pid)
        if bool(matches) == expected:
            return True
        time.sleep(0.05)
    return bool(_caffeinate_pids_for(parent_pid)) == expected


def _force_cleanup(parent_pid: int) -> None:
    pids = _caffeinate_pids_for(parent_pid)
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    if not pids:
        return
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline and _caffeinate_pids_for(parent_pid):
        time.sleep(0.05)
    for pid in _caffeinate_pids_for(parent_pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def test_real_caffeinate_starts_and_is_terminated_on_release() -> None:
    guard = SleepGuard(platform_name="darwin")
    warning = guard.acquire("integration-release")
    try:
        assert warning is None, warning
        assert _wait_for_count(os.getpid(), expected=True), "caffeinate did not start"

        guard.release("integration-release")
        assert _wait_for_count(os.getpid(), expected=False), "caffeinate remained after release"
    finally:
        guard.release_all()
        _force_cleanup(os.getpid())


def test_caffeinate_bound_to_killed_parent_is_reclaimed() -> None:
    code = textwrap.dedent(
        """
        import time
        from hf_downloader.power import SleepGuard

        guard = SleepGuard(platform_name="darwin")
        warning = guard.acquire("integration-kill")
        if warning:
            print("WARNING:" + warning, flush=True)
        else:
            print("ready", flush=True)
        time.sleep(60)
        """
    )
    env = os.environ.copy()
    src = str(Path(__file__).resolve().parents[2] / "src")
    env["PYTHONPATH"] = src + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    process = subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    child_pid = process.pid
    try:
        assert process.stdout is not None
        first_line = process.stdout.readline().strip()
        assert first_line == "ready", first_line
        assert _wait_for_count(child_pid, expected=True), "caffeinate did not start for child"

        process.kill()
        process.wait(timeout=10)
        assert _wait_for_count(child_pid, expected=False), "caffeinate survived parent SIGKILL"
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)
        _force_cleanup(child_pid)
