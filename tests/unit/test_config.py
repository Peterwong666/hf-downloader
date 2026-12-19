from __future__ import annotations

import json
from pathlib import Path

import pytest

from hf_downloader.config import (
    DEFAULT_CHUNK_SIZE,
    ExitCode,
    RuntimeConfig,
    default_paths,
    load_sources,
    parse_max_connections,
    parse_size,
)
from hf_downloader.errors import DownloaderError


def test_default_runtime_config_matches_contract() -> None:
    config = RuntimeConfig()
    assert config.max_connections == 8
    assert config.chunk_size == 16 * 1024 * 1024
    assert config.chunk_size == DEFAULT_CHUNK_SIZE
    assert config.verify == "auto"
    assert config.repo_type == "model"
    assert config.source == "auto"
    assert config.format == "auto"
    assert config.prevent_sleep is True


@pytest.mark.parametrize("value", ["1", "8", "16", 1, 16])
def test_max_connections_accepts_inclusive_bounds(value: str | int) -> None:
    assert parse_max_connections(value) == int(value)


@pytest.mark.parametrize("value", ["0", "17", "-1", "abc", "1.5", "", None])
def test_max_connections_rejects_invalid_values_before_network(value: object) -> None:
    with pytest.raises(DownloaderError) as caught:
        parse_max_connections(value)
    assert caught.value.exit_code == ExitCode.USAGE
    assert caught.value.code == "INVALID_ARGUMENT"


def test_parse_size_supports_internal_test_sizes() -> None:
    assert parse_size("16MiB") == 16 * 1024 * 1024
    assert parse_size("4 MB") == 4_000_000
    assert parse_size("1024") == 1024
    with pytest.raises(DownloaderError):
        parse_size("nope")
    with pytest.raises(DownloaderError):
        parse_size("0 MiB")


def test_load_sources_is_strict_and_applies_defaults(tmp_path: Path) -> None:
    path = tmp_path / "sources.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "sources": [
                    {
                        "id": "company-hf",
                        "resolve_base": "https://hf.example.com/",
                        "metadata_base": "https://hf.example.com",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    sources = load_sources(path)
    assert len(sources) == 1
    source = sources[0]
    assert source.id == "company-hf"
    assert source.resolve_base == "https://hf.example.com"
    assert source.metadata_base == "https://hf.example.com"
    assert source.metadata_capable is True
    assert source.explicit_trusted is False
    assert source.enabled is True
    assert source.priority == 100
    assert source.max_connections == 8


@pytest.mark.parametrize(
    "source",
    [
        {"id": "bad id", "resolve_base": "https://example.com"},
        {"id": "official", "resolve_base": "https://example.com"},
        {"id": "company", "resolve_base": "ftp://example.com"},
        {"id": "company", "resolve_base": "https://user:secret@example.com"},
        {"id": "company", "resolve_base": "https://example.com", "unknown": True},
        {"id": "company", "resolve_base": "https://example.com", "enabled": "yes"},
        {"id": "company", "resolve_base": "https://example.com", "priority": 1.5},
    ],
)
def test_load_sources_rejects_invalid_entries(tmp_path: Path, source: dict) -> None:
    path = tmp_path / "sources.json"
    path.write_text(json.dumps({"version": 1, "sources": [source]}), encoding="utf-8")
    with pytest.raises(DownloaderError) as caught:
        load_sources(path)
    assert caught.value.exit_code == ExitCode.USAGE


def test_load_sources_rejects_bad_top_level_and_duplicate_ids(tmp_path: Path) -> None:
    path = tmp_path / "sources.json"
    path.write_text(
        json.dumps(
            {
                "version": 2,
                "sources": [
                    {"id": "same", "resolve_base": "https://a.example.com"},
                    {"id": "same", "resolve_base": "https://b.example.com"},
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(DownloaderError):
        load_sources(path)


def test_missing_sources_file_means_no_custom_sources(tmp_path: Path) -> None:
    assert load_sources(tmp_path / "missing.json") == []


def test_default_paths_follow_platform_conventions(tmp_path: Path) -> None:
    home = tmp_path / "home"
    env = {
        "XDG_STATE_HOME": str(tmp_path / "xdg"),
        "LOCALAPPDATA": str(tmp_path / "local"),
    }
    mac = default_paths("darwin", env, home)
    assert mac.state_db == home / "Library/Application Support/hf-downloader/state.sqlite3"
    assert mac.log_dir == mac.state_dir / "logs"
    assert mac.sources_file == mac.state_dir / "sources.json"

    linux = default_paths("linux", env, home)
    assert linux.state_db == tmp_path / "xdg/hf-downloader/state.sqlite3"
    assert linux.log_dir == tmp_path / "xdg/hf-downloader/logs"

    windows = default_paths("windows", env, home)
    assert windows.state_db == tmp_path / "local/hf-downloader/state.sqlite3"
    assert windows.log_dir == tmp_path / "local/hf-downloader/logs"
