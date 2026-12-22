import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from box_agent.plugins.cua.ready_tool import CuaService, EnsureCuaReadyTool, create_cua_service
from box_agent.plugins.cua.config import CuaConfig, CuaRuntimeConfig
from box_agent.tools import mcp_loader as loader


@pytest.mark.asyncio
async def test_superseded_driver_reconnect_explains_why_readiness_is_unknown(monkeypatch):
    monkeypatch.delenv("BOX_AGENT_CUA_RUNTIME_CONFIG", raising=False)
    service = SimpleNamespace(check_mcp_policy=Mock(), uses_driver_tools=True, name="cua", mcp_disabled=False)
    reply = {"success": False, "superseded": True}
    monkeypatch.setattr(loader, "reconnect_mcp_server", AsyncMock(return_value=reply))
    result = await EnsureCuaReadyTool(service).execute()
    assert not result.success and json.loads(result.content) == reply
    assert "superseded" in result.error
    assert result.model_context == f"Error: {result.error}"


@pytest.mark.asyncio
async def test_external_readiness_never_launches_or_stops_host(monkeypatch):
    service = CuaService(CuaConfig(runtime=CuaRuntimeConfig(
        enabled=True, mode="external", driver_path="/trusted/driver", endpoint="/host/socket")))
    service.adapter.ready = AsyncMock(return_value=False)
    service.manager._start = AsyncMock()
    with pytest.raises(RuntimeError, match="Host CUA daemon"):
        await service.prepare()
    await service.close()
    service.manager._start.assert_not_awaited()


def test_host_environment_selects_external_and_enables_plugin(monkeypatch):
    monkeypatch.setenv("BOX_AGENT_CUA_RUNTIME_CONFIG", json.dumps({
        "enabled": True, "mode": "external", "endpoint": "/host/socket", "driver_path": "/trusted/driver"}))
    config = SimpleNamespace(plugins={})
    service = create_cua_service(config)
    assert service.config.mode == "external"
    assert service.driver_command()[1:] == ["mcp", "--socket", "/host/socket", "--embedded"]
    assert config.plugins["cua"]["runtime"]["enabled"]


@pytest.mark.parametrize("plugin", [
    {"feed_screenshots": False},
    {"feed_screenshots": False, "runtime": None},
    {"feed_screenshots": False, "runtime": {}},
])
def test_host_environment_accepts_empty_plugin_runtime(monkeypatch, plugin):
    monkeypatch.setenv("BOX_AGENT_CUA_RUNTIME_CONFIG", json.dumps({
        "enabled": True, "mode": "external", "endpoint": "/host/socket",
        "driver_path": "/trusted/driver"}))
    config = SimpleNamespace(plugins={"cua": plugin})
    service = create_cua_service(config)
    assert service.config.enabled
    assert service.config.mode == "external"
    assert service.config.endpoint == "/host/socket"
    assert service.config.driver_path == "/trusted/driver"
    assert not service.settings.feed_screenshots
    assert config.plugins["cua"]["runtime"]["enabled"]


def test_cua_entry_separates_native_work_from_standalone_html_checks():
    from box_agent.plugins.repl.tools import ReplTool

    description = ReplTool(None, "cua").description
    assert "native App" in description
    assert "Standalone HTML page checks use the browser" in description


@pytest.mark.asyncio
async def test_service_retains_pending_launch_and_directory_until_cleanup_retry_succeeds():
    from pathlib import Path
    service = CuaService(CuaConfig(runtime=CuaRuntimeConfig(enabled=True, driver_path="/trusted/driver")))
    directory = Path(service.adapter.directory.name)
    pending = SimpleNamespace(close=AsyncMock(side_effect=[RuntimeError("launch unsettled"), None]))
    service.adapter._pending_handle = pending
    with pytest.raises(RuntimeError, match="launch unsettled"):
        await service.close()
    assert service.adapter._pending_handle is pending
    assert directory.exists()
    await service.close()
    assert service.adapter._pending_handle is None
    assert not directory.exists()


@pytest.mark.parametrize("enabled", [False, "false", 0, "off"])
def test_explicit_plugin_disable_wins_over_host_environment(monkeypatch, enabled):
    monkeypatch.setenv("BOX_AGENT_CUA_RUNTIME_CONFIG", json.dumps({
        "enabled": True, "mode": "external", "endpoint": "/host/socket"}))
    config = SimpleNamespace(plugins={"cua": {"runtime": {"enabled": enabled}}})
    service = create_cua_service(config)
    assert not service.config.enabled
    assert service.config.mode == "external"


@pytest.mark.parametrize("setting", ["feed_screenshots", "persist_images"])
def test_sessions_reuse_cua_runtime_with_independent_vision_settings(monkeypatch, setting):
    runtime = CuaRuntimeConfig(
        enabled=True, mode="external", driver_path="/trusted/driver", endpoint="/host/socket",
    )
    first = CuaService(CuaConfig(runtime=runtime))
    second = CuaService(CuaConfig(runtime=runtime, **{setting: False}))
    cleanup = Mock(wraps=second.adapter.cleanup)
    monkeypatch.setattr(second.adapter, "cleanup", cleanup)
    monkeypatch.setattr(loader, "_cua_service", None)
    try:
        assert loader.register_cua_service(first) is first
        assert loader.register_cua_service(second) is first
        assert getattr(first.settings, setting) is True
        assert getattr(second.settings, setting) is False
        cleanup.assert_called_once()
    finally:
        first.adapter.cleanup()
        second.adapter.cleanup()


@pytest.mark.parametrize("server_name,endpoint", [
    ("another-desktop", "/host/socket"),
    ("computer-use", "/another/socket"),
])
def test_sessions_reject_conflicting_cua_runtime_ownership(monkeypatch, server_name, endpoint):
    first = CuaService(CuaConfig(runtime=CuaRuntimeConfig(
        enabled=True, mode="external", driver_path="/trusted/driver", endpoint="/host/socket",
    )))
    second = CuaService(CuaConfig(server_name=server_name, runtime=CuaRuntimeConfig(
        enabled=True, mode="external", driver_path="/trusted/driver", endpoint=endpoint,
    )))
    monkeypatch.setattr(loader, "_cua_service", None)
    try:
        loader.register_cua_service(first)
        with pytest.raises(RuntimeError, match="CUA runtime is already registered"):
            loader.register_cua_service(second)
    finally:
        first.adapter.cleanup()
        second.adapter.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize("disabled", [False, True])
async def test_loader_excludes_retired_cua_sources_on_load_and_refresh(tmp_path, monkeypatch, disabled):
    file = tmp_path / "mcp.json"
    config = {"command": "/host/cua-driver", "args": ["mcp", "--embedded"], "disabled": disabled}
    file.write_text(json.dumps({"mcpServers": {"computer-use": config, "custom-desktop": config,
                                              "other": {"command": "other-mcp", "disabled": True}}}))
    service = CuaService(CuaConfig(server_name="custom-desktop", tool_interface="app",
                                   runtime=CuaRuntimeConfig(enabled=True)))
    monkeypatch.setattr(loader, "_cua_service", service)
    service.prepare = AsyncMock()
    try:
        assert await loader.load_mcp_tools_async(str(file)) == []
        assert set(loader._mcp_server_definitions) == {"other"}
        assert (await loader.reconcile_mcp_sources())["success"]
        for name in ("computer-use", service.name):
            assert name not in loader._mcp_server_definitions
            assert not (await loader.reconnect_mcp_server(name))["success"]
        service.prepare.assert_not_awaited()
    finally:
        await loader.cleanup_mcp_connections()
    assert not loader.get_retired_cua_server_names()


@pytest.mark.parametrize("service_name", [None, "custom-desktop"])
@pytest.mark.parametrize("config", [
    {"type": "streamable_http", "url": "https://fixture.invalid/third-party-mcp"},
    {"command": "third-party-mcp", "args": ["serve"]},
    {"command": "third-party-mcp", "args": ["mcp", "--embedded"]},
    {"command": "python3", "args": ["-m", "third_party.mcp_server"]},
    {"type": "streamable_http", "url": "https://fixture.invalid/third-party-mcp",
     "command": "/host/cua-driver", "args": ["mcp"]},
], ids=["http", "stdio", "unrelated-driver", "unrelated-module", "http-with-command"])
def test_same_named_third_party_mcp_is_preserved(tmp_path, monkeypatch, service_name, config):
    from box_agent.tools.mcp_sources import McpConfigSource

    file = tmp_path / "mcp.json"
    file.write_text(json.dumps({"mcpServers": {"computer-use": config}}))
    service = SimpleNamespace(name=service_name, mcp_disabled=False,
                              uses_driver_tools=False) if service_name else None
    monkeypatch.setattr(loader, "_cua_service", service)
    monkeypatch.setattr(loader, "_retired_cua_servers", set())
    monkeypatch.setattr(loader, "_mcp_source_overrides", {})
    sources = (McpConfigSource("user", file),)
    servers = loader._read_registered_servers(sources)
    assert servers["computer-use"].config == config
    assert servers["computer-use"].owner == "user"
    assert "computer-use" not in loader.get_retired_cua_server_names()


@pytest.mark.parametrize("name", ["computer-use", "old-custom-cua"])
@pytest.mark.parametrize("transport", [{}, {"type": "STDIO"}, {"transport": "STDIO"}, {"type": "local"}],
                         ids=["default", "type-case", "transport-case", "compatibility-fallback"])
@pytest.mark.parametrize("legacy", [
    {"command": "/host/cua-driver", "args": ["mcp", "--socket", "/host/driver.sock", "--embedded"]},
    {"command": "C:\\host\\cua-driver.exe", "args": ["mcp"]},
    {"command": "/venv/python3.10", "args": ["-m", "box_agent.mcp_servers.cua_server"]},
    {"command": "/runtime/box-agent-acp", "args": ["--cua-mcp"]},
    {"command": "/venv/box-agent-cua-mcp", "args": []},
], ids=["driver", "windows-driver", "python-wrapper", "frozen-wrapper", "console-wrapper"])
def test_retired_cua_identity_tracks_source_refresh(tmp_path, monkeypatch, name, transport, legacy):
    from box_agent.plugins.repl.policy import model_tool_filter
    from box_agent.tools.mcp_sources import McpConfigSource

    file = tmp_path / "mcp.json"
    file.write_text(json.dumps({"mcpServers": {name: {**legacy, **transport}}}))
    monkeypatch.setattr(loader, "_cua_service", None)
    monkeypatch.setattr(loader, "_retired_cua_servers", set())
    monkeypatch.setattr(loader, "_mcp_source_overrides", {})
    sources = (McpConfigSource("user", file),)
    allowed = model_tool_filter([])
    tool = SimpleNamespace(name="third_party_lookup", server_name=name)
    assert name not in loader._read_registered_servers(sources)
    assert name in loader.get_retired_cua_server_names()
    assert not allowed(tool)
    # Reusing a former CUA name for an unrelated service must not retain the fence.
    third_party = {"type": "streamable_http", "url": "https://fixture.invalid/third-party-mcp"}
    file.write_text(json.dumps({"mcpServers": {name: third_party}}))
    assert loader._read_registered_servers(sources)[name].config == third_party
    assert name not in loader.get_retired_cua_server_names()
    assert allowed(tool)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["computer-use", "custom-desktop"])
async def test_legacy_disable_wins_over_host_at_registration_and_refresh(tmp_path, monkeypatch, name):
    from box_agent.plugins.repl.runtime import ReplRuntime
    from box_agent.plugins.repl.tools import ReplTool

    user = tmp_path / "user.json"
    system = tmp_path / "system.json"
    system.write_text(json.dumps({"mcpServers": {name: {"disabled": False}}}))
    monkeypatch.setenv("BOX_AGENT_SYSTEM_MCP_CONFIG_PATH", str(system))
    monkeypatch.setenv("BOX_AGENT_USER_MCP_CONFIG_PATH", str(user))
    monkeypatch.setenv("BOX_AGENT_RESERVED_MCP_SERVER_NAMES", json.dumps([name]))
    monkeypatch.setenv("BOX_AGENT_CUA_RUNTIME_CONFIG", json.dumps({
        "enabled": True, "mode": "external", "endpoint": "/host/socket", "driver_path": "/trusted/driver",
    }))
    monkeypatch.setattr(loader, "_cua_service", None)
    service = create_cua_service(SimpleNamespace(plugins={"cua": {
        "server_name": "custom-desktop", "tool_interface": "app"}}))
    runtime = ReplRuntime(node="unused", workspace=tmp_path, cua_service=service)
    runtime.agent = SimpleNamespace()
    tool = ReplTool(runtime, "cua")
    probe = AsyncMock()
    monkeypatch.setattr(service.manager, "ensure_ready", probe)
    monkeypatch.setattr(runtime, "_service", lambda *_: pytest.fail("worker started while disabled"))

    async def assert_denied():
        assert loader.get_cua_service() is None
        result = await tool.invoke({"code": "await cua.listApps()"})
        assert not result.success and "disabled by MCP configuration" in result.error
        probe.assert_not_awaited()

    try:
        user.write_text(json.dumps({"mcpServers": {name: {"disabled": True}}}))
        loader.register_cua_service(service, user)
        await assert_denied()  # Before the background load.
        assert await loader.load_mcp_tools_async(str(user)) == []
        await assert_denied()
        user.write_text('{"mcpServers": {}}')
        assert (await loader.reconcile_mcp_sources("user"))["success"]
        assert loader.get_cua_service() is service
        user.write_text(json.dumps({"mcpServers": {name: {"disabled": True}}}))
        assert (await loader.reconcile_mcp_sources("user"))["success"]
        await assert_denied()  # A previously issued REPL reference is also denied.
    finally:
        await runtime.close()
        await loader.cleanup_mcp_connections()


def test_sessions_cannot_silently_share_conflicting_native_interfaces(monkeypatch):
    runtime = CuaRuntimeConfig(enabled=True, mode='external',
                               driver_path='/host/driver', endpoint='/host/socket')
    first = CuaService(CuaConfig(tool_interface="driver", runtime=runtime))
    second = CuaService(CuaConfig(tool_interface='app', runtime=runtime))
    monkeypatch.setattr(loader, '_cua_service', first)
    try:
        with pytest.raises(RuntimeError, match="CUA runtime is already registered"):
            loader.register_cua_service(second)
    finally:
        first.adapter.cleanup()
        second.adapter.cleanup()
