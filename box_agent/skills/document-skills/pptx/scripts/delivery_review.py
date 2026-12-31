"""Compare the supplied material, outline and both outputs without judging paraphrases."""
from __future__ import annotations

import ast
import operator
import re
import unicodedata
from decimal import Decimal, ROUND_HALF_UP, localcontext


OPERATIONS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}


def calculate(expression, places):
    """Read decimal literals from the original expression, without executing user code."""
    if not isinstance(expression, str) or not re.fullmatch(r"[0-9.()+*/ \-]{1,160}", expression):
        raise ValueError("expected decimal arithmetic")
    if type(places) is not int or not 0 <= places <= 8:
        raise ValueError("expected 0-8 decimal places")
    expression = expression.strip()

    def value(node):
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            return Decimal(ast.get_source_segment(expression, node))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.USub, ast.UAdd)):
            return (-1 if isinstance(node.op, ast.USub) else 1) * value(node.operand)
        if isinstance(node, ast.BinOp) and type(node.op) in OPERATIONS:
            return OPERATIONS[type(node.op)](value(node.left), value(node.right))
        raise ValueError("unsupported arithmetic")

    with localcontext() as ctx:
        ctx.prec = 64
        result = value(ast.parse(expression, mode="eval").body)
        return str(result.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP))


def compact(text):
    # The PPTX exporter uses an invisible run to carry bullet formatting.
    return re.sub(r"[\s\u200b]+", "", unicodedata.normalize("NFKC", text)).casefold()


def calculation(item, page, bodies=None):
    result = {"page": page, "status": "unverified"}
    if not isinstance(item, dict):
        return result
    result.update({key: item.get(key) for key in ("label", "expression", "places", "unit")})
    try:
        number = calculate(item.get("expression"), item.get("places"))
        unit = item.get("unit", "")
        result["expected"] = (number + " " + unit).strip()
        if bodies is None:
            return {**result, "status": "computed"}
        # A value on another page, in notes, or within a longer number isn't a match.
        suffix = re.escape(compact(unit))
        if suffix and suffix[-1].isascii() and suffix[-1].isalpha():
            suffix += r"(?![a-z])"
        token = re.compile(r"(?<![\d.+\-])" + re.escape(number) + r"(?!\d|\.\d)\s*" + suffix)
        missing = []
        observed = {}
        for name, text in bodies.items():
            normalized = unicodedata.normalize("NFKC", text).casefold().replace("−", "-")
            normalized = re.sub(r"(?<=\d),(?=\d{3}\b)", "", normalized)
            if not token.search(normalized):
                missing.append(name)
                observed[name] = re.findall(r"[-+]?\d+(?:\.\d+)?\s*" + suffix, normalized)[:12]
        result.update(status="review" if missing else "located", missing_from=missing, observed=observed)
    except (ValueError, ArithmeticError, TypeError, SyntaxError):
        result["reason"] = "Check expression, operands, unit and rounding"
    return result


def source_review(path, documents):
    result = {"file": str(path), "status": "unverified"}
    try:
        with path.open("rb") as stream:
            raw = stream.read(128 * 1024 + 1)
        if len(raw) > 128 * 1024:
            raise ValueError("source exceeds 128 KiB")
        text = raw.decode("utf-8-sig")
    except (OSError, ValueError) as exc:
        return {**result, "reason": str(exc)}
    # These are passages to consult, not requirements to reproduce every line.
    passages = dict.fromkeys(line.strip() for line in re.split(r"\n|(?<=[。！？])|(?<=[.!?])\s+", text)
                             if line.strip())
    if not passages:
        return {**result, "reason": "empty source"}
    result.update(status="compared", unmatched=[], pptx_only_missing=[], html_only_missing=[])
    for line in passages:
        phrase = compact(line)
        missing = [name for name, body in documents.items() if phrase not in body]
        if missing:
            key = "unmatched" if len(missing) == 2 else missing[0] + "_only_missing"
            result[key].append(line)
    return result


def compare_delivery(pages, data, sources):
    html = data.get("html") or []
    outline = data.get("outline") or []
    if not pages or len(html) != len(pages):
        return {"status": "unverified", "reason": "HTML readback unavailable or page count differs"}
    gaps, differences, calculations = [], [], []
    documents = {"html": [], "pptx": []}
    covered = set()
    for index, (slide, saved) in enumerate(zip(html, pages), 1):
        chart_text = [str(v) for chart in saved["charts"] for series in chart for points in series.values()
                      for v in (points.values() if isinstance(points, dict) else [points]) if v]
        lines = {"html": slide["text"].splitlines(), "pptx": saved["text"] + saved["chart_titles"] + chart_text}
        bodies = {name: "\n".join(items) for name, items in lines.items()}
        notes = {"html": slide.get("notes", ""), "pptx": "\n".join(saved["notes"])}
        normalized = {key: compact(body) for key, body in bodies.items()}
        for name, other in (("pptx", "html"), ("html", "pptx")):
            documents[name].extend([normalized[name], compact(notes[name])])
            extra = [line for line in lines[name] if compact(line) not in normalized[other]]
            if extra:
                differences.append({"page": index, "only_in": name, "text": extra})
        if compact(notes["html"]) != compact(notes["pptx"]):
            differences.append({"page": index, "notes": notes})

        page = slide.get("outline_page") or index
        if not isinstance(page, int) or not 1 <= page <= len(outline):
            if outline:
                gaps.append({"page": index, "field": "outline_page", "expected": page})
            continue
        covered.add(page)
        planned = outline[page - 1]
        bullets = planned.get("bullets", [])
        span = slide.get("item_range")
        if span:
            bullets = bullets[span["start"] - 1:span["end"]]
        expectations = [("bullet", b) for b in bullets] + [("notes", planned.get("notes"))]
        for field, expected in expectations:
            if not isinstance(expected, str) or not expected.strip():
                continue
            actual = {name: compact(text) for name, text in notes.items()} if field == "notes" else normalized
            missing = [name for name, text in actual.items() if compact(expected) not in text]
            if missing:
                gaps.append({"page": index, "field": field, "expected": expected, "missing_from": missing})
        for item in planned.get("calculations", []):
            calculations.append(calculation(item, index, bodies))
    for page in range(1, len(outline) + 1):
        if page not in covered:
            gaps.append({"outline_page": page, "field": "missing_page"})
    documents = {name: "\n".join(parts) for name, parts in documents.items()}
    evidence = [source_review(path, documents) for path in sources]
    pending = (gaps or differences or any(item["status"] != "located" for item in calculations)
               or any(s.get(k) for s in evidence for k in ("unmatched", "pptx_only_missing", "html_only_missing")))
    unavailable = not outline or any(s["status"] == "unverified" for s in evidence)
    return {"status": "review" if pending else "unverified" if unavailable else "compared",
            "outline_pages": len(outline), "source_files": len(evidence), "sources": evidence, "gaps": gaps,
            "calculations": calculations, "differences": differences}


if __name__ == "__main__":
    import json
    import sys

    print(json.dumps([calculation(item, page) for page, slide in enumerate(json.load(sys.stdin), 1)
                      for item in slide.get("calculations", [])]))
