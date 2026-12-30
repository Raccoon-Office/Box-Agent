"""Private worker for verify_excel. All files in cwd are tool-owned snapshots."""

from __future__ import annotations

from collections import defaultdict
import csv
from decimal import Decimal
import json
import re
from pathlib import Path
import sys

from openpyxl import load_workbook
from openpyxl.formula.tokenizer import Tokenizer, TokenizerError
from openpyxl.utils import get_column_letter, quote_sheetname, range_boundaries

if __name__ == "__main__":
    # The managed interpreter runs in isolated mode, with no implicit script/cwd imports.
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from row_rules import RowRules, number
from validate_xlsx import _formula_sample, _recalculate, chart_series, validate_workbook


def _calculation(path, stack):
    destination = Path("calc").resolve()
    cached = destination / path.name
    if cached.exists():
        values = load_workbook(cached, data_only=True)
        stack.callback(values.close)
        return values
    destination.mkdir(exist_ok=True)
    return _recalculate(path, stack, output_dir=destination)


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


def _index(sheet, key, fields, *, summary=False, header_map=None):
    """Locate by real header names and unique IDs, including reordered detail rows."""
    key_label = (header_map or {}).get(key, key)
    candidates = sorted(r for (r, _), c in sheet._cells.items() if c.value == key_label)
    header = candidates[0] if summary and candidates else 1
    columns = {}
    for (row, col), cell in sorted(sheet._cells.items()):
        if row == header and cell.value is not None:
            if cell.data_type != "s" or cell.value in columns:
                raise ValueError(f"{sheet.title}!{cell.coordinate}: expected unique text headers")
            columns[cell.value] = col
    if header_map:
        # An alias may explain a rename, never hide an existing column or share its data.
        inverse = {label: field for field, label in header_map.items()}
        if len(inverse) != len(header_map) or any(
            field not in fields or label not in columns
            or (field != label and (field in columns or label in fields))
            for field, label in header_map.items()
        ):
            raise ValueError(f"{sheet.title}: header_map must match renamed fields to unique existing headers")
        columns = {inverse.get(name, name): col for name, col in columns.items()}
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


def _point_count(reference):
    """Only count simple one-dimensional ranges. A named range may be dynamic."""
    if not reference:
        return None
    try:
        left, top, right, bottom = range_boundaries(reference.rpartition("!")[2])
    except ValueError:
        return None
    if None in (left, top, right, bottom) or (left != right and top != bottom):
        return None
    return max(abs(right - left), abs(bottom - top)) + 1


def _chart_lengths(charts):
    for item in charts:
        for x, y in (("cat", "val"), ("xVal", "yVal")):
            nx, ny = _point_count(item.get(x)), _point_count(item.get(y))
            if nx and ny and nx != ny:
                yield {"code": "chart_length_mismatch", "sheet": item["sheet"], "chart": item["chart"],
                       "actual": {**item, x + "_count": nx, y + "_count": ny}}


def _compare_chart(charts, sheet, columns, rows, by, value):
    """Return the matching native series or a diagnosis from the closest single series."""
    start, end = min(rows.values()), max(rows.values())
    expected = {"count": len(rows)}
    if end - start + 1 == len(rows):
        for axis, field in (("cat", by), ("val", value)):
            col = get_column_letter(columns[field])
            expected[axis] = f"{quote_sheetname(sheet)}!${col}${start}:${col}${end}"

    def matches(item, axis):
        if axis not in expected:
            return False
        title, _, addr = item.get(axis, "").rpartition("!")
        span = expected[axis].rpartition("!")[2].replace("$", "")
        return (title in (sheet, quote_sheetname(sheet))
                and addr.replace("$", "") in ({span, span.split(":")[0]} if start == end else {span}))

    # Report both references from the same series, even if just one matches.
    actual = None
    best = -1
    for item in charts:
        if item["sheet"] != sheet:
            continue
        score = matches(item, "cat") + matches(item, "val")
        if score == 2:
            return item, None
        if score > best:
            best = score
            actual = {**item, "cat_count": _point_count(item.get("cat")), "val_count": _point_count(item.get("val"))}
    return None, {"code": "chart_mismatch", "sheet": sheet, "by": by, "field": value,
                  "expected": expected, "actual": actual}


def _text_keys(review, rows):
    """Bound lookups by the excerpt, not the number of source rows."""
    mentions = defaultdict(list)
    for cell, value in review.get("cells", {}).items():
        if not isinstance(value, str):
            continue
        for sentence in re.split(r"[。！？!?\n]|\.(?:\s|$)", value):
            tokens = re.findall(r"[A-Za-z0-9_]+(?:[-./][A-Za-z0-9_]+)*", sentence)
            keys = [key for key in dict.fromkeys([sentence.strip(), *tokens]) if key in rows]
            for key in keys:
                if (key in mentions or len(mentions) < 6) and len(mentions[key]) < 4:
                    # Match the whole token, not a prefix inside another ID.
                    tail = ""
                    if len(keys) == 1:
                        match = re.search(r"(?<![\w./-])" + re.escape(key) + r"(?![\w./-])", sentence, re.ASCII)
                        if match:
                            tail = sentence[match.end():]
                    mentions[key].append((cell, tail))
    return mentions


def _field_labels(review, fields):
    """Use unique bilingual headings from the workbook itself, without guessing translations."""
    labels = defaultdict(set)
    for value in review["cells"].values():
        if isinstance(value, str):
            match = re.fullmatch(r"([\u4e00-\u9fff]{2,24})\s+([a-zA-Z_]\w*)\s*(?:[（(][^()（）]+[）)])?", value.strip())
            if match:
                labels[match[1]].add(match[2])
    return {label: next(iter(names)) for label, names in labels.items() if len(names) == 1 and label not in fields}


def _example_fact(identity, cells, values, review, rules):
    """Named literals are comparison hints. Prose can also describe hypothetical values."""
    fields = list(dict.fromkeys([*rules, *sorted(values)]))[:16]
    fact = {"key": identity[:80], "cells": list(dict.fromkeys(cell for cell, _ in cells)),
            "values": {k: float(values[k]) for k in fields}}
    labels = _field_labels(review, fields)
    discrepancies = []
    for coord, text in cells:
        if not text:
            continue
        for field in fields:
            names = [field, *(label for label, key in labels.items() if key == field)]
            name = "(?:" + "|".join(map(re.escape, names)) + ")"
            # Bare values are only labels at the start of a list item, not words in prose.
            pattern = (rf"(?:(?<![A-Za-z0-9_]){name}\s*(?:[=＝:：]|为|is\s+)\s*"
                       rf"|(?:^|[,:：，;；、])\s*{name}[ \t]+)"
                       r"(?:[a-zA-Z_]+\([^=\r\n;]{1,160}\)\s*=\s*)?"
                       r"([+−-]?\d+(?:\.\d+)?)(?![.,]\d)(?=\s*(?:$|[,，;；、)）]))")
            match = re.search(pattern, text)
            if not match or len(match[1]) > 40:
                continue
            value = Decimal(match[1].replace("−", "-"))
            if abs(value - values[field]) > Decimal("1e-7"):
                discrepancies.append({"cell": coord, "field": field, "stated": match[1],
                                      "source_result": float(values[field])})
    if discrepancies:
        fact["compare"] = discrepancies[:4]
    return fact


def _formula_tokens(cell):
    formula = cell.value
    if cell.data_type != "f" or not isinstance(formula, str) or len(formula) > 2048:
        return []
    try:
        return [t for t in Tokenizer(formula).items if t.type != "WHITE-SPACE"]
    except (TokenizerError, IndexError, ValueError):
        return []


def _formula_hint(cell, error):
    for token in _formula_tokens(cell):
        if error == "#NAME?" and token.type == "FUNC" and token.value.upper() == "CEILING.MATH(":
            return ("检查 XLSX 函数名。用 openpyxl 写入该函数时使用 _xlfn.CEILING.MATH。"
                    "负数时 ROUNDUP 的方向可能不同，保留原取整规则。")
        if error == "#VALUE!" and token.subtype == "RANGE":
            match = re.fullmatch(r"('(?:[^']|'')+')(\$?[a-zA-Z]{1,3}\$?[1-9][0-9]{0,6})", token.value)
            if match and match[1][1:-1].replace("''", "'") in cell.parent.parent.sheetnames:
                return f"工作表名与地址间可能缺少 !，请核对 {match[1]}!{match[2]} 和同类引用。"
    return None


def _conditional_sum(cell):
    """Only single-condition SUMIF/SUMIFS with a simple criterion, optionally &\"\"."""
    tokens = _formula_tokens(cell)
    if not tokens:
        return None
    function = tokens[0].value.upper()
    if len(tokens) == 9:
        pos = 4 if function == "SUMIF(" else 6
        if tokens[pos].value == "&" and tokens[pos + 1].value == '""':
            del tokens[pos:pos + 2]
    if len(tokens) != 7 or [t.value for t in tokens[2::2]] != [",", ",", ")"]:
        return None
    if function == "SUMIF(":
        return tokens[1], tokens[5], tokens[3]
    if function == "SUMIFS(":
        return tokens[3], tokens[1], tokens[5]
    return None


def _group_criterion_review(cell, label, detail, column, rows):
    """A total can match today while its criterion follows a different row after sorting."""
    parts = _conditional_sum(cell)
    if not parts or parts[2].subtype != "RANGE" or detail is cell.parent:
        return None
    title, _, addr = parts[2].value.rpartition("!")
    if title.casefold() not in (detail.title.casefold(), quote_sheetname(detail.title).casefold()):
        return None
    match = re.fullmatch(rf"\$?{get_column_letter(column)}\$?([1-9][0-9]{{0,6}})", addr, re.I)
    if match and int(match[1]) in rows.values():
        return (f"{cell.parent.title}!{cell.coordinate} 的分组条件引用明细 {parts[2].value}。"
                f"排序或修改分组后可能错配。若要按汇总行标签统计，条件应引用本行 {label.coordinate}，"
                "请一并核对同类公式。")
    return None


def _summary_reference_hint(cell, header, detail, columns, by, field):
    """Contrast simple conditional sums with the declared grouping, never decide validity."""
    parts = _conditional_sum(cell)
    if not parts:
        return None
    condition, total, _ = parts

    def describe(sheet, column):
        row = header if sheet is cell.parent else 1
        label = sheet._cells.get((row, column))
        text = str(label.value)[:64] if label and label.value is not None else "无表头"
        return f"{quote_sheetname(sheet.title)}!{get_column_letter(column)}（{text}）"

    differences = []
    for role, token, key in (("分组", condition, by), ("求和", total, field)):
        if token.subtype != "RANGE":
            return None
        title, _, address = token.value.rpartition("!")
        sheet = cell.parent
        if title:
            title = title.casefold()
            if title in (detail.title.casefold(), quote_sheetname(detail.title).casefold()):
                sheet = detail
            elif title not in (sheet.title.casefold(), quote_sheetname(sheet.title).casefold()):
                return None
        try:
            left, top, right, _ = range_boundaries(address)
        except ValueError:
            return None
        if not left or left != right or left > 16384 or (top is None and ":" not in address):
            return None
        expected = columns[key]
        if sheet is not detail or left != expected:
            differences.append(f"{role}引用 {describe(sheet, left)}，明细对应列为 {describe(detail, expected)}")
    if differences:
        return "。".join(differences) + "。请先按表头核对公式范围，修正后用原规则复验。"
    return None


def _check_rows(book, calculated, options, charts, issues, review):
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
        labels = options.get("header_map", {})
        columns, rows, _ = _index(detail, key, [*headers, *rules], header_map=labels)
        if group and (group["by"] not in headers or set(group["sum"]) - rules.keys()
                      or ("chart" in group and group["chart"] not in group["sum"])):
            raise ValueError("summary.by must name a source field, sum derived fields and chart one of those sums")
        seen = set()
        mentions = _text_keys(review, rows)
        facts = []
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
            if identity in mentions:
                facts.append(_example_fact(identity, mentions[identity], values, review, rules))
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

    result = {"rows": len(seen), "headers": [labels.get(k, k) for k in columns], "fields": list(rules),
              "sheet": detail.title, "key": key, "rules": rules,
              "totals": {name: float(value) for name, value in totals.items()}}
    if facts:
        result["text_key_facts"] = facts
    if group:
        sheet, by = book[group["sheet"]], group["by"]
        group_labels = group.get("header_map", {})
        cols, ids, header = _index(sheet, by, [by, *group["sum"]], summary=True, header_map=group_labels)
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
                if "group_criterion_review" not in result:
                    cell = sheet.cell(ids[label], cols[field])
                    key_cell = sheet.cell(ids[label], cols[by])
                    if hint := _group_criterion_review(cell, key_cell, detail, columns[by], rows):
                        result["group_criterion_review"] = hint
        for field in group["sum"]:
            issue = mismatches.get((sheet.title, field, "cell_mismatch"))
            if issue and (hint := _summary_reference_hint(sheet[issue["cell"]], header, detail, columns, by, field)):
                issue["reference_hint"] = hint
        result.update(groups=len(groups), summary=group, summary_header=header,
                      summary_columns=[group_labels.get(k, k) for k in cols])
        if len(groups) <= 12 and len(group["sum"]) <= 8:
            result["group_totals"] = {
                label: {field: float(amount) for field, amount in amounts.items()}
                for label, amounts in groups.items() if len(label) <= 80
            }
        if value := group.get("chart"):
            series, problem = _compare_chart(charts, sheet.title, cols, ids, by, value)
            if problem:
                issues.append(problem)
            else:
                result["chart"] = value
                result["chart_series"] = series
    return result


def _text_review(sheet):
    """Read back only requested text. The caller still needs to judge its meaning."""
    cells = {}
    remaining = 3000
    for cell in sheet._cells.values():
        if cell.data_type not in ("s", "n", "b") or cell.value in (None, ""):
            continue
        if remaining <= 0 or len(cells) >= 120:
            return {"sheet": sheet.title, "cells": cells, "truncated": True}
        cells[cell.coordinate] = cell.value[:remaining] if isinstance(cell.value, str) else cell.value
        remaining -= len(str(cell.value))
        if remaining < 0:
            return {"sheet": sheet.title, "cells": cells, "truncated": True}
    return {"sheet": sheet.title, "cells": cells, "truncated": False}


def verify(options):
    def inspect(book, calculated, issues):
        for issue in issues:
            if issue["code"] == "formula_error" and issue["result"] in {"#NAME?", "#VALUE!"}:
                if hint := _formula_hint(book[issue["sheet"]][issue["cell"]], issue["result"]):
                    issue["formula_hint"] = hint
        charts = list(chart_series(book))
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
                report["business"] = _check_rows(
                    book, calculated, options, charts, issues, report.get("text_review", {}),
                )
            except (ValueError, KeyError, ArithmeticError, SyntaxError, csv.Error) as exc:
                report["business"] = "incomplete"
                issues.append({"code": "invalid_comparison", "message": str(exc)[:400]})
        # A full comparison already states the exact expected and saved ranges.
        if not any(issue["code"] == "chart_mismatch" for issue in issues):
            issues.extend(_chart_lengths(charts))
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
