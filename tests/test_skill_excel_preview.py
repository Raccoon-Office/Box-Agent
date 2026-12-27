"""The built-in preview works on disposable copies and never publishes its source PDF."""

import json
import os
import runpy
import shutil
import subprocess
import sys
from pathlib import Path

import openpyxl
import pymupdf as fitz
import pytest
from openpyxl.chart import BarChart, Reference

from box_agent.tools.skill_loader import SkillLoader

SKILLS = Path(__file__).resolve().parents[1] / "box_agent" / "skills"
ROOT = SKILLS / "data-analysis-workflow"
SCRIPT = ROOT / "scripts" / "preview_excel.py"


def test_optional_preview_is_a_resource_of_the_existing_skill():
    loader = SkillLoader(SKILLS)
    loader.discover_skills()
    skill = loader.get_skill("data-analysis-workflow")
    assert str(SCRIPT) in skill.content
    assert str(ROOT / "references/preview.md") in skill.content
    assert loader.get_trusted_skill_resource("xlsx", "scripts/preview_excel.py") == SCRIPT


def test_tiles_cover_long_sheets_and_expand_for_crossing_drawings():
    mod = runpy.run_path(str(SCRIPT))
    regions = mod["_regions"]
    size = mod["TILE"]
    page = fitz.Rect(0, 0, 2 * size, 10 * size)
    chart = fitz.Rect(size - 100, 300, size + 100, 600)
    clips, count = regions(page, [chart], None, None)
    assert count == 20 and len(clips) == mod["MAX_IMAGES"]
    assert clips[0] == ("overview", page)
    assert clips[1][1].contains(chart) and clips[-1][0] == "tile-20"
    assert regions(page, [chart], None, 2)[0][0][1].contains(chart)
    assert regions(page, [chart], 1, None)[0][0] == ("figure-1", chart)
    for args in [(0, None), (2, None), (None, 21)]:
        with pytest.raises(ValueError):
            regions(page, [chart], *args)


def _book(tmp_path):
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "汇总"
    sheet.append(["name", "price"])
    sheet.append(["parts", 129])
    chart = BarChart()
    chart.add_data(Reference(sheet, min_col=2, min_row=1, max_row=2), titles_from_data=True)
    sheet.add_chart(chart, "F2")
    sheet.print_area = "A1:B2"
    book.create_sheet("hidden").sheet_state = "hidden"
    path = tmp_path / "input sheet.xlsx"
    book.save(path)
    return path


def test_unavailable_renderer_or_hidden_sheet_leaves_the_source_alone(tmp_path, monkeypatch):
    path = _book(tmp_path)
    original = path.read_bytes()
    dest = tmp_path / "previews"
    monkeypatch.setenv("PATH", "")
    monkeypatch.delenv("BOX_AGENT_SOFFICE", raising=False)
    for sheet, reason in [("汇总", "LibreOffice"), ("hidden", "hidden"), ("missing", "not found")]:
        result = subprocess.run(
            [sys.executable, str(SCRIPT), str(path), "--sheet", sheet, "--output-dir", str(dest)],
            cwd=tmp_path, capture_output=True, text=True, timeout=20,
        )
        assert result.returncode == 1
        data = json.loads(result.stdout)
        assert data["status"] == "preview_unavailable" and reason in data["reason"]
    assert path.read_bytes() == original and not dest.exists()


def test_real_whole_sheet_export_includes_chart_outside_print_area(tmp_path):
    if not any(shutil.which(name) for name in [os.getenv("BOX_AGENT_SOFFICE", ""), "soffice", "libreoffice"]):
        pytest.skip("LibreOffice unavailable")
    path = _book(tmp_path)
    original = path.read_bytes()
    dest = tmp_path / "images"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(path), "--sheet", "汇总", "--output-dir", str(dest), "--figure", "1"],
        cwd=tmp_path, capture_output=True, text=True, timeout=60, check=True,
    )
    data = json.loads(result.stdout)
    assert data["figures"] == 1 and not data["clipping_risk"]
    image = Path(data["images"][0])
    assert image.name == "figure-1.png" and image.is_relative_to(dest.resolve())
    pix = fitz.Pixmap(str(image))
    assert pix.width > 300 and pix.height > 100 and not pix.is_unicolor
    assert path.read_bytes() == original
    assert [f for f in dest.rglob("*") if f.is_file()] == [image]


def test_preview_declines_linked_data_without_starting_office(tmp_path):
    path = _book(tmp_path)
    book = openpyxl.load_workbook(path)
    book.active["F1"] = '=WEBSERVICE("https://invalid.example")'
    book.save(path)
    original = path.read_bytes()
    dest = tmp_path / "preview"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), str(path), "--sheet", "汇总", "--output-dir", str(dest)],
        cwd=tmp_path, capture_output=True, text=True, timeout=20,
    )
    assert result.returncode == 1
    assert "external or active content" in json.loads(result.stdout)["reason"]
    assert path.read_bytes() == original and not dest.exists()
