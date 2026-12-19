from __future__ import annotations

import ctypes
import errno
import os
import platform
import re
import shutil
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from .errors import DownloaderError
from .models import ManifestFile
from .paths import check_destination_tree

MIB = 1024 * 1024
GIB = 1024 * 1024 * 1024
MIN_SPACE_MARGIN = 64 * MIB
MAX_SELECTED_SPACE_MARGIN = 1 * GIB
FAT32_MAX_FILE_SIZE = 4 * GIB - 1
PROBE_WRITE_SIZE = 64 * 1024
PROC_MOUNTS = Path("/proc/mounts")

_KNOWN_FILESYSTEMS = {
    "apfs",
    "hfs",
    "hfs+",
    "hpfs",
    "ntfs",
    "refs",
    "ext2",
    "ext3",
    "ext4",
    "xfs",
    "btrfs",
    "zfs",
    "f2fs",
    "overlay",
    "ufs",
    "exfat",
}
_FAT_FILESYSTEMS = {"fat32", "vfat", "msdos"}


@dataclass(frozen=True, slots=True)
class FileSystemInfo:
    fstype: str
    max_file_size: int | None
    known: bool = True
    warning: str | None = None

    @property
    def name(self) -> str:
        return self.fstype


FilesystemInfo = FileSystemInfo


@dataclass(frozen=True, slots=True)
class SpaceRequirement:
    remaining_bytes: int
    selected_bytes: int | None
    safety_margin: int
    required_bytes: int
    unknown_size_files: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PreflightReport:
    dest_root: Path
    filesystem: FileSystemInfo
    space: SpaceRequirement
    available_bytes: int
    writable: bool = True
    warnings: tuple[str, ...] = field(default_factory=tuple)

    @property
    def required_bytes(self) -> int:
        return self.space.required_bytes

    @property
    def fstype(self) -> str:
        return self.filesystem.fstype


def _os_error(exc: OSError) -> DownloaderError:
    winerror = getattr(exc, "winerror", None)
    if exc.errno in {errno.ENOSPC, getattr(errno, "EDQUOT", -1)} or winerror == 112:
        code, retryable = "DISK_FULL", True
    elif exc.errno in {errno.EROFS, errno.EACCES, errno.EPERM} or winerror in {5, 19}:
        code, retryable = "READ_ONLY_FS", False
    else:
        code, retryable = "IO_ERROR", False
    return DownloaderError(code, str(exc), category="filesystem", exit_code=4, retryable=retryable)


def filesystem_capabilities(fstype: str | None) -> FileSystemInfo:
    if not fstype:
        return FileSystemInfo(
            "unknown",
            None,
            known=False,
            warning="无法识别目标文件系统；不假定 FAT 限制或其他容量上限。",
        )
    normalized = fstype.strip().lower()
    if normalized in _FAT_FILESYSTEMS:
        return FileSystemInfo(fstype=fstype, max_file_size=FAT32_MAX_FILE_SIZE)
    if normalized in _KNOWN_FILESYSTEMS:
        return FileSystemInfo(fstype=fstype, max_file_size=None)
    return FileSystemInfo(
        fstype=fstype,
        max_file_size=None,
        known=False,
        warning=f"未核实文件系统 {fstype!r} 的单文件与容量能力；未套用假定上限。",
    )


def ensure_file_supported(
    size: int | None,
    filesystem: FileSystemInfo | str,
    *,
    file_path: str | None = None,
) -> None:
    if size is None:
        return
    if size < 0:
        raise ValueError("file size must not be negative")
    info = filesystem_capabilities(filesystem) if isinstance(filesystem, str) else filesystem
    if info.max_file_size is not None and size > info.max_file_size:
        raise DownloaderError(
            "FILE_TOO_LARGE_FOR_FS",
            f"文件 {file_path or '<unknown>'} 为 {size} 字节，超过 {info.fstype} "
            f"单文件上限 {info.max_file_size} 字节（4 GiB-1）",
            category="filesystem",
            exit_code=4,
            file_path=file_path,
        )


def _ceil_percent(value: int) -> int:
    return (value + 99) // 100


def calculate_space_requirement(
    files: Iterable[ManifestFile] | None = None,
    *,
    remaining_bytes: int | None = None,
    selected_bytes: int | None = None,
    committed_bytes: int = 0,
) -> SpaceRequirement:
    items = tuple(files or ())
    if committed_bytes < 0:
        raise ValueError("committed_bytes must not be negative")

    known_selected = sum(item.size or 0 for item in items if item.size is not None)
    if remaining_bytes is None:
        remaining = max(0, known_selected - committed_bytes)
    else:
        if remaining_bytes < 0:
            raise ValueError("remaining_bytes must not be negative")
        remaining = remaining_bytes

    if selected_bytes is None and items:
        selected_bytes = known_selected
    if selected_bytes is not None and selected_bytes < 0:
        raise ValueError("selected_bytes must not be negative")

    remaining_margin = max(MIN_SPACE_MARGIN, _ceil_percent(remaining))
    if selected_bytes is None:
        selected_margin = 0
    else:
        selected_margin = min(
            MAX_SELECTED_SPACE_MARGIN,
            max(MIN_SPACE_MARGIN, _ceil_percent(selected_bytes)),
        )
    margin = max(remaining_margin, selected_margin)
    unknown = tuple(item.path for item in items if item.size is None)
    return SpaceRequirement(
        remaining_bytes=remaining,
        selected_bytes=selected_bytes,
        safety_margin=margin,
        required_bytes=remaining + margin,
        unknown_size_files=unknown,
    )


def _unescape_mount_path(value: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), value)


def _linux_mount_fstype(mounts_text: str, path: str | Path) -> str | None:
    target = str(Path(path).expanduser().resolve(strict=False))
    best_length = -1
    best_fstype: str | None = None
    for line in mounts_text.splitlines():
        fields = line.split()
        if len(fields) < 3:
            continue
        mountpoint = _unescape_mount_path(fields[1])
        matches = target == mountpoint
        if mountpoint == "/":
            matches = target.startswith("/")
        elif target.startswith(mountpoint.rstrip("/") + "/"):
            matches = True
        if matches and len(mountpoint) > best_length:
            best_length = len(mountpoint)
            best_fstype = fields[2]
    return best_fstype


def _linux_fstype(path: Path) -> str | None:
    try:
        mounts_text = PROC_MOUNTS.read_text(encoding="utf-8")
    except OSError:
        return None
    return _linux_mount_fstype(mounts_text, path)


class _DarwinStatfsPrefix(ctypes.Structure):
    _fields_ = [
        ("f_bsize", ctypes.c_uint32),
        ("f_iosize", ctypes.c_int32),
        ("f_blocks", ctypes.c_uint64),
        ("f_bfree", ctypes.c_uint64),
        ("f_bavail", ctypes.c_uint64),
        ("f_files", ctypes.c_uint64),
        ("f_ffree", ctypes.c_uint64),
        ("f_fsid", ctypes.c_int32 * 2),
        ("f_owner", ctypes.c_uint32),
        ("f_type", ctypes.c_uint32),
        ("f_flags", ctypes.c_uint32),
        ("f_fssubtype", ctypes.c_uint32),
        ("f_fstypename", ctypes.c_char * 16),
    ]


def _darwin_fstype(path: Path) -> str | None:
    libc = ctypes.CDLL(None, use_errno=True)
    statfs = libc.statfs
    statfs.argtypes = [ctypes.c_char_p, ctypes.c_void_p]
    statfs.restype = ctypes.c_int
    buffer = ctypes.create_string_buffer(4096)
    result = statfs(os.fsencode(path), ctypes.byref(buffer))
    if result != 0:
        error_number = ctypes.get_errno()
        raise OSError(error_number, os.strerror(error_number))
    offset = _DarwinStatfsPrefix.f_fstypename.offset
    raw_name = buffer.raw[offset : offset + 16].split(b"\0", 1)[0]
    return raw_name.decode("utf-8", errors="replace") or None


def _windows_fstype(path: Path, kernel32=None) -> str | None:
    if kernel32 is None:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        kernel32.GetVolumePathNameW.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.c_uint32,
        ]
        kernel32.GetVolumePathNameW.restype = ctypes.c_int
        kernel32.GetVolumeInformationW.argtypes = [
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.c_wchar_p,
            ctypes.c_uint32,
        ]
        kernel32.GetVolumeInformationW.restype = ctypes.c_int

    root_buffer = ctypes.create_unicode_buffer(1024)
    if kernel32.GetVolumePathNameW(str(path), root_buffer, len(root_buffer)):
        root = root_buffer.value
    else:
        drive, _ = os.path.splitdrive(str(path))
        root = drive + "\\" if drive else "\\"

    volume_buffer = ctypes.create_unicode_buffer(256)
    fs_buffer = ctypes.create_unicode_buffer(256)
    serial = ctypes.c_uint32()
    maximum_component = ctypes.c_uint32()
    flags = ctypes.c_uint32()
    result = kernel32.GetVolumeInformationW(
        root,
        volume_buffer,
        len(volume_buffer),
        ctypes.byref(serial),
        ctypes.byref(maximum_component),
        ctypes.byref(flags),
        fs_buffer,
        len(fs_buffer),
    )
    if result == 0:
        error_number = ctypes.get_last_error() if os.name == "nt" else errno.EIO
        raise OSError(error_number, os.strerror(error_number))
    return fs_buffer.value or None


def _existing_anchor(path: Path) -> Path:
    current = path.expanduser().resolve(strict=False)
    while not current.exists() and current.parent != current:
        current = current.parent
    return current


def detect_filesystem(path: str | Path, *, system: str | None = None) -> FileSystemInfo:
    path = Path(path).expanduser()
    system_name = (system or platform.system()).lower()
    fstype: str | None = None
    try:
        if system_name == "darwin":
            fstype = _darwin_fstype(_existing_anchor(path))
        elif system_name == "linux":
            fstype = _linux_fstype(path.resolve(strict=False))
        elif system_name == "windows":
            fstype = _windows_fstype(_existing_anchor(path))
    except (OSError, AttributeError):
        fstype = None
    return filesystem_capabilities(fstype)


def _write_probe(root: Path) -> None:
    token = f".hf-downloader-preflight-{os.getpid()}-{uuid.uuid4().hex}"
    path = root / token
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd: int | None = None
    try:
        try:
            fd = os.open(path, flags, 0o600)
            view = memoryview(b"\0" * PROBE_WRITE_SIZE)
            written = 0
            while written < len(view):
                count = os.write(fd, view[written:])
                if count <= 0:
                    raise OSError(errno.EIO, "preflight write made no progress")
                written += count
            os.fsync(fd)
        except OSError as exc:
            raise _os_error(exc) from exc
    finally:
        if fd is not None:
            os.close(fd)
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def run_preflight(
    dest_root: str | Path,
    files: Iterable[ManifestFile] | None = None,
    *,
    remaining_bytes: int | None = None,
    selected_bytes: int | None = None,
    committed_bytes: int = 0,
    system: str | None = None,
) -> PreflightReport:
    root = Path(dest_root).expanduser()
    items = tuple(files or ())
    check_destination_tree(root, [item.path for item in items])
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise _os_error(exc) from exc

    filesystem = detect_filesystem(root, system=system)
    for item in items:
        ensure_file_supported(item.size, filesystem, file_path=item.path)

    requirement = calculate_space_requirement(
        items,
        remaining_bytes=remaining_bytes,
        selected_bytes=selected_bytes,
        committed_bytes=committed_bytes,
    )
    _write_probe(root)
    try:
        usage = shutil.disk_usage(root)
    except OSError as exc:
        raise _os_error(exc) from exc

    if usage.free < requirement.required_bytes:
        error = DownloaderError(
            "DISK_FULL",
            f"可用空间 {usage.free} 字节，小于剩余数据及安全余量 "
            f"{requirement.required_bytes} 字节（剩余 {requirement.remaining_bytes}，"
            f"余量 {requirement.safety_margin}）",
            category="filesystem",
            exit_code=4,
            retryable=True,
            file_path=str(root),
        )
        error.available_bytes = usage.free
        error.required_bytes = requirement.required_bytes
        error.safety_margin = requirement.safety_margin
        raise error

    warnings: list[str] = []
    if filesystem.warning:
        warnings.append(filesystem.warning)
    if requirement.unknown_size_files:
        warnings.append("以下文件大小未知，空间预检只覆盖已知剩余字节：" + ", ".join(requirement.unknown_size_files))
    return PreflightReport(
        dest_root=root.resolve(strict=False),
        filesystem=filesystem,
        space=requirement,
        available_bytes=usage.free,
        warnings=tuple(warnings),
    )


class Preflight:
    def __init__(self, dest_root: str | Path):
        self.dest_root = dest_root

    def run(
        self,
        files: Iterable[ManifestFile] | None = None,
        *,
        remaining_bytes: int | None = None,
        selected_bytes: int | None = None,
        committed_bytes: int = 0,
        system: str | None = None,
    ) -> PreflightReport:
        return run_preflight(
            self.dest_root,
            files,
            remaining_bytes=remaining_bytes,
            selected_bytes=selected_bytes,
            committed_bytes=committed_bytes,
            system=system,
        )
