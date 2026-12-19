from __future__ import annotations

import email.utils
import hashlib
import threading
import time
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from hf_downloader.coordinator import DownloadCoordinator
from hf_downloader.errors import DownloaderError
from hf_downloader.files import FileStore
from hf_downloader.http_download import HttpFetcher, RetryPolicy, parse_retry_after
from hf_downloader.models import Manifest, ManifestFile, RepoRef, SourceProfile
from hf_downloader.proxy import ProxyResolver
from hf_downloader.sources import HealthKey, SourceManager
from hf_downloader.state import StateStore

BODY = b"0123456789"


class ControlledHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    routes: dict[str, str] = {}
    requests: list[dict[str, str]] = []

    def log_message(self, *_: object) -> None:
        pass

    def do_GET(self) -> None:  # noqa: N802
        type(self).requests.append({"path": self.path, "range": self.headers.get("Range", ""), "auth": self.headers.get("Authorization", ""), "cookie": self.headers.get("Cookie", "")})
        route = self.path.split("?", 1)[0]
        action = type(self).routes.get(route, "ok")
        if action == "ok":
            self._serve_range()
        elif action == "full":
            self.send_response(200)
            self.send_header("Content-Length", str(len(BODY)))
            self.send_header("Accept-Ranges", "none")
            self.end_headers()
            self.wfile.write(BODY)
        elif action == "bad-range":
            self.send_response(206)
            self.send_header("Content-Range", "bytes 1-3/10")
            self.send_header("Content-Length", "3")
            self.end_headers()
            self.wfile.write(BODY[1:4])
        elif action == "wrong-total":
            self.send_response(206)
            self.send_header("Content-Range", "bytes 2-4/99")
            self.send_header("Content-Length", "3")
            self.end_headers()
            self.wfile.write(BODY[2:5])
        elif action == "wrong-end":
            self.send_response(206)
            self.send_header("Content-Range", "bytes 2-5/10")
            self.send_header("Content-Length", "4")
            self.end_headers()
            self.wfile.write(BODY[2:6])
        elif action == "short":
            self.send_response(206)
            self.send_header("Content-Range", "bytes 2-6/10")
            self.send_header("Content-Length", "5")
            self.end_headers()
            self.wfile.write(BODY[2:4])
            self.close_connection = True
        elif action.startswith("status-"):
            status = int(action.split("-")[1])
            self.send_response(status)
            if status == 429:
                self.send_header("Retry-After", "7")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif action == "redirect-cross":
            self.send_response(302)
            self.send_header("Location", self.server.cross_url + "/capture")  # type: ignore[attr-defined]
            self.send_header("Set-Cookie", "secret=should-not-cross")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif action == "redirect-same":
            self.send_response(307)
            self.send_header("Location", "/capture")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif action == "capture":
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")
        elif action == "stall":
            self.send_response(200)
            self.send_header("Content-Length", "10")
            self.end_headers()
            self.wfile.write(b"x")
            self.wfile.flush()
            time.sleep(2)
        else:
            self.send_error(404)

    def _serve_range(self) -> None:
        range_header = self.headers.get("Range", "")
        if not range_header.startswith("bytes="):
            self.send_response(200)
            self.send_header("Content-Length", str(len(BODY)))
            self.end_headers()
            self.wfile.write(BODY)
            return
        start, end = range_header[6:].split("-", 1)
        start_i, end_i = int(start), int(end)
        chunk = BODY[start_i : end_i + 1]
        self.send_response(206)
        self.send_header("Content-Range", f"bytes {start_i}-{end_i}/{len(BODY)}")
        self.send_header("Content-Length", str(len(chunk)))
        self.end_headers()
        self.wfile.write(chunk)


@pytest.fixture
def servers():
    ControlledHandler.routes = {}
    ControlledHandler.requests = []
    primary = ThreadingHTTPServer(("127.0.0.1", 0), ControlledHandler)
    secondary = ThreadingHTTPServer(("127.0.0.1", 0), ControlledHandler)
    primary.cross_url = f"http://localhost:{secondary.server_port}"  # type: ignore[attr-defined]
    threads = [threading.Thread(target=server.serve_forever, daemon=True) for server in (primary, secondary)]
    for thread in threads:
        thread.start()
    try:
        yield primary, secondary
    finally:
        for server in (primary, secondary):
            server.shutdown()
            server.server_close()


def url(server: ThreadingHTTPServer, path: str) -> str:
    return f"http://127.0.0.1:{server.server_port}{path}"


def collect() -> tuple[list[tuple[bytes, int]], object]:
    writes: list[tuple[bytes, int]] = []

    def write(data: bytes, offset: int) -> None:
        writes.append((data, offset))

    return writes, write


def test_valid_206_is_streamed_with_identity_and_exact_range(servers) -> None:
    server, _ = servers
    writes, callback = collect()
    result = HttpFetcher().fetch(url(server, "/ok"), offset=2, length=3, expected_size=10, write=callback)
    assert result.status_code == 206
    assert result.range_supported is True
    assert result.bytes_written == 3
    assert b"".join(item[0] for item in writes) == b"234"
    assert ControlledHandler.requests[-1]["range"] == "bytes=2-4"
    assert ControlledHandler.requests[-1]["auth"] == ""


def test_body_byte_observer_reports_streamed_response_bytes(servers) -> None:
    server, _ = servers
    _, callback = collect()
    observed: list[int] = []

    result = HttpFetcher().fetch(
        url(server, "/ok"),
        offset=2,
        length=3,
        expected_size=10,
        write=callback,
        bytes_observer=observed.append,
    )

    assert result.bytes_written == 3
    assert sum(observed) == 3
    assert observed


def test_unknown_size_download_without_length_is_plain_sequential_get(servers) -> None:
    server, _ = servers
    writes, callback = collect()
    result = HttpFetcher().fetch(
        url(server, "/ok"),
        offset=0,
        length=None,
        expected_size=None,
        write=callback,
    )
    assert result.status_code == 200
    assert result.range_supported is False
    assert result.bytes_written == len(BODY)
    assert result.total_size is None
    assert b"".join(item[0] for item in writes) == BODY
    assert ControlledHandler.requests[-1]["range"] == ""


def test_full_200_at_zero_uses_sequential_mode(servers) -> None:
    server, _ = servers
    ControlledHandler.routes["/full"] = "full"
    writes, callback = collect()
    result = HttpFetcher().fetch(url(server, "/full"), offset=0, length=3, expected_size=10, write=callback)
    assert result.status_code == 200
    assert result.range_supported is False
    assert result.bytes_written == 10
    assert b"".join(item[0] for item in writes) == BODY


@pytest.mark.parametrize(("offset", "has_committed_chunks"), [(2, False), (0, True)])
def test_full_200_after_partial_progress_is_rejected_without_writes(
    servers, offset: int, has_committed_chunks: bool
) -> None:
    server, _ = servers
    ControlledHandler.routes["/full"] = "full"
    writes, callback = collect()
    with pytest.raises(DownloaderError) as caught:
        HttpFetcher().fetch(
            url(server, "/full"),
            offset=offset,
            length=3,
            expected_size=10,
            write=callback,
            has_committed_chunks=has_committed_chunks,
        )
    assert caught.value.code == "RANGE_UNSUPPORTED"
    assert writes == []


def test_bad_content_range_and_wrong_bounds_are_consistency_errors_before_write(servers) -> None:
    server, _ = servers
    for path, action in (
        ("/bad", "bad-range"),
        ("/wrong-total", "wrong-total"),
        ("/wrong-end", "wrong-end"),
    ):
        ControlledHandler.routes[path] = action
        writes, callback = collect()
        with pytest.raises(DownloaderError) as caught:
            HttpFetcher().fetch(url(server, path), offset=2, length=3, expected_size=10, write=callback)
        assert caught.value.code == "CONTENT_RANGE_INVALID"
        assert caught.value.exit_code == 6
        assert writes == []


def test_short_response_is_retryable_incomplete_error(servers) -> None:
    server, _ = servers
    ControlledHandler.routes["/short"] = "short"
    writes, callback = collect()
    with pytest.raises(DownloaderError) as caught:
        HttpFetcher().fetch(url(server, "/short"), offset=2, length=5, expected_size=10, write=callback)
    assert caught.value.code in {"INCOMPLETE_RESPONSE", "NETWORK_IO"}
    assert caught.value.retryable is True


def test_416_is_content_range_consistency_error(servers) -> None:
    server, _ = servers
    ControlledHandler.routes["/416"] = "status-416"
    with pytest.raises(DownloaderError) as caught:
        HttpFetcher().fetch(url(server, "/416"), offset=2, length=3, expected_size=10, write=lambda *_: None)
    assert caught.value.code == "CONTENT_RANGE_INVALID"
    assert caught.value.status_code == 416


@pytest.mark.parametrize("status", [401, 403, 404, 429, 500, 503])
def test_http_status_mapping(servers, status: int) -> None:
    server, _ = servers
    path = f"/status-{status}"
    ControlledHandler.routes[path] = f"status-{status}"
    with pytest.raises(DownloaderError) as caught:
        HttpFetcher().fetch(url(server, path), offset=0, length=3, expected_size=10, write=lambda *_: None)
    assert caught.value.status_code == status
    if status in {429, 500, 503}:
        assert caught.value.retryable is True
    if status == 429:
        assert caught.value.retry_after == 7


def test_read_timeout_is_idle_and_retryable(servers) -> None:
    server, _ = servers
    ControlledHandler.routes["/stall"] = "stall"
    timeout = httpx.Timeout(connect=1, read=0.15, write=1, pool=1)
    fetcher = HttpFetcher(timeout=timeout)
    start = time.monotonic()
    with pytest.raises(DownloaderError) as caught:
        fetcher.fetch(url(server, "/stall"), offset=0, length=10, expected_size=10, write=lambda *_: None)
    assert time.monotonic() - start < 1.5
    assert caught.value.code in {"NETWORK_TIMEOUT", "NETWORK_IO"}
    assert caught.value.retryable is True


def test_cross_origin_redirect_strips_auth_and_cookies(servers) -> None:
    server, secondary = servers
    ControlledHandler.routes["/redirect-cross"] = "redirect-cross"
    ControlledHandler.routes["/capture"] = "capture"
    fetcher = HttpFetcher()
    fetcher.fetch(
        url(server, "/redirect-cross"),
        offset=0,
        length=2,
        expected_size=2,
        write=lambda *_: None,
        authorization="Bearer secret-token",
    )
    cross_requests = [item for item in ControlledHandler.requests if item["path"] == "/capture"]
    assert cross_requests[-1]["auth"] == ""
    assert cross_requests[-1]["cookie"] == ""


def test_same_origin_redirect_preserves_authorization_but_not_cookies(servers) -> None:
    server, _ = servers
    ControlledHandler.routes["/redirect-same"] = "redirect-same"
    ControlledHandler.routes["/capture"] = "capture"
    HttpFetcher().fetch(
        url(server, "/redirect-same"),
        offset=0,
        length=2,
        expected_size=2,
        write=lambda *_: None,
        authorization="Bearer secret-token",
    )
    request = [item for item in ControlledHandler.requests if item["path"] == "/capture"][-1]
    assert request["auth"] == "Bearer secret-token"
    assert request["cookie"] == ""


def test_multi_hop_redirect_back_to_original_origin_does_not_restore_auth() -> None:
    seen: list[tuple[str, str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            (
                request.url.host,
                request.headers.get("authorization", ""),
                request.headers.get("cookie", ""),
            )
        )
        if request.url.path == "/start":
            return httpx.Response(
                302,
                headers={"Location": "http://b.test/back", "Set-Cookie": "secret=should-not-stick"},
            )
        if request.url.host == "b.test":
            return httpx.Response(302, headers={"Location": "http://a.test/final"})
        return httpx.Response(200, headers={"Content-Length": "2"}, content=b"ok")

    HttpFetcher(transport=httpx.MockTransport(handler)).fetch(
        "http://a.test/start",
        offset=0,
        length=2,
        expected_size=2,
        write=lambda *_: None,
        authorization="Bearer secret-token",
    )

    assert seen == [
        ("a.test", "Bearer secret-token", ""),
        ("b.test", "", ""),
        ("a.test", "", ""),
    ]


def test_set_cookies_are_not_retained_by_shared_download_client() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("cookie", ""))
        return httpx.Response(
            200,
            headers={"Content-Length": "2", "Set-Cookie": "secret=should-not-stick"},
            content=b"ok",
        )

    fetcher = HttpFetcher(transport=httpx.MockTransport(handler))
    for _ in range(2):
        fetcher.fetch(
            "http://a.test/final",
            offset=0,
            length=2,
            expected_size=2,
            write=lambda *_: None,
        )

    assert seen == ["", ""]
    assert not fetcher._client(None).cookies


def test_retry_policy_exponential_bounds_and_retry_after_date() -> None:
    policy = RetryPolicy(random_value=lambda: 1.0)
    assert policy.delay(0) == 1.0
    assert policy.delay(1) == 2.0
    assert policy.delay(20) == 60.0
    assert policy.delay(1, retry_after=9) == 9
    future = datetime.now(UTC) + timedelta(seconds=30)
    value = email.utils.format_datetime(future, usegmt=True)
    assert 28 <= parse_retry_after(value, now=datetime.now(UTC)) <= 30
    assert parse_retry_after("not-a-date", now=datetime.now(UTC)) is None


@pytest.mark.parametrize("full_response", [False, True])
def test_coordinator_downloads_from_real_local_http_server(
    tmp_path: Path, servers, full_response: bool
) -> None:
    server, _ = servers
    commit = "a" * 40
    request_path = f"/org/model/resolve/{commit}/model.bin"
    if full_response:
        ControlledHandler.routes[request_path] = "full"

    repo = RepoRef("model", "org/model")
    manifest = Manifest(
        repo=repo,
        commit_sha=commit,
        files=(
            ManifestFile(
                "model.bin",
                size=len(BODY),
                sha256=hashlib.sha256(BODY).hexdigest(),
                lfs=True,
            ),
        ),
    )
    state = StateStore.open_or_create(tmp_path / "state.sqlite3", chunk_size=4)
    fetcher = HttpFetcher()
    try:
        task = state.create_or_reuse_task(
            manifest=manifest,
            dest_root=tmp_path / "dest",
            requested_revision="main",
            max_connections=2,
            verify_mode="auto",
            include_patterns=(),
            exclude_patterns=(),
        )
        source = SourceProfile(id="local", resolve_base=url(server, ""))
        sources = SourceManager([source])
        coordinator = DownloadCoordinator(
            state,
            sources,
            fetcher,
            chunk_size=4,
            max_connections=2,
            source_id="local",
            proxy=ProxyResolver("none", system_provider={}),
        )
        files = FileStore(tmp_path / "dest", task.id, chunk_size=4)

        result = coordinator.run(task, files=files)

        assert result.status == "completed"
        assert files.final_path("model.bin").read_bytes() == BODY
        assert sources.total_received_bytes == len(BODY)
        requests = [item for item in ControlledHandler.requests if item["path"].startswith(request_path)]
        assert requests
        if full_response:
            assert len(requests) == 1
            assert requests[0]["range"] == "bytes=0-3"
        else:
            assert {item["range"] for item in requests} == {
                "bytes=0-3",
                "bytes=4-7",
                "bytes=8-9",
            }
    finally:
        fetcher.close()
        state.close()


def test_recovering_source_uses_one_small_get_probe_before_full_chunks(
    tmp_path: Path, servers
) -> None:
    server, _ = servers
    commit = "b" * 40
    request_path = f"/org/model/resolve/{commit}/model.bin"
    repo = RepoRef("model", "org/model")
    manifest = Manifest(
        repo=repo,
        commit_sha=commit,
        files=(
            ManifestFile(
                "model.bin",
                size=len(BODY),
                sha256=hashlib.sha256(BODY).hexdigest(),
                lfs=True,
            ),
        ),
    )
    state = StateStore.open_or_create(tmp_path / "state.sqlite3", chunk_size=4)
    fetcher = HttpFetcher()
    try:
        task = state.create_or_reuse_task(
            manifest=manifest,
            dest_root=tmp_path / "dest",
            requested_revision="main",
            max_connections=2,
            verify_mode="auto",
            include_patterns=(),
            exclude_patterns=(),
        )
        source = SourceProfile(id="local", resolve_base=url(server, ""))
        sources = SourceManager([source])
        coordinator = DownloadCoordinator(
            state,
            sources,
            fetcher,
            chunk_size=4,
            max_connections=2,
            source_id="local",
            proxy=ProxyResolver("none", system_provider={}),
        )
        key = HealthKey("local", "direct")
        sources.health(key).recovery_successes = 0
        sources.health(key).cooldown_until = time.monotonic() - 1

        result = coordinator.run(task, files=FileStore(tmp_path / "dest", task.id, chunk_size=4))

        assert result.status == "completed"
        requests = [item for item in ControlledHandler.requests if item["path"].startswith(request_path)]
        assert requests[0]["range"] == f"bytes=0-{len(BODY) - 1}"
        assert requests[1]["range"] == "bytes=0-3"
        assert sources.total_received_bytes == len(BODY)
        assert sources.health(key).recovery_successes is None
    finally:
        fetcher.close()
        state.close()


def _two_source_failure_setup(tmp_path: Path, servers):
    primary, secondary = servers
    commit = "c" * 40
    request_path = f"/org/model/resolve/{commit}/model.bin"
    manifest = Manifest(
        repo=RepoRef("model", "org/model"),
        commit_sha=commit,
        files=(
            ManifestFile(
                "model.bin",
                size=len(BODY),
                sha256=hashlib.sha256(BODY).hexdigest(),
                lfs=True,
            ),
        ),
    )
    state = StateStore.open_or_create(tmp_path / "state.sqlite3", chunk_size=4)
    task = state.create_or_reuse_task(
        manifest=manifest,
        dest_root=tmp_path / "dest",
        requested_revision="main",
        max_connections=2,
        verify_mode="auto",
        include_patterns=(),
        exclude_patterns=(),
    )
    fetcher = HttpFetcher()
    files = FileStore(tmp_path / "dest", task.id, chunk_size=4)
    profiles = [
        SourceProfile(id="a", resolve_base=url(primary, "/a"), priority=0),
        SourceProfile(id="b", resolve_base=url(secondary, "/b"), priority=10),
    ]
    paths = (f"/a{request_path}", f"/b{request_path}")
    return state, fetcher, task, files, profiles, paths


def _failure_coordinator(
    state: StateStore,
    fetcher: HttpFetcher,
    profiles: list[SourceProfile],
    *,
    source_id: str = "auto",
    token: str | None = None,
) -> DownloadCoordinator:
    return DownloadCoordinator(
        state,
        SourceManager(profiles, token=token),
        fetcher,
        chunk_size=4,
        max_connections=2,
        source_id=source_id,
        proxy=ProxyResolver("none", system_provider={}),
    )


def test_real_http_404_fails_over_and_explicit_source_can_be_changed_on_resume(
    tmp_path: Path, servers
) -> None:
    state, fetcher, task, files, profiles, paths = _two_source_failure_setup(tmp_path, servers)
    path_a, path_b = paths
    ControlledHandler.routes[path_a] = "status-404"
    ControlledHandler.routes[path_b] = "ok"
    try:
        with pytest.raises(DownloaderError) as caught:
            _failure_coordinator(state, fetcher, profiles, source_id="a").run(task, files=files)
        assert caught.value.code == "FILE_NOT_FOUND"
        assert caught.value.exit_code == 6
        assert any(item["path"] == path_a for item in ControlledHandler.requests)
        assert not any(item["path"] == path_b for item in ControlledHandler.requests)

        resumed = _failure_coordinator(state, fetcher, profiles, source_id="b").run(task, files=files)
        assert resumed.status == "completed"
        assert files.final_path("model.bin").read_bytes() == BODY
        assert any(item["path"] == path_b for item in ControlledHandler.requests)
    finally:
        fetcher.close()
        state.close()


def test_real_http_all_sources_404_is_terminal_and_does_not_publish(
    tmp_path: Path, servers
) -> None:
    state, fetcher, task, files, profiles, paths = _two_source_failure_setup(tmp_path, servers)
    for path in paths:
        ControlledHandler.routes[path] = "status-404"
    try:
        with pytest.raises(DownloaderError) as caught:
            _failure_coordinator(state, fetcher, profiles).run(task, files=files)
        assert caught.value.code == "FILE_NOT_FOUND"
        assert caught.value.exit_code == 6
        assert not files.final_path("model.bin").exists()
        latest = state.get_task(task.id)
        assert latest is not None
        assert latest.status == "failed_terminal"
    finally:
        fetcher.close()
        state.close()


@pytest.mark.parametrize("status", [401, 403])
def test_real_http_anonymous_auth_failure_fails_over_without_token(
    tmp_path: Path, servers, status: int
) -> None:
    state, fetcher, task, files, profiles, paths = _two_source_failure_setup(tmp_path, servers)
    path_a, path_b = paths
    ControlledHandler.routes[path_a] = f"status-{status}"
    ControlledHandler.routes[path_b] = "ok"
    try:
        result = _failure_coordinator(state, fetcher, profiles, token="secret-token").run(
            task, files=files
        )
        assert result.status == "completed"
        requests_a = [item for item in ControlledHandler.requests if item["path"] == path_a]
        assert requests_a
        assert all(item["auth"] == "" for item in requests_a)
        assert any(item["path"] == path_b for item in ControlledHandler.requests)
        assert files.final_path("model.bin").read_bytes() == BODY
    finally:
        fetcher.close()
        state.close()


def test_real_http_all_anonymous_auth_failures_are_source_unavailable(
    tmp_path: Path, servers
) -> None:
    state, fetcher, task, files, profiles, paths = _two_source_failure_setup(tmp_path, servers)
    for path in paths:
        ControlledHandler.routes[path] = "status-401"
    try:
        with pytest.raises(DownloaderError) as caught:
            _failure_coordinator(state, fetcher, profiles).run(task, files=files)
        assert caught.value.code == "ALL_SOURCES_UNAVAILABLE"
        assert caught.value.exit_code == 5
        assert not files.final_path("model.bin").exists()
        latest = state.get_task(task.id)
        assert latest is not None
        assert latest.status == "failed_recoverable"
    finally:
        fetcher.close()
        state.close()


@pytest.mark.parametrize("status", [401, 403])
def test_real_http_official_auth_failure_is_fatal(tmp_path: Path, servers, status: int) -> None:
    state, fetcher, task, files, _, paths = _two_source_failure_setup(tmp_path, servers)
    path_a, _ = paths
    ControlledHandler.routes[path_a] = f"status-{status}"
    official = SourceProfile(
        id="official",
        resolve_base=url(servers[0], "/a"),
        kind="official",
        priority=0,
    )
    try:
        with pytest.raises(DownloaderError) as caught:
            _failure_coordinator(
                state, fetcher, [official], source_id="official", token="secret-token"
            ).run(task, files=files)
        expected = "AUTH_REQUIRED" if status == 401 else "AUTH_FORBIDDEN"
        assert caught.value.code == expected
        assert caught.value.exit_code == 3
        requests_a = [item for item in ControlledHandler.requests if item["path"] == path_a]
        assert requests_a
        assert all(item["auth"] == "Bearer secret-token" for item in requests_a)
        latest = state.get_task(task.id)
        assert latest is not None
        assert latest.status == "failed_terminal"
    finally:
        fetcher.close()
        state.close()
