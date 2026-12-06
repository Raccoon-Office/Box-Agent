#!/usr/bin/env python3
"""Create and check a simple Word document from a title and plain paragraphs."""

import argparse
import io
import json
import sys
from pathlib import Path

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_UNDERLINE
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Mm, Pt


def _set_run_style(properties, style, defaults):
    fonts = properties.get_or_add_rFonts()
    fonts.attrib.clear()  # Theme fonts otherwise override explicit font names.
    for key, name in defaults["fonts"].items():
        fonts.set(qn(f"w:{key}"), name)
    color = properties.get_or_add_color()
    color.attrib.clear()
    color.set(qn("w:val"), defaults["color"])
    properties.get_or_add_sz().val = Pt(style["size_pt"])
    size_cs = properties.find(qn("w:szCs"))
    if size_cs is None:
        size_cs = OxmlElement("w:szCs")
        properties.append(size_cs)
    size_cs.set(qn("w:val"), str(style["size_pt"] * 2))
    properties.get_or_add_b().val = style["id"] != "Normal"
    properties.get_or_add_bCs().val = style["id"] != "Normal"
    properties.get_or_add_i().val = False
    properties.get_or_add_iCs().val = False
    properties.get_or_add_u().val = WD_UNDERLINE.NONE


def apply_default_styles(document):
    """Apply the same new-document defaults used by the bundled Node helper."""
    defaults = json.loads(Path(__file__).with_name("default_styles.json").read_text(encoding="utf-8"))
    run_defaults = document.styles.element.xpath("./w:docDefaults/w:rPrDefault/w:rPr")[0]
    _set_run_style(run_defaults, defaults["styles"][0], defaults)
    for item in defaults["styles"]:
        style = document.styles[item["name"]]
        _set_run_style(style.element.get_or_add_rPr(), item, defaults)
        paragraph = style.paragraph_format
        paragraph.space_before = Pt(item["space_before_pt"])
        paragraph.space_after = Pt(item["space_after_pt"])
        paragraph.line_spacing = defaults["line_spacing"]
        paragraph.keep_with_next = item["id"] != "Normal"
        paragraph.widow_control = True
        paragraph.alignment = (
            WD_ALIGN_PARAGRAPH.CENTER if item["id"] == "Title" else WD_ALIGN_PARAGRAPH.LEFT
        )
        # The stock Title style has a themed blue bottom border.
        for border in style.element.xpath("./w:pPr/w:pBdr"):
            border.getparent().remove(border)


def create_document(payload: dict, output: Path) -> dict:
    if not isinstance(payload, dict):
        raise ValueError("input must be an object with title and paragraphs")
    title = payload.get("title")
    paragraphs = payload.get("paragraphs")
    if not isinstance(title, str) or not title.strip():
        raise ValueError("title must be nonempty text")
    if not isinstance(paragraphs, list) or not paragraphs or any(
        not isinstance(text, str) or not text.strip() for text in paragraphs
    ):
        raise ValueError("paragraphs must be a nonempty list of nonempty text")
    if output.suffix.lower() != ".docx":
        raise ValueError("output must have a .docx extension")

    texts = [text.replace("\r\n", "\n").replace("\r", "\n") for text in [title, *paragraphs]]
    document = Document()
    document.core_properties.title = texts[0]
    section = document.sections[0]
    section.page_width, section.page_height = Mm(210), Mm(297)
    section.top_margin = section.bottom_margin = Mm(25.4)
    section.left_margin = section.right_margin = Mm(25.4)
    apply_default_styles(document)
    document.add_heading(texts[0], level=0)
    for text in texts[1:]:
        document.add_paragraph(text)

    buffer = io.BytesIO()
    document.save(buffer)
    buffer.seek(0)
    verified = Document(buffer)
    if [paragraph.text for paragraph in verified.paragraphs] != texts:
        raise ValueError("generated document text does not match the input")
    data = buffer.getvalue()
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("xb") as stream:
        stream.write(data)
    return {
        "path": str(output.absolute()),
        "size_bytes": len(data),
        "validation": "package_and_text",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="UTF-8 JSON with title and paragraphs")
    parser.add_argument("output", type=Path, help="New .docx path; existing files are preserved")
    args = parser.parse_args()
    try:
        payload = json.loads(args.input.read_text(encoding="utf-8"))
        receipt = create_document(payload, args.output)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(receipt, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
