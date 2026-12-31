#!/usr/bin/env python3
"""Lightweight PPTX package validation.

This does not replace opening/rendering the deck, but it catches common broken
zip, missing package parts, missing slide targets, and broken relationships.
"""

from __future__ import annotations

import argparse
import json
import posixpath
import re
import runpy
import sys
import zipfile
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree as ET


REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"
P_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def rel_target_to_part(rels_part: str, target: str) -> str | None:
    if target.startswith(("http://", "https://", "mailto:")):
        return None
    if target.startswith("/"):
        return target.lstrip("/")

    rels_path = PurePosixPath(rels_part)
    if rels_path.parent.name == "_rels":
        source_dir = rels_path.parent.parent
    else:
        source_dir = rels_path.parent
    return posixpath.normpath(str(source_dir / target))


def validate(path: str) -> list[str]:
    errors: list[str] = []
    required = {
        "[Content_Types].xml",
        "_rels/.rels",
        "ppt/presentation.xml",
        "ppt/_rels/presentation.xml.rels",
    }

    try:
        with zipfile.ZipFile(path) as zf:
            names = set(zf.namelist())
            missing = sorted(required - names)
            for part in missing:
                errors.append(f"missing required part: {part}")
            if missing:
                return errors

            presentation = ET.fromstring(zf.read("ppt/presentation.xml"))
            pres_rels = ET.fromstring(zf.read("ppt/_rels/presentation.xml.rels"))
            rid_to_slide = {
                rel.attrib["Id"]: rel.attrib["Target"]
                for rel in pres_rels.findall(f"{REL_NS}Relationship")
                if rel.attrib.get("Type", "").endswith("/slide")
            }

            slide_count = 0
            for sld_id in presentation.findall(f".//{{{P_NS}}}sldId"):
                slide_count += 1
                rid = sld_id.attrib.get(f"{{{R_NS}}}id")
                target = rid_to_slide.get(rid or "")
                if not target:
                    errors.append(f"presentation slide references missing relationship id: {rid}")
                    continue
                part = rel_target_to_part("ppt/_rels/presentation.xml.rels", target)
                if part not in names:
                    errors.append(f"presentation relationship points to missing slide: {part}")

            if slide_count == 0:
                errors.append("presentation contains no slides")

            for rels_part in sorted(name for name in names if name.endswith(".rels")):
                try:
                    root = ET.fromstring(zf.read(rels_part))
                except ET.ParseError as exc:
                    errors.append(f"invalid XML in {rels_part}: {exc}")
                    continue
                for rel in root.findall(f"{REL_NS}Relationship"):
                    target = rel.attrib.get("Target", "")
                    mode = rel.attrib.get("TargetMode")
                    if mode == "External":
                        continue
                    part = rel_target_to_part(rels_part, target)
                    if part and part not in names:
                        errors.append(f"{rels_part} points to missing part: {part}")
    except zipfile.BadZipFile:
        errors.append("not a valid zip package")
    except KeyError as exc:
        errors.append(f"missing required part: {exc}")
    except ET.ParseError as exc:
        errors.append(f"invalid package XML: {exc}")

    return errors


def chart_series(chart: ET.Element) -> list[dict]:
    from extract_text import NS

    # Keep cached point indices; missing points must not shift category/value pairs.
    series = []
    for item in chart.findall(".//c:ser", NS):
        data = {}
        for key in ("tx", "cat", "val", "xVal", "yVal"):
            node = item.find("c:" + key, NS)
            if node is not None:
                points = {p.get("idx"): p.findtext("c:v", "", NS) for p in node.findall(".//c:pt", NS)}
                data[key] = points or node.findtext("c:v", "", NS)
        series.append(data)
    return series


def read_pages(path: str) -> dict:
    """Read every slide in presentation order, including grouped text and table cells."""
    from extract_text import NS, paragraphs_in, relationships, slide_order

    pages = []
    findings = []
    with zipfile.ZipFile(path) as zf:
        for page, part in enumerate(slide_order(zf), 1):
            slide = ET.fromstring(zf.read(part))
            text = paragraphs_in(slide)
            notes = []
            for target in relationships(zf, part, "notesSlide").values():
                for shape in ET.fromstring(zf.read(target)).findall(".//p:sp", NS):
                    if shape.find(".//p:ph[@type='sldNum']", NS) is None:
                        notes.extend(paragraphs_in(shape))
            charts = []
            titles = []
            targets = relationships(zf, part, "chart")
            for frame in slide.findall(".//a:graphicData[@uri='" + NS["c"] + "']", NS):
                ref = frame.find("c:chart", NS)
                target = targets.get(ref.get(f"{{{NS['r']}}}id")) if ref is not None else None
                if not target:
                    findings.append({"page": page, "issue": "missing chart reference"})
                    continue
                chart = ET.fromstring(zf.read(target))
                for title in chart.findall(".//c:title", NS):
                    titles.extend(paragraphs_in(title) or [v.text for v in title.findall(".//c:v", NS) if v.text])
                series = chart_series(chart)
                if not series or any(not (s.get("val") or s.get("yVal")) for s in series):
                    findings.append({"page": page, "issue": "chart data not verified"})
                charts.append(series)
            if not text and not charts:
                findings.append({"page": page, "issue": "no editable text found"})
            if any(re.search(r"\b(?:lorem|ipsum|todo|placeholder|x{4,})\b", line, re.I) for line in text):
                findings.append({"page": page, "issue": "possible placeholder"})
            pages.append({
                "page": page, "text": text, "notes": notes, "charts": charts, "chart_titles": titles,
                "text_shapes": sum(bool(paragraphs_in(shape)) for shape in slide.findall(".//p:sp", NS)),
                "tables": len(slide.findall(".//a:tbl", NS)), "pictures": len(slide.findall(".//p:pic", NS)),
            })
    return {"slide_count": len(pages), "pages": pages, "findings": findings}


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate basic PPTX package structure.")
    parser.add_argument("pptx")
    parser.add_argument("--source", type=Path, action="append", default=[], help="Original text or Markdown")
    parser.add_argument("--numeric-dates", action="store_true")
    parser.add_argument("--review-input", action="store_true", help="Compare HTML and outline JSON from stdin")
    parser.add_argument("--json", action="store_true", help="Return package, page and numeric evidence as one JSON object")
    args = parser.parse_args()

    pages = {}
    errors = validate(args.pptx)
    if args.json and not errors:
        try:
            pages = read_pages(args.pptx)
        except (KeyError, ET.ParseError, zipfile.BadZipFile) as exc:
            errors.append(f"invalid slide content: {exc}")
    if errors:
        if args.json:
            print(json.dumps({"package": "invalid", "errors": errors}))
            return 1
        print("FAILED")
        for error in errors:
            print(f"- {error}")
        return 1

    # The design Skill also ships independently with this checker.
    script = Path(__file__).resolve().parents[3] / "presentation-design/skills/sn-ppt-dsl/scripts/check_numbers.py"
    try:
        check = runpy.run_path(str(script))["check_numbers"]
        report = check(Path(args.pptx), args.source, numeric_dates=args.numeric_dates)
    except OSError as exc:
        report = {"status": "unverified", "reason": str(exc)}
    if args.json:
        if args.review_input:
            from delivery_review import compare_delivery

            try:
                pages["content_review"] = compare_delivery(pages["pages"], json.load(sys.stdin), args.source)
            except (ValueError, TypeError, AttributeError, KeyError) as exc:
                pages["content_review"] = {"status": "unverified", "reason": str(exc)}
        print(json.dumps({"package": "valid", **pages, "number_review": report}))
        return 0 if report["status"] == "no_conflicts" else 1
    if report.get("fact_review"):
        print(report["fact_review"])
    if report["status"] != "no_conflicts":
        print("Package structure OK. Numeric review:", report.get("message") or report["reason"])
        return 1
    print("PASSED (structure and numeric checks only, review source passages)" if report.get("fact_review") else "PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
