import asyncio
import base64
import io
import json
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from box_agent.plugins.repl import prepare_repl, RunBinding
from box_agent.plugins.repl.config import ReplConfig
from box_agent.plugins.repl.runtime import ReplRuntime
from box_agent.plugins.repl.tools import create_tools
from box_agent.plugins.builtins import SessionCleanup
from box_agent.tools.base import ToolResult
from box_agent.schema import FunctionCall, StreamEvent, ToolCall
from box_agent.tools.local_tool_exposure import SKILL_TOOL_HINTS, DISCOVERABLE_LOCAL_NAMES


@pytest.mark.parametrize(("legacy", "trust", "expected"), [
    (True, False, False), (True, True, True), (False, True, False), ("false", True, False),
])
def test_retired_switch_cannot_grant_local_js_or_override_prior_opt_out(legacy, trust, expected):
    config = ReplConfig.model_validate({"enabled": legacy, "trusted_local_code": trust})
    assert config.trusted_local_code is expected
    assert "enabled" not in config.model_dump()
    assert not ReplConfig().trusted_local_code


@pytest.mark.asyncio
async def test_shared_session_registration_binding_and_cleanup(tmp_path, monkeypatch):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node unavailable")
    resources = SimpleNamespace(
        context=SimpleNamespace(config=SimpleNamespace(plugins={"repl": {
            "trusted_local_code": True, "node_path": node,
        }}), workspace=tmp_path), tools=[], cleanup=SessionCleanup(),
    )
    service = SimpleNamespace(config=SimpleNamespace(enabled=True))
    monkeypatch.setattr("box_agent.plugins.repl.sys", SimpleNamespace(platform="linux"))
    prepare_repl(resources, permission_mode="full_access", cua_service=service)
    assert resources.tools == []
    monkeypatch.setattr("box_agent.plugins.repl.sys", SimpleNamespace(platform="darwin"))
    resources.context.config.plugins["repl"]["trusted_local_code"] = False
    prepare_repl(resources, permission_mode="full_access", cua_service=service)
    assert resources.tools == []
    resources.context.config.plugins["repl"]["trusted_local_code"] = True
    prepare_repl(resources, permission_mode="full_access", cua_service=service)
    assert {t.name for t in resources.tools} == {
        "cua_repl_js", "cua_repl_reset", "browser_repl_js", "browser_repl_reset",
    }
    agent = SimpleNamespace(tools={t.name: t for t in resources.tools}, messages=[])
    binding = RunBinding(SimpleNamespace(session=resources.context, options=SimpleNamespace(current_turn_text="当前页面")))
    binding.install_agent(agent)
    tool = agent.tools["browser_repl_js"]
    result = await tool.invoke({"mode": "managed", "code": "nodeRepl.write(23 * 7)"})
    assert result.success and result.content == "161"
    binding.close()
    assert tool.runtime.agent is None
    binding.install_agent(agent)
    result = await tool.invoke({"mode": "user", "code": "nodeRepl.write(typeof cua.getApp)"})
    assert result.content == "undefined"
    binding.close()
    await resources.cleanup.aclose()
    assert tool.runtime.closed
    assert all(realm.service is None for realm in tool.runtime.realms.values())


@pytest.mark.asyncio
async def test_restricted_python_sdk_session_chats_with_repl_configured(tmp_path):
    from box_agent.agent_session import AgentSession
    from box_agent.session_context import HostBindings, SessionOptions
    from tests.test_agent_session import session_config
    from tests.test_session_plugins import RecordingLLM

    config = session_config(tmp_path)
    config.plugins["repl"] = {"trusted_local_code": True}
    llm = RecordingLLM("你好")
    session = await AgentSession.open(
        config=config, host=HostBindings(llm_client=llm, base_tools=[], system_prompt="test"),
        options=SessionOptions(workspace_dir=tmp_path, allow_full_access=False),
    )
    try:
        session.agent.add_user_message("你好")
        events = [event async for event in session.run_events()]
        assert any(getattr(event, "final_content", None) == "你好" for event in events)
        assert "browser_repl_js" not in session.agent.tools
        assert "cua_repl_js" not in session.agent.tools
        assert "ensure_cua_ready" not in session.agent.tools
    finally:
        await session.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(("platform", "profile", "trusted", "strict", "expected"), [
    ("darwin", "acp", False, False, True),  # Default configuration
    ("darwin", "cli", True, False, True),  # Ordinary CLI skips REPL provisioning
    ("win32", "acp", True, False, True),
    ("linux", "acp", True, False, True),
    ("darwin", "acp", True, False, True),  # Missing Node, compatible host
    ("darwin", "acp", True, True, False),  # Missing Node, REPL-only host
    ("darwin", "acp", False, True, True),  # Host has not configured the REPL
])
async def test_without_repl_configured_browsers_remain_callable_except_for_strict_host(
    tmp_path, monkeypatch, platform, profile, trusted, strict, expected,
):
    from box_agent.agent_session import AgentSession
    from box_agent.session_context import HostBindings, SessionOptions
    from box_agent.tools import mcp_tool_catalog
    from tests.test_mcp_tool_search import FakeMCPTool
    from tests.test_web_access_policy import session_config

    managed = FakeMCPTool("managed_browser_navigate", "playwright")
    user = FakeMCPTool("user_browser_snapshot", "browser-gateway")
    catalog = mcp_tool_catalog.MCPToolCatalog()
    for tool in (managed, user):
        catalog.replace_server(tool.server_name, [tool])
    monkeypatch.setattr(mcp_tool_catalog, "_CATALOG", catalog)
    monkeypatch.setattr("box_agent.plugins.repl.sys", SimpleNamespace(platform=platform))
    monkeypatch.setenv("BOX_AGENT_REQUIRE_CONFIGURED_BROWSER_REPL", "1" if strict else "0")
    config = session_config(tmp_path)
    config.agent.tool_interface_version = 2
    if trusted:
        config.plugins["repl"] = {"trusted_local_code": True, "node_path": str(tmp_path / "missing-node")}

    class DiscoverAndCall:
        found = None

        async def generate_stream(self, messages, **kwargs):
            start = max(i for i, m in enumerate(messages) if m.role == "user" and m.source == "user")
            replies = {m.tool_call_id: m for m in messages[start + 1:] if m.role == "tool"}
            if "find" not in replies:
                name = "tool_search"
                arguments = {"tool_names": [managed.name, user.name, "browser_repl_js"]}
                call_id = "find"
            else:
                self.found = {t["name"]: t["tool_ref"] for t in json.loads(replies["find"].content)["activated"]}
                pending = next((n for n in self.found if n not in replies), None)
                if pending is None:
                    yield StreamEvent(type="text", delta="done")
                    yield StreamEvent(type="finish", finish_reason="stop")
                    return
                name = "call_tool"
                arguments = {"tool_ref": self.found[pending], "arguments_json": "{}"}
                call_id = pending
            yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                ToolCall(id=call_id, type="function", function=FunctionCall(name=name, arguments=arguments)),
            ])

    model = DiscoverAndCall()
    session = await AgentSession.open(
        config=config, host=HostBindings(llm_client=model, base_tools=[], system_prompt="test"),
        options=SessionOptions(profile=profile, workspace_dir=tmp_path, allow_full_access=False),
    )
    try:
        assert "browser_repl_js" not in session.agent.tools
        session.agent.add_user_message("打开内置浏览器，然后读取我真实浏览器的当前页面")
        _ = [event async for event in session.run_events()]
        assert model.found is not None
        assert set(model.found) == ({managed.name, user.name} if expected else set())
        assert (managed.calls, user.calls) == ((1, 1) if expected else (0, 0))
        if expected:
            model.found = None
            session.agent.add_user_message("请再次核对已配置的两个浏览器")
            _ = [event async for event in session.run_events()]
            assert model.found is not None and user.name in model.found
            assert (managed.calls, user.calls) == (2, 2)
        else:
            assert "Node" in session.agent.system_prompt and "repair" in session.agent.system_prompt
    finally:
        await session.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "global_access", "cua", "sandboxed"), [
    ("full_access", False, True, False),
    ("unrestricted_filesystem", False, True, True),
    ("default", False, True, True),
    ("default", True, True, True),
    (None, False, True, True),
    (None, True, True, True),
    ("unknown", True, True, True),
])
async def test_acp_gui_tools_and_worker_isolation_follow_session_mode(
    tmp_path, monkeypatch, mode, global_access, cua, sandboxed,
):
    from tests.test_acp_history_edit import adapter, CaptureLLM

    host = adapter(tmp_path, CaptureLLM())
    host._config.tools.allow_full_access = global_access
    host._config.plugins["repl"] = {"trusted_local_code": True, "node_path": sys.executable}
    monkeypatch.setattr("box_agent.plugins.repl.sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr("box_agent.plugins.repl.worker_sandbox.sandbox_available", lambda: True)
    service = SimpleNamespace(config=SimpleNamespace(enabled=True), name="computer-use",
                              mcp_disabled=False, check_mcp_policy=lambda: None,
                              prepare=AsyncMock(), driver_command=lambda: [])
    monkeypatch.setattr("box_agent.tools.mcp_loader.get_cua_service", lambda: service)
    try:
        session = await host.new_session(str(tmp_path), **({"permission_mode": mode} if mode else {}))
        tools = host._sessions[session.sessionId].agent.tools
        expected = {"browser_repl_js", "browser_repl_reset"}
        if cua:
            expected.update({"cua_repl_js", "cua_repl_reset"})
        assert {t.name for t in create_tools(None)}.intersection(tools) == expected
        runtime = tools["browser_repl_js"].runtime
        assert runtime.sandboxed is sandboxed
        assert runtime.cua_service is (service if cua else None)
        assert tools["bash"].bypass_dangerous_command_approval is (mode == "full_access")
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "node_present", "reason"), [
    ("full_access", False, "node_unavailable"),
    ("default", False, "node_unavailable"),
    ("default", True, "sandbox_unavailable"),
    ("unrestricted_filesystem", True, "sandbox_unavailable"),
])
async def test_acp_missing_gui_dependency_omits_repls_and_can_still_answer(
    tmp_path, monkeypatch, mode, node_present, reason,
):
    from tests.acp_helpers import acp_params
    from tests.test_acp_history_edit import adapter, CaptureLLM, request

    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    node = sys.executable if node_present else str(tmp_path / "missing-node")
    host._config.plugins["repl"] = {"trusted_local_code": True, "node_path": node}
    monkeypatch.setattr("box_agent.plugins.repl.worker_sandbox.sandbox_available", lambda: False)
    monkeypatch.setenv("BOX_AGENT_SESSION_TRACE_ENABLED", "1")
    monkeypatch.setenv("BOX_AGENT_REQUIRE_CONFIGURED_BROWSER_REPL", "1")
    monkeypatch.setattr("box_agent.plugins.repl.sys", SimpleNamespace(platform="darwin"))
    service = SimpleNamespace(config=SimpleNamespace(enabled=True), name="computer-use",
                              mcp_disabled=False, check_mcp_policy=lambda: None,
                              prepare=AsyncMock(), driver_command=lambda: [])
    monkeypatch.setattr("box_agent.tools.mcp_loader.get_cua_service", lambda: service)
    try:
        session = await host.new_session(str(tmp_path), permission_mode=mode)
        state = host._sessions[session.sessionId]
        records = [json.loads(line) for line in state.trace_writer.file_path.read_text().splitlines()]
        reasons = [row["data"]["reason"] for row in records if row["event"] == "repl.unavailable"]
        assert reasons == [reason]
        agent = state.agent
        assert {tool.name for tool in create_tools(None)}.isdisjoint(agent.tools)
        assert "read_file" in agent.tools
        await host.prompt(**acp_params(request(session, "Hello", "t1")))
        assert ("sandbox" if node_present else "Node") in llm.requests[-1][0].content
        assert "REPL tools are unavailable" in llm.requests[-1][0].content
        assert "requires Browser REPL repair" in llm.requests[-1][0].content
        assert any(m.role == "assistant" and m.content == "generated-answer" for m in agent.messages)
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("cua_enabled", [True, False])
async def test_trusted_session_always_registers_browser_repl(tmp_path, monkeypatch, cua_enabled):
    monkeypatch.setattr("box_agent.plugins.repl.sys.platform", "darwin")
    config = SimpleNamespace(plugins={"repl": {"trusted_local_code": True, "node_path": sys.executable}})
    resources = SimpleNamespace(context=SimpleNamespace(config=config, workspace=tmp_path),
                                tools=[], cleanup=SessionCleanup())
    service = SimpleNamespace(config=SimpleNamespace(enabled=cua_enabled))
    try:
        prepare_repl(resources, permission_mode="full_access", cua_service=service)
        expected = {"browser_repl_js", "browser_repl_reset"}
        if cua_enabled:
            expected.update({"cua_repl_js", "cua_repl_reset"})
        assert {tool.name for tool in resources.tools} == expected
        assert all(tool.runtime.cua_service is (service if cua_enabled else None) for tool in resources.tools)
    finally:
        await resources.cleanup.aclose()


def test_skills_discover_distinct_tool_groups():
    assert SKILL_TOOL_HINTS["computer-use"] == {"cua_repl_js", "cua_repl_reset"}
    assert {"browser_repl_js", "browser_repl_reset"} <= SKILL_TOOL_HINTS["browser-use"]
    assert not SKILL_TOOL_HINTS["computer-use"] & SKILL_TOOL_HINTS["browser-use"]
    assert {tool.name for tool in create_tools(None)} <= DISCOVERABLE_LOCAL_NAMES


@pytest.mark.asyncio
async def test_repl_groups_are_independently_found_by_tool_search():
    from tests.test_local_tool_search import setup_search
    tools = create_tools(None)
    search, exposure, _ = setup_search(tools)
    assert exposure.prepare_tools(tools).offered_names == frozenset()
    result = await search.execute(tool_names=["browser_repl_js", "browser_repl_reset"])
    assert result.success
    assert exposure.prepare_tools(tools).offered_names == {"browser_repl_js", "browser_repl_reset"}
    result = await search.execute(tool_names=["cua_repl_js"])
    assert result.success
    assert "cua_repl_js" in exposure.prepare_tools(tools).offered_names


def test_repl_is_not_implicitly_delegated():
    from box_agent.tools.sub_agent_capabilities import _tool_denial_reason, DelegationConstraints
    for tool in create_tools(None):
        assert _tool_denial_reason(tool.name, tool, strategy="general_loop",
                                  constraints=DelegationConstraints()) == "gui_delegation_disabled"


@pytest.mark.asyncio
async def test_managed_agent_session_assembles_repl_and_disposes_workers(tmp_path, monkeypatch):
    from box_agent.agent_session import AgentSession
    from box_agent.plugins.runtime import PluginRuntime
    from box_agent.session_context import HostBindings, SessionOptions
    from tests.test_agent_session import session_config
    from box_agent.schema import StreamEvent

    node = shutil.which("node")
    if not node:
        pytest.skip("Node unavailable")
    monkeypatch.setattr("box_agent.plugins.repl.sys", SimpleNamespace(platform="darwin"))
    config = session_config(tmp_path)
    config.plugins["repl"] = {"trusted_local_code": True, "node_path": node}
    config.tools.allow_full_access = True
    outputs = []
    class Model:
        async def generate_stream(self, **kwargs):
            # Exercise the assembled run binding while the model is active.
            tool = session.agent.tools["browser_repl_js"]
            outputs.append(await tool.invoke({"mode": "managed", "code": "nodeRepl.write(23 * 7)"}))
            yield StreamEvent(type="text", delta="done")
            yield StreamEvent(type="finish", finish_reason="stop")

    plugins = PluginRuntime()
    session = await AgentSession.open(
        config=config, runtime=plugins,
        host=HostBindings(llm_client=Model(), system_prompt="test", base_tools=[]),
        options=SessionOptions(workspace_dir=tmp_path),
    )
    manager = session.agent.tools["browser_repl_js"].runtime
    try:
        session.agent.add_user_message("compute 23 * 7")
        _ = [event async for event in session.run_events()]
        assert outputs and outputs[0].success and outputs[0].content == "161"
        assert manager.agent is None
    finally:
        await session.aclose()
        await plugins.aclose()
    assert manager.closed and manager.realms["managed"].service is None


def test_supervisor_injection_cua_api_and_no_browser_fallback(tmp_path):
    from box_agent._vendor.mac_cua.cua_adapter import cua_adapter as native
    from box_agent._vendor.mac_cua.cua_adapter.cua_service import ReplService
    node = shutil.which("node")
    if not node:
        pytest.skip("Node unavailable")
    calls = []

    class Adapter:
        def __init__(self, *args):
            pass
        def set_context(self, **kwargs):
            pass
        def control(self, method, handle, args):
            calls.append((method, args))
            if method == "getApp":
                return {"handle": "calculator", "state": "AX: result 161"}
            return {"state": "AX: result 161"}
        def counts(self, cell):
            return {}
        def close(self):
            calls.append("close")

    def make(capability):
        return ReplService(
            lambda timeout: object(), node, Path(native.__file__).with_name("cua_repl.mjs"),
            capability=capability, documentation="Native App manual",
            adapter_factory=Adapter, action_error=native.ActionError, result_data=native.data,
            evidence_contract=native.evidence_contract, mcp_client=native.McpClient,
            driver_timeout_seconds=10,
        )
    service = make("cua")
    try:
        result = service.execute("let app = await cua.getApp('Calculator');")
        assert not result["isError"] and calls == [("getApp", {"app": "Calculator"})]
        result = service.execute("nodeRepl.write(typeof cua.getBrowser)")
        assert result["content"] == [{"type": "text", "text": "undefined"}]
        for name in ("selectText", "performSecondaryAction"):
            result = service.execute(f"nodeRepl.write('{name}' in app)")
            assert result["content"] == [{"type": "text", "text": "false"}]
            result = service.execute(f"await app.{name}(0, 'text')")
            assert result["isError"] and "is not a function" in str(result)
        for arguments in ["'a', {modifiers:4}", "'NotaKey'", "42", ""]:
            invalid = service.execute(f"await app.pressKey({arguments})")
            assert invalid["isError"] and "InvalidArguments: App.pressKey" in str(invalid)
        assert calls == [("getApp", {"app": "Calculator"})]
        assert not service.execute("await app.pressKey('super+a')")["isError"]
        assert calls[-1] == ("pressKey", {"key": "cmd+a"})
        assert not service.execute("await app.getAXState()")['isError']
    finally:
        service.close()
    browser = make("browser")
    try:
        result = browser.execute("await cua.getBrowser('managed')")
        assert result["isError"] and "injection is required" in str(result)
    finally:
        browser.close()


@pytest.mark.asyncio
async def test_real_worker_emits_actual_browser_image(tmp_path):
    from PIL import Image
    from box_agent.tools.base import Tool
    node = shutil.which("node")
    if not node:
        pytest.skip("Node unavailable")
    buffer = io.BytesIO()
    Image.new("RGB", (23, 7)).save(buffer, "PNG")
    data = base64.b64encode(buffer.getvalue()).decode()
    class BackendTool(Tool):
        name = "managed_browser_snapshot"
        description = "test backend"
        parameters = {"type": "object", "additionalProperties": True}
        async def execute(self, **kwargs):
            return ToolResult(success=True, content="button [ref=e1]", raw_output={
                "mcp_inline_images": [{"data": data, "mime_type": "image/png"}],
            })
    snapshot, screenshot = BackendTool(), BackendTool()
    screenshot.name = "managed_browser_take_screenshot"
    runtime = ReplRuntime(node=node, workspace=tmp_path)
    runtime.agent = SimpleNamespace(tools={t.name: t for t in (snapshot, screenshot)}, messages=[])
    try:
        result = await create_tools(runtime)[2].invoke({"mode": "managed", "code":
            "let b = await cua.getBrowser('managed'); let t = await b.getTab('current'); await t.getScreenshot();"})
        assert result.success, result.error
        assert result.image_content[0]["width"] == 23
        assert result.image_content[0]["height"] == 7
        assert result.image_content[0]["data"] == data
    finally:
        await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "has_service", "offers_recovery"), [
    ("default", True, True), ("default", False, False), ("unrestricted_filesystem", True, True),
    ("full_access", True, True), ("full_access", False, False),
])
async def test_disabled_desktop_can_offer_setup_without_driver_access(
    tmp_path, monkeypatch, mode, has_service, offers_recovery,
):
    monkeypatch.setenv("BOX_AGENT_CUA_RECOVERY_AVAILABLE", "1")
    monkeypatch.setattr("box_agent.plugins.repl.sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr("box_agent.plugins.repl.worker_sandbox.sandbox_available", lambda: True)
    config = SimpleNamespace(plugins={"repl": {"trusted_local_code": True, "node_path": sys.executable}})
    resources = SimpleNamespace(context=SimpleNamespace(config=config, workspace=tmp_path),
                                tools=[], cleanup=SessionCleanup())
    try:
        service = SimpleNamespace(config=SimpleNamespace(enabled=False)) if has_service else None
        prepare_repl(resources, permission_mode=mode, cua_service=service)
        tools = {tool.name: tool for tool in resources.tools}
        assert ("cua_repl_js" in tools) is offers_recovery
        assert "cua_repl_reset" not in tools
        assert tools["browser_repl_js"].runtime.cua_service is None
    finally:
        await resources.cleanup.aclose()
