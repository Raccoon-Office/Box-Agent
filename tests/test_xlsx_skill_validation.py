from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zipfile import ZipFile

import pytest
from openpyxl import Workbook, load_workbook
from openpyxl.utils import datetime as xl
from openpyxl.worksheet.table import Table

from box_agent.tools.skill_loader import SkillLoader


REPO_ROOT = Path(__file__).resolve().parents[1]
XLSX_SKILL_DIR = REPO_ROOT / "box_agent" / "skills" / "data-analysis-workflow"
VALIDATOR_PATH = XLSX_SKILL_DIR / "scripts" / "validate_xlsx.py"
DATES_PATH = XLSX_SKILL_DIR / "scripts" / "inspect_dates.py"


def _load_validator(path=VALIDATOR_PATH):
    spec = importlib.util.spec_from_file_location(
        "box_agent_xlsx_validator", path
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


VALIDATOR = _load_validator()
RECALC = _load_validator(XLSX_SKILL_DIR / "recalc.py")


@pytest.mark.parametrize("failure", ["timeout", "exit_124"])
def test_baking_values_enforces_the_requested_timeout_and_never_certifies_stale_cells(
    tmp_path, monkeypatch, failure
):
    path = tmp_path / "formula.xlsx"
    wb = Workbook()
    wb.active["A1"] = "=3+1"
    wb.save(path)
    monkeypatch.setattr(RECALC, "_soffice_available", lambda: True)
    monkeypatch.setattr(RECALC, "setup_libreoffice_macro", lambda: True)
    monkeypatch.setattr(RECALC.platform, "system", lambda: "Windows")

    def stalled(args, **kwargs):
        if failure == "timeout":
            assert kwargs.get("timeout") == 7
            raise subprocess.TimeoutExpired(args, 7)
        return subprocess.CompletedProcess(args, 124)

    monkeypatch.setattr(subprocess, "run", stalled)
    assert RECALC.recalc(path, timeout=7)["reason"] == "timeout"


def _save_workbook(
    path: Path,
    *,
    worksheet_filter: str | None = None,
    table_range: str | None = None,
) -> None:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "People"
    for row in (
        ("Name", "Role", "City", "Department", "Status", "Owner"),
        ("Ada", "Engineer", "London", "R&D", "Active", "A"),
        ("Lin", "Designer", "Shanghai", "Design", "Active", "B"),
        ("Sam", "Analyst", "New York", "Finance", "Active", "C"),
    ):
        worksheet.append(row)
    if worksheet_filter is not None:
        worksheet.auto_filter.ref = worksheet_filter
    if table_range is not None:
        worksheet.add_table(Table(displayName="PeopleTable", ref=table_range))
    workbook.save(path)
    workbook.close()


@pytest.mark.parametrize(
    ("worksheet_filter", "table_range"),
    [
        (None, "A1:C4"),
        ("A1:C4", None),
        ("E1:F4", "A1:C4"),
    ],
)
def test_validator_accepts_non_overlapping_filter_structures(
    tmp_path: Path,
    worksheet_filter: str | None,
    table_range: str | None,
) -> None:
    output = tmp_path / "valid.xlsx"
    _save_workbook(
        output,
        worksheet_filter=worksheet_filter,
        table_range=table_range,
    )

    result = VALIDATOR.validate_workbook(output)

    assert result["status"] == "valid"
    assert result["issues"] == []


@pytest.mark.parametrize("worksheet_filter", ["A1:C4", "B1:D4"])
def test_validator_rejects_worksheet_filter_overlapping_table(
    tmp_path: Path, worksheet_filter: str
) -> None:
    output = tmp_path / "invalid.xlsx"
    _save_workbook(
        output,
        worksheet_filter=worksheet_filter,
        table_range="A1:C4",
    )

    result = VALIDATOR.validate_workbook(output)

    assert result["status"] == "invalid"
    assert result["issues"] == [
        {
            "code": "worksheet_table_filter_overlap",
            "sheet": "People",
            "worksheet_filter": worksheet_filter,
            "table": "PeopleTable",
            "table_range": "A1:C4",
            "message": (
                "worksheet AutoFilter overlaps an Excel table; "
                "remove worksheet.auto_filter.ref or move it outside the table"
            ),
        }
    ]


def test_validator_reports_missing_workbook(tmp_path: Path) -> None:
    missing = tmp_path / "missing.xlsx"

    result = VALIDATOR.validate_workbook(missing)

    assert result == {
        "status": "error",
        "file": str(missing),
        "message": "file does not exist",
        "issues": [],
    }


def test_validator_checks_actual_detail_totals_across_sheets(tmp_path, capsys):
    output = tmp_path / "report.xlsx"
    wb = Workbook()
    wb.active.append([4, 10])  # A plausible summary must not mask missing detail.
    wb.create_sheet("Other").append([3])
    wb.save(output)
    checks = tmp_path / "checks.json"
    checks.write_text(json.dumps({
        "labor": {"expected": 10, "ranges": [["Sheet", "A1"], ["Other", "A1:A2"]]},
        "summary": {"expected": 10, "ranges": [["Sheet", "B1"]]},
    }))
    assert VALIDATOR.main([str(output), "--expect", str(checks)]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["totals"] == {"labor": 7, "summary": 10}
    assert [issue["code"] for issue in result["issues"]] == ["total_mismatch"]
    wb["Other"]["A2"] = 3
    wb.save(output)
    assert VALIDATOR.main([str(output), "--expect", str(checks)]) == 0


def test_correct_total_cannot_replace_required_formulas_with_static_cells(tmp_path):
    output = tmp_path / "flattened.xlsx"
    wb = Workbook()
    wb.active.append([2, 3])
    wb.save(output)
    result = VALIDATOR.validate_workbook(output, {
        "editable": {"ranges": [["Sheet", "A1:B1"]], "expected": 5, "formulas": True},
    })
    assert result["status"] == "invalid"
    assert "formula" in result["issues"][0]["message"]


@pytest.mark.parametrize("change", ["text", "ref", "kind", "input"])
def test_preservation_compares_formula_definitions_across_independent_reads(tmp_path, monkeypatch, change):
    from openpyxl.worksheet.formula import ArrayFormula, DataTableFormula

    source, output = tmp_path / "input.xlsx", tmp_path / "copy.xlsx"
    wb = Workbook()
    ws = wb.active
    ws["A1"] = 2
    ws["B1"] = (DataTableFormula("B1:B2", r1="A1") if change == "input"
                else ArrayFormula("B1:B2", "=A1:A2*2"))
    wb.save(source)
    shutil.copyfile(source, output)
    calculated = Workbook()
    calculated.active["B1"] = 4
    monkeypatch.setattr(VALIDATOR, "_recalculate", lambda *_: calculated)
    assert VALIDATOR.validate_workbook(output, preserve=source)["status"] == "valid"

    if change == "kind":
        ws["B1"] = "=A1:A2*2"
    elif change == "input":
        ws["B1"].value.r1 = "A3"
    elif change == "text":
        ws["B1"].value.text = "=A1:A2*3"
    else:
        ws["B1"].value.ref = "B1:B3"
    wb.save(output)
    checked = VALIDATOR.validate_workbook(output, preserve=source)
    assert checked["issues"] == [{"code": "changed_source_cell", "sheet": "Sheet", "cell": "B1"}]


def _excel_reference(skill):
    path = XLSX_SKILL_DIR / "references/excel.md"
    assert str(path) in skill.content
    return path.read_text(encoding="utf-8")


def test_header_example_keeps_calculation_bound_to_reordered_columns():
    instructions = (XLSX_SKILL_DIR / "references/excel.md").read_text(encoding="utf-8")
    example = instructions.split("### Bind formulas to headers", 1)[1]
    code = re.search(r"```python\n(.*?)\n```", example, re.DOTALL).group(1)
    sheet = Workbook().active
    sheet.append(["Price", "Note", "Amount", "Quantity"])
    sheet.append([2, "x", None, 4])
    exec(compile(code, "xlsx-header-example", "exec"), {"sheet": sheet})
    assert sheet["C2"].value == "=D2*A2"


def test_append_only_validation_checks_source_cells_merges_and_sheet_coverage(tmp_path):
    source = tmp_path / "input.xlsx"
    output = tmp_path / "report.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(["Group", None])
    ws.merge_cells("A1:B1")
    ws.append([0, 2])
    wb.create_sheet("Hidden").sheet_state = "hidden"
    wb.save(source)
    ws["C2"] = 10
    wb.save(output)
    assert VALIDATOR.validate_workbook(output, preserve=source)["status"] == "valid"
    ws["A2"] = None
    ws.unmerge_cells("A1:B1")
    del wb["Hidden"]
    wb.save(output)
    result = VALIDATOR.validate_workbook(output, preserve=source)
    assert result["status"] == "invalid"
    assert {issue["code"] for issue in result["issues"]} == {
        "missing_sheet", "changed_source_cell", "missing_merge",
    }


@pytest.mark.parametrize("ranges", [
    [["Sheet", "A1"], ["Sheet", "A1:A2"]],
    [["Sheet", "A1:B1"]],
    [["Missing", "A1"]],
    [["Sheet", "B2"]],
])
def test_incomplete_or_double_counted_ranges_do_not_pass_as_matching_totals(tmp_path, ranges):
    output = tmp_path / "report.xlsx"
    wb = Workbook()
    wb.active.append([0, "unknown"])
    wb.save(output)
    result = VALIDATOR.validate_workbook(output, {"units": {"expected": 0, "ranges": ranges}})
    assert result["status"] == "invalid"
    assert result["issues"][0]["code"] == "invalid_detail"


def test_missing_calculator_does_not_certify_formulas(tmp_path, monkeypatch):
    output = tmp_path / "formula.xlsx"
    wb = Workbook()
    wb.active["A1"] = "=1+1"
    wb.save(output)
    monkeypatch.setattr(VALIDATOR.shutil, "which", lambda name: None)
    result = VALIDATOR.validate_workbook(output, {"value": {"expected": 2, "ranges": [["Sheet", "A1"]]}})
    assert result["status"] == "unverified"
    assert result["totals"] == {"value": None}
    assert result["formula_check"]["status"] == "unverified"
    assert result["issues"] == []


def test_numeric_formats_do_not_hide_text_inputs_or_force_identifier_conversion(tmp_path):
    path = tmp_path / "inputs.xlsx"
    wb = Workbook()
    sheet = wb.active
    for row in range(1, 9):
        for col, value, fmt in [
            (1, "0034", "0000"), (2, "51", "@"), (3, "42", "General"),
            (4, "-1.50", "#,##0.00"), (5, "20", "#,##0"), (6, 12, "0.00"),
        ]:
            sheet.cell(row, col, value).number_format = fmt
    wb.save(path)
    result = VALIDATOR.validate_workbook(path)
    assert result["status"] == "valid"  # suspicion alone does not invalidate data
    warning, = result["warnings"]
    assert warning["code"] == "numeric_text" and warning["count"] == 16
    assert 0 < len(warning["examples"]) <= 5
    assert warning["examples"][0] == {"sheet": "Sheet", "cell": "D1"}
    result = VALIDATOR.validate_workbook(path, {"units": {"expected": 160, "ranges": [["Sheet", "E1:E8"]]}})
    assert result["status"] == "invalid"


def test_scenario_totals_use_independent_copies_and_check_the_claim(tmp_path, monkeypatch):
    path = tmp_path / "fees.xlsx"
    wb = Workbook()
    wb.active.append([3, 4, "=MAX(A1*B1,2)"])
    wb.save(path)
    before = path.read_bytes()

    def recalc(file, stack):
        data = load_workbook(file)
        stack.callback(data.close)
        a, b, _ = data.active[1]
        data.active["C1"] = max(a.value * b.value, 2)
        return data

    monkeypatch.setattr(VALIDATOR, "_recalculate", recalc)
    output = [["Sheet", "C1"]]
    result = VALIDATOR.validate_workbook(path, {
        "incorrect floor": {"set_inputs": [["Sheet", "A1", 0]], "ranges": output, "expected": 0},
        "different rate": {"set_inputs": [["Sheet", "B1", 2]], "ranges": output, "expected": 6},
        "original": {"ranges": output, "expected": 12},
    })
    assert result["status"] == "invalid"
    assert result["totals"] == {"incorrect floor": 2, "different rate": 6, "original": 12}
    assert [issue["name"] for issue in result["issues"]] == ["incorrect floor"]
    assert path.read_bytes() == before


@pytest.mark.parametrize("inputs", [
    [], [["Sheet", "B1", 2]], [["Sheet", "A1", "=5"]], [["Sheet", "A1", True]],
    [["Sheet", "A1", 0], ["Sheet", "$A$1", 2]], [["Sheet", "A1:A2", 0]],
])
def test_invalid_scenario_cannot_pass_on_original_result(tmp_path, monkeypatch, inputs):
    path = tmp_path / "examples.xlsx"
    wb = Workbook()
    wb.active.append([1, "=A1+1"])
    wb.save(path)
    wb.active["B1"] = 2
    monkeypatch.setattr(VALIDATOR, "_recalculate", lambda *_: wb)
    check = {"set_inputs": inputs, "ranges": [["Sheet", "B1"]], "expected": 2}
    result = VALIDATOR.validate_workbook(path, {"example": check})
    assert result["status"] == "invalid"


def test_scenario_recalculation_failure_does_not_reuse_base_result(tmp_path, monkeypatch):
    path = tmp_path / "example.xlsx"
    wb = Workbook()
    wb.active.append([1, "=A1+1"])
    wb.save(path)

    def recalc(file, stack):
        if file != path:
            raise subprocess.TimeoutExpired("soffice", 60)
        wb.active["B1"] = 2
        return wb

    monkeypatch.setattr(VALIDATOR, "_recalculate", recalc)
    check = {"set_inputs": [["Sheet", "A1", 0]], "ranges": [["Sheet", "B1"]], "expected": 2}
    result = VALIDATOR.validate_workbook(path, {"example": check})
    assert result["status"] == "unverified"
    assert result["totals"]["example"] is None


def test_validator_checks_formula_cells_in_a_temporary_copy(tmp_path, monkeypatch):
    output = tmp_path / "original.xlsx"
    wb = Workbook()
    wb.active.append(["=1+1", "=BAD(1)", "literal #NAME?"])
    wb.save(output)
    before = output.read_bytes()
    monkeypatch.setenv("BOX_AGENT_SOFFICE", "/managed/soffice")
    monkeypatch.setattr(VALIDATOR.shutil, "which", lambda name: name)

    def recalculate(args, **kwargs):
        assert args[0] == "/managed/soffice"
        assert kwargs["timeout"] > 0
        target = Path(args[args.index("--outdir") + 1]) / output.name
        assert target.parent != output.parent
        computed = Workbook()
        computed.active.append([2, "#NAME?", "#N/A"])
        computed.save(target)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(subprocess, "run", recalculate)
    result = VALIDATOR.validate_workbook(output)
    assert output.read_bytes() == before
    assert result["status"] == "invalid"
    assert result["formula_check"]["errors"] == 1
    assert result["issues"][0]["cell"] == "B1"


def test_validator_does_not_certify_formula_results_after_timeout(tmp_path, monkeypatch):
    path = tmp_path / "formula.xlsx"
    wb = Workbook()
    wb.active["A1"] = "=1+1"
    wb.save(path)
    monkeypatch.setattr(VALIDATOR.shutil, "which", lambda name: "soffice")

    def timeout(args, **kwargs):
        raise subprocess.TimeoutExpired(args, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", timeout)
    result = VALIDATOR.validate_workbook(path)
    assert result["status"] == "unverified"
    assert "timed out" in result["formula_check"]["reason"]


def test_calc_recomputes_stale_results_and_accepts_intentionally_blank_formulas(tmp_path):
    if not any(shutil.which(name) for name in [os.getenv("BOX_AGENT_SOFFICE", ""), "soffice", "libreoffice"]):
        pytest.skip("requires LibreOffice")
    source, output = tmp_path / "source.xlsx", tmp_path / "cached.xlsx"
    wb = Workbook()
    wb.active.append([2, "=A1+1", '=IF(A1=2,"",1)'])
    wb.save(source)
    with ZipFile(source) as original, ZipFile(output, "w") as stale:
        for name in original.namelist():
            data = original.read(name)
            if name == "xl/worksheets/sheet1.xml":
                data = data.replace(b"<v></v>", b"<v>99</v>", 1)
            stale.writestr(name, data)
    before = output.read_bytes()
    result = VALIDATOR.validate_workbook(output, {
        "value": {"expected": 3, "ranges": [["Sheet", "B1"]], "formulas": True},
    })
    assert result["status"] == "valid"
    assert result["totals"] == {"value": 3}
    assert output.read_bytes() == before
    cached = load_workbook(output, data_only=True)
    assert cached.active["B1"].value == 99
    cached.close()


def test_xlsx_skill_requires_excel_compatibility_validation() -> None:
    instructions = (XLSX_SKILL_DIR / "references/excel.md").read_text(encoding="utf-8")

    assert "Never set `worksheet.auto_filter.ref`" in instructions
    instructions = (XLSX_SKILL_DIR / "references/verification.md").read_text(encoding="utf-8") + instructions
    assert '"$BOX_AGENT_PYTHON" "<Skill Root Directory>/scripts/validate_xlsx.py" <excel_file>' in instructions
    assert '--expect "$BOX_AGENT_SCRATCH_DIR/checks.json"' in instructions
    assert "--preserve original.xlsx" in instructions
    assert "workbook epoch" in instructions
    assert "openpyxl.load_workbook()" in instructions


@pytest.mark.parametrize("epoch", [xl.WINDOWS_EPOCH, xl.MAC_EPOCH])
def test_date_audit_keeps_original_rows_and_counts_each_exclusion_once(tmp_path, epoch):
    source, report = tmp_path / "input.xlsx", tmp_path / "rows.json"
    wb = Workbook()
    wb.epoch = epoch
    for sheet in [wb.active, wb.create_sheet("Hidden group")]:
        sheet.append(["date"])
        for value in (
            xl.to_excel(datetime(2026, 6, 30), epoch), datetime(2026, 7, 1), "7月18",
            None, "bad", "9月31日", "2026-09-30 23:59", "2026-10-01",
        ):
            sheet.append([value])
    wb["Hidden group"].sheet_state = "hidden"
    wb.save(source)
    command = [
        sys.executable, str(DATES_PATH), str(source), "2026-07-01", "2026-10-01",
        "Sheet!A2:A9", "Hidden group!A2:A9", "--out", str(report),
    ]
    run = subprocess.run([*command, "--year", "2026"], capture_output=True, text=True, check=True)
    assert json.loads(run.stdout)["counts"] == {"inside": 6, "missing": 2, "invalid": 4, "outside": 4}
    rows = json.loads(report.read_text())
    assert rows["Sheet"] == rows["Hidden group"] == {
        "inside": [3, 4, 8], "missing": [5], "invalid": [6, 7], "outside": [2, 9],
    }
    subprocess.run(command, capture_output=True, check=True)
    assert json.loads(report.read_text())["Sheet"]["invalid"] == [4, 6, 7]


def test_date_audit_recalculates_uncached_business_dates_without_modifying_input(tmp_path):
    if not any(shutil.which(name) for name in [os.getenv("BOX_AGENT_SOFFICE", ""), "soffice", "libreoffice"]):
        pytest.skip("requires LibreOffice")
    source, report = tmp_path / "input.xlsx", tmp_path / "rows.json"
    wb = Workbook()
    sheet = wb.active
    sheet.append(["date", "amount"])
    sheet.append([datetime(2026, 7, 1), 5])
    sheet.append(["=DATE(2026,7,2)", 50])
    sheet.append(['=IF(B4=1,"",0)', 1])
    sheet.append(["=DATE(2026,10,1)", 100])
    sheet["A3"].number_format = "yyyy-mm-dd"
    wb.save(source)
    before = source.read_bytes()
    subprocess.run([
        sys.executable, str(DATES_PATH), str(source), "2026-07-01", "2026-10-01",
        "Sheet!A2:A5", "--out", str(report),
    ], capture_output=True, text=True, check=True)
    rows = json.loads(report.read_text())["Sheet"]
    assert sum(sheet.cell(row, 2).value for row in rows["inside"]) == 55
    assert rows == {"inside": [2, 3], "missing": [4], "invalid": [], "outside": [5]}
    assert source.read_bytes() == before


def test_date_audit_does_not_report_an_unknown_formula_as_a_missing_date(tmp_path):
    source, report = tmp_path / "input.xlsx", tmp_path / "rows.json"
    wb = Workbook()
    wb.active.append([datetime(2026, 7, 2), "=DATE(2026,7,1)"])
    wb.save(source)
    args = [sys.executable, str(DATES_PATH), str(source), "2026-07-01", "2026-10-01"]
    env = dict(os.environ, PATH="", BOX_AGENT_SOFFICE="")
    result = subprocess.run([*args, "Sheet!B1:B1", "--out", str(report)], env=env,
                            capture_output=True, text=True)
    assert result.returncode != 0 and not report.exists()
    error = json.loads(result.stdout)
    assert error["status"] == "unverified" and "Sheet!B1" in error["message"]
    subprocess.run([*args, "Sheet!A1:A1", "--out", str(report)], env=env, check=True)
    assert json.loads(report.read_text())["Sheet"]["inside"] == [1]


def test_xlsx_skill_resolves_validator_to_an_executable_absolute_path() -> None:
    loader = SkillLoader(REPO_ROOT / "box_agent" / "skills")
    loader.discover_skills()

    skill = loader.get_skill("xlsx")

    assert skill is not None
    assert str(VALIDATOR_PATH) in skill.content
    assert str(DATES_PATH) in skill.content
    assert str(XLSX_SKILL_DIR / "recalc.py") in skill.content


def test_loaded_xlsx_skill_explains_keyword_only_export_and_chained_failure() -> None:
    loader = SkillLoader(REPO_ROOT / "box_agent" / "skills")
    loader.discover_skills()
    skill = loader.get_skill("xlsx")

    assert skill is not None
    assert 'sheet_name="关键结论"' in _excel_reference(skill)
    assert "Series.to_excel()" in _excel_reference(skill)
    assert "keyword-only" in _excel_reference(skill)
    assert "At least one sheet must be visible" in _excel_reference(skill)
    assert "fix the first write failure" in _excel_reference(skill)


def test_xlsx_skill_export_example_round_trips_named_sheets(tmp_path: Path) -> None:
    """Execute the delivered example, including against a host-managed Python.

    BOX_AGENT_TEST_PYTHON can select the desktop runtime without installing test
    dependencies into it. The default exercises the development environment.
    """
    loader = SkillLoader(REPO_ROOT / "box_agent" / "skills")
    loader.discover_skills()
    skill = loader.get_skill("xlsx")
    assert skill is not None
    section = _excel_reference(skill).split("#### Multiple-sheet export example", 1)[1]
    match = re.search(r"```python\n(.*?)\n```", section, re.DOTALL)
    assert match is not None

    program = """
import sys
import pandas as pd
from openpyxl import load_workbook

df = pd.DataFrame({"姓名": ["学生甲", "学生乙"], "总分": [495, 448]})
summary = pd.DataFrame({"指标": ["进步最大"], "结果": ["学生甲"]})
exec(compile(sys.argv[1], "xlsx-skill-example", "exec"))
workbook = load_workbook("analysis.xlsx", read_only=True, data_only=True)
try:
    assert workbook.sheetnames == ["成绩明细", "关键结论"]
    assert list(workbook["成绩明细"].values) == [
        ("姓名", "总分"), ("学生甲", 495), ("学生乙", 448),
    ]
    assert list(workbook["关键结论"].values) == [
        ("指标", "结果"), ("进步最大", "学生甲"),
    ]
finally:
    workbook.close()
print("pandas", pd.__version__, "named-sheet export passed")
"""
    result = subprocess.run(
        [os.environ.get("BOX_AGENT_TEST_PYTHON", sys.executable), "-c", program, match.group(1)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("row", [2, 12])
def test_total_mismatch_shows_actual_fields_in_sample_formula(tmp_path, monkeypatch, row):
    path = tmp_path / "report.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.append(["Units", "Tax", "Unit price", "Extended"])
    sheet[f"A{row}"], sheet[f"B{row}"], sheet[f"C{row}"] = 4, 1, 9
    sheet[f"D{row}"] = f"=IF(A{row}>0,$A{row}*B${row},0)"
    book.save(path)
    original = path.read_bytes()
    results = Workbook()
    results.active[f"D{row}"] = 4
    monkeypatch.setattr(VALIDATOR, "_recalculate", lambda *_: results)
    check = {"cost": {"ranges": [["Sheet", f"D{row}"]], "expected": 36, "formulas": True}}
    report = VALIDATOR.validate_workbook(path, check)
    assert report["status"] == "invalid"
    issue = report["issues"][0]
    assert issue["code"] == "total_mismatch" and issue["actual"] == 4
    assert issue["checked_column_header"] == "Extended"
    assert issue["formula_sample"] == {
        "sheet": "Sheet", "cell": f"D{row}",
        "row_1_by_reference": {f"A{row}": "Units", f"B{row}": "Tax"},
    }
    assert path.read_bytes() == original
    sheet[f"D{row}"] = f"=A{row}*C{row}"
    book.save(path)
    results.active[f"D{row}"] = 36
    assert VALIDATOR.validate_workbook(path, check)["issues"] == []


@pytest.mark.parametrize("formula, row", [
    ('=IF(Other!A2>0,"B2",SUM(A2:B2))', 2),
    ("=A2*B2", 3),
    ("=1+1", 2),
])
def test_total_mismatch_does_not_label_external_ranges_literals_or_unknown_headers(
    tmp_path, monkeypatch, formula, row
):
    path = tmp_path / "report.xlsx"
    book = Workbook()
    book.active.append(["Unused", "Notes"])
    book.active[f"C{row}"] = formula
    book.save(path)
    results = Workbook()
    results.active[f"C{row}"] = 2
    monkeypatch.setattr(VALIDATOR, "_recalculate", lambda *_: results)
    result = VALIDATOR.validate_workbook(path, {
        "sum": {"ranges": [["Sheet", f"C{row}"]], "expected": 3},
    })
    assert result["issues"] == [
        {"code": "total_mismatch", "name": "sum", "expected": 3, "actual": 2},
    ]


def test_named_header_check_reopens_the_complete_ordered_range(tmp_path):
    path = tmp_path / "report.xlsx"
    book = Workbook()
    book.active.append(["Report"])
    book.active.append(["Code", "amount", "variance"])
    book.active.append(["A", 17, 4])
    book.save(path)
    checks = {
        "columns": {"header": ["Sheet", "A2:C2"], "expected": ["Code", "amount", "variance"]},
        "sum": {"ranges": [["Sheet", "B3"]], "expected": 17},
    }
    assert VALIDATOR.validate_workbook(path, checks)["status"] == "valid"
    for changed in (["Code", "amount", "差额"], ["Code", "variance", "amount"], ["Code", "amount", None]):
        for cell, value in zip(book.active[2], changed):
            cell.value = value
        book.save(path)
        original = path.read_bytes()
        report = VALIDATOR.validate_workbook(path, checks)
        assert report["status"] == "invalid" and report["totals"]["sum"] == 17
        issue = report["issues"][0]
        assert issue["code"] == "header_mismatch" and issue["actual"] == changed
        assert path.read_bytes() == original
    checks["columns"]["header"][1] = "A2:B3"
    assert VALIDATOR.validate_workbook(path, checks)["status"] != "valid"


def test_saved_chart_references_must_not_contain_unresolved_row_placeholders(tmp_path):
    from openpyxl.chart import BarChart, Reference

    path = tmp_path / "chart.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.title = "Sales {US}"
    sheet.append(["A", 10])
    sheet.append(["B", 20])
    chart = BarChart()
    chart.add_data(Reference(sheet, min_col=2, min_row=1, max_row=2))
    sheet.add_chart(chart, "D1")
    book.save(path)
    assert VALIDATOR.validate_workbook(path)["status"] == "valid"
    chart.series[0].val.numRef.f = "'Sales {US}'!$B${start}:$B${end}"
    book.save(path)
    report = VALIDATOR.validate_workbook(path)
    assert report["status"] == "invalid"
    assert report["issues"][0]["code"] == "invalid_chart_reference"


def test_static_excel_errors_and_missing_chart_sources_are_not_certified(tmp_path):
    from openpyxl.chart import BarChart, Reference

    path = tmp_path / "report.xlsx"
    book = Workbook()
    data = book.create_sheet("Bob's sales")
    data.append([25])
    chart = BarChart()
    chart.add_data(Reference(data, min_col=1, min_row=1))
    book.active.add_chart(chart)
    book.save(path)
    assert VALIDATOR.validate_workbook(path)["status"] == "valid"
    book.remove(data)
    book.active["A1"] = "#DIV/0!"
    book.save(path)
    result = VALIDATOR.validate_workbook(path)
    assert result["status"] == "invalid"
    assert {issue["code"] for issue in result["issues"]} == {"invalid_chart_reference", "cell_error"}
    book.active["A1"] = "ok"
    chart.series[0].val.numRef.f = "DynamicSales"
    book.save(path)
    result = VALIDATOR.validate_workbook(path)
    assert result["status"] == "unverified" and not result["issues"]
    assert result["unverified_chart_links"][0]["reference"] == "DynamicSales"


def test_external_checks_do_not_reject_literal_text_or_local_table_references():
    assert not VALIDATOR._external_formula('="WEBSERVICE("&A1')
    assert not VALIDATOR._external_formula("SUM(Report[Cost])+Other!A1")
    assert VALIDATOR._external_formula("='[source.xlsx]Costs'!A1")
    assert VALIDATOR._external_formula("=_xlfn.IMAGE(A1)")


@pytest.mark.parametrize("kind", ["macro", "external_link", "connection", "function"])
def test_active_or_external_input_never_reaches_office(tmp_path, monkeypatch, kind):
    path = tmp_path / "source.xlsx"
    book = Workbook()
    book.active["A1"] = "=1+1" if kind != "function" else '=WEBSERVICE("https://invalid.example")'
    book.save(path)
    if kind != "function":
        with ZipFile(path, "a") as archive:
            if kind == "external_link":
                archive.writestr("xl/worksheets/_rels/sheet1.xml.rels",
                                 '<Relationships><Relationship TargetMode="External" Type="image" '
                                 'Target="file:///nonexistent"/></Relationships>')
            else:
                archive.writestr("xl/vbaProject.bin" if kind == "macro" else "xl/connections.xml", b"")
    before = path.read_bytes()
    monkeypatch.setattr(VALIDATOR.shutil, "which", lambda *args: "soffice")
    monkeypatch.setattr(VALIDATOR.subprocess, "run", lambda *args, **kwargs: pytest.fail("unexpected render"))
    report = VALIDATOR.validate_workbook(path)
    assert report["status"] == "unverified" and not report["issues"]
    assert "external or active content" in report["formula_check"]["reason"]
    assert path.read_bytes() == before


def test_invalid_scenario_range_does_not_launch_recalculation(tmp_path, monkeypatch):
    book = Workbook()
    sheet = book.active
    sheet.title = "Stock"
    sheet["A1"] = 2
    sheet["B1"] = "=A1*2"
    path = tmp_path / "check.xlsx"
    book.save(path)
    monkeypatch.setattr(VALIDATOR, "_recalculate", lambda *_: pytest.fail("invalid scenario ran"))
    with pytest.raises(ValueError, match="B1"):
        VALIDATOR._scenario_total(path, [["Stock", "A1", 5]], [["Stock", "Stock!B1"]])
    assert load_workbook(path).active["A1"].value == 2


def test_xlsx_table_example_uses_inclusive_bounds_and_separates_row_ids():
    loader = SkillLoader(REPO_ROOT / "box_agent" / "skills")
    loader.discover_skills()
    skill = loader.get_skill("xlsx")
    assert skill is not None
    assert "sheet.add_table(0, 0, len(rows), len(headers) - 1, options)" in _excel_reference(skill)
    assert "look up the record ID" in _excel_reference(skill)
    assert "Keep the baseline inputs unchanged" in _excel_reference(skill)


def test_cells_compare_each_saved_input_and_recalculated_formula_once(tmp_path, monkeypatch):
    path = tmp_path / "sales.xlsx"
    book = Workbook()
    for row in [["id", "qty", "cost"], ["01", 3, "=B2*2"], ["02", 4, "=B3*2"]]:
        book.active.append(row)
    book.save(path)
    saved = path.read_bytes()
    calls = []
    calc = Workbook()

    def recalculate(source, stack):
        calls.append(source)
        return calc

    monkeypatch.setattr(VALIDATOR, "_recalculate", recalculate)
    checks = {
        "source": {"cells": ["Sheet", "A2:B3"], "expected": [["01", 3], ["02", 4]]},
        "cost": {"cells": ["Sheet", "C2:C3"], "expected": [[6], [8]], "formulas": True},
        "total": {"ranges": [["Sheet", "C2:C3"]], "expected": 14},
    }
    calc.active["C2"], calc.active["C3"] = 8, 6
    report = VALIDATOR.validate_workbook(path, checks)
    assert calls == [path] and report["totals"]["total"] == 14
    assert report["status"] == "invalid"
    issue, = report["issues"]
    assert issue["code"] == "cell_mismatch" and issue["count"] == 2
    assert issue["cell"] == "C2" and issue["expected"] == 6 and issue["actual"] == 8
    calc.active["C2"], calc.active["C3"] = 6, 8
    assert VALIDATOR.validate_workbook(path, checks)["status"] == "valid"
    assert path.read_bytes() == saved
    book.active["C2"] = 6
    book.save(path)
    assert "formula" in VALIDATOR.validate_workbook(path, checks)["issues"][0]["message"]


@pytest.mark.parametrize("expected", [[], [1], [[1, 2]], [[True]], [["1"]], [[None]], [[float("inf")]]])
def test_cells_reject_bad_shape_or_type(tmp_path, expected):
    path = tmp_path / "data.xlsx"
    book = Workbook()
    book.active["A1"] = 1
    book.save(path)
    check = {"source": {"cells": ["Sheet", "A1"], "expected": expected}}
    assert VALIDATOR.validate_workbook(path, check)["status"] == "invalid"


def test_cells_without_calculator_stay_unverified(tmp_path, monkeypatch):
    path = tmp_path / "data.xlsx"
    book = Workbook()
    book.active["A1"] = "=1+1"
    book.save(path)
    monkeypatch.setattr(VALIDATOR, "_recalculate", lambda *_: (_ for _ in ()).throw(ValueError("missing")))
    checks = {"cost": {"cells": ["Sheet", "A1"], "expected": [[2]], "formulas": True}}
    assert VALIDATOR.validate_workbook(path, checks)["status"] == "unverified"


def test_scenario_cells_compare_outputs_individually_and_reuse_same_edit(tmp_path, monkeypatch):
    path = tmp_path / "sales.xlsx"
    wb = Workbook()
    wb.active.append([3, "=A1+1", "=B1*10"])
    wb.save(path)
    saved = path.read_bytes()
    calls = []

    def recalc(file, stack):
        data = load_workbook(file)
        stack.callback(data.close)
        value = data.active["A1"].value
        calls.append(value)
        data.active["B1"], data.active["C1"] = value + 1, (value + 1) * 10
        return data

    monkeypatch.setattr(VALIDATOR, "_recalculate", recalc)
    edit = {"set_inputs": [["Sheet", "A1", 0]]}
    block = {"cells": ["Sheet", "B1:C1"], "expected": [[1, 10]]}
    result = VALIDATOR.validate_workbook(path, {
        "zero": {**edit, **block},
        "same": {**edit, "cells": ["Sheet", "C1"], "expected": [[10]], "formulas": True},
        "other": {**block, "set_inputs": [["Sheet", "A1", 2]]},
        "base": {**block, "expected": [[4, 40]]},
    })
    assert calls == [3, 0, 2]
    issue, = result["issues"]
    assert issue["name"] == "other" and issue["cell"] == "B1" and issue["actual"] == 3
    assert issue["count"] == 2 and path.read_bytes() == saved


@pytest.mark.parametrize("extra", [
    {"cells": ["Sheet", "A1"]}, {"formulas": False, "cells": ["Sheet", "A1"]},
    {"ranges": [["Sheet", "B1"]]}, {"expected": [1]}, {"set_inputs": [["Sheet", "B1", 0]]},
    {"set_inputs": [["Sheet", "A1", True]]}, {"set_inputs": []},
])
def test_scenario_cells_invalid_configuration_never_launches_scenario(tmp_path, monkeypatch, extra):
    path = tmp_path / "check.xlsx"
    wb = Workbook()
    wb.active.append([3, "=A1+1"])
    wb.save(path)
    calls = []
    monkeypatch.setattr(VALIDATOR, "_recalculate", lambda f, _: calls.append(f) or wb)
    check = {"set_inputs": [["Sheet", "A1", 0]], "cells": ["Sheet", "B1"], "expected": [[1]], **extra}
    report = VALIDATOR.validate_workbook(path, {"bad": check})
    assert calls == [path] and report["issues"][0]["code"] == "invalid_detail"


def test_scenario_cells_recalculation_failure_is_unverified(tmp_path, monkeypatch):
    path = tmp_path / "check.xlsx"
    wb = Workbook()
    wb.active.append([3, "=A1+1"])
    wb.save(path)

    def recalc(file, stack):
        if file != path:
            raise subprocess.TimeoutExpired("soffice", 60)
        wb.active["B1"] = 4
        return wb

    monkeypatch.setattr(VALIDATOR, "_recalculate", recalc)
    check = {"set_inputs": [["Sheet", "A1", 0]], "cells": ["Sheet", "B1"], "expected": [[4]]}
    assert VALIDATOR.validate_workbook(path, {"edit": check})["status"] == "unverified"


def test_cell_mismatch_shows_formula_and_recalculated_scenario_inputs(tmp_path, monkeypatch):
    path = tmp_path / "report.xlsx"
    book = Workbook()
    sheet = book.active
    sheet.append(["Units", "Tax", "Unit price", "Extended"])
    sheet.append([4, 1, 9, "=IF(A2>0,$A2*B$2,0)"])
    book.save(path)
    original = path.read_bytes()

    def recalc(file, stack):
        data = load_workbook(file)
        stack.callback(data.close)
        data.active["D2"] = data.active["A2"].value * data.active["B2"].value
        return data

    monkeypatch.setattr(VALIDATOR, "_recalculate", recalc)
    check = {"cells": ["Sheet", "D2"], "expected": [[36]]}
    result = VALIDATOR.validate_workbook(path, {
        "base": check, "scenario": {**check, "set_inputs": [["Sheet", "B2", 3]]},
    })
    assert result["status"] == "invalid"
    assert [issue["actual"] for issue in result["issues"]] == [4, 12]
    for issue, tax in zip(result["issues"], (1, 3)):
        sample = issue["formula_sample"]
        assert sample["formula"] == sheet["D2"].value
        assert sample["row_1_by_reference"] == {"A2": "Units", "B2": "Tax"}
        assert sample["value_by_reference"] == {"A2": 4, "B2": tax}
    assert path.read_bytes() == original
