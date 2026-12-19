from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

RepoType = Literal["model", "dataset"]
VerifyMode = Literal["auto", "full", "size"]
TaskStatus = Literal[
    "preflight",
    "downloading",
    "retry_wait",
    "verifying",
    "paused",
    "failed_recoverable",
    "failed_terminal",
    "completed",
]
ACTIVE_STATUSES = frozenset(
    {
        "preflight",
        "downloading",
        "retry_wait",
        "verifying",
        "paused",
        "failed_recoverable",
    }
)


def utc_now() -> datetime:
    return datetime.now(UTC)


def iso_utc(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def parse_iso_utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class RepoRef:
    repo_type: RepoType | str
    repo_id: str

    def __post_init__(self) -> None:
        if self.repo_type not in ("model", "dataset"):
            raise ValueError("repo_type must be 'model' or 'dataset'")
        normalized = self.repo_id.strip().strip("/")
        if not normalized:
            raise ValueError("repo_id must not be empty")
        object.__setattr__(self, "repo_type", str(self.repo_type))
        object.__setattr__(self, "repo_id", normalized)

    @property
    def normalized_id(self) -> str:
        return self.repo_id.casefold()

    @property
    def api_path(self) -> str:
        prefixes = {"model": "models", "dataset": "datasets"}
        return f"{prefixes[self.repo_type]}/{self.repo_id}"

    def to_dict(self) -> dict[str, str]:
        return {"repo_type": self.repo_type, "repo_id": self.repo_id}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RepoRef:
        return cls(repo_type=data["repo_type"], repo_id=data["repo_id"])


@dataclass(frozen=True, slots=True)
class ManifestFile:
    path: str
    size: int | None = None
    blob_id: str | None = None
    sha256: str | None = None
    lfs: bool = False

    def __post_init__(self) -> None:
        if not self.path:
            raise ValueError("manifest file path must not be empty")
        if self.size is not None and self.size < 0:
            raise ValueError("file size must be non-negative")

    @property
    def checksum_algorithm(self) -> str | None:
        if self.sha256:
            return "sha256"
        if not self.lfs and self.blob_id:
            return "git_sha1"
        return None

    @property
    def expected_checksum(self) -> str | None:
        if self.sha256:
            return self.sha256.lower()
        if not self.lfs and self.blob_id:
            return self.blob_id.lower()
        return None

    @property
    def has_digest(self) -> bool:
        return self.expected_checksum is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "size": self.size,
            "blob_id": self.blob_id,
            "sha256": self.sha256,
            "lfs": self.lfs,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ManifestFile:
        return cls(
            path=data["path"],
            size=data.get("size"),
            blob_id=data.get("blob_id"),
            sha256=data.get("sha256"),
            lfs=bool(data.get("lfs", False)),
        )


@dataclass(frozen=True, slots=True)
class Manifest:
    repo: RepoRef
    commit_sha: str
    files: tuple[ManifestFile, ...]
    metadata_source: str = "official"

    def __post_init__(self) -> None:
        if not self.commit_sha:
            raise ValueError("commit_sha is required")
        paths = [item.path for item in self.files]
        if len(paths) != len(set(paths)):
            raise ValueError("manifest contains duplicate paths")
        object.__setattr__(self, "files", tuple(self.files))

    @property
    def bytes_total(self) -> int | None:
        if any(item.size is None for item in self.files):
            return None
        return sum(item.size or 0 for item in self.files)

    @property
    def has_unknown_sizes(self) -> bool:
        return any(item.size is None for item in self.files)

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo": self.repo.to_dict(),
            "commit_sha": self.commit_sha,
            "files": [item.to_dict() for item in self.files],
            "metadata_source": self.metadata_source,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Manifest:
        return cls(
            repo=RepoRef.from_dict(data["repo"]),
            commit_sha=data["commit_sha"],
            files=tuple(ManifestFile.from_dict(item) for item in data["files"]),
            metadata_source=data.get("metadata_source", "official"),
        )

    def canonical_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True, slots=True)
class SourceProfile:
    id: str
    resolve_base: str
    metadata_base: str | None = None
    metadata_capable: bool = True
    explicit_trusted: bool = False
    enabled: bool = True
    priority: int = 100
    max_connections: int = 8
    kind: str = "custom"

    @property
    def auth_policy(self) -> str:
        if self.kind == "official":
            return "official_only"
        return "explicit_trusted" if self.explicit_trusted else "anonymous"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "resolve_base": self.resolve_base,
            "metadata_base": self.metadata_base,
            "metadata_capable": self.metadata_capable,
            "explicit_trusted": self.explicit_trusted,
            "enabled": self.enabled,
            "priority": self.priority,
            "max_connections": self.max_connections,
            "kind": self.kind,
        }


@dataclass(frozen=True, slots=True)
class FileSnapshot:
    file_id: int
    task_id: str
    file_index: int
    repo_path: str
    expected_size: int | None
    actual_size: int | None
    bytes_committed: int
    status: str
    expected_checksum: str | None = None
    checksum_algorithm: str | None = None
    verification_level: str | None = None
    attempts: int = 0
    last_source_id: str | None = None
    last_error_code: str | None = None
    verified_at: datetime | None = None
    part_path: str | None = None
    final_path: str | None = None


@dataclass(frozen=True, slots=True)
class TaskSnapshot:
    id: str
    scope_key: str
    identity_hash: str
    repo: RepoRef
    requested_revision: str | None
    commit_sha: str
    dest_root: str
    selection_hash: str
    manifest: Manifest
    status: TaskStatus | str
    bytes_committed: int
    bytes_total: int | None
    max_connections: int
    verify_mode: VerifyMode | str
    include_patterns: tuple[str, ...] = field(default_factory=tuple)
    exclude_patterns: tuple[str, ...] = field(default_factory=tuple)
    created_at: datetime | None = None
    updated_at: datetime | None = None
    last_error_code: str | None = None
    last_error_message: str | None = None
    last_exit_code: int | None = None
    files: tuple[FileSnapshot, ...] = ()

    @property
    def progress_percent(self) -> float | None:
        if self.bytes_total is None:
            return None
        if self.bytes_total == 0:
            return 100.0 if self.status == "completed" else None
        return min(100.0, self.bytes_committed * 100.0 / self.bytes_total)

    def list_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "repo_type": self.repo.repo_type,
            "repo_id": self.repo.repo_id,
            "dest_root": self.dest_root,
            "status": self.status,
            "bytes_committed": self.bytes_committed,
            "bytes_total": self.bytes_total,
            "progress_percent": self.progress_percent,
            "updated_at": iso_utc(self.updated_at) if self.updated_at else None,
            "last_error_code": self.last_error_code,
        }
