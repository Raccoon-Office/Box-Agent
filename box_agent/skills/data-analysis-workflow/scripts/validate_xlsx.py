#!/usr/bin/env python3
"""Check the saved workbook's filters, formula results and optional detail totals."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from contextlib import ExitStack
from copy import copy
from pathlib import Path
from typing import Any
from zipfile import ZipFile

from lxml import etree
from openpyxl import load_workbook
from openpyxl.formula.tokenizer import Tokenizer, TokenizerError
from openpyxl.utils.cell import column_index_from_string, range_boundaries


def _number_as_text(cell) -> bool:
    return (
        cell.data_type == "s"
        and isinstance(cell.value, str)
        and bool(re.fullmatch(r"[-+]?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?", cell.value.strip()))
    )


def _bounds(reference: str) -> tuple[int, int, int, int]:
    bounds = range_boundaries(reference)
    if any(value is None for value in bounds):
        raise ValueError(f"range must identify concrete cells: {reference}")
    return bounds  # type: ignore[return-value]


def ranges_overlap(left: str, right: str) -> bool:
    """Return whether two same-sheet A1 ranges share at least one cell."""
    left_min_col, left_min_row, left_max_col, left_max_row = _bounds(left)
    right_min_col, right_min_row, right_max_col, right_max_row = _bounds(right)
    return not (
        left_max_col < right_min_col
        or right_max_col < left_min_col
        or left_max_row < right_min_row
        or right_max_row < left_min_row
    )


def _external_formula(text: str) -> bool:
    # Inspect operands, not quoted text or unrelated structured references.
    if not re.search(r"(?i)WEBSERVICE|DDE|RTD|IMAGE|\||\[", text):
        return False
    try:
        for token in Tokenizer("=" + text.lstrip("=")).items:
            if token.type == "FUNC" and token.subtype == "OPEN":
                if token.value[:-1].strip().upper().split(".")[-1] in {"WEBSERVICE", "DDE", "RTD", "IMAGE"}:
                    return True
            if token.subtype == "RANGE":
                sheet, separator, _ = token.value.partition("!")
                if "|" in token.value or (separator and "[" in sheet):
                    return True
    except (TokenizerError, IndexError):
        return True
    return False


def check_office_input(path: Path) -> None:
    """Skip automatic Calc processing of workbooks with active or linked data."""
    blocked = "LibreOffice skipped: external or active content requires separate review"
    active = ("xl/vbaproject", "xl/macrosheets/", "xl/activex/", "xl/embeddings/",
              "xl/externallinks/", "xl/connections.xml", "xl/querytables/")
    with ZipFile(path) as archive:
        for part in archive.infolist():
            name = part.filename.lower()
            if name.startswith(active):
                raise ValueError(blocked)
            if not (name.endswith(".rels") or name == "xl/workbook.xml"
                    or name.startswith("xl/worksheets/") and name.endswith(".xml")):
                continue
            with archive.open(part) as stream:
                for _, node in etree.iterparse(stream, resolve_entities=False, no_network=True):
                    tag = etree.QName(node).localname
                    if tag == "Relationship" and node.get("TargetMode") == "External":
                        if not node.get("Type", "").endswith("/hyperlink"):
                            raise ValueError(blocked)
                    if tag in {"f", "definedName"} and node.text and _external_formula(node.text):
                        raise ValueError(blocked)
                    node.clear()


def _recalculate(path: Path, stack: ExitStack, *, output_dir: Path | None = None):
    executable = (
        shutil.which(os.environ.get("BOX_AGENT_SOFFICE", ""))
        or shutil.which("soffice")
        or shutil.which("libreoffice")
    )
    if path.suffix.lower() != ".xlsx" or not executable:
        raise ValueError("formula verification requires .xlsx and LibreOffice")
    check_office_input(path)
    temp = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
    destination = output_dir or temp
    target = destination / f"{path.stem}.xlsx"
    # Calc otherwise trusts stale OOXML caches. Force recalculation only in this profile.
    profile = temp / "profile"
    (profile / "user").mkdir(parents=True)
    (profile / "user" / "registrymodifications.xcu").write_text(
        '<oor:items xmlns:oor="http://openoffice.org/2001/registry">'
        '<item oor:path="/org.openoffice.Office.Calc/Formula/Load">'
        '<prop oor:name="OOXMLRecalcMode" oor:op="fuse"><value>0</value></prop>'
        '</item></oor:items>',
        encoding="utf-8",
    )
    subprocess.run(
        [
            executable, f"-env:UserInstallation={profile.as_uri()}",
            "--headless", "--norestore", "--convert-to", "xlsx",
            "--outdir", str(destination), str(path.resolve()),
        ],
        check=True, timeout=60, capture_output=True,
    )
    calculated = load_workbook(target, data_only=True)
    stack.callback(calculated.close)
    return calculated


def _scenario_book(path: Path, inputs: list, stack: ExitStack):
    """Apply edits to a fresh workbook, never to the baseline or a previous scenario."""
    if path.suffix.lower() != ".xlsx" or not isinstance(inputs, list) or not inputs:
        raise ValueError("set_inputs needs an .xlsx file and non-empty [sheet, cell, number] entries")
    book = load_workbook(path)
    stack.callback(book.close)
    changed = set()
    for entry in inputs:
        if not isinstance(entry, list) or len(entry) != 3:
            raise ValueError("expected a [sheet, cell, number] input")
        title, address, value = entry
        if not isinstance(title, str) or not isinstance(address, str) or ":" in address:
            raise ValueError("expected a sheet name and a single cell address")
        left, top, _, _ = _bounds(address)
        sheet = book[title]
        cell = sheet._cells.get((top, left))
        if cell is None or not (type(cell.value) in (int, float) or _number_as_text(cell)):
            raise ValueError(f"{title}!{address}: expected an existing numeric input")
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError("expected a finite numeric input")
        if (title, cell.coordinate) in changed:
            raise ValueError(f"{title}!{address}: duplicate scenario input")
        changed.add((title, cell.coordinate))
        cell.value = value
    return book


def _recalculate_scenario(book, stack: ExitStack):
    copy = Path(stack.enter_context(tempfile.TemporaryDirectory())) / "scenario.xlsx"
    book.save(copy)
    return _recalculate(copy, stack)


def _scenario_total(path: Path, inputs: list, ranges: list) -> float | None:
    with ExitStack() as stack:
        book = _scenario_book(path, inputs, stack)
        checked = _detail_ranges(book, ranges)
        return _detail_total(_recalculate_scenario(book, stack), checked, formulas=True)


def _detail_ranges(workbook, ranges: list) -> list:
    """Validate check definitions before launching a spreadsheet process."""
    if not isinstance(ranges, list) or not ranges:
        raise ValueError("expected a non-empty list of [sheet, range] pairs")
    checked = []
    seen: dict[str, list[str]] = {}
    for pair in ranges:
        if not isinstance(pair, list) or len(pair) != 2 or not all(isinstance(v, str) for v in pair):
            raise ValueError("each range must be a [sheet, range] pair")
        title, reference = pair
        sheet = workbook[title]
        if "!" in reference:
            raise ValueError(f"{reference}: give the sheet separately and use only A1 addresses in the range")
        bounds = _bounds(reference)
        if any(ranges_overlap(reference, other) for other in seen.setdefault(title, [])):
            raise ValueError(f"{title}!{reference}: overlapping detail ranges")
        seen[title].append(reference)
        checked.append((sheet, reference, bounds))
    return checked


def _detail_total(calculated, checked: list, *, formulas: bool = False) -> float | None:
    totals = []
    for sheet, reference, (left, top, right, bottom) in checked:
        title = sheet.title
        values = []
        formula_count = 0
        # Only visit stored cells. iter_rows on large sparse ranges creates blanks.
        for (row, col), cell in sheet._cells.items():
            if not (top <= row <= bottom and left <= col <= right) or cell.value is None:
                continue
            if cell.data_type == "f":
                formula_count += 1
                if calculated is None:
                    return None  # The workbook already reports unverified calculations.
                cell = calculated[title][cell.coordinate]
                if cell.data_type == "str" and cell.value is None:
                    continue
            if type(cell.value) not in (int, float):
                raise ValueError(f"{title}!{cell.coordinate}: expected a number")
            values.append(cell.value)
        if formulas and formula_count != (bottom - top + 1) * (right - left + 1):
            raise ValueError(f"{title}!{reference}: expected a formula in every cell")
        if not values:
            raise ValueError(f"{title}!{reference}: no numeric detail")
        totals.append(math.fsum(values))
    return math.fsum(totals)


def _check_cells(workbook, calculated, check: dict) -> dict | None:
    """Compare a rectangular control from the source with one saved or recalculated range."""
    if set(check) - {"cells", "expected", "formulas", "set_inputs"} or not isinstance(check.get("formulas", False), bool):
        raise ValueError("use cells with a 2D expected array, or ranges with a single expected sum")
    require_formulas = "set_inputs" in check or check.get("formulas")
    sheet, reference, (left, top, right, bottom) = _detail_ranges(workbook, [check["cells"]])[0]
    expected = check["expected"]
    if (not isinstance(expected, list) or not expected or len(expected) != bottom - top + 1
            or any(not isinstance(row, list) or not row or len(row) != right - left + 1 for row in expected)):
        raise ValueError(f"{sheet.title}!{reference}: expected a matching two-dimensional array")
    mismatch = None
    for r, row in enumerate(expected, top):
        for c, target in enumerate(row, left):
            numeric = type(target) in (int, float)
            if not (isinstance(target, str) or (numeric and math.isfinite(target))):
                raise ValueError("cells expects strings or finite numbers")
            cell = sheet.cell(r, c)
            if cell.data_type == "f":
                if calculated is None:
                    continue  # The workbook already reports unverified calculations.
                cell = calculated[sheet.title][cell.coordinate]
            elif require_formulas:
                raise ValueError(f"{sheet.title}!{cell.coordinate}: expected a formula")
            actual = cell.value
            if numeric:
                matches = type(actual) in (int, float) and math.isclose(actual, target, rel_tol=0, abs_tol=1e-7)
            else:
                matches = cell.data_type != "e" and actual == target
            if not matches:
                if mismatch is None:
                    mismatch = {
                        "code": "cell_mismatch", "sheet": sheet.title, "cell": cell.coordinate,
                        "expected": target[:100] if isinstance(target, str) else target,
                        "actual": actual if type(actual) in (int, float) else str(actual)[:100],
                        "count": 0,
                    }
                    if calculated is not None:
                        sample = _formula_sample(workbook, [(sheet.title, cell.coordinate)], calculated)
                        if sample:
                            mismatch["formula_sample"] = sample
                mismatch["count"] += 1
    return mismatch


def _saved_headers(workbook, check: dict) -> list[str | None]:
    """Read the declared row in order, including blank cells in the requested span."""
    pair, expected = check["header"], check["expected"]
    if (set(check) != {"header", "expected"} or not isinstance(pair, list) or len(pair) != 2
            or not all(isinstance(item, str) for item in pair)
            or not isinstance(expected, list) or not all(isinstance(x, str) and x for x in expected)):
        raise ValueError("use header: [sheet, range] and expected: [column names] as a separate check")
    title, reference = pair
    sheet = workbook[title]
    left, top, right, bottom = _bounds(reference)
    if top != bottom or right < left or right > 16384 or right - left + 1 != len(expected):
        raise ValueError("header must span exactly one row and match the expected column count")
    values = []
    for column in range(left, right + 1):
        cell = sheet._cells.get((top, column))
        values.append(cell.value if cell and cell.data_type == "s" else None)
    return values


def _formula_sample(workbook, ranges: list, calculated=None) -> dict[str, Any] | None:
    """Show direct inputs of one example, without asserting which row is wrong."""
    for title, reference in ranges[:3]:
        left, top, _, _ = _bounds(reference)
        if top < 2 and calculated is None:
            continue
        sheet = workbook[title]
        cell = sheet._cells.get((top, left))
        if cell is None or cell.data_type != "f":
            continue
        if not isinstance(cell.value, str) or len(cell.value) > 2048:
            continue
        try:
            tokens = Tokenizer(cell.value).items
        except (TokenizerError, IndexError, ValueError):
            continue
        labels = {}
        values = {}
        for token in tokens:
            if token.type != "OPERAND" or token.subtype != "RANGE":
                continue
            address = token.value.replace("$", "").upper()
            match = re.fullmatch(r"([A-Z]{1,3})([1-9][0-9]{0,6})", address)
            if not match or int(match[2]) != top:
                continue  # Only simple same-row references on this sheet.
            column = column_index_from_string(match[1])
            if column > 16384:
                continue
            label = sheet._cells.get((1, column))
            if top > 1 and label and label.data_type == "s" and isinstance(label.value, str):
                labels[address] = label.value[:64]
            if calculated is not None:
                source = calculated[title]._cells.get((top, column))
                value = source.value if source else None
                values[address] = value if value is None or type(value) in (int, float, bool) else str(value)[:64]
            if max(len(labels), len(values)) == 8:
                break
        if labels or calculated is not None:
            sample = {"sheet": title, "cell": cell.coordinate, "row_1_by_reference": labels}
            if calculated is not None:
                sample.update(formula=cell.value[:256], value_by_reference=values)
            return sample
    return None


def _cell_content(cell):
    value = cell.value
    if cell.data_type == "f" and not isinstance(value, str):
        # Array and data-table formulas are separate objects on every load.
        # Their serialized attributes include the kind, range and input references.
        value = (dict(value), getattr(value, "text", None))
    return cell.data_type, value


def _preservation_issues(source, workbook):
    """For append-only jobs compare original cells, including styled blanks."""
    compared = {}
    for sheet in source.worksheets:
        title = sheet.title
        if title not in workbook.sheetnames:
            yield {"code": "missing_sheet", "sheet": title}
            continue
        output = workbook[title]
        if not sheet.merged_cells.ranges <= output.merged_cells.ranges:
            yield {"code": "missing_merge", "sheet": title}
        for cell in sheet._cells.values():
            if cell.value is None and not cell.has_style:
                continue
            saved = output[cell.coordinate]
            if cell.value is not None and _cell_content(cell) != _cell_content(saved):
                yield {"code": "changed_source_cell", "sheet": title, "cell": cell.coordinate}
                break
            # Style indices are local to each workbook. Compare resolved values once per pair.
            pair = (tuple(cell._style or ()), tuple(saved._style or ()))
            if pair not in compared:
                fields = ("number_format", "alignment", "font", "fill", "border", "protection")
                compared[pair] = next((k for k in fields if getattr(cell, k) != copy(getattr(saved, k))), None)
            if field := compared[pair]:
                yield {"code": "changed_source_format", "sheet": title, "cell": cell.coordinate, "field": field}
                break


def _added_formulas(source, workbook, calculated):
    """Show small append-only edits in the readback without inferring the requested arithmetic."""
    examples = []
    count = 0
    for sheet in workbook.worksheets:
        original = source[sheet.title]._cells if sheet.title in source.sheetnames else {}
        for pos, cell in sheet._cells.items():
            if cell.data_type != "f" or (pos in original and original[pos].value is not None):
                continue
            count += 1
            if count > 12:
                continue
            formula = cell.value if isinstance(cell.value, str) else getattr(cell.value, "text", None)
            sample = {"sheet": sheet.title, "cell": cell.coordinate,
                      "formula": (formula or type(cell.value).__name__)[:180], "format": cell.number_format[:80]}
            if calculated is not None and sheet.title in calculated.sheetnames:
                value = calculated[sheet.title][cell.coordinate].value
                sample["result"] = value if type(value) in (int, float, bool, type(None)) else str(value)[:80]
            examples.append(sample)
    return {"count": count, "examples": examples}


def chart_series(book):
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


def _check_chart_links(book, issues):
    sheets = {sheet.title.casefold() for sheet in book.worksheets}
    unresolved = []
    for series in chart_series(book):
        for field in ("cat", "val", "xVal", "yVal"):
            ref = series.get(field)
            if not ref:
                continue
            link = {"sheet": series["sheet"], "chart": series["chart"], "field": field, "reference": ref[:256]}
            target, separator, address = ref.rpartition("!")
            if target.startswith("'") and target.endswith("'"):
                target = target[1:-1].replace("''", "'")
            if "#REF!" in ref or re.search(r"\$\{[^{}]+\}", address):
                issues.append({"code": "invalid_chart_reference", **link})
                continue
            try:
                _bounds(address)
            except ValueError:
                unresolved.append(link)
                continue
            if not separator or "[" in target or ("!" in target and not ref.startswith("'")):
                unresolved.append(link)
            elif target.casefold() not in sheets:
                issues.append({"code": "invalid_chart_reference", **link})
    return unresolved


def validate_workbook(
    filename: str | Path, expected: dict | None = None, preserve: str | Path | None = None,
    *, inspect=None, recalculate=None,
) -> dict[str, Any]:
    """Compare detail ranges to source totals independently of in-file summaries."""
    path = Path(filename)
    if not path.is_file():
        return {
            "status": "error",
            "file": str(path),
            "message": "file does not exist",
            "issues": [],
        }

    try:
        workbook = load_workbook(
            path,
            data_only=False,
            read_only=False,
            keep_vba=path.suffix.lower() == ".xlsm",
        )
    except Exception as exc:
        return {
            "status": "error",
            "file": str(path),
            "message": f"workbook could not be read: {exc}",
            "issues": [],
        }

    issues: list[dict[str, Any]] = []
    numeric_text = 0
    examples = []
    totals = {}
    with ExitStack() as stack:
        stack.callback(workbook.close)
        formulas = []
        unresolved = _check_chart_links(workbook, issues)
        for worksheet in workbook.worksheets:
            for cell in worksheet._cells.values():
                if cell.data_type == "f":
                    formulas.append((worksheet.title, cell.coordinate))
                elif cell.data_type == "e":
                    issues.append({"code": "cell_error", "sheet": worksheet.title,
                                   "cell": cell.coordinate, "result": cell.value})
                elif _number_as_text(cell) and re.fullmatch(r"(?:#,##)?0(?:\.0+)?%?", cell.number_format):
                    numeric_text += 1
                    if len(examples) < 5:
                        examples.append({"sheet": worksheet.title, "cell": cell.coordinate})
            worksheet_filter = str(worksheet.auto_filter.ref or "").strip()
            if not worksheet_filter:
                continue

            for table in worksheet.tables.values():
                table_range = str(table.ref or "").strip()
                if not table_range:
                    continue
                try:
                    overlaps = ranges_overlap(worksheet_filter, table_range)
                except (TypeError, ValueError) as exc:
                    issues.append(
                        {
                            "code": "invalid_filter_range",
                            "sheet": worksheet.title,
                            "worksheet_filter": worksheet_filter,
                            "table": table.name,
                            "table_range": table_range,
                            "message": str(exc),
                        }
                    )
                    continue
                if overlaps:
                    issues.append(
                        {
                            "code": "worksheet_table_filter_overlap",
                            "sheet": worksheet.title,
                            "worksheet_filter": worksheet_filter,
                            "table": table.name,
                            "table_range": table_range,
                            "message": (
                                "worksheet AutoFilter overlaps an Excel table; "
                                "remove worksheet.auto_filter.ref or move it outside the table"
                            ),
                        }
                    )
        if preserve is not None:
            try:
                source = load_workbook(preserve, data_only=False)
            except Exception as exc:
                return {"status": "error", "message": f"source could not be read: {exc}", "issues": issues}
            stack.callback(source.close)
            issues.extend(_preservation_issues(source, workbook))

        calculated = None
        formula_check = {"status": "not_applicable", "count": len(formulas), "errors": 0}
        if formulas:
            try:
                calculated = (recalculate or _recalculate)(path, stack)
                formula_check["status"] = "calculated"
                for title, coordinate in formulas:
                    result = calculated[title][coordinate]
                    if result.data_type == "e":
                        formula_check["errors"] += 1
                        if formula_check["errors"] <= 5:
                            issues.append({
                                "code": "formula_error", "sheet": title,
                                "cell": coordinate, "result": result.value,
                            })
                    elif result.value is None and result.data_type != "str":
                        formula_check.update(status="unverified", reason="missing formula results")
            except Exception as exc:
                formula_check.update(status="unverified", reason=str(exc))

        # A caller can compare the very same in-memory calculation with original rows.
        details = inspect(workbook, calculated, issues) if inspect else {}
        if inspect and preserve is not None:
            details["added_formulas"] = _added_formulas(source, workbook, calculated)

        # Retain at most one edited calculation per invocation for adjacent output blocks.
        scenario = stack.enter_context(ExitStack())
        last_inputs = None
        edited = None
        for name, check in (expected or {}).items():
            try:
                target = check["expected"]
                if "cells" in check:
                    values = calculated
                    if "set_inputs" in check:
                        # Check the shape and formula targets before starting another calculator.
                        _check_cells(workbook, None, check)
                        if calculated is None:
                            continue
                        inputs = check["set_inputs"]
                        key = json.dumps(inputs, allow_nan=False)
                        if key != last_inputs:
                            last_inputs = edited = None
                            scenario.close()
                            book = _scenario_book(path, inputs, scenario)
                            try:
                                edited = _recalculate_scenario(book, scenario)
                            except Exception as exc:
                                formula_check.update(status="unverified", reason=f"{name}: {exc}")
                                continue
                            last_inputs = key
                        values = edited
                    if mismatch := _check_cells(workbook, values, check):
                        issues.append({"name": name, **mismatch})
                    continue
                if "header" in check:
                    headers = _saved_headers(workbook, check)
                    if headers != target:
                        issues.append({
                            "code": "header_mismatch", "name": name, "header": check["header"],
                            "expected": target, "actual": headers,
                        })
                    continue
                if type(target) not in (int, float) or not math.isfinite(target):
                    raise ValueError("expected a finite source total")
                if "set_inputs" in check:
                    if not formulas:
                        raise ValueError("scenario checks require formula outputs")
                    if calculated is None:
                        totals[name] = None
                        continue
                    try:
                        actual = _scenario_total(path, check["set_inputs"], check["ranges"])
                    except (KeyError, TypeError, ValueError):
                        raise
                    except Exception as exc:
                        formula_check.update(status="unverified", reason=f"{name}: {exc}")
                        totals[name] = None
                        continue
                else:
                    actual = _detail_total(
                        calculated, _detail_ranges(workbook, check["ranges"]), formulas=check.get("formulas", False)
                    )
                totals[name] = actual
                if actual is not None and not math.isclose(actual, target, rel_tol=0, abs_tol=1e-7):
                    issue = {
                        "code": "total_mismatch", "name": name, "expected": target, "actual": actual,
                    }
                    if sample := _formula_sample(workbook, check["ranges"]):
                        column = workbook[sample["sheet"]][sample["cell"]].column
                        header = workbook[sample["sheet"]]._cells.get((1, column))
                        if header and header.data_type == "s" and isinstance(header.value, str):
                            issue["checked_column_header"] = header.value[:64]
                        issue["formula_sample"] = sample
                        issue["message"] = (
                            "Verify the checked column and its input fields before "
                            "changing rounding or recalculation."
                        )
                    issues.append(issue)
            except (KeyError, TypeError, ValueError) as exc:
                issues.append({"code": "invalid_detail", "name": name, "message": str(exc)})

    return {
        "status": "invalid" if issues else (
            "unverified" if unresolved or formula_check["status"] == "unverified" else "valid"
        ),
        "file": str(path.resolve()),
        "issues": issues,
        "warnings": [{
            "code": "numeric_text", "count": numeric_text,
            "message": "Numbers stored as text with a numeric format. Verify input types; keep identifiers as text.",
            "examples": examples,
        }] if numeric_text else [],
        "formula_check": formula_check,
        **({"unverified_chart_links": unresolved[:8]} if unresolved else {}),
        "totals": totals,
        **details,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("excel_file", type=Path)
    parser.add_argument("--expect", type=Path, help="JSON with named header, cell and detail total checks")
    parser.add_argument("--preserve", type=Path, help="Original workbook for append-only jobs")
    args = parser.parse_args(argv)
    expected = None
    try:
        if args.expect:
            expected = json.loads(args.expect.read_text(encoding="utf-8"))
            if not isinstance(expected, dict) or not expected:
                raise ValueError("expected named total checks")
    except (OSError, ValueError) as exc:
        print(json.dumps({"status": "error", "message": str(exc), "issues": []}))
        return 2

    result = validate_workbook(args.excel_file, expected, args.preserve)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return {"valid": 0, "invalid": 1}.get(result["status"], 2)


if __name__ == "__main__":
    raise SystemExit(main())
