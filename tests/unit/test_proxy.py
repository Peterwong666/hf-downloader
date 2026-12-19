from __future__ import annotations

from collections.abc import Mapping

import pytest

from hf_downloader.errors import DownloaderError
from hf_downloader.proxy import ProxyResolver, redact_proxy_url

TARGET_HTTPS = "https://huggingface.co/org/model/resolve/main/model.bin"
TARGET_HTTP = "http://hf.example.com/org/model/resolve/main/model.bin"


def no_system() -> Mapping[str, str]:
    return {}


def test_explicit_proxy_wins_over_environment_no_proxy_and_system() -> None:
    def forbidden_system() -> Mapping[str, str]:
        raise AssertionError("system provider must not be called for explicit URL")

    resolver = ProxyResolver(
        explicit="http://user:secret@proxy.example.com:8080",
        environ={"HTTPS_PROXY": "http://env-proxy.example.com:9000", "NO_PROXY": "*"},
        system_provider=forbidden_system,
    )
    route = resolver.resolve(TARGET_HTTPS)

    assert route.url == "http://user:secret@proxy.example.com:8080"
    assert route.key == "http://proxy.example.com:8080"
    assert route.redacted_url == "http://proxy.example.com:8080"
    assert "secret" not in repr(route)
    assert "secret" not in str(route)


def test_none_mode_ignores_environment_and_system() -> None:
    def forbidden_system() -> Mapping[str, str]:
        raise AssertionError("system provider must not be called for none")

    resolver = ProxyResolver(
        explicit="none",
        environ={"HTTPS_PROXY": "http://env-proxy.example.com:8080"},
        system_provider=forbidden_system,
    )
    route = resolver.resolve(TARGET_HTTPS)
    assert route.url is None
    assert route.key == "direct"
    assert route.redacted_url == "direct"


@pytest.mark.parametrize(
    ("target", "environ", "expected"),
    [
        (TARGET_HTTPS, {"HTTPS_PROXY": "http://secure.example.com:8443"}, "http://secure.example.com:8443"),
        (TARGET_HTTP, {"HTTP_PROXY": "http://plain.example.com:8080"}, "http://plain.example.com:8080"),
        (TARGET_HTTPS, {"ALL_PROXY": "socks5://all.example.com:1080"}, "socks5://all.example.com:1080"),
        (TARGET_HTTPS, {"https_proxy": "http://lower.example.com:8080"}, "http://lower.example.com:8080"),
        (
            TARGET_HTTPS,
            {"HTTPS_PROXY": "http://secure.example.com:8443", "ALL_PROXY": "http://all.example.com:1080"},
            "http://secure.example.com:8443",
        ),
    ],
)
def test_environment_proxy_selection(target: str, environ: dict[str, str], expected: str) -> None:
    resolver = ProxyResolver(environ=environ, system_provider=no_system)
    assert resolver.resolve(target).url == expected


@pytest.mark.parametrize(
    ("no_proxy", "target"),
    [
        ("huggingface.co", TARGET_HTTPS),
        (".example.org, huggingface.co", TARGET_HTTPS),
        ("*.huggingface.co", "https://sub.huggingface.co/file"),
        ("hf.example.com:80", TARGET_HTTP),
        ("*", TARGET_HTTPS),
    ],
)
def test_environment_no_proxy_bypasses_env_and_system(no_proxy: str, target: str) -> None:
    def forbidden_system() -> Mapping[str, str]:
        raise AssertionError("NO_PROXY match must return direct before system discovery")

    resolver = ProxyResolver(
        environ={"HTTPS_PROXY": "http://env.example.com:8080", "NO_PROXY": no_proxy},
        system_provider=forbidden_system,
    )
    assert resolver.resolve(target).key == "direct"


def test_no_proxy_domain_suffix_and_port_do_not_overmatch() -> None:
    resolver = ProxyResolver(
        environ={"HTTPS_PROXY": "http://env.example.com:8080", "NO_PROXY": "example.org:443"},
        system_provider=no_system,
    )
    assert resolver.resolve("https://sub.example.org/file").key == "direct"
    assert resolver.resolve("https://example.org:8443/file").url is not None
    assert resolver.resolve("https://notexample.org/file").url is not None


def test_macos_system_mapping_and_bypass_are_injected() -> None:
    system = {
        "https": "http://mac-proxy.example.com:8081",
        "no": "internal.example.com,.bypass.example",
    }
    resolver = ProxyResolver(
        explicit="system",
        environ={"HTTPS_PROXY": "http://ignored-env.example.com:8080"},
        system_provider=system,
        platform_name="darwin",
    )
    assert resolver.resolve(TARGET_HTTPS).url == system["https"]
    assert resolver.resolve("https://api.bypass.example/file").key == "direct"


def test_windows_system_provider_is_used_for_auto_after_environment_fallback() -> None:
    calls = 0

    def provider() -> Mapping[str, str]:
        nonlocal calls
        calls += 1
        return {"http": "http://windows-proxy.example.com:8080"}

    resolver = ProxyResolver(environ={}, system_provider=provider, platform_name="win32")
    assert resolver.resolve(TARGET_HTTP).url == "http://windows-proxy.example.com:8080"
    assert calls == 1


def test_linux_without_system_provider_defaults_direct() -> None:
    resolver = ProxyResolver(environ={}, platform_name="linux")
    assert resolver.resolve(TARGET_HTTPS).key == "direct"


def test_redaction_includes_only_scheme_host_and_effective_port() -> None:
    assert redact_proxy_url("http://user:pass@proxy.example.com:8080/path") == "http://proxy.example.com:8080"
    assert redact_proxy_url("http://proxy.example.com") == "http://proxy.example.com:80"
    assert redact_proxy_url("https://proxy.example.com") == "https://proxy.example.com:443"


def test_invalid_proxy_url_error_does_not_echo_credentials() -> None:
    resolver = ProxyResolver(explicit="not-a-url:secret@example", environ={})
    with pytest.raises(DownloaderError) as caught:
        resolver.resolve(TARGET_HTTPS)
    assert caught.value.exit_code == 2
    assert "secret" not in str(caught.value)
