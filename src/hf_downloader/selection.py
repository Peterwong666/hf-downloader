from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from .errors import usage_error


def _validate_pattern(pattern: str) -> str:
    if not isinstance(pattern, str):
        raise usage_error("include/exclude patterns must be strings", code="INVALID_GLOB")
    value = pattern.strip().rstrip("/")
    if not value:
        raise usage_error("include/exclude pattern must not be empty", code="INVALID_GLOB")
    if "\x00" in value or "\\" in value or any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise usage_error(f"invalid glob pattern: {pattern!r}", code="INVALID_GLOB")
    if value.startswith("/") or re.match(r"^[A-Za-z]:", value):
        raise usage_error("glob patterns must be relative to the repository root", code="INVALID_GLOB")
    if any(part in ("", ".", "..") for part in value.split("/")):
        raise usage_error(f"glob pattern contains an empty, '.' or '..' segment: {pattern!r}", code="INVALID_GLOB")
    return value


def normalize_patterns(patterns: Iterable[str]) -> tuple[str, ...]:
    return tuple(sorted({_validate_pattern(pattern) for pattern in patterns}))


def _translate_class(pattern: str, index: int) -> tuple[str, int]:
    end = index + 1
    if end < len(pattern) and pattern[end] == "!":
        end += 1
    if end < len(pattern) and pattern[end] == "]":
        end += 1
    while end < len(pattern) and pattern[end] != "]":
        end += 1
    if end >= len(pattern):
        raise usage_error(f"unclosed character class in glob: {pattern!r}", code="INVALID_GLOB")
    content = pattern[index + 1 : end]
    if content.startswith("!"):
        content = "^" + content[1:]
    return f"[{content}]", end + 1


def _compile_glob(pattern: str) -> re.Pattern[str]:
    output: list[str] = []
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == "*":
            if index + 1 < len(pattern) and pattern[index + 1] == "*":
                while index + 1 < len(pattern) and pattern[index + 1] == "*":
                    index += 1
                if index + 1 < len(pattern) and pattern[index + 1] == "/":
                    output.append("(?:.*/)?")
                    index += 2
                    continue
                output.append(".*")
                index += 1
                continue
            output.append("[^/]*")
        elif char == "?":
            output.append("[^/]")
        elif char == "[":
            translated, index = _translate_class(pattern, index)
            output.append(translated)
            continue
        else:
            output.append(re.escape(char))
        index += 1
    try:
        return re.compile("".join(output))
    except re.error as exc:
        raise usage_error(f"invalid glob {pattern!r}: {exc}", code="INVALID_GLOB") from exc


def match_glob(pattern: str, path: str) -> bool:
    normalized = _validate_pattern(pattern)
    if not isinstance(path, str) or not path:
        return False
    if _compile_glob(normalized).fullmatch(path) is not None:
        return True
    if not re.search(r"[*?\[]", normalized):
        return path.startswith(normalized + "/")
    return False


def selection_hash(include: Iterable[str] = (), exclude: Iterable[str] = ()) -> str:
    payload = {
        "include": list(normalize_patterns(include)),
        "exclude": list(normalize_patterns(exclude)),
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True, slots=True)
class FileSelector:
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "include", normalize_patterns(self.include))
        object.__setattr__(self, "exclude", normalize_patterns(self.exclude))

    @property
    def selection_hash(self) -> str:
        return selection_hash(self.include, self.exclude)

    def matches(self, path: str) -> bool:
        if self.exclude and any(match_glob(pattern, path) for pattern in self.exclude):
            return False
        if not self.include:
            return True
        return any(match_glob(pattern, path) for pattern in self.include)

    def select(self, paths: Iterable[str | Any]) -> list[str]:
        selected: set[str] = set()
        for item in paths:
            path = item if isinstance(item, str) else item.path
            if self.matches(path):
                selected.add(path)
        return sorted(selected)
