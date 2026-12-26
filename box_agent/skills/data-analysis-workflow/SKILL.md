---
name: data-analysis-workflow
description: "跨表对账、关联去重、分组汇总与排名核验。交付表格和简报时，按分组键核对成稿数值与单位，失败后修正并重验。分析 CSV 事件、留存与转化、时区和观察窗口。也用于多 Sheet 与万行以上大表、扫描件、合同、图表的数据提取、清洗和跨文件核验。"
keywords: [数据分析, 表格分析, excel分析, 大文件, parquet, 流式读取, 数据清洗, 汇总统计, 透视表, 分组统计, 异常值, 留存率, 转化率, 观察窗口, 时区, cohort, retention, timezone, pdf解析, 扫描pdf, word分析, 合同分析, 发票提取, ppt提取, 图表提取, 表格识别, ocr, data analysis, large excel, chunked, document analysis]
---

# Data Analysis Workflow

End-to-end analysis workflow for spreadsheets (`.xlsx`, `.xls`, `.csv`), non-spreadsheet documents (`.pdf`, `.docx`, `.doc`, `.pptx`, `.ppt`), and data-bearing images/charts.

## Verify claims during export

Use the requested rules for the main result. Flag suspected source errors separately. Never shift valid timestamps or substitute inferred corrections without authorization. Schema checks alone cannot verify conclusions.

- **Tables and written summaries**: reread both saved files after the last edit. Select the exact row by key, then extract the corresponding numeric token from the claim about that key and metric. Derive the expected value from the saved row with the declared unit conversion. Fail on a missing, ambiguous or unequal value. Printing a boolean or finding the same number elsewhere cannot establish agreement. For decimal displays with comma grouping and half-up rounding:

```python
def check_displayed(token, source_value, *, factor, places):
    from decimal import Decimal, ROUND_HALF_UP
    import re
    if not re.fullmatch(r"[+-]?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)(?:\.[0-9]+)?", token):
        raise ValueError("Extract one numeric display value")
    scaled = Decimal(str(source_value)) * Decimal(str(factor))
    expected = scaled.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    if Decimal(token.replace(",", "")) != expected:
        raise ValueError(f"Saved claim {token} differs from expected {expected}")
```

- **Ranks and extremes**: reread the saved table, select the stated comparison set, then rank the claimed metric within it. Index by the unique group key. Before writing a claim, check amounts and rates separately. Report ties or apply the requested tie-break.

```python
def checked_rank(pool, metric, key, expected, *, ascending):
    import pandas as pd
    values = pool[metric]
    if not values.index.is_unique or values.isna().any() or not pd.api.types.is_numeric_dtype(values):
        raise ValueError("Require unique keys and a complete numeric metric")
    ranks = values.rank(method="min", ascending=ascending)
    actual = int(ranks.at[key])
    if actual != expected:
        raise ValueError(f"{key} has rank {actual} for {metric}, expected {expected}")
    return int((ranks == actual).sum())  # number sharing this rank
```

- **Distinct IDs with an event in [start, end)**: verify the final saved counts **directly** against the original mixed log when the earliest start per ID defines the group. Run this as part of export, substituting real headers and event values:

```sh
python scripts/check_windows.py log.csv saved.csv --log account time action joined returned --counts period users returners --segment team team --cutoff ISO --hours H --zone AREA/CITY --group week
```

  - `--log` takes three source column names, then the start and target event values. `--counts` maps the three saved columns. If rows are split by another key, pass `--segment SOURCE_COLUMN SAVED_COLUMN`. Use day, week (Monday) or month. Include the UTC offset on `--cutoff` and retain all source offsets.
  - For a full window require `start + duration <= cutoff` before counting a member. Verify against the last eligible start (`cutoff - duration`). If the checker rejects its arguments, correct the invocation. A second computation reusing the same eligibility predicate cannot verify that predicate.
  - For separate inputs or another start rule, use `python scripts/check_windows.py starts.csv counts.csv --events events.csv` with the same time options. Supply one start per ID (`id,timestamp`), only target events (all occurrences, `id,timestamp`) and saved `group,eligible,matched` counts. Include `segment` in both starts and counts for subgroups. For individual membership see Step 3.
  - On a mismatch, inspect the example IDs or groups against source rows before changing the calculation. Never adjust the saved result just to match a check. Recheck after changes. Compare the final prose to the reported local boundary, last observed eligible group and **all** excluded groups separately.
- **Counts after filtering and deduplication**: reproduce each number in the final text with the exact predicates it names, including joins and date limits. Distinguish duplicate rows, distinct keys and keys whose inclusion changes if operation order changes. For first-row wins, pass a boolean mask on the original rows:

```python
def duplicate_scope(rows, key, eligible):
    import pandas as pd
    if not rows.index.is_unique or not rows.index.equals(eligible.index) or eligible.isna().any():
        raise ValueError("Align the complete eligibility mask with the original rows")
    if rows[key].isna().any() or not pd.api.types.is_bool_dtype(eligible):
        raise ValueError("Require populated keys and a boolean eligibility mask")
    repeated = rows.duplicated(key, keep="first")
    dropped = rows.loc[repeated & eligible, key]
    retained = rows.loc[~repeated & eligible, key]
    return len(dropped), dropped.nunique(), dropped[~dropped.isin(retained)].nunique()
```

## Skill Routing Boundary

| Task | Use |
|---|---|
| Data exploration, large Excel (`>= 10k` rows) anti-OOM streaming, multi-sheet/multi-file aggregation, PDF/Word/PPT data extraction, chart/table image extraction | **`data-analysis-workflow`** (this skill) |
| Creating or editing formatted/formula `.xlsx`, `.docx`, `.pdf`, `.pptx` deliverables | `xlsx` / `docx` / `pdf` / `pptx` |
| Interactive single-file HTML dashboard / BI report | `data-dashboard` |

> When delivering a formatted `.xlsx` with tables or formulas, follow `xlsx` for keyword-only `to_excel(..., sheet_name=..., index=False)` and verify the saved workbook with `verify_excel`.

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

Use a streaming pass for sizing. Physical rows include blanks, headings and subtotals. They do not prove input coverage. Read formulas here so missing cached results cannot silently hide a row:

```python
import openpyxl

wb = openpyxl.load_workbook(file_path, read_only=True, data_only=False)
try:
    sheet_rows = {
        ws.title: sum(1 for _ in ws.iter_rows(values_only=True))
        for ws in wb.worksheets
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
- **Check coverage**: reconcile each input file and sheet (including hidden sheets) to parsed detail rows, excluded rows and reasons. Count relevant quantity cells by group before and after reshaping. Keep source row IDs. Inherit a group only inside its merged range. Flag missing formula caches, unparseable dates and out-of-period rows separately. Use the business date, even when it differs from the sheet name. See `references/excel-patterns.md`.
- **Calendar grouping**: Convert each timestamp to the requested zone once. Preserve its UTC instant. Derive calendar keys in local time, keeping elapsed-time windows separate. Recompute group keys from raw timestamps independently, especially across midnight, week boundaries and daylight-saving changes. Compare the exported groups individually even when grand totals match.
- **Elapsed windows**: during export verification run `scripts/check_windows.py raw.csv saved.csv --cutoff ISO --hours H --zone AREA/CITY --group day` with the skill Python. Use original `id,timestamp` and actual saved membership `id,local,group` (unique row IDs, ISO timestamps with offsets). Groups use local ISO dates, Monday dates for `week`, or YYYY-MM for `month`. Equality qualifies unless `--exclusive`. Check the latest eligible and first excluded rows, including ties. For calendar windows use the requested local boundaries instead.
  When the check passes, use `boundary_local` and `inclusive` to describe eligibility. State the event counting interval separately. Reconcile `last_eligible_group` with the saved totals and wording, including partially covered groups.
- **Clean & aggregate**: normalize units before aggregating. Use vectorized operations on large DataFrames. Keep explicit totals fixed per resource. A permitted proxy weight needs a stated basis and impact. Never invent a missing parameter or silently discard its total.
- **Numeric plausibility gate (before any total)**: for every amount/price/quantity/rate column, flag values outside robust bounds *within comparable groups* (per product/category/unit; a whole-column IQR hides outliers when groups differ in scale) and sentinel values such as `999999`, `-1`, `0`. Print the flagged row count and the key totals with and without them, then state in the deliverable whether they were excluded, kept or capped. A negative quantity or amount is often a return, refund or correction, not an error: check the data (e.g. a matching product/date, a status column) before calling it invalid. When the user defines the calculation (e.g. revenue = units × unit_price), apply it literally to every row, negatives included, for the primary answer; report the flagged rows and the alternative total beside it instead of excluding them. If a growth/decline or margin finding is driven by flagged rows, say so instead of attributing it to business causes.
- **Chart fonts**: apply the local font setup in the first section of the Excel patterns reference before figure layout or export.
- **Export**: keep intermediates in scratch space. Derive charts, ranks, subtotals, notes and the reply from one structured result. Independently compare the saved detail against original constraints, including per-group totals, date boundaries and any required unchanged cells. For XLSX, a successful `verify_excel` row check covers its declared rules. Use `preserve` for append-only work. Check remaining requirements separately. Fix the failing step and repeat affected checks. Report unresolved discrepancies, never claim full coverage or completion without evidence.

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
- **Data-quality log**: list every quality rule applied (duplicates, missing, a sign the field cannot have, numeric outliers) with affected row counts; a quality check reported as passed must include the outlier check.
- **Units & precision**: keep source units in intermediate totals. Generate narrative figures from the same totals and denominators as the exported data. Apply the display scale once, round only at the end and check the saved text against the results. See `report_amount` in `references/excel-patterns.md`. Distinguish counts, percentages and percentage points.
- **Alternative calculations**: rerun each stated filter order and duplicate retention rule from the raw rows. Check both the selected IDs and totals before quoting a difference. Some discarded rows may replace records already counted.
- **Native vision only**: for scanned PDFs, image-only slides, embedded document images, and chart/table screenshots, render/extract to temporary PNG/JPEG/WebP and call native `inspect_images` (never guess values from PIL pixel heuristics, never call external API scripts, and never write caches into builtin skill directories).
- **Workspace hygiene**: never write outside workspace/temp directories; use keyword arguments in `df.to_excel(path, sheet_name=..., index=False)` for pandas 2/3 compatibility.
