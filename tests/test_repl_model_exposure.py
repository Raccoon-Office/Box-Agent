"""Browser REPL discovery preserves compatible tools and retired CUA fences."""
import json
from collections import OrderedDict
from types import SimpleNamespace

import pytest

from box_agent.plugins.repl import RunBinding
from box_agent.plugins.repl.runtime import ReplRuntime, Realm
from box_agent.plugins.repl.tools import create_tools
from box_agent.schema import FunctionCall, Message, ToolCall
from box_agent.tools.browser_intent import BrowserToolIntentPolicy
from box_agent.tools.engine.engine import DefaultToolEngine
from box_agent.tools.mcp_tool_catalog import MCPToolCatalog
from box_agent.tools.mcp_tool_search import MCPToolExposureManager, ToolSearchTool
from box_agent.tools.tool_call_tool import CallTool
from tests.test_local_tool_search import LocalTool
from tests.test_mcp_tool_search import FakeMCPTool


@pytest.fixture(autouse=True)
def legacy_cua_registration(monkeypatch):
    from box_agent.tools import mcp_loader

    # This catalog contains a confirmed old Driver and the registered CUA owner.
    monkeypatch.setattr(mcp_loader, "_retired_cua_servers", {"computer-use"})
    monkeypatch.setattr(mcp_loader, "_cua_service", SimpleNamespace(name="desktop-custom"))


def setup(tmp_path, *, stable=True, deferred=True):
    catalog, active = MCPToolCatalog(), OrderedDict()
    manager = MCPToolExposureManager(catalog, active, deferred_mcp=deferred)
    gui = [FakeMCPTool(name, server, "click GUI", always_load=True) for name, server in [
        ("managed_browser_click", "playwright"), ("user_browser_click", "browser-gateway"),
        ("mcp__computer-use__click", "computer-use"), ("custom_click", "desktop-custom"),
    ]]
    other = FakeMCPTool("crm_lookup", "crm", "lookup", always_load=True)
    for tool in [*gui, other]:
        catalog.replace_server(tool.server_name, [tool])
    read = FakeMCPTool("user_browser_read_current_page", "browser-gateway", "read current browser body", always_load=True)
    catalog.replace_server("browser-gateway", [gui[1], read])
    gui.append(read)
    ready = LocalTool("ensure_cua_ready")
    runtime = ReplRuntime(node="unused", workspace=tmp_path, cua_service=SimpleNamespace(name="desktop-custom"))
    search = ToolSearchTool(catalog, active)
    tools = {tool.name: tool for tool in [search, CallTool(), ready, *create_tools(runtime)]}
    if not deferred:
        tools.update({t.name: t for t in [*gui, other]})
    search._local_tools_provider = lambda: tools.values()
    if stable:
        manager.enable_stable_prefix(search)
    manager._live_candidates = lambda: tools
    agent = SimpleNamespace(tools=tools, messages=[], mcp_tool_exposure=manager)
    engine = DefaultToolEngine(tools=tools, tool_exposure=manager)
    config = SimpleNamespace(plugins={"repl": {"trusted_local_code": True},
                                      "cua": {"server_name": "desktop-custom"}})
    binding = RunBinding(SimpleNamespace(session=SimpleNamespace(config=config), options=SimpleNamespace(current_turn_text="当前页面")))
    return catalog, manager, search, gui, runtime, agent, engine, binding


@pytest.mark.asyncio
async def test_reset_or_native_repl_alone_does_not_hide_browser_actions(tmp_path):
    _, _, search, gui, _, agent, _, binding = setup(tmp_path)
    del agent.tools["browser_repl_js"]
    binding.install_agent(agent)
    result = await search.execute(tool_names=[gui[0].name, gui[1].name, "ensure_cua_ready"])
    assert {t["name"] for t in json.loads(result.content)["activated"]} == {gui[0].name, gui[1].name}


@pytest.mark.asyncio
@pytest.mark.parametrize("stable", [True, False])
@pytest.mark.parametrize("deferred", [True, False])
async def test_repl_preserves_browser_tools_and_hides_retired_cua_tools(tmp_path, stable, deferred):
    catalog, manager, search, gui, runtime, agent, engine, binding = setup(tmp_path, stable=stable, deferred=deferred)
    gui[0].aliases = ("old_browser_click",)
    binding.install_agent(agent)
    prepared = engine.prepare_tools()
    blocked = {gui[2].name, gui[3].name, "ensure_cua_ready"}
    assert not blocked & {d.name for d in prepared.definitions}
    for query in [dict(tool_names=list(blocked) + ["old_browser_click"]), dict(queries=["click GUI"]),
                  dict(server_name="playwright"), dict(server_name="browser-gateway"),
                  dict(server_name="computer-use"), dict(server_name="desktop-custom")]:
        result = json.loads((await search.execute(**query)).content)
        assert not blocked & {t["name"] for t in result["activated"]}
    result = json.loads((await search.execute(tool_names=["cua_repl_js", "browser_repl_js", "crm_lookup"])).content)
    assert {t["name"] for t in result["activated"]} == {"cua_repl_js", "browser_repl_js", "crm_lookup"}
    assert not blocked & {json.loads(x)["name"] for x in manager.pending_bootstrap_descriptions()}
    # Reconnecting a browser keeps it discoverable under its new generation.
    replacement = FakeMCPTool("managed_browser_click", "playwright", always_load=True)
    catalog.replace_server("playwright", [replacement])
    assert json.loads((await search.execute(tool_names=[replacement.name])).content)["activated"]
    assert manager.is_current_target(replacement.name, replacement)
    assert manager.validate_call(replacement.name, replacement.mcp_generation, replacement) is None
    binding.close()
    assert manager.validate_call(replacement.name, replacement.mcp_generation, replacement) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("index", [2, 3])
async def test_previous_refs_and_direct_readiness_are_rejected_after_repl_binding(tmp_path, index):
    _, manager, search, gui, _, agent, engine, binding = setup(tmp_path)
    engine.prepare_tools()
    result = await search.execute(tool_names=[gui[index].name])
    ref = json.loads(result.content)["activated"][0]["tool_ref"]
    manager.record_search_result("s", result.content)
    manager.acknowledge_search_results([Message(role="tool", name="tool_search", tool_call_id="s", content=result.content)])
    before = engine.prepare_tools()
    call = ToolCall(id="x", type="function", function=FunctionCall(name="call_tool", arguments={"tool_ref": ref, "arguments_json": "{}"}))
    assert before.resolve_call(call)[2] is None
    assert before.validate_call("ensure_cua_ready") is None
    binding.install_agent(agent)
    assert before.resolve_call(call)[2] is not None  # even an already prepared request
    assert before.validate_call("ensure_cua_ready") is not None
    assert engine.prepare_tools().resolve_call(call)[2] is not None
    assert manager.restore_compacted_descriptions([]) == []
    assert gui[index].calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", [True, False])
async def test_browser_is_callable_internally_without_sentence_matching(tmp_path, deferred):
    import threading
    import time
    from box_agent.tools.base import ToolInvocationContext
    _, _, _, gui, runtime, agent, engine, binding = setup(tmp_path, deferred=deferred)
    binding.install_agent(agent)
    engine.prepare_tools()
    realm = Realm(cell={
        "cancelled": threading.Event(), "context": ToolInvocationContext(), "receipts": [],
        "browser_policy": BrowserToolIntentPolicy.for_turn(
            current_turn_text=runtime.turn_text, messages=agent.messages,
        ),
    })
    result, _ = await runtime._invoke(realm, gui[0].name, {}, time.monotonic() + 10, None)
    assert result.success and gui[0].calls == 1
    result, _ = await runtime._invoke(realm, gui[1].name, {}, time.monotonic() + 10, None)
    assert result.success and gui[1].calls == 1
    runtime.turn_text = "查看我的Google浏览器打开的页面"
    result, _ = await runtime._invoke(realm, gui[1].name, {}, time.monotonic() + 10, None)
    assert result.success and gui[1].calls == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("gui_index", "strict"), [(0, True), (1, True), (2, False), (3, False)])
async def test_retired_or_host_disabled_tools_reject_historical_refs_without_repl(tmp_path, gui_index, strict):
    _, manager, search, gui, _, agent, engine, binding = setup(tmp_path)
    agent.require_browser_repl = strict
    binding.run.session.config.plugins.pop("repl")
    for name in list(agent.tools):
        if "_repl_" in name:
            del agent.tools[name]
    engine.prepare_tools()
    old = await search.execute(tool_names=[gui[gui_index].name])
    ref = json.loads(old.content)["activated"][0]["tool_ref"]
    manager.record_search_result("old", old.content)
    manager.acknowledge_search_results([Message(role="tool", name="tool_search", tool_call_id="old", content=old.content)])
    request = ToolCall(id="x", type="function", function=FunctionCall(
        name="call_tool", arguments={"tool_ref": ref, "arguments_json": "{}"}))
    prepared = engine.prepare_tools()
    assert prepared.resolve_call(request)[2] is None
    binding.install_agent(agent)
    assert prepared.resolve_call(request)[2] is not None
    assert engine.prepare_tools().resolve_call(request)[2] is not None
    assert manager.restore_compacted_descriptions([]) == []
    result = await search.execute(tool_names=[t.name for t in gui] + ["browser_repl_js"])
    expected = set() if strict else {t.name for t in gui if t.server_name in {"playwright", "browser-gateway"}}
    assert {t["name"] for t in json.loads(result.content)["activated"]} == expected

    from box_agent.core import run_agent_loop
    from box_agent.events import ToolCallResult
    from tests.test_tool_engine_preparation_integration import ScriptedLLM

    events = [event async for event in run_agent_loop(
        llm=ScriptedLLM(request), tools=agent.tools,
        messages=[Message(role="user", content="继续操作当前页面")],
        tool_exposure_manager=manager, max_steps=2,
    )]
    results = [event for event in events if isinstance(event, ToolCallResult)]
    assert len(results) == 1 and not results[0].success
    assert "tool_ref" in results[0].error
    assert gui[gui_index].calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("stable", [False, True])
@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.parametrize("cua_registered", [False, True])
async def test_third_party_computer_use_is_discoverable_and_callable(tmp_path, monkeypatch, stable, deferred, cua_registered):
    from box_agent.tools import mcp_loader
    from box_agent.core import run_agent_loop
    from box_agent.events import ToolCallResult
    from tests.test_tool_engine_preparation_integration import ScriptedLLM

    _, manager, search, gui, runtime, agent, engine, binding = setup(tmp_path, stable=stable, deferred=deferred)
    monkeypatch.setattr(mcp_loader, "_retired_cua_servers", set())
    monkeypatch.setattr(mcp_loader, "_cua_service",
                        SimpleNamespace(name="desktop-custom") if cua_registered else None)
    if not cua_registered:
        runtime.cua_service = None
    binding.install_agent(agent)
    engine.prepare_tools()
    target = gui[2]
    result = await search.execute(tool_names=[target.name])
    assert [row["name"] for row in json.loads(result.content)["activated"]] == [target.name]
    if stable:
        ref = json.loads(result.content)["activated"][0]["tool_ref"]
        manager.record_search_result("discovery", result.content)
        manager.acknowledge_search_results([Message(role="tool", name="tool_search",
                                                     tool_call_id="discovery", content=result.content)])
        request = ToolCall(id="third-party", type="function", function=FunctionCall(
            name="call_tool", arguments={"tool_ref": ref, "arguments_json": "{}"}))
    else:
        request = ToolCall(id="third-party", type="function", function=FunctionCall(name=target.name, arguments={}))
    events = [event async for event in run_agent_loop(
        llm=ScriptedLLM(request), tools=agent.tools, messages=[Message(role="user", content="use the third-party tool")],
        tool_exposure_manager=manager, max_steps=2,
    )]
    results = [event for event in events if isinstance(event, ToolCallResult)]
    assert len(results) == 1 and results[0].success
    assert target.calls == 1
