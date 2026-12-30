"""Regression tests for the builtin data-analysis-workflow skill."""

from __future__ import annotations

import json
import re
import runpy
import subprocess
import sys
from pathlib import Path

import openpyxl
import pandas as pd
import pytest

from box_agent.schema import Message
from box_agent.skill_context import SkillReferenceContext, read_reference
from box_agent.skill_runtime import SkillRuntime
from box_agent.tools.skill_loader import SkillLoader, _bounded_metadata_record
from box_agent.tools.skill_preload import resolve_explicit_skill_invocation

SKILLS_DIR = Path(__file__).resolve().parents[1] / "box_agent" / "skills"
SKILL_DIR = SKILLS_DIR / "data-analysis-workflow"
DATES_SCRIPT = SKILL_DIR / "scripts" / "inspect_dates.py"


def _load_skill():
    loader = SkillLoader(SKILLS_DIR)
    loader.discover_skills()
    skill = loader.get_skill("data-analysis-workflow")
    assert skill is not None
    return loader, skill


def _analysis_reference(skill):
    path = SKILL_DIR / "references/analysis.md"
    assert str(path) in skill.content
    return path.read_text(encoding="utf-8")


def test_data_analysis_workflow_description_fits_prompt_budget_without_truncation():
    loader, skill = _load_skill()
    assert skill.source == "builtin"
    assert not skill.broken

    desc_bytes = len(skill.description.encode("utf-8"))
    assert desc_bytes <= 512, f"description too long: {desc_bytes} bytes"

    _, truncated = _bounded_metadata_record(
        {"name": skill.name, "source": skill.source, "description": skill.description}
    )
    assert not truncated

    prompt = loader.get_skills_metadata_prompt()
    assert "data-analysis-workflow" in prompt
    assert "Catalog metadata was truncated" not in prompt


def test_excel_row_check_explains_when_to_preserve_or_map_headers():
    _, skill = _load_skill()
    assert "明细保留原始列名" in skill.content
    assert "按用户要求改名" in skill.content
    assert "按列名映射" in skill.content
    assert "summary.header_map" in skill.content


def test_reconciliation_exposes_a_rank_check_against_the_chosen_comparison_set():
    loader, skill = _load_skill()
    assert "对账" in skill.description and "排名" in skill.description
    assert "checked_rank" in skill.content and "排序方向" in skill.content
    assert loader.filter_by_query("请跨表对账并核实分组排名")[0].name == skill.name
    example = re.search(r"```python\n(def checked_rank\(.*?\n)```", _analysis_reference(skill), re.S)
    assert example
    namespace = {}
    exec(example[1], namespace)
    check = namespace["checked_rank"]
    saved = pd.DataFrame({
        "sales": [40, 30, 20, 10], "returns": [8, 6, 6, 2],
    }, index=["a", "b", "c", "d"])
    pool = saved.nlargest(3, "sales")
    with pytest.raises(ValueError, match="rank 3"):
        check(pool, "returns", "a", 1, ascending=True)
    assert check(pool, "returns", "b", 1, ascending=True) == 2  # joint first
    assert check(pool, "returns", "a", 1, ascending=False) == 1
    with pytest.raises(ValueError):
        check(saved.reset_index(), "index", 0, 1, ascending=False)
    with pytest.raises(ValueError):
        check(pd.concat([pool, pool]), "sales", "b", 1, ascending=True)


def test_exported_event_counts_use_original_instants_and_only_count_each_id_once(tmp_path):
    _, skill = _load_skill()
    script = SKILL_DIR / "scripts/check_windows.py"
    assert str(script) in skill.content and "--events" in skill.content
    starts, events, counts = (tmp_path / f"{name}.csv" for name in ("starts", "events", "counts"))
    starts.write_text(
        "id,timestamp,segment\n"
        "a,2026-03-08T01:00:00-05:00,first\n"
        "b,2026-03-08T06:00:00Z,second\n"
        "c,2026-03-08T06:00:01Z,second\n"
    )
    events.write_text(
        "id,timestamp\n"
        "a,2026-03-08T06:00:00Z\na,2026-03-08T07:00:00Z\n"  # start and repeat
        "b,2026-03-08T05:00:00Z\nb,2026-03-09T02:00:00-04:00\n"  # before and at end
        "c,2026-03-08T08:00:00Z\n"  # incomplete exposure
    )
    args = [
        sys.executable, str(script), str(starts), str(counts), "--events", str(events),
        "--hours", "24", "--cutoff", "2026-03-09T06:00:00Z", "--zone", "America/New_York", "--group", "week",
    ]
    for first, second, expected_errors in [(1, 0, 0), (0, 1, 2), (1, 1, 1)]:
        counts.write_text(
            "group,segment,eligible,matched\n"
            f"2026-03-02,first,1,{first}\n2026-03-02,second,1,{second}\n"
        )
        result = subprocess.run(args, text=True, capture_output=True, timeout=20)
        assert result.returncode == int(bool(expected_errors)), result.stderr
        report = json.loads(result.stdout)
        assert report["errors"] == expected_errors
        assert (report["eligible"], report["matched"]) == (2, 1)
        assert report["ok"] == (expected_errors == 0)
    counts.write_text("group,eligible,matched\n2026-03-02,2,1\n")
    result = subprocess.run(args, text=True, capture_output=True, timeout=20)
    assert result.returncode and "segment" in result.stderr


def test_event_groups_preserve_local_calendar_and_reject_duplicate_totals():
    audit = runpy.run_path(str(SKILL_DIR / "scripts/check_windows.py"))["audit_event_counts"]
    options = dict(cutoff="2026-07-01T00:00:00Z", hours=6, zone="Asia/Tokyo", group="month")
    starts = [{"id": "a", "timestamp": "2026-06-30T18:00:00Z"}]
    counts = [{"group": "2026-07", "eligible": "1", "matched": "0"}]
    assert audit(starts, counts, [], **options)["ok"]
    assert audit(starts, [], [], inclusive=False, **options)["ok"]
    with pytest.raises(ValueError, match="duplicate saved group"):
        audit(starts, counts * 2, [], **options)
    with pytest.raises(ValueError, match="offset"):
        audit(starts, counts, [{"id": "a", "timestamp": "2026-07-01T04:00:00"}], **options)


@pytest.mark.parametrize(
    "query",
    [
        "帮我分析这个 15 万行的 Excel 大文件并做分组统计",
        "解析这几份扫描版 PDF 发票并汇总金额",
        "提取 Word 文档里标黄行的表格内容",
        "从这张图表截图里提取数据并做趋势分析",
        "large excel chunked parquet analysis",
        "scanned pdf document analysis",
        "比较不同观察窗口内的用户留存率",
        "group purchases by cohort and timezone",
    ],
)
def test_data_analysis_workflow_matches_relevant_queries(query: str):
    loader, _ = _load_skill()
    matched_names = {item.name for item in loader.filter_by_query(query)}
    assert "data-analysis-workflow" in matched_names


@pytest.mark.parametrize(
    ("query", "expected_top"),
    [
        ("帮我新建一个带 SUM 和增长率公式的财务模型 Excel 表格", "data-analysis-workflow"),
        ("修改 budget.xlsx 里的预算数字并重新计算公式", "data-analysis-workflow"),
        ("帮我起草一份 800 字的项目周报并保存为 Word 文档", "docx"),
        ("把这三个 PDF 文件合并成一个并旋转第 2 页", "pdf"),
        ("帮我做一份关于 AI Agent 架构的 10 页 PPT 演示文稿", "pptx"),
        ("把这份销售数据做成一个单文件 HTML 数据看板给管理层看", "data-dashboard"),
        ("帮我分析这个 15 万行的销售数据.xlsx，统计各区域销售额并找出异常值", "data-analysis-workflow"),
        ("解析这 5 份扫描版 PDF 发票，提取金额并按月汇总", "data-analysis-workflow"),
        ("从这几份 Word 合同里提取所有标黄的表格行和字号异常段落", "data-analysis-workflow"),
        ("从这张柱状图截图里提取所有数据点，转成 Excel 表格分析", "data-analysis-workflow"),
    ],
)
def test_data_analysis_workflow_preserves_existing_skill_top_ranking(query: str, expected_top: str):
    loader, _ = _load_skill()
    matched = [item.name for item in loader.filter_by_query(query)]
    assert matched, f"No skills matched query: {query}"
    assert matched[0] == expected_top, f"Expected {expected_top} #1 for {query!r}, got {matched[:5]}"


def test_data_analysis_workflow_references_exist_and_are_not_skill_mds():
    _, skill = _load_skill()
    assert skill.skill_path is not None
    root = skill.skill_path.parent

    referenced = set(re.findall(r"references/[a-zA-Z0-9._-]+\.md", skill.content))
    assert referenced == {
        "references/analysis.md",
        "references/excel.md",
        "references/verification.md",
        "references/preview.md",
        "references/large-excel.md",
        "references/excel-patterns.md",
        "references/pdf-analysis.md",
        "references/word-analysis.md",
        "references/ppt-analysis.md",
        "references/image-data-extraction.md",
    }
    for rel in referenced:
        assert (root / rel).is_file(), f"Missing reference file: {rel}"

    refs_dir = root / "references"
    assert not list(refs_dir.rglob("SKILL.md"))


def test_multi_sheet_preview_after_verification_uses_isolated_outputs():
    guide = (SKILL_DIR / "references/preview.md").read_text(encoding="utf-8")
    assert "普通 Excel 交付不需要截图" in guide
    assert "等 `verify_excel` 返回" in guide
    assert "独立的临时输出目录" in guide
    assert "run_in_background=true" in guide


def test_data_analysis_workflow_hygiene_and_routing_boundaries():
    _, skill = _load_skill()
    for target in ("xlsx", "docx", "pdf", "pptx", "data-dashboard"):
        assert target in skill.content

    forbidden_substrings = (
        "/mnt/data",
        "/mnt/afs_agents",
        "/path/to/skills",
        "caption.py",
        "SN_API_KEY",
        "token.sensenova.cn",
        "applymap(",
        "ExcelWriter(parquet_path",
        '"/tmp/',
        "'/tmp/",
        "import fitz",
    )
    all_docs = [SKILL_DIR / "SKILL.md", *sorted((SKILL_DIR / "references").glob("*.md"))]
    for doc_path in all_docs:
        text = doc_path.read_text(encoding="utf-8")
        for bad in forbidden_substrings:
            assert bad not in text, f"Found forbidden {bad!r} in {doc_path.name}"

    for visual_ref in ("pdf-analysis.md", "word-analysis.md", "ppt-analysis.md", "image-data-extraction.md"):
        ref_text = (SKILL_DIR / "references" / visual_ref).read_text(encoding="utf-8")
        assert "inspect_images" in ref_text, f"{visual_ref} must route visual extraction to inspect_images"


def test_large_excel_reference_helpers_execute_cleanly_including_csv_fallback(tmp_path: Path, monkeypatch):
    ref_text = (SKILL_DIR / "references" / "large-excel.md").read_text(encoding="utf-8")
    code_blocks = re.findall(r"```python\n(.*?)```", ref_text, flags=re.DOTALL)
    assert len(code_blocks) >= 5

    ns: dict[str, object] = {}
    for block in code_blocks[:5]:
        exec(compile(block, "large-excel.md", "exec"), ns)

    xlsx_path = tmp_path / "sample.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sales"
    ws.append(["Region", "Amount", "Note"])
    for idx in range(12):
        ws.append(["East" if idx % 2 == 0 else "West", idx * 10, f"row-{idx}"])
    wb.save(xlsx_path)
    wb.close()

    info = ns["inspect_excel"](str(xlsx_path))
    assert info == {"Sales": {"rows": 12, "columns": ["Region", "Amount", "Note"]}}

    # Test CSV fallback when pyarrow is unavailable
    monkeypatch.setattr(ns["importlib"].util, "find_spec", lambda name: None if name == "pyarrow" else __import__("importlib.util").util.find_spec(name))
    cache_dir = tmp_path / "cache"
    cache_path = ns["stream_excel_to_cache"](str(xlsx_path), cache_dir=cache_dir, chunk_size=5)
    assert cache_path.suffix == ".csv"
    assert cache_path.is_file()

    df = ns["read_cached_table"](cache_path)
    assert len(df) == 12
    assert list(df.columns) == ["Region", "Amount", "Note"]

    df_opt = ns["optimize_dtypes"](df)
    assert len(df_opt) == 12

    out_xlsx = tmp_path / "out.xlsx"
    written = ns["write_large_excel"](df_opt, str(out_xlsx), sheet_name="Result")
    assert written == str(out_xlsx)
    reloaded = pd.read_excel(out_xlsx, sheet_name="Result")
    assert len(reloaded) == 12


def _excel_examples(filename: str, blocks: list[int]):
    text = (SKILL_DIR / "references" / filename).read_text(encoding="utf-8")
    examples = re.findall(r"```python\n(.*?)```", text, flags=re.DOTALL)
    ns = {}
    for index in blocks:
        exec(compile(examples[index], filename, "exec"), ns)
    return ns


@pytest.mark.parametrize("converter", ["convert_medium_excel_to_cache", "stream_excel_to_cache"])
@pytest.mark.parametrize("parquet", [False, True])
def test_excel_caches_keep_each_sheet_version_and_repeated_column(tmp_path, converter, parquet):
    if parquet:
        pytest.importorskip("pyarrow")
    ns = _excel_examples("large-excel.md", [0, 1, 2])
    ns["_has_pyarrow"] = lambda: parquet
    path = tmp_path / "book.xlsx"
    wb = openpyxl.Workbook()
    for i, sheet in enumerate([wb.active, wb.create_sheet("West")], 1):
        sheet.append(["Qty", "Qty", "Qty_2"])
        sheet.append([i, i * 10, 0])
    wb.save(path)

    def cache(name):
        return ns[converter](path, cache_dir=tmp_path, sheet_name=name)

    first = cache("Sheet")
    second = cache("West")
    wb["West"]["B2"] = 77
    wb.save(path)
    latest = cache("West")
    for cached, expected in [(first, [1, 10, 0]), (second, [2, 20, 0]), (latest, [2, 77, 0])]:
        frame = ns["read_cached_table"](cached)
        assert frame.columns.is_unique
        assert frame.iloc[0].astype(int).tolist() == expected


def test_detected_header_preserves_real_merge_boundaries_and_rejects_missing_fields(tmp_path):
    read = _excel_examples("excel-patterns.md", [1])["load_with_detected_header"]
    path = tmp_path / "grouped.xlsx"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Report"])
    ws.append(["Date", "East", None, None])
    ws.append([None, "Qty", "Hours", "Qty"])
    ws.merge_cells("A2:A3")
    ws.merge_cells("B2:C2")
    ws.append(["2026-07-01", 4, None, 0])
    wb.save(path)
    df = read(path, required_cols=("Date", "East"), header_rows=2)
    assert list(df.columns) == ["Date", "East / Qty", "East / Hours", "Qty"]
    assert pd.isna(df.iloc[0, 2])
    assert df.iloc[0, 3] == 0
    with pytest.raises(ValueError, match="Absent"):
        read(path, required_cols=("Absent",))


def test_period_rows_reconciles_month_sheet_with_actual_dates_and_invalid_rows():
    select = _excel_examples("excel-patterns.md", [2])["period_rows"]
    detail = pd.DataFrame(
        {"date": ["2026-06-30", "2026-07-01", None, "2026-09-30 23:59", "2026-10-01", "bad"]},
        index=range(2, 8),
    )
    selected, excluded = select(detail, "date", "2026-07-01", "2026-10-01", date_script=DATES_SCRIPT)
    assert list(selected.index) == [3, 5]
    assert excluded == {"missing": [4], "invalid": [7], "outside": [2, 6]}


@pytest.mark.parametrize("epoch_name", ["WINDOWS_EPOCH", "MAC_EPOCH"])
def test_period_rows_uses_source_epoch_and_only_explicit_year_for_partial_dates(epoch_name):
    from datetime import datetime

    from openpyxl.utils import datetime as xl

    select = _excel_examples("excel-patterns.md", [2])["period_rows"]
    epoch = getattr(xl, epoch_name)
    frame = pd.DataFrame({"sent": [
        xl.to_excel(datetime(2026, 6, 30), epoch),
        xl.to_excel(datetime(2026, 7, 1), epoch),
        datetime(2026, 8, 5), "9月16", "9月31日",
    ]})
    args = (frame, "sent", "2026-07-01", "2026-10-01")
    items, excluded = select(*args, date_script=DATES_SCRIPT, excel_epoch=epoch, year=2026)
    assert list(items.index) == [1, 2, 3]
    assert excluded == {"missing": [], "invalid": [4], "outside": [0]}
    assert select(*args, date_script=DATES_SCRIPT, excel_epoch=epoch)[1]["invalid"] == [3, 4]


def test_report_amount_scales_once_and_rounds_after_dividing_by_group_count():
    amount = _excel_examples("excel-patterns.md", [3])["report_amount"]
    assert str(amount(98765, units_per_major=100, count=4)) == "246.91"
    assert str(amount(-999, units_per_major=1000, count=3, places=3)) == "-0.333"
    assert str(amount("1.005", units_per_major=1)) == "1.01"
    for scale, count in [(0, 1), (100, 0), (10, 1.5)]:
        with pytest.raises(ValueError):
            amount(120, units_per_major=scale, count=count)


def test_legacy_ppt_summary_query_discovers_candidate_recovery_reference():
    loader, skill = _load_skill()
    query = "将四份合成资料汇总成一份 Word，逐文件标明实际内容及校验码，CSV 保留三行明细、总额和 done 小计，旧 PPT 保留首页标记"
    assert loader.filter_by_query(query)[0].name == "data-analysis-workflow"
    reference = SKILL_DIR / "references" / "ppt-analysis.md"
    assert str(reference) in skill.content
    instructions = reference.read_text(encoding="utf-8")
    helpers = re.findall(r'"<Skill Root Directory>/(scripts/[a-z_]+\.py)"', instructions)
    assert helpers == ["scripts/extract_binary_strings.py"]
    assert (SKILL_DIR / helpers[0]).is_file()
    assert '"$BOX_AGENT_PYTHON" "<Skill Root Directory>/' in instructions
    assert 'get_skill(skill_name="data-analysis-workflow")' in instructions
    assert "exact absolute directory" in instructions


def test_mixed_event_log_checks_the_saved_counts_without_intermediate_files(tmp_path):
    log, saved = tmp_path / "events.csv", tmp_path / "saved.csv"
    log.write_text(
        "uid,at,kind,team\n"
        "u,2026-01-05T16:00:00Z,renew,\n"
        "u,2026-01-06T01:00:00+08:00,open,B\n"
        "u,2026-01-05T15:00:00Z,open,A\n"
        "u,2026-01-05T15:30:00Z,renew,\n"
        "v,2026-01-05T23:00:00+08:00,open,A\n"
        "v,2026-01-05T17:00:00Z,renew,\n"  # exactly at end
        "v,2026-01-05T15:10:00Z,other,\n"
        "w,2026-01-05T16:00:00Z,open,A\n"
        "x,2026-01-11T16:01:00Z,open,A\n"
    )
    args = [
        sys.executable, str(SKILL_DIR / "scripts/check_windows.py"), str(log), str(saved),
        "--log", "uid", "at", "kind", "open", "renew", "--counts", "monday", "n", "hits",
        "--segment", "team", "unit", "--cutoff", "2026-01-05T17:00:00Z",
        "--hours", "2", "--zone", "Asia/Shanghai", "--group", "week",
    ]
    for hits, code in [(2, 1), (1, 0)]:
        saved.write_text(f"monday,unit,n,hits\n2026-01-05,A,2,{hits}\n")
        result = subprocess.run(args, text=True, capture_output=True, timeout=20)
        assert result.returncode == code, result.stderr
        report = json.loads(result.stdout)
        assert (report["eligible"], report["matched"], report["excluded"]) == (2, 1, 2)
        assert report["target_events"] == 3
        assert report["excluded_by_group"] == {"2026-01-05": 1, "2026-01-12": 1}
        assert report["boundary_local"] == "2026-01-05T23:00:00+08:00"
        assert report["last_eligible_group"] == {"group": "2026-01-05", "count": 2}
    saved.write_text("week,unit,n,hits\n")
    result = subprocess.run(args, text=True, capture_output=True, timeout=20)
    assert result.returncode == 2 and "monday" in result.stderr and "week" in result.stderr
    assert "Traceback" not in result.stderr
    saved.write_text("monday,unit,n,hits\n2026-01-05,A,2\n")
    result = subprocess.run(args, text=True, capture_output=True, timeout=20)
    assert result.returncode == 2 and "both counts" in result.stderr


def test_duplicate_claims_separate_in_scope_rows_keys_and_changed_membership():
    _, skill = _load_skill()
    example = re.search(r"```python\n(def duplicate_scope\(.*?\n)```", _analysis_reference(skill), re.S)
    assert example
    scope = {}
    exec(example[1], scope)
    rows = pd.DataFrame({"id": list("aaabbcc"), "keep": [False, True, True, True, True, False, False]})
    check = scope["duplicate_scope"]
    assert check(rows, "id", rows.keep) == (3, 2, 1)
    with pytest.raises(ValueError, match="Align"):
        check(rows, "id", rows.keep[::-1])


def test_unmapped_groups_show_window_totals_without_passing_the_export(tmp_path):
    source, saved = tmp_path / "jobs.csv", tmp_path / "counts.csv"
    source.write_text(
        "key,time,kind,team\n"
        "a,2026-02-01T00:00:00Z,enter,A\n"
        "b,2026-02-01T01:00:00Z,enter,B\n"
        "a,2026-02-01T01:00:00Z,done,A\n"
        "c,2026-02-01T03:00:00Z,enter,A\n"
    )
    args = [
        sys.executable, str(SKILL_DIR / "scripts/check_windows.py"), str(source), str(saved),
        "--log", "key", "time", "kind", "enter", "done",
        "--hours", "2", "--zone", "UTC", "--cutoff", "2026-02-01T03:00:00",
    ]
    saved.write_text("group,eligible,matched,team\n2026-02-01,2,1,A\n2026-02-01,1,0,B\n")

    def run(*more):
        return subprocess.run(args + list(more), text=True, capture_output=True, timeout=15)

    no_offset = run()
    assert no_offset.returncode == 2 and "--cutoff" in no_offset.stderr.splitlines()[-1]
    args[-1] += "Z"
    for n in (2, 1):
        saved.write_text(f"group,eligible,matched,team\n2026-02-01,{n},1,A\n2026-02-01,1,0,B\n")
        result = run()
        assert result.returncode == 1
        report = json.loads(result.stdout)
        assert not report["ok"] and report["errors"] > 0 and "--segment" in report["issue"]
        assert (report["eligible"], report["matched"], report["excluded"]) == (2, 1, 1)
        assert report["saved_row_totals"] == {"eligible": n + 1, "matched": 1}
        assert run("--segment", "team", "team").returncode == (n != 1)


def test_saved_brief_checks_the_claimed_amount_against_the_matching_export_row():
    _, skill = _load_skill()
    assert "简报" in skill.description
    example = re.search(r"```python\n(def check_displayed\(.*?\n)```", _analysis_reference(skill), re.S)
    assert example
    scope = {}
    exec(example[1], scope)
    check = scope["check_displayed"]
    check("1,234.57", "1234565", factor="0.001", places=2)
    check("0.00", 0, factor=100, places=2)
    with pytest.raises(ValueError, match="1234.57"):
        check("12,345.65", "1234565", factor="0.001", places=2)
    with pytest.raises(ValueError):
        check("1,23.45", 12345, factor="0.01", places=2)


def test_spreadsheet_rename_has_one_catalog_entry_and_keeps_legacy_requests():
    loader, current = _load_skill()
    pair = {"xlsx", current.name}
    assert set(loader.list_skills()) & pair == {current.name}
    assert {row["name"] for row in loader.list_skills_metadata()} & pair == {current.name}
    assert [s.name for s in loader.filter_by_query("xlsx") if s.name in pair] == [current.name]
    old = resolve_explicit_skill_invocation(loader, "/XLSX 调整预算")
    assert old and old.name == "xlsx" and old.declared_skill is current
    assert old.skill_path == current.skill_path and old.content == current.content
    assert "verify_excel" in current.content and "validate_table" in current.content
    for ref in ("analysis", "excel", "verification"):
        path = SKILL_DIR / f"references/{ref}.md"
        assert str(path) in current.content
        assert path.read_text(encoding="utf-8") not in current.content
    assert loader.get_trusted_skill_resource("xlsx", "scripts/verify_excel.py") == (
        SKILL_DIR / "scripts/verify_excel.py"
    )
    runtime = SkillRuntime(loader)
    runtime.select(["xlsx", current.name])
    assert runtime.selected_names == (current.name,)
    assert len(runtime.materialize_selected_messages([])) == 1
    runtime.select(["xlsx"])
    ((name, body),) = runtime.materialize_selected_messages([])
    assert name == "xlsx" and current.content in body


def test_restoring_an_old_workbook_read_loads_the_merged_instructions():
    loader, current = _load_skill()
    runtime = SkillRuntime(loader)
    validation = loader.validate_references(("xlsx",))
    assert validation.resolve("xlsx").path == str(current.skill_path)
    record = {"name": "xlsx", "sha256": "0" * 64, "loadOrder": 1,
              "source": "builtin", "path": "/previous/xlsx/SKILL.md", "deliveredComplete": True}
    with runtime.reference_scope(validation):
        runtime.restore_records([record])
    runtime.begin_turn()
    assert runtime.restoring_names == ("xlsx",)
    restored = runtime.state.reads["xlsx"]
    assert restored.path == str(current.skill_path)
    assert current.content in restored.prompt and not restored.delivered_complete


@pytest.mark.parametrize("disabled", ["xlsx", "data-analysis-workflow"])
def test_legacy_request_respects_disablement(disabled, tmp_path):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"disabledSkillNames": [disabled]}))
    loader = SkillLoader(SKILLS_DIR, skill_settings_path=path)
    loader.discover_skills()
    assert loader.get_skill("xlsx") is None
    assert resolve_explicit_skill_invocation(loader, "/xlsx") is None
    assert bool(loader.get_skill("data-analysis-workflow")) == (disabled == "xlsx")


@pytest.mark.parametrize("name", ["xlsx", "data-analysis-workflow"])
def test_legacy_name_cannot_replace_or_redirect_to_an_external_skill(tmp_path, name):
    root = tmp_path / name
    root.mkdir()
    (root / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Custom\nmetadata:\n  legacy_names: [other]\n---\nUser method"
    )
    loader = SkillLoader(sources=[(tmp_path, "user"), (SKILLS_DIR, "builtin")])
    loader.discover_skills()
    assert loader.get_skill(name).source == "user"
    assert loader.get_skill("other") is None
    if name != "xlsx":
        assert loader.get_skill("xlsx") is None


@pytest.mark.parametrize("names", [("xlsx", "data-analysis-workflow"), ("data-analysis-workflow", "xlsx")])
def test_restoring_both_previous_entries_preserves_history_and_sends_one_body(names):
    loader, current = _load_skill()
    runtime = SkillRuntime(loader, append_only_context=True)
    records = [{"name": name, "source": "builtin", "sha256": "0" * 64, "loadOrder": i}
               for i, name in enumerate(names, 1)]
    with runtime.reference_scope(loader.validate_references(names)):
        runtime.restore_records(records)
    runtime.begin_turn()
    assert tuple(item.name for item in runtime.read_facts) == names
    assert runtime.restoring_names == (current.name,)
    messages = [Message(role="user", content="继续")]
    batch = SkillReferenceContext(runtime).prepare_request(messages, budget_chars=50_000, defer_delivery=True)
    references = [r for m in batch.materialized_messages if (r := read_reference(m.content))]
    (metadata, body), = references
    assert metadata["name"] == current.name and current.content in body
    assert set(runtime.restore_diagnostics) == set(names)
    batch.on_committed()
    runtime.begin_turn()
    assert runtime.restoring_names == (current.name,)
    batch.on_response()
    runtime.begin_turn()
    assert not runtime.restoring_names


def test_window_facts_distinguish_observed_starts_and_exclusive_endpoints():
    audit = runpy.run_path(str(SKILL_DIR / "scripts/check_windows.py"))["audit_event_counts"]
    inputs = [{"id": "x", "timestamp": "2026-01-02T02:00:00Z"},
              {"id": "y", "timestamp": "2026-01-02T09:00:00Z"},
              {"id": "z", "timestamp": "2026-01-02T04:00:00Z"}]
    events = [{"id": "x", "timestamp": "2026-01-02T03:00:00Z"},
              {"id": "x", "timestamp": "2026-01-02T08:00:00Z"},
              {"id": "x", "timestamp": "2026-01-02T08:00:00Z"},
              {"id": "z", "timestamp": "2026-01-02T10:00:00Z"},
              {"id": "y", "timestamp": "2026-01-02T15:00:00Z"}]
    report = audit(inputs, [{"group": "2026-01-02", "eligible": "2", "matched": "1"}], events,
                   cutoff="2026-01-02T12:00:00Z", hours=6, zone="Asia/Shanghai")
    assert report["ok"] and report["boundary_local"] == "2026-01-02T14:00:00+08:00"
    assert report["latest_eligible_start_local"] == "2026-01-02T12:00:00+08:00"
    assert report["earliest_excluded_start_local"] == "2026-01-02T17:00:00+08:00"
    assert report["eligible_with_event_at_end"] == 2
    assert report["additional_matches_if_end_included"] == 1


def test_workbook_instructions_keep_print_layout_separate_from_chart_data():
    _, current = _load_skill()
    generation = current.content.split("## 核对并交付")[0]
    assert "仅交付工作簿时" in generation and "打印区域" in generation
    assert "原有打印设置" in generation
    chart = (SKILL_DIR / "references/excel.md").read_text(encoding="utf-8")
    assert "print_area" in chart and "chart references" in chart


def test_group_chart_example_round_trips_reordered_columns_and_excludes_total(tmp_path):
    guide = (SKILL_DIR / "references/excel.md").read_text(encoding="utf-8")
    example = next(code for code in re.findall(r"```python\n(.*?)```", guide, re.S) if "BarChart" in code)
    book = openpyxl.Workbook()
    summary = book.active
    summary.title = "Q'2"
    summary.append(["Overview"])
    summary.append(["Amount", "Units", "Region"])
    summary.append([3.14, 2, "A"])
    summary.append([2.25, 1, "B"])
    summary.append([5.39, 3, "Total"])
    exec(example, dict(summary=summary, header_row=2, group_labels=["A", "B"],
                       group_header="Region", metric_header="Amount"))
    path = tmp_path / "regions.xlsx"
    book.save(path)
    saved = openpyxl.load_workbook(path).active
    series = saved._charts[0].series[0]
    assert series.cat.numRef.f == "'Q''2'!$C$3:$C$4"
    assert series.val.numRef.f == "'Q''2'!$A$3:$A$4"
    assert not saved.print_area and saved["A3"].value == 3.14
