"""Full reads qualify only through the real final-input callback lifecycle."""

import asyncio
from dataclasses import replace
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import MagicMock
import uuid

import pytest

from box_agent.context_input import DefaultContextEngine, PreparedContext
from box_agent.desktop_memory.transport import MemoryProxyError
from box_agent.desktop_memory.visibility import CoreRead, CoreVisibilityGuard, DesktopInputGuard
from box_agent.memory import MemoryHistory
from box_agent.kernel.context_engine import REQUEST_INPUT_HEADROOM_TOKENS, request_input_tokens
from box_agent.schema import Message
from box_agent.tools.engine.preparation import prepare_tools


def read_record(path="memory.md", text="<mem priority=\"0\">完整资料</mem>"):
    read_id = str(uuid.uuid4())
    return CoreRead(path, read_id, hashlib.sha256(text.encode()).hexdigest(),
                    json.dumps({"path": path, "content": text, "read_id": read_id}, ensure_ascii=False))


@pytest.fixture
def bound():
    events = []
    guard = CoreVisibilityGuard(lambda *args: events.append(args))
    engine = DefaultContextEngine()
    engine.configure_run()
    engine.bind_memory(SimpleNamespace(model_input_guard=guard))
    messages = [Message(role="system", content="BASE"), Message(role="user", content="remember")]
    engine.prepare_request(messages, prepared_tools=prepare_tools([]), token_limit=10000)
    return guard, engine, messages, events


def project(engine, messages, record, **updates):
    reply = Message(role="tool", name="memory_read", tool_call_id="read-call", content=record.model_content)
    return engine.prepare_request([*messages, reply.model_copy(update=updates)],
                                  prepared_tools=prepare_tools([]), token_limit=10000)


@pytest.mark.parametrize("delta", [-1, 0, 1])
async def test_desktop_full_read_uses_the_ordinary_token_budget_boundary(delta):
    events = []
    guard = DesktopInputGuard(lambda *args: events.append(args), lambda _: "")
    engine = DefaultContextEngine()
    engine.configure_run()
    engine.bind_memory(SimpleNamespace(model_input_guard=guard))
    messages = [Message(role="system", content="BASE"), Message(role="user", content="remember")]
    tools = prepare_tools([])
    record = read_record(text=('中文😀 "quoted" \\ escaped\n' * 128))
    reply = Message(role="tool", name="memory_read", tool_call_id=record.read_id,
                    content=record.model_content)
    cost = request_input_tokens([*messages, reply], tools.definitions)
    assert cost < len(record.model_content.encode("utf-8"))
    limit = cost + REQUEST_INPUT_HEADROOM_TOKENS + delta
    engine.prepare_request(messages, prepared_tools=tools, token_limit=limit)
    if delta < 0:
        with pytest.raises(MemoryProxyError, match="CORE_CONTEXT_TOO_LARGE"):
            guard.admit(record)
        with pytest.raises(MemoryProxyError, match="CORE_READ_REQUIRED"):
            await guard.require(record.path)
        assert not any(event[1] for event in events)
        return
    guard.admit(record)
    with pytest.raises(MemoryProxyError, match="CORE_READ_REQUIRED"):
        await guard.require(record.path)
    request = engine.prepare_request([*messages, reply], prepared_tools=tools, token_limit=limit)
    assert request.blocked_reason is None
    assert request.messages[-1].content == record.model_content
    request.on_committed()
    with pytest.raises(MemoryProxyError, match="CORE_READ_REQUIRED"):
        await guard.require(record.path)
    request.on_response()
    assert await guard.require(record.path) is record


@pytest.mark.parametrize("path", ["memory.md", "user.md"])
async def test_long_history_can_omit_preload_but_deliver_an_explicit_read(path):
    from box_agent.memory import SessionMemoryHistory

    history = SessionMemoryHistory("desktop", ("account",))
    history.begin_session(None, "session")
    history.offer("PRIVATE_PRELOAD")
    guard = DesktopInputGuard(lambda *_: None, lambda _: "", history=history)
    engine = DefaultContextEngine()
    engine.bind_memory(SimpleNamespace(model_input_guard=guard, memory_history=history))
    messages = [Message(role="system", content="BASE\n{MEMORY_BLOCK}"),
                Message(role="user", content="历史" * 2000)]
    tools = prepare_tools([])
    limit = 8000
    preview = engine.prepare_request(messages, prepared_tools=tools, token_limit=20000)
    assert "PRIVATE_PRELOAD" in preview.messages[0].content
    first = engine.prepare_request(messages, prepared_tools=tools, token_limit=limit)
    assert first.blocked_reason is None
    assert "PRIVATE_PRELOAD" not in first.messages[0].content
    first.on_dispatch()
    assert history.frozen and not history.has_pinned_content

    record = read_record(path=path)
    guard.admit(record)
    reply = Message(role="tool", name="memory_read", tool_call_id=record.read_id, content=record.model_content)
    delivered = engine.prepare_request([*messages, reply], prepared_tools=tools, token_limit=limit)
    assert delivered.blocked_reason is None
    assert delivered.messages[0].content == first.messages[0].content
    assert delivered.messages[-1].content == record.model_content
    delivered.on_committed()
    delivered.on_response()
    assert await guard.require(path) is record


@pytest.mark.parametrize("desktop", [True, False])
async def test_memory_read_admission_uses_the_bound_route_ratio(desktop):
    record = read_record(text="x" * 1_500)
    model = SimpleNamespace(model="metered", estimate_text_tokens=lambda text: len(text.encode("utf-8")))
    guard = DesktopInputGuard(lambda *args: None, lambda _: "") if desktop else CoreVisibilityGuard(lambda *args: None)
    engine = DefaultContextEngine(llm=model)
    engine.configure_run()
    engine.bind_memory(SimpleNamespace(model_input_guard=guard))
    messages = [Message(role="system", content="base"), Message(role="user", content="remember")]
    engine.prepare_request(messages, prepared_tools=prepare_tools([]), token_limit=3_100)
    guard.admit(record)
    engine.token_calibration.record(model, 1400, 1000)
    with pytest.raises(MemoryProxyError, match="CORE_CONTEXT_TOO_LARGE"):
        guard.admit(record)


async def test_successful_http_read_alone_never_qualifies_mutation(bound):
    guard, _, _, _ = bound
    record = read_record()
    guard.admit(record)
    with pytest.raises(MemoryProxyError, match="CORE_READ_REQUIRED"):
        await guard.require(record.path)


async def test_complete_tool_reply_qualifies_only_after_commit_and_successful_response(bound):
    guard, engine, messages, events = bound
    record = read_record()
    guard.admit(record)
    request = project(engine, messages, record)
    assert record.model_content == request.messages[-1].content
    request.on_response()  # An uncommitted request may not acknowledge delivery.
    with pytest.raises(MemoryProxyError, match="CORE_READ_REQUIRED"):
        await guard.require(record.path)
    request.on_committed()
    with pytest.raises(MemoryProxyError, match="CORE_READ_REQUIRED"):
        await guard.require(record.path)
    request.on_response()
    assert await guard.require(record.path) is record
    assert len([event for event in events if event[1]]) == 1


@pytest.mark.parametrize("change", ["truncated", "user_role", "different_tool", "only_nonce", "missing"])
async def test_read_is_not_proven_by_partial_or_untrusted_context(bound, change):
    guard, engine, messages, events = bound
    record = read_record()
    guard.admit(record)
    updates = {"content": record.model_content[:-1]} if change == "truncated" else {}
    if change == "user_role":
        updates = {"role": "user"}
    elif change == "different_tool":
        updates = {"name": "ordinary_tool"}
    elif change == "only_nonce":
        updates = {"content": record.read_id}
    elif change == "missing":
        updates = {"content": "summary"}
    request = project(engine, messages, record, **updates)
    request.on_committed()
    request.on_response()
    with pytest.raises(MemoryProxyError, match="CORE_READ_REQUIRED"):
        await guard.require(record.path)
    assert not any(event[1] for event in events)


async def test_later_context_projection_revokes_previous_qualification(bound):
    guard, engine, messages, events = bound
    record = read_record()
    guard.admit(record)
    request = project(engine, messages, record)
    request.on_committed()
    request.on_response()
    assert await guard.require(record.path) is record
    next_request = engine.prepare_request(messages, prepared_tools=prepare_tools([]), token_limit=10000)
    with pytest.raises(MemoryProxyError, match="CORE_READ_REQUIRED"):
        await guard.require(record.path)
    next_request.on_committed()
    next_request.on_response()
    assert events[-1][0] is record and events[-1][1] is False
    assert events[-1][2] == ""
    restored = project(engine, messages, record)
    restored.on_committed()
    restored.on_response()
    with pytest.raises(MemoryProxyError, match="CORE_READ_REQUIRED"):
        await guard.require(record.path)


async def test_old_success_callback_cannot_qualify_new_request_or_new_read(bound):
    guard, engine, messages, _ = bound
    first = read_record()
    guard.admit(first)
    old = project(engine, messages, first)
    old.on_committed()
    second = read_record()
    guard.admit(second)
    project(engine, messages, second)
    old.on_response()
    with pytest.raises(MemoryProxyError, match="CORE_READ_REQUIRED"):
        await guard.require(first.path)


async def test_consuming_or_resetting_a_read_never_auto_regrants_it(bound):
    guard, engine, messages, _ = bound
    record = read_record()
    guard.admit(record)
    request = project(engine, messages, record)
    request.on_committed()
    request.on_response()
    guard.forget(record.path)
    request.on_response()
    with pytest.raises(MemoryProxyError, match="CORE_READ_REQUIRED"):
        await guard.require(record.path)
    guard.admit(record)
    guard.reset()
    with pytest.raises(MemoryProxyError, match="CORE_READ_REQUIRED"):
        await guard.require(record.path)


async def test_capacity_failure_is_explicit_and_revokes_previous_path(bound):
    guard, engine, messages, events = bound
    record = read_record()
    guard.admit(record)
    request = project(engine, messages, record)
    request.on_committed()
    request.on_response()
    huge = read_record(text="中" * 20000)
    with pytest.raises(MemoryProxyError, match="CORE_CONTEXT_TOO_LARGE"):
        guard.admit(huge)
    with pytest.raises(MemoryProxyError, match="CORE_READ_REQUIRED"):
        await guard.require(record.path)
    assert any(event[0] is record and not event[1] for event in events)
    assert any(event[0] is huge and not event[1] for event in events)


def test_conservative_history_budget_omission_is_diagnosable_without_payload(caplog):
    memory = MemoryHistory("desktop", ("authorized",))
    guard = DesktopInputGuard(lambda *_: None, lambda size: "PRIVATE_PRELOAD" if size else "", history=memory)
    history = [Message(role="system", content="BASE"), Message(role="user", content="PRIVATE_HISTORY " * 8000),
               memory.message("PRIVATE_PRELOAD")]
    projected = guard.project_messages(history, tools=prepare_tools([]), token_limit=90000)
    assert projected == history[:2]
    assert "reason=history_over_budget" in caplog.text and "limit=90000" in caplog.text
    assert "PRIVATE_PRELOAD" not in caplog.text and "PRIVATE_HISTORY" not in caplog.text


def test_desktop_budget_keeps_the_latest_existing_snapshot_without_editing_history():
    memory = MemoryHistory("desktop", ("authorized",))
    newest = memory.message("最近的画像")
    history = [Message(role="system", content="BASE"), memory.message("旧画像 " * 4000),
               Message(role="user", content="继续"), newest]
    guard = DesktopInputGuard(lambda *_: None, lambda _: "", history=memory)

    result = guard.project_messages(history, tools=prepare_tools([]), token_limit=4000)

    assert result == [history[0], history[2], newest]
    assert len(history) == 4 and result[-1] is newest


def test_desktop_revocation_after_projection_discards_the_pending_snapshot():
    memory = MemoryHistory("desktop", ("authorized",))
    system = Message(role="system", content="BASE")
    snapshot = memory.message("旧画像")
    projection = PreparedContext([system, snapshot], [system, snapshot], history_updates=(snapshot,))
    guard = DesktopInputGuard(lambda *_: None, lambda _: "", history=memory)
    memory.set_scope(None)

    result = guard.prepare_context(projection)

    assert result.messages == result.context_messages == [system]
    assert result.history_updates == ()


@pytest.mark.parametrize("preload", [False, True])
async def test_online_memory_does_not_block_a_long_first_message_without_a_core_read(preload):
    from box_agent.events import DoneEvent, ErrorEvent, StopReason, SummarizationEvent
    from box_agent.runtime import run_agent_loop
    from box_agent.schema import StreamEvent

    class Provider:
        requests = []

        def estimate_text_tokens(self, text):
            return len(text.encode("utf-8")) // 2

        async def generate_stream(self, messages, **kwargs):
            if kwargs.get("call_kind") == "context_summary":
                yield StreamEvent(type="text", delta="<summary>preserve the user's message</summary>")
            else:
                self.requests.append(messages)
                yield StreamEvent(type="text", delta="received")
            yield StreamEvent(type="finish", finish_reason="stop")

    memory = MemoryHistory("desktop", ("authorized",))
    memory.stage("preload" if preload else None)
    guard = DesktopInputGuard(lambda *_: None, lambda size: "preload" if size and preload else "", history=memory)
    lookup = SimpleNamespace(model_input_guard=guard, auto_match_context=lambda _: [], correction_curator=None,
                             memory_history=memory)
    content = "x" * 32000
    history = [Message(role="system", content="BASE"), Message(role="user", content=content)]
    provider = Provider()
    ordinary = DefaultContextEngine(llm=provider).prepare_request(
        history, prepared_tools=prepare_tools([]), token_limit=30000)
    assert ordinary.blocked_reason is None
    events = [event async for event in run_agent_loop(
        llm=provider, messages=history, tools={}, memory_manager=lookup, token_limit=30000, max_steps=1, logger=None)]
    assert not [event.message for event in events if isinstance(event, ErrorEvent)]
    assert not any(isinstance(event, SummarizationEvent) for event in events)
    assert len(provider.requests) == 1
    assert provider.requests[0][-1].content == content
    assert next(event for event in events if isinstance(event, DoneEvent)).stop_reason == StopReason.END_TURN


@pytest.mark.parametrize("preload", [False, True])
def test_repeated_failed_core_reads_preserve_the_ordinary_request_budget(preload, caplog):
    llm = SimpleNamespace(estimate_text_tokens=lambda text: len(text.encode("utf-8")) // 2)
    memory = MemoryHistory("desktop", ("authorized",))
    memory.stage("PRIVATE_PRELOAD" if preload else None)
    guard = DesktopInputGuard(lambda *_: None, lambda size: "PRIVATE_PRELOAD" if size and preload else "", history=memory)
    engine = DefaultContextEngine(llm=llm)
    engine.bind_memory(SimpleNamespace(model_input_guard=guard, memory_history=memory))
    history = [Message(role="system", content="BASE"),
               Message(role="assistant", content="PRIVATE_HISTORY " * 75000),
               Message(role="user", content="remember")]
    tools = prepare_tools([])
    ordinary = DefaultContextEngine(llm=llm).prepare_request(history, prepared_tools=tools, token_limit=810000)
    assert ordinary.blocked_reason is None
    request = engine.prepare_request(history, prepared_tools=tools, token_limit=810000)
    assert request.blocked_reason is None
    oversized = read_record(text="中" * 150_000)
    with pytest.raises(MemoryProxyError, match="CORE_CONTEXT_TOO_LARGE"):
        guard.admit(oversized)
    for new_turn in (False, True):
        if new_turn:
            guard.reset()
        followup = engine.prepare_request(history, prepared_tools=tools, token_limit=810000)
        assert not followup.budget_blocked and followup.blocked_reason is None
        with pytest.raises(MemoryProxyError, match="CORE_CONTEXT_TOO_LARGE"):
            guard.admit(oversized)
    assert engine.prepare_request(history, prepared_tools=tools, token_limit=810000).blocked_reason is None
    assert "PRIVATE_PRELOAD" not in caplog.text and "PRIVATE_HISTORY" not in caplog.text
    assert history[1].content == "PRIVATE_HISTORY " * 75000


async def test_discarded_previews_and_cancelled_projections_do_not_freeze_the_session(tmp_path):
    from box_agent.memory import SessionMemoryHistory
    from box_agent.session_log import SessionLog

    log = SessionLog.create(tmp_path / "logs", session_id="s", cwd=tmp_path)
    try:
        history = SessionMemoryHistory("desktop", ("owner",))
        history.begin_session(log, "s")
        engine = DefaultContextEngine()
        engine.bind_memory(SimpleNamespace(memory_history=history))
        messages = [Message(role="system", content="BASE\n{MEMORY_BLOCK}"), Message(role="user", content="hello")]
        args = {"prepared_tools": prepare_tools([]), "token_limit": 30000}
        await engine.apreview_request(messages, **args)
        engine.prepare_request(messages, **args)  # Cancelled before the provider dispatch callback.
        assert not history.frozen and not list(log.events_of_type("memory/session-preload"))
        history.offer("ready")
        submitted = engine.prepare_request(messages, **args)
        assert "ready" in submitted.messages[0].content
        assert submitted.on_dispatch() is None
        log.flush()
        event, = log.events_of_type("memory/session-preload")
        assert event["data"]["block"] == "ready"
    finally:
        log.close()


def test_optional_preload_budget_failure_omits_memory_and_keeps_the_user_message(monkeypatch):
    from box_agent.memory import SessionMemoryHistory

    history = SessionMemoryHistory("desktop", ("account",))
    history.begin_session(None, "session")
    history.offer("PRIVATE_LONG_TERM")
    history.select_for_request()
    guard = DesktopInputGuard(lambda *_: None, lambda _: "", history=history)

    def broken(*_):
        raise ValueError("PRIVATE_SERIALIZATION_ERROR")

    monkeypatch.setattr(guard, "_preload_input_tokens", broken)
    engine = DefaultContextEngine()
    engine.bind_memory(SimpleNamespace(model_input_guard=guard, memory_history=history))
    messages = [Message(role="system", content="BASE\n{MEMORY_BLOCK}"), Message(role="user", content="hello")]
    result = engine.prepare_request(messages, prepared_tools=prepare_tools([]), token_limit=30000)
    assert result.blocked_reason is None and result.messages[-1].content == "hello"
    assert result.messages[0].content.strip() == "BASE"


def test_desktop_image_budget_counts_pixels_without_counting_base64_as_text():
    guard = DesktopInputGuard(lambda *_: None, lambda _: "")
    image = {"type": "input_image", "media_type": "image/png", "width": 16, "height": 16, "data": "A" * 200000}
    message = Message(role="user", content=[image])
    short = message.model_copy(update={"content": [{**image, "data": "AA=="}]})
    cost = guard._preload_input_tokens([message], [])
    assert cost == guard._preload_input_tokens([short], [])
    assert 512 <= cost < 2000
    assert message.content[0]["data"] == "A" * 200000


@pytest.mark.parametrize("after_compaction", [False, True])
async def test_connector_snapshot_metadata_does_not_block_desktop_request_or_core_read(after_compaction):
    from box_agent.connector_context import append_connector_status

    snapshot = "<connector-status>\n" + "\n".join(
        f"service-{index}: synthetic knowledge connector connected" for index in range(120)
    ) + "\n</connector-status>"
    history = [Message(role="system", content="BASE")]
    for index in range(12):
        content = append_connector_status(history, f"question {index}", snapshot)
        history.append(Message(role="user", content=content, host_connector_status=snapshot))
    if after_compaction:
        history = [history[0], *history[-4:]]  # The visible snapshot was compacted away.
    before = [message.model_dump() for message in history]
    guard = DesktopInputGuard(lambda *_: None, lambda _: "")
    engine = DefaultContextEngine()
    engine.bind_memory(SimpleNamespace(model_input_guard=guard))
    tools = prepare_tools([])
    request = engine.prepare_request(history, prepared_tools=tools, token_limit=16000)
    assert request.blocked_reason is None
    assert sum(snapshot in message.content for message in request.messages) == 1
    without_metadata = [message.model_copy(update={"host_connector_status": None}) for message in request.messages]
    assert guard._preload_input_tokens(request.messages, []) == guard._preload_input_tokens(without_metadata, [])
    assert [message.model_dump() for message in history] == before

    record = read_record()
    guard.admit(record)
    reply = Message(role="tool", name="memory_read", tool_call_id=record.read_id, content=record.model_content)
    delivered = engine.prepare_request([*history, reply], prepared_tools=tools, token_limit=16000)
    assert delivered.blocked_reason is None
    with pytest.raises(MemoryProxyError, match="CORE_READ_REQUIRED"):
        await guard.require(record.path)
    delivered.on_committed()
    delivered.on_response()
    assert await guard.require(record.path) is record


def test_visible_connector_snapshot_still_counts_toward_desktop_budget():
    snapshot = "<connector-status>\n" + "synthetic connector connected\n" * 1000 + "</connector-status>"
    history = [Message(role="system", content="BASE"),
               Message(role="user", content="remember", host_connector_status=snapshot)]
    guard = DesktopInputGuard(lambda *_: None, lambda _: "")
    engine = DefaultContextEngine()
    engine.bind_memory(SimpleNamespace(model_input_guard=guard))
    request = engine.prepare_request(history, prepared_tools=prepare_tools([]), token_limit=16000)
    assert snapshot in request.messages[-1].content
    limit = request_input_tokens(request.messages, []) + REQUEST_INPUT_HEADROOM_TOKENS
    assert engine.prepare_request(history, prepared_tools=prepare_tools([]), token_limit=limit).blocked_reason is None
    with pytest.raises(MemoryProxyError, match="CORE_CONTEXT_TOO_LARGE"):
        guard.admit(read_record())
    assert history[-1].content == "remember" and history[-1].host_connector_status == snapshot


async def test_failed_core_read_revokes_grant_without_blocking_ordinary_projection():
    guard = DesktopInputGuard(lambda *_: None, lambda _: "")
    engine = DefaultContextEngine(llm=SimpleNamespace(estimate_text_tokens=lambda text: len(text) // 2))
    engine.bind_memory(SimpleNamespace(model_input_guard=guard))
    messages = [Message(role="system", content="BASE"), Message(role="user", content="remember")]
    engine.prepare_request(messages, prepared_tools=prepare_tools([]), token_limit=10000)
    record = read_record()
    guard.admit(record)
    delivered = project(engine, messages, record)
    delivered.on_committed()
    delivered.on_response()
    assert await guard.require(record.path) is record
    ordinary = project(engine, [*messages, Message(role="assistant", content="x" * 14000)], record)
    assert ordinary.blocked_reason is None
    with pytest.raises(MemoryProxyError, match="CORE_READ_REQUIRED"):
        await guard.require(record.path)
    with pytest.raises(MemoryProxyError, match="CORE_CONTEXT_TOO_LARGE"):
        guard.admit(read_record(text="x" * 4_000))
    delivered.on_response()
    with pytest.raises(MemoryProxyError, match="CORE_READ_REQUIRED"):
        await guard.require(record.path)


@pytest.mark.parametrize("user_chars", [32_000, 56_400, 62_000])
async def test_failed_core_reads_leave_only_the_ordinary_context_limit(user_chars):
    from box_agent.events import DoneEvent, ErrorEvent, StopReason, SummarizationEvent, ToolCallResult
    from box_agent.runtime import run_agent_loop
    from box_agent.schema import FunctionCall, StreamEvent, ToolCall
    from box_agent.tools.base import Tool, ToolResult

    activations = []
    guard = DesktopInputGuard(lambda *args: activations.append(args), lambda _: "")

    class Reader(Tool):
        name = "memory_read"
        description = "Read core memory."
        parameters = {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}

        async def execute(self, path):
            try:
                guard.admit(read_record(path=path, text="中" * 20_000))
            except MemoryProxyError:
                return ToolResult(success=True, content="{}")
            pytest.fail("An oversized full read must be rejected")

    class Provider:
        summary_calls = 0
        normal_calls = 0

        def estimate_text_tokens(self, text):
            return len(text.encode("utf-8")) // 2

        async def generate_stream(self, messages, **kwargs):
            if kwargs.get("call_kind") == "context_summary":
                self.summary_calls += 1
                yield StreamEvent(type="text", delta="<summary>preserve the user request</summary>")
            else:
                self.normal_calls += 1
                if user_chars == 62_000:
                    assert any("latest request content omitted" in str(m.content) for m in messages)
                else:
                    assert any(m.role == "user" and ("x" * user_chars) in str(m.content) for m in messages)
                if self.normal_calls > 1:
                    assert messages[-1].role == "tool" and messages[-1].content == "{}"
                if self.normal_calls <= 2:
                    yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[ToolCall(
                        id=f"read-{self.normal_calls}", type="function",
                        function=FunctionCall(name="memory_read", arguments={"path": "memory.md"}))])
                    return
                yield StreamEvent(type="text", delta="Received.")
            yield StreamEvent(type="finish", finish_reason="stop")

    lookup = SimpleNamespace(model_input_guard=guard, auto_match_context=lambda _: [], correction_curator=None)
    provider = Provider()
    events = [event async for event in run_agent_loop(
        llm=provider, tools={"memory_read": Reader()}, memory_manager=lookup, token_limit=30000, max_steps=3, logger=None,
        messages=[Message(role="system", content="BASE"), Message(role="user", content="x" * user_chars)])]
    compactions = [event for event in events if isinstance(event, SummarizationEvent)]
    errors = [event for event in events if isinstance(event, ErrorEvent)]
    results = [event for event in events if isinstance(event, ToolCallResult)]
    done = next(event for event in events if isinstance(event, DoneEvent))
    assert not any(event[1] for event in activations)
    if user_chars == 62_000:
        assert provider.summary_calls == 0
        assert len(compactions) == 1 and compactions[0].mode == "fallback"
    else:
        assert not compactions
    assert not errors and provider.normal_calls == 3
    assert len(results) == 2 and all(result.success for result in results)
    assert done.stop_reason == StopReason.END_TURN


async def test_blocked_model_input_never_grants_visibility(bound):
    guard, _, _, events = bound
    record = read_record()
    guard.admit(record)
    request = PreparedContext([Message(role="tool", name="memory_read", content=record.model_content)], [],
                              blocked_reason="too large", budget_blocked=True)
    blocked = guard.prepare_context(request)
    assert blocked.on_committed is None and blocked.on_response is None
    assert not any(event[1] for event in events)


async def test_existing_context_callbacks_are_preserved_and_failure_cannot_grant(bound):
    guard, _, _, _ = bound
    record = read_record()
    guard.admit(record)
    calls = []
    original = PreparedContext([Message(role="tool", name="memory_read", content=record.model_content)], [],
                               on_committed=lambda: calls.append("commit"), on_response=lambda: calls.append("response"))
    request = guard.prepare_context(original)
    request.on_committed()
    request.on_response()
    assert calls == ["commit", "response"]
    assert await guard.require(record.path) is record

    def broken():
        raise RuntimeError("logging failed before model dispatch")

    request = guard.prepare_context(replace(original, on_committed=broken))
    with pytest.raises(RuntimeError):
        request.on_committed()
    request.on_response()
    with pytest.raises(MemoryProxyError, match="CORE_READ_REQUIRED"):
        await guard.require(record.path)


async def test_host_activation_must_succeed_before_write():
    waiting = asyncio.Event()

    async def rejected():
        await waiting.wait()
        raise MemoryProxyError("SESSION_REVOKED")

    guard = CoreVisibilityGuard(lambda read, active, request: asyncio.create_task(rejected()) if active else None)
    engine = DefaultContextEngine()
    engine.bind_memory(SimpleNamespace(model_input_guard=guard))
    engine.prepare_request([], prepared_tools=prepare_tools([]), token_limit=10000)
    record = read_record()
    guard.admit(record)
    request = project(engine, [], record)
    request.on_committed()
    request.on_response()
    checking = asyncio.create_task(guard.require(record.path))
    await asyncio.sleep(0)
    assert not checking.done()
    waiting.set()
    with pytest.raises(MemoryProxyError, match="CORE_READ_REQUIRED"):
        await checking


def test_generic_memory_and_mock_capabilities_do_not_install_a_guard():
    engine = DefaultContextEngine()
    engine.bind_memory(MagicMock())
    request = engine.prepare_request([], prepared_tools=prepare_tools([]), token_limit=10000)
    assert request.on_committed is None
    assert request.on_response is None


@pytest.mark.parametrize("result_kind", ["success", "failure", "truncated"])
async def test_real_kernel_qualifies_only_the_full_read_seen_by_successful_model(result_kind):
    from box_agent.runtime import run_agent_loop
    from box_agent.schema import FunctionCall, StreamEvent, ToolCall
    from box_agent.tools.base import Tool, ToolResult

    events = []
    guard = CoreVisibilityGuard(lambda *args: events.append(args))
    record = read_record(text='<mem priority="0">完整资料 ' + "stable details " * 3000 + "</mem>")

    class Reader(Tool):
        name = "memory_read"
        description = "Read the complete core."
        parameters = {"type": "object", "properties": {}}
        max_result_size_chars = float("inf")

        async def execute(self):
            guard.admit(record)
            return ToolResult(success=True, content=record.model_content, model_context=record.model_content)

    class Provider:
        def __init__(self):
            self.requests = []

        async def generate_stream(self, **kwargs):
            self.requests.append(kwargs)
            if len(self.requests) == 1:
                yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[ToolCall(
                    id="read-core", type="function", function=FunctionCall(name="memory_read", arguments={}))])
                return
            actual = next(message for message in kwargs["messages"] if message.role == "tool" and message.name == "memory_read")
            assert actual.content == record.model_content
            with pytest.raises(MemoryProxyError, match="CORE_READ_REQUIRED"):
                await guard.require(record.path)
            if result_kind == "failure":
                raise RuntimeError("synthetic provider failed")
            yield StreamEvent(type="text", delta="seen")
            yield StreamEvent(type="finish", finish_reason="length" if result_kind == "truncated" else "stop")

    provider = Provider()
    lookup = SimpleNamespace(model_input_guard=guard, auto_match_context=lambda _: [], correction_curator=None)
    _ = [event async for event in run_agent_loop(
        llm=provider, messages=[Message(role="system", content="BASE"), Message(role="user", content="read")],
        tools={"memory_read": Reader()}, memory_manager=lookup, max_steps=2, token_limit=60000,
        truncation_continuation_enabled=False, logger=None)]
    assert len(provider.requests) == (3 if result_kind == "truncated" else 2)
    if result_kind == "success":
        assert await guard.require(record.path) is record
    else:
        with pytest.raises(MemoryProxyError, match="CORE_READ_REQUIRED"):
            await guard.require(record.path)
    assert any(event[1] for event in events) == (result_kind == "success")


@pytest.mark.parametrize("fits", [True, False])
async def test_image_projection_preserves_memory_delivery_and_blocks_grants_on_preflight_failure(bound, fits):
    import base64
    from io import BytesIO
    from PIL import Image

    guard, engine, messages, events = bound
    record = read_record()
    guard.admit(record)
    output = BytesIO()
    Image.new("RGB", (16, 16), "navy").save(output, format="PNG")
    engine.image_context.register(messages[-1], [{
        "type": "input_image", "media_type": "image/png",
        "data": base64.b64encode(output.getvalue()).decode("ascii"),
    }], source="user")
    engine.bind_model(SimpleNamespace(
        capabilities={"image_input": True},
        preflight_image_request=lambda *args, **kwargs: {"fits": fits},
    ))

    request = project(engine, messages, record)
    assert request.image_context["requestSize"]["fits"] is fits
    assert any(message.role == "tool" and message.content == record.model_content
               for message in request.messages)
    if fits:
        assert len(request.image_context["selected"]) == 1
        assert any(block.get("type") == "input_image" for message in request.messages
                   if isinstance(message.content, list) for block in message.content)
        assert request.blocked_reason is None
        request.on_committed()
        with pytest.raises(MemoryProxyError, match="CORE_READ_REQUIRED"):
            await guard.require(record.path)
        request.on_response()
        assert await guard.require(record.path) is record
    else:
        assert "body-size limit" in request.blocked_reason
        assert request.image_notices
        assert request.on_committed is None and request.on_response is None
        with pytest.raises(MemoryProxyError, match="CORE_READ_REQUIRED"):
            await guard.require(record.path)
        assert not any(event[1] for event in events)
