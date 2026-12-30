"""The model supplies business rules, never executable verification code."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import sys

from openpyxl import Workbook, load_workbook
from openpyxl.chart import BarChart, Reference
import pytest

from box_agent.tools.file.verify_excel_tool import VerifyExcelTool
from box_agent.agent import Agent
from box_agent.tools.engine.engine import DefaultToolEngine


def _tool(root):
    return VerifyExcelTool(str(root), allow_full_access=False, python=sys.executable)


@pytest.fixture
def example(tmp_path):
    path = tmp_path / "sales.xlsx"
    (tmp_path / "input.csv").write_text(
        "id,team,qty,price,used\n01,A,2,0.3,3\n02,B,5,2.5,1\n", encoding="utf-8-sig",
    )
    book = Workbook()
    sheet = book.active
    sheet.title = "销售"
    sheet.append(["id", "team", "qty", "price", "used", "available", "amount"])
    sheet.append(["02", "B", 5, 2.5, 1, "=C2-E2", "=MAX(0,F2)*D2"])
    sheet.append(["01", "A", 2, 0.3, 3, "=C3-E3", "=MAX(0,F3)*D3"])
    summary = book.create_sheet("By team")
    summary.append(["Overview"])
    summary.append(["team", "amount"])
    summary.append(["A", "='销售'!G3"])
    summary.append(["B", "='销售'!G2"])
    chart = BarChart()
    chart.add_data(Reference(summary, min_col=2, min_row=3, max_row=4))
    chart.set_categories(Reference(summary, min_col=1, min_row=3, max_row=4))
    summary.add_chart(chart)
    book.save(path)
    return dict(path=path.name, source="input.csv", sheet="销售", key="id",
                rules={"amount": "max(0, available) * price", "available": "qty - used"},
                summary={"sheet": "By team", "by": "team", "sum": ["amount"], "chart": "amount"})


requires_calc = pytest.mark.skipif(
    not (shutil.which(os.getenv("BOX_AGENT_SOFFICE", "")) or shutil.which("soffice") or shutil.which("libreoffice")),
    reason="requires LibreOffice",
)


@requires_calc
@pytest.mark.asyncio
async def test_header_mismatch_explains_row_check_without_approving_a_copy(tmp_path, example):
    from box_agent.tools.base import ToolInvocationContext
    from box_agent.tools.completion_checks import CompletionContext

    tool = _tool(tmp_path)
    gate = await tool.create_completion_gate(CompletionContext((), lambda: False))
    context = ToolInvocationContext(completion_gate=gate)
    path = tmp_path / example["path"]
    copy = tmp_path / "copy.xlsx"
    shutil.copyfile(path, copy)
    book = load_workbook(path)
    book["销售"]["A1"] = "编号"
    book.save(path)
    result = await tool.invoke(example, context=context)
    assert not result.success
    assert result.raw_output["business"] == "incomplete"
    assert "原始列名" in result.content and "最终工作簿" in result.content
    assert (await tool.invoke({**example, "path": copy.name}, context=context)).success
    assert (await gate.check_delivery({path.name})).code == "WORKBOOK_UNVERIFIED"
    mapped = await tool.invoke({**example, "header_map": {"id": "编号"}}, context=context)
    assert mapped.success and mapped.raw_output["business"]["rows"] == 2
    assert not await gate.check_delivery({path.name})
    book["销售"]["A1"] = "id"
    book.save(path)
    wrong_summary = {**example["summary"], "sum": ["qty", "amount"]}
    result = await tool.invoke({**example, "summary": wrong_summary}, context=context)
    assert not result.success and "summary.sum" in result.content and "rules" in result.content
    assert (await tool.invoke(example, context=context)).success
    assert not await gate.check_delivery({path.name})


@requires_calc
@pytest.mark.asyncio
async def test_explicit_headers_check_original_rows_formulas_summary_and_chart(tmp_path, example):
    tool = _tool(tmp_path)
    path = tmp_path / example["path"]
    book = load_workbook(path)
    book["销售"]["A1"] = "编号"
    book["销售"]["C1"] = "数量"
    book["销售"]["G1"] = "金额"
    book["By team"]["A2"] = "组别"
    book["By team"]["B2"] = "合计金额"
    book.save(path)
    args = {**example, "header_map": {"id": "编号", "qty": "数量", "amount": "金额"},
            "summary": {**example["summary"], "header_map": {"team": "组别", "amount": "合计金额"}}}
    original = path.read_bytes()
    result = await tool.invoke(args)
    assert result.success
    business = result.raw_output["business"]
    assert business["rows"] == 2 and business["chart"] == "amount"
    assert business["headers"][0] == "编号" and business["summary_columns"] == ["组别", "合计金额"]
    assert business["group_totals"] == {"A": {"amount": 0}, "B": {"amount": 10}}
    assert path.read_bytes() == original
    assert not (await tool.invoke({**args, "header_map": {"id": "编号"}})).success
    book["销售"]["C2"] = 6
    book.save(path)
    wrong = await tool.invoke(args)
    assert not wrong.success
    assert {"input_mismatch", "cell_mismatch"} <= {x["code"] for x in wrong.raw_output["issues"]}


@requires_calc
@pytest.mark.asyncio
async def test_same_rule_on_another_header_cannot_clear_a_failed_amount(tmp_path):
    from box_agent.tools.base import ToolInvocationContext
    from box_agent.tools.completion_checks import CompletionContext

    (tmp_path / "data.csv").write_text("id,qty,price,discount\nA,2,50,10\n")
    path = tmp_path / "sales.xlsx"
    book = Workbook()
    book.active.append(["id", "qty", "price", "discount", "优惠前金额", "优惠后金额"])
    book.active.append(["A", 2, 50, 10, "=B2*C2+1", "=B2*C2-D2"])
    book.save(path)
    tool = _tool(tmp_path)
    gate = await tool.create_completion_gate(CompletionContext((), lambda: False))
    context = ToolInvocationContext(completion_gate=gate)
    args = dict(path=path.name, source="data.csv", sheet="Sheet", key="id")
    gross = dict(args, header_map={"amount": "优惠前金额"}, rules={"amount": "qty*price"})
    net = dict(args, header_map={"amount": "优惠后金额"}, rules={"amount": "qty*price-discount"})

    failed = await tool.invoke(gross, context=context)
    assert not failed.success and failed.raw_output["issues"][0]["cell"] == "E2"
    assert (await tool.invoke(net, context=context)).success
    issue = await gate.check_delivery({path.name})
    assert issue and issue.code == "WORKBOOK_CHECK_FAILED" and "E2" in issue.message

    book.active["E2"] = "=B2*C2"
    book.save(path)
    assert (await tool.invoke(net, context=context)).success
    assert (await gate.check_delivery({path.name})).code == "WORKBOOK_CHECK_STALE"
    corrected = dict(args, header_map={"gross": "优惠前金额"}, rules={"gross": "qty*price"})
    assert (await tool.invoke(corrected, context=context)).success
    assert not await gate.check_delivery({path.name})


@pytest.mark.asyncio
@pytest.mark.parametrize(("code", "field", "summary"), [
    ("input_mismatch", "qty", False),
    ("cell_mismatch", "amount", True),
    ("chart_mismatch", "amount", True),
])
async def test_mapped_input_summary_and_chart_keep_separate_findings(tmp_path, example, monkeypatch, code, field, summary):
    from box_agent.tools.base import ToolInvocationContext
    from box_agent.tools.completion_checks import CompletionContext

    tool = _tool(tmp_path)
    ctx = CompletionContext((), lambda: False)
    gate = await tool.create_completion_gate(ctx)
    sheet = example["summary"]["sheet"] if summary else example["sheet"]
    report = {"status": "invalid", "issues": [{"code": code, "sheet": sheet, "field": field}]}

    async def worker(directory):
        return dict(report)

    monkeypatch.setattr(tool, "_run", worker)
    original = {**example, "header_map": {field: "原列"}}
    if summary:
        original = {**example, "summary": {**example["summary"], "header_map": {field: "原列"}}}
    assert not (await tool.invoke(original, context=ToolInvocationContext(completion_gate=gate))).success
    gate = await tool.restore_completion_gate(ctx, json.loads(json.dumps(gate.snapshot())))
    context = ToolInvocationContext(completion_gate=gate)
    report = {"status": "valid", "business": {"rows": 2, "groups": 2}, "issues": []}
    assert (await tool.invoke(example, context=context)).success
    issue = await gate.check_delivery({example["path"]})
    assert issue and issue.code == "WORKBOOK_CHECK_FAILED"
    assert (await tool.invoke(original, context=context)).success
    assert not await gate.check_delivery({example["path"]})


@pytest.mark.parametrize("mapping", [
    {"unknown": "备注"}, {"qty": "备注"}, {"qty": "price"}, {"qty": "缺失"},
    {"qty": "数量", "price": "数量"},
])
def test_header_mapping_rejects_unknown_ambiguous_and_shadowed_names(verifier, mapping):
    sheet = Workbook().active
    sheet.append(["id", "qty", "price", "备注", "数量"])
    sheet.append(["A", 1, 3, 2, 4])
    with pytest.raises(ValueError, match="header_map"):
        verifier._index(sheet, "id", ["id", "qty", "price"], header_map=mapping)


@requires_calc
@pytest.mark.asyncio
async def test_field_verification_reuses_only_unchanged_evidence(tmp_path, example):
    tool = _tool(tmp_path)
    path = tmp_path / example["path"]
    original = path.read_bytes()
    result = await tool.invoke(example)
    assert result.success, result
    report = result.raw_output
    assert report["status"] == "valid" and report["reused"] == "none"
    assert report["business"]["rows"] == 2
    assert report["business"]["totals"] == {"available": 3, "amount": 10}
    assert report["business"]["groups"] == 2 and report["business"]["chart"] == "amount"
    assert (await tool.invoke(example)).raw_output["reused"] == "report"
    wrong = {**example, "rules": {**example["rules"], "available": "qty + used"}}
    rejected = await tool.invoke(wrong)
    assert not rejected.success and rejected.raw_output["reused"] == "calculation"
    assert {i["field"] for i in rejected.raw_output["issues"]} == {"available", "amount"}
    assert (await tool.invoke({**example, "refresh": True})).raw_output["reused"] == "none"
    assert path.read_bytes() == original
    source = tmp_path / "input.csv"
    source.write_bytes(source.read_bytes().replace(b"0.3", b"0.4"))
    changed = await tool.invoke(example)
    assert not changed.success and changed.raw_output["reused"] == "calculation"
    assert changed.raw_output["issues"][0]["code"] == "input_mismatch"
    source.write_bytes(source.read_bytes().replace(b"0.4", b"0.3"))
    book = load_workbook(path)
    book["销售"]["F3"] = "=MAX(0,C3-E3)"
    book.save(path)
    wrong_bytes = path.read_bytes()
    bad = await tool.invoke(example)
    assert not bad.success and bad.raw_output["reused"] == "none"
    issue, = bad.raw_output["issues"]
    assert issue["code"] == "cell_mismatch" and issue["field"] == "available"
    assert issue["key"] == "01" and issue["cell"] == "F3" and issue["count"] == 1
    assert issue["actual"] == 0 and issue["expected"] == -1
    assert issue["formula_sample"]["value_by_reference"] == {"C3": 2, "E3": 3}
    assert path.read_bytes() == wrong_bytes


@pytest.mark.asyncio
async def test_verify_rechecks_permissions_and_uses_no_workspace_scripts(tmp_path):
    inside = tmp_path / "inside"
    inside.mkdir()
    path = inside / "file.xlsx"
    Workbook().save(path)
    (inside / "openpyxl.py").write_text("raise RuntimeError('shadow')", encoding="utf-8")
    (inside / "verify_excel.py").write_text("raise RuntimeError('shadow')", encoding="utf-8")
    tool = _tool(inside)
    assert (await tool.invoke({"path": "file.xlsx"})).success
    path.rename(tmp_path / "outside.xlsx")
    path.symlink_to(tmp_path / "outside.xlsx")
    assert not (await tool.invoke({"path": "file.xlsx"})).success
    path.unlink()
    Workbook().save(path)
    for key in ("source", "preserve"):
        args = {"path": "file.xlsx", key: "../outside.xlsx"}
        if key == "source":
            args.update(source="../input.csv", sheet="Sheet", key="id", rules={"x": "a"})
            (tmp_path / "input.csv").write_text("id,a\n1,2\n", encoding="utf-8")
        denied = await tool.invoke(args)
        assert not denied.success and "outside" in denied.error.lower()
    assert (await tool.invoke({"path": "file.xlsx"})).success


@pytest.mark.asyncio
async def test_reuse_rechecks_current_requirements_and_source_scan(tmp_path, example, monkeypatch):
    from box_agent.schema import Message
    from box_agent.tool_result_storage import ToolResultStorage
    from box_agent.tools.base import ToolInvocationContext
    from box_agent.tools.completion_checks import CompletionContext
    from box_agent.tools.file.validate_table_tool import ValidateTableTool

    validator = ValidateTableTool(str(tmp_path))
    request = Message(role="user", content="按 input.csv 汇总并保留原件")
    gate = await validator.create_completion_gate(CompletionContext((request,), lambda: False))
    fields = {name: {"type": "text"} for name in ["id", "team", "qty", "price", "used"]}
    scan = {"path": "input.csv", "fields": fields}
    tc = ToolInvocationContext(completion_gate=gate)
    assert (await validator.invoke({**scan, "dry_run": True}, context=tc)).success
    tool = _tool(tmp_path)
    calls = []

    async def inspect(directory):
        calls.append(directory)
        return {"status": "valid", "issues": [], "business": {"rows": 2, "groups": 2},
                "text_review": {"cells": {"A1": "read me"}, "truncated": True}}

    monkeypatch.setattr(tool, "_run", inspect)
    context = ToolInvocationContext(capability_gates=(gate,))
    first = await tool.invoke(example, context=context)
    evidence = first.raw_output["acceptance"]
    delivered = ToolResultStorage(tmp_path).prepare_delivery(
        tool_call_id="verify", session_id="first", content=first.content, error=first.error,
        raw_output=first.raw_output, model_content=first.content,
        original_model_content=first.content, event_metadata={},
    )
    assert first.success and delivered.model_content == first.content
    assert delivered.raw_output == json.loads(first.content)
    assert "criteria" not in evidence
    assert "groups" in evidence["verified"] and "chart_links" not in evidence["verified"]
    assert "dry_run=false" in str(evidence["review"]) and "截断" in str(evidence["review"])
    assert (await gate.check()).code == "TABLE_VALIDATION_MISSING"
    assert (await validator.invoke(scan, context=tc)).success
    second = await tool.invoke(example, context=context)
    assert len(calls) == 1 and second.raw_output["reused"] == "report"
    updated = second.raw_output["acceptance"]
    assert "criteria" not in updated and "dry_run" not in str(updated["review"])
    assert "source_scan_unchanged" in updated["verified"]
    assert gate.input_status(tmp_path / "input.csv", "changed") == "changed"
    assert "source_scan_unchanged" not in evidence["verified"]


@pytest.mark.parametrize("version", [1, 2, 3])
@pytest.mark.parametrize("skill_name", ["data-analysis-workflow", "xlsx"])
def test_excel_is_delivered_on_skill_activation(tmp_path, version, skill_name):
    tool = _tool(tmp_path)
    agent = Agent(llm_client=object(), system_prompt="test", tools=[tool],
                  workspace_dir=str(tmp_path), tool_interface_version=version)
    exposure = agent.mcp_tool_exposure
    engine = DefaultToolEngine(tools=agent.tools, tool_exposure=exposure)
    first = engine.prepare_tools()
    assert tool.name not in first.targets
    bootstrap = [json.loads(item) for item in exposure.pending_bootstrap_descriptions()]
    if version == 3:
        directory, = bootstrap
        assert set(directory) == {"tool_catalog"} and tool.name in directory["tool_catalog"]["local"]
    else:
        assert not bootstrap
    skill = Path(__file__).resolve().parents[1] / "box_agent/skills/data-analysis-workflow/SKILL.md"
    instructions = skill.read_text(encoding="utf-8")
    assert tool.name in instructions
    agent.activate_skill_instructions(skill_name, instructions)
    second = engine.prepare_tools()
    if version == 1:
        assert tool.name in second.targets
    else:
        descriptions = [json.loads(item) for item in exposure.pending_bootstrap_descriptions()]
        assert any(d.get("name") == tool.name and d["input_schema"] == tool.parameters for d in descriptions)
        assert first.definitions == second.definitions


@pytest.fixture
def verifier(monkeypatch):
    scripts = Path(__file__).resolve().parents[1] / "box_agent/skills/data-analysis-workflow/scripts"
    monkeypatch.syspath_prepend(str(scripts))
    import verify_excel
    return verify_excel


@pytest.mark.parametrize("expression", [
    "open('test')", "x.real", "x[0]", "sum([x])", "2 ** 300", "lambda: 5", "3e900",
    "x/0", "abs(x=4)", "340 - unknown", "output + 1", "'text'", "1+" * 75 + "1",
])
def test_rules_cannot_run_code_or_accept_invalid_math(verifier, expression):
    with pytest.raises(ValueError):
        verifier.RowRules({"output": expression}, ["x"]).evaluate({"x": "1"})


def test_rules_use_decimal_fields_and_resolve_dependencies(verifier):
    from decimal import Decimal

    rules = verifier.RowRules({
        "amount": "round(billable * price, 2)",
        "billable": "min(5, max(0, ceil(units/2) - abs(offset) + floor(-0.4)))",
    }, ["units", "price", "offset"])
    result = rules.evaluate({"price": "1.005", "units": "5", "offset": "-1"})
    assert result["amount"] == Decimal("1.01")


@pytest.fixture
def measured(tmp_path, example, verifier, monkeypatch):
    path = tmp_path / "sales.xlsx"
    values = load_workbook(path)
    values["销售"]["F2"], values["销售"]["F3"] = 4, -1
    values["销售"]["G2"], values["销售"]["G3"] = 10, 0
    values["By team"]["B3"], values["By team"]["B4"] = 0, 10
    monkeypatch.setattr(verifier, "_calculation", lambda path, stack: values)
    options = {**example, "path": str(path), "source": str(tmp_path / "input.csv")}
    return path, options, values


@requires_calc
@pytest.mark.asyncio
async def test_summary_condition_tracks_the_group_after_an_input_edit(tmp_path, example):
    tool = _tool(tmp_path)
    path = tmp_path / example["path"]
    book = load_workbook(path)
    summary = book["By team"]
    for row in (3, 4):
        summary[f"B{row}"] = f'=SUMIF(销售!$B$2:$B$3,销售!$B${6-row}&"",销售!$G$2:$G$3)'
    book.save(path)
    saved = path.read_bytes()
    # The totals happen to match until the user edits the category on a detail row.
    result = await tool.invoke(example)
    assert result.success and path.read_bytes() == saved
    review = " ".join(result.raw_output["acceptance"]["review"])
    assert all(word in review for word in ("By team", "B3", "销售", "A3", "排序"))
    book["销售"]["B2"], book["销售"]["B3"] = "A", "B"
    (tmp_path / "input.csv").write_text("id,team,qty,price,used\n01,B,2,0.3,3\n02,A,5,2.5,1\n")
    book.save(path)
    broken = await tool.invoke(example)
    assert not broken.success and any(i["code"] == "cell_mismatch" for i in broken.raw_output["issues"])
    for row in (3, 4):
        summary[f"B{row}"] = f"=SUMIF(销售!$B$2:$B$3,$A{row},销售!$G$2:$G$3)"
    book.save(path)
    repaired = await tool.invoke(example)
    assert repaired.success and "排序" not in str(repaired.raw_output["acceptance"]["review"])


@pytest.mark.parametrize("formula,flag", [
    ("=SUMIFS('销售'!G2:G3,'销售'!B2:B3,'销售'!B3)", True),
    ("=SUMIF('销售'!B2:B3,'销售'!B3,'销售'!G2:G3)", True),
    ("=SUMIF('销售'!B2:B3,$A3,'销售'!G2:G3)", False),
    ('=SUMIF(销售!B2:B3,"销售!B3",销售!G2:G3)', False),
    ("=SUMIF(销售!B2:B3,Other!B3,销售!G2:G3)", False),
    ("=SUMIF(销售!B2:B3,销售!B1,销售!G2:G3)", False),
    ("=SUMIF(销售!B2:B3,销售!B9,销售!G2:G3)", False),
    ("=SUMIF(销售!B2:B3,销售!A3,销售!G2:G3)", False),
    ("=SUMIF(销售!B2:B3,销售!B3&$A3,销售!G2:G3)", False),
])
def test_only_identifiable_detail_criteria_trigger_editability_review(measured, verifier, formula, flag):
    path, options, _ = measured
    book = load_workbook(path)
    book["By team"]["B3"] = formula
    book.save(path)
    report = verifier.verify(options)
    assert report["status"] == "valid"
    assert bool(report["business"].get("group_criterion_review")) == flag


@pytest.mark.parametrize("formula,error,hint", [
    ("=CEILING.MATH(C2-E2,1)", "#NAME?", "_xlfn.CEILING.MATH"),
    ("='销售'C2-'销售'E2", "#VALUE!", "'销售'!C2"),
    ("=_xlfn.CEILING.MATH(C2-E2,1)", "#NAME?", None),
    ('=IF(C2=1,"CEILING.MATH(",UNKNOWN())', "#NAME?", None),
    ("=CEILING.MATH(C2-E2,1)", "#VALUE!", None),
    ("='销售'!C2-'销售'!E2", "#VALUE!", None),
])
def test_calculation_hint_requires_the_matching_error_and_formula(measured, verifier, formula, error, hint):
    path, options, values = measured
    book = load_workbook(path)
    book["销售"]["F2"] = formula
    book.save(path)
    values["销售"]["F2"] = error
    original = path.read_bytes()
    report = verifier.verify(options)
    failure = next(i for i in report["issues"] if i["code"] == "formula_error")
    assert report["status"] == "invalid" and path.read_bytes() == original
    if hint:
        assert hint in failure["formula_hint"]
    else:
        assert "formula_hint" not in failure


@requires_calc
@pytest.mark.asyncio
async def test_summary_reference_hint_reaches_agent_and_clears_after_repair(tmp_path, example):
    tool = _tool(tmp_path)
    path = tmp_path / example["path"]
    book = load_workbook(path)
    book["销售"].title = "Store's data"
    example["sheet"] = "Store's data"
    summary = book["By team"]
    for row in (3, 4):
        summary[f"B{row}"] = f"=SUMIF('Store''s data'!$B$2:$B$3,A{row},'Store''s data'!$H$2:$H$3)"
    book.save(path)
    original = path.read_bytes()
    result = await tool.invoke(example)
    assert not result.success
    issue = json.loads(result.content)["issues"][0]
    assert issue["cell"] == "B4" and issue["code"] == "cell_mismatch"
    assert "'Store''s data'!H（无表头）" in issue["reference_hint"]
    assert "'Store''s data'!G（amount）" in issue["reference_hint"]
    assert path.read_bytes() == original

    for row in (3, 4):
        cell = summary[f"B{row}"]
        cell.value = cell.value.replace("$H$", "$G$")
    book.save(path)
    repaired = await tool.invoke(example)
    assert repaired.success and "reference_hint" not in repaired.content


@pytest.mark.parametrize("formula, expected", [
    ("=SUMIF('销售'!$B$2:$B$3, A4, '销售'!$H$2:$H$3)", ["'销售'!H（无表头）", "'销售'!G（金额）"]),
    ("=sumifs(销售!$F:$F,销售!$B:$B,A4)", ["'销售'!F（available）", "'销售'!G（金额）"]),
    ("=SUMIF(销售!C2:C3,A4,销售!G2:G3)", ["'销售'!C（qty）", "'销售'!B（team）"]),
    ("=SUMIF(B2:B3,A4,G2:G3)", ["'By team'!B（amount）", "'销售'!B（team）", "'By team'!G（无表头）", "'销售'!G（金额）"]),
])
def test_summary_mismatch_names_actual_and_expected_columns(measured, verifier, formula, expected):
    path, options, values = measured
    book = load_workbook(path)
    book["销售"]["G1"] = "金额"
    options["header_map"] = {"amount": "金额"}
    book["By team"]["B4"] = formula
    book.save(path)
    values["By team"]["B4"] = 0
    report = verifier.verify(options)
    assert report["status"] == "invalid"
    issue, = report["issues"]
    assert issue["code"] == "cell_mismatch" and issue["expected"] == 10 and issue["actual"] == 0
    assert all(text in issue["reference_hint"] for text in expected)
    assert issue["formula_sample"]["formula"] == formula


@pytest.mark.parametrize("formula", [
    "=SUMIF(销售!B2:B3,A4,销售!G2:G3)",
    "=SUMIF(销售!B2:B3,A4,other_range)",
    "=SUMIF(销售!B2:B3,A4,销售!F2:G3)",
    "=ROUND(SUMIF(销售!B2:B3,A4,销售!F2:F3),2)",
    "=SUMIFS(销售!F2:F3,销售!B2:B3,A4,销售!C2:C3,1)",
])
def test_summary_mismatch_does_not_guess_for_matching_or_ambiguous_references(measured, verifier, formula):
    path, options, values = measured
    book = load_workbook(path)
    book["By team"]["B4"] = formula
    book.save(path)
    values["By team"]["B4"] = 0
    issue, = verifier.verify(options)["issues"]
    assert issue["code"] == "cell_mismatch" and "reference_hint" not in issue


def test_verification_reports_formula_counts_without_certifying_prose(measured, verifier):
    path, options, _ = measured
    book = load_workbook(path)
    book.create_sheet("Notes")["A1"] = "The summary has 99 formulas."
    book.save(path)
    report = verifier.verify(options)
    assert report["status"] == "valid"
    assert report["formulas_by_sheet"] == {"销售": 4, "By team": 2, "Notes": 0}
    assert sum(report["formulas_by_sheet"].values()) == report["formula_check"]["count"]
    assert "explanatory text" in report["not_checked"]


@pytest.mark.parametrize("cached,valid", [(None, True), (10, True), (0, False), (9.99, False), ("10", False)])
def test_saved_formula_cache_is_checked_separately_from_recalculation(measured, verifier, cached, valid):
    from zipfile import ZipFile
    from xml.etree import ElementTree as ET

    path, options, _ = measured
    if cached is not None:
        with ZipFile(path) as src:
            parts = {key: src.read(key) for key in src.namelist()}
        name = "xl/worksheets/sheet2.xml"
        root = ET.fromstring(parts[name])
        cell = root.find(".//{*}c[@r='B4']")
        if isinstance(cached, str):
            cell.set("t", "str")
        cell.find("{*}v").text = str(cached)
        parts[name] = ET.tostring(root)
        with ZipFile(path, "w") as dest:
            for key, data in parts.items():
                dest.writestr(key, data)
    before = path.read_bytes()
    result = verifier.verify(options)
    assert path.read_bytes() == before
    assert result["formula_check"]["errors"] == 0
    assert result["status"] == ("valid" if valid else "invalid")
    assert result["saved_cache"]["present"] == int(cached is not None)
    if not valid:
        issue, = result["issues"]
        assert issue["code"] == "saved_cache_mismatch" and issue["cell"] == "B4"
        assert issue["cached"] == cached and issue["recalculated"] == 10


def test_explanations_keep_text_and_formula_evidence(measured, verifier):
    path, options, values = measured
    book = load_workbook(path)
    book.create_sheet("Notes").append(["量为零就不计费", "=A1"])
    book.save(path)
    options["text_sheet"] = "Notes"
    options["rules"] = {"available": "qty - used", "amount": "max(0, price - available)"}
    report = verifier.verify(options)
    assert report["text_review"]["cells"]["A1"] == "量为零就不计费"
    assert report["text_formulas"]["B1"] == "=A1"
    assert {"code": "missing_recalculated_sheet", "sheet": "Notes"} in report["issues"]
    assert "explanatory text" in report["not_checked"]
    values.create_sheet("Notes")["B1"] = "量为零就不计费"
    assert not any(i["code"] == "missing_recalculated_sheet" for i in verifier.verify(options)["issues"])


@pytest.mark.parametrize("change, expected", [
    ("summary", "cell_mismatch"), ("chart", "chart_mismatch"), ("hardcode", "missing_formula"),
    ("duplicate_csv", "invalid_comparison"), ("duplicate_book", "invalid_comparison"),
    ("extra", "invalid_comparison"), ("missing", "invalid_comparison"), ("price_type", "input_mismatch"),
    ("calculation_error", "formula_error"), ("summary_error", "formula_error"),
])
def test_rejects_incomplete_or_wrong_evidence(measured, verifier, change, expected):
    path, options, values = measured
    book = load_workbook(path)
    sheet = book["销售"]
    if change == "summary":
        values["By team"]["B3"], values["By team"]["B4"] = 10, 0
    elif change == "chart":
        book["By team"]._charts[0].series[0].val.numRef.f = "'By team'!$A$3:$A$4"
    elif change == "hardcode":
        sheet["F2"] = 4
    elif change == "duplicate_csv":
        with Path(options["source"]).open("a", encoding="utf-8") as stream:
            stream.write("02,B,5,2.5,1\n")
    elif change == "duplicate_book":
        sheet["A3"] = "02"
    elif change == "extra":
        sheet["A4"] = "03"
    elif change == "missing":
        sheet.delete_rows(3)
    elif change == "price_type":
        sheet["D2"] = "2.5"
    elif change == "calculation_error":
        values["销售"]["F2"] = "#N/A"
    elif change == "summary_error":
        values["By team"]["B3"] = "#REF!"
    book.save(path)
    report = verifier.verify(options)
    assert report["status"] == "invalid"
    assert report["issues"][0]["code"] == expected


def test_unavailable_calculator_never_certifies_formulas(measured, verifier, monkeypatch):
    def unavailable(*args):
        raise ValueError("calculator unavailable")

    monkeypatch.setattr(verifier, "_calculation", unavailable)
    report = verifier.verify(measured[1])
    assert report["status"] == "unverified"
    assert report["formula_check"]["reason"] == "calculator unavailable"


@pytest.mark.asyncio
async def test_failed_invocation_is_local_and_cannot_seed_cache(tmp_path, example, monkeypatch):
    tool = _tool(tmp_path)
    path = tmp_path / example["path"]
    attempts = 0

    async def check(directory):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("calculator timed out")
        if attempts == 2:
            path.write_bytes(b"changed")
        return {"status": "valid", "issues": []}

    monkeypatch.setattr(tool, "_run", check)
    assert not (await tool.invoke({"path": str(path), "rules": {"amount": "x"}})).success
    assert not (await tool.invoke({**example, "unexpected": "ignored?"})).success
    assert "timed out" in (await tool.invoke(example)).error
    raw = path.read_bytes()
    assert "changed" in (await tool.invoke(example)).error
    path.write_bytes(raw)
    assert (await tool.invoke(example)).success and attempts == 3
    assert (await tool.invoke(example)).success and attempts == 3


@pytest.mark.asyncio
async def test_only_verified_target_is_recorded_and_repeats_are_advisory(tmp_path):
    from box_agent.tools.engine.budget import ToolBudgetState

    tool = _tool(tmp_path)
    for name in ("one.xlsx", "two.xlsx"):
        Workbook().save(tmp_path / name)
    budget = ToolBudgetState({}, None, 3)
    outputs = [str(tmp_path / name) for name in ("one.xlsx", "two.xlsx")]
    budget.deliverable_verified_since_write = dict.fromkeys(outputs, False)
    budget.execution_review.pending["case"] = set(outputs)
    args = {"path": "one.xlsx"}
    for _ in range(2):
        outcome = await tool.invoke(args)
        budget.observe_completed_call(tool.name, args, outcome, workspace_dir=str(tmp_path))
    assert not any(budget.deliverable_verified_since_write.values())  # No visual QA credit.
    assert budget.execution_review.verified == {outputs[0]}
    assert len(budget.pending_deliverable_guidance) == 1
    assert not tool.ends_turn_after_success(outcome)
    (tmp_path / "one.xlsx").write_bytes(b"broken")
    failed = await tool.invoke(args)
    budget.observe_completed_call(tool.name, args, failed, workspace_dir=str(tmp_path))
    assert not failed.success and not budget.execution_review.verified
    assert not any(budget.deliverable_verified_since_write.values())


@pytest.mark.asyncio
async def test_append_only_and_structural_scope(tmp_path):
    tool = _tool(tmp_path)
    source, output = tmp_path / "original.xlsx", tmp_path / "copy.xlsx"
    book = Workbook()
    book.active["A1"] = "unchanged"
    book.save(source)
    book.active["A2"] = "new"
    book.save(output)
    args = {"path": output.name, "preserve": source.name}
    valid = await tool.invoke(args)
    assert valid.success and valid.raw_output["business"] == "not_requested"
    book.active["A1"] = "different"
    book.save(source)
    failed = await tool.invoke(args)
    assert not failed.success and failed.raw_output["issues"][0]["code"] == "changed_source_cell"


def test_only_official_skill_resources_can_override_packaged_script(tmp_path):
    root = tmp_path / "managed"
    official = root / "xlsx/scripts/verify_excel.py"
    other = tmp_path / "user" / "verify_excel.py"
    merged = root / "data-analysis-workflow/scripts/verify_excel.py"
    resources = {"xlsx": official}
    tool = VerifyExcelTool(str(tmp_path), builtin_skills_dir=root,
                           skill_resource=lambda name, path: resources.get(name))
    assert tool._script() == official
    resources["data-analysis-workflow"] = merged
    assert tool._script() == merged
    tool._skill_resource = lambda *_: other
    assert tool._script() == _tool(tmp_path)._script()


@pytest.mark.parametrize("change, expected", [
    ("合计", None), ("Grand Total", None), ("wrong_sum", "cell_mismatch"),
    ("constant", "missing_formula"), ("chart", "chart_mismatch"),
    ("unrelated", "invalid_comparison"), ("misplaced", "invalid_comparison"),
    ("missing_group", "invalid_comparison"), ("duplicate", "invalid_comparison"),
])
def test_summary_footer_is_checked_separately_from_groups(measured, verifier, change, expected):
    path, options, values = measured
    book = load_workbook(path)
    summary = book["By team"]
    label = {"Grand Total": "Grand Total", "unrelated": "C"}.get(change, "合计")
    summary.append([label, 10 if change == "constant" else "=SUM(B3:B4)"])
    values["By team"].append([label, 9 if change == "wrong_sum" else 10])
    if change == "chart":
        summary._charts[0].series[0].val.numRef.f = "'By team'!$B$3:$B$5"
    elif change == "misplaced":
        summary["A4"], summary["A5"] = label, "B"
    elif change == "missing_group":
        summary.delete_rows(4)
    elif change == "duplicate":
        summary.append(["总计", "=B5"])
    book.save(path)
    report = verifier.verify(options)
    if expected:
        assert report["status"] == "invalid"
        assert report["issues"][0]["code"] == expected
    else:
        assert report["status"] == "valid"
        assert report["business"]["total_row"] == 5
        assert report["business"]["groups"] == 2 and report["business"]["chart"] == "amount"


def test_real_group_named_total_is_not_a_footer(measured, verifier):
    path, options, values = measured
    source = Path(options["source"])
    source.write_bytes(source.read_bytes().replace(b"02,B,", b"02,Total,"))
    book = load_workbook(path)
    book["销售"]["B2"] = book["By team"]["A4"] = "Total"
    book.save(path)
    report = verifier.verify(options)
    assert report["status"] == "valid" and report["business"]["groups"] == 2
    assert "total_row" not in report["business"]


@pytest.mark.asyncio
@requires_calc
async def test_verified_scope_and_text_are_reusable_without_a_second_checker(tmp_path, example):
    path = tmp_path / example["path"]
    book = load_workbook(path)
    notes = book.create_sheet("Notes")
    notes.append(["An explanation to compare with the rules", "=1+2"])
    book.save(path)
    tool = _tool(tmp_path)
    structural = await tool.invoke({"path": path.name})
    assert structural.success
    assert "逐行" in str(structural.raw_output["acceptance"]["review"]) and "source" in structural.content
    assert "text_review" not in structural.raw_output
    args = {**example, "text_sheet": "Notes"}
    result = await tool.invoke(args)
    assert result.success
    report = json.loads(result.content)
    assert report["reused"] == "calculation"
    assert report["business"]["key"] == "id"
    assert report["business"]["rules"] == example["rules"]
    assert report["business"]["summary"] == example["summary"]
    assert report["text_review"] == {
        "sheet": "Notes", "cells": {"A1": "An explanation to compare with the rules"}, "truncated": False,
    }
    assert "explanatory text" in report["not_checked"]
    assert "next_step" not in report
    assert "rules" in report["acceptance"]["verified"]
    assert "说明文字" in str(report["acceptance"]["review"])
    again = await tool.invoke(args)
    assert again.raw_output["reused"] == "report" and again.raw_output["text_review"] == report["text_review"]
    bad = await tool.invoke({**args, "rules": {**example["rules"], "available": "qty + used"}})
    assert not bad.success and bad.raw_output["acceptance"]["failed"]
    missing = await tool.invoke({**args, "text_sheet": "Absent"})
    assert not missing.success and "text_review" not in missing.raw_output
    assert (await tool.invoke(args)).success


def test_optional_text_readback_marks_truncation(measured, verifier):
    path, options, _ = measured
    book = load_workbook(path)
    notes = book.create_sheet("Notes")
    notes.append(["long" * 3000])
    book.save(path)
    report = verifier.verify({**options, "text_sheet": "Notes"})
    text = report["text_review"]
    assert text["truncated"] and 0 < len(text["cells"]["A1"]) <= 3000
    assert "explanatory text" in report["not_checked"]


@pytest.mark.asyncio
async def test_version_and_permissions_are_checked_on_delivery_and_after_resume(tmp_path, example, monkeypatch):
    from box_agent.tools.base import ToolInvocationContext
    from box_agent.tools.completion_checks import CompletionContext

    tool = _tool(tmp_path)
    context = CompletionContext((), lambda: False)
    gate = await tool.create_completion_gate(context)

    async def worker(directory):
        return {"status": "valid", "issues": [], "business": {"rows": 2}}

    monkeypatch.setattr(tool, "_run", worker)
    assert (await tool.invoke(example, context=ToolInvocationContext(completion_gate=gate))).success
    await gate.check_invocation("publish_artifact", {"path": "sales.xlsx"})
    gate = await tool.restore_completion_gate(context, json.loads(json.dumps(gate.snapshot())))
    assert not await gate.check()
    for name in ("source", "path"):
        path = tmp_path / example[name]
        original, stat = path.read_bytes(), path.stat()
        path.write_bytes(bytes([original[0] ^ 1]) + original[1:])
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        assert (await gate.check()).code == "WORKBOOK_CHECK_STALE"
        if name == "path":
            assert (await tool.invoke({"path": example[name]}, context=ToolInvocationContext(completion_gate=gate))).success
            assert (await gate.check()).code == "WORKBOOK_CHECK_STALE"  # Rows still refer to original bytes.
        path.write_bytes(original)
        assert (await tool.invoke(example, context=ToolInvocationContext(completion_gate=gate))).success
        assert not await gate.check()
    monkeypatch.setattr(tool, "_validate_readable_file", lambda *a, **kw: "denied")
    assert (await gate.check()).code == "WORKBOOK_CHECK_STALE"


@pytest.mark.asyncio
async def test_verified_copy_can_replace_output_only_for_the_checked_scope(tmp_path, example, monkeypatch):
    from box_agent.tools.base import ToolInvocationContext
    from box_agent.tools.completion_checks import CompletionContext

    tool = _tool(tmp_path)
    gate = await tool.create_completion_gate(CompletionContext((), lambda: False))
    ctx = ToolInvocationContext(completion_gate=gate)

    async def check(directory):
        return {"status": "valid", "issues": [], "business": {"rows": 2}}

    monkeypatch.setattr(tool, "_run", check)
    assert (await tool.invoke(example, context=ctx)).success
    output, checked = tmp_path / example["path"], tmp_path / "checked.xlsx"
    checked.write_bytes(output.read_bytes() + b"version 2")
    assert (await tool.invoke({"path": checked.name}, context=ctx)).success
    shutil.copyfile(checked, output)
    assert (await gate.check_delivery({output.name})).code == "WORKBOOK_CHECK_STALE"
    assert (await tool.invoke(dict(example, path=checked.name), context=ctx)).success
    checked.unlink()
    assert not await gate.check()
    (tmp_path / example["source"]).write_text("another version")
    assert (await gate.check()).code == "WORKBOOK_CHECK_STALE"


def _receipt(path="sales.xlsx"):
    return {
        "outcome": "completed", "summary": "ready",
        "changes": [{"reference": path, "summary": "exported"}],
        "checks": [{"name": "check", "status": "passed"}],
        "criteria_evaluations": [
            {"criterion_index": 0, "status": "passed", "summary": "checked", "evidence": ["all fine"]},
        ],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(("code", "scope"), [
    ("formula_error", "structure"), ("saved_cache_mismatch", "structure"),
    ("missing_formula", "rows"), ("cell_mismatch", "rows"), ("input_mismatch", "rows"),
    ("chart_mismatch", "chart"), ("invalid_chart_reference", "structure"),
])
async def test_current_output_findings_reach_both_completion_paths(tmp_path, example, monkeypatch, code, scope):
    from box_agent.tools.base import ToolInvocationContext
    from box_agent.tools.completion_checks import CompletionChecks, CompletionContext
    from box_agent.tools.execution_result_tool import ReportExecutionResultTool

    tool = _tool(tmp_path)
    receipt = ReportExecutionResultTool()
    tools = {tool.name: tool, receipt.name: receipt}
    checks = await CompletionChecks.create(tools, CompletionContext((), lambda: False))
    gate = checks.gates.get(tool.name)
    context = ToolInvocationContext(completion_gate=gate, capability_gates=tuple(checks.gates.values()))
    bad = {"code": code, "sheet": "销售", "cell": "F3", "field": "available"}
    report = {"status": "invalid", "issues": [bad]}

    async def worker(directory):
        return dict(report)

    monkeypatch.setattr(tool, "_run", worker)
    failed = await tool.invoke(example, context=context)
    assert not failed.success
    uri = (tmp_path / example["path"]).as_uri()
    assert not (await receipt.invoke(_receipt(uri), context=context)).success
    rejected = await receipt.invoke(_receipt("./sales.xlsx"), context=context)
    assert not rejected.success and code in rejected.error
    issues = await checks.check()
    assert len(issues) == 1 and code in issues[0].message and issues[0].advisory
    assert (await receipt.invoke(_receipt("other/sales.xlsx"), context=context)).success
    assert not await checks.check()
    assert not (await receipt.invoke(_receipt(), context=context)).success
    partial = {**_receipt(), "outcome": "partial", "known_limitations": ["F3 needs review"]}
    assert (await receipt.invoke(partial, context=context)).success
    assert not await checks.check()
    report = {"status": "valid", "issues": [], "saved_cache": {"present": 0}}
    if scope != "structure":
        assert (await tool.invoke({"path": "sales.xlsx"}, context=context)).success
        assert not (await receipt.invoke(_receipt(), context=context)).success
        if scope == "chart":
            report["business"] = {"rows": 2, "groups": 2}
            no_chart = {**example, "summary": {k: v for k, v in example["summary"].items() if k != "chart"}}
            assert (await tool.invoke(no_chart, context=context)).success
            assert not (await receipt.invoke(_receipt(), context=context)).success
    report["business"] = {"rows": 2, "groups": 2, "chart": "amount"}
    assert (await tool.invoke(example, context=context)).success
    assert (await receipt.invoke(_receipt(), context=context)).success
    assert not await checks.check()


@pytest.mark.asyncio
async def test_unknown_calculation_or_incomplete_comparison_is_not_a_confirmed_defect(tmp_path, example, monkeypatch):
    from box_agent.tools.base import ToolInvocationContext
    from box_agent.tools.completion_checks import CompletionContext

    tool = _tool(tmp_path)
    gate = await tool.create_completion_gate(CompletionContext((), lambda: False))
    context = ToolInvocationContext(completion_gate=gate)
    reports = iter([
        {"status": "unverified", "issues": [], "formula_check": {"status": "unverified"}},
        {"status": "invalid", "business": "incomplete", "issues": [{"code": "invalid_comparison"}]},
        {"status": "valid", "issues": []},
        {"status": "valid", "business": {"rows": 2}, "issues": []},
    ])

    async def run(directory):
        return next(reports)

    monkeypatch.setattr(tool, "_run", run)
    for _ in range(2):
        result = await tool.invoke(example, context=context)
        assert not result.success and result.raw_output["acceptance"]["failed"] == []
        assert (await gate.check_delivery({"sales.xlsx"})).code == "WORKBOOK_UNVERIFIED"
    assert (await tool.invoke({"path": "sales.xlsx"}, context=context)).success
    assert (await gate.check()).code == "WORKBOOK_UNVERIFIED"
    source = tmp_path / example["source"]
    original = source.read_bytes()
    source.write_bytes(original + b"\n")
    assert (await gate.check()).code == "WORKBOOK_CHECK_STALE"
    source.write_bytes(original)
    legacy = gate.snapshot()
    records = legacy["records"][str(tmp_path / example["path"])]
    records["summary"] = {"unverified": records["summary"]["unverified"]}
    restored = await tool.restore_completion_gate(CompletionContext((), lambda: False), legacy)
    assert (await restored.check()).code == "WORKBOOK_UNVERIFIED"
    assert (await tool.invoke(example, context=context)).success
    assert not await gate.check()


@pytest.mark.asyncio
@pytest.mark.parametrize(("finding", "expected"), [
    ({"code": "invalid_comparison"}, "WORKBOOK_UNVERIFIED"),
    ({"code": "cell_mismatch", "sheet": "By team", "cell": "B3", "field": "amount"}, "WORKBOOK_CHECK_FAILED"),
])
async def test_current_comparison_precedes_an_older_formula_failure(tmp_path, example, monkeypatch, finding, expected):
    from box_agent.tools.base import ToolInvocationContext
    from box_agent.tools.completion_checks import CompletionContext

    tool = _tool(tmp_path)
    context = CompletionContext((), lambda: False)
    gate = await tool.create_completion_gate(context)
    reports = iter([
        {"status": "invalid", "business": "incomplete", "issues": [{"code": "formula_error", "cell": "F2"}]},
        {"status": "invalid", "business": "incomplete", "issues": [finding]},
        {"status": "valid", "business": {"rows": 2, "groups": 2}, "issues": []},
    ])

    async def run(directory):
        return next(reports)

    monkeypatch.setattr(tool, "_run", run)
    path = tmp_path / example["path"]
    assert not (await tool.invoke(example, context=ToolInvocationContext(completion_gate=gate))).success
    assert (await gate.check_delivery({path.name})).code == "WORKBOOK_CHECK_FAILED"
    book = load_workbook(path)
    book.active["F2"] = "=SUM(C2,-E2)"
    book.save(path)
    assert (await gate.check()).code == "WORKBOOK_CHECK_STALE"
    assert not (await tool.invoke(example, context=ToolInvocationContext(completion_gate=gate))).success
    gate = await tool.restore_completion_gate(context, json.loads(json.dumps(gate.snapshot())))
    assert (await gate.check()).code == expected
    assert (await tool.invoke(example, context=ToolInvocationContext(completion_gate=gate))).success
    assert not await gate.check()


@pytest.mark.asyncio
async def test_preview_cannot_support_completion_but_diagnosis_of_bad_data_can(tmp_path):
    from box_agent.schema import Message
    from box_agent.tools.base import ToolInvocationContext
    from box_agent.tools.completion_checks import CompletionContext
    from box_agent.tools.execution_result_tool import ReportExecutionResultTool
    from box_agent.tools.file.validate_table_tool import ValidateTableTool

    (tmp_path / "input.csv").write_text("id\nnot-a-number\n")
    validator = ValidateTableTool(str(tmp_path))
    gate = await validator.create_completion_gate(CompletionContext(
        (Message(role="user", content="Diagnose input.csv"),), lambda: False,
    ))
    context = ToolInvocationContext(completion_gate=gate, capability_gates=(gate,))
    scan = {"path": "input.csv", "fields": {"id": {"type": "integer"}}}
    assert (await validator.invoke({**scan, "dry_run": True}, context=context)).success
    tool = ReportExecutionResultTool()
    report = _receipt("notes.md")
    result = await tool.invoke(report, context=context)
    assert not result.success and "TABLE_VALIDATION_MISSING" in result.error
    assert (await gate.check()).code == "TABLE_VALIDATION_MISSING"
    partial = {**report, "outcome": "partial", "known_limitations": ["Input not scanned."]}
    assert (await tool.invoke(partial, context=context)).success
    assert not await gate.check()
    assert not (await tool.invoke(report, context=context)).success
    scan_result = await validator.invoke(scan, context=context)
    assert scan_result.raw_output["data_valid"] is False
    assert (await tool.invoke(report, context=context)).success


def test_chart_feedback_pairs_the_actual_series_with_real_group_rows(measured, verifier):
    path, options, _ = measured
    book = load_workbook(path)
    summary = book["By team"]
    summary.append(["Total", "=SUM(B3:B4)"])
    series = summary._charts[0].series[0]
    series.cat.numRef.f = "'By team'!$A$3:$A$42"
    book.save(path)
    # For this check the supplied calculated copy must include the new total.
    measured[2]["By team"]["B5"] = 10
    report = verifier.verify(options)
    problem, = report["issues"]
    assert problem["code"] == "chart_mismatch"
    assert problem["actual"]["cat_count"] == 40 and problem["actual"]["val_count"] == 2
    assert problem["expected"] == {"cat": "'By team'!$A$3:$A$4", "val": "'By team'!$B$3:$B$4", "count": 2}
    from box_agent.tools.file.verify_excel_tool import _describe

    diagnosis = _describe(problem)
    assert "$A$3:$A$42" in diagnosis and "$A$3:$A$4" in diagnosis
    assert "40" in diagnosis and "2" in diagnosis
    # A path-only check can identify different lengths, not the requested metric.
    basic = verifier.verify({"path": str(path)})
    assert basic["issues"][0]["code"] == "chart_length_mismatch"
    series.cat.numRef.f = "'By team'!$A$3:$A$4"
    book.save(path)
    assert verifier.verify(options)["status"] == "valid"


def test_chart_diagnosis_uses_one_series_and_does_not_guess_disjoint_ranges(verifier):
    chart = {"sheet": "Q'1", "chart": 1, "cat": "'Q''1'!A4:A6", "val": "'Q''1'!B4:B6"}
    cols = {"team": 1, "amount": 2}
    series, issue = verifier._compare_chart([chart], "Q'1", cols, {"a": 4, "b": 6}, "team", "amount")
    assert series is None
    assert issue["expected"] == {"count": 2} and issue["actual"]["val_count"] == 3
    assert verifier._compare_chart([chart], "Q'1", cols, {"a": 4, "b": 5, "c": 6}, "team", "amount") == (chart, None)
    assert verifier._compare_chart([], "Q'1", cols, {"a": 4}, "team", "amount")[1]["actual"] is None
    single = dict(chart, cat="'Q''1'!A4", val="'Q''1'!B4")
    assert verifier._compare_chart([single], "Q'1", cols, {"a": 4}, "team", "amount") == (single, None)
    named = dict(chart, cat="NamedLabels")
    assert not list(verifier._chart_lengths([named]))


def test_explanation_uses_source_id_and_numeric_cells_without_inventing_failures(measured, verifier):
    path, options, _ = measured
    book = load_workbook(path)
    notes = book.create_sheet("Explanation")
    notes["B2"] = "例：01 的 available 为 −1，amount 为 8。"
    notes["B3"] = "A02 and 02-b are other IDs"
    notes["B4"] = 8.5
    book.save(path)
    options["text_sheet"] = notes.title
    report = verifier.verify(options)
    assert report["status"] == "valid"  # prose needs interpretation, even for hypothetical examples
    assert report["text_review"]["cells"]["B4"] == 8.5
    facts, = report["business"]["text_key_facts"]
    assert facts["key"] == "01" and facts["cells"] == ["B2"]
    assert facts["values"]["available"] == -1 and facts["values"]["amount"] == 0
    assert facts["values"]["qty"] == 2
    assert facts["compare"] == [{"cell": "B2", "field": "amount", "stated": "8", "source_result": 0}]
    assert report["business"]["group_totals"] == {"A": {"amount": 0}, "B": {"amount": 10}}
    from box_agent.tools.file.verify_excel_tool import _acceptance

    review = _acceptance(report, None, None, "")["review"]
    assert any("01" in msg and "B2" in msg and "amount" in msg for msg in review)
    notes["B2"] = "Example 01, available = -1, amount = 0.00"
    book.save(path)
    fixed = verifier.verify(options)
    assert "compare" not in fixed["business"]["text_key_facts"][0]


@pytest.mark.parametrize("rule", ["max(0, quota - balance)", "max(balance_target - balance, 0)"])
def test_explanation_review_distinguishes_a_zero_target_and_a_negative_balance(rule):
    from box_agent.tools.file.verify_excel_tool import _acceptance

    target = "quota" if "quota" in rule else "balance_target"
    report = {"status": "valid", "business": {"rules": {"required": rule}}}
    assert not _acceptance(report, None, None, "")["review"]
    report["text_review"] = {"cells": {"A1": "No quota always means no payment."}}
    evidence = _acceptance(report, None, None, "")
    assert "rules" in evidence["verified"] and "failed" not in evidence
    review, = evidence["review"]
    assert f"{target}=0" in review and "balance<0" in review and "required=-balance>0" in review


def test_explanation_review_points_to_the_verified_formula_row_only():
    from box_agent.tools.file.verify_excel_tool import _acceptance

    cells = {"A3": "示例", "B3": "other_required = max(0, quota - balance)",
             "A7": "差额不大于零", "B7": "required = MAX(0, quota - balance)。按期更新。"}
    report = {"status": "valid", "business": {"rules": {"required": "max(0, quota-balance)"}},
              "text_review": {"cells": cells}}
    evidence = _acceptance(report, None, None, "")
    review, = evidence["review"]
    assert "B7" in review and "B3" not in review and "标题" in review
    assert "required≥0" in review and "下限" in review and "failed" not in evidence
    cells["B7"] = "required = max(0, quota-balance) * 2"
    assert "B7" not in _acceptance(report, None, None, "")["review"][0]


@pytest.mark.parametrize("rule", ["max(0, a - a)", "max(0, a - 1)", "max(1, a - b)", "max(0, a - b * 2)"])
def test_explanation_review_does_not_assume_a_simple_difference(rule):
    from box_agent.tools.file.verify_excel_tool import _acceptance

    report = {"status": "valid", "business": {"rules": {"required": rule}},
              "text_review": {"cells": {"A1": "See rules"}}}
    review, = _acceptance(report, None, None, "")["review"]
    assert "多个边界条件" in review


@pytest.mark.asyncio
async def test_append_evidence_includes_styled_empty_cells_and_scoped_review(tmp_path):
    from openpyxl.styles import Alignment

    original, edited = tmp_path / "before.xlsx", tmp_path / "after.xlsx"
    book = Workbook()
    sheet = book.active
    sheet["A1"] = "Existing"
    sheet["A2"].number_format = "0.00"
    book.save(original)
    sheet["B1"] = "New"
    sheet["A2"].alignment = Alignment(horizontal="left")
    book.save(edited)
    tool = _tool(tmp_path)
    args = {"path": edited.name, "preserve": original.name}
    result = await tool.invoke(args)
    assert not result.success
    issue = result.raw_output["issues"][0]
    assert (issue["code"], issue["cell"], issue["field"]) == ("changed_source_format", "A2", "alignment")
    sheet["A2"].alignment = Alignment()
    book.save(edited)
    result = await tool.invoke(args)
    assert result.success
    evidence = result.raw_output["acceptance"]
    assert "original_cells" in evidence["verified"] and "source" not in str(evidence["review"])
    assert "用户" in evidence["scope"] and "缓存" not in str(evidence["review"])


def test_chart_evidence_is_from_the_matched_saved_series_only(measured, verifier):
    from box_agent.tools.file.verify_excel_tool import _acceptance

    path, options, _ = measured
    book = load_workbook(path)
    summary = book["By team"]
    # The matching series is beyond the report's first eight chart samples.
    for _ in range(8):
        other = BarChart()
        other.add_data(Reference(summary, min_col=2, min_row=3, max_row=3))
        other.set_categories(Reference(summary, min_col=1, min_row=3, max_row=3))
        summary._charts.insert(0, other)
    book.create_sheet("Notes")
    book.save(path)
    options["text_sheet"] = "Notes"
    report = verifier.verify(options)
    assert report["status"] == "valid" and len(report["charts"]) == 8
    evidence = _acceptance(report, None, None, "")
    assert evidence["chart_series"] == {
        "sheet": "By team", "chart": 9, "groups": 2,
        "cat": "'By team'!$A$3:$A$4", "val": "'By team'!$B$3:$B$4",
    }
    assert "preview_excel.py" in evidence["scope"] and "打印" in evidence["scope"]
    assert "未读到" in str(evidence["review"])

    summary._charts[-1].series[0].val.numRef.f = "'By team'!$B$3:$B$3"
    book.save(path)
    broken = verifier.verify(options)
    assert broken["issues"][0]["code"] == "chart_mismatch"
    failed = _acceptance(broken, None, None, "")
    assert "chart_series" not in failed and "chart_links" not in failed["verified"]
    assert "scope" not in failed


def test_verified_scope_keeps_real_gaps_distinct_from_normal_empty_caches(measured, verifier):
    from box_agent.tools.file.verify_excel_tool import _acceptance

    path, options, _ = measured
    report = verifier.verify(options)
    passed = _acceptance(report, None, None, "")
    assert "formulas_recalculated" in passed["verified"] and "chart_links" in passed["verified"]
    assert "validate_xlsx.py" in passed["scope"] and "结构校验" in passed["scope"]
    assert "缓存" in passed["scope"] and not passed["review"]
    report["status"] = "invalid"
    report["issues"] = [{"code": "saved_cache_mismatch", "sheet": "Sales", "cell": "D2"}]
    failed = _acceptance(report, None, None, "")
    assert failed["failed"] == ["saved_cache_mismatch Sales!D2"]
    assert "scope" not in failed


def test_actual_and_hypothetical_examples_are_not_confused(measured, verifier):
    path, options, _ = measured
    book = load_workbook(path)
    notes = book.create_sheet("Examples")
    notes["B2"] = "02 的 amount = MAX(0, 12 − 2) = 92。"
    notes["C2"] = "01 和 02，amount = 22"
    book.save(path)
    report = verifier.verify({**options, "text_sheet": notes.title})
    facts = {fact["key"]: fact for fact in report["business"]["text_key_facts"]}
    assert "compare" not in facts["01"]
    assert facts["02"]["compare"] == [{"cell": "B2", "field": "amount", "stated": "92", "source_result": 10}]


def test_append_readback_is_bounded_and_does_not_count_original_formulas(measured, verifier, tmp_path):
    path, options, values = measured
    original = tmp_path / "source.xlsx"
    shutil.copyfile(path, original)
    book = load_workbook(path)
    for row in range(2, 16):
        cell = book["销售"][f"H{row}"]
        cell.value = f"=G{row}*2"
        cell.number_format = "0.00"
        values["销售"][f"H{row}"] = 20 if row == 2 else 0
    book.save(path)
    report = verifier.verify({"path": str(path), "preserve": str(original)})
    added = report["added_formulas"]
    assert added["count"] == 14 and len(added["examples"]) == 12
    assert added["examples"][0] == {"sheet": "销售", "cell": "H2", "format": "0.00",
                                     "formula": "=G2*2", "result": 20}
    assert report["status"] == "valid"


def test_note_facts_do_not_assign_a_different_sentence_or_an_operand_to_an_id(measured, verifier):
    path, options, _ = measured
    book = load_workbook(path)
    notes = book.create_sheet("Samples")
    notes["A1"] = "若 qty=24、used=15，另行估算。02 的 available = 4，amount=4×2.5=10。"
    notes["A2"] = "02: amount = 4 * 2.5 = 10. If used = 20, issue a warning."
    notes["A3"] = "02 的 amount = 4.0 × 2.50。假定 used 为 0。"
    book.save(path)
    report = verifier.verify({**options, "text_sheet": notes.title})
    fact, = report["business"]["text_key_facts"]
    assert fact["key"] == "02" and "compare" not in fact


def test_note_facts_compare_named_numbers_in_record_lists(measured, verifier):
    path, options, _ = measured
    book = load_workbook(path)
    notes = book.create_sheet("Notes")
    notes["B3"] = "源表 02：qty 7、available 4、amount 12。"
    notes["B4"] = "02: amount 4 * 2.5 = 10, assumed qty 7."
    notes["B5"] = "02：available 4，amount＝10。"
    book.save(path)
    report = verifier.verify({**options, "text_sheet": notes.title})
    fact, = report["business"]["text_key_facts"]
    assert report["status"] == "valid"
    assert {v["field"]: (v["cell"], v["stated"], v["source_result"]) for v in fact["compare"]} == {
        "qty": ("B3", "7", 5), "amount": ("B3", "12", 10),
    }


def test_example_facts_use_local_sentences_and_unique_workbook_labels(measured, verifier):
    from box_agent.tools.file.verify_excel_tool import _acceptance

    path, options, _ = measured
    book = load_workbook(path)
    notes = book.create_sheet("Notes")
    notes["B2"] = "应付金额 amount（元）"
    notes["B3"] = "01（甲）应付金额为 0。02（乙）应付金额为 0。"
    notes["B4"] = "01 和 02，应付金额为 90。"
    book.save(path)
    report = verifier.verify({**options, "text_sheet": notes.title})
    assert report["status"] == "valid"
    evidence = _acceptance(report, None, None, "")
    assert evidence["compare"] == [{"key": "02", "differences": [
        {"cell": "B3", "field": "amount", "stated": "0", "source_result": 10}
    ]}]
    notes["B5"] = "应付金额 qty"
    book.save(path)
    ambiguous = verifier.verify({**options, "text_sheet": notes.title})
    assert "compare" not in _acceptance(ambiguous, None, None, "")


def test_explanation_does_not_combine_inputs_from_different_rows(measured, verifier):
    path, options, values = measured
    book = load_workbook(path)
    book.create_sheet("Notes")["A1"] = "01"
    # Only 02 has zero quantity. Combining it with the balance inputs of 01 would invent a third case.
    book["销售"]["C2"] = 0
    values["销售"]["C2"] = values["销售"]["G2"] = values["By team"]["B4"] = 0
    values["销售"]["F2"] = -1
    source = Path(options["source"])
    source.write_text(source.read_text().replace("5,2.5,1", "0,2.5,1"))
    book.save(path)
    report = verifier.verify({**options, "text_sheet": "Notes"})
    assert report["status"] == "valid"
    fact, = report["business"]["text_key_facts"]
    assert fact["key"] == "01"
    assert fact["values"]["qty"] == 2
    assert "boundary_examples" not in report["business"]


@pytest.mark.asyncio
async def test_distinct_actions_on_verified_workbook_do_not_imply_repeated_checks(tmp_path):
    from box_agent.tools.base import ToolResult
    from box_agent.tools.engine.budget import ToolBudgetState

    state = ToolBudgetState({}, None, 3)
    book = Workbook()
    book.active["A1"] = "before"
    book.save(tmp_path / "src.xlsx")
    book.active["B1"] = "after"
    book.save(tmp_path / "out.xlsx")
    args = {"path": "out.xlsx", "preserve": "src.xlsx"}
    result = await _tool(tmp_path).invoke(args)
    assert result.success
    state.observe_completed_call("verify_excel", args, result)
    for cmd in ("stat out.xlsx", "preview out.xlsx --sheet Sheet", "copy out.xlsx"):
        state.observe_completed_call("bash", {"command": cmd}, ToolResult(success=True))
    assert not state.pending_deliverable_guidance
    state.observe_completed_call("bash", {"command": "ls old/out.xlsx"}, ToolResult(success=False))
    assert not state.pending_deliverable_guidance
    state.observe_completed_call("verify_excel", args, result)
    assert len(state.pending_deliverable_guidance) == 1
