from __future__ import annotations

import random
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from http.cookiejar import CookieJar

import httpx

from . import __version__
from .errors import DownloaderError, ErrorCategory, ExitCode

READ_IDLE_TIMEOUT = 30.0
CONNECT_TIMEOUT = 10.0
WRITE_TIMEOUT = 30.0
POOL_TIMEOUT = 30.0
NETWORK_CHUNK_BYTES = 1024 * 1024
MAX_REDIRECTS = 5

WriteCallback = Callable[[bytes, int], None]
ByteObserver = Callable[[int], None]


@dataclass(frozen=True, slots=True)
class FetchResult:
    bytes_written: int
    status_code: int
    range_supported: bool
    total_size: int | None = None
    proxy_route: str = "direct"


def _network_error(
    code: str,
    message: str,
    *,
    source_id: str | None,
    retryable: bool = True,
    status_code: int | None = None,
    request_id: str | None = None,
) -> DownloaderError:
    return DownloaderError(
        code,
        message,
        category=ErrorCategory.NETWORK,
        source_id=source_id,
        retryable=retryable,
        status_code=status_code,
        request_id=request_id,
    )


def _request_id(response: httpx.Response) -> str | None:
    return response.headers.get("x-request-id") or response.headers.get("x-amz-request-id")


def parse_retry_after(value: str | None, *, now: datetime | None = None) -> float | None:
    if not value:
        return None
    stripped = value.strip()
    try:
        seconds = float(stripped)
        return max(0.0, seconds)
    except ValueError:
        pass
    try:
        target = parsedate_to_datetime(stripped)
        if target.tzinfo is None:
            target = target.replace(tzinfo=UTC)
        current = now or datetime.now(UTC)
        return max(0.0, (target.astimezone(UTC) - current).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return None


class RetryPolicy:
    def __init__(self, *, random_value: Callable[[], float] = random.random) -> None:
        self._random_value = random_value

    def delay(self, attempt: int, *, retry_after: float | None = None) -> float:
        if retry_after is not None:
            return retry_after
        exponential = min(60.0, 2.0 ** max(0, attempt))
        jitter = 0.5 + min(1.0, max(0.0, self._random_value())) * 0.5
        return exponential * jitter


class _StatelessCookieJar(CookieJar):
    def extract_cookies(self, *_: object) -> None:
        return None


class HttpFetcher:
    def __init__(self, *, timeout: httpx.Timeout | None = None, transport: httpx.BaseTransport | None = None) -> None:
        self.timeout = timeout or httpx.Timeout(
            connect=CONNECT_TIMEOUT,
            read=READ_IDLE_TIMEOUT,
            write=WRITE_TIMEOUT,
            pool=POOL_TIMEOUT,
        )
        self._transport = transport
        self._clients: dict[str, httpx.Client] = {}
        self._lock = threading.Lock()

    def _client(self, proxy: str | None) -> httpx.Client:
        key = proxy or "direct"
        with self._lock:
            client = self._clients.get(key)
            if client is None:
                client = httpx.Client(
                    timeout=self.timeout,
                    proxy=proxy,
                    trust_env=False,
                    cookies=_StatelessCookieJar(),
                    follow_redirects=False,
                    verify=True,
                    transport=self._transport,
                    limits=httpx.Limits(max_connections=16, max_keepalive_connections=8),
                    headers={"User-Agent": f"hf-downloader/{__version__}", "Accept-Encoding": "identity"},
                )
                self._clients[key] = client
            return client

    def close(self) -> None:
        with self._lock:
            clients = list(self._clients.values())
            self._clients.clear()
        for client in clients:
            client.close()

    def __enter__(self) -> HttpFetcher:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def fetch(
        self,
        url: str,
        *,
        offset: int,
        length: int | None,
        expected_size: int | None,
        write: WriteCallback,
        authorization: str | None = None,
        proxy: str | None = None,
        source_id: str | None = None,
        has_committed_chunks: bool = False,
        proxy_route: str = "direct",
        bytes_observer: ByteObserver | None = None,
        probe: bool = False,
        on_full_response: Callable[[], None] | None = None,
    ) -> FetchResult:
        if offset < 0 or (length is not None and length <= 0):
            raise ValueError("offset must be non-negative and length must be positive")
        if length is None and (offset != 0 or expected_size is not None):
            raise ValueError("unknown-size sequential downloads require offset=0 and expected_size=None")
        client = self._client(proxy)
        current = httpx.URL(url)
        current_authorization = authorization
        redirects = 0

        try:
            while True:
                if redirects > MAX_REDIRECTS:
                    raise _network_error("TOO_MANY_REDIRECTS", "too many HTTP redirects", source_id=source_id)
                headers = {"Accept-Encoding": "identity"}
                if length is not None:
                    headers["Range"] = f"bytes={offset}-{offset + length - 1}"
                if current_authorization:
                    headers["Authorization"] = current_authorization
                client.cookies.clear()
                with client.stream("GET", current, headers=headers) as response:
                    if response.status_code in (301, 302, 303, 307, 308):
                        location = response.headers.get("location")
                        if not location:
                            raise _network_error(
                                "HTTP_REDIRECT_INVALID",
                                "redirect response has no Location header",
                                source_id=source_id,
                                status_code=response.status_code,
                            )
                        next_url = current.join(httpx.URL(location))
                        if not self._same_origin(current, next_url):
                            current_authorization = None
                        current = next_url
                        redirects += 1
                        continue

                    self._raise_for_status(response, source_id=source_id)
                    if probe and response.status_code in {200, 206}:
                        return FetchResult(
                            0,
                            response.status_code,
                            response.status_code == 206,
                            expected_size,
                            proxy_route,
                        )
                    if response.status_code == 206:
                        total_size = self._validate_content_range(
                            response,
                            offset=offset,
                            length=length,
                            expected_size=expected_size,
                            source_id=source_id,
                        )
                        bytes_written = self._read_body(
                            response,
                            offset=offset,
                            expected_bytes=length,
                            expected_size=expected_size,
                            write=write,
                            source_id=source_id,
                            bytes_observer=bytes_observer,
                        )
                        return FetchResult(bytes_written, 206, True, total_size, proxy_route)

                    if response.status_code == 200:
                        if offset != 0 or has_committed_chunks:
                            raise _network_error(
                                "RANGE_UNSUPPORTED",
                                "server returned a full response for a non-sequential request; no bytes were written",
                                source_id=source_id,
                                retryable=False,
                                status_code=200,
                            )
                        content_length = response.headers.get("content-length")
                        if expected_size is not None and content_length is not None:
                            try:
                                declared_length = int(content_length)
                            except ValueError as exc:
                                raise DownloaderError(
                                    "CONTENT_LENGTH_INVALID",
                                    "server returned an invalid Content-Length",
                                    category=ErrorCategory.CONSISTENCY,
                                    source_id=source_id,
                                    status_code=200,
                                ) from exc
                            if declared_length != expected_size:
                                raise DownloaderError(
                                    "CONTENT_LENGTH_MISMATCH",
                                    f"full response length {declared_length} does not match manifest size {expected_size}",
                                    category=ErrorCategory.CONSISTENCY,
                                    exit_code=ExitCode.CONSISTENCY,
                                    source_id=source_id,
                                    status_code=200,
                                )
                        if on_full_response is not None:
                            on_full_response()
                        bytes_written = self._read_body(
                            response,
                            offset=0,
                            expected_bytes=None,
                            expected_size=expected_size,
                            write=write,
                            source_id=source_id,
                            bytes_observer=bytes_observer,
                        )
                        return FetchResult(bytes_written, 200, False, expected_size, proxy_route)

                    raise _network_error(
                        "HTTP_UNEXPECTED_STATUS",
                        f"unexpected HTTP status {response.status_code}",
                        source_id=source_id,
                        retryable=False,
                        status_code=response.status_code,
                        request_id=_request_id(response),
                    )
        except DownloaderError:
            raise
        except httpx.TimeoutException as exc:
            raise _network_error(
                "NETWORK_TIMEOUT",
                "HTTP request timed out; no response bytes were accepted as committed",
                source_id=source_id,
            ) from exc
        except (httpx.NetworkError, httpx.ProtocolError, httpx.RemoteProtocolError) as exc:
            raise _network_error(
                "NETWORK_IO",
                f"HTTP connection failed: {type(exc).__name__}",
                source_id=source_id,
            ) from exc
        except httpx.HTTPError as exc:
            raise _network_error(
                "NETWORK_IO",
                f"HTTP request failed: {type(exc).__name__}",
                source_id=source_id,
            ) from exc

    @staticmethod
    def _same_origin(first: httpx.URL, second: httpx.URL) -> bool:
        first_port = first.port or (443 if first.scheme == "https" else 80)
        second_port = second.port or (443 if second.scheme == "https" else 80)
        return first.scheme == second.scheme and first.host == second.host and first_port == second_port

    @staticmethod
    def _raise_for_status(response: httpx.Response, *, source_id: str | None) -> None:
        status = response.status_code
        request_id = _request_id(response)
        if status in (401, 403):
            code = "AUTH_REQUIRED" if status == 401 else "AUTH_FORBIDDEN"
            raise DownloaderError(
                code,
                f"HTTP {status} authentication or permission failure",
                category=ErrorCategory.AUTH,
                source_id=source_id,
                status_code=status,
                request_id=request_id,
                retryable=False,
            )
        if status == 404:
            raise DownloaderError(
                "FILE_NOT_FOUND",
                "file was not found at this source",
                category=ErrorCategory.CONSISTENCY,
                source_id=source_id,
                status_code=status,
                request_id=request_id,
                retryable=False,
            )
        if status == 416:
            raise DownloaderError(
                "CONTENT_RANGE_INVALID",
                "server returned 416 for the requested byte range",
                category=ErrorCategory.CONSISTENCY,
                exit_code=ExitCode.CONSISTENCY,
                source_id=source_id,
                status_code=status,
                request_id=request_id,
                retryable=False,
            )
        if status == 429:
            error = _network_error(
                "RATE_LIMITED",
                "source rate limited the request",
                source_id=source_id,
                status_code=status,
                request_id=request_id,
            )
            error.retry_after = parse_retry_after(response.headers.get("retry-after"))
            raise error
        if status >= 500:
            error = _network_error(
                "SOURCE_UNAVAILABLE" if status == 503 else "HTTP_5XX",
                f"source returned HTTP {status}",
                source_id=source_id,
                status_code=status,
                request_id=request_id,
            )
            error.retry_after = parse_retry_after(response.headers.get("retry-after"))
            raise error
        if status >= 400:
            raise _network_error(
                "HTTP_CLIENT_ERROR",
                f"source returned HTTP {status}",
                source_id=source_id,
                retryable=status == 408,
                status_code=status,
                request_id=request_id,
            )

    @staticmethod
    def _validate_content_range(
        response: httpx.Response,
        *,
        offset: int,
        length: int | None,
        expected_size: int | None,
        source_id: str | None,
    ) -> int | None:
        value = response.headers.get("content-range", "")
        import re

        match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+|\*)", value.strip())
        if not match:
            raise DownloaderError(
                "CONTENT_RANGE_INVALID",
                "206 response has a missing or invalid Content-Range",
                category=ErrorCategory.CONSISTENCY,
                exit_code=ExitCode.CONSISTENCY,
                source_id=source_id,
                status_code=206,
                request_id=_request_id(response),
                retryable=False,
            )
        start, end = int(match.group(1)), int(match.group(2))
        total = None if match.group(3) == "*" else int(match.group(3))
        valid = length is not None and start == offset and end == offset + length - 1 and end >= start
        if total is not None and expected_size is not None and total != expected_size:
            valid = False
        content_length = response.headers.get("content-length")
        if content_length is not None:
            try:
                valid = valid and int(content_length) == length
            except ValueError:
                valid = False
        if not valid:
            raise DownloaderError(
                "CONTENT_RANGE_INVALID",
                "Content-Range does not match the requested offset, length and manifest size",
                category=ErrorCategory.CONSISTENCY,
                exit_code=ExitCode.CONSISTENCY,
                source_id=source_id,
                status_code=206,
                request_id=_request_id(response),
                retryable=False,
            )
        return total

    @staticmethod
    def _read_body(
        response: httpx.Response,
        *,
        offset: int,
        expected_bytes: int | None,
        expected_size: int | None,
        write: WriteCallback,
        source_id: str | None,
        bytes_observer: ByteObserver | None = None,
    ) -> int:
        position = offset
        total = 0
        for network_chunk in response.iter_bytes(NETWORK_CHUNK_BYTES):
            if expected_bytes is not None and total + len(network_chunk) > expected_bytes:
                raise DownloaderError(
                    "CONTENT_RANGE_INVALID",
                    "206 response body is longer than its declared range",
                    category=ErrorCategory.CONSISTENCY,
                    exit_code=ExitCode.CONSISTENCY,
                    source_id=source_id,
                    status_code=206,
                    retryable=False,
                )
            write(network_chunk, position)
            if bytes_observer is not None:
                bytes_observer(len(network_chunk))
            position += len(network_chunk)
            total += len(network_chunk)
        if expected_bytes is not None and total != expected_bytes:
            raise _network_error(
                "INCOMPLETE_RESPONSE",
                f"response ended after {total} bytes; expected {expected_bytes}",
                source_id=source_id,
                status_code=response.status_code,
            )
        if expected_bytes is None and expected_size is not None and total != expected_size:
            if total < expected_size:
                raise _network_error(
                    "INCOMPLETE_RESPONSE",
                    f"full response ended after {total} bytes; expected {expected_size}",
                    source_id=source_id,
                    status_code=response.status_code,
                )
            raise DownloaderError(
                "CONTENT_LENGTH_MISMATCH",
                f"full response contains {total} bytes; expected {expected_size}",
                category=ErrorCategory.CONSISTENCY,
                exit_code=ExitCode.CONSISTENCY,
                source_id=source_id,
                status_code=response.status_code,
                retryable=False,
            )
        return total
