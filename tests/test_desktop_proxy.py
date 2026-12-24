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
    monkeypatch.setattr(desktop_proxy, "getproxies_environment", lambda: {
        "no": ".intranet.example", "https": "http://explicit.test:80",
    })
    for host in ["127.0.0.2", "localhost", "[::1]", "agent.local", "files.intranet.example"]:
        assert await desktop_proxy._route(httpx.URL(f"https://{host}"), resolver) is None
    assert await desktop_proxy._route(httpx.URL("https://service.example"), resolver) == "http://explicit.test:80"
    resolver.assert_not_called()
    resolver.return_value = {"rule": "SOCKS bad:123; DIRECT"}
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
