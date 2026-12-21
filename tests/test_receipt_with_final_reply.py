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


@pytest.mark.asyncio
async def test_failed_submissions_stop_before_another_invocation_but_work_can_continue(tmp_path):
    from box_agent.tools.file_tools import WriteTool

    class CountingReceipt(ReportExecutionResultTool):
        calls = 0

        async def invoke(self, arguments, **kwargs):
            self.calls += 1
            return await super().invoke(arguments, **kwargs)

    receipt = CountingReceipt()
    write = WriteTool(workspace_dir=str(tmp_path))
    llm = ScriptedLLM([
        reply_with_receipt("", {"summary": "missing outcome"}),
        reply_with_receipt("", INVALID, "r2"),
        reply_with_receipt("", NEEDS_INPUT, "r3"),
        LLMResponse(content="", finish_reason="tool_calls", tool_calls=[ToolCall(
            id="w", type="function", function=FunctionCall(
                name="write_file", arguments={"path": "draft.md", "content": "draft"},
            ),
        )]),
        reply_with_receipt("Which region?", NEEDS_INPUT, "r4"),
    ])
    events = [e async for e in run_agent_loop(
        llm=llm, messages=[Message(role="user", content="Prepare the report")],
        tools={receipt.name: receipt, write.name: write}, workspace_dir=str(tmp_path), max_steps=7,
    )]
    results = [e for e in events if isinstance(e, ToolCallResult)]
    assert [e.success for e in results] == [False, False, False, True, True]
    assert "one correction" in results[0].error
    assert "without" in results[1].error and "without" in results[2].error
    assert receipt.calls == 3
    assert (tmp_path / "draft.md").read_text() == "draft"
    assert next(e for e in events if isinstance(e, DoneEvent)).final_content == "Which region?"


def test_only_new_input_or_progress_reopens_a_paused_receipt(tmp_path):
    from box_agent.tools.base import ToolResult
    from box_agent.tools.engine.budget import ToolBudgetState

    budget = ToolBudgetState({}, None, None, 3)
    review = budget.execution_review
    user = Message(role="user", content="Prepare the report")
    budget.sync_user_messages([user], workspace_dir=str(tmp_path))
    failure = ToolResult(success=False, error="Missing evidence")
    success = ToolResult(success=True)
    review.record_submission(failure)
    review.record_submission(failure)

    # A missing workspace snapshot is not proof of an edit.
    review.observe("bash", {"command": "pwd"}, success, str(tmp_path), unchanged=False)
    review.observe("write_file", {}, failure, str(tmp_path), unchanged=False)
    review.observe("publish_artifact", {"action": "begin"}, success, str(tmp_path), unchanged=False)
    budget.sync_user_messages([user], workspace_dir=str(tmp_path))
    assert review.reporting_paused
    budget.sync_user_messages([user, Message(role="user", content="Use Europe")], workspace_dir=str(tmp_path))
    assert not review.reporting_paused

    review.record_submission(success)
    assert review.reporting_paused
    published = ToolResult(success=True, raw_output={"type": "artifact"})
    review.observe("publish_artifact", {"action": "commit"}, published, str(tmp_path), unchanged=False)
    assert not review.reporting_paused


def test_unresolved_check_allows_only_one_fallback_and_stays_unresolved():
    from box_agent.tools.base import ToolResult
    from box_agent.tools.execution_result_tool import ExecutionReview

    review = ExecutionReview(pending={"readback": {"draft.md"}})
    failure = ToolResult(success=False, error="Missing evidence")
    review.record_submission(failure)
    review.record_submission(failure)
    assert review.submission_error("completed")
    assert review.submission_error("partial") is None
    review.record_submission(failure)
    assert review.reporting_paused and review.submission_error("partial")
    assert review.pending == {"readback": {"draft.md"}}


@pytest.mark.asyncio
async def test_two_receipts_in_one_batch_publish_only_once(tmp_path):
    first = reply_with_receipt("", NEEDS_INPUT)
    first.tool_calls.extend(reply_with_receipt("", NEEDS_INPUT, "r2").tool_calls)
    llm = ScriptedLLM([first, LLMResponse(content="Which region?", finish_reason="stop")])
    events = await run(llm, tmp_path)
    results = [e for e in events if isinstance(e, ToolCallResult)]
    assert [e.success for e in results] == [True, False]
    assert "already" in results[1].error.lower()
    assert next(e for e in events if isinstance(e, DoneEvent)).final_content == "Which region?"


@pytest.mark.asyncio
async def test_on_demand_receipt_shares_retry_limit_and_recovers_next_turn(tmp_path):
    import json
    from collections import OrderedDict

    from box_agent.tools.engine.engine import DefaultToolEngine
    from box_agent.tools.mcp_tool_catalog import MCPToolCatalog
    from box_agent.tools.mcp_tool_search import MCPToolExposureManager, ToolSearchTool
    from box_agent.tools.tool_call_tool import CallTool

    catalog, active = MCPToolCatalog(), OrderedDict()
    manager = MCPToolExposureManager(catalog, active)
    search = ToolSearchTool(catalog, active)
    manager.enable_stable_prefix(search)
    receipt = ReportExecutionResultTool()
    tools = {t.name: t for t in (receipt, search, CallTool())}
    DefaultToolEngine(tools=tools, tool_exposure=manager).prepare_tools()
    found = await search.execute(tool_names=[receipt.name])
    manager.record_search_result("find", found.content)
    manager.acknowledge_search_results([Message(
        role="tool", name="tool_search", tool_call_id="find", content=found.content,
    )])
    ref = json.loads(found.content)["activated"][0]["tool_ref"]

    def routed(arguments, call_id):
        return LLMResponse(content="", finish_reason="tool_calls", tool_calls=[ToolCall(
            id=call_id, type="function", function=FunctionCall(
                name="call_tool", arguments={"tool_ref": ref, "arguments_json": json.dumps(arguments)},
            ),
        )])

    async def turn(*responses):
        llm = ScriptedLLM(responses)
        return [e async for e in run_agent_loop(
            llm=llm, messages=[Message(role="user", content="Prepare the report")],
            tools=tools, tool_exposure_manager=manager, workspace_dir=str(tmp_path), max_steps=6,
        )]

    events = await turn(
        routed(INVALID, "a"), reply_with_receipt("", INVALID, "b"), routed(NEEDS_INPUT, "c"),
        LLMResponse(content="I still need the region.", finish_reason="stop"),
    )
    results = [e for e in events if isinstance(e, ToolCallResult)]
    assert len(results) == 3 and not any(e.success for e in results)
    assert "questions" in results[0].error and "without" in results[-1].error
    assert not json.loads((await search.execute(tool_names=[receipt.name])).content)["activated"]
    assert next(e for e in events if isinstance(e, DoneEvent)).final_content == "I still need the region."
    events = await turn(routed(NEEDS_INPUT, "d"))
    assert next(e for e in events if isinstance(e, ToolCallResult)).success
