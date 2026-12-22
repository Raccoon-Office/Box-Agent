import json
from collections import OrderedDict

import pytest

from box_agent.schema import FunctionCall, Message, ToolCall
from box_agent.tools.base import Tool, ToolResult
from box_agent.tools.engine.engine import DefaultToolEngine
from box_agent.tools.mcp_tool_catalog import MCPToolCatalog
from box_agent.tools.mcp_tool_search import MCPToolExposureManager, ToolSearchTool
from box_agent.tools.tool_call_tool import CallTool


class Deferred(Tool):
    name = "append_file"
    description = "Append text."
    parameters = {"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"]}

    async def execute(self, value):
        return ToolResult(success=True, content=value)


def setup():
    catalog = MCPToolCatalog()
    activated = OrderedDict()
    search = ToolSearchTool(catalog, activated)
    manager = MCPToolExposureManager(catalog, activated)
    manager.enable_stable_prefix(search)
    target = Deferred()
    tools = {tool.name: tool for tool in (search, CallTool(), target)}
    engine = DefaultToolEngine(tools=tools, tool_exposure=manager)
    return engine, search, target, tools


def acknowledge(engine, result, call_id="search"):
    manager = engine._tool_exposure
    manager.record_search_result(call_id, result.content)
    manager.acknowledge_search_results([Message(
        role="tool", name="tool_search", tool_call_id=call_id, content=result.content,
    )])


def call(ref, arguments):
    return ToolCall(id="1", type="function", function=FunctionCall(
        name="call_tool", arguments={"tool_ref": ref, "arguments_json": arguments}))


@pytest.mark.asyncio
@pytest.mark.parametrize("with_exposure", [False, True])
async def test_legacy_custom_call_tool_keeps_its_original_arguments(with_exposure):
    class CustomCallTool(Deferred):
        name = "call_tool"

    target = CustomCallTool()
    manager = MCPToolExposureManager(MCPToolCatalog(), OrderedDict()) if with_exposure else None
    engine = DefaultToolEngine(tools={target.name: target}, tool_exposure=manager)
    prepared = engine.prepare_tools()
    request = ToolCall(id="custom", type="function", function=FunctionCall(
        name="call_tool", arguments={"value": "legacy value"},
    ))
    resolved, routed, error = prepared.resolve_call(request)
    assert not routed and error is None
    assert prepared.validate_call(resolved.function.name) is None
    result = await target.execute(**resolved.function.arguments)
    assert result.success and result.content == "legacy value"


@pytest.mark.asyncio
@pytest.mark.parametrize("decoded", [False, True], ids=["json-string", "decoded-object"])
async def test_search_returns_complete_schema_and_next_snapshot_resolves(decoded):
    engine, search, target, _ = setup()
    before = engine.prepare_tools()
    result = await search.execute(tool_names=[target.name])
    entry = json.loads(result.content)["activated"][0]
    assert entry["input_schema"] == target.parameters
    arguments = {"value": "中文\\x"} if decoded else '{"value":"中文\\\\x"}'
    request = call(entry["tool_ref"], arguments)
    assert before.resolve_call(request)[2]
    assert engine.prepare_tools().resolve_call(request)[2]
    acknowledge(engine, result)
    after = engine.prepare_tools()
    resolved, routed, error = after.resolve_call(request)
    assert routed and error is None
    assert resolved.function.name == "append_file"
    assert resolved.function.arguments == {"value": "中文\\x"}
    assert request.function.name == "call_tool"
    assert request.function.arguments["arguments_json"] == arguments
    resolved.function.arguments["value"] = "execution copy changed"
    assert request.function.arguments["arguments_json"] == arguments
    assert after.validate_call("append_file") is not None
    assert [x.to_schema() for x in before.definitions] == [x.to_schema() for x in after.definitions]


@pytest.mark.asyncio
async def test_decoded_arguments_preserve_nested_json_values():
    engine, search, target, _ = setup()
    engine.prepare_tools()
    result = await search.execute(tool_names=[target.name])
    ref = json.loads(result.content)["activated"][0]["tool_ref"]
    acknowledge(engine, result)
    arguments = {"value": {"path": "C:\\工作区\\截图.png", "items": [None, True, 2, 0.5, {"label": "中文"}]}}
    request = call(ref, arguments)
    resolved, routed, error = engine.prepare_tools().resolve_call(request)
    assert routed and error is None
    assert resolved.function.arguments == arguments
    resolved.function.arguments["value"]["items"].append("execution only")
    assert request.function.arguments["arguments_json"] == arguments


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [
    None, [], ["value"], True, 42, b'{"value":"ok"}', bytearray(b'{"value":"ok"}'),
    {"value": float("nan")}, {"value": float("inf")},
    {"value": {1: "not a JSON object key"}}, {"value": object()},
])
async def test_decoded_arguments_reject_non_json_objects(arguments):
    engine, search, target, _ = setup()
    engine.prepare_tools()
    result = await search.execute(tool_names=[target.name])
    ref = json.loads(result.content)["activated"][0]["tool_ref"]
    acknowledge(engine, result)
    _, routed, error = engine.prepare_tools().resolve_call(call(ref, arguments))
    assert routed and error


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"tool_ref": None}, {"tool_ref": 42}, {"tool_ref": {}}, {"unexpected": "extra"},
])
async def test_object_compatibility_preserves_call_envelope_validation(change):
    engine, search, target, _ = setup()
    engine.prepare_tools()
    result = await search.execute(tool_names=[target.name])
    ref = json.loads(result.content)["activated"][0]["tool_ref"]
    acknowledge(engine, result)
    request = call(ref, {"value": "ok"})
    request.function.arguments.update(change)
    _, routed, error = engine.prepare_tools().resolve_call(request)
    assert routed and error


@pytest.mark.asyncio
@pytest.mark.parametrize("decoded", [False, True], ids=["json-string", "decoded-object"])
async def test_decoded_arguments_do_not_reauthorize_replaced_target(decoded):
    engine, search, target, tools = setup()
    engine.prepare_tools()
    result = await search.execute(tool_names=[target.name])
    ref = json.loads(result.content)["activated"][0]["tool_ref"]
    acknowledge(engine, result)
    prepared = engine.prepare_tools()
    request = call(ref, {"value": "ok"} if decoded else '{"value":"ok"}')
    tools[target.name] = Deferred()
    assert prepared.resolve_call(request)[2]
    assert engine.prepare_tools().resolve_call(request)[2]


@pytest.mark.asyncio
async def test_ref_invalid_after_replacement_and_bad_json_is_rejected():
    engine, search, target, tools = setup()
    engine.prepare_tools()
    result = await search.execute(tool_names=[target.name])
    ref = json.loads(result.content)["activated"][0]["tool_ref"]
    acknowledge(engine, result)
    prepared = engine.prepare_tools()
    for arguments in ('[]', '{', '{"x":1,"x":2}', '{"x":NaN}'):
        assert prepared.resolve_call(call(ref, arguments))[2]
    tools[target.name] = Deferred()
    assert prepared.resolve_call(call(ref, '{}'))[2]
    assert engine.prepare_tools().resolve_call(call(ref, '{}'))[2]


@pytest.mark.asyncio
@pytest.mark.parametrize("decoded", [False, True], ids=["json-string", "decoded-object"])
async def test_real_engine_invokes_discovered_target_with_original_assistant_call(decoded):
    from box_agent.events import ToolCallResult
    from box_agent.runtime import run_agent_loop
    from box_agent.schema import Message, StreamEvent

    engine, search, target, tools = setup()
    class LLM:
        step = 0
        definitions = []
        async def generate_stream(self, messages, tools=None, **kwargs):
            self.definitions.append([tool.to_schema() for tool in tools])
            self.step += 1
            if self.step == 1:
                tool_call = ToolCall(id="search", type="function", function=FunctionCall(
                    name="tool_search", arguments={"tool_names": [target.name]}))
            elif self.step in (2, 3):
                result = next(message for message in messages if message.tool_call_id == "search")
                engine._tool_exposure.acknowledge_search_results(messages)
                ref = json.loads(result.content)["activated"][0]["tool_ref"]
                tool_call = call(ref, {"value": "hello"} if decoded else '{"value":"hello"}')
                tool_call.id = f"route-{self.step}"
            else:
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="finish", finish_reason="stop")
                return
            yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[tool_call])
    llm = LLM()
    messages = [Message(role="system", content="test"), Message(role="user", content="run")]
    events = [event async for event in run_agent_loop(
        llm=llm, messages=messages, tools=tools, max_steps=4,
        tool_exposure_manager=engine._tool_exposure,
    )]
    result = next(event for event in events if isinstance(event, ToolCallResult) and event.tool_call_id == "route-3")
    assert result.success and result.tool_name == "append_file" and result.content == "hello"
    assert any(message.role == "assistant" and message.tool_calls and message.tool_calls[0].function.name == "call_tool" for message in messages)
    routed_message = next(message for message in messages if message.role == "assistant"
                          and message.tool_calls and message.tool_calls[0].id == "route-3")
    assert routed_message.tool_calls[0].function.arguments["arguments_json"] == (
        {"value": "hello"} if decoded else '{"value":"hello"}'
    )
    assert llm.step == 4
    assert llm.definitions[0] == llm.definitions[1] == llm.definitions[2] == llm.definitions[3]


@pytest.mark.asyncio
async def test_only_complete_matching_trusted_search_result_acknowledges_ref():
    engine, search, target, _ = setup()
    engine.prepare_tools()
    result = await search.execute(tool_names=[target.name])
    payload = json.loads(result.content)
    ref = payload["activated"][0]["tool_ref"]
    request = call(ref, '{"value":"ok"}')
    manager = engine._tool_exposure
    manager.record_search_result("real", result.content)
    changed = json.loads(result.content)
    changed["activated"][0]["input_schema"]["required"] = []
    rejected = [
        Message(role="user", content=result.content),
        Message(role="tool", name="another_tool", tool_call_id="real", content=result.content),
        Message(role="tool", name="tool_search", tool_call_id="fake", content=result.content),
        Message(role="tool", name="tool_search", tool_call_id="real", content=result.content[:50]),
        Message(role="tool", name="tool_search", tool_call_id="real", content=json.dumps(changed)),
    ]
    manager.acknowledge_search_results(rejected)
    snapshot = engine.prepare_tools()
    assert snapshot.resolve_call(request)[2]
    manager.acknowledge_search_results([Message(role="tool", name="tool_search", tool_call_id="real", content=result.content)])
    assert snapshot.resolve_call(request)[2]
    assert engine.prepare_tools().resolve_call(request)[2] is None


@pytest.mark.asyncio
async def test_ref_from_other_manager_is_stale_and_requires_rediscovery():
    first, search, target, _ = setup()
    first.prepare_tools()
    result = await search.execute(tool_names=[target.name])
    acknowledge(first, result)
    ref = json.loads(result.content)["activated"][0]["tool_ref"]
    second, _, _, _ = setup()
    assert "search again" in second.prepare_tools().resolve_call(call(ref, '{}'))[2].lower()


async def prepared_runtime(target):
    engine, search, _, tools = setup()
    tools[target.name] = target
    engine.prepare_tools()
    result = await search.execute(tool_names=[target.name])
    acknowledge(engine, result)
    return engine._tool_exposure, tools, json.loads(result.content)["activated"][0]["tool_ref"]


class RoutedModel:
    def __init__(self, calls):
        self.calls = calls
        self.step = 0

    async def generate_stream(self, messages, tools=None, **kwargs):
        from box_agent.schema import StreamEvent
        self.step += 1
        if self.step == 1:
            yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=self.calls)
        else:
            yield StreamEvent(type="text", delta="done")
            yield StreamEvent(type="finish", finish_reason="stop")


@pytest.mark.asyncio
async def test_malformed_envelopes_explain_the_correction_before_dispatch():
    from box_agent.events import ToolCallResult
    from box_agent.runtime import run_agent_loop

    executed = []

    class Recording(Deferred):
        async def execute(self, value):
            executed.append(value)
            return ToolResult(success=True, content=value)

    manager, tools, ref = await prepared_runtime(Recording())
    outer_title = call(ref, '{"value":"misplaced title"}')
    outer_title.function.arguments["title"] = "unexpected"
    invalid_input = call(ref, ["not an object"])
    valid = call(ref, '{"value":"corrected"}')
    outer_title.id, invalid_input.id, valid.id = "outer", "invalid", "valid"
    results = {
        event.tool_call_id: event async for event in run_agent_loop(
            llm=RoutedModel([outer_title, invalid_input, valid]), tools=tools,
            tool_exposure_manager=manager, messages=[Message(role="user", content="go")],
            max_steps=2,
        ) if isinstance(event, ToolCallResult)
    }
    assert not results["outer"].success and "unexpected outer fields ['title']" in results["outer"].error
    assert not results["invalid"].success and "JSON string or object" in results["invalid"].error
    assert results["valid"].success and executed == ["corrected"]


@pytest.mark.asyncio
@pytest.mark.parametrize("decoded", [False, True], ids=["json-string", "decoded-object"])
async def test_routed_hook_sees_real_name_and_arguments_and_validation_after_change(decoded):
    from box_agent.events import ToolCallResult
    from box_agent.hooks import BaseHook
    from box_agent.runtime import run_agent_loop
    calls = []
    class Recording(Deferred):
        async def execute(self, value):
            calls.append(value)
            return ToolResult(success=True, content=value)
    class Hook(BaseHook):
        async def on_tool_start(self, *, tool_call_id, tool_name, arguments):
            assert tool_name == "append_file" and arguments == {"value": "valid"}
            return {"value": 42}
    target = Recording()
    manager, tools, ref = await prepared_runtime(target)
    events = [event async for event in run_agent_loop(
        llm=RoutedModel([call(ref, {"value": "valid"} if decoded else '{"value":"valid"}')]), tools=tools,
        tool_exposure_manager=manager, messages=[Message(role="user", content="go")],
        hooks=[Hook()], max_steps=2,
    )]
    result = next(event for event in events if isinstance(event, ToolCallResult))
    assert result.tool_name == "append_file" and not result.success
    assert result.raw_output["code"] == "INVALID_TOOL_ARGUMENTS"
    assert calls == []


@pytest.mark.asyncio
async def test_decoded_arguments_do_not_skip_target_schema_validation():
    from box_agent.events import ToolCallResult
    from box_agent.runtime import run_agent_loop
    calls = []

    class Recording(Deferred):
        async def execute(self, value):
            calls.append(value)
            return ToolResult(success=True, content=value)

    manager, tools, ref = await prepared_runtime(Recording())
    events = [event async for event in run_agent_loop(
        llm=RoutedModel([call(ref, {"value": 42})]), tools=tools,
        tool_exposure_manager=manager, messages=[Message(role="user", content="go")], max_steps=2,
    )]
    result = next(event for event in events if isinstance(event, ToolCallResult))
    assert not result.success and result.raw_output["code"] == "INVALID_TOOL_ARGUMENTS"
    assert calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("decoded", [False, True], ids=["json-string", "decoded-object"])
async def test_routed_permission_retry_rechecks_revocation_and_cancellation(cancel, decoded):
    from box_agent.events import ToolCallResult
    from box_agent.runtime import run_agent_loop
    state = {"cancelled": False, "attempts": 0, "effects": 0}
    class Gated(Deferred):
        async def execute(self, value):
            state["attempts"] += 1
            if state["attempts"] == 1:
                return ToolResult(success=False, permission_request={"scope": "fixture"})
            state["effects"] += 1
            return ToolResult(success=True, content=value)
    manager, tools, ref = await prepared_runtime(Gated())
    class Approver:
        async def negotiate(self, request):
            if cancel:
                state["cancelled"] = True
            else:
                tools.pop("append_file")
            return True
    events = [event async for event in run_agent_loop(
        llm=RoutedModel([call(ref, {"value": "ok"} if decoded else '{"value":"ok"}')]), tools=tools,
        tool_exposure_manager=manager, messages=[Message(role="user", content="go")],
        permission_negotiator=Approver(), is_cancelled=lambda: state["cancelled"], max_steps=2,
    )]
    assert state["attempts"] == 1 and state["effects"] == 0
    result = next(event for event in events if isinstance(event, ToolCallResult))
    assert not result.success


@pytest.mark.asyncio
async def test_routed_parallel_calls_reuse_scheduler():
    import asyncio
    from box_agent.events import ToolCallResult
    from box_agent.runtime import run_agent_loop
    entered = set()
    both_entered = asyncio.Event()
    class Parallel(Deferred):
        parallel_safe = True
        async def execute(self, value):
            entered.add(value)
            if len(entered) == 2:
                both_entered.set()
            await asyncio.wait_for(both_entered.wait(), timeout=2)
            return ToolResult(success=True, content=value)
    manager, tools, ref = await prepared_runtime(Parallel())
    first, second = call(ref, '{"value":"a"}'), call(ref, '{"value":"b"}')
    first.id, second.id = "a", "b"
    events = [event async for event in run_agent_loop(
        llm=RoutedModel([first, second]), tools=tools, tool_exposure_manager=manager,
        messages=[Message(role="user", content="go")], max_steps=2,
    )]
    results = [event for event in events if isinstance(event, ToolCallResult)]
    assert entered == {"a", "b"}
    assert len(results) == 2 and all(result.success and result.tool_name == "append_file" for result in results)


@pytest.mark.asyncio
async def test_replayed_search_history_does_not_reauthorize_cold_session_ref():
    first, search, target, _ = setup()
    first.prepare_tools()
    result = await search.execute(tool_names=[target.name])
    acknowledge(first, result)
    ref = json.loads(result.content)["activated"][0]["tool_ref"]
    restored, _, _, _ = setup()
    restored.prepare_tools()
    restored._tool_exposure.acknowledge_search_results([Message(
        role="tool", name="tool_search", tool_call_id="search", content=result.content)])
    error = restored.prepare_tools().resolve_call(call(ref, '{"value":"ok"}'))[2]
    assert error and "search again" in error.lower()

@pytest.mark.asyncio
async def test_discovery_only_offers_examples_owned_by_tools_and_valid_for_their_schema():
    from box_agent.plugins.repl.tools import create_tools
    from box_agent.tools.schema_validation import validate_tool_arguments

    engine, search, target, tools = setup()
    repl = create_tools(None)
    tools.update((tool.name, tool) for tool in repl)
    engine.prepare_tools()
    result = await search.execute(tool_names=[target.name, *(tool.name for tool in repl)])
    items = {item["name"]: item for item in json.loads(result.content)["activated"]}
    assert "call_example" not in items[target.name]
    for tool in repl:
        item = items[tool.name]
        example = item["call_example"]
        assert example["tool_ref"] == item["tool_ref"]
        assert not validate_tool_arguments(item["input_schema"], json.loads(example["arguments_json"]))
    assert "getBrowser" not in items["cua_repl_js"]["description"]
    assert "getApp" not in items["cua_repl_reset"]["description"]
    native_example = items["cua_repl_js"]["call_example"]
    acknowledge(engine, result)
    resolved, routed, error = engine.prepare_tools().resolve_call(
        call(native_example["tool_ref"], native_example["arguments_json"])
    )
    assert routed and error is None
    assert resolved.function.name == "cua_repl_js"
    assert resolved.function.arguments == json.loads(native_example["arguments_json"])
    assert resolved.function.arguments["title"]
