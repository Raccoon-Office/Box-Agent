"""An accepted execution receipt ends the turn, saving the model call that would repeat it."""
from __future__ import annotations

import pytest

from box_agent.core import run_agent_loop
from box_agent.events import ContentEvent, DoneEvent, StepEnd, StepStart, StopReason, ToolCallResult
from box_agent.schema import FunctionCall, LLMResponse, Message, StreamEvent, ToolCall
from box_agent.tools.execution_result_tool import EXECUTION_RESULT_TOOL_NAME, ReportExecutionResultTool

NEEDS_INPUT = {
    "outcome": "needs_input", "summary": "A product decision is required.", "changes": [],
    "checks": [], "criteria_evaluations": [], "known_limitations": [],
    "questions": ["Which region should the report cover?"],
}
INVALID = {**NEEDS_INPUT, "questions": []}  # needs_input without a question is rejected


class ScriptedLLM:
    model = "test-model"
    max_output_tokens = 1024

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = 0

    async def generate_stream(self, *args, **kwargs):
        response = self.responses[self.calls]
        self.calls += 1
        if response.content:
            yield StreamEvent(type="text", delta=response.content)
        yield StreamEvent(type="finish", finish_reason=response.finish_reason, tool_calls=response.tool_calls)


def reply_with_receipt(text, arguments, call_id="r1"):
    return LLMResponse(content=text, finish_reason="tool_calls", tool_calls=[ToolCall(
        id=call_id, type="function",
        function=FunctionCall(name=EXECUTION_RESULT_TOOL_NAME, arguments=arguments),
    )])


async def run(llm, tmp_path):
    tool = ReportExecutionResultTool()
    return [event async for event in run_agent_loop(
        llm=llm, messages=[Message(role="user", content="Prepare the report")],
        tools={tool.name: tool}, workspace_dir=str(tmp_path), max_steps=5,
    )]


@pytest.mark.asyncio
async def test_accepted_receipt_with_reply_ends_the_turn_without_another_call(tmp_path):
    answer = "Which region should the report cover?"
    llm = ScriptedLLM([reply_with_receipt(answer, NEEDS_INPUT)])
    events = await run(llm, tmp_path)
    assert llm.calls == 1
    receipt = next(e for e in events if isinstance(e, ToolCallResult))
    assert receipt.success and receipt.tool_name == EXECUTION_RESULT_TOOL_NAME
    done = next(e for e in events if isinstance(e, DoneEvent))
    assert done.stop_reason == StopReason.END_TURN and done.final_content == answer
    assert sum(isinstance(e, StepStart) for e in events) == sum(isinstance(e, StepEnd) for e in events) == 1


@pytest.mark.asyncio
async def test_rejected_receipt_lets_the_model_retry(tmp_path):
    answer = "Which region should the report cover?"
    llm = ScriptedLLM([
        reply_with_receipt(answer, INVALID),
        reply_with_receipt(answer, NEEDS_INPUT, call_id="r2"),
    ])
    events = await run(llm, tmp_path)
    assert llm.calls == 2
    results = [e for e in events if isinstance(e, ToolCallResult)]
    assert [r.success for r in results] == [False, True]
    done = next(e for e in events if isinstance(e, DoneEvent))
    assert done.stop_reason == StopReason.END_TURN and done.final_content == answer


@pytest.mark.asyncio
async def test_accepted_receipt_without_text_ends_the_turn_on_its_summary(tmp_path):
    llm = ScriptedLLM([reply_with_receipt("", NEEDS_INPUT)])
    events = await run(llm, tmp_path)
    assert llm.calls == 1
    expected = "A product decision is required.\n\nWhich region should the report cover?"
    assert [e.content for e in events if isinstance(e, ContentEvent)] == [expected]
    done = next(e for e in events if isinstance(e, DoneEvent))
    assert done.stop_reason == StopReason.END_TURN and done.final_content == expected


@pytest.mark.asyncio
async def test_rejected_receipt_without_text_lets_the_model_retry(tmp_path):
    answer = "Which region should the report cover?"
    llm = ScriptedLLM([
        reply_with_receipt("", INVALID),
        LLMResponse(content=answer, finish_reason="stop"),
    ])
    events = await run(llm, tmp_path)
    assert llm.calls == 2
    assert not any(isinstance(e, ContentEvent) and not e._streaming for e in events)
    assert next(e for e in events if isinstance(e, DoneEvent)).final_content == answer
