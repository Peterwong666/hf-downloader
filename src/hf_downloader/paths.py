from __future__ import annotations

import os
import re
import unicodedata
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .errors import DownloaderError, ErrorCategory, ExitCode

_WINDOWS_RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{number}" for number in range(1, 10)),
    *(f"LPT{number}" for number in range(1, 10)),
}
_WINDOWS_FORBIDDEN = set('<>:"|?*')
_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def _path_error(code: str, message: str, repo_path: str | None = None) -> DownloaderError:
    return DownloaderError(
        code,
        message,
        category=ErrorCategory.FILESYSTEM,
        exit_code=ExitCode.FILESYSTEM,
        hint="Choose a destination that can safely contain this repository path or exclude the file.",
        retryable=False,
        file_path=repo_path,
    )


def validate_repo_path(path: str) -> PurePosixPath:
    if not isinstance(path, str) or not path:
        raise _path_error("INVALID_REPO_PATH", "repository file path is empty")
    if any(ord(char) < 32 or ord(char) == 127 for char in path):
        raise _path_error("INVALID_REPO_PATH", "repository path contains a control character", path)
    if "\x00" in path:
        raise _path_error("PATH_ESCAPE", "repository path contains NUL", path)
    if "\\" in path:
        raise _path_error("PATH_ESCAPE", "repository path contains a backslash separator", path)
    if path.startswith("/") or _DRIVE_RE.match(path):
        raise _path_error("PATH_ESCAPE", "repository path must be relative to the repository root", path)

    segments = path.split("/")
    if any(segment in ("", ".", "..") for segment in segments):
        raise _path_error("PATH_ESCAPE", "repository path contains an empty, '.' or '..' segment", path)

    for segment in segments:
        if segment.endswith((".", " ")):
            raise _path_error(
                "PATH_CONFLICT",
                f"path segment ends with a dot or space and is unsafe on Windows: {segment!r}",
                path,
            )
        reserved_base = segment.split(".", 1)[0].rstrip(" ").upper()
        if reserved_base in _WINDOWS_RESERVED:
            raise _path_error("PATH_CONFLICT", f"path uses a Windows reserved name: {segment!r}", path)
        if any(char in _WINDOWS_FORBIDDEN for char in segment):
            raise _path_error("PATH_CONFLICT", f"path contains a character forbidden on Windows: {segment!r}", path)
        if len(os.fsencode(segment)) > 255:
            raise _path_error("PATH_TOO_LONG", f"path segment exceeds 255 filesystem bytes: {segment!r}", path)
    if len(os.fsencode(path)) > 4000:
        raise _path_error("PATH_TOO_LONG", "repository path is too long", path)
    return PurePosixPath(path)


def _path_identity(path: str) -> str:
    return unicodedata.normalize("NFC", path).casefold()


def validate_manifest_paths(paths: list[str] | tuple[str, ...] | set[str]) -> None:
    seen: set[str] = set()
    parents: set[str] = set()
    for raw_path in paths:
        validate_repo_path(raw_path)
        identity = _path_identity(raw_path)
        if identity in seen:
            raise _path_error(
                "PATH_CONFLICT",
                "manifest contains duplicate or case/Unicode-colliding paths",
                raw_path,
            )
        if identity in parents:
            raise _path_error("PATH_CONFLICT", "a file path is also a parent directory", raw_path)
        parts = raw_path.split("/")
        parent_identities = [_path_identity("/".join(parts[:index])) for index in range(1, len(parts))]
        if any(parent in seen for parent in parent_identities):
            raise _path_error("PATH_CONFLICT", "a file path is also a parent directory", raw_path)
        seen.add(identity)
        parents.update(parent_identities)


def safe_destination_path(dest_root: Path, repo_path: str) -> Path:
    relative = validate_repo_path(repo_path)
    root = dest_root.expanduser().resolve(strict=False)
    candidate = root.joinpath(*relative.parts)
    try:
        resolved = candidate.resolve(strict=False)
        resolved.relative_to(root)
    except (OSError, ValueError) as exc:
        raise _path_error("PATH_ESCAPE", "repository path escapes the destination directory", repo_path) from exc
    return candidate


@dataclass(frozen=True, slots=True)
class CollisionSupport:
    case_sensitive: bool
    unicode_normalization_sensitive: bool
    probed: bool = True


def probe_collision_support(root: Path) -> CollisionSupport:
    """Probe actual name semantics; a failed probe assumes conservative collisions."""
    token = f".hf-downloader-path-probe-{uuid.uuid4().hex}"
    lower = root / f"{token}a"
    upper = root / f"{token}A"
    nfc = root / f"{token}-café"
    nfd = root / f"{token}-cafe\u0301"
    created: list[Path] = []
    try:
        root.mkdir(parents=True, exist_ok=True)
        for path in (lower, nfc):
            with path.open("xb") as handle:
                handle.write(b"x")
            created.append(path)
        case_sensitive = not os.path.lexists(upper)
        normalization_sensitive = not os.path.lexists(nfd)
        return CollisionSupport(case_sensitive, normalization_sensitive)
    except OSError:
        return CollisionSupport(False, False, probed=False)
    finally:
        for path in created:
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                pass


def _existing_entries(directory: Path) -> dict[str, str]:
    try:
        return {entry.name: entry.name for entry in directory.iterdir()}
    except OSError:
        return {}


def check_destination_tree(dest_root: Path, paths: list[str] | tuple[str, ...] | set[str]) -> None:
    validate_manifest_paths(paths)
    root = dest_root.expanduser().resolve(strict=False)
    if root.exists() and not root.is_dir():
        raise _path_error("PATH_CONFLICT", "destination exists and is not a directory")
    support = probe_collision_support(root) if root.is_dir() else CollisionSupport(False, False, probed=False)

    for raw_path in paths:
        parts = raw_path.split("/")
        current = root
        for index, segment in enumerate(parts):
            candidate = current / segment
            try:
                candidate.lstat()
                exists = True
            except FileNotFoundError:
                exists = False
            except OSError as exc:
                raise _path_error("IO_ERROR", f"cannot inspect destination path: {exc.strerror}", raw_path) from exc

            if exists and candidate.is_symlink():
                raise _path_error("PATH_ESCAPE", "symbolic links inside the destination are not allowed", raw_path)

            entries = _existing_entries(current) if current.is_dir() else {}
            if not exists and entries:
                folded = segment.casefold()
                normalized = unicodedata.normalize("NFC", segment)
                for existing_name in entries:
                    same_case = existing_name.casefold() == folded
                    same_unicode = unicodedata.normalize("NFC", existing_name) == normalized
                    if same_case and (not support.case_sensitive or same_unicode):
                        raise _path_error(
                            "PATH_CONFLICT",
                            f"path collides with existing different name {existing_name!r}",
                            raw_path,
                        )

            if index < len(parts) - 1:
                if exists and not candidate.is_dir():
                    raise _path_error("PATH_CONFLICT", "a parent path is an existing file, not a directory", raw_path)
                current = candidate
            elif exists and not candidate.is_file():
                raise _path_error("PATH_CONFLICT", "final path exists and is not a regular file", raw_path)
