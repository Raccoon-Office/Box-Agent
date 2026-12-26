"""Private worker for verify_excel. All files in cwd are tool-owned snapshots."""

from __future__ import annotations

from collections import defaultdict
import csv
from decimal import Decimal
import json
from pathlib import Path
import sys

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter, quote_sheetname

if __name__ == "__main__":
    # The managed interpreter runs in isolated mode, with no implicit script/cwd imports.
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from row_rules import RowRules, number
from validate_xlsx import _formula_sample, _recalculate, validate_workbook


def _calculation(path, stack):
    destination = Path("calc").resolve()
    cached = destination / path.name
    if cached.exists():
        values = load_workbook(cached, data_only=True)
        stack.callback(values.close)
        return values
    destination.mkdir(exist_ok=True)
    return _recalculate(path, stack, output_dir=destination)


def _charts(book):
    """Each category/value pair belongs to a single saved native series."""
    for sheet in book.worksheets:
        for index, chart in enumerate(sheet._charts, 1):
            for series in chart.series:
                refs = {}
                for axis in ("cat", "val", "xVal", "yVal"):
                    data = getattr(series, axis, None)
                    for kind in ("numRef", "strRef", "multiLvlStrRef"):
                        ref = getattr(getattr(data, kind, None), "f", None)
                        if ref:
                            refs[axis] = ref[:256]
                yield {"sheet": sheet.title, "chart": index, **refs}


def _saved_cache(path, book, calculated, issues):
    """A viewer may use saved results without recalculating. Empty caches are normal."""
    saved = load_workbook(path, data_only=True)
    present = missing = 0
    try:
        for sheet in book.worksheets:
            if sheet.title not in calculated.sheetnames:
                if any(cell.data_type == "f" for cell in sheet._cells.values()):
                    issues.append({"code": "missing_recalculated_sheet", "sheet": sheet.title})
                continue
            mismatch = None
            for cell in sheet._cells.values():
                if cell.data_type != "f":
                    continue
                actual = calculated[sheet.title][cell.coordinate].value
                if type(actual) not in (int, float):
                    continue
                cached = saved[sheet.title][cell.coordinate].value
                if cached is None:
                    missing += 1
                    continue
                present += 1
                if type(cached) in (int, float) and abs(cached - actual) <= 1e-7:
                    continue
                if mismatch is None:
                    mismatch = {
                        "code": "saved_cache_mismatch", "sheet": sheet.title, "cell": cell.coordinate,
                        "cached": cached if type(cached) in (int, float) else str(cached)[:80],
                        "recalculated": actual, "count": 0,
                    }
                    issues.append(mismatch)
                mismatch["count"] += 1
    finally:
        saved.close()
    return {"present": present, "absent": missing}


def boundary_examples(expressions, records, key):
    """Combine observed zeros with negative results, without changing the workbook."""
    zeros = set()
    negative = []
    for row in records:
        values = expressions.evaluate(row)
        zeros.update(name for name in expressions.fields if values[name] == 0)
        if any(values[name] < 0 for name, _ in expressions.steps):
            negative.append((row, values))
    examples = []
    for field in sorted(zeros - {key})[:12]:
        for row, original in negative:
            if original[field] == 0:
                continue
            try:
                changed = expressions.evaluate({**row, field: "0"})
            except ValueError:
                continue  # Valid records need not make every synthetic combination legal.
            results = {name: float(changed[name]) for name, _ in expressions.steps}
            if min(results.values()) < 0 and any(changed[name] != original[name] for name in results):
                examples.append({"key": row[key][:80], "override": {field: 0}, "results": results})
                break
    examples.sort(key=lambda case: 0 not in case["results"].values())
    return examples[:2]


def _index(sheet, key, fields, *, summary=False):
    """Locate by real header names and unique IDs, including reordered detail rows."""
    candidates = sorted(r for (r, _), c in sheet._cells.items() if c.value == key)
    header = candidates[0] if summary and candidates else 1
    columns = {}
    for (row, col), cell in sorted(sheet._cells.items()):
        if row == header and cell.value is not None:
            if cell.data_type != "s" or cell.value in columns:
                raise ValueError(f"{sheet.title}!{cell.coordinate}: expected unique text headers")
            columns[cell.value] = col
    if missing := set(fields) - columns.keys():
        raise ValueError(f"{sheet.title}: missing columns {sorted(missing)}")
    used = {columns[field] for field in fields}
    rows = {}
    for row in sorted({r for (r, c), cell in sheet._cells.items()
                       if r > header and c in used and cell.value is not None}):
        cell = sheet.cell(row, columns[key])
        value = str(cell.value)
        if cell.value is None or not value.strip() or value in rows or cell.data_type in ("f", "e"):
            raise ValueError(f"{sheet.title}!{cell.coordinate}: expected unique, nonempty {key}")
        rows[value] = row
    return columns, rows, header


def _chart_matches(charts, sheet, columns, rows, by, value):
    start, end = min(rows.values()), max(rows.values())
    if end - start + 1 != len(rows):
        return False

    def matches(ref, field):
        col = get_column_letter(columns[field])
        span = f"{col}{start}:{col}{end}"
        title, _, addr = ref.rpartition("!")
        return (title in (sheet, quote_sheetname(sheet))
                and addr.replace("$", "") in ({span, f"{col}{start}"} if start == end else {span}))

    return any(item["sheet"] == sheet and matches(item.get("cat", ""), by)
               and matches(item.get("val", ""), value) for item in charts)


def _check_rows(book, calculated, options, charts, issues):
    path = Path(options["source"])
    detail, key, rules = book[options["sheet"]], options["key"], options["rules"]
    group = options.get("summary")
    mismatches = {}
    totals = defaultdict(Decimal)
    groups = defaultdict(lambda: defaultdict(Decimal))

    def compare(sheet, row, columns, field, identity, expected, *, formula):
        cell = sheet.cell(row, columns[field])
        code = "input_mismatch"
        actual = cell.value
        if formula:
            code = "missing_formula"
            if cell.data_type == "f":
                if calculated is None:
                    return  # The validator reports unverified calculations.
                actual = calculated[sheet.title][cell.coordinate].value
                code = "cell_mismatch"
        if code != "missing_formula":
            if isinstance(expected, Decimal):
                if type(actual) in (int, float) and abs(Decimal(str(actual)) - expected) <= Decimal("1e-7"):
                    return
            elif cell.data_type not in ("f", "e") and (actual == expected or
                    (expected == "" and actual is None) or
                    (type(actual) in (int, float) and number(expected) == Decimal(str(actual)))):
                return
        name = (sheet.title, field, code)
        if name not in mismatches:
            problem = {
                "code": code, "sheet": sheet.title, "field": field, "key": identity[:80],
                "cell": cell.coordinate, "count": 0,
                "expected": float(expected) if isinstance(expected, Decimal) else expected[:100],
                "actual": actual if type(actual) in (int, float) else str(actual)[:100],
            }
            if formula and (sample := _formula_sample(book, [(sheet.title, cell.coordinate)], calculated)):
                problem["formula_sample"] = sample
            mismatches[name] = problem
            issues.append(problem)
        mismatches[name]["count"] += 1

    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, delimiter="\t" if path.suffix == ".tsv" else ",", strict=True)
        headers = reader.fieldnames or []
        if not all(headers) or len(set(headers)) != len(headers) or key not in headers:
            raise ValueError(f"Expected unique source headers including {key!r}")
        expressions = RowRules(rules, headers)
        columns, rows, _ = _index(detail, key, [*headers, *rules])
        if group and (group["by"] not in headers or set(group["sum"]) - rules.keys()
                      or ("chart" in group and group["chart"] not in group["sum"])):
            raise ValueError("summary.by must name a source field, sum derived fields and chart one of those sums")
        seen = set()
        edge_rows = {}
        for record in reader:
            identity = record[key]
            if None in record or None in record.values() or not identity.strip() or identity in seen:
                raise ValueError(f"Source record {reader.line_num}: malformed row or missing/duplicate {key}")
            seen.add(identity)
            if identity not in rows:
                raise ValueError(f"{detail.title}: missing {key}={identity[:80]}")
            try:
                values = expressions.evaluate(record)
            except ValueError as exc:
                raise ValueError(f"{key}={identity[:80]}: {exc}") from exc
            if "text_sheet" in options:
                for field in expressions.fields:
                    if values[field] == 0:
                        edge_rows.setdefault(field, record)
                if any(values[name] < 0 for name in rules):
                    edge_rows.setdefault(None, record)
            for field in headers:
                compare(detail, rows[identity], columns, field, identity, values.get(field, record[field]), formula=False)
            for field in rules:
                compare(detail, rows[identity], columns, field, identity, values[field], formula=True)
                totals[field] += values[field]
            if group:
                for field in group["sum"]:
                    groups[record[group["by"]]][field] += values[field]
        if not seen or rows.keys() != seen:
            raise ValueError(f"{detail.title}: found {len(rows)} rows for {len(seen)} source records, expected equal nonzero counts")

    result = {"rows": len(seen), "headers": list(columns), "fields": list(rules),
              "sheet": detail.title, "key": key, "rules": rules,
              "totals": {name: float(value) for name, value in totals.items()}}
    if edge_rows and len(rules) <= 12:
        result["boundary_examples"] = boundary_examples(expressions, edge_rows.values(), key)
    if group:
        sheet, by = book[group["sheet"]], group["by"]
        cols, ids, header = _index(sheet, by, [by, *group["sum"]], summary=True)
        # A final grand total is not a category. Check it against the original
        # records, without extending the category ranges expected in the chart.
        label = next(reversed(ids), "")
        if label not in groups and label.strip().casefold() in {"合计", "总计", "total", "grand total"}:
            result["total_row"] = ids.pop(label)
        if ids.keys() != groups.keys():
            missing = sorted(groups.keys() - ids.keys())[:5]
            extra = sorted(ids.keys() - groups.keys())[:5]
            raise ValueError(f"{sheet.title}: expected one row per {by}, missing={missing}, extra={extra}")
        if "total_row" in result:
            for field in group["sum"]:
                compare(sheet, result["total_row"], cols, field, label, totals[field], formula=True)
        for label, sums in groups.items():
            for field, value in sums.items():
                compare(sheet, ids[label], cols, field, label, value, formula=True)
        result.update(groups=len(groups), summary=group, summary_header=header, summary_columns=list(cols))
        if value := group.get("chart"):
            if _chart_matches(charts, sheet.title, cols, ids, by, value):
                result["chart"] = value
            else:
                issues.append({"code": "chart_mismatch", "sheet": sheet.title, "by": by, "field": value})
    return result


def _text_review(sheet):
    """Read back only requested text. The caller still needs to judge its meaning."""
    cells = {}
    remaining = 3000
    for cell in sheet._cells.values():
        if cell.data_type != "s" or not isinstance(cell.value, str) or not cell.value:
            continue
        if remaining <= 0 or len(cells) >= 120:
            return {"sheet": sheet.title, "cells": cells, "truncated": True}
        cells[cell.coordinate] = cell.value[:remaining]
        remaining -= len(cell.value)
        if remaining < 0:
            return {"sheet": sheet.title, "cells": cells, "truncated": True}
    return {"sheet": sheet.title, "cells": cells, "truncated": False}


def verify(options):
    def inspect(book, calculated, issues):
        charts = list(_charts(book))
        report = {
            "sheets": book.sheetnames, "charts": charts[:8], "business": "not_requested",
            "formulas_by_sheet": {
                sheet.title: sum(cell.data_type == "f" for cell in sheet._cells.values())
                for sheet in book.worksheets
            },
            "not_checked": ["explanatory text"],
        }
        if title := options.get("text_sheet"):
            if title in report["formulas_by_sheet"]:
                report["text_review"] = _text_review(book[title])
                if report["formulas_by_sheet"][title]:
                    examples = {}
                    for cell in book[title]._cells.values():
                        if cell.data_type == "f":
                            examples[cell.coordinate] = str(cell.value)[:180]
                            if len(examples) == 5:
                                break
                    report["text_formulas"] = examples
            else:
                issues.append({"code": "missing_text_sheet", "sheet": title})
        if "source" in options:
            try:
                report["business"] = _check_rows(book, calculated, options, charts, issues)
            except (ValueError, KeyError, ArithmeticError, SyntaxError, csv.Error) as exc:
                report["business"] = "incomplete"
                issues.append({"code": "invalid_comparison", "message": str(exc)[:400]})
        if calculated is not None:
            report["saved_cache"] = _saved_cache(options["path"], book, calculated, issues)
        return report

    result = validate_workbook(options["path"], preserve=options.get("preserve"),
                               inspect=inspect, recalculate=_calculation)
    if len(result["issues"]) > 8:
        result["issue_count"] = len(result["issues"])
        result["issues"] = result["issues"][:8]
    return result


if __name__ == "__main__":
    print(json.dumps(verify(json.loads(Path("check.json").read_text(encoding="utf-8"))),
                     ensure_ascii=False, allow_nan=False))
