# PDF Analysis Guide

End-to-end workflow for text, table, scanned, and hybrid PDFs.

## Step 0 — Detect PDF Type (Text vs Scanned)

Always check whether pages contain extractable text before choosing a parser:

```python
import pymupdf


def detect_pdf_type(pdf_path: str, sample_pages: int = 3) -> str:
    """Return 'text' if extractable text exists, otherwise 'scanned'."""
    doc = pymupdf.open(pdf_path)
    try:
        pages_checked = min(sample_pages, len(doc))
        total_chars = sum(len(doc[i].get_text("text").strip()) for i in range(pages_checked))
    finally:
        doc.close()
    avg_chars = total_chars / max(pages_checked, 1)
    pdf_type = "text" if avg_chars > 50 else "scanned"
    print(f"PDF type: {pdf_type} (avg {avg_chars:.0f} chars/page over {pages_checked} pages)")
    return pdf_type
```

---

## Method 1: Full Text Extraction (All Pages)

```python
import pymupdf


def extract_text_pdf(pdf_path: str) -> list[dict]:
    """Extract text from every page; flag pages with empty text for visual inspection."""
    doc = pymupdf.open(pdf_path)
    pages = []
    try:
        for i, page in enumerate(doc):
            text = page.get_text("text").strip()
            pages.append({"page": i + 1, "text": text, "needs_visual": not bool(text)})
    finally:
        doc.close()
    return pages
```

---

## Method 2: Structured Table Extraction (`pdfplumber`)

Use pandas 2/3-compatible column-wise `.map()` (never the deprecated `applymap` method):

```python
import pandas as pd
import pdfplumber


def extract_tables_pdf(pdf_path: str) -> list[dict]:
    """Extract all tables from every page as DataFrames."""
    results = []
    with pdfplumber.open(pdf_path) as pdf:
        for i, page in enumerate(pdf.pages):
            for j, tbl in enumerate(page.extract_tables() or []):
                if not tbl or len(tbl) < 2:
                    continue
                df = pd.DataFrame(tbl[1:], columns=tbl[0])
                df = df.apply(lambda col: col.map(lambda x: x.strip() if isinstance(x, str) else x))
                df = df.dropna(how="all").reset_index(drop=True)
                print(f"Page {i + 1}, Table {j}: {df.shape}")
                print(df.head(3))
                results.append({"page": i + 1, "table_idx": j, "df": df})
    return results
```

---

## Method 3: Scanned / Hybrid Pages & Embedded Charts (via `inspect_images`)

1. Render pages with `needs_visual=True` (or extract embedded images) into a temporary directory under `$BOX_AGENT_SCRATCH_DIR`:

```python
import os
import tempfile
from pathlib import Path
import pymupdf


def render_pdf_pages_for_inspection(pdf_path: str, page_numbers: list[int] | None = None, dpi: int = 150) -> list[str]:
    """Render selected 1-based PDF pages to temporary PNGs for inspect_images."""
    out_dir = Path(tempfile.mkdtemp(dir=os.environ["BOX_AGENT_SCRATCH_DIR"], prefix="pdf_pages_"))
    doc = pymupdf.open(pdf_path)
    image_paths = []
    try:
        targets = page_numbers if page_numbers else list(range(1, len(doc) + 1))
        mat = pymupdf.Matrix(dpi / 72, dpi / 72)
        for pno in targets:
            pix = doc[pno - 1].get_pixmap(matrix=mat)
            img_path = out_dir / f"page_{pno}.png"
            pix.save(str(img_path))
            image_paths.append(str(img_path))
    finally:
        doc.close()
    return image_paths


def extract_pdf_embedded_images(pdf_path: str, min_width: int = 100, min_height: int = 100) -> list[str]:
    """Extract embedded images/charts from PDF to temporary PNGs for inspect_images."""
    out_dir = Path(tempfile.mkdtemp(dir=os.environ["BOX_AGENT_SCRATCH_DIR"], prefix="pdf_imgs_"))
    doc = pymupdf.open(pdf_path)
    saved = []
    try:
        for page_idx, page in enumerate(doc):
            for img_idx, img_info in enumerate(page.get_images(full=True)):
                xref = img_info[0]
                pix = pymupdf.Pixmap(doc, xref)
                if pix.width < min_width or pix.height < min_height:
                    continue
                if pix.n - pix.alpha > 3:
                    pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
                out_path = out_dir / f"p{page_idx + 1}_img{img_idx + 1}.png"
                pix.save(str(out_path))
                saved.append(str(out_path))
    finally:
        doc.close()
    return saved
```

2. Pass the returned PNG paths in batches to native **`inspect_images(image_paths=[...], question=...)`** using the prompt templates in `references/image-data-extraction.md`.

---

## Pitfalls

| Pitfall | Fix |
|---|---|
| `pdfplumber` returns empty on scanned PDF | Run `detect_pdf_type()` first; render & call `inspect_images` |
| Only reading `page[0]` | Always iterate all pages and all files in a directory |
| Shifted table columns | Print headers + first 3 rows before computing |
| Unit mismatch (e.g., `千港元` vs `港元`, absolute vs `%`) | Keep original unit alongside extracted numbers |
