"""Exercise the same validation entrypoints that ship with the Skills."""

import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys

from pptx import Presentation
from pptx.util import Inches
import pytest


SKILLS = Path(__file__).parents[1] / "box_agent/skills"
NUMBERS = SKILLS / "document-skills/pptx/scripts/check_numbers.py"
QUICK = SKILLS / "document-skills/pptx/scripts/validate_pptx_package.py"
WINDOWS = SKILLS / "data-analysis-workflow/scripts/check_windows.py"


def invoke(tmp_path, *args, rc=0, python=sys.executable):
    result = subprocess.run([python, *args], cwd=tmp_path, text=True, capture_output=True, timeout=35)
    assert result.returncode == rc, result.stdout + result.stderr
    return result.stdout


def test_exported_rate_is_checked_against_the_adjacent_explicit_division(tmp_path):
    report = Presentation()
    for title in ("进展", "办理情况"):
        slide = report.slides.add_slide(report.slide_layouts[6])
        slide.shapes.add_textbox(Inches(1), Inches(1), Inches(5), Inches(1)).text = title
    for i, text in enumerate(("实际办结率", "60.0%", "1,260 件 ÷ 2,000 件")):
        slide.shapes.add_textbox(Inches(2), Inches(i + 2), Inches(5), Inches(1)).text = text
    slide.notes_slide.notes_text_frame.text = "另一个口径为 17 人 ÷ 20 人 = 75%。"
    path = tmp_path / "report.pptx"
    report.save(path)
    quick = invoke(tmp_path, QUICK, path, rc=1)
    checked = json.loads(invoke(tmp_path, NUMBERS, path, rc=1))
    assert checked["status"] == "review" and checked["message"] in quick
    for finding in ("第2页", "63.0%", "60.0%", "第2页备注", "85%"):
        assert finding in quick


@pytest.mark.parametrize("text", [
    "完成率\n66.7%\n2 人 ÷ 3 人",
    "1,250件÷2,000件＝62.50％",
    "通过率\n80%\n其他指标\n5 份 ÷ 9 份",
    "目标通过率\n60%\n5 份 ÷ 9 份",
    "目标 70%\n36 户 ÷ 60 户",
    "30%\n## Another page\n1 台 ÷ 2 台",
    "报价 10 万元 ÷ 5 人 = 10%",
    "差值 1 + 2 ÷ 4 = 75%",
    "1 ÷ 2 = 50% + 5 个百分点",
    "日期 12/25，达标 65%",
])
def test_ratio_checks_respect_rounding_units_and_expression_boundaries(tmp_path, text):
    path = tmp_path / "outline.md"
    path.write_text(text)
    check = runpy.run_path(str(NUMBERS))["check_numbers"]
    assert check(path)["status"] == "no_conflicts"


def test_fast_export_checks_table_notes_and_explicit_quarter_series(tmp_path):
    report = Presentation()
    for title in ("年度报告", "收支表", "六成来自续订"):
        slide = report.slides.add_slide(report.slide_layouts[6])
        slide.shapes.add_textbox(Inches(1), Inches(1), Inches(5), Inches(1)).text = title
    table = slide.shapes.add_table(1, 2, Inches(1), Inches(3), Inches(6), Inches(1)).table
    table.cell(0, 0).text = "续订"
    table.cell(0, 1).text = "45%"
    slide.notes_slide.notes_text_frame.text = "25+11=30。已连续两季度低于80%"
    path = tmp_path / "财务报告.pptx"
    report.save(path)
    source = tmp_path / "实际回款.md"
    source.write_text("Q1 85% Q2 77% Q3 75% Q4 74%")
    args = [path, "--source", source]
    quick = invoke(tmp_path, QUICK, *args, rc=1)
    checked = json.loads(invoke(tmp_path, NUMBERS, *args, rc=1))
    assert checked["status"] == "review" and checked["message"] in quick
    for finding in ("第3页", "25+11=36", "60%", "45%", "连续3季度"):
        assert finding in quick
    assert "第1页" not in quick
    table.cell(0, 1).text = "60%"
    slide.notes_slide.notes_text_frame.text = "25+11=36。已连续三季度低于80%"
    report.save(path)
    assert "PASSED" in invoke(tmp_path, QUICK, *args)
    assert json.loads(invoke(tmp_path, NUMBERS, *args))["status"] == "no_conflicts"


def test_story_and_saved_deck_pair_dated_claims_with_sources_without_certifying_them(tmp_path):
    source = tmp_path / "terms.md"
    source.write_text("5月3日由委员会讨论是否续签。执行人为采购组。", encoding="utf-8")
    claim = "5月3日合同终止，采购组批准。"
    outline = tmp_path / "proposal.md"
    outline.write_text(claim, encoding="utf-8")
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    slide.notes_slide.notes_text_frame.text = claim
    target = tmp_path / "proposal.pptx"
    deck.save(target)
    sources = ["--source", source]
    story = json.loads(invoke(tmp_path, NUMBERS, outline, *sources))
    design = json.loads(invoke(tmp_path, NUMBERS, target, *sources))
    quick = invoke(tmp_path, QUICK, target, *sources)
    for report, label in ((story, "大纲"), (design, "第1页备注")):
        assert report["status"] == "no_conflicts"
        evidence = report["fact_review"]
        assert label in evidence and "是否续签" in evidence and "合同终止" in evidence
        assert "决策" in evidence and "执行" in evidence
    assert design["fact_review"] in quick
    assert "fact_review" not in json.loads(invoke(tmp_path, NUMBERS, outline))


def test_story_checks_percent_only_and_unit_mismatch_before_confirmation(tmp_path):
    outline = tmp_path / "outline.md"
    outline.write_text("## 材料结构\n七成来自钢材\n钢材 41%\n12吨 + 5件 = 17吨")
    result = json.loads(invoke(tmp_path, NUMBERS, outline, rc=1))
    assert "70%" in result["message"] and "不同单位" in result["message"]
    outline.write_text("## 推进计划\n试行三周。预计节约34万元。")
    result = json.loads(invoke(tmp_path, NUMBERS, outline))
    assert result == {"status": "no_conflicts"}
    missing = json.loads(invoke(tmp_path, NUMBERS, outline, "--source", "missing.md", rc=1))
    assert missing["status"] == "unverified"


def test_exported_orders_cross_dst_and_exact_elapsed_cutoff(tmp_path):
    raw = tmp_path / "raw.csv"
    out = tmp_path / "orders.csv"
    raw.write_text("id,timestamp\na,2026-03-08T06:59:59Z\nb,2026-03-08T08:00:00+01:00\nc,2026-03-08T07:00:01Z\n")
    before = "id,local,group\na,2026-03-08T01:59:59-05:00,2026-03-08\n"
    out.write_text(before + "b,2026-03-08T03:00:00-04:00,2026-03-08\n")
    args = [WINDOWS, raw, out, "--cutoff", "2026-03-09T07:00:00Z", "--hours", "24", "--zone", "America/New_York"]
    assert json.loads(invoke(tmp_path, *args))["eligible"] == 2
    out.write_text(before + "c,2026-03-08T03:00:01-04:00,2026-03-08\n")
    errors = json.loads(invoke(tmp_path, *args, rc=1))
    assert errors["eligible"] == errors["exported"] and errors["errors"] == 2
    out.write_text(before)
    assert json.loads(invoke(tmp_path, *args, "--exclusive"))["eligible"] == 1


def test_local_week_boundary_rejects_shift_and_duplicate_even_with_equal_totals():
    audit = runpy.run_path(str(WINDOWS))["audit"]
    source = [{"id": "x", "timestamp": "2026-03-08T18:15:00Z"}]
    saved = [{"id": "x", "local": "2026-03-09T00:00:00+05:45", "group": "2026-03-09"}]
    options = dict(zone="Asia/Kathmandu", cutoff="2026-03-10T00:00:00Z", hours=5, group="week")
    assert audit(source, saved, **options)["ok"]
    for changes in ({"local": "2026-03-09T05:45:00+05:45"}, {"group": "2026-03-02"}):
        assert not audit(source, [dict(saved[0], **changes)], **options)["ok"]
    with pytest.raises(ValueError, match="duplicate"):
        audit(source, saved * 2, **options)


@pytest.mark.parametrize("title, header, rows, expected", [
    ("现金流", ["部门", "收款", "退款", "净额"], [("西区", 135, 35), ("北区", 16, 46)], [100, -30]),
    ("可用库存", ["库区", "实存", "冻结", "可用"], [("三楼", 60, 10), ("一楼", 45, 45)], [50, 0]),
])
def test_independent_group_totals_catch_swapped_adjustments_with_a_balanced_ledger(
    tmp_path, title, header, rows, expected,
):
    from openpyxl import Workbook

    if not (os.getenv("BOX_AGENT_SOFFICE") or shutil.which("soffice")):
        pytest.skip("requires LibreOffice for independent recalculation")
    book = Workbook()
    sheet = book.active
    sheet.title = title
    sheet.append(header)
    for index, row in enumerate(rows, 2):
        sheet.append([*row, f"=B{index}-C{5-index}"])
    path = tmp_path / f"{title}.xlsx"
    book.save(path)
    check = {row[0]: {"ranges": [[title, f"D{i}"]], "expected": value, "formulas": True}
             for i, (row, value) in enumerate(zip(rows, expected), 2)}
    check["全部"] = {"ranges": [[title, "D2:D3"]], "expected": sum(expected), "formulas": True}
    manifest = tmp_path / "expect.json"
    manifest.write_text(json.dumps(check))
    args = [SKILLS / "document-skills/xlsx/scripts/validate_xlsx.py", path, "--expect", manifest]
    issues = json.loads(invoke(tmp_path, *args, rc=1))["issues"]
    assert len(issues) == 2 and all(item["code"] == "total_mismatch" for item in issues)
    for i in (2, 3):
        sheet[f"D{i}"] = f"=B{i}-C{i}"
    book.save(path)
    assert not json.loads(invoke(tmp_path, *args))["issues"]


def test_window_receipt_distinguishes_inclusion_from_last_observation_without_a_tie():
    audit = runpy.run_path(str(WINDOWS))["audit"]
    source = [{"id": "a", "timestamp": "2026-02-01T22:00:00Z"},
              {"id": "b", "timestamp": "2026-02-02T13:15:00Z"}]
    saved = [{"id": "a", "local": "2026-02-01T23:00:00+01:00", "group": "2026-01-26"},
             {"id": "b", "local": "2026-02-02T14:15:00+01:00", "group": "2026-02-02"}]
    for inclusive in (True, False):
        report = audit(source, saved, zone="Europe/Berlin", cutoff="2026-02-03T23:00:00Z",
                       hours=24, group="week", inclusive=inclusive)
        assert report["ok"]
        assert report["boundary_local"] == "2026-02-03T00:00:00+01:00"
        assert report["inclusive"] is inclusive
        assert report["last_eligible_group"] == {"group": "2026-02-02", "count": 1}
    missing = audit(source, saved[:1], zone="Europe/Berlin", cutoff="2026-02-03T23:00:00Z",
                    hours=24, group="week")
    assert not missing["ok"]
    assert missing["last_eligible_group"] == {"group": "2026-02-02", "count": 1}
    empty = audit(source, [], zone="Europe/Berlin", cutoff="2026-02-01T00:00:00Z", hours=24)
    assert empty["ok"] and empty["last_eligible_group"] is None
