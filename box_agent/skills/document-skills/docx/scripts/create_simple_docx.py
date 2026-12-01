#!/usr/bin/env python3
"""Create and check a simple Word document from a title and plain paragraphs."""

import argparse
import io
import json
import sys
from pathlib import Path

from docx import Document
from docx.shared import Mm, Pt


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
    normal = document.styles["Normal"]
    normal.font.size = Pt(12)
    normal.paragraph_format.space_after = Pt(8)
    normal.paragraph_format.line_spacing = 1.15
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
