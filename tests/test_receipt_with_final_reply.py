"""An accepted execution receipt ends the turn, saving the model call that would repeat it."""
from __future__ import annotations

import pytest

from box_agent.acp.message_display import MessageDisplay
from box_agent.core import run_agent_loop
from box_agent.events import ContentEvent, DoneEvent, LLMOutputEvent, StepEnd, StepStart, StopReason, ToolCallResult
from box_agent.injections import InjectionManager
from box_agent.schema import FunctionCall, LLMResponse, Message, StreamEvent, ToolCall
from box_agent.tools.execution_result_tool import EXECUTION_RESULT_TOOL_NAME, ReportExecutionResultTool

NEEDS_INPUT = {
    "outcome": "needs_input", "summary": "A product decision is required.", "changes": [],
    "checks": [], "criteria_evaluations": [], "known_limitations": [],
    "questions": ["Which region should the report cover?"],
}
INVALID = {**NEEDS_INPUT, "questions": []}  # needs_input without a question is rejected
MISSING_EVIDENCE = {
    "outcome": "completed", "summary": "Saved draft.",
    "changes": [{"reference": "draft.md", "summary": "Created"}],
    "checks": [{"name": "readback", "status": "passed"}],
}
COMPLETED = {
    **MISSING_EVIDENCE,
    "criteria_evaluations": [{"criterion_index": 0, "status": "passed",
                              "summary": "Draft saved.", "evidence": ["draft.md"]}],
}
PARTIAL = {
    "outcome": "partial", "summary": "Draft only.", "changes": COMPLETED["changes"],
    "known_limitations": ["Check failed."],
}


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
@pytest.mark.parametrize("text", ["Which region?", ""])
async def test_follow_up_selects_only_the_accepted_receipt_body_or_summary(tmp_path, text):
    tool, queue, display = ReportExecutionResultTool(), InjectionManager(), MessageDisplay()
    llm = ScriptedLLM([
        LLMResponse(content="First answer.", finish_reason="stop"),
        reply_with_receipt("Which region?", INVALID),
        reply_with_receipt(text, NEEDS_INPUT, call_id="r2"),
    ])
    chunks = []
    async for event in run_agent_loop(
        llm=llm, messages=[Message(role="user", content="First question")],
        tools={tool.name: tool}, workspace_dir=str(tmp_path), max_steps=5, inject_queue=queue,
    ):
        meta = display.observe(event)
        if isinstance(event, LLMOutputEvent) and event.step == 1:
            queue.submit("Prepare the report")
        if isinstance(event, ContentEvent) and meta:
            chunks.append((meta["messageId"], event.content))
    assert llm.calls == 3 and len(chunks) == 3
    expected = text or "A product decision is required.\n\nWhich region should the report cover?"
    assert display.final_content == chunks[-1][1] == expected
    assert display.receipt(completed=True, duration_ms=1)["finalMessageIds"] == [
        chunks[0][0], chunks[-1][0],
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["Which region?", ""])
async def test_accepted_receipt_before_follow_up_keeps_original_message_id(tmp_path, text):
    tool, queue, display = ReportExecutionResultTool(), InjectionManager(), MessageDisplay()
    llm = ScriptedLLM([
        reply_with_receipt(text, NEEDS_INPUT),
        LLMResponse(content="Second answer.", finish_reason="stop"),
    ])
    ids = []
    async for event in run_agent_loop(
        llm=llm, messages=[Message(role="user", content="Prepare the report")],
        tools={tool.name: tool}, workspace_dir=str(tmp_path), max_steps=5, inject_queue=queue,
    ):
        meta = display.observe(event)
        if isinstance(event, ToolCallResult):
            queue.submit("Use the north region")
        if isinstance(event, ContentEvent) and meta:
            ids.append(meta["messageId"])
    assert len(set(ids)) == len(ids) == 2
    assert display.receipt(completed=True, duration_ms=1)["finalMessageIds"] == ids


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
@pytest.mark.parametrize("fallback", [PARTIAL, NEEDS_INPUT, {"outcome": "blocked", "summary": "Access denied."}])
async def test_two_bad_completions_do_not_block_incomplete_outcomes(tmp_path, fallback):
    llm = ScriptedLLM([
        reply_with_receipt("", MISSING_EVIDENCE),
        reply_with_receipt("", MISSING_EVIDENCE, "r2"),
        reply_with_receipt("", fallback, "r3"),
        LLMResponse(content="No receipt", finish_reason="stop"),
    ])
    events = await run(llm, tmp_path)
    results = [e for e in events if isinstance(e, ToolCallResult)]
    assert [r.success for r in results] == [False, False, True]
    assert results[-1].raw_output["outcome"] == fallback["outcome"]
    assert llm.calls == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("downgrade", [True, False])
async def test_later_checks_can_change_the_reported_outcome(tmp_path, downgrade):
    from box_agent.tools.bash_tool import BashTool

    (tmp_path / "draft.md").write_text("draft")
    check = LLMResponse(content="", finish_reason="tool_calls", tool_calls=[ToolCall(
        id="check", type="function", function=FunctionCall(
            name="bash", arguments={"command": "exit 1" if downgrade else "echo checked"},
        ),
    )])
    if downgrade:
        first = reply_with_receipt("", COMPLETED)
        first.tool_calls.extend(check.tool_calls)
        steps = [first, reply_with_receipt("", PARTIAL, "r2")]
    else:
        steps = [reply_with_receipt("", MISSING_EVIDENCE), reply_with_receipt("", MISSING_EVIDENCE, "r2"),
                 check, reply_with_receipt("", COMPLETED, "r3")]
    llm = ScriptedLLM([*steps, LLMResponse(content="No receipt", finish_reason="stop")])
    receipt = ReportExecutionResultTool()
    events = [e async for e in run_agent_loop(
        llm=llm, messages=[Message(role="user", content="Check the draft")],
        tools={receipt.name: receipt, "bash": BashTool(workspace_dir=str(tmp_path))},
        workspace_dir=str(tmp_path), max_steps=6,
    )]
    results = [e for e in events if isinstance(e, ToolCallResult)]
    assert [r.success for r in results] == ([True, False, True] if downgrade else [False, False, True, True])
    assert results[-1].raw_output["outcome"] == ("partial" if downgrade else "completed")
    assert llm.calls == len(steps)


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
        reply_with_receipt("", MISSING_EVIDENCE),
        reply_with_receipt("", {**MISSING_EVIDENCE, "summary": "Changed wording"}, "r2"),
        reply_with_receipt("", COMPLETED, "r3"),
        LLMResponse(content="", finish_reason="tool_calls", tool_calls=[ToolCall(
            id="w", type="function", function=FunctionCall(
                name="write_file", arguments={"path": "draft.md", "content": "draft"},
            ),
        )]),
        reply_with_receipt("Draft ready.", COMPLETED, "r4"),
    ])
    events = [e async for e in run_agent_loop(
        llm=llm, messages=[Message(role="user", content="Prepare the report")],
        tools={receipt.name: receipt, write.name: write}, workspace_dir=str(tmp_path), max_steps=7,
    )]
    results = [e for e in events if isinstance(e, ToolCallResult)]
    assert [e.success for e in results] == [False, False, False, True, True]
    assert "one correction" in results[0].error
    assert all("Stop retrying completed" in r.error for r in results[1:3])
    assert receipt.calls == 3
    assert (tmp_path / "draft.md").read_text() == "draft"
    assert next(e for e in events if isinstance(e, DoneEvent)).final_content == "Draft ready."


@pytest.mark.parametrize("name", [
    "staged_file_write", "generate_image", "sub_agent", "obsidian_write", "mcp_check", "publish_artifact",
])
def test_successful_operations_or_user_input_reopen_completion_without_erasing_failed_checks(tmp_path, name):
    from box_agent.tools.base import ToolResult
    from box_agent.tools.engine.budget import ToolBudgetState
    from box_agent.tools.engine.call_contracts import ToolCallRecord

    budget = ToolBudgetState({}, None, None, 3)
    budget.execution_review.pending["readback"] = {"draft.md"}
    user = Message(role="user", content="Prepare the report")
    budget.sync_user_messages([user], workspace_dir=str(tmp_path))
    receipt = ReportExecutionResultTool()
    submission = ToolCallRecord("r", receipt.name, receipt.name, MISSING_EVIDENCE, receipt)
    other = ToolCallRecord("op", name, name, {}, None)
    failure = ToolResult(success=False, error="Missing evidence")

    def retry_blocked():
        budget.reserve(receipt.name, workspace_dir=str(tmp_path))
        return budget.reject_repeated_failure(submission) is not None

    for new_input in (False, True):
        budget.record_outcome(submission, failure)
        budget.record_outcome(submission, failure)
        budget.record_outcome(other, failure)
        budget.sync_user_messages([user], workspace_dir=str(tmp_path))
        assert retry_blocked()
        if new_input:
            budget.sync_user_messages([user, Message(role="user", content="Use Europe")], workspace_dir=str(tmp_path))
        else:
            budget.record_outcome(other, ToolResult(success=True))
        assert not retry_blocked()
        assert budget.execution_review.pending == {"readback": {"draft.md"}}


@pytest.mark.asyncio
async def test_repeated_invalid_question_is_limited_but_a_correction_can_still_pass(tmp_path):
    llm = ScriptedLLM([
        reply_with_receipt("", INVALID), reply_with_receipt("", INVALID, "r2"),
        reply_with_receipt("", INVALID, "r3"), reply_with_receipt("", NEEDS_INPUT, "r4"),
    ])
    results = [e for e in await run(llm, tmp_path) if isinstance(e, ToolCallResult)]
    assert [r.success for r in results] == [False, False, False, True]
    assert "questions" in results[1].error and "skipped" in results[2].error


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
@pytest.mark.parametrize("legacy", [False, True], ids=["native", "legacy-discovery"])
async def test_receipt_shares_retry_limit_and_recovers_next_turn(tmp_path, monkeypatch, legacy):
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
    if legacy:
        # Exercise a host still routing the receipt through a v2 reference.
        from box_agent.tools import local_tool_exposure

        monkeypatch.setattr(local_tool_exposure, "V2_DISCOVERABLE_LOCAL_NAMES",
                            local_tool_exposure.V2_DISCOVERABLE_LOCAL_NAMES | {receipt.name})
    prepared = DefaultToolEngine(tools=tools, tool_exposure=manager).prepare_tools()
    assert (receipt.name in prepared.targets) is not legacy
    found = await search.execute(tool_names=[receipt.name])
    activated = json.loads(found.content)["activated"]
    if legacy:
        manager.record_search_result("find", found.content)
        manager.acknowledge_search_results([Message(
            role="tool", name="tool_search", tool_call_id="find", content=found.content,
        )])
        ref = activated[0]["tool_ref"]
    else:
        assert not activated

    def submit(arguments, call_id):
        if not legacy:
            return reply_with_receipt("", arguments, call_id)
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
        submit(MISSING_EVIDENCE, "a"), reply_with_receipt("", MISSING_EVIDENCE, "b"),
        submit(COMPLETED, "c"), submit(PARTIAL, "d"),
    )
    results = [e for e in events if isinstance(e, ToolCallResult)]
    assert [r.success for r in results] == [False, False, False, True]
    assert "criteria_evaluations" in results[0].error and "Stop retrying completed" in results[2].error
    assert results[-1].raw_output["outcome"] == "partial"
    assert bool(json.loads((await search.execute(tool_names=[receipt.name])).content)["activated"]) is legacy
    events = await turn(submit(COMPLETED, "e"))
    assert next(e for e in events if isinstance(e, ToolCallResult)).success


@pytest.mark.asyncio
async def test_unresolved_required_check_survives_text_fallback_until_acknowledged(tmp_path):
    failed = {**COMPLETED, "checks": [{"name": "boundary tests", "status": "failed"}]}
    llm = ScriptedLLM([
        reply_with_receipt("", failed),
        LLMResponse(content="Done.", finish_reason="stop"),
        reply_with_receipt("A draft only.", PARTIAL, "r2"),
    ])
    events = await run(llm, tmp_path)
    assert llm.calls == 3
    assert [e.success for e in events if isinstance(e, ToolCallResult)] == [False, True]
    assert events[-1].stop_reason == StopReason.END_TURN
    assert events[-1].final_content == "A draft only."


@pytest.mark.asyncio
async def test_chat_does_not_require_a_plan_or_delivery_receipt(tmp_path):
    from box_agent.tools.file.verify_excel_tool import VerifyExcelTool

    receipt = ReportExecutionResultTool()
    workbook = VerifyExcelTool(str(tmp_path))
    llm = ScriptedLLM([LLMResponse(content="42", finish_reason="stop")])
    events = [event async for event in run_agent_loop(
        llm=llm, messages=[Message(role="user", content="What is six times seven?")],
        tools={receipt.name: receipt, workbook.name: workbook}, workspace_dir=str(tmp_path), max_steps=3,
    )]
    assert llm.calls == 1 and events[-1].final_content == "42"
    assert not any(isinstance(e, ToolCallResult) for e in events)


def todo_call(action, items, call_id="t1"):
    return LLMResponse(content="", finish_reason="tool_calls", tool_calls=[ToolCall(
        id=call_id, type="function",
        function=FunctionCall(name="todo_write", arguments={"action": action, "todos": items}),
    )])


async def run_with_todos(
    tmp_path, responses, *, history=(), failed_tools=(), extra_tools=(), stop=StopReason.END_TURN, **limits,
):
    from box_agent.tools.todo_tool import TodoReadTool, TodoStore, TodoWriteTool

    store = TodoStore()
    if history:
        store.apply_batch("create", list(history))
    tools = [TodoWriteTool(store), TodoReadTool(store), ReportExecutionResultTool(), *extra_tools]
    llm = ScriptedLLM(responses)
    messages = [Message(role="user", content="Prepare the report")]
    events = [event async for event in run_agent_loop(
        llm=llm, messages=messages, tools={tool.name: tool for tool in tools},
        workspace_dir=str(tmp_path), **limits,
    )]
    assert events[-1].stop_reason == stop
    assert llm.calls == len(responses)
    assert tuple(e.tool_name for e in events if isinstance(e, ToolCallResult) and not e.success) == failed_tools
    reminders = [m.content for m in messages if m.source == "runtime" and "todo_write" in m.content]
    return store.list(), events, reminders


def tool_response(name, call_id, **arguments):
    return LLMResponse(content="", finish_reason="tool_calls", tool_calls=[ToolCall(
        id=call_id, type="function",
        function=FunctionCall(name=name, arguments=arguments),
    )])


@pytest.fixture
def file_tools(tmp_path):
    from box_agent.tools.file_tools import ReadTool, WriteTool

    return [WriteTool(str(tmp_path)), ReadTool(str(tmp_path))]


PLAN = [{"task": "Write draft", "status": "in_progress"}, {"task": "Check draft", "status": "pending"}]


async def test_readback_checks_todos_before_the_next_action_without_changing_them(tmp_path, file_tools):
    from box_agent.events import InjectedMessageEvent

    items, events, reminders = await run_with_todos(tmp_path, [
        todo_call("create", [*PLAN, {"task": "Independent", "status": "in_progress"}]),
        tool_response("write_file", "w", path="draft.md", content="draft"),
        tool_response("read_file", "r", path="draft.md"),
        tool_response("read_file", "again", path="draft.md", refresh=True),
        todo_call("update", [{"id": "1", "status": "completed"}, {"id": "2", "status": "in_progress"}], "t2"),
        LLMResponse(content="Checking.", finish_reason="stop"),
    ], extra_tools=file_tools)
    assert len(reminders) == 1 and all(f"#{n}" in reminders[0] for n in (1, 2, 3))
    timeline = [e.tool_name if isinstance(e, ToolCallResult) else "reminder" for e in events
                if isinstance(e, ToolCallResult) or (
                    isinstance(e, InjectedMessageEvent) and not e.user_visible and "todo_write" in e.content
                )]
    assert timeline == ["todo_write", "write_file", "read_file", "reminder", "read_file", "todo_write"]
    assert [row["status"] for row in items] == ["completed", "in_progress", "in_progress"]


@pytest.mark.parametrize("partial", [False, True])
async def test_readback_keeps_todo_evidence_separate_from_artifact_references(tmp_path, file_tools, partial):
    from box_agent.events import ArtifactEvent

    (tmp_path / "private.txt").write_text("source")
    (tmp_path / "chart.png").write_bytes(b"chart")
    content = "See [private.txt]\n[chart.png]\n"
    items, events, reminders = await run_with_todos(tmp_path, [
        todo_call("create", PLAN),
        tool_response("write_file", "w", path="draft.md", content=content),
        tool_response("read_file", "r", path="draft.md", **({"limit": 1} if partial else {})),
        LLMResponse(content="Checking.", finish_reason="stop"),
    ], extra_tools=file_tools, artifact_detection_enabled=True)

    written, read = [e for e in events if isinstance(e, ToolCallResult) and e.tool_call_id in ("w", "r")]
    assert "See [private.txt]" in read.content and ("[chart.png]" in read.content) == (not partial)
    cards = [e for e in events if isinstance(e, ArtifactEvent)]
    assert written.write_artifact is cards[0] and read.write_artifact is None
    expected = [("w", "draft.md")] if partial else [("w", "draft.md"), ("r", "chart.png")]
    assert [(e.tool_call_id, e.rel_path) for e in cards] == expected
    assert len(reminders) == int(not partial)
    assert [row["status"] for row in items] == ["in_progress", "pending"]


async def test_starting_the_check_before_readback_does_not_hide_the_next_pending_task(tmp_path, file_tools):
    # The agent starts #2 and reads the file in the same response. It has not
    # seen the contents yet and #3 must stay pending until the model decides.
    check = todo_call("update", [{"id": "1", "status": "completed"}, {"id": "2", "status": "in_progress"}], "t2")
    check.tool_calls.extend(tool_response("read_file", "r", path="draft.md").tool_calls)
    items, _, reminders = await run_with_todos(tmp_path, [
        todo_call("create", [*PLAN, {"task": "Write summary", "status": "pending"}]),
        tool_response("write_file", "w", path="draft.md", content="draft"),
        check, LLMResponse(content="Checking.", finish_reason="stop"),
    ], extra_tools=file_tools)
    assert len(reminders) == 1 and "#1" not in reminders[0] and "#2" in reminders[0] and "#3" in reminders[0]
    assert [row["status"] for row in items] == ["completed", "in_progress", "pending"]


@pytest.mark.parametrize("case", ["unrelated", "temporary", "unchanged", "partial", "revised"])
async def test_no_progress_hint_without_a_matching_output_check(tmp_path, file_tools, case):
    (tmp_path / "other.md").write_text("draft\nmore")
    if case == "unchanged":
        (tmp_path / "draft.md").write_text("draft\nmore")
    read = tool_response("read_file", "r", path="other.md" if case == "unrelated" else "draft.md",
                         **({"limit": 1} if case == "partial" else {}))
    if case == "revised":
        read.tool_calls.extend(tool_response("write_file", "w2", path="draft.md", content="new").tool_calls)
    _, _, reminders = await run_with_todos(tmp_path, [
        todo_call("create", PLAN),
        tool_response("write_file", "w", path="draft.md", content="draft\nmore", temporary=case == "temporary"),
        read, LLMResponse(content="Checking.", finish_reason="stop"),
    ], extra_tools=file_tools)
    assert not reminders


@pytest.mark.parametrize("first,second", [("a.md", "b.md"), ("b.md", "a.md")])
async def test_rewriting_one_file_preserves_other_checks_in_either_order(tmp_path, file_tools, first, second):
    batch = tool_response("read_file", "r1", path=first)
    batch.tool_calls.extend(tool_response("read_file", "r2", path=second).tool_calls)
    batch.tool_calls.extend(tool_response("write_file", "w3", path="b.md", content="new").tool_calls)
    _, _, reminders = await run_with_todos(tmp_path, [
        todo_call("create", PLAN),
        tool_response("write_file", "w1", path="a.md", content="a"),
        tool_response("write_file", "w2", path="b.md", content="b"),
        batch, LLMResponse(content="Checking.", finish_reason="stop"),
    ], extra_tools=file_tools)
    assert len(reminders) == 1


@pytest.mark.parametrize("path", ["a.md", "sub/b.md"])
async def test_readback_of_either_patched_file_prompts_for_progress(tmp_path, file_tools, path):
    from box_agent.tools.file.apply_patch_tool import ApplyPatchTool

    (tmp_path / "sub").mkdir()
    for name in ("a.md", "sub/b.md"):
        (tmp_path / name).write_text("old\n")
    patch = ("*** Begin Patch\n*** Update File: a.md\n@@\n-old\n+first\n"
             "*** Update File: sub/b.md\n@@\n-old\n+second\n*** End Patch")
    _, _, reminders = await run_with_todos(tmp_path, [
        todo_call("create", PLAN), tool_response("apply_patch", "p", patch=patch),
        tool_response("read_file", "r", path=path), LLMResponse(content="Checking.", finish_reason="stop"),
    ], extra_tools=[*file_tools, ApplyPatchTool(str(tmp_path))])
    assert len(reminders) == 1


@pytest.mark.parametrize("matches", [True, False])
async def test_only_a_committed_patch_invalidates_a_readback(tmp_path, file_tools, matches):
    from box_agent.tools.file.apply_patch_tool import ApplyPatchTool

    original = "draft" if matches else "missing"
    patch = f"*** Begin Patch\n*** Update File: draft.md\n@@\n-{original}\n+edited\n*** End Patch"
    batch = tool_response("read_file", "r", path="draft.md")
    batch.tool_calls.extend(tool_response("apply_patch", "p", patch=patch).tool_calls)
    _, _, reminders = await run_with_todos(tmp_path, [
        todo_call("create", PLAN), tool_response("write_file", "w", path="draft.md", content="draft\n"),
        batch, LLMResponse(content="Checking.", finish_reason="stop"),
    ], extra_tools=[*file_tools, ApplyPatchTool(str(tmp_path))], failed_tools=() if matches else ("apply_patch",))
    assert len(reminders) == int(not matches)


@pytest.mark.parametrize("same_batch", [True, False])
async def test_checks_do_not_survive_plan_or_batch_changes(tmp_path, file_tools, same_batch):
    from box_agent.tools.file.apply_patch_tool import ApplyPatchTool

    first = tool_response("read_file", "r1", path="a.md")
    if same_batch:
        boundary = todo_call("update", [{"id": "2", "task": "Check both files"}], "t2")
    else:
        boundary = reply_with_receipt("", PARTIAL, "report")
    first.tool_calls.extend(boundary.tool_calls)
    second = tool_response("read_file", "r2", path="b.md")
    patch = "*** Begin Patch\n*** Update File: b.md\n@@\n-old\n+new\n*** End Patch"
    second.tool_calls.extend(tool_response("apply_patch", "p", patch=patch).tool_calls)
    batches = [first, second]
    if same_batch:
        first.tool_calls.extend(second.tool_calls)
        batches = [first]
    _, _, reminders = await run_with_todos(tmp_path, [
        todo_call("create", PLAN),
        tool_response("write_file", "w1", path="a.md", content="draft"),
        tool_response("write_file", "w2", path="b.md", content="old\n"),
        *batches, LLMResponse(content="Checking.", finish_reason="stop"),
    ], extra_tools=[*file_tools, ApplyPatchTool(str(tmp_path))])
    assert not reminders


@pytest.mark.parametrize("case", ["history", "single", "parallel", "same_batch", "steps", "calls"])
async def test_progress_requires_a_pending_transition_and_budget(tmp_path, file_tools, case):
    tasks = PLAN[:1] if case == "single" else PLAN
    if case == "parallel":
        tasks = [dict(row, status="in_progress") for row in PLAN]
    start = tool_response("todo_read", "old") if case == "history" else todo_call("create", tasks)
    read = tool_response("read_file", "r", path="draft.md")
    if case == "same_batch":
        # Two items are still open, but the model has already updated this batch.
        read.tool_calls.extend(todo_call("update", [{"id": "2", "task": "Check revised draft"}], "t2").tool_calls)
    limits = {"steps": {"max_steps": 3, "stop": StopReason.MAX_STEPS}, "calls": {"max_tool_calls": 3}}
    items, _, reminders = await run_with_todos(tmp_path, [
        start, tool_response("write_file", "w", path="draft.md", content="draft"), read,
        LLMResponse(content="Checking.", finish_reason="stop"),
    ], history=PLAN if case == "history" else (), extra_tools=file_tools, **limits.get(case, {}))
    assert not reminders and items[0]["status"] == "in_progress"


@pytest.mark.parametrize("receipt", [COMPLETED, PARTIAL, MISSING_EVIDENCE])
async def test_same_batch_receipt_owns_the_only_todo_hint(tmp_path, file_tools, receipt):
    read = tool_response("read_file", "r", path="draft.md")
    read.tool_calls.extend(reply_with_receipt("", receipt).tool_calls)
    items, _, reminders = await run_with_todos(tmp_path, [
        todo_call("create", PLAN), tool_response("write_file", "w", path="draft.md", content="draft"), read,
        LLMResponse(content="Draft.", finish_reason="stop"),
    ], extra_tools=file_tools, failed_tools=(EXECUTION_RESULT_TOOL_NAME,) if receipt == MISSING_EVIDENCE else ())
    assert len(reminders) == int(receipt == COMPLETED)
    if reminders:
        assert "Execution result already received" in reminders[0]
    assert [row["status"] for row in items] == ["in_progress", "pending"]


@pytest.mark.parametrize("value,dry_run,expected", [("3", False, 1), ("bad", False, 0), ("3", True, 0)])
async def test_only_confirmed_table_validation_prompts_for_progress(tmp_path, file_tools, value, dry_run, expected):
    from box_agent.tools.file.validate_table_tool import ValidateTableTool

    items, _, reminders = await run_with_todos(tmp_path, [
        todo_call("create", PLAN),
        tool_response("write_file", "w", path="draft.csv", content=f"quantity\n{value}\n"),
        tool_response("validate_table", "v", path="draft.csv", fields={"quantity": {"type": "integer"}},
                      dry_run=dry_run),
        LLMResponse(content="Checked.", finish_reason="stop"),
    ], extra_tools=[*file_tools, ValidateTableTool(str(tmp_path))])
    assert len(reminders) == expected
    assert [row["status"] for row in items] == ["in_progress", "pending"]


async def test_failed_read_can_recover_and_progress_does_not_consume_final_review(tmp_path, file_tools):
    items, _, reminders = await run_with_todos(tmp_path, [
        todo_call("create", PLAN),
        tool_response("write_file", "w", path="draft.md", content="draft"),
        tool_response("read_file", "bad", path="missing.md"),
        tool_response("read_file", "r", path="draft.md"),
        todo_call("update", [{"id": "1", "status": "completed"}], "t2"),
        reply_with_receipt("", COMPLETED),
        LLMResponse(content="Check pending.", finish_reason="stop"),
    ], extra_tools=file_tools, failed_tools=("read_file",))
    assert len(reminders) == 2 and "#1" in reminders[0] and "#1" not in reminders[1]
    assert "Execution result already received" in reminders[1] and "#2" in reminders[1]
    assert [row["status"] for row in items] == ["completed", "pending"]


@pytest.mark.asyncio
async def test_completed_receipt_prompts_once_and_only_explicit_updates_count(tmp_path):
    tasks = [{"task": f"Step {n}", "status": "completed"} for n in range(3)]
    tasks.append({"task": "Deliver", "status": "in_progress"})
    items, events, reminders = await run_with_todos(tmp_path, [
        todo_call("create", tasks),
        reply_with_receipt("", COMPLETED),
        todo_call("update", [{"id": "4", "status": "completed"}], "t2"),
        LLMResponse(content="Delivered.", finish_reason="stop"),
    ])
    assert len(reminders) == 1 and "#4" in reminders[0]
    assert [row["status"] for row in items] == ["completed"] * 4
    assert [e.content for e in events if isinstance(e, ContentEvent)] == ["Delivered."]
    assert [e.tool_name for e in events if isinstance(e, ToolCallResult) and e.success] == [
        "todo_write", EXECUTION_RESULT_TOOL_NAME, "todo_write",
    ]


@pytest.mark.asyncio
async def test_review_does_not_close_unverified_or_historical_todos(tmp_path):
    tasks = [{"task": "Review", "status": "pending"}, {"task": "Send", "status": "in_progress"}]
    items, events, reminders = await run_with_todos(tmp_path, [
        todo_call("create", tasks),
        reply_with_receipt("", COMPLETED),
        LLMResponse(content="Awaiting confirmation.", finish_reason="stop"),
    ], history=[{"task": "Prior", "status": "in_progress"}])
    assert len(reminders) == 1 and "#1" not in reminders[0]
    assert "#2" in reminders[0] and "#3" in reminders[0]
    assert [row["status"] for row in items] == ["in_progress", "pending", "in_progress"]
    assert events[-1].final_content == "Awaiting confirmation."


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt", [PARTIAL, NEEDS_INPUT, {
    "outcome": "blocked", "summary": "Blocked.", "known_limitations": ["Missing access."],
}])
async def test_non_completion_receipts_leave_open_todos_alone(tmp_path, receipt):
    items, _, reminders = await run_with_todos(tmp_path, [
        todo_call("create", [{"task": "Deliver", "status": "in_progress"}]),
        reply_with_receipt("Not ready.", receipt),
    ])
    assert not reminders and items[0]["status"] == "in_progress"


@pytest.mark.asyncio
async def test_no_review_for_old_or_closed_todos_or_exhausted_budget(tmp_path):
    history = [{"task": "Prior", "status": "pending"}]
    closed = [{"task": "Done", "status": "completed"},
              {"task": "Wait", "status": "blocked", "reason": "Access"},
              {"task": "Omit", "status": "cancelled", "reason": "Withdrawn"}]
    _, _, reminders = await run_with_todos(tmp_path, [
        todo_call("create", closed), reply_with_receipt("", COMPLETED),
    ], history=history)
    assert not reminders
    for limits in ({"max_steps": 2}, {"max_tool_calls": 2}):
        items, events, reminders = await run_with_todos(tmp_path, [
            todo_call("create", history), reply_with_receipt("", COMPLETED),
        ], **limits)
        assert not reminders and items[0]["status"] == "pending"
        assert events[-1].final_content == COMPLETED["summary"]


@pytest.mark.asyncio
async def test_repeated_completed_reports_prompt_only_once_even_if_todo_remains_open(tmp_path):
    updated = {**COMPLETED, "summary": "Draft saved, review pending."}
    items, events, reminders = await run_with_todos(tmp_path, [
        todo_call("create", [{"task": "Review", "status": "pending"}]),
        reply_with_receipt("", COMPLETED),
        reply_with_receipt("", updated, "r2"),
    ])
    assert len(reminders) == 1 and items[0]["status"] == "pending"
    assert events[-1].final_content == updated["summary"]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["completed", "in_progress"])
async def test_receipt_in_same_batch_uses_last_committed_state(tmp_path, status):
    batch = reply_with_receipt("", COMPLETED)
    batch.tool_calls.extend(todo_call("update", [{"id": "1", "status": status}], "t2").tool_calls)
    items, _, reminders = await run_with_todos(tmp_path, [
        todo_call("create", [{"task": "Review", "status": "pending"}]),
        batch,
        LLMResponse(content="Draft saved.", finish_reason="stop"),
    ])
    assert len(reminders) == int(status == "in_progress")
    assert items[0]["status"] == status


@pytest.mark.asyncio
async def test_rejected_completion_does_not_prompt_for_todo_updates(tmp_path):
    items, _, reminders = await run_with_todos(tmp_path, [
        todo_call("create", [{"task": "Deliver", "status": "in_progress"}]),
        reply_with_receipt("", MISSING_EVIDENCE),
        LLMResponse(content="No verified delivery.", finish_reason="stop"),
    ], failed_tools=(EXECUTION_RESULT_TOOL_NAME,))
    assert not reminders and items[0]["status"] == "in_progress"
