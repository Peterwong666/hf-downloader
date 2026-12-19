from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from hf_downloader.coordinator import DownloadCoordinator
from hf_downloader.errors import DownloaderError
from hf_downloader.files import FileStore
from hf_downloader.http_download import HttpFetcher
from hf_downloader.models import Manifest, ManifestFile, RepoRef
from hf_downloader.proxy import ProxyResolver
from hf_downloader.sources import SourceManager
from hf_downloader.state import StateStore
from hf_downloader.verification import verify_existing_file, verify_recovered_file


def _task(tmp_path: Path, manifest_file: ManifestFile, verify_mode: str = "auto"):
    state = StateStore.open_or_create(tmp_path / "state.sqlite3", chunk_size=8)
    manifest = Manifest(repo=RepoRef("model", "Org/Recovery"), commit_sha="abc123", files=(manifest_file,))
    task = state.create_or_reuse_task(
        manifest=manifest,
        dest_root=tmp_path / "dest",
        requested_revision="main",
        max_connections=2,
        verify_mode=verify_mode,
        include_patterns=(),
        exclude_patterns=(),
    )
    files = FileStore(task.dest_root, task.id, chunk_size=8)
    coordinator = DownloadCoordinator(
        state,
        SourceManager([]),
        HttpFetcher(),
        proxy=ProxyResolver(explicit="none", environ={}),
        chunk_size=8,
    )
    return state, task, files, coordinator


def test_existing_file_with_matching_digest_is_reused_without_modification(tmp_path: Path) -> None:
    dest = tmp_path / "dest"
    dest.mkdir()
    data = b"existing user file with trustworthy content"
    final = dest / "model.bin"
    final.write_bytes(data)
    manifest = ManifestFile(
        "model.bin",
        size=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
    )

    result = verify_existing_file(final, manifest, mode="auto")

    assert result.ok is True
    assert result.level == "sha256"
    assert final.read_bytes() == data


def test_existing_same_size_file_requires_explicit_size_mode(tmp_path: Path) -> None:
    dest = tmp_path / "dest"
    dest.mkdir()
    data = b"same length but unknown content"
    final = dest / "model.bin"
    final.write_bytes(data)
    manifest = ManifestFile("model.bin", size=len(data))

    automatic = verify_existing_file(final, manifest, mode="auto")
    assert automatic.ok is False
    assert automatic.error_code == "FINAL_FILE_CONFLICT"
    assert final.read_bytes() == data

    explicit = verify_existing_file(final, manifest, mode="size")
    assert explicit.ok is True
    assert explicit.level == "size"
    assert explicit.content_verified is False
    assert final.read_bytes() == data


def test_crash_after_rename_can_use_committed_chunks_for_size_only_recovery(tmp_path: Path) -> None:
    dest = tmp_path / "dest"
    store = FileStore(dest, "task-recovery")
    data = b"downloaded before crash"
    manifest = ManifestFile("model.bin", size=len(data))
    store.write_chunk(1, 0, data)
    finalized = store.finalize(1, manifest)
    assert finalized.verification.level == "size"

    recovered = verify_recovered_file(
        finalized.final_path,
        manifest,
        mode="auto",
        all_chunks_committed=True,
    )

    assert recovered.ok is True
    assert recovered.level == "size"
    assert recovered.content_verified is False
    assert "仅大小" in (recovered.warning or "")


def test_uncommitted_chunks_do_not_make_a_final_file_trusted(tmp_path: Path) -> None:
    dest = tmp_path / "dest"
    dest.mkdir()
    final = dest / "model.bin"
    final.write_bytes(b"external or incomplete")
    manifest = ManifestFile("model.bin", size=len(b"external or incomplete"))

    result = verify_recovered_file(
        final,
        manifest,
        mode="auto",
        all_chunks_committed=False,
    )

    assert result.ok is False
    assert result.error_code == "FINAL_FILE_CONFLICT"
    assert final.exists()


def test_full_verify_reuses_own_completed_file_with_unknown_size(tmp_path: Path) -> None:
    manifest_file = ManifestFile("unknown.bin", size=None)
    state, task, files, coordinator = _task(tmp_path, manifest_file, verify_mode="full")
    data = b"streamed without a known content length"
    final = files.final_path(manifest_file.path)
    final.parent.mkdir(parents=True)
    final.write_bytes(data)
    file_id = task.files[0].file_id
    state.set_file_completed(file_id, actual_size=len(data), verification_level="none")
    state.update_task_status(task.id, "completed")

    result = coordinator.run(state.get_task(task.id), files=files)

    assert result.status == "completed"
    assert result.files[0].status == "completed"
    assert result.files[0].verification_level == "none"
    assert final.read_bytes() == data
    event = state._connection.execute(
        "SELECT level, code, message FROM task_event WHERE task_id=? AND code='VERIFICATION_LIMITED'",
        (task.id,),
    ).fetchone()
    assert event is not None
    assert event["level"] == "warning"
    assert "未完成内容比对" in event["message"]


def test_finalize_honors_explicit_size_mode_even_when_digest_exists(tmp_path: Path) -> None:
    store = FileStore(tmp_path / "dest", "task-size-mode")
    data = b"abc"
    manifest = ManifestFile("a.bin", size=3, sha256="0" * 64)
    store.write_chunk(1, 0, data)

    result = store.finalize(1, manifest, verify_mode="size")

    assert result.verification.ok is True
    assert result.verification.level == "size"
    assert result.verification.digest_matches is None
    assert result.final_path.read_bytes() == data


@pytest.mark.parametrize("mode", ["auto", "full", "size"])
@pytest.mark.parametrize("kind", ["size_diff", "same_size_bad_digest", "good_digest", "no_digest"])
def test_existing_final_matrix_never_silently_replaces_user_bytes(
    tmp_path: Path, mode: str, kind: str
) -> None:
    expected = b"0123456789abcdef"
    actual = {
        "size_diff": b"short",
        "same_size_bad_digest": b"X" * len(expected),
        "good_digest": expected,
        "no_digest": expected,
    }[kind]
    manifest_file = ManifestFile(
        "model.bin",
        size=len(expected),
        sha256=None if kind == "no_digest" else hashlib.sha256(expected).hexdigest(),
    )
    state, task, files, coordinator = _task(tmp_path, manifest_file, verify_mode=mode)
    final = files.final_path("model.bin")
    final.parent.mkdir(parents=True, exist_ok=True)
    final.write_bytes(actual)
    should_accept = mode == "size" and kind != "size_diff" or kind == "good_digest" and mode != "size"
    try:
        if should_accept:
            finished = coordinator.run(task, files=files)
            assert finished.status == "completed"
            expected_level = "size" if mode == "size" else "sha256"
            assert finished.files[0].verification_level == expected_level
        else:
            with pytest.raises(DownloaderError) as caught:
                coordinator.run(task, files=files)
            assert caught.value.code == "FINAL_FILE_CONFLICT"
            assert caught.value.exit_code == 6
            assert state.get_task(task.id).status == "failed_terminal"

        assert final.read_bytes() == actual
    finally:
        coordinator.fetcher.close()
        state.close()


def test_coordinator_rejects_existing_untrusted_final_without_download(tmp_path: Path) -> None:
    data = b"external existing bytes"
    manifest_file = ManifestFile("model.bin", size=len(data))
    state, task, files, coordinator = _task(tmp_path, manifest_file)
    final = files.final_path("model.bin")
    final.parent.mkdir(parents=True, exist_ok=True)
    final.write_bytes(data)
    try:
        with pytest.raises(DownloaderError) as caught:
            coordinator.run(task, files=files)
        assert caught.value.code == "FINAL_FILE_CONFLICT"
        assert caught.value.exit_code == 6
        assert final.read_bytes() == data
        latest = state.get_task(task.id)
        assert latest.status == "failed_terminal"
        assert latest.last_error_code == "FINAL_FILE_CONFLICT"
    finally:
        coordinator.fetcher.close()
        state.close()


def test_coordinator_explicit_size_mode_adopts_external_same_size_file(tmp_path: Path) -> None:
    data = b"external size only bytes"
    manifest_file = ManifestFile("model.bin", size=len(data))
    state, task, files, coordinator = _task(tmp_path, manifest_file, verify_mode="size")
    final = files.final_path("model.bin")
    final.parent.mkdir(parents=True, exist_ok=True)
    final.write_bytes(data)
    try:
        finished = coordinator.run(task, files=files)
        assert finished.status == "completed"
        assert finished.files[0].verification_level == "size"
        assert final.read_bytes() == data
    finally:
        coordinator.fetcher.close()
        state.close()


def test_coordinator_recovers_final_renamed_before_sqlite_completion(tmp_path: Path) -> None:
    data = b"task bytes renamed before the database commit"
    manifest_file = ManifestFile("model.bin", size=len(data))
    state, task, files, coordinator = _task(tmp_path, manifest_file)
    try:
        files.write_chunk(task.files[0].file_id, 0, data)
        state.commit_all_chunks(task.files[0].file_id, source_id="local")
        finalized = files.finalize(task.files[0].file_id, manifest_file)
        assert finalized.final_path.exists()
        assert files.part_size(task.files[0].file_id) is None

        finished = coordinator.run(task, files=files)
        assert finished.status == "completed"
        assert finished.files[0].verification_level == "size"
        assert finalized.final_path.read_bytes() == data
    finally:
        coordinator.fetcher.close()
        state.close()
