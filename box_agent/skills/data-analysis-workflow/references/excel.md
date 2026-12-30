# Workbook construction and editing

Paths are relative to the Skill root. Use the task's source headers and formulas. Keep the baseline inputs unchanged.

## Build the requested table

- Use one self-contained `execute_code` call with openpyxl for small tables. For a large multi-sheet script, save it once with `write_file` so you can patch a failing line without resending the whole program. Preserve IDs as text. Parse decimal fields such as prices as numbers without rounding or converting them to integers. Use the first row for the ordered headings unless a template or the user specifies otherwise.
- Give each requested sheet its own worksheet object. Keep a single data table in the checked columns. Put explanations in a separate notes sheet or outside those columns. Add a total or a second table only when requested.
- Use local cell references on the same sheet. When writing a formula with openpyxl, use English XLSX functions. For nonnegative values rounded up to whole units, `=ROUNDUP(F2,0)` works. For CEILING.MATH use `_xlfn.CEILING.MATH` in XLSX. Negative values can round differently.
- Derive the first and last data rows and columns from the actual data and headings. In a grouped total such as `=SUMIF('Detail'!$B$2:$B$51,$A2,'Detail'!$G$2:$G$51)`, `$A2` is the label on **this summary row**. Never tie that criterion to an example detail row. Reassigning a detail to another group must not relabel totals. Explain how to extend fixed ranges if mentioning new rows.
- For a native chart compute `first = header_row + 1` and `last = first + len(group_labels) - 1` on the summary sheet. Use these same bounds for both label and metric references. Keep detail bounds inside the aggregation formulas. Keep formula explanations as text, including lines starting with `=`. If a real example is requested, look up the record ID once and interpolate its inputs and outputs from that same row. Describe other boundary cases as rules.
- Leave print settings unchanged for workbook-only edits. For new sheets, set `print_area` only when a print layout is requested. Only for a requested print or PDF output, compare print bounds with the chart position and size if clipping occurs. Preserve correct chart references.
- Save the requested file. Use the shared verification procedure in the Skill entry. Only repair the cells or checks implicated by a discrepancy.

### Native chart from grouped totals

Use the actual saved headings for `group_header` and `metric_header`. Set `group_labels` to the groups written, excluding any total. Choose a clear anchor beside the table. Set `chart.width` and `chart.height` on the chart itself when needed. A built-in style avoids custom drawing properties.

```python
from openpyxl.chart import BarChart, Reference

cols = {c.value: c.column for c in summary[header_row] if c.value is not None}
last = header_row + len(group_labels)
chart = BarChart()
chart.type = "col"
chart.style = 10
chart.title = metric_header
chart.legend = None
chart.add_data(Reference(summary, min_col=cols[metric_header], min_row=header_row,
                         max_row=last), titles_from_data=True)
chart.set_categories(Reference(summary, min_col=cols[group_header],
                               min_row=header_row + 1, max_row=last))
summary.add_chart(chart, "E2")
```

After saving, use `verify_excel` with `summary.chart`. Its `acceptance.chart_series` reads the two ranges from the same saved series. Even text labels can use `numRef`, so a missing `cat.strRef` is inconclusive. For a layout requirement use the [whole-sheet preview](preview.md). PDF print margins can clip a complete chart.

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
"$BOX_AGENT_PYTHON" "<Skill Root Directory>/scripts/inspect_dates.py" input.xlsx 2025-01-01 2025-04-01 'East!A2:A50' 'West!B3:B40' --year 2025 --out dates.json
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
