"""Per-request system proxy lookup for Desktop-owned HTTPX clients."""

import asyncio
import ipaddress
import re
from collections import OrderedDict
from contextvars import ContextVar
from typing import Awaitable, Callable
from urllib.request import getproxies_environment, proxy_bypass_environment

import httpx

# Bound by the stdio server before creating the model clients. Standalone CLI
# and clients with explicit transports retain HTTPX's own proxy configuration.
Resolver = Callable[[str], Awaitable[dict]]
desktop_resolver: ContextVar[Resolver | None] = ContextVar("desktop_resolver", default=None)


def _local(host: str) -> bool:
    host = host.rstrip(".").lower()
    if host == "localhost" or host.endswith((".localhost", ".local")):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _proxy(rule: str) -> str | None:
    # Only take the first PAC choice. Replaying a POST on another route can
    # duplicate model charges or consume an OAuth code twice.
    choice = rule.split(";", 1)[0].strip()
    if choice == "DIRECT":
        return None
    match = re.fullmatch(r"(PROXY|HTTP|HTTPS|SOCKS5) (\[[0-9a-fA-F:]+\]|[\w.-]+):(\d{1,5})", choice)
    if not match or not 1 <= int(match[3]) <= 65535:
        raise httpx.ProxyError("Unsupported system proxy rule")
    scheme = "http" if match[1] == "PROXY" else match[1].lower()
    return f"{scheme}://{match[2]}:{match[3]}"


async def _route(url: httpx.URL, resolve: Resolver) -> str | None:
    if _local(url.host):
        return None
    host = url.netloc.decode("ascii")
    env = getproxies_environment()
    if proxy_bypass_environment(host, env):
        return None
    explicit = env.get(url.scheme) or env.get("all")
    if explicit:
        return explicit if "://" in explicit else "http://" + explicit
    try:
        reply = await asyncio.wait_for(resolve(f"{url.scheme}://{host}"), timeout=4)
    except Exception as exc:
        raise httpx.ProxyError("Desktop proxy resolution failed") from exc
    rule = reply.get("rule") if isinstance(reply, dict) else None
    if not isinstance(rule, str):
        raise httpx.ProxyError("Desktop proxy resolution unavailable")
    return _proxy(rule)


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
