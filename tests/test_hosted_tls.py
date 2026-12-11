import ssl
from contextlib import AsyncExitStack
from unittest.mock import Mock

import httpx
import pytest
from websockets import uri

from box_agent import network_tls
from box_agent.llm import anthropic_client, openai_client
from box_agent.tools import mcp_loader


@pytest.fixture
def windows_trust(monkeypatch):
    monkeypatch.delenv("RACCOON_DISABLE_SYSTEM_CA", raising=False)
    monkeypatch.setattr(network_tls, "platform", "win32")
    monkeypatch.setattr(network_tls, "get_environment_proxies", dict)
    for key in ("SSL_CERT_FILE", "SSL_CERT_DIR"):
        monkeypatch.delenv(key, raising=False)
    stores = []

    def enumerate_store(name):
        stores.append(name)
        return []

    monkeypatch.setattr(ssl, "enum_certificates", enumerate_store, raising=False)
    network_tls._windows_trust.cache_clear()
    yield stores
    network_tls._windows_trust.cache_clear()


def test_windows_requests_add_system_trust_to_the_bundled_ca(windows_trust):
    verify = network_tls.build_ssl_context()
    assert verify.verify_mode == ssl.CERT_REQUIRED
    assert verify.check_hostname
    assert windows_trust == ["CA", "ROOT"]
    bundled = verify.cert_store_stats()["x509_ca"]
    assert bundled > 0
    assert network_tls.windows_ca_counts() == (bundled, 0)
    assert network_tls.build_ssl_context() is verify


def test_non_windows_keeps_each_clients_default_policy(monkeypatch):
    monkeypatch.setattr(network_tls, "platform", "darwin")
    factory = Mock()
    network_tls.async_http_client(factory=factory, timeout=17)
    factory.assert_called_once_with(timeout=17)
    assert network_tls.websocket_tls_options("wss://example.test") == {}
    assert network_tls.windows_ca_counts() is None


def test_disabled_windows_trust_does_not_read_system_store(windows_trust, monkeypatch):
    monkeypatch.setenv("RACCOON_DISABLE_SYSTEM_CA", "1")
    assert network_tls.build_ssl_context() is None
    assert network_tls.windows_ca_counts() is None
    assert network_tls.websocket_tls_options("wss://example.test") == {}
    factory = Mock()
    network_tls.async_http_client(factory=factory)
    factory.assert_called_once_with()
    assert windows_trust == []


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["openai", "anthropic"])
@pytest.mark.parametrize("target", ["https://xiaohuanxiong.com", "https://custom.example/v1"])
async def test_model_sdks_share_windows_trust(provider, target, windows_trust, monkeypatch):
    if provider == "openai":
        constructor = Mock(wraps=openai_client.DefaultAsyncHttpxClient)
        monkeypatch.setattr(openai_client, "DefaultAsyncHttpxClient", constructor)
        client = openai_client.OpenAIClient("fixture-key", api_base=target)
    else:
        constructor = Mock(wraps=anthropic_client.anthropic.DefaultAsyncHttpxClient)
        monkeypatch.setattr(anthropic_client.anthropic, "DefaultAsyncHttpxClient", constructor)
        client = anthropic_client.AnthropicClient("fixture-key", api_base=target)
    try:
        assert constructor.call_args.kwargs["verify"] is network_tls.build_ssl_context()
    finally:
        await client.client.close()


def test_tls_proxy_has_the_same_trust_and_preserves_auth(windows_trust):
    factory = Mock()
    proxy = "https://user:pass@proxy.example"
    network_tls.async_http_client(factory=factory, proxy=proxy)
    arguments = factory.call_args.kwargs
    assert arguments["verify"] is network_tls.build_ssl_context()
    assert arguments["proxy"].ssl_context is arguments["verify"]
    assert arguments["proxy"].auth == ("user", "pass")


def test_proxy_environment_only_replaces_tls_proxy_transports(windows_trust, monkeypatch):
    factory = Mock()
    transport = Mock()
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", transport)
    monkeypatch.setattr(network_tls, "get_environment_proxies", lambda: {
        "https://": "https://proxy.example", "http://": "http://other.example",
        "all://*.direct.example": None,
    })
    network_tls.async_http_client(factory=factory)
    assert factory.call_args.kwargs["mounts"] == {"https://": transport.return_value}
    assert transport.call_args.kwargs["proxy"].ssl_context is network_tls.build_ssl_context()
    network_tls.async_http_client(factory=factory, trust_env=False)
    assert "mounts" not in factory.call_args.kwargs


def test_websocket_uses_windows_trust_for_target_and_tls_proxy(windows_trust, monkeypatch):
    monkeypatch.setattr(uri, "get_proxy", lambda _url: "https://proxy.example")
    context = network_tls.build_ssl_context()
    assert network_tls.websocket_tls_options("wss://server.example") == {
        "ssl": context, "proxy_ssl": context,
    }
    assert network_tls.websocket_tls_options("ws://server.example") == {"proxy_ssl": context}


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [None, httpx.Timeout(60.0, read=180.0), httpx.Timeout(7.0, read=300.0)])
async def test_custom_mcp_keeps_sdk_timeouts_and_windows_trust(windows_trust, monkeypatch, timeout):
    async with mcp_loader.create_mcp_http_client(timeout=timeout) as sdk_client:
        sdk_timeouts = sdk_client.timeout.as_dict()
    constructor = Mock(wraps=httpx.AsyncClient)
    monkeypatch.setattr(httpx, "AsyncClient", constructor)
    options = mcp_loader._mcp_http_client_options("https://custom.example/mcp")
    async with options["httpx_client_factory"](timeout=timeout) as client:
        assert client.timeout.as_dict() == sdk_timeouts
        if timeout is not None:
            assert client.timeout.read == timeout.read
        assert constructor.call_args.kwargs["verify"] is network_tls.build_ssl_context()


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["sse", "streamable_http"])
async def test_mcp_transport_preserves_configured_sse_read_timeout(windows_trust, monkeypatch, transport):
    async_client = httpx.AsyncClient
    timeouts = []

    def make_client(**kwargs):
        def endpoint(_request):
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  text="event: endpoint\ndata: /messages\n\n")

        client = async_client(**kwargs, transport=httpx.MockTransport(endpoint))
        timeouts.append(client.timeout)
        return client

    monkeypatch.setattr(httpx, "AsyncClient", make_client)
    connection = mcp_loader.MCPServerConnection(
        name="timeout-test", connection_type=transport, url="https://custom.example/mcp",
        connect_timeout=7, sse_read_timeout=300,
    )
    async with AsyncExitStack() as connection.exit_stack:
        if transport == "sse":
            await connection._connect_sse()
        else:
            await connection._connect_streamable_http()
    assert timeouts == [httpx.Timeout(7, read=300)]
