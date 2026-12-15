"""Current-page calls keep host bindings across both browser interfaces."""
import asyncio
import json
from contextlib import aclosing, closing, nullcontext
from types import SimpleNamespace

import pytest
from mcp.types import CallToolResult, TextContent

from box_agent.agent import Agent
from box_agent.events import DoneEvent, StopReason, ToolCallResult
from box_agent.schema import Message, StreamEvent
from box_agent.tools.base import ToolInvocationContext
from box_agent.tools.browser_intent import (
    BrowserToolIntentPolicy, bind_browser_intent, current_browser_intent, scoped_browser_intent,
)
from box_agent.plugins.repl.tools import create_tools
from box_agent.tools.engine.execution import invoke_tool_once
from box_agent.session_log import SessionLog
from tests.test_browser_continuation_compatibility import A, B, previous_turn, run_legacy
from tests.test_browser_policy_followup import Gateway, policy, tool
from tests.test_repl_runtime import js, runtime
from tests.test_session_log_compaction_plan import make_plan
from tests.test_tool_engine_preparation_integration import RecordingTool, ScriptedLLM, _call


@pytest.mark.asyncio
@pytest.mark.parametrize("name,nested", [
    ("user_browser_snapshot", False), ("user_browser_read_current_page", False),
    ("user_browser_read_page", False), ("user_browser_read_article", False),
    ("user_browser_session_call", True),
])
async def test_model_cannot_replace_an_existing_target_with_the_active_tab(name, nested):
    gateway = PageGateway()
    gateway.identity = B
    target = tool(name, gateway, nested=nested)
    bound = policy("继续处理原页面")
    arguments = {"session_id": "cache", "action": "read_page", "args": {}} if nested else {}
    with bind_browser_intent(bound):
        rejected = await target.invoke({**arguments, "page_target": "current"})
        assert not rejected.success
        assert gateway.calls == []
        assert bound.continued_tab == A
        assert "page_target" not in target.parameters["properties"]
        mismatch = await target.invoke(arguments)
        assert not mismatch.success and "tab_mismatch" in mismatch.error
        assert "Return to the previously selected tab" in mismatch.content
        assert bound.continued_tab == A
        gateway.identity = A
        assert (await target.invoke(arguments)).success
    expected = {"expected_tab": A}
    if nested:
        expected = {**arguments, "args": expected}
    assert gateway.calls == [(name, expected), (name, expected)]


@pytest.mark.asyncio
@pytest.mark.parametrize("routed", [False, True], ids=["direct", "call-tool"])
async def test_tab_mismatch_guidance_reaches_the_model(tmp_path, routed):
    gateway = PageGateway()
    gateway.identity = B
    snapshot = tool("user_browser_snapshot", gateway)
    snapshot._always_load = True
    result, calls, agent = await run_legacy(tmp_path, B, tool=snapshot, routed=routed)
    assert not result.success and calls == [(snapshot.name, {"expected_tab": A})]
    reply = next(m for m in agent.messages if m.role == "tool" and m.tool_call_id == "legacy")
    assert "tab_mismatch" in reply.content and "Return to the previously selected tab" in reply.content
    assert "confirm the new current page" not in reply.content


@pytest.mark.asyncio
async def test_repl_tab_mismatch_guidance_keeps_original_target(runtime):
    gateway = PageGateway()
    gateway.identity = B
    snapshot = tool("user_browser_snapshot", gateway)
    runtime.agent.tools = {snapshot.name: snapshot}
    bound = policy()
    with bind_browser_intent(bound):
        result = await js(runtime, "var b = await cua.getBrowser('user'); await b.getTab('current');", "user")
        assert not result.success and "Return to the previously selected tab" in result.error
        assert bound.continued_tab == A
        gateway.identity = A
        assert (await js(runtime, "await b.getTab('current');", "user")).success
    assert gateway.calls == [(snapshot.name, {"expected_tab": A})] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["user_browser_read_section", "user_browser_session_call"])
@pytest.mark.parametrize("original", [A, "", None], ids=["bound", "unknown", "section-only"])
async def test_old_section_receipts_are_only_a_fallback_in_memory_and_after_reload(tmp_path, name, original):
    messages = previous_turn(original) if original is not None else []
    section = Message(role="tool", name=name, tool_call_id="old-section", user_browser_tab=B,
                      content=json.dumps({"ok": True, "action": "read_section", "data": {"content": "cached"}}))
    messages.append(section)
    expected = B if original is None else (original or None)
    in_memory = BrowserToolIntentPolicy.for_turn(current_turn_text="继续", messages=messages)
    assert in_memory.implicit_continuation and in_memory.continued_tab == expected

    # On disk the readable text can be truncated while the Gateway action is preserved.
    metadata = {"old-section": {"rawOutput": {"mcp_structured_content": json.loads(section.content)}}}
    section.content = "Stored in file"
    with closing(SessionLog.create(tmp_path, session_id="old-section", cwd=tmp_path)) as log:
        log.append_unlogged_messages(messages, turn=1, step=1, tool_result_metadata=metadata)
        log.flush()
    with closing(SessionLog.open(tmp_path, session_id="old-section", cwd=tmp_path)) as log:
        restored = BrowserToolIntentPolicy.for_turn(
            current_turn_text="继续", messages=[], session_store=log,
        )
        gateway = PageGateway()
        gateway.identity = B
        with bind_browser_intent(restored):
            result = await tool("user_browser_snapshot", gateway).invoke({})
        assert result.success is (original is None)
        assert gateway.calls == ([] if expected is None else [("user_browser_snapshot", {"expected_tab": expected})])


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["user_browser_read_section", "user_browser_session_call"])
async def test_cached_section_from_another_tab_cannot_replace_the_live_target(name):
    gateway = PageGateway()
    gateway.identity = B
    bound = policy()
    nested = name == "user_browser_session_call"
    arguments = {"session_id": "cache", "section_id": "s1"}
    if nested:
        arguments = {"session_id": "cache", "action": "read_section", "args": {"section_id": "s1"}}
    reader = tool(name, gateway, nested=nested)
    if not nested:
        reader._parameters["properties"].update({"session_id": {"type": "string"}, "section_id": {"type": "string"}})
    with bind_browser_intent(bound):
        cached = await reader.invoke(arguments)
        assert cached.success and "cached text" in cached.content
        assert cached._user_browser_tab is None and B not in cached.content
        assert bound.continued_tab == A
        mismatch = await tool("user_browser_snapshot", gateway).invoke({})
        assert not mismatch.success and gateway.calls[-1][1] == {"expected_tab": A}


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
                                                 session_store=store)
        await policy.load_target()
        assert policy.continued_tab == (identity or None) and policy.implicit_continuation
        if identity:
            assert policy.prepare_call("user_browser_snapshot", {}, {"properties": {"expected_tab": {}}}) == (
                {"expected_tab": identity}, identity,
            )
        else:
            with pytest.raises(ValueError, match="BROWSER_TARGET_UNAVAILABLE"):
                policy.prepare_call("user_browser_snapshot", {}, {"properties": {"expected_tab": {}}})


@pytest.mark.asyncio
@pytest.mark.parametrize("identity", [A, ""], ids=["bound", "unknown"])
async def test_first_runtime_read_uses_history_checkpointed_after_run_setup(tmp_path, identity):
    from box_agent.runtime import run_agent_loop

    gateway = PageGateway()
    gateway.identity = B
    snapshot = tool("user_browser_snapshot", gateway)
    snapshot._always_load = True
    with closing(SessionLog.create(tmp_path, session_id="sdk-history", cwd=tmp_path)) as log:
        messages = [Message(role="system", content="test"), *previous_turn(identity)]
        result, = [e async for e in run_agent_loop(
            llm=ScriptedLLM(_call("read", snapshot.name)), tools={snapshot.name: snapshot},
            messages=messages, session_log=log, session_turn=1, workspace_dir=str(tmp_path), max_steps=3,
        ) if isinstance(e, ToolCallResult)]
        assert log.user_browser_tab == identity
        assert not result.success
        assert gateway.calls == ([(snapshot.name, {"expected_tab": A})] if identity else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("persistent", [False, True], ids=["memory", "session-log"])
@pytest.mark.parametrize("identity", [A, "", None], ids=["bound", "unknown", "legacy"])
async def test_sdk_tool_reply_without_name_keeps_page_guard(tmp_path, persistent, identity):
    from box_agent.runtime import run_agent_loop

    gateway = PageGateway()
    gateway.identity = B
    snapshot = tool("user_browser_snapshot", gateway)
    snapshot._always_load = True
    messages = [
        Message(role="system", content="test"), Message(role="user", content="读取页面"),
        Message(role="assistant", content="", tool_calls=[_call("first", snapshot.name)]),
        Message(role="tool", tool_call_id="first", content="page", user_browser_tab=identity),
        Message(role="user", content="继续"),
    ]
    store = closing(SessionLog.create(tmp_path, session_id="unnamed", cwd=tmp_path)) if persistent else nullcontext()
    with store as log:
        result, = [e async for e in run_agent_loop(
            llm=ScriptedLLM(_call("next", snapshot.name)), tools={snapshot.name: snapshot},
            messages=messages, session_log=log, session_turn=1 if persistent else None,
            workspace_dir=str(tmp_path), max_steps=3,
        ) if isinstance(e, ToolCallResult)]
        assert not result.success
        assert gateway.calls == ([(snapshot.name, {"expected_tab": A})] if identity else [])
    if persistent:
        with closing(SessionLog.open(tmp_path, session_id="unnamed", cwd=tmp_path)) as restored:
            assert restored.user_browser_tab == (identity or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("persistent", [False, True], ids=["memory", "session-log"])
async def test_live_browser_turns_use_session_state_without_replaying_history(tmp_path, monkeypatch, persistent):
    def unexpected_lookup(*args, **kwargs):
        pytest.fail("ordinary browser turns must not replay session history")

    gateway = PageGateway()
    snapshot = tool("user_browser_snapshot", gateway)
    snapshot._always_load = True
    store = closing(SessionLog.create(tmp_path, session_id="live-browser", cwd=tmp_path)) if persistent else nullcontext()
    with store as log:
        agent = Agent(llm_client=ScriptedLLM(), system_prompt="fixture", tools=[snapshot],
                      session_log=log, workspace_dir=str(tmp_path), deferred_mcp_loading_enabled=False)
        if persistent:
            monkeypatch.setattr(log, "history_messages", unexpected_lookup)
            monkeypatch.setattr(log, "replay", unexpected_lookup)

        async def read(call_id):
            agent.llm = ScriptedLLM(_call(call_id, snapshot.name))
            agent.add_user_message("读取当前页")
            events = [event async for event in agent.run_events()]
            return next(event for event in events if isinstance(event, ToolCallResult))

        assert (await read("first")).success
        if not persistent:
            # A compacted in-memory context no longer contains the page receipt.
            agent.messages[1:] = [Message(role="user", source="runtime", content="Summary",
                                          compaction_node="summary_head")]
        gateway.identity = B
        assert not (await read("second")).success
        gateway.identity = A
        assert (await read("third")).success
        agent.clear_history()
        gateway.identity = B
        assert (await read("fresh")).success
        assert [args for _, args in gateway.calls] == [{}, {"expected_tab": A}, {"expected_tab": A}, {}]


@pytest.mark.parametrize("name", ["user_browser_snapshot", None])
@pytest.mark.parametrize("success, binding, expected", [(True, A, A), (True, "", ""), (False, B, A)])
def test_browser_receipt_status_takes_priority_over_filtered_text(tmp_path, success, binding, expected, name):
    prior = previous_turn(A) if not success else []
    message = Message(role="tool", name=name, tool_call_id="filtered",
                      content="Error: redacted by filter", user_browser_tab=binding)
    with closing(SessionLog.create(tmp_path, session_id="filtered", cwd=tmp_path)) as log:
        log.append_unlogged_messages([*prior, message], turn=1, step=1,
                                     tool_result_metadata={"filtered": {"success": success}})
        assert log.user_browser_tab == expected
    if success:
        # In memory only the trusted tab marker and display text are retained.
        policy = BrowserToolIntentPolicy.for_turn(current_turn_text="继续", messages=[message])
        assert policy.implicit_continuation and policy.continued_tab == (binding or None)


@pytest.mark.parametrize("original", [A, None])
@pytest.mark.parametrize("dispatched", [False, True])
@pytest.mark.parametrize("name, args, routed, affects_target", [
    ("user_browser_session_call", {"action": "read_page"}, False, True),
    ("user_browser_snapshot", {}, True, True),
    ("user_browser_session_call", {"action": "read_page"}, True, True),
    ("user_browser_session_call", {"action": "read_section"}, True, False),
    ("browser_repl_js", {"mode": "user", "code": "await tab.getState()"}, True, True),
    ("browser_repl_js", {"mode": "managed", "code": "await tab.getState()"}, True, False),
])
def test_interrupted_browser_call_only_invalidates_dispatched_user_page_work(
    tmp_path, original, dispatched, name, args, routed, affects_target,
):
    messages = previous_turn(original) if original else [Message(role="user", content="读取页面")]
    call = (_call("pending", "call_tool", tool_ref="ref", arguments_json=json.dumps(args))
            if routed else _call("pending", name, **args))
    with closing(SessionLog.create(tmp_path, session_id="pending", cwd=tmp_path)) as log:
        log.append("turn/start", {"turn": 1})
        log.append("step/start", {"turn": 1, "step": 1})
        messages.append(Message(role="assistant", content="", tool_calls=[call]))
        log.append_unlogged_messages(messages, turn=1, step=1)
        if dispatched:
            log.append("tool/call", {"turn": 1, "step": 1, "callId": call.id, "name": name,
                                     "arguments": args})
        log.flush()
    with closing(SessionLog.open(tmp_path, session_id="pending", cwd=tmp_path)) as log:
        code = log.repair_interrupted_turn()[0]["data"]["error"]["code"]
        assert code == ("TOOL_OUTCOME_UNKNOWN" if dispatched else "TOOL_NOT_STARTED")
        expected = "" if dispatched and affects_target else original
        assert log.user_browser_tab == expected
    with closing(SessionLog.open(tmp_path, session_id="pending", cwd=tmp_path)) as log:
        assert log.user_browser_tab == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("original", [A, None], ids=["bound", "fresh"])
@pytest.mark.parametrize("nested", [False, True], ids=["snapshot", "session-call"])
async def test_cancel_between_serial_calls_preserves_target_before_browser_dispatch(tmp_path, original, nested):
    gateway = PageGateway()
    first = RecordingTool("record_value")
    page = tool("user_browser_session_call" if nested else "user_browser_snapshot", gateway, nested=nested)
    page._always_load = True
    args = {"session_id": "cache", "action": "read_page"} if nested else {}

    class Batch:
        async def generate_stream(self, **kwargs):
            yield StreamEvent(type="finish", finish_reason="tool_calls", tool_calls=[
                _call("first", first.name, value="done"), _call("second", page.name, **args),
            ])

    with closing(SessionLog.create(tmp_path, session_id="cancel-batch", cwd=tmp_path)) as log:
        if original:
            log.append_unlogged_messages(previous_turn(original), turn=1, step=1)
        agent = Agent(llm_client=Batch(), system_prompt="test", tools=[first, page], session_log=log,
                      workspace_dir=str(tmp_path), deferred_mcp_loading_enabled=False)
        agent.add_user_message("先记录，再查看页面")
        cancel = asyncio.Event()
        async for event in agent.run_events(cancel_event=cancel):
            if isinstance(event, ToolCallResult) and event.tool_call_id == "first":
                cancel.set()
        assert first.values == ["done"] and not gateway.calls
        assert [e["data"]["callId"] for e in log.events if e["type"] == "tool/call"] == ["first"]
        assert log.user_browser_tab == original
    with closing(SessionLog.open(tmp_path, session_id="cancel-batch", cwd=tmp_path)) as log:
        assert log.user_browser_tab == original


@pytest.mark.asyncio
async def test_memory_target_is_committed_before_done_and_late_close_cannot_revert_it(tmp_path):
    gateway = PageGateway()
    snapshot = tool("user_browser_snapshot", gateway)
    opened = tool("user_browser_open_tab_and_read", gateway)
    snapshot._always_load = opened._always_load = True
    agent = Agent(llm_client=ScriptedLLM(_call("first", snapshot.name)), system_prompt="fixture",
                  tools=[snapshot, opened], workspace_dir=str(tmp_path), deferred_mcp_loading_enabled=False)
    agent.add_user_message("读取当前页")
    async with aclosing(agent.run_events()) as first:
        async for event in first:
            if isinstance(event, DoneEvent):
                break
        gateway.identity = B
        agent.llm = ScriptedLLM(_call("again", snapshot.name), _call("open", opened.name, url="https://example.test"))
        agent.add_user_message("先检查原页面，再打开新网址")
        results = [e async for e in agent.run_events() if isinstance(e, ToolCallResult)]
        assert [e.success for e in results] == [False, True]
        assert gateway.calls[1][1] == {"expected_tab": A}
    agent.llm = ScriptedLLM(_call("last", snapshot.name))
    agent.add_user_message("继续")
    results = [e async for e in agent.run_events() if isinstance(e, ToolCallResult)]
    assert results[0].success and gateway.calls[-1][1] == {"expected_tab": B}


@pytest.mark.asyncio
async def test_cancelled_url_open_cannot_commit_a_late_gateway_reply(tmp_path):
    cancel = asyncio.Event()

    class LateGateway(PageGateway):
        async def call_tool(self, name, arguments, **kwargs):
            if name == "user_browser_open_tab_and_read":
                cancel.set()
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    pass  # Simulate a connector that still returns a successful reply.
            return await super().call_tool(name, arguments, **kwargs)

    gateway = LateGateway()
    snapshot = tool("user_browser_snapshot", gateway)
    opened = tool("user_browser_open_tab_and_read", gateway)
    snapshot._always_load = opened._always_load = True
    agent = Agent(llm_client=ScriptedLLM(_call("open", opened.name, url="https://example.test")),
                  system_prompt="fixture", tools=[snapshot, opened], workspace_dir=str(tmp_path),
                  deferred_mcp_loading_enabled=False)
    agent.messages.extend(previous_turn(A))

    async def collect():
        return [e async for e in agent.run_events(cancel_event=cancel) if isinstance(e, ToolCallResult)]

    result, = await asyncio.wait_for(collect(), 5)
    assert not result.success and "cancelled" in result.error and gateway.identity == B
    cancel.clear()
    agent.llm = ScriptedLLM(_call("continue", snapshot.name))
    agent.add_user_message("继续")
    result, = [e async for e in agent.run_events() if isinstance(e, ToolCallResult)]
    assert not result.success and gateway.calls[-1][1] == {"expected_tab": A}


class LegacyStore:
    """Delegate storage without exposing the native browser index."""

    def __init__(self, log, history_messages):
        self.log = log
        self.history_messages = history_messages

    def __getattr__(self, name):
        if name == "user_browser_tab":
            raise AttributeError(name)
        return getattr(self.log, name)


@pytest.mark.asyncio
async def test_legacy_store_history_is_read_off_loop_only_for_browser_work(tmp_path):
    import threading
    from box_agent.runtime import run_agent_loop

    reads = []

    def history_messages():
        reads.append(threading.get_ident())
        return log.history_messages()

    gateway = PageGateway()
    gateway.identity = B
    snapshot = tool("user_browser_snapshot", gateway)
    snapshot._always_load = True
    with closing(SessionLog.create(tmp_path, session_id="legacy-browser", cwd=tmp_path)) as log:
        log.append_unlogged_messages(previous_turn(A), turn=1, step=1)
        store = LegacyStore(log, history_messages)

        async def run(*calls):
            return [e async for e in run_agent_loop(
                llm=ScriptedLLM(*calls), tools={snapshot.name: snapshot}, session_log=store,
                messages=[Message(role="user", content="继续")], workspace_dir=str(tmp_path), max_steps=3,
            ) if isinstance(e, ToolCallResult)]

        await run()
        assert not reads
        result, = await run(_call("read", snapshot.name))
        assert not result.success and gateway.calls == [(snapshot.name, {"expected_tab": A})]
        assert len(reads) == 1 and reads[0] != threading.get_ident()


@pytest.mark.asyncio
@pytest.mark.parametrize("open_url", [False, True], ids=["retry", "new-url"])
async def test_legacy_read_failure_retries_next_turn_unless_a_new_target_was_committed(tmp_path, open_url):
    reads = 0

    def history_messages():
        nonlocal reads
        reads += 1
        if reads == 1:
            raise OSError("temporary history failure")
        return log.history_messages()

    gateway = PageGateway()
    snapshot = tool("user_browser_snapshot", gateway)
    other = tool("user_browser_open_tab_and_read" if open_url else "user_browser_read_current_page", gateway)
    snapshot._always_load = other._always_load = True
    with closing(SessionLog.create(tmp_path, session_id="legacy-retry", cwd=tmp_path)) as log:
        log.append_unlogged_messages(previous_turn(A), turn=1, step=1)
        second = _call("second", other.name, **({"url": "https://example.test"} if open_url else {}))
        agent = Agent(llm_client=ScriptedLLM(_call("first", snapshot.name), second),
                      system_prompt="fixture", tools=[snapshot, other], workspace_dir=str(tmp_path),
                      session_log=LegacyStore(log, history_messages), deferred_mcp_loading_enabled=False)
        agent.add_user_message("继续")
        results = [e async for e in agent.run_events() if isinstance(e, ToolCallResult)]
        assert [e.success for e in results] == [False, open_url]
        assert "BROWSER_TARGET_UNAVAILABLE" in results[0].error and reads == 1
        assert len(gateway.calls) == int(open_url)

        agent.llm = ScriptedLLM(_call("next", snapshot.name))
        agent.add_user_message("继续")
        result, = [e async for e in agent.run_events() if isinstance(e, ToolCallResult)]
        assert result.success and gateway.calls[-1] == (snapshot.name, {"expected_tab": B if open_url else A})
        assert reads == (1 if open_url else 2)


@pytest.mark.parametrize("original", [A, "", None], ids=["bound", "unknown", "fresh"])
def test_revising_history_discards_a_later_browser_target_even_after_reopen(tmp_path, original):
    session_id = "browser-revision"
    with closing(SessionLog.create(tmp_path, session_id=session_id, cwd=tmp_path)) as log:
        messages = previous_turn(original) if original is not None else [Message(role="user", content="question")]
        cutoff = log.append_unlogged_messages(messages, turn=1, step=1)[-1]["seq"]
        messages.append(Message(role="tool", name="user_browser_snapshot", content="later", user_browser_tab=B))
        log.append_unlogged_messages(messages, turn=2, step=1)
        assert log.user_browser_tab == B
        log.replay(through_seq=cutoff)
        assert log.user_browser_tab == B
        log.append("history/revise", {
            "revision_id": "edited", "previous_revision_id": "initial", "turn_id": "edit",
            "restore_through_seq": cutoff,
        })
        assert log.user_browser_tab == original
        log.flush()
    with closing(SessionLog.open(tmp_path, session_id=session_id, cwd=tmp_path)) as log:
        assert log.user_browser_tab == original
        log.reset_surface(reason="start over")
        assert log.user_browser_tab is None


def test_failed_legacy_session_read_does_not_erase_the_target(tmp_path):
    messages = previous_turn(A)
    with closing(SessionLog.create(tmp_path, session_id="failed-read", cwd=tmp_path)) as log:
        log.append_unlogged_messages(messages, turn=1, step=1)
        log.append("tool/call", {"name": "user_browser_session_call", "callId": "failed",
                                 "arguments": {"action": "read_page"}})
        messages.append(Message(role="tool", name="user_browser_session_call", tool_call_id="failed",
                                content='{"ok":false,"action":"read_page","error":"tab_mismatch"}'))
        log.append_unlogged_messages(messages, turn=1, step=2)
        assert log.user_browser_tab == A


@pytest.mark.parametrize("success", [True, False])
def test_unclassified_legacy_result_cannot_retarget_a_session(tmp_path, success):
    with closing(SessionLog.create(tmp_path, session_id="unknown-action", cwd=tmp_path)) as log:
        messages = previous_turn(A) + [
            Message(role="tool", name="user_browser_session_call", tool_call_id="long",
                    content="<persisted-output>preview</persisted-output>", user_browser_tab=B),
        ]
        log.append_unlogged_messages(messages, turn=1, step=1, tool_result_metadata={
            "long": {"success": success, "rawOutput": {"_persisted_output": {"file_complete": True}}},
        })
        assert log.user_browser_tab == ("" if success else A)


@pytest.mark.asyncio
@pytest.mark.parametrize("initial", [A, ""])
@pytest.mark.parametrize("action", ["read_page", "read_section"])
async def test_externalized_legacy_session_call_uses_original_action_on_reopen(tmp_path, initial, action):
    messages = previous_turn(initial)
    with closing(SessionLog.create(tmp_path, session_id="externalized", cwd=tmp_path)) as log:
        log.append_unlogged_messages(messages, turn=1, step=1)
        log.append("tool/call", {"name": "user_browser_session_call", "callId": "long",
                                 "arguments": {"action": action, "session_id": "cache"}})
        messages.append(Message(role="tool", name="user_browser_session_call", tool_call_id="long",
                                content="<persisted-output>preview</persisted-output>",
                                user_browser_tab=B if action == "read_section" else None))
        log.append_unlogged_messages(messages, turn=1, step=2, tool_result_metadata={
            "long": {"success": True, "rawOutput": {"_persisted_output": {"file_complete": True}}},
        })
        log.append("compaction/start", {"format": 2})
        log.commit_compaction(make_plan(messages, cut_index=len(messages) + 1, cut_seq=None), turn=1, step=3)
        log.flush()
    with closing(SessionLog.open(tmp_path, session_id="externalized", cwd=tmp_path)) as log:
        gateway = PageGateway()
        gateway.identity = B

        async def read():
            yield await tool("user_browser_snapshot", gateway).invoke({})

        projected = log.replay().messages
        assert not any(m.role == "tool" for m in projected)
        results = [r async for r in scoped_browser_intent(read(), messages=projected, session_log=log)]
        assert not results[0].success
        if action == "read_section" and initial:
            assert gateway.calls == [("user_browser_snapshot", {"expected_tab": A})]
        else:
            assert "BROWSER_TARGET_UNAVAILABLE" in results[0].error
            assert gateway.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("compaction", [None, 1, 2])
@pytest.mark.parametrize("earlier_binding", [None, A])
@pytest.mark.parametrize("cell_failed", [False, True])
async def test_legacy_repl_page_without_identity_blocks_unbound_reads_after_reload(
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
            current_turn_text="继续", messages=log.replay().messages, session_store=log,
        )
        gateway = PageGateway()
        gateway.identity = B
        snapshot = tool("user_browser_snapshot", gateway)
        with bind_browser_intent(bound):
            rejected = await snapshot.invoke({})
            assert not rejected.success and "BROWSER_TARGET_UNAVAILABLE" in rejected.error
            assert gateway.calls == []
            assert not (await snapshot.invoke({"page_target": "current"})).success
            assert gateway.calls == []
            assert bound.implicit_continuation and bound.continued_tab is None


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
            current_turn_text="查看页面", messages=log.replay().messages, session_store=log,
        )
        gateway = PageGateway()
        with bind_browser_intent(bound):
            result = await tool("user_browser_snapshot", gateway).invoke({})
        assert result.success, result.error
        assert gateway.calls == [("user_browser_snapshot", {"expected_tab": A} if earlier_binding else {})]


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [
    {"page_target": "current", "expected_tab": A}, {"page_target": "bound"},
    {"page_target": "unknown"}, {"page_target": ["current"]},
    {"page_target": "current", "url": "https://example.test"},
])
async def test_removed_target_selector_is_rejected_even_on_first_use(arguments):
    gateway = Gateway()
    with bind_browser_intent(policy(prior=False)):
        result = await tool("user_browser_read_page", gateway).invoke(arguments)
    assert not result.success and "INVALID_BROWSER_TARGET" in result.error
    assert gateway.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("nested", [False, True])
async def test_session_read_rejects_removed_target_selector_before_dispatch(nested):
    gateway = Gateway()
    args = {"session_id": "cache", "action": "read_page", "args": {"expected_tab": A}}
    target = args["args"] if nested else args
    target["page_target"] = "current"
    with bind_browser_intent(policy(prior=False)):
        result = await tool("user_browser_session_call", gateway, nested=True).invoke(args)
    assert not result.success and not gateway.calls


@pytest.mark.asyncio
async def test_first_current_page_read_respects_capability_denial():
    class Deny:
        async def check_invocation(self, name, arguments):
            return SimpleNamespace(code="DENIED", message="fixture capability denied")

    gateway = Gateway()
    with bind_browser_intent(policy(prior=False)):
        result = await invoke_tool_once(
            tool("user_browser_read_page", gateway), {},
            ToolInvocationContext(capability_gates=(Deny(),)),
        )
    assert not result.success and "fixture capability denied" in result.error
    assert gateway.calls == []


@pytest.mark.parametrize("name", ["user_browser_click", "user_browser_fill", "user_browser_submit"])
def test_actions_reject_removed_target_selector(name):
    with pytest.raises(ValueError, match="INVALID_BROWSER_TARGET"):
        policy().prepare_call(name, {"page_target": "current", "ref": "old-ref"}, {})


class PageGateway:
    def __init__(self):
        self.identity = A
        self.calls = []

    async def call_tool(self, name, arguments, **kwargs):
        self.calls.append((name, dict(arguments)))
        target = arguments.get("args", arguments)
        if "expected_tab" in target and target["expected_tab"] != self.identity:
            error = {"ok": False, "error": "tab_mismatch",
                     "suggestion": "Return to the previously selected tab or explicitly confirm the new current page."}
            return CallToolResult(isError=True, content=[TextContent(type="text", text=json.dumps(error))],
                                  structuredContent=error)
        if name == "user_browser_read_section" or arguments.get("action") == "read_section":
            data = {"tabBinding": self.identity, "mode": "section", "content": "cached text"}
        elif name == "user_browser_open_tab_and_read":
            self.identity = B
            data = {"metadata": {"tabBinding": B}, "mode": "full", "content": "new page"}
        elif name in {"user_browser_read_current_page", "user_browser_read_page", "user_browser_read_article", "user_browser_session_call"}:
            data = {"metadata": {"tabBinding": self.identity}, "mode": "full", "content": "page"}
        else:
            data = {"tabBinding": self.identity, "elements": [{"ref": "snapshot:e1", "name": "Expand"}]}
        return CallToolResult(content=[TextContent(type="text", text=json.dumps({
            "ok": True, "source": "browser_connector",
            "action": arguments.get("action", name.removeprefix("user_browser_")), "data": data,
        }))])


@pytest.mark.asyncio
async def test_repl_rejects_old_refs_after_direct_url_open_and_rebinds_with_new_refs(runtime):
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
        opened = tool("user_browser_open_tab_and_read", gateway)
        assert (await opened.invoke({"url": "https://example.test/new"})).success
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
async def test_direct_url_reads_invalidate_old_repl_objects_before_any_new_observation(runtime, initial, targets, operation):
    gateway = PageGateway()
    gateway.identity = initial
    snapshot = tool("user_browser_snapshot", gateway)
    reader = tool("user_browser_read_page", gateway)
    click = tool("user_browser_click", gateway)
    click._parameters["properties"]["ref"] = {"type": "string"}
    current_page = tool("user_browser_read_current_page", gateway)
    runtime.agent.tools = {t.name: t for t in (snapshot, reader, current_page, click)}
    bound = BrowserToolIntentPolicy.for_turn(current_turn_text="查看当前页", messages=[])
    with bind_browser_intent(bound):
        initial_result = await js(runtime, "var b = await cua.getBrowser('user'); var oldTab = await b.getTab('current');", "user")
        assert initial_result.success, initial_result.error
        backend = runtime.realms["user"].service.browser
        old_ref = next(iter(backend.refs))
        for identity in targets:
            gateway.identity = identity
            assert (await reader.invoke({"url": "https://example.test/new"})).success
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
    reader = tool("user_browser_read_page", gateway)
    tools = {t.name: t for t in (snapshot, reader, *create_tools(runtime))}
    runtime.agent.tools = tools
    with bind_browser_intent(BrowserToolIntentPolicy.for_turn(current_turn_text="查看页面", messages=[])):
        assert (await js(runtime, "var b = await cua.getBrowser('user'); var oldTab = await b.getTab('current');", "user")).success

    async def next_run():
        for identity in (B, A):
            gateway.identity = identity
            assert (await reader.invoke({"url": "https://example.test/new"})).success
        before = len(gateway.calls)
        result = await js(runtime, "await oldTab.readText();", "user")
        assert len(gateway.calls) == before
        yield result

    scoped = scoped_browser_intent(next_run(), messages=previous_turn(A), tools=tools.values())
    results = [result async for result in scoped]
    assert not results[0].success and "HandleScopeMismatch" in results[0].error
    assert current_browser_intent() is None


@pytest.mark.asyncio
async def test_failed_url_read_preserves_the_previous_repl_target(runtime):
    class RejectingGateway(PageGateway):
        reject = False

        async def call_tool(self, name, arguments, **kwargs):
            if self.reject:
                return CallToolResult(isError=True, content=[TextContent(type="text", text="connection unavailable")])
            return await super().call_tool(name, arguments, **kwargs)

    gateway = RejectingGateway()
    snapshot = tool("user_browser_snapshot", gateway)
    reader = tool("user_browser_read_page", gateway)
    current_page = tool("user_browser_read_current_page", gateway)
    runtime.agent.tools = {t.name: t for t in (snapshot, reader, current_page)}
    bound = BrowserToolIntentPolicy.for_turn(current_turn_text="查看页面", messages=[])
    with bind_browser_intent(bound):
        assert (await js(runtime, "var b = await cua.getBrowser('user'); var tab = await b.getTab('current');", "user")).success
        gateway.reject = True
        assert not (await reader.invoke({"url": "https://example.test/new"})).success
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
async def test_first_read_succeeds_when_repl_worker_has_no_browser_facade_yet(runtime):
    gateway = PageGateway()
    snapshot = tool("user_browser_snapshot", gateway)
    reader = tool("user_browser_read_current_page", gateway)
    tools = {t.name: t for t in (snapshot, reader, *create_tools(runtime))}
    runtime.agent.tools = tools
    assert (await js(runtime, "nodeRepl.write('ready');", "user")).success
    assert runtime.realms["user"].service.browser is None

    async def run():
        yield await reader.invoke({})
        yield await js(runtime, "var b = await cua.getBrowser('user'); var tab = await b.getTab('current');", "user")

    results = [result async for result in scoped_browser_intent(run(), messages=[], tools=tools.values())]
    assert all(result.success for result in results), [result.error for result in results]
    assert gateway.calls == [
        ("user_browser_read_current_page", {}), ("user_browser_snapshot", {"expected_tab": A}),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("identity", [A, "", None], ids=["bound", "unknown", "no-page-operation"])
@pytest.mark.parametrize("persistent", [False, True], ids=["memory", "session-reload"])
async def test_cancelled_repl_preserves_completed_page_target(tmp_path, runtime, identity, persistent):
    from box_agent.plugins.repl import RunBinding

    gateway = PageGateway()
    gateway.identity = identity or None
    snapshot = tool("user_browser_snapshot", gateway)
    snapshot._always_load = True
    repl = create_tools(runtime, capabilities=("browser",))[0]
    code = "await new Promise(r => setTimeout(r, 10000));"
    if identity is not None:
        code = "var b = await cua.getBrowser('user'); var t = await b.getTab('current'); " + code
    log = SessionLog.create(tmp_path, session_id="cancelled-repl", cwd=tmp_path) if persistent else None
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
        message = next(message for message in agent.messages if message.role == "tool" and message.name == repl.name)
        assert message.user_browser_tab == identity
        expected_ops = [{"tool": snapshot.name, "success": True}] if identity is not None else []
        assert (cancelled.raw_output or {"operations": []}) == {"operations": expected_ops}
    finally:
        cancel.set()
        await running
        binding.close()
        if log is not None:
            log.close()

    gateway.identity = B
    before = len(gateway.calls)
    store = closing(SessionLog.open(tmp_path, session_id="cancelled-repl", cwd=tmp_path)) if persistent else nullcontext()
    with store as restored:
        model = ScriptedLLM(_call("continue", snapshot.name))
        if persistent:
            agent = Agent(llm_client=model, system_prompt="fixture", tools=[snapshot], workspace_dir=str(tmp_path),
                          session_log=restored, deferred_mcp_loading_enabled=False)
        else:
            cancel.clear()
            agent.llm = model
        agent.add_user_message("继续")
        events = [event async for event in agent.run_events()]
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
