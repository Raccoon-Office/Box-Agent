"""Real CLI/session/discovery dispatch with a fake Driver and no desktop input."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from box_agent import cli
from box_agent.agent_session import AgentSession
from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.llm.llm_wrapper import LLMClient
from box_agent.schema import FunctionCall, LLMResponse, StreamEvent, ToolCall
from box_agent.tools import mcp_loader, mcp_tool_catalog
from box_agent.tools import setup as tool_setup
from tests.test_cua_adapter_port import FakeDriver, no_native_input_in_fake_driver_tests


class DesktopSteps:
    def __init__(self):
        self.found = {}
        self.results = {}

    async def generate_stream(self, messages, tools=None, **kwargs):
        self.results = {m.tool_call_id: m for m in messages if m.role == "tool"}
        if "find" not in self.results:
            name, args, cid = "tool_search", {"tool_names": [
                "cua_repl_js", "get_app", "get_state", "click",
            ]}, "find"
        else:
            self.found = {entry["name"]: entry
                          for entry in json.loads(self.results["find"].content)["activated"]}
            if "cua_repl_js" in self.found:
                steps = [("cua_repl_js", {"code": "await cua.listApps()"}, "repl")]
            else:
                steps = [("mcp__computer-use__get_app", {"app": "TextEdit"}, "bind"),
                         ("mcp__computer-use__get_state", {"app": "TextEdit", "screenshot": True}, "observe"),
                         ("mcp__computer-use__click", {"app": "TextEdit", "target": 0}, "act")]
            pending = next((step for step in steps if step[0] in self.found and step[2] not in self.results), None)
            if pending is None:
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="finish", finish_reason="stop")
                return
            target, payload, cid = pending
            entry = self.found[target]
            if "tool_ref" in entry:
                name, args = "call_tool", {"tool_ref": entry["tool_ref"], "arguments_json": json.dumps(payload)}
            else:
                name, args = target, payload
        yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
            ToolCall(id=cid, type="function", function=FunctionCall(name=name, arguments=args)),
        ])

    async def generate(self, **kwargs):
        return LLMResponse(content='{"continue": false}', finish_reason="stop")


@pytest.mark.asyncio
@pytest.mark.parametrize("interface", [1, 2])
@pytest.mark.parametrize("case,expected", [
    ("default_restricted", "native"), ("default_full", "native"),
    ("trusted_restricted", "repl"), ("trusted_full", "repl"),
    ("missing_node", "native"), ("missing_sandbox", "native"),
    ("legacy_opt_out", "native"), ("cua_opt_out", "none"),
    ("mcp_opt_out", "none"), ("linux", "none"),
])
async def test_cli_keeps_native_entry_without_granting_local_javascript(
    tmp_path, monkeypatch, interface, case, expected,
):
    prompt = tmp_path / "prompt.md"
    prompt.write_text("Use only the offered tools. {SANDBOX_INFO}\n")
    mcp_file = tmp_path / "mcp.json"
    mcp_file.write_text('{"mcpServers":{}}')
    config = Config(
        llm=LLMConfig(api_key="fixture-only", retry={"enabled": False}),
        agent=AgentConfig(workspace_dir=str(tmp_path / "workspace"), max_steps=7,
                          tool_interface_version=interface, system_prompt_path=str(prompt),
                          enable_memory=False, enable_memory_extraction=False,
                          memory_maintainer_enabled=False, memory_promotion_proposal_enabled=False),
        tools=ToolsConfig(enable_mcp=case != "mcp_opt_out", enable_skills=False,
                          enable_bash=False, enable_file_tools=False, enable_todo=False,
                          enable_plan=False, enable_sub_agent=False,
                          allow_full_access=case in {"default_full", "trusted_full"},
                          mcp_config_path=str(mcp_file)),
    )
    trusted = case in {"trusted_restricted", "trusted_full", "missing_node", "missing_sandbox", "legacy_opt_out"}
    config.plugins["repl"] = {
        "trusted_local_code": trusted,
        "node_path": str(tmp_path / "missing-node") if case == "missing_node" else cli.sys.executable,
    }
    if case == "legacy_opt_out":
        config.plugins["repl"]["enabled"] = False
    if case == "cua_opt_out":
        config.plugins["cua"] = {"runtime": {"enabled": False}}
    provider, driver, seen, services = DesktopSteps(), FakeDriver(), [], []
    original_events = AgentSession.run_events

    def client_factory(**kwargs):
        client = LLMClient(**kwargs)
        client._client = provider
        return client

    async def base_tools(config, **kwargs):
        result = await tool_setup.initialize_base_tools(config, **kwargs)
        service = mcp_loader.get_cua_service()
        if service:
            service.prepare = AsyncMock(side_effect=RuntimeError("fixture-driver-unavailable") if expected == "repl" else None)
            services.append(service)
        return result

    async def offline_load(*args, **kwargs):
        mcp_tool_catalog.get_mcp_tool_catalog().mark_ready()
        return []

    async def tracked(self, *, options=None):
        from box_agent.plugins.cua.tools import NativeCuaTool

        tools = self.agent.tools.values()
        repl = next((tool for tool in tools if tool.name == "cua_repl_js"), None)
        seen.append({"native": sum(isinstance(tool, NativeCuaTool) for tool in tools),
                     "repl": repl is not None, "sandboxed": repl.runtime.sandboxed if repl else None,
                     "prompt": self.agent.system_prompt})
        async for event in original_events(self, options=options):
            yield event

    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    monkeypatch.setenv("RACCOON_CUA_RESOURCE_DIR", str(tmp_path / "driver"))
    for key in ("BOX_AGENT_CUA_RUNTIME_CONFIG", "BOX_AGENT_CUA_RECOVERY_AVAILABLE",
                "BOX_AGENT_REQUIRE_CONFIGURED_BROWSER_REPL", "BOX_AGENT_USER_MCP_CONFIG_PATH",
                "BOX_AGENT_SYSTEM_MCP_CONFIG_PATH", "BOX_AGENT_CONNECTOR_MCP_CONFIG_PATH"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("BOX_AGENT_MCP_CONFIG_PATH", str(mcp_file))
    monkeypatch.setattr(cli.Config, "get_default_config_path", staticmethod(lambda: prompt))
    monkeypatch.setattr(cli.Config, "from_yaml", staticmethod(lambda path: config))
    monkeypatch.setattr(cli, "LLMClient", client_factory)
    monkeypatch.setattr(cli, "initialize_base_tools", base_tools)
    monkeypatch.setattr(tool_setup, "load_mcp_tools_async", offline_load)
    monkeypatch.setattr(cli, "add_workspace_tools", lambda *args, **kwargs: None)
    monkeypatch.setattr(cli, "build_cli_env_context", lambda: None)
    monkeypatch.setattr(AgentSession, "run_events", tracked)
    for module in ("repl", "cua.tools", "cua.config"):
        monkeypatch.setattr(f"box_agent.plugins.{module}.sys", SimpleNamespace(platform="linux" if case == "linux" else "darwin"))
    monkeypatch.setattr("box_agent.plugins.repl.worker_sandbox.sandbox_available", lambda: case != "missing_sandbox")
    monkeypatch.setattr("box_agent.plugins.cua.pinned_release.installed_pinned_driver", lambda: None)
    monkeypatch.setattr("box_agent._vendor.mac_cua.cua_adapter.cua_adapter.McpClient", lambda *a, **k: driver)
    monkeypatch.setattr(mcp_loader, "_cua_service", None)
    monkeypatch.setattr(mcp_tool_catalog, "_CATALOG", mcp_tool_catalog.MCPToolCatalog())
    result = await cli.run_agent(tmp_path / "workspace", task="查看 TextEdit，观察后点击 OK",
                                 sandbox_mode=False, verify_api=False, goal_autopilot_enabled=False)
    assert result == 0
    assert len(seen) == 1
    assert seen[0]["native"] == (11 if expected == "native" else 0)
    assert seen[0]["repl"] is (expected == "repl")
    if expected == "native":
        assert "0 button \"OK\"" in provider.results["bind"].content
        assert '"success": true' in provider.results["act"].content or "Done (driver effect" in provider.results["act"].content
        assert any(name == "click" for name, _ in driver.calls)
        assert driver.closed
    elif expected == "repl":
        assert "fixture-driver-unavailable" in provider.results["repl"].content
        assert seen[0]["sandboxed"] is (case != "trusted_full")
        assert services[0].prepare.await_count == 1
        assert driver.calls == []
    else:
        assert provider.found == {} and driver.calls == []
    if case in {"default_restricted", "default_full", "legacy_opt_out"}:
        from box_agent.plugins.repl.config import ReplConfig
        assert not ReplConfig.model_validate(config.plugins["repl"]).trusted_local_code
    if case == "missing_node":
        assert "Node.js" in seen[0]["prompt"]
    if case == "missing_sandbox":
        assert "worker sandbox is missing" in seen[0]["prompt"]


@pytest.mark.asyncio
@pytest.mark.parametrize("disabled_by", ["mcp", "cua"])
async def test_cli_native_entry_rechecks_revocation_before_driver_dispatch(tmp_path, monkeypatch, disabled_by):
    from box_agent.plugins.builtins import SessionCleanup
    from box_agent.plugins.cua.tools import prepare_native_tools

    def check():
        if service.mcp_disabled:
            raise ValueError("Desktop control is disabled by MCP configuration")

    service = SimpleNamespace(config=SimpleNamespace(enabled=True), name="desktop-custom",
                              mcp_disabled=False, check_mcp_policy=check, prepare=AsyncMock(),
                              driver_command=lambda: [])
    driver = FakeDriver()
    monkeypatch.setattr("box_agent.plugins.cua.tools.sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr("box_agent._vendor.mac_cua.cua_adapter.cua_adapter.McpClient", lambda *a, **k: driver)
    resources = SimpleNamespace(tools=[], cleanup=SessionCleanup())
    prepare_native_tools(resources, cua_service=service)
    tools = {tool.aliases[0]: tool for tool in resources.tools}
    try:
        assert (await tools["get_app"].invoke({"app": "TextEdit"})).success
        before = len(driver.calls)
        if disabled_by == "mcp":
            service.mcp_disabled = True
        else:
            service.config.enabled = False
        result = await tools["click"].invoke({"app": "TextEdit", "target": 0})
        assert not result.success and "disabled" in result.error
        assert len(driver.calls) == before
    finally:
        await resources.cleanup.aclose()
    assert driver.closed


@pytest.mark.asyncio
async def test_cli_native_sessions_do_not_share_app_references_or_close_each_other(monkeypatch):
    from box_agent.plugins.builtins import SessionCleanup
    from box_agent.plugins.cua.tools import prepare_native_tools

    service = SimpleNamespace(config=SimpleNamespace(enabled=True), name="computer-use",
                              mcp_disabled=False, check_mcp_policy=lambda: None,
                              prepare=AsyncMock(), driver_command=lambda: [])
    drivers = []

    def driver(*args, **kwargs):
        value = FakeDriver()
        drivers.append(value)
        return value

    monkeypatch.setattr("box_agent.plugins.cua.tools.sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr("box_agent._vendor.mac_cua.cua_adapter.cua_adapter.McpClient", driver)
    first = SimpleNamespace(tools=[], cleanup=SessionCleanup())
    second = SimpleNamespace(tools=[], cleanup=SessionCleanup())
    for resources in (first, second):
        prepare_native_tools(resources, cua_service=service)
    a = {tool.aliases[0]: tool for tool in first.tools}
    b = {tool.aliases[0]: tool for tool in second.tools}
    try:
        assert (await a["get_app"].invoke({"app": "TextEdit"})).success
        rejected = await b["click"].invoke({"app": "TextEdit", "target": 0})
        assert not rejected.success and "get_app" in rejected.error
        assert not any(name == "click" for value in drivers for name, _ in value.calls)
        await first.cleanup.aclose()
        assert drivers[0].closed and not drivers[1].closed
        assert (await b["get_app"].invoke({"app": "TextEdit"})).success
    finally:
        await first.cleanup.aclose()
        await second.cleanup.aclose()
    assert all(value.closed for value in drivers)


@pytest.mark.asyncio
async def test_default_python_sdk_keeps_native_tools_without_enabling_javascript(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from box_agent.plugins.cua import pinned_release
    from box_agent.session_context import HostBindings, SessionOptions

    file = tmp_path / "mcp.json"
    file.write_text('{"mcpServers":{}}')
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    monkeypatch.setenv("BOX_AGENT_MCP_CONFIG_PATH", str(file))
    monkeypatch.setenv("BOX_AGENT_CUA_RUNTIME_CONFIG", json.dumps({
        "enabled": True, "mode": "external", "driver_path": "/host/old-driver", "endpoint": "/host/socket"}))
    for key in ("BOX_AGENT_USER_MCP_CONFIG_PATH", "BOX_AGENT_SYSTEM_MCP_CONFIG_PATH",
                "BOX_AGENT_CONNECTOR_MCP_CONFIG_PATH"):
        monkeypatch.delenv(key, raising=False)
    for module in ("repl", "cua.tools", "cua.config"):
        monkeypatch.setattr(f"box_agent.plugins.{module}.sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(mcp_loader, "_cua_service", None)
    monkeypatch.setattr("box_agent.plugins.cua.driver.DriverAdapter.ready", AsyncMock(return_value=True))
    pin = Mock(side_effect=RuntimeError("old Driver does not match REPL pin"))
    monkeypatch.setattr(pinned_release, "verify_source", pin)
    driver, llm = FakeDriver(), DesktopSteps()
    monkeypatch.setattr("box_agent._vendor.mac_cua.cua_adapter.cua_adapter.McpClient", lambda *a, **k: driver)
    config = Config(llm=LLMConfig(api_key="fixture-only", retry={"enabled": False}),
        agent=AgentConfig(workspace_dir=str(tmp_path), max_steps=8, tool_interface_version=2,
                          enable_memory=False, enable_memory_extraction=False,
                          memory_maintainer_enabled=False, memory_promotion_proposal_enabled=False),
        tools=ToolsConfig(enable_mcp=True, mcp_config_path=str(file), enable_skills=False,
                          enable_bash=False, enable_file_tools=False, enable_todo=False,
                          enable_plan=False, enable_sub_agent=False))
    options = SessionOptions(workspace_dir=tmp_path)
    assert options.profile == "python"
    session = await AgentSession.open(config=config, host=HostBindings(llm_client=llm), options=options)
    try:
        assert "ensure_cua_ready" in session.agent.tools
        assert "cua_repl_js" not in session.agent.tools
        session.agent.add_user_message("查看 TextEdit，观察后点击 OK")
        events = [event async for event in session.run_events()]
        assert any(getattr(event, "final_content", None) == "done" for event in events)
        assert sum(name == "click" for name, _ in driver.calls) == 1
        pin.assert_not_called()
    finally:
        await session.aclose()
        await mcp_loader.cleanup_mcp_connections()
    assert driver.closed
