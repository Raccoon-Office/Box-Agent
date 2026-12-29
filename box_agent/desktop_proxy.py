"""Per-request system proxy lookup for Desktop-owned HTTPX clients."""

import asyncio
import ipaddress
import re
import socket
from collections import OrderedDict
from contextvars import ContextVar
from typing import Awaitable, Callable
from urllib.request import getproxies_environment

import anyio
import httpcore
import httpx
from httpx._utils import URLPattern, get_environment_proxies

# Bound by the stdio server before creating the model clients. Standalone CLI
# and clients with explicit transports retain HTTPX's own proxy configuration.
Resolver = Callable[[str], Awaitable[dict]]
desktop_resolver: ContextVar[Resolver | None] = ContextVar("desktop_resolver", default=None)


def _local(host: str) -> bool:
    host = host.rstrip(".").lower()
    if host == "localhost" or host.endswith((".localhost", ".local")):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        # Numeric IPv4 aliases such as 127.1 also work in local MCP URLs.
        try:
            address = ipaddress.ip_address(socket.inet_aton(host))
        except (OSError, ValueError):
            return False
    return (getattr(address, "ipv4_mapped", None) or address).is_loopback


def share_pending_lookups(resolve: Resolver) -> Resolver:
    """One in-flight lookup per origin and ACP connection, no cached verdict."""
    pending: dict[str, asyncio.Task] = {}

    async def lookup(origin: str) -> dict:
        try:
            return await asyncio.wait_for(resolve(origin), timeout=4)
        finally:
            pending.pop(origin, None)

    async def shared(origin: str) -> dict:
        task = pending.get(origin)
        if task is None:
            task = pending[origin] = asyncio.create_task(lookup(origin))
            # A cancelled last waiter must not leave an unobserved timeout.
            task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        return await asyncio.shield(task)

    return shared


def _proxy(rule: str, *, ipv6_target: bool = False) -> str | None:
    # Choose before sending. A connection failure never replays the request.
    if "@" in rule or len(rule) > 4096:
        raise httpx.ProxyError("Invalid system proxy rule")
    for candidate in rule.split(";"):
        choice = candidate.strip()
        if choice == "DIRECT":
            return None
        match = re.fullmatch(
            r"(PROXY|HTTP|HTTPS|SOCKS|SOCKS4|SOCKS5)\s+(\[[0-9a-fA-F:]+\]|[\w.-]+):(\d{1,5})",
            choice, re.ASCII,
        )
        if not match or not 1 <= int(match[3]) <= 65535:
            continue
        scheme = {"PROXY": "http", "SOCKS": "socks4"}.get(match[1], match[1].lower())
        if scheme == "socks4" and ipv6_target:
            continue
        return f"{scheme}://{match[2]}:{match[3]}"
    raise httpx.ProxyError("Unsupported system proxy rule")


async def _route(url: httpx.URL, resolve: Resolver) -> str | None:
    if _local(url.host):
        return None
    env = getproxies_environment()
    if env.get("no"):
        # HTTPX treats "*" anywhere in NO_PROXY as a global bypass (empty
        # mounts). A leading dot matches subdomains only, unlike urllib.
        mounts = get_environment_proxies()
        if not mounts or any(URLPattern(key).matches(url) for key, value in mounts.items() if value is None):
            return None
    explicit = env.get(url.scheme) or env.get("all")
    if explicit:
        return explicit if "://" in explicit else "http://" + explicit
    # Electron requires the canonical URL.origin, including compressed IPv6.
    if ":" in url.host:
        url = url.copy_with(host=ipaddress.IPv6Address(url.host).compressed)
    host = url.netloc.decode("ascii")
    try:
        reply = await resolve(f"{url.scheme}://{host}")
    except Exception as exc:
        raise httpx.ProxyError("Desktop proxy resolution failed") from exc
    rule = reply.get("rule") if isinstance(reply, dict) else None
    if not isinstance(rule, str):
        raise httpx.ProxyError("Desktop proxy resolution unavailable")
    return _proxy(rule, ipv6_target=":" in url.host)


class _Socks4Backend(httpcore.AnyIOBackend):
    """Tunnel the TCP connection only. HTTPcore still owns TLS/SNI and pooling."""

    def __init__(self, proxy: httpx.URL):
        self.proxy = proxy

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        from socksio import SOCKS4Command, SOCKS4Request

        stream = None
        try:
            with anyio.fail_after(timeout if timeout is not None else 10):
                # Chromium SOCKS/SOCKS4 resolves the target locally and only supports IPv4.
                addresses = await anyio.getaddrinfo(host, port, family=socket.AF_INET, type=socket.SOCK_STREAM)
                request = SOCKS4Request.from_address(
                    SOCKS4Command.CONNECT, addresses[0][4], user_id=b"",
                )
                stream = await super().connect_tcp(
                    self.proxy.host, self.proxy.port or 1080,
                    local_address=local_address, socket_options=socket_options,
                )
                await stream.write(request.dumps())
                reply = bytearray()
                while len(reply) < 8:
                    part = await stream.read(8 - len(reply))
                    if not part:
                        raise httpcore.ProxyError("Incomplete SOCKS4 reply")
                    reply.extend(part)
                if reply[:2] != b"\x00\x5a":
                    raise httpcore.ProxyError("SOCKS4 connection rejected")
            return stream
        except BaseException as exc:
            if stream is not None:
                with anyio.CancelScope(shield=True):
                    await stream.aclose()
            if isinstance(exc, TimeoutError):
                raise httpcore.ConnectTimeout("SOCKS4 connection timed out") from exc
            if isinstance(exc, OSError):
                raise httpcore.ProxyError("SOCKS4 requires an IPv4 destination") from exc
            raise


class Socks4Transport(httpx.AsyncHTTPTransport):
    """HTTPX only has a SOCKS5 adapter. Use its ordinary HTTP transport over a SOCKS4 stream."""

    def __init__(self, route, *, verify, cert=None, http1=True, http2=False, limits=None):
        proxy = httpx.URL(route)
        if proxy.userinfo:
            raise httpx.ProxyError("Authenticated SOCKS4 proxies are unsupported")
        limits = limits or httpx.Limits(max_connections=100, max_keepalive_connections=20)
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(verify=verify, cert=cert),
            http1=http1, http2=http2, max_connections=limits.max_connections,
            max_keepalive_connections=limits.max_keepalive_connections,
            keepalive_expiry=limits.keepalive_expiry, network_backend=_Socks4Backend(proxy),
        )


class _RouteStream(httpx.AsyncByteStream):
    def __init__(self, stream, release):
        self.stream = stream
        self.release = release

    async def __aiter__(self):
        async for part in self.stream:
            yield part

    async def aclose(self):
        release, self.release = self.release, None
        if release:
            try:
                await self.stream.aclose()
            finally:
                await release()


class DesktopTransport(httpx.AsyncBaseTransport):
    """Reuse pools by route. A proxy switch must not close another live stream."""

    def __init__(self, resolve: Resolver, make_transport):
        self.resolve = resolve
        self.make_transport = make_transport
        self.pools = OrderedDict()
        self.active = {}
        self.closed = False

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        route = await _route(request.url, self.resolve)
        # A session may close while its reverse RPC is pending. A late reply
        # must not recreate a pool or send a request after teardown.
        if self.closed:
            raise httpx.TransportError("Desktop transport closed", request=request)
        pool = self.pools.get(route)
        if pool is None:
            pool = self.pools[route] = self.make_transport(route)
        self.pools.move_to_end(route)
        self.active[pool] = self.active.get(pool, 0) + 1

        async def release():
            self.active[pool] -= 1
            if not self.active[pool]:
                del self.active[pool]
            if len(self.pools) > 8:
                for key, candidate in self.pools.items():
                    if candidate not in self.active:
                        del self.pools[key]
                        await candidate.aclose()
                        break

        try:
            response = await pool.handle_async_request(request)
        except BaseException:
            await release()
            raise
        if response.is_closed:
            await release()
        else:
            response.stream = _RouteStream(response.stream, release)
        return response

    async def aclose(self):
        self.closed = True
        pools, self.pools = self.pools, OrderedDict()
        await asyncio.gather(*(pool.aclose() for pool in pools.values()))
