from __future__ import annotations

import errno
import hashlib
import os
import stat
from pathlib import Path

import pytest

import hf_downloader.files as files_module
from hf_downloader.errors import DownloaderError
from hf_downloader.files import FileStore, rename_no_replace
from hf_downloader.models import ManifestFile


def test_part_and_final_paths_are_fixed_below_destination(tmp_path: Path) -> None:
    dest = tmp_path / "dest"
    store = FileStore(dest, "task-1")

    assert store.dest_root == dest.resolve()
    assert store.part_path(42) == dest / ".hf-downloader" / "parts" / "task-1" / "42.part"
    assert store.final_path("models/a.bin") == dest / "models" / "a.bin"
    assert store.chunk_size == 16 * 1024 * 1024

    with pytest.raises(DownloaderError) as exc:
        store.part_path("../../escape")  # type: ignore[arg-type]
    assert exc.value.code == "PATH_ESCAPE"

    with pytest.raises(DownloaderError) as exc:
        store.final_path("../escape.bin")
    assert exc.value.code == "PATH_ESCAPE"


def test_create_part_preserves_and_truncate_clears_only_the_part(tmp_path: Path) -> None:
    store = FileStore(tmp_path / "dest", "task")
    part = store.create_part(7)
    assert part == store.part_path(7)
    assert part.exists()

    store.write_chunk(7, 0, b"abc")
    assert store.create_part(7) == part
    assert part.read_bytes() == b"abc"

    store.create_part(7, truncate=True)
    assert part.stat().st_size == 0


def test_write_chunk_supports_random_offsets_and_fsyncs_file_and_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileStore(tmp_path / "dest", "task")
    real_fsync = os.fsync
    fsync_kinds: list[str] = []

    def recording_fsync(fd: int) -> None:
        kind = "directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file"
        fsync_kinds.append(kind)
        real_fsync(fd)

    monkeypatch.setattr(files_module.os, "fsync", recording_fsync)
    store.write_chunk(1, 5, b"world")
    store.write_chunk(1, 0, b"hello")

    assert store.part_path(1).read_bytes() == b"helloworld"
    assert fsync_kinds[:4] == ["file", "directory", "file", "directory"]


def test_pwrite_short_writes_are_fully_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = FileStore(tmp_path / "dest", "task")
    real_pwrite = os.pwrite

    def one_byte_pwrite(fd: int, data: bytes, offset: int) -> int:
        return real_pwrite(fd, memoryview(data)[:1], offset)

    monkeypatch.setattr(files_module.os, "pwrite", one_byte_pwrite)
    store.write_chunk(1, 0, b"hello")

    assert store.part_path(1).read_bytes() == b"hello"


def test_zero_pwrite_is_an_io_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = FileStore(tmp_path / "dest", "task")
    monkeypatch.setattr(files_module.os, "pwrite", lambda fd, data, offset: 0)

    with pytest.raises(DownloaderError) as exc:
        store.write_chunk(1, 0, b"abc")
    assert exc.value.code == "IO_ERROR"


def test_disk_full_and_read_only_errors_are_mapped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = FileStore(tmp_path / "dest", "task")

    def no_space(fd: int, data: bytes, offset: int) -> int:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(files_module.os, "pwrite", no_space)
    with pytest.raises(DownloaderError) as exc:
        store.write_chunk(1, 0, b"abc")
    assert exc.value.code == "DISK_FULL"
    assert exc.value.retryable is True

    def read_only(fd: int, data: bytes, offset: int) -> int:
        raise OSError(errno.EROFS, "Read-only file system")

    monkeypatch.setattr(files_module.os, "pwrite", read_only)
    with pytest.raises(DownloaderError) as exc:
        store.write_chunk(1, 0, b"abc")
    assert exc.value.code == "READ_ONLY_FS"


@pytest.mark.parametrize("error_number", [errno.EIO, errno.ENODEV, errno.ENXIO])
@pytest.mark.parametrize("operation", ["pwrite", "fsync"])
def test_device_io_errors_map_to_non_retryable_io_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error_number: int, operation: str
) -> None:
    store = FileStore(tmp_path / "dest", "task")

    def fail(*args):
        raise OSError(error_number, "device I/O failure")

    monkeypatch.setattr(files_module.os, operation, fail)
    with pytest.raises(DownloaderError) as exc:
        store.write_chunk(1, 0, b"abc")

    assert exc.value.code == "IO_ERROR"
    assert exc.value.category == "filesystem"
    assert exc.value.exit_code == 4
    assert exc.value.retryable is False


def test_enospc_after_partial_pwrite_leaves_only_recoverable_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileStore(tmp_path / "dest", "task")
    real_pwrite = os.pwrite
    calls = 0

    def fail_second_write(fd: int, data: bytes, offset: int) -> int:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_pwrite(fd, data[:2], offset)

    monkeypatch.setattr(files_module.os, "pwrite", fail_second_write)
    with pytest.raises(DownloaderError) as exc:
        store.write_chunk(1, 0, b"abcdef")

    assert exc.value.code == "DISK_FULL"
    assert store.part_path(1).read_bytes() == b"ab"

    monkeypatch.setattr(files_module.os, "pwrite", real_pwrite)
    store.write_chunk(1, 0, b"abcdef")
    assert store.part_path(1).read_bytes() == b"abcdef"


def test_part_parent_symlink_is_rejected(tmp_path: Path) -> None:
    dest = tmp_path / "dest"
    outside = tmp_path / "outside"
    dest.mkdir()
    outside.mkdir()
    (dest / ".hf-downloader").symlink_to(outside, target_is_directory=True)
    store = FileStore(dest, "task")

    with pytest.raises(DownloaderError) as exc:
        store.write_chunk(1, 0, b"abc")

    assert exc.value.code == "PATH_ESCAPE"
    assert not (outside / "parts").exists()


def test_part_size_and_recovery_check(tmp_path: Path) -> None:
    store = FileStore(tmp_path / "dest", "task")

    assert store.part_size(9) is None
    with pytest.raises(DownloaderError) as exc:
        store.check_part(9, expected_size=3)
    assert exc.value.code == "PART_MISSING"

    store.write_chunk(9, 0, b"abcdef")
    assert store.part_size(9) == 6
    assert store.check_part(9, expected_size=6) == 6

    with pytest.raises(DownloaderError) as exc:
        store.check_part(9, expected_size=5)
    assert exc.value.code == "PART_SIZE_MISMATCH"


def test_finalize_success_verifies_and_renames_part(tmp_path: Path) -> None:
    store = FileStore(tmp_path / "dest", "task")
    data = b"verified content"
    digest = hashlib.sha256(data).hexdigest()
    manifest = ManifestFile("models/a.bin", size=len(data), sha256=digest)
    store.write_chunk(3, 0, data)

    result = store.finalize(3, manifest)

    assert result.final_path == store.final_path(manifest.path)
    assert result.verification.ok is True
    assert result.verification.level == "sha256"
    assert result.final_path.read_bytes() == data
    assert not store.part_path(3).exists()


def test_finalize_size_mismatch_keeps_part_and_does_not_create_final(tmp_path: Path) -> None:
    store = FileStore(tmp_path / "dest", "task")
    manifest = ManifestFile("a.bin", size=99, sha256="0" * 64)
    store.write_chunk(3, 0, b"abc")

    with pytest.raises(DownloaderError) as exc:
        store.finalize(3, manifest)

    assert exc.value.code == "SIZE_MISMATCH"
    assert store.part_path(3).read_bytes() == b"abc"
    assert not store.final_path("a.bin").exists()


def test_finalize_checksum_mismatch_keeps_part(tmp_path: Path) -> None:
    store = FileStore(tmp_path / "dest", "task")
    manifest = ManifestFile("a.bin", size=3, sha256="0" * 64)
    store.write_chunk(3, 0, b"abc")

    with pytest.raises(DownloaderError) as exc:
        store.finalize(3, manifest)

    assert exc.value.code == "CHECKSUM_MISMATCH"
    assert exc.value.category == "consistency"
    assert exc.value.exit_code == 6
    assert store.part_path(3).exists()
    assert not store.final_path("a.bin").exists()


def test_final_parent_symlink_is_rejected_without_writing_target(tmp_path: Path) -> None:
    dest = tmp_path / "dest"
    outside = tmp_path / "outside"
    dest.mkdir()
    outside.mkdir()
    (dest / "repo").symlink_to(outside, target_is_directory=True)
    store = FileStore(dest, "task")
    data = b"abc"
    manifest = ManifestFile("repo/a.bin", size=3, sha256=hashlib.sha256(data).hexdigest())
    store.write_chunk(3, 0, data)

    with pytest.raises(DownloaderError) as exc:
        store.finalize(3, manifest)

    assert exc.value.code == "PATH_ESCAPE"
    assert not (outside / "a.bin").exists()
    assert store.part_path(3).exists()


def test_sudden_final_file_conflict_never_replaces_existing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileStore(tmp_path / "dest", "task")
    data = b"new download"
    manifest = ManifestFile("a.bin", size=len(data), sha256=hashlib.sha256(data).hexdigest())
    store.write_chunk(3, 0, data)
    final = store.final_path("a.bin")
    real_verify = files_module.verify_file

    def verify_then_race(path: Path, item: ManifestFile, mode: str = "auto", **kwargs):
        result = real_verify(path, item, mode, **kwargs)
        final.write_bytes(b"user existing")
        return result

    monkeypatch.setattr(files_module, "verify_file", verify_then_race)
    with pytest.raises(DownloaderError) as exc:
        store.finalize(3, manifest)

    assert exc.value.code == "FINAL_FILE_CONFLICT"
    assert final.read_bytes() == b"user existing"
    assert store.part_path(3).read_bytes() == data


def test_rename_no_replace_does_not_overwrite_destination(tmp_path: Path) -> None:
    source = tmp_path / "source.part"
    destination = tmp_path / "final.bin"
    source.write_bytes(b"source")
    destination.write_bytes(b"existing")

    with pytest.raises(DownloaderError) as exc:
        rename_no_replace(source, destination)

    assert exc.value.code == "FINAL_FILE_CONFLICT"
    assert source.read_bytes() == b"source"
    assert destination.read_bytes() == b"existing"


def test_linux_renameat2_eexist_is_conflict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "source.part"
    destination = tmp_path / "final.bin"
    source.write_bytes(b"source")
    destination.write_bytes(b"existing")
    monkeypatch.setattr(files_module.sys, "platform", "linux")

    def fake_renameat2(src: Path, dst: Path) -> None:
        raise OSError(errno.EEXIST, "File exists")

    monkeypatch.setattr(files_module, "_renameat2", fake_renameat2)
    with pytest.raises(DownloaderError) as exc:
        rename_no_replace(source, destination)
    assert exc.value.code == "FINAL_FILE_CONFLICT"
    assert destination.read_bytes() == b"existing"


def test_discard_part_cannot_touch_final_file(tmp_path: Path) -> None:
    store = FileStore(tmp_path / "dest", "task")
    store.write_chunk(11, 0, b"partial")
    final = store.final_path("keep.bin")
    final.parent.mkdir(parents=True, exist_ok=True)
    final.write_bytes(b"keep")

    store.discard_part(11)
    store.discard_part(11)

    assert not store.part_path(11).exists()
    assert final.read_bytes() == b"keep"


def test_write_chunk_falls_back_to_seek_and_write_without_pwrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileStore(tmp_path / "dest", "task")
    monkeypatch.delattr(files_module.os, "pwrite", raising=False)

    store.write_chunk(1, 0, b"abc")
    store.write_chunk(1, 3, b"def")

    assert store.part_path(1).read_bytes() == b"abcdef"


def test_darwin_uses_non_replacing_renamex(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    source = tmp_path / "source.part"
    destination = tmp_path / "final.bin"
    source.write_bytes(b"source")
    monkeypatch.setattr(files_module.sys, "platform", "darwin")
    calls: list[tuple[Path, Path]] = []

    def fake_renamex(src: Path, dst: Path) -> None:
        calls.append((src, dst))
        os.rename(src, dst)

    monkeypatch.setattr(files_module, "_renamex_np", fake_renamex, raising=False)
    rename_no_replace(source, destination)

    assert calls == [(source, destination)]
    assert destination.read_bytes() == b"source"
    assert not source.exists()


def test_darwin_smb_without_exclusive_rename_or_hardlinks_is_explicit_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.part"
    destination = tmp_path / "final.bin"
    source.write_bytes(b"verified part")
    monkeypatch.setattr(files_module.sys, "platform", "darwin")

    def unsupported(*args: object, **kwargs: object) -> None:
        raise OSError(errno.ENOTSUP, "Operation not supported")

    monkeypatch.setattr(files_module, "_renamex_np", unsupported, raising=False)
    monkeypatch.setattr(files_module.os, "link", unsupported)

    with pytest.raises(DownloaderError) as exc:
        rename_no_replace(source, destination)

    assert exc.value.code == "RENAME_UNSUPPORTED"
    assert exc.value.category == "filesystem"
    assert exc.value.exit_code == 4
    assert source.read_bytes() == b"verified part"
    assert not destination.exists()
