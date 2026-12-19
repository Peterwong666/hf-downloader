from __future__ import annotations

import os
import sys
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .errors import DownloaderError, ErrorCategory, ExitCode

SystemProxyProvider = Callable[[], Mapping[str, str]]

_DEFAULT_PORTS = {
    "http": 80,
    "https": 443,
    "socks4": 1080,
    "socks5": 1080,
    "socks5h": 1080,
}


@dataclass(frozen=True, slots=True)
class ProxyRoute:
    url: str | None = field(repr=False)
    key: str

    @property
    def redacted_url(self) -> str:
        return self.key

    def __str__(self) -> str:
        return self.redacted_url


def _invalid_proxy() -> DownloaderError:
    return DownloaderError(
        "INVALID_PROXY_CONFIG",
        "proxy URL must use a supported scheme and include a host",
        category=ErrorCategory.USAGE,
        exit_code=ExitCode.USAGE,
    )


def _proxy_parts(proxy_url: str) -> tuple[str, str, int]:
    if not isinstance(proxy_url, str):
        raise _invalid_proxy()
    try:
        parsed = urlsplit(proxy_url.strip())
        scheme = parsed.scheme.lower()
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        raise _invalid_proxy() from None
    if scheme not in _DEFAULT_PORTS or not host:
        raise _invalid_proxy()
    return scheme, host.casefold(), port or _DEFAULT_PORTS[scheme]


def _proxy_key(proxy_url: str) -> str:
    scheme, host, port = _proxy_parts(proxy_url)
    if ":" in host:
        host = f"[{host}]"
    return f"{scheme}://{host}:{port}"


def redact_proxy_url(proxy_url: str) -> str:
    try:
        return _proxy_key(proxy_url)
    except DownloaderError:
        return "invalid-proxy-url"


def _route(proxy_url: str) -> ProxyRoute:
    _proxy_parts(proxy_url)
    return ProxyRoute(url=proxy_url, key=_proxy_key(proxy_url))


def _direct() -> ProxyRoute:
    return ProxyRoute(url=None, key="direct")


def _effective_port(parsed) -> int | None:
    try:
        if parsed.port is not None:
            return parsed.port
    except ValueError:
        return None
    return _DEFAULT_PORTS.get(parsed.scheme.lower())


def should_bypass_proxy(target_url: str, no_proxy: str | None) -> bool:
    if not no_proxy:
        return False
    try:
        target = urlsplit(target_url)
        target_host = (target.hostname or "").casefold()
        target_port = _effective_port(target)
    except ValueError:
        return False
    if not target_host:
        return False

    for raw_entry in no_proxy.split(","):
        entry = raw_entry.strip().casefold()
        if not entry:
            continue
        if entry == "*":
            return True
        try:
            pattern = urlsplit("//" + entry)
            pattern_host = (pattern.hostname or "").lstrip("*.")
            pattern_port = pattern.port
        except ValueError:
            continue
        if not pattern_host:
            continue
        if pattern_port is not None and pattern_port != target_port:
            continue
        if target_host == pattern_host or target_host.endswith("." + pattern_host):
            return True
    return False


def _mapping_value(mapping: Mapping[str, str], *keys: str) -> str | None:
    lowered = {str(key).lower(): value for key, value in mapping.items()}
    for key in keys:
        value = lowered.get(key.lower())
        if value:
            return value
    return None


class ProxyResolver:
    def __init__(
        self,
        explicit: str | None = None,
        *,
        environ: Mapping[str, str] | None = None,
        system_provider: SystemProxyProvider | Mapping[str, str] | None = None,
        platform_name: str | None = None,
    ) -> None:
        self.explicit = explicit
        self.environ = os.environ if environ is None else environ
        self._system_provider = system_provider
        self.platform_name = sys.platform if platform_name is None else platform_name

    def resolve(self, target_url: str) -> ProxyRoute:
        mode = "auto" if self.explicit is None else self.explicit.strip().lower()
        if mode == "none":
            return _direct()
        if mode not in ("auto", "system"):
            return _route(self.explicit or "")

        if mode == "auto":
            env_no_proxy = ",".join(
                value for value in (self.environ.get("NO_PROXY"), self.environ.get("no_proxy")) if value
            )
            if should_bypass_proxy(target_url, env_no_proxy):
                return _direct()
            env_proxy = self._environment_proxy(target_url)
            if env_proxy:
                return _route(env_proxy)

        system = self._system_mapping()
        system_no_proxy = _mapping_value(system, "no", "no_proxy")
        if should_bypass_proxy(target_url, system_no_proxy):
            return _direct()
        system_proxy = self._system_proxy(target_url, system)
        return _route(system_proxy) if system_proxy else _direct()

    def _environment_proxy(self, target_url: str) -> str | None:
        scheme = urlsplit(target_url).scheme.lower()
        if scheme == "https":
            specific = _mapping_value(self.environ, "HTTPS_PROXY", "https_proxy")
        elif scheme == "http":
            specific = _mapping_value(self.environ, "HTTP_PROXY", "http_proxy")
        else:
            specific = None
        return specific or _mapping_value(self.environ, "ALL_PROXY", "all_proxy")

    def _system_proxy(self, target_url: str, system: Mapping[str, str]) -> str | None:
        scheme = urlsplit(target_url).scheme.lower()
        if scheme == "https":
            specific = _mapping_value(system, "https", "https_proxy")
        elif scheme == "http":
            specific = _mapping_value(system, "http", "http_proxy")
        else:
            specific = None
        return specific or _mapping_value(system, "all", "all_proxy")

    def _system_mapping(self) -> Mapping[str, str]:
        provider = self._system_provider
        if isinstance(provider, Mapping):
            return provider
        if provider is not None:
            return provider()
        if self.platform_name == "darwin":
            discover = getattr(urllib.request, "getproxies_macosx_sysconf", None)
        elif self.platform_name in ("win32", "cygwin"):
            discover = getattr(urllib.request, "getproxies_registry", None)
        else:
            return {}
        if discover is None:
            return {}
        return discover()
