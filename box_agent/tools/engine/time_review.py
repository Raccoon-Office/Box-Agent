"""Flag possible double clock shifts in a Python calculation, without running it."""

from __future__ import annotations

import ast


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
    if len(code) > 128 * 1024 or not ("tz_convert" in code or "astimezone" in code):
        return None
    try:
        module = ast.parse(code)
    except (ValueError, SyntaxError, RecursionError, OverflowError):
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
