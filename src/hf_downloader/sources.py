from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from urllib.parse import quote

from .config import _validate_base_url
from .errors import DownloaderError, ErrorCategory, ExitCode
from .models import RepoRef, SourceProfile

DEFAULT_HF_ENDPOINT = "https://huggingface.co"

FAILURE_COOLDOWN_THRESHOLD = 2
COOLDOWN_SECONDS = 60.0
HEALTH_SLOW_THRESHOLD = 2 * 1024 * 1024
SLOW_WINDOW_SECONDS = 30.0


def build_default_sources(
    custom: Iterable[SourceProfile] | None = None,
    *,
    hf_endpoint: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> list[SourceProfile]:
    env = os.environ if environ is None else environ
    endpoint = hf_endpoint if hf_endpoint is not None else env.get("HF_ENDPOINT")
    official = SourceProfile(
        id="official",
        kind="official",
        resolve_base=DEFAULT_HF_ENDPOINT,
        metadata_base=DEFAULT_HF_ENDPOINT,
        metadata_capable=True,
        priority=0,
    )
    sources: list[SourceProfile] = []
    if endpoint and endpoint.rstrip("/") != DEFAULT_HF_ENDPOINT:
        try:
            _validate_base_url(endpoint)
        except ValueError:
            raise DownloaderError(
                "INVALID_HF_ENDPOINT",
                "HF_ENDPOINT must be an http(s) URL without credentials, query, or fragment",
                category=ErrorCategory.USAGE,
                exit_code=ExitCode.USAGE,
            ) from None
        base = endpoint.rstrip("/")
        sources.append(
            SourceProfile(
                id="hf-endpoint",
                kind="custom",
                resolve_base=base,
                metadata_base=base,
                metadata_capable=True,
                explicit_trusted=False,
                priority=-10,
            )
        )
    sources.append(official)
    sources.extend(custom or ())

    seen: set[str] = set()
    for source in sources:
        if source.id in seen:
            raise ValueError(f"duplicate source id: {source.id}")
        seen.add(source.id)
    return sources


def token_for(source: SourceProfile, token: str | None = None) -> str | None:
    if source.kind == "public_mirror":
        return None
    if source.auth_policy == "official_only":
        return token if source.id == "official" else None
    if source.auth_policy == "explicit_trusted":
        return token
    return None


def quote_path(path: str) -> str:
    return "/".join(quote(segment, safe="") for segment in path.split("/"))


def build_resolve_url(
    source: SourceProfile,
    repo: RepoRef | str,
    revision: str,
    path: str,
) -> str:
    repo_id = repo.repo_id if isinstance(repo, RepoRef) else repo
    quoted_repo = "/".join(quote(segment, safe="") for segment in repo_id.split("/"))
    repo_prefix = "datasets/" if isinstance(repo, RepoRef) and repo.repo_type == "dataset" else ""
    return (
        f"{source.resolve_base.rstrip('/')}/{repo_prefix}{quoted_repo}/resolve/"
        f"{quote(revision, safe='')}/{quote_path(path)}"
    )


@dataclass(frozen=True, slots=True)
class HealthKey:
    source_id: str
    proxy_route: str


@dataclass(slots=True)
class SourceHealth:
    consecutive_failures: int = 0
    consecutive_slow: int = 0
    cooldown_until: float = 0.0
    last_slow_at: float | None = None
    throughput_ema: float | None = None
    successful_attempts: int = 0
    cooldown_reason: str | None = None
    recovery_successes: int | None = None
    window_started_at: float | None = None
    window_bytes: int = 0
    window_completed_chunks: int = 0


class SourceManager:
    def __init__(
        self,
        sources: Iterable[SourceProfile],
        *,
        token: str | None = None,
        token_provider: Callable[[], str | None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._sources: dict[str, SourceProfile] = {}
        for source in sources:
            if source.id in self._sources:
                raise ValueError(f"duplicate source id: {source.id}")
            self._sources[source.id] = source
        self._token = token
        self._token_provider = token_provider
        self._clock = clock
        self._health: dict[HealthKey, SourceHealth] = {}
        self._window_lock = threading.RLock()
        self.total_received_bytes = 0

    def get(self, source_id: str) -> SourceProfile:
        try:
            return self._sources[source_id]
        except KeyError:
            raise DownloaderError(
                "SOURCE_NOT_FOUND",
                f"source {source_id!r} is not configured",
                category=ErrorCategory.USAGE,
                exit_code=ExitCode.USAGE,
            ) from None

    def token_for(self, source: SourceProfile | str) -> str | None:
        profile = self.get(source) if isinstance(source, str) else source
        if token_for(profile, "token-allowed") is None:
            return None
        if self._token is not None:
            return self._token
        if self._token_provider is None:
            from huggingface_hub import get_token

            provider = get_token
        else:
            provider = self._token_provider
        resolved = provider()
        return token_for(profile, resolved)

    def resolve_url(
        self,
        source_id: str,
        repo: RepoRef | str,
        revision: str,
        path: str,
    ) -> str:
        return build_resolve_url(self.get(source_id), repo, revision, path)

    def health(self, key: HealthKey) -> SourceHealth:
        if key not in self._health:
            self._health[key] = SourceHealth()
        return self._health[key]

    def record_failure(self, key: HealthKey) -> None:
        health = self.health(key)
        recovering = health.recovery_successes is not None
        health.consecutive_failures += 1
        if recovering or health.consecutive_failures >= FAILURE_COOLDOWN_THRESHOLD:
            health.cooldown_until = self._clock() + COOLDOWN_SECONDS
            health.cooldown_reason = "failure"
            health.recovery_successes = 0

    def cooldown(self, key: HealthKey, reason: str) -> None:
        health = self.health(key)
        health.cooldown_until = self._clock() + COOLDOWN_SECONDS
        health.cooldown_reason = reason
        health.recovery_successes = 0

    def record_slow(
        self,
        key: HealthKey,
        *,
        bytes_per_second: float = 0.0,
        completed_chunks: int = 0,
    ) -> None:
        health = self.health(key)
        if completed_chunks > 0 or bytes_per_second >= HEALTH_SLOW_THRESHOLD:
            health.consecutive_slow = 0
            return
        now = self._clock()
        health.consecutive_slow += 1
        health.last_slow_at = now
        if health.consecutive_slow >= 2:
            health.cooldown_until = now + COOLDOWN_SECONDS
            health.cooldown_reason = "slow"
            health.recovery_successes = 0

    def record_bytes(self, key: HealthKey, count: int) -> None:
        if count > 0:
            with self._window_lock:
                self.total_received_bytes += count
                self.health(key).window_bytes += count

    def evaluate_slow_windows(self, active_keys: set[HealthKey]) -> None:
        with self._window_lock:
            now = self._clock()
            for key, health in list(self._health.items()):
                if key not in active_keys:
                    health.window_started_at = None
                    health.window_bytes = 0
                    health.window_completed_chunks = 0
            for key in active_keys:
                health = self.health(key)
                if health.window_started_at is None:
                    health.window_started_at = now
                    health.window_bytes = 0
                    health.window_completed_chunks = 0
                    continue
                elapsed = now - health.window_started_at
                if elapsed < SLOW_WINDOW_SECONDS:
                    continue
                self.record_slow(
                    key,
                    bytes_per_second=health.window_bytes / elapsed,
                    completed_chunks=health.window_completed_chunks,
                )
                health.window_started_at = now
                health.window_bytes = 0
                health.window_completed_chunks = 0

    def recovery_limit(self, key: HealthKey) -> int | None:
        successes = self.health(key).recovery_successes
        if successes is None:
            return None
        if successes <= 0:
            return 1
        if successes == 1:
            return 2
        return 4

    def record_success(self, key: HealthKey, *, bytes_per_second: float | None = None) -> None:
        health = self.health(key)
        health.consecutive_failures = 0
        health.consecutive_slow = 0
        if health.cooldown_reason != "slow":
            health.cooldown_until = 0.0
            health.cooldown_reason = None
        health.last_slow_at = None
        health.successful_attempts += 1
        if health.recovery_successes is not None:
            health.recovery_successes += 1
            if health.recovery_successes >= 3:
                health.recovery_successes = None
        with self._window_lock:
            health.window_completed_chunks += 1
        if bytes_per_second is not None and bytes_per_second >= 0:
            if health.throughput_ema is None:
                health.throughput_ema = bytes_per_second
            else:
                health.throughput_ema = 0.7 * health.throughput_ema + 0.3 * bytes_per_second

    def should_switch_for_throughput(self, current: HealthKey, alternative: HealthKey) -> bool:
        current_health = self.health(current)
        alternative_health = self.health(alternative)
        if alternative_health.successful_attempts == 0 or alternative_health.throughput_ema is None:
            return False
        if self.is_cooling(alternative):
            return False
        if current_health.throughput_ema is None:
            return False
        return alternative_health.throughput_ema >= current_health.throughput_ema * 1.5

    def is_cooling(self, key: HealthKey) -> bool:
        return self._clock() < self.health(key).cooldown_until

    def cooldown_remaining(self, key: HealthKey) -> float:
        return max(0.0, self.health(key).cooldown_until - self._clock())

    def candidates(
        self,
        requested: str | None = "auto",
        *,
        proxy_route: str = "direct",
        include_cooling: bool = False,
    ) -> list[SourceProfile]:
        if requested not in (None, "auto"):
            selected = self.get(requested or "")
            if not selected.enabled:
                raise DownloaderError(
                    "SOURCE_DISABLED",
                    f"source {selected.id!r} is disabled",
                    category=ErrorCategory.USAGE,
                    exit_code=ExitCode.USAGE,
                )
            profiles = [selected]
        else:
            profiles = [source for source in self._sources.values() if source.enabled]
        profiles.sort(key=lambda source: (source.priority, source.id))
        if not profiles or include_cooling:
            return profiles

        available = [
            source
            for source in profiles
            if not self.is_cooling(HealthKey(source.id, proxy_route))
        ]
        return available or profiles
