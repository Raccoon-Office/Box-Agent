---
name: data-analysis-workflow
description: "面向多 Sheet/万行以上大表与扫描件、合同、图表的数据分析工作流。覆盖流式分块防 OOM、清洗聚合、跨文件抽数及图表数值提取核验；侧重分析取数，不负责从零创作排版或制作页面。"
keywords: [数据分析, 表格分析, excel分析, 大文件, parquet, 流式读取, 数据清洗, 汇总统计, 透视表, 分组统计, 异常值, pdf解析, 扫描pdf, word分析, 合同分析, 发票提取, ppt提取, 图表提取, 表格识别, ocr, data analysis, large excel, chunked, document analysis]
---

# Data Analysis Workflow

End-to-end analysis workflow for spreadsheets (`.xlsx`, `.xls`, `.csv`), non-spreadsheet documents (`.pdf`, `.docx`, `.doc`, `.pptx`, `.ppt`), and data-bearing images/charts.

## Skill Routing Boundary

| Task | Use |
|---|---|
| Data exploration, large Excel (`>= 10k` rows) anti-OOM streaming, multi-sheet/multi-file aggregation, PDF/Word/PPT data extraction, chart/table image extraction | **`data-analysis-workflow`** (this skill) |
| Creating or editing formatted/formula `.xlsx`, `.docx`, `.pdf`, `.pptx` deliverables | `xlsx` / `docx` / `pdf` / `pptx` |
| Interactive single-file HTML dashboard / BI report | `data-dashboard` |

> When delivering a formatted `.xlsx` with Excel tables or formulas after analysis, also follow `xlsx`'s keyword-only `to_excel(..., sheet_name=..., index=False)` and `validate_xlsx.py` rules.

---

## Step 0 — Scope & Format Dispatch

1. **Detect single file vs directory**:
   ```python
   from pathlib import Path

   target = Path(input_path)
   SUPPORTED_EXTS = {".xlsx", ".xls", ".csv", ".pdf", ".docx", ".doc", ".pptx", ".ppt", ".png", ".jpg", ".jpeg", ".webp"}
   if target.is_dir():
       files = sorted(p for p in target.iterdir() if p.is_file() and p.suffix.lower() in SUPPORTED_EXTS)
   else:
       files = [target]
   ```
   When `target` is a directory or the user asks about multiple files, iterate and aggregate **every** matching file—never stop at the first file.
2. **Load only the needed reference file** relative to **Skill Root Directory** via `read_file`—do not load all references at once.

---

## Excel / CSV Core Workflow

### Step 1 — Count rows without full load

Use `openpyxl` `read_only=True` so large workbooks never OOM during inspection:

```python
import openpyxl

wb = openpyxl.load_workbook(file_path, read_only=True, data_only=True)
try:
    sheet_rows = {
        name: sum(1 for _ in wb[name].iter_rows(min_row=2, values_only=True))
        for name in wb.sheetnames
    }
finally:
    wb.close()
total_rows = sum(sheet_rows.values())
print(f"Sheets: {sheet_rows}, total_rows={total_rows}")
```

### Step 2 — Large-file gate (by `total_rows`)

| `total_rows` | Strategy | Action |
|---|---|---|
| `< 10,000` | Direct read | `pd.read_excel(file_path, sheet_name=target_sheet)` |
| `10,000 – 99,999` | Cache once | Convert once to Parquet (or CSV fallback if `pyarrow` is unavailable) in `tempfile.gettempdir()` / `$BOX_AGENT_SCRATCH_DIR`, then query from cache |
| `>= 100,000` | **Streaming required** | Read `references/large-excel.md` first and stream with `iter_rows` in chunks; **never** call full `pd.read_excel()` |

### Step 3 — Sample, clean, analyze, and export

- **Inspect schema safely**: `pd.read_excel(file_path, sheet_name=target_sheet, nrows=20)` (never full-load just to inspect columns).
- **Clean & aggregate**: handle merged cells (`ffill()`), headerless/multi-row headers, spaces in column names, numeric/unit normalization, and IQR outliers (see `references/excel-patterns.md`). On large DataFrames, use vectorized operations (`np.where`, boolean masks, `groupby().agg()`), never `df.apply(lambda...)` or `df.iterrows()`.
- **Numeric plausibility gate (before any total)**: for every amount/price/quantity/rate column, flag values outside robust bounds *within comparable groups* (per product/category/unit; a whole-column IQR hides outliers when groups differ in scale) and sentinel values such as `999999`, `-1`, `0`. Print the flagged row count and the key totals with and without them, then state in the deliverable whether they were excluded, kept or capped. If a growth/decline or margin finding is driven by flagged rows, say so instead of attributing it to business causes.
- **Chart fonts**: apply the local font setup in the first section of the Excel patterns reference before figure layout or export.
- **Export paths**: put temporary caches/intermediates in `tempfile.gettempdir()` or `$BOX_AGENT_SCRATCH_DIR`; write requested output files to relative paths in the active workspace and verify sheet names/row counts before finishing.

---

## Non-Spreadsheet & Visual Extraction Dispatch

Load only the reference matching the input format:

| Input Format | Reference File (relative to Skill Root Directory) |
|---|---|
| `>= 100k` row Excel / CSV | `references/large-excel.md` |
| Complex Excel headers, cleaning, charts, cross-sheet ops | `references/excel-patterns.md` |
| `.pdf` (text, tables, scanned pages, embedded charts) | `references/pdf-analysis.md` |
| `.docx` / `.doc` (body order, XML highlights/shading, embedded images) | `references/word-analysis.md` |
| `.pptx` / `.ppt` (slides, tables, embedded charts, image-only slides) | `references/ppt-analysis.md` |
| `.png` / `.jpg` / `.jpeg` / `.webp` or scanned/chart images | `references/image-data-extraction.md` |

---

## Verification & Delivery Rules

- **Full coverage**: always iterate all sheets, pages, slides, paragraphs, and files—never stop at index `0`.
- **Verify extracted tables**: print column headers and the first 3 rows before computing to catch shifted headers or merged-cell misalignment.
- **Data-quality log**: list every quality rule applied (duplicates, missing, invalid sign, numeric outliers) with affected row counts; a quality check reported as passed must include the outlier check.
- **Units & precision**: print intermediate values, keep original units, and distinguish absolute values vs percentages.
- **Native vision only**: for scanned PDFs, image-only slides, embedded document images, and chart/table screenshots, render/extract to temporary PNG/JPEG/WebP and call native `inspect_images` (never guess values from PIL pixel heuristics, never call external API scripts, and never write caches into builtin skill directories).
- **Workspace hygiene**: never write outside workspace/temp directories; use keyword arguments in `df.to_excel(path, sheet_name=..., index=False)` for pandas 2/3 compatibility.
