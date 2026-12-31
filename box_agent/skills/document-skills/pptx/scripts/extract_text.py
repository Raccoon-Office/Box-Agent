#!/usr/bin/env python3
"""Extract readable slide text from a PPTX file."""

from __future__ import annotations

import argparse
import posixpath
import sys
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET


NS = {
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "c": "http://schemas.openxmlformats.org/drawingml/2006/chart",
    "p": "http://schemas.openxmlformats.org/presentationml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
}
REL_NS = "{http://schemas.openxmlformats.org/package/2006/relationships}"


def relationships(zf: zipfile.ZipFile, part: str, kind: str) -> dict[str, str]:
    folder, name = posixpath.split(part)
    rels_name = f"{folder}/_rels/{name}.rels"
    try:
        rels = ET.fromstring(zf.read(rels_name))
    except KeyError:
        return {}
    return {
        rel.attrib["Id"]: posixpath.normpath(posixpath.join(folder, rel.attrib["Target"])).lstrip("/")
        for rel in rels.findall(f"{REL_NS}Relationship")
        if rel.get("Type", "").endswith("/" + kind) and rel.get("TargetMode", "Internal") == "Internal"
    }


def slide_order(zf: zipfile.ZipFile) -> list[str]:
    part = "ppt/presentation.xml"
    presentation = ET.fromstring(zf.read(part))
    slides = relationships(zf, part, "slide")
    return [slides[item.attrib[f"{{{NS['r']}}}id"]] for item in presentation.findall(".//p:sldId", NS)]


def paragraphs_in(root: ET.Element) -> list[str]:
    paragraphs: list[str] = []
    for paragraph in root.findall(".//a:p", NS):
        text = "".join(node.text or "" for node in paragraph.findall(".//a:t", NS)).strip()
        if text:
            paragraphs.append(text)
    return paragraphs


def extract_slide_text(zf: zipfile.ZipFile, slide_path: str) -> list[str]:
    return paragraphs_in(ET.fromstring(zf.read(slide_path)))


def main() -> int:
    parser = argparse.ArgumentParser(description="Extract slide text from a PPTX file.")
    parser.add_argument("pptx", type=Path)
    args = parser.parse_args()

    if not args.pptx.is_file() or args.pptx.suffix.lower() != ".pptx":
        print(f"Error: not a .pptx file: {args.pptx}", file=sys.stderr)
        return 2

    try:
        with zipfile.ZipFile(args.pptx) as zf:
            for index, slide_path in enumerate(slide_order(zf), start=1):
                print(f"# Slide {index}: {Path(slide_path).name}")
                lines = extract_slide_text(zf, slide_path)
                if lines:
                    for line in lines:
                        print(line)
                else:
                    print("[no text]")
                print()
    except KeyError as exc:
        print(f"Error: missing required PPTX part: {exc}", file=sys.stderr)
        return 1
    except zipfile.BadZipFile:
        print("Error: file is not a valid zip package", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
