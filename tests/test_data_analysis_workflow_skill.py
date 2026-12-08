"""Regression tests for the builtin data-analysis-workflow skill."""

from __future__ import annotations

import re
from pathlib import Path

import openpyxl
import pandas as pd
import pytest

from box_agent.tools.skill_loader import SkillLoader, _bounded_metadata_record

SKILLS_DIR = Path(__file__).resolve().parents[1] / "box_agent" / "skills"
SKILL_DIR = SKILLS_DIR / "data-analysis-workflow"


def _load_skill():
    loader = SkillLoader(SKILLS_DIR)
    loader.discover_skills()
    skill = loader.get_skill("data-analysis-workflow")
    assert skill is not None
    return loader, skill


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


@pytest.mark.parametrize(
    "query",
    [
        "帮我分析这个 15 万行的 Excel 大文件并做分组统计",
        "解析这几份扫描版 PDF 发票并汇总金额",
        "提取 Word 文档里标黄行的表格内容",
        "从这张图表截图里提取数据并做趋势分析",
        "large excel chunked parquet analysis",
        "scanned pdf document analysis",
    ],
)
def test_data_analysis_workflow_matches_relevant_queries(query: str):
    loader, _ = _load_skill()
    matched_names = {item.name for item in loader.filter_by_query(query)}
    assert "data-analysis-workflow" in matched_names


@pytest.mark.parametrize(
    ("query", "expected_top"),
    [
        ("帮我新建一个带 SUM 和增长率公式的财务模型 Excel 表格", "xlsx"),
        ("修改 budget.xlsx 里的预算数字并重新计算公式", "xlsx"),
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
