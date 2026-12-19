from __future__ import annotations

import os
import subprocess

import pytest

from hf_downloader.power import (
    ES_AWAYMODE_REQUIRED,
    ES_CONTINUOUS,
    ES_DISPLAY_REQUIRED,
    ES_SYSTEM_REQUIRED,
    SleepGuard,
)


class FakeProcess:
    def __init__(self, *, terminate_blocks: bool = False) -> None:
        self.terminate_blocks = terminate_blocks
        self.terminate_calls = 0
        self.kill_calls = 0
        self.wait_timeouts: list[float | None] = []
        self.alive = True

    def poll(self) -> int | None:
        return None if self.alive else 0

    def terminate(self) -> None:
        self.terminate_calls += 1
        if not self.terminate_blocks:
            self.alive = False

    def kill(self) -> None:
        self.kill_calls += 1
        self.alive = False

    def wait(self, timeout: float | None = None) -> int:
        self.wait_timeouts.append(timeout)
        if self.alive:
            if self.terminate_blocks and self.kill_calls == 0:
                raise subprocess.TimeoutExpired(cmd="fake-inhibitor", timeout=timeout or 0)
            self.alive = False
        return 0


class FakeRunner:
    def __init__(
        self,
        *,
        which_result: str | None = "/usr/bin/systemd-inhibit",
        popen_error: Exception | None = None,
        process: FakeProcess | None = None,
    ) -> None:
        self.which_result = which_result
        self.popen_error = popen_error
        self.process = process or FakeProcess()
        self.which_calls: list[str] = []
        self.popen_calls: list[list[str]] = []

    def which(self, executable: str) -> str | None:
        self.which_calls.append(executable)
        return self.which_result

    def popen(self, argv: list[str]) -> FakeProcess:
        self.popen_calls.append(list(argv))
        if self.popen_error is not None:
            raise self.popen_error
        return self.process


class FakeExecutionState:
    def __init__(self, result: int = 1) -> None:
        self.result = result
        self.calls: list[int] = []

    def SetThreadExecutionState(self, flags: int) -> int:
        self.calls.append(flags)
        return self.result


class FakeWindowsCtypes:
    def __init__(self, result: int = 1) -> None:
        self.kernel32 = FakeExecutionState(result)
        self.dll_calls: list[tuple[str, bool]] = []

    def WinDLL(self, name: str, *, use_last_error: bool = False) -> FakeExecutionState:
        self.dll_calls.append((name, use_last_error))
        return self.kernel32


def test_disabled_guard_never_starts_platform_assertion() -> None:
    runner = FakeRunner()
    warnings: list[str] = []
    guard = SleepGuard(
        enabled=False,
        platform_name="darwin",
        runner=runner,
        on_warning=warnings.append,
    )

    assert guard.acquire("task-1", "downloading") is None
    assert guard.ref_count == 0
    assert guard.active is False
    guard.release("task-1")
    guard.release_all()

    assert runner.popen_calls == []
    assert warnings == []


def test_macos_uses_system_and_disk_sleep_flags_without_display() -> None:
    runner = FakeRunner()
    guard = SleepGuard(platform_name="darwin", runner=runner)

    assert guard.acquire("task-1", "downloading") is None
    assert len(runner.popen_calls) == 1
    argv = runner.popen_calls[0]
    assert argv[:6] == [
        "/usr/bin/caffeinate",
        "-i",
        "-m",
        "-s",
        "-w",
        str(os.getpid()),
    ]
    assert "-d" not in argv
    assert guard.ref_count == 1
    assert guard.active is True

    process = runner.process
    guard.release("task-1")
    assert process.terminate_calls == 1
    assert process.wait_timeouts
    assert guard.ref_count == 0
    assert guard.active is False

    guard.release("task-1")
    guard.release()
    assert process.terminate_calls == 1


def test_explicit_executable_is_used_for_process_backend() -> None:
    runner = FakeRunner()
    guard = SleepGuard(
        platform_name="darwin",
        executable="/opt/test/bin/caffeinate",
        runner=runner,
    )

    guard.acquire("task-1")

    assert runner.popen_calls[0][0] == "/opt/test/bin/caffeinate"


def test_shared_reference_count_keeps_assertion_until_last_task_releases() -> None:
    runner = FakeRunner()
    guard = SleepGuard(platform_name="darwin", runner=runner)
    process = runner.process

    guard.acquire("task-a", "downloading")
    guard.acquire("task-b", "verifying")

    guard.release("task-a")
    assert guard.ref_count == 1
    assert process.terminate_calls == 0

    guard.release("task-a")
    assert process.terminate_calls == 0

    guard.release("task-b")
    assert guard.ref_count == 0
    assert process.terminate_calls == 1

    guard.release("task-b")
    assert process.terminate_calls == 1
    assert len(runner.popen_calls) == 1


def test_anonymous_acquire_release_is_idempotent() -> None:
    runner = FakeRunner()
    guard = SleepGuard(platform_name="darwin", runner=runner)

    guard.acquire()
    guard.release()
    guard.release()

    assert runner.process.terminate_calls == 1
    assert guard.ref_count == 0


def test_release_all_stops_assertion_once_and_context_manager_cleans_up() -> None:
    runner = FakeRunner()
    with SleepGuard(platform_name="darwin", runner=runner) as guard:
        guard.acquire("task-a")
        guard.acquire("task-b")

    assert runner.process.terminate_calls == 1
    assert guard.ref_count == 0
    guard.close()
    assert runner.process.terminate_calls == 1


def test_macos_start_failure_returns_and_emits_one_warning_without_raising() -> None:
    runner = FakeRunner(popen_error=FileNotFoundError("caffeinate missing"))
    warnings: list[str] = []
    guard = SleepGuard(
        platform_name="darwin",
        runner=runner,
        on_warning=warnings.append,
        clock=lambda: 123.5,
    )

    first = guard.acquire("task-a")
    second = guard.acquire("task-b")

    assert first is not None
    assert first == second
    assert "caffeinate" in first
    assert "continue" in first.lower() or "继续" in first
    assert warnings == [first]
    assert guard.last_warning == first
    assert guard.last_warning_at == 123.5
    assert guard.ref_count == 0

    guard.release("task-a")
    guard.release_all()
    assert runner.process.terminate_calls == 0


def test_process_that_does_not_exit_is_killed_after_terminate_timeout() -> None:
    process = FakeProcess(terminate_blocks=True)
    runner = FakeRunner(process=process)
    guard = SleepGuard(platform_name="darwin", runner=runner)
    guard.acquire("task-a")

    guard.release("task-a")

    assert process.terminate_calls == 1
    assert process.kill_calls == 1
    assert len(process.wait_timeouts) >= 2


def test_linux_prefers_systemd_inhibit_with_required_arguments() -> None:
    runner = FakeRunner(which_result="/usr/bin/systemd-inhibit")
    guard = SleepGuard(platform_name="linux", runner=runner)

    assert guard.acquire("task-a", "downloading") is None
    assert runner.which_calls == ["systemd-inhibit"]
    argv = runner.popen_calls[0]
    assert argv[:5] == [
        "/usr/bin/systemd-inhibit",
        "--what=sleep",
        "--mode=block",
        "--why",
        "hf-downloader active task",
    ]
    assert guard.ref_count == 1

    guard.release("task-a")
    assert runner.process.terminate_calls == 1


def test_linux_explicit_executable_does_not_require_path_discovery() -> None:
    runner = FakeRunner(which_result=None)
    guard = SleepGuard(
        platform_name="linux",
        executable="/opt/test/bin/systemd-inhibit",
        runner=runner,
    )

    assert guard.acquire("task-a") is None
    assert runner.which_calls == []
    assert runner.popen_calls[0][0] == "/opt/test/bin/systemd-inhibit"


def test_linux_direct_popen_injection_bypasses_host_path_discovery() -> None:
    process = FakeProcess()
    popen_calls: list[list[str]] = []

    def fake_popen(argv: list[str]) -> FakeProcess:
        popen_calls.append(list(argv))
        return process

    guard = SleepGuard(platform_name="linux", popen=fake_popen)

    assert guard.acquire("task-a") is None
    assert popen_calls[0][0] == "systemd-inhibit"
    guard.release("task-a")
    assert process.terminate_calls == 1


def test_linux_missing_systemd_inhibit_only_warns() -> None:
    runner = FakeRunner(which_result=None)
    warnings: list[str] = []
    guard = SleepGuard(platform_name="linux", runner=runner, on_warning=warnings.append)

    warning = guard.acquire("task-a")

    assert warning is not None
    assert "systemd-inhibit" in warning
    assert warnings == [warning]
    assert runner.popen_calls == []
    assert guard.ref_count == 0

    guard.release("task-a")
    guard.release_all()


def test_linux_popen_failure_only_warns() -> None:
    runner = FakeRunner(popen_error=PermissionError("not executable"))
    warnings: list[str] = []
    guard = SleepGuard(platform_name="linux", runner=runner, on_warning=warnings.append)

    warning = guard.acquire("task-a")

    assert warning is not None
    assert "systemd-inhibit" in warning
    assert len(warnings) == 1
    assert guard.active is False


def test_windows_calls_set_thread_execution_state_without_display_or_away() -> None:
    fake_ctypes = FakeWindowsCtypes(result=1)
    guard = SleepGuard(platform_name="win32", ctypes_api=fake_ctypes)

    assert guard.acquire("task-a", "downloading") is None
    assert fake_ctypes.dll_calls == [("kernel32", True)]
    assert fake_ctypes.kernel32.calls == [ES_CONTINUOUS | ES_SYSTEM_REQUIRED]
    assert fake_ctypes.kernel32.calls[0] & ES_DISPLAY_REQUIRED == 0
    assert fake_ctypes.kernel32.calls[0] & ES_AWAYMODE_REQUIRED == 0

    guard.acquire("task-b")
    guard.release("task-a")
    assert fake_ctypes.kernel32.calls == [ES_CONTINUOUS | ES_SYSTEM_REQUIRED]

    guard.release("task-b")
    assert fake_ctypes.kernel32.calls == [
        ES_CONTINUOUS | ES_SYSTEM_REQUIRED,
        ES_CONTINUOUS,
    ]

    guard.release("task-b")
    assert len(fake_ctypes.kernel32.calls) == 2


def test_windows_accepts_injected_execution_state_api_directly() -> None:
    kernel32 = FakeExecutionState(result=1)
    guard = SleepGuard(platform_name="windows", ctypes_api=kernel32)

    guard.acquire("task-a")
    guard.release("task-a")

    assert kernel32.calls == [ES_CONTINUOUS | ES_SYSTEM_REQUIRED, ES_CONTINUOUS]


def test_windows_zero_result_is_startup_warning_not_exception() -> None:
    kernel32 = FakeExecutionState(result=0)
    warnings: list[str] = []
    guard = SleepGuard(
        platform_name="win32",
        ctypes_api=kernel32,
        on_warning=warnings.append,
    )

    warning = guard.acquire("task-a")

    assert warning is not None
    assert "SetThreadExecutionState" in warning
    assert warnings == [warning]
    assert guard.ref_count == 0
    guard.release("task-a")
    assert kernel32.calls == [ES_CONTINUOUS | ES_SYSTEM_REQUIRED]


def test_unknown_platform_warns_without_starting_process() -> None:
    runner = FakeRunner()
    guard = SleepGuard(platform_name="plan9", runner=runner)

    warning = guard.acquire("task-a")

    assert warning is not None
    assert "plan9" in warning
    assert runner.popen_calls == []
    assert guard.ref_count == 0


def test_platform_alias_and_warning_callback_exception_do_not_escape() -> None:
    runner = FakeRunner(popen_error=OSError("boom"))

    def broken_callback(_: str) -> None:
        raise RuntimeError("logger failed")

    guard = SleepGuard(platform="darwin", runner=runner, on_warning=broken_callback)
    warning = guard.acquire("task-a")

    assert warning is not None
    assert guard.last_warning == warning


@pytest.mark.parametrize("platform_name", ["darwin", "linux", "win32"])
def test_release_without_acquire_is_silent(platform_name: str) -> None:
    runner = FakeRunner()
    kernel32 = FakeExecutionState()
    guard = SleepGuard(platform_name=platform_name, runner=runner, ctypes_api=kernel32)

    guard.release("never-acquired")
    guard.release()
    guard.release_all()

    assert runner.popen_calls == []
    assert kernel32.calls == []
