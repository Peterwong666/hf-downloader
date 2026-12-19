from __future__ import annotations

from datetime import UTC, datetime

import pytest

from hf_downloader.errors import DownloaderError, ErrorCategory, ExitCode
from hf_downloader.models import Manifest, ManifestFile, RepoRef, utc_now


def test_repo_ref_normalizes_identity_but_keeps_display_id() -> None:
    repo = RepoRef(repo_type="dataset", repo_id=" Org/Model/ ")
    assert repo.repo_type == "dataset"
    assert repo.repo_id == "Org/Model"
    assert repo.normalized_id == "org/model"
    with pytest.raises(ValueError):
        RepoRef(repo_type="space", repo_id="org/model")


def test_manifest_total_size_is_unknown_if_any_file_lacks_size() -> None:
    known = ManifestFile(path="a.txt", size=3)
    unknown = ManifestFile(path="b.txt", size=None)
    assert known.has_digest is False
    manifest = Manifest(
        repo=RepoRef("model", "org/model"),
        commit_sha="a" * 40,
        files=(known,),
    )
    assert manifest.bytes_total == 3
    assert manifest.has_unknown_sizes is False

    mixed = Manifest(
        repo=manifest.repo,
        commit_sha=manifest.commit_sha,
        files=(known, unknown),
    )
    assert mixed.bytes_total is None
    assert mixed.has_unknown_sizes is True


def test_manifest_rejects_duplicate_paths() -> None:
    with pytest.raises(ValueError, match="duplicate"):
        Manifest(
            repo=RepoRef("model", "org/model"),
            commit_sha="a" * 40,
            files=(ManifestFile("a", 1), ManifestFile("a", 2)),
        )


def test_utc_serialization_is_timezone_aware() -> None:
    now = utc_now()
    assert now.tzinfo is not None
    assert now.utcoffset() == UTC.utcoffset(now)
    fixed = datetime(2026, 12, 18, 1, 2, 3, tzinfo=UTC)
    assert fixed.isoformat().startswith("2026-12-18T01:02:03")


def test_downloader_error_has_stable_exit_and_category() -> None:
    error = DownloaderError(
        code="AUTH_REQUIRED",
        message="authentication required",
        exit_code=ExitCode.AUTH,
        category=ErrorCategory.AUTH,
        hint="Run hf auth login",
    )
    assert error.exit_code == 3
    assert error.retryable is False
    assert error.category == ErrorCategory.AUTH
    assert "authentication required" in str(error)
    assert error.to_dict()["code"] == "AUTH_REQUIRED"
