"""Named discovery, provider history and the common engine execution path."""
import json
from collections import OrderedDict

import pytest

from box_agent.events import DoneEvent, SummarizationEvent, ToolCallResult
from box_agent.runtime import run_agent_loop
from box_agent.schema import FunctionCall, LLMResponse, Message, StreamEvent, TokenUsage, ToolCall
from box_agent.tools.base import ToolInvocationContext
from box_agent.tools.engine.engine import DefaultToolEngine
from box_agent.tools.mcp_tool_catalog import MCPToolCatalog
from box_agent.tools.mcp_tool_search import MCPToolExposureManager, ToolSearchTool
from box_agent.tools.tool_call_tool import CallTool
from tests.test_mcp_tool_search import FakeMCPTool
from tests.test_tool_call_routing import Deferred


def setup(*, allowed_ids=None, statuses=None):
    catalog, activated = MCPToolCatalog(), OrderedDict()
    search = ToolSearchTool(catalog, activated, allowed_connector_ids_provider=allowed_ids,
                            user_mcp_status_provider=statuses)
    manager = MCPToolExposureManager(catalog, activated, allowed_connector_ids_provider=allowed_ids)
    manager.enable_stable_prefix(search, version=3)
    tools = {tool.name: tool for tool in (search, Deferred())}
    tools["call_tool"] = CallTool(by_name=True)
    engine = DefaultToolEngine(tools=tools, tool_exposure=manager)
    return engine, manager, tools, catalog


def call(call_id, name, arguments):
    return ToolCall(id=call_id, type="function", function=FunctionCall(name=name, arguments=arguments))


def target_call(call_id, arguments, name=Deferred.name):
    return call(call_id, "call_tool", {"name": name, "arguments": arguments})


class CompactionModel:
    def __init__(self, *, reply="done"):
        self.requests = []
        self.batches = []
        self.reply = reply

    def estimate_text_tokens(self, text):
        return len(text.encode()) // 3

    async def generate(self, **kwargs):
        return LLMResponse(content="<summary>Earlier turns</summary>", finish_reason="stop")

    async def generate_stream(self, messages, tools=None, **kwargs):
        self.requests.append(([m.model_copy(deep=True) for m in messages], [tool.name for tool in tools]))
        if self.batches:
            yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=self.batches.pop(0))
        else:
            yield StreamEvent(type="text", delta=self.reply)
            yield StreamEvent(type="finish", finish_reason="stop")


def fill_history(history):
    for i in range(24):
        history.append(Message(role="user" if i % 2 == 0 else "assistant", content=f"old-{i}:" + "x" * 200))
    history[-1].usage = TokenUsage(prompt_tokens=8000, total_tokens=8000)
    history.append(Message(role="user", content="continue"))


@pytest.mark.asyncio
async def test_compaction_appends_delivered_tools_in_order_and_removes_duplicate_descriptions():
    _, manager, tools, catalog = setup()
    catalog.replace_server("crm", [FakeMCPTool("z_lookup", "crm"), FakeMCPTool("other", "crm")])
    catalog.replace_server("doc", [FakeMCPTool("a_find", "doc", connector_id="office"),
                                   FakeMCPTool("b_read", "doc", connector_id="office")])
    history = [Message(role="system", content="BASE"), Message(role="user", content="start")]
    model = CompactionModel()
    summary = CompactionModel(reply="<summary>Earlier turns</summary>")

    async def run(*calls):
        model.batches = [[item] for item in calls]
        return [event async for event in run_agent_loop(
            llm=model, summary_llm=summary, messages=history, tools=tools, max_steps=6,
            token_limit=8000, tool_exposure_manager=manager,
        )]

    first = ["z_lookup", Deferred.name, "a_find"]
    await run(call("search", "tool_search", {"tool_names": first}))
    base = model.requests[0][1]
    assert base == ["tool_search", "call_tool"] and model.requests[1][1] == base
    fill_history(history)
    # An earlier restoration and catalog can survive in the protected tail.
    history.extend(m.model_copy(update={"compaction_node": None}) for m in manager.restore_compacted_descriptions([]))
    history.append(Message(role="user", source="runtime", name="tool_descriptions",
                           content=json.dumps({"tool_catalog": {"mcp": {"crm": {"tool_count": 2}}}})))
    history.append(next(m for m in history if m.name == "tool_descriptions").model_copy(deep=True))
    events = await run(call("native", "z_lookup", {}), target_call("wrapper", {}, "a_find"),
                       call("second", "tool_search", {"tool_names": ["b_read"]}))
    assert any(isinstance(e, SummarizationEvent) and e.summary_path == "shared" for e in events)
    assert all(names == base + first for _, names in model.requests[2:])
    results = {e.tool_call_id: e for e in events if isinstance(e, ToolCallResult)}
    assert results["native"].success and results["wrapper"].success and results["second"].success
    restored = [json.loads(m.content) for m in model.requests[2][0] if m.name == "tool_descriptions"]
    directory, = restored
    assert "local" not in directory["tool_catalog"]
    assert directory["tool_catalog"]["mcp"]["crm"]["tools"] == {"other": ""}
    assert directory["tool_catalog"]["connectors"]["office"]["tools"] == {"b_read": ""}
    assert directory["tool_catalog"]["connectors"]["office"]["tool_count"] == 1
    fill_history(history)
    await run()
    assert [names for _, names in summary.requests] == [base, base + first]
    assert model.requests[-1][1] == base + first + ["b_read"]
    assert "b_read" not in str([m.content for m in model.requests[-1][0] if m.name == "tool_descriptions"])


async def discover(manager, tools, name, call_id="search"):
    result = await tools["tool_search"].invoke(
        {"tool_names": [name]}, context=ToolInvocationContext(parent_tool_call_id=call_id),
    )
    assert result.success
    manager.record_search_result(call_id, result.content)
    return Message(role="tool", name="tool_search", tool_call_id=call_id, content=result.content)


@pytest.mark.asyncio
async def test_native_routes_are_bound_to_delivery_grants_and_the_mcp_generation():
    grants = {"office"}
    engine, manager, tools, catalog = setup(allowed_ids=lambda: frozenset(grants))
    remote = FakeMCPTool("find", "doc", connector_id="office")
    remote.mcp_server_instructions = "Read the document ID first."
    catalog.replace_server("doc", [remote, FakeMCPTool("other", "doc", connector_id="office")])
    engine.prepare_tools()
    await discover(manager, tools, "other", "unacknowledged")
    manager.acknowledge_search_results([await discover(manager, tools, "find")])
    history = [Message(role="system", content="BASE"), Message(role="user", content="start")]
    fill_history(history)
    model = CompactionModel()
    events = [event async for event in run_agent_loop(
        llm=model, summary_llm=CompactionModel(), messages=history, tools=tools, max_steps=2,
        token_limit=8000, tool_exposure_manager=manager,
    )]
    assert any(isinstance(e, SummarizationEvent) for e in events)
    request, names = model.requests[0]
    assert names == ["tool_search", "call_tool", "find"]
    assert sum(remote.mcp_server_instructions in str(m.content) for m in request) == 1
    before = engine.prepare_tools()
    grants.clear()
    assert "find" not in engine.prepare_tools().native_route_names
    assert before.resolve_call(call("denied", "find", {}))[2]
    grants.add("office")
    catalog.mark_server_loading("doc")
    assert "find" not in engine.prepare_tools().native_route_names
    catalog.replace_server("doc", [FakeMCPTool("find", "doc", connector_id="office")])
    catalog.mark_server_ready("doc")
    assert before.resolve_call(target_call("stale", {}, "find"))[2]
    assert "find" not in engine.prepare_tools().native_route_names
    manager.acknowledge_search_results([await discover(manager, tools, "find", "replacement")])
    refreshed = engine.prepare_tools()
    assert "find" in refreshed.routed_targets and "find" not in refreshed.native_route_names


@pytest.mark.asyncio
async def test_compaction_rechecks_native_bindings_after_the_summary():
    engine, manager, tools, catalog = setup()
    catalog.replace_server("crm", [FakeMCPTool("lookup", "crm")])
    engine.prepare_tools()
    manager.acknowledge_search_results([await discover(manager, tools, "lookup")])
    history = [Message(role="system", content="BASE"), Message(role="user", content="start")]
    model = CompactionModel()

    class Reconnected(CompactionModel):
        async def generate_stream(self, **kwargs):
            catalog.replace_server("crm", [FakeMCPTool("lookup", "crm")])
            yield StreamEvent(type="text", delta="<summary>Earlier turns</summary>")
            yield StreamEvent(type="finish", finish_reason="stop")

        async def generate(self, **kwargs):
            catalog.replace_server("crm", [FakeMCPTool("lookup", "crm")])
            return await super().generate(**kwargs)

    for summary in (CompactionModel(), Reconnected()):
        fill_history(history)
        events = [event async for event in run_agent_loop(
            llm=model, summary_llm=summary, messages=history, tools=tools, max_steps=2,
            token_limit=8000, tool_exposure_manager=manager,
        )]
        assert any(isinstance(e, SummarizationEvent) for e in events)
    assert "lookup" in model.requests[0][1]
    assert "lookup" not in model.requests[-1][1]
    assert any("lookup" in str(m.content) for m in model.requests[-1][0] if m.name == "tool_descriptions")


@pytest.mark.asyncio
async def test_compaction_skips_unaffordable_definitions_without_losing_smaller_ones():
    engine, manager, tools, catalog = setup()
    catalog.replace_server("docs", [
        FakeMCPTool("large", "docs", parameters={"type": "object", "description": "x" * 34000}),
        FakeMCPTool("small", "docs"),
    ])
    engine.prepare_tools()
    for name in ("large", "small"):
        manager.acknowledge_search_results([await discover(manager, tools, name, name)])
    history = [Message(role="system", content="BASE"), Message(role="user", content="start")]
    fill_history(history)
    model = CompactionModel()
    events = [event async for event in run_agent_loop(
        llm=model, summary_llm=CompactionModel(), messages=history, tools=tools, max_steps=2,
        token_limit=8000, tool_exposure_manager=manager,
    )]
    assert any(isinstance(e, SummarizationEvent) for e in events)
    request, names = model.requests[0]
    assert names == ["tool_search", "call_tool", "small"]
    directory, = [json.loads(m.content) for m in request if m.name == "tool_descriptions"]
    assert directory["tool_catalog"]["mcp"]["docs"]["tools"] == {"large": ""}


@pytest.mark.asyncio
async def test_cancelled_compaction_does_not_change_the_native_tool_prefix():
    engine, manager, tools, _ = setup()
    before = engine.prepare_tools().definitions
    manager.acknowledge_search_results([await discover(manager, tools, Deferred.name)])
    history = [Message(role="system", content="BASE"), Message(role="user", content="start")]
    fill_history(history)
    cancelled = False

    class CancelSummary(CompactionModel):
        async def generate(self, **kwargs):
            nonlocal cancelled
            cancelled = True
            return await super().generate(**kwargs)

        async def generate_stream(self, messages, tools=None, **kwargs):
            nonlocal cancelled
            cancelled = True
            yield StreamEvent(type="text", delta="<summary>Interrupted</summary>")
            yield StreamEvent(type="finish", finish_reason="stop")

    events = [event async for event in run_agent_loop(
        llm=CompactionModel(), summary_llm=CancelSummary(), messages=history, tools=tools, max_steps=2,
        token_limit=8000, tool_exposure_manager=manager, is_cancelled=lambda: cancelled,
    )]
    assert cancelled and not any(isinstance(e, SummarizationEvent) for e in events)
    assert engine.prepare_tools().definitions == before
    assert Deferred.name in engine.prepare_tools().routed_targets


@pytest.mark.asyncio
async def test_committed_summary_keeps_the_log_and_next_turn_free_of_native_tool_descriptions(tmp_path):
    from dataclasses import replace

    from box_agent.agent import Agent
    from box_agent.session_log import SessionLog

    log = SessionLog.create(tmp_path / "sessions", session_id="native-tools", cwd=tmp_path)
    model = CompactionModel()
    try:
        agent = Agent(llm_client=model, system_prompt="BASE", tools=[Deferred()], session_log=log,
                      workspace_dir=str(tmp_path), deferred_mcp_loading_enabled=False, max_steps=3, token_limit=8000)
        agent.add_user_message("first")
        model.batches = [[call("discover", "tool_search", {"tool_names": [Deferred.name]})]]
        await agent.run()
        before = model.requests[-1][1]
        assert Deferred.name not in before
        fill_history(agent.messages)
        summary = CompactionModel(reply="<summary>Earlier turns</summary>")
        options = replace(agent.default_run_options(), summary_llm=summary)
        events = [e async for e in agent.run_events(options=options)]
        assert any(isinstance(e, SummarizationEvent) for e in events)
        assert model.requests[-1][1] == before + [Deferred.name]
        assert not any(Deferred.name in m.content for m in log.replay().messages if m.name == "tool_descriptions")
        agent.add_user_message("continue")
        model.batches = [[call("direct", Deferred.name, {"value": "ok"})]]
        events = [e async for e in agent.run_events(options=options)]
        assert any(isinstance(e, ToolCallResult) and e.tool_call_id == "direct" and e.success for e in events)
        assert model.requests[-1][1] == before + [Deferred.name]
    finally:
        log.close()


@pytest.mark.asyncio
async def test_stable_prefix_and_normal_target_result_after_recoverable_failure():
    _, manager, tools, _ = setup()
    requests = []
    inputs = {"value": "中文\\test"}
    batches = [
        [call("search", "tool_search", {"tool_names": [Deferred.name]}),
         target_call("early", inputs)],
        [target_call("invalid", {})],
        [target_call("ok", inputs)],
    ]

    class Model:
        async def generate_stream(self, messages, tools=None, **kwargs):
            requests.append({t.name: t.to_schema() for t in tools})
            if len(requests) <= len(batches):
                yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=batches[len(requests) - 1])
            else:
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="finish", finish_reason="stop")

    messages = [Message(role="system", content="test"), Message(role="user", content="run")]
    events = [event async for event in run_agent_loop(
        llm=Model(), messages=messages, tools=tools, max_steps=5, tool_exposure_manager=manager,
    )]
    assert len(requests) == 4 and all(req == requests[0] for req in requests)
    assert set(requests[0]) == {"tool_search", "call_tool"}
    assert "tool_ref" not in str(requests)
    results = {event.tool_call_id: event for event in events if isinstance(event, ToolCallResult)}
    payload = json.loads(results["search"].content)
    assert payload["tools"] == [
        {"name": Deferred.name, "description": Deferred.description, "input_schema": Deferred.parameters},
    ]
    assert set(payload) == {"tools"}
    assert not results["early"].success
    assert not results["invalid"].success
    assert results["invalid"].tool_name == Deferred.name
    assert "INVALID_TOOL_ARGUMENTS" in results["invalid"].error
    assert results["ok"].success and results["ok"].tool_name == Deferred.name
    assert results["ok"].content == inputs["value"]
    assert any(event.final_content == "done" for event in events if isinstance(event, DoneEvent))
    assert next(tc for msg in messages for tc in msg.tool_calls or [] if tc.id == "ok") == batches[2][0]


@pytest.mark.asyncio
async def test_delivery_is_bound_to_complete_projected_description_and_actual_target():
    engine, manager, tools, catalog = setup()
    remote = FakeMCPTool("lookup", "crm", connector_id="account")
    catalog.replace_server("crm", [remote])
    before = engine.prepare_tools()
    message = await discover(manager, tools, remote.name)
    invocation = target_call("run", {}, remote.name)
    altered = json.loads(message.content)
    altered["tools"][0]["description"] = "modified"
    for forged in (message.model_copy(update={"content": json.dumps(altered)}),
                   message.model_copy(update={"content": message.content[:20]}),
                   message.model_copy(update={"tool_call_id": "fake"})):
        manager.acknowledge_search_results([forged])
        assert not engine.prepare_tools().routed_targets
    manager.acknowledge_search_results([message])
    assert not before.routed_targets
    current = engine.prepare_tools()
    assert current.routed_targets[remote.name] is remote and not current.route_refs
    assert current.resolve_call(invocation)[1:] == (True, None)
    assert manager.restore_compacted_descriptions([message]) == [message]
    restored = manager.restore_compacted_descriptions([])
    assert json.loads(restored[0].content) == json.loads(message.content)["tools"][0]
    manager._allowed_connector_ids_provider = frozenset
    assert current.resolve_call(invocation)[2]
    manager._allowed_connector_ids_provider = None
    replacement = FakeMCPTool("lookup", "crm", connector_id="account")
    catalog.replace_server("crm", [replacement])
    assert current.resolve_call(invocation)[2] and not engine.prepare_tools().routed_targets
    fresh = await discover(manager, tools, remote.name, "fresh")
    assert json.loads(message.content)["tools"] == json.loads(fresh.content)["tools"]
    manager.acknowledge_search_results([message])
    assert not engine.prepare_tools().routed_targets
    manager.acknowledge_search_results([fresh])
    assert engine.prepare_tools().routed_targets[remote.name] is replacement


@pytest.mark.asyncio
async def test_call_tool_named_schema_and_strict_outer_fields():
    engine, manager, tools, _ = setup()
    schema = tools["call_tool"].parameters
    assert schema["required"] == ["name", "arguments"] and not schema["additionalProperties"]
    assert schema["properties"]["arguments"] == {"type": "object", "additionalProperties": True}
    engine.prepare_tools()
    manager.acknowledge_search_results([await discover(manager, tools, Deferred.name)])
    prepared = engine.prepare_tools()
    good = {"name": Deferred.name, "arguments": {"value": "ok"}}
    for bad in ({"tool_ref": "old", "arguments_json": "{}"}, {**good, "arguments": "{}"},
                {**good, "extra": True}, {"name": Deferred.name}, {**good, "name": " "},
                {**good, "name": "tool_search"}, {**good, "name": "call_tool"}):
        assert prepared.resolve_call(call("bad", "call_tool", bad))[2]
    assert prepared.resolve_call(call("good", "call_tool", good))[1:] == (True, None)


def test_required_tools_use_named_wrapper():
    engine, manager, _, catalog = setup()
    remote = FakeMCPTool("remote", "crm", always_load=True)
    catalog.replace_server("crm", [remote])
    engine.prepare_tools()
    descriptions = manager.pending_bootstrap_descriptions()
    assert "tool_ref" not in descriptions[0] and "input_schema" in descriptions[0]
    assert json.loads(descriptions[1])["tool_catalog"]["mcp"]["crm"]["tool_count"] == 1
    assert not engine.prepare_tools().routed_targets
    manager.ack_bootstrap_descriptions(descriptions)
    prepared = engine.prepare_tools()
    assert prepared.routed_targets[remote.name] is remote
    assert prepared.resolve_call(target_call("required", {}, remote.name))[1:] == (True, None)
    catalog.replace_server("crm", [FakeMCPTool("remote", "crm", always_load=True)])
    assert manager.pending_bootstrap_descriptions() == (descriptions[0],)
    assert not engine.prepare_tools().routed_targets


@pytest.mark.asyncio
async def test_catalog_names_omitted_schemas_and_conflicting_names_do_not_enable_routes():
    engine, manager, tools, catalog = setup()
    visible = FakeMCPTool("lookup", "crm")
    sibling = FakeMCPTool("other", "crm")
    oversized = FakeMCPTool("large", "crm", parameters={"type": "object", "description": "x" * 50000})
    catalog.replace_server("crm", [visible, sibling, oversized])
    engine.prepare_tools()
    message = await discover(manager, tools, "lookup")
    payload = json.loads(message.content)
    assert payload["total"] == payload["activate"] == 1 and "other" not in message.content
    manager.acknowledge_search_results([message])
    assert set(engine.prepare_tools().routed_targets) == {"lookup"}
    omitted = await tools["tool_search"].invoke({"tool_names": ["large"]})
    assert not omitted.success and "size limit" in json.loads(omitted.content)["error"]
    assert json.loads(omitted.content) == {"total": 1, "activate": 0, "error": omitted.error}
    assert set(engine.prepare_tools().routed_targets) == {"lookup"}
    catalog.replace_server("other", [FakeMCPTool("lookup", "other")])
    assert not engine.prepare_tools().routed_targets
    result = await tools["tool_search"].execute(tool_names=["lookup"])
    assert not result.success and "conflict" in json.loads(result.content)["error"]
    assert json.loads(result.content) == {"total": 2, "activate": 0, "error": result.error}


@pytest.mark.asyncio
@pytest.mark.parametrize("connector", [None, "stock"])
async def test_named_result_has_only_the_matched_definition_or_error(connector):
    engine, manager, tools, catalog = setup()
    target = FakeMCPTool("lookup", "crm", connector_id=connector)
    catalog.replace_server("crm", [target])
    engine.prepare_tools()
    message = await discover(manager, tools, "lookup")
    payload = json.loads(message.content)
    source = {"connector": "stock"} if connector else {"server_name": "crm"}
    assert payload == {"total": 1, "activate": 1, "tools": [
        {"name": "lookup", "description": target.description, "input_schema": target.parameters, **source},
    ]}
    manager.acknowledge_search_results([message])
    assert engine.prepare_tools().routed_targets["lookup"] is target
    missing = await tools["tool_search"].invoke({"tool_names": ["unknown"]})
    assert not missing.success and "unknown" in missing.error
    assert json.loads(missing.content) == {"total": 0, "activate": 0, "error": missing.error}


@pytest.mark.asyncio
async def test_keyword_counts_unique_visible_hits_before_top_k_and_reports_public_sources():
    engine, manager, tools, catalog = setup(allowed_ids=lambda: frozenset({"office"}))
    catalog.replace_server("warehouse", [
        FakeMCPTool("lookup_stock", "warehouse"), FakeMCPTool("reserve_stock", "warehouse"),
    ])
    catalog.replace_server("internal", [FakeMCPTool("stock_report", "internal", connector_id="office")])
    catalog.replace_server("private", [FakeMCPTool("stock_secret", "private", connector_id="hidden")])
    engine.prepare_tools()
    search = tools["tool_search"]
    args = {"queries": ["stock", "STOCK", "lookup_stock"], "top_k": 2}
    result = await search.invoke(args, context=ToolInvocationContext(parent_tool_call_id="two"))
    payload = json.loads(result.content)
    assert set(payload) == {"total", "activate", "tools"}
    assert payload["total"] == 3 and payload["activate"] == len(payload["tools"]) == 2
    manager.record_search_result("two", result.content)
    manager.acknowledge_search_results([Message(role="tool", name="tool_search", tool_call_id="two",
                                              content=result.content)])
    assert set(engine.prepare_tools().routed_targets) == {tool["name"] for tool in payload["tools"]}
    assert (await search.invoke(args)).content == result.content
    mixed = json.loads((await search.invoke({"tool_names": [
        Deferred.name, "lookup_stock", "stock_report", "stock_report", "unknown",
    ]})).content)
    assert mixed["total"] == mixed["activate"] == len(mixed["tools"]) == 3
    assert mixed["error"] == "No matching tools for unknown."
    local, mcp, connector = mixed["tools"]
    assert "server_name" not in local and "connector" not in local
    assert mcp["server_name"] == "warehouse" and "connector" not in mcp
    assert connector["connector"] == "office" and "server_name" not in connector
    assert "internal" not in str(mixed) and "private" not in str(mixed)
    for scope, expected in [({"server_name": "warehouse"}, 2), ({"connector": "office"}, 1)]:
        scoped = json.loads((await search.invoke(scope)).content)
        assert scoped["total"] == scoped["activate"] == len(scoped["tools"]) == expected
        assert all(set(item) == {"name", "description", "input_schema"} for item in scoped["tools"])


@pytest.mark.asyncio
async def test_companion_retrieved_outside_top_k_is_counted_once():
    engine, _, tools, catalog = setup()
    catalog.replace_server("playwright", [
        FakeMCPTool("managed_browser_navigate", "playwright"),
        FakeMCPTool("managed_browser_snapshot", "playwright"),
    ])
    engine.prepare_tools()
    for args in ({"tool_names": ["managed_browser_navigate"]}, {"queries": ["managed_browser"], "top_k": 1}):
        payload = json.loads((await tools["tool_search"].invoke(args)).content)
        assert [item["name"] for item in payload["tools"]] == ["managed_browser_navigate", "managed_browser_snapshot"]
        assert payload["total"] == payload["activate"] == 2


@pytest.mark.asyncio
async def test_first_ten_definitions_activate_and_other_hits_can_be_requested_by_name():
    engine, manager, tools, catalog = setup()
    names = [f"stock_{i:02}" for i in range(12)]
    catalog.replace_server("warehouse", [FakeMCPTool(name, "warehouse", f"Read {name}") for name in names])
    engine.prepare_tools()
    result = await tools["tool_search"].invoke(
        {"tool_names": names}, context=ToolInvocationContext(parent_tool_call_id="bulk"),
    )
    payload = json.loads(result.content)
    assert result.success and "error" not in payload
    assert payload["total"] == 12 and payload["activate"] == 10
    assert "10" in payload["notice"] and "tool_names" in payload["notice"]
    assert [item["name"] for item in payload["tools"][:10] if "input_schema" in item] == names[:10]
    assert payload["tools"][10:] == [
        {"name": name, "description": f"Read {name}", "server_name": "warehouse"} for name in names[10:]
    ]
    manager.record_search_result("bulk", result.content)
    manager.acknowledge_search_results([Message(role="tool", name="tool_search", tool_call_id="bulk",
                                              content=result.content)])
    assert set(engine.prepare_tools().routed_targets) == set(names[:10])
    assert {json.loads(message.content)["name"] for message in manager.restore_compacted_descriptions([])} == set(names[:10])
    followup = await discover(manager, tools, names[10], "followup")
    assert "input_schema" in json.loads(followup.content)["tools"][0]
    manager.acknowledge_search_results([followup])
    assert set(engine.prepare_tools().routed_targets) == set(names[:11])


@pytest.mark.asyncio
async def test_bulk_keyword_search_bounds_summary_text_and_keeps_loading_and_budget_notices():
    engine, _, tools, catalog = setup()
    catalog.replace_server("doc", [
        FakeMCPTool(f"stock_{n:04}", "doc", "report " * 50, connector_id="office") for n in range(500)
    ])
    catalog.mark_server_loading("slow")
    engine.prepare_tools()
    result = await tools["tool_search"].invoke({"queries": ["stock"], "top_k": 500})
    payload = json.loads(result.content)
    assert result.success and len(result.content) < 64_000
    assert payload["total"] == 500 and payload["activate"] == 10
    assert 10 < len(payload["tools"]) < 500
    assert all(set(item) == {"name", "description", "connector"} and item["connector"] == "office"
               for item in payload["tools"][10:])
    assert "loading" in payload["notice"] and "budget" in payload["notice"]
    assert f"{500 - len(payload['tools'])} more" in payload["notice"]
    limited = json.loads((await tools["tool_search"].invoke({"queries": ["stock"], "top_k": 3})).content)
    assert limited["total"] == 500 and limited["activate"] == len(limited["tools"]) == 3
    assert "budget" not in limited["notice"]


@pytest.mark.asyncio
async def test_service_size_limit_counts_only_delivered_tools_as_activated():
    engine, _, tools, catalog = setup()
    catalog.replace_server("reports", [
        FakeMCPTool(name, "reports", parameters={"type": "object", "description": "x" * 26000})
        for name in ("first", "second")
    ])
    engine.prepare_tools()
    result = await tools["tool_search"].invoke({"server_name": "reports"})
    payload = json.loads(result.content)
    assert result.success and "error" not in payload and "budget" in payload["notice"]
    assert payload["total"] == 2 and payload["activate"] == 1
    assert "input_schema" in payload["tools"][0]
    assert payload["tools"][1] == {"name": "second", "description": ""}
    exact = json.loads((await tools["tool_search"].invoke({"tool_names": ["second"]})).content)
    assert "input_schema" in exact["tools"][0] and "notice" not in exact


@pytest.mark.asyncio
async def test_multiple_definitions_keep_schema_examples_without_generating_calls():
    engine, _, tools, catalog = setup()
    schema = {"type": "object", "required": ["sku"], "examples": [{"sku": "DEMO-01"}]}
    stock = FakeMCPTool("stock", "warehouse", connector_id="stores", parameters=schema)
    reserve = FakeMCPTool("reserve", "warehouse", connector_id="stores")
    other = FakeMCPTool("other", "shipping", connector_id="stores")
    catalog.replace_server("warehouse", [stock, reserve])
    catalog.replace_server("shipping", [other])
    search = tools["tool_search"]
    engine.prepare_tools()
    payload = json.loads((await search.execute(tool_names=["stock", "reserve"])).content)
    assert {item["name"] for item in payload["tools"]} == {"stock", "reserve"}
    assert "other" not in str(payload)
    assert next(item for item in payload["tools"] if item["name"] == "stock")["input_schema"] == schema
    assert set(payload) == {"total", "activate", "tools"}
    assert payload["total"] == payload["activate"] == 2


def test_catalog_lists_visible_names_before_search_and_tracks_the_latest_snapshot():
    grants = {"sales"}
    engine, manager, _, catalog = setup(allowed_ids=lambda: frozenset(grants))
    catalog.replace_server("sales", [
        FakeMCPTool("lookup", "sales", "Private schema details"),
        FakeMCPTool("hidden", "sales"),
        FakeMCPTool("forbidden", "sales", connector_id="blocked"),
        FakeMCPTool("quote", "sales", connector_id="sales"),
        FakeMCPTool("duplicate", "sales"),
    ])
    catalog.replace_server("another", [FakeMCPTool("duplicate", "another")])
    first = engine.prepare_tools(is_tool_visible=lambda name: name != "hidden")
    history = []

    def snapshot():
        text, = manager.pending_bootstrap_descriptions(visible_history=history)
        history.append(Message(role="user", source="runtime", name="tool_descriptions", content=text))
        manager.ack_bootstrap_descriptions([text])
        assert not manager.pending_bootstrap_descriptions(visible_history=history)
        return json.loads(text)["tool_catalog"]

    initial = snapshot()
    assert set(initial["local"]) == {"append_file"}
    assert initial["mcp"] == {"sales": {"description": "Private schema details", "tool_count": 1,
                                        "tools": {"lookup": "Private schema details"}}}
    assert set(initial["connectors"]) == {"sales"}
    assert initial["connectors"]["sales"]["tool_count"] == 1
    assert initial["connectors"]["sales"]["tools"] == {"quote": ""}
    assert not manager.delivered_refs() and not manager._activated
    grants.clear()
    catalog.mark_server_loading("sales")
    assert snapshot() == {"local": initial["local"]}
    catalog.mark_server_ready("sales")
    assert snapshot() == {"local": initial["local"], "mcp": initial["mcp"]}
    grants.add("sales")
    assert snapshot() == initial  # A previous identical snapshot must not suppress this update.
    history.clear()
    assert snapshot() == initial
    after = engine.prepare_tools()
    assert first.definitions == after.definitions and not after.routed_targets


@pytest.mark.asyncio
async def test_catalog_budget_preserves_service_summaries_and_does_not_unlock_routes():
    from box_agent.llm.token_estimator import estimate_text_tokens

    engine, manager, tools, catalog = setup(statuses=lambda: [
        {"name": "crm", "state": "connected", "description": "客户管理", "tool_count": 999},
    ])
    names = {f"mcp__crm__lookup_{i:04d}" for i in range(600)}
    catalog.replace_server("crm", [FakeMCPTool(name, "crm", "客户信息查询" * 100) for name in names])
    catalog.replace_server("team", [FakeMCPTool("list_members", "team", "列出成员\n参数说明")])
    catalog.replace_server("meetings", [FakeMCPTool("list_meetings", "meetings", "管理会议",
                                                   connector_id="work", connector_name="办公")])
    catalog.replace_server("calendar", [FakeMCPTool("list_events", "calendar", "管理日程",
                                                   connector_id="work", connector_name="办公")])
    engine.prepare_tools()
    text, = manager.pending_bootstrap_descriptions(visible_history=[])
    directory = json.loads(text)["tool_catalog"]
    assert directory["mcp"]["crm"] == {"description": "客户管理", "tool_count": len(names)}
    assert directory["mcp"]["team"]["tools"] == {"list_members": "列出成员"}
    assert set(directory["mcp"]) == {"crm", "team"}
    work = directory["connectors"]["work"]
    assert work["name"] == "办公" and work["tool_count"] == 2
    assert work["tools"] == {"list_events": "管理日程", "list_meetings": "管理会议"}
    assert estimate_text_tokens(Message(role="user", source="runtime", runtime_kind="tool_descriptions",
                                        content=text).model_content()) <= 2000
    assert not manager.delivered_refs()
    assert (await tools["tool_search"].invoke({"tool_names": [min(names)]})).success


def test_large_connector_is_summarized_and_other_services_keep_complete_tools():
    engine, manager, _, catalog = setup()
    catalog.replace_server("meetings", [
        FakeMCPTool(f"meeting_{i}", "meetings", "查找会议纪要", connector_id="work", connector_name="办公")
        for i in range(250)
    ])
    catalog.replace_server("team", [FakeMCPTool("list_members", "team", "列出成员")])
    engine.prepare_tools()
    text, = manager.pending_bootstrap_descriptions(visible_history=[])
    directory = json.loads(text)["tool_catalog"]
    assert directory["connectors"]["work"] == {
        "name": "办公", "status": "connected", "description": "查找会议纪要", "tool_count": 250,
    }
    assert directory["mcp"]["team"]["tools"] == {"list_members": "列出成员"}


def test_catalog_many_services_has_bounded_headers_and_reports_missing_groups():
    from box_agent.llm.token_estimator import estimate_text_tokens
    from box_agent.tools.tool_catalog import render_tool_catalog

    services = {f"service-{i}": {"name": "服务" * 12, "description": "查询仓库" * 80, "status": "disabled"}
                for i in range(200)}
    text = render_tool_catalog([], [], connectors=services, server_descriptions={})
    payload = json.loads(text)
    groups = payload["tool_catalog"]["connectors"]
    assert groups and len(groups) + payload["omitted_groups"] == len(services)
    assert all(item["tool_count"] == 0 and item["description"] and "tools" not in item for item in groups.values())
    message = Message(role="user", source="runtime", runtime_kind="tool_descriptions", content=text)
    assert estimate_text_tokens(message.model_content()) <= 2000


@pytest.mark.asyncio
async def test_loading_notice_only_when_pending_servers_can_affect_the_search():
    engine, _, tools, catalog = setup()
    catalog.replace_server("warehouse", [FakeMCPTool("stock_lookup", "warehouse")])
    catalog.replace_server("doc", [FakeMCPTool("stock_report", "doc", connector_id="office")])
    catalog.mark_server_loading("slow")
    engine.prepare_tools()
    search = tools["tool_search"]
    partial = json.loads((await search.invoke({"queries": ["stock"]})).content)
    assert "loading" in partial["notice"] and "error" not in partial
    assert partial["total"] == 2 and partial["activate"] == 1
    for scope in ({"server_name": "warehouse"}, {"connector": "office"}):
        for criteria, expected in (({}, 1), ({"queries": ["stock"]}, 1),
                                   ({"queries": ["unknown"]}, 0), ({"tool_names": ["unknown"]}, 0)):
            scoped = json.loads((await search.invoke({**scope, **criteria})).content)
            assert "notice" not in scoped and "loading" not in scoped.get("error", "")
            assert scoped["activate"] == expected
            assert ("error" in scoped) == (expected == 0)
    found = await search.invoke({"tool_names": ["stock_lookup"]})
    assert "notice" not in json.loads(found.content)
    waiting = await search.invoke({"server_name": "slow"})
    assert not waiting.success and "loading" in waiting.error
    catalog.mark_server_ready("slow")
    assert "notice" not in json.loads((await search.invoke({"queries": ["stock"]})).content)


@pytest.mark.asyncio
async def test_connector_loading_notice_follows_its_own_reconnecting_server():
    engine, _, tools, catalog = setup()
    for server in ("docs", "mail"):
        catalog.replace_server(server, [FakeMCPTool(f"read_{server}", server, connector_id="office")])
    catalog.mark_server_loading("other")
    catalog.mark_server_loading("mail")
    catalog.remove_server("mail")
    engine.prepare_tools()
    search = tools["tool_search"]
    partial = json.loads((await search.invoke({"connector": "office"})).content)
    assert [item["name"] for item in partial["tools"]] == ["read_docs"]
    assert "loading" in partial["notice"]
    assert "notice" not in json.loads((await search.invoke({"server_name": "docs"})).content)
    catalog.replace_server("mail", [FakeMCPTool("read_mail", "mail", connector_id="office")])
    catalog.mark_server_ready("mail")
    ready = json.loads((await search.invoke({"connector": "office"})).content)
    assert ready["activate"] == 2 and "notice" not in ready


@pytest.mark.asyncio
@pytest.mark.parametrize("loading", [False, True])
async def test_exact_search_lists_all_unmatched_names_within_the_text_budget(loading):
    engine, _, tools, catalog = setup()
    if loading:
        catalog.mark_server_loading("slow")
    engine.prepare_tools()
    missing = [f"unknown_{i:02}" for i in range(15)] + ["long_" + "a" * 300]
    result = await tools["tool_search"].invoke({"tool_names": [*missing, Deferred.name]})
    payload = json.loads(result.content)
    assert result.success and payload["total"] == payload["activate"] == 1
    assert payload["tools"][0]["name"] == Deferred.name
    assert ("loading" in payload["error"]) is loading
    assert ", ".join(missing) in payload["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("loading", [False, True])
async def test_long_error_counts_whole_names_omitted_after_json_escaping(loading):
    engine, _, tools, catalog = setup()
    if loading:
        catalog.mark_loading()
    engine.prepare_tools()
    names = [f"unknown_{i:03}_" + '"' * 100 for i in range(80)]
    result = await tools["tool_search"].invoke({"tool_names": names})
    assert not result.success and len(result.content) < 4300
    payload = json.loads(result.content)
    assert payload == {"total": 0, "activate": 0, "error": result.error}
    shown = sum(name in result.error for name in names)
    assert 12 < shown < len(names)
    assert f"{len(names) - shown} more" in result.error
    assert result.error.count("unknown_") == shown


@pytest.mark.asyncio
async def test_partial_result_keeps_matched_schema_and_specific_error():
    engine, manager, tools, catalog = setup()
    catalog.mark_server_loading("slow")
    engine.prepare_tools()
    result = await tools["tool_search"].invoke(
        {"tool_names": [Deferred.name, "notyet"]}, context=ToolInvocationContext(parent_tool_call_id="partial"),
    )
    payload = json.loads(result.content)
    assert result.success and set(payload) == {"total", "activate", "tools", "error"}
    assert payload["total"] == payload["activate"] == 1
    assert "notyet" in payload["error"] and "loading" in payload["error"]
    manager.record_search_result("partial", result.content)
    manager.acknowledge_search_results([Message(role="tool", name="tool_search", tool_call_id="partial",
                                              content=result.content)])
    assert set(engine.prepare_tools().routed_targets) == {Deferred.name}


@pytest.mark.asyncio
async def test_missing_then_successful_queries_in_same_turn():
    _, manager, tools, _ = setup()
    steps = [call("miss", "tool_search", {"queries": ["zzzzz"]}),
             call("hit", "tool_search", {"queries": ["append_file"]}),
             target_call("run", {"value": "ok"})]
    requests = []

    class Model:
        async def generate_stream(self, messages, tools=None, **kwargs):
            requests.append(list(messages))
            if len(requests) <= len(steps):
                yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[steps[len(requests) - 1]])
            else:
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="finish", finish_reason="stop")

    events = [event async for event in run_agent_loop(
        llm=Model(), messages=[Message(role="user", content="append")], tools=tools,
        max_steps=5, tool_exposure_manager=manager,
    )]
    results = {e.tool_call_id: e for e in events if isinstance(e, ToolCallResult)}
    assert not results["miss"].success
    error = next(m.content for m in requests[1] if m.tool_call_id == "miss")
    assert json.loads(error) == {"total": 0, "activate": 0, "error": results["miss"].error}
    assert results["hit"].success and results["run"].content == "ok"
    for messages in requests:
        catalog, = [m for m in messages if m.name == "tool_descriptions"]
        assert catalog.source == "runtime" and catalog.role == "user"
        assert catalog.model_content() == (
            "<system-reminder>\n<available_deferred_tools>\nLocal (1 tool)\n- append_file\n"
            "</available_deferred_tools>\n</system-reminder>"
        )


@pytest.mark.asyncio
async def test_named_discovery_omits_legacy_call_examples_and_retains_routing():
    engine, manager, tools, _ = setup()
    target = tools[Deferred.name]
    target.call_example_arguments = {"value": "sample"}
    engine.prepare_tools()
    message = await discover(manager, tools, target.name)
    payload = json.loads(message.content)
    assert set(payload) == {"tools"}
    assert "call_examples" not in payload and "example_arguments" not in payload["tools"][0]
    assert not engine.prepare_tools().routed_targets
    manager.acknowledge_search_results([message])
    assert engine.prepare_tools().routed_targets[target.name] is target


@pytest.mark.asyncio
async def test_unavailable_mcp_has_only_a_safe_recovery_error_until_connected():
    engine, manager, tools, catalog = setup(statuses=lambda: [
        {"name": "warehouse", "state": "failed", "auth_status": 401,
         "description": "Inventory service", "error": "private credentials"},
    ])
    engine.prepare_tools()
    search = tools["tool_search"]
    before, = manager.pending_bootstrap_descriptions(visible_history=[])
    assert "warehouse" not in before
    result = await search.invoke({"queries": ["inventory"]})
    assert not result.success and json.loads(result.content) == {"total": 0, "activate": 0, "error": result.error}
    assert "warehouse" in result.error and "reauthorize" in result.error and "private" not in result.content
    assert not manager.delivered_refs()
    stock = FakeMCPTool("lookup_stock", "warehouse", "Inventory service")
    stock.mcp_server_instructions = "Use a warehouse ID."
    catalog.replace_server("warehouse", [stock])
    after, = manager.pending_bootstrap_descriptions(visible_history=[])
    assert json.loads(after)["tool_catalog"]["mcp"]["warehouse"]["tools"] == {"lookup_stock": "Inventory service"}
    result = await search.invoke({"queries": ["inventory"]})
    payload = json.loads(result.content)
    assert result.success and set(payload) == {"total", "activate", "tools", "mcp_server_instructions"}
    assert payload["total"] == payload["activate"] == 1
    assert payload["tools"][0]["name"] == stock.name
    assert payload["mcp_server_instructions"][0]["instructions"] == stock.mcp_server_instructions


@pytest.mark.asyncio
async def test_legacy_keyword_is_normalized_only_at_invocation_without_mutating_history():
    engine, _, tools, _ = setup()
    engine.prepare_tools()
    search = tools["tool_search"]
    arguments = {"query": "append_file"}
    before = await search.invoke(arguments)
    after = await search.invoke({"queries": ["append_file"]})
    assert before.success and before.content == after.content
    assert arguments == {"query": "append_file"}
    assert "query" not in search.parameters["properties"]
    for invalid in ({}, {"queries": [" "]}, {"queries": "append_file"}, {"queries": []}):
        assert not (await search.invoke(invalid)).success


@pytest.mark.asyncio
async def test_unavailable_connector_status_preserves_other_catalog_entries_and_recovers():
    unavailable = True

    def grants():
        if unavailable:
            raise OSError("private host error")
        return frozenset({"stock"})

    engine, manager, tools, catalog = setup(allowed_ids=grants)
    catalog.replace_server("stock", [FakeMCPTool("reserve", "stock", connector_id="stock")])
    engine.prepare_tools()
    text, = manager.pending_bootstrap_descriptions(visible_history=[])
    assert set(json.loads(text)["tool_catalog"]) == {"local"}
    assert json.loads(text)["error"] == "Connector status unavailable."
    assert not manager.delivered_refs()
    denied = await tools["tool_search"].invoke({"connector": "stock"})
    assert not denied.success and denied.error == "Connector status unavailable."
    assert (await tools["tool_search"].invoke({"tool_names": ["append_file"]})).success
    unavailable = False
    history = [Message(role="user", source="runtime", name="tool_descriptions", content=text)]
    fresh, = manager.pending_bootstrap_descriptions(visible_history=history)
    assert set(json.loads(fresh)["tool_catalog"]["connectors"]["stock"]["tools"]) == {"reserve"}
    assert (await tools["tool_search"].invoke({"tool_names": ["reserve"]})).success
