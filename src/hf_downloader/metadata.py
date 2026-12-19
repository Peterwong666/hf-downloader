from __future__ import annotations

import importlib
import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, nullcontext
from typing import Any

from huggingface_hub import HfApi

from .errors import DownloaderError, ErrorCategory, ExitCode
from .models import Manifest, ManifestFile, RepoRef, SourceProfile
from .proxy import ProxyResolver
from .sources import DEFAULT_HF_ENDPOINT, token_for

_REQUEST_ID_HEADERS = {"x-request-id", "x-requestid", "x-amzn-requestid"}


def _field(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, Mapping):
        return value.get(name, default)
    return getattr(value, name, default)


def _response(exc: Exception) -> Any:
    return getattr(exc, "response", None)


def _status_code(exc: Exception) -> int | None:
    value = getattr(exc, "status_code", None)
    if value is None:
        value = getattr(_response(exc), "status_code", None)
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _request_id(exc: Exception) -> str | None:
    headers = getattr(_response(exc), "headers", None)
    if headers is None:
        return None
    try:
        items = headers.items()
    except AttributeError:
        return None
    for key, value in items:
        if str(key).lower() in _REQUEST_ID_HEADERS and value:
            return str(value)
    return None


def _error_class_names(exc: Exception) -> set[str]:
    return {cls.__name__ for cls in type(exc).__mro__}


def _is_gated(exc: Exception) -> bool:
    if "GatedRepoError" in _error_class_names(exc):
        return True
    headers = getattr(_response(exc), "headers", None)
    if headers is None:
        return False
    try:
        for key, value in headers.items():
            if str(key).lower() == "x-error-code" and "gated" in str(value).lower():
                return True
    except AttributeError:
        return False
    return False


def _mapped_error(exc: Exception, *, token_present: bool = False) -> DownloaderError:
    if isinstance(exc, DownloaderError):
        return exc
    status = _status_code(exc)
    request_id = _request_id(exc)
    names = _error_class_names(exc)

    if status in {401, 403} and _is_gated(exc):
        return DownloaderError(
            "LICENSE_REQUIRED",
            "repository access requires accepting its license terms and being granted access",
            category=ErrorCategory.AUTH,
            exit_code=ExitCode.AUTH,
            status_code=status,
            request_id=request_id,
            hint="accept the repository terms and ensure the authenticated account is approved",
        )
    if status == 401:
        if token_present:
            message = "the supplied token is invalid or expired"
            hint = "replace the token or run auth login again with read access"
        else:
            message = "not logged in; this repository requires authentication"
            hint = "run auth login or set HF_TOKEN, then verify repository access"
        return DownloaderError(
            "AUTH_REQUIRED",
            message,
            category=ErrorCategory.AUTH,
            exit_code=ExitCode.AUTH,
            status_code=status,
            request_id=request_id,
            hint=hint,
        )
    if status == 403:
        if token_present:
            message = "the authenticated identity does not have read permission for this repository"
        else:
            message = "access denied; not logged in or the account lacks read permission"
        return DownloaderError(
            "AUTH_FORBIDDEN",
            message,
            category=ErrorCategory.AUTH,
            exit_code=ExitCode.AUTH,
            status_code=status,
            request_id=request_id,
            hint="check token permissions and repository membership",
        )
    if status == 404 or "RepositoryNotFoundError" in names or "RevisionNotFoundError" in names:
        return DownloaderError(
            "REPO_NOT_FOUND",
            "repository or revision was not found, or the repository is private",
            category=ErrorCategory.AUTH,
            exit_code=ExitCode.AUTH,
            status_code=status,
            request_id=request_id,
            hint="check the repository id and revision, and verify access if it is private",
        )

    retryable = status in (408, 429) or (status is not None and status >= 500)
    if status is None and any("Timeout" in name or "Network" in name for name in names):
        retryable = True
    if status is None and isinstance(exc, (TimeoutError, ConnectionError)):
        retryable = True
    return DownloaderError(
        "METADATA_UNAVAILABLE",
        "repository metadata is temporarily unavailable or could not be parsed",
        category=ErrorCategory.NETWORK,
        exit_code=ExitCode.NETWORK,
        retryable=retryable,
        status_code=status,
        request_id=request_id,
        hint="retry later; if the problem persists, check endpoint and network connectivity",
    )


def _size(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("invalid sibling size")
    return int(value)


def _manifest_file(sibling: Any) -> ManifestFile:
    path = _field(sibling, "rfilename")
    if not isinstance(path, str) or not path:
        raise ValueError("sibling is missing rfilename")
    raw_lfs = _field(sibling, "lfs")
    is_lfs = raw_lfs is not None and raw_lfs is not False
    lfs_sha = _field(raw_lfs, "sha256") if is_lfs else None
    if lfs_sha is not None and not isinstance(lfs_sha, str):
        raise ValueError("invalid LFS sha256")
    blob_id = _field(sibling, "blob_id")
    if blob_id is None:
        blob_id = _field(sibling, "blobId")
    return ManifestFile(
        path=path,
        size=_size(_field(sibling, "size")),
        blob_id=blob_id if isinstance(blob_id, str) else None,
        sha256=lfs_sha.lower() if isinstance(lfs_sha, str) and lfs_sha else None,
        lfs=is_lfs,
    )


@contextmanager
def _configured_hub_client(resolver: ProxyResolver, target_url: str) -> Iterator[None]:
    route = resolver.resolve(target_url)
    hub_http = importlib.import_module("huggingface_hub.utils._http")
    set_client_factory = getattr(hub_http, "set_client_factory", None)
    if set_client_factory is not None:
        default_factory = getattr(hub_http, "default_client_factory", None)
        factory_globals = getattr(default_factory, "__globals__", {})
        http_module = factory_globals.get("httpx2") or factory_globals.get("httpx")
        if http_module is None:
            http_module = importlib.import_module("httpx")
        previous_factory = getattr(hub_http, "_GLOBAL_CLIENT_FACTORY", default_factory)
        request_hook = getattr(hub_http, "hf_request_event_hook", None)

        def client_factory() -> Any:
            kwargs: dict[str, Any] = {
                "proxy": route.url,
                "trust_env": False,
                "follow_redirects": True,
                "timeout": None,
            }
            if request_hook is not None:
                kwargs["event_hooks"] = {"request": [request_hook]}
            return http_module.Client(**kwargs)

        set_client_factory(client_factory)
        try:
            yield
        finally:
            if previous_factory is not None:
                set_client_factory(previous_factory)
        return

    configure_backend = getattr(hub_http, "configure_http_backend", None)
    if configure_backend is None:
        raise RuntimeError("installed huggingface_hub has no HTTP backend configuration hook")
    previous_factory = getattr(hub_http, "_BACKEND_FACTORY", None)

    def session_factory() -> Any:
        requests = importlib.import_module("requests")
        session = requests.Session()
        session.trust_env = False
        if route.url is not None:
            session.proxies.update({"http": route.url, "https": route.url})
        return session

    configure_backend(session_factory)
    try:
        yield
    finally:
        if previous_factory is not None:
            configure_backend(previous_factory)


class MetadataService:
    def __init__(
        self,
        api: Any | None = None,
        *,
        timeout: float | None = 10.0,
        endpoint: str | None = None,
        environ: Mapping[str, str] | None = None,
        allow_token: bool | None = None,
        metadata_source: str | None = None,
        proxy_resolver: ProxyResolver | None = None,
    ) -> None:
        env = os.environ if environ is None else environ
        resolved_endpoint = endpoint if endpoint is not None else env.get("HF_ENDPOINT")
        is_default = not resolved_endpoint or resolved_endpoint.rstrip("/") == DEFAULT_HF_ENDPOINT
        if allow_token is None:
            allow_token = is_default
        self.endpoint = resolved_endpoint
        self.allow_token = allow_token
        self.timeout = timeout
        self.metadata_source = metadata_source or ("official" if is_default else "hf-endpoint")
        self.proxy_resolver = proxy_resolver if api is None else None
        if api is not None:
            self.api = api
        elif resolved_endpoint:
            self.api = HfApi(endpoint=resolved_endpoint)
        else:
            self.api = HfApi()

    @classmethod
    def for_source(
        cls,
        source: SourceProfile,
        *,
        api: Any | None = None,
        timeout: float | None = 10.0,
    ) -> MetadataService:
        return cls(
            api,
            timeout=timeout,
            endpoint=source.metadata_base or source.resolve_base,
            allow_token=token_for(source, "token-allowed") is not None,
            metadata_source=source.id,
        )

    def resolve(
        self,
        repo: RepoRef,
        revision: str | None = None,
        *,
        token: str | None = None,
    ) -> Manifest:
        method = self.api.model_info if repo.repo_type == "model" else self.api.dataset_info
        kwargs: dict[str, Any] = {
            "revision": revision,
            "files_metadata": True,
            "token": token if self.allow_token else False,
        }
        if self.timeout is not None:
            kwargs["timeout"] = self.timeout
        target_url = self.endpoint or DEFAULT_HF_ENDPOINT
        http_context = (
            _configured_hub_client(self.proxy_resolver, target_url)
            if self.proxy_resolver is not None
            else nullcontext()
        )
        try:
            with http_context:
                info = method(repo.repo_id, **kwargs)
        except Exception as exc:
            raise _mapped_error(exc, token_present=bool(token and self.allow_token)) from None

        try:
            commit_sha = _field(info, "sha") or _field(info, "commit_sha")
            if not isinstance(commit_sha, str) or not commit_sha:
                raise ValueError("metadata response has no commit sha")
            raw_siblings = _field(info, "siblings", []) or []
            files = sorted((_manifest_file(sibling) for sibling in raw_siblings), key=lambda item: item.path)
            return Manifest(
                repo=repo,
                commit_sha=commit_sha,
                files=tuple(files),
                metadata_source=self.metadata_source,
            )
        except (TypeError, ValueError):
            raise DownloaderError(
                "METADATA_UNAVAILABLE",
                "repository metadata response was incomplete or inconsistent",
                category=ErrorCategory.NETWORK,
                exit_code=ExitCode.NETWORK,
                retryable=False,
            ) from None
