from __future__ import annotations

import errno
from pathlib import Path
from types import SimpleNamespace

import pytest

import hf_downloader.preflight as preflight_module
from hf_downloader.errors import DownloaderError
from hf_downloader.models import ManifestFile
from hf_downloader.preflight import (
    Preflight,
    calculate_space_requirement,
    detect_filesystem,
    ensure_file_supported,
    filesystem_capabilities,
    run_preflight,
)

MIB = 1024 * 1024
GIB = 1024 * 1024 * 1024
FAT_MAX = 4 * GIB - 1


@pytest.fixture(autouse=True)
def large_mocked_disk(monkeypatch: pytest.MonkeyPatch) -> None:
    def disk_usage(path: Path) -> SimpleNamespace:
        return SimpleNamespace(total=2 * 1024 * GIB, used=0, free=1024 * GIB)

    monkeypatch.setattr(preflight_module.shutil, "disk_usage", disk_usage)


def test_space_requirement_uses_remaining_bytes_and_64_mib_minimum() -> None:
    requirement = calculate_space_requirement(remaining_bytes=100 * MIB)

    assert requirement.remaining_bytes == 100 * MIB
    assert requirement.safety_margin == 64 * MIB
    assert requirement.required_bytes == 164 * MIB


def test_space_requirement_uses_remaining_one_percent_when_larger() -> None:
    remaining = 10 * GIB
    requirement = calculate_space_requirement(remaining_bytes=remaining)

    assert requirement.safety_margin == (remaining + 99) // 100
    assert requirement.required_bytes == remaining + requirement.safety_margin


def test_selected_total_one_percent_is_conservative_without_counting_completed_bytes() -> None:
    remaining = 10 * GIB
    requirement = calculate_space_requirement(remaining_bytes=remaining, selected_bytes=100 * GIB)

    assert requirement.safety_margin == GIB
    assert requirement.required_bytes == 11 * GIB
    assert requirement.required_bytes < 100 * GIB


def test_unknown_sizes_are_disclosed_and_committed_bytes_are_not_required_twice() -> None:
    files = [
        ManifestFile("known.bin", size=10 * MIB),
        ManifestFile("unknown.bin", size=None),
    ]
    requirement = calculate_space_requirement(
        files=files,
        committed_bytes=4 * MIB,
        selected_bytes=10 * MIB,
    )

    assert requirement.remaining_bytes == 6 * MIB
    assert requirement.unknown_size_files == ("unknown.bin",)
    assert requirement.required_bytes == 6 * MIB + 64 * MIB


def test_preflight_writes_and_fsyncs_hidden_probe_then_cleans_it_up(tmp_path: Path) -> None:
    dest = tmp_path / "dest"
    report = Preflight(dest).run([], remaining_bytes=0)

    assert report.writable is True
    assert report.space.required_bytes == 64 * MIB
    assert report.available_bytes == 1024 * GIB
    assert report.filesystem.fstype
    assert list(dest.iterdir()) == []
    assert not list(dest.glob(".hf-downloader-preflight-*"))


def test_preflight_low_space_raises_disk_full_with_numbers_and_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    available = 100 * MIB

    def low_disk(path: Path) -> SimpleNamespace:
        return SimpleNamespace(total=2 * GIB, used=0, free=available)

    monkeypatch.setattr(preflight_module.shutil, "disk_usage", low_disk)
    with pytest.raises(DownloaderError) as exc:
        run_preflight(tmp_path, remaining_bytes=100 * MIB)

    assert exc.value.code == "DISK_FULL"
    assert exc.value.retryable is True
    assert exc.value.available_bytes == available
    assert exc.value.required_bytes == 164 * MIB
    assert not list(tmp_path.glob(".hf-downloader-preflight-*"))


def test_enospc_during_real_write_probe_is_mapped_and_cleaned(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_write(fd: int, data: bytes) -> int:
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(preflight_module.os, "write", fail_write)
    with pytest.raises(DownloaderError) as exc:
        run_preflight(tmp_path, remaining_bytes=0)

    assert exc.value.code == "DISK_FULL"
    assert not list(tmp_path.glob(".hf-downloader-preflight-*"))


def test_read_only_probe_is_mapped_to_read_only_fs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail_write(fd: int, data: bytes) -> int:
        raise OSError(errno.EROFS, "Read-only file system")

    monkeypatch.setattr(preflight_module.os, "write", fail_write)
    with pytest.raises(DownloaderError) as exc:
        run_preflight(tmp_path, remaining_bytes=0)

    assert exc.value.code == "READ_ONLY_FS"
    assert not list(tmp_path.glob(".hf-downloader-preflight-*"))


def test_preflight_uses_paths_check_destination_tree(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    manifest = ManifestFile("../escape.bin", size=1)

    with pytest.raises(DownloaderError) as exc:
        run_preflight(outside, [manifest], remaining_bytes=1)

    assert exc.value.code == "PATH_ESCAPE"
    assert not (tmp_path / "escape.bin").exists()


def test_fat32_file_size_limit_is_inclusive_and_enforced() -> None:
    filesystem = filesystem_capabilities("FAT32")

    assert filesystem.max_file_size == FAT_MAX
    ensure_file_supported(FAT_MAX, filesystem, file_path="big.bin")
    with pytest.raises(DownloaderError) as exc:
        ensure_file_supported(FAT_MAX + 1, filesystem, file_path="big.bin")
    assert exc.value.code == "FILE_TOO_LARGE_FOR_FS"
    assert exc.value.file_path == "big.bin"


def test_exfat_has_no_hardcoded_fat32_file_size_limit() -> None:
    filesystem = filesystem_capabilities("exFAT")

    assert filesystem.known is True
    assert filesystem.max_file_size is None
    ensure_file_supported(20 * GIB, filesystem, file_path="big.bin")


def test_preflight_rejects_oversize_selected_file_before_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        preflight_module,
        "detect_filesystem",
        lambda path, system=None: filesystem_capabilities("FAT32"),
    )
    manifest = ManifestFile("big.bin", size=FAT_MAX + 1)

    with pytest.raises(DownloaderError) as exc:
        run_preflight(tmp_path, [manifest], remaining_bytes=FAT_MAX + 1)

    assert exc.value.code == "FILE_TOO_LARGE_FOR_FS"
    assert exc.value.file_path == "big.bin"
    assert not list(tmp_path.glob(".hf-downloader-preflight-*"))


def test_unknown_filesystem_does_not_assume_fat_limit() -> None:
    filesystem = filesystem_capabilities("new-fs-type")

    assert filesystem.known is False
    assert filesystem.max_file_size is None
    assert filesystem.warning
    ensure_file_supported(20 * GIB, filesystem)


def test_linux_mounts_uses_longest_mount_point_and_real_parser(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mounts = tmp_path / "mounts"
    mounts.write_text(
        "/dev/root / ext4 rw 0 0\n/dev/data /mnt/data vfat rw 0 0\n/dev/data/models /mnt/data/models exfat rw 0 0\n"
    )
    monkeypatch.setattr(preflight_module, "PROC_MOUNTS", mounts)
    filesystem = detect_filesystem("/mnt/data/models/model.bin", system="Linux")

    assert filesystem.fstype == "exfat"
    assert filesystem.max_file_size is None


def test_darwin_detection_uses_statfs_typename_seam(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(preflight_module, "_darwin_fstype", lambda path: "msdos")

    filesystem = detect_filesystem(tmp_path, system="Darwin")

    assert filesystem.fstype == "msdos"
    assert filesystem.max_file_size == FAT_MAX


def test_windows_get_volume_information_name_is_used(tmp_path: Path) -> None:
    class FakeKernel32:
        def GetVolumePathNameW(self, path: str, buffer, size: int) -> int:
            buffer.value = "E:\\"
            return 1

        def GetVolumeInformationW(
            self,
            root: str,
            volume_buffer,
            volume_size: int,
            serial,
            maximum_component,
            flags,
            fs_buffer,
            fs_size: int,
        ) -> int:
            assert root == "E:\\"
            fs_buffer.value = "FAT32"
            return 1

    name = preflight_module._windows_fstype(tmp_path, FakeKernel32())

    assert name == "FAT32"
    filesystem = filesystem_capabilities(name)
    assert filesystem.max_file_size == FAT_MAX
