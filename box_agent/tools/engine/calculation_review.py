"""Check the structure of Python calculations without executing user code."""

from __future__ import annotations

import ast
import re


def _parse(code: str) -> ast.Module | None:
    if len(code) > 128 * 1024:
        return None
    try:
        return ast.parse(code)
    except (ValueError, SyntaxError, RecursionError, OverflowError):
        return None


def raw_cutoff_hint(code: str, request: str) -> str:
    """Find an unadjusted cutoff comparison when a full observation window is specified."""
    period = re.search(r"(?<!未)满\s*(\d{1,4}(?:\s*[×*x]\s*\d{1,3})?\s*(?:小时|天|分钟))", request)
    cutoffs = set(re.findall(r"(?:截止|截至)[^\n\d]{0,12}(\d{4}-\d{2}-\d{2})", request))
    if not period or len(cutoffs) != 1:
        return ""
    date = cutoffs.pop()
    if date not in code or not (module := _parse(code)):
        return ""
    bounds: set[str] = set()
    for stmt in module.body:
        for node in ast.walk(stmt):
            if (isinstance(node, ast.Compare) and len(node.ops) == 1
                    and isinstance(node.ops[0], (ast.Lt, ast.LtE))
                    and isinstance(node.left, (ast.Attribute, ast.Subscript))
                    and isinstance(node.comparators[0], ast.Name) and node.comparators[0].id in bounds):
                return (f"观察窗口复核：第{node.lineno}行直接用原截止时刻筛选。若这列是起点，"
                        f"要按“起点 + {period[1]} ≤ 截止时刻”筛选满窗记录。"
                        "先核对最晚入选起点和恰好满窗的边界，再用筛选后的明细重算分组、分母和说明。")
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            name, expr = stmt.targets[0].id, stmt.value
            bounds.discard(name)
            if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute) and expr.func.attr in {
                "tz_convert", "tz_localize", "astimezone",
            }:
                expr = expr.func.value
            if (isinstance(expr, ast.Call) and expr.args and isinstance(expr.args[0], ast.Constant)
                    and isinstance(expr.args[0].value, str) and expr.args[0].value.startswith(date)
                    and getattr(expr.func, "attr", getattr(expr.func, "id", "")) in {
                        "Timestamp", "to_datetime", "fromisoformat", "strptime",
                    }):
                bounds.add(name)
    return ""


def zero_total_return(code: str) -> int | None:
    """Identify an early return on a sum, excluding simple row counters."""
    if not (module := _parse(code)):
        return None
    for function in module.body:
        if not isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        totals: set[str] = set()
        for stmt in function.body:
            if isinstance(stmt, ast.Assign):
                for target in stmt.targets:
                    if isinstance(target, ast.Name):
                        totals.discard(target.id)
                        if isinstance(stmt.value, ast.Call) and getattr(stmt.value.func, "id", "") == "sum":
                            totals.add(target.id)
            if isinstance(stmt, ast.For):
                for step in stmt.body:
                    if (isinstance(step, ast.AugAssign) and isinstance(step.op, ast.Add)
                            and isinstance(step.target, ast.Name) and not isinstance(step.value, ast.Constant)):
                        totals.add(step.target.id)
            if not isinstance(stmt, ast.If) or not any(isinstance(s, ast.Return) for s in stmt.body):
                continue
            test = stmt.test
            if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
                expr = test.operand
            elif (isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], ast.Eq)
                  and isinstance(test.comparators[0], ast.Constant) and test.comparators[0].value == 0):
                expr = test.left
            else:
                continue
            if isinstance(expr, ast.Name) and expr.id in totals:
                return stmt.lineno
    return None


def _clock_offset(expr: ast.expr) -> bool:
    """Only flag explicit sub-day offsets, not e.g. a 48-hour reporting window."""
    if not isinstance(expr, ast.Call):
        return False
    name = expr.func.attr if isinstance(expr.func, ast.Attribute) else getattr(expr.func, "id", "")
    if name not in {"Timedelta", "timedelta", "to_timedelta"}:
        return False
    units = {"hours": 24, "minutes": 1440, "h": 24, "m": 1440, "min": 1440}
    for arg in expr.keywords:
        unit, value = arg.arg, arg.value
        if unit == "unit" and expr.args and isinstance(value, ast.Constant) and isinstance(value.value, str):
            unit, value = value.value.lower(), expr.args[0]
        if isinstance(value, ast.UnaryOp) and isinstance(value.op, (ast.USub, ast.UAdd)):
            value = value.operand
        if (unit in units and isinstance(value, ast.Constant)
                and isinstance(value.value, (int, float)) and 0 < abs(value.value) < units[unit]):
            return True
    return False


def time_shift_line(code: str) -> int | None:
    """Find a fixed shift and a zone conversion on the same expression in one cell."""
    if not ("tz_convert" in code or "astimezone" in code) or not (module := _parse(code)):
        return None

    offsets: set[str] = set()
    adjusted: set[str] = set()

    def offset(node: ast.expr) -> bool:
        return (isinstance(node, ast.Name) and node.id in offsets) or _clock_offset(node)

    def shifted(node: ast.expr) -> bool:
        if isinstance(node, ast.Name):
            return node.id in adjusted
        return (isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub))
                and (offset(node.right) or isinstance(node.op, ast.Add) and offset(node.left)))

    def conversion_source(node: ast.expr) -> ast.expr | None:
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"tz_convert", "astimezone"}):
            source = node.func.value
            return source.value if isinstance(source, ast.Attribute) and source.attr == "dt" else source
        return None

    for statement in module.body:
        for node in ast.walk(statement):
            if isinstance(node, ast.Call):
                source = conversion_source(node)
                if source is not None and shifted(source):
                    return node.lineno
            if isinstance(node, ast.BinOp) and shifted(node):
                if conversion_source(node.left) or conversion_source(node.right):
                    return node.lineno
        if isinstance(statement, ast.Assign):
            for target in statement.targets:
                if isinstance(target, ast.Name):
                    for names, predicate in ((offsets, offset), (adjusted, shifted)):
                        if predicate(statement.value):
                            names.add(target.id)
                        else:
                            names.discard(target.id)
    return None
