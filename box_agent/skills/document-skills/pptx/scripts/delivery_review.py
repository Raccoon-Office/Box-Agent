"""Compare the supplied material, outline and both outputs without judging paraphrases."""
from __future__ import annotations

import ast
import json
import operator
import re
import sys
import unicodedata
from decimal import Decimal, ROUND_HALF_UP, localcontext
from pathlib import Path


OPERATIONS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}


ARITHMETIC = re.compile(r"[0-9.()+*/ \-]{1,160}")


def calculate(expression, places):
    """Read decimal literals from the original expression, without executing user code."""
    if not isinstance(expression, str) or not ARITHMETIC.fullmatch(expression):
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


def passages(text):
    return [line.strip() for line in re.split(r"\n|(?<=[。！？])|(?<=[.!?])\s+", text) if line.strip()]


def read_source(path):
    with path.open("rb") as stream:
        raw = stream.read(128 * 1024 + 1)
    if len(raw) > 128 * 1024:
        raise ValueError("source exceeds 128 KiB")
    return raw.decode("utf-8-sig")


def source_checks(slide, page, originals, bodies):
    checks = slide.get("source_checks") or []
    for pair in checks if isinstance(checks, list) else [None]:
        if not isinstance(pair, dict) or not all(isinstance(pair.get(k), str) and pair[k].strip()
                                                 for k in ("scope", "quote")):
            yield {"page": page, "status": "unverified", "reason": "Expected a scope and a short source quote"}
            continue
        parts = [compact(pair[key]) for key in ("scope", "quote")]
        together = any(all(part in compact(line) for part in parts) for line in originals)
        missing = [name for name, text in bodies.items() if any(part not in compact(text) for part in parts)]
        yield {"page": page, "scope": pair["scope"], "quote": pair["quote"],
               "basis": "located" if together else "review", "missing_from": missing,
               "status": "located" if together and not missing else "review"}


def expression_names(items):
    names = {}
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("label"), str):
            continue
        expression = item.get("expression")
        if not isinstance(expression, str) or not ARITHMETIC.fullmatch(expression):
            continue
        try:
            key = ast.dump(ast.parse(expression.strip(), mode="eval").body)
        except SyntaxError:
            continue
        names.setdefault(key, set()).add(item["label"])
    return names


def comparison_basis(item, originals, names):
    """Locate a quoted condition or a literal compared to a derived value, in context."""
    expression = item["expression"].strip()
    root = ast.parse(expression, mode="eval").body
    reference = None
    scope = item.get("scope") or item.get("label")
    if isinstance(root, ast.BinOp) and isinstance(root.op, ast.Sub):
        for literal, other in ((root.left, root.right), (root.right, root.left)):
            if isinstance(literal, ast.Constant) and isinstance(other, ast.BinOp):
                reference = Decimal(ast.get_source_segment(expression, literal))
                # A comparison may add words to the metric's name. Resolve the exact
                # underlying calculation, never a different metric with the same value.
                labels = names.get(ast.dump(other), set())
                if len(labels) == 1 and not item.get("scope"):
                    scope = next(iter(labels))
    quote = item.get("quote")
    if reference is None and quote is None and not item.get("scope"):
        return None
    label = compact(item.get("label") or "")
    key = compact(scope or "")
    candidates = []
    for passage in originals:
        if reference is not None:
            numbers = re.findall(r"[-+]?\d+(?:\.\d+)?", unicodedata.normalize("NFKC", passage))
            if not any(Decimal(value) == reference for value in numbers):
                continue
        elif not quote or compact(quote) not in compact(passage):
            continue
        candidates.append(passage)
    # Finding the number and label in separate sentences isn't evidence of a relationship.
    if quote is not None and reference is not None:
        quoted = re.findall(r"[-+]?\d+(?:\.\d+)?", unicodedata.normalize("NFKC", quote))
        if not any(Decimal(value) == reference for value in quoted):
            return {"status": "review", "scope": scope, "reason": "Reference value missing from quote"}
    matches = [p for p in candidates if key and key in label and key in compact(p)
               and (quote is None or (quote and compact(quote) in compact(p) and key in compact(quote)))]
    return {"status": "located" if matches else "review", "scope": scope,
            "passages": [p[:320] for p in (matches or candidates)[:3]]}


def calculation(item, page, bodies=None, originals=(), names=None):
    result = {"page": page, "status": "unverified"}
    if not isinstance(item, dict):
        return result
    result.update({key: item.get(key) for key in ("label", "expression", "places", "unit")})
    try:
        number = calculate(item.get("expression"), item.get("places"))
        unit = item.get("unit", "")
        result["expected"] = (number + " " + unit).strip()
        basis = comparison_basis(item, originals, names or {})
        if basis:
            result["basis"] = basis
        needs_review = basis and basis["status"] == "review"
        if bodies is None:
            return {**result, "status": "review" if needs_review else "computed"}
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
        result.update(status="review" if missing or needs_review else "located", missing_from=missing, observed=observed)
    except (ValueError, ArithmeticError, AttributeError, TypeError, SyntaxError):
        result["reason"] = "Check expression, operands, unit and rounding"
    return result


def slide_calculations(slide, page, originals, bodies=None):
    items = slide.get("calculations") or []
    if not isinstance(items, list):
        return [{"page": page, "status": "unverified", "reason": "Expected an array of calculations"}]
    names = expression_names(items)
    return [calculation(item, page, bodies, originals, names) for item in items]


def source_review(path, documents, originals):
    result = {"file": str(path), "status": "unverified"}
    try:
        lines = dict.fromkeys(passages(read_source(path)))
    except (OSError, ValueError) as exc:
        return {**result, "reason": str(exc)}
    # These are passages to consult, not requirements to reproduce every line.
    if not lines:
        return {**result, "reason": "empty source"}
    result.update(status="compared", unmatched=[], pptx_only_missing=[], html_only_missing=[])
    originals.extend(lines)
    for line in lines:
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
    gaps, differences, planned_pages = [], [], []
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
        planned_pages.append((planned, index, bodies))
    for page in range(1, len(outline) + 1):
        if page not in covered:
            gaps.append({"outline_page": page, "field": "missing_page"})
    documents = {name: "\n".join(parts) for name, parts in documents.items()}
    originals = passages(data.get("request") or "")
    evidence = [source_review(path, documents, originals) for path in sources]
    calculations, checks = [], []
    for planned, index, bodies in planned_pages:
        calculations.extend(slide_calculations(planned, index, originals, bodies))
        checks.extend(source_checks(planned, index, originals, bodies))
    pending = (gaps or differences or any(item["status"] != "located" for item in calculations + checks)
               or any(s.get(k) for s in evidence for k in ("unmatched", "pptx_only_missing", "html_only_missing")))
    unavailable = not outline or any(s["status"] == "unverified" for s in evidence)
    return {"status": "review" if pending else "unverified" if unavailable else "compared",
            "outline_pages": len(outline), "source_files": len(evidence), "sources": evidence, "gaps": gaps,
            "calculations": calculations, "source_checks": checks, "differences": differences}


if __name__ == "__main__":
    data = json.load(sys.stdin)
    if isinstance(data, list):
        print(json.dumps([item for page, slide in enumerate(data, 1) for item in slide_calculations(slide, page, [])]))
        sys.exit(0)
    originals = passages(data.get("request") or "")
    for filename in data["sources"]:
        try:
            originals.extend(passages(read_source(Path(filename))))
        except (OSError, ValueError):
            # An unavailable source cannot corroborate a comparison. Keep other calculations usable.
            continue
    calculations, checks = [], []
    for index, slide in enumerate(data["slides"], 1):
        calculations.extend(slide_calculations(slide, index, originals))
        text = [slide.get("title"), slide.get("message"), *(slide.get("bullets") or [])]
        checks.extend(source_checks(slide, index, originals, {"outline": "\n".join(map(str, text))}))
    print(json.dumps({"calculations": calculations, "source_checks": checks}))
