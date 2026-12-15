"""Keep text failures inspectable without weakening publication checks."""

from pathlib import Path
import io
import json
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from render_scratch import fontconfig_env
from review import _manifest, file_hash
from text_verification import compare_rendered_pages, extract_pdf_pages, numeric_tokens, pdf_text_extractor
import verify


@pytest.mark.skipif(shutil.which("fc-list") is None, reason="requires Fontconfig")
def test_renderer_finds_bundled_fonts_from_an_empty_workdir(tmp_path):
    with fontconfig_env() as env:
        result = subprocess.run(["fc-list", "--format", "%{file}\n"], env=env, cwd=tmp_path,
                                check=True, capture_output=True, text=True)
    fonts = ROOT.parents[3] / "assets" / "fonts"
    assert {str(fonts / name) for name in ("cjk/NotoSansCJKsc-Regular.otf", "cjk/NotoSansCJKsc-Bold.otf",
                                           "NotoSansSC.ttf", "canvas/ArsenalSC-Regular.ttf")} <= set(result.stdout.splitlines())
    assert not Path(env["FONTCONFIG_FILE"]).exists()


def test_detached_skill_gets_project_and_runtime_fonts_from_host(tmp_path, monkeypatch):
    assets = tmp_path / "runtime/assets"
    assets.mkdir(parents=True)
    helper = shutil.copy(ROOT.parents[3] / "assets/project_fonts.py", assets)
    (assets / "fonts").mkdir()
    project = tmp_path / "work"
    directory = project / "指定字体"
    directory.mkdir(parents=True)
    shutil.copy(ROOT.parents[3] / "assets/fonts/NotoSerifSC.ttf", directory)
    (project / "materials").mkdir()
    (project / "materials/font-config.json").write_text(json.dumps({"font_dir": "指定字体"}))
    monkeypatch.setenv("BOX_AGENT_WORKSPACE_DIR", str(project))
    monkeypatch.setenv("BOX_AGENT_PROJECT_FONTS", str(helper))
    with fontconfig_env(project / "deck") as env:
        dirs = [d.text for d in ET.parse(env["FONTCONFIG_FILE"]).findall("dir")]
        assert dirs[:2] == [str(directory), str(assets / "fonts")]
        assert env["BOX_AGENT_PPT_BODY_FONT"] == "Noto Serif SC"
    assert not Path(env["FONTCONFIG_FILE"]).exists()


@pytest.fixture
def catalog_alias(tmp_path, monkeypatch):
    assets = tmp_path / "runtime/assets"
    fonts = assets / "fonts"
    fonts.mkdir(parents=True)
    helper = shutil.copy(ROOT.parents[3] / "assets/project_fonts.py", assets)
    data = (ROOT.parents[3] / "assets/fonts/BebasNeue-Regular.ttf").read_bytes()
    alias = "测试标题"
    (fonts / "catalog.json").write_text(json.dumps({"fonts": {
        "Bebas Neue": {"url": "https://cdn.example.org/title.ttf", "aliases": [alias]},
    }}))
    monkeypatch.setenv("BOX_AGENT_PROJECT_FONTS", str(helper))
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("BOX_AGENT_WORKSPACE_DIR", raising=False)

    def download(url, *, timeout):
        response = io.BytesIO(data)
        response.headers = {}
        return response

    monkeypatch.setattr("urllib.request.urlopen", download)
    return alias


def test_renderer_matches_catalog_alias_to_the_downloaded_family(tmp_path, catalog_alias):
    alias = catalog_alias
    faces = {(alias, 400, "normal"), (alias, 700, "normal"), ("未知字体", 400, "normal")}
    with fontconfig_env(tmp_path, faces) as env:
        rules = ET.parse(env["FONTCONFIG_FILE"]).findall("alias")
        assert [r.findtext("prefer/family") for r in rules if r.findtext("family") == alias] == ["Bebas Neue"]
        assert not any(r.findtext("family") == "未知字体" for r in rules)
        if shutil.which("fc-match"):
            match = subprocess.check_output(["fc-match", "--format", "%{family}", alias], env=env, text=True)
            assert match == "Bebas Neue"


def test_preview_preserves_bold_when_using_a_catalog_alias(tmp_path, catalog_alias):
    from PIL import Image, ImageChops
    from pptx import Presentation
    from pptx.util import Inches, Pt

    deck = Presentation()
    for name in (catalog_alias, "Bebas Neue"):
        slide = deck.slides.add_slide(deck.slide_layouts[6])
        box = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(6), Inches(1))
        run = box.text_frame.paragraphs[0].add_run()
        run.text = "GROWTH 2026"
        run.font.name = name
        run.font.size = Pt(32)
        run.font.bold = True
    path = tmp_path / "presentation.pptx"
    deck.save(path)
    digest = file_hash(path)
    preview = tmp_path / "preview"
    verify.preview_pptx(path, preview)
    assert file_hash(path) == digest
    with Image.open(preview / "slide_01.png") as first, Image.open(preview / "slide_02.png") as second:
        assert ImageChops.difference(first.convert("RGB"), second.convert("RGB")).getbbox() is None


def test_numeric_comparison_preserves_signs_and_separates_sentence_commas():
    expected = [["报价日 2026-11-05，1 页", "增长 ＋8.59%", "总价 12,345.67 元"]]
    rendered = ["报价日 2026-11-05， 1 页\n增长 + 8.59 %\n总价 12,345.67 元"]
    assert compare_rendered_pages(expected, rendered)["ok"]
    assert numeric_tokens("2026-11-05，1 页") == numeric_tokens("2026-11-05， 1 页")
    for changed in ("- 8.59", "+ 8.95", "+ 85.9"):
        broken = rendered[0].replace("+ 8.59", changed)
        assert not compare_rendered_pages(expected, [broken])["ok"]
    assert not compare_rendered_pages([["数值 12.5"]], ["数值 15.2"])["ok"]


@pytest.mark.parametrize("original,changed", [
    ("1,23", "23,1"),
    ("1,5", "5,1"),
    ("1,234.56", "1,243.56"),
    ("1.234,56", "1.243,56"),
    ("+1,5%", "-1,5%"),
    ("12,5", "125"),
    ("1,23", "1, 23"),
    ("05，1 页", "01，5 页"),
])
def test_numeric_comparison_rejects_changed_comma_values(original, changed):
    assert not compare_rendered_pages([[f"数值 {original}"]], [f"数值 {changed}"])["ok"]


@pytest.mark.parametrize("value", ["1,23", "1,5", "1,234.56", "1.234,56", "05,1"])
def test_ascii_comma_numbers_remain_single_tokens(value):
    assert numeric_tokens(value) == {value: 1}
    assert compare_rendered_pages([[value]], [value])["ok"]


def test_chinese_sentence_comma_is_a_boundary_before_unicode_normalization():
    assert numeric_tokens("2026-11-05，1 页") == {"2026": 1, "11": 1, "05": 1, "1": 1}
    assert numeric_tokens("05，1 页") == {"05": 1, "1": 1}
    assert numeric_tokens("０５，１ 页") == {"05": 1, "1": 1}
    assert numeric_tokens("05,1") == {"05,1": 1}


def test_fallback_reconstructs_glyph_spacing_and_keeps_rotated_text(tmp_path):
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    page = writer.add_blank_page(600, 800)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                             NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})})
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 14 Tf 50 700 Td (02) Tj ET\n"
                    b"BT /F1 14 Tf 0 1 -1 0 300 300 Tm (42) Tj ET")
    page[NameObject("/Contents")] = writer._add_object(stream)
    path = tmp_path / "rotated.pdf"
    writer.write(path)
    actual = extract_pdf_pages(None, path)
    assert compare_rendered_pages([["02", "42"]], actual)["ok"]
    assert "42" in (PdfReader(path).pages[0].extract_text() or "")


def write_text_pdf(path, stream):
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    page = writer.add_blank_page(600, 800)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                             NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})})
    contents = DecodedStreamObject()
    contents.set_data(stream)
    page[NameObject("/Contents")] = writer._add_object(contents)
    writer.write(path)


def test_pdf_words_keep_tracked_digits_object_boundaries_and_all_rotations(tmp_path):
    path = tmp_path / "text-flow.pdf"
    write_text_pdf(path, b"BT /F1 14 Tf 50 700 Td [(0) -135 (2)] TJ ET\n"
                   b"BT /F1 14 Tf 50 50 Td (2025.06.21) Tj ET\n"
                   b"BT /F1 12 Tf 150 50 Td (12 / 12) Tj ET\n"
                   b"BT /F1 14 Tf 0 1 -1 0 300 300 Tm (42) Tj ET\n"
                   b"BT /F1 14 Tf 0 -1 1 0 450 300 Tm (57) Tj ET\n"
                   b"BT /F1 14 Tf -1 0 0 -1 200 200 Tm (68) Tj ET")
    actual = extract_pdf_pages(None, path)
    assert compare_rendered_pages([["02", "2025.06.21", "12 / 12", "42", "57", "68"]], actual)["ok"]
    assert pdf_text_extractor(None).startswith("pdfplumber-text-flow/")


@pytest.mark.parametrize("expected,rendered", [
    ("123", "12"),
    ("125", "152"),
    ("1,23", "23,1"),
    ("1,5", "5,1"),
    ("12.5", "15.2"),
    ("12.5", "125"),
    ("+8.59%", "-8.59%"),
    ("123", "1 23"),
    ("1,23", "1, 23"),
    ("Revenue 125", "Reenue 125"),
])
def test_actual_pdf_text_flow_rejects_missing_or_changed_values(tmp_path, expected, rendered):
    path = tmp_path / "changed.pdf"
    stream = f"BT /F1 14 Tf 50 700 Td ({rendered}) Tj ET".encode("ascii")
    write_text_pdf(path, stream)
    assert not compare_rendered_pages([[expected]], extract_pdf_pages(None, path))["ok"]


def test_missing_optional_pdfplumber_uses_named_strict_fallback(tmp_path, monkeypatch):
    path = tmp_path / "fallback.pdf"
    write_text_pdf(path, b"BT /F1 14 Tf 50 700 Td (152) Tj ET")
    monkeypatch.setitem(sys.modules, "pdfplumber", None)
    assert pdf_text_extractor(None).startswith("pypdf-layout/")
    assert compare_rendered_pages([["152"]], extract_pdf_pages(None, path))["ok"]
    assert not compare_rendered_pages([["125"]], extract_pdf_pages(None, path))["ok"]


def test_failed_preview_preserves_same_pptx_evidence_and_reuses_it(tmp_path, monkeypatch):
    from pptx import Presentation
    from pptx.util import Inches, Pt

    deck = tmp_path / "project"
    deck.mkdir()
    pptx = deck / "presentation.pptx"
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    run = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(6), Inches(1)).text_frame.paragraphs[0].add_run()
    run.text = "Revenue 125"
    run.font.name = "Noto Sans CJK SC"
    run.font.size = Pt(24)
    presentation.save(pptx)
    digest = file_hash(pptx)
    # Exercise real conversion/rasterization, with a text-extraction failure.
    monkeypatch.setattr(verify, "extract_pdf_pages", lambda executable, path: ["Revenue 152"])
    result = verify.preview_pptx(pptx, deck / "preview")
    assert result["ok"] is False
    assert result["failure_code"] == "rendered_text_mismatch"
    assert result["source_sha256"] == digest == file_hash(pptx)
    assert result["failed_pages"] == [1]
    assert result["text_verification"]["pages"][0]["missing_numeric_tokens"] == {"125": 1}
    assert result["reviewed_pages"] == []
    assert Path(result["pdf"]).read_bytes().startswith(b"%PDF-")
    assert Path(result["pages_to_inspect"][0]["inspect"]).is_file()
    assert Path(result["manifest"]).is_file()
    with pytest.raises(ValueError, match="文字保真"):
        _manifest(pptx, deck / "preview")

    def unexpected_render(*args, **kwargs):
        raise AssertionError("An unchanged failed preview was rendered again")

    monkeypatch.setattr(verify.subprocess, "run", unexpected_render)
    cached = verify.preview_pptx(pptx, deck / "preview")
    assert cached["reused"] and cached["ok"] is False
    assert cached["source_sha256"] == digest
    assert cached["pages_to_inspect"] == result["pages_to_inspect"]


def test_one_text_failure_keeps_other_page_review_through_repair(tmp_path, monkeypatch):
    from pptx import Presentation
    from pptx.util import Inches, Pt
    from repair import begin_repair, record_build, validate_build
    from review import record_review

    deck = tmp_path / "project"
    (deck / "slides").mkdir(parents=True)
    source = deck / "slides/slide_01.xml"
    source.write_text("Revenue 125")
    pptx = deck / "presentation.pptx"
    presentation = Presentation()
    for text in ("Revenue 125", "Stable 42"):
        slide = presentation.slides.add_slide(presentation.slide_layouts[6])
        run = slide.shapes.add_textbox(Inches(1), Inches(1), Inches(6), Inches(1)).text_frame.paragraphs[0].add_run()
        run.text = text
        run.font.name = "Noto Sans CJK SC"
        run.font.size = Pt(24)
    presentation.save(pptx)
    first = deck / "preview"
    verify.preview_pptx(pptx, first)
    first_manifest = _manifest(pptx, first)
    batch = first / first_manifest["batches"][0]["view_file"]
    # Simulated observations exercise bookkeeping, with real PPTX/PDF/page images.
    record_review(pptx, first, [1, 2], "pass", "Initial regression observations", [str(batch)])

    # A new package with unchanged pixels produces a text-extraction error on P1.
    presentation.core_properties.subject = "working revision"
    presentation.save(pptx)
    original_extractor = verify.extract_pdf_pages
    monkeypatch.setattr(verify, "extract_pdf_pages", lambda executable, path: ["Revenue 152", "Stable 42"])
    diagnostic = deck / "qa/previews/diagnostic"
    failed = verify.preview_pptx(pptx, diagnostic)
    assert failed["ok"] is False
    assert failed["reviewed_pages"] == [2]
    assert failed["pending_pages"] == [1]
    manifest = _manifest(pptx, diagnostic, require_text_verification=False)
    result = record_review(pptx, diagnostic, [1], "fix", "P1 number needs correction",
                           [str(diagnostic / manifest["pages"][0]["view_file"])],
                           [str(source)], issue_kind="data_error")
    assert result["reviewed_final_pages"] == [2]
    assert result["fix_pages"] == [1]
    assert result["status"] != "passed"
    assert verify.preview_pptx(pptx, diagnostic)["reviewed_pages"] == [2]
    with pytest.raises(ValueError, match="文字保真"):
        record_review(pptx, diagnostic, [2], "pass", "P2 was already reviewed", [str(batch)])

    begin_repair(pptx, [1])
    source.write_text("Revenue 126")
    repair = validate_build(pptx)
    presentation.slides[0].shapes[0].text_frame.paragraphs[0].runs[0].text = "Revenue 126"
    presentation.save(pptx)
    record_build(pptx, repair)
    monkeypatch.setattr(verify, "extract_pdf_pages", original_extractor)
    final = deck / "qa/previews/corrected"
    fixed = verify.preview_pptx(pptx, final)
    # The old batch changed, but P2's own PNG and its prior text check did not.
    assert fixed["reviewed_pages"] == [2]
    assert fixed["pending_pages"] == [1]
    final_manifest = _manifest(pptx, final)
    assert final_manifest["batches"][0]["sha256"] != manifest["batches"][0]["sha256"]
    result = record_review(pptx, final, [1], "pass", "P1 number corrected",
                           [str(final / final_manifest["pages"][0]["view_file"])])
    assert result["status"] == "passed"
    assert result["reviewed_final_pages"] == [1, 2]


def test_old_failed_text_cache_rechecks_pdf_without_changing_images(tmp_path, monkeypatch):
    from pptx import Presentation
    from pptx.util import Inches
    from review import record_review

    pptx = tmp_path / "presentation.pptx"
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    slide.shapes.add_textbox(Inches(1), Inches(1), Inches(6), Inches(1)).text = "Revenue 125"
    presentation.save(pptx)
    preview = tmp_path / "preview"
    verify.preview_pptx(pptx, preview)
    manifest = _manifest(pptx, preview)
    record_review(pptx, preview, [1], "pass", "Initial regression observation",
                  [str(preview / manifest["pages"][0]["view_file"])])
    image_bytes = {path.name: path.read_bytes() for path in preview.iterdir()
                   if path.suffix in {".png", ".jpg", ".pdf"}}
    # Legacy cached decisions lack the checker/extractor stamps.
    report = manifest["text_verification"]
    report.pop("checker_sha256")
    report.pop("extractor")
    report["ok"] = False
    report["pages"][0].update(ok=False, missing_numeric_tokens={"125": 1})
    (preview / "manifest.json").write_text(json.dumps(manifest))
    original_run = verify.subprocess.run

    def extraction_only(command, **kwargs):
        assert "--convert-to" not in command and "-png" not in command
        return original_run(command, **kwargs)

    monkeypatch.setattr(verify.subprocess, "run", extraction_only)
    refreshed = verify.preview_pptx(pptx, preview)
    assert refreshed["reused"]
    assert refreshed["reviewed_pages"] == [1]
    assert refreshed["pending_pages"] == []
    assert _manifest(pptx, preview)["text_verification"]["ok"]
    assert all((preview / name).read_bytes() == content for name, content in image_bytes.items())

    # A changed library/version invalidates only the text decision. The next
    # identical call reuses it, including already observed page evidence.
    monkeypatch.setattr(verify, "pdf_text_extractor", lambda executable: "pdfplumber-text-flow/new-version")
    refreshed = verify.preview_pptx(pptx, preview)
    assert refreshed["reused"] and refreshed["reviewed_pages"] == [1]
    assert _manifest(pptx, preview)["text_verification"]["extractor"] == "pdfplumber-text-flow/new-version"
    monkeypatch.setattr(verify, "extract_pdf_pages", lambda *_: pytest.fail("Unchanged text cache was re-extracted"))
    assert verify.preview_pptx(pptx, preview)["reused"]
    assert all((preview / name).read_bytes() == content for name, content in image_bytes.items())


def test_stale_green_cache_still_rejects_text_missing_from_actual_pdf(tmp_path, monkeypatch):
    from pptx import Presentation
    from pptx.util import Inches
    from pypdf import PdfWriter

    pptx = tmp_path / "presentation.pptx"
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    slide.shapes.add_textbox(Inches(1), Inches(1), Inches(6), Inches(1)).text = "Revenue 125"
    presentation.save(pptx)
    blank_pdf = tmp_path / "blank.pdf"
    writer = PdfWriter()
    writer.add_blank_page(720, 540)
    writer.write(blank_pdf)
    original_run = verify.subprocess.run

    def render_without_text(command, **kwargs):
        if "--convert-to" in command:
            output = Path(command[command.index("--outdir") + 1]) / "presentation.pdf"
            shutil.copyfile(blank_pdf, output)
            return subprocess.CompletedProcess(command, 0, stdout="converted", stderr="")
        return original_run(command, **kwargs)

    monkeypatch.setattr(verify.subprocess, "run", render_without_text)
    preview = tmp_path / "preview"
    failed = verify.preview_pptx(pptx, preview)
    assert failed["ok"] is False
    images = {path.name: path.read_bytes() for path in preview.iterdir()
              if path.suffix in {".png", ".jpg", ".pdf"}}
    manifest = _manifest(pptx, preview, require_text_verification=False)
    manifest["text_verification"].update(ok=True, checker_sha256="old-checker")
    manifest["text_verification"]["pages"][0].update(ok=True, missing_characters={}, missing_numeric_tokens={})
    (preview / "manifest.json").write_text(json.dumps(manifest))

    def extraction_only(command, **kwargs):
        assert "--convert-to" not in command and "-png" not in command
        return original_run(command, **kwargs)

    monkeypatch.setattr(verify.subprocess, "run", extraction_only)
    refreshed = verify.preview_pptx(pptx, preview)
    assert refreshed["reused"] and refreshed["ok"] is False
    assert refreshed["text_verification"]["pages"][0]["missing_numeric_tokens"] == {"125": 1}
    assert refreshed["reviewed_pages"] == []
    assert all((preview / name).read_bytes() == content for name, content in images.items())


def test_preview_cli_returns_publish_when_all_pages_already_passed(tmp_path, monkeypatch, capsys):
    from pptx import Presentation
    from pptx.util import Inches
    import dsl
    from review import record_review, save_json

    deck = tmp_path / "project"
    (deck / "slides").mkdir(parents=True)
    source = deck / "slides/slide_01.xml"
    source.write_text("original slide 1")
    pptx = deck / "presentation.pptx"
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    slide.shapes.add_textbox(Inches(1), Inches(1), Inches(6), Inches(1)).text = "Revenue 125"
    presentation.save(pptx)
    digest = file_hash(pptx)
    preview = deck / "preview"
    verify.preview_pptx(pptx, preview)
    manifest = _manifest(pptx, preview)
    record_review(pptx, preview, [1], "pass", "标题、数字清楚，页面完整。",
                  [str(preview / manifest["pages"][0]["view_file"])])

    monkeypatch.setattr(sys, "argv", ["dsl.py", "preview", str(pptx)])
    assert dsl.main() == 0
    repreview = json.loads(capsys.readouterr().out)
    assert repreview["visual_review"] == "passed"
    assert repreview["next_action"] == "publish"
    assert file_hash(Path(repreview["delivery_path"])) == digest

    save_json(deck / "qa/build.json", {
        "verification": {"sha256": digest},
        "slide_source_sha256": {"slides/slide_01.xml": file_hash(source)},
    })
    source.write_text("edited slide 1")
    monkeypatch.setattr(sys, "argv", ["dsl.py", "preview", str(pptx)])
    assert dsl.main() == 0
    edited = json.loads(capsys.readouterr().out)
    assert edited["unbuilt_pages"] == [1]
    assert edited["next_action"] == "repair_recorded_issues"


def test_standalone_dash_block_does_not_merge_into_negative_number():
    assert compare_rendered_pages([["-", "125", "项目"]], ["项目\n125\n-"])["ok"]
    assert compare_rendered_pages([["-", "125", "项目"]], ["-\n125\n项目"])["ok"]
    assert compare_rendered_pages([["项目A", "-", "125"]], ["项目 A - 125"])["ok"]
    assert compare_rendered_pages([["2020 - 2025"]], ["2020 -\n2025"])["ok"]
    assert compare_rendered_pages([["变化 - 5.23%"]], ["变化 -\n5.23%"])["ok"]
    assert compare_rendered_pages([["5.23 %"]], ["5.23\n%"])["ok"]
    assert compare_rendered_pages([["--", "125"]], ["--\n125"])["ok"]
    assert compare_rendered_pages([["合计 -", "125"]], ["合计 -\n125"])["ok"]
    assert compare_rendered_pages([["+/-", "125"]], ["+/-\n125"])["ok"]
    assert compare_rendered_pages([["125", "%"]], ["125\n%"])["ok"]
    assert not compare_rendered_pages([["--", "125"]], ["--\n152"])["ok"]
    assert not compare_rendered_pages([["变化 125"]], ["变化 -125"])["ok"]
    assert not compare_rendered_pages([["变化 125"]], ["变化 - 125"])["ok"]
    assert not compare_rendered_pages([["AI-driven", "变化 125"]], ["AI-driven\n变化 - 125"])["ok"]
    assert not compare_rendered_pages([["-", "变化 125"]], ["-\n变化 -125"])["ok"]
    assert not compare_rendered_pages([["项目A", "-", "125"]], ["项目 A - 152"])["ok"]
    assert not compare_rendered_pages([["增长 ＋8.59%"]], ["增长 - 8.59%"])["ok"]


def test_real_table_with_dash_cell_and_fullwidth_signs_passes_all_extractors(tmp_path, monkeypatch):
    from pptx import Presentation
    from pptx.util import Inches
    from text_verification import pptx_text_pages

    office = verify.executable("soffice") or "/Applications/LibreOffice.app/Contents/MacOS/soffice"
    if not Path(office).is_file():
        pytest.skip("LibreOffice not available")
    prs = Presentation()
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    slide.shapes.add_textbox(Inches(1), Inches(0.5), Inches(6), Inches(1)).text = "增长 ＋8.59% 下降 －5.23%"
    tbl = slide.shapes.add_table(2, 3, Inches(1), Inches(2), Inches(6), Inches(1.5)).table
    for c, val in enumerate(["指标", "去年", "今年"]):
        tbl.cell(0, c).text = val
    for c, val in enumerate(["项目A", "-", "125"]):
        tbl.cell(1, c).text = val
    pptx = tmp_path / "table.pptx"
    prs.save(pptx)
    with fontconfig_env(tmp_path) as env:
        subprocess.run([office, "--headless", "--convert-to", "pdf", "--outdir", str(tmp_path), str(pptx)],
                       check=True, capture_output=True, timeout=120, env=env)
    pdf = tmp_path / "table.pdf"
    expected = pptx_text_pages(pptx)

    pdftotext = verify.executable("pdftotext")
    if pdftotext:
        assert compare_rendered_pages(expected, extract_pdf_pages(pdftotext, pdf))["ok"]
    assert compare_rendered_pages(expected, extract_pdf_pages(None, pdf))["ok"]
    monkeypatch.setitem(sys.modules, "pdfplumber", None)
    assert compare_rendered_pages(expected, extract_pdf_pages(None, pdf))["ok"]


def test_stale_green_cache_blocks_review_and_verify_until_preview_refreshes(tmp_path, monkeypatch, capsys):
    from pptx import Presentation
    from pptx.util import Inches
    import dsl
    from review import current_review_status, record_review

    pptx = tmp_path / "presentation.pptx"
    presentation = Presentation()
    slide = presentation.slides.add_slide(presentation.slide_layouts[6])
    slide.shapes.add_textbox(Inches(1), Inches(1), Inches(6), Inches(1)).text = "增长 + 8.59% 变化 - 5.23%"
    presentation.save(pptx)
    preview = tmp_path / "preview"
    verify.preview_pptx(pptx, preview)
    manifest = _manifest(pptx, preview)
    image = str(preview / manifest["pages"][0]["view_file"])
    record_review(pptx, preview, [1], "pass", "标题、数字清楚，页面完整。", [image])

    manifest["text_verification"].pop("checker_sha256")
    manifest["text_verification"].pop("extractor")
    manifest["text_verification"]["ok"] = True
    (preview / "manifest.json").write_text(json.dumps(manifest))

    assert current_review_status(pptx) == "stale"
    with pytest.raises(ValueError, match="版本已过期"):
        record_review(pptx, preview, [1], "pass", "沿用旧缓存", [image])

    monkeypatch.setattr(sys, "argv", ["dsl.py", "verify", str(pptx)])
    assert dsl.main() == 0
    verify_out = json.loads(capsys.readouterr().out)
    assert verify_out["visual_review"] == "stale"
    assert verify_out["next_action"] == "preview"
    assert "delivery_path" not in verify_out

    monkeypatch.setattr(sys, "argv", ["dsl.py", "review", str(pptx), "--pages", "1", "--status", "pass",
                                    "--finding", "沿用旧缓存", "--evidence-image", image])
    assert dsl.main() == 1
    assert "版本已过期" in capsys.readouterr().err

    monkeypatch.setattr(verify, "extract_pdf_pages", lambda *_: ["增长 - 8.59% 变化 + 5.23%"])
    monkeypatch.setattr(sys, "argv", ["dsl.py", "preview", str(pptx)])
    assert dsl.main() == 1
    failed_out = json.loads(capsys.readouterr().err)
    assert failed_out["next_action"] == "inspect_text_diagnostics"
    assert failed_out["preview"]["failed_pages"] == [1]

    monkeypatch.setattr(verify, "pdf_text_extractor", lambda *_: "new-extractor")
    monkeypatch.setattr(verify, "extract_pdf_pages", lambda *_: ["增长 + 8.59% 变化 - 5.23%"])
    monkeypatch.setattr(sys, "argv", ["dsl.py", "preview", str(pptx)])
    assert dsl.main() == 0
    refreshed_out = json.loads(capsys.readouterr().out)
    assert refreshed_out["visual_review"] == "partial"
    assert refreshed_out["next_action"] == "inspect_pending_pages"

    monkeypatch.setattr(sys, "argv", ["dsl.py", "review", str(pptx), "--pages", "1", "--status", "pass",
                                    "--finding", "文字复核通过，画面完整。", "--evidence-image", image])
    assert dsl.main() == 0
    passed_out = json.loads(capsys.readouterr().out)
    assert passed_out["visual_review"] == "passed"
    assert passed_out["next_action"] == "publish"
    assert file_hash(Path(passed_out["delivery_path"])) == file_hash(pptx)
