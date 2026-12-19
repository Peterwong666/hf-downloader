from __future__ import annotations

import pytest

from hf_downloader.progress import ProgressTracker, format_bytes, format_eta


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_fixed_speed_average_current_percent_and_eta() -> None:
    clock = FakeClock()
    tracker = ProgressTracker(bytes_total=10_000, clock=clock)
    tracker.update(0, phase="downloading", current_file="model.bin", source_id="official", connections=8)

    for second in range(1, 61):
        clock.now = float(second)
        tracker.update(second * 100)

    snapshot = tracker.snapshot()
    assert snapshot.bytes_committed == 6_000
    assert snapshot.bytes_total == 10_000
    assert snapshot.bytes_remaining == 4_000
    assert snapshot.percent == pytest.approx(60.0)
    assert snapshot.average_bps == pytest.approx(100.0, rel=0.05)
    assert snapshot.current_bps == pytest.approx(100.0, rel=0.05)
    assert snapshot.eta_seconds == pytest.approx(40.0, rel=0.05)
    assert snapshot.eta_text == "约 40 秒"
    assert snapshot.elapsed_seconds == pytest.approx(60.0)
    assert snapshot.current_file == "model.bin"
    assert snapshot.source_id == "official"
    assert snapshot.connections == 8
    assert snapshot.phase == "downloading"


def test_eta_requires_ten_seconds_of_samples_and_text_changes_at_most_once_per_second() -> None:
    clock = FakeClock()
    tracker = ProgressTracker(bytes_total=1_000_000, clock=clock, ema_tau_seconds=0.1)
    tracker.update(0, phase="downloading")

    for second in range(1, 11):
        clock.now = float(second)
        tracker.update(second * 100)

    at_ten = tracker.snapshot()
    assert at_ten.eta_seconds is not None
    first_text = at_ten.eta_text
    assert first_text.startswith("约")

    clock.now = 10.25
    tracker.update(1_000, received_bytes=10_000)
    assert tracker.snapshot().eta_text == first_text
    clock.now = 10.5
    assert tracker.snapshot().eta_text == first_text
    clock.now = 10.9
    assert tracker.snapshot().eta_text == first_text

    clock.now = 11.3
    tracker.update(1_000, received_bytes=10_000)
    assert tracker.snapshot().eta_text != first_text


@pytest.mark.parametrize(
    ("phase", "expected_reason"),
    [
        ("retry_wait", "等待重试"),
        ("paused", "暂停"),
        ("verifying", "校验"),
        ("failed_recoverable", "重试"),
    ],
)
def test_non_downloading_phases_never_show_eta(phase: str, expected_reason: str) -> None:
    clock = FakeClock()
    tracker = ProgressTracker(bytes_total=10_000, clock=clock)
    tracker.update(0, phase="downloading")
    for second in range(1, 12):
        clock.now = float(second)
        tracker.update(second * 100, phase=phase)

    snapshot = tracker.snapshot()
    assert snapshot.eta_seconds is None
    assert snapshot.eta_text == "--"
    assert expected_reason in (snapshot.eta_reason or "")


def test_unknown_total_and_zero_speed_show_no_eta() -> None:
    clock = FakeClock()
    unknown = ProgressTracker(bytes_total=None, clock=clock)
    unknown.update(0, phase="downloading")
    for second in range(1, 12):
        clock.now = float(second)
        unknown.update(second * 100)
    unknown_snapshot = unknown.snapshot()
    assert unknown_snapshot.bytes_total is None
    assert unknown_snapshot.percent is None
    assert unknown_snapshot.eta_text == "--"
    assert "总大小未知" in (unknown_snapshot.eta_reason or "")

    clock.now = 0.0
    stalled = ProgressTracker(bytes_total=10_000, clock=clock)
    stalled.update(0, phase="downloading")
    for second in range(1, 12):
        clock.now = float(second)
        stalled.update(0)
    stalled_snapshot = stalled.snapshot()
    assert stalled_snapshot.current_bps == 0
    assert stalled_snapshot.eta_text == "--"
    assert "速度" in (stalled_snapshot.eta_reason or "")


def test_verification_bytes_are_separate_from_network_progress() -> None:
    clock = FakeClock()
    tracker = ProgressTracker(bytes_total=2_000, clock=clock)
    tracker.update(2_000, phase="verifying", verification_bytes_read=500, verification_bytes_total=2_000)
    snapshot = tracker.snapshot()
    assert snapshot.percent == pytest.approx(100.0)
    assert snapshot.verification_bytes_read == 500
    assert snapshot.verification_bytes_total == 2_000
    assert snapshot.eta_text == "--"


def test_verification_speed_is_separate_and_cleared_when_verification_ends() -> None:
    clock = FakeClock()
    tracker = ProgressTracker(bytes_total=2_000, clock=clock)
    tracker.update(
        2_000,
        phase="verifying",
        current_file="a.bin",
        verification_bytes_read=0,
        verification_bytes_total=2_000,
    )
    clock.now = 2
    snapshot = tracker.update(
        2_000,
        phase="verifying",
        current_file="a.bin",
        verification_bytes_read=1_000,
        verification_bytes_total=2_000,
    )
    assert snapshot.verification_bps == pytest.approx(500.0)
    assert snapshot.current_bps in {None, 0.0}

    clock.now = 3
    snapshot = tracker.update(
        2_000,
        phase="downloading",
        current_file="b.bin",
        verification_bytes_read=None,
        verification_bytes_total=None,
    )
    assert snapshot.verification_bytes_read is None
    assert snapshot.verification_bytes_total is None
    assert snapshot.verification_bps is None


def test_format_helpers_are_stable() -> None:
    assert format_eta(None) == "--"
    assert format_eta(42) == "约 42 秒"
    assert format_eta(90) == "约 1 分 30 秒"
    assert format_eta(3_700) == "约 1 小时 1 分"
    assert format_bytes(512) == "512 B"
    assert format_bytes(1024) == "1.00 KiB"
    assert format_bytes(1024 * 1024) == "1.00 MiB"
