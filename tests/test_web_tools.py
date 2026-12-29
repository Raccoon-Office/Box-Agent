"""First-party web schemas are available independently of MCP readiness."""

import asyncio
from collections import OrderedDict
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from box_agent.mcp_servers.web_extract import WebExtractTool
from box_agent.tools import mcp_loader, web_tools
from box_agent.tools.base import ToolInvocationContext, ToolResult, bind_tool_cancellation
from box_agent.tools.engine.execution import stream_tool_invocation
from box_agent.tools.mcp_tool_catalog import MCPToolCatalog
from box_agent.tools.web_tools import FirstPartyWebTool, create_web_tools
from tests.test_mcp_tool_search import FakeMCPTool


@pytest.fixture
def web_backend(monkeypatch):
    catalog = MCPToolCatalog()
    wait = AsyncMock()
    monkeypatch.setattr(web_tools, "get_mcp_tool_catalog", lambda: catalog)
    monkeypatch.setattr(mcp_loader, "wait_for_mcp_server", wait, raising=False)
    return catalog, wait


def test_schemas_are_available_before_connecting(web_backend, monkeypatch):
    _, wait = web_backend
    search = FirstPartyWebTool("web_search")
    extract = FirstPartyWebTool("web_extract")
    assert search.parameters == mcp_loader.HOSTED_WEB_SEARCH_PARAMETERS
    assert extract.parameters == WebExtractTool(llm=None).parameters
    assert {search.to_schema()["name"], extract.to_schema()["name"]} == {
        "web_search", "web_extract",
    }
    assert search.reserved_mcp_entrypoint and extract.reserved_mcp_entrypoint
    assert getattr(search, "mcp_tool_id", None) is None
    assert search.execution_tool_id == "mcp:mcp-server-askecho-search-infinity/web_search"
    assert extract.execution_tool_id == "mcp:box-agent-web-extract/web_extract"
    assert search.server_name == mcp_loader.HOSTED_WEB_SEARCH_SERVER_NAME
    assert search.transient_followup_allowed is mcp_loader.MCPTool(
        "web_search", "", {}, SimpleNamespace(), server_name=search.server_name,
    ).transient_followup_allowed
    monkeypatch.setattr(web_tools, "allowed_mcp_result_adapters", lambda **kwargs: ("followup",))
    assert search.transient_followup_allowed
    search.parameters["required"].clear()
    assert search.parameters["required"] == ["query"]
    wait.assert_not_called()


@pytest.mark.asyncio
async def test_only_invocation_waits_then_forwards_arguments_and_context(web_backend):
    catalog, wait = web_backend
    backend = FakeMCPTool("web_search", mcp_loader.HOSTED_WEB_SEARCH_SERVER_NAME)
    expected = ToolResult(success=True, content="real backend result")
    backend.invoke = AsyncMock(return_value=expected)
    catalog.replace_server(backend.server_name, [backend])
    proxy = FirstPartyWebTool("web_search")
    context = ToolInvocationContext(parent_tool_call_id="outer")
    arguments = {"Query": "Iceland", "SearchType": "image", "count": 3}
    assert await proxy.invoke(arguments, context=context) is expected
    wait.assert_awaited_once_with(backend.server_name)
    backend.invoke.assert_awaited_once_with(arguments, context=context)


@pytest.mark.asyncio
async def test_cancelling_one_call_preserves_shared_connection_loading(web_backend, monkeypatch):
    catalog, _ = web_backend
    started = asyncio.Event()
    ready = asyncio.Event()

    async def load():
        await ready.wait()
        backend = FakeMCPTool("web_extract", "box-agent-web-extract")
        catalog.replace_server(backend.server_name, [backend])

    shared = asyncio.create_task(load())

    async def wait(server_name):
        started.set()
        await asyncio.shield(shared)

    monkeypatch.setattr(mcp_loader, "wait_for_mcp_server", wait)
    proxy = FirstPartyWebTool("web_extract")
    cancel = asyncio.Event()

    async def invoke():
        return [record async for record in stream_tool_invocation(
            proxy, {"url": "https://example.org"}, is_cancelled=cancel.is_set,
        )]

    first = asyncio.create_task(invoke())
    try:
        await asyncio.wait_for(started.wait(), 2)
        cancel.set()
        records = await asyncio.wait_for(first, 2)
        assert not records[-1].result.success and "cancelled" in records[-1].result.error
        assert not shared.done()
    finally:
        ready.set()
        first.cancel()
        await asyncio.gather(first, shared, return_exceptions=True)
    assert (await proxy.invoke({"url": "https://example.org"})).success


@pytest.mark.asyncio
async def test_each_call_resolves_the_current_backend_after_reconnection(web_backend):
    catalog, _ = web_backend
    original = FakeMCPTool("web_extract", "box-agent-web-extract")
    replacement = FakeMCPTool("web_extract", original.server_name)
    proxy = FirstPartyWebTool("web_extract")
    original_schema = proxy.to_schema()
    catalog.replace_server(original.server_name, [original])
    assert (await proxy.invoke({"url": "https://example.org"})).success
    catalog.replace_server(replacement.server_name, [replacement])
    assert (await proxy.execute(url="https://example.org")).success
    assert (original.calls, replacement.calls) == (1, 1)
    assert proxy.execution_tool_id == original.mcp_tool_id == replacement.mcp_tool_id
    assert proxy.to_schema() == original_schema


def test_backend_identity_metadata_preserves_native_and_local_classification(web_backend):
    from box_agent.tools.base import Tool
    from box_agent.tools.engine.engine import DefaultToolEngine

    class LocalTool(Tool):
        name = "local"
        description = "Local fixture"
        parameters = {"type": "object", "properties": {}}

    local = LocalTool()
    native = FakeMCPTool("lookup", "example")
    native.execution_tool_id = "ignored-delegated-id"
    proxy = FirstPartyWebTool("web_extract")
    prepared = DefaultToolEngine(tools={
        tool.name: tool for tool in (local, native, proxy)
    }).prepare_tools()
    assert prepared.target_identity(local.name) == (None, None)
    assert prepared.target_identity(native.name) == (native.mcp_tool_id, native.server_name)
    assert prepared.target_identity(proxy.name) == (proxy.execution_tool_id, proxy.server_name)
    assert getattr(proxy, "mcp_tool_id", None) is None
    assert prepared.validate_call(proxy.name) is None
    proxy.mcp_tool_id = proxy.execution_tool_id
    assert prepared.validate_call(proxy.name) is not None


def test_backend_identity_is_frozen_with_the_request(web_backend, monkeypatch):
    from box_agent.tools.engine.contracts import ToolDefinitionView

    proxy = FirstPartyWebTool("web_search")
    definition = ToolDefinitionView.from_tool(proxy)
    monkeypatch.setattr(
        FirstPartyWebTool, "execution_tool_id",
        property(lambda tool: "mcp:changed/web_search"),
    )
    assert not definition.matches_target(proxy)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["missing", "third-party", "connector", "wrong-remote", "conflict"])
async def test_unavailable_or_mismatched_backend_never_executes(web_backend, kind):
    catalog, _ = web_backend
    server = "other" if kind == "third-party" else "box-agent-web-extract"
    backend = FakeMCPTool(
        "web_extract", server,
        connector_id="other" if kind == "connector" else None,
        remote_name="other" if kind == "wrong-remote" else "web_extract",
    )
    if kind != "missing":
        catalog.replace_server(server, [backend])
    if kind == "conflict":
        catalog.replace_server("duplicate", [FakeMCPTool("web_extract", "duplicate")])
    result = await FirstPartyWebTool("web_extract").invoke({"url": "https://example.org"})
    assert not result.success and "WEB_TOOL_UNAVAILABLE" in result.error
    assert backend.calls == 0


@pytest.mark.asyncio
async def test_connection_failure_is_reported_and_next_call_can_retry(web_backend):
    catalog, wait = web_backend
    wait.side_effect = [RuntimeError("connection failed"), None]
    proxy = FirstPartyWebTool("web_extract")
    first = await proxy.invoke({"url": "https://example.org"})
    assert not first.success and "connection failed" in first.error
    backend = FakeMCPTool("web_extract", "box-agent-web-extract")
    catalog.replace_server(backend.server_name, [backend])
    assert (await proxy.invoke({"url": "https://example.org"})).success
    assert backend.calls == 1


@pytest.mark.asyncio
async def test_cancelled_context_stops_before_backend_execution(web_backend):
    catalog, _ = web_backend
    backend = FakeMCPTool("web_extract", "box-agent-web-extract")
    catalog.replace_server(backend.server_name, [backend])
    with bind_tool_cancellation(lambda: True):
        result = await FirstPartyWebTool("web_extract").invoke({"url": "https://example.org"})
    assert not result.success and "TOOL_EXECUTION_CANCELLED" in result.error
    assert result._invocation_rejected
    assert backend.calls == 0


def test_factory_registers_only_enabled_first_party_definitions(tmp_path, monkeypatch):
    for key in ("BOX_AGENT_USER_MCP_CONFIG_PATH", "BOX_AGENT_SYSTEM_MCP_CONFIG_PATH", "BOX_AGENT_CONNECTOR_MCP_CONFIG_PATH"):
        monkeypatch.delenv(key, raising=False)
    config = tmp_path / "mcp.json"
    config.write_text(json.dumps({"mcpServers": {
        mcp_loader.HOSTED_WEB_SEARCH_SERVER_NAME: {"url": "https://example.org/mcp"},
        "box-agent-web-extract": {"command": "fake", "disabled": True},
        "third-party": {"command": "fake"},
    }}))
    assert [tool.name for tool in create_web_tools(str(config))] == ["web_search"]
    assert create_web_tools(str(tmp_path / "missing.json")) == []
    config.write_text("invalid json")
    assert create_web_tools(str(config)) == []


def test_factory_rejects_connector_owned_lookalikes(monkeypatch):
    definitions = {
        "box-agent-web-extract": SimpleNamespace(
            connector_id="third-party", config={"command": "fake"},
        ),
    }
    monkeypatch.setattr(mcp_loader, "_resolve_registered_sources", lambda path: definitions)
    assert create_web_tools("unused.json") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred_mcp", [False, True], ids=["eager", "deferred"])
@pytest.mark.parametrize(("name", "server", "arguments"), [
    ("web_search", mcp_loader.HOSTED_WEB_SEARCH_SERVER_NAME, {"query": "Iceland"}),
    ("web_extract", "box-agent-web-extract", {"url": "https://example.org"}),
])
async def test_engine_preserves_web_backend_and_charges_one_invocation(
    web_backend, deferred_mcp, name, server, arguments, tmp_path,
):
    from box_agent.events import ToolCallResult, ToolCallStart
    from box_agent.hooks import BaseHook
    from box_agent.runtime import run_agent_loop
    from box_agent.schema import FunctionCall, LLMResponse, Message, ToolCall
    from box_agent.session_trace import SessionTraceWriter, scoped_session_trace
    from box_agent.tools.delegated_budget import DelegatedBudget, bind_budgets
    from box_agent.tools.engine.engine import DefaultToolEngine
    from box_agent.tools.mcp_tool_search import MCPToolExposureManager, ToolSearchTool
    from tests.test_mcp_tool_search import MockLLM

    catalog, _ = web_backend
    backend = FakeMCPTool(name, server)
    catalog.replace_server(backend.server_name, [backend])
    activated = OrderedDict()
    manager = MCPToolExposureManager(catalog, activated, deferred_mcp=deferred_mcp)
    manager.enable_stable_prefix(ToolSearchTool(catalog, activated))
    tools = {name: FirstPartyWebTool(name)}
    prepared = DefaultToolEngine(tools=tools, tool_exposure=manager).prepare_tools()
    assert [definition.name for definition in prepared.definitions] == [name]
    assert prepared.validate_call(name) is None
    assert prepared.target_identity(name) == (backend.mcp_tool_id, server)
    assert catalog.get_by_model_name(name).tool is backend

    starts = []

    class Hook(BaseHook):
        async def on_tool_start(self, *, tool_call_id, tool_name, arguments):
            starts.append((tool_call_id, tool_name, arguments))

    call_id = f"call-{name}"
    llm = MockLLM([
        LLMResponse(content="", finish_reason="tool_use", tool_calls=[ToolCall(
            id=call_id, type="function", function=FunctionCall(
                name=name, arguments=arguments,
            ),
        )]),
        LLMResponse(content="done", finish_reason="stop"),
    ])
    budget = DelegatedBudget(1)
    writer = SessionTraceWriter(
        session_id="metadata", acp_session_id="fixture", trace_dir=tmp_path, enabled=True,
    )
    with bind_budgets((budget,)):
        stream = run_agent_loop(
            llm=llm, tools=tools, tool_exposure_manager=manager,
            messages=[Message(role="user", content="Extract the page.")],
            hooks=[Hook()], max_steps=2, max_tool_calls=1,
        )
        events = [event async for event in scoped_session_trace(
            stream, writer=writer, turn_id="metadata",
        )]
    results = [event for event in events if isinstance(event, ToolCallResult)]
    assert llm.offered_names[0] == [name]
    assert len(results) == 1 and results[0].success
    execution_events = [event for event in events if isinstance(event, (ToolCallStart, ToolCallResult))]
    assert len(execution_events) == 2
    for event in execution_events:
        assert (event.tool_call_id, event.tool_name, event.tool_id, event.server_name) == (
            call_id, name, backend.mcp_tool_id, server,
        )
    records = [json.loads(line) for line in writer.file_path.read_text().splitlines()]
    trace_events = [record for record in records if record["event"] in {"tool.request", "tool.response"}]
    assert len(trace_events) == 2
    for record in trace_events:
        assert record["tool_call_id"] == call_id
        assert record["data"]["tool_id"] == backend.mcp_tool_id
        assert record["data"]["server_name"] == server
    assert backend.calls == budget.used == 1
    assert starts == [(call_id, name, arguments)]


@pytest.mark.asyncio
async def test_search_policy_blocks_stale_facade_and_hosted_alias(web_backend):
    from box_agent.tools.engine.preparation import prepare_tools
    from box_agent.tools.mcp_tool_search import MCPToolExposureManager, ToolSearchTool
    from box_agent.tools.web_search_policy import web_search_turn

    catalog, wait = web_backend
    proxy = FirstPartyWebTool("web_search")
    alias = mcp_loader.MCPTool("lookup", "Search", {"type": "object"}, object(),
                               server_name=proxy.server_name, remote_name="web_search")
    catalog.replace_server(alias.server_name, [alias])
    active = OrderedDict()
    manager = MCPToolExposureManager(catalog, active)
    discovery = ToolSearchTool(catalog, active, local_tools_provider=lambda: [proxy])
    with web_search_turn(False):
        assert not prepare_tools([proxy, alias]).targets
        for tool in (proxy, alias):
            assert manager.validate_call(tool.name, None, tool)
            result = await tool.execute(query="Iceland")
            assert not result.success and result._invocation_rejected
            assert result.raw_output == {"code": "WEB_SEARCH_DISABLED"}
        wait.assert_not_awaited()
        rejected = await alias.invoke({"query": "Iceland"})
        assert rejected.raw_output == {"code": "WEB_SEARCH_DISABLED"}
        assert "web_search" not in manager.inherited_tools({proxy.name: proxy})
        result = await discovery.execute(tool_names=["web_search", "lookup"])
        payload = json.loads(result.content)
        assert not payload["activated"]
        assert set(payload["missing"]) == {"web_search", "lookup"}
        assert not payload.get("summaries")
        assert proxy.description not in result.content
        with web_search_turn(True):
            assert not prepare_tools([proxy]).targets
    assert prepare_tools([proxy]).targets["web_search"] is proxy


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [2, 3])
async def test_search_discovery_and_previous_route_follow_turn_permission(version):
    from box_agent.schema import FunctionCall, Message, ToolCall
    from box_agent.tools.engine.preparation import prepare_tools
    from box_agent.tools.mcp_tool_search import MCPToolExposureManager, ToolSearchTool
    from box_agent.tools.web_search_policy import web_search_turn

    catalog, active = MCPToolCatalog(), OrderedDict()
    proxy = FirstPartyWebTool("web_search")
    alias = FakeMCPTool("lookup", proxy.server_name, "Hosted search probe", remote_name=proxy.name)
    catalog.replace_server(alias.server_name, [alias])
    manager = MCPToolExposureManager(catalog, active)
    discovery = ToolSearchTool(catalog, active)
    manager.enable_stable_prefix(discovery, version=version)
    key = "activated" if version == 2 else "tools"

    def prepare():
        return prepare_tools([proxy, discovery], tool_exposure=manager)

    with web_search_turn(True):
        assert proxy.name in prepare().targets
        found = await discovery.invoke(
            {"tool_names": [alias.name]}, context=ToolInvocationContext(parent_tool_call_id="find"),
        )
        descriptor, = json.loads(found.content)[key]
        assert descriptor["name"] == alias.name and descriptor["description"] == alias.description
        manager.record_search_result("find", found.content)
        manager.acknowledge_search_results([
            Message(role="tool", name="tool_search", tool_call_id="find", content=found.content),
        ])
        arguments = ({"tool_ref": descriptor["tool_ref"], "arguments_json": "{}"} if version == 2
                     else {"name": alias.name, "arguments": {}})
        call = ToolCall(id="call", type="function", function=FunctionCall(name="call_tool", arguments=arguments))
        assert prepare().resolve_call(call)[2] is None

    with web_search_turn(False):
        hidden = prepare()
        assert {proxy.name, alias.name}.isdisjoint(tool.name for tool in hidden.definitions)
        assert alias.name not in hidden.routed_targets
        assert hidden.resolve_call(call)[2]
        assert "WEB_SEARCH_DISABLED" in hidden.validate_call("web_search")
        assert "Use tool_search" in hidden.validate_call("unrelated_tool")
        if version == 3:
            named = ToolCall(id="search", type="function", function=FunctionCall(
                name="call_tool", arguments={"name": "web_search", "arguments": {}},
            ))
            assert "WEB_SEARCH_DISABLED" in hidden.resolve_call(named)[2]
        result = await discovery.execute(tool_names=[proxy.name, alias.name])
        payload = json.loads(result.content)
        # A missing-name diagnostic can echo the query without exposing a tool.
        assert not payload.get(key) and not payload.get("summaries")
        assert all(value not in result.content for value in (
            proxy.description, alias.description, "input_schema", "tool_ref",
        ))
        if version == 2:
            assert set(payload["missing"]) == {proxy.name, alias.name}
            assert descriptor["tool_ref"] not in result.content
        else:
            assert payload["total"] == payload["activate"] == 0

    with web_search_turn(True):
        restored = prepare()
        assert proxy.name in restored.targets
        found = await discovery.execute(tool_names=[alias.name])
        assert json.loads(found.content)[key][0]["name"] == alias.name
        resolved, routed, error = restored.resolve_call(call)
        assert routed and error is None and resolved.function.name == alias.name
        target = restored.routed_targets[resolved.function.name]
        assert (await target.invoke(resolved.function.arguments)).success
        assert alias.calls == 1
