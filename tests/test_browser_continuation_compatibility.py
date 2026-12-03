"""Legacy browser calls and the REPL share host-attested continuation scope."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from mcp.types import CallToolResult, TextContent

from box_agent.agent import Agent
from box_agent.events import ToolCallResult
from box_agent.plugins.repl import RunBinding
from box_agent.schema import FunctionCall, Message, ToolCall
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
        return CallToolResult(content=[TextContent(type="text", text=json.dumps({
            "ok": True, "source": "browser_connector",
            "data": {"tabBinding": self.identity or arguments["expected_tab"], "elements": ["PRIVATE_OTHER_PAGE"]},
        }))])


async def run_legacy(tmp_path, identity, *, schema_supported=True, history=A, tool=None, routed=False):
    connector = tool._session if tool else Connector(identity)
    tool = tool or MCPTool(
        "user_browser_snapshot", "snapshot", {"type": "object", "additionalProperties": False,
         "properties": {"expected_tab": {"type": "string"}} if schema_supported else {}},
        connector, server_name="browser-gateway", remote_name="browser_connector_snapshot",
        always_load=True,
    )
    call = ToolCall(id="legacy", type="function", function=FunctionCall(
        name="call_tool" if routed else tool.name, arguments={},
    ))
    agent = Agent(llm_client=ScriptedLLM(call), system_prompt="test", tools=[tool],
                  workspace_dir=str(tmp_path), tool_interface_version=2 if routed else 1,
                  deferred_mcp_loading_enabled=routed)
    agent.messages = previous_turn(history)
    binding = RunBinding(SimpleNamespace(session=SimpleNamespace(config=SimpleNamespace(plugins={})),
                                        options=SimpleNamespace(current_turn_text="继续")))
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
            call.function.arguments = {"tool_ref": reference, "arguments_json": "{}"}
        events = [event async for event in agent.run_events()]
        result, = [event for event in events if isinstance(event, ToolCallResult)]
        return result, connector.calls, agent
    finally:
        binding.close()
        assert "run_events" not in vars(agent)
        assert current_browser_intent() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("routed", [False, True], ids=["direct", "call-tool"])
@pytest.mark.parametrize("identity,supported,expected_calls", [(A, True, 1), (B, True, 1), (B, False, 0)])
async def test_legacy_continuation_is_bound_before_dispatch_and_checks_the_receipt(
    tmp_path, identity, supported, expected_calls, routed,
):
    result, calls, agent = await run_legacy(tmp_path, identity, schema_supported=supported, routed=routed)
    assert len(calls) == expected_calls
    if calls:
        assert calls == [{"expected_tab": A}]
    if identity == A:
        assert result.success
        assert A not in result.content
        assert any(message.user_browser_tab == A for message in agent.messages if message.role == "tool")
    else:
        assert not result.success
        assert "CURRENT_PAGE_INTENT_REQUIRED" in result.error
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
    with pytest.raises(ValueError, match="CURRENT_PAGE_INTENT_REQUIRED"):
        policy.prepare_call("user_browser_session_call", {"action": "read_page", "args": {}}, {})
