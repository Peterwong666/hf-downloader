from __future__ import annotations

import json
import os
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from .errors import DownloaderError, ErrorCategory, ExitCode, usage_error
from .models import RepoType, SourceProfile, VerifyMode

DEFAULT_MAX_CONNECTIONS = 8
MAX_CONNECTIONS_LIMIT = 16
DEFAULT_CHUNK_SIZE = 16 * 1024 * 1024
DEFAULT_USER_AGENT = "hf-downloader/0.1.0"
_SOURCE_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,64}")
_SOURCE_FIELDS = {
    "id",
    "resolve_base",
    "metadata_base",
    "metadata_capable",
    "explicit_trusted",
    "enabled",
    "priority",
    "max_connections",
}


@dataclass(frozen=True, slots=True)
class AppPaths:
    state_dir: Path
    state_db: Path
    log_dir: Path
    sources_file: Path
    locks_dir: Path

    def as_dict(self) -> dict[str, str]:
        return {
            "state_database": str(self.state_db),
            "log_directory": str(self.log_dir),
            "sources_file": str(self.sources_file),
        }


def default_paths(
    platform_name: str | None = None,
    environ: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> AppPaths:
    env = os.environ if environ is None else environ
    platform_name = platform_name or ("windows" if sys.platform == "win32" else sys.platform)
    home = home or Path(env.get("HOME") or env.get("USERPROFILE") or Path.home())
    if platform_name == "darwin":
        state_dir = home / "Library" / "Application Support" / "hf-downloader"
    elif platform_name in ("win32", "windows"):
        local_app_data = env.get("LOCALAPPDATA")
        base = Path(local_app_data) if local_app_data else home / "AppData" / "Local"
        state_dir = base / "hf-downloader"
    else:
        xdg_state = env.get("XDG_STATE_HOME")
        base = Path(xdg_state) if xdg_state else home / ".local" / "state"
        state_dir = base / "hf-downloader"
    return AppPaths(
        state_dir=state_dir,
        state_db=state_dir / "state.sqlite3",
        log_dir=state_dir / "logs",
        sources_file=state_dir / "sources.json",
        locks_dir=state_dir / "locks",
    )


@dataclass(frozen=True, slots=True)
class RuntimeConfig:
    repo_type: RepoType = "model"
    revision: str | None = None
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    source: str = "auto"
    max_connections: int = DEFAULT_MAX_CONNECTIONS
    proxy: str | None = None
    verify: VerifyMode = "auto"
    prevent_sleep: bool = True
    format: Literal["auto", "human", "plain", "json"] = "auto"
    chunk_size: int = DEFAULT_CHUNK_SIZE
    paths: AppPaths | None = None

    def __post_init__(self) -> None:
        if self.repo_type not in ("model", "dataset"):
            raise usage_error("repo type must be model or dataset", code="INVALID_REPO_TYPE")
        if self.verify not in ("auto", "full", "size"):
            raise usage_error("verify must be auto, full, or size", code="INVALID_VERIFY_MODE")
        if self.format not in ("auto", "human", "plain", "json"):
            raise usage_error("format must be auto, human, plain, or json", code="INVALID_FORMAT")
        object.__setattr__(self, "include", tuple(self.include))
        object.__setattr__(self, "exclude", tuple(self.exclude))
        object.__setattr__(self, "max_connections", parse_max_connections(self.max_connections))
        object.__setattr__(self, "chunk_size", parse_size(self.chunk_size))


def parse_max_connections(value: object) -> int:
    if value is None or isinstance(value, bool):
        raise usage_error("max connections must be an integer from 1 to 16")
    if isinstance(value, str):
        value = value.strip()
        if not value or not value.isdigit():
            raise usage_error("max connections must be an integer from 1 to 16")
    try:
        parsed = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError) as exc:
        raise usage_error("max connections must be an integer from 1 to 16") from exc
    if not 1 <= parsed <= MAX_CONNECTIONS_LIMIT:
        raise usage_error("max connections must be between 1 and 16")
    return parsed


_SIZE_UNITS = {
    "": Decimal(1),
    "b": Decimal(1),
    "kib": Decimal(1024),
    "mib": Decimal(1024**2),
    "gib": Decimal(1024**3),
    "tib": Decimal(1024**4),
    "kb": Decimal(1000),
    "mb": Decimal(1000**2),
    "gb": Decimal(1000**3),
    "tb": Decimal(1000**4),
}
_SIZE_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z]*)\s*$")


def parse_size(value: str | int) -> int:
    if isinstance(value, bool):
        raise usage_error("size must be a positive number of bytes", code="INVALID_SIZE")
    if isinstance(value, int):
        result = value
    else:
        match = _SIZE_RE.fullmatch(value)
        if not match:
            raise usage_error(f"invalid size: {value!r}", code="INVALID_SIZE")
        number, unit = match.groups()
        multiplier = _SIZE_UNITS.get(unit.lower())
        if multiplier is None:
            raise usage_error(f"unknown size unit: {unit!r}", code="INVALID_SIZE")
        try:
            bytes_decimal = Decimal(number) * multiplier
            result = int(bytes_decimal)
            if bytes_decimal != result:
                raise InvalidOperation
        except (InvalidOperation, ValueError) as exc:
            raise usage_error(f"invalid size: {value!r}", code="INVALID_SIZE") from exc
    if result <= 0:
        raise usage_error("size must be greater than zero", code="INVALID_SIZE")
    return result


def _invalid_source(path: Path, message: str) -> DownloaderError:
    return DownloaderError(
        "INVALID_SOURCE_CONFIG",
        f"invalid source configuration {path}: {message}",
        category=ErrorCategory.USAGE,
        exit_code=ExitCode.USAGE,
        hint="Fix or remove sources.json, then retry.",
        retryable=False,
    )


def _require_bool(data: dict[str, Any], key: str) -> None:
    if key in data and not isinstance(data[key], bool):
        raise ValueError(f"{key} must be a boolean")


def _require_int(data: dict[str, Any], key: str) -> None:
    if key in data and (isinstance(data[key], bool) or not isinstance(data[key], int)):
        raise ValueError(f"{key} must be an integer")


def _validate_base_url(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("resolve_base must be a non-empty URL string")
    parsed = urlsplit(value)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError("only http and https source URLs are allowed")
    if not parsed.hostname:
        raise ValueError("source URL must include a host")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("source URLs must not contain credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("source base URLs must not contain a query or fragment")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("source URL contains an invalid port") from exc
    return value.rstrip("/")


def load_sources(path: Path) -> list[SourceProfile]:
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise _invalid_source(path, "file cannot be read as UTF-8 JSON") from exc
    if not isinstance(raw, dict) or set(raw) != {"version", "sources"}:
        raise _invalid_source(path, "top-level object must contain exactly version and sources")
    if raw["version"] != 1 or isinstance(raw["version"], bool):
        raise _invalid_source(path, "version must be 1")
    if not isinstance(raw["sources"], list):
        raise _invalid_source(path, "sources must be an array")

    result: list[SourceProfile] = []
    seen: set[str] = set()
    for item in raw["sources"]:
        try:
            if not isinstance(item, dict):
                raise ValueError("each source must be an object")
            unknown = set(item) - _SOURCE_FIELDS
            if unknown:
                raise ValueError(f"unknown field: {sorted(unknown)[0]}")
            source_id = item.get("id")
            if not isinstance(source_id, str) or not _SOURCE_ID_RE.fullmatch(source_id):
                raise ValueError("id must match [A-Za-z0-9._-]{1,64}")
            if source_id == "official":
                raise ValueError("id 'official' is reserved")
            if source_id in seen:
                raise ValueError(f"duplicate source id: {source_id}")
            resolve_base = _validate_base_url(item.get("resolve_base"))
            metadata_base = (
                _validate_base_url(item["metadata_base"])
                if "metadata_base" in item and item["metadata_base"] is not None
                else resolve_base
            )
            for key in ("metadata_capable", "explicit_trusted", "enabled"):
                _require_bool(item, key)
            _require_int(item, "priority")
            _require_int(item, "max_connections")
            max_connections = item.get("max_connections", DEFAULT_MAX_CONNECTIONS)
            if not 1 <= max_connections <= MAX_CONNECTIONS_LIMIT:
                raise ValueError("max_connections must be between 1 and 16")
            seen.add(source_id)
            result.append(
                SourceProfile(
                    id=source_id,
                    resolve_base=resolve_base,
                    metadata_base=metadata_base,
                    metadata_capable=item.get("metadata_capable", True),
                    explicit_trusted=item.get("explicit_trusted", False),
                    enabled=item.get("enabled", True),
                    priority=item.get("priority", 100),
                    max_connections=max_connections,
                )
            )
        except ValueError as exc:
            raise _invalid_source(path, str(exc)) from exc
    return result
