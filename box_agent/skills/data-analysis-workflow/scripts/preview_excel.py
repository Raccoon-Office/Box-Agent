#!/usr/bin/env python3
"""Preview one visible Excel sheet without changing the workbook or its print setup."""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from zipfile import BadZipFile, ZipFile

import pymupdf as fitz
from lxml import etree

# Whole-sheet export includes hidden sheets. Never expose the intermediate PDF.
PDF_FILTER = (
    'pdf:calc_pdf_Export:{"SinglePageSheets":{"type":"boolean","value":"true"},'
    '"UseTaggedPDF":{"type":"boolean","value":"true"}}'
)
MAX_IMAGES = 6
TILE = 1080
MARGIN = 20


def _sheets(path: Path) -> dict[str, bool]:
    with ZipFile(path) as archive:
        book = etree.fromstring(archive.read("xl/workbook.xml"), etree.XMLParser(resolve_entities=False))
    return {sheet.attrib["name"]: sheet.get("state", "visible") == "visible"
            for sheet in book.findall("{*}sheets/{*}sheet")}


def _render(source: Path, directory: Path) -> Path:
    from validate_xlsx import check_office_input

    check_office_input(source)
    office = (shutil.which(os.environ.get("BOX_AGENT_SOFFICE", ""))
              or shutil.which("soffice") or shutil.which("libreoffice"))
    if not office:
        raise ValueError("LibreOffice unavailable")
    profile = (directory / "profile").as_uri()
    result = subprocess.run(
        [office, f"-env:UserInstallation={profile}", "--headless", "--norestore",
         "--convert-to", PDF_FILTER, "--outdir", str(directory), str(source)],
        capture_output=True, timeout=60,
    )
    pdf = source.with_suffix(".pdf")
    if result.returncode or not pdf.is_file():
        raise ValueError(f"LibreOffice did not produce a preview (exit {result.returncode})")
    return pdf


def _figures(page: fitz.Page) -> list[fitz.Rect]:
    # Use Calc's actual drawing coordinates instead of guessing column widths.
    pdf = page.parent
    figures = []
    for ref in range(1, pdf.xref_length()):
        if pdf.xref_get_key(ref, "S")[1] != "/Figure":
            continue
        if pdf.xref_get_key(ref, "Pg")[1] != f"{page.xref} 0 R":
            continue
        kind, bounds = pdf.xref_get_key(ref, "A/BBox")
        if kind == "array":
            coords = [float(v) for v in bounds[1:-1].split()]
            if len(coords) == 4:
                rect = fitz.Rect(*coords) * page.transformation_matrix
                if not rect.is_empty:
                    figures.append(rect)
    return sorted(figures, key=lambda r: (r.y0, r.x0))


def _regions(page: fitz.Rect, figures: list[fitz.Rect], figure: int | None, tile: int | None):
    if figure is not None:
        if not 1 <= figure <= len(figures):
            raise ValueError(f"figure unavailable, found {len(figures)} tagged objects")
        return [(f"figure-{figure}", figures[figure - 1])], 0
    across = math.ceil(page.width / TILE)
    total = across * math.ceil(page.height / TILE)
    if tile is not None:
        if not 1 <= tile <= total:
            raise ValueError(f"tile must be in 1..{total}")
        numbers = [tile]
    elif total == 1:
        return [("sheet", page)], 1
    else:
        count = min(total, MAX_IMAGES - 1)
        numbers = [1 + round(i * (total - 1) / (count - 1)) for i in range(count)]
    regions = [] if tile else [("overview", page)]
    for number in numbers:
        row, col = divmod(number - 1, across)
        x, y = col * TILE, row * TILE
        rect = fitz.Rect(x, y, x + TILE, y + TILE) & page
        # Expand once to include complete charts that straddle the tile edge.
        for obj in [f for f in figures if f.intersects(rect)]:
            rect |= obj
        regions.append((f"tile-{number}", rect))
    return regions, total


def preview(path: Path, sheet: str, output: Path, *, figure=None, tile=None) -> dict:
    if path.suffix.lower() not in (".xlsx", ".xlsm"):
        raise ValueError("expected an .xlsx or .xlsm workbook")
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp).resolve()
        source = directory / ("preview" + path.suffix.lower())
        shutil.copyfile(path, source)
        sheets = _sheets(source)
        if not sheets.get(sheet):
            raise ValueError("sheet not found or hidden")
        with fitz.open(_render(source, directory)) as pdf:
            pages = [(title, index) for level, title, index in pdf.get_toc() if level == 1]
            expected = [(name, n) for n, name in enumerate(sheets, start=1)]
            if pages != expected or len(pdf) != len(sheets):
                raise ValueError("cannot confirm whole-sheet export and sheet order")
            page = pdf[list(sheets).index(sheet)]
            if page.rect.width <= 1 and page.rect.height <= 1:
                raise ValueError("sheet has no visible content")
            figures = _figures(page)
            regions, total = _regions(page.rect, figures, figure, tile)
            risk = any(not (page.rect + (-1, -1, 1, 1)).contains(f) for f in figures)
            output.mkdir(parents=True, exist_ok=True)
            dest = Path(tempfile.mkdtemp(prefix="excel-", dir=output)).resolve()
            images = []
            for name, rect in regions:
                clip = (rect + (-MARGIN, -MARGIN, MARGIN, MARGIN)) & page.rect
                if clip.is_empty:
                    raise ValueError("object outside rendered page")
                scale = min(2, 2000 / max(clip.width, clip.height))
                image = dest / f"{name}.png"
                page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=clip, alpha=False).save(image)
                images.append(str(image))
            return {"status": "success", "sheet": sheet, "images": images,
                    "figures": len(figures), "tiles": total, "clipping_risk": risk,
                    "sampled": tile is None and total > MAX_IMAGES - 1}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workbook", type=Path)
    parser.add_argument("--sheet", required=True)
    parser.add_argument("--output-dir", required=True, type=Path)
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--figure", type=int)
    selection.add_argument("--tile", type=int)
    args = parser.parse_args()
    try:
        result = preview(args.workbook, args.sheet, args.output_dir, figure=args.figure, tile=args.tile)
    except (OSError, ValueError, RuntimeError, KeyError, BadZipFile, etree.XMLSyntaxError,
            subprocess.SubprocessError) as exc:
        print(json.dumps({"status": "preview_unavailable", "reason": str(exc)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
