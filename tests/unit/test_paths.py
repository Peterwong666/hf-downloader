from __future__ import annotations

import os
from pathlib import Path

import pytest

from hf_downloader.errors import DownloaderError
from hf_downloader.paths import (
    check_destination_tree,
    probe_collision_support,
    safe_destination_path,
    validate_manifest_paths,
    validate_repo_path,
)


@pytest.mark.parametrize(
    "path",
    [
        "../x",
        "a/../../x",
        "/etc/passwd",
        "//server/share/x",
        "C:/Windows/x",
        "C:x",
        "a\\..\\x",
        "a/./b",
        "a//b",
        ".",
        "..",
        "",
        "bad\0name",
    ],
)
def test_path_escape_and_abnormal_separators_are_rejected(path: str) -> None:
    with pytest.raises(DownloaderError) as caught:
        validate_repo_path(path)
    assert caught.value.exit_code == 4
    assert caught.value.code in {"PATH_ESCAPE", "INVALID_REPO_PATH"}


@pytest.mark.parametrize(
    "path",
    ["CON", "dir/NUL.txt", "COM1", "LPT9.dat", "trailing.", "trailing ", "dir/a "],
)
def test_windows_reserved_and_trailing_names_are_rejected(path: str) -> None:
    with pytest.raises(DownloaderError) as caught:
        validate_repo_path(path)
    assert caught.value.code == "PATH_CONFLICT"
    assert caught.value.exit_code == 4


def test_long_segment_is_rejected_before_writing() -> None:
    with pytest.raises(DownloaderError) as caught:
        validate_repo_path("a" * 256)
    assert caught.value.code == "PATH_TOO_LONG"
    assert caught.value.exit_code == 4


def test_unicode_space_emoji_and_deep_paths_are_valid(tmp_path: Path) -> None:
    path = "模型 dir/空格 文件/🚀/model weights.safetensors"
    validated = validate_repo_path(path)
    assert str(validated) == path
    final = safe_destination_path(tmp_path, path)
    assert final == tmp_path.resolve() / path
    assert final.is_relative_to(tmp_path.resolve())


def test_duplicate_prefix_case_and_unicode_normalization_conflicts_are_rejected() -> None:
    for paths in (
        ("a", "a"),
        ("a", "a/b"),
        ("a/b", "A/b"),
        ("café", "cafe\u0301"),
        ("dir/a", "dir/a/b"),
    ):
        with pytest.raises(DownloaderError) as caught:
            validate_manifest_paths(paths)
        assert caught.value.exit_code == 4
        assert caught.value.code in {"PATH_CONFLICT", "DUPLICATE_REPO_PATH"}


def test_safe_destination_path_does_not_escape_root(tmp_path: Path) -> None:
    with pytest.raises(DownloaderError):
        safe_destination_path(tmp_path, "../outside")


def test_existing_parent_file_and_final_directory_conflict_are_detected(tmp_path: Path) -> None:
    (tmp_path / "a").write_text("not a directory", encoding="utf-8")
    with pytest.raises(DownloaderError) as caught:
        check_destination_tree(tmp_path, ["a/b.txt"])
    assert caught.value.code == "PATH_CONFLICT"

    (tmp_path / "dir").mkdir()
    with pytest.raises(DownloaderError) as caught:
        check_destination_tree(tmp_path, ["dir"])
    assert caught.value.code == "PATH_CONFLICT"


def test_symlink_inside_destination_cannot_escape(tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside-hf-downloader"
    outside.mkdir(exist_ok=True)
    (tmp_path / "link").symlink_to(outside, target_is_directory=True)
    with pytest.raises(DownloaderError) as caught:
        check_destination_tree(tmp_path, ["link/model.bin"])
    assert caught.value.code == "PATH_ESCAPE"
    assert not (outside / "model.bin").exists()


def test_case_and_normalization_probe_cleans_up(tmp_path: Path) -> None:
    support = probe_collision_support(tmp_path)
    assert isinstance(support.case_sensitive, bool)
    assert isinstance(support.unicode_normalization_sensitive, bool)
    assert not list(tmp_path.glob(".hf-downloader-path-probe*"))


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink semantics")
def test_existing_final_symlink_is_rejected_even_if_target_is_inside(tmp_path: Path) -> None:
    target = tmp_path / "real.bin"
    target.write_bytes(b"real")
    (tmp_path / "link.bin").symlink_to(target)
    with pytest.raises(DownloaderError) as caught:
        check_destination_tree(tmp_path, ["link.bin"])
    assert caught.value.code == "PATH_ESCAPE"
