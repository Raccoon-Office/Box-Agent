# Excel Analysis & Cleaning Patterns

Common patterns for messy spreadsheets, cross-sheet aggregation, CJK plotting, and verified exports.

## 1. Cross-Platform CJK Matplotlib Font Setup

Use the project font helper after adding chart text and before layout or export. It reads
the project's configured font directory (default: the project's fonts/ folder), then the
bundled fonts. It uses the chosen file directly for titles, axes, legends and annotations.
If the helper is unavailable on a standalone installation, use its installed system CJK
font stack. Font selection does not require a download.

```python
import os
import runpy
import matplotlib.pyplot as plt

# Use the figure created by the analysis code.
fig = plt.gcf()
font_helper = os.environ.get("BOX_AGENT_PROJECT_FONTS")
if font_helper:
    apply_font = runpy.run_path(font_helper)["apply_matplotlib_font"]
    apply_font(fig)
else:
    plt.rcParams["font.sans-serif"] = ["PingFang SC", "Microsoft YaHei", "SimHei", "Noto Sans CJK SC", "DejaVu Sans"]
fig.tight_layout()
fig.savefig("chart.png", dpi=180)
```

---

## 2. Headerless Sheets, Multi-Row Headers & Merged Cells

- **Merged groups**: only inherit the anchor within a real merged range. Blank quantities, dates and unrelated group cells must stay blank.
- **Columns with spaces**: preserve exact column names (e.g., `"是否通 过"`) or inspect `df.columns.tolist()` before indexing.
- **Small XLSX sheets**: identify the first header row by its required fields and specify the actual header depth. Keep the original Excel row numbers for reconciliation. Inspect uncached formulas separately.

```python
import openpyxl
import pandas as pd


def load_with_detected_header(file_path, sheet_name=0, required_cols=(), header_rows=1):
    wb = openpyxl.load_workbook(file_path, data_only=True)
    try:
        ws = wb.worksheets[sheet_name] if isinstance(sheet_name, int) else wb[sheet_name]
        for first, row in enumerate(ws.values, 1):
            fields = {str(v).strip() for v in row if v is not None}
            if fields and set(required_cols) <= fields:
                break
        else:
            raise ValueError(f"{ws.title}: header not found for {required_cols}")
        last = first + header_rows - 1
        if header_rows < 1 or last > ws.max_row:
            raise ValueError(f"{ws.title}: invalid header depth")
        labels = [list(row) for row in ws.iter_rows(min_row=first, max_row=last, values_only=True)]
        for area in ws.merged_cells.ranges:
            if first <= area.min_row <= last:
                for col in range(area.min_col, area.max_col + 1):
                    labels[area.min_row - first][col - 1] = ws.cell(area.min_row, area.min_col).value
        names = [
            " / ".join(str(v).strip() for v in levels if v is not None) or f"Col_{i}"
            for i, levels in enumerate(zip(*labels))
        ]
        if len(set(names)) != len(names):
            raise ValueError(f"{ws.title}: disambiguate repeated headers by column position")
        df = pd.DataFrame(ws.iter_rows(min_row=last + 1, values_only=True), columns=names)
        df.index += last + 1
        return df.dropna(how="all")
    finally:
        wb.close()
```

---

## 3. Data Cleaning & Outlier Detection

For period reports, apply the same half-open interval to every detail sheet. First separate headers, subtotals and notes. Keep excluded row IDs and counts per file and sheet. For Excel serial dates pass `excel_epoch=wb.epoch`. Only supply `year` for month/day text when the source establishes it.

```python
import pandas as pd


def period_rows(detail, date_col, start, end, *, excel_epoch=None, year=None):
    from openpyxl.utils.datetime import from_excel

    raw = detail[date_col].astype("string").str.strip().replace("", pd.NA)
    text = raw.copy()
    if excel_epoch is not None:
        serial = text.str.fullmatch(r"\d{1,7}(?:\.\d+)?", na=False)
        text.loc[serial] = text.loc[serial].map(
            lambda v: from_excel(float(v), epoch=excel_epoch).isoformat()
            if 1 <= float(v) < 2_950_000 else pd.NA
        )
    if year is not None:
        text = text.str.replace(r"^(\d{1,2})月(\d{1,2})日?$", rf"{year}-\1-\2", regex=True)
    dates = pd.to_datetime(text, format="mixed", errors="coerce")
    inside = dates.ge(start) & dates.lt(end)
    excluded = {
        "missing": detail.index[raw.isna()].tolist(),
        "invalid": detail.index[raw.notna() & dates.isna()].tolist(),
        "outside": detail.index[dates.notna() & ~inside].tolist(),
    }
    assert len(detail) == int(inside.sum()) + sum(map(len, excluded.values()))
    return detail.loc[inside].copy(), excluded
```

- **Numeric / percentage / unit normalization**:
  ```python
  # Strip currency/unit commas or '%' before numeric conversion
  s = df[col].astype(str).str.replace(",", "", regex=False).str.replace("%", "", regex=False).str.strip()
  df[col] = pd.to_numeric(s, errors="coerce")
  ```
- **Missing values & duplicates**: inspect `df.isna().sum()` and `df.duplicated(subset=[...]).sum()` before dropping; report both before and after row counts.
- **IQR outlier detection** (for skewed distributions):
  ```python
  q1, q3 = df[col].quantile(0.25), df[col].quantile(0.75)
  iqr = q3 - q1
  outliers = df[(df[col] < q1 - 1.5 * iqr) | (df[col] > q3 + 1.5 * iqr)]
  ```
- **Group-wise outliers** (columns whose scale depends on a category, e.g. unit price by product):
  ```python
  # groupby drops rows whose group key is missing; give them an explicit group
  # and fall back to whole-column bounds so they are still checked.
  missing_key = df[group_col].isna()
  key = df[group_col].astype("object").where(~missing_key, "<missing>")
  g = df[col].groupby(key)
  q1, q3 = g.transform("quantile", 0.25), g.transform("quantile", 0.75)
  q1, q3 = q1.where(~missing_key, df[col].quantile(0.25)), q3.where(~missing_key, df[col].quantile(0.75))
  iqr = q3 - q1
  flagged = (df[col] < q1 - 3 * iqr) | (df[col] > q3 + 3 * iqr) | df[col].isin([999999, 9999999, -1])
  print(flagged.sum(), missing_key.sum())  # outliers; rows needing a group-key review
  print(df[value_col].sum(), df.loc[~flagged, value_col].sum())  # impact on totals
  ```
  Report rows with a missing group key separately; do not silently drop them.

---

## 4. Multi-Sheet & Multi-File Aggregation

```python
from pathlib import Path
import pandas as pd


def combine_sheets(file_path: str) -> pd.DataFrame:
    sheets = pd.read_excel(file_path, sheet_name=None)
    frames = []
    for name, frame in sheets.items():
        frame = frame.copy()
        frame["_source_sheet"] = name
        frames.append(frame)
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
```

For multi-file directories, iterate all `.xlsx`/`.xls`/`.csv` files, tag `_source_file = path.name`, verify column alignment before `pd.concat`, and print summary counts per file.

---

## 5. Export & Verification

- Always pass keyword arguments to `to_excel` (required in pandas 3, works in pandas 2):
  ```python
  with pd.ExcelWriter("analysis_output.xlsx", engine="openpyxl") as writer:
      detail_df.to_excel(writer, sheet_name="明细", index=False)
      summary_df.to_excel(writer, sheet_name="汇总", index=False)
  ```
- Reopen with `openpyxl.load_workbook("analysis_output.xlsx", read_only=True, data_only=True)` in a `try/finally` block to verify sheet names and row counts.
- For XLSX, follow the `xlsx` skill's `validate_xlsx.py` check. Compare independently computed source totals to the final detail ranges. Reconcile each category including any “other” group. For rankings, check the winning label and value together, including ties.
