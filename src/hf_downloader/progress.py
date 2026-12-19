"""Download speed, ETA and terminal-progress formatting helpers."""

from __future__ import annotations

import math
import time
from collections import deque
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any

_UNSET = object()


def format_bytes(value: int | float | None) -> str:
    """Format a byte count using binary units."""

    if value is None:
        return "--"
    if value < 1024:
        return f"{int(value)} B"
    units = ("KiB", "MiB", "GiB", "TiB", "PiB")
    scaled = float(value)
    for unit in units:
        scaled /= 1024.0
        if scaled < 1024.0 or unit == units[-1]:
            return f"{scaled:.2f} {unit}"
    return f"{value} B"


def format_eta(seconds: float | None) -> str:
    """Return the stable, human-readable ETA text used by the TUI."""

    if seconds is None or not math.isfinite(seconds):
        return "--"
    total = max(0, int(seconds + 0.5))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"约 {hours} 小时 {minutes} 分"
    if minutes:
        return f"约 {minutes} 分 {secs} 秒"
    return f"约 {secs} 秒"


def format_duration(seconds: float | None) -> str:
    if seconds is None or not math.isfinite(seconds):
        return "--"
    total = max(0, int(seconds))
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours} 小时 {minutes} 分 {secs} 秒"
    if minutes:
        return f"{minutes} 分 {secs} 秒"
    return f"{secs} 秒"


@dataclass(frozen=True, slots=True)
class ProgressSnapshot:
    bytes_committed: int
    bytes_total: int | None
    bytes_remaining: int | None
    percent: float | None
    average_bps: float | None
    current_bps: float | None
    window_bps: float | None
    eta_seconds: float | None
    eta_text: str
    eta_reason: str | None
    elapsed_seconds: float
    phase: str
    current_file: str | None = None
    connections: int | None = None
    source_id: str | None = None
    verification_bytes_read: int | None = None
    verification_bytes_total: int | None = None
    verification_bps: float | None = None

    @property
    def remaining_bytes(self) -> int | None:
        return self.bytes_remaining

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class ProgressTracker:
    """Track a task's recent and average throughput.

    The clock is injectable so tests never need to sleep.  ``update`` accepts
    committed byte counts; callers that also know bytes received over the
    network may pass ``received_bytes`` as the delta since the previous call.
    Once network deltas are supplied, committed-byte deltas are not counted as
    network bytes a second time.
    """

    def __init__(
        self,
        *,
        bytes_total: int | None = None,
        bytes_committed: int = 0,
        clock: Callable[[], float] = time.monotonic,
        window_seconds: float = 30.0,
        ema_tau_seconds: float = 10.0,
        min_eta_sample_seconds: float = 10.0,
        eta_update_interval: float = 1.0,
        phase: str = "preflight",
        current_file: str | None = None,
        source_id: str | None = None,
        connections: int | None = None,
        started_at: float | None = None,
    ) -> None:
        if window_seconds <= 0 or ema_tau_seconds <= 0:
            raise ValueError("speed windows must be positive")
        if min_eta_sample_seconds < 0 or eta_update_interval <= 0:
            raise ValueError("ETA timing values must be valid")
        self._clock = clock
        self._window_seconds = float(window_seconds)
        self._ema_tau = float(ema_tau_seconds)
        self._min_eta_sample_seconds = float(min_eta_sample_seconds)
        self._eta_update_interval = float(eta_update_interval)
        self._started_at = clock() if started_at is None else float(started_at)

        self._bytes_total = self._nonnegative_or_none(bytes_total, "bytes_total")
        self._bytes_committed = self._nonnegative(bytes_committed, "bytes_committed")
        self._last_committed: int | None = None
        self._phase = phase
        self._current_file = current_file
        self._source_id = source_id
        self._connections = connections
        self._verification_read: int | None = None
        self._verification_total: int | None = None
        self._verification_bps: float | None = None
        self._verification_started_at: float | None = None
        self._verification_started_read = 0

        self._samples: deque[tuple[float, int]] = deque()
        self._rate_total = 0
        self._network_mode = False
        self._first_sample_at: float | None = None
        self._last_sample_at: float | None = None
        self._ema_bps: float | None = None

        self._eta_context: tuple[str, bool, str | None] | None = None
        self._displayed_eta_text = "--"
        self._last_eta_text_at: float | None = None

    @staticmethod
    def _nonnegative(value: int, name: str) -> int:
        if value < 0:
            raise ValueError(f"{name} must be >= 0")
        return int(value)

    @classmethod
    def _nonnegative_or_none(cls, value: int | None, name: str) -> int | None:
        return None if value is None else cls._nonnegative(value, name)

    @property
    def phase(self) -> str:
        return self._phase

    def set_phase(self, phase: str) -> ProgressSnapshot:
        return self.update(phase=phase)

    def add_received_bytes(self, count: int, *, at: float | None = None) -> ProgressSnapshot:
        """Record bytes received since the previous call."""

        return self.update(received_bytes=count, at=at)

    def update(
        self,
        bytes_committed: int | None = None,
        *,
        bytes_total: int | None | object = _UNSET,
        phase: str | None = None,
        current_file: str | None | object = _UNSET,
        source_id: str | None | object = _UNSET,
        connections: int | None = None,
        received_bytes: int | None = None,
        verification_bytes_read: int | None | object = _UNSET,
        verification_bytes_total: int | None | object = _UNSET,
        at: float | None = None,
    ) -> ProgressSnapshot:
        now = self._clock() if at is None else float(at)
        verification_context_changed = (
            (phase is not None and phase != self._phase)
            or (current_file is not _UNSET and current_file != self._current_file)
        )
        if bytes_total is not _UNSET:
            self._bytes_total = self._nonnegative_or_none(bytes_total, "bytes_total")  # type: ignore[arg-type]
        if phase is not None:
            self._phase = phase
        if current_file is not _UNSET:
            self._current_file = current_file  # type: ignore[assignment]
        if source_id is not _UNSET:
            self._source_id = source_id  # type: ignore[assignment]
        if connections is not None:
            self._connections = connections
        if verification_bytes_total is not _UNSET:
            self._verification_total = self._nonnegative_or_none(
                verification_bytes_total,  # type: ignore[arg-type]
                "verification_bytes_total",
            )
        if verification_context_changed and self._phase != "verifying":
            self._verification_read = None
            self._verification_total = None
            self._verification_bps = None
            self._verification_started_at = None
        elif verification_bytes_read is not _UNSET:
            if verification_bytes_read is None:
                self._verification_read = None
                self._verification_total = None
                self._verification_bps = None
                self._verification_started_at = None
            else:
                read = self._nonnegative(verification_bytes_read, "verification_bytes_read")
                if (
                    verification_context_changed
                    or self._verification_read is None
                    or read < self._verification_read
                ):
                    self._verification_started_at = now
                    self._verification_started_read = read
                self._verification_read = read
        if self._verification_read is not None and self._verification_started_at is not None:
            elapsed = now - self._verification_started_at
            if elapsed > 0:
                self._verification_bps = (
                    self._verification_read - self._verification_started_read
                ) / elapsed

        previous_committed = self._last_committed
        committed: int | None = None
        if bytes_committed is not None:
            committed = self._nonnegative(bytes_committed, "bytes_committed")
            if previous_committed is not None and committed < previous_committed and not self._network_mode:
                self._reset_rate_window(now)
            self._bytes_committed = committed
            self._last_committed = committed

        if received_bytes is not None:
            received = self._nonnegative(received_bytes, "received_bytes")
            self._network_mode = True
            self._rate_total += received
        elif not self._network_mode and committed is not None:
            if previous_committed is not None and self._samples:
                self._rate_total += max(0, committed - previous_committed)

        self._record_sample(now)
        return self.snapshot(at=now)

    def _reset_rate_window(self, now: float) -> None:
        self._samples.clear()
        self._rate_total = 0
        self._first_sample_at = now
        self._last_sample_at = now
        self._ema_bps = None

    def _record_sample(self, now: float) -> None:
        if self._last_sample_at is not None and now - self._last_sample_at > self._window_seconds:
            self._samples.clear()
            self._first_sample_at = now
            self._ema_bps = None

        if self._first_sample_at is None:
            self._first_sample_at = now

        previous_t: float | None = None
        previous_total = 0
        if self._samples:
            previous_t, previous_total = self._samples[-1]

        if previous_t == now:
            self._samples[-1] = (now, self._rate_total)
        else:
            self._samples.append((now, self._rate_total))

        if previous_t is not None and now > previous_t and self._ema_bps is not None:
            elapsed = now - previous_t
            instant = max(0.0, (self._rate_total - previous_total) / elapsed)
            alpha = 1.0 - math.exp(-elapsed / self._ema_tau)
            self._ema_bps = alpha * instant + (1.0 - alpha) * self._ema_bps
        elif previous_t is not None and now > previous_t and self._ema_bps is None:
            elapsed = now - previous_t
            self._ema_bps = max(0.0, (self._rate_total - previous_total) / elapsed)
        elif self._ema_bps is None and previous_t is None:
            self._ema_bps = None

        self._last_sample_at = now

    def _metrics(self, now: float) -> tuple[float | None, float | None, float | None]:
        while len(self._samples) > 1 and self._samples[0][0] < now - self._window_seconds:
            self._samples.popleft()

        window_bps: float | None = None
        if len(self._samples) >= 2:
            oldest_t, oldest_total = self._samples[0]
            newest_t, newest_total = self._samples[-1]
            end_t = max(newest_t, now)
            elapsed = end_t - oldest_t
            if elapsed > 0:
                window_bps = max(0.0, (newest_total - oldest_total) / elapsed)

        average_bps: float | None = None
        if self._first_sample_at is not None:
            elapsed = now - self._first_sample_at
            if elapsed > 0:
                average_bps = self._rate_total / elapsed

        current_bps = self._ema_bps
        if self._last_sample_at is not None and now - self._last_sample_at > self._window_seconds:
            current_bps = 0.0
            window_bps = 0.0
        if window_bps is not None and window_bps <= 0:
            current_bps = 0.0

        return average_bps, current_bps, window_bps

    def _eta(
        self,
        now: float,
        *,
        current_bps: float | None,
        window_bps: float | None,
    ) -> tuple[float | None, str, str | None]:
        phase_reasons = {
            "preflight": "预检中",
            "waiting": "等待中",
            "retry_wait": "等待重试",
            "paused": "已暂停",
            "verifying": "校验中",
            "failed_recoverable": "等待自动重试",
            "failed_terminal": "已停止",
            "completed": "已完成",
            "error": "已失败",
        }
        reason = phase_reasons.get(self._phase)
        if reason is None and self._bytes_total is None:
            reason = "总大小未知"
        sample_seconds = 0.0 if self._first_sample_at is None else max(0.0, now - self._first_sample_at)
        if reason is None and sample_seconds < self._min_eta_sample_seconds:
            reason = "速度样本不足"
        if reason is None and (current_bps is None or current_bps <= 0 or (window_bps is not None and window_bps <= 0)):
            reason = "速度为 0"

        remaining: int | None = None
        if self._bytes_total is not None:
            remaining = max(0, self._bytes_total - self._bytes_committed)

        eta_seconds: float | None = None
        if reason is None and remaining is not None and current_bps and current_bps > 0:
            eta_seconds = remaining / current_bps

        context = (self._phase, eta_seconds is not None, reason)
        if self._eta_context != context or self._last_eta_text_at is None:
            self._displayed_eta_text = format_eta(eta_seconds)
            self._last_eta_text_at = now
            self._eta_context = context
        elif eta_seconds is not None and now - self._last_eta_text_at >= self._eta_update_interval:
            self._displayed_eta_text = format_eta(eta_seconds)
            self._last_eta_text_at = now

        return eta_seconds, self._displayed_eta_text, reason

    def snapshot(self, *, at: float | None = None) -> ProgressSnapshot:
        now = self._clock() if at is None else float(at)
        average_bps, current_bps, window_bps = self._metrics(now)

        remaining: int | None = None
        percent: float | None = None
        if self._bytes_total is not None:
            remaining = max(0, self._bytes_total - self._bytes_committed)
            if self._bytes_total > 0:
                percent = min(100.0, self._bytes_committed * 100.0 / self._bytes_total)
            elif self._phase == "completed":
                percent = 100.0

        eta_seconds, eta_text, eta_reason = self._eta(now, current_bps=current_bps, window_bps=window_bps)
        return ProgressSnapshot(
            bytes_committed=self._bytes_committed,
            bytes_total=self._bytes_total,
            bytes_remaining=remaining,
            percent=percent,
            average_bps=average_bps,
            current_bps=current_bps,
            window_bps=window_bps,
            eta_seconds=eta_seconds,
            eta_text=eta_text,
            eta_reason=eta_reason,
            elapsed_seconds=max(0.0, now - self._started_at),
            phase=self._phase,
            current_file=self._current_file,
            connections=self._connections,
            source_id=self._source_id,
            verification_bytes_read=self._verification_read,
            verification_bytes_total=self._verification_total,
            verification_bps=self._verification_bps,
        )
