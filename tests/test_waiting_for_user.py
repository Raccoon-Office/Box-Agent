"""Observable turn-boundary behavior for trusted interactive tools."""

from __future__ import annotations

import asyncio
from contextlib import closing
from pathlib import Path

import pytest

from box_agent.agent import Agent, should_continue_goal_autopilot
from box_agent.events import DoneEvent, StopReason, ToolCallResult
from box_agent.hooks import BaseHook
from box_agent.runtime import run_agent_loop
from box_agent.schema import FunctionCall, LLMResponse, Message, StreamEvent, ToolCall
from box_agent.session_log import SessionLog
from box_agent.tools.base import Tool, ToolResult
from box_agent.tools.request_user_decision_tool import RequestUserDecisionTool
from box_agent.tools.request_user_input_tool import RequestUserInputTool


class _SequenceLLM:
    model = "test-model"
    max_output_tokens = 1_024

    def __init__(self, responses: list[LLMResponse]) -> None:
        self._responses = responses
        self.calls = 0

    async def generate_stream(self, **_kwargs):
        response = self._responses[self.calls]
        self.calls += 1
        if response.content:
            yield StreamEvent(type="text", delta=response.content)
        yield StreamEvent(
            type="finish",
            finish_reason=response.finish_reason,
            tool_calls=response.tool_calls,
        )


class _RecordingTool(Tool):
    parallel_safe = True

    def __init__(self, name: str) -> None:
        self._name = name
        self.calls = 0

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return "Record an observable test side effect."

    @property
    def parameters(self) -> dict:
        return {"type": "object", "properties": {}, "additionalProperties": False}

    async def execute(self) -> ToolResult:
        self.calls += 1
        return ToolResult(success=True, content=f"{self.name} executed")


class _DoneHook(BaseHook):
    def __init__(self) -> None:
        self.reasons: list[StopReason] = []

    async def on_done(self, *, stop_reason, final_content):
        self.reasons.append(stop_reason)


def _read_pair() -> tuple[_RecordingTool, _RecordingTool, list[str]]:
    """Force the second reader to finish first, without relying on timing."""
    second_done = asyncio.Event()
    finished: list[str] = []

    class Reader(_RecordingTool):
        async def execute(self) -> ToolResult:
            if self.name == "first":
                await asyncio.wait_for(second_done.wait(), 2)
            else:
                second_done.set()
            finished.append(self.name)
            return await super().execute()

    return Reader("first"), Reader("second"), finished


def _call(call_id: str, name: str, arguments: dict | None = None) -> ToolCall:
    return ToolCall(
        id=call_id,
        type="function",
        function=FunctionCall(name=name, arguments=arguments or {}),
    )


def _messages() -> list[Message]:
    return [
        Message(role="system", content="system"),
        Message(role="user", content="do the task"),
    ]


async def _collect(loop) -> list:
    return [event async for event in loop]


@pytest.mark.asyncio
async def test_successful_interactive_tool_skips_only_later_siblings(tmp_path):
    first, second, finished = _read_pair()
    after = _RecordingTool("after")
    write = _RecordingTool("write")
    write.parallel_safe = False
    ask = RequestUserInputTool()
    calls = [
        _call("a", first.name), _call("b", second.name),
        _call("ask", ask.name, {"question": "Which value?", "missing_fields": ["value"]}),
        _call("c", after.name), _call("d", write.name),
        _call("ask-again", ask.name, {"question": "Which file?", "missing_fields": ["file"]}),
    ]
    llm = _SequenceLLM([LLMResponse(content="", finish_reason="tool", tool_calls=calls)])
    results: list[ToolCallResult] = []
    hooks = []
    done = _DoneHook()

    class Before(BaseHook):
        async def on_tool_start(self, *, tool_call_id, **kwargs):
            hooks.append((tool_call_id, [r.tool_call_id for r in results]))

    with closing(SessionLog.create(tmp_path, session_id="ask", cwd=tmp_path)) as log:
        async for event in run_agent_loop(
            llm=llm, messages=_messages(), max_steps=3, hooks=[Before(), done],
            tools={t.name: t for t in (first, second, ask, after, write)},
            session_log=log, session_turn=1,
        ):
            if isinstance(event, ToolCallResult):
                results.append(event)

    assert llm.calls == 1
    assert done.reasons == [StopReason.WAITING_FOR_USER]
    assert finished == ["second", "first"]
    assert hooks == [("a", []), ("b", []), ("ask", ["a", "b"])]
    assert after.calls == write.calls == 0
    assert [r.tool_call_id for r in results] == [call.id for call in calls]
    assert [r.success for r in results] == [True, True, True, False, False, False]
    assert all("interactive tool 'request_user_input'" in (r.error or "") for r in results[3:])
    with closing(SessionLog.open(tmp_path, session_id="ask", cwd=tmp_path)) as log:
        assert [m.tool_call_id for m in log.replay().messages if m.role == "tool"] == [c.id for c in calls]


@pytest.mark.asyncio
async def test_failed_interactive_tool_allows_model_to_continue():
    llm = _SequenceLLM(
        [
            LLMResponse(
                content="",
                finish_reason="tool",
                tool_calls=[
                    _call(
                        "ask-invalid",
                        "request_user_input",
                        {"question": "Need input?", "missing_fields": []},
                    )
                ],
            ),
            LLMResponse(content="I could not request input.", finish_reason="stop"),
        ]
    )

    events = await _collect(
        run_agent_loop(
            llm=llm,
            messages=_messages(),
            tools={"request_user_input": RequestUserInputTool()},
            max_steps=3,
        )
    )

    assert llm.calls == 2
    result = next(event for event in events if isinstance(event, ToolCallResult))
    assert result.success is False
    done = next(event for event in events if isinstance(event, DoneEvent))
    assert done.stop_reason is StopReason.END_TURN


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["waiting", "auto_submitted", "model_decides", "invalid"])
async def test_decision_result_controls_the_next_parallel_group(status):
    first, second, finished = _read_pair()
    waiting = status == "waiting"
    ask = RequestUserDecisionTool(auto_resolve_defaults=not waiting)
    # Even a tool opting into concurrency cannot run peers across a possible turn end.
    ask.parallel_safe = True
    args = dict(
        question="Which layout?", decision_kind="layout",
        options=[{"id": "wide", "label": "Wide"}, {"id": "tall", "label": "Tall"}],
        risk_level="low", reversible=True, preserves_user_intent=True,
    )
    if status != "model_decides":
        args.update(default_option_id="wide", requested_auto_submit_seconds=30)

    class Before(BaseHook):
        async def on_tool_start(self, *, tool_name, arguments, **kwargs):
            if tool_name == ask.name and status == "invalid":
                return {**arguments, "options": []}

    calls = [_call("ask", ask.name, args), _call("a", first.name), _call("b", second.name)]
    llm = _SequenceLLM([
        LLMResponse(content="", finish_reason="tool", tool_calls=calls),
        LLMResponse(content="done", finish_reason="stop"),
    ])
    events = await _collect(run_agent_loop(
        llm=llm, messages=_messages(), max_steps=3, hooks=[Before()],
        tools={t.name: t for t in (ask, first, second)},
        # An expired parallel deadline must not replace a skip with a timeout.
        parallel_tool_timeout_seconds=1e-9 if waiting else None,
    ))
    results = [e for e in events if isinstance(e, ToolCallResult)]
    assert [r.tool_call_id for r in results] == ["ask", "a", "b"]
    if status == "invalid":
        assert not results[0].success and "options" in results[0].error
    else:
        assert results[0].raw_output["status"] == status
    if waiting:
        assert all("interactive tool 'request_user_decision'" in (r.error or "") for r in results[1:])
    assert finished == ([] if waiting else ["second", "first"])
    assert [r.success for r in results[1:]] == [not waiting, not waiting]
    assert llm.calls == (1 if waiting else 2)
    done = next(e for e in events if isinstance(e, DoneEvent))
    assert done.stop_reason is (StopReason.WAITING_FOR_USER if waiting else StopReason.END_TURN)


@pytest.mark.asyncio
async def test_ordinary_tool_does_not_end_turn_on_success():
    ordinary = _RecordingTool("ordinary")
    llm = _SequenceLLM(
        [
            LLMResponse(
                content="",
                finish_reason="tool",
                tool_calls=[_call("ordinary-1", "ordinary")],
            ),
            LLMResponse(content="done", finish_reason="stop"),
        ]
    )

    events = await _collect(
        run_agent_loop(
            llm=llm,
            messages=_messages(),
            tools={"ordinary": ordinary},
            max_steps=3,
        )
    )

    assert ordinary.ends_turn_on_success is False
    assert ordinary.calls == 1
    assert llm.calls == 2
    done = next(event for event in events if isinstance(event, DoneEvent))
    assert done.stop_reason is StopReason.END_TURN


@pytest.mark.asyncio
async def test_waiting_reason_is_durable_and_next_user_message_resumes(tmp_path: Path):
    root = tmp_path / "sessions"
    session_log = SessionLog.create(root, session_id="waiting", cwd=tmp_path)
    hook = _DoneHook()
    llm = _SequenceLLM(
        [
            LLMResponse(
                content="",
                finish_reason="tool",
                tool_calls=[
                    _call(
                        "ask-1",
                        "request_user_input",
                        {
                            "question": "Which value should I use?",
                            "missing_fields": ["value"],
                        },
                    )
                ],
            ),
            LLMResponse(content="resumed with the answer", finish_reason="stop"),
        ]
    )
    agent = Agent(
        llm_client=llm,
        system_prompt="system",
        tools=[RequestUserInputTool()],
        workspace_dir=str(tmp_path),
        deferred_mcp_loading_enabled=False,
        session_log=session_log,
        hooks=[hook],
    )
    agent.add_user_message("start")

    first = [event async for event in agent.run_events()]
    first_done = next(event for event in first if isinstance(event, DoneEvent))
    assert first_done.stop_reason is StopReason.WAITING_FOR_USER
    assert hook.reasons == [StopReason.WAITING_FOR_USER]
    first_turn_end = [
        event for event in session_log.events if event["type"] == "turn/end"
    ][-1]
    assert first_turn_end["data"]["reason"] == {"kind": "waiting_for_user"}

    agent.add_user_message("Use value 42.")
    second = [event async for event in agent.run_events()]
    second_done = next(event for event in second if isinstance(event, DoneEvent))
    assert second_done.stop_reason is StopReason.END_TURN
    assert llm.calls == 2
    session_log.close()

    restored = SessionLog.open(root, session_id="waiting", cwd=tmp_path)
    assert any(
        message.role == "assistant" and message.content == "resumed with the answer"
        for message in restored.replay().messages
    )
    restored.close()


def test_goal_autopilot_does_not_cross_waiting_for_user(tmp_path: Path):
    agent = Agent(
        llm_client=_SequenceLLM([]),
        system_prompt="system",
        tools=[],
        workspace_dir=str(tmp_path),
        deferred_mcp_loading_enabled=False,
    )
    agent.set_goal("wait for a real answer")

    assert should_continue_goal_autopilot(agent, "waiting_for_user") is False
