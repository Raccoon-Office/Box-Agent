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


def test_explanations_include_a_bounded_combined_rule_example(measured, verifier):
    path, options, values = measured
    book = load_workbook(path)
    book.create_sheet("Notes").append(["量为零就不计费", "=A1"])
    book.save(path)
    options["text_sheet"] = "Notes"
    options["rules"] = {"available": "qty - used", "amount": "max(0, price - available)"}
    records = [{"id": "A", "qty": "1", "used": "4", "price": "2"},
               {"id": "B", "qty": "4", "used": "1", "price": "0"}]
    rules = verifier.RowRules(options["rules"], list(records[0]))
    samples = verifier.boundary_examples(rules, records, "id")
    assert any(s["key"] == "A" and s["override"] == {"price": 0}
               and s["results"] == {"available": -3, "amount": 3} for s in samples)
    assert records[0]["price"] == "2"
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
    budget = ToolBudgetState({}, None, None, 3)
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
