# Large-Scale Excel Analysis

Use this guide whenever `total_rows >= 10,000` (especially `>= 100,000` rows).

## Scale Decision Table

| Data Scale | Read Strategy | Reason |
|---|---|---|
| `< 10k` rows | `pd.read_excel(path, sheet_name=...)` | Fits comfortably in memory |
| `10k – 99k` rows | `convert_medium_excel_to_cache()` once → query cache | Avoids repeated slow `.xlsx` parsing |
| `100k – 1M` rows | `stream_excel_to_cache()` via `openpyxl` `read_only` + `iter_rows` | Full `pd.read_excel()` may OOM or time out |
| `> 1M` rows | Stream + split across sheets (`<= 1,048,576` rows/sheet) or export `.csv` | Excel worksheet row limit |

### Prohibited on Large DataFrames
- Do NOT call `pd.read_excel()` on `>= 100k` row sheets without `nrows`.
- Do NOT use `df.iterrows()` or `df.apply(lambda ...)` where vectorized ops work.
- Do NOT search system fonts with `fc-list` / `find` or run `pip install`.

---

## Core Method 1: Inspect Structure Without Loading Data

```python
import openpyxl


def inspect_excel(file_path):
    """Stream-inspect Excel sheets. Returns {sheet_name: {'rows': int, 'columns': list[str]}}."""
    wb = openpyxl.load_workbook(file_path, read_only=True, data_only=True)
    info = {}
    try:
        for name in wb.sheetnames:
            ws = wb[name]
            row_count = 0
            header = []
            for i, row in enumerate(ws.iter_rows(values_only=True)):
                if i == 0:
                    header = [str(c) if c is not None else f"Col_{j}" for j, c in enumerate(row)]
                else:
                    row_count += 1
            info[name] = {"rows": row_count, "columns": header}
    finally:
        wb.close()
    return info
```

---

## Core Method 2: Streaming Read to Cache (`100k+` Rows)

Uses `pyarrow.parquet.ParquetWriter` when available (strings avoid cross-chunk schema mismatches, convert numbers with `pd.to_numeric()` afterward). Otherwise writes UTF-8 CSV. These examples assume a single header row. For grouped headers, first identify the actual header span and group names. Keep the returned path per file and sheet for repeated reads. Each conversion writes a fresh snapshot.

```python
import csv
import gc
import importlib.util
import os
import tempfile
from pathlib import Path
import openpyxl
import pandas as pd


def _has_pyarrow() -> bool:
    return importlib.util.find_spec("pyarrow") is not None


def _new_cache_path(cache_dir: str | Path | None, ext: str) -> Path:
    base = Path(cache_dir) if cache_dir else Path(os.environ["BOX_AGENT_SCRATCH_DIR"])
    base.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=base, prefix="sheet-", suffix=ext, delete=False) as f:
        return Path(f.name)


def _column_names(row):
    # A dict keyed by raw headers silently overwrites repeated columns.
    names = []
    used = set()
    for idx, value in enumerate(row):
        base = str(value).strip() if value is not None else ""
        base = base or f"Col_{idx}"
        name = base
        suffix = 1
        while name in used:
            suffix += 1
            name = f"{base}_{suffix}"
        names.append(name)
        used.add(name)
    return names


def stream_excel_to_cache(
    excel_path: str,
    cache_dir: str | Path | None = None,
    sheet_name: str | None = None,
    chunk_size: int = 50_000,
) -> Path:
    """Stream Excel rows into a Parquet (or CSV fallback) cache with bounded memory."""
    use_parquet = _has_pyarrow()
    wb = openpyxl.load_workbook(excel_path, read_only=True, data_only=True)
    try:
        ws = wb[sheet_name] if sheet_name else wb.active
        rows = ws.iter_rows(values_only=True)
        header = _column_names(next(rows, ()))
        if not header:
            raise ValueError(f"Empty sheet: {ws.title}")
        cache_path = _new_cache_path(cache_dir, ".parquet" if use_parquet else ".csv")
        chunk_rows = []
        total_written = 0

        if use_parquet:
            import pyarrow as pa
            import pyarrow.parquet as pq

            writer = None
            try:
                def _flush_pq(rows):
                    nonlocal writer
                    table = pa.table({
                        col: pa.array(
                            [str(r[idx]) if idx < len(r) and r[idx] is not None else None for r in rows],
                            type=pa.string(),
                        )
                        for idx, col in enumerate(header)
                    })
                    if writer is None:
                        writer = pq.ParquetWriter(str(cache_path), table.schema)
                    writer.write_table(table)

                for row in rows:
                    chunk_rows.append(list(row))
                    if len(chunk_rows) >= chunk_size:
                        _flush_pq(chunk_rows)
                        total_written += len(chunk_rows)
                        chunk_rows.clear()
                        gc.collect()
                if chunk_rows or writer is None:
                    _flush_pq(chunk_rows)
                    total_written += len(chunk_rows)
            finally:
                if writer is not None:
                    writer.close()
        else:
            with open(cache_path, "w", newline="", encoding="utf-8") as f:
                csv_writer = csv.writer(f)
                csv_writer.writerow(header)
                for row in rows:
                    csv_writer.writerow(["" if v is None else v for v in row])
                    total_written += 1
                    if total_written % chunk_size == 0:
                        gc.collect()

        print(f"Streamed {total_written:,} rows -> {cache_path}")
        return cache_path
    finally:
        wb.close()


def read_cached_table(cache_path: str | Path, columns: list[str] | None = None) -> pd.DataFrame:
    """Load a Parquet or CSV cache produced by stream_excel_to_cache / convert_medium_excel_to_cache."""
    p = Path(cache_path)
    if p.suffix.lower() == ".parquet":
        return pd.read_parquet(p, columns=columns)
    return pd.read_csv(p, usecols=columns)
```

---

## Core Method 3: Medium File Cache (`10k – 99k` Rows)

```python
def convert_medium_excel_to_cache(
    excel_path: str,
    cache_dir: str | Path | None = None,
    sheet_name: str | int = 0,
) -> Path:
    """Convert a 10k-99k row sheet once to Parquet (or CSV fallback) in temp storage."""
    use_parquet = _has_pyarrow()
    df = pd.read_excel(excel_path, sheet_name=sheet_name)
    if not len(df.columns):
        raise ValueError(f"Empty sheet: {sheet_name}")
    df.columns = _column_names(df.columns)
    cache_path = _new_cache_path(cache_dir, ".parquet" if use_parquet else ".csv")
    if use_parquet:
        df.to_parquet(cache_path, engine="pyarrow", compression="snappy", index=False)
    else:
        df.to_csv(cache_path, index=False, encoding="utf-8")
    row_count = len(df)
    del df
    gc.collect()
    print(f"Cached {row_count:,} rows -> {cache_path}")
    return cache_path
```

---

## Core Method 4: Memory Optimization (Type Downcasting)

```python
import numpy as np


def optimize_dtypes(df: pd.DataFrame) -> pd.DataFrame:
    """Downcast numeric columns and convert low-cardinality strings to category."""
    start_mb = df.memory_usage(deep=True).sum() / 1024**2

    for col in df.select_dtypes(include=["int64", "int32"]).columns:
        if df[col].empty:
            continue
        c_min, c_max = df[col].min(), df[col].max()
        if c_min >= np.iinfo(np.int8).min and c_max <= np.iinfo(np.int8).max:
            df[col] = df[col].astype(np.int8)
        elif c_min >= np.iinfo(np.int16).min and c_max <= np.iinfo(np.int16).max:
            df[col] = df[col].astype(np.int16)
        elif c_min >= np.iinfo(np.int32).min and c_max <= np.iinfo(np.int32).max:
            df[col] = df[col].astype(np.int32)

    for col in df.select_dtypes(include=["float64"]).columns:
        df[col] = df[col].astype(np.float32)

    for col in df.select_dtypes(include=["object", "string"]).columns:
        if len(df) > 0 and df[col].nunique() / len(df) < 0.5:
            df[col] = df[col].astype("category")

    end_mb = df.memory_usage(deep=True).sum() / 1024**2
    saved_pct = ((1 - end_mb / start_mb) * 100) if start_mb > 0 else 0.0
    print(f"Memory: {start_mb:.2f} MB -> {end_mb:.2f} MB (saved {saved_pct:.0f}%)")
    return df
```

---

## Core Method 5: Large File Writing

```python
def write_large_excel(df: pd.DataFrame, output_path: str, sheet_name: str = "Sheet1") -> str:
    """Write DataFrame safely using CSV (>1M rows), write_only (>50k cells), or standard openpyxl."""
    total_cells = len(df) * max(len(df.columns), 1)

    if len(df) > 1_000_000:
        csv_path = str(Path(output_path).with_suffix(".csv"))
        df.to_csv(csv_path, index=False, encoding="utf-8")
        print(f"Over 1M rows — exported CSV: {csv_path}")
        return csv_path

    if total_cells > 50_000:
        from openpyxl import Workbook

        wb = Workbook(write_only=True)
        try:
            ws = wb.create_sheet(title=sheet_name)
            ws.append(list(df.columns))
            for row in df.itertuples(index=False):
                ws.append([None if pd.isna(v) else v for v in row])
            wb.save(output_path)
        finally:
            wb.close()
        print(f"write_only mode: {len(df):,} rows -> {output_path}")
    else:
        df.to_excel(output_path, sheet_name=sheet_name, index=False)
        print(f"Standard write: {len(df):,} rows -> {output_path}")
    return output_path
```

---

## Vectorized Operations Cheat Sheet

| Slow (Avoid) | Fast (Use This) |
|---|---|
| `df.apply(lambda x: x * 2)` | `df["col"] * 2` |
| `df.iterrows()` | `df.itertuples(index=False)` |
| `for i in range(len(df)): df.iloc[i]` | Boolean mask `df[mask]` |
| `df["a"].map(lambda x: "Y" if x > 0 else "N")` | `np.where(df["a"] > 0, "Y", "N")` |
| `df.groupby("a").apply(custom_func)` | `df.groupby("a").agg({"b": "sum", "c": "mean"})` |

## Memory Budget Rule
- Rough estimate: `rows * cols * 8 / 1024**2` MB (numeric) or `rows * cols * 50 / 1024**2` MB (with text).
- Load only needed columns (`read_cached_table(cache_path, columns=[...])`) and release intermediate DataFrames promptly with `del df; gc.collect()`.
