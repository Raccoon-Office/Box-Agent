"""Legacy browser calls and the REPL share host-attested continuation scope."""
import asyncio
import json
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import pytest
from mcp.types import CallToolResult, TextContent

from box_agent.agent import Agent
from box_agent.events import ToolCallResult
from box_agent.injections import InjectionKind, MessageInjection
from box_agent.plugins.repl import RunBinding
from box_agent.schema import FunctionCall, Message, StreamEvent, ToolCall
from box_agent.tools.browser_intent import current_browser_intent
from box_agent.tools.mcp_loader import MCPTool
from box_agent.tools.mcp_tool_catalog import MCPToolCatalog
from tests.test_tool_engine_preparation_integration import ScriptedLLM

A = "dddddddd-aaaa-4444-9999-000000000001:17"
B = "dddddddd-aaaa-4444-9999-000000000001:18"


def previous_turn(identity):
    prior = ToolCall(id="previous", type="function", function=FunctionCall(
        name="browser_repl_js", arguments={"mode": "user", "code": "await tab.getState()"},
    ))
    return [Message(role="user", content="读取当前页面"),
            Message(role="assistant", content="", tool_calls=[prior]),
            Message(role="tool", name="browser_repl_js", tool_call_id="previous",
                    content="Page", user_browser_tab=identity),
            Message(role="user", content="继续")]


class Connector:
    def __init__(self, identity):
        self.identity = identity
        self.calls = []

    async def call_tool(self, name, arguments, **kwargs):
        self.calls.append(arguments)
        await asyncio.sleep(0)
        binding = self.identity or arguments["expected_tab"]
        data = ({"metadata": {"tabBinding": binding}} if "url" in arguments
                else {"tabBinding": binding, "elements": ["PRIVATE_OTHER_PAGE"]})
        return CallToolResult(content=[TextContent(type="text", text=json.dumps({
            "ok": True, "source": "browser_connector", "data": data,
        }))])


async def run_legacy(tmp_path, identity, *, schema_supported=True, history=A, tool=None, routed=False,
                     text="继续", install_binding=True, arguments=None, supplements=()):
    connector = tool._session if tool else Connector(identity)
    tool = tool or MCPTool(
        "user_browser_snapshot", "snapshot", {"type": "object", "additionalProperties": False,
         "properties": {"expected_tab": {"type": "string"}} if schema_supported else {}},
        connector, server_name="browser-gateway", remote_name="browser_connector_snapshot",
        always_load=True,
    )
    call = ToolCall(id="legacy", type="function", function=FunctionCall(
        name="call_tool" if routed else tool.name, arguments=arguments or {},
    ))
    agent = Agent(llm_client=ScriptedLLM(call), system_prompt="test", tools=[tool],
                  workspace_dir=str(tmp_path), tool_interface_version=2 if routed else 1,
                  deferred_mcp_loading_enabled=routed)
    agent.messages = previous_turn(history)
    agent.messages[-1].content = text
    binding = None
    if install_binding:
        binding = RunBinding(SimpleNamespace(session=SimpleNamespace(config=SimpleNamespace(plugins={})),
                                            options=SimpleNamespace(current_turn_text=text)))
        binding.install_agent(agent)
    try:
        if routed:
            catalog = MCPToolCatalog()
            catalog.replace_server("browser-gateway", [tool])
            catalog.mark_ready()
            agent.mcp_tool_exposure._catalog = catalog
            agent.tools["tool_search"]._catalog = catalog
            found = await agent.tools["tool_search"].execute(tool_names=[tool.name])
            reference = json.loads(found.content)["activated"][0]["tool_ref"]
            search_call = ToolCall(id="search", type="function", function=FunctionCall(
                name="tool_search", arguments={"tool_names": [tool.name]},
            ))
            search_message = Message(role="tool", name="tool_search", tool_call_id="search", content=found.content)
            agent.messages.extend([Message(role="assistant", content="", tool_calls=[search_call]), search_message])
            agent.mcp_tool_exposure.record_search_result("search", found.content)
            agent.mcp_tool_exposure.acknowledge_search_results([search_message])
            call.function.arguments = {"tool_ref": reference, "arguments_json": json.dumps(arguments or {})}
        for item in supplements:
            agent.inject_queue.submit(item)
        events = [event async for event in agent.run_events()]
        result, = [event for event in events if isinstance(event, ToolCallResult)]
        return result, connector.calls, agent
    finally:
        if binding is not None:
            binding.close()
        assert "run_events" not in vars(agent)
        assert current_browser_intent() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("routed", [False, True], ids=["direct", "call-tool"])
@pytest.mark.parametrize(("operation", "handoff"), [("submit", True), ("fill", True), ("submit", False)])
async def test_only_accepted_user_handoff_blocks_submission_and_preserves_bound_fill(
    tmp_path, routed, operation, handoff,
):
    instruction = "最后我来点击提交，请不要帮我提交"
    supplements = (instruction, "姓名填 Alex") if handoff else (
        MessageInjection(InjectionKind.RUNTIME_STATE, instruction),
        MessageInjection(InjectionKind.USER_SUPPLEMENT, instruction,
                         input_facts={"fingerprint": "refused", "policy": {"local_reply": "Local refusal"}}),
    )
    arguments = {"confirmed": True} if operation == "submit" else {"value": "Alex"}
    tool = MCPTool(
        f"user_browser_{operation}", operation, {"type": "object", "properties": {
            "expected_tab": {"type": "string"}, "ref": {"type": "string"},
            "confirmed": {"type": "boolean"}, "value": {"type": "string"},
        }}, Connector(A), server_name="browser-gateway", remote_name=f"browser_connector_{operation}",
        always_load=True,
    )
    result, calls, _ = await run_legacy(
        tmp_path, A, tool=tool, routed=routed, arguments={"ref": "e1", **arguments},
        text="请帮我填写这份表单" if handoff else "确认提交这份表单", supplements=supplements,
    )
    if operation == "submit" and handoff:
        assert calls == []
        assert not result.success
        assert "HUMAN_FINAL_ACTION_REQUIRED" in (result.error or "")
    else:
        assert result.success, result.error
        assert calls == [{"ref": "e1", **arguments, "expected_tab": A}]


@pytest.mark.asyncio
@pytest.mark.parametrize("routed", [False, True], ids=["direct", "call-tool"])
@pytest.mark.parametrize("identity", [A, B])
async def test_public_agent_run_binds_the_previous_page_without_repl_plugin(tmp_path, routed, identity):
    result, calls, _ = await run_legacy(
        tmp_path, identity, routed=routed, install_binding=False,
        text="请将刚才页面的图表逐项对照",
    )
    assert calls == [{"expected_tab": A}]
    assert result.success is (identity == A)
    if identity == B:
        assert "BROWSER_TARGET_MISMATCH" in result.error
        assert "PRIVATE_OTHER_PAGE" not in result.content


@pytest.mark.asyncio
@pytest.mark.parametrize("routed", [False, True], ids=["direct", "call-tool"])
async def test_model_cannot_unbind_a_tab_through_public_agent_calls(tmp_path, routed):
    result, calls, agent = await run_legacy(
        tmp_path, B, routed=routed, arguments={"page_target": "current"}, text="继续处理原页面",
    )
    assert not result.success
    assert calls == []
    assert "PRIVATE_OTHER_PAGE" not in result.content
    assert not any(message.user_browser_tab == B for message in agent.messages)


@pytest.mark.asyncio
async def test_public_runtime_uses_plugin_resolved_store_and_target_invalidators(tmp_path, monkeypatch):
    import box_agent.composition as composition
    from box_agent.kernel.ports import SessionStorePort, ToolCatalogPort
    from box_agent.plugins.defaults import DEFAULT_CAPABILITY_SCHEMA
    from box_agent.plugins.host import PluginHost
    from box_agent.plugins.repl.tools import ReplTool
    from box_agent.runtime import run_agent_loop
    from box_agent.session_log import SessionLog
    from tests.test_session_log_compaction_plan import make_plan

    invalidations = []
    repl = ReplTool(SimpleNamespace(invalidate_user_target=lambda: invalidations.append(True)), "browser")
    connector = Connector(A)
    snapshot = MCPTool("user_browser_snapshot", "snapshot", {
        "type": "object", "properties": {"expected_tab": {"type": "string"}},
    }, connector, server_name="browser-gateway")
    opened = MCPTool("user_browser_open_tab_and_read", "open", {
        "type": "object", "properties": {"url": {"type": "string"}},
    }, connector, server_name="browser-gateway")
    resolved_tools = {tool.name: tool for tool in (snapshot, repl, opened)}
    original_factory = composition.create_default_plugin_host

    with closing(SessionLog.create(tmp_path, session_id="original-browser-store", cwd=tmp_path)) as original_store, \
            closing(SessionLog.create(tmp_path, session_id="resolved-browser-store", cwd=tmp_path)) as store:
        history = previous_turn(A)
        store.append_unlogged_messages(history, turn=1, step=1)
        store.append("compaction/start", {"format": 2})
        store.commit_compaction(make_plan(
            history, cut_index=len(history), cut_seq=history[-1]._surface_seq,
        ), turn=1, step=2)
        projected = store.replay().messages
        assert not any(message.user_browser_tab for message in projected)

        def replaced_host(**capabilities):
            original = original_factory(**capabilities)
            descriptors = []
            replaced_store = False
            for descriptor in original.discover():
                if descriptor.capabilities == (SessionStorePort,):
                    descriptor = replace(descriptor, factory=lambda: store)
                    replaced_store = True
                elif descriptor.capabilities == (ToolCatalogPort,):
                    descriptor = replace(descriptor, factory=lambda: resolved_tools)
                descriptors.append(descriptor)
            assert replaced_store
            return PluginHost(tuple(descriptors), schema=DEFAULT_CAPABILITY_SCHEMA)

        monkeypatch.setattr(composition, "create_default_plugin_host", replaced_host)

        class Model:
            model = "fixture"
            calls = 0

            async def generate_stream(self, messages, tools=None, **kwargs):
                self.calls += 1
                if self.calls <= 2:
                    if self.calls == 2:
                        connector.identity = B
                    yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                        ToolCall(id=f"read-{self.calls}", type="function", function=FunctionCall(
                            name=snapshot.name if self.calls == 1 else opened.name,
                            arguments={} if self.calls == 1 else {"url": "https://example.test/new"},
                        )),
                    ])
                else:
                    yield StreamEvent(type="text", delta="done")
                    yield StreamEvent(type="finish", finish_reason="stop")

        events = [event async for event in run_agent_loop(
            llm=Model(), tools={}, messages=projected,
            max_steps=3, workspace_dir=str(tmp_path), session_log=original_store,
        )]
    results = [event for event in events if isinstance(event, ToolCallResult)]
    assert len(results) == 2 and all(result.success for result in results)
    assert connector.calls == [{"expected_tab": A}, {"url": "https://example.test/new"}]
    assert invalidations == [True]
    assert current_browser_intent() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["继续", "请将刚才页面的图表逐项对照", "Compare that page", "先ほどのページを比較して"])
@pytest.mark.parametrize("routed", [False, True], ids=["direct", "call-tool"])
@pytest.mark.parametrize("identity,supported,expected_calls", [(A, True, 1), (B, True, 1), (B, False, 0)])
async def test_legacy_continuation_is_bound_before_dispatch_and_checks_the_receipt(
    tmp_path, identity, supported, expected_calls, routed, text,
):
    result, calls, agent = await run_legacy(tmp_path, identity, schema_supported=supported, routed=routed, text=text)
    assert len(calls) == expected_calls
    if calls:
        assert calls == [{"expected_tab": A}]
    if identity == A:
        assert result.success
        assert A not in result.content
        assert any(message.user_browser_tab == A for message in agent.messages if message.role == "tool")
    else:
        assert not result.success
        assert "BROWSER_TARGET_" in result.error
        assert "PRIVATE_OTHER_PAGE" not in result.content


@pytest.mark.asyncio
async def test_parallel_runs_do_not_share_continuation_policy(tmp_path):
    connector = Connector(None)
    shared_tool = MCPTool("user_browser_snapshot", "snapshot",
                         {"type": "object", "properties": {"expected_tab": {"type": "string"}}},
                         connector, server_name="browser-gateway", always_load=True)
    first, second = await asyncio.gather(
        run_legacy(tmp_path / "a", A, history=A, tool=shared_tool),
        run_legacy(tmp_path / "b", B, history=B, tool=shared_tool),
    )
    assert first[0].success and second[0].success
    assert sorted(connector.calls, key=lambda args: args["expected_tab"]) == [
        {"expected_tab": A}, {"expected_tab": B},
    ]


def test_cached_section_reads_do_not_retarget_the_active_tab():
    from box_agent.tools.browser_intent import BrowserToolIntentPolicy

    policy = BrowserToolIntentPolicy.for_turn(current_turn_text="继续", messages=previous_turn(A))
    args = {"session_id": "read-cache", "section_id": "s1"}
    assert policy.prepare_call("user_browser_read_section", args, {}) == (args, None)
    # A generic nested schema cannot prove old Gateway versions check identities.
    with pytest.raises(ValueError, match="BROWSER_TARGET_UNAVAILABLE"):
        policy.prepare_call("user_browser_session_call", {"action": "read_page", "args": {}}, {})
