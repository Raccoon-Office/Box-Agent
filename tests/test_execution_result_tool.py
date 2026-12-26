"""Tests for the host-neutral execution result contract."""

import pytest

from box_agent.tools.execution_result_tool import ReportExecutionResultTool


@pytest.fixture
def tool():
    return ReportExecutionResultTool()


@pytest.mark.asyncio
async def test_planned_requirements_outlive_todo_edits_but_not_user_revisions(tool):
    from box_agent.schema import Message
    from box_agent.tools.base import ToolInvocationContext
    from box_agent.tools.engine.budget import ToolBudgetState
    from box_agent.tools.todo_tool import TodoStore, TodoWriteTool

    state = ToolBudgetState({}, None, None, 3)
    review = state.execution_review
    context = ToolInvocationContext(execution_review=review)
    user = Message(role="user", content="导出报告。按月汇总并解释折扣。输入不变。")
    state.sync_user_messages([user])
    write = TodoWriteTool(TodoStore())
    plan = await write.invoke({
        "action": "create", "todos": [{"task": "生成报告", "status": "in_progress"}],
        "criteria": ["导出报告", "按月汇总", "解释折扣"],
    }, context=context)
    assert plan.success and "2" in plan.model_context and "解释折扣" in plan.model_context
    assert "criteria" not in plan.raw_output["items"][0]
    state.sync_user_messages([user, Message(role="user", source="runtime", content="另做海报")])
    update = await write.invoke({
        "action": "update", "todos": [{"id": "1", "status": "completed"}],
        "criteria": ["解释折扣", "输入不变", "另做海报"],
    }, context=context)
    assert update.success and review.criteria == ["导出报告", "按月汇总", "解释折扣", "输入不变"]
    assert "未采纳" in update.model_context
    receipt = {
        "outcome": "completed", "summary": "交付报告",
        "changes": [{"reference": "report.md", "summary": "导出报告"}],
        "checks": [{"name": "回读", "status": "passed", "summary": "可读"}],
        "criteria_evaluations": [
            {"criterion_index": i, "status": "passed", "summary": "已检查", "evidence": [f"第 {i} 行"]}
            for i in [0, 1]
        ],
    }
    incomplete = await tool.invoke(receipt, context=context)
    assert not incomplete.success and "2" in incomplete.error and "解释折扣" in incomplete.error
    assert "输入不变" in incomplete.error
    partial = await tool.invoke({
        **receipt, "outcome": "partial", "known_limitations": ["折扣说明未完成"],
    }, context=context)
    assert partial.success
    for i in (2, 3):
        receipt["criteria_evaluations"].append({**receipt["criteria_evaluations"][0], "criterion_index": i})
    assert (await tool.invoke(receipt, context=context)).success
    state.sync_user_messages([user, Message(role="user", content="只交付报告即可")])
    assert not review.criteria
    assert (await tool.invoke({**receipt, "criteria_evaluations": receipt["criteria_evaluations"][:1]},
                              context=context)).success
    review.record_criteria(["导出报告", "只交付报告即可"])
    assert review.criteria == ["导出报告", "只交付报告即可"]


@pytest.mark.asyncio
async def test_confirmed_defect_only_affects_the_named_output_and_can_be_repaired(tmp_path, tool):
    from box_agent.tools.base import ToolInvocationContext, ToolResult
    from box_agent.tools.execution_result_tool import ExecutionReview

    review = ExecutionReview()
    context = ToolInvocationContext(execution_review=review)
    path = str(tmp_path / "stock.xlsx")
    bad = ToolResult(success=False, raw_output={"acceptance": {"defect": "region!B2"}})
    review.observe("verify_excel", {"path": path}, bad, str(tmp_path), True)
    receipt = {
        "outcome": "completed", "summary": "ready",
        "changes": [{"reference": "./stock.xlsx", "summary": "exported"}],
        "checks": [{"name": "check", "status": "passed", "summary": "read"}],
        "criteria_evaluations": [
            {"criterion_index": 0, "status": "passed", "summary": "checked", "evidence": ["all fine"]},
        ],
    }
    failed = await tool.invoke(receipt, context=context)
    assert not failed.success and "region!B2" in failed.error
    assert (await tool.invoke({**receipt, "outcome": "partial", "known_limitations": ["B2"]},
                              context=context)).success
    other = [{"reference": "other/stock.xlsx", "summary": "different file"}]
    assert (await tool.invoke({**receipt, "changes": other}, context=context)).success
    review.observe("inspect_images", {"image_paths": [path]}, ToolResult(success=True), str(tmp_path), True)
    assert not (await tool.invoke(receipt, context=context)).success
    good = ToolResult(success=True, raw_output={"saved_cache": {"present": 0, "absent": 3}})
    review.observe("verify_excel", {"path": "stock.xlsx"}, good, str(tmp_path), True)
    assert (await tool.invoke(receipt, context=context)).success


@pytest.mark.asyncio
async def test_criteria_only_use_original_request_and_successful_plans():
    from box_agent.schema import Message
    from box_agent.tools.base import ToolInvocationContext
    from box_agent.tools.engine.budget import ToolBudgetState
    from box_agent.tools.todo_tool import TodoStore, TodoWriteTool

    state = ToolBudgetState({}, None, None, 3)
    state.sync_user_messages([Message(role="user", content="标题和附件附加说明",
        input_facts={"blocks": [{"type": "text", "text": "转义文本"}],
                     "context": {"input_context": {"userRequest": "更新标题"}}})])
    review = state.execution_review
    context = ToolInvocationContext(execution_review=review)
    write = TodoWriteTool(TodoStore())
    todo = {"task": "编辑", "status": "in_progress"}
    args = {"action": "create", "todos": [todo], "criteria": ["更新标题", "附件附加说明", "转义文本"]}
    assert not (await write.invoke({**args, "todos": [todo, todo]}, context=context)).success
    assert not review.criteria
    assert (await write.invoke(args, context=context)).success
    assert review.criteria == ["更新标题"]


@pytest.mark.asyncio
async def test_reports_completed_execution_result(tool):
    result = await tool.execute(
        outcome="completed",
        summary="Implemented the requested API and verified it.",
        changes=[
            {
                "kind": "code",
                "summary": "Added the project member directory endpoint.",
                "reference": "src/routes/projects.ts",
            }
        ],
        checks=[
            {
                "name": "integration tests",
                "status": "passed",
                "summary": "Client-readiness scenarios passed.",
                "reference": "tests/integration/client-readiness.test.ts",
            }
        ],
        criteria_evaluations=[
            {
                "criterion_index": 0,
                "status": "passed",
                "summary": "The directory endpoint is implemented and verified.",
                "evidence": ["tests/integration/client-readiness.test.ts"],
            }
        ],
        known_limitations=["Production identity mapping remains host-owned."],
        questions=[],
    )

    assert result.success
    assert result.raw_output == {
        "type": "execution_result",
        "version": 1,
        "outcome": "completed",
        "summary": "Implemented the requested API and verified it.",
        "changes": [
            {
                "kind": "code",
                "summary": "Added the project member directory endpoint.",
                "reference": "src/routes/projects.ts",
            }
        ],
        "checks": [
            {
                "name": "integration tests",
                "status": "passed",
                "summary": "Client-readiness scenarios passed.",
                "reference": "tests/integration/client-readiness.test.ts",
            }
        ],
        "criteriaEvaluations": [
            {
                "criterionIndex": 0,
                "status": "passed",
                "summary": "The directory endpoint is implemented and verified.",
                "evidence": ["tests/integration/client-readiness.test.ts"],
            }
        ],
        "knownLimitations": ["Production identity mapping remains host-owned."],
        "questions": [],
    }


@pytest.mark.asyncio
async def test_completed_result_requires_a_real_change(tool):
    result = await tool.execute(
        outcome="completed",
        summary="Nothing changed.",
        changes=[],
        checks=[],
        criteria_evaluations=[],
        known_limitations=[],
        questions=[],
    )

    assert not result.success
    assert result.error == "Completed execution results require at least one change."


@pytest.mark.asyncio
async def test_needs_input_result_requires_a_question(tool):
    result = await tool.execute(
        outcome="needs_input",
        summary="A product decision is required.",
        changes=[],
        checks=[],
        criteria_evaluations=[],
        known_limitations=[],
        questions=[],
    )

    assert not result.success
    assert result.error == "needs_input execution results require at least one question."


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["failed", "skipped"])
async def test_completed_result_rejects_unpassed_checks(tool, status):
    result = await tool.execute(
        outcome="completed",
        summary="The implementation is not ready to submit.",
        changes=[
            {
                "kind": "code",
                "summary": "Changed the implementation.",
                "reference": "src/example.py",
            }
        ],
        checks=[
            {
                "name": "focused tests",
                "status": status,
                "summary": f"The check was {status}.",
            }
        ],
        criteria_evaluations=[
            {
                "criterion_index": 0,
                "status": "passed",
                "summary": "The criterion appears implemented.",
                "evidence": ["src/example.py"],
            }
        ],
        known_limitations=[],
        questions=[],
    )

    assert not result.success
    assert result.error == "Completed execution results require all checks to pass."


@pytest.mark.asyncio
async def test_completed_result_allows_advisory_check(tool):
    result = await tool.execute(
        outcome="completed",
        summary="The editable artifact is ready with a non-blocking image notice.",
        changes=[
            {"kind": "document", "summary": "Generated the editable deck.", "reference": "index.html"}
        ],
        checks=[
            {
                "name": "optional image sync",
                "status": "skipped",
                "summary": "An optional visual was deferred.",
                "advisory": True,
            },
            {
                "name": "render",
                "status": "passed",
                "summary": "The deck renders successfully.",
            },
        ],
        criteria_evaluations=[
            {
                "criterion_index": 0,
                "status": "passed",
                "summary": "The requested editable deck exists.",
                "evidence": ["index.html"],
            }
        ],
        known_limitations=["One optional image was deferred."],
        questions=[],
    )

    assert result.success
    assert result.raw_output["checks"][0]["advisory"] is True


@pytest.mark.asyncio
async def test_completed_result_rejects_failed_acceptance_criterion(tool):
    result = await tool.execute(
        outcome="completed",
        summary="The implementation still misses one criterion.",
        changes=[
            {
                "kind": "code",
                "summary": "Changed the implementation.",
                "reference": "src/example.py",
            }
        ],
        checks=[
            {
                "name": "focused tests",
                "status": "passed",
                "summary": "The focused tests passed.",
            }
        ],
        criteria_evaluations=[
            {
                "criterion_index": 0,
                "status": "failed",
                "summary": "The response is not backward compatible.",
                "evidence": ["tests/example_test.py"],
            }
        ],
        known_limitations=[],
        questions=[],
    )

    assert not result.success
    assert result.error == "Completed execution results cannot contain failed criteria."


@pytest.mark.asyncio
async def test_blocked_result_allows_failed_acceptance_criterion(tool):
    result = await tool.execute(
        outcome="blocked",
        summary="The required upstream API is unavailable.",
        changes=[],
        checks=[],
        criteria_evaluations=[
            {
                "criterion_index": 0,
                "status": "failed",
                "summary": "The integration cannot be verified while the API is down.",
                "evidence": ["curl: connection refused"],
            }
        ],
        known_limitations=["The upstream API must be restored before retrying."],
        questions=[],
    )

    assert result.success
    assert result.raw_output["outcome"] == "blocked"
    assert result.raw_output["criteriaEvaluations"][0]["status"] == "failed"


@pytest.mark.asyncio
async def test_result_rejects_unknown_criterion_status(tool):
    result = await tool.execute(
        outcome="blocked",
        summary="The execution is blocked.",
        changes=[],
        checks=[],
        criteria_evaluations=[
            {
                "criterion_index": 0,
                "status": "probably",
                "summary": "The criterion state is not valid.",
                "evidence": ["invalid status fixture"],
            }
        ],
        known_limitations=[],
        questions=[],
    )

    assert not result.success
    assert result.error == "Execution result contains an invalid criterion evaluation."


@pytest.mark.asyncio
async def test_result_rejects_duplicate_criterion_indices(tool):
    criterion = {
        "criterion_index": 0,
        "status": "passed",
        "summary": "The criterion is verified.",
        "evidence": ["tests/example_test.py"],
    }
    result = await tool.execute(
        outcome="completed",
        summary="The same criterion was reported twice.",
        changes=[
            {
                "kind": "code",
                "summary": "Changed the implementation.",
                "reference": "src/example.py",
            }
        ],
        checks=[
            {
                "name": "focused tests",
                "status": "passed",
                "summary": "The focused tests passed.",
            }
        ],
        criteria_evaluations=[criterion, criterion],
        known_limitations=[],
        questions=[],
    )

    assert not result.success
    assert result.error == "Criterion indices must be unique."


def test_schema_is_host_neutral(tool):
    schema = tool.to_openai_schema()["function"]

    assert schema["name"] == "report_execution_result"
    assert "organization" not in str(schema).lower()
    assert "jwt" not in str(schema).lower()
    assert "service url" not in str(schema).lower()
    assert schema["parameters"]["additionalProperties"] is False


_DRAFT_CHANGE = {
    "kind": "document",
    "summary": "Delivered an editable 11-slide deck.",
    "reference": "deck/output.pptx",
}
_FAILED_VISUAL_CHECK = {
    "name": "render quality",
    "status": "failed",
    "summary": "Slide 4 still overflows by 30px after repair.",
}


@pytest.mark.asyncio
async def test_partial_result_reports_a_usable_draft_with_remaining_defects(tool):
    result = await tool.execute(
        outcome="partial",
        summary="Delivered the deck as an editable draft; one layout defect remains.",
        changes=[_DRAFT_CHANGE],
        checks=[_FAILED_VISUAL_CHECK],
        criteria_evaluations=[],
        known_limitations=["Slide 4 body text overflows its card by 30px."],
        questions=[],
    )

    assert result.success
    assert result.raw_output["outcome"] == "partial"
    assert result.raw_output["checks"][0]["status"] == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("changes,limitations,error", [
    ([], ["Slide 4 overflows."], "Partial execution results require at least one delivered change."),
    ([_DRAFT_CHANGE], [], "Partial execution results require a known limitation naming what remains unresolved."),
])
async def test_partial_result_requires_a_deliverable_and_a_named_limitation(
    tool, changes, limitations, error,
):
    result = await tool.execute(
        outcome="partial",
        summary="Draft delivered.",
        changes=changes,
        checks=[_FAILED_VISUAL_CHECK],
        criteria_evaluations=[],
        known_limitations=limitations,
        questions=[],
    )

    assert not result.success
    assert result.error == error


@pytest.mark.asyncio
async def test_partial_is_sent_as_blocked_when_the_host_has_not_declared_support():
    tool = ReportExecutionResultTool()
    tool.partial_supported = False
    result = await tool.execute(
        outcome="partial",
        summary="Draft delivered.",
        changes=[_DRAFT_CHANGE],
        checks=[_FAILED_VISUAL_CHECK],
        criteria_evaluations=[],
        known_limitations=["Slide 4 overflows."],
        questions=[],
    )

    assert result.success
    assert result.raw_output["outcome"] == "blocked"
    assert result.raw_output["partial"] is True
    assert result.raw_output["knownLimitations"] == ["Slide 4 overflows."]
