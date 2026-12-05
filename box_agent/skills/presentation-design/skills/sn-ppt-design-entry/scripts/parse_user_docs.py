"""Parse local docs (md/txt/html/htm/pdf/docx) into a normalized JSON payload.

Usage:
    python parse_user_docs.py --files path1 [path2 ...]

Output (stdout):
    {
      "documents": [
        {"path": "...", "type": "md", "text": "...", "tables": [...], "inherited_images": [...]},
        ...
      ],
      "errors": [...]
    }

Tables: each item = {"doc_index": int, "table_index": int, "rows": [[str, ...]]}
Inherited images: each item = {"doc_index": int, "image_index": int, "path": str, "alt": str}
                  (path is absolute; with --asset-dir, images embedded in
                  docx/pdf are extracted under that deck-owned directory;
                  md image references are resolved relative to the md file).

PDF placement indexing uses the entry skill's PyMuPDF dependency.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from html.parser import HTMLParser
from pathlib import Path

from docx.opc.exceptions import PackageNotFoundError
from pypdf.errors import PdfReadError

def _asset_output_dir(path: Path, asset_root: Path | None) -> Path:
    if asset_root is None:
        return path.parent / f"{path.stem}_inherited"
    digest = hashlib.sha1(str(path).encode("utf-8")).hexdigest()[:8]
    safe_stem = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", path.stem, flags=re.UNICODE).strip("_")
    return asset_root / f"{safe_stem or 'document'}_{digest}"


# ---------------------------------------------------------------------------
# Markdown parser: tables + image references
# ---------------------------------------------------------------------------


_MD_IMG_RE = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")
_MD_TABLE_SEPARATOR_RE = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)+\|?\s*$")


def _split_md_table_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [cell.strip() for cell in s.split("|")]


def _extract_md_tables(text: str) -> list[list[list[str]]]:
    """Find GitHub-flavored markdown tables. Returns list of tables;
    each table is a list of rows; each row is a list of cells."""
    lines = text.splitlines()
    tables: list[list[list[str]]] = []
    i = 0
    while i < len(lines):
        # A table needs: header row (with |), separator row (|---|---|), data rows.
        if "|" in lines[i] and i + 1 < len(lines) and _MD_TABLE_SEPARATOR_RE.match(lines[i + 1]):
            header = _split_md_table_row(lines[i])
            rows: list[list[str]] = [header]
            j = i + 2
            while j < len(lines) and "|" in lines[j] and lines[j].strip():
                rows.append(_split_md_table_row(lines[j]))
                j += 1
            if len(rows) >= 2:
                tables.append(rows)
            i = j
        else:
            i += 1
    return tables


def _extract_md_images(text: str, base_dir: Path) -> list[dict]:
    """Find `![alt](path)` references. Resolve relative paths against base_dir.
    Leave http(s) URLs as-is. Return absolute path for local files if they
    exist on disk; else skip (we can't download remote, but keep the URL)."""
    out: list[dict] = []
    for m in _MD_IMG_RE.finditer(text):
        alt = m.group(1).strip()
        target = m.group(2).strip()
        if target.startswith(("http://", "https://", "data:")):
            out.append({"path": target, "alt": alt})
            continue
        # strip any ?query or #fragment or spaces
        target_clean = target.split()[0].split("?")[0].split("#")[0]
        p = Path(target_clean)
        if not p.is_absolute():
            p = (base_dir / p).resolve()
        if p.exists() and p.is_file():
            out.append({"path": str(p), "alt": alt})
    return out


def parse_md_or_txt(path: Path) -> dict:
    raw = path.read_text(encoding="utf-8", errors="replace")
    ext = path.suffix.lstrip(".").lower()
    tables = _extract_md_tables(raw) if ext == "md" else []
    images = _extract_md_images(raw, path.parent) if ext == "md" else []
    return {
        "path": str(path),
        "type": ext,
        "text": raw,
        "tables": tables,
        "inherited_images": images,
    }


# ---------------------------------------------------------------------------
# HTML parser: static body text, in source order
# ---------------------------------------------------------------------------


class _HTMLBodyText(HTMLParser):
    _SKIP = {"head", "title", "script", "style", "template", "noscript"}
    _HEAD_TAGS = _SKIP | {"base", "link", "meta"}
    _BLOCK = {
        "address", "article", "aside", "blockquote", "caption", "details", "div",
        "dl", "dt", "dd", "fieldset", "figcaption", "figure", "footer", "form",
        "h1", "h2", "h3", "h4", "h5", "h6", "header", "hgroup", "hr", "li",
        "main", "nav", "ol", "p", "pre", "section", "summary", "table", "tbody",
        "thead", "tfoot", "tr", "ul",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip: list[str] = []
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        # Both </head> and <body> may be omitted before body content.
        if self._skip == ["head"] and tag not in self._HEAD_TAGS:
            self._skip.clear()
        if tag in self._SKIP:
            self._skip.append(tag)
        elif not self._skip:
            if tag in self._BLOCK or tag == "br":
                self._parts.append("\n")
            elif tag in {"td", "th"}:
                self._parts.append("\t")

    def handle_endtag(self, tag: str) -> None:
        if self._skip:
            if tag == self._skip[-1]:
                self._skip.pop()
        elif tag in self._BLOCK:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip == ["head"] and data.strip():
            self._skip.clear()
        if not self._skip:
            self._parts.append(re.sub(r"\s+", " ", data))

    def text(self) -> str:
        # Join inline text before normalizing spacing. Inserting separators at
        # inline tags would split words and reorder the visible link text.
        lines = "".join(self._parts).split("\n")
        cleaned = ["\t".join(" ".join(cell.split()) for cell in line.strip().split("\t")) for line in lines]
        return "\n".join(line for line in cleaned if line.strip())


def parse_html(path: Path) -> dict:
    raw = path.read_bytes()
    parser = _HTMLBodyText()
    parser.feed(raw.decode("utf-8-sig", errors="replace"))
    parser.close()
    return {
        "path": str(path),
        "type": "html",
        "text": parser.text(),
        "tables": [],
        "inherited_images": [],
        "source_hash": hashlib.sha256(raw).hexdigest(),
        "extraction_method": "static_html_body_text",
        "extraction_limitations": (
            "UTF-8 static source text in document order. Script-rendered content, "
            "CSS layout and visibility, image content, and link destinations are not evaluated."
        ),
    }


# ---------------------------------------------------------------------------
# PDF parser: text + best-effort image extraction
# ---------------------------------------------------------------------------


def parse_pdf(path: Path, asset_root: Path | None = None) -> dict:
    from pypdf import PdfReader
    try:
        from pdf_figures import index_document
        return index_document(path, _asset_output_dir(path, asset_root))
    except (ImportError, RuntimeError, ValueError, OSError) as exc:
        index_warning = f'Figure index unavailable: {exc}'
    try:
        reader = PdfReader(str(path))
        pages = [p.extract_text() or "" for p in reader.pages]
    except PdfReadError as exc:
        raise ValueError(f"corrupted pdf: {exc}") from exc
    text = "\n".join(pages)

    # Best-effort image extraction. pypdf exposes page.images since 3.x;
    # if it fails or there are none, we silently skip.
    images: list[dict] = []
    try:
        out_dir = _asset_output_dir(path, asset_root)
        idx = 0
        for page_no, page in enumerate(reader.pages, start=1):
            try:
                page_images = list(page.images)
            except Exception:
                continue
            for img in page_images:
                try:
                    name = getattr(img, "name", None) or f"p{page_no}_i{idx}"
                    ext = Path(name).suffix or ".png"
                    out_dir.mkdir(parents=True, exist_ok=True)
                    out_path = out_dir / f"page{page_no:03d}_{idx:02d}{ext}"
                    with out_path.open("wb") as f:
                        f.write(img.data)
                    images.append({"path": str(out_path), "alt": f"pdf page {page_no}"})
                    idx += 1
                except Exception:
                    continue
    except Exception:
        pass  # image extraction is best-effort

    # Note: pypdf doesn't give structured tables — tables stay embedded in text.
    return {
        "path": str(path),
        "type": "pdf",
        "text": text,
        "pages": len(reader.pages),
        "tables": [],  # best-effort pdf table extraction out of scope (no pdfplumber)
        "inherited_images": images,
        "figure_index_warning": index_warning,
        "page_visuals": []
    }


# ---------------------------------------------------------------------------
# DOCX parser: text + tables (native) + embedded images
# ---------------------------------------------------------------------------


def parse_docx(path: Path, asset_root: Path | None = None) -> dict:
    from docx import Document
    try:
        doc = Document(str(path))
    except PackageNotFoundError as exc:
        raise ValueError(f"corrupted or invalid docx: {exc}") from exc

    # Text = paragraphs (keep order). Tables are separate channel now.
    paragraphs = [p.text for p in doc.paragraphs if p.text]
    text = "\n".join(paragraphs)

    # Tables: native structured extraction
    tables: list[list[list[str]]] = []
    for t in doc.tables:
        rows = [[cell.text for cell in row.cells] for row in t.rows]
        if rows:
            tables.append(rows)

    # Embedded images: iterate part.related_parts and save each `image/*` blob
    images: list[dict] = []
    try:
        out_dir = _asset_output_dir(path, asset_root)
        for idx, (_, rel) in enumerate(doc.part.related_parts.items()):
            content_type = getattr(rel, "content_type", "") or ""
            if not content_type.startswith("image/"):
                continue
            try:
                blob = rel.blob
                # guess extension from content_type
                ext = "." + content_type.split("/", 1)[1].split(";")[0].split("+")[0]
                if ext == ".jpeg":
                    ext = ".jpg"
                if ext not in {".png", ".jpg", ".gif", ".webp", ".bmp"}:
                    ext = ".png"
                out_dir.mkdir(parents=True, exist_ok=True)
                out_path = out_dir / f"image_{idx:02d}{ext}"
                with out_path.open("wb") as f:
                    f.write(blob)
                images.append({"path": str(out_path), "alt": f"docx image {idx}"})
            except Exception:
                continue
    except Exception:
        pass

    return {
        "path": str(path),
        "type": "docx",
        "text": text,
        "paragraphs": len(paragraphs),
        "tables": tables,
        "inherited_images": images,
    }


# ---------------------------------------------------------------------------
# Dispatch + main
# ---------------------------------------------------------------------------


def dispatch(path: Path, asset_root: Path | None = None) -> dict:
    ext = path.suffix.lower()
    if ext in (".md", ".txt"):
        return parse_md_or_txt(path)
    if ext in (".html", ".htm"):
        return parse_html(path)
    if ext == ".pdf":
        return parse_pdf(path, asset_root)
    if ext == ".docx":
        return parse_docx(path, asset_root)
    raise ValueError(f"unsupported type: {ext}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--files", nargs="+", required=True)
    parser.add_argument(
        "--output",
        type=str,
        default=None,
        help=(
            "Write the JSON result to this file instead of stdout. "
            "Parent directories are created if missing. Recommended when the "
            "caller is an agent that may not reliably handle shell redirection."
        ),
    )
    parser.add_argument(
        "--asset-dir",
        type=str,
        default=None,
        help=(
            "Directory for images extracted from PDF/DOCX files. When omitted, "
            "legacy behavior writes beside each source document."
        ),
    )
    args = parser.parse_args(argv)
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    asset_root = Path(args.asset_dir).expanduser().resolve() if args.asset_dir else None
    if asset_root is not None:
        asset_root.mkdir(parents=True, exist_ok=True)

    documents: list[dict] = []
    errors: list[dict] = []
    for raw in args.files:
        p = Path(raw).expanduser().resolve()
        if not p.exists():
            errors.append({"path": str(p), "error": "file not found"})
            continue
        if not p.is_file():
            errors.append({"path": str(p), "error": "not a regular file"})
            continue
        try:
            documents.append(dispatch(p, asset_root))
        except Exception as exc:  # noqa: BLE001
            errors.append({"path": str(p), "error": f"{type(exc).__name__}: {exc}"})

    # Annotate indices for cross-reference from digest / outline
    for di, d in enumerate(documents):
        d["doc_index"] = di
        for ti, _t in enumerate(d.get("tables") or []):
            pass  # kept as plain list for simplicity; consumers index by position
        for ii, img in enumerate(d.get("inherited_images") or []):
            img["image_index"] = ii
            img["doc_index"] = di

    payload = {"documents": documents, "errors": errors}
    if args.output:
        out_path = Path(args.output).expanduser().resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(payload, ensure_ascii=False),
            encoding="utf-8",
        )
        # Emit a short status line so the agent has something to echo.
        print(json.dumps({
            "status": "ok",
            "output": str(out_path),
            "documents": len(documents),
            "errors": len(errors),
        }, ensure_ascii=False))
    else:
        json.dump(payload, sys.stdout, ensure_ascii=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
