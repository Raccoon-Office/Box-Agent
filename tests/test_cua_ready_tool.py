import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from box_agent.plugins.cua.ready_tool import CuaService, EnsureCuaReadyTool, create_cua_service
from box_agent.plugins.cua.config import CuaConfig, CuaRuntimeConfig
from box_agent.tools import mcp_loader as loader


@pytest.mark.asyncio
async def test_external_readiness_never_launches_or_stops_host(monkeypatch):
    service = CuaService(CuaConfig(runtime=CuaRuntimeConfig(
        enabled=True, mode="external", driver_path="/trusted/driver", endpoint="/host/socket")))
    service.manager._probe = AsyncMock(return_value=False)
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
    assert service.driver_server_config["args"] == ["mcp", "--socket", "/host/socket", "--embedded"]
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


def test_readiness_tool_does_not_accept_model_selected_launch_configuration():
    assert EnsureCuaReadyTool(None).parameters["additionalProperties"] is False


def test_readiness_description_separates_native_desktop_actions_from_page_validation():
    description = EnsureCuaReadyTool(None).to_schema()["description"]
    assert "Only for native application UI, OS dialogs or desktop screenshots" in description
    assert "HTML/page rendering, page screenshots, layout or interaction checks" in description
    assert "discover managed_browser_* with tool_search instead" in description
    assert "explicit browser targets and existing user tabs" in description
    assert "Do not use this as a browser readiness check" in description
    assert "Before desktop actions, call this tool" in description
    assert "Never downloads drivers or grants OS permissions" in description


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
async def test_managed_cua_replaces_legacy_registration_and_preserves_other_servers(tmp_path, monkeypatch):
    file = tmp_path / "mcp.json"
    file.write_text(json.dumps({"mcpServers": {
        "computer-use": {"command": "legacy-cua"}, "other": {"command": "other-mcp"}}}))
    service = CuaService(CuaConfig(runtime=CuaRuntimeConfig(enabled=True, driver_path="/trusted/driver")))
    monkeypatch.setattr(loader, "_cua_service", service)
    try:
        definitions = loader._resolve_registered_sources(str(file))
        assert definitions["computer-use"].config == service.server_config
        assert definitions["other"].config["command"] == "other-mcp"
    finally:
        await loader.cleanup_mcp_connections()


@pytest.mark.asyncio
async def test_managed_cua_is_lazy_and_disabled_config_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_CUA_RUNTIME_CONFIG", '{"enabled":false,"mode":"standalone"}')
    file = tmp_path / "mcp.json"
    file.write_text(json.dumps({"mcpServers": {"computer-use": {"disabled": True}}}))
    service = CuaService(CuaConfig(runtime=CuaRuntimeConfig(enabled=True, driver_path="/trusted/driver")))
    monkeypatch.setattr(loader, "_cua_service", service)
    service.prepare = AsyncMock()
    try:
        tools = await loader.load_mcp_tools_async(str(file))
        assert tools == []
        result = await loader.reconnect_mcp_server(service.name)
        assert not result["success"] and result["error"] == "Server is disabled"
        requirement = await EnsureCuaReadyTool(service).execute()
        assert not requirement.success
        assert requirement.error == "COMPUTER_USE_UNAVAILABLE: Server is disabled"
        assert requirement.raw_output == {
            "type": "runtime_component_required", "schema_version": 1,
            "component_id": "computer-use", "code": "COMPUTER_USE_UNAVAILABLE",
        }
        assert "plugin settings" in requirement.model_context
        assert "OS permissions" in requirement.model_context
        service.prepare.assert_not_awaited()
    finally:
        await loader.cleanup_mcp_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [
    "Install and configure a trusted CuaDriver",
    "Host CUA daemon is unavailable",
    "CUA requires Accessibility and Screen Recording",
])
async def test_host_cua_failure_offers_component_setup_without_installing(monkeypatch, error):
    from box_agent.tools.mcp_tool_catalog import get_mcp_tool_catalog
    monkeypatch.setenv("BOX_AGENT_CUA_RUNTIME_CONFIG", '{"enabled":true}')
    reconnect = AsyncMock(return_value={"success": False, "error": error})
    monkeypatch.setattr(loader, "reconnect_mcp_server", reconnect)
    monkeypatch.setattr(get_mcp_tool_catalog(), "wait_until_ready", AsyncMock(return_value=True))
    result = await EnsureCuaReadyTool(SimpleNamespace(name="computer-use")).execute()
    assert result.raw_output["component_id"] == "computer-use"
    assert error in result.error and error in result.model_context
    assert "before retrying the original request" in result.model_context
    assert "Do not install drivers" in result.model_context
    reconnect.assert_awaited_once_with("computer-use")


@pytest.mark.asyncio
async def test_standalone_cua_failure_keeps_existing_error_contract(monkeypatch):
    from box_agent.tools.mcp_tool_catalog import get_mcp_tool_catalog
    monkeypatch.delenv("BOX_AGENT_CUA_RUNTIME_CONFIG", raising=False)
    monkeypatch.setattr(loader, "reconnect_mcp_server", AsyncMock(return_value={
        "success": False, "error": "Install and configure a trusted CuaDriver",
    }))
    monkeypatch.setattr(get_mcp_tool_catalog(), "wait_until_ready", AsyncMock(return_value=True))
    result = await EnsureCuaReadyTool(SimpleNamespace(name="computer-use")).execute()
    assert result.error == "Install and configure a trusted CuaDriver"
    assert result.raw_output is None


@pytest.mark.asyncio
async def test_cua_discovery_loading_does_not_request_component_setup(monkeypatch):
    from box_agent.tools.mcp_tool_catalog import get_mcp_tool_catalog
    monkeypatch.setenv("BOX_AGENT_CUA_RUNTIME_CONFIG", '{"enabled":false}')
    monkeypatch.setattr(get_mcp_tool_catalog(), "wait_until_ready", AsyncMock(return_value=False))
    result = await EnsureCuaReadyTool(None).execute()
    assert not result.success and "still loading" in result.error
    assert result.raw_output is None


@pytest.mark.asyncio
async def test_ready_host_cua_preserves_action_discovery_instructions(monkeypatch):
    from box_agent.tools.mcp_tool_catalog import get_mcp_tool_catalog
    monkeypatch.setenv("BOX_AGENT_CUA_RUNTIME_CONFIG", '{"enabled":true}')
    monkeypatch.setattr(loader, "reconnect_mcp_server", AsyncMock(return_value={"success": True}))
    monkeypatch.setattr(get_mcp_tool_catalog(), "wait_until_ready", AsyncMock(return_value=True))
    service = SimpleNamespace(name="computer-use", settings=SimpleNamespace(tool_interface="app"))
    result = await EnsureCuaReadyTool(service).execute()
    assert result.success and result.raw_output is None
    assert "CUA ready. Use get_app" in result.content


@pytest.mark.asyncio
async def test_cold_load_publishes_cua_without_starting_daemon(tmp_path, monkeypatch):
    file = tmp_path / "mcp.json"
    file.write_text('{"mcpServers":{}}')
    service = CuaService(CuaConfig(runtime=CuaRuntimeConfig(enabled=True, driver_path="/trusted/driver")))
    service.prepare = AsyncMock()
    monkeypatch.setattr(loader, "_cua_service", service)
    try:
        assert await loader.load_mcp_tools_async(str(file)) == []
        assert service.name in loader._mcp_server_definitions
        service.prepare.assert_not_awaited()
    finally:
        await loader.cleanup_mcp_connections()


@pytest.mark.asyncio
async def test_app_interface_replaces_legacy_driver_registration_with_host_endpoint(tmp_path, monkeypatch):
    from box_agent.plugins.cua import config as cua_config
    monkeypatch.setattr(cua_config.sys, 'platform', 'darwin')
    monkeypatch.setenv('BOX_AGENT_CUA_RUNTIME_CONFIG', json.dumps({
        'enabled': True, 'mode': 'external',
        'driver_path': '/host/driver', 'endpoint': '/host/socket',
    }))
    service = create_cua_service(SimpleNamespace(plugins={}))
    assert service.settings.tool_interface == 'app'
    file = tmp_path / 'mcp.json'
    file.write_text(json.dumps({'mcpServers': {'computer-use': service.driver_server_config}}))
    monkeypatch.setattr(loader, '_cua_service', service)
    try:
        definitions = loader._resolve_registered_sources(str(file))
        config = definitions['computer-use'].config
        assert config == service.server_config
        assert not config['disabled']
        file.write_text(json.dumps({'mcpServers': {
            'computer-use': {**service.driver_server_config, 'args': ['mcp', '--socket', '/other/socket']}}}))
        definitions = loader._resolve_registered_sources(str(file))
        assert definitions['computer-use'].config == service.server_config
    finally:
        await loader.cleanup_mcp_connections()


def test_live_cua_interface_cannot_be_silently_reused_after_switch(monkeypatch):
    runtime = CuaRuntimeConfig(enabled=True, mode='external',
                               driver_path='/host/driver', endpoint='/host/socket')
    first = CuaService(CuaConfig(tool_interface="driver", runtime=runtime))
    second = CuaService(CuaConfig(tool_interface='app', runtime=runtime))
    monkeypatch.setattr(loader, '_cua_service', first)
    try:
        with pytest.raises(RuntimeError, match='already registered'):
            loader.register_cua_service(second)
    finally:
        first.adapter.cleanup()
        second.adapter.cleanup()
