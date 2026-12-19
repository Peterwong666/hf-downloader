from __future__ import annotations

from enum import IntEnum, StrEnum
from typing import Any


class ExitCode(IntEnum):
    SUCCESS = 0
    INTERNAL = 1
    USAGE = 2
    AUTH = 3
    FILESYSTEM = 4
    NETWORK = 5
    CONSISTENCY = 6
    INTERRUPTED = 130


class ErrorCategory(StrEnum):
    INTERNAL = "internal"
    USAGE = "usage"
    AUTH = "auth"
    FILESYSTEM = "filesystem"
    NETWORK = "network"
    CONSISTENCY = "consistency"


_EXIT_BY_CATEGORY = {
    ErrorCategory.INTERNAL: ExitCode.INTERNAL,
    ErrorCategory.USAGE: ExitCode.USAGE,
    ErrorCategory.AUTH: ExitCode.AUTH,
    ErrorCategory.FILESYSTEM: ExitCode.FILESYSTEM,
    ErrorCategory.NETWORK: ExitCode.NETWORK,
    ErrorCategory.CONSISTENCY: ExitCode.CONSISTENCY,
}


class DownloaderError(Exception):
    """An expected, safely presentable failure with a stable exit code."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        exit_code: ExitCode | int | None = None,
        category: ErrorCategory | str = ErrorCategory.INTERNAL,
        hint: str | None = None,
        retryable: bool | None = None,
        source_id: str | None = None,
        file_path: str | None = None,
        status_code: int | None = None,
        request_id: str | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.category = ErrorCategory(category)
        self.exit_code = int(exit_code if exit_code is not None else _EXIT_BY_CATEGORY[self.category])
        self.hint = hint
        self.retryable = (
            retryable if retryable is not None else self.category == ErrorCategory.NETWORK
        )
        self.source_id = source_id
        self.file_path = file_path
        self.status_code = status_code
        self.request_id = request_id
        super().__init__(message)

    def to_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "category": self.category.value,
            "exit_code": self.exit_code,
            "retryable": self.retryable,
        }
        if self.hint:
            result["hint"] = self.hint
        if self.source_id:
            result["source_id"] = self.source_id
        if self.file_path:
            result["file_path"] = self.file_path
        if self.status_code is not None:
            result["status_code"] = self.status_code
        if self.request_id:
            result["request_id"] = self.request_id
        return result


def usage_error(message: str, *, code: str = "INVALID_ARGUMENT", hint: str | None = None) -> DownloaderError:
    return DownloaderError(
        code,
        message,
        exit_code=ExitCode.USAGE,
        category=ErrorCategory.USAGE,
        hint=hint,
        retryable=False,
    )
