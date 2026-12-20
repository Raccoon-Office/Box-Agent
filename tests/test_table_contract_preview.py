"""An inferred draft can be corrected without weakening a committed contract."""
import copy

import pytest

from box_agent.schema import Message
from box_agent.tools.base import ToolInvocationContext
from box_agent.tools.completion_checks import CompletionContext
from box_agent.tools.file.validate_table_tool import ValidateTableTool


async def case(tmp_path):
    source = tmp_path / "countries.csv"
    source.write_text("country,lifeExp,gdpPercap\nJapan,82.603,31656.06806\nIndia,64.698,2452.210407\n")
    tool = ValidateTableTool(str(tmp_path), allow_full_access=False)
    gate = await tool.create_completion_gate(CompletionContext(
        (Message(role="user", content=f"Compare lifeExp in `{source}`; display two decimals."),),
        lambda: False,
    ))
    fields = {"country": {"type": "text"}, "lifeExp": {"type": "decimal"},
              "gdpPercap": {"type": "decimal", "scale": 4}}
    return tool, gate, source, fields


@pytest.mark.asyncio
async def test_failed_draft_can_be_corrected_then_committed_over_unchanged_original(tmp_path):
    tool, gate, source, fields = await case(tmp_path)
    context = ToolInvocationContext(completion_gate=gate)
    original = source.read_bytes()
    preview = await tool.invoke({"path": str(source), "fields": fields, "dry_run": True}, context=context)
    assert preview.success and preview.raw_output["invalid_records"] == 2
    assert preview.raw_output["dry_run"] is True
    assert not preview.raw_output["contract_bound"]
    assert not gate.contracts and not gate.original_receipts and gate.purpose is None
    assert (await gate.check()).code == "TABLE_VALIDATION_MISSING"
    assert not hasattr(gate, "check_invocation")  # validation state never blocks execution
    corrected = copy.deepcopy(fields)
    corrected["gdpPercap"].pop("scale")
    committed = await tool.invoke({"path": str(source), "fields": corrected}, context=context)
    assert committed.success and committed.raw_output["data_valid"] is True
    assert committed.raw_output["records"] == 2 and await gate.check() is None
    assert source.read_bytes() == original


@pytest.mark.asyncio
async def test_valid_draft_still_requires_a_full_committed_scan(tmp_path):
    tool, gate, source, fields = await case(tmp_path)
    fields["gdpPercap"].pop("scale")
    preview = await tool.invoke({"path": str(source), "fields": fields, "dry_run": True},
                                context=ToolInvocationContext(completion_gate=gate))
    assert preview.success and preview.raw_output["data_valid"]
    assert preview.raw_output["records"] == 2
    assert (await gate.check()).code == "TABLE_VALIDATION_MISSING"


@pytest.mark.asyncio
async def test_draft_cannot_replace_or_relax_a_committed_invalid_contract(tmp_path):
    tool, gate, source, fields = await case(tmp_path)
    context = ToolInvocationContext(completion_gate=gate)
    committed = await tool.invoke({"path": str(source), "fields": fields}, context=context)
    assert committed.success and not committed.raw_output["data_valid"]
    before = gate.snapshot()
    fields["gdpPercap"].pop("scale")
    preview = await tool.invoke({"path": str(source), "fields": fields, "dry_run": True}, context=context)
    assert not preview.success and "TABLE_CONTRACT" in preview.error
    assert gate.snapshot() == before
    # The committed scan's findings stand; invalid input is reported, not a failed task.
    assert gate.receipts[source].invalid_records == 2 and await gate.check() is None


@pytest.mark.asyncio
async def test_changed_input_cannot_be_adopted_between_draft_and_commit(tmp_path):
    tool, gate, source, fields = await case(tmp_path)
    context = ToolInvocationContext(completion_gate=gate)
    assert (await tool.invoke({"path": str(source), "fields": fields, "dry_run": True}, context=context)).success
    source.write_text("country,lifeExp,gdpPercap\nJapan,82.603,1\n")
    result = await tool.invoke({"path": str(source), "fields": fields}, context=context)
    assert not result.success and "TABLE_SOURCE_CHANGED" in result.error
    assert not gate.original_receipts


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["edit_target", "replace_target", "delete_target", "move_target"])
async def test_draft_is_read_only_and_cannot_prepare_file_operations(tmp_path, role):
    tool, gate, source, fields = await case(tmp_path)
    original = source.read_bytes()
    result = await tool.invoke({"path": str(source), "fields": fields, "dry_run": True,
                                "source_mode": role}, context=ToolInvocationContext(completion_gate=gate))
    assert not result.success
    assert not gate.contracts and not gate.source_modes and gate.purpose is None
    assert source.read_bytes() == original
