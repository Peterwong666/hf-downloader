from __future__ import annotations

from typing import Any

from hf_server_stub import metadata_server
from huggingface_hub import HfApi

from hf_downloader.metadata import MetadataService
from hf_downloader.models import RepoRef, SourceProfile
from hf_downloader.sources import SourceManager, token_for

SHA = "d" * 40


def profile(source_id: str, **overrides: Any) -> SourceProfile:
    values = {"id": source_id, "resolve_base": f"https://{source_id}.example.com"}
    values.update(overrides)
    return SourceProfile(**values)


def test_token_policy_only_allows_official_and_explicitly_trusted_custom_sources() -> None:
    official = profile("official", kind="official")
    trusted = profile("trusted", explicit_trusted=True)
    anonymous = profile("mirror", explicit_trusted=False)
    public = profile("public", kind="public_mirror", explicit_trusted=True)

    assert token_for(official, "hf_secret") == "hf_secret"
    assert token_for(trusted, "hf_secret") == "hf_secret"
    assert token_for(anonymous, "hf_secret") is None
    assert token_for(public, "hf_secret") is None


def test_manager_uses_injected_hub_token_only_for_trusted_sources() -> None:
    provider_calls = 0

    def token_provider() -> str | None:
        nonlocal provider_calls
        provider_calls += 1
        return "hf_from_hub"

    manager = SourceManager(
        [profile("official", kind="official"), profile("mirror")],
        token_provider=token_provider,
    )
    assert manager.token_for("mirror") is None
    assert provider_calls == 0
    assert manager.token_for("official") == "hf_from_hub"
    assert provider_calls == 1


def test_metadata_service_for_source_uses_its_endpoint_identity_and_token_policy() -> None:
    class Api:
        def __init__(self) -> None:
            self.kwargs: dict[str, Any] = {}

        def model_info(self, repo_id: str, **kwargs: Any) -> Any:
            self.kwargs = kwargs
            return type("Info", (), {"sha": SHA, "siblings": []})()

    api = Api()
    source = profile(
        "company",
        resolve_base="https://download.example.com",
        metadata_base="https://metadata.example.com",
    )
    service = MetadataService.for_source(source, api=api)
    service.resolve(RepoRef("model", "org/model"), token="hf_secret")

    assert service.endpoint == "https://metadata.example.com"
    assert service.metadata_source == "company"
    assert api.kwargs["token"] is False


def test_metadata_service_hf_endpoint_environment_is_anonymous_by_default() -> None:
    class Api:
        def __init__(self) -> None:
            self.kwargs: dict[str, Any] = {}

        def model_info(self, repo_id: str, **kwargs: Any) -> Any:
            self.kwargs = kwargs
            return type("Info", (), {"sha": SHA, "siblings": []})()

    api = Api()
    service = MetadataService(api, environ={"HF_ENDPOINT": "https://hf-mirror.example.com"})
    manifest = service.resolve(RepoRef("model", "org/model"), token="hf_secret")
    assert api.kwargs["token"] is False
    assert manifest.metadata_source == "hf-endpoint"


def test_metadata_service_for_untrusted_endpoint_forces_anonymous_hub_calls() -> None:
    class Api:
        def __init__(self) -> None:
            self.kwargs: dict[str, Any] = {}

        def model_info(self, repo_id: str, **kwargs: Any) -> Any:
            self.kwargs = kwargs
            return type("Info", (), {"sha": SHA, "siblings": []})()

    api = Api()
    service = MetadataService(api, endpoint="https://hf-mirror.example.com")
    service.resolve(RepoRef("model", "org/model"), token="hf_secret")
    assert api.kwargs["token"] is False


def test_metadata_service_allows_token_when_explicitly_marked_trusted() -> None:
    class Api:
        def __init__(self) -> None:
            self.kwargs: dict[str, Any] = {}

        def model_info(self, repo_id: str, **kwargs: Any) -> Any:
            self.kwargs = kwargs
            return type("Info", (), {"sha": SHA, "siblings": []})()

    api = Api()
    service = MetadataService(api, endpoint="https://hf.example.com", allow_token=True)
    service.resolve(RepoRef("model", "org/model"), token="hf_secret")
    assert api.kwargs["token"] == "hf_secret"


def test_real_public_metadata_request_has_no_authorization_or_cookie() -> None:
    payload = {"id": "org/model", "sha": SHA, "siblings": []}
    with metadata_server(payload) as (endpoint, requests):
        api = HfApi(endpoint=endpoint)
        service = MetadataService(api, allow_token=False, timeout=5)
        service.resolve(RepoRef("model", "org/model"), token="hf_secret")

    headers = requests[0]["headers"]
    assert "authorization" not in headers
    assert "cookie" not in headers


def test_real_official_metadata_request_receives_bearer_token() -> None:
    payload = {"id": "org/model", "sha": SHA, "siblings": []}
    with metadata_server(payload) as (endpoint, requests):
        api = HfApi(endpoint=endpoint)
        service = MetadataService(api, allow_token=True, timeout=5)
        service.resolve(RepoRef("model", "org/model"), token="hf_secret")

    assert requests[0]["headers"].get("authorization") == "Bearer hf_secret"
