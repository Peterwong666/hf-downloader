from __future__ import annotations

import pytest

from hf_downloader.errors import DownloaderError
from hf_downloader.models import RepoRef, SourceProfile
from hf_downloader.sources import (
    HEALTH_SLOW_THRESHOLD,
    HealthKey,
    SourceManager,
    build_default_sources,
    build_resolve_url,
)


def custom_source(**overrides: object) -> SourceProfile:
    values = {
        "id": "company",
        "resolve_base": "https://hf.example.com",
        "metadata_base": "https://hf.example.com",
        "priority": 20,
    }
    values.update(overrides)
    return SourceProfile(**values)  # type: ignore[arg-type]


def test_default_sources_keep_fixed_official_identity_and_include_custom() -> None:
    custom = custom_source()
    sources = build_default_sources([custom], environ={})

    assert [source.id for source in sources] == ["official", "company"]
    official = sources[0]
    assert official.kind == "official"
    assert official.resolve_base == "https://huggingface.co"
    assert official.auth_policy == "official_only"
    assert official.metadata_capable is True
    assert sources[1] is custom


def test_non_default_hf_endpoint_is_separate_anonymous_source_without_changing_official() -> None:
    sources = build_default_sources(
        [],
        environ={"HF_ENDPOINT": "https://hf-mirror.example.com/"},
    )

    assert [source.id for source in sources] == ["hf-endpoint", "official"]
    endpoint = sources[0]
    assert endpoint.kind == "custom"
    assert endpoint.auth_policy == "anonymous"
    assert endpoint.resolve_base == "https://hf-mirror.example.com"
    assert sources[1].id == "official"
    assert sources[1].auth_policy == "official_only"


def test_default_hf_endpoint_does_not_add_another_source() -> None:
    sources = build_default_sources(
        [],
        environ={"HF_ENDPOINT": "https://huggingface.co/"},
    )
    assert [source.id for source in sources] == ["official"]


def test_invalid_hf_endpoint_is_a_usage_error_without_url_echo() -> None:
    with pytest.raises(DownloaderError) as caught:
        build_default_sources(
            [],
            environ={"HF_ENDPOINT": "https://user:secret@hf.example.com"},
        )
    assert caught.value.exit_code == 2
    assert "secret" not in str(caught.value)


def test_resolve_url_quotes_repo_revision_and_each_path_segment() -> None:
    source = custom_source(resolve_base="https://hf.example.com/mirror/")
    url = build_resolve_url(
        source,
        RepoRef("model", "Org/模型 repo"),
        "ab/cd",
        "dir/文件 名.txt",
    )
    assert url == (
        "https://hf.example.com/mirror/Org/%E6%A8%A1%E5%9E%8B%20repo/"
        "resolve/ab%2Fcd/dir/%E6%96%87%E4%BB%B6%20%E5%90%8D.txt"
    )


def test_manager_resolve_url_uses_selected_profile() -> None:
    manager = SourceManager([custom_source()])
    assert manager.resolve_url(
        "company",
        RepoRef("dataset", "org/data"),
        "a" * 40,
        "data.json",
    ) == f"https://hf.example.com/datasets/org/data/resolve/{'a' * 40}/data.json"


def test_unknown_source_and_duplicate_official_are_rejected() -> None:
    manager = SourceManager(build_default_sources(environ={}))
    with pytest.raises(DownloaderError) as caught:
        manager.get("missing")
    assert caught.value.exit_code == 2

    official = SourceProfile(id="official", resolve_base="https://other.example.com", kind="custom")
    with pytest.raises(ValueError, match="duplicate"):
        build_default_sources([official], environ={})


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def test_failure_cooldown_is_scoped_to_source_and_proxy_route() -> None:
    clock = FakeClock()
    manager = SourceManager(build_default_sources(environ={}), clock=clock)
    direct = HealthKey("official", "direct")
    proxy = HealthKey("official", "http://proxy.example.com:8080")

    manager.record_failure(direct)
    assert manager.is_cooling(direct) is False
    manager.record_failure(direct)
    assert manager.is_cooling(direct) is True
    assert manager.is_cooling(proxy) is False
    assert manager.cooldown_remaining(direct) == 60

    clock.now += 60
    assert manager.is_cooling(direct) is False


def test_slow_evaluations_are_recorded_and_two_consecutive_ones_cool_down() -> None:
    clock = FakeClock()
    manager = SourceManager(build_default_sources(environ={}), clock=clock)
    key = HealthKey("official", "direct")

    assert HEALTH_SLOW_THRESHOLD == 2 * 1024 * 1024
    manager.record_slow(key, bytes_per_second=1024, completed_chunks=0)
    assert manager.health(key).consecutive_slow == 1
    assert manager.is_cooling(key) is False
    clock.now += 15
    manager.record_slow(key, bytes_per_second=2 * 1024 * 1024 - 1, completed_chunks=0)
    assert manager.health(key).consecutive_slow == 2
    assert manager.health(key).last_slow_at == 115
    assert manager.is_cooling(key) is True

    manager.record_success(key)
    assert manager.health(key).consecutive_failures == 0
    assert manager.health(key).consecutive_slow == 0
    assert manager.is_cooling(key) is True
    assert manager.cooldown_remaining(key) == 60


def test_slow_cooldown_starts_probe_recovery_phase() -> None:
    clock = FakeClock()
    manager = SourceManager(build_default_sources(environ={}), clock=clock)
    key = HealthKey("official", "direct")

    manager.record_slow(key, bytes_per_second=1024, completed_chunks=0)
    assert manager.recovery_limit(key) is None
    manager.record_slow(key, bytes_per_second=1024, completed_chunks=0)

    assert manager.is_cooling(key) is True
    assert manager.health(key).recovery_successes == 0
    assert manager.recovery_limit(key) == 1


def test_successful_recovery_expands_connection_limit_1_2_4_then_unlimited() -> None:
    clock = FakeClock()
    manager = SourceManager(build_default_sources(environ={}), clock=clock)
    direct = HealthKey("official", "direct")
    proxy = HealthKey("official", "http://proxy.example.com:8080")
    manager.record_failure(direct)
    manager.record_failure(direct)
    clock.now += 60

    assert manager.recovery_limit(direct) == 1
    manager.record_success(direct)
    assert manager.recovery_limit(direct) == 2
    manager.record_success(direct)
    assert manager.recovery_limit(direct) == 4
    manager.record_success(direct)
    assert manager.recovery_limit(direct) is None
    assert manager.health(direct).recovery_successes is None
    assert manager.recovery_limit(proxy) is None


def test_failure_during_recovery_restarts_cooldown_at_one_connection() -> None:
    clock = FakeClock()
    manager = SourceManager(build_default_sources(environ={}), clock=clock)
    key = HealthKey("official", "direct")
    manager.record_failure(key)
    manager.record_failure(key)
    clock.now += 60
    manager.record_success(key)
    assert manager.health(key).recovery_successes == 1
    assert manager.recovery_limit(key) == 2

    manager.record_failure(key)

    assert manager.is_cooling(key) is True
    assert manager.cooldown_remaining(key) == 60
    assert manager.health(key).recovery_successes == 0
    assert manager.recovery_limit(key) == 1


def test_active_source_windows_sample_bytes_and_cool_after_two_low_evaluations() -> None:
    clock = FakeClock()
    manager = SourceManager(build_default_sources(environ={}), clock=clock)
    key = HealthKey("official", "direct")

    manager.evaluate_slow_windows({key})
    manager.record_bytes(key, 1024)
    clock.now += 30
    manager.evaluate_slow_windows({key})
    assert manager.health(key).consecutive_slow == 1
    assert manager.is_cooling(key) is False

    clock.now += 30
    manager.evaluate_slow_windows({key})
    assert manager.health(key).consecutive_slow == 2
    assert manager.is_cooling(key) is True


def test_completed_chunk_exempts_the_current_low_speed_window() -> None:
    clock = FakeClock()
    manager = SourceManager(build_default_sources(environ={}), clock=clock)
    key = HealthKey("official", "direct")

    manager.evaluate_slow_windows({key})
    manager.record_success(key)
    clock.now += 30
    manager.evaluate_slow_windows({key})
    assert manager.health(key).consecutive_slow == 0
    assert manager.is_cooling(key) is False


def test_slow_window_with_completed_chunk_or_sufficient_speed_does_not_count() -> None:
    manager = SourceManager(build_default_sources(environ={}))
    key = HealthKey("official", "direct")
    manager.record_slow(key, bytes_per_second=1024, completed_chunks=1)
    manager.record_slow(key, bytes_per_second=HEALTH_SLOW_THRESHOLD, completed_chunks=0)
    assert manager.health(key).consecutive_slow == 0


def test_candidates_honor_source_selection_and_ignore_cooldown_only_when_all_cooling() -> None:
    manager = SourceManager(build_default_sources([custom_source()], environ={}))
    official = HealthKey("official", "direct")
    company = HealthKey("company", "direct")
    manager.record_failure(official)
    manager.record_failure(official)

    assert [source.id for source in manager.candidates()] == ["company"]
    assert [source.id for source in manager.candidates(requested="official")] == ["official"]

    manager.record_failure(company)
    manager.record_failure(company)
    assert {source.id for source in manager.candidates()} == {"official", "company"}
