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
DSL = SKILLS / "presentation-design/skills/sn-ppt-dsl/scripts"
QUICK = SKILLS / "document-skills/pptx/scripts/validate_pptx_package.py"
MOTION = SKILLS / "browser-use/scripts/check_motion.py"
WINDOWS = SKILLS / "data-analysis-workflow/scripts/check_windows.py"


def invoke(tmp_path, *args, rc=0, python=sys.executable):
    result = subprocess.run([python, *args], cwd=tmp_path, text=True, capture_output=True, timeout=35)
    assert result.returncode == rc, result.stdout + result.stderr
    return result.stdout


def test_line_chart_review_reports_only_data_wholly_outside_an_explicit_axis(tmp_path):
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE

    deck = Presentation()
    for kind, values, bounds in [
        (XL_CHART_TYPE.LINE, (0.88, 0.96), (85, 100)),
        (XL_CHART_TYPE.LINE, (88, 96), (0.85, 1)),
        (XL_CHART_TYPE.LINE, (0.88, 0.96), (0.85, 1)),
        (XL_CHART_TYPE.LINE, (0.7, 1.1), (0.85, 1)),
        (XL_CHART_TYPE.LINE, (0.88, 0.96), (None, None)),
        (XL_CHART_TYPE.LINE_STACKED, (0.4, 0.5), (0.8, 1)),
    ]:
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        data = CategoryChartData()
        data.categories = ["A", "B"]
        data.add_series("Rate", values)
        if kind == XL_CHART_TYPE.LINE_STACKED:
            data.add_series("Other", values)
        chart = slide.shapes.add_chart(kind, Inches(1), Inches(1), Inches(6), Inches(3), data).chart
        chart.value_axis.minimum_scale, chart.value_axis.maximum_scale = bounds
        if bounds == (85, 100):
            # The built-in renderer omits the grouping element for ordinary lines.
            grouping = chart._chartSpace.xpath(".//c:lineChart/c:grouping")[0]
            grouping.getparent().remove(grouping)
    path = tmp_path / "ranges.pptx"
    deck.save(path)
    report = json.loads(invoke(tmp_path, DSL / "dsl.py", "verify", path))
    assert report["ok"]
    reviews = {item["page"]: item["review"] for item in report["chart_verification"] if "review" in item}
    assert set(reviews) == {1, 2}
    assert all(text in reviews[1] for text in ("0.88", "0.96", "85", "100", "纵轴"))
    data = report["chart_verification"][5]["data"]["series"]
    assert data == [
        {"name": "Rate", "labels": ["A", "B"], "values": ["0.4", "0.5"]},
        {"name": "Other", "labels": ["A", "B"], "values": ["0.4", "0.5"]},
    ]


def test_target_comparison_uses_aligned_chart_values_in_both_readbacks(tmp_path):
    from copy import deepcopy

    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE

    deck = Presentation()
    deck.slide_width, deck.slide_height = 12191695, 6858000
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    data = CategoryChartData()
    data.categories = ["Q1", "Q2", "Q3", "Q4"]
    data.add_series("目标｜时长（秒）", [4, 2, 3, 6])
    data.add_series("实际｜时长（秒）", [5, 2, 1, 4])
    slide.shapes.add_chart(XL_CHART_TYPE.LINE, 0, 0, Inches(6), Inches(3), data)
    path = tmp_path / "duration.pptx"
    deck.save(path)
    design = json.loads(invoke(tmp_path, DSL / "dsl.py", "verify", path))["chart_verification"][0]["data"]
    fast = json.loads(invoke(tmp_path, QUICK, path, "--readback").splitlines()[0])["pages"][0]["charts"][0]
    comparison = design["target_comparison"]
    assert comparison == fast["target_comparison"]
    assert "Q1 5>4、Q2 2=2、Q3 1<3、Q4 4<6" in comparison
    assert all(text in comparison for text in ("高于 1 项（Q1）", "等于 1 项（Q2）", "低于 2 项（Q3、Q4）"))
    assert "达标" not in comparison  # Lower duration might be better.

    readback = runpy.run_path(str(DSL / "chart_verification.py"))["chart_readback"]
    chart = slide.shapes[0].chart._chartSpace
    plot = chart.xpath(".//c:plotArea")[0]
    plot.append(deepcopy(chart.xpath(".//c:valAx")[0]))
    assert "target_comparison" not in readback(chart)
    plot.remove(plot[-1])
    fmt = chart.xpath(".//c:val//c:formatCode")[0]
    before = fmt.text
    fmt.text = "0.00%"
    assert "target_comparison" not in readback(chart)
    fmt.text = before
    chart.xpath(".//c:val//c:pt")[0].set("idx", "3")
    assert "target_comparison" not in readback(chart)


def test_target_comparison_skips_partial_or_ambiguous_pairs():
    compare = runpy.run_path(str(DSL / "chart_verification.py"))["_target_comparison"]
    actual = {"name": "Actual | Power (kW)", "labels": ["Jan", "Feb"], "values": ["1", "3"]}
    target = {"name": "Target | Power (kW)", "labels": ["Jan", "Feb"], "values": ["2", "3"]}
    assert "低于 1 项（Jan）" in compare([actual, target])
    for changes in ({"labels": ["Feb", "Jan"]}, {"values": ["2"]}, {"name": "Target audience"},
                    {"values": ["NaN", "0"]}, {"values": ["", "0"]}):
        assert compare([actual, {**target, **changes}]) is None
    assert compare([actual, target, target]) is None
    duplicates = [{**row, "labels": ["Jan", "Jan"]} for row in (actual, target)]
    assert compare(duplicates) is None
    assert compare([{**actual, "name": "实际营收"}, {**target, "name": "目标成本"}]) is None
    assert compare([{**actual, "name": "实际与目标差距"}, {**target, "name": "目标线"}]) is None
    for left, right in (("实际", "目标差距"), ("实际", "目标达成率"), ("实际", "目标"),
                        ("实际值", "90% 目标线"), ("实际｜成本（元）", "目标｜成本（万元）"),
                        ("实际｜成本（元）", "目标｜收入（元）"), ("实际｜流量", "目标｜流量")):
        assert compare([{**actual, "name": left}, {**target, "name": right}]) is None


@pytest.mark.parametrize("target", ["目标差距", "目标达成率", "目标｜电流（A）"])
def test_ambiguous_pairs_keep_values_in_both_readbacks(tmp_path, target):
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    data = CategoryChartData()
    data.categories = ["A", "B"]
    data.add_series("实际", [80, 75])
    data.add_series(target, [20, 25])
    slide.shapes.add_chart(XL_CHART_TYPE.LINE, 0, 0, Inches(6), Inches(3), data)
    path = tmp_path / "data.pptx"
    deck.save(path)
    design = json.loads(invoke(tmp_path, DSL / "dsl.py", "verify", path))["chart_verification"][0]["data"]
    fast = json.loads(invoke(tmp_path, QUICK, path, "--readback").splitlines()[0])["pages"][0]["charts"][0]
    assert design == fast and "target_comparison" not in design
    assert [row["values"] for row in design["series"]] == [["80", "75"], ["20", "25"]]


def test_readback_checks_every_page_after_details_are_omitted(tmp_path):
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE

    deck = Presentation()
    for page in range(1, 25):
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        slide.shapes.add_textbox(0, 0, Inches(4), Inches(2)).text = "A" * 950
        if page == 22:
            slide.shapes.add_textbox(0, 0, Inches(1), Inches(1)).text = "TODO"
        if page in (2, 21, 24):
            data = CategoryChartData()
            data.categories = ["east", "west"]
            data.add_series("Time", [2, 6])
            frame = slide.shapes.add_chart(XL_CHART_TYPE.LINE, 0, 0, Inches(4), Inches(3), data)
            chart = frame._element.xpath(".//c:chart")[0]
            chart.getparent().remove(chart)
    path = tmp_path / "briefing.pptx"
    deck.save(path)
    output = invoke(tmp_path, QUICK, path, "--readback", rc=1)
    report = json.loads(output.splitlines()[0])
    assert report["omitted_from_page"] < 21 and report["empty_chart_pages"] == [2, 21, 24]
    assert report["placeholder_pages"] == [22]
    assert report["slides"] == 24 and len(report["pages"]) == report["omitted_from_page"] - 1
    assert output.index("empty_chart_pages") < output.index('"pages"') and "PASSED" not in output


def test_fast_readback_uses_slide_order_and_distinguishes_label_overrides(tmp_path):
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE
    from pptx.oxml import parse_xml
    from pptx.oxml.ns import nsdecls

    deck = Presentation()
    deck.slide_width, deck.slide_height = 12191695, 6858000
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    slide.shapes.add_textbox(0, 0, Inches(3), Inches(1)).text = "渠道比较"
    data = CategoryChartData()
    data.categories = ["网点", "合伙人"]
    data.add_series("达成率", [0.725, 0.81])
    chart = slide.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, Inches(1), Inches(1),
                                   Inches(6), Inches(3), data).chart
    chart.plots[0].has_data_labels = True
    chart.plots[0].data_labels.number_format = "0.00%"
    chart.value_axis.tick_labels.number_format = "0%"
    chart._chartSpace.xpath(".//c:dLbls")[0].append(parse_xml(
        f'<c:dLbl {nsdecls("c", "a")}><c:idx val="1"/><c:tx><c:rich>'
        '<a:p><a:r><a:t>计划 97%</a:t></a:r></a:p></c:rich></c:tx></c:dLbl>'))
    other = deck.slides.add_slide(deck.slide_layouts[6])
    other.shapes.add_table(1, 1, 0, 0, Inches(3), Inches(1)).table.cell(0, 0).text = "年度目标 TODO"
    order = deck.slides._sldIdLst
    order.insert(0, order[-1])
    path = tmp_path / "readback.pptx"
    deck.save(path)
    output = invoke(tmp_path, QUICK, path, "--readback")
    result = json.loads(output.splitlines()[0])
    assert result["slides"] == 2 and result["aspect_ratio"] == pytest.approx(16 / 9, rel=1e-4)
    first, second = result["pages"]
    assert first["tables"] == 1 and first["text"] == ["年度目标 TODO"] and first["placeholder_candidates"] == ["TODO"]
    assert second["text_shapes"] == 1 and second["text"] == ["渠道比较"]
    saved = second["charts"][0]
    assert saved["series"] == [{"name": "达成率", "labels": ["网点", "合伙人"], "values": ["0.725", "0.81"]}]
    assert saved["label_formats"] == ["0.00%"] and saved["axis_formats"] == ["0%"]
    assert "计划 97%" in str(saved["custom_labels"]) and "review" in saved
    assert "PASSED" in output
    assert invoke(tmp_path, QUICK, path).strip() == "PASSED"


def test_fast_readback_preserves_adjacent_counts_and_rates_as_separate_cells(tmp_path):
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    table = slide.shapes.add_table(1, 3, 0, 0, Inches(5), Inches(1)).table
    values = ["160", "124", "77.50%"]
    for cell, text in zip(table.rows[0].cells, values):
        cell.text = text
    path = tmp_path / "table.pptx"
    deck.save(path)
    output = invoke(tmp_path, QUICK, path, "--readback")
    assert json.loads(output.splitlines()[0])["pages"][0]["text"] == values
    assert "相邻单元格" in output and "缺失" in output
    assert invoke(tmp_path, QUICK, path).strip() == "PASSED"


@pytest.mark.parametrize("value,fmt,expected", [
    (75, "0.00%", "7500.00%"), (0.75, "0.00%", None),
    (75, '0"%"', None), (75, r"0\%", None), (75, "General", None),
])
def test_chart_readback_shows_percentage_scaling_without_rewriting_units(tmp_path, value, fmt, expected):
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    data = CategoryChartData()
    data.categories = ["项目"]
    data.add_series("进度", [value])
    chart = slide.shapes.add_chart(XL_CHART_TYPE.BAR_CLUSTERED, 0, 0, Inches(6), Inches(3), data).chart
    chart.plots[0].has_data_labels = True
    chart.plots[0].data_labels.number_format = fmt
    path = tmp_path / "units.pptx"
    deck.save(path)
    before = path.read_bytes()
    report = json.loads(invoke(tmp_path, QUICK, path, "--readback").splitlines()[0])
    info = report["pages"][0]["charts"][0]
    assert info["series"][0]["values"] == [str(value)] and path.read_bytes() == before
    if expected:
        assert expected in info["percent_review"]
    else:
        assert "percent_review" not in info


def test_readback_reports_an_empty_chart_frame_alongside_a_valid_chart(tmp_path):
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    data = CategoryChartData()
    data.categories = ["A", "B"]
    data.add_series("Sales", (12, 16))
    for x in (0, 4):
        frame = slide.shapes.add_chart(XL_CHART_TYPE.LINE, Inches(x), 0, Inches(4), Inches(3), data)
    # Consolidating charts by hand can remove the reference but leave the second frame.
    chart = frame._element.xpath(".//c:chart")[0]
    chart.getparent().remove(chart)
    path = tmp_path / "consolidated.pptx"
    deck.save(path)

    output = invoke(tmp_path, QUICK, path, "--readback", rc=1)
    result = json.loads(output.splitlines()[0])
    assert "empty chart frame" in result["unverified"] and "1" in result["unverified"]
    assert result["pages"][0]["charts"][0]["series"][0]["values"] == ["12", "16"]
    assert "PASSED" not in output


def test_large_chart_readback_signals_incomplete_evidence(tmp_path):
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    data = CategoryChartData()
    data.categories = ["Category " + str(i) for i in range(90)]
    data.add_series("Calls", list(range(90)))
    slide.shapes.add_chart(XL_CHART_TYPE.LINE, 0, 0, Inches(6), Inches(3), data)
    path = tmp_path / "large.pptx"
    deck.save(path)
    record = json.loads(invoke(tmp_path, QUICK, path, "--readback").splitlines()[0])
    chart = record["pages"][0]["charts"][0]
    assert chart["truncated"] and len(chart["series"][0]["values"]) < 90


def test_fast_readback_does_not_move_a_later_value_into_a_blank_point(tmp_path):
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    data = CategoryChartData()
    data.categories = ["A", "B", "C"]
    data.add_series("Count", [1, None, 3])
    slide.shapes.add_chart(XL_CHART_TYPE.LINE, 0, 0, Inches(6), Inches(3), data)
    path = tmp_path / "gap.pptx"
    deck.save(path)
    record = json.loads(invoke(tmp_path, QUICK, path, "--readback").splitlines()[0])
    saved = record["pages"][0]["charts"][0]
    assert saved["truncated"] and "values" not in saved["series"][0]
    assert "unverified" in saved["series"][0]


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
    checked = json.loads(invoke(tmp_path, DSL / "dsl.py", "verify", path))["number_review"]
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
    check = runpy.run_path(str(DSL / "check_numbers.py"))["check_numbers"]
    assert check(path)["status"] == "no_conflicts"


def test_explicit_share_uses_only_its_own_operands_and_saved_notes(tmp_path):
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    slide.shapes.add_textbox(0, 0, Inches(6), Inches(1)).text = "修复 4.8 公顷，占 12 公顷的 45%。"
    slide.notes_slide.notes_text_frame.text = "回收 1,500 kg 占 2,000 kg 的 83.0%。"
    path = tmp_path / "recovery.pptx"
    deck.save(path)
    before = path.read_bytes()
    fast = invoke(tmp_path, QUICK, path, "--readback", rc=1)
    design = json.loads(invoke(tmp_path, DSL / "dsl.py", "verify", path))["number_review"]
    assert design["status"] == "review" and design["message"] in fast
    assert "第1页 4.8÷12 约为 40%" in fast and "第1页备注 1,500÷2,000 约为 75.0%" in fast
    assert path.read_bytes() == before


def test_compound_shares_do_not_trigger_corrections_in_either_pptx_mode(tmp_path):
    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    slide.shapes.add_textbox(0, 0, Inches(8), Inches(1)).text = (
        "培训时长 1 小时 30 分钟，占 120 分钟的 75%。\n用地 1 公顷 500 平方米，占 15000 平方米的 70%。"
    )
    slide.notes_slide.notes_text_frame.text = "A、B 两组各 25 人，占 100 人的 50%。"
    path = tmp_path / "compound.pptx"
    deck.save(path)
    assert "PASSED" in invoke(tmp_path, QUICK, path, "--readback")
    assert json.loads(invoke(tmp_path, DSL / "dsl.py", "verify", path))["number_review"]["status"] == "no_conflicts"


@pytest.mark.parametrize("text, expected", [
    ("培训1小时30分钟，占120分钟的75%", None),
    ("培训1小时零30分钟，占120分钟的75%", None),
    ("培训1小时又30分钟，占120分钟的75%", None),
    ("用地1公顷500平方米，占15000平方米的70%", None),
    ("A、B两组各25人，占100人的50%", None),
    ("两批分别为20人和30人，占100人的50%", None),
    ("1 kg 500 g 占 2000 g 的 75%", None),
    ("1升500毫升，占2000毫升的75%", None),
    ("2025年完成27人，占36人的70%", "75%"),
    ("1小时30分钟，占120分钟的75%。完成27人，占36人的70%", "75%"),
    ("气体 1 升，占 3 升的 33.3%。", None),
    ("气体 1 升，占 3 升的 44.4%。", "33.3%"),
    ("12千克，占0千克的60%", "分母为零"),
    ("面积 3 平方米，占 0.2 公顷的 30%", None),
    ("延期 4 天，约占 6 天的 70%", None),
    ("延期约 4 天，占 6 天的 70%", None),
    ("延期 4 天，占 6 天的 60%～80%", None),
    ("申请 3 台。占 10 台的 40%", None),
    ("4 kg 占 10 kg 的 35%以上", None),
    ("至多 8 台，占 20 台的 35%", None),
    ("输送 4 升\n占 10 升的 80%", None),
    ("产量 40 吨，占上年总量的 20%", None),
    ("2 + 3 吨，占 10 吨的 50%", None),
    ("新增长度 20 米，占 40 米的 50% + 额外补偿", None),
    ("甲 40 米，乙 32 米，12 月进度 70%", None),
])
def test_share_evidence_must_be_complete_local_and_unambiguous(text, expected):
    check = runpy.run_path(str(DSL / "check_numbers.py"))["_division_conflicts"]
    results = list(check(text))
    if expected:
        assert len(results) == 1 and expected in results[0]
    else:
        assert results == []


def test_both_modes_report_the_same_table_notes_and_explicit_quarter_series(tmp_path):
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
    checked = json.loads(invoke(tmp_path, DSL / "dsl.py", "verify", *args))["number_review"]
    assert checked["status"] == "review" and checked["message"] in quick
    for finding in ("第3页", "25+11=36", "60%", "45%", "连续3季度"):
        assert finding in quick
    assert "第1页" not in quick
    table.cell(0, 1).text = "60%"
    slide.notes_slide.notes_text_frame.text = "25+11=36。已连续三季度低于80%"
    report.save(path)
    assert "PASSED" in invoke(tmp_path, QUICK, *args)
    assert json.loads(invoke(tmp_path, DSL / "dsl.py", "verify", *args))["number_review"]["status"] == "no_conflicts"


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
    story = json.loads(invoke(tmp_path, DSL / "check_numbers.py", outline, *sources))
    design = json.loads(invoke(tmp_path, DSL / "dsl.py", "verify", target, *sources))["number_review"]
    quick = invoke(tmp_path, QUICK, target, *sources)
    for report, label in ((story, "大纲"), (design, "第1页备注")):
        assert report["status"] == "no_conflicts"
        evidence = report["fact_review"]
        assert label in evidence and "是否续签" in evidence and "合同终止" in evidence
        assert "决策" in evidence and "执行" in evidence
    assert design["fact_review"] in quick
    assert "fact_review" not in json.loads(invoke(tmp_path, DSL / "check_numbers.py", outline))


def test_story_checks_percent_only_and_unit_mismatch_before_confirmation(tmp_path):
    outline = tmp_path / "outline.md"
    outline.write_text("## 材料结构\n七成来自钢材\n钢材 41%\n12吨 + 5件 = 17吨")
    result = json.loads(invoke(tmp_path, DSL / "check_numbers.py", outline, rc=1))
    assert "70%" in result["message"] and "不同单位" in result["message"]
    outline.write_text("## 推进计划\n试行三周。预计节约34万元。")
    result = json.loads(invoke(tmp_path, DSL / "check_numbers.py", outline))
    assert result == {"status": "no_conflicts"}
    missing = json.loads(invoke(tmp_path, DSL / "check_numbers.py", outline, "--source", "missing.md", rc=1))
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


@pytest.mark.skipif(not os.getenv("BOX_AGENT_TEST_PYTHON"), reason="requires managed browser runtime")
def test_browser_plays_a_non_chart_animation_and_reports_real_lookup_failures(tmp_path):
    page = tmp_path / "orbit.html"
    page.write_text("""<button id="go">Run</button><input id="time" type="range" value="0">
      <div id="dot" style="position:absolute;left:110px;top:100px;width:10px;height:10px;border-radius:50%;background:black"></div>
      <script>
      go.onclick = () => {
        function frame() {
          time.valueAsNumber += 2;
          dot.style.left = 80 + 30*Math.cos(time.valueAsNumber/20) + 'px';
          dot.style.top = 100 + 30*Math.sin(time.valueAsNumber/20) + 'px';
          if (time.valueAsNumber < 100) requestAnimationFrame(frame);
        }
        requestAnimationFrame(frame);
      };
      </script>""")
    args = [MOTION, page, "--target", "#dot", "--play", "Run", "--range", "0", "100"]
    python = os.environ["BOX_AGENT_TEST_PYTHON"]
    rows = json.loads(invoke(tmp_path, *args, python=python))
    assert {row["width"] for row in rows} == {1200, 390}
    assert all(not row["issues"] and row["last"] == 100 and row["distance"] > 60 for row in rows)
    page.write_text("""<script>const lookup = id => document.getElementById(id);
      lookup("gone-" + 42).textContent = 'missing'</script>""")
    rows = json.loads(invoke(tmp_path, *args, rc=1, python=python))
    assert all("#gone-42" in str(row["issues"]) for row in rows)


@pytest.mark.skipif(not all(map(shutil.which, ("ffprobe", "ffmpeg"))), reason="requires FFmpeg")
def test_video_check_decodes_frames_and_reports_parameter_mismatches(tmp_path):
    movie = tmp_path / "test.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=s=160x90:d=1:r=10",
                    "-c:v", "mpeg4", str(movie)], check=True, timeout=15)
    contact = tmp_path / "sample.png"
    row, = json.loads(invoke(tmp_path, MOTION, movie, "--contact", contact, "--duration", "1",
                             "--size", "160", "90", "--fps", "10", "--silent", "--codec", "mpeg4"))
    assert row["visual_review"] == "required" and not row["issues"]
    assert contact.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    row, = json.loads(invoke(tmp_path, MOTION, movie, "--contact", "other.png", "--fps", "20", rc=1))
    assert row["issues"] == ["unexpected frame rate"]


@pytest.mark.skipif(not os.getenv("BOX_AGENT_TEST_PYTHON"), reason="requires managed Chromium")
def test_playback_rechecks_replay_pause_and_seek_on_the_final_page(tmp_path):
    page = tmp_path / "shuttle.html"
    html = """<button id="go">Go</button><button id="stopper">Hold</button><button id="again">Again</button>
      <input type="range" value="0" id="seek"><div id="item" style="position:absolute;width:5px;height:5px"></div>
      <script>
      let frame;
      function draw(){item.style.left = (80 + seek.valueAsNumber) + "px"}
      function advance(){seek.valueAsNumber += 1; draw(); if (seek.valueAsNumber < 100) frame=requestAnimationFrame(advance)}
      go.onclick=advance; stopper.onclick=()=>cancelAnimationFrame(frame);
      again.onclick=()=>{seek.value=0;advance()}; seek.oninput=draw; draw()
      </script>"""
    args = [MOTION, page, "--target", "#item", "--play", "Go", "--pause", "Hold", "--replay", "Again"]
    for broken in (False, True):
        page.write_text(html.replace("seek.oninput=draw;", "") if broken else html)
        rows = json.loads(invoke(tmp_path, *args, python=os.environ["BOX_AGENT_TEST_PYTHON"], rc=int(broken)))
        assert {r["width"] for r in rows} == {390, 1200}
        for row in rows:
            assert row["controls"]["paused"] and row["controls"]["replayed"]
            assert row["controls"]["seek_moved"] == (not broken)
            assert bool(row["issues"]) == broken
    # Resetting the slider to a fixed value is not playback.
    page.write_text(html.replace("seek.value=0;advance()", "seek.value=10;draw()"))
    rows = json.loads(invoke(tmp_path, *args, python=os.environ["BOX_AGENT_TEST_PYTHON"], rc=1))
    assert all(not row["controls"]["replayed"] for row in rows)


@pytest.mark.skipif(not (os.getenv("BOX_AGENT_TEST_PYTHON") and shutil.which("ffprobe")
                         and shutil.which("ffmpeg")), reason="requires managed Chromium and FFmpeg")
def test_director_checks_the_actual_source_and_decodes_the_requested_export(tmp_path, monkeypatch):
    # Marketplace installs live outside the built-in browser Skill directory.
    render = tmp_path / "user skills/hyperframes-video-director/scripts/render.py"
    render.parent.mkdir(parents=True)
    shutil.copyfile(SKILLS / "hyperframes-video-director/scripts/render.py", render)
    monkeypatch.setenv("BOX_AGENT_BUILTIN_SKILLS_DIR", str(SKILLS))
    # A stand-in renderer encodes a real clip. Both versions use the same project,
    # only the editable delivery directory lacks its local stylesheet.
    runner = tmp_path / "render_stub.py"
    runner.write_text("""import subprocess, sys
assert sys.argv[1] == 'render' and '--strict' in sys.argv
args = sys.argv
subprocess.run(['ffmpeg', '-loglevel', 'error', '-f', 'lavfi', '-i',
                'testsrc2=s=160x90:d=1:r=' + args[args.index('--fps')+1],
                '-c:v', 'mpeg4', args[args.index('--output')+1]], check=True)
""")
    monkeypatch.setenv("BOX_AGENT_NODE", sys.executable)
    monkeypatch.setenv("HYPERFRAMES_RUNNER_PATH", str(runner))
    project = tmp_path / "work"
    project.mkdir()
    page = '<link rel="stylesheet" href="./layout.css"><main>Film</main>'
    (project / "index.html").write_text(page)
    (project / "layout.css").write_text("main{color:red}")
    delivery = tmp_path / ("deliverables-" * 10)
    delivery.mkdir()
    (delivery / "editable.html").write_text(page)
    args = [render, project, "--source", delivery / "editable.html", "--fps", "10", "--size", "160", "90"]
    for ok in (False, True):
        if ok:
            (delivery / "layout.css").write_text("main{color:red}")
            # Explicit path wins if the host uses a different GUI skill root.
            monkeypatch.setenv("BOX_AGENT_BUILTIN_SKILLS_DIR", str(tmp_path / "other"))
            args.extend(["--checker", MOTION])
        png = tmp_path / f"frames-{ok}.png"
        result = invoke(tmp_path, *args, "--video", f"take-{ok}.mp4", "--contact", png,
                        python=os.environ["BOX_AGENT_TEST_PYTHON"], rc=0 if ok else 1)
        page_info, movie = json.loads(result)
        assert bool(page_info["issues"]) is not ok
        if not ok:
            assert "layout.css" in str(page_info["issues"])
        assert movie["fps"] == 10 and not movie["issues"] and png.stat().st_size > 0


@pytest.mark.skipif(not (os.getenv("BOX_AGENT_TEST_PYTHON") and shutil.which("ffprobe")
                         and shutil.which("ffmpeg")), reason="requires managed Chromium and FFmpeg")
def test_video_plugin_runs_its_own_checker_and_can_recheck_without_rendering(tmp_path, monkeypatch):
    scripts = tmp_path / "plugins/hyperframes-video/hyperframes-video-director/scripts"
    scripts.mkdir(parents=True)
    render = scripts / "render.py"
    shutil.copyfile(SKILLS / "hyperframes-video-director/scripts/render.py", render)
    shutil.copyfile(MOTION, scripts / "check_motion.py")
    monkeypatch.setenv("BOX_AGENT_BUILTIN_SKILLS_DIR", str(tmp_path / "no-browser-skill"))
    if chrome := os.getenv("BOX_AGENT_PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"):
        monkeypatch.setenv("HYPERFRAMES_BROWSER_PATH", chrome)
        monkeypatch.delenv("BOX_AGENT_PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH")
        monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path / "empty"))
    runner = tmp_path / "renderer.py"
    runner.write_text("""import subprocess, sys
assert '--strict' in sys.argv
print('Rendering project...')
subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=160x90:d=1:r=10',
                '-c:v', 'mpeg4', sys.argv[sys.argv.index('--output') + 1]], check=True)
""")
    monkeypatch.setenv("BOX_AGENT_NODE", sys.executable)
    monkeypatch.setenv("HYPERFRAMES_RUNNER_PATH", str(runner))
    (tmp_path / "index.html").write_text("<main>film</main>")
    args = [render, ".", "--video", "film.mp4", "--fps", "10", "--duration", "1", "--silent"]
    python = os.environ["BOX_AGENT_TEST_PYTHON"]
    result = invoke(tmp_path, *args, "--contact", "first.png", python=python)
    assert all(not row["issues"] for row in json.loads(result))
    assert (tmp_path / "first.png").stat().st_size > 0
    runner.unlink()
    (tmp_path / "index.html").write_text('<img src="missing.jpg">')
    result = invoke(tmp_path, *args, "--check-only", "--contact", "second.png", python=python, rc=1)
    source, video = json.loads(result)
    assert "missing.jpg" in str(source["issues"])
    assert video["size"] == [160, 90] and not video["issues"]


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="requires FFmpeg")
def test_steady_region_detects_brief_colour_shifts_without_rejecting_motion_elsewhere(tmp_path):
    # Moving chart on the right. A one-frame cast on the left would escape a five-frame sheet.
    for flash in (False, True):
        source = "testsrc2=s=160x90:d=1:r=12,drawbox=x=0:y=0:w=60:h=90:color=blue:t=fill"
        if flash:
            source += ",drawbox=x=0:y=0:w=60:h=90:color=red:t=fill:enable='eq(n,1)'"
        movie = tmp_path / f"chart-{flash}.mp4"
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", source,
                        "-c:v", "mpeg4", str(movie)], check=True)
        output = invoke(tmp_path, MOTION, movie, "--contact", f"{flash}.png",
                        "--steady-region", "0", "0", "44", "80", rc=int(flash))
        report, = json.loads(output)
        assert report["steady_region"]["frames"] == 12
        assert bool(report["issues"]) == flash
        if flash:
            assert report["steady_region"]["frame"] in (1, 2)
    invoke(tmp_path, MOTION, movie, "--contact", "bad.png",
           "--steady-region", "159", "1", "30", "10", rc=2)
    assert not (tmp_path / "bad.png").exists()


def test_nonexistent_explicit_checker_does_not_start_a_render(tmp_path, monkeypatch):
    render = SKILLS / "hyperframes-video-director/scripts/render.py"
    runner = tmp_path / "renderer.py"
    runner.write_text('from pathlib import Path; Path("started").touch()')
    monkeypatch.setenv("BOX_AGENT_NODE", sys.executable)
    monkeypatch.setenv("HYPERFRAMES_RUNNER_PATH", str(runner))
    (tmp_path / "index.html").touch()
    invoke(tmp_path, render, ".", "--video", "film.mp4", "--fps", "30", "--contact", "first.png",
           "--checker", "missing.py", rc=2)
    assert not (tmp_path / "started").exists()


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
    args = [SKILLS / "data-analysis-workflow/scripts/validate_xlsx.py", path, "--expect", manifest]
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


def test_design_receipt_leads_with_pending_work_and_saved_slide_properties(tmp_path):
    from pptx.dml.color import RGBColor

    deck = Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    slide.background.fill.solid()
    slide.background.fill.fore_color.rgb = RGBColor.from_string("ECEFF1")
    slide.shapes.add_textbox(0, 0, Inches(6), Inches(1)).text = "财务复盘"
    deck.slides.add_slide(deck.slide_layouts[6])
    path = tmp_path / "brief.pptx"
    deck.save(path)
    raw = invoke(tmp_path, DSL / "dsl.py", "verify", path)
    result = json.loads(raw)
    assert raw.index('"next_action"') < raw.index('"pages"')
    assert result["next_action"] == "preview" and result["pending_pages"] == [1, 2]
    assert result["aspect_ratio"] == pytest.approx(deck.slide_width / deck.slide_height, rel=1e-5)
    assert result["pages"][0]["background_rgb"] == "ECEFF1"
    assert result["pages"][0]["text_shapes"] == 1
    assert "background_rgb" not in result["pages"][1] and "delivery_path" not in result


def test_next_inspection_uses_full_risk_images_and_never_reopens_reviewed_pages(monkeypatch):
    monkeypatch.syspath_prepend(str(DSL))
    select = runpy.run_path(str(DSL / "verify.py"))["next_inspection"]
    pages = [{"page": i, "inspect": f"/deck/{i}.jpg", "risks": ["chart_rendering"] if i in (3, 6) else []}
             for i in range(1, 7)]
    batches = [{"pages": [1, 2, 3], "inspect": "/deck/group1.jpg"},
               {"pages": [4, 5, 6], "inspect": "/deck/group2.jpg"}]
    remaining = [p for p in pages if p["page"] != 2]
    first = select(remaining, batches)
    assert first == {"pages": [1, 3, 4, 5], "image_paths": ["/deck/1.jpg", "/deck/3.jpg", "/deck/4.jpg", "/deck/5.jpg"]}
    assert select(remaining[4:], batches) == {"pages": [6], "image_paths": ["/deck/6.jpg"]}
    pages[2]["risks"] = []
    assert select(pages, batches) == {"pages": [1, 2, 3], "image_paths": ["/deck/group1.jpg"]}
    assert select(pages[1:], batches)["image_paths"][0] == "/deck/2.jpg"


@pytest.mark.parametrize("preview_source", ["saved", "rendered"])
def test_review_reopens_only_the_page_with_changed_speaker_notes(tmp_path, monkeypatch, preview_source):
    monkeypatch.syspath_prepend(str(DSL))
    from verify import executable, make_review_images, rendered_text_report

    if preview_source == "rendered":
        office = executable("soffice") or Path("/Applications/LibreOffice.app/Contents/MacOS/soffice").is_file()
        if not office or not executable("pdftoppm"):
            pytest.skip("live rendering requires LibreOffice and Poppler")

    deck = Presentation()
    titles = ["Results", "Next steps"]
    for title in titles:
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        slide.shapes.add_textbox(Inches(1), Inches(1), Inches(6), Inches(1)).text = title
        slide.notes_slide.notes_text_frame.text = "First draft"
    path = tmp_path / "presentation.pptx"
    deck.save(path)

    def run(*args):
        return json.loads(invoke(tmp_path, DSL / "dsl.py", args[0], path, *args[1:]))

    def preview():
        if preview_source == "saved":
            # Hold pixels constant even on hosts without a native Office renderer.
            import pymupdf
            from PIL import Image
            from dsl import active_preview

            output = active_preview(path)
            output.mkdir(parents=True)
            pdf = output / "presentation.pdf"
            sheet = Image.new("RGB", (720, 270))
            with pymupdf.open() as doc:
                for index, title in enumerate(titles, 1):
                    page = doc.new_page(width=720, height=540)
                    page.insert_text((72, 86), title)
                    image = output / f"slide_{index:02}.png"
                    page.get_pixmap().save(image)
                    with Image.open(image) as thumb:
                        sheet.paste(thumb.resize((360, 270)), ((index - 1) * 360, 0))
                doc.save(pdf)
            sheet.save(output / "contact-sheet.png")
            make_review_images(path, output, rendered_text_report(path, pdf), [])
        return run("preview")

    first = preview()
    images = first["next_inspection"]["image_paths"]
    approved = run("review", "--pages", "1", "2", "--status", "pass", "--finding", "Both headings are legible.",
                   *(arg for image in images for arg in ("--evidence-image", image)))
    assert approved["visual_review"] == "passed"
    deck.slides[1].notes_slide.notes_text_frame.text = "Revised recommendation"
    deck.save(path)
    current = preview()
    assert current["reviewed_final_pages"] == [1]
    assert current["pending_pages"] == current["next_inspection"]["pages"] == [2]
    assert "delivery_path" not in current