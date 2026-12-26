"""PDF page and SVG rasterizers in built-in skills work with the managed Python packages."""
import importlib.util
import sys
import types
from pathlib import Path

import pytest

pymupdf = pytest.importorskip("pymupdf")
from PIL import Image  # noqa: E402

from tests.skill_bundles import requires_bundle

SKILLS = Path(__file__).resolve().parents[1] / "box_agent" / "skills"
CONVERT = SKILLS / "document-skills" / "pdf" / "scripts" / "convert_pdf_to_images.py"
STAGE = SKILLS / "presentation-suite" / "skills" / "sn-ppt-standard" / "scripts" / "stage_materials.py"


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_pdf(path, *, crop=None, pages=2):
    document = pymupdf.open()
    for index in range(pages):
        page = document.new_page(width=612, height=792)
        page.draw_rect(pymupdf.Rect(0, 0, 40, 40), color=(1, 0, 0), fill=(1, 0, 0))
        page.insert_text((300, 400), f"page {index + 1}")
        if crop:
            page.set_cropbox(pymupdf.Rect(*crop))
    document.save(path)
    document.close()


def without_modules(monkeypatch, *names):
    for name in names:
        monkeypatch.setitem(sys.modules, name, None)


def test_pdf_pages_are_saved_as_numbered_pngs_within_the_size_cap(tmp_path):
    convert = load(CONVERT, "convert_pdf_to_images_numbered")
    write_pdf(tmp_path / "in.pdf")
    out = tmp_path / "pages"
    out.mkdir()

    convert.convert(str(tmp_path / "in.pdf"), str(out))

    assert sorted(p.name for p in out.iterdir()) == ["page_1.png", "page_2.png"]
    with Image.open(out / "page_1.png") as image:
        # 612x792pt at 200 DPI is 1700x2200px, scaled to the 1000px cap.
        assert image.size == (772, 1000)


def test_pdf_render_keeps_the_mediabox_when_the_cropbox_is_smaller(tmp_path):
    convert = load(CONVERT, "convert_pdf_to_images_mediabox")
    write_pdf(tmp_path / "in.pdf", crop=(100, 100, 400, 500), pages=1)
    out = tmp_path / "pages"
    out.mkdir()

    convert.convert(str(tmp_path / "in.pdf"), str(out))

    with Image.open(out / "page_1.png") as image:
        # Same size as the uncropped page: form coordinates map to the MediaBox.
        assert image.size == (772, 1000)
        # The red square at the MediaBox's top-left corner is rendered.
        red, green, blue = image.convert("RGB").getpixel((10, 10))
        assert red > 200 and green < 60 and blue < 60
    with pymupdf.open(tmp_path / "in.pdf") as document:
        assert document[0].cropbox == pymupdf.Rect(100, 100, 400, 500)


def test_pdf_falls_back_to_pdf2image_without_pymupdf(tmp_path, monkeypatch):
    calls = []

    def convert_from_path(path, dpi):
        calls.append((path, dpi))
        return [Image.new("RGB", (1700, 2200), "white")]

    without_modules(monkeypatch, "pymupdf", "fitz")
    monkeypatch.setitem(sys.modules, "pdf2image", types.SimpleNamespace(convert_from_path=convert_from_path))
    convert = load(CONVERT, "convert_pdf_to_images_fallback")

    convert.convert("in.pdf", str(tmp_path))

    assert calls == [("in.pdf", 200)]
    with Image.open(tmp_path / "page_1.png") as image:
        assert image.size == (772, 1000)


def write_svg(path):
    path.write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" width="120" height="80">'
        '<rect x="10" y="10" width="100" height="60" fill="#cc3333"/></svg>'
    )


@requires_bundle("presentation-suite")
def test_svg_is_rasterized_with_transparency_when_cairosvg_is_unavailable(tmp_path, monkeypatch):
    without_modules(monkeypatch, "cairosvg")
    stage = load(STAGE, "stage_materials_svg")
    write_svg(tmp_path / "logo.svg")

    frames, error = stage._normalize_visual_attachment(str(tmp_path / "logo.svg"), str(tmp_path / "frames"))

    assert error == ""
    assert [Path(frame).name for frame in frames] == ["frame_001.png"]
    with Image.open(frames[0]) as image:
        assert image.mode == "RGBA"
        assert image.getpixel((image.width // 2, image.height // 2))[3] == 255
        assert image.getpixel((1, 1))[3] == 0


@requires_bundle("presentation-suite")
def test_svg_failure_reports_both_rasterizers(tmp_path, monkeypatch):
    without_modules(monkeypatch, "cairosvg", "pymupdf", "fitz")
    stage = load(STAGE, "stage_materials_svg_failure")
    write_svg(tmp_path / "logo.svg")

    frames, error = stage._normalize_visual_attachment(str(tmp_path / "logo.svg"), str(tmp_path / "frames"))

    assert frames == []
    assert error.startswith("SVG rasterizer unavailable:")
    assert "cairosvg" in error and "PyMuPDF" in error
