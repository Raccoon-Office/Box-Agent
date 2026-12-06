# Excel Analysis & Cleaning Patterns

Common patterns for messy spreadsheets, cross-sheet aggregation, CJK plotting, and verified exports.

## 1. Cross-Platform CJK Matplotlib Font Setup

Never run `fc-list`, `find`, or `pip install` to hunt for fonts. Use this cross-platform fallback chain:

```python
import os
import matplotlib
import matplotlib.pyplot as plt
import matplotlib.font_manager as fm

_FONT_CANDIDATES = [
    # macOS
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/STHeiti Light.ttc",
    "/Library/Fonts/Arial Unicode.ttf",
    # Windows
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    # Linux
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    os.path.expanduser("~/.fonts/SimHei.ttf"),
]
for _font_path in _FONT_CANDIDATES:
    if os.path.exists(_font_path):
        fm.fontManager.addfont(_font_path)
        matplotlib.rcParams["font.family"] = fm.FontProperties(fname=_font_path).get_name()
        break
else:
    plt.rcParams["font.sans-serif"] = ["PingFang SC", "Microsoft YaHei", "SimHei", "WenQuanYi Zen Hei", "DejaVu Sans"]

matplotlib.rcParams["axes.unicode_minus"] = False
```

---

## 2. Headerless Sheets, Multi-Row Headers & Merged Cells

- **Merged group columns**: after loading, forward-fill merged group headers (`df[col] = df[col].ffill()`).
- **Columns with spaces**: preserve exact column names (e.g., `"是否通 过"`) or inspect `df.columns.tolist()` before indexing.
- **Dynamic header detection**: when title/note rows precede the real table header:

```python
import pandas as pd


def load_with_detected_header(file_path: str, sheet_name: str | int = 0, required_cols: tuple[str, ...] = ()) -> pd.DataFrame:
    raw = pd.read_excel(file_path, sheet_name=sheet_name, header=None)
    header_idx = 0
    if required_cols:
        for idx, row in raw.iterrows():
            vals = {str(v).strip() for v in row.tolist() if pd.notna(v)}
            if all(col in vals for col in required_cols):
                header_idx = idx
                break
    df = raw.iloc[header_idx + 1:].copy()
    df.columns = [str(c).strip() if pd.notna(c) else f"Col_{i}" for i, c in enumerate(raw.iloc[header_idx])]
    return df.dropna(how="all").reset_index(drop=True)
```

---

## 3. Data Cleaning & Outlier Detection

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
- If the exported workbook includes Excel `Table` objects, AutoFilters, or formulas, also follow the `xlsx` skill's `validate_xlsx.py` check before delivery.
