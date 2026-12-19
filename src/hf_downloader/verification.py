from __future__ import annotations

import hashlib
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from .models import ManifestFile

DEFAULT_CHUNK_SIZE = 1024 * 1024


@dataclass(frozen=True, slots=True)
class VerifyResult:
    ok: bool
    level: str
    actual_size: int
    actual_sha256: str | None
    actual_git_sha1: str | None
    expected_size: int | None
    expected_sha256: str | None
    expected_git_sha1: str | None
    size_matches: bool | None
    digest_matches: bool | None
    warning: str | None = None
    error_code: str | None = None

    @property
    def size_checked(self) -> bool:
        return self.expected_size is not None

    @property
    def content_verified(self) -> bool:
        return self.digest_matches is True

    @property
    def expected_checksum(self) -> str | None:
        return self.expected_sha256 or self.expected_git_sha1

    @property
    def checksum_algorithm(self) -> str | None:
        if self.expected_sha256:
            return "sha256"
        if self.expected_git_sha1:
            return "git_sha1"
        return None


def _check_chunk_size(chunk_size: int) -> None:
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")


def _read_chunks(handle: BinaryIO, chunk_size: int):
    while True:
        chunk = handle.read(chunk_size)
        if not chunk:
            return
        yield chunk


def _scan_file(
    path: Path,
    chunk_size: int,
    *,
    compute_sha256: bool,
    compute_git_sha1: bool,
    progress: Callable[[int, int], None] | None = None,
) -> tuple[int, str | None, str | None]:
    sha256 = hashlib.sha256() if compute_sha256 else None
    git_sha1 = hashlib.sha1() if compute_git_sha1 else None
    size = 0
    with path.open("rb") as handle:
        total_size = os.fstat(handle.fileno()).st_size
        if progress is not None:
            progress(0, total_size)
        if git_sha1 is not None:
            git_sha1.update(f"blob {total_size}\0".encode("ascii"))
        for chunk in _read_chunks(handle, chunk_size):
            size += len(chunk)
            if sha256 is not None:
                sha256.update(chunk)
            if git_sha1 is not None:
                git_sha1.update(chunk)
            if progress is not None:
                progress(size, total_size)
    return (
        size,
        sha256.hexdigest() if sha256 is not None else None,
        git_sha1.hexdigest() if git_sha1 is not None else None,
    )


def sha256_file(path: str | Path, *, chunk_size: int = DEFAULT_CHUNK_SIZE) -> str:
    _check_chunk_size(chunk_size)
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in _read_chunks(handle, chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


def git_blob_sha1_file(path: str | Path, *, chunk_size: int = DEFAULT_CHUNK_SIZE) -> str:
    _check_chunk_size(chunk_size)
    path = Path(path)
    digest = hashlib.sha1()
    with path.open("rb") as handle:
        size = os.fstat(handle.fileno()).st_size
        digest.update(f"blob {size}\0".encode("ascii"))
        for chunk in _read_chunks(handle, chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


def _result(
    *,
    ok: bool,
    level: str,
    actual_size: int,
    expected_size: int | None,
    expected_sha256: str | None,
    expected_git_sha1: str | None,
    actual_sha256: str | None = None,
    actual_git_sha1: str | None = None,
    size_matches: bool | None = None,
    digest_matches: bool | None = None,
    warning: str | None = None,
    error_code: str | None = None,
) -> VerifyResult:
    return VerifyResult(
        ok=ok,
        level=level,
        actual_size=actual_size,
        actual_sha256=actual_sha256,
        actual_git_sha1=actual_git_sha1,
        expected_size=expected_size,
        expected_sha256=expected_sha256,
        expected_git_sha1=expected_git_sha1,
        size_matches=size_matches,
        digest_matches=digest_matches,
        warning=warning,
        error_code=error_code,
    )


def verify_file(
    path: str | Path,
    manifest: ManifestFile,
    mode: str = "auto",
    *,
    existing: bool = False,
    allow_size_only: bool = False,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    progress: Callable[[int, int], None] | None = None,
) -> VerifyResult:
    """Verify a part or final file according to the selected policy.

    ``ok`` means accepted by this policy. For level ``none`` it only means there
    was no detectable mismatch; ``size_checked`` and ``content_verified`` state
    precisely what was actually checked.
    """
    if mode not in ("auto", "full", "size"):
        raise ValueError("verify mode must be auto, full or size")
    _check_chunk_size(chunk_size)
    path = Path(path)
    expected_size = manifest.size
    expected_sha256 = manifest.sha256.lower() if manifest.sha256 else None
    expected_git_sha1 = (
        manifest.blob_id.lower() if not manifest.lfs and manifest.blob_id and not expected_sha256 else None
    )
    final_conflict = "FINAL_FILE_CONFLICT" if existing else None

    if mode == "size":
        actual_size = path.stat().st_size
        if expected_size is None:
            return _result(
                ok=False,
                level="none",
                actual_size=actual_size,
                expected_size=None,
                expected_sha256=expected_sha256,
                expected_git_sha1=expected_git_sha1,
                warning="预期大小未知，不能执行仅大小校验",
                error_code=final_conflict or "SIZE_UNKNOWN",
            )
        size_matches = actual_size == expected_size
        if not size_matches:
            return _result(
                ok=False,
                level="size",
                actual_size=actual_size,
                expected_size=expected_size,
                expected_sha256=expected_sha256,
                expected_git_sha1=expected_git_sha1,
                size_matches=False,
                warning=f"文件大小不符：实际 {actual_size}，预期 {expected_size}",
                error_code=final_conflict or "SIZE_MISMATCH",
            )
        return _result(
            ok=True,
            level="size",
            actual_size=actual_size,
            expected_size=expected_size,
            expected_sha256=expected_sha256,
            expected_git_sha1=expected_git_sha1,
            size_matches=True,
            warning="仅大小校验：大小一致，未验证内容。",
        )

    must_scan = bool(expected_sha256 or expected_git_sha1 or mode == "full" or expected_size is None)
    if must_scan:
        actual_size, actual_sha256, actual_git_sha1 = _scan_file(
            path,
            chunk_size,
            compute_sha256=expected_sha256 is not None or expected_git_sha1 is None,
            compute_git_sha1=expected_git_sha1 is not None or expected_sha256 is None,
            progress=progress,
        )
    else:
        actual_size = path.stat().st_size
        actual_sha256 = None
        actual_git_sha1 = None

    size_matches = None if expected_size is None else actual_size == expected_size
    if size_matches is False:
        return _result(
            ok=False,
            level="sha256" if expected_sha256 else "git_sha1" if expected_git_sha1 else "size",
            actual_size=actual_size,
            actual_sha256=actual_sha256,
            actual_git_sha1=actual_git_sha1,
            expected_size=expected_size,
            expected_sha256=expected_sha256,
            expected_git_sha1=expected_git_sha1,
            size_matches=False,
            warning=f"文件大小不符：实际 {actual_size}，预期 {expected_size}",
            error_code=final_conflict or "SIZE_MISMATCH",
        )

    expected_digest = expected_sha256 or expected_git_sha1
    if expected_digest:
        actual_digest = actual_sha256 if expected_sha256 else actual_git_sha1
        digest_matches = actual_digest == expected_digest
        algorithm = "sha256" if expected_sha256 else "git_sha1"
        if not digest_matches:
            return _result(
                ok=False,
                level=algorithm,
                actual_size=actual_size,
                actual_sha256=actual_sha256,
                actual_git_sha1=actual_git_sha1,
                expected_size=expected_size,
                expected_sha256=expected_sha256,
                expected_git_sha1=expected_git_sha1,
                size_matches=size_matches,
                digest_matches=False,
                warning="文件内容摘要与固定 manifest 不一致",
                error_code=final_conflict or "CHECKSUM_MISMATCH",
            )
        return _result(
            ok=True,
            level=algorithm,
            actual_size=actual_size,
            actual_sha256=actual_sha256,
            actual_git_sha1=actual_git_sha1,
            expected_size=expected_size,
            expected_sha256=expected_sha256,
            expected_git_sha1=expected_git_sha1,
            size_matches=size_matches,
            digest_matches=True,
        )

    if expected_size is None:
        warning = "无预期大小/摘要，仅记录实际内容，未完成内容比对。"
        accepted = not existing or allow_size_only
        if existing and not allow_size_only:
            warning += " 外部既有文件不能据此复用；可显式选择 --verify size（仍需已知预期大小）。"
        return _result(
            ok=accepted,
            level="none",
            actual_size=actual_size,
            actual_sha256=actual_sha256,
            actual_git_sha1=actual_git_sha1,
            expected_size=None,
            expected_sha256=None,
            expected_git_sha1=None,
            warning=warning,
            error_code=None if accepted else final_conflict,
        )

    warning = "仅大小校验：没有可用的正文预期摘要，未确认内容。"
    if existing and allow_size_only:
        warning += " 已确认当前任务全部分块提交，且正式文件由本任务的 .part 改名而来。"
    elif existing:
        warning += " 外部既有文件不能仅凭同大小复用；如明确接受风险，可使用 --verify size。"
    accepted = not existing or allow_size_only
    return _result(
        ok=accepted,
        level="size",
        actual_size=actual_size,
        actual_sha256=actual_sha256,
        actual_git_sha1=actual_git_sha1,
        expected_size=expected_size,
        expected_sha256=None,
        expected_git_sha1=None,
        size_matches=True,
        warning=warning,
        error_code=None if accepted else final_conflict,
    )


def verify_existing_file(
    path: str | Path,
    manifest: ManifestFile,
    mode: str = "auto",
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    progress: Callable[[int, int], None] | None = None,
) -> VerifyResult:
    return verify_file(
        path,
        manifest,
        mode,
        existing=True,
        chunk_size=chunk_size,
        progress=progress,
    )


def verify_recovered_file(
    path: str | Path,
    manifest: ManifestFile,
    mode: str = "auto",
    *,
    all_chunks_committed: bool,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    progress: Callable[[int, int], None] | None = None,
) -> VerifyResult:
    return verify_file(
        path,
        manifest,
        mode,
        existing=True,
        allow_size_only=all_chunks_committed,
        chunk_size=chunk_size,
        progress=progress,
    )
