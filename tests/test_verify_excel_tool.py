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

from box_agent.tools.file.verify_excel_tool import ExcelReview, VerifyExcelTool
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


@pytest.mark.parametrize("version", [1, 2, 3])
def test_excel_is_delivered_on_skill_activation(tmp_path, version):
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
    skill = Path(__file__).resolve().parents[1] / "box_agent/skills/document-skills/xlsx/SKILL.md"
    instructions = skill.read_text(encoding="utf-8")
    assert tool.name in instructions
    agent.activate_skill_instructions("xlsx", instructions)
    second = engine.prepare_tools()
    if version == 1:
        assert tool.name in second.targets
    else:
        descriptions = [json.loads(item) for item in exposure.pending_bootstrap_descriptions()]
        assert any(d.get("name") == tool.name and d["input_schema"] == tool.parameters for d in descriptions)
        assert first.definitions == second.definitions


@pytest.fixture
def verifier(monkeypatch):
    scripts = Path(__file__).resolve().parents[1] / "box_agent/skills/document-skills/xlsx/scripts"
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
    budget = ToolBudgetState({}, None, None, 3)
    outputs = [str(tmp_path / name) for name in ("one.xlsx", "two.xlsx")]
    budget.deliverable_verified_since_write = dict.fromkeys(outputs, False)
    budget.execution_review.pending["case"] = set(outputs)
    args = {"path": "one.xlsx"}
    for _ in range(2):
        outcome = await tool.invoke(args)
        budget.observe_completed_call(tool.name, args, outcome, workspace_dir=str(tmp_path))
    assert budget.deliverable_verified_since_write == {outputs[0]: True, outputs[1]: False}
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
    tool = VerifyExcelTool(str(tmp_path), builtin_skills_dir=root, skill_resource=lambda *_: official)
    assert tool._script() == official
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
    assert "逐行" in structural.raw_output["next_step"] and "source" in structural.content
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
    assert "独立核验" in report["next_step"] and "脚本" in report["next_step"]
    assert "未满足" in report["next_step"] and "具体缺陷" in report["next_step"]
    assert "保留" in report["next_step"] and "说明文字" in report["next_step"]
    again = await tool.invoke(args)
    assert again.raw_output["reused"] == "report" and again.raw_output["text_review"] == report["text_review"]
    bad = await tool.invoke({**args, "rules": {**example["rules"], "available": "qty + used"}})
    assert not bad.success and "独立核验" not in bad.raw_output["next_step"]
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
async def test_checker_arguments_need_the_same_inputs_and_read_permission(tmp_path, example, monkeypatch):
    tool = _tool(tmp_path)

    async def worker(directory):
        return {"status": "valid", "business": {"rows": 2}}

    monkeypatch.setattr(tool, "_run", worker)
    result = await tool.invoke(example)
    review = ExcelReview(result._inspection_keys[0])
    code = "book = load_workbook(sys.argv[1]); rows = csv.DictReader(open(sys.argv[2])); assert len(list(rows))"
    helper = {"path": "scratch/evaluate.py", "content": code}
    assert not tool.repeats_row_check(review, "write_file", helper)

    def matches(command):
        return tool.repeats_row_check(review, "bash", {"command": command})

    command = 'cd scratch && python evaluate.py "$OLDPWD/sales.xlsx" "$OLDPWD/input.csv"'
    assert not matches(command.replace("evaluate", "other"))
    assert not matches(command.replace("sales.xlsx", "other/sales.xlsx"))
    assert not matches(command.replace("input.csv", "backup-input.csv"))
    assert not matches(command + " --expect changed")
    assert not tool.repeats_row_check(ExcelReview(review.key), "bash", {"command": command})
    assert matches(command)
    assert not tool.repeats_row_check(review, "write_file", {**helper, "content": "print(1)"})
    assert not matches(command)
    assert not tool.repeats_row_check(review, "write_file", helper)
    source = tmp_path / example["source"]
    original, stat = source.read_bytes(), source.stat()
    source.write_bytes(original.replace(b"0.3", b"0.4"))
    os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert not matches(command)
    source.write_bytes(original)
    assert matches(command)
    monkeypatch.setattr(tool, "_validate_readable_file", lambda *a, **kw: "denied")
    assert not matches(command)
