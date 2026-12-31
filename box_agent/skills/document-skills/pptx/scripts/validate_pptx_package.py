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
CHART_NS = "http://schemas.openxmlformats.org/drawingml/2006/chart"
DSL = Path(__file__).resolve().parents[3] / "presentation-design/skills/sn-ppt-dsl/scripts"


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


def read_pages(zf: zipfile.ZipFile, presentation: ET.Element, slides: list[str]) -> dict:
    """Use presentation order, including grouped text and native tables, without opening a GUI."""
    paragraphs = runpy.run_path(str(Path(__file__).with_name("extract_text.py")))["slide_paragraphs"]
    charts = runpy.run_path(str(DSL / "chart_verification.py"))["slide_chart_caches"]
    size = presentation.find(f"{{{P_NS}}}sldSz")
    pages = []
    report = {"slides": len(slides)}
    if size is not None and int(size.get("cy", 0)) > 0:
        report["aspect_ratio"] = round(int(size.get("cx", 0)) / int(size.get("cy")), 6)
    remaining = 16000
    empty_chart_pages = []
    unreadable = []
    for number, part in enumerate(slides, 1):
        try:
            root = ET.fromstring(zf.read(part))
        except (KeyError, ET.ParseError):
            unreadable.append(number)
            report.setdefault("omitted_from_page", number)
            continue
        # A chart reference can be removed while its graphic frame survives.
        if any(node.find(f"{{{CHART_NS}}}chart") is None for node in root.iterfind(f".//{{*}}graphicData[@uri='{CHART_NS}']")):
            empty_chart_pages.append(number)
        text = paragraphs(root)
        markers = re.findall(r"lorem|ipsum|todo|placeholder|xxxx|单击此处添加", "\n".join(text), re.I)
        if markers:
            report.setdefault("placeholder_pages", []).append(number)
        try:
            saved = charts(zf, part, root)
        except (ET.ParseError, KeyError, ValueError) as exc:
            saved = [{"unverified": str(exc)}]
        if any("unverified" in chart for chart in saved):
            unreadable.append(number)
        if any(chart.get("truncated") or chart.get("review") or chart.get("percent_review") for chart in saved):
            report.setdefault("chart_review_pages", []).append(number)
        # Limit the returned details only. Always inspect the full presentation.
        if "omitted_from_page" in report:
            continue
        page = {
            "page": number, "text": text,
            "text_shapes": sum(bool(paragraphs(shape)) for shape in root.findall(".//{*}sp")),
            "tables": len(root.findall(".//{*}tbl")), "pictures": len(root.findall(".//{*}pic")),
            "charts": saved,
        }
        if markers:
            page["placeholder_candidates"] = list(dict.fromkeys(markers))
        remaining -= len(json.dumps(page, ensure_ascii=False))
        if remaining < 0:
            report["omitted_from_page"] = number
            continue
        pages.append(page)
    if empty_chart_pages:
        report["empty_chart_pages"] = empty_chart_pages
        report["unverified"] = f"Slides {empty_chart_pages}: empty chart frame. Check the source and re-export."
    if unreadable:
        report["unreadable_pages"] = unreadable
        report["unverified"] = (report.get("unverified", "") + f" Slides {unreadable}: unreadable slide or chart.").strip()
    report["pages"] = pages
    return report


def validate(path: str, readback: dict | None = None) -> list[str]:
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

            slides = []
            for sld_id in presentation.findall(f".//{{{P_NS}}}sldId"):
                rid = sld_id.attrib.get(f"{{{R_NS}}}id")
                target = rid_to_slide.get(rid or "")
                if not target:
                    errors.append(f"presentation slide references missing relationship id: {rid}")
                    continue
                part = rel_target_to_part("ppt/_rels/presentation.xml.rels", target)
                if part not in names:
                    errors.append(f"presentation relationship points to missing slide: {part}")
                else:
                    slides.append(part)

            if not slides:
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
            if readback is not None and not errors:
                try:
                    readback.update(read_pages(zf, presentation, slides))
                except (ET.ParseError, OSError, KeyError, ValueError) as exc:
                    readback["unverified"] = str(exc)
    except zipfile.BadZipFile:
        errors.append("not a valid zip package")
    except KeyError as exc:
        errors.append(f"missing required part: {exc}")
    except ET.ParseError as exc:
        errors.append(f"invalid package XML: {exc}")

    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate basic PPTX package structure.")
    parser.add_argument("pptx")
    parser.add_argument("--source", type=Path, action="append", default=[], help="Original text or Markdown")
    parser.add_argument("--numeric-dates", action="store_true")
    parser.add_argument("--readback", action="store_true", help="Read back ordered slide text, objects and chart caches")
    args = parser.parse_args()

    readback = {} if args.readback else None
    errors = validate(args.pptx, readback)
    if errors:
        print("FAILED")
        for error in errors:
            print(f"- {error}")
        return 1

    if readback is not None:
        print(json.dumps(readback, ensure_ascii=False))

    # The design Skill also ships independently with this checker.
    script = DSL / "check_numbers.py"
    try:
        check = runpy.run_path(str(script))["check_numbers"]
        report = check(Path(args.pptx), args.source, numeric_dates=args.numeric_dates)
    except OSError as exc:
        report = {"status": "unverified", "reason": str(exc)}
    if report.get("fact_review"):
        print(report["fact_review"])
    if report["status"] != "no_conflicts":
        print("Package structure OK. Numeric review:", report.get("message") or report["reason"])
        return 1
    if readback is not None and "unverified" in readback:
        print("Readback incomplete. See unverified for details.")
        return 1
    if readback is not None:
        if any(page["tables"] for page in readback["pages"]):
            print("text 已包含原生表格的非空段落。相邻单元格分开返回，缺失的行列请核对原表。")
        print("PASSED (structure and numeric checks only). Review the returned text, chart labels, "
              "source comparisons and any omissions. Chart caches do not establish visual quality.")
    else:
        print("PASSED (structure and numeric checks only, review source passages)" if report.get("fact_review") else "PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
