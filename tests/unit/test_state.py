from __future__ import annotations

import sqlite3
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest

from hf_downloader.errors import DownloaderError
from hf_downloader.models import Manifest, ManifestFile, RepoRef
from hf_downloader.state import SCHEMA_VERSION, StateStore, make_scope_key


def manifest(*, commit: str = "abc123", files: tuple[ManifestFile, ...] | None = None) -> Manifest:
    if files is None:
        files = (
            ManifestFile("model.bin", size=10, sha256="a" * 64),
            ManifestFile("config.json", size=0, blob_id="b" * 40),
        )
    return Manifest(repo=RepoRef("model", "Org/Model"), commit_sha=commit, files=files)


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "state.sqlite3"


@pytest.fixture
def store(db_path: Path) -> StateStore:
    state = StateStore.open_or_create(db_path)
    yield state
    state.close()


def create_task(state: StateStore, tmp_path: Path, **kwargs):
    options = {
        "manifest": manifest(),
        "dest_root": tmp_path / "target",
        "requested_revision": "main",
        "max_connections": 8,
        "verify_mode": "auto",
        "include_patterns": (),
        "exclude_patterns": (),
    }
    options.update(kwargs)
    if options.get("verify_mode") is None:
        options.pop("verify_mode")
    return state.create_or_reuse_task(**options)


def test_schema_is_created_and_reopened_without_data_loss(store: StateStore, db_path: Path, tmp_path: Path) -> None:
    task = create_task(store, tmp_path)
    assert sqlite3.connect(db_path).execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert len(task.files) == 2
    assert task.files[0].file_id > 0
    assert task.files[1].expected_size == 0
    assert task.files[0].checksum_algorithm == "sha256"
    assert task.files[0].part_path is not None
    assert task.files[0].final_path is not None

    store.close()
    reopened = StateStore.open_or_create(db_path)
    loaded = reopened.get_task(task.id)
    assert loaded is not None
    assert loaded.commit_sha == "abc123"
    assert len(loaded.files) == 2
    reopened.close()


def test_concurrent_first_open_initializes_schema_once(db_path: Path) -> None:
    workers = 8
    barrier = threading.Barrier(workers)

    def open_and_close() -> None:
        barrier.wait(timeout=10)
        state = StateStore.open_or_create(db_path)
        state.close()

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [executor.submit(open_and_close) for _ in range(workers)]
        for future in futures:
            future.result(timeout=20)

    connection = sqlite3.connect(db_path)
    try:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        assert tables == {"task", "file", "chunk", "task_event"}
    finally:
        connection.close()


def test_newer_schema_and_corrupt_database_are_not_overwritten(db_path: Path) -> None:
    connection = sqlite3.connect(db_path)
    connection.execute(f"PRAGMA user_version={SCHEMA_VERSION + 1}")
    connection.close()
    with pytest.raises(DownloaderError) as caught:
        StateStore.open_or_create(db_path)
    assert caught.value.code == "SCHEMA_NEWER"
    assert caught.value.exit_code == 6
    assert caught.value.hint is not None
    assert "upgrade" in caught.value.hint.lower()

    corrupt = db_path.with_name("corrupt.sqlite3")
    connection = sqlite3.connect(corrupt)
    connection.execute("CREATE TABLE unexpected (id INTEGER)")
    connection.close()
    with pytest.raises(DownloaderError) as caught:
        StateStore.open_or_create(corrupt)
    assert caught.value.code == "STATE_SCHEMA_INVALID"
    assert sqlite3.connect(corrupt).execute("SELECT count(*) FROM unexpected").fetchone()[0] == 0


def test_database_busy_has_stable_usage_error_and_hint(
    db_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def raise_busy(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr("hf_downloader.state.sqlite3.connect", raise_busy)
    with pytest.raises(DownloaderError) as caught:
        StateStore.open_or_create(db_path)

    assert caught.value.code == "DB_LOCKED"
    assert caught.value.exit_code == 2
    assert caught.value.hint is not None
    assert "other hf-downloader" in caught.value.hint.lower()


def test_scope_key_is_order_and_repo_case_independent(tmp_path: Path) -> None:
    first = make_scope_key(RepoRef("model", "Org/Model"), tmp_path, ("b", "a"), ("x",))
    second = make_scope_key(RepoRef("model", "org/model"), tmp_path, (" a", "b"), ("x",))
    assert first == second
    assert first != make_scope_key(RepoRef("dataset", "Org/Model"), tmp_path, ("a", "b"), ("x",))


def test_task_reuse_same_commit_and_revision_change_conflict(store: StateStore, tmp_path: Path) -> None:
    first = create_task(store, tmp_path)
    second = create_task(store, tmp_path, requested_revision="another-ref")
    assert second.id == first.id

    with pytest.raises(DownloaderError) as caught:
        create_task(store, tmp_path, manifest=manifest(commit="def456"))
    assert caught.value.code == "REVISION_CHANGED"
    assert caught.value.exit_code == 2
    assert caught.value.hint is not None
    assert "resume" in caught.value.hint.lower()
    assert "new destination" in caught.value.hint.lower()


def test_explicit_verify_change_updates_only_verification_mode(store: StateStore, tmp_path: Path) -> None:
    first = create_task(store, tmp_path)
    with pytest.raises(DownloaderError) as caught:
        create_task(store, tmp_path, verify_mode="full")
    assert caught.value.code == "TASK_CONFIG_MISMATCH"

    changed = create_task(store, tmp_path, verify_mode="full", allow_verify_change=True)
    assert changed.id == first.id
    assert changed.verify_mode == "full"
    assert changed.commit_sha == first.commit_sha
    assert changed.max_connections == first.max_connections


@pytest.mark.parametrize("allow_verify_change", [False, True])
def test_omitted_verify_mode_uses_stored_value(
    store: StateStore, tmp_path: Path, allow_verify_change: bool
) -> None:
    first = create_task(store, tmp_path, verify_mode="size")

    reused = create_task(
        store,
        tmp_path,
        verify_mode=None,
        allow_verify_change=allow_verify_change,
    )

    assert reused.id == first.id
    assert reused.verify_mode == "size"


def test_omitted_verify_mode_defaults_to_auto_for_new_task(store: StateStore, tmp_path: Path) -> None:
    task = create_task(store, tmp_path, verify_mode=None)

    assert task.verify_mode == "auto"


def test_same_commit_changed_manifest_is_a_conflict(store: StateStore, tmp_path: Path) -> None:
    first = create_task(store, tmp_path)
    changed = manifest(files=(ManifestFile("model.bin", size=11, sha256="a" * 64),))
    with pytest.raises(DownloaderError) as caught:
        create_task(store, tmp_path, manifest=changed)
    assert caught.value.code == "MANIFEST_CHANGED"
    assert first.id


@pytest.mark.parametrize(
    ("path", "digest_field", "digest"),
    [
        ("model.bin", "sha256", "c" * 64),
        ("config.json", "blob_id", "c" * 40),
    ],
)
def test_same_commit_digest_only_manifest_change_is_a_conflict(
    store: StateStore,
    tmp_path: Path,
    path: str,
    digest_field: str,
    digest: str,
) -> None:
    first = create_task(store, tmp_path)
    original = manifest()
    changed_files = tuple(
        replace(item, **{digest_field: digest}) if item.path == path else item for item in original.files
    )

    with pytest.raises(DownloaderError) as caught:
        create_task(store, tmp_path, manifest=manifest(files=changed_files))

    assert caught.value.code == "MANIFEST_CHANGED"
    assert first.id


def test_chunk_commit_is_atomic_and_idempotent(store: StateStore, tmp_path: Path) -> None:
    task = create_task(
        store,
        tmp_path,
        manifest=manifest(files=(ManifestFile("blob.bin", size=5),)),
    )
    file_id = task.files[0].file_id
    records = store.pending_chunks(task.id)
    assert len(records) == 1
    assert records[0].length_bytes == 5

    assert store.commit_chunk(file_id, 0, 5, source_id="official") is True
    after = store.get_task(task.id)
    assert after is not None
    assert after.bytes_committed == 5
    assert after.files[0].bytes_committed == 5
    assert store.commit_chunk(file_id, 0, 5, source_id="official") is False
    assert store.get_task(task.id).bytes_committed == 5

    with pytest.raises(DownloaderError) as caught:
        store.commit_chunk(file_id, 0, 4)
    assert caught.value.code == "CHUNK_LENGTH_MISMATCH"


def test_unknown_size_has_no_chunks_and_completion_updates_actual_bytes(store: StateStore, tmp_path: Path) -> None:
    task = create_task(
        store,
        tmp_path,
        manifest=manifest(files=(ManifestFile("unknown.bin", size=None),)),
    )
    file_id = task.files[0].file_id
    assert store.pending_chunks(task.id) == []
    store.set_file_completed(file_id, actual_size=123, verification_level="none")
    loaded = store.get_task(task.id)
    assert loaded.bytes_total is None
    assert loaded.bytes_committed == 123
    assert loaded.files[0].actual_size == 123
    assert loaded.files[0].verification_level == "none"


def test_completed_known_file_and_external_adoption_count_expected_size(store: StateStore, tmp_path: Path) -> None:
    task = create_task(store, tmp_path, manifest=manifest(files=(ManifestFile("zero", size=0),)))
    file_id = task.files[0].file_id
    store.set_file_completed(file_id, actual_size=0, verification_level="size")
    loaded = store.get_task(task.id)
    assert loaded.bytes_committed == 0
    assert loaded.status != "completed"

    task2 = create_task(
        store,
        tmp_path / "other",
        manifest=manifest(files=(ManifestFile("known", size=42),)),
    )
    store.adopt_existing_file(task2.files[0].file_id, actual_size=42, verification_level="size")
    assert store.get_task(task2.id).bytes_committed == 42


def test_recompute_repairs_drift_and_retry_resets_chunks(store: StateStore, db_path: Path, tmp_path: Path) -> None:
    task = create_task(
        store,
        tmp_path,
        manifest=manifest(files=(ManifestFile("blob.bin", size=8),)),
    )
    file_id = task.files[0].file_id
    store.commit_chunk(file_id, 0, 8)
    connection = sqlite3.connect(db_path)
    connection.execute("UPDATE task SET bytes_committed=999 WHERE id=?", (task.id,))
    connection.execute("UPDATE file SET bytes_committed=999 WHERE id=?", (file_id,))
    connection.commit()
    connection.close()

    totals = store.recompute_task_bytes(task.id)
    assert totals == 8
    loaded = store.get_task(task.id)
    assert loaded.bytes_committed == 8
    assert loaded.files[0].bytes_committed == 8

    store.reset_file_for_retry(file_id, error_code="CHECKSUM_MISMATCH")
    loaded = store.get_task(task.id)
    assert loaded.bytes_committed == 0
    assert loaded.files[0].bytes_committed == 0
    assert loaded.files[0].last_error_code == "CHECKSUM_MISMATCH"
    assert store.pending_chunks(task.id)[0].status == "pending"


def test_interrupted_chunks_are_reset_on_resume(store: StateStore, tmp_path: Path) -> None:
    task = create_task(store, tmp_path, manifest=manifest(files=(ManifestFile("blob.bin", size=8),)))
    chunk = store.pending_chunks(task.id)[0]
    store.mark_chunk_downloading(chunk.file_id, chunk.chunk_index, source_id="official")
    assert store.pending_chunks(task.id) == []
    store.reset_interrupted_work(task.id)
    pending = store.pending_chunks(task.id)
    assert len(pending) == 1
    assert pending[0].status == "pending"


def test_list_filters_and_public_error_fields(store: StateStore, tmp_path: Path) -> None:
    active = create_task(store, tmp_path)
    done = create_task(store, tmp_path / "done")
    failed = create_task(store, tmp_path / "failed")
    store.update_task_status(active.id, "downloading")
    store.set_file_completed(done.files[0].file_id, actual_size=10, verification_level="size")
    for file_item in done.files[1:]:
        store.set_file_completed(file_item.file_id, actual_size=0, verification_level="size")
    store.update_task_status(done.id, "completed")
    store.record_task_error(failed.id, "AUTH_REQUIRED", "authentication required", exit_code=3)
    store.update_task_status(failed.id, "failed_terminal")

    assert {item.id for item in store.list_tasks("active")} == {active.id}
    assert {item.id for item in store.list_tasks("completed")} == {done.id}
    assert {item.id for item in store.list_tasks("all")} == {active.id, done.id, failed.id}
    rows = {task.id: task.list_dict() for task in store.list_tasks("all")}
    assert "last_error_code" in rows[failed.id]
    assert rows[failed.id]["last_error_code"] == "AUTH_REQUIRED"
    assert rows[done.id]["progress_percent"] == 100.0


def test_unknown_task_returns_none_and_uuid_ids_are_unique(store: StateStore, tmp_path: Path) -> None:
    assert store.get_task(str(uuid.uuid4())) is None
    first = create_task(store, tmp_path)
    second = create_task(store, tmp_path / "other")
    uuid.UUID(first.id)
    assert first.id != second.id


def test_twenty_concurrent_commits_do_not_drift(db_path: Path, tmp_path: Path) -> None:
    initial = StateStore.open_or_create(db_path)
    task = create_task(
        initial,
        tmp_path,
        manifest=manifest(files=tuple(ManifestFile(f"file-{i}", size=4) for i in range(20))),
    )
    initial.close()

    def commit(index: int) -> bool:
        state = StateStore.open_or_create(db_path)
        try:
            current = state.get_task(task.id)
            file_id = current.files[index].file_id
            return state.commit_chunk(file_id, 0, 4)
        finally:
            state.close()

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(commit, range(20)))
    assert all(results)
    checker = StateStore.open_or_create(db_path)
    assert checker.recompute_task_bytes(task.id) == 80
    loaded = checker.get_task(task.id)
    assert loaded.bytes_committed == 80
    assert sum(file.bytes_committed for file in loaded.files) == 80
    checker.close()
