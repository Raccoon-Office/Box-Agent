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
    # load_default_certs() also reads OpenSSL's environment paths. Enumerate
    # the two Windows stores directly so trust_env=False really ignores them.
    for store in ("CA", "ROOT"):
        try:
            certificates = ssl.enum_certificates(store)
        except OSError:
            continue
        for cert, encoding, usage in certificates:
            if encoding == "x509_asn" and (usage is True or ssl.Purpose.SERVER_AUTH.oid in usage):
                try:
                    context.load_verify_locations(cadata=cert)
                except ssl.SSLError:
                    continue  # One unreadable entry must not discard the rest of the store.
    additional = set(context.get_ca_certs(binary_form=True)) - bundled
    return context, len(bundled), len(additional)


def windows_trust_enabled() -> bool:
    return platform == "win32" and os.environ.get("RACCOON_DISABLE_SYSTEM_CA") != "1"


def _has_explicit_ca() -> bool:
    return bool(os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR"))


def build_ssl_context(*, trust_env: bool = True) -> ssl.SSLContext | None:
    if not windows_trust_enabled():
        return None
    if trust_env and _has_explicit_ca():
        # Delegate file / directory precedence and invalid-path errors to HTTPX.
        return httpx.create_ssl_context(trust_env=True)
    return _windows_trust()[0]


def windows_ca_counts() -> tuple[int, int] | None:
    if windows_trust_enabled() and not _has_explicit_ca():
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
    verify = options.get("verify", True)
    if verify is True:
        context = build_ssl_context(trust_env=options.get("trust_env", True))
    else:
        context = verify if windows_trust_enabled() and isinstance(verify, ssl.SSLContext) else None
    if context is not None:
        options["verify"] = context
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
    # websockets uses Python's additive system and OpenSSL trust configuration.
    # Preserve that policy for explicit CA paths on both ends of a proxy tunnel.
    if not windows_trust_enabled() or _has_explicit_ca():
        return {}
    from websockets.uri import get_proxy, parse_uri

    context = _windows_trust()[0]

    uri = parse_uri(url)
    proxy = get_proxy(uri)
    options = {"ssl": context} if uri.secure else {}
    if proxy and httpx.URL(proxy).scheme == "https":
        options["proxy_ssl"] = context
    return options
