"""Tests for in-stream message injection (inject_queue)."""

import asyncio

import pytest

from box_agent.acp.message_display import MessageDisplay
from box_agent.core import run_agent_loop
from box_agent.events import (
    ContentEvent,
    DoneEvent,
    InjectedMessageEvent,
    LLMOutputEvent,
    StepEnd,
    StepStart,
    StopReason,
    ToolCallResult,
    ToolCallStart,
)
from box_agent.injections import InjectionManager
from box_agent.loop_guards import format_injected_message
from box_agent.schema import FunctionCall, LLMResponse, Message, StreamEvent, TokenUsage, ToolCall
from box_agent.tools.base import Tool, ToolResult
from box_agent.tools.completion_checks import CompletionIssue
from box_agent.tools.file_tools import WriteTool, _WriteCompletionCheck


# ── Helpers ─────────────────────────────────────────────────────


class MockLLM:
    """Deterministic LLM that yields pre-configured responses in order."""

    def __init__(self, responses: list[LLMResponse]):
        self._responses = list(responses)
        self._idx = 0

    async def generate_stream(self, messages, tools=None, **_):
        resp = self._responses[self._idx]
        self._idx += 1
        if resp.thinking:
            yield StreamEvent(type="thinking", delta=resp.thinking)
        if resp.content:
            yield StreamEvent(type="text", delta=resp.content)
        yield StreamEvent(
            type="finish",
            finish_reason=resp.finish_reason,
            usage=resp.usage,
            tool_calls=resp.tool_calls,
        )


class EchoTool(Tool):
    @property
    def name(self):
        return "echo"

    @property
    def description(self):
        return "Echoes text back"

    @property
    def parameters(self):
        return {"type": "object", "properties": {"text": {"type": "string"}}}

    async def execute(self, text: str = ""):
        return ToolResult(success=True, content=f"echo:{text}")


async def collect(gen) -> list:
    return [ev async for ev in gen]


def _msgs():
    return [
        Message(role="system", content="sys"),
        Message(role="user", content="hi"),
    ]


# ── Tests ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_inject_at_step_boundary():
    """Injected message is drained at step boundary as guidance for the active task."""
    queue: asyncio.Queue[str] = asyncio.Queue()
    msgs = _msgs()

    # Step 1: tool call, step 2: final response
    llm = MockLLM([
        LLMResponse(
            content="calling tool",
            tool_calls=[ToolCall(id="t1", type="function", function=FunctionCall(name="echo", arguments={"text": "a"}))],
            finish_reason="tool",
        ),
        LLMResponse(content="done", finish_reason="stop"),
    ])

    # Pre-load injection so it's ready when step 2 starts
    await queue.put("extra context here")

    events = await collect(
        run_agent_loop(llm=llm, messages=msgs, tools={"echo": EchoTool()}, max_steps=5, inject_queue=queue)
    )

    # InjectedMessageEvent should appear in events
    injected = [e for e in events if isinstance(e, InjectedMessageEvent)]
    assert len(injected) == 1
    assert injected[0].content == "extra context here"
    assert injected[0].user_visible is True

    # The injected message should be in the message history
    user_msgs = [m for m in msgs if m.role == "user"]
    injected_msg = next(m for m in user_msgs if "extra context" in m.content)
    assert injected_msg.content != "extra context here"
    assert "mid-turn guidance" in injected_msg.content
    assert "not as a new standalone task" in injected_msg.content
    assert "then continue the original task" in injected_msg.content
    assert injected_msg.source == "user"
    assert "The user sent" in injected_msg.content


@pytest.mark.asyncio
async def test_hidden_runtime_injection_updates_context_without_user_message():
    """Internal runtime state reaches the model but is not rendered as user input."""
    queue: asyncio.Queue[dict] = asyncio.Queue()
    msgs = _msgs()
    await queue.put(
        {
            "id": "mcp-runtime-1",
            "content": "MCP server is connected",
            "user_visible": False,
            "source": "runtime",
        }
    )
    llm = MockLLM([LLMResponse(content="ready", finish_reason="stop")])

    events = await collect(
        run_agent_loop(llm=llm, messages=msgs, tools={}, max_steps=5, inject_queue=queue)
    )

    injected = [e for e in events if isinstance(e, InjectedMessageEvent)]
    assert len(injected) == 1
    assert injected[0].injection_id == "mcp-runtime-1"
    assert injected[0].user_visible is False
    runtime_message = next(
        message for message in msgs if "MCP server is connected" in message.content
    )
    assert "authoritative runtime context" in runtime_message.content
    assert "Mid-turn user message" not in runtime_message.content
    assert runtime_message.source == "runtime"


@pytest.mark.asyncio
@pytest.mark.parametrize("max_steps,reserve,expected_step", [
    (12, 10, 3), (300, 10, 291), (10, 10, None), (12, 0, None),
])
async def test_budget_feedback_reaches_model_as_runtime_at_existing_threshold(
    max_steps, reserve, expected_step,
):
    from box_agent.config import ToolLimitsConfig
    from box_agent.kernel.loop import _latest_user_text

    calls = []
    final_step = expected_step or 2

    class CapturingLLM:
        async def generate_stream(self, messages, **kwargs):
            calls.append([message.model_copy(deep=True) for message in messages])
            if len(calls) == final_step:
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="finish", finish_reason="stop")
            else:
                yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[
                    ToolCall(id=f"echo-{len(calls)}", type="function", function=FunctionCall(
                        name="echo", arguments={"text": "progress"},
                    )),
                ])

    msgs = _msgs()
    events = await collect(run_agent_loop(
        llm=CapturingLLM(), messages=msgs, tools={"echo": EchoTool()}, max_steps=max_steps,
        tool_limits=ToolLimitsConfig(general={"wrapup_remaining_steps": reserve}),
    ))
    nudges = [event for event in events if isinstance(event, InjectedMessageEvent)
              and "步数预算即将用尽" in event.content]
    assert _latest_user_text(msgs) == "hi"
    if expected_step is None:
        assert not nudges
        return
    assert len(nudges) == 1
    assert nudges[0].user_visible is False
    assert not any("步数预算即将用尽" in str(message.content)
                   for request in calls[:-1] for message in request)
    feedback = next(message for message in calls[-1]
                    if "步数预算即将用尽" in str(message.content))
    assert feedback.role == "user"
    assert feedback.source == "runtime"
    assert "Runtime state update:" in feedback.content
    assert "The user sent" not in feedback.content
    assert feedback.content.endswith(nudges[0].content)


@pytest.mark.asyncio
async def test_mixed_queue_preserves_order_and_latest_user_request_before_model_call():
    from box_agent.kernel.loop import _latest_user_text

    queue = asyncio.Queue()
    queue.put_nowait({"id": "user-1", "content": "Make it ten pages"})
    queue.put_nowait({"id": "runtime-1", "content": "Tool catalog ready",
                      "source": "runtime", "user_visible": False})
    captured = []

    class CapturingLLM(MockLLM):
        async def generate_stream(self, messages, **kwargs):
            captured.extend(message.model_copy(deep=True) for message in messages)
            async for event in super().generate_stream(messages, **kwargs):
                yield event

    events = await collect(run_agent_loop(
        llm=CapturingLLM([LLMResponse(content="done", finish_reason="stop")]),
        messages=_msgs(), tools={}, max_steps=5, inject_queue=queue,
    ))
    user_message, runtime_message = captured[-2:]
    assert user_message.source == "user"
    assert runtime_message.source == "runtime"
    assert user_message.content.endswith("Make it ten pages")
    assert runtime_message.content.endswith("Tool catalog ready")
    assert _latest_user_text(captured) == user_message.content
    injected = [event for event in events if isinstance(event, InjectedMessageEvent)]
    assert [(event.injection_id, event.user_visible) for event in injected] == [
        ("user-1", True), ("runtime-1", False),
    ]
    step = next(index for index, event in enumerate(events) if isinstance(event, StepStart))
    assert all(events.index(event) < step for event in injected)
    assert queue.empty()


@pytest.mark.asyncio
async def test_no_tool_calls_continues_with_injection():
    """When LLM wants to stop but inject queue has content, loop continues."""
    queue: asyncio.Queue[str] = asyncio.Queue()
    msgs = _msgs()

    class InjectDuringStreamLLM:
        """LLM that injects a message into the queue during its first streaming response."""

        def __init__(self, responses, inject_queue):
            self._responses = list(responses)
            self._idx = 0
            self._queue = inject_queue

        async def generate_stream(self, messages, tools=None, **_):
            resp = self._responses[self._idx]
            self._idx += 1
            if resp.content:
                yield StreamEvent(type="text", delta=resp.content)
            # Inject after first response streaming (simulates user typing during LLM output)
            if self._idx == 1:
                await self._queue.put("follow-up question")
            yield StreamEvent(
                type="finish",
                finish_reason=resp.finish_reason,
                usage=resp.usage,
                tool_calls=resp.tool_calls,
            )

    llm = InjectDuringStreamLLM(
        [
            LLMResponse(content="first reply", finish_reason="stop"),
            LLMResponse(content="after injection", finish_reason="stop"),
        ],
        queue,
    )

    events = await collect(
        run_agent_loop(llm=llm, messages=msgs, tools={}, max_steps=5, inject_queue=queue)
    )

    # With streaming, check DoneEvent for final content
    done = [e for e in events if isinstance(e, DoneEvent)]
    assert len(done) == 1
    assert done[0].final_content == "after injection"
    follow_up = next(m.content for m in msgs if "follow-up question" in (m.content or ""))
    assert follow_up == "follow-up question"

    # Should have had 2 steps (first ended with continue, second is final)
    steps = [e for e in events if isinstance(e, StepStart)]
    assert len(steps) == 2


@pytest.mark.asyncio
async def test_supplements_queued_after_stop_request_only_new_content():
    queue = asyncio.Queue()
    msgs = _msgs()
    llm = MockLLM([
        LLMResponse(content="First answer", finish_reason="stop"),
        LLMResponse(content="Follow-up answers", finish_reason="stop"),
    ])
    async for event in run_agent_loop(llm=llm, messages=msgs, tools={}, max_steps=5, inject_queue=queue):
        if isinstance(event, LLMOutputEvent) and event.step == 1:
            await queue.put("Question two")
            await queue.put("Question three")

    supplements = [m.content for m in msgs if m.role == "user" and "Question " in m.content]
    assert supplements == ["Question two", "Question three"]


@pytest.mark.asyncio
@pytest.mark.parametrize("arrival", ["before", "during", "after"])
@pytest.mark.parametrize("committed", [False, True])
async def test_follow_up_preserves_reply_and_rechecks_writes_at_closeout(tmp_path, monkeypatch, arrival, committed):
    from box_agent.tools.completion_checks import CompletionContext

    queue = InjectionManager()
    tool = WriteTool(str(tmp_path))
    checks = []
    original = _WriteCompletionCheck.check

    async def check(self):
        issue = await original(self)
        if arrival == "during" and not checks:
            queue.submit("Next question")
        checks.append(issue.code if issue else None)
        return issue

    monkeypatch.setattr(_WriteCompletionCheck, "check", check)
    record = CompletionContext.arecord

    async def after_check(self, kind, data):
        await record(self, kind, data)
        if arrival == "after" and kind == "completion.check" and len(checks) == 1:
            queue.submit("Next question")

    monkeypatch.setattr(CompletionContext, "arecord", after_check)

    def write(index, final):
        return LLMResponse(content="", finish_reason="tool_calls", tool_calls=[ToolCall(
            id=f"write{index}", type="function",
            function=FunctionCall(name="write_file", arguments={
                "path": "report.txt", "content": "part", "chunk_index": index, "final": final,
            }),
        )])

    responses = [write(0, committed), LLMResponse(content="First answer.", finish_reason="stop")]
    if not committed:
        # The follow-up itself leaves the file open. Only the final check
        # should ask the model to finish writing it.
        responses.extend([LLMResponse(content="Draft.", finish_reason="stop"), write(1, True)])
    llm = MockLLM([*responses, LLMResponse(content="Done.", finish_reason="stop")])
    messages, display, answers, injections = _msgs(), MessageDisplay(), [], []
    async for event in run_agent_loop(
        llm=llm, messages=messages, tools={tool.name: tool}, max_steps=6,
        workspace_dir=str(tmp_path), inject_queue=queue,
    ):
        meta = display.observe(event)
        if isinstance(event, InjectedMessageEvent):
            injections.append(event.kind)
        if isinstance(event, LLMOutputEvent) and event.content:
            answers.append(meta["messageId"])
            if arrival == "before" and event.step == 2:
                queue.submit("Next question")
    initial = [] if arrival == "before" else [None if committed else "WRITE_FILE_UNCOMMITTED"]
    assert checks == initial + ([None] if committed else ["WRITE_FILE_UNCOMMITTED", None])
    assert (tmp_path / "report.txt").read_text() == ("part" if committed else "partpart")
    assert injections == (["user_supplement"] if committed else ["user_supplement", "task_continuation"])
    assert [m.content for m in messages if m.role == "user"][1] == "Next question"
    assert len(answers) == (2 if committed else 3)
    assert display.receipt(completed=True, duration_ms=1)["finalMessageIds"] == [answers[0], answers[-1]]


@pytest.mark.asyncio
async def test_steering_during_check_defers_remaining_gates_until_next_closeout():
    queue, calls = InjectionManager(), []

    class CheckedTool(EchoTool):
        def __init__(self, label):
            self.label = label

        @property
        def name(self):
            return self.label

        async def create_completion_gate(self, context):
            return self

        async def check(self):
            calls.append(self.name)
            if len(calls) == 1:
                queue.submit("Change the report")
                return CompletionIssue("OBSOLETE", "Old requirements", repairable=False)

    llm = MockLLM([LLMResponse(content="Old.", finish_reason="stop"),
                   LLMResponse(content="New.", finish_reason="stop")])
    events = await collect(run_agent_loop(
        llm=llm, messages=_msgs(), tools={name: CheckedTool(name) for name in ("first", "second")},
        max_steps=4, inject_queue=queue,
    ))
    assert calls == ["first", "first", "second"]
    assert [(e.kind, e.after_answer) for e in events if isinstance(e, InjectedMessageEvent)] == [
        ("user_supplement", True),
    ]
    assert events[-1] == DoneEvent(stop_reason=StopReason.END_TURN, final_content="New.")


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_queued_user_input_takes_priority_over_optional_continuation(enabled):
    queue = InjectionManager()
    messages, display, answers = _msgs(), MessageDisplay(), []
    llm = MockLLM([
        LLMResponse(content="The first part contains all the figures and the last part depends on",
                    finish_reason="stop", usage=TokenUsage(completion_tokens=100)),
        LLMResponse(content="Complete answer.", finish_reason="stop"),
    ])
    async for event in run_agent_loop(
        llm=llm, messages=messages, tools={}, max_steps=4, inject_queue=queue,
        truncation_continuation_enabled=enabled,
    ):
        meta = display.observe(event)
        if isinstance(event, LLMOutputEvent):
            answers.append(meta["messageId"])
            if event.step == 1:
                queue.submit("Next question")
        if isinstance(event, InjectedMessageEvent):
            assert event.kind == "user_supplement" and event.after_answer is not enabled
    assert llm._idx == 2
    expected = format_injected_message("Next question") if enabled else "Next question"
    assert [m.content for m in messages if m.role == "user"][-1] == expected
    assert display.receipt(completed=True, duration_ms=1)["finalMessageIds"] == (
        answers[1:] if enabled else answers
    )


@pytest.mark.asyncio
async def test_empty_queue_no_effect():
    """Empty inject queue does not change behavior (backward compat)."""
    queue: asyncio.Queue[str] = asyncio.Queue()
    msgs = _msgs()

    llm = MockLLM([LLMResponse(content="hello", finish_reason="stop")])
    events = await collect(
        run_agent_loop(llm=llm, messages=msgs, tools={}, max_steps=5, inject_queue=queue)
    )

    done = [e for e in events if isinstance(e, DoneEvent)]
    assert len(done) == 1
    assert done[0].stop_reason == StopReason.END_TURN
    assert done[0].final_content == "hello"

    # No injection events
    injected = [e for e in events if isinstance(e, InjectedMessageEvent)]
    assert len(injected) == 0


@pytest.mark.asyncio
async def test_none_queue_no_effect():
    """inject_queue=None (default) works the same as before."""
    msgs = _msgs()
    llm = MockLLM([LLMResponse(content="hello", finish_reason="stop")])
    events = await collect(
        run_agent_loop(llm=llm, messages=msgs, tools={}, max_steps=5, inject_queue=None)
    )

    done = [e for e in events if isinstance(e, DoneEvent)]
    assert len(done) == 1
    assert done[0].stop_reason == StopReason.END_TURN


@pytest.mark.asyncio
async def test_multiple_injections_drain_in_order():
    """Multiple queued messages are drained FIFO at step boundary."""
    queue: asyncio.Queue[str] = asyncio.Queue()
    msgs = _msgs()

    llm = MockLLM([
        LLMResponse(
            content="calling tool",
            tool_calls=[ToolCall(id="t1", type="function", function=FunctionCall(name="echo", arguments={"text": "x"}))],
            finish_reason="tool",
        ),
        LLMResponse(content="done", finish_reason="stop"),
    ])

    # Queue multiple messages
    await queue.put("first injection")
    await queue.put("second injection")
    await queue.put("third injection")

    events = await collect(
        run_agent_loop(llm=llm, messages=msgs, tools={"echo": EchoTool()}, max_steps=5, inject_queue=queue)
    )

    injected = [e for e in events if isinstance(e, InjectedMessageEvent)]
    assert len(injected) == 3
    assert injected[0].content == "first injection"
    assert injected[1].content == "second injection"
    assert injected[2].content == "third injection"


@pytest.mark.asyncio
async def test_inject_during_tool_execution():
    """Injection queued during tool execution is picked up at next step boundary."""
    queue: asyncio.Queue[str] = asyncio.Queue()
    msgs = _msgs()

    class SlowEchoTool(Tool):
        @property
        def name(self):
            return "echo"

        @property
        def description(self):
            return "Slow echo"

        @property
        def parameters(self):
            return {"type": "object", "properties": {"text": {"type": "string"}}}

        async def execute(self, text: str = ""):
            # Simulate injection arriving during tool execution
            await queue.put("injected during tool")
            return ToolResult(success=True, content=f"echo:{text}")

    llm = MockLLM([
        LLMResponse(
            content="",
            tool_calls=[ToolCall(id="t1", type="function", function=FunctionCall(name="echo", arguments={"text": "go"}))],
            finish_reason="tool",
        ),
        LLMResponse(content="final", finish_reason="stop"),
    ])

    events = await collect(
        run_agent_loop(llm=llm, messages=msgs, tools={"echo": SlowEchoTool()}, max_steps=5, inject_queue=queue)
    )

    injected = [e for e in events if isinstance(e, InjectedMessageEvent)]
    assert len(injected) == 1
    assert injected[0].content == "injected during tool"
    follow_up = next(m.content for m in msgs if "injected during tool" in (m.content or ""))
    assert "then continue the original task" in follow_up
