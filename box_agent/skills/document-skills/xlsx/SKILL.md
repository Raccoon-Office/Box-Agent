---
name: xlsx
description: "Comprehensive spreadsheet creation, editing, and analysis with support for formulas, formatting, data analysis, and visualization. When Claude needs to work with spreadsheets (.xlsx, .xlsm, .csv, .tsv, etc) for: (1) Creating new spreadsheets with formulas and formatting, (2) Reading or analyzing data, (3) Modify existing spreadsheets while preserving formulas, (4) Data analysis and visualization in spreadsheets, or (5) Recalculating formulas"
keywords: [excel, xlsx, xls, xlsm, csv, tsv, spreadsheet, formula, 表格, 电子表格, 数据透视, 透视表, 公式, 数据分析, 报表]
license: Proprietary. LICENSE.txt has complete terms
---

## New workbooks with tables and formulas

For a new editable workbook, follow this short path unless the user requires a special format.

1. After input validation, build the complete file in one self-contained Python script using openpyxl. Use execute_code for a compact script (up to 24,000 characters). For longer scripts, save with write_file and run the file. Save directly to the requested new path with `wb.save(path)` before any optional preview. Keep tests in scratch space. For a replacement, validate a copy first. Use ordinary ranges, row-one headers unless otherwise requested, readable widths, simple styles, formulas and native charts. Omit unrequested title bands, navigation, print tuning, custom XML, cache injection and packaging helpers.
2. During the same pass compute independent controls from the original records. Write a small JSON manifest programmatically. Reopen the saved file once to check sheet names, dimensions and native chart links. Use stable group labels from the source, never positional links to arbitrary detail rows. Check explanation examples against their actual record IDs, including combined edge cases. Keep explanatory formulas as plain text.
3. Run the supplied `python scripts/validate_xlsx.py report.xlsx --expect checks.json` directly. It recalculates a temporary copy and checks every formula for errors. Use `cells` to compare entire rectangular blocks in one run, including each detail row and each summary, instead of writing your own recalculation or cache reader. For example, for a two-row source with units in B and price in C:

```python
import json
from pathlib import Path
checks = {
    "columns": {"header": ["Sales", "A1:D1"], "expected": ["ID", "Units", "Price", "Amount"]},
    "inputs": {"cells": ["Sales", "A2:C3"], "expected": [[key, qty, price] for key, qty, price in records]},
    "amounts": {"cells": ["Sales", "D2:D3"], "formulas": True,
                "expected": [[qty * price] for key, qty, price in records]},
}
Path("checks.json").write_text(json.dumps(checks), encoding="utf-8")
```

Use actual bounds. Use numbers for numeric inputs, even if the CSV parser gave strings. Use strings for IDs. For an edit scenario, add a check like `{"change":{"set_inputs":[["Sales","B2",2],["Sales","C2",5]],"cells":["Sales","D2"],"expected":[[10]]}}`. Use `cells` and a two-dimensional expected array for individual results. All scenario outputs must be formulas. Adjacent checks with identical set_inputs reuse one recalculation. Use `ranges` only for a single sum of values with the same units. Never sum quantities and amounts together. Include independent totals and one case per distinct rule in this same manifest. A missing cached value from openpyxl before recalculation is normal. Use the validator's status and first differing cell. For a mismatch, compare the formula_sample references, row-one labels and recalculated values with the intended source fields and record ID first. If a field is wrong, fix that reference before testing rounding or caches. Reuse completed checks on unchanged data. Keep the validator intact. Once all requested checks pass, publish the workbook. Do not rebuild to fill caches or render a PDF unless requested.

# Requirements for Outputs

## All Excel files

### Zero Formula Errors
- Every Excel model MUST be delivered with ZERO formula errors (#REF!, #DIV/0!, #VALUE!, #N/A, #NAME?)

### Preserve Existing Templates (when updating templates)
- Study and EXACTLY match existing format, style, and conventions when modifying files
- Never impose standardized formatting on files with established patterns
- Existing template conventions ALWAYS override these guidelines

## Financial models

### Color Coding Standards
Unless otherwise stated by the user or existing template

#### Industry-Standard Color Conventions
- **Blue text (RGB: 0,0,255)**: Hardcoded inputs, and numbers users will change for scenarios
- **Black text (RGB: 0,0,0)**: ALL formulas and calculations
- **Green text (RGB: 0,128,0)**: Links pulling from other worksheets within same workbook
- **Red text (RGB: 255,0,0)**: External links to other files
- **Yellow background (RGB: 255,255,0)**: Key assumptions needing attention or cells that need to be updated

### Number Formatting Standards

#### Required Format Rules
- **Years**: Format as text strings (e.g., "2024" not "2,024")
- **Currency**: Use $#,##0 format; ALWAYS specify units in headers ("Revenue ($mm)")
- **Zeros**: Use number formatting to make all zeros "-", including percentages (e.g., "$#,##0;($#,##0);-")
- **Percentages**: Default to 0.0% format (one decimal)
- **Multiples**: Format as 0.0x for valuation multiples (EV/EBITDA, P/E)
- **Negative numbers**: Use parentheses (123) not minus -123

### Formula Construction Rules

#### Assumptions Placement
- Place ALL assumptions (growth rates, margins, multiples, etc.) in separate assumption cells
- Use cell references instead of hardcoded values in formulas
- Example: Use =B5*(1+$B$6) instead of =B5*1.05

#### Formula Error Prevention
- Verify all cell references are correct
- Check for off-by-one errors in ranges
- Ensure consistent formulas across all projection periods
- Test with edge cases (zero values, negative numbers)
- Verify no unintended circular references

#### Documentation Requirements for Hardcodes
- Comment or in cells beside (if end of table). Format: "Source: [System/Document], [Date], [Specific Reference], [URL if applicable]"
- Examples:
  - "Source: Company 10-K, FY2024, Page 45, Revenue Note, [SEC EDGAR URL]"
  - "Source: Company 10-Q, Q2 2025, Exhibit 99.1, [SEC EDGAR URL]"
  - "Source: Bloomberg Terminal, 8/15/2025, AAPL US Equity"
  - "Source: FactSet, 8/20/2025, Consensus Estimates Screen"

# XLSX creation, editing, and analysis

## Overview

A user may ask you to create, edit, or analyze the contents of an .xlsx file. You have different tools and workflows available for different tasks.

## Important Requirements

**Excel Export**: Use `pandas` or `openpyxl` to write files. Use `recalc.py` only to bake results into the deliverable. The final validator checks formulas separately in a temporary copy when LibreOffice is available. No separate installation probe is needed.

### pandas Excel export compatibility

- In `DataFrame.to_excel()` and `Series.to_excel()`, pass every argument after the writer/path by keyword. In particular, use `df.to_excel(writer, sheet_name="关键结论", index=False)`, never `df.to_excel(writer, "关键结论", index=False)`. pandas 3 requires keyword-only arguments here; the keyword form also works with pandas 2. Do not downgrade pandas or switch Python environments to keep an old positional call working.
- Prepare the data before opening `ExcelWriter`, then write the intended sheets inside its context manager. After it closes, reopen the file and verify sheet names, row counts and key values before delivery.
- If writing raises `TypeError` about positional arguments, fix the call and rerun the export. With the `openpyxl` engine, closing a writer before any sheet was written can raise `At least one sheet must be visible` and obscure the original exception. Inspect the original traceback/exception context and fix the first write failure; adding a blank sheet or suppressing the error does not repair the missing report.

#### Multiple-sheet export example

Given prepared DataFrames `df` and `summary`, export them with explicit sheet names:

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

### Native charts and repair checks

- Build native charts from worksheet ranges. After saving, reopen the workbook and verify category and value references against the actual table, including first and last rows. Recalculate and compare the plotted totals with independent controls.
- Keep the last checked workbook intact. Try changes on a scratch copy and replace the target only after it passes the same checks. Never replace live references with cached values to improve a preview.
- A PDF export can clip charts or misrender labels. Unless a print layout was requested, do not repeatedly tune PDF output. If a preview looks wrong, check the saved ranges, series and anchors directly. Fix confirmed workbook defects together, recheck the changed parts and disclose any remaining visual uncertainty.

### Excel table and AutoFilter compatibility

- Never set `worksheet.auto_filter.ref` on a range that overlaps an Excel `Table` on the same worksheet. A table owns its own filter definition; writing both filters over the same cells creates an OOXML package that Excel repairs by deleting the table/filter.
- Keep requested header rows fixed. With XlsxWriter and headers in row 1, data rows excluding headers, use `sheet.add_table(0, 0, len(rows), len(headers) - 1, options)`. Both end indices are inclusive and zero-based. If extra columns appear, correct the generator bounds and reopen the sheet. For an optional table, a plain formatted range with a filter can avoid repeated XML repairs.
- For an openpyxl table, omit `worksheet.auto_filter.ref`. For example
  ```python
  table = Table(displayName="DataTable", ref="A1:C11")
  sheet.add_table(table)
  # Do not also set sheet.auto_filter.ref = "A1:C11"
  ```
- Use `worksheet.auto_filter.ref` only for a plain cell range that does not overlap any table.
- Before delivery run `python scripts/validate_xlsx.py <excel_file>` once per final version. It checks filter conflicts and recalculates formulas on a temporary .xlsx copy using `BOX_AGENT_SOFFICE` or PATH. Write formula explanations beginning with `=` as text. Check references against the actual headers.
- For totals or allocations, add `--expect checks.json` in the same call. Derive expected numbers independently from the inputs. For example, `{"hours":{"expected":30,"ranges":[["East","C2:C8"],["West","F2:F6"]]}}` sums the saved detail cells. Use separate checks per resource, category and required total. Exclude subtotals. Never use a generated summary as proof of its own detail. For append-only jobs add `--preserve original.xlsx` to compare existing values, formulas and merged ranges.
- On `invalid`, isolate the first failure, fix its cause and rerun the checks on the replacement. If the same failure persists, test a minimal example before rewriting. On `unverified` because no calculator (LibreOffice) is available, do not drive another spreadsheet app (Excel, Numbers, osascript/AppleScript), install one, or rerun the validator. Verify once in Python instead: reload with openpyxl, confirm each required cell holds the intended formula and that its references cover the right sheet, header column and full data range, and recompute the expected values from the source data with pandas. Then deliver and say that the formulas calculate when the file is opened and were checked by reference and independent recomputation, not by a calculator. For other `unverified` reasons, verify independently or disclose the gap. Never claim a failed or unchecked requirement passed. Separately verify date eligibility, chart data and requested layout.

- Store quantities, rates and amounts as numbers, including CSV imports. Keep identifiers as text. Review `numeric_text` warnings even when formulas calculate. Include required numeric input totals in `--expect` to reject text cells.
- Before debugging the calculation engine, look up the record ID in the saved sheet and compare the first mismatching row's inputs with the source. Titles and headers shift row numbers. Apply scenario edits only via `set_inputs` on temporary copies. Keep the baseline inputs unchanged.
- For explanations use actual source rows where possible. For behavior beyond the observed data, test one representative case per distinct rule. Add a named check to the same `--expect` file, e.g. `{"minimum_fee":{"set_inputs":[["Plan","B2",0]],"ranges":[["Plan","D2"]],"expected":5}}`. Each distinct scenario recalculates a temporary .xlsx copy. Use existing input cells and formula outputs. Derive the expected result from the requested rule, then compare the explanation to the measured result. Never change the original to run a scenario.

## Reading and analyzing data

For multi-sheet reports and allocations, reconcile each sheet (including hidden ones), detail row and quantity cell. Inherit headings only within actual merged ranges. Preserve totals per resource even if efficiency data is missing. Disclose allowed weighting assumptions and their impact, never invent rates.

When filtering by period, first run the date check on the original detail rows, one business-date range per relevant sheet. Example (end exclusive):

```bash
python scripts/inspect_dates.py input.xlsx 2025-01-01 2025-04-01 'East!A2:A50' 'West!B3:B40' --year 2025 --out dates.json
```

Use the actual reporting year for unambiguous month/day text such as `2月15` and disclose it. Omit `--year` if unknown. The script uses the workbook epoch for serials. Check invalid rows for other formats and missing formula results before excluding them. Use each sheet's `inside` row IDs from the scratch JSON to compute weights. Keep zero-weight rows separate. Reconcile the saved detail against eligible source rows, then use the same missing, invalid and outside counts in the reply.

### Data analysis with pandas
For data analysis, visualization, and basic operations, use **pandas** which provides powerful data manipulation capabilities:

```python
import pandas as pd

# Read Excel
df = pd.read_excel('file.xlsx')  # Default: first sheet
all_sheets = pd.read_excel('file.xlsx', sheet_name=None)  # All sheets as dict

# Analyze
df.head()      # Preview data
df.info()      # Column info
df.describe()  # Statistics

# Write Excel
df.to_excel('output.xlsx', index=False)
```

## Excel File Workflows

## CRITICAL: Use Formulas, Not Hardcoded Values

**Always use Excel formulas instead of calculating values in Python and hardcoding them.** This ensures the spreadsheet remains dynamic and updateable.

### Bind formulas to headers

When the user specifies output columns, preserve their exact names and order. Include a named check such as `{"columns":{"header":["Items","A1:C1"],"expected":["id","quantity","amount"]}}` in the same `--expect` JSON. Build the expected list from the request and original headers, including appended columns. If a total fails, compare the reported column label with the intended field before changing formulas.

For named columns, build references from the actual sheet after writing its headers. Never count letters by eye. For example, with unique headers:

```python
letters = {c.value: c.column_letter for c in sheet[1] if c.value is not None}
for row in range(2, sheet.max_row + 1):
    sheet[f"{letters['Amount']}{row}"] = f"={letters['Quantity']}{row}*{letters['Price']}{row}"
```

Compute controls by field name from the original input in parallel with writing. Check all required numeric totals against saved detail in the first validator call using `--expect`. For a dense range that must remain editable, include `"formulas":true`, e.g. `{"amount":{"ranges":[["Sales","D2:D9"]],"expected":175,"formulas":true}}`. On a total mismatch, `formula_sample.row_1_by_reference` shows row-one text for direct same-row inputs when available. Confirm the header row and compare these inputs to the required fields. The sample may be correct. Locate the first divergent row by field name, then fix the mapping before investigating rounding or calculation engines. Recheck any examples in the accompanying notes. Keep required formulas and native charts during repairs.

### ✅ CORRECT - Using Excel Formulas
```python
# Good: Let Excel calculate the sum
sheet['B10'] = '=SUM(B2:B9)'

# Good: Growth rate as Excel formula
sheet['C5'] = '=(C4-C2)/C2'

# Good: Average using Excel function
sheet['D20'] = '=AVERAGE(D2:D19)'
```

This applies to ALL calculations - totals, percentages, ratios, differences, etc. The spreadsheet should be able to recalculate when source data changes.

## Common Workflow
1. **Choose tool**: pandas for data, openpyxl for formulas/formatting
2. **Create/Load**: Create new workbook or load existing file
3. **Modify**: Add/edit data, formulas, and formatting
4. **Save**: Write to file
5. **Check the saved file** (required for every `.xlsx`/`.xlsm`). For editable formulas this step already performs temporary recalculation. Only follow the separate cache-writing instructions below if the user requires saved results.
   ```bash
   python scripts/validate_xlsx.py output.xlsx --expect checks.json
   ```
   Omit `--expect` when no numeric checks apply. A successful `openpyxl.load_workbook()` call alone is not sufficient. Reuse the verified results in the reply. Do not launch a second calculator to repeat a successful check.

### Creating new Excel files

```python
# Using openpyxl for formulas and formatting
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment

wb = Workbook()
sheet = wb.active

# Add data
sheet['A1'] = 'Hello'
sheet['B1'] = 'World'
sheet.append(['Row', 'of', 'data'])

# Add formula
sheet['B2'] = '=SUM(A1:A10)'

# Formatting
sheet['A1'].font = Font(bold=True, color='FF0000')
sheet['A1'].fill = PatternFill('solid', start_color='FFFF00')
sheet['A1'].alignment = Alignment(horizontal='center')

# Column width
sheet.column_dimensions['A'].width = 20

wb.save('output.xlsx')
```

### Editing existing Excel files

```python
# Using openpyxl to preserve formulas and formatting
from openpyxl import load_workbook

# Load existing file
wb = load_workbook('existing.xlsx')
sheet = wb.active  # or wb['SheetName'] for specific sheet

# Working with multiple sheets
for sheet_name in wb.sheetnames:
    sheet = wb[sheet_name]
    print(f"Sheet: {sheet_name}")

# Modify cells
sheet['A1'] = 'New Value'
sheet.insert_rows(2)  # Insert row at position 2
sheet.delete_cols(3)  # Delete column 3

# Add new sheet
new_sheet = wb.create_sheet('NewSheet')
new_sheet['A1'] = 'Data'

wb.save('modified.xlsx')
```

## Recalculating formulas

Only for a request to store cached results for readers that cannot calculate formulas, use [recalc.py](recalc.py) with the exact absolute path above, followed by the output filename and optional timeout in seconds. This runs a LibreOffice macro and rewrites the file. Use a working copy and validate the final version. A skipped or timed-out run leaves the cached values unverified. Do not use it as an installation probe or retry an unchanged failing command.

## Formula Verification Checklist

Quick checks to ensure formulas work correctly:

### Essential Verification
- [ ] **Test 2-3 sample references**: Verify they pull correct values before building full model
- [ ] **Column mapping**: Confirm Excel columns match (e.g., column 64 = BL, not BK)
- [ ] **Row offset**: Remember Excel rows are 1-indexed (DataFrame row 5 = Excel row 6)

### Common Pitfalls
- [ ] **NaN handling**: Check for null values with `pd.notna()`
- [ ] **Far-right columns**: FY data often in columns 50+ 
- [ ] **Multiple matches**: Search all occurrences, not just first
- [ ] **Division by zero**: Check denominators before using `/` in formulas (#DIV/0!)
- [ ] **Wrong references**: Verify all cell references point to intended cells (#REF!)
- [ ] **Cross-sheet references**: Use correct format (Sheet1!A1) for linking sheets

### Formula Testing Strategy
- [ ] **Start small**: Test formulas on 2-3 cells before applying broadly
- [ ] **Verify dependencies**: Check all cells referenced in formulas exist
- [ ] **Test edge cases**: Include zero, negative, and very large values

### Interpreting recalc.py Output
The script returns JSON with error details:
```json
{
  "status": "success",           // or "errors_found"
  "total_errors": 0,              // Total error count
  "total_formulas": 42,           // Number of formulas in file
  "error_summary": {              // Only present if errors found
    "#REF!": {
      "count": 2,
      "locations": ["Sheet1!B5", "Sheet1!C10"]
    }
  }
}
```

## Best Practices

### Library Selection
- **pandas**: Best for data analysis, bulk operations, and simple data export
- **openpyxl**: Best for complex formatting, formulas, and Excel-specific features

### Working with openpyxl
- Cell indices are 1-based (row=1, column=1 refers to cell A1)
- Use `data_only=True` to read calculated values: `load_workbook('file.xlsx', data_only=True)`
- **Warning**: If opened with `data_only=True` and saved, formulas are replaced with values and permanently lost
- For large files: Use `read_only=True` for reading or `write_only=True` for writing
- openpyxl preserves formulas without evaluating them. Verify the saved workbook as described above.

### Working with pandas
- Specify data types to avoid inference issues: `pd.read_excel('file.xlsx', dtype={'id': str})`
- For large files, read specific columns: `pd.read_excel('file.xlsx', usecols=['A', 'C', 'E'])`
- Handle dates properly: `pd.read_excel('file.xlsx', parse_dates=['date_column'])`

## Code Style Guidelines
**IMPORTANT**: When generating Python code for Excel operations:
- Write minimal, concise Python code without unnecessary comments
- Avoid verbose variable names and redundant operations
- Avoid unnecessary print statements

**For Excel files themselves**:
- Add comments to cells with complex formulas or important assumptions
- Document data sources for hardcoded values
- Include notes for key calculations and model sections
