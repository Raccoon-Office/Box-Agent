"""Exercise project build and actual PPTX-to-JPEG preview with the installed Skill."""

import argparse
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from xml.sax.saxutils import quoteattr

from PIL import Image, ImageChops, ImageStat
from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas


def verify_figure(image: Image.Image, reference: Image.Image, location: str) -> None:
    """Compare both regions separately so a red rectangle cannot hide a cropped caption."""
    size = reference.size
    difference = ImageChops.difference(image.convert("RGB").resize(size, Image.Resampling.LANCZOS), reference)
    for label, band in (("figure", (0, 0, size[0], size[1] * 2 // 3)),
                        ("caption", (0, size[1] * 2 // 3, size[0], size[1]))):
        # Allow normal JPEG and rasterizer interpolation on this 8-bit test image.
        if max(ImageStat.Stat(difference.crop(band)).mean) > 12:
            raise ValueError(f"{location}: the {label} differs from the PDF selection")


def verify(runtime: Path, expected_version: str, skill_python: Path, evidence_dir: Path | None = None) -> None:
    runtime = runtime.resolve()
    # Keep the venv path: resolving its executable symlink would select the base Python.
    skill_python = skill_python.absolute()
    version = (runtime / "VERSION").read_text(encoding="utf-8").strip()
    if version != expected_version:
        raise ValueError(f"Expected installed runtime {expected_version}, found {version}")
    skills = runtime / "skills/presentation-design/skills"
    entry = skills / "sn-ppt-design-entry/scripts"
    cli = skills / "sn-ppt-dsl/scripts/dsl.py"
    with tempfile.TemporaryDirectory(prefix="ppt-design-export-") as folder:
        deck = Path(folder) / "带图项目 & preview"
        assets = deck / "assets"
        assets.mkdir(parents=True)
        env = {**os.environ, "PYTHONNOUSERSITE": "1", "NODE_PATH": "", "npm_config_offline": "true"}
        for name in ("PYTHONPATH", "PYTHONHOME"):
            env.pop(name, None)

        def run(script: Path, *args: str | Path) -> str:
            return subprocess.run([skill_python, script, *args], check=True, cwd=deck, env=env,
                                  stdout=subprocess.PIPE, encoding="utf-8", timeout=240).stdout

        pdf = deck / "source.pdf"
        canvas = Canvas(str(pdf), pagesize=(160, 120))
        canvas.drawImage(ImageReader(Image.new("RGB", (60, 40), "red")), 10, 66, 60, 40)
        canvas.setFont("Helvetica", 10)
        canvas.drawString(10, 55, "Figure 1")
        canvas.save()
        materials = deck / "materials.json"
        run(entry / "parse_user_docs.py", "--files", pdf, "--asset-dir", assets, "--output", materials)
        parsed = json.loads(materials.read_text(encoding="utf-8"))
        if parsed["errors"]:
            raise ValueError(f"PDF parsing failed: {parsed['errors']}")
        document, = parsed["documents"]
        if not document.get("figure_index"):
            raise ValueError(f"No figure index under {skill_python}: {document.get('figure_index_warning')}")
        index = Path(document["figure_index"])
        detail = json.loads((index.parent / "p001.json").read_text(encoding="utf-8"))
        figure, = detail["figures"]
        caption, = detail["text"]
        if caption["text"] != "Figure 1" or caption["id"] not in figure["nearby_text"]:
            raise ValueError("The PDF index did not associate the image with its caption")
        run(entry / "pdf_figures.py", "region", "--index", index, "--page", "1",
            "--ids", figure["id"], caption["id"], "--out", assets / "picture.png")
        with Image.open(assets / "picture.png") as selected:
            reference = selected.convert("RGB")
        width, height = reference.size
        if reference.getpixel((width // 2, height // 3)) != (255, 0, 0):
            raise ValueError("The indexed PDF selection lost its red figure")
        if reference.crop((0, height * 2 // 3, width, height)).convert("L").getextrema()[0] >= 50:
            raise ValueError("The indexed PDF selection lost its black caption")
        (assets / "sources.json").write_text(
            '[{"file":"picture.png","role":"diagram","origin":"user_provided"}]', encoding="utf-8"
        )
        asset_view, = json.loads(run(cli.with_name("review_image.py"), deck, assets / "picture.png"))
        with Image.open(asset_view["inspect"]) as view:
            if view.format != "JPEG":
                raise ValueError("The installed Skill did not create a JPEG for the source image")
            view.verify()

        sources = deck / "slides"
        sources.mkdir()
        for page, image_path in enumerate((str(assets / "picture.png"), "../assets/picture.png"), 1):
            (sources / f"slide_{page:02}.xml").write_text(
                '<slide xmlns="https://www.larkoffice.com/sml/2.0"><data>'
                f'<img src={quoteattr(image_path)} topLeftX="80" topLeftY="80" width="{width}" height="{height}"/>'
                '</data></slide>', encoding="utf-8"
            )
        output = deck / "presentation.pptx"
        run(cli, "build", deck)
        archived = json.loads(run(cli, "page-source", output, "--pages", "1", "2"))
        for page in (1, 2):
            if Path(archived["pages"][str(page)]).read_bytes() != (sources / f"slide_{page:02}.xml").read_bytes():
                raise ValueError(f"Page {page}: the archived XML differs from the source")
        presentation = Presentation(output)
        slides = presentation.slides
        if len(slides) != 2:
            raise ValueError(f"Expected two slides, exported {len(slides)}")
        preview = json.loads(run(cli, "preview", output))["preview"]
        if preview["source_sha256"] != sha256(output.read_bytes()).hexdigest():
            raise ValueError("The preview points to a different PPTX")
        pages = preview["pages_to_inspect"]
        if [page["page"] for page in pages] != [1, 2]:
            raise ValueError("The author did not receive both final pages for review")
        for slide, page in zip(slides, pages, strict=True):
            picture, = [shape for shape in slide.shapes if shape.shape_type == MSO_SHAPE_TYPE.PICTURE]
            with Image.open(BytesIO(picture.image.blob)) as image:
                verify_figure(image, reference, f"PPTX page {page['page']}")
            view = Path(page["inspect"])
            with Image.open(view) as image:
                if image.format != "JPEG":
                    raise ValueError(f"Expected a rendered JPEG: {view}")
                sx = image.width / presentation.slide_width
                sy = image.height / presentation.slide_height
                box = (round(picture.left * sx), round(picture.top * sy),
                       round((picture.left + picture.width) * sx), round((picture.top + picture.height) * sy))
                verify_figure(image.crop(box), reference, view.name)
        if evidence_dir is not None:
            evidence_dir.mkdir(parents=True, exist_ok=True)
            for artifact in (output, pdf, assets / "picture.png"):
                shutil.copy2(artifact, evidence_dir / artifact.name)
            shutil.copytree(preview["directory"], evidence_dir / "preview", dirs_exist_ok=True)
        # A Windows user can move the project as soon as preview returns.
        deck.rename(deck.with_name("completed project"))
    print(f"Verified {version}: installed Skill archived both XMLs, exported the indexed PDF figure "
          "with its caption, rendered both PPTX pages as JPEG and released the project directory.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runtime", type=Path)
    parser.add_argument("expected_version")
    parser.add_argument("--skill-python", type=Path, help="Client-managed interpreter for a slim runtime")
    parser.add_argument("--evidence-dir", type=Path, help="Keep the source figure, PPTX and its verified preview")
    args = parser.parse_args()
    bundled = args.runtime / "runtime/python/python.exe"
    skill_python = args.skill_python or (bundled if bundled.is_file() else os.getenv("BOX_AGENT_PYTHON"))
    if not skill_python:
        parser.error("Supply the installed Skill's interpreter with --skill-python or BOX_AGENT_PYTHON")
    verify(args.runtime, args.expected_version, Path(skill_python), args.evidence_dir)
