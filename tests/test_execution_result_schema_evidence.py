"""The published schema must describe the completed-result evidence contract."""
import pytest
from jsonschema import Draft202012Validator
from box_agent.tools.execution_result_tool import ReportExecutionResultTool


def payload():
    return dict(outcome='completed', summary='Document saved and checked.',
        changes=[dict(kind='document', summary='Saved requested document.', reference='result.pptx')],
        checks=[dict(name='artifact', status='passed', summary='Opened the actual output.', reference='result.pptx')],
        criteria_evaluations=[dict(criterion_index=0, status='passed', summary='Requested artifact is present.', evidence=['result.pptx'])],
        known_limitations=[], questions=[])


@pytest.mark.parametrize('field', ['criteria_evaluations', 'changes', 'checks'])
def test_completed_schema_rejects_empty_required_evidence(field):
    data = payload()
    data[field] = []
    assert list(Draft202012Validator(ReportExecutionResultTool().parameters).iter_errors(data))


def test_valid_completed_schema_still_accepts_observed_evidence():
    assert not list(Draft202012Validator(ReportExecutionResultTool().parameters).iter_errors(payload()))


@pytest.mark.parametrize('outcome', ['blocked', 'needs_input'])
def test_noncompleted_schema_can_report_no_changes_or_criterion_evidence(outcome):
    data = payload()
    data.update(outcome=outcome, changes=[], checks=[], criteria_evaluations=[], questions=['Supply the missing input.'])
    assert not list(Draft202012Validator(ReportExecutionResultTool().parameters).iter_errors(data))


def test_partial_schema_accepts_delivered_draft_without_completed_evidence():
    data = payload()
    data.update(outcome='partial', checks=[], criteria_evaluations=[],
                known_limitations=['Page 2 still has a layout defect.'])
    assert not list(Draft202012Validator(ReportExecutionResultTool().parameters).iter_errors(data))


@pytest.mark.parametrize('field', ['changes', 'known_limitations'])
def test_partial_schema_requires_delivered_change_and_known_limitation(field):
    data = payload()
    data.update(outcome='partial', checks=[], criteria_evaluations=[],
                known_limitations=['Page 2 still has a layout defect.'])
    data[field] = []
    assert list(Draft202012Validator(ReportExecutionResultTool().parameters).iter_errors(data))


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome,extra", [
    ("blocked", {}),
    ("needs_input", {"questions": ["Which region?"]}),
    ("partial", {"changes": [{"reference": "a.md", "summary": "Draft"}],
                 "known_limitations": ["Chart missing"]}),
])
async def test_only_fields_relevant_to_this_outcome_are_needed(outcome, extra):
    tool = ReportExecutionResultTool()
    result = await tool.invoke(dict(outcome=outcome, summary="Work remains.", **extra))
    assert result.success, result.error
    assert result.raw_output["outcome"] == outcome
    assert result.raw_output["changes"] == (
        [{"kind": "other", **extra["changes"][0]}] if "changes" in extra else []
    )
    assert result.raw_output["knownLimitations"] == extra.get("known_limitations", [])
    assert result.raw_output["questions"] == extra.get("questions", [])
    assert result.raw_output["checks"] == result.raw_output["criteriaEvaluations"] == []


@pytest.mark.asyncio
async def test_compact_completed_receipt_matches_explicit_v1_and_preserves_inputs():
    tool = ReportExecutionResultTool()
    full = payload()
    full["changes"][0]["kind"] = "other"
    full["checks"][0]["name"] = full["checks"][0]["summary"]
    expected = await tool.invoke(full)
    compact = payload()
    del compact["questions"], compact["known_limitations"], compact["changes"][0]["kind"]
    compact["checks"][0]["name"] = compact["checks"][0].pop("summary")
    actual = await tool.invoke(compact)
    assert expected.success and actual.success, actual.error
    assert actual.raw_output == expected.raw_output
    assert "kind" not in compact["changes"][0] and "summary" not in compact["checks"][0]


@pytest.mark.parametrize("outcome,missing", [
    ("completed", "changes"), ("completed", "checks"), ("completed", "criteria_evaluations"),
    ("partial", "changes"), ("partial", "known_limitations"), ("needs_input", "questions"),
])
@pytest.mark.asyncio
async def test_omitted_required_evidence_is_rejected_with_actionable_feedback(outcome, missing):
    data = {**payload(), "outcome": outcome, "known_limitations": ["Incomplete"], "questions": ["Which?"]}
    del data[missing]
    tool = ReportExecutionResultTool()
    assert list(Draft202012Validator(tool.parameters).iter_errors(data))
    result = await tool.invoke(data)
    assert not result.success and missing in result.error
