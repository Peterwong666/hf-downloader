from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import uuid
from pathlib import Path

import pytest

from hf_downloader.errors import DownloaderError
from hf_downloader.state import TaskLock


def test_same_task_second_lock_is_rejected_and_file_remains(tmp_path: Path) -> None:
    task_id = str(uuid.uuid4())
    first = TaskLock(tmp_path / "locks", task_id)
    holder = first.acquire()
    assert holder["pid"] == os.getpid()
    assert holder["hostname"]
    assert (tmp_path / "locks" / f"{task_id}.lock").exists()
    try:
        second = TaskLock(tmp_path / "locks", task_id)
        with pytest.raises(DownloaderError) as caught:
            second.acquire()
        assert caught.value.code == "TASK_LOCKED"
        assert caught.value.exit_code == 2
        assert str(os.getpid()) in caught.value.message
    finally:
        first.release()
    assert (tmp_path / "locks" / f"{task_id}.lock").exists()
    assert first.read_holder() == {}

    third = TaskLock(tmp_path / "locks", task_id)
    third.acquire()
    third.release()


def test_child_process_lock_is_released_after_kill(tmp_path: Path) -> None:
    task_id = str(uuid.uuid4())
    locks = tmp_path / "locks"
    code = textwrap.dedent(
        """
        import os, sys, time
        from hf_downloader.state import TaskLock
        lock = TaskLock(sys.argv[1], sys.argv[2])
        lock.acquire()
        print("locked", flush=True)
        time.sleep(60)
        """
    )
    env = os.environ.copy()
    src = str(Path(__file__).resolve().parents[2] / "src")
    env["PYTHONPATH"] = src + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    process = subprocess.Popen(
        [sys.executable, "-c", code, str(locks), task_id],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )
    try:
        assert process.stdout is not None
        assert process.stdout.readline().strip() == "locked"
        contender = TaskLock(locks, task_id)
        with pytest.raises(DownloaderError) as caught:
            contender.acquire()
        assert caught.value.code == "TASK_LOCKED"
        process.kill()
        process.wait(timeout=10)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)

    lock = TaskLock(locks, task_id)
    lock.acquire()
    lock.release()
