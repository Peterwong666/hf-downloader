from __future__ import annotations

import pytest

from hf_downloader.errors import DownloaderError
from hf_downloader.selection import FileSelector, match_glob, normalize_patterns, selection_hash

PATHS = [
    "config.json",
    "model.safetensors",
    "weights/a.safetensors",
    "weights/sub/b.safetensors",
    "weights/sub/readme.txt",
    "other/model.safetensors",
]


def test_star_does_not_cross_slash_and_double_star_does() -> None:
    assert match_glob("*.safetensors", "model.safetensors")
    assert not match_glob("*.safetensors", "weights/a.safetensors")
    assert match_glob("**/*.safetensors", "model.safetensors")
    assert match_glob("**/*.safetensors", "weights/a.safetensors")
    assert match_glob("**/*.safetensors", "weights/sub/b.safetensors")
    assert not match_glob("**/*.safetensors", "weights/sub/readme.txt")


def test_question_mark_and_character_classes() -> None:
    assert match_glob("model?.bin", "model1.bin")
    assert not match_glob("model?.bin", "model12.bin")
    assert match_glob("model[0-9].bin", "model7.bin")
    assert not match_glob("model[!0-9].bin", "model7.bin")


def test_directory_pattern_and_dir_double_star_select_descendants() -> None:
    selector = FileSelector(include=("weights",))
    assert selector.select(PATHS) == [
        "weights/a.safetensors",
        "weights/sub/b.safetensors",
        "weights/sub/readme.txt",
    ]
    assert FileSelector(include=("weights/**",)).select(PATHS) == selector.select(PATHS)


def test_multiple_includes_are_union_and_exclude_wins() -> None:
    selector = FileSelector(
        include=("*.json", "**/*.safetensors", "weights/sub/readme.txt"),
        exclude=("**/b.safetensors", "other/**"),
    )
    assert selector.select(PATHS) == [
        "config.json",
        "model.safetensors",
        "weights/a.safetensors",
        "weights/sub/readme.txt",
    ]


def test_no_include_selects_all_and_empty_selection_is_reported_by_caller() -> None:
    assert FileSelector().select(PATHS) == sorted(PATHS)
    assert FileSelector(include=("missing/**",)).select(PATHS) == []


def test_patterns_are_sorted_deduplicated_and_hash_is_order_independent() -> None:
    first = normalize_patterns((" b/**", "a", "a", "b/**"))
    second = normalize_patterns(("b/**", "a", "b/**", " a"))
    assert first == second == ("a", "b/**")
    assert selection_hash(("b/**", "a")) == selection_hash(("a", "b/**"))
    assert FileSelector(include=("b/**", "a")).selection_hash == selection_hash(("a", "b/**"))


@pytest.mark.parametrize("pattern", ["", "/absolute/**", "../x/**", "a/../b", "a\\b", "bad\0x"])
def test_unsafe_or_empty_user_patterns_are_usage_errors(pattern: str) -> None:
    with pytest.raises(DownloaderError) as caught:
        FileSelector(include=(pattern,))
    assert caught.value.exit_code == 2
