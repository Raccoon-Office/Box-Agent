"""Model-selected targets keep host bindings across both browser interfaces."""
import asyncio
import json
from contextlib import closing
from types import SimpleNamespace

import pytest
from mcp.types import CallToolResult, TextContent

from box_agent.schema import Message
from box_agent.tools.base import ToolInvocationContext
from box_agent.tools.browser_intent import (
    BrowserToolIntentPolicy, bind_browser_intent, browser_history_reader, current_browser_intent, scoped_browser_intent,
)
from box_agent.plugins.repl.tools import create_tools
from box_agent.tools.engine.execution import invoke_tool_once
from box_agent.session_log import SessionLog
from tests.test_browser_continuation_compatibility import A, B, previous_turn
from tests.test_browser_policy_followup import Gateway, policy, tool
from tests.test_repl_runtime import js, runtime
from tests.test_session_log_compaction_plan import make_plan


@pytest.mark.asyncio
@pytest.mark.parametrize("name,nested", [
    ("user_browser_snapshot", False), ("user_browser_read_current_page", False),
    ("user_browser_read_page", False), ("user_browser_read_article", False),
    ("user_browser_session_call", True),
])
async def test_explicit_current_selection_observes_a_new_target_without_changing_the_wire_schema(name, nested):
    gateway = PageGateway()
    gateway.identity = B
    target = tool(name, gateway, nested=nested)
    bound = policy("查看我刚切换到的浏览器页面")
    arguments = {"page_target": "current", "expected_tab": A}
    if nested:
        arguments = {"page_target": "current", "session_id": "cache", "action": "read_page",
                     "args": {"expected_tab": A}}
    assert target.parameters["properties"]["page_target"]["enum"] == ["bound", "current"]
    with bind_browser_intent(bound):
        result = await target.invoke(arguments)
    assert result.success, result.error
    expected = {"session_id": "cache", "action": "read_page", "args": {}} if nested else {}
    assert gateway.calls == [(name, expected)]
    assert bound.continued_tab == B
    assert result._user_browser_tab == B
    assert B not in result.content


@pytest.mark.asyncio
async def test_new_url_receipt_replaces_the_previous_binding_within_the_same_run():
    bound = policy()
    gateway = Gateway(B)
    opened = tool("user_browser_open_tab_and_read", gateway)
    reader = tool("user_browser_read_page", gateway)
    with bind_browser_intent(bound):
        assert (await opened.invoke({"url": "https://example.test/new"})).success
        assert (await reader.invoke({})).success
    assert gateway.calls == [{"url": "https://example.test/new"}, {"expected_tab": B}]


@pytest.mark.asyncio
async def test_missing_identity_after_new_target_cannot_resurrect_old_history():
    bound = policy()
    gateway = Gateway(None)
    opened = tool("user_browser_open_tab_and_read", gateway)
    with bind_browser_intent(bound):
        result = await opened.invoke({"url": "https://example.test/new"})
        assert result.success
        assert result._user_browser_tab == ""
        blocked = await tool("user_browser_read_page", gateway).invoke({})
    assert not blocked.success and "BROWSER_TARGET_UNAVAILABLE" in blocked.error
    assert len(gateway.calls) == 1
    history = previous_turn(A) + [Message(role="tool", name="browser_repl_js", content="new page",
                                        user_browser_tab=result._user_browser_tab)]
    restored = BrowserToolIntentPolicy.for_turn(current_turn_text="继续整理", messages=history)
    assert restored.continued_tab is None and restored.implicit_continuation


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["read_page", "open_url", "extract_structured_data"])
async def test_nested_url_operations_without_identity_clear_the_old_target(action):
    bound = policy()
    gateway = Gateway(None, action)
    nested = tool("user_browser_session_call", gateway, nested=True)
    with bind_browser_intent(bound):
        result = await nested.invoke({"session_id": "cache", "action": action,
                                      "args": {"url": "https://example.test/new"}})
    assert result.success and result._user_browser_tab == ""
    assert bound.continued_tab is None
    history = previous_turn(A) + [Message(role="tool", name=nested.name,
                                        content=result.content, user_browser_tab=result._user_browser_tab)]
    restored = BrowserToolIntentPolicy.for_turn(current_turn_text="继续", messages=history)
    assert restored.continued_tab is None and restored.implicit_continuation
    # Older Session Logs have no explicit empty receipt metadata.
    history[-1].user_browser_tab = None
    restored_legacy = BrowserToolIntentPolicy.for_turn(current_turn_text="继续", messages=history)
    assert restored_legacy.continued_tab is None and restored_legacy.implicit_continuation


@pytest.mark.asyncio
@pytest.mark.parametrize("identity", [A, ""])
@pytest.mark.parametrize("legacy_store", [False, True])
async def test_compacted_and_reloaded_history_restores_binding_or_missing_receipt(tmp_path, identity, legacy_store):
    messages = [Message(role="user", content="查看页面"),
                Message(role="tool", name="browser_repl_js", content="page", user_browser_tab=A),
                Message(role="tool", name="browser_repl_js", content="new target", user_browser_tab=identity),
                Message(role="user", content="继续整理")]
    with closing(SessionLog.create(tmp_path, session_id="browser-compaction", cwd=tmp_path)) as log:
        log.append_unlogged_messages(messages, turn=1, step=1)
        plan = make_plan(messages, cut_index=4, cut_seq=messages[-1]._surface_seq)
        log.append("compaction/start", {"format": 2})
        log.commit_compaction(plan, turn=1, step=2)
        assert not any(message.user_browser_tab is not None for message in log.replay().messages)
        log.flush()
    with closing(SessionLog.open(tmp_path, session_id="browser-compaction", cwd=tmp_path)) as log:
        store = SimpleNamespace(history_messages=log.history_messages) if legacy_store else log
        policy = BrowserToolIntentPolicy.for_turn(current_turn_text="继续整理", messages=log.replay().messages,
                                                 history_reader=browser_history_reader(store))
        await policy.restore_context()
        assert policy.continued_tab == (identity or None) and policy.implicit_continuation
        if identity:
            assert policy.prepare_call("user_browser_snapshot", {}, {"properties": {"expected_tab": {}}}) == (
                {"expected_tab": identity}, identity,
            )
        else:
            with pytest.raises(ValueError, match="BROWSER_TARGET_UNAVAILABLE"):
                policy.prepare_call("user_browser_snapshot", {}, {"properties": {"expected_tab": {}}})


@pytest.mark.asyncio
async def test_browser_restore_only_materializes_recent_tool_receipts_off_the_event_loop(tmp_path, monkeypatch):
    import threading
    import box_agent.session_log as session_log_module

    messages = [Message(role="tool", name="browser_repl_js", content="old page", user_browser_tab=A)]
    messages.extend(Message(role="user" if i % 2 == 0 else "assistant", content="old text " * 100)
                    for i in range(200))
    messages.extend([
        Message(role="tool", name="browser_repl_js", content="latest page", user_browser_tab=B),
        Message(role="tool", name="read_file", content="unrelated result"),
        Message(role="user", content="continue"),
    ])
    with closing(SessionLog.create(tmp_path, session_id="bounded-browser-read", cwd=tmp_path)) as log:
        log.append_unlogged_messages(messages, turn=1, step=1)
        original_validate = Message.model_validate
        original_copy = session_log_module.deepcopy
        validated, copied = [], []

        def validate(cls, payload, *args, **kwargs):
            validated.append((payload.get("name"), threading.get_ident()))
            return original_validate(payload, *args, **kwargs)

        def copy(value):
            copied.append(value)
            return original_copy(value)

        monkeypatch.setattr(Message, "model_validate", classmethod(validate))
        monkeypatch.setattr(session_log_module, "deepcopy", copy)
        assert len(log.history_messages()) == len(messages)
        assert len(validated) == len(copied) == len(messages)
        validated.clear()
        copied.clear()
        policy = BrowserToolIntentPolicy.for_turn(
            current_turn_text="continue", messages=[], history_reader=browser_history_reader(log),
        )
        await policy.restore_context()
        assert policy.continued_tab == B
        assert [name for name, _ in validated] == ["read_file", "browser_repl_js"]
        assert len(copied) == 2
        assert all(thread != threading.get_ident() for _, thread in validated)


@pytest.mark.asyncio
@pytest.mark.parametrize("compaction", [None, 1, 2])
@pytest.mark.parametrize("earlier_binding", [None, A])
@pytest.mark.parametrize("cell_failed", [False, True])
async def test_legacy_repl_page_without_identity_requires_reselection_after_reload(
    tmp_path, compaction, earlier_binding, cell_failed,
):
    messages = previous_turn(None)
    if earlier_binding:
        messages.insert(0, Message(role="tool", name="browser_repl_js", content="older page",
                                   user_browser_tab=earlier_binding))
    if cell_failed:
        messages[-2].content = "Error: later JavaScript failed after reading the page"
    metadata = {"success": not cell_failed, "rawOutput": {
        "operations": [{"tool": "user_browser_snapshot", "success": True}],
    }}
    with closing(SessionLog.create(tmp_path, session_id="legacy-repl", cwd=tmp_path)) as log:
        log.append_unlogged_messages(messages, turn=1, step=1,
                                     tool_result_metadata={"previous": metadata})
        if compaction == 1:
            head = Message(role="user", source="runtime", content="Summary")
            log.append("compaction/start", {})
            log.append("compaction/summary", {"message": head.model_dump()})
            log.replace_surface([head], turn=1, step=2)
            log.append("compaction/end", {})
        elif compaction == 2:
            log.append("compaction/start", {"format": 2})
            log.commit_compaction(make_plan(
                messages, cut_index=len(messages), cut_seq=messages[-1]._surface_seq,
            ), turn=1, step=2)
        log.flush()
    with closing(SessionLog.open(tmp_path, session_id="legacy-repl", cwd=tmp_path)) as log:
        bound = BrowserToolIntentPolicy.for_turn(
            current_turn_text="继续", messages=log.replay().messages, history_reader=browser_history_reader(log),
        )
        gateway = PageGateway()
        gateway.identity = B
        snapshot = tool("user_browser_snapshot", gateway)
        with bind_browser_intent(bound):
            rejected = await snapshot.invoke({})
            assert not rejected.success and "BROWSER_TARGET_UNAVAILABLE" in rejected.error
            assert gateway.calls == []
            assert (await snapshot.invoke({"page_target": "current"})).success
            assert (await snapshot.invoke({})).success
        assert gateway.calls == [(snapshot.name, {}), (snapshot.name, {"expected_tab": B})]


@pytest.mark.asyncio
@pytest.mark.parametrize("operations", [
    [], [{"tool": "managed_browser_snapshot", "success": True}],
    [{"tool": "user_browser_snapshot", "success": False}],
])
@pytest.mark.parametrize("earlier_binding", [None, A])
async def test_legacy_repl_without_a_successful_user_page_keeps_the_previous_target(
    tmp_path, operations, earlier_binding,
):
    messages = previous_turn(None)
    if earlier_binding:
        messages.insert(0, Message(role="tool", name="browser_repl_js", content="older page",
                                   user_browser_tab=earlier_binding))
    with closing(SessionLog.create(tmp_path, session_id="legacy-other", cwd=tmp_path)) as log:
        log.append_unlogged_messages(messages, turn=1, step=1, tool_result_metadata={
            "previous": {"success": True, "rawOutput": {"operations": operations}},
        })
        log.flush()
    with closing(SessionLog.open(tmp_path, session_id="legacy-other", cwd=tmp_path)) as log:
        bound = BrowserToolIntentPolicy.for_turn(
            current_turn_text="查看页面", messages=log.replay().messages, history_reader=browser_history_reader(log),
        )
        gateway = PageGateway()
        with bind_browser_intent(bound):
            result = await tool("user_browser_snapshot", gateway).invoke({})
        assert result.success, result.error
        assert gateway.calls == [("user_browser_snapshot", {"expected_tab": A} if earlier_binding else {})]


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [
    {"page_target": "unknown"}, {"page_target": ["current"]},
    {"page_target": "current", "url": "https://example.test"},
])
async def test_invalid_target_selection_is_rejected_before_dispatch(arguments):
    gateway = Gateway()
    with bind_browser_intent(policy()):
        result = await tool("user_browser_read_page", gateway).invoke(arguments)
    assert not result.success and "INVALID_BROWSER_TARGET" in result.error
    assert gateway.calls == []


@pytest.mark.asyncio
async def test_selecting_current_is_not_a_permission_override():
    class Deny:
        async def check_invocation(self, name, arguments):
            return SimpleNamespace(code="DENIED", message="fixture capability denied")

    gateway = Gateway()
    with bind_browser_intent(policy()):
        result = await invoke_tool_once(
            tool("user_browser_read_page", gateway), {"page_target": "current"},
            ToolInvocationContext(capability_gates=(Deny(),)),
        )
    assert not result.success and "fixture capability denied" in result.error
    assert gateway.calls == []


@pytest.mark.parametrize("name", ["user_browser_click", "user_browser_fill", "user_browser_submit"])
def test_retargeting_requires_a_read_before_actions(name):
    with pytest.raises(ValueError, match="fresh current-page read or snapshot"):
        policy().prepare_call(name, {"page_target": "current", "ref": "old-ref"}, {})


class PageGateway:
    def __init__(self):
        self.identity = A
        self.calls = []

    async def call_tool(self, name, arguments, **kwargs):
        self.calls.append((name, dict(arguments)))
        if "expected_tab" in arguments and arguments["expected_tab"] != self.identity:
            return CallToolResult(isError=True, content=[TextContent(type="text", text="tab_mismatch")])
        if name == "user_browser_open_tab_and_read":
            self.identity = B
            data = {"metadata": {"tabBinding": B}, "mode": "full", "content": "new page"}
        elif name in {"user_browser_read_current_page", "user_browser_read_page", "user_browser_read_article", "user_browser_session_call"}:
            data = {"metadata": {"tabBinding": self.identity}, "mode": "full", "content": "page"}
        else:
            data = {"tabBinding": self.identity, "elements": [{"ref": "snapshot:e1", "name": "Expand"}]}
        return CallToolResult(content=[TextContent(type="text", text=json.dumps({
            "ok": True, "source": "browser_connector", "action": arguments.get("action", "read_page"), "data": data,
        }))])


@pytest.mark.asyncio
async def test_repl_rejects_old_refs_after_legacy_retarget_and_rebinds_with_new_refs(runtime):
    gateway = PageGateway()
    snapshot = tool("user_browser_snapshot", gateway)
    click = tool("user_browser_click", gateway)
    click._parameters["properties"]["ref"] = {"type": "string"}
    runtime.agent.tools = {t.name: t for t in (snapshot, click)}
    bound = BrowserToolIntentPolicy.for_turn(current_turn_text="查看我的Google浏览器打开的页面", messages=[])
    with bind_browser_intent(bound):
        initial = await js(runtime, "var browser = await cua.getBrowser('user'); var tab = await browser.getTab('current');", "user")
        assert initial.success, initial.error
        backend = runtime.realms["user"].service.browser
        old_ref = next(iter(backend.refs))
        gateway.identity = B
        assert (await snapshot.invoke({"page_target": "current"})).success
        assert bound.continued_tab == B
        calls = len(gateway.calls)
        stale = await js(runtime, f"await tab.click({json.dumps(old_ref)});", "user")
        assert not stale.success and "HandleScopeMismatch" in stale.error
        assert len(gateway.calls) == calls
        fresh = await js(runtime, "var oldTab = tab; tab = await browser.getTab('current');", "user")
        assert fresh.success, fresh.error
        calls = len(gateway.calls)
        old_handle = await js(runtime, "await oldTab.readText();", "user")
        assert not old_handle.success and "HandleScopeMismatch" in old_handle.error
        assert len(gateway.calls) == calls
        new_ref = next(iter(backend.refs))
        assert new_ref != old_ref
        clicked = await js(runtime, f"await tab.click({json.dumps(new_ref)});", "user")
        assert clicked.success, clicked.error
        assert gateway.calls[-1][1]["expected_tab"] == B


@pytest.mark.asyncio
async def test_repl_adopts_a_new_url_before_the_next_operation_in_the_same_cell(runtime):
    gateway = PageGateway()
    snapshot = tool("user_browser_snapshot", gateway)
    opened = tool("user_browser_open_tab_and_read", gateway)
    runtime.agent.tools = {t.name: t for t in (snapshot, opened)}
    bound = policy("查看我的Google浏览器打开的页面")
    with bind_browser_intent(bound):
        result = await js(runtime, "var b = await cua.getBrowser('user'); await b.openAndRead('https://example.test/new'); var t = await b.getTab('current');", "user")
    assert result.success, result.error
    assert gateway.calls[-1][1] == {"expected_tab": B}
    assert result._user_browser_tab == B


@pytest.mark.asyncio
async def test_repl_opening_new_url_invalidates_an_existing_tab_handle(runtime):
    gateway = PageGateway()
    snapshot = tool("user_browser_snapshot", gateway)
    opened = tool("user_browser_open_tab_and_read", gateway)
    runtime.agent.tools = {t.name: t for t in (snapshot, opened)}
    bound = policy()
    with bind_browser_intent(bound):
        initial = await js(runtime, "var b = await cua.getBrowser('user'); var oldTab = await b.getTab('current');", "user")
        assert initial.success, initial.error
        assert (await js(runtime, "await b.openAndRead('https://example.test/new');", "user")).success
        calls = len(gateway.calls)
        stale = await js(runtime, "await oldTab.readText();", "user")
        assert not stale.success and "HandleScopeMismatch" in stale.error
        assert len(gateway.calls) == calls


@pytest.mark.asyncio
@pytest.mark.parametrize("initial,targets", [(A, (B, A)), (A, (A,)), (None, (B,))])
@pytest.mark.parametrize("operation", ["readText", "click"])
async def test_direct_reselection_invalidates_old_repl_objects_before_any_new_observation(runtime, initial, targets, operation):
    gateway = PageGateway()
    gateway.identity = initial
    snapshot = tool("user_browser_snapshot", gateway)
    reader = tool("user_browser_read_current_page", gateway)
    click = tool("user_browser_click", gateway)
    click._parameters["properties"]["ref"] = {"type": "string"}
    runtime.agent.tools = {t.name: t for t in (snapshot, reader, click)}
    bound = BrowserToolIntentPolicy.for_turn(current_turn_text="查看当前页", messages=[])
    with bind_browser_intent(bound):
        initial_result = await js(runtime, "var b = await cua.getBrowser('user'); var oldTab = await b.getTab('current');", "user")
        assert initial_result.success, initial_result.error
        backend = runtime.realms["user"].service.browser
        old_ref = next(iter(backend.refs))
        for identity in targets:
            gateway.identity = identity
            assert (await reader.invoke({"page_target": "current"})).success
        calls = len(gateway.calls)
        expression = "await oldTab.readText();" if operation == "readText" else f"await oldTab.click({json.dumps(old_ref)});"
        rejected = await js(runtime, expression, "user")
        assert not rejected.success and "HandleScopeMismatch" in rejected.error
        assert len(gateway.calls) == calls
        current = await js(runtime, "var tab = await b.getTab('current'); await tab.readText();", "user")
        assert current.success, current.error


@pytest.mark.asyncio
async def test_runtime_scope_invalidates_persistent_repl_before_first_repl_call_of_new_run(runtime):
    gateway = PageGateway()
    snapshot = tool("user_browser_snapshot", gateway)
    reader = tool("user_browser_read_current_page", gateway)
    tools = {t.name: t for t in (snapshot, reader, *create_tools(runtime))}
    runtime.agent.tools = tools
    with bind_browser_intent(BrowserToolIntentPolicy.for_turn(current_turn_text="查看页面", messages=[])):
        assert (await js(runtime, "var b = await cua.getBrowser('user'); var oldTab = await b.getTab('current');", "user")).success

    async def next_run():
        for identity in (B, A):
            gateway.identity = identity
            assert (await reader.invoke({"page_target": "current"})).success
        before = len(gateway.calls)
        result = await js(runtime, "await oldTab.readText();", "user")
        assert len(gateway.calls) == before
        yield result

    scoped = scoped_browser_intent(next_run(), messages=previous_turn(A), tools=tools.values())
    results = [result async for result in scoped]
    assert not results[0].success and "HandleScopeMismatch" in results[0].error
    assert current_browser_intent() is None


@pytest.mark.asyncio
async def test_failed_reselection_preserves_the_previous_repl_target(runtime):
    class RejectingGateway(PageGateway):
        reject = False

        async def call_tool(self, name, arguments, **kwargs):
            if self.reject:
                return CallToolResult(isError=True, content=[TextContent(type="text", text="connection unavailable")])
            return await super().call_tool(name, arguments, **kwargs)

    gateway = RejectingGateway()
    snapshot = tool("user_browser_snapshot", gateway)
    reader = tool("user_browser_read_current_page", gateway)
    runtime.agent.tools = {t.name: t for t in (snapshot, reader)}
    bound = BrowserToolIntentPolicy.for_turn(current_turn_text="查看页面", messages=[])
    with bind_browser_intent(bound):
        assert (await js(runtime, "var b = await cua.getBrowser('user'); var tab = await b.getTab('current');", "user")).success
        gateway.reject = True
        assert not (await reader.invoke({"page_target": "current"})).success
        gateway.reject = False
        assert bound.continued_tab == A
        result = await js(runtime, "await tab.readText();", "user")
        assert result.success, result.error


@pytest.mark.asyncio
async def test_browser_scope_can_be_pulled_and_closed_by_different_tasks():
    seen = []

    async def events():
        try:
            seen.append(current_browser_intent().continued_tab)
            yield "started"
        finally:
            seen.append(current_browser_intent().continued_tab)

    scoped = scoped_browser_intent(events(), messages=previous_turn(A))
    assert await asyncio.create_task(anext(scoped)) == "started"
    assert current_browser_intent() is None
    await asyncio.create_task(scoped.aclose())
    assert seen == [A, A]
    assert current_browser_intent() is None


@pytest.mark.asyncio
async def test_reselection_succeeds_when_repl_worker_has_no_browser_facade_yet(runtime):
    gateway = PageGateway()
    snapshot = tool("user_browser_snapshot", gateway)
    reader = tool("user_browser_read_current_page", gateway)
    tools = {t.name: t for t in (snapshot, reader, *create_tools(runtime))}
    runtime.agent.tools = tools
    assert (await js(runtime, "nodeRepl.write('ready');", "user")).success
    assert runtime.realms["user"].service.browser is None

    async def run():
        yield await reader.invoke({"page_target": "current"})
        yield await js(runtime, "var b = await cua.getBrowser('user'); var tab = await b.getTab('current');", "user")

    results = [result async for result in scoped_browser_intent(run(), messages=[], tools=tools.values())]
    assert all(result.success for result in results), [result.error for result in results]
    assert gateway.calls == [
        ("user_browser_read_current_page", {}), ("user_browser_snapshot", {"expected_tab": A}),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("identity", [A, "", None], ids=["bound", "unknown", "no-page-operation"])
async def test_cancelled_repl_preserves_completed_page_target_after_session_reload(tmp_path, runtime, identity):
    from box_agent.agent import Agent
    from box_agent.events import DoneEvent, StopReason, ToolCallResult
    from box_agent.plugins.repl import RunBinding
    from tests.test_tool_engine_preparation_integration import ScriptedLLM, _call

    gateway = PageGateway()
    gateway.identity = identity or None
    snapshot = tool("user_browser_snapshot", gateway)
    snapshot._always_load = True
    repl = create_tools(runtime, capabilities=("browser",))[0]
    code = "await new Promise(r => setTimeout(r, 10000));"
    if identity is not None:
        code = "var b = await cua.getBrowser('user'); var t = await b.getTab('current'); " + code
    log = SessionLog.create(tmp_path, session_id="cancelled-repl", cwd=tmp_path)
    model = ScriptedLLM(
        _call("discover", "tool_search", tool_names=[repl.name]),
        _call("observe", repl.name, mode="user", code=code, timeout_ms=15000),
    )
    agent = Agent(llm_client=model,
                  system_prompt="fixture", tools=[repl, snapshot], workspace_dir=str(tmp_path),
                  session_log=log, deferred_mcp_loading_enabled=False)
    binding = RunBinding(SimpleNamespace(options=SimpleNamespace(current_turn_text="读取当前页面")))
    binding.install_agent(agent)
    agent.add_user_message("读取当前页面")
    cancel = asyncio.Event()

    async def collect():
        return [event async for event in agent.run_events(cancel_event=cancel)]

    running = asyncio.create_task(collect())
    try:
        async def ready():
            while True:
                realm = runtime.realms.get("user")
                if realm and realm.cell and (identity is None or realm.cell.get("user_tab") == identity):
                    return
                if running.done():
                    pytest.fail(f"run ended before observation: {running.result()}")
                await asyncio.sleep(0.01)

        await asyncio.wait_for(ready(), 5)
        cancel.set()
        events = await asyncio.wait_for(running, 5)
        assert any(isinstance(event, DoneEvent) and event.stop_reason == StopReason.CANCELLED for event in events)
        cancelled = next(event for event in events if isinstance(event, ToolCallResult) and event.tool_name == repl.name)
        assert not cancelled.success and "cancelled" in cancelled.error
        message = next(message for _, message, _ in log.history_messages() if message.name == repl.name)
        assert message.user_browser_tab == identity
        expected_ops = [{"tool": snapshot.name, "success": True}] if identity is not None else []
        assert (cancelled.raw_output or {"operations": []}) == {"operations": expected_ops}
    finally:
        cancel.set()
        await running
        binding.close()
        log.close()

    gateway.identity = B
    before = len(gateway.calls)
    with closing(SessionLog.open(tmp_path, session_id="cancelled-repl", cwd=tmp_path)) as log:
        resumed = Agent(llm_client=ScriptedLLM(_call("continue", snapshot.name)), system_prompt="fixture", tools=[snapshot],
                        workspace_dir=str(tmp_path), session_log=log, deferred_mcp_loading_enabled=False)
        resumed.add_user_message("继续")
        events = [event async for event in resumed.run_events()]
        result = next(event for event in events if isinstance(event, ToolCallResult))
        if identity is None:
            assert result.success
            assert gateway.calls[before:] == [(snapshot.name, {})]
        elif identity:
            assert not result.success and "tab_mismatch" in result.error
            assert gateway.calls[before:] == [(snapshot.name, {"expected_tab": A})]
        else:
            assert not result.success and "BROWSER_TARGET_UNAVAILABLE" in result.error
            assert gateway.calls[before:] == []
