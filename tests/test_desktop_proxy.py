"""Offline proxy and certificate tests. No system settings or live services."""

import asyncio
import ssl
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from box_agent import desktop_proxy, network_tls
from box_agent.llm.openai_client import OpenAIClient


@pytest.fixture
def resolver(monkeypatch):
    monkeypatch.setattr(desktop_proxy, "getproxies_environment", dict)
    result = AsyncMock(return_value={"rule": "DIRECT"})
    token = desktop_proxy.desktop_resolver.set(result)
    try:
        yield result
    finally:
        desktop_proxy.desktop_resolver.reset(token)


@pytest.mark.asyncio
async def test_same_sdk_switches_routes_without_replaying_or_interrupting_a_stream(resolver):
    hits = []

    async def proxy(reader, writer):
        request = await reader.readuntil(b"\r\n\r\n")
        hits.append(request.split(b"\r\n")[0])
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")
        await writer.drain()
        writer.close()

    async with await asyncio.start_server(proxy, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        resolver.return_value = {"rule": f"PROXY 127.0.0.1:{port}; DIRECT"}
        model = OpenAIClient("fixture", api_base="http://model.invalid/v1")
        try:
            client = model.client._client
            async with client.stream("GET", "http://model.invalid/stream?secret=test") as stream:
                resolver.assert_awaited_once_with("http://model.invalid")
                resolver.return_value = {"rule": "DIRECT"}
                # Explicit DIRECT selects the direct pool, without network I/O.
                direct = await desktop_proxy._route(httpx.URL("https://model.invalid"), resolver)
                assert direct is None
                resolver.return_value = {}
                with pytest.raises(httpx.ProxyError):
                    await client.post("http://model.invalid/v1")
                assert await stream.aread() == b"ok"
            assert hits == [b"GET http://model.invalid/stream?secret=test HTTP/1.1"]
        finally:
            await model.client.close()


@pytest.mark.asyncio
async def test_late_route_after_client_close_cannot_open_a_connection(resolver):
    pending = asyncio.Event()
    resume = asyncio.Event()

    async def delayed(origin):
        pending.set()
        await resume.wait()
        return {"rule": "DIRECT"}

    resolver.side_effect = delayed
    make = Mock()
    transport = desktop_proxy.DesktopTransport(resolver, make)
    async with httpx.AsyncClient(transport=transport) as client:
        task = asyncio.create_task(client.post("https://model.invalid/turn"))
        await asyncio.wait_for(pending.wait(), timeout=2)
    resume.set()
    with pytest.raises(httpx.TransportError, match="closed"):
        await task
    make.assert_not_called()


@pytest.mark.asyncio
async def test_pac_pool_switch_and_bounded_cleanup(resolver):
    routes = []
    def make(route):
        async def handler(request):
            routes.append(route)
            return httpx.Response(200, content=b"ok")
        return httpx.MockTransport(handler)
    transport = desktop_proxy.DesktopTransport(resolver, make)
    async with httpx.AsyncClient(transport=transport) as client:
        for rule in ["DIRECT", "HTTPS proxy.test:443", "SOCKS5 [::1]:7890", "DIRECT"]:
            resolver.return_value = {"rule": rule}
            await client.get("https://model.invalid/request")
        assert routes == [None, "https://proxy.test:443", "socks5://[::1]:7890", None]
        for port in range(8000, 8012):
            resolver.return_value = {"rule": f"PROXY proxy.test:{port}"}
            await client.get("https://model.invalid/request")
        assert len(transport.pools) <= 8


@pytest.mark.asyncio
async def test_local_bypass_manual_configuration_and_errors(resolver, monkeypatch):
    monkeypatch.setenv("no_proxy", ".intranet.example")
    monkeypatch.setattr(desktop_proxy, "getproxies_environment", lambda: {
        "no": ".intranet.example", "https": "http://explicit.test:80",
    })
    for host in ["127.0.0.2", "127.1", "localhost", "[::1]", "[::ffff:127.0.0.1]", "agent.local", "files.intranet.example"]:
        assert await desktop_proxy._route(httpx.URL(f"https://{host}"), resolver) is None
    assert await desktop_proxy._route(httpx.URL("https://service.example"), resolver) == "http://explicit.test:80"
    resolver.assert_not_called()
    resolver.return_value = {"rule": "UNKNOWN bad:123"}
    async with network_tls.async_http_client() as client:
        with pytest.raises(httpx.ProxyError):
            await client.post("http://service.example")
    resolver.side_effect = TimeoutError()
    with pytest.raises(httpx.ProxyError):
        await desktop_proxy._route(httpx.URL("http://service.example"), resolver)


@pytest.mark.asyncio
async def test_explicit_transport_and_disabled_environment_untouched(resolver):
    transport = httpx.MockTransport(lambda req: httpx.Response(204))
    async with network_tls.async_http_client(transport=transport) as client:
        assert (await client.get("https://service.example")).status_code == 204
    async with network_tls.async_http_client(trust_env=False) as client:
        assert not isinstance(client._transport, desktop_proxy.DesktopTransport)
    resolver.assert_not_called()


@pytest.mark.parametrize(("rule", "route"), [
    ("SOCKS p:1080; PROXY q:80", "socks4://p:1080"),
    ("SOCKS4 p:1080", "socks4://p:1080"),
    ("QUIC q:99; SOCKS5 p:1080; DIRECT", "socks5://p:1080"),
    ("QUIC q:99; PROXY p:8888", "http://p:8888"),
    ("DIRECT; PROXY p:80", None),
])
def test_ordered_pac_choices(rule, route):
    assert desktop_proxy._proxy(rule) == route
    assert desktop_proxy._proxy("SOCKS p:1080; HTTPS p:443", ipv6_target=True) == "https://p:443"


@pytest.mark.asyncio
async def test_same_origin_shares_pending_lookup_only(resolver):
    started, release = asyncio.Event(), asyncio.Event()

    async def delayed(origin):
        if origin == "https://model.invalid":
            started.set()
            await release.wait()
        return {"rule": "DIRECT"}

    resolver.side_effect = delayed
    shared = desktop_proxy.share_pending_lookups(resolver)
    tasks = [
        asyncio.create_task(desktop_proxy._route(httpx.URL(f"https://model.invalid/{i}"), shared))
        for i in range(32)
    ]
    await asyncio.wait_for(started.wait(), timeout=2)
    tasks[0].cancel()
    with pytest.raises(asyncio.CancelledError):
        await tasks[0]
    assert await asyncio.wait_for(shared("https://other.invalid"), timeout=1) == {"rule": "DIRECT"}
    release.set()
    assert await asyncio.gather(*tasks[1:]) == [None] * 31
    assert resolver.await_count == 2
    resolver.side_effect = TimeoutError()
    with pytest.raises(httpx.ProxyError):
        await desktop_proxy._route(httpx.URL("https://model.invalid"), shared)
    resolver.side_effect = None
    resolver.return_value = {"rule": "PROXY proxy.test:8000"}
    assert await desktop_proxy._route(httpx.URL("https://model.invalid"), shared) == "http://proxy.test:8000"


@pytest.mark.asyncio
@pytest.mark.parametrize("result", ["ok", "reject", "timeout"])
async def test_socks4_connect_before_sending_once(resolver, monkeypatch, result):
    hits = []
    closed = asyncio.Event()

    async def proxy(reader, writer):
        try:
            hits.append(await reader.readexactly(9))
            if result == "timeout":
                await reader.read()
                return
            writer.write(b"\x00")
            await writer.drain()
            writer.write(bytes([90 if result == "ok" else 91]) + bytes(6))
            await writer.drain()
            if result == "ok":
                hits.append(await reader.readuntil(b"\r\n\r\n"))
                writer.write(b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n")
                await writer.drain()
            else:
                hits.append(await reader.read())
        finally:
            writer.close()
            closed.set()

    async with await asyncio.start_server(proxy, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        resolver.return_value = {"rule": f"SOCKS 127.0.0.1:{port}; DIRECT"}
        # Resolve a fixture name locally without making a DNS request.
        original = desktop_proxy.anyio.getaddrinfo

        async def lookup(host, port, **options):
            if host == "model.invalid":
                host = "192.0.2.1"
            return await original(host, port, **options)

        monkeypatch.setattr(desktop_proxy.anyio, "getaddrinfo", lookup)
        async with network_tls.async_http_client(timeout=0.3 if result == "timeout" else 3) as client:
            url = "http://model.invalid:8080/turn"
            if result == "ok":
                assert (await client.post(url)).status_code == 204
            else:
                with pytest.raises(httpx.ConnectTimeout if result == "timeout" else httpx.ProxyError):
                    await client.post(url)
            await asyncio.wait_for(closed.wait(), timeout=2)
        assert hits[0] == bytes([4, 1, 31, 144, 192, 0, 2, 1, 0])
        if result == "ok":
            assert hits[1].startswith(b"POST /turn HTTP/1.1\r\n")
        else:
            assert hits[1:] == ([b""] if result == "reject" else [])
        resolver.assert_awaited_once_with("http://model.invalid:8080")


def test_keychain_plus_bundled_roots_respects_overrides(monkeypatch):
    monkeypatch.setattr(network_tls, "platform", "darwin")
    for name in ("RACCOON_DISABLE_SYSTEM_CA", "SSL_CERT_FILE", "SSL_CERT_DIR"):
        monkeypatch.delenv(name, raising=False)
    create = Mock()
    monkeypatch.setitem(sys.modules, "truststore", SimpleNamespace(SSLContext=create))
    network_tls._macos_trust.cache_clear()
    try:
        context = network_tls.build_ssl_context()
        create.assert_called_once_with(ssl.PROTOCOL_TLS_CLIENT)
        context.load_verify_locations.assert_called_once_with(cafile=network_tls.certifi.where())
        monkeypatch.setenv("SSL_CERT_FILE", network_tls.certifi.where())
        assert network_tls.build_ssl_context() is not context
        assert network_tls.build_ssl_context(trust_env=False) is context
        monkeypatch.setenv("RACCOON_DISABLE_SYSTEM_CA", "1")
        assert network_tls.build_ssl_context(trust_env=False) is None
    finally:
        network_tls._macos_trust.cache_clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("rule, target", [
    ("https://model.invalid", "https://model.invalid"),
    ("localhost,*", "https://model.invalid"),
    ("2001:db8::1", "https://[2001:db8::1]"),
    (".example.com", "https://example.com"),
    (".example.com", "https://sub.example.com"),
    ("example.com:9443", "https://example.com:9443"),
    ("example.com:9443", "https://example.com:8443"),
])
async def test_desktop_preserves_httpx_no_proxy_matching(monkeypatch, rule, target):
    proxy = "http://proxy.invalid:8080"
    monkeypatch.setenv("no_proxy", rule)
    monkeypatch.setenv("https_proxy", proxy)
    url = httpx.URL(target)
    resolve = AsyncMock()
    async with httpx.AsyncClient() as original:
        direct = original._transport_for_url(url) is original._transport
    assert await desktop_proxy._route(url, resolve) == (None if direct else proxy)
    resolve.assert_not_called()


@pytest.mark.asyncio
async def test_desktop_sends_canonical_ipv6_origin(resolver):
    url = httpx.URL("https://[2001:0DB8:0000::1]:5501/model")
    assert await desktop_proxy._route(url, resolver) is None
    resolver.assert_awaited_once_with("https://[2001:db8::1]:5501")


@pytest.mark.asyncio
async def test_learning_worker_keeps_desktop_proxy_without_turn_context(resolver):
    from contextvars import ContextVar
    from box_agent.llm import LLMClient
    from box_agent.plugins.self_evolve.background import LearningWorker

    turn = ContextVar("turn", default=None)
    turn.set("active")
    seen = []

    async def recover():
        transport = queue.model.llm._client.client._client._transport
        seen.append((getattr(transport, "resolve", None), turn.get()))

    queue = SimpleNamespace(publish=AsyncMock(), collect_registered=AsyncMock(),
                            recover=recover, diagnose=Mock())
    client = LLMClient("fixture", api_base="https://model.invalid")
    try:
        worker = LearningWorker(queue, client, SimpleNamespace(skill_sync_interval_seconds=60))
        worker.finish()
        await asyncio.wait_for(worker.drain(), timeout=5)
        queue.diagnose.assert_not_called()
        assert seen == [(resolver, None)]
    finally:
        await client.aclose()
