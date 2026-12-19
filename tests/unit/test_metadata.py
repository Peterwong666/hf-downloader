from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from hf_server_stub import metadata_server
from huggingface_hub import HfApi

from hf_downloader.errors import DownloaderError, ErrorCategory, ExitCode
from hf_downloader.metadata import MetadataService
from hf_downloader.models import RepoRef
from hf_downloader.proxy import ProxyResolver

SHA = "a" * 40


class FakeHfApi:
    def __init__(self, info: Any = None, error: Exception | None = None) -> None:
        self.info = info
        self.error = error
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def model_info(self, repo_id: str, **kwargs: Any) -> Any:
        return self._call("model", repo_id, kwargs)

    def dataset_info(self, repo_id: str, **kwargs: Any) -> Any:
        return self._call("dataset", repo_id, kwargs)

    def _call(self, kind: str, repo_id: str, kwargs: dict[str, Any]) -> Any:
        self.calls.append((kind, repo_id, kwargs))
        if self.error:
            raise self.error
        return self.info


class FakeHttpError(Exception):
    def __init__(self, status_code: int, request_id: str | None = None) -> None:
        super().__init__("sensitive https://user:secret@example.invalid/api?token=hf_secret")
        headers = {"x-request-id": request_id} if request_id else {}
        self.status_code = status_code
        self.response = SimpleNamespace(status_code=status_code, headers=headers)


class GatedRepoError(FakeHttpError):
    pass


def info_with_siblings(siblings: list[Any], sha: str = SHA) -> SimpleNamespace:
    return SimpleNamespace(sha=sha, siblings=siblings)


def test_model_metadata_requests_files_and_pins_lfs_digests() -> None:
    api = FakeHfApi(
        info_with_siblings(
            [
                SimpleNamespace(
                    rfilename="model.safetensors",
                    size=123,
                    blob_id="pointer-blob-id",
                    lfs=SimpleNamespace(sha256="B" * 64),
                ),
                SimpleNamespace(rfilename="README.md", size=4, blob_id="git-blob", lfs=None),
            ]
        )
    )
    service = MetadataService(api, timeout=3)

    manifest = service.resolve(RepoRef("model", "Org/Model"), "main", token="hf_secret")

    assert manifest.commit_sha == SHA
    assert manifest.metadata_source == "official"
    assert [item.path for item in manifest.files] == ["README.md", "model.safetensors"]
    lfs = manifest.files[1]
    assert lfs.size == 123
    assert lfs.blob_id == "pointer-blob-id"
    assert lfs.sha256 == "b" * 64
    assert lfs.lfs is True
    assert lfs.expected_checksum == "b" * 64
    assert manifest.files[0].expected_checksum == "git-blob"
    assert manifest.bytes_total == 127
    assert api.calls == [
        (
            "model",
            "Org/Model",
            {"revision": "main", "files_metadata": True, "token": "hf_secret", "timeout": 3},
        )
    ]


def test_dataset_metadata_uses_dataset_info() -> None:
    api = FakeHfApi(info_with_siblings([]))
    manifest = MetadataService(api).resolve(RepoRef("dataset", "Org/Data"))

    assert manifest.files == ()
    assert manifest.bytes_total == 0
    assert api.calls[0][0] == "dataset"
    assert api.calls[0][1] == "Org/Data"
    assert api.calls[0][2]["files_metadata"] is True


def test_missing_commit_is_invalid_metadata() -> None:
    api = FakeHfApi(SimpleNamespace(sha=None, siblings=[]))
    with pytest.raises(DownloaderError) as caught:
        MetadataService(api).resolve(RepoRef("model", "org/model"))
    assert caught.value.code == "METADATA_UNAVAILABLE"
    assert caught.value.status_code is None


def test_duplicate_sibling_paths_are_rejected_with_stable_error() -> None:
    sibling = SimpleNamespace(rfilename="a", size=1, blob_id=None, lfs=None)
    api = FakeHfApi(info_with_siblings([sibling, sibling]))
    with pytest.raises(DownloaderError) as caught:
        MetadataService(api).resolve(RepoRef("model", "org/model"))
    assert caught.value.code == "METADATA_UNAVAILABLE"


@pytest.mark.parametrize(
    ("error", "code", "category", "exit_code", "status", "request_id"),
    [
        (FakeHttpError(401, "req-1"), "AUTH_REQUIRED", ErrorCategory.AUTH, ExitCode.AUTH, 401, "req-1"),
        (FakeHttpError(403, "req-2"), "AUTH_FORBIDDEN", ErrorCategory.AUTH, ExitCode.AUTH, 403, "req-2"),
        (GatedRepoError(403, "req-3"), "LICENSE_REQUIRED", ErrorCategory.AUTH, ExitCode.AUTH, 403, "req-3"),
        (FakeHttpError(404, "req-4"), "REPO_NOT_FOUND", ErrorCategory.AUTH, ExitCode.AUTH, 404, "req-4"),
        (FakeHttpError(503, "req-5"), "METADATA_UNAVAILABLE", ErrorCategory.NETWORK, ExitCode.NETWORK, 503, "req-5"),
        (TimeoutError("https://example.invalid/?token=hf_secret"), "METADATA_UNAVAILABLE", ErrorCategory.NETWORK, 5, None, None),
    ],
)
def test_metadata_errors_are_mapped_and_sanitized(
    error: Exception,
    code: str,
    category: ErrorCategory,
    exit_code: int,
    status: int | None,
    request_id: str | None,
) -> None:
    api = FakeHfApi(error=error)
    with pytest.raises(DownloaderError) as caught:
        MetadataService(api).resolve(RepoRef("model", "org/model"), token="hf_secret")

    mapped = caught.value
    assert mapped.code == code
    assert mapped.category == category
    assert mapped.exit_code == exit_code
    assert mapped.status_code == status
    assert "hf_secret" not in str(mapped)
    assert "https://" not in str(mapped)
    assert "example.invalid" not in str(mapped)
    assert "hf_secret" not in repr(mapped.to_dict())
    assert mapped.request_id == request_id


@pytest.mark.parametrize(
    ("error", "token", "fragment"),
    [
        (FakeHttpError(401), None, "not logged in"),
        (FakeHttpError(401), "hf_secret", "token is invalid or expired"),
        (GatedRepoError(403), None, "license terms"),
        (FakeHttpError(403), "hf_secret", "read permission"),
        (FakeHttpError(404), None, "private"),
    ],
)
def test_auth_errors_explain_the_specific_access_problem(
    error: Exception, token: str | None, fragment: str
) -> None:
    api = FakeHfApi(error=error)
    with pytest.raises(DownloaderError) as caught:
        MetadataService(api).resolve(RepoRef("model", "org/model"), token=token)

    assert fragment in caught.value.message.lower()


def test_real_huggingface_hub_parses_local_metadata_response() -> None:
    payload = {
        "id": "org/model",
        "sha": SHA,
        "siblings": [
            {
                "rfilename": "weights.bin",
                "size": 42,
                "blobId": "pointer",
                "lfs": {"sha256": "c" * 64, "size": 42, "pointerSize": 130},
            }
        ],
    }
    with metadata_server(payload) as (endpoint, requests):
        api = HfApi(endpoint=endpoint)
        manifest = MetadataService(api, timeout=5).resolve(RepoRef("model", "org/model"), revision="dev")

    assert manifest.commit_sha == SHA
    assert manifest.files[0].path == "weights.bin"
    assert manifest.files[0].size == 42
    assert manifest.files[0].lfs is True
    assert manifest.files[0].sha256 == "c" * 64
    assert "blobs=true" in requests[0]["path"].lower()
    assert "/revision/dev" in requests[0]["path"]


def test_real_huggingface_hub_metadata_uses_explicit_proxy_resolver() -> None:
    payload = {"id": "org/model", "sha": SHA, "siblings": []}
    with metadata_server(payload) as (proxy_endpoint, requests):
        resolver = ProxyResolver(explicit=proxy_endpoint, environ={}, system_provider={})
        service = MetadataService(
            endpoint="http://metadata.invalid",
            timeout=5,
            proxy_resolver=resolver,
        )
        manifest = service.resolve(RepoRef("model", "org/model"))

    assert manifest.commit_sha == SHA
    assert requests


@pytest.mark.parametrize("mode", ["none", "auto_no_proxy"])
def test_real_huggingface_hub_metadata_direct_proxy_bypass(mode: str) -> None:
    payload = {"id": "org/model", "sha": SHA, "siblings": []}
    environ = {
        "HTTP_PROXY": "http://127.0.0.1:9",
        "HTTPS_PROXY": "http://127.0.0.1:9",
        "ALL_PROXY": "http://127.0.0.1:9",
    }
    if mode == "auto_no_proxy":
        environ["NO_PROXY"] = "127.0.0.1"
    with metadata_server(payload) as (endpoint, requests):
        resolver = ProxyResolver(
            explicit="none" if mode == "none" else None,
            environ=environ,
            system_provider={"http": "http://127.0.0.1:9"},
        )
        service = MetadataService(endpoint=endpoint, timeout=5, proxy_resolver=resolver)
        manifest = service.resolve(RepoRef("model", "org/model"))

    assert manifest.commit_sha == SHA
    assert requests[0]["path"].startswith("/api/models/")


def test_real_huggingface_hub_metadata_uses_system_proxy() -> None:
    payload = {"id": "org/model", "sha": SHA, "siblings": []}
    with metadata_server(payload) as (proxy_endpoint, requests):
        resolver = ProxyResolver(
            explicit="system",
            environ={"HTTP_PROXY": "http://127.0.0.1:9"},
            system_provider={"http": proxy_endpoint},
        )
        service = MetadataService(
            endpoint="http://metadata.invalid",
            timeout=5,
            proxy_resolver=resolver,
        )
        manifest = service.resolve(RepoRef("model", "org/model"))

    assert manifest.commit_sha == SHA
    assert requests[0]["path"].startswith("http://metadata.invalid/")
    assert requests[0]["path"].startswith("http://metadata.invalid/")
