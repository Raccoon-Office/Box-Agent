"""Legacy readiness and raw Driver selection through actual discovery/dispatch."""
from dataclasses import replace
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from box_agent.agent_session import AgentSession
from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.plugins.cua.config import CuaConfig, CuaRuntimeConfig
from box_agent.plugins.cua.ready_tool import CuaService, EnsureCuaReadyTool
from box_agent.schema import FunctionCall, LLMResponse, StreamEvent, ToolCall
from box_agent.session_context import HostBindings, SessionOptions
from box_agent.tools import mcp_loader, mcp_tool_catalog
from tests.test_mcp_sources import isolated_connector_runtime


RAW_DRIVER = """
import asyncio
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from mcp.types import Tool, CallToolResult, TextContent
server = Server('raw-driver-fixture')
@server.list_tools()
async def tools():
    return [Tool(name='get_window_state', description='Observe native window', inputSchema={
        'type':'object', 'properties':{'pid':{'type':'integer'}}, 'required':['pid'], 'additionalProperties':False})]
@server.call_tool()
async def call(name, args):
    return CallToolResult(content=[TextContent(type='text', text='raw window pid='+str(args['pid']))])
async def main():
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())
asyncio.run(main())
"""


class DriverSteps:
    def __init__(self, attempts):
        self.attempts = attempts
        self.results = {}

    async def generate_stream(self, messages, tools=None, **kwargs):
        results = {m.tool_call_id: m for m in messages if m.role == "tool"}
        self.results = results
        if "prepare" in results:
            assert "CUA ready" in results["prepare"].content
        if "read" in results:
            assert "raw window pid=42" in results["read"].content
            yield StreamEvent(type="text", delta="done")
            yield StreamEvent(type="finish", finish_reason="stop")
            return
        if "prepare" not in results:
            assert not self.attempts
            name, args, cid = "ensure_cua_ready", {}, "prepare"
        elif "driver-search" not in results:
            name, args, cid = "tool_search", {"server_name": "desktop-raw"}, "driver-search"
        else:
            entry = json.loads(results["driver-search"].content)["activated"][0]
            assert entry["name"].endswith("get_window_state")
            name, args = self.route(entry, {"pid": 42})
            cid = "read"
        yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
            ToolCall(id=cid, type="function", function=FunctionCall(name=name, arguments=args))])

    @staticmethod
    def route(entry, payload):
        if "tool_ref" in entry:
            return "call_tool", {"tool_ref": entry["tool_ref"], "arguments_json": json.dumps(payload)}
        return entry["name"], payload

    async def generate(self, **kwargs):
        return LLMResponse(content='{"continue": false}', finish_reason="stop")


@pytest.mark.asyncio
async def test_raw_driver_choice_keeps_lazy_readiness_discovery_and_revocation(
    tmp_path, monkeypatch, isolated_connector_runtime,
):
    from box_agent.plugins.builtins import SessionCleanup
    from box_agent.plugins.cua.tools import prepare_native_tools
    from box_agent.plugins.repl import prepare_repl
    from box_agent.plugins.repl.policy import model_tool_filter

    file = tmp_path / "mcp.json"
    monkeypatch.setattr(mcp_loader, "_cua_service", None)
    monkeypatch.setattr(mcp_loader, "_retired_cua_servers", set())
    monkeypatch.setattr(mcp_tool_catalog, "_CATALOG", mcp_tool_catalog.MCPToolCatalog())
    monkeypatch.delenv("BOX_AGENT_CUA_RUNTIME_CONFIG", raising=False)
    monkeypatch.setenv("BOX_AGENT_MCP_CONFIG_PATH", str(file))
    monkeypatch.setattr("box_agent.plugins.cua.driver.DriverAdapter.ready", AsyncMock(return_value=True))
    original, attempts = mcp_loader._build_connection, []

    def build(definition):
        assert definition.config == {"command": "/host/old-driver", "args": [
            "mcp", "--socket", "/host/private.sock", "--embedded"], "disabled": False}
        attempts.append(definition)
        return original(replace(definition, config={"command": sys.executable, "args": ["-c", RAW_DRIVER]}))

    monkeypatch.setattr(mcp_loader, "_build_connection", build)
    config = Config(llm=LLMConfig(api_key="fixture-only", retry={"enabled": False}),
        agent=AgentConfig(workspace_dir=str(tmp_path), max_steps=8, tool_interface_version=2,
                          enable_memory=False, enable_memory_extraction=False,
                          memory_maintainer_enabled=False, memory_promotion_proposal_enabled=False),
        tools=ToolsConfig(enable_mcp=True, mcp_config_path=str(file), enable_skills=False,
                          enable_bash=False, enable_file_tools=False, enable_todo=False,
                          enable_plan=False, enable_sub_agent=False))
    config.plugins["cua"] = {"server_name": "desktop-raw", "tool_interface": "driver", "runtime": {
        "enabled": True, "mode": "external", "driver_path": "/host/old-driver", "endpoint": "/host/private.sock"}}
    llm = DriverSteps(attempts)
    session = await AgentSession.open(config=config, host=HostBindings(llm_client=llm),
                                      options=SessionOptions(workspace_dir=tmp_path))
    resources = SimpleNamespace(tools=[], cleanup=SessionCleanup(), context=SimpleNamespace(
        config=SimpleNamespace(plugins={"repl": {"trusted_local_code": True, "node_path": sys.executable}}),
        workspace=tmp_path))
    try:
        session.agent.add_user_message("用原始 Driver 接口观察 PID 42")
        events = [event async for event in session.run_events()]
        assert any(getattr(event, "final_content", None) == "done" for event in events), json.dumps({
            key: value.content[:1200] for key, value in llm.results.items()})
        assert len(attempts) == 1
        service = mcp_loader.get_cua_service()
        assert service.uses_driver_tools and service.name not in mcp_loader.get_retired_cua_server_names()
        scoped = await mcp_loader.replace_mcp_source("connector", {"mcpServers": {}}, ["unrelated"])
        assert scoped["success"] and not scoped["results"]
        assert len(attempts) == 1, "An unrelated connector refresh must not reconnect raw CUA"
        ready = session.agent.tools["ensure_cua_ready"]
        raw = mcp_loader._mcp_connections[0].tools[0]
        allowed = model_tool_filter([])
        assert allowed(ready) and allowed(raw)
        monkeypatch.setattr("box_agent.plugins.repl.sys", SimpleNamespace(platform="darwin"))
        monkeypatch.setattr("box_agent.plugins.cua.tools.sys", SimpleNamespace(platform="darwin"))
        monkeypatch.setattr("box_agent.plugins.repl.worker_sandbox.sandbox_available", lambda: True)
        prepare_repl(resources, permission_mode="default", cua_service=service)
        prepare_native_tools(resources, cua_service=service)
        assert {tool.name for tool in resources.tools} == {"browser_repl_js", "browser_repl_reset"}
        assert resources.tools[0].runtime.cua_service is None
        file.write_text(json.dumps({"mcpServers": {service.name: {"disabled": True}}}))
        assert (await mcp_loader.reconcile_mcp_sources("user"))["success"]
        assert not (await ready.execute()).success
        assert not (await raw.invoke({"pid": 42})).success
        assert len(attempts) == 1
        file.write_text('{"mcpServers":{}}')
        assert (await mcp_loader.reconcile_mcp_sources("user"))["success"]
        assert (await ready.execute()).success
        current = mcp_loader._mcp_connections[0].tools[0]
        assert (await current.invoke({"pid": 42})).success
    finally:
        await resources.cleanup.aclose()
        await session.aclose()
        await mcp_loader.cleanup_mcp_connections()


@pytest.mark.asyncio
async def test_driver_readiness_ignores_unrelated_mcp_handshakes(monkeypatch):
    catalog = mcp_tool_catalog.MCPToolCatalog()
    catalog.mark_loading()
    monkeypatch.setattr(mcp_tool_catalog, "get_mcp_tool_catalog", lambda: catalog)
    monkeypatch.setattr(catalog, "wait_until_ready", AsyncMock(return_value=False))
    reconnect = AsyncMock(return_value={"success": True})
    monkeypatch.setattr(mcp_loader, "reconnect_mcp_server", reconnect)
    service = SimpleNamespace(name="desktop-raw", uses_driver_tools=True, check_mcp_policy=lambda: None)
    assert (await EnsureCuaReadyTool(service).execute()).success
    reconnect.assert_awaited_once_with("desktop-raw")
    catalog.wait_until_ready.assert_not_awaited()


@pytest.mark.asyncio
async def test_native_and_repl_share_readiness_and_honor_mcp_disable():
    service = CuaService(CuaConfig(tool_interface="app", runtime=CuaRuntimeConfig(
        enabled=True, mode="external", driver_path="/host/old-driver", endpoint="/host/private.sock")))
    ready = EnsureCuaReadyTool(service)
    service.adapter.ready = AsyncMock(return_value=True)
    service.manager._start = AsyncMock()
    try:
        assert (await ready.execute()).success
        await service.prepare()
        service.mcp_disabled = True
        assert not (await ready.execute()).success
        with pytest.raises(ValueError, match="disabled by MCP configuration"):
            await service.prepare()
        assert service.adapter.ready.await_count == 2
        service.manager._start.assert_not_awaited()
    finally:
        await service.close()
