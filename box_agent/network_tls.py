"""Desktop outbound trust shared by the agent's network clients."""

import os
import ssl
from functools import lru_cache
from sys import platform

import certifi
import httpx
from httpx._utils import get_environment_proxies

from .desktop_proxy import DesktopTransport, Socks4Transport, desktop_resolver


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


def system_trust_enabled() -> bool:
    return platform in ("win32", "darwin") and os.environ.get("RACCOON_DISABLE_SYSTEM_CA") != "1"


def desktop_network_enabled() -> bool:
    return system_trust_enabled() or desktop_resolver.get() is not None


@lru_cache(maxsize=1)
def _macos_trust() -> ssl.SSLContext:
    # SecTrust validates the Keychain trust policy. Keep the bundled roots as
    # additional anchors, without exporting arbitrary Keychain certificates.
    import truststore

    context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cafile=certifi.where())
    return context


def _has_explicit_ca() -> bool:
    return bool(os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR"))


def build_ssl_context(*, trust_env: bool = True) -> ssl.SSLContext | None:
    if not system_trust_enabled():
        return None
    if trust_env and _has_explicit_ca():
        # Delegate file / directory precedence and invalid-path errors to HTTPX.
        return httpx.create_ssl_context(trust_env=True)
    return _macos_trust() if platform == "darwin" else _windows_trust()[0]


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
        context = verify if system_trust_enabled() and isinstance(verify, ssl.SSLContext) else None
    resolve = desktop_resolver.get()
    if (resolve and options.get("trust_env", True) and not options.get("mounts")
            and options.get("proxy") is None and options.get("transport") is None):
        transport_options = {
            key: options[key] for key in ("limits", "http1", "http2", "cert") if key in options
        }
        def make_transport(route):
            if route and route.startswith("socks4://"):
                return Socks4Transport(route, verify=context if context is not None else verify, **transport_options)
            proxy = _proxy_with_tls(route, context) if context and route else route
            return httpx.AsyncHTTPTransport(
                verify=context if context is not None else verify, proxy=proxy, **transport_options,
            )

        # An explicit transport also prevents HTTPX from freezing an OS proxy
        # snapshot into scheme mounts at client construction.
        options["transport"] = DesktopTransport(resolve, make_transport)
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
    if _has_explicit_ca():
        return {}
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
