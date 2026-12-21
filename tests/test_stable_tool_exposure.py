import json
from collections import OrderedDict

import pytest

from box_agent.schema import FunctionCall, Message, ToolCall
from box_agent.tools.base import Tool, ToolInvocationContext, ToolResult
from box_agent.tools.engine.engine import DefaultToolEngine
from box_agent.tools.mcp_tool_catalog import MCPToolCatalog
from box_agent.tools.mcp_tool_search import MCPToolExposureManager, ToolSearchTool
from box_agent.tools.tool_call_tool import CallTool


class BrowserTool(Tool):
    name = "user_browser_read_current_page"
    description = "Read current browser page"
    parameters = {"type": "object", "properties": {}}
    async def execute(self):
        return ToolResult(success=True, content="ok")


class Remote(Tool):
    name = "remote_lookup"
    description = "Lookup"
    parameters = {"type": "object", "properties": {}}
    mcp_tool_id = "mcp:crm/remote_lookup"
    server_name = "crm"
    mcp_always_load = True
    @property
    def mcp_generation(self):
        return self._mcp_generation
    async def execute(self):
        return ToolResult(success=True, content="ok")


def make():
    catalog = MCPToolCatalog()
    active = OrderedDict()
    manager = MCPToolExposureManager(catalog, active)
    search = ToolSearchTool(catalog, active)
    manager.enable_stable_prefix(search)
    browser = BrowserTool()
    tools = {tool.name: tool for tool in [search, CallTool(), browser]}
    return catalog, manager, search, DefaultToolEngine(tools=tools, tool_exposure=manager)


@pytest.mark.asyncio
async def test_deferred_tools_remain_scoped_without_purposes_in_request_schema():
    catalog, manager, search, engine = make()
    remote = Remote()
    catalog.replace_server("crm", [remote])
    for name in ("memory_read", "memory_search", "memory_write"):
        tool = BrowserTool()
        tool.name, tool.description = name, f"Purpose of {name}"
        engine._tools[name] = tool
    engine._tools["memory_read"]._model_exposure_direct = True
    allowed = {"value": True}
    visible = lambda name: name != "memory_write" and (name != "memory_search" or allowed["value"])
    before = engine.prepare_tools(is_tool_visible=visible)
    description = next(tool.description for tool in before.definitions if tool.name == "tool_search")
    assert "memory_search: Purpose of memory_search" not in description
    assert "memory_read:" not in description and "memory_write:" not in description
    assert "remote_lookup:" not in description
    result = await search.execute(tool_names=["memory_search"])
    assert [item["name"] for item in json.loads(result.content)["activated"]] == ["memory_search"]
    allowed["value"] = False
    after = engine.prepare_tools(is_tool_visible=visible)
    assert [tool.to_schema() for tool in before.definitions] == [tool.to_schema() for tool in after.definitions]
    denied = await search.execute(tool_names=["memory_search"])
    assert not json.loads(denied.content)["activated"]


@pytest.mark.asyncio
async def test_deferred_tools_remain_exactly_searchable_without_directory():
    _, _, search, engine = make()
    for name in ("memory_search", "memory_write"):
        tool = BrowserTool()
        tool.name, tool.description = name, "purpose " * 100
        engine._tools[name] = tool
    engine.prepare_tools(is_tool_visible=lambda name: name != BrowserTool.name)
    assert "memory_search:" not in search.description
    assert "memory_write:" not in search.description
    result = await search.execute(tool_names=["memory_write"])
    found = json.loads(result.content)["activated"]
    assert len(found) == 1 and found[0]["name"] == "memory_write"
    assert found[0]["description"] == "purpose " * 100


@pytest.mark.asyncio
async def test_conditional_browser_not_direct_and_visibility_applies_to_search_and_ref():
    _, _, search, engine = make()
    allowed = {"value": False}
    visible = lambda name: name != BrowserTool.name or allowed["value"]
    before = engine.prepare_tools(is_tool_visible=visible)
    assert BrowserTool.name not in [definition.name for definition in before.definitions]
    assert not json.loads((await search.execute(tool_names=[BrowserTool.name])).content)["activated"]
    allowed["value"] = True
    engine.prepare_tools(is_tool_visible=visible)
    result = await search.execute(tool_names=[BrowserTool.name])
    ref = json.loads(result.content)["activated"][0]["tool_ref"]
    engine._tool_exposure.record_search_result("search", result.content)
    engine._tool_exposure.acknowledge_search_results([Message(role="tool", name="tool_search", tool_call_id="search", content=result.content)])
    prepared = engine.prepare_tools(is_tool_visible=visible)
    call = ToolCall(id="x", type="function", function=FunctionCall(name="call_tool", arguments={"tool_ref": ref, "arguments_json": "{}"}))
    assert prepared.resolve_call(call)[2] is None
    allowed["value"] = False
    assert prepared.resolve_call(call)[2]
    assert [item.to_schema() for item in before.definitions] == [item.to_schema() for item in prepared.definitions]


def test_always_load_ref_is_ineligible_until_description_acknowledged():
    catalog, manager, _, engine = make()
    tool = Remote()
    catalog.replace_server("crm", [tool])
    engine.prepare_tools()
    descriptions = manager.pending_bootstrap_descriptions()
    ref = json.loads(descriptions[0])["tool_ref"]
    call = ToolCall(id="x", type="function", function=FunctionCall(name="call_tool", arguments={"tool_ref": ref, "arguments_json": "{}"}))
    assert engine.prepare_tools().resolve_call(call)[2]
    manager.ack_bootstrap_descriptions(descriptions)
    assert manager.pending_bootstrap_descriptions() == ()
    assert engine.prepare_tools().resolve_call(call)[2] is None
    catalog.replace_server("crm", [Remote()])
    assert engine.prepare_tools().resolve_call(call)[2]
    assert len(manager.pending_bootstrap_descriptions()) == 1


@pytest.mark.asyncio
async def test_v2_managed_browser_loads_requested_descriptors_through_tool_search():
    from tests.test_mcp_tool_search import FakeMCPTool

    catalog, manager, search, engine = make()
    navigation = FakeMCPTool("managed_browser_navigate", "playwright", always_load=True)
    snapshot = FakeMCPTool("managed_browser_snapshot", "playwright", always_load=True)
    click = FakeMCPTool("managed_browser_click", "playwright", always_load=True)
    catalog.replace_server("playwright", [navigation, snapshot, click])
    catalog.replace_server("crm", [Remote()])
    before = engine.prepare_tools()
    assert [json.loads(text)["name"] for text in manager.pending_bootstrap_descriptions()] == [Remote.name]
    assert navigation.name not in manager.inherited_tools({})
    assert navigation.name not in {tool.name for tool in before.definitions}

    result = await search.execute(server_name="playwright", tool_names=[navigation.name])
    assert result.success
    descriptors = json.loads(result.content)["activated"]
    assert [descriptor["name"] for descriptor in descriptors] == [navigation.name, snapshot.name]
    call = ToolCall(id="invoke", type="function", function=FunctionCall(
        name="call_tool", arguments={"tool_ref": descriptors[0]["tool_ref"], "arguments_json": "{}"},
    ))
    assert engine.prepare_tools().resolve_call(call)[2]
    manager.record_search_result("search", result.content)
    manager.acknowledge_search_results([Message(
        role="tool", name="tool_search", tool_call_id="search", content=result.content,
    )])
    after = engine.prepare_tools()
    resolved, routed, error = after.resolve_call(call)
    assert routed and error is None
    assert (await after.routed_targets[navigation.name].invoke(resolved.function.arguments)).success
    assert manager.inherited_tools({})[navigation.name] is navigation
    assert manager.inherited_tools({})[snapshot.name] is snapshot
    assert click.name not in manager.inherited_tools({})
    assert [item.to_schema() for item in after.definitions] == [item.to_schema() for item in before.definitions]

    legacy = MCPToolExposureManager(catalog, OrderedDict())
    assert navigation.name in legacy.prepare_tools([]).offered_names


@pytest.mark.asyncio
@pytest.mark.parametrize("click_visible", [True, False])
async def test_v2_navigation_search_includes_only_allowed_click_companion(click_visible):
    from tests.test_mcp_tool_search import FakeMCPTool

    catalog, manager, search, engine = make()
    names = ("managed_browser_navigate", "managed_browser_snapshot", "managed_browser_click")
    catalog.replace_server("playwright", [FakeMCPTool(name, "playwright") for name in names])
    before = engine.prepare_tools(is_tool_visible=lambda name: name != names[2] or click_visible)
    result = await search.invoke(
        {"tool_names": [names[0]], "server_name": "playwright"},
        context=ToolInvocationContext(managed_browser_click_requested=True),
    )
    descriptors = json.loads(result.content)["activated"]
    expected = names if click_visible else names[:2]
    assert result.success
    assert [descriptor["name"] for descriptor in descriptors] == list(expected)
    for descriptor in descriptors:
        assert descriptor["tool_ref"] and descriptor["input_schema"]
    manager.record_search_result("search", result.content)
    manager.acknowledge_search_results([Message(
        role="tool", name="tool_search", tool_call_id="search", content=result.content,
    )])
    after = engine.prepare_tools(is_tool_visible=lambda name: name != names[2] or click_visible)
    assert set(after.routed_targets) >= set(expected)
    assert (names[2] in after.routed_targets) is click_visible
    assert [item.to_schema() for item in after.definitions] == [item.to_schema() for item in before.definitions]


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery", ["bootstrap", "search"])
@pytest.mark.parametrize("schema, arguments", [
    (
        {
            "type": "object", "properties": {"url": {"type": "string"}},
            "required": ["url"], "additionalProperties": False,
        },
        {"url": "https://example.test"},
    ),
    (
        {
            "type": "object", "properties": {
                "filter": {
                    "type": "object", "properties": {"status": {"enum": ["open", "closed"]}},
                    "required": ["status"], "additionalProperties": False,
                },
                "limit": {"type": "integer"},
            },
            "required": ["filter", "limit"], "additionalProperties": False,
        },
        {"filter": {"status": "open"}, "limit": 3},
    ),
    ({"type": "object", "properties": {}, "additionalProperties": False}, {}),
], ids=["url", "nested-query", "no-arguments"])
async def test_discovered_description_identifies_callable_entry_without_invalid_empty_example(
    delivery, schema, arguments,
):
    class ArgumentTool(Remote):
        parameters = schema

        async def execute(self, **kwargs):
            return ToolResult(success=True, content=json.dumps(kwargs))

    catalog, manager, search, engine = make()
    tool = ArgumentTool()
    catalog.replace_server(tool.server_name, [tool])
    before = engine.prepare_tools()
    if delivery == "bootstrap":
        descriptions = manager.pending_bootstrap_descriptions()
        descriptor = json.loads(descriptions[0])
    else:
        result = await search.execute(tool_names=[tool.name])
        descriptor = json.loads(result.content)["activated"][0]
    assert descriptor["name"] == tool.name
    assert descriptor["callable_function"] in {item.name for item in before.definitions}
    assert descriptor["callable_function"] == "call_tool"
    assert descriptor["input_schema"] == tool.parameters
    assert "call_example" not in descriptor  # Empty arguments are not valid for every schema.
    assert "arguments_json matching input_schema" in descriptor["invocation"]
    request = ToolCall(id="invoke", type="function", function=FunctionCall(
        name=descriptor["callable_function"], arguments={
            "tool_ref": descriptor["tool_ref"],
            "arguments_json": json.dumps(arguments),
        },
    ))
    assert before.resolve_call(request)[2]
    if delivery == "bootstrap":
        manager.ack_bootstrap_descriptions(descriptions)
    else:
        manager.record_search_result("search", result.content)
        manager.acknowledge_search_results([Message(
            role="tool", name="tool_search", tool_call_id="search", content=result.content,
        )])
    prepared = engine.prepare_tools()
    resolved, routed, error = prepared.resolve_call(request)
    assert routed and error is None
    assert resolved.function.name == tool.name
    executed = await prepared.routed_targets[tool.name].invoke(resolved.function.arguments)
    assert executed.success and json.loads(executed.content) == arguments
    assert [item.to_schema() for item in before.definitions] == [item.to_schema() for item in prepared.definitions]


@pytest.mark.asyncio
async def test_eager_mcp_tool_order_preserves_discovered_refs_until_replacement():
    from tests.test_mcp_tool_search import FakeMCPTool

    catalog, activated = MCPToolCatalog(), OrderedDict()
    manager = MCPToolExposureManager(catalog, activated, deferred_mcp=False)
    search = ToolSearchTool(catalog, activated)
    manager.enable_stable_prefix(search)
    tools = {tool.name: tool for tool in [
        search, CallTool(), FakeMCPTool("z_tool", "demo"), FakeMCPTool("a_tool", "demo"),
    ]}
    engine = DefaultToolEngine(tools=tools, tool_exposure=manager)
    before = engine.prepare_tools()
    result = await search.execute(tool_names=["z_tool"])
    ref = json.loads(result.content)["activated"][0]["tool_ref"]
    manager.record_search_result("search", result.content)
    manager.acknowledge_search_results([Message(
        role="tool", name="tool_search", tool_call_id="search", content=result.content,
    )])
    generation = catalog.get_by_model_name("z_tool").generation
    call = ToolCall(id="invoke", type="function", function=FunctionCall(
        name="call_tool", arguments={"tool_ref": ref, "arguments_json": "{}"},
    ))
    for _ in range(3):
        prepared = engine.prepare_tools()
        assert catalog.get_by_model_name("z_tool").generation == generation
        resolved, routed, error = prepared.resolve_call(call)
        assert routed and error is None and resolved.function.name == "z_tool"
        assert [t.to_schema() for t in prepared.definitions] == [t.to_schema() for t in before.definitions]
    tools["z_tool"] = FakeMCPTool("z_tool", "demo")
    assert engine.prepare_tools().resolve_call(call)[2] is not None
    assert catalog.get_by_model_name("z_tool").generation > generation


def test_host_required_local_tool_descriptions_follow_host_requirements_without_schema_changes():
    class Local(Tool):
        description = "Local capability"
        parameters = {"type": "object", "properties": {}}
        def __init__(self, name):
            self._name = name
        @property
        def name(self):
            return self._name
        async def execute(self):
            return ToolResult(success=True, content="ok")

    names = {"append_file", "todo_write", "goal_write", "memory_search"}
    required = set()
    catalog = MCPToolCatalog()
    active = OrderedDict()
    manager = MCPToolExposureManager(catalog, active,
        deferred_local_names_provider=lambda: frozenset(names - required))
    search = ToolSearchTool(catalog, active)
    manager.enable_stable_prefix(search)
    tools = {tool.name: tool for tool in [search, CallTool(), *(Local(name) for name in sorted(names))]}
    engine = DefaultToolEngine(tools=tools, tool_exposure=manager)
    initial = engine.prepare_tools()
    baseline = [definition.to_schema() for definition in initial.definitions]
    assert initial.validate_call("todo_write") is None
    assert manager.pending_bootstrap_descriptions() == ()
    required.update({"append_file", "todo_write"})
    descriptions = manager.pending_bootstrap_descriptions()
    append, = map(json.loads, descriptions)
    assert append["name"] == "append_file"
    request = ToolCall(id="append", type="function", function=FunctionCall(name="call_tool", arguments={"tool_ref": append["tool_ref"], "arguments_json": "{}"}))
    assert engine.prepare_tools().resolve_call(request)[2]
    manager.ack_bootstrap_descriptions(descriptions)
    current = engine.prepare_tools()
    assert current.resolve_call(request)[2] is None
    assert current.validate_call("append_file") is not None
    assert [definition.to_schema() for definition in current.definitions] == baseline
    required.add("goal_write")
    assert [json.loads(text)["name"] for text in manager.pending_bootstrap_descriptions()] == ["goal_write"]
    assert [definition.to_schema() for definition in engine.prepare_tools().definitions] == baseline


@pytest.mark.asyncio
@pytest.mark.parametrize("registered", [True, False], ids=["registered", "unavailable"])
async def test_registered_todos_are_direct_while_generation_and_delegation_are_discoverable(tmp_path, registered):
    from box_agent.tools.image_generation_tool import GenerateImageTool
    from box_agent.tools.image_inspection_tool import ImageInspectionTool
    from box_agent.tools.sub_agent_tool import SubAgentTool
    from box_agent.tools.todo_tool import TodoReadTool, TodoStore, TodoWriteTool

    _, manager, search, engine = make()
    todo = TodoStore()
    tools = [
        GenerateImageTool(workspace_dir=str(tmp_path)),
        ImageInspectionTool(llm=None, workspace_dir=str(tmp_path)),
        SubAgentTool(llm=None, parent_tools={}, workspace_dir=str(tmp_path)),
        TodoReadTool(todo), TodoWriteTool(todo),
    ]
    if registered:
        engine._tools.update({tool.name: tool for tool in tools})
    initial = engine.prepare_tools()
    schemas = [definition.to_schema() for definition in initial.definitions]
    for tool in tools:
        direct = registered and tool.name in {"inspect_images", "todo_read", "todo_write"}
        assert (tool.to_schema() in schemas) is direct
        assert (initial.validate_call(tool.name) is None) is direct
        if direct:
            assert initial.targets[tool.name] is tool

    result = await search.execute(tool_names=[tool.name for tool in tools])
    matches = json.loads(result.content)["activated"]
    expected = {"generate_image", "sub_agent"} if registered else set()
    assert {item["name"] for item in matches} == expected
    for item in matches:
        assert item["input_schema"] == engine._tools[item["name"]].parameters and item["tool_ref"]
    assert not engine.prepare_tools().routed_targets
    manager.record_search_result("search", result.content)
    manager.acknowledge_search_results([Message(
        role="tool", name="tool_search", tool_call_id="search", content=result.content,
    )])
    after = engine.prepare_tools()
    assert set(after.routed_targets) == expected
    for name in expected:
        assert after.routed_targets[name] is engine._tools[name]
        assert after.validate_routed_call(name) is None
    assert not manager.pending_bootstrap_descriptions()
    assert [definition.to_schema() for definition in engine.prepare_tools().definitions] == schemas


@pytest.mark.asyncio
async def test_desktop_capabilities_are_searchable_without_changing_direct_web_and_cua_tools():
    from box_agent.desktop_memory.tools import create_desktop_memory_tools
    from box_agent.plugins.cua.ready_tool import EnsureCuaReadyTool
    from box_agent.tools.runtime_environment_tool import RuntimeEnvironmentTool
    from box_agent.tools.web_tools import FirstPartyWebTool

    _, manager, search, engine = make()
    queries = {
        "local_environment": ("检查本地环境",),
        "memory_search": ("长期记忆", "项目代号", "历史约定", "用户偏好"),
        "memory_read": ("日期摘要", "每日摘要", "按日期读取摘要"),
        "memory_managed_read": ("按引用读取记忆",),
        "memory_experience_search": ("检索历史经验",),
    }
    tools = [
        RuntimeEnvironmentTool(None),
        *create_desktop_memory_tools(None), EnsureCuaReadyTool(None),
        FirstPartyWebTool("web_search"), FirstPartyWebTool("web_extract"),
    ]
    engine._tools.update({tool.name: tool for tool in tools})
    initial = engine.prepare_tools()
    names = {item.name for item in initial.definitions}
    assert names.isdisjoint(queries)
    assert {"web_search", "web_extract", "ensure_cua_ready"} <= names
    assert not manager.pending_bootstrap_descriptions()

    for name, phrases in queries.items():
        for phrase in phrases:
            result = await search.execute(queries=[phrase], top_k=1)
            assert result.success
            descriptor, = json.loads(result.content)["activated"]
            assert descriptor["name"] == name
            assert descriptor["description"] == engine._tools[name].description
            assert descriptor["input_schema"] == engine._tools[name].parameters
            manager.record_search_result("search", result.content)
            manager.acknowledge_search_results([Message(
                role="tool", name="tool_search", tool_call_id="search", content=result.content,
            )])
            prepared = engine.prepare_tools()
            assert prepared.routed_targets[name] is engine._tools[name]
            assert {item.name for item in prepared.definitions} == names


@pytest.mark.parametrize("desktop", [True, False])
def test_first_turn_memory_hints_require_corresponding_desktop_tools(tmp_path, desktop):
    from box_agent.agent import Agent
    from box_agent.desktop_memory.tools import create_desktop_memory_tools
    from box_agent.tools.memory_tool import MemoryReadTool, MemorySearchTool

    tools = create_desktop_memory_tools(None) if desktop else [MemoryReadTool(None), MemorySearchTool(None)]
    agent = Agent(llm_client=None, system_prompt="BASE", tools=tools, workspace_dir=str(tmp_path),
                  deferred_mcp_loading_enabled=False, tool_interface_version=2)
    first_prompt = agent.messages[0].content
    if desktop:
        assert "项目代号" in first_prompt and "→ memory_search" in first_prompt
        assert "日期摘要" in first_prompt
        assert "date-memory/YYYY-MM-DD.md" in first_prompt
        assert "→ memory_read" in first_prompt
    else:
        assert "→ memory_search" not in first_prompt
        assert "日期摘要" not in first_prompt
        assert "date-memory/" not in first_prompt


def test_initial_common_and_explicit_tools_remain_direct_when_policy_changes():
    class Local(Tool):
        description = "Local capability"
        parameters = {"type": "object", "properties": {}}
        def __init__(self, name, explicit=False):
            self._name = name
            self._model_exposure_direct = explicit
        @property
        def name(self):
            return self._name
        async def execute(self):
            return ToolResult(success=True, content="ok")
    _, manager, search, engine = make()
    for tool in [Local("read_file"), Local("query_jsonl"), Local("job_output"),
                 Local("job_list"), Local("job_kill"), Local("memory_search", explicit=True), Local("append_file")]:
        engine._tools[tool.name] = tool
    first = engine.prepare_tools()
    names = {definition.name for definition in first.definitions}
    assert {"read_file", "memory_search", "job_output", "job_list", "job_kill"} <= names
    assert names.isdisjoint({"query_jsonl", "append_file"})
    engine._tools["append_file"]._model_exposure_direct = True
    assert [definition.to_schema() for definition in engine.prepare_tools().definitions] == [definition.to_schema() for definition in first.definitions]


@pytest.mark.parametrize("stable", [False, True])
def test_child_inheritance_excludes_gateways_and_preserves_scoped_capabilities(stable):
    from tests.test_mcp_tool_search import FakeCoreTool, FakeMCPTool
    from box_agent.tools.sub_agent_capabilities import (
        CapabilityFailure, CapabilityResolver, parse_delegation_spec,
    )

    catalog = MCPToolCatalog()
    active = OrderedDict()
    allowed = {"allowed"}
    manager = MCPToolExposureManager(catalog, active,
        allowed_connector_ids_provider=lambda: frozenset(allowed))
    search = ToolSearchTool(catalog, active)
    if stable:
        manager.enable_stable_prefix(search)
    local = FakeCoreTool("read_file")
    active_remote = FakeMCPTool("active_remote", "active", connector_id="allowed")
    eager_remote = FakeMCPTool("eager_remote", "eager", always_load=True, connector_id="allowed")
    hidden_remote = FakeMCPTool("hidden_remote", "hidden", connector_id="allowed")
    denied_remote = FakeMCPTool("denied_remote", "denied", always_load=True, connector_id="denied")
    for server, tool in (("active", active_remote), ("eager", eager_remote),
                         ("hidden", hidden_remote), ("denied", denied_remote)):
        catalog.replace_server(server, [tool])
    manager.activate_server("active")
    tools = {tool.name: tool for tool in [local, search, CallTool()]}
    inherited = manager.inherited_tools(tools)
    assert inherited == {"read_file": local, "active_remote": active_remote, "eager_remote": eager_remote}
    assert {"tool_search", "call_tool", "hidden_remote", "denied_remote"}.isdisjoint(inherited)
    spec = parse_delegation_spec(task="read", required_tools=["read_file"])
    resolved = CapabilityResolver().resolve(spec, parent_tools=inherited)
    assert not isinstance(resolved, CapabilityFailure)
    assert resolved.tools == {"read_file": local}
    hidden_spec = parse_delegation_spec(task="read", required_tools=["hidden_remote"])
    assert isinstance(CapabilityResolver().resolve(hidden_spec, parent_tools=inherited), CapabilityFailure)


def test_scoped_child_freezes_definitions_and_rejects_reconnect_and_revocation():
    from tests.test_mcp_tool_search import FakeCoreTool, FakeMCPTool
    allowed = {"connected"}
    catalog = MCPToolCatalog()
    active = OrderedDict()
    parent = MCPToolExposureManager(catalog, active,
        allowed_connector_ids_provider=lambda: frozenset(allowed))
    search = ToolSearchTool(catalog, active)
    parent.enable_stable_prefix(search)
    local = FakeCoreTool("read_file")
    remote = FakeMCPTool("remote", "server", "first", connector_id="connected")
    hidden = FakeMCPTool("hidden", "hidden", "hidden", always_load=True)
    catalog.replace_server("server", [remote])
    catalog.replace_server("hidden", [hidden])
    parent.activate_server("server")
    tools = {tool.name: tool for tool in [search, CallTool(), local]}
    DefaultToolEngine(tools=tools, tool_exposure=parent).prepare_tools()
    child = parent.for_inherited_tools({"read_file": local, "remote": remote})
    child_tools = {"read_file": local, "remote": remote}
    engine = DefaultToolEngine(tools=child_tools, tool_exposure=child)
    before = engine.prepare_tools()
    assert {definition.name for definition in before.definitions} == {"read_file", "remote"}
    assert before.validate_call("remote") is None
    assert before.validate_call("hidden") is not None
    assert child.pending_bootstrap_descriptions() == ()
    assert set(child.inherited_tools({**child_tools, "hidden": hidden})) == {"read_file", "remote"}
    remote._description = "changed presentation"
    after = engine.prepare_tools()
    assert [item.to_schema() for item in before.definitions] == [item.to_schema() for item in after.definitions]
    allowed.clear()
    assert after.validate_call("remote") is not None
    allowed.add("connected")
    assert after.validate_call("remote") is None
    catalog.replace_server("server", [remote])
    assert after.validate_call("remote") is not None
    assert engine.prepare_tools().validate_call("remote") is not None


@pytest.mark.asyncio
async def test_scoped_child_request_schemas_stay_frozen_across_model_steps():
    from tests.test_mcp_tool_search import FakeCoreTool
    from box_agent.runtime import run_agent_loop
    from box_agent.schema import StreamEvent
    _, parent, _, engine = make()
    local = FakeCoreTool("read_file")
    engine._tools[local.name] = local
    engine.prepare_tools()
    child = parent.for_inherited_tools({local.name: local})
    requests = []
    class LLM:
        async def generate_stream(self, messages, tools=None, **kwargs):
            requests.append([tool.to_schema() for tool in tools])
            if len(requests) == 1:
                local._description = "changed"
                yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                    ToolCall(id="read", type="function", function=FunctionCall(name="read_file", arguments={}))])
            else:
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="finish", finish_reason="stop")
    events = [event async for event in run_agent_loop(
        llm=LLM(), tools={local.name: local}, tool_exposure_manager=child,
        messages=[Message(role="user", content="read")], max_steps=2)]
    assert len(requests) == 2 and requests[0] == requests[1]


@pytest.mark.asyncio
async def test_child_mcp_permission_retry_fails_after_parent_revokes_connector():
    from tests.test_mcp_tool_search import FakeMCPTool
    from box_agent.events import ToolCallResult
    from box_agent.runtime import run_agent_loop
    from box_agent.schema import StreamEvent
    allowed = {"connected"}
    catalog = MCPToolCatalog()
    active = OrderedDict()
    parent = MCPToolExposureManager(catalog, active,
        allowed_connector_ids_provider=lambda: frozenset(allowed))
    search = ToolSearchTool(catalog, active)
    parent.enable_stable_prefix(search)
    class Gated(FakeMCPTool):
        async def execute(self, **kwargs):
            self.calls += 1
            if self.calls == 1:
                return ToolResult(success=False, permission_request={"scope": "fixture"})
            return ToolResult(success=True, content="unexpected effect")
    remote = Gated("remote", "server", connector_id="connected")
    catalog.replace_server("server", [remote])
    parent.activate_server("server")
    DefaultToolEngine(tools={"tool_search": search, "call_tool": CallTool()}, tool_exposure=parent).prepare_tools()
    child = parent.for_inherited_tools({"remote": remote})
    class Approver:
        async def negotiate(self, request):
            allowed.clear()
            return True
    class LLM:
        requests = 0
        async def generate_stream(self, messages, tools=None, **kwargs):
            self.requests += 1
            if self.requests == 1:
                yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[ToolCall(
                    id="remote", type="function", function=FunctionCall(name="remote", arguments={}))])
            else:
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="finish", finish_reason="stop")
    events = [event async for event in run_agent_loop(
        llm=LLM(), tools={"remote": remote}, tool_exposure_manager=child,
        messages=[Message(role="user", content="run")], permission_negotiator=Approver(), max_steps=2)]
    assert remote.calls == 1
    assert not next(event for event in events if isinstance(event, ToolCallResult)).success


def test_bootstrap_redelivers_after_compaction_and_bounds_aggregate():
    from tests.test_mcp_tool_search import FakeMCPTool
    catalog, manager, _, engine = make()
    tools = [FakeMCPTool(f"eager_{i}", "bulk", "x" * 12000, always_load=True) for i in range(6)]
    catalog.replace_server("bulk", tools)
    engine.prepare_tools()
    descriptions = manager.pending_bootstrap_descriptions(visible_history=[])
    assert sum(map(len, descriptions)) < 48_000
    assert any("omitted_count" in json.loads(text) for text in descriptions)
    initial = [text for text in descriptions if "tool_ref" in json.loads(text)]
    manager.ack_bootstrap_descriptions(descriptions)
    history = [Message(role="user", source="runtime", name="tool_descriptions", content=text) for text in descriptions]
    next_items = manager.pending_bootstrap_descriptions(visible_history=history)
    assert not set(initial) & set(next_items)
    restored = manager.pending_bootstrap_descriptions(visible_history=[])
    assert initial[0] in restored


@pytest.mark.asyncio
async def test_discovered_mcp_can_be_rediscovered_after_history_compaction_with_fixed_definitions():
    from tests.test_mcp_tool_search import FakeMCPTool
    catalog, manager, search, engine = make()
    original = [tool.to_schema() for tool in engine.prepare_tools().definitions]
    target = FakeMCPTool('lookup', 'crm', 'Look up a synthetic record')
    catalog.replace_server('crm', [target])

    async def discover(call_id):
        result = await search.execute(tool_names=['lookup'])
        manager.record_search_result(call_id, result.content)
        manager.acknowledge_search_results([Message(role='tool', name='tool_search',
            tool_call_id=call_id, content=result.content)])
        ref = json.loads(result.content)['activated'][0]['tool_ref']
        return ToolCall(id='execute', type='function', function=FunctionCall(
            name='call_tool', arguments={'tool_ref': ref, 'arguments_json': '{}'}))

    call = await discover('before')
    assert engine.prepare_tools().resolve_call(call)[2] is None
    # Removing conversation text neither disconnects MCP nor changes top-level schemas.
    assert manager.pending_bootstrap_descriptions(visible_history=[]) == ()
    repeated = await discover('after-compaction')
    assert repeated.function.arguments['tool_ref'] == call.function.arguments['tool_ref']
    assert engine.prepare_tools().resolve_call(repeated)[2] is None
    catalog.replace_server('crm', [FakeMCPTool('lookup', 'crm', 'New connection')])
    assert engine.prepare_tools().resolve_call(call)[2] is not None
    fresh = await discover('after-reconnection')
    assert fresh.function.arguments['tool_ref'] != call.function.arguments['tool_ref']
    assert engine.prepare_tools().resolve_call(fresh)[2] is None
    assert [tool.to_schema() for tool in engine.prepare_tools().definitions] == original


@pytest.mark.asyncio
async def test_search_bounds_whole_schemas_without_activating_omitted_tools():
    from tests.test_mcp_tool_search import FakeMCPTool
    catalog, manager, search, engine = make()
    giant = FakeMCPTool("giant", "bulk", "huge", parameters={"type": "object", "description": "x" * 50000})
    items = [FakeMCPTool(f"medium_{i}", "bulk", "x" * 12000) for i in range(5)]
    catalog.replace_server("bulk", [giant, *items])
    engine.prepare_tools()
    result = await search.execute(server_name="bulk")
    payload = json.loads(result.content)
    assert payload["oversized_schema_count"] == 1
    assert payload["omitted_for_size_count"] > 0
    assert len(result.content) < 64_000
    assert all(item["input_schema"] == next(tool.parameters for tool in items if tool.name == item["name"]) for item in payload["activated"])
    active_names = {value.model_name for value in manager._activated.values()}
    assert active_names == {item["name"] for item in payload["activated"]}
    assert "giant" not in active_names
    assert all(target is not giant for target, _, _ in manager._stable_refs.values())
    omitted = next(tool.name for tool in items if tool.name not in active_names)
    exact = json.loads((await search.execute(tool_names=[omitted])).content)
    assert [item["name"] for item in exact["activated"]] == [omitted]


@pytest.mark.asyncio
async def test_subagent_executes_scoped_fork_after_sandbox_replacement(tmp_path, monkeypatch):
    from box_agent.tools.jupyter_tool import JupyterSandboxTool
    from box_agent.tools.sub_agent_tool import SubAgentTool
    from box_agent.schema import StreamEvent
    observed = []
    parent_sandbox = JupyterSandboxTool(workspace_dir=str(tmp_path), process_owner_id="parent")
    async def execute(self, code, **kwargs):
        observed.append((self, code, self.process_owner_id, self._requires_subprocess))
        return ToolResult(success=True, content="child execution")
    monkeypatch.setattr(JupyterSandboxTool, "execute", execute)
    class LLM:
        requests = 0
        async def generate_stream(self, messages, tools=None, **kwargs):
            self.requests += 1
            if self.requests == 1:
                yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[ToolCall(
                    id="python", type="function", function=FunctionCall(
                        name="execute_code", arguments={"code": "print(1)"}))])
            else:
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="finish", finish_reason="stop")
    parent_tools = {"execute_code": parent_sandbox}
    catalog, active = MCPToolCatalog(), OrderedDict()
    manager = MCPToolExposureManager(catalog, active)
    manager.enable_stable_prefix(ToolSearchTool(catalog, active))
    DefaultToolEngine(tools=parent_tools, tool_exposure=manager).prepare_tools()
    child = SubAgentTool(llm=LLM(), parent_tools=parent_tools, workspace_dir=str(tmp_path))
    child.set_tool_provider(lambda: manager.inherited_tools(parent_tools))
    child.set_tool_exposure_provider(lambda: manager)
    result = await child.execute(task="Run a calculation", required_tools=["execute_code"])
    assert result.success and len(observed) == 1
    tool, code, owner, subprocess_required = observed[0]
    assert tool is not parent_sandbox and code == "print(1)"
    assert owner.startswith("parent:subagent-") and subprocess_required
