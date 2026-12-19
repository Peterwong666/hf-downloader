from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from hf_downloader.models import ManifestFile
from hf_downloader.verification import (
    git_blob_sha1_file,
    sha256_file,
    verify_existing_file,
    verify_file,
)


def test_sha256_file_streams_empty_and_small_contents(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.write_bytes(b"")
    hello = tmp_path / "hello"
    hello.write_bytes(b"hello\n")

    assert sha256_file(empty, chunk_size=2) == hashlib.sha256(b"").hexdigest()
    assert sha256_file(hello, chunk_size=2) == ("5891b5b522d5df086d0ff0b110fbd9d21bb4fc7163af34d08286a2e846f6be03")


def test_git_blob_sha1_includes_blob_size_prefix(tmp_path: Path) -> None:
    path = tmp_path / "hello.bin"
    data = b"hello\n"
    path.write_bytes(data)
    expected = hashlib.sha1(b"blob 6\0" + data).hexdigest()

    assert git_blob_sha1_file(path, chunk_size=2) == expected


def test_verification_reports_bytes_read_and_actual_total(tmp_path: Path) -> None:
    path = tmp_path / "data.bin"
    data = b"hello"
    path.write_bytes(data)
    readings: list[tuple[int, int]] = []
    manifest = ManifestFile("data.bin", size=len(data), sha256=hashlib.sha256(data).hexdigest())

    result = verify_file(
        path,
        manifest,
        chunk_size=2,
        progress=lambda read, total: readings.append((read, total)),
    )

    assert result.ok is True
    assert readings == [(0, 5), (2, 5), (4, 5), (5, 5)]


def test_lfs_sha256_is_used_instead_of_pointer_blob_id(tmp_path: Path) -> None:
    data = b"actual LFS content"
    path = tmp_path / "model.bin"
    path.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    manifest = ManifestFile("model.bin", size=len(data), sha256=digest, blob_id="f" * 40, lfs=True)

    result = verify_file(path, manifest)

    assert result.ok is True
    assert result.level == "sha256"
    assert result.content_verified is True
    assert result.actual_sha256 == digest
    assert result.actual_git_sha1 is None
    assert result.expected_sha256 == digest
    assert result.error_code is None


def test_non_lfs_blob_id_uses_git_blob_hash(tmp_path: Path) -> None:
    data = b"hello\n"
    path = tmp_path / "plain.txt"
    path.write_bytes(data)
    blob_id = hashlib.sha1(b"blob 6\0" + data).hexdigest()
    manifest = ManifestFile("plain.txt", size=len(data), blob_id=blob_id, lfs=False)

    result = verify_file(path, manifest)

    assert result.ok is True
    assert result.level == "git_sha1"
    assert result.actual_git_sha1 == blob_id
    assert result.actual_sha256 is None
    assert result.expected_git_sha1 == blob_id


def test_lfs_pointer_blob_id_without_sha256_is_not_content_digest(tmp_path: Path) -> None:
    data = b"actual large file bytes"
    path = tmp_path / "large.bin"
    path.write_bytes(data)
    manifest = ManifestFile("large.bin", size=len(data), blob_id="a" * 40, lfs=True)

    result = verify_file(path, manifest)

    assert result.ok is True
    assert result.level == "size"
    assert result.expected_git_sha1 is None
    assert result.content_verified is False
    assert "仅大小" in (result.warning or "")


def test_size_mismatch_is_reported_before_digest(tmp_path: Path) -> None:
    path = tmp_path / "a.bin"
    path.write_bytes(b"different length")
    manifest = ManifestFile("a.bin", size=3, sha256="0" * 64)

    result = verify_file(path, manifest)

    assert result.ok is False
    assert result.error_code == "SIZE_MISMATCH"
    assert result.size_matches is False
    assert result.digest_matches is None
    assert result.actual_size == len(b"different length")
    assert result.expected_size == 3


def test_digest_mismatch_has_stable_error_and_actual_hashes(tmp_path: Path) -> None:
    path = tmp_path / "a.bin"
    path.write_bytes(b"hello\n")
    manifest = ManifestFile("a.bin", size=6, sha256="0" * 64)

    result = verify_file(path, manifest)

    assert result.ok is False
    assert result.error_code == "CHECKSUM_MISMATCH"
    assert result.level == "sha256"
    assert result.digest_matches is False
    assert result.actual_sha256 == hashlib.sha256(b"hello\n").hexdigest()


def test_new_file_without_digest_can_use_disclosed_size_verification(tmp_path: Path) -> None:
    path = tmp_path / "a.bin"
    path.write_bytes(b"same size")
    manifest = ManifestFile("a.bin", size=9)

    result = verify_file(path, manifest)

    assert result.ok is True
    assert result.level == "size"
    assert result.size_checked is True
    assert result.content_verified is False
    assert result.size_matches is True
    assert "仅大小" in (result.warning or "")
    assert "未" in (result.warning or "")


def test_new_file_without_size_or_digest_is_none_not_size_verified(tmp_path: Path) -> None:
    data = b"unknown length content"
    path = tmp_path / "unknown.bin"
    path.write_bytes(data)
    manifest = ManifestFile("unknown.bin")

    result = verify_file(path, manifest)

    assert result.ok is True
    assert result.level == "none"
    assert result.size_checked is False
    assert result.content_verified is False
    assert result.size_matches is None
    assert result.actual_size == len(data)
    assert result.actual_sha256 == hashlib.sha256(data).hexdigest()
    assert result.actual_git_sha1 is not None
    assert "未完成内容比对" in (result.warning or "")
    assert "大小校验通过" not in (result.warning or "")


def test_full_without_digest_records_hashes_but_reports_size_only(tmp_path: Path) -> None:
    path = tmp_path / "a.bin"
    path.write_bytes(b"abc")
    manifest = ManifestFile("a.bin", size=3)

    result = verify_file(path, manifest, mode="full")

    assert result.level == "size"
    assert result.actual_sha256 == hashlib.sha256(b"abc").hexdigest()
    assert result.actual_git_sha1 == hashlib.sha1(b"blob 3\0abc").hexdigest()
    assert result.content_verified is False


def test_size_mode_does_not_claim_digest_verification(tmp_path: Path) -> None:
    path = tmp_path / "a.bin"
    path.write_bytes(b"tampered")
    manifest = ManifestFile("a.bin", size=8, sha256="0" * 64)

    result = verify_file(path, manifest, mode="size")

    assert result.ok is True
    assert result.level == "size"
    assert result.size_checked is True
    assert result.content_verified is False
    assert result.digest_matches is None
    assert result.actual_sha256 is None
    assert "未验证内容" in (result.warning or "")


def test_size_mode_requires_known_expected_size(tmp_path: Path) -> None:
    path = tmp_path / "a.bin"
    path.write_bytes(b"abc")

    result = verify_file(path, ManifestFile("a.bin"), mode="size")

    assert result.ok is False
    assert result.level == "none"
    assert result.error_code == "SIZE_UNKNOWN"
    assert result.size_checked is False


@pytest.mark.parametrize("mode", ["auto", "full"])
def test_existing_file_without_digest_is_conflict_even_when_size_matches(tmp_path: Path, mode: str) -> None:
    path = tmp_path / "a.bin"
    path.write_bytes(b"same size")
    manifest = ManifestFile("a.bin", size=9)

    result = verify_existing_file(path, manifest, mode=mode)

    assert result.ok is False
    assert result.error_code == "FINAL_FILE_CONFLICT"
    assert result.level == "size"
    assert result.size_matches is True
    assert result.content_verified is False
    assert "--verify size" in (result.warning or "")


def test_existing_size_mode_accepts_only_matching_size_with_warning(tmp_path: Path) -> None:
    path = tmp_path / "a.bin"
    path.write_bytes(b"same size")
    manifest = ManifestFile("a.bin", size=9)

    result = verify_existing_file(path, manifest, mode="size")

    assert result.ok is True
    assert result.error_code is None
    assert result.level == "size"
    assert result.content_verified is False
    assert "仅大小" in (result.warning or "")


@pytest.mark.parametrize("mode", ["auto", "full"])
def test_existing_file_with_valid_digest_can_be_reused(tmp_path: Path, mode: str) -> None:
    data = b"correct content"
    path = tmp_path / "a.bin"
    path.write_bytes(data)
    manifest = ManifestFile("a.bin", size=len(data), sha256=hashlib.sha256(data).hexdigest())

    result = verify_existing_file(path, manifest, mode=mode)

    assert result.ok is True
    assert result.level == "sha256"
    assert result.content_verified is True


def test_existing_bad_digest_and_size_both_use_final_conflict(tmp_path: Path) -> None:
    bad_digest = tmp_path / "bad-digest.bin"
    bad_digest.write_bytes(b"hello\n")
    digest_result = verify_existing_file(bad_digest, ManifestFile("bad-digest.bin", size=6, sha256="0" * 64))
    assert digest_result.ok is False
    assert digest_result.error_code == "FINAL_FILE_CONFLICT"
    assert digest_result.digest_matches is False

    bad_size = tmp_path / "bad-size.bin"
    bad_size.write_bytes(b"hello\n")
    size_result = verify_existing_file(bad_size, ManifestFile("bad-size.bin", size=5, sha256="0" * 64))
    assert size_result.ok is False
    assert size_result.error_code == "FINAL_FILE_CONFLICT"
    assert size_result.size_matches is False
