---
name: xlsx
description: "Comprehensive spreadsheet creation, editing, and analysis with support for formulas, formatting, data analysis, and visualization. When Claude needs to work with spreadsheets (.xlsx, .xlsm, .csv, .tsv, etc) for: (1) Creating new spreadsheets with formulas and formatting, (2) Reading or analyzing data, (3) Modify existing spreadsheets while preserving formulas, (4) Data analysis and visualization in spreadsheets, or (5) Recalculating formulas"
keywords: [excel, xlsx, xls, xlsm, csv, tsv, spreadsheet, formula, 表格, 电子表格, 数据透视, 透视表, 公式, 数据分析, 报表]
license: Proprietary. LICENSE.txt has complete terms
---

## New workbooks with tables and formulas

1. Read the request and source headers. Use `validate_table` for original CSV/TSV inputs. Keep the baseline inputs unchanged. Identify each requested **output** by its definition, including intermediate quantities that can be negative. Put limits or rounding only on the fields the user specified.
2. Build and save the requested file in one short, self-contained `execute_code` call with openpyxl (24,000 characters maximum). For longer code use one saved script. Use first-row headers, numeric inputs, text IDs, editable formulas, readable widths and native charts. Use stable group labels and formula ranges that survive reordering. Keep explanations as text, especially lines starting with `=`. Explain edge cases from the rules. When citing a row, look up the record ID. Skip unrequested decoration, previews and cache injection.
3. Call **`verify_excel`** on the saved file. For CSV/TSV models, pass the original source, the detail sheet, its unique key and the requested rules together. State the rules directly from the request using column names, independently of the generated Excel formulas. Include the summary for group totals and its chart. Example tool arguments

```json
{"path":"output/sales.xlsx","source":"orders.csv","sheet":"Orders","key":"id",
 "rules":{"net":"quantity - returns","due":"max(0, net) * price"},
 "summary":{"sheet":"Regions","by":"region","sum":["net","due"],"chart":"due"}}
```

The tool checks every original row by ID, every named formula, grouped sums and the requested chart links. It supports numeric expressions with + - * /, parentheses, ceil, floor, abs, round, min and max. With only `path` it checks workbook structure and formula errors, leaving business logic unchecked. Add `preserve` with the original .xlsx for append-only edits.

Compare the reported headers, sheets and rules with the request. Check written explanations against the rules, including cases where two edge conditions coincide. Numeric checks cannot verify prose. Use `formulas_by_sheet` for counts. On mismatch use the first cell, formula and source fields to correct the cause. Check the replacement after a change. Reuse successful results for unchanged files and rules. Use `refresh` for volatile formulas. When requirements are covered, publish the file and report the outcome. Do not write a second checker, read validator source or repeat the same checks.

### Bind formulas to headers

Write the requested names in order. Build references from the real header row. For example

```python
letters = {c.value: c.column_letter for c in sheet[1] if c.value is not None}
for row in range(2, sheet.max_row + 1):
    sheet[f"{letters['Amount']}{row}"] = f"={letters['Quantity']}{row}*{letters['Price']}{row}"
```

Never set `worksheet.auto_filter.ref` over an Excel Table. Its built-in filter owns that range. XlsxWriter indices are zero-based and inclusive. With row-one headers use `sheet.add_table(0, 0, len(rows), len(headers) - 1, options)`.

## Existing workbooks and analysis

- Preserve the template, styles, formulas, merged cells and unrequested sheets. Work on a copy before replacing an existing file. Never save a workbook loaded with `data_only=True` because it discards formulas. `openpyxl.load_workbook()` alone does not evaluate them. Empty caches are normal.
- For financial models store assumptions in referenced cells and document hardcoded sources. Unless the template differs, use blue inputs, black formulas, green cross-sheet references, red external links and yellow assumptions. Label units, show negatives in parentheses, zeros as dashes, percentages and multiples with one decimal and years without thousands separators.
- Reconcile multi-sheet allocations against source quantities, including hidden sheets. Propagate merged headings only within their ranges. Preserve totals when weights are missing and disclose assumptions. For a date window use real source rows and the workbook epoch. Example with an exclusive end date

```bash
python scripts/inspect_dates.py input.xlsx 2025-01-01 2025-04-01 'East!A2:A50' 'West!B3:B40' --year 2025 --out dates.json
```

Use a known reporting year for month/day text. Distinguish missing, invalid, outside-window and zero-weight records. Use the returned inside row IDs.

#### Multiple-sheet export example

Use keyword-only options after the writer in pandas `DataFrame.to_excel()` and `Series.to_excel()`. If closing a writer reports `At least one sheet must be visible`, fix the first write failure.

```python
import pandas as pd
from openpyxl import load_workbook

with pd.ExcelWriter("analysis.xlsx", engine="openpyxl") as writer:
    df.to_excel(writer, sheet_name="成绩明细", index=False)
    summary.to_excel(writer, sheet_name="关键结论", index=False)

workbook = load_workbook("analysis.xlsx", read_only=True, data_only=True)
try:
    assert workbook.sheetnames == ["成绩明细", "关键结论"]
    assert workbook["成绩明细"].max_row == len(df) + 1
    assert workbook["关键结论"].max_row == len(summary) + 1
finally:
    workbook.close()
```

## Checks outside the tool's scope

Only when the tool is unavailable or a distinct requirement needs it, use `python scripts/validate_xlsx.py <excel_file>` with optional `--preserve original.xlsx` and `--expect checks.json`. Derive expected values from the input. Example for a specific edit on a temporary copy

```json
{"change":{"set_inputs":[["Sales","B2",2],["Sales","C2",5]],"cells":["Sales","D2"],"expected":[[10]]}}
```

Use `cells` with a matching 2D array for individual values, `ranges` for a single same-unit sum and `header` for an ordered row. Group adjacent checks sharing the same edits. If recalculation is unavailable, check references and source calculations once and disclose the gap. Do not launch desktop apps, install a calculator or report unchecked values as verified. Only if cached results are requested, use [recalc.py](recalc.py) on a working copy and verify the final file.
