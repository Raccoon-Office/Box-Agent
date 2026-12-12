"""Group original worksheet row numbers by business date, including exclusions."""

from __future__ import annotations

import argparse
import json
import re
from contextlib import ExitStack
from datetime import date, datetime
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.utils.cell import range_boundaries
from openpyxl.utils.datetime import from_excel


def _day(value, epoch, year: int | None) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if epoch is not None and re.fullmatch(r"\d{1,7}(?:\.\d+)?", text):
        converted = from_excel(float(text), epoch=epoch)
        if isinstance(converted, datetime):
            return converted.date()
        raise ValueError("time without date")
    partial = re.fullmatch(r"(\d{1,2})月(\d{1,2})日?", text)
    if partial and year is not None:
        return date(year, int(partial[1]), int(partial[2]))
    full = re.fullmatch(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?", text)
    if full:
        return date(*map(int, full.groups()))
    return datetime.fromisoformat(text).date()


def date_rows(items, start: date, end: date, *, epoch, year: int | None = None):
    """Classify each (row ID, value) exactly once in [start, end)."""
    if start >= end:
        raise ValueError("period end must follow start")
    groups = {"inside": [], "missing": [], "invalid": [], "outside": []}
    for row, raw in items:
        if raw is None or not str(raw).strip():
            groups["missing"].append(row)
            continue
        try:
            day = _day(raw, epoch, year)
        except (ValueError, OverflowError):
            groups["invalid"].append(row)
            continue
        groups["inside" if start <= day < end else "outside"].append(row)
    return groups


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", type=Path)
    parser.add_argument("start", type=date.fromisoformat)
    parser.add_argument("end", type=date.fromisoformat, help="exclusive")
    parser.add_argument("ranges", nargs="+", help="one Sheet!A2:A50 range per detail sheet")
    parser.add_argument("--year", type=int, help="known reporting year for month/day text")
    parser.add_argument("--out", type=Path, required=True, help="scratch JSON with source rows")
    args = parser.parse_args()
    if args.out.suffix.lower() != ".json" or args.out.resolve() == args.file.resolve():
        parser.error("choose a separate JSON output")
    groups = {}
    with ExitStack() as stack:
        wb = load_workbook(args.file, read_only=True, data_only=False)
        stack.callback(wb.close)
        calculated = None

        def date_value(sheet, cell):
            nonlocal calculated
            if cell.data_type != "f":
                return cell.value
            try:
                if calculated is None:
                    from validate_xlsx import _recalculate

                    calculated = _recalculate(args.file, stack)
                result = calculated[sheet][cell.coordinate]
                if result.value is None and result.data_type != "str":
                    raise ValueError("missing formula result")
                return result.value
            except Exception as exc:
                print(json.dumps({"status": "unverified", "message": f"{sheet}!{cell.coordinate}: {exc}"},
                                 ensure_ascii=False))
                raise SystemExit(2) from exc

        for item in args.ranges:
            name, _, ref = item.rpartition("!")
            col, first, right, last = range_boundaries(ref)
            if name in groups or col != right or not col or not first or not last or first > last:
                parser.error(f"expected one concrete date column per sheet: {item}")
            cells = wb[name].iter_rows(
                min_col=col, max_col=col, min_row=first, max_row=last,
            )
            groups[name] = date_rows(
                ((i, date_value(name, cell)) for i, (cell,) in enumerate(cells, first)),
                args.start, args.end, epoch=wb.epoch, year=args.year,
            )
    args.out.write_text(json.dumps(groups, ensure_ascii=False), encoding="utf-8")
    counts = {key: sum(len(g[key]) for g in groups.values()) for key in next(iter(groups.values()))}
    print(json.dumps({"counts": counts, "year": args.year, "out": str(args.out)}, ensure_ascii=False))


if __name__ == "__main__":
    main()
