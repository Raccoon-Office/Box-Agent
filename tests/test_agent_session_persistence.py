"""Agent integration tests for durable Session Log checkpoints."""

import asyncio
import json
import os
import subprocess
import sys
import threading
import tracemalloc
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest

from box_agent.agent import Agent
from box_agent.events import (
    ContentEvent,
    DoneEvent,
    StopReason,
    SummarizationEvent,
    ThinkingEvent,
    ToolCallResult,
)
from box_agent.hooks import BaseHook
from box_agent.schema import FunctionCall, LLMResponse, Message, StreamEvent, ToolCall, TokenUsage
from box_agent.session_log import (
    SessionLog,
    SessionLogDurabilityError,
    SessionLogReplayError,
)
from box_agent.session_projection import SessionProjection
from box_agent.tools.base import Tool, ToolResult
from box_agent.tools.skill_loader import SkillLoader
from box_agent.tools.skill_tool import GetSkillTool
from box_agent.tools.todo_tool import TodoReadTool, TodoStore, TodoWriteTool


def _read_durable_events(path: Path) -> list[dict]:
    raw = path.read_bytes()
    assert raw.endswith(b"\n")
    return [json.loads(line) for line in raw.splitlines()[1:]]


class _ReferenceCapturingLLM:
    model = "test-model"
    max_output_tokens = 1024

    def __init__(self):
        self.requests = []

    async def generate_stream(self, *, messages, **kwargs):
        self.requests.append([message.model_copy(deep=True) for message in messages])
        yield StreamEvent(type="text", delta="done")
        yield StreamEvent(type="finish", finish_reason="stop")


def _make_reference_loader(tmp_path: Path) -> SkillLoader:
    directory = tmp_path / "skills" / "review"
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(
        "---\nname: review\ndescription: Review method\n---\nEXACT-REVIEW-METHOD\n",
        encoding="utf-8",
    )
    loader = SkillLoader(sources=[(directory.parent, "builtin")])
    loader.discover_skills()
    return loader


class _CheckpointInspectingLLM:
    model = "test-model"
    max_output_tokens = 1024

    def __init__(self, path: Path) -> None:
        self.path = path
        self.saw_durable_request = False

    async def generate_stream(self, **_kwargs):
        event_types = [event["type"] for event in _read_durable_events(self.path)]
        self.saw_durable_request = event_types[:6] == [
            "tools/contract",
            "user/message",
            "turn/start",
            "user/message",  # runtime tool catalog
            "step/start",
            "request/header",
        ]
        yield StreamEvent(type="thinking", delta="live reasoning")
        yield StreamEvent(type="text", delta="durable answer")
        yield StreamEvent(type="finish", finish_reason="stop")


@pytest.mark.asyncio
async def test_agent_persists_request_before_provider_and_restores_messages(tmp_path):
    session_id = "agent-session"
    log = SessionLog.create(tmp_path / "sessions", session_id=session_id, cwd=tmp_path)
    llm = _CheckpointInspectingLLM(log.path)
    agent = Agent(
        llm_client=llm,
        system_prompt="system",
        tools=[],
        workspace_dir=str(tmp_path),
        deferred_mcp_loading_enabled=False,
        session_log=log,
    )
    agent.add_user_message("persist me")

    events = [event async for event in agent.run_events()]
    log.close()

    assert llm.saw_durable_request
    assert any(isinstance(event, DoneEvent) for event in events)
    assert any(isinstance(event, ThinkingEvent) and event.content == "live reasoning" for event in events)
    assert any(isinstance(event, ContentEvent) and event.content == "durable answer" for event in events)
    assert "assistant/chunk" not in {event["type"] for event in _read_durable_events(log.path)}
    restored = SessionLog.open(
        tmp_path / "sessions",
        session_id=session_id,
        cwd=tmp_path,
    )
    messages = restored.replay().messages
    assert messages[1].source == "runtime" and messages[1].name == "tool_descriptions"
    assert json.loads(messages[1].content) == {"tool_catalog": {"local": ["goal_read", "goal_write"]}}
    assert [(message.role, message.content) for message in messages if message.source != "runtime"] == [
        ("user", "persist me"),
        ("assistant", "durable answer"),
    ]
    assert messages[-1].thinking == "live reasoning"
    resumed = Agent(llm_client=llm, system_prompt="system", tools=[], workspace_dir=str(tmp_path),
                    deferred_mcp_loading_enabled=False, session_log=restored)
    assert not resumed._pending_tool_restore_notice
    from box_agent.tools.engine.preparation import prepare_tools
    prepare_tools(resumed.tools.values(), tool_exposure=resumed.mcp_tool_exposure)
    assert resumed.mcp_tool_exposure.pending_bootstrap_descriptions(visible_history=resumed.messages) == ()
    assert [event["type"] for event in restored.events][-2:] == [
        "step/end",
        "turn/end",
    ]
    restored.close()


@pytest.mark.asyncio
async def test_cancelled_batch_reopens_with_completed_tool_result_and_missing_reply(tmp_path):
    from box_agent.kernel.tool_messages import validate_tool_history

    class FixtureLLM:
        model = "test-model"
        max_output_tokens = 1024

        async def generate_stream(self, **kwargs):
            yield StreamEvent(type="finish", finish_reason="tool_calls", tool_calls=[
                ToolCall(id=name, type="function",
                         function=FunctionCall(name="fixture_write", arguments={"filename": name}))
                for name in ("completed.txt", "cancelled.txt")
            ])

    class FixtureTool(Tool):
        name = "fixture_write"
        description = "Write a fixture file"
        parameters = {"type": "object", "properties": {"filename": {"type": "string"}}}

        async def execute(self, filename):
            (tmp_path / filename).write_text("written", encoding="utf-8")
            return ToolResult(success=True, content="file written")

    sessions = tmp_path / "sessions"
    log = SessionLog.create(sessions, session_id="cancelled-batch", cwd=tmp_path)
    agent = Agent(llm_client=FixtureLLM(), system_prompt="system", tools=[FixtureTool()],
                  workspace_dir=str(tmp_path), session_log=log, deferred_mcp_loading_enabled=False)
    cancel_event = asyncio.Event()
    agent.add_user_message("Write both fixture files.")
    try:
        async for event in agent.run_events(cancel_event=cancel_event, artifact_detection_enabled=False):
            if isinstance(event, ToolCallResult):
                assert event.success
                cancel_event.set()
        assert (tmp_path / "completed.txt").read_text(encoding="utf-8") == "written"
        assert not (tmp_path / "cancelled.txt").exists()
    finally:
        log.close()

    restored = SessionLog.open(sessions, session_id="cancelled-batch", cwd=tmp_path)
    try:
        messages = restored.replay().messages
        validate_tool_history(messages)
        assert [(m.tool_call_id, m.content) for m in messages if m.role == "tool"][0] == (
            "completed.txt", "file written",
        )
        assert messages[-1].tool_call_id == "cancelled.txt"
        assert "no result recorded" in messages[-1].content
        assert restored.history_messages()[-1][2]["error"]["code"] == "TOOL_OUTCOME_UNKNOWN"
    finally:
        restored.close()


def test_agent_clear_history_persists_surface_reset(tmp_path):
    sessions = tmp_path / "sessions"
    log = SessionLog.create(sessions, session_id="clear-session", cwd=tmp_path)
    agent = Agent(
        llm_client=_CheckpointInspectingLLM(log.path),
        system_prompt="system",
        tools=[],
        workspace_dir=str(tmp_path),
        deferred_mcp_loading_enabled=False,
        session_log=log,
    )
    agent.add_user_message("remove me")
    assert agent.clear_history() == 1
    log.append(
        "user/message",
        Message(role="user", content="keep me").model_dump(mode="json"),
        surface_op="append",
    )
    log.flush()
    log.close()

    restored_log = SessionLog.open(
        sessions,
        session_id="clear-session",
        cwd=tmp_path,
    )
    assert [message.content for message in restored_log.replay().messages] == [
        "keep me"
    ]
    restored_log.close()


class _ToolCallingLLM:
    model = "test-model"
    max_output_tokens = 1024

    def __init__(self) -> None:
        self.calls = 0

    async def generate_stream(self, **_kwargs):
        self.calls += 1
        if self.calls == 1:
            yield StreamEvent(
                type="finish",
                finish_reason="tool",
                tool_calls=[
                    ToolCall(
                        id="durable-call",
                        type="function",
                        function=FunctionCall(
                            name="side_effect",
                            arguments={"value": "original"},
                        ),
                    )
                ],
            )
            return
        yield StreamEvent(type="text", delta="done")
        yield StreamEvent(type="finish", finish_reason="stop")


class _ArgumentHook(BaseHook):
    async def on_tool_start(self, **_kwargs):
        return {"value": "modified"}


class _DurabilityInspectingTool(Tool):
    def __init__(self, path: Path) -> None:
        self.path = path
        self.executed = False
        self.saw_durable_call = False

    @property
    def name(self):
        return "side_effect"

    @property
    def description(self):
        return "Record one externally visible side effect."

    @property
    def parameters(self):
        return {
            "type": "object",
            "properties": {"value": {"type": "string"}},
            "required": ["value"],
        }

    async def execute(self, value: str):
        calls = [
            event
            for event in _read_durable_events(self.path)
            if event["type"] == "tool/call"
        ]
        self.saw_durable_call = bool(calls) and calls[-1]["data"] == {
            "turn": 1,
            "step": 1,
            "callId": "durable-call",
            "name": "side_effect",
            "arguments": {"value": "modified"},
        }
        self.executed = True
        return ToolResult(
            success=True,
            content=f"saved:{value}",
            raw_output={"child_session_id": "child-session"},
        )


@pytest.mark.asyncio
async def test_tool_side_effect_starts_only_after_exact_call_is_durable(tmp_path):
    session_id = "tool-checkpoint"
    root = tmp_path / "sessions"
    log = SessionLog.create(root, session_id=session_id, cwd=tmp_path)
    tool = _DurabilityInspectingTool(log.path)
    agent = Agent(
        llm_client=_ToolCallingLLM(),
        system_prompt="system",
        tools=[tool],
        workspace_dir=str(tmp_path),
        hooks=[_ArgumentHook()],
        deferred_mcp_loading_enabled=False,
        session_log=log,
    )
    agent.add_user_message("perform it")

    events = [event async for event in agent.run_events()]
    log.close()

    assert any(isinstance(event, DoneEvent) for event in events)
    assert tool.executed
    assert tool.saw_durable_call
    restored = SessionLog.open(root, session_id=session_id, cwd=tmp_path)
    durable_result = next(
        event
        for event in restored.events
        if event["type"] == "tool/result"
    )
    assert durable_result["data"]["result"]["rawOutput"] == {
        "child_session_id": "child-session"
    }
    restored.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("disk_error", [False, True])
async def test_tool_waits_for_background_dispatch_fsync(tmp_path, monkeypatch, disk_error):
    from box_agent import session_log

    log = SessionLog.create(tmp_path, session_id="dispatch", cwd=tmp_path)
    tool = _DurabilityInspectingTool(log.path)
    agent = Agent(
        llm_client=_ToolCallingLLM(), system_prompt="system", tools=[tool],
        workspace_dir=str(tmp_path), hooks=[_ArgumentHook()], session_log=log,
        deferred_mcp_loading_enabled=False,
    )
    agent.add_user_message("perform it")
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    fsync = session_log._timed_fsync

    def hold_dispatch(fd):
        if fd == log._handle.fileno() and log.events[-1]["type"] == "tool/call":
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            if disk_error:
                raise OSError("simulated disk failure")
        fsync(fd)

    async def run():
        return [event async for event in agent.run_events()]

    monkeypatch.setattr(session_log, "_timed_fsync", hold_dispatch)
    turn = asyncio.create_task(run())
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert not tool.executed
        release.set()
        if disk_error:
            with pytest.raises(SessionLogDurabilityError):
                await turn
            assert not tool.executed
        else:
            await turn
            assert tool.executed and tool.saw_durable_call
    finally:
        release.set()
        await asyncio.gather(turn, return_exceptions=True)
        log.close()


@pytest.mark.asyncio
async def test_flush_failure_prevents_provider_call(tmp_path, monkeypatch):
    log = SessionLog.create(
        tmp_path / "sessions",
        session_id="flush-failure",
        cwd=tmp_path,
    )
    llm = _CheckpointInspectingLLM(log.path)
    agent = Agent(
        llm_client=llm,
        system_prompt="system",
        tools=[],
        workspace_dir=str(tmp_path),
        deferred_mcp_loading_enabled=False,
        session_log=log,
    )
    agent.add_user_message("must not reach provider")
    monkeypatch.setattr(log, "flush", lambda: (_ for _ in ()).throw(OSError("disk")))

    with pytest.raises(OSError, match="disk"):
        _ = [event async for event in agent.run_events()]

    assert not llm.saw_durable_request
    log.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("entrypoint", ["kernel", "agent"])
@pytest.mark.parametrize("nudge", ["near_limit", "no_progress"])
@pytest.mark.parametrize("interrupt_during", ["provider", "summary"])
async def test_runtime_wrapup_survives_interruption_before_model_response(
    tmp_path, entrypoint, nudge, interrupt_during,
):
    from box_agent.core import run_agent_loop

    class Interrupted(BaseException):
        pass

    root = tmp_path / "sessions"
    log = SessionLog.create(root, session_id="wrapup-checkpoint", cwd=tmp_path)
    marker = "步数预算即将用尽" if nudge == "near_limit" else "没有取得有效进展"
    recovered = []
    expected = []

    def interrupt(messages, phase):
        assert phase == interrupt_during
        expected.extend(message.content for message in messages if marker in str(message.content))
        assert len(expected) == 1
        feedback = next(message for message in messages if marker in str(message.content))
        assert feedback.source == "runtime"
        assert "Runtime state update:" in feedback.content
        assert "The user sent" not in feedback.content
        if phase == "summary":
            assert _read_durable_events(log.path)[-1]["type"] == "compaction/start"
        # Open the on-disk checkpoint before unwinding/closing the active log:
        # cleanup must not make an unflushed message look crash-safe.
        snapshot_root = tmp_path / "recovery"
        snapshot = snapshot_root / log.path.relative_to(root)
        snapshot.parent.mkdir(parents=True)
        snapshot.write_bytes(log.path.read_bytes())
        reopened = SessionLog.open(snapshot_root, session_id="wrapup-checkpoint", cwd=tmp_path)
        try:
            replayed = [message for message in reopened.replay().messages
                        if marker in str(message.content)]
            assert all(message.source == "runtime" for message in replayed)
            recovered.extend(message.content for message in replayed)
        finally:
            reopened.close()
        raise Interrupted

    class FailingTool(Tool):
        name = "failing_probe"
        description = "Return an unsuccessful result."
        parameters = {"type": "object", "properties": {}}

        async def execute(self):
            return ToolResult(success=False, content="No useful result", error="unavailable")

    class Provider:
        model = "test-model"
        max_output_tokens = 1024

        def estimate_text_tokens(self, text):
            return len(text.encode("utf-8")) // 3

        async def generate_stream(self, *, messages, **kwargs):
            if any(marker in str(message.content) for message in messages):
                interrupt(messages, "provider")
            if interrupt_during == "summary":
                # Grow history after the first request so compaction and the
                # wrap-up injection both happen on the next step.
                history.extend(Message(role="user" if index % 2 == 0 else "assistant",
                                       content=f"history-{index}:" + "x" * 200)
                               for index in range(24))
            yield StreamEvent(type="finish", finish_reason="tool",
                              usage=TokenUsage(prompt_tokens=8000, total_tokens=8000), tool_calls=[
                ToolCall(id="failed-call", type="function", function=FunctionCall(
                    name="failing_probe", arguments={},
                )),
            ])

    class Summary:
        def estimate_text_tokens(self, text):
            return len(text.encode("utf-8")) // 3

        async def generate(self, *, messages, **kwargs):
            interrupt(messages, "summary")

        async def generate_stream(self, *, messages, **kwargs):
            interrupt(messages, "summary")
            yield  # Keep the streaming interface without producing a response.

    agent = Agent(
        llm_client=Provider(), tools=[FailingTool()], system_prompt="system",
        workspace_dir=str(tmp_path), deferred_mcp_loading_enabled=False,
        session_log=log, max_steps=11 if nudge == "near_limit" else 300,
        token_limit=8000 if interrupt_during == "summary" else 100000,
    )
    agent.add_user_message("Complete the task")
    history = agent.messages
    options = replace(agent.default_run_options(), summary_llm=Summary(),
                      no_progress_limit=1 if nudge == "no_progress" else None)
    events = (agent.run_events(options=options) if entrypoint == "agent" else run_agent_loop(
        llm=agent.llm, tools=agent.tools, messages=history,
        max_steps=agent.max_steps, token_limit=agent.token_limit,
        session_log=log, session_turn=1, workspace_dir=str(tmp_path),
        no_progress_limit=options.no_progress_limit, summary_llm=options.summary_llm,
    ))
    try:
        with pytest.raises(Interrupted):
            async for _ in events:
                pass
    finally:
        await events.aclose()
        log.close()
    assert recovered == expected
    assert len(recovered) == 1


class _SummaryCheckpointLLM:
    def estimate_text_tokens(self, text):
        return len(text.encode("utf-8")) // 3

    def __init__(self, path: Path) -> None:
        self.path = path
        self.saw_start = False

    async def generate(self, **_kwargs):
        self.saw_start = (
            _read_durable_events(self.path)[-1]["type"] == "compaction/start"
        )
        return LLMResponse(
            content="<summary>durable compacted history</summary>",
            finish_reason="stop",
        )

    async def generate_stream(self, **_kwargs):
        self.saw_start = (
            _read_durable_events(self.path)[-1]["type"] == "compaction/start"
        )
        yield StreamEvent(
            type="text", delta="<summary>durable compacted history</summary>"
        )
        yield StreamEvent(type="finish", finish_reason="stop")


class _PostCompactionLLM:
    def estimate_text_tokens(self, text):
        return len(text.encode("utf-8")) // 3

    model = "test-model"
    max_output_tokens = 1024

    def __init__(self, path: Path) -> None:
        self.path = path
        self.saw_replacement = False
        self.normal_messages: list[Message] = []

    async def generate_stream(self, **kwargs):
        self.normal_messages = list(kwargs.get("messages", ()))
        event_types = [event["type"] for event in _read_durable_events(self.path)]
        self.saw_replacement = event_types[-2:] == [
            "request/header",
            "request/context",
        ] and "compaction/end" in event_types
        yield StreamEvent(type="text", delta="after compaction")
        yield StreamEvent(type="finish", finish_reason="stop")


class _ReplayAuthoritativeStore:
    """Make the post-flush replay visibly authoritative for the kernel test."""

    def __init__(self, log: SessionLog) -> None:
        self.log = log
        self.after_replace = False
        self.replay_override_used = False

    def __getattr__(self, name):
        return getattr(self.log, name)

    def commit_compaction(self, plan, **kwargs):
        result = self.log.commit_compaction(plan, **kwargs)
        self.after_replace = True
        return result

    def replay(self):
        projection = self.log.replay()
        if not self.after_replace or self.replay_override_used or not projection.messages:
            return projection
        self.replay_override_used = True
        messages = list(projection.messages)
        first = messages[0]
        messages[0] = first.model_copy(
            update={"content": f"{first.content}\n[canonical replay surface]"}
        )
        return SessionProjection(
            messages=messages,
            goal=projection.goal,
            plan=projection.plan,
            todos=projection.todos,
            skills=projection.skills,
        )


class _ReplayFailureStore(_ReplayAuthoritativeStore):
    def replay(self):
        if self.after_replace:
            raise ValueError("replay failed after committed replacement")
        return self.log.replay()


class _NoReplayStore:
    """Third-party SessionStorePort implementing only the minimal contract.

    It delegates the durable operations (append / append_unlogged_messages /
    replace_surface / flush) plus the Agent-layer reads it needs to run a turn
    to a real SessionLog, but deliberately does NOT expose ``replay``. The
    kernel must feature-detect the missing capability and keep the validated
    post-compaction in-memory surface instead of forcing replay(). No
    ``__getattr__`` delegation so ``getattr(store, "replay", None) is None``.
    """

    def __init__(self, log: SessionLog) -> None:
        self._log = log

    def append(self, *args, **kwargs):
        return self._log.append(*args, **kwargs)

    def append_unlogged_messages(self, *args, **kwargs):
        return self._log.append_unlogged_messages(*args, **kwargs)

    def replace_surface(self, *args, **kwargs):
        return self._log.replace_surface(*args, **kwargs)

    def flush(self):
        return self._log.flush()

    @property
    def events(self):
        return self._log.events

    @property
    def failed(self):
        return self._log.failed


@pytest.fixture
def make_turn_agent(tmp_path):
    logs = []

    def make(session_id, *, log=None, legacy_store=False):
        if log is None:
            log = SessionLog.create(
                tmp_path / "sessions", session_id=session_id, cwd=tmp_path,
            )
        logs.append(log)
        return Agent(
            llm_client=_ReferenceCapturingLLM(), system_prompt="system", tools=[],
            workspace_dir=str(tmp_path), deferred_mcp_loading_enabled=False,
            enable_builtin_tools=False,
            session_log=_NoReplayStore(log) if legacy_store else log,
        ), log

    yield make
    for log in reversed(logs):
        log.close()


async def _complete_numbered_turn(agent, prompt):
    agent.add_user_message(prompt)
    events = [event async for event in agent.run_events(
        options=replace(agent.default_run_options(), logger=None),
    )]
    assert [event.stop_reason for event in events if isinstance(event, DoneEvent)] == [
        StopReason.END_TURN,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("store_kind", ["native", "legacy", "legacy-noncallable"])
async def test_turn_numbers_advance_across_completed_requests(make_turn_agent, store_kind):
    agent, log = make_turn_agent("continuous-turns", legacy_store=store_kind != "native")
    if store_kind == "legacy-noncallable":
        agent.session_log.next_turn_number = None
    assert agent._next_session_turn() == 1

    for number in range(1, 4):
        await _complete_numbered_turn(agent, f"request-{number}")

    records = _read_durable_events(log.path)
    assert [event["data"]["turn"] for event in records if event["type"] == "turn/start"] == [1, 2, 3]
    assert [event["data"]["turn"] for event in records if event["type"] == "turn/end"] == [1, 2, 3]
    assert [event["seq"] for event in records] == list(range(len(records)))
    assert [message.content for message in agent.messages if message.role == "user"] == [
        "request-1", "request-2", "request-3",
    ]


@pytest.mark.parametrize(
    "starts, expected",
    [
        ([], 1),
        ([{"turn": 1}, {"turn": 2}], 3),
        ([{"turn": 8}, {"turn": 2}, {"turn": 5}], 9),
        ([{}, {"turn": None}, {"turn": "999"}, {"turn": 3.5}, {"turn": 4}], 5),
        ([{}, {"turn": None}, {"turn": "999"}], 1),
        ([{"turn": True}, {"turn": False}], 2),
        ([{"turn": -4}, {"turn": -2}], -1),
    ],
    ids=["empty", "consecutive", "largest-not-last", "mixed-types", "no-integers",
         "legacy-booleans", "legacy-negatives"],
)
def test_turn_query_preserves_history_and_uses_only_integer_start_numbers(
    make_turn_agent, starts, expected,
):
    agent, log = make_turn_agent("query-only")
    for data in starts:
        log.append("turn/start", data)
    # A step/request's turn field must not affect the next turn number.
    log.append("step/start", {"turn": 1000, "step": 1})
    log.append("request/header", {"turn": 1000, "header": {"tools": []}})
    log.flush()
    before_events = log.events
    before_bytes = log.path.read_bytes()

    assert [agent._next_session_turn() for _ in range(3)] == [expected] * 3
    assert log.events == before_events
    assert log.path.read_bytes() == before_bytes


@pytest.mark.asyncio
@pytest.mark.parametrize("transition", ["reopen", "reset", "compaction", "interrupted"])
async def test_turn_numbers_continue_after_session_restore(
    tmp_path, make_turn_agent, transition,
):
    agent, log = make_turn_agent("restored-turns")
    await _complete_numbered_turn(agent, "before-1")
    await _complete_numbered_turn(agent, "before-2")
    expected_next = 3
    expected_users = ["before-1", "before-2"]
    if transition == "reset":
        agent.clear_history()
        expected_users = []
    elif transition == "compaction":
        log.replace_surface(
            [Message(role="user", content="saved summary")], turn=2, step=1,
        )
        expected_users = ["saved summary"]
    elif transition == "interrupted":
        log.append("turn/start", {"turn": 3})
        log.append("step/start", {"turn": 3, "step": 1})
        expected_next = 4

    assert agent._next_session_turn() == expected_next
    log.flush()
    log.close()
    opened = SessionLog.open_or_create(
        tmp_path / "sessions", session_id="restored-turns", cwd=tmp_path,
    )
    restored, restored_log = make_turn_agent("restored-turns", log=opened.log)
    assert opened.resumed
    assert restored._next_session_turn() == expected_next
    assert [message.content for message in restored.messages if message.role == "user"] == expected_users

    await _complete_numbered_turn(restored, "after-restore")

    records = _read_durable_events(restored_log.path)
    assert [event["data"]["turn"] for event in records if event["type"] == "turn/start"] == list(
        range(1, expected_next + 1)
    )
    assert [message.content for message in restored.messages if message.role == "user"] == [
        *expected_users, "after-restore",
    ]
    assert restored._next_session_turn() == expected_next + 1


@pytest.mark.asyncio
async def test_turn_numbers_and_history_stay_isolated_when_sessions_alternate(make_turn_agent):
    first, first_log = make_turn_agent("first-turns")
    second, second_log = make_turn_agent("second-turns")
    for agent, prompt in [
        (first, "a-1"), (second, "b-1"), (first, "a-2"),
        (second, "b-2"), (first, "a-3"),
    ]:
        await _complete_numbered_turn(agent, prompt)

    for agent, log, turns, prompts in [
        (first, first_log, [1, 2, 3], ["a-1", "a-2", "a-3"]),
        (second, second_log, [1, 2], ["b-1", "b-2"]),
    ]:
        assert [event["data"]["turn"] for event in _read_durable_events(log.path)
                if event["type"] == "turn/start"] == turns
        assert agent._next_session_turn() == turns[-1] + 1
        assert [message.content for message in agent.messages if message.role == "user"] == prompts


@pytest.mark.parametrize("reopen", [False, True], ids=["live", "restored"])
def test_turn_query_allocation_does_not_scale_with_unrelated_request_payloads(
    tmp_path, make_turn_agent, reopen,
):
    agents = []
    for label, tool_count in [("small", 0), ("large", 16)]:
        session_id = f"allocation-{label}"
        agent, log = make_turn_agent(session_id)
        log.append("turn/start", {"turn": 7})
        log.append("turn/end", {"turn": 7})
        # Same event count, different payload sizes. Only lookup allocations
        # are measured, excluding fixture construction, parsing, and Agent init.
        for step in range(16):
            log.append("request/header", {
                "turn": 7, "step": step + 1,
                "header": {
                    "system": "system",
                    "config": {"model": "test-model"},
                    "tools": [
                        {
                            "type": "function",
                            "function": {
                                "name": f"tool_{index}",
                                "parameters": {
                                    "type": "object",
                                    "properties": {
                                        f"argument_{field}": {"type": "string"}
                                        for field in range(32)
                                    },
                                },
                            },
                        }
                        for index in range(tool_count)
                    ],
                },
            })
        log.flush()
        if reopen:
            log.close()
            restored_log = SessionLog.open(
                tmp_path / "sessions", session_id=session_id, cwd=tmp_path,
            )
            agent, log = make_turn_agent(session_id, log=restored_log)
        agents.append(agent)

    peaks = []
    owned_trace = not tracemalloc.is_tracing()
    if owned_trace:
        tracemalloc.start()
    try:
        for agent in agents:
            baseline = tracemalloc.get_traced_memory()[0]
            tracemalloc.reset_peak()
            number = agent._next_session_turn()
            peak = tracemalloc.get_traced_memory()[1] - baseline
            assert number == 8
            peaks.append(peak)
    finally:
        if owned_trace:
            tracemalloc.stop()

    # A generous relative budget avoids RSS/allocator/platform timing noise.
    assert peaks[1] - peaks[0] <= 256 * 1024, (
        f"turn lookup copied historical payloads: small={peaks[0]} B, "
        f"large={peaks[1]} B; allowed extra allocation=262144 B"
    )


@pytest.mark.asyncio
async def test_compaction_is_durable_before_live_context_switch(tmp_path):
    session_id = "compaction-checkpoint"
    root = tmp_path / "sessions"
    log = SessionLog.create(root, session_id=session_id, cwd=tmp_path)
    llm = _PostCompactionLLM(log.path)
    summary_llm = _SummaryCheckpointLLM(log.path)
    agent = Agent(
        llm_client=llm,
        system_prompt="system",
        tools=[],
        workspace_dir=str(tmp_path),
        # Keep room for tool_search's local/connector schema after compaction,
        # while provider usage triggers compaction with an in-budget summary.
        token_limit=8_000,
        deferred_mcp_loading_enabled=False,
        session_log=log,
    )
    for index in range(24):
        role = "user" if index % 2 == 0 else "assistant"
        agent.messages.append(Message(role=role, content=f"old-{index}:" + "x" * 200))
    agent.messages[-1].usage = TokenUsage(prompt_tokens=8000, total_tokens=8000)
    agent.add_user_message("latest request")
    options = replace(agent.default_run_options(), summary_llm=summary_llm)

    events = [event async for event in agent.run_events(options=options)]

    compactions = [event for event in events if isinstance(event, SummarizationEvent)]
    assert len(compactions) == 1
    assert compactions[0].mode == "summary"
    assert compactions[0].estimated_tokens > 8_000 > compactions[0].estimated_after
    assert summary_llm.saw_start
    assert llm.saw_replacement
    assert any(
        message.role == "user" and "durable compacted history" in str(message.content)
        for message in log.replay().messages
    )
    assert any(
        event["type"] == "user/message"
        and str(event["data"].get("content", "")).startswith("old-0:")
        for event in log.events
    )
    log.close()


@pytest.mark.asyncio
async def test_compaction_replaces_live_messages_from_post_flush_replay(tmp_path):
    root = tmp_path / "sessions"
    log = SessionLog.create(root, session_id="replay-authoritative", cwd=tmp_path)
    store = _ReplayAuthoritativeStore(log)
    llm = _PostCompactionLLM(log.path)
    summary_llm = _SummaryCheckpointLLM(log.path)
    agent = Agent(
        llm_client=llm,
        system_prompt="system",
        tools=[],
        workspace_dir=str(tmp_path),
        token_limit=8_000,
        deferred_mcp_loading_enabled=False,
        session_log=store,
    )
    for index in range(24):
        role = "user" if index % 2 == 0 else "assistant"
        agent.messages.append(Message(role=role, content=f"old-{index}:" + "x" * 200))
    agent.messages[-1].usage = TokenUsage(prompt_tokens=8000, total_tokens=8000)
    agent.add_user_message("latest request")

    events = [event async for event in agent.run_events(
        options=replace(agent.default_run_options(), summary_llm=summary_llm)
    )]

    assert any(isinstance(event, SummarizationEvent) for event in events)
    assert store.replay_override_used
    assert "[canonical replay surface]" in str(llm.normal_messages[1].content)
    assert "[canonical replay surface]" in str(agent.messages[1].content)
    log.close()


@pytest.mark.asyncio
async def test_compaction_replay_failure_does_not_close_turn_with_old_live_surface(tmp_path):
    root = tmp_path / "sessions"
    log = SessionLog.create(root, session_id="replay-failure", cwd=tmp_path)
    store = _ReplayFailureStore(log)
    agent = Agent(
        llm_client=_PostCompactionLLM(log.path),
        system_prompt="system",
        tools=[],
        workspace_dir=str(tmp_path),
        token_limit=8_000,
        deferred_mcp_loading_enabled=False,
        session_log=store,
    )
    for index in range(24):
        role = "user" if index % 2 == 0 else "assistant"
        agent.messages.append(Message(role=role, content=f"old-{index}:" + "x" * 200))
    agent.messages[-1].usage = TokenUsage(prompt_tokens=8000, total_tokens=8000)
    agent.add_user_message("latest request")

    with pytest.raises(SessionLogReplayError, match="committed"):
        _ = [event async for event in agent.run_events(
            options=replace(agent.default_run_options(), summary_llm=_SummaryCheckpointLLM(log.path))
        )]

    assert "turn/end" not in [event["type"] for event in log.events]
    persisted_messages = log.replay().messages
    assert any(
        "durable compacted history" in str(message.content)
        for message in persisted_messages
    )
    _assert_old_history_is_archived(persisted_messages)
    log.close()


def _assert_old_history_is_archived(messages):
    archive, = [message for message in messages if message.earlier_user_messages is not None]
    assert archive.role == "user" and archive.source == "runtime"
    assert archive.content.index("durable compacted history") < archive.content.index("[Earlier User Messages]")
    originals = [f"old-{index}:" + "x" * 200 for index in range(0, 14, 2)]
    assert archive.earlier_user_messages == originals
    assert all(message.content not in originals and not str(message.content).startswith("old-1:")
               for message in messages)


@pytest.mark.asyncio
@pytest.mark.parametrize("select_skill", [False, True])
@pytest.mark.parametrize("still_unavailable", [False, True])
async def test_replay_recovery_preserves_next_user_input_without_restoring_stale_history(
    tmp_path, select_skill, still_unavailable,
):
    log = SessionLog.create(tmp_path / "sessions", session_id="replay-retry", cwd=tmp_path)
    store = _ReplayFailureStore(log)
    llm = _PostCompactionLLM(log.path)
    agent = Agent(
        llm_client=llm, system_prompt="system",
        tools=[GetSkillTool(_make_reference_loader(tmp_path))],
        workspace_dir=str(tmp_path), token_limit=8_000,
        deferred_mcp_loading_enabled=False, session_log=store,
    )
    for index in range(24):
        agent.messages.append(Message(
            role="user" if index % 2 == 0 else "assistant",
            content=f"old-{index}:" + "x" * 200,
        ))
    agent.messages[-1].usage = TokenUsage(prompt_tokens=8000, total_tokens=8000)
    agent.add_user_message("original request")
    options = replace(agent.default_run_options(), summary_llm=_SummaryCheckpointLLM(log.path))
    try:
        with pytest.raises(SessionLogReplayError, match="committed"):
            _ = [event async for event in agent.run_events(options=options)]
        if select_skill:
            agent.skill_runtime.select(["review"])
        new_input = "Stop the original task and explain the results first."
        if still_unavailable:
            durable_before = log.path.read_bytes()
            with pytest.raises(SessionLogReplayError, match="refusing to continue"):
                agent.add_user_message(new_input)
            assert log.path.read_bytes() == durable_before
            assert all(message.content != new_input for message in agent.messages)
        store.after_replace = False
        agent.add_user_message(new_input)
        _ = [event async for event in agent.run_events(options=options)]
        for messages in (llm.normal_messages, log.replay().messages):
            assert sum(message.content == new_input for message in messages) == 1
            assert any("durable compacted history" in str(message.content) for message in messages)
            _assert_old_history_is_archived(messages)
        if select_skill:
            assert any("EXACT-REVIEW-METHOD" in str(message.content)
                       for message in llm.normal_messages)
    finally:
        log.close()


@pytest.mark.asyncio
async def test_compaction_without_native_replay_keeps_in_memory_surface(tmp_path):
    """SessionStorePort compatibility: a third-party Store that only implements
    the minimal contract (no native ``replay``) must still compact. The kernel
    keeps the validated post-compaction in-memory surface instead of requiring
    replay() (docs/design/skill-engine.md §6)."""
    root = tmp_path / "sessions"
    log = SessionLog.create(root, session_id="no-replay-store", cwd=tmp_path)
    store = _NoReplayStore(log)
    assert getattr(store, "replay", None) is None
    llm = _PostCompactionLLM(log.path)
    summary_llm = _SummaryCheckpointLLM(log.path)
    agent = Agent(
        llm_client=llm,
        system_prompt="system",
        tools=[],
        workspace_dir=str(tmp_path),
        token_limit=8_000,
        deferred_mcp_loading_enabled=False,
        session_log=store,
    )
    for index in range(24):
        role = "user" if index % 2 == 0 else "assistant"
        agent.messages.append(Message(role=role, content=f"old-{index}:" + "x" * 200))
    agent.messages[-1].usage = TokenUsage(prompt_tokens=8000, total_tokens=8000)
    agent.add_user_message("latest request")

    events = [event async for event in agent.run_events(
        options=replace(agent.default_run_options(), summary_llm=summary_llm)
    )]

    # Compaction ran and did not raise SessionLogReplayError.
    assert any(isinstance(event, SummarizationEvent) for event in events)
    assert any(isinstance(event, DoneEvent) for event in events)
    # The live surface came from the in-memory post-compaction messages: it
    # carries the summary and archived originals without replay().
    assert any(
        "durable compacted history" in str(message.content)
        for message in agent.messages
    )
    _assert_old_history_is_archived(agent.messages)
    # The legacy writer serializes the whole surface. Its retained rows must
    # not resurrect measurements from the previous prefix on reopen.
    before_reply = log.replay().messages[:-1]
    assert all(m.usage is None and m.request_only_input_tokens == 0 for m in before_reply)
    assert sum(m.content.startswith("old-23:") for _, m, _ in log.history_messages()) == 1
    assert any(
        "durable compacted history" in str(message.content)
        for message in log.replay().messages
    )
    log.close()


@pytest.mark.asyncio
async def test_agent_restores_goal_plan_and_todos_from_session_log(tmp_path):
    root = tmp_path / "sessions"
    log = SessionLog.create(root, session_id="domain-restore", cwd=tmp_path)
    todo_store = TodoStore()
    agent = Agent(
        llm_client=_ToolCallingLLM(),
        system_prompt="system",
        tools=[
            TodoWriteTool(todo_store),
            TodoReadTool(todo_store),
        ],
        workspace_dir=str(tmp_path),
        deferred_mcp_loading_enabled=False,
        session_log=log,
    )
    agent.set_goal("persist state")
    # A historical event must remain readable without registering its retired tools.
    log.append("plan/write", {"plan": {"title": "Durable plan"}})
    todo_result = await agent.tools["todo_write"].invoke(
        {
            "action": "create",
            "todos": [
                {
                    "task": "Implement",
                    "status": "in_progress",
                }
            ],
        }
    )
    assert todo_result.success
    log.close()

    restored_log = SessionLog.open(
        root,
        session_id="domain-restore",
        cwd=tmp_path,
    )
    restored_todo_store = TodoStore()
    restored_agent = Agent(
        llm_client=_ToolCallingLLM(),
        system_prompt="system",
        tools=[
            TodoWriteTool(restored_todo_store),
            TodoReadTool(restored_todo_store),
        ],
        workspace_dir=str(tmp_path),
        deferred_mcp_loading_enabled=False,
        session_log=restored_log,
    )

    assert restored_agent.goal is not None
    assert restored_agent.goal.objective == "persist state"
    assert restored_log.replay().plan["title"] == "Durable plan"
    assert restored_todo_store.list()[0]["task"] == "Implement"
    restored_log.close()


class _TodoCallingLLM:
    model = "test-model"
    max_output_tokens = 1024

    def __init__(self) -> None:
        self.calls = 0

    async def generate_stream(self, **_kwargs):
        self.calls += 1
        if self.calls == 1:
            yield StreamEvent(
                type="finish",
                finish_reason="tool",
                tool_calls=[
                    ToolCall(
                        id="todo-call",
                        type="function",
                        function=FunctionCall(
                            name="todo_write",
                            arguments={"action": "create", "todos": [{"task": "Must persist", "status": "pending"}]},
                        ),
                    )
                ],
            )
            return
        yield StreamEvent(type="text", delta="must not run")
        yield StreamEvent(type="finish", finish_reason="stop")


@pytest.mark.asyncio
async def test_state_persistence_failure_aborts_before_next_provider_call(
    tmp_path,
    monkeypatch,
):
    root = tmp_path / "sessions"
    log = SessionLog.create(root, session_id="state-flush-failure", cwd=tmp_path)
    llm = _TodoCallingLLM()
    store = TodoStore()
    agent = Agent(
        llm_client=llm,
        system_prompt="system",
        tools=[TodoWriteTool(store), TodoReadTool(store)],
        tool_interface_version=2,
        workspace_dir=str(tmp_path),
        deferred_mcp_loading_enabled=False,
        session_log=log,
    )
    agent.add_user_message("track a task")
    original_flush = log.flush

    def fail_todo_flush():
        if log.events[-1]["type"] == "todo/write":
            log._failed = True
            raise SessionLogDurabilityError("disk full")
        original_flush()

    monkeypatch.setattr(log, "flush", fail_todo_flush)

    with pytest.raises(SessionLogDurabilityError, match="disk full"):
        _ = [event async for event in agent.run_events()]

    assert llm.calls == 1
    assert not store.list()
    log.close()


@pytest.mark.parametrize("current_prompt", ["trusted skill prompt", "updated skill prompt"])
async def test_active_skill_restores_current_content_as_reference_after_upgrade(tmp_path, current_prompt):
    root = tmp_path / "sessions"
    log = SessionLog.create(root, session_id="skill-restore", cwd=tmp_path)
    # A legacy log restores skill references through its transient request overlay.
    agent = Agent(
        tool_interface_version=1,
        llm_client=_ToolCallingLLM(),
        system_prompt="system",
        tools=[],
        workspace_dir=str(tmp_path),
        deferred_mcp_loading_enabled=False,
        session_log=log,
    )
    agent.activate_skill_instructions("review", "trusted skill prompt")
    persisted = log.replay().skills
    log.close()

    assert persisted[0]["name"] == "review"
    restored_log = SessionLog.open(
        root,
        session_id="skill-restore",
        cwd=tmp_path,
    )
    llm = _ReferenceCapturingLLM()
    restored = Agent(
        llm_client=llm,
        system_prompt="system",
        tools=[],
        workspace_dir=str(tmp_path),
        deferred_mcp_loading_enabled=False,
        session_log=restored_log,
    )
    before_restore = restored_log.path.read_bytes()
    restored.restore_active_skill_instructions(
        [
            (
                "review",
                current_prompt,
                persisted[0]["sha256"],
                persisted[0]["loadOrder"],
            )
        ]
    )

    current_hash = sha256(current_prompt.encode()).hexdigest()
    assert current_prompt not in restored.system_prompt
    assert restored.skill_runtime.state.reads["review"].revision == current_hash
    assert restored_log.path.read_bytes() == before_restore
    before = restored_log.path.read_bytes()
    before_state = restored.skill_runtime.log_records()
    before_sequence = restored.skill_runtime.state.sequence
    restored.activate_skill_instructions("review", current_prompt)
    assert restored_log.path.read_bytes() == before
    assert restored.skill_runtime.log_records() == before_state
    assert restored.skill_runtime.state.sequence == before_sequence

    restored.activate_skill_instructions("another-skill", "another prompt")
    persisted_current = restored_log.replay().skills[0]
    assert persisted_current["name"] == "review"
    assert persisted_current["sha256"] == current_hash
    assert persisted_current["loadOrder"] == persisted[0]["loadOrder"]
    restored.add_user_message("continue review")
    await restored.run()
    assert current_prompt not in llm.requests[0][0].content
    assert current_prompt in str(llm.requests[0][-1].content)
    if current_prompt != "trusted skill prompt":
        assert persisted[0]["sha256"] in str(llm.requests[0][-1].content)
        assert current_hash in str(llm.requests[0][-1].content)
        assert "historical" in str(llm.requests[0][-1].content)
    user_turns = [
        message.content for message in restored.messages
        if message.role == "user" and message.source != "runtime"
    ]
    assert user_turns[-1] == "continue review"
    durable_skill_messages = [
        str(message.content) for message in restored.messages
        if message.role == "user" and message.source == "runtime"
    ]
    assert durable_skill_messages
    assert any("another prompt" in body for body in durable_skill_messages)
    assert all(current_prompt not in body for body in durable_skill_messages)
    restored_log.close()


@pytest.mark.parametrize("legacy_record", [False, True])
def test_agent_constructor_restores_loader_skill_without_appending_load_events(tmp_path, legacy_record):
    loader = _make_reference_loader(tmp_path)
    root = tmp_path / "sessions"
    log = SessionLog.create(root, session_id="loader-restore", cwd=tmp_path)
    original = Agent(llm_client=_ReferenceCapturingLLM(), system_prompt="system",
                     tools=[GetSkillTool(loader)], workspace_dir=str(tmp_path), session_log=log)
    assert original.skill_runtime.read("review").success
    persisted = log.replay().skills
    if legacy_record:
        persisted = [{key: record[key] for key in ("name", "sha256", "loadOrder")} for record in persisted]
        log.append("skill/change", {"skills": persisted})
        log.flush()
    log.close()
    restored_log = SessionLog.open(root, session_id="loader-restore", cwd=tmp_path)
    before = restored_log.path.read_bytes()

    restored = Agent(llm_client=_ReferenceCapturingLLM(), system_prompt="system",
                     tools=[GetSkillTool(loader)], workspace_dir=str(tmp_path), session_log=restored_log)

    record = restored.skill_runtime.state.reads["review"]
    assert record.revision == persisted[0]["sha256"]
    assert record.source == persisted[0].get("source", "builtin") == "builtin"
    assert record.path == str(loader.get_skill("review").skill_path)
    assert record.prompt == loader.get_skill("review").to_prompt()
    assert record.reason == "restored"
    assert "EXACT-REVIEW-METHOD" not in restored.system_prompt
    assert restored_log.path.read_bytes() == before
    assert restored_log.replay().skills == persisted
    restored_log.close()


@pytest.mark.parametrize("legacy_record", [False, True])
@pytest.mark.parametrize("change", ["hash", "source"])
async def test_agent_restore_uses_current_skill_and_reports_known_changes_without_rewriting_log(
    tmp_path, change, legacy_record,
):
    loader = _make_reference_loader(tmp_path)
    log = SessionLog.create(tmp_path / "sessions", session_id="changed-skill", cwd=tmp_path)
    original = Agent(llm_client=_ReferenceCapturingLLM(), system_prompt="system",
                     tools=[GetSkillTool(loader)], workspace_dir=str(tmp_path), session_log=log)
    assert original.skill_runtime.read("review").success
    original_records = log.replay().skills
    if legacy_record:
        original_records = [{key: record[key] for key in ("name", "sha256", "loadOrder")}
                            for record in original_records]
        log.append("skill/change", {"skills": original_records})
    log.flush()
    before = log.path.read_bytes()
    if change == "hash":
        path = tmp_path / "skills" / "review" / "SKILL.md"
        path.write_text(path.read_text().replace("EXACT-REVIEW-METHOD", "CHANGED-METHOD"))
    changed_loader = SkillLoader(sources=[(tmp_path / "skills", "user" if change == "source" else "builtin")])
    changed_loader.discover_skills()
    if change == "source":
        # A source label can change while path and rendered body hash stay equal.
        assert sha256(changed_loader.get_skill("review").to_prompt().encode()).hexdigest() == original_records[0]["sha256"]

    llm = _ReferenceCapturingLLM()
    restored = Agent(llm_client=llm, system_prompt="system", tools=[GetSkillTool(changed_loader)],
                     workspace_dir=str(tmp_path), session_log=log)

    assert log.path.read_bytes() == before
    assert log.replay().skills == original_records
    current = changed_loader.get_skill("review")
    current_hash = sha256(current.to_prompt().encode()).hexdigest()
    record = restored.skill_runtime.state.reads["review"]
    assert record.prompt == current.to_prompt()
    assert record.revision == current_hash
    assert record.source == current.source
    assert record.order == original_records[0]["loadOrder"]
    if change == "hash" or not legacy_record:
        assert record.delivered_ranges == ()
        assert not record.delivered_complete

    before_state = restored.skill_runtime.log_records()
    before_sequence = restored.skill_runtime.state.sequence
    restored.activate_skill_instructions("review", current.to_prompt())
    assert log.path.read_bytes() == before
    assert restored.skill_runtime.log_records() == before_state
    assert restored.skill_runtime.state.sequence == before_sequence
    restored.add_user_message("continue review")
    await restored.run()
    reference = "\n".join(str(message.content) for message in llm.requests[0]
                          if message.role == "user" and message.source == "runtime")
    assert current.to_prompt() in reference
    assert current.to_prompt() not in llm.requests[0][0].content
    if change == "hash" or not legacy_record:
        assert original_records[0]["sha256"] in reference
        assert current_hash in reference
        assert "historical" in reference
    if change == "hash":
        assert "EXACT-REVIEW-METHOD" not in reference
    elif not legacy_record:
        assert "builtin" in reference and "user" in reference
    assert log.replay().skills[0]["sha256"] == current_hash
    assert log.replay().skills[0]["source"] == current.source
    log.close()


async def test_restored_loader_skill_can_be_rediscovered_in_first_real_request(tmp_path):
    loader = _make_reference_loader(tmp_path)
    log = SessionLog.create(tmp_path / "sessions", session_id="rediscover", cwd=tmp_path)
    original = Agent(llm_client=_ReferenceCapturingLLM(), system_prompt="system",
                     tools=[GetSkillTool(loader)], workspace_dir=str(tmp_path), session_log=log)
    assert original.skill_runtime.read("review").success
    llm = _ReferenceCapturingLLM()
    restored = Agent(llm_client=llm, system_prompt="system", tools=[GetSkillTool(loader)],
                     workspace_dir=str(tmp_path), session_log=log)
    restored.add_user_message("Continue the earlier task")

    await restored.run()

    assert "EXACT-REVIEW-METHOD" not in llm.requests[0][0].content
    assert "review" in str(llm.requests[0])
    assert restored.messages[-4].content == "Continue the earlier task"
    assert restored.messages[-3].source == "runtime" and "tool_catalog" in json.loads(restored.messages[-3].content)
    assert restored.messages[-2].source == "runtime"
    assert "EXACT-REVIEW-METHOD" in restored.messages[-2].content
    log.close()


def test_legacy_restore_api_uses_configured_loader_instead_of_supplied_historical_body(tmp_path):
    loader = _make_reference_loader(tmp_path)
    restored = Agent(llm_client=_ReferenceCapturingLLM(), system_prompt="system",
                     tools=[GetSkillTool(loader)], workspace_dir=str(tmp_path))
    restored.restore_active_skill_instructions([("review", "historical inline text", sha256(b"historical inline text").hexdigest(), 7)])
    record = restored.skill_runtime.state.reads["review"]
    assert record.prompt == loader.get_skill("review").to_prompt()
    assert record.revision == sha256(record.prompt.encode()).hexdigest()
    assert record.source == "builtin"
    assert record.order == 7
    assert not record.delivered_complete


async def test_new_skill_reference_log_is_readable_by_pr1_projection(tmp_path):
    current_root = Path(__file__).resolve().parents[1]
    legacy_sha = "3e83bb3b287e244dd1a2887fd4bc14be2eb19e32"
    configured = os.environ.get("BOX_AGENT_LEGACY_WORKTREE")
    legacy_root = Path(configured) if configured else tmp_path / "legacy-reader"
    if configured:
        actual_sha = subprocess.run(["git", "-C", str(legacy_root), "rev-parse", "HEAD"],
                                    check=True, capture_output=True, text=True).stdout.strip()
        assert actual_sha == legacy_sha
    else:
        # Load the actual old reader and its schema from fixed Git objects.
        # An empty package initializer avoids importing unrelated old Agent
        # code; none of the reader/schema implementation is substituted.
        for path in ("box_agent/session_log.py", "box_agent/schema/__init__.py", "box_agent/schema/schema.py"):
            original = subprocess.run(["git", "-C", str(current_root), "show", f"{legacy_sha}:{path}"],
                                      capture_output=True, timeout=10)
            if original.returncode:
                pytest.skip("Legacy Git objects unavailable; supply BOX_AGENT_LEGACY_WORKTREE for cross-version replay")
            destination = legacy_root / path
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(original.stdout)
        (legacy_root / "box_agent" / "__init__.py").write_text("", encoding="utf-8")
    loader = _make_reference_loader(tmp_path)
    root = tmp_path / "sessions"
    log = SessionLog.create(root, session_id="new-skill-old-reader", cwd=tmp_path)
    # The PR1 reader predates the stable tools/contract event.
    agent = Agent(llm_client=_ReferenceCapturingLLM(), system_prompt="system", tool_interface_version=1,
                  tools=[GetSkillTool(loader)], workspace_dir=str(tmp_path), session_log=log)
    agent.skill_runtime.select(["review"])
    agent.add_user_message("Review this input")
    await agent.run()
    expected = log.replay()
    # Explicit selections are durable runtime messages now.  They are replayable
    # by the old reader through the normal user-message surface and no longer
    # require the legacy request/context skillReferences side channel.
    assert not any(
        event["type"] == "request/context" and "skillReferences" in event["data"]
        for event in log.events
    )
    before = log.path.read_bytes()
    log.close()
    script = """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from box_agent.session_log import SessionLog
log = SessionLog.open(Path(sys.argv[2]), session_id=sys.argv[3], cwd=Path(sys.argv[4]))
projection = log.replay()
print(json.dumps({"skills": projection.skills, "messages": [[m.role, m.content] for m in projection.messages]}))
log.close()
"""
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", script, str(legacy_root), str(root), "new-skill-old-reader", str(tmp_path)],
        cwd=tmp_path, capture_output=True, text=True, timeout=20, check=True,
    )
    replayed = json.loads(result.stdout)
    assert replayed["skills"] == expected.skills
    assert replayed["messages"] == [[message.role, message.content] for message in expected.messages]
    assert log.path.read_bytes() == before


@pytest.mark.parametrize("failure", ["append", "flush"])
def test_clear_history_keeps_live_messages_when_reset_commit_fails(tmp_path, monkeypatch, failure):
    from box_agent.agent import Agent
    from box_agent.schema import Message

    log = SessionLog.create(tmp_path / "sessions", session_id="reset-failure", cwd=tmp_path)
    agent = Agent(llm_client=object(), system_prompt="system", tools=[], session_log=log,
                  workspace_dir=str(tmp_path), deferred_mcp_loading_enabled=False)
    agent.messages.append(Message(role="user", content="keep this history"))
    original = [message.model_copy(deep=True) for message in agent.messages]

    def fail(*args, **kwargs):
        log._failed = True
        raise OSError("reset write failed")

    with monkeypatch.context() as patch:
        patch.setattr(log, failure, fail)
        with pytest.raises(OSError, match="reset write failed"):
            agent.clear_history()
    assert agent.messages == original
    log.close()
