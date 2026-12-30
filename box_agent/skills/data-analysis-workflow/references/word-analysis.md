# Word Analysis Guide (`.docx` / `.doc`)

Full-document extraction for Word files, including body-order paragraphs + tables, XML highlight/shading checks, and embedded images.

## Step 0 — Load Document (`.docx` and optional `.doc`)

```python
import shutil
import subprocess
import os
import tempfile
from pathlib import Path
from docx import Document


def load_doc(path: str) -> Document:
    """Load .docx directly; convert legacy .doc via LibreOffice if available."""
    p = Path(path)
    if p.suffix.lower() == ".doc":
        soffice = shutil.which("soffice") or shutil.which("libreoffice")
        if not soffice:
            raise RuntimeError("Legacy .doc requires LibreOffice (soffice), which is not installed.")
        out_dir = Path(tempfile.mkdtemp(dir=os.environ["BOX_AGENT_SCRATCH_DIR"], prefix="doc_conv_"))
        subprocess.run(
            [soffice, "--headless", "--convert-to", "docx", "--outdir", str(out_dir), str(p)],
            check=True,
            capture_output=True,
            text=True,
        )
        p = out_dir / f"{p.stem}.docx"
    return Document(str(p))
```

---

## Method 1: Body-Order Full Text Extraction

Iterating `doc.paragraphs` alone skips tables; iterate `doc.element.body` to preserve reading order:

```python
from docx.table import Table
from docx.text.paragraph import Paragraph


def extract_full_text(doc_path: str) -> str:
    doc = load_doc(doc_path)
    lines = []
    for block in doc.element.body:
        tag = block.tag.split("}")[-1]
        if tag == "p":
            text = Paragraph(block, doc).text.strip()
            if text:
                lines.append(text)
        elif tag == "tbl":
            tbl = Table(block, doc)
            for row in tbl.rows:
                row_text = "\t".join(cell.text.strip() for cell in row.cells)
                if row_text.strip():
                    lines.append(row_text)
    return "\n".join(lines)
```

---

## Method 2: Structured Table Extraction

```python
import pandas as pd


def extract_all_tables(doc_path: str) -> list[tuple[int, pd.DataFrame]]:
    doc = load_doc(doc_path)
    tables = []
    for i, tbl in enumerate(doc.tables):
        rows = [[cell.text.strip() for cell in row.cells] for row in tbl.rows]
        if not rows:
            continue
        df = pd.DataFrame(rows[1:], columns=rows[0]) if len(rows) > 1 else pd.DataFrame(rows)
        print(f"Table {i}: {df.shape}")
        print(df.head(3))
        tables.append((i, df))
    return tables
```

---

## Method 3: Format-Aware XML Inspection (Highlights, Shading, Font Sizes)

Use XML-level inspection for questions about highlighted text, shaded table cells, or font sizes:

```python
from docx.oxml.ns import qn


def get_paragraph_highlight(para) -> str | None:
    for run in para.runs:
        rPr = run._r.find(qn("w:rPr"))
        if rPr is not None:
            hl = rPr.find(qn("w:highlight"))
            if hl is not None:
                return hl.get(qn("w:val"))
    return None


def get_table_cell_shading(cell) -> str | None:
    tcPr = cell._tc.find(qn("w:tcPr"))
    if tcPr is not None:
        shd = tcPr.find(qn("w:shd"))
        if shd is not None:
            return shd.get(qn("w:fill"))
    return None


def check_font_sizes(doc_path: str) -> list[dict]:
    doc = load_doc(doc_path)
    issues = []
    for i, para in enumerate(doc.paragraphs):
        for run in para.runs:
            size = run.font.size or (run.style.font.size if run.style else None)
            issues.append({"para": i, "text": run.text[:30], "size_pt": size.pt if size else None})
    return issues
```

---

## Method 4: Embedded Images (via `inspect_images`)

Extract images from `word/media/` into a temp folder (converting `.gif`/`.bmp` to `.png` via Pillow) and inspect them with native **`inspect_images(image_paths=[...], question=...)`**:

```python
import os
import tempfile
import zipfile
from pathlib import Path
from PIL import Image


def extract_docx_images_for_inspection(doc_path: str) -> list[str]:
    out_dir = Path(tempfile.mkdtemp(dir=os.environ["BOX_AGENT_SCRATCH_DIR"], prefix="docx_imgs_"))
    saved = []
    with zipfile.ZipFile(doc_path, "r") as zf:
        for name in sorted(zf.namelist()):
            if not name.startswith("word/media/"):
                continue
            ext = Path(name).suffix.lower()
            if ext not in {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}:
                continue
            raw_path = out_dir / Path(name).name
            raw_path.write_bytes(zf.read(name))
            if ext in {".gif", ".bmp"}:
                png_path = raw_path.with_suffix(".png")
                with Image.open(raw_path) as im:
                    im.convert("RGB").save(png_path, format="PNG")
                saved.append(str(png_path))
            else:
                saved.append(str(raw_path))
    return saved
```

---

## Pitfalls

| Pitfall | Fix |
|---|---|
| Only reading `doc.paragraphs` | Iterate `doc.element.body` to include tables in order |
| Highlighted/shaded cells missed | Inspect `w:highlight` and `w:shd` (`w:fill`) |
| `run.font.size` is `None` | Fall back to `run.style.font.size` |
| Multi-file directory | Process every `.docx`/`.doc` and aggregate |
