from __future__ import annotations

import ctypes
import errno
import os
import re
import stat
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .errors import DownloaderError
from .models import ManifestFile
from .paths import validate_repo_path
from .verification import VerifyResult, verify_file

DEFAULT_CHUNK_SIZE = 16 * 1024 * 1024
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_TASK_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")


@dataclass(frozen=True, slots=True)
class FinalizeResult:
    final_path: Path
    verification: VerifyResult


class _PartWriter:
    def __init__(self, path: Path, fd: int) -> None:
        self.path = path
        self.fd = fd

    def write(self, offset: int, data: bytes | bytearray | memoryview) -> None:
        if offset < 0:
            raise ValueError("offset must not be negative")
        view = memoryview(data)
        written = 0
        pwrite = getattr(os, "pwrite", None)
        while written < len(view):
            try:
                if pwrite is not None:
                    count = pwrite(self.fd, view[written:], offset + written)
                else:
                    os.lseek(self.fd, offset + written, os.SEEK_SET)
                    count = os.write(self.fd, view[written:])
            except OSError as exc:
                raise _filesystem_error(exc) from exc
            if count <= 0:
                raise DownloaderError(
                    "IO_ERROR",
                    f".part 写入没有进展：{self.path}",
                    category="filesystem",
                    exit_code=4,
                )
            written += count

    def sync(self) -> None:
        try:
            os.fsync(self.fd)
        except OSError as exc:
            raise _filesystem_error(exc) from exc


def _filesystem_error(exc: OSError) -> DownloaderError:
    winerror = getattr(exc, "winerror", None)
    if exc.errno == errno.ENOSPC or winerror == 112:
        code, retryable = "DISK_FULL", True
    elif exc.errno == errno.EROFS or winerror == 19:
        code, retryable = "READ_ONLY_FS", False
    elif exc.errno in (errno.EEXIST, errno.ENOTEMPTY) or winerror in (80, 183):
        code, retryable = "FINAL_FILE_CONFLICT", False
    else:
        code, retryable = "IO_ERROR", False
    return DownloaderError(code, str(exc), category="filesystem", exit_code=4, retryable=retryable)


def _conflict(path: Path) -> DownloaderError:
    return DownloaderError(
        "FINAL_FILE_CONFLICT",
        f"目标正式文件已存在，拒绝覆盖：{path}",
        category="filesystem",
        exit_code=4,
    )


def _validate_file_id(file_id: int) -> int:
    if isinstance(file_id, bool) or not isinstance(file_id, int) or file_id < 0:
        raise DownloaderError(
            "PATH_ESCAPE",
            f"非法 file_id：{file_id!r}",
            category="filesystem",
            exit_code=4,
        )
    return file_id


def _renameat2(source: Path, destination: Path) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = libc.renameat2
    renameat2.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    renameat2.restype = ctypes.c_int
    result = renameat2(
        -100,
        os.fsencode(source),
        -100,
        os.fsencode(destination),
        1,
    )
    if result != 0:
        error_number = ctypes.get_errno()
        raise OSError(error_number, os.strerror(error_number))


def _renamex_np(source: Path, destination: Path) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    renamex = libc.renamex_np
    renamex.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
    renamex.restype = ctypes.c_int
    result = renamex(os.fsencode(source), os.fsencode(destination), 0x00000004)
    if result != 0:
        error_number = ctypes.get_errno()
        raise OSError(error_number, os.strerror(error_number))


def _link_unlink(source: Path, destination: Path) -> None:
    try:
        os.link(source, destination, follow_symlinks=False)
    except FileExistsError as exc:
        raise _conflict(destination) from exc
    except OSError as exc:
        if exc.errno == errno.EEXIST:
            raise _conflict(destination) from exc
        if exc.errno in {
            errno.ENOSYS,
            getattr(errno, "ENOTSUP", -1),
            getattr(errno, "EOPNOTSUPP", -1),
        }:
            raise DownloaderError(
                "RENAME_UNSUPPORTED",
                "当前文件系统不支持排他改名或硬链接，无法安全发布正式文件；"
                f"已保留 .part 且未覆盖目标：{destination}",
                category="filesystem",
                exit_code=4,
            ) from exc
        raise
    os.unlink(source)


def _move_file_windows(source: Path, destination: Path) -> None:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
    move_file_ex = kernel32.MoveFileExW
    move_file_ex.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint]
    move_file_ex.restype = ctypes.c_int
    # MOVEFILE_WRITE_THROUGH only. MOVEFILE_REPLACE_EXISTING is intentionally absent.
    result = move_file_ex(str(source), str(destination), 0x8)
    if result == 0:
        error_number = ctypes.get_last_error()
        raise OSError(error_number, os.strerror(error_number))


def rename_no_replace(source: str | Path, destination: str | Path) -> None:
    source = Path(source)
    destination = Path(destination)
    try:
        try:
            destination.lstat()
        except FileNotFoundError:
            pass
        else:
            raise _conflict(destination)

        if os.name == "nt":
            _move_file_windows(source, destination)
        elif sys.platform.startswith("linux"):
            try:
                _renameat2(source, destination)
            except (AttributeError, OSError) as exc:
                unsupported = isinstance(exc, AttributeError) or exc.errno in {
                    errno.ENOSYS,
                    errno.EINVAL,
                    getattr(errno, "EOPNOTSUPP", -1),
                }
                if not unsupported:
                    raise
                _link_unlink(source, destination)
        elif sys.platform == "darwin":
            try:
                _renamex_np(source, destination)
            except (AttributeError, OSError) as exc:
                unsupported = isinstance(exc, AttributeError) or exc.errno in {
                    errno.ENOSYS,
                    errno.EINVAL,
                    getattr(errno, "ENOTSUP", -1),
                    getattr(errno, "EOPNOTSUPP", -1),
                }
                if not unsupported:
                    raise
                _link_unlink(source, destination)
        else:
            _link_unlink(source, destination)
    except DownloaderError:
        raise
    except FileExistsError as exc:
        raise _conflict(destination) from exc
    except OSError as exc:
        if exc.errno == errno.EEXIST or getattr(exc, "winerror", None) in (80, 183):
            raise _conflict(destination) from exc
        raise _filesystem_error(exc) from exc


class FileStore:
    def __init__(self, dest_root: str | Path, task_id: str, chunk_size: int = DEFAULT_CHUNK_SIZE):
        if not isinstance(task_id, str) or not _TASK_ID_RE.fullmatch(task_id) or task_id in {".", ".."}:
            raise DownloaderError(
                "PATH_ESCAPE",
                f"非法 task_id：{task_id!r}",
                category="filesystem",
                exit_code=4,
            )
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        self.dest_root = Path(dest_root).expanduser().resolve()
        self.task_id = task_id
        self.chunk_size = chunk_size
        self._task_dir = self.dest_root / ".hf-downloader" / "parts" / task_id

    def part_path(self, file_id: int) -> Path:
        file_id = _validate_file_id(file_id)
        return self._task_dir / f"{file_id}.part"

    def final_path(self, repo_path: str) -> Path:
        relative = validate_repo_path(repo_path)
        return self.dest_root / Path(*relative.parts)

    def _ensure_relative_directory(self, parts: tuple[str, ...]) -> Path:
        try:
            self.dest_root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise _filesystem_error(exc) from exc
        current = self.dest_root
        for component in parts:
            current = current / component
            try:
                status = current.lstat()
            except FileNotFoundError:
                try:
                    current.mkdir(mode=0o700)
                except FileExistsError:
                    status = current.lstat()
                else:
                    continue
            else:
                pass

            if stat.S_ISLNK(status.st_mode):
                raise DownloaderError(
                    "PATH_ESCAPE",
                    f"目标路径父目录不允许符号链接：{current}",
                    category="filesystem",
                    exit_code=4,
                )
            if not stat.S_ISDIR(status.st_mode):
                raise DownloaderError(
                    "PATH_CONFLICT",
                    f"目录位置被非目录文件占用：{current}",
                    category="filesystem",
                    exit_code=4,
                )
        return current

    def _ensure_part_directory(self) -> Path:
        return self._ensure_relative_directory((".hf-downloader", "parts", self.task_id))

    def _ensure_final_parent(self, repo_path: str) -> Path:
        relative = validate_repo_path(repo_path)
        return self._ensure_relative_directory(relative.parts[:-1])

    def _fsync_directory(self, path: Path) -> None:
        if os.name == "nt":
            return
        flags = os.O_RDONLY | _DIRECTORY | _NOFOLLOW
        try:
            fd = os.open(path, flags)
        except OSError as exc:
            raise _filesystem_error(exc) from exc
        try:
            os.fsync(fd)
        except OSError as exc:
            raise _filesystem_error(exc) from exc
        finally:
            os.close(fd)

    def _open_part(self, file_id: int, *, truncate: bool = False) -> tuple[Path, int]:
        path = self.part_path(file_id)
        self._ensure_part_directory()
        flags = os.O_RDWR | os.O_CREAT | _NOFOLLOW
        if truncate:
            flags |= os.O_TRUNC
        try:
            fd = os.open(path, flags, 0o600)
        except OSError as exc:
            raise _filesystem_error(exc) from exc
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise DownloaderError(
                    "PATH_CONFLICT",
                    f".part 不是普通文件：{path}",
                    category="filesystem",
                    exit_code=4,
                )
        except Exception:
            os.close(fd)
            raise
        return path, fd

    def create_part(self, file_id: int, *, truncate: bool = False) -> Path:
        path, fd = self._open_part(file_id, truncate=truncate)
        try:
            os.fsync(fd)
        except OSError as exc:
            raise _filesystem_error(exc) from exc
        finally:
            os.close(fd)
        self._fsync_directory(path.parent)
        return path

    @contextmanager
    def part_writer(self, file_id: int, *, truncate: bool = False) -> Iterator[_PartWriter]:
        path, fd = self._open_part(file_id, truncate=truncate)
        writer = _PartWriter(path, fd)
        try:
            yield writer
        finally:
            os.close(fd)

    def write_chunk(self, file_id: int, offset: int, data: bytes | bytearray | memoryview) -> None:
        with self.part_writer(file_id) as writer:
            writer.write(offset, data)
            writer.sync()
        self._fsync_directory(self.part_path(file_id).parent)

    def part_size(self, file_id: int) -> int | None:
        path = self.part_path(file_id)
        try:
            status = path.lstat()
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise _filesystem_error(exc) from exc
        if stat.S_ISLNK(status.st_mode):
            raise DownloaderError(
                "PATH_ESCAPE",
                f".part 不允许是符号链接：{path}",
                category="filesystem",
                exit_code=4,
            )
        if not stat.S_ISREG(status.st_mode):
            raise DownloaderError(
                "PATH_CONFLICT",
                f".part 不是普通文件：{path}",
                category="filesystem",
                exit_code=4,
            )
        return status.st_size

    def check_part(self, file_id: int, expected_size: int | None = None) -> int:
        size = self.part_size(file_id)
        if size is None:
            raise DownloaderError(
                "PART_MISSING",
                f"恢复所需 .part 不存在：{self.part_path(file_id)}",
                category="filesystem",
                exit_code=4,
            )
        if expected_size is not None and size != expected_size:
            raise DownloaderError(
                "PART_SIZE_MISMATCH",
                f".part 大小不符：实际 {size}，预期 {expected_size}",
                category="filesystem",
                exit_code=4,
            )
        return size

    def discard_part(self, file_id: int) -> None:
        path = self.part_path(file_id)
        self._ensure_part_directory()
        try:
            status = path.lstat()
        except FileNotFoundError:
            return
        except OSError as exc:
            raise _filesystem_error(exc) from exc
        if stat.S_ISLNK(status.st_mode) or not stat.S_ISREG(status.st_mode):
            raise DownloaderError(
                "PATH_CONFLICT",
                f"拒绝删除非常规 .part：{path}",
                category="filesystem",
                exit_code=4,
            )
        try:
            path.unlink()
        except FileNotFoundError:
            return
        except OSError as exc:
            raise _filesystem_error(exc) from exc
        self._fsync_directory(path.parent)

    def finalize(
        self,
        file_id: int,
        manifest: ManifestFile,
        *,
        verify_mode: str = "auto",
        progress: Callable[[int, int], None] | None = None,
    ) -> FinalizeResult:
        part_path = self.part_path(file_id)
        self.check_part(file_id)
        try:
            verification = verify_file(
                part_path,
                manifest,
                verify_mode,
                existing=False,
                progress=progress,
            )
        except FileNotFoundError as exc:
            raise DownloaderError(
                "PART_MISSING",
                f".part 在验证前消失：{part_path}",
                category="filesystem",
                exit_code=4,
            ) from exc
        except OSError as exc:
            raise _filesystem_error(exc) from exc

        if not verification.ok:
            code = verification.error_code or "VERIFICATION_FAILED"
            raise DownloaderError(
                code,
                verification.warning or f"文件验证失败：{part_path}",
                category="consistency",
                exit_code=6,
                file_path=manifest.path,
            )

        self._ensure_final_parent(manifest.path)
        final_path = self.final_path(manifest.path)
        try:
            final_path.lstat()
        except FileNotFoundError:
            pass
        else:
            raise _conflict(final_path)

        self._fsync_directory(part_path.parent)
        rename_no_replace(part_path, final_path)
        self._fsync_directory(part_path.parent)
        if final_path.parent != part_path.parent:
            self._fsync_directory(final_path.parent)
        return FinalizeResult(final_path=final_path, verification=verification)
