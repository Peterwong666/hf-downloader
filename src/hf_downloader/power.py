from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from typing import Any, Protocol

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002
ES_AWAYMODE_REQUIRED = 0x00000040

PROCESS_STOP_TIMEOUT = 5.0
LINUX_INHIBIT_WHY = "hf-downloader active task"

WarningCallback = Callable[[str], None]
Clock = Callable[[], float]


class ProcessHandle(Protocol):
    def poll(self) -> int | None: ...

    def terminate(self) -> None: ...

    def kill(self) -> None: ...

    def wait(self, timeout: float | None = None) -> int: ...


class ProcessRunner(Protocol):
    def which(self, executable: str) -> str | None: ...

    def popen(self, argv: list[str]) -> ProcessHandle: ...


class _SubprocessRunner:
    def which(self, executable: str) -> str | None:
        return shutil.which(executable)

    def popen(self, argv: list[str]) -> subprocess.Popen[bytes]:
        return subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )


def _normalize_platform(platform_name: str) -> str:
    if platform_name.startswith("linux"):
        return "linux"
    if platform_name in ("windows", "cygwin"):
        return "win32"
    return platform_name


class SleepGuard:
    """Hold one platform sleep assertion shared by any number of task acquisitions."""

    def __init__(
        self,
        enabled: bool = True,
        *,
        platform_name: str | None = None,
        platform: str | None = None,
        executable: str | None = None,
        runner: ProcessRunner | None = None,
        popen: Callable[[list[str]], ProcessHandle] | None = None,
        ctypes_api: Any | None = None,
        on_warning: WarningCallback | None = None,
        clock: Clock = time.monotonic,
        pid: int | None = None,
    ) -> None:
        selected_platform = platform if platform is not None else platform_name
        self.enabled = enabled
        self.platform_name = _normalize_platform(selected_platform or sys.platform)
        self._executable = executable
        self._custom_runner = runner is not None
        self._runner: ProcessRunner = runner or _SubprocessRunner()
        self._popen = popen
        self._ctypes_api = ctypes_api
        self._on_warning = on_warning
        self._clock = clock
        self._pid = os.getpid() if pid is None else pid

        self._lock = threading.RLock()
        self._refs: dict[str, int] = {}
        self._order: list[str] = []
        self._anonymous_counter = 0
        self._process: ProcessHandle | None = None
        self._windows_active = False
        self._warning_messages: dict[str, str] = {}
        self._last_warning: str | None = None
        self._last_warning_at: float | None = None

    @property
    def ref_count(self) -> int:
        with self._lock:
            return sum(self._refs.values())

    @property
    def active(self) -> bool:
        with self._lock:
            return self._process is not None or self._windows_active

    @property
    def last_warning(self) -> str | None:
        return self._last_warning

    @property
    def last_warning_at(self) -> float | None:
        return self._last_warning_at

    def acquire(self, task_id: str | None = None, phase: str | None = None) -> str | None:
        """Acquire a task reference, returning a non-fatal warning on failure.

        ``phase`` is accepted so callers can identify the downloading/verifying
        stage; one acquisition covers the whole active run.
        """
        if not self.enabled:
            return None

        with self._lock:
            key = self._acquisition_key(task_id)
            if not self.active:
                warning = self._start()
                if warning is not None:
                    return warning

            self._refs[key] = self._refs.get(key, 0) + 1
            self._order.append(key)
            return None

    def release(self, task_id: str | None = None) -> None:
        """Release one reference; unknown or repeated releases are no-ops."""
        if not self.enabled:
            return

        with self._lock:
            if task_id is None:
                if not self._order:
                    return
                key = self._order[-1]
            else:
                key = str(task_id)

            count = self._refs.get(key, 0)
            if count <= 0:
                return

            self._remove_last_order_entry(key)
            if count > 1:
                self._refs[key] = count - 1
                return

            del self._refs[key]
            if not self._refs:
                self._stop()

    def release_all(self) -> None:
        """Drop every reference and release the platform assertion if held."""
        with self._lock:
            had_references = bool(self._refs)
            self._refs.clear()
            self._order.clear()
            if had_references or self.active:
                self._stop()

    def close(self) -> None:
        self.release_all()

    def __enter__(self) -> SleepGuard:
        return self

    def __exit__(self, *_: object) -> None:
        self.release_all()

    def _acquisition_key(self, task_id: str | None) -> str:
        if task_id is not None:
            return str(task_id)
        self._anonymous_counter += 1
        return f"\0anonymous-{self._anonymous_counter}"

    def _remove_last_order_entry(self, key: str) -> None:
        for index in range(len(self._order) - 1, -1, -1):
            if self._order[index] == key:
                del self._order[index]
                return

    def _start(self) -> str | None:
        if self.platform_name == "darwin":
            return self._start_macos()
        if self.platform_name == "linux":
            return self._start_linux()
        if self.platform_name == "win32":
            return self._start_windows()
        return self._warn_once(
            f"unsupported:{self.platform_name}",
            f"System sleep prevention is unsupported on {self.platform_name!r}; "
            "download will continue without a sleep assertion.",
        )

    def _start_macos(self) -> str | None:
        executable = self._executable or "/usr/bin/caffeinate"
        argv = [executable, "-i", "-m", "-s", "-w", str(self._pid)]
        return self._start_process(argv, "caffeinate", "process:macos")

    def _start_linux(self) -> str | None:
        executable = self._executable
        if executable is None:
            which = getattr(self._runner, "which", None)
            if self._popen is not None:
                executable = "systemd-inhibit"
            elif callable(which):
                try:
                    executable = which("systemd-inhibit")
                except Exception as exc:
                    return self._warn_once(
                        "linux-discovery",
                        f"Failed to detect systemd-inhibit: {exc}. Download will continue without a sleep assertion.",
                    )
            elif self._custom_runner:
                executable = "systemd-inhibit"
            else:
                executable = shutil.which("systemd-inhibit")

        if not executable:
            return self._warn_once(
                "linux-unavailable",
                "systemd-inhibit was not found; system sleep prevention is unavailable. "
                "Download will continue without a sleep assertion.",
            )

        parent_wait = 'while kill -0 "$1" 2>/dev/null; do sleep 1; done'
        argv = [
            executable,
            "--what=sleep",
            "--mode=block",
            "--why",
            LINUX_INHIBIT_WHY,
            "/bin/sh",
            "-c",
            parent_wait,
            "hf-downloader",
            str(self._pid),
        ]
        return self._start_process(argv, "systemd-inhibit", "process:linux")

    def _start_process(self, argv: list[str], label: str, warning_key: str) -> str | None:
        try:
            process = self._invoke_popen(argv)
        except Exception as exc:
            return self._warn_once(
                warning_key,
                f"Failed to prevent system sleep using {label}: {exc}. "
                "Download will continue without a sleep assertion.",
            )
        self._process = process
        return None

    def _invoke_popen(self, argv: list[str]) -> ProcessHandle:
        if self._popen is not None:
            return self._popen(argv)
        popen = getattr(self._runner, "popen", None) or getattr(self._runner, "Popen", None)
        if not callable(popen):
            raise TypeError("runner must provide popen(argv)")
        return popen(argv)

    def _start_windows(self) -> str | None:
        try:
            self._set_windows_execution_state(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        except Exception as exc:
            return self._warn_once(
                "windows-start",
                f"Failed to prevent system sleep using SetThreadExecutionState: {exc}. "
                "Download will continue without a sleep assertion.",
            )
        self._windows_active = True
        return None

    def _set_windows_execution_state(self, flags: int) -> None:
        api = self._ctypes_api
        if api is None:
            api = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        elif not hasattr(api, "SetThreadExecutionState"):
            loader = getattr(api, "WinDLL", None) or getattr(api, "windll", None)
            if not callable(loader):
                raise TypeError("ctypes_api must expose SetThreadExecutionState or WinDLL")
            api = loader("kernel32", use_last_error=True)

        result = api.SetThreadExecutionState(flags)
        if result == 0:
            raise OSError("SetThreadExecutionState returned 0")

    def _stop(self) -> None:
        process = self._process
        self._process = None
        if process is not None:
            self._terminate_process(process)

        if self._windows_active:
            self._windows_active = False
            try:
                self._set_windows_execution_state(ES_CONTINUOUS)
            except Exception as exc:
                self._warn_once(
                    "windows-release",
                    f"Failed to release the Windows sleep assertion: {exc}",
                )

    def _terminate_process(self, process: ProcessHandle) -> None:
        try:
            process.terminate()
        except ProcessLookupError:
            pass
        except Exception as exc:
            self._warn_once(
                "process-terminate",
                f"Failed to terminate the sleep-inhibitor process: {exc}",
            )

        try:
            process.wait(timeout=PROCESS_STOP_TIMEOUT)
            return
        except subprocess.TimeoutExpired:
            pass
        except Exception as exc:
            self._warn_once(
                "process-wait",
                f"Failed to wait for the sleep-inhibitor process: {exc}",
            )
            return

        try:
            process.kill()
        except ProcessLookupError:
            pass
        except Exception as exc:
            self._warn_once(
                "process-kill",
                f"Failed to kill the sleep-inhibitor process: {exc}",
            )

        try:
            process.wait(timeout=PROCESS_STOP_TIMEOUT)
        except subprocess.TimeoutExpired:
            self._warn_once(
                "process-kill-wait",
                "Sleep-inhibitor process did not exit after SIGKILL",
            )
        except Exception as exc:
            self._warn_once(
                "process-kill-wait",
                f"Failed to wait for the killed sleep-inhibitor process: {exc}",
            )

    def _warn_once(self, key: str, message: str) -> str:
        if key in self._warning_messages:
            return self._warning_messages[key]

        self._warning_messages[key] = message
        self._last_warning = message
        try:
            self._last_warning_at = self._clock()
        except Exception:
            self._last_warning_at = None

        if self._on_warning is not None:
            try:
                self._on_warning(message)
            except Exception:
                pass
        return message
