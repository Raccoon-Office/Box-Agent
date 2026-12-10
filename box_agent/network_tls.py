"""Windows outbound trust shared by the agent's network clients."""

import os
import ssl
from functools import lru_cache
from sys import platform

import certifi
import httpx
from httpx._utils import get_environment_proxies


@lru_cache(maxsize=1)
def _windows_trust() -> tuple[ssl.SSLContext, int, int]:
    context = ssl.create_default_context(cafile=certifi.where())
    bundled = set(context.get_ca_certs(binary_form=True))
    try:
        context.load_default_certs(ssl.Purpose.SERVER_AUTH)
    except OSError:
        # The bundled CA certificates still provide normal verification.
        pass
    additional = set(context.get_ca_certs(binary_form=True)) - bundled
    return context, len(bundled), len(additional)


def _windows_trust_enabled() -> bool:
    return platform == "win32" and os.environ.get("RACCOON_DISABLE_SYSTEM_CA") != "1"


def build_ssl_context() -> ssl.SSLContext | None:
    """Extend bundled trust with Windows ROOT/CA without changing verification."""
    return _windows_trust()[0] if _windows_trust_enabled() else None


def windows_ca_counts() -> tuple[int, int] | None:
    if _windows_trust_enabled():
        return _windows_trust()[1:]
    return None


def _proxy_with_tls(proxy, context: ssl.SSLContext):
    if isinstance(proxy, (str, httpx.URL)):
        proxy = httpx.Proxy(proxy)
    if proxy.url.scheme == "https" and proxy.ssl_context is None:
        return httpx.Proxy(proxy.url, ssl_context=context, auth=proxy.auth, headers=proxy.headers)
    return proxy


def async_http_client(*, factory=None, **options) -> httpx.AsyncClient:
    """Apply the same trust to HTTPS proxy connections and to origin servers."""
    context = build_ssl_context()
    if context is not None:
        options.setdefault("verify", context)
        if options.get("proxy") is not None:
            options["proxy"] = _proxy_with_tls(options["proxy"], context)
        elif options.get("trust_env", True) and options.get("transport") is None:
            mounts = {}
            transport_options = {
                name: options[name] for name in ("limits", "http1", "http2", "cert")
                if name in options
            }
            # Override only HTTPS proxy transports. HTTPX still handles NO_PROXY,
            # HTTP/SOCKS proxies and the ordinary direct transport.
            for pattern, url in get_environment_proxies().items():
                if url and httpx.URL(url).scheme == "https":
                    mounts[pattern] = httpx.AsyncHTTPTransport(
                        verify=context, proxy=_proxy_with_tls(url, context), **transport_options,
                    )
            if mounts:
                options["mounts"] = {**mounts, **(options.get("mounts") or {})}
    return (factory or httpx.AsyncClient)(**options)


def websocket_tls_options(url: str) -> dict[str, ssl.SSLContext]:
    context = build_ssl_context()
    if context is None:
        return {}
    from websockets.uri import get_proxy, parse_uri

    uri = parse_uri(url)
    proxy = get_proxy(uri)
    options = {"ssl": context} if uri.secure else {}
    if proxy and httpx.URL(proxy).scheme == "https":
        options["proxy_ssl"] = context
    return options
