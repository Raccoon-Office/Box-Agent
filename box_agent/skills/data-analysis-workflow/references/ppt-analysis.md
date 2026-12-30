# PPT Analysis Guide (`.pptx` / `.ppt`)

Full-deck extraction for slides, tables, embedded chart series, and image-only slides.

## Step 0 — Load Presentation (`.pptx` and optional `.ppt`)

For legacy `.ppt`, prefer an already available structured parser or an authorized
LibreOffice conversion. The conversion below is only for an available, permitted
converter. If the user denies `soffice`/LibreOffice, stop that conversion: do not
retry another executable path, alias, wrapper or subprocess to bypass the denial.

```python
import shutil
import subprocess
import os
import tempfile
from pathlib import Path
from pptx import Presentation


def load_pptx(path: str) -> tuple[Presentation, str]:
    """Load .pptx directly; convert legacy .ppt via LibreOffice if available."""
    p = Path(path)
    if p.suffix.lower() == ".ppt":
        soffice = shutil.which("soffice") or shutil.which("libreoffice")
        if not soffice:
            raise RuntimeError("Legacy .ppt requires LibreOffice (soffice), which is not installed.")
        out_dir = Path(tempfile.mkdtemp(dir=os.environ["BOX_AGENT_SCRATCH_DIR"], prefix="ppt_conv_"))
        subprocess.run(
            [soffice, "--headless", "--convert-to", "pptx", "--outdir", str(out_dir), str(p)],
            check=True,
            capture_output=True,
            text=True,
        )
        p = out_dir / f"{p.stem}.pptx"
    return Presentation(str(p)), str(p)
```

### When legacy conversion is unavailable or denied

Use an already available structured parser if it can read the document within the
current permissions. Do not install a dependency merely for this fallback. When
only text clues are needed, run the standard-library helper below. On POSIX, use
the managed Python interpreter exposed as `$BOX_AGENT_PYTHON`. Before executing,
replace `<Skill Root Directory>` with the exact absolute directory returned by
`get_skill(skill_name="data-analysis-workflow")` and replace the input placeholder
with the absolute attachment path. Do not execute these placeholders literally or
assume the current working directory is the Skill directory.

```bash
"$BOX_AGENT_PYTHON" "<Skill Root Directory>/scripts/extract_binary_strings.py" "<absolute input.ppt path>"
```

This is a read-only **candidate recovery** step, not a PowerPoint parser. It scans
ASCII and UTF-16LE at both byte alignments, deduplicates text, and returns encoding
and zero-based byte offsets. Defaults bound the input prefix to 4 MiB, output to
2,000 candidates and 32,768 text characters. The complete ASCII-escaped JSON,
including metadata and the final newline, is also capped at 40,000 characters so
the tool can return parseable JSON within the Bash result limit. `input_truncated`,
`output_truncated` and `truncated` disclose limits. A candidate cut by either
output budget also has `truncated: true`; if metadata alone exceeds the budget,
the helper returns an explicit error instead. Missing text in a bounded scan does
not prove it is absent.

Do not use GNU `strings` encoding flags (`-el`, `-e l`, `--encoding`) on macOS;
the system `strings` does not support them. Do not substitute plain `strings`
and claim it covers Unicode text. The Python helper requires no `strings`,
LibreOffice, `olefile`, or package installation.

Candidates can include metadata, master placeholders, stale edits and binary
noise. **Neither candidate order nor byte offsets establish slide order or the
first slide.** A recovered marker is only a text clue. To claim a homepage/first-
slide marker, obtain slide structure from a working parser or view the slide with
an authorized renderer. If neither is available, report that the marker was found
in binary candidates and that its first-slide position remains unverified. Do not
feed this candidate list into `Presentation(...)` or the structured methods below.

---

## Method 1: Full Text Extraction (All Slides)

Sort shapes by `(top, left)` so multi-column or overlapping text boxes stay in reading order, and flag slides with no extractable text (`needs_visual=True`):

```python
from pptx.enum.shapes import MSO_SHAPE_TYPE


def extract_all_slides_text(pptx_path: str) -> list[dict]:
    prs, _ = load_pptx(pptx_path)
    slides_data = []
    for slide_num, slide in enumerate(prs.slides, start=1):
        texts = []
        shapes = sorted(slide.shapes, key=lambda s: (getattr(s, "top", 0) or 0, getattr(s, "left", 0) or 0))
        for shape in shapes:
            if shape.has_text_frame:
                for para in shape.text_frame.paragraphs:
                    t = para.text.strip()
                    if t:
                        texts.append(t)
            if shape.has_table:
                for row in shape.table.rows:
                    row_text = "\t".join(cell.text.strip() for cell in row.cells)
                    if row_text.strip():
                        texts.append(row_text)
            if shape.shape_type == MSO_SHAPE_TYPE.CHART:
                try:
                    if shape.chart.has_title:
                        texts.append(f"[Chart: {shape.chart.chart_title.text_frame.text}]")
                except Exception:
                    pass
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                texts.append(f"[Notes: {notes}]")
        slides_data.append({
            "slide": slide_num,
            "text": "\n".join(texts),
            "needs_visual": not bool(texts),
        })
    print(f"Total slides: {len(slides_data)}, image-only: {sum(1 for s in slides_data if s['needs_visual'])}")
    return slides_data
```

---

## Method 2: Structured Table & Chart Series Extraction

```python
import pandas as pd


def extract_pptx_tables(pptx_path: str) -> list[dict]:
    prs, _ = load_pptx(pptx_path)
    all_tables = []
    for slide_num, slide in enumerate(prs.slides, start=1):
        for shape in slide.shapes:
            if not shape.has_table:
                continue
            rows = [[cell.text.strip() for cell in row.cells] for row in shape.table.rows]
            if not rows:
                continue
            df = pd.DataFrame(rows[1:], columns=rows[0]) if len(rows) > 1 else pd.DataFrame(rows)
            print(f"Slide {slide_num}: table {df.shape}")
            print(df.head(3))
            all_tables.append({"slide": slide_num, "df": df})
    return all_tables


def extract_chart_data(pptx_path: str) -> list[dict]:
    prs, _ = load_pptx(pptx_path)
    charts = []
    for slide_num, slide in enumerate(prs.slides, start=1):
        for shape in slide.shapes:
            if shape.shape_type != MSO_SHAPE_TYPE.CHART:
                continue
            try:
                chart = shape.chart
                title = chart.chart_title.text_frame.text if chart.has_title else f"Chart_S{slide_num}"
                for plot in chart.plots:
                    categories = [str(c) for c in plot.categories] if getattr(plot, "categories", None) is not None else []
                    for series in plot.series:
                        charts.append({
                            "slide": slide_num,
                            "chart_title": title,
                            "series": getattr(series, "name", ""),
                            "categories": categories,
                            "values": list(series.values),
                        })
            except Exception as exc:
                print(f"Slide {slide_num}: chart extraction failed ({exc}) — fall back to inspect_images")
    return charts
```

---

## Method 3: Image-Only Slides & Picture Shapes (via `inspect_images`)

1. If `soffice` is installed, convert `.pptx` → `.pdf` in a temp dir and render `needs_visual` slides via `fitz`; otherwise extract `MSO_SHAPE_TYPE.PICTURE` blobs directly to temp files:

```python
import shutil
import subprocess
import os
import tempfile
from pathlib import Path
from pptx.enum.shapes import MSO_SHAPE_TYPE


def extract_slide_images_for_inspection(pptx_path: str, slide_numbers: list[int] | None = None) -> list[str]:
    """Render target slides via LibreOffice+fitz when available, else extract picture shapes."""
    out_dir = Path(tempfile.mkdtemp(dir=os.environ["BOX_AGENT_SCRATCH_DIR"], prefix="ppt_imgs_"))
    soffice = shutil.which("soffice") or shutil.which("libreoffice")
    if soffice:
        import pymupdf

        subprocess.run(
            [soffice, "--headless", "--convert-to", "pdf", "--outdir", str(out_dir), pptx_path],
            check=True,
            capture_output=True,
            text=True,
        )
        pdf_path = out_dir / f"{Path(pptx_path).stem}.pdf"
        doc = pymupdf.open(str(pdf_path))
        saved = []
        try:
            targets = slide_numbers if slide_numbers else list(range(1, len(doc) + 1))
            mat = pymupdf.Matrix(150 / 72, 150 / 72)
            for s_num in targets:
                if 1 <= s_num <= len(doc):
                    img_path = out_dir / f"slide_{s_num}.png"
                    doc[s_num - 1].get_pixmap(matrix=mat).save(str(img_path))
                    saved.append(str(img_path))
        finally:
            doc.close()
        return saved

    prs, _ = load_pptx(pptx_path)
    saved = []
    target_set = set(slide_numbers) if slide_numbers else None
    for s_num, slide in enumerate(prs.slides, start=1):
        if target_set and s_num not in target_set:
            continue
        for idx, shape in enumerate(slide.shapes):
            if shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
                ext = shape.image.ext.lower()
                if ext not in {"png", "jpg", "jpeg", "webp"}:
                    continue
                img_path = out_dir / f"slide_{s_num}_pic_{idx}.{ext}"
                img_path.write_bytes(shape.image.blob)
                saved.append(str(img_path))
    return saved
```

2. Call native **`inspect_images(image_paths=[...], question=...)`** on the returned paths using the prompt templates in `references/image-data-extraction.md`.

---

## Pitfalls

| Pitfall | Fix |
|---|---|
| Skipping slides with empty text | Flag `needs_visual=True` and inspect with `inspect_images` |
| Garbled reading order across text boxes | Sort `slide.shapes` by `(top, left)` |
| Embedded chart raises error | Catch and inspect the rendered slide/chart with `inspect_images` |
| Table columns misread | Print headers + first 3 rows before computing |
