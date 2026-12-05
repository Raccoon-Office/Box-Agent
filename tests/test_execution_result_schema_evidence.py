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
