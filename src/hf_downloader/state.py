from __future__ import annotations

import hashlib
import json
import os
import socket
import sqlite3
import threading
import uuid
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import DEFAULT_CHUNK_SIZE
from .errors import DownloaderError, ErrorCategory, ExitCode, usage_error
from .models import (
    ACTIVE_STATUSES,
    FileSnapshot,
    Manifest,
    RepoRef,
    TaskSnapshot,
    iso_utc,
    parse_iso_utc,
    utc_now,
)
from .paths import validate_manifest_paths
from .selection import normalize_patterns

SCHEMA_VERSION = 1
MAX_TASK_EVENTS = 500
TASK_STATUSES = {
    "preflight",
    "downloading",
    "retry_wait",
    "verifying",
    "paused",
    "failed_recoverable",
    "failed_terminal",
    "completed",
}

_SCHEMA = """
CREATE TABLE task (
    id TEXT PRIMARY KEY,
    scope_key TEXT NOT NULL UNIQUE,
    identity_hash TEXT NOT NULL,
    repo_type TEXT NOT NULL,
    repo_id TEXT NOT NULL,
    requested_revision TEXT,
    commit_sha TEXT NOT NULL,
    dest_root TEXT NOT NULL,
    selection_hash TEXT NOT NULL,
    manifest_json TEXT NOT NULL,
    status TEXT NOT NULL,
    bytes_total INTEGER,
    bytes_committed INTEGER NOT NULL DEFAULT 0,
    max_connections INTEGER NOT NULL,
    chunk_size INTEGER NOT NULL,
    verify_mode TEXT NOT NULL,
    include_json TEXT NOT NULL,
    exclude_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_error_code TEXT,
    last_error_message TEXT,
    last_exit_code INTEGER
);

CREATE TABLE file (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES task(id) ON DELETE CASCADE,
    file_index INTEGER NOT NULL,
    repo_path TEXT NOT NULL,
    expected_size INTEGER,
    actual_size INTEGER,
    bytes_committed INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    checksum_algorithm TEXT,
    expected_checksum TEXT,
    verification_level TEXT,
    verified_at TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    verification_attempts INTEGER NOT NULL DEFAULT 0,
    last_source_id TEXT,
    last_error_code TEXT,
    part_path TEXT,
    final_path TEXT NOT NULL,
    UNIQUE(task_id, file_index),
    UNIQUE(task_id, repo_path)
);

CREATE TABLE chunk (
    id INTEGER PRIMARY KEY,
    file_id INTEGER NOT NULL REFERENCES file(id) ON DELETE CASCADE,
    chunk_index INTEGER NOT NULL,
    offset_bytes INTEGER NOT NULL,
    length_bytes INTEGER NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_source_id TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(file_id, chunk_index)
);

CREATE TABLE task_event (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES task(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    level TEXT NOT NULL,
    code TEXT NOT NULL,
    source_id TEXT,
    message TEXT
);

CREATE INDEX idx_file_task ON file(task_id, file_index);
CREATE INDEX idx_chunk_file ON chunk(file_id, chunk_index);
CREATE INDEX idx_event_task ON task_event(task_id, id);
CREATE INDEX idx_task_status_updated ON task(status, updated_at);
"""

_REQUIRED_TABLES = {"task", "file", "chunk", "task_event"}


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _absolute_dest(dest_root: Path | str) -> str:
    return str(Path(dest_root).expanduser().resolve(strict=False))


def make_scope_key(
    repo: RepoRef,
    dest_root: Path | str,
    include_patterns: Sequence[str] = (),
    exclude_patterns: Sequence[str] = (),
) -> str:
    payload = {
        "repo_type": repo.repo_type,
        "repo_id": repo.normalized_id,
        "dest_root": _absolute_dest(dest_root),
        "include": list(normalize_patterns(include_patterns)),
        "exclude": list(normalize_patterns(exclude_patterns)),
    }
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def make_identity_hash(scope_key: str, commit_sha: str) -> str:
    return hashlib.sha256(f"{scope_key}\0{commit_sha}".encode()).hexdigest()


def _state_error(
    code: str,
    message: str,
    *,
    exit_code: ExitCode,
    category: ErrorCategory,
    hint: str | None = None,
) -> DownloaderError:
    return DownloaderError(
        code,
        message,
        category=category,
        exit_code=exit_code,
        hint=hint,
        retryable=False,
    )


@dataclass(frozen=True, slots=True)
class ChunkRecord:
    id: int
    file_id: int
    file_index: int
    repo_path: str
    chunk_index: int
    offset_bytes: int
    length_bytes: int
    status: str
    attempts: int
    last_source_id: str | None
    sequential: bool = False


class StateStore:
    def __init__(self, connection: sqlite3.Connection, path: Path, chunk_size: int = DEFAULT_CHUNK_SIZE) -> None:
        self._connection = connection
        self.path = path
        self.chunk_size = chunk_size
        self._lock = threading.RLock()

    @classmethod
    def open_or_create(cls, path: Path | str, *, chunk_size: int = DEFAULT_CHUNK_SIZE) -> StateStore:
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        db_path = Path(path)
        try:
            db_path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(
                db_path,
                timeout=5.0,
                isolation_level=None,
                check_same_thread=False,
            )
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA busy_timeout=5000")
            connection.execute("PRAGMA synchronous=FULL")
            version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if version == 0:
                connection.execute("BEGIN IMMEDIATE")
                try:
                    version = int(connection.execute("PRAGMA user_version").fetchone()[0])
                    if version == 0:
                        existing = {
                            row[0]
                            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
                        }
                        if existing:
                            raise _state_error(
                                "STATE_SCHEMA_INVALID",
                                "state database has tables but no supported schema version; refusing to modify or delete it",
                                exit_code=ExitCode.CONSISTENCY,
                                category=ErrorCategory.CONSISTENCY,
                            )
                        for statement in _SCHEMA.split(";"):
                            if statement.strip():
                                connection.execute(statement)
                        connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                        version = SCHEMA_VERSION
                    connection.execute("COMMIT")
                except BaseException:
                    if connection.in_transaction:
                        connection.execute("ROLLBACK")
                    raise
            if version > SCHEMA_VERSION:
                raise _state_error(
                    "SCHEMA_NEWER",
                    f"state database schema {version} is newer than supported schema {SCHEMA_VERSION}; upgrade hf-downloader",
                    exit_code=ExitCode.CONSISTENCY,
                    category=ErrorCategory.CONSISTENCY,
                    hint="Upgrade hf-downloader to a version that supports this state database; do not downgrade or delete it.",
                )
            if version != SCHEMA_VERSION or not cls._schema_is_valid(connection):
                raise _state_error(
                    "STATE_SCHEMA_INVALID",
                    "state database schema is invalid or requires an unsupported migration; refusing to modify it",
                    exit_code=ExitCode.CONSISTENCY,
                    category=ErrorCategory.CONSISTENCY,
                )
            connection.execute("PRAGMA journal_mode=DELETE")
            return cls(connection, db_path, chunk_size=chunk_size)
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                raise _state_error(
                    "DB_LOCKED",
                    "state database is busy or locked by another process",
                    exit_code=ExitCode.USAGE,
                    category=ErrorCategory.USAGE,
                    hint="Close the other hf-downloader process using this state database, then retry; task lock files are safe to leave in place.",
                ) from exc
            raise
        except Exception:
            if "connection" in locals():
                connection.close()
            raise

    @staticmethod
    def _schema_is_valid(connection: sqlite3.Connection) -> bool:
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if not _REQUIRED_TABLES.issubset(tables):
            return False
        required_columns = {
            "task": {"id", "scope_key", "identity_hash", "manifest_json", "last_exit_code", "chunk_size"},
            "file": {
                "id",
                "task_id",
                "file_index",
                "repo_path",
                "actual_size",
                "verification_level",
                "verification_attempts",
                "verified_at",
            },
            "chunk": {"id", "file_id", "chunk_index", "offset_bytes", "length_bytes", "status"},
            "task_event": {"id", "task_id", "created_at", "code"},
        }
        for table, expected in required_columns.items():
            columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
            if not expected.issubset(columns):
                return False
        return True

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def __enter__(self) -> StateStore:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                self._connection.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                    raise _state_error(
                        "DB_LOCKED",
                        "state database is locked by another process",
                        exit_code=ExitCode.USAGE,
                        category=ErrorCategory.USAGE,
                    ) from exc
                raise
            try:
                yield self._connection
                self._connection.execute("COMMIT")
            except Exception:
                try:
                    self._connection.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

    def create_or_reuse_task(
        self,
        *,
        manifest: Manifest,
        dest_root: Path | str,
        requested_revision: str | None,
        max_connections: int,
        verify_mode: str | None = None,
        include_patterns: Sequence[str],
        exclude_patterns: Sequence[str],
        allow_verify_change: bool = False,
    ) -> TaskSnapshot:
        include = normalize_patterns(include_patterns)
        exclude = normalize_patterns(exclude_patterns)
        validate_manifest_paths([item.path for item in manifest.files])
        dest = _absolute_dest(dest_root)
        scope = make_scope_key(manifest.repo, dest, include, exclude)
        identity = make_identity_hash(scope, manifest.commit_sha)
        selection = hashlib.sha256(_canonical_json({"include": include, "exclude": exclude}).encode()).hexdigest()
        manifest_signature = _canonical_json([item.to_dict() for item in manifest.files])
        now = iso_utc(utc_now())

        with self.transaction() as connection:
            row = connection.execute("SELECT * FROM task WHERE scope_key=?", (scope,)).fetchone()
            if row is not None:
                if row["commit_sha"] != manifest.commit_sha:
                    raise _state_error(
                        "REVISION_CHANGED",
                        f"existing task is pinned to {row['commit_sha']}; resolved revision is {manifest.commit_sha}",
                        exit_code=ExitCode.USAGE,
                        category=ErrorCategory.USAGE,
                        hint="Resume the pinned task with its task ID, or use a new destination directory for the new revision.",
                    )
                stored_manifest = Manifest.from_dict(json.loads(row["manifest_json"]))
                stored_signature = _canonical_json([item.to_dict() for item in stored_manifest.files])
                if stored_signature != manifest_signature:
                    raise _state_error(
                        "MANIFEST_CHANGED",
                        "repository file list or metadata changed at the fixed commit; refusing to reuse the task",
                        exit_code=ExitCode.CONSISTENCY,
                        category=ErrorCategory.CONSISTENCY,
                    )
                requested_verify_mode = row["verify_mode"] if verify_mode is None else verify_mode
                if row["verify_mode"] != requested_verify_mode:
                    if not allow_verify_change:
                        raise usage_error(
                            f"existing task verify mode is {row['verify_mode']}, not {requested_verify_mode}; "
                            "pass the explicit mode to update it or use resume",
                            code="TASK_CONFIG_MISMATCH",
                        )
                    connection.execute(
                        "UPDATE task SET verify_mode=?, updated_at=? WHERE id=?",
                        (requested_verify_mode, now, row["id"]),
                    )
                return self._load_task(connection, row["id"])

            task_id = str(uuid.uuid4())
            total = manifest.bytes_total
            new_verify_mode = "auto" if verify_mode is None else verify_mode
            connection.execute(
                """
                INSERT INTO task (
                    id, scope_key, identity_hash, repo_type, repo_id, requested_revision,
                    commit_sha, dest_root, selection_hash, manifest_json, status, bytes_total,
                    bytes_committed, max_connections, chunk_size, verify_mode, include_json,
                    exclude_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'preflight', ?, 0, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    scope,
                    identity,
                    manifest.repo.repo_type,
                    manifest.repo.repo_id,
                    requested_revision,
                    manifest.commit_sha,
                    dest,
                    selection,
                    _canonical_json(manifest.to_dict()),
                    total,
                    max_connections,
                    self.chunk_size,
                    new_verify_mode,
                    _canonical_json(include),
                    _canonical_json(exclude),
                    now,
                    now,
                ),
            )
            for index, item in enumerate(manifest.files):
                final_path = str(Path(dest).joinpath(*item.path.split("/")))
                cursor = connection.execute(
                    """
                    INSERT INTO file (
                        task_id, file_index, repo_path, expected_size, status,
                        checksum_algorithm, expected_checksum, part_path, final_path
                    ) VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?)
                    """,
                    (
                        task_id,
                        index,
                        item.path,
                        item.size,
                        item.checksum_algorithm,
                        item.expected_checksum,
                        None,
                        final_path,
                    ),
                )
                file_id = int(cursor.lastrowid)
                part_path = str(Path(dest) / ".hf-downloader" / "parts" / task_id / f"{file_id}.part")
                connection.execute("UPDATE file SET part_path=? WHERE id=?", (part_path, file_id))
                if item.size is not None and item.size > 0:
                    for chunk_index, offset in enumerate(range(0, item.size, self.chunk_size)):
                        length = min(self.chunk_size, item.size - offset)
                        connection.execute(
                            """
                            INSERT INTO chunk (
                                file_id, chunk_index, offset_bytes, length_bytes, status, updated_at
                            ) VALUES (?, ?, ?, ?, 'pending', ?)
                            """,
                            (file_id, chunk_index, offset, length, now),
                        )
            self._insert_event(
                connection,
                task_id,
                now,
                "info",
                "TASK_CREATED",
                None,
                f"task created with {len(manifest.files)} files",
            )
            return self._load_task(connection, task_id)

    def get_task(self, task_id: str) -> TaskSnapshot | None:
        with self._lock:
            row = self._connection.execute("SELECT * FROM task WHERE id=?", (task_id,)).fetchone()
            if row is None:
                return None
            return self._load_task(self._connection, task_id)

    def get_task_by_scope(
        self,
        repo: RepoRef,
        dest_root: Path | str,
        include_patterns: Sequence[str] = (),
        exclude_patterns: Sequence[str] = (),
    ) -> TaskSnapshot | None:
        scope = make_scope_key(repo, dest_root, include_patterns, exclude_patterns)
        with self._lock:
            row = self._connection.execute("SELECT id FROM task WHERE scope_key=?", (scope,)).fetchone()
            return self.get_task(row["id"]) if row is not None else None

    def _load_task(self, connection: sqlite3.Connection, task_id: str) -> TaskSnapshot:
        row = connection.execute("SELECT * FROM task WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise _state_error("TASK_NOT_FOUND", "task not found", exit_code=ExitCode.USAGE, category=ErrorCategory.USAGE)
        file_rows = connection.execute("SELECT * FROM file WHERE task_id=? ORDER BY file_index", (task_id,)).fetchall()
        files = tuple(self._file_from_row(item) for item in file_rows)
        manifest = Manifest.from_dict(json.loads(row["manifest_json"]))
        return TaskSnapshot(
            id=row["id"],
            scope_key=row["scope_key"],
            identity_hash=row["identity_hash"],
            repo=RepoRef(row["repo_type"], row["repo_id"]),
            requested_revision=row["requested_revision"],
            commit_sha=row["commit_sha"],
            dest_root=row["dest_root"],
            selection_hash=row["selection_hash"],
            manifest=manifest,
            status=row["status"],
            bytes_committed=row["bytes_committed"],
            bytes_total=row["bytes_total"],
            max_connections=row["max_connections"],
            verify_mode=row["verify_mode"],
            include_patterns=tuple(json.loads(row["include_json"])),
            exclude_patterns=tuple(json.loads(row["exclude_json"])),
            created_at=parse_iso_utc(row["created_at"]),
            updated_at=parse_iso_utc(row["updated_at"]),
            last_error_code=row["last_error_code"],
            last_error_message=row["last_error_message"],
            last_exit_code=row["last_exit_code"],
            files=files,
        )

    @staticmethod
    def _file_from_row(row: sqlite3.Row) -> FileSnapshot:
        verified_at = row["verified_at"]
        return FileSnapshot(
            file_id=row["id"],
            task_id=row["task_id"],
            file_index=row["file_index"],
            repo_path=row["repo_path"],
            expected_size=row["expected_size"],
            actual_size=row["actual_size"],
            bytes_committed=row["bytes_committed"],
            status=row["status"],
            expected_checksum=row["expected_checksum"],
            checksum_algorithm=row["checksum_algorithm"],
            verification_level=row["verification_level"],
            attempts=row["attempts"],
            last_source_id=row["last_source_id"],
            last_error_code=row["last_error_code"],
            verified_at=parse_iso_utc(verified_at) if verified_at else None,
            part_path=row["part_path"],
            final_path=row["final_path"],
        )

    def list_tasks(self, status_filter: str = "active") -> list[TaskSnapshot]:
        with self._lock:
            if status_filter == "active":
                placeholders = ",".join("?" for _ in ACTIVE_STATUSES)
                rows = self._connection.execute(
                    f"SELECT id FROM task WHERE status IN ({placeholders}) ORDER BY updated_at DESC, id",
                    tuple(ACTIVE_STATUSES),
                ).fetchall()
            elif status_filter == "completed":
                rows = self._connection.execute(
                    "SELECT id FROM task WHERE status='completed' ORDER BY updated_at DESC, id"
                ).fetchall()
            elif status_filter == "failed":
                rows = self._connection.execute(
                    "SELECT id FROM task WHERE status IN ('failed_recoverable', 'failed_terminal') ORDER BY updated_at DESC, id"
                ).fetchall()
            elif status_filter == "all":
                rows = self._connection.execute("SELECT id FROM task ORDER BY updated_at DESC, id").fetchall()
            elif status_filter in TASK_STATUSES:
                rows = self._connection.execute(
                    "SELECT id FROM task WHERE status=? ORDER BY updated_at DESC, id", (status_filter,)
                ).fetchall()
            else:
                raise usage_error(f"invalid task status filter: {status_filter}", code="INVALID_STATUS")
            return [self._load_task(self._connection, row["id"]) for row in rows]

    def pending_chunks(self, task_id: str) -> list[ChunkRecord]:
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT c.*, f.file_index, f.repo_path FROM chunk c
                JOIN file f ON f.id=c.file_id
                WHERE f.task_id=? AND f.status != 'completed' AND c.status IN ('pending', 'failed')
                ORDER BY f.file_index, c.chunk_index
                """,
                (task_id,),
            ).fetchall()
            return [self._chunk_from_row(row) for row in rows]

    @staticmethod
    def _chunk_from_row(row: sqlite3.Row) -> ChunkRecord:
        return ChunkRecord(
            id=row["id"],
            file_id=row["file_id"],
            file_index=row["file_index"],
            repo_path=row["repo_path"],
            chunk_index=row["chunk_index"],
            offset_bytes=row["offset_bytes"],
            length_bytes=row["length_bytes"],
            status=row["status"],
            attempts=row["attempts"],
            last_source_id=row["last_source_id"],
        )

    def mark_chunk_downloading(self, file_id: int, chunk_index: int, *, source_id: str) -> None:
        now = iso_utc(utc_now())
        with self.transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE chunk SET status='downloading', attempts=attempts+1,
                    last_source_id=?, updated_at=?
                WHERE file_id=? AND chunk_index=?
                """,
                (source_id, now, file_id, chunk_index),
            )
            if cursor.rowcount != 1:
                raise _state_error("CHUNK_NOT_FOUND", "chunk not found", exit_code=1, category=ErrorCategory.INTERNAL)
            connection.execute(
                "UPDATE file SET status='downloading', attempts=attempts+1, last_source_id=? WHERE id=?",
                (source_id, file_id),
            )
            connection.execute(
                "UPDATE task SET status='downloading', updated_at=? WHERE id=(SELECT task_id FROM file WHERE id=?)",
                (now, file_id),
            )

    def mark_chunk_failed(self, file_id: int, chunk_index: int, *, source_id: str | None = None) -> None:
        now = iso_utc(utc_now())
        with self.transaction() as connection:
            connection.execute(
                "UPDATE chunk SET status='failed', last_source_id=COALESCE(?, last_source_id), updated_at=? WHERE file_id=? AND chunk_index=?",
                (source_id, now, file_id, chunk_index),
            )

    def mark_sequential_downloading(self, file_id: int, *, source_id: str) -> None:
        now = iso_utc(utc_now())
        with self.transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE file SET status='downloading', attempts=attempts+1, last_source_id=?
                WHERE id=? AND expected_size IS NULL AND status != 'completed'
                """,
                (source_id, file_id),
            )
            if cursor.rowcount != 1:
                raise _state_error("FILE_NOT_FOUND", "unknown-size file not found", exit_code=1, category=ErrorCategory.INTERNAL)
            connection.execute(
                "UPDATE task SET status='downloading', updated_at=? WHERE id=(SELECT task_id FROM file WHERE id=?)",
                (now, file_id),
            )

    def mark_sequential_failed(self, file_id: int, *, source_id: str | None = None, error_code: str | None = None) -> None:
        with self.transaction() as connection:
            connection.execute(
                """
                UPDATE file SET status='pending', last_source_id=COALESCE(?, last_source_id),
                    last_error_code=COALESCE(?, last_error_code)
                WHERE id=? AND expected_size IS NULL AND status != 'completed'
                """,
                (source_id, error_code, file_id),
            )

    def mark_full_response_seen(self, file_id: int, *, source_id: str) -> None:
        with self.transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE file SET last_error_code='RANGE_UNSUPPORTED', last_source_id=?
                WHERE id=?
                """,
                (source_id, file_id),
            )
            if cursor.rowcount != 1:
                raise _state_error("FILE_NOT_FOUND", "file not found", exit_code=1, category=ErrorCategory.INTERNAL)

    def commit_chunk(self, file_id: int, chunk_index: int, length: int, *, source_id: str | None = None) -> bool:
        now = iso_utc(utc_now())
        with self.transaction() as connection:
            chunk = connection.execute(
                "SELECT * FROM chunk WHERE file_id=? AND chunk_index=?", (file_id, chunk_index)
            ).fetchone()
            if chunk is None:
                raise _state_error("CHUNK_NOT_FOUND", "chunk not found", exit_code=1, category=ErrorCategory.INTERNAL)
            if length != chunk["length_bytes"]:
                raise _state_error(
                    "CHUNK_LENGTH_MISMATCH",
                    f"committed length {length} does not match expected {chunk['length_bytes']}",
                    exit_code=ExitCode.CONSISTENCY,
                    category=ErrorCategory.CONSISTENCY,
                )
            if chunk["status"] == "committed":
                return False
            if chunk["status"] not in ("downloading", "pending", "failed"):
                raise _state_error(
                    "CHUNK_STATE_INVALID",
                    f"chunk cannot be committed from status {chunk['status']}",
                    exit_code=ExitCode.CONSISTENCY,
                    category=ErrorCategory.CONSISTENCY,
                )
            cursor = connection.execute(
                "UPDATE chunk SET status='committed', last_source_id=COALESCE(?, last_source_id), updated_at=? WHERE id=? AND status != 'committed'",
                (source_id, now, chunk["id"]),
            )
            if cursor.rowcount != 1:
                return False
            connection.execute(
                """
                UPDATE file SET bytes_committed=bytes_committed+?, last_source_id=COALESCE(?, last_source_id),
                    last_error_code=CASE WHEN last_error_code='RANGE_UNSUPPORTED' THEN NULL ELSE last_error_code END
                WHERE id=?
                """,
                (length, source_id, file_id),
            )
            connection.execute(
                """
                UPDATE task SET bytes_committed=bytes_committed+?, updated_at=?
                WHERE id=(SELECT task_id FROM file WHERE id=?)
                """,
                (length, now, file_id),
            )
            return True

    def commit_all_chunks(self, file_id: int, *, source_id: str | None = None) -> int:
        """Mark every chunk committed after a validated full-file 200 response."""
        now = iso_utc(utc_now())
        with self.transaction() as connection:
            file_row = connection.execute("SELECT task_id FROM file WHERE id=?", (file_id,)).fetchone()
            if file_row is None:
                raise _state_error("FILE_NOT_FOUND", "file not found", exit_code=1, category=ErrorCategory.INTERNAL)
            cursor = connection.execute(
                """
                UPDATE chunk SET status='committed', last_source_id=COALESCE(?, last_source_id), updated_at=?
                WHERE file_id=? AND status != 'committed'
                """,
                (source_id, now, file_id),
            )
            connection.execute(
                """
                UPDATE file SET last_error_code=CASE
                    WHEN last_error_code='RANGE_UNSUPPORTED' THEN NULL ELSE last_error_code END
                WHERE id=?
                """,
                (file_id,),
            )
            self._recompute_task_bytes(connection, file_row["task_id"])
            connection.execute("UPDATE task SET updated_at=? WHERE id=?", (now, file_row["task_id"]))
            return int(cursor.rowcount)

    def all_chunks_committed(self, file_id: int) -> bool:
        with self._lock:
            row = self._connection.execute(
                "SELECT COUNT(*) FROM chunk WHERE file_id=? AND status != 'committed'", (file_id,)
            ).fetchone()
            return row[0] == 0

    def file_source_ids(self, file_id: int) -> set[str]:
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT last_source_id FROM chunk
                WHERE file_id=? AND last_source_id IS NOT NULL
                UNION
                SELECT last_source_id FROM file
                WHERE id=? AND last_source_id IS NOT NULL
                """,
                (file_id, file_id),
            ).fetchall()
        return {str(row[0]) for row in rows}

    def committed_chunk_extent(self, file_id: int) -> int:
        with self._lock:
            row = self._connection.execute(
                """
                SELECT COALESCE(MAX(offset_bytes + length_bytes), 0) AS extent
                FROM chunk WHERE file_id=? AND status='committed'
                """,
                (file_id,),
            ).fetchone()
            return int(row["extent"])

    def set_file_verifying(self, file_id: int) -> None:
        now = iso_utc(utc_now())
        with self.transaction() as connection:
            connection.execute("UPDATE file SET status='verifying' WHERE id=?", (file_id,))
            connection.execute(
                "UPDATE task SET status='verifying', updated_at=? WHERE id=(SELECT task_id FROM file WHERE id=?)",
                (now, file_id),
            )

    def set_file_completed(self, file_id: int, *, actual_size: int, verification_level: str) -> None:
        if actual_size < 0:
            raise ValueError("actual_size must be non-negative")
        now = iso_utc(utc_now())
        with self.transaction() as connection:
            file_row = connection.execute("SELECT * FROM file WHERE id=?", (file_id,)).fetchone()
            if file_row is None:
                raise _state_error("FILE_NOT_FOUND", "file not found", exit_code=1, category=ErrorCategory.INTERNAL)
            expected = file_row["expected_size"]
            if expected is not None and expected != actual_size:
                raise _state_error(
                    "SIZE_MISMATCH",
                    f"actual size {actual_size} does not match expected {expected}",
                    exit_code=ExitCode.CONSISTENCY,
                    category=ErrorCategory.CONSISTENCY,
                )
            counted_size = expected if expected is not None else actual_size
            connection.execute(
                """
                UPDATE file SET status='completed', actual_size=?, bytes_committed=?,
                    verification_level=?, verified_at=?, last_error_code=NULL
                WHERE id=?
                """,
                (actual_size, counted_size, verification_level, now, file_id),
            )
            self._recompute_task_bytes(connection, file_row["task_id"])
            connection.execute("UPDATE task SET updated_at=? WHERE id=?", (now, file_row["task_id"]))

    def adopt_existing_file(self, file_id: int, *, actual_size: int, verification_level: str) -> None:
        self.set_file_completed(file_id, actual_size=actual_size, verification_level=verification_level)

    def mark_file_verifying(self, file_id: int) -> None:
        now = iso_utc(utc_now())
        with self.transaction() as connection:
            connection.execute(
                "UPDATE file SET status='verifying' WHERE id=?",
                (file_id,),
            )
            connection.execute(
                """
                UPDATE task SET status='verifying', updated_at=?
                WHERE id=(SELECT task_id FROM file WHERE id=?)
                """,
                (now, file_id),
            )

    def increment_verification_attempt(self, file_id: int) -> int:
        now = iso_utc(utc_now())
        with self.transaction() as connection:
            connection.execute(
                "UPDATE file SET verification_attempts=verification_attempts+1, status='verifying' WHERE id=?",
                (file_id,),
            )
            row = connection.execute("SELECT verification_attempts FROM file WHERE id=?", (file_id,)).fetchone()
            connection.execute(
                "UPDATE task SET status='verifying', updated_at=? WHERE id=(SELECT task_id FROM file WHERE id=?)",
                (now, file_id),
            )
            return int(row[0])

    def reset_file_for_retry(self, file_id: int, *, error_code: str | None = None) -> None:
        now = iso_utc(utc_now())
        with self.transaction() as connection:
            row = connection.execute("SELECT task_id FROM file WHERE id=?", (file_id,)).fetchone()
            if row is None:
                raise _state_error("FILE_NOT_FOUND", "file not found", exit_code=1, category=ErrorCategory.INTERNAL)
            connection.execute(
                """
                UPDATE chunk SET status='pending', updated_at=? WHERE file_id=?
                """,
                (now, file_id),
            )
            connection.execute(
                """
                UPDATE file SET status='pending', bytes_committed=0, actual_size=NULL,
                    verification_level=NULL, verified_at=NULL, last_error_code=?
                WHERE id=?
                """,
                (error_code, file_id),
            )
            self._recompute_task_bytes(connection, row["task_id"])
            connection.execute("UPDATE task SET updated_at=? WHERE id=?", (now, row["task_id"]))

    def reset_interrupted_work(self, task_id: str) -> None:
        now = iso_utc(utc_now())
        with self.transaction() as connection:
            connection.execute(
                """
                UPDATE chunk SET status='pending', updated_at=?
                WHERE file_id IN (SELECT id FROM file WHERE task_id=?) AND status IN ('downloading', 'failed')
                """,
                (now, task_id),
            )
            connection.execute(
                """
                UPDATE file SET status='pending'
                WHERE task_id=? AND status='downloading'
                """,
                (task_id,),
            )
            connection.execute("UPDATE task SET updated_at=? WHERE id=?", (now, task_id))

    def recompute_task_bytes(self, task_id: str) -> int:
        with self.transaction() as connection:
            return self._recompute_task_bytes(connection, task_id)

    @staticmethod
    def _recompute_task_bytes(connection: sqlite3.Connection, task_id: str) -> int:
        file_rows = connection.execute("SELECT * FROM file WHERE task_id=?", (task_id,)).fetchall()
        total = 0
        for file_row in file_rows:
            if file_row["status"] == "completed":
                expected = file_row["expected_size"]
                actual = file_row["actual_size"]
                committed = expected if expected is not None else (actual or 0)
            else:
                row = connection.execute(
                    "SELECT COALESCE(SUM(length_bytes), 0) AS amount FROM chunk WHERE file_id=? AND status='committed'",
                    (file_row["id"],),
                ).fetchone()
                committed = int(row["amount"])
                if file_row["expected_size"] is not None and committed > file_row["expected_size"]:
                    raise _state_error(
                        "COUNT_INVARIANT_VIOLATION",
                        "committed bytes exceed expected file size",
                        exit_code=ExitCode.CONSISTENCY,
                        category=ErrorCategory.CONSISTENCY,
                    )
            total += committed
            connection.execute("UPDATE file SET bytes_committed=? WHERE id=?", (committed, file_row["id"]))
        connection.execute("UPDATE task SET bytes_committed=? WHERE id=?", (total, task_id))
        return total

    def update_task_status(self, task_id: str, status: str) -> None:
        if status not in TASK_STATUSES:
            raise ValueError(f"invalid task status: {status}")
        now = iso_utc(utc_now())
        with self.transaction() as connection:
            cursor = connection.execute(
                "UPDATE task SET status=?, updated_at=? WHERE id=?", (status, now, task_id)
            )
            if cursor.rowcount != 1:
                raise _state_error("TASK_NOT_FOUND", "task not found", exit_code=2, category=ErrorCategory.USAGE)

    def record_task_error(
        self,
        task_id: str,
        code: str,
        message: str,
        *,
        exit_code: int | ExitCode | None = None,
        source_id: str | None = None,
        level: str = "error",
    ) -> None:
        now = iso_utc(utc_now())
        numeric_exit = int(exit_code) if exit_code is not None else None
        with self.transaction() as connection:
            connection.execute(
                """
                UPDATE task SET last_error_code=?, last_error_message=?, last_exit_code=?, updated_at=?
                WHERE id=?
                """,
                (code, message, numeric_exit, now, task_id),
            )
            self._insert_event(connection, task_id, now, level, code, source_id, message)

    def clear_task_error(self, task_id: str) -> None:
        with self.transaction() as connection:
            connection.execute(
                "UPDATE task SET last_error_code=NULL, last_error_message=NULL, last_exit_code=NULL WHERE id=?",
                (task_id,),
            )

    def add_event(
        self,
        task_id: str,
        level: str,
        code: str,
        source_id: str | None = None,
        message: str | None = None,
    ) -> None:
        now = iso_utc(utc_now())
        with self.transaction() as connection:
            self._insert_event(connection, task_id, now, level, code, source_id, message)

    @staticmethod
    def _insert_event(
        connection: sqlite3.Connection,
        task_id: str,
        now: str,
        level: str,
        code: str,
        source_id: str | None,
        message: str | None,
    ) -> None:
        connection.execute(
            "INSERT INTO task_event (task_id, created_at, level, code, source_id, message) VALUES (?, ?, ?, ?, ?, ?)",
            (task_id, now, level, code, source_id, message),
        )
        connection.execute(
            """
            DELETE FROM task_event WHERE task_id=? AND id NOT IN (
                SELECT id FROM task_event WHERE task_id=? ORDER BY id DESC LIMIT ?
            )
            """,
            (task_id, task_id, MAX_TASK_EVENTS),
        )


class TaskLock:
    def __init__(self, locks_dir: Path | str, task_id: str) -> None:
        self.path = Path(locks_dir) / f"{task_id}.lock"
        self.task_id = task_id
        self._file: Any = None
        self.holder: dict[str, Any] = {}

    def acquire(self) -> dict[str, Any]:
        if self._file is not None:
            return self.holder
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+b")
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0, os.SEEK_END)
                if handle.tell() == 0:
                    handle.write(b"\0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._file = handle
            self.holder = {
                "pid": os.getpid(),
                "hostname": socket.gethostname(),
                "started_at": iso_utc(utc_now()),
            }
            self._write_holder(self.holder)
            return self.holder
        except (BlockingIOError, OSError) as exc:
            handle.close()
            holder = self.read_holder()
            details = ""
            if holder:
                details = f" held by pid={holder.get('pid')} host={holder.get('hostname')}"
            raise DownloaderError(
                "TASK_LOCKED",
                f"task {self.task_id} is already running{details}",
                category=ErrorCategory.USAGE,
                exit_code=ExitCode.USAGE,
                hint="Wait for the other process or resume a different task.",
                retryable=False,
            ) from exc

    def _write_holder(self, holder: dict[str, Any]) -> None:
        if self._file is None:
            return
        payload = json.dumps(holder, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._file.seek(0)
        self._file.truncate()
        self._file.write(payload)
        self._file.flush()
        os.fsync(self._file.fileno())

    def read_holder(self) -> dict[str, Any]:
        try:
            raw = self.path.read_bytes()
            if not raw:
                return {}
            value = json.loads(raw.decode("utf-8", errors="replace"))
            return value if isinstance(value, dict) else {}
        except (OSError, ValueError):
            return {}

    def release(self) -> None:
        if self._file is None:
            return
        handle = self._file
        try:
            self._write_holder({})
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            self._file = None
            handle.close()
            self.holder = {}

    def __enter__(self) -> TaskLock:
        self.acquire()
        return self

    def __exit__(self, *_: object) -> None:
        self.release()
