"""Evaluate a small numeric expression language against original, named CSV fields."""

from __future__ import annotations

import ast
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
from graphlib import TopologicalSorter
import operator
import re

_OPERATORS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}


def number(value) -> Decimal:
    text = str(value).strip()
    if len(text) > 80 or not re.fullmatch(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?", text):
        raise ValueError(f"Expected a finite number, got {text[:60]!r}")
    result = Decimal(text)
    if not -308 <= result.adjusted() <= 308:
        raise ValueError("Number outside spreadsheet range")
    return result


def _round(value, digits=Decimal(0)):
    if abs(digits) > 15 or digits != int(digits):
        raise ValueError("round digits must be an integer from -15 to 15")
    return value.quantize(Decimal(1).scaleb(-int(digits)), rounding=ROUND_HALF_UP)


_FUNCTIONS = {
    "ceil": lambda n: n.to_integral_value(rounding=ROUND_CEILING),
    "floor": lambda n: n.to_integral_value(rounding=ROUND_FLOOR),
    "abs": abs, "round": _round, "max": max, "min": min,
}


def _parse(node, text, fields):
    """Build numeric operations only. No Python compilation or name lookup."""
    if isinstance(node, ast.Name):
        fields.add(node.id)
        return operator.itemgetter(node.id)
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        literal = number(ast.get_source_segment(text, node))
        return lambda row: literal
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
        operand = _parse(node.operand, text, fields)
        return operand if isinstance(node.op, ast.UAdd) else lambda row: -operand(row)
    if isinstance(node, ast.BinOp) and type(node.op) in _OPERATORS:
        op = _OPERATORS[type(node.op)]
        left, right = _parse(node.left, text, fields), _parse(node.right, text, fields)
        return lambda row: op(left(row), right(row))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
        name = node.func.id
        if name in _FUNCTIONS:
            args = [_parse(arg, text, fields) for arg in node.args]
            return lambda row: _FUNCTIONS[name](*(arg(row) for arg in args))
    raise ValueError("Use only fields, numbers, + - * / and ceil, floor, abs, round, min, max")


def _literal_bound(node, text):
    """Only an outer min/max constrains the result of the whole expression."""
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id in {"min", "max"} and len(node.args) >= 2):
        return None
    values = []
    for arg in node.args:
        operand = arg.operand if isinstance(arg, ast.UnaryOp) else arg
        if isinstance(operand, ast.Constant):
            values.append(_parse(arg, text, set())({}))
    if values:
        return {"lower": str(max(values))} if node.func.id == "max" else {"upper": str(min(values))}
    return None


class RowRules:
    def __init__(self, rules, headers):
        if not rules or len(rules) > 64 or set(rules).intersection(headers):
            raise ValueError("Use 1–64 derived fields distinct from the source headers")
        order = TopologicalSorter()
        self.fields = set()
        self.bounds = {}
        expressions = {}
        for name, text in rules.items():
            if not name or not isinstance(text, str) or len(text) > 512:
                raise ValueError("Expected named rules of at most 512 characters")
            text = text.strip()
            tree = ast.parse(text, mode="eval")
            if sum(1 for _ in ast.walk(tree)) > 96:
                raise ValueError(f"Rule too complex: {name}")
            names = set()
            expressions[name] = _parse(tree.body, text, names)
            if bound := _literal_bound(tree.body, text):
                self.bounds[name] = bound
            if missing := names - rules.keys() - set(headers):
                raise ValueError(f"{name}: unknown fields {sorted(missing)}")
            self.fields.update(names - rules.keys())
            order.add(name, *(names & rules.keys()))
        self.steps = [(name, expressions[name]) for name in order.static_order()]

    def evaluate(self, record):
        values = {field: number(record[field]) for field in self.fields}
        for name, expression in self.steps:
            try:
                values[name] = expression(values)
                if not values[name].is_finite() or not -308 <= values[name].adjusted() <= 308:
                    raise ValueError("Result outside spreadsheet range")
            except (ArithmeticError, TypeError, ValueError) as exc:
                raise ValueError(f"{name}: {exc}") from exc
        return values
