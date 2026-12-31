from __future__ import annotations

import io
import json
import os
import posixpath
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest
from PIL import Image

from tests.pptx_test_support import skip_unavailable_pptx_runtime


SCRIPTS_DIR = (
    Path(__file__).resolve().parents[1]
    / "box_agent"
    / "skills"
    / "document-skills"
    / "pptx"
    / "scripts"
)
EXPORT_SCRIPT_PATH = SCRIPTS_DIR / "html_to_editable_pptx.js"
SELF_CHECK_SCRIPT_PATH = SCRIPTS_DIR / "html_self_check.js"
INSPECT_SCRIPT_PATH = SCRIPTS_DIR / "inspect_deck_contract.js"
RENDER_SCRIPT_PATH = SCRIPTS_DIR / "render_deck_html.js"
PROBE_SCRIPT_PATH = SCRIPTS_DIR / "probe_deck_runtime.js"
FINALIZE_SCRIPT_PATH = SCRIPTS_DIR / "finalize_controlled_deck.js"
NODE = os.environ.get("BOX_AGENT_NODE") or shutil.which("node")


def _run_node(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    if NODE is None:
        pytest.skip("Node.js is required for HTML/PPTX export tests")
    result = subprocess.run(
        [str(NODE), str(script), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    skip_unavailable_pptx_runtime(result)
    return result


def test_run_node_skips_when_managed_playwright_dependency_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(globals(), "NODE", "node")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args=args[0],
            returncode=1,
            stdout="",
            stderr="Missing dependency: playwright\n",
        ),
    )

    with pytest.raises(pytest.skip.Exception, match="Managed Playwright browser"):
        _run_node(Path("unused.js"))


def _last_json_object(output: str) -> dict:
    start = output.rfind("\n{")
    payload = output[start + 1 :] if start >= 0 else output
    return json.loads(payload)


@pytest.mark.parametrize("change", [
    "crlf", "hash-mismatch", "missing-hash", "missing-manifest",
    "invalid-manifest", "bom-manifest", "format-mismatch", "missing-fix-record",
])
def test_editable_export_uses_converter_without_manifest_checks(tmp_path: Path, change: str) -> None:
    skill = tmp_path / "pptx"
    shutil.copytree(SCRIPTS_DIR.parent, skill, ignore=shutil.ignore_patterns("node_modules", "__pycache__"))
    scripts = skill / "scripts"
    bundle = scripts / "dom-to-pptx.bundle.js"
    manifest_path = bundle.with_suffix(".json")
    if change == "crlf":
        bundle.write_bytes(bundle.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
    elif change == "missing-manifest":
        manifest_path.unlink()
    elif change == "invalid-manifest":
        manifest_path.write_text("{invalid JSON", encoding="utf-8")
    elif change == "bom-manifest":
        manifest_path.write_bytes(b"\xef\xbb\xbf" + manifest_path.read_bytes())
    else:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if change == "hash-mismatch":
            manifest["bundle_sha256"] = "0" * 64
        elif change == "missing-hash":
            manifest.pop("bundle_sha256")
        elif change == "format-mismatch":
            manifest["format"] = 999
        elif change == "missing-fix-record":
            manifest["fixes"].remove("soft-line-breaks")
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    html, pptx = tmp_path / "deck.html", tmp_path / "export.pptx"
    html.write_text('''<!doctype html><html><head><meta charset="utf-8"><style>
      body{margin:0}.slide{position:relative;width:1920px;height:1080px;background:white}
      h1{position:absolute;left:80px;top:80px;font:48px Arial}
    </style></head><body><section class="slide"><h1>Editable export</h1></section></body></html>''', encoding="utf-8")
    if NODE is None:
        pytest.skip("Node.js is required for HTML/PPTX export tests")
    result = subprocess.run(
        [str(NODE), str(scripts / EXPORT_SCRIPT_PATH.name), str(html), str(pptx),
         "--out", str(tmp_path / "slides")],
        capture_output=True, text=True, check=False, timeout=60,
    )
    skip_unavailable_pptx_runtime(result)
    assert result.returncode == 0, result.stdout + result.stderr
    with zipfile.ZipFile(pptx) as archive:
        slide = ET.fromstring(archive.read("ppt/slides/slide1.xml"))
    assert [node.text for node in slide.findall(
        ".//{http://schemas.openxmlformats.org/drawingml/2006/main}t"
    )] == ["Editable export"]


def test_project_font_is_embedded_in_the_editable_pptx(tmp_path, monkeypatch):
    from box_agent.assets import project_fonts

    pytest.importorskip("fontTools")
    if NODE is None:
        pytest.skip("Node.js is required for HTML/PPTX export")
    monkeypatch.setenv("BOX_AGENT_PROJECT_FONTS", project_fonts.__file__)
    monkeypatch.setenv("BOX_AGENT_WORKSPACE_DIR", str(tmp_path))
    monkeypatch.setenv("BOX_AGENT_PYTHON", sys.executable)
    source = SCRIPTS_DIR.parent / "examples" / "controlled-deck" / "deck.json"
    deck = json.loads(source.read_text(encoding="utf-8"))
    deck["slides"] = deck["slides"][:1]
    spec = tmp_path / "deck.json"
    spec.write_text(json.dumps(deck, ensure_ascii=False), encoding="utf-8")
    html, pptx = tmp_path / "deck.html", tmp_path / "deck.pptx"
    rendered = _run_node(RENDER_SCRIPT_PATH, str(spec), "--out", str(html))
    assert rendered.returncode == 0, rendered.stderr
    assert 'style data-project-fonts' in html.read_text(encoding="utf-8")
    exported = _run_node(EXPORT_SCRIPT_PATH, str(html), str(pptx),
                         "--out", str(tmp_path / "previews"), "--bg-capture", "never")
    assert exported.returncode == 0, exported.stdout + exported.stderr
    with zipfile.ZipFile(pptx) as archive:
        presentation = ET.fromstring(archive.read("ppt/presentation.xml"))
        slide = ET.fromstring(archive.read("ppt/slides/slide1.xml"))
        fonts = presentation.findall(".//{*}embeddedFont/{*}font")
        assert any((font.get("typeface") or "").startswith("Project Font body ") for font in fonts)
        assert any(entry.startswith("ppt/fonts/") and entry.endswith(".fntdata") for entry in archive.namelist())
        assert any(node.text for node in slide.findall(".//{*}t"))


@pytest.mark.parametrize("failure", ["missing", "missing-api", "execution-error"])
def test_editable_export_reports_actual_converter_errors(tmp_path: Path, failure: str) -> None:
    skill = tmp_path / "pptx"
    shutil.copytree(SCRIPTS_DIR.parent, skill, ignore=shutil.ignore_patterns("node_modules", "__pycache__"))
    scripts = skill / "scripts"
    bundle = scripts / "dom-to-pptx.bundle.js"
    if failure == "missing":
        bundle.unlink()
        expected_error = "Missing bundled converter:"
    elif failure == "missing-api":
        bundle.write_text("// This script does not provide the converter API.\n", encoding="utf-8")
        expected_error = "dom-to-pptx browser API was not loaded."
    else:
        bundle.write_text(
            "window.domToPptx = { exportToPptx: async () => { "
            "throw new Error('Converter execution failed'); } };",
            encoding="utf-8",
        )
        expected_error = "Converter execution failed"
    html, pptx = tmp_path / "deck.html", tmp_path / "export.pptx"
    html.write_text('''<!doctype html><html><head><meta charset="utf-8"><style>
      body{margin:0}.slide{position:relative;width:1920px;height:1080px;background:white}
      h1{position:absolute;left:80px;top:80px;font:48px Arial}
    </style></head><body><section class="slide"><h1>Editable export</h1></section></body></html>''', encoding="utf-8")
    if NODE is None:
        pytest.skip("Node.js is required for HTML/PPTX export tests")
    result = subprocess.run(
        [str(NODE), str(scripts / EXPORT_SCRIPT_PATH.name), str(html), str(pptx),
         "--out", str(tmp_path / "slides")],
        capture_output=True, text=True, check=False, timeout=60,
    )
    skip_unavailable_pptx_runtime(result)
    assert result.returncode != 0, result.stdout + result.stderr
    assert expected_error in result.stderr
    assert not pptx.exists()


@pytest.mark.parametrize("filename", ["deck#1.html", "deck%23.html"])
def test_special_characters_in_paths_preserve_self_check_and_editable_export(tmp_path, filename):
    root = tmp_path / "C# 课程"
    root.mkdir()
    html, pptx = root / filename, root / "result.pptx"
    html.write_text('''<html><head><style>
      html,body{margin:0}.slide{position:relative;width:1920px;height:1080px;background:white;color:black}
      h1{position:absolute;left:80px;top:80px;font:48px Arial}
    </style></head><body><section class="slide"><h1>Preserved content</h1></section></body></html>''')
    checked = _run_node(SELF_CHECK_SCRIPT_PATH, str(html), "--report", str(root / "qa.json"))
    assert checked.returncode == 0, checked.stdout + checked.stderr
    exported = _run_node(EXPORT_SCRIPT_PATH, str(html), str(pptx), "--out", str(root / "slides"))
    assert exported.returncode == 0, exported.stdout + exported.stderr
    with zipfile.ZipFile(pptx) as archive:
        assert b"Preserved content" in archive.read("ppt/slides/slide1.xml")


@pytest.mark.parametrize("script", [RENDER_SCRIPT_PATH, FINALIZE_SCRIPT_PATH, EXPORT_SCRIPT_PATH])
@pytest.mark.parametrize("alias", ["same", "symlink", "hardlink"])
def test_outputs_cannot_overwrite_source_files(tmp_path, script, alias):
    source = tmp_path / ("input.html" if script == EXPORT_SCRIPT_PATH else "deck.json")
    if script == EXPORT_SCRIPT_PATH:
        source.write_text('<html><body><section class="slide" style="width:1920px;height:1080px">Keep source</section></body></html>')
    else:
        scaffolded = _run_node(INSPECT_SCRIPT_PATH, "cards-grid-v1", "--out", str(source))
        assert scaffolded.returncode == 0, scaffolded.stdout + scaffolded.stderr
    target = source if alias == "same" else tmp_path / ("alias" + source.suffix)
    if alias != "same":
        try:
            if alias == "symlink":
                target.symlink_to(source)
            else:
                os.link(source, target)
        except OSError as error:
            pytest.skip(f"{alias} is unavailable: {error}")
    before = source.read_bytes()
    args = ([str(source), str(target), "--out", str(tmp_path / "slides")]
            if script == EXPORT_SCRIPT_PATH else [str(source), "--out", str(target)])
    result = _run_node(script, *args)
    assert result.returncode != 0, result.stdout + result.stderr
    assert source.read_bytes() == before
    assert "output must differ" in result.stderr.lower()


@pytest.mark.parametrize("variant", ["horizontal", "columns"])
def test_bar_chart_exports_category_notes_as_editable_text(tmp_path: Path, variant: str) -> None:
    deck_path = tmp_path / "deck.json"
    html, pptx = tmp_path / "chart.html", tmp_path / "chart.pptx"
    result = _run_node(INSPECT_SCRIPT_PATH, "chart-bar-v1", "--out", str(deck_path))
    assert result.returncode == 0, result.stdout + result.stderr
    deck = json.loads(deck_path.read_text(encoding="utf-8"))
    deck["slides"][0]["props"].update(
        variant=variant,
        series_label="产能利用率（%）",
        items=[
            {"label": "一厂", "value": "82", "note": "计划 400 件 / 完成 328 件"},
            {"label": "二厂", "value": "71", "note": ""},
            {"label": "三厂", "value": "60", "note": "计划 210 件 / 完成 126 件"},
        ],
    )
    deck_path.write_text(json.dumps(deck, ensure_ascii=False), encoding="utf-8")
    rendered = _run_node(RENDER_SCRIPT_PATH, str(deck_path), "--out", str(html))
    assert rendered.returncode == 0, rendered.stdout + rendered.stderr
    markup = html.read_text(encoding="utf-8")
    assert 'data-prop-path="items.0.note"' in markup
    assert 'data-prop-path="items.1.note"' not in markup
    assert 'data-prop-path="items.2.note"' in markup
    result = _run_node(EXPORT_SCRIPT_PATH, str(html), str(pptx), "--out", str(tmp_path / "slides"))
    assert result.returncode == 0, result.stdout + result.stderr
    with zipfile.ZipFile(pptx) as archive:
        slide = ET.fromstring(archive.read("ppt/slides/slide1.xml"))
        chart = ET.fromstring(archive.read("ppt/charts/chart1.xml"))
    text = "".join(node.text or "" for node in slide.findall(".//{*}sp/{*}txBody//{*}t"))
    assert "产能利用率（%）" in text
    assert "计划 400 件 / 完成 328 件" in text and "计划 210 件 / 完成 126 件" in text
    assert [v.text for v in chart.findall(".//{*}val//{*}pt/{*}v")] == ["82", "71", "60"]


def test_bar_chart_reserves_space_only_for_populated_notes(tmp_path: Path) -> None:
    deck_path, html = tmp_path / "deck.json", tmp_path / "chart.html"
    result = _run_node(
        INSPECT_SCRIPT_PATH, "chart-bar-v1", "chart-bar-v1", "--theme", "consulting-navy",
        "--out", str(deck_path),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    deck = json.loads(deck_path.read_text(encoding="utf-8"))
    for index, slide in enumerate(deck["slides"]):
        slide["props"]["items"] = [
            {
                "label": f"分区{i}",
                "value": str(90 - i),
                "note": "按有效工作日统计，包含当地节假日，结果保留两位小数。请结合各分区业务记录核验。" if index else " ",
            }
            for i in range(7)
        ]
    deck_path.write_text(json.dumps(deck, ensure_ascii=False), encoding="utf-8")
    rendered = _run_node(RENDER_SCRIPT_PATH, str(deck_path), "--out", str(html))
    assert rendered.returncode == 0, rendered.stdout + rendered.stderr
    empty, annotated, _ = html.read_text(encoding="utf-8").split("</section>", 2)
    assert 'class="chart-category-notes"' not in empty
    assert annotated.count('class="chart-category-note"') == 7
    report = tmp_path / "qa.json"
    checked = _run_node(SELF_CHECK_SCRIPT_PATH, str(html), "--dom-to-pptx", "--report", str(report))
    assert checked.returncode == 0, checked.stdout + checked.stderr
    warnings = json.loads(report.read_text(encoding="utf-8"))["warnings"]
    assert not [w for w in warnings if "wrap slack" in w or "overflow" in w]


def test_twelve_row_table_exports_all_rows_within_the_editable_slide(tmp_path: Path) -> None:
    deck_path, html, pptx = tmp_path / "deck.json", tmp_path / "table.html", tmp_path / "table.pptx"
    scaffolded = _run_node(INSPECT_SCRIPT_PATH, "table-data-v1", "--out", str(deck_path))
    assert scaffolded.returncode == 0, scaffolded.stdout + scaffolded.stderr
    deck = json.loads(deck_path.read_text(encoding="utf-8"))
    deck["theme_id"] = "consulting-navy"
    deck["slides"][0]["props"].update(
        eyebrow="表格", title="容量检查", subtitle="", insight="", source="", composition="open",
        columns=["甲", "乙", "丙"], rows=[[str(index), "乙", "丙"] for index in range(1, 13)],
    )
    deck_path.write_text(json.dumps(deck, ensure_ascii=False), encoding="utf-8")
    rendered = _run_node(RENDER_SCRIPT_PATH, str(deck_path), "--out", str(html))
    assert rendered.returncode == 0, rendered.stdout + rendered.stderr
    exported = _run_node(EXPORT_SCRIPT_PATH, str(html), str(pptx), "--out", str(tmp_path / "slides"))
    assert exported.returncode == 0, exported.stdout + exported.stderr
    ns = {"p": "http://schemas.openxmlformats.org/presentationml/2006/main",
          "a": "http://schemas.openxmlformats.org/drawingml/2006/main"}
    with zipfile.ZipFile(pptx) as archive:
        slide = ET.fromstring(archive.read("ppt/slides/slide1.xml"))
        size = ET.fromstring(archive.read("ppt/presentation.xml")).find("p:sldSz", ns)
    frame = next(item for item in slide.findall(".//p:graphicFrame", ns) if item.find(".//a:tbl", ns) is not None)
    rows = frame.findall(".//a:tbl/a:tr", ns)
    assert len(rows) == 13
    assert [row.find("a:tc", ns).find(".//a:t", ns).text for row in rows[1:]] == [str(index) for index in range(1, 13)]
    top = int(frame.find("p:xfrm/a:off", ns).get("y"))
    assert top + sum(int(row.get("h")) for row in rows) <= int(size.get("cy"))


@pytest.mark.parametrize("existing_directory", [True, False])
def test_finalizer_rejects_new_outputs_aliased_through_a_parent_symlink(tmp_path, existing_directory):
    deck_path = tmp_path / "deck.json"
    scaffolded = _run_node(INSPECT_SCRIPT_PATH, "cards-grid-v1", "--out", str(deck_path))
    assert scaffolded.returncode == 0, scaffolded.stdout + scaffolded.stderr
    output_dir = tmp_path / "outputs"
    if existing_directory:
        output_dir.mkdir()
    alias_dir = tmp_path / "alias"
    try:
        alias_dir.symlink_to(output_dir, target_is_directory=True)
    except OSError as error:
        pytest.skip(f"Directory symlinks are unavailable: {error}")
    html, pptx = output_dir / "index.html", alias_dir / "index.html"
    before = deck_path.read_bytes()
    result = _run_node(FINALIZE_SCRIPT_PATH, str(deck_path), "--out", str(html),
                       "--require-pptx", "--pptx", str(pptx))
    assert result.returncode != 0
    assert "output must differ" in result.stderr.lower()
    assert not html.exists() and not pptx.exists()
    assert deck_path.read_bytes() == before


@pytest.mark.parametrize("chain", [False, True])
def test_finalizer_rejects_dangling_output_alias_before_writing_html(tmp_path, chain):
    deck_path, html, pptx = tmp_path / "deck.json", tmp_path / "index.html", tmp_path / "alias.pptx"
    scaffolded = _run_node(INSPECT_SCRIPT_PATH, "cards-grid-v1", "--out", str(deck_path))
    assert scaffolded.returncode == 0, scaffolded.stdout + scaffolded.stderr
    try:
        if chain:
            intermediate = tmp_path / "intermediate.html"
            intermediate.symlink_to(html.name)
            pptx.symlink_to(intermediate.name)
        else:
            pptx.symlink_to(html.name)
    except OSError as error:
        pytest.skip(f"File symlinks are unavailable: {error}")
    before = deck_path.read_bytes()
    result = _run_node(FINALIZE_SCRIPT_PATH, str(deck_path), "--out", str(html),
                       "--require-pptx", "--pptx", str(pptx))
    assert result.returncode != 0
    assert "output must differ" in result.stderr.lower()
    assert not html.exists() and not pptx.exists()
    assert pptx.is_symlink() and deck_path.read_bytes() == before


def test_renderer_keeps_valid_dangling_output_symlinks(tmp_path):
    deck_path, html, alias = tmp_path / "deck.json", tmp_path / "index.html", tmp_path / "alias.html"
    scaffolded = _run_node(INSPECT_SCRIPT_PATH, "cards-grid-v1", "--out", str(deck_path))
    assert scaffolded.returncode == 0, scaffolded.stdout + scaffolded.stderr
    try:
        alias.symlink_to(html.name)
    except OSError as error:
        pytest.skip(f"File symlinks are unavailable: {error}")
    before = deck_path.read_bytes()
    result = _run_node(RENDER_SCRIPT_PATH, str(deck_path), "--out", str(alias))
    assert result.returncode == 0, result.stdout + result.stderr
    assert alias.is_symlink() and "class=\"slide" in html.read_text()
    assert deck_path.read_bytes() == before


@pytest.mark.parametrize("chain", [False, True])
def test_renderer_rejects_cyclic_output_links_without_hanging(tmp_path, chain):
    deck_path, alias = tmp_path / "deck.json", tmp_path / "alias.html"
    scaffolded = _run_node(INSPECT_SCRIPT_PATH, "cards-grid-v1", "--out", str(deck_path))
    assert scaffolded.returncode == 0, scaffolded.stdout + scaffolded.stderr
    try:
        if chain:
            intermediate = tmp_path / "intermediate.html"
            intermediate.symlink_to(alias.name)
            alias.symlink_to(intermediate.name)
        else:
            alias.symlink_to(alias.name)
    except OSError as error:
        pytest.skip(f"File symlinks are unavailable: {error}")
    before = deck_path.read_bytes()
    result = subprocess.run([NODE, str(RENDER_SCRIPT_PATH), str(deck_path), "--out", str(alias)],
                            capture_output=True, text=True, timeout=15)
    assert result.returncode != 0 and "symbolic links" in result.stderr.lower()
    assert alias.is_symlink() and deck_path.read_bytes() == before


def test_editable_table_preserves_distinct_browser_row_heights(tmp_path: Path) -> None:
    html, pptx = tmp_path / "table.html", tmp_path / "table.pptx"
    html.write_text('''<html><head><style>
      html,body{margin:0}.slide{position:relative;width:1920px;height:1080px}
      table{border-collapse:collapse;width:800px}td{border:1px solid black;padding:0.8px 12px}
      tr:first-child{height:80px}tr:last-child{height:160px}
    </style></head><body><section class="slide"><table>
      <tr><td>First</td><td>One</td></tr><tr><td>Second</td><td>Two</td></tr>
    </table></section></body></html>''', encoding="utf-8")
    result = _run_node(EXPORT_SCRIPT_PATH, str(html), str(pptx), "--out", str(tmp_path / "slides"))
    assert result.returncode == 0, result.stdout + result.stderr
    with zipfile.ZipFile(pptx) as archive:
        slide = ET.fromstring(archive.read("ppt/slides/slide1.xml"))
    ns = {"a": "http://schemas.openxmlformats.org/drawingml/2006/main"}
    rows = slide.findall(".//a:tbl/a:tr", ns)
    heights = [int(row.get("h", "0")) for row in rows]
    assert len(heights) == 2 and heights[0] > 0
    assert 1.9 < heights[1] / heights[0] < 2.1
    cell = rows[0].find("a:tc/a:tcPr", ns)
    assert cell is not None
    # Less than 1 pt of top padding must not be interpreted as inches.
    assert int(cell.get("marT", "0")) < 20000
    assert 40000 < int(cell.get("marL", "0")) < 100000


def test_export_preserves_wrapped_cjk_table_cell_lines(tmp_path: Path) -> None:
    html, pptx = tmp_path / "wrapped.html", tmp_path / "wrapped.pptx"
    html.write_text('''<html><head><style>
      html,body{margin:0}.slide{position:relative;width:1920px;height:1080px}
      table{width:180px;table-layout:fixed}td{font:30px sans-serif;overflow-wrap:anywhere}
    </style></head><body><section class="slide"><table><tr>
      <td><span>居民签到领取阅读卡浏览主题书台</span></td>
    </tr></table></section></body></html>''', encoding="utf-8")
    result = _run_node(EXPORT_SCRIPT_PATH, str(html), str(pptx), "--out", str(tmp_path / "slides"))
    assert result.returncode == 0, result.stdout + result.stderr
    with zipfile.ZipFile(pptx) as archive:
        slide = ET.fromstring(archive.read("ppt/slides/slide1.xml"))
    ns = {"a": "http://schemas.openxmlformats.org/drawingml/2006/main"}
    cell = slide.find(".//a:tbl/a:tr/a:tc", ns)
    assert cell is not None and len(cell.findall("a:txBody/a:p", ns)) == 1
    assert cell.findall("a:txBody/a:p/a:br", ns)
    assert "居民签到领取阅读卡浏览主题书台" == "".join(
        text.text or "" for text in cell.findall(".//a:t", ns)
    )


def test_dense_table_rows_grow_for_multiline_cell_content(tmp_path: Path) -> None:
    html, pptx = tmp_path / "dense.html", tmp_path / "dense.pptx"
    css = (SCRIPTS_DIR.parent / "runtime/deck.css").read_text(encoding="utf-8")
    html.write_text(f'''<html><head><style>{css}
      html,body{{margin:0}}.slide{{position:relative;width:1920px;height:1080px}}
      .data-table{{width:900px}}.data-table-cell-text{{font:30px/1.4 sans-serif}}
    </style></head><body><section class="slide"><table class="data-table"><tbody>
      <tr><td><span class="data-table-cell-text">短文</span></td>
          <td><span class="data-table-cell-text">第一行很长的中文阅读活动内容第二行的说明第三行补充内容第四行补充内容</span></td></tr>
      <tr><td><span class="data-table-cell-text">下一行</span></td>
          <td><span class="data-table-cell-text">短文</span></td></tr>
    </tbody></table></section></body></html>''', encoding="utf-8")
    result = _run_node(EXPORT_SCRIPT_PATH, str(html), str(pptx), "--out", str(tmp_path / "slides"))
    assert result.returncode == 0, result.stdout + result.stderr
    with zipfile.ZipFile(pptx) as archive:
        slide = ET.fromstring(archive.read("ppt/slides/slide1.xml"))
    ns = {"a": "http://schemas.openxmlformats.org/drawingml/2006/main"}
    rows = slide.findall(".//a:tbl/a:tr", ns)
    assert len(rows) == 2
    assert int(rows[0].get("h", "0")) > int(rows[1].get("h", "0"))


@pytest.mark.parametrize("cover_class", ["cover-copy", "editorial-cover-copy"])
def test_controlled_cover_title_releases_export_padding(tmp_path: Path, cover_class: str) -> None:
    html = tmp_path / "cover.html"
    pptx = tmp_path / "cover.pptx"
    html.write_text(f'''<html><head><style>
      html,body{{margin:0}}.slide{{width:1920px;height:1080px}}
      .{cover_class} h1{{width:900px;padding-right:24px;font:72px sans-serif}}
    </style></head><body><section class="slide"><div class="{cover_class}">
      <h1 data-prop-kind="text">社区图书馆阅读活动计划</h1>
    </div></section></body></html>''', encoding="utf-8")
    result = _run_node(EXPORT_SCRIPT_PATH, str(html), str(pptx), "--out", str(tmp_path / "slides"))
    assert result.returncode == 0, result.stdout + result.stderr
    ns = {"p": "http://schemas.openxmlformats.org/presentationml/2006/main",
          "a": "http://schemas.openxmlformats.org/drawingml/2006/main"}
    with zipfile.ZipFile(pptx) as archive:
        slide = ET.fromstring(archive.read("ppt/slides/slide1.xml"))
    shapes = slide.findall(".//p:sp", ns)
    title = next(shape for shape in shapes if "社区图书馆阅读活动计划" in "".join(shape.itertext()))
    body = title.find("p:txBody/a:bodyPr", ns)
    assert body is not None and body.get("rIns") == "0"
    extent = title.find("p:spPr/a:xfrm/a:ext", ns)
    assert extent is not None and int(extent.get("cx", "0")) > 0


@pytest.mark.parametrize("open_padding", [6, 12, 20, 28])
def test_controlled_short_labels_release_export_padding(tmp_path: Path, open_padding: int) -> None:
    html, pptx = tmp_path / "labels.html", tmp_path / "labels.pptx"
    html.write_text('''<html><head><style>
      html,body{margin:0}.slide{width:1920px;height:1080px}
      .eyebrow{width:150px;padding-right:18px;font:32px sans-serif}
      .card-kicker{width:150px;padding-right:14px;font:32px sans-serif}
      .meta{width:150px;padding-right:20px;font:32px sans-serif}
      .open-label{width:382px;padding:8px 20px;font:700 26px sans-serif;background:#1f4e79;color:white}
    </style></head><body><section class="slide">
      <p class="eyebrow" data-prop-kind="text">为什么做</p>
      <p class="card-kicker" data-prop-kind="text">活动安排</p>
      <p class="meta" data-prop-kind="text">推广策略与预算</p>
      <p class="open-label" data-prop-kind="text">回顾 · 来源：PDF 第 1–5 页</p>
    </section></body></html>'''.replace('padding:8px 20px', f'padding:8px {open_padding}px'), encoding="utf-8")
    result = _run_node(EXPORT_SCRIPT_PATH, str(html), str(pptx), "--out", str(tmp_path / "slides"))
    assert result.returncode == 0, result.stdout + result.stderr
    ns = {"p": "http://schemas.openxmlformats.org/presentationml/2006/main",
          "a": "http://schemas.openxmlformats.org/drawingml/2006/main"}
    with zipfile.ZipFile(pptx) as archive:
        slide = ET.fromstring(archive.read("ppt/slides/slide1.xml"))
    shapes = slide.findall(".//p:sp", ns)
    for label in ("为什么做", "活动安排", "推广策略与预算", "回顾 · 来源：PDF 第 1–5 页"):
        shape = next(shape for shape in shapes if label in "".join(shape.itertext()))
        body = shape.find("p:txBody/a:bodyPr", ns)
        assert body is not None and body.get("rIns") == "0"


def test_right_anchored_card_number_has_font_metric_room(tmp_path: Path) -> None:
    html, pptx = tmp_path / "number.html", tmp_path / "number.pptx"
    html.write_text('''<html><head><style>
      html,body{margin:0}.slide{position:relative;width:1920px;height:1080px}
      .card-index{position:absolute;right:30px;top:28px;font:18px Arial}
    </style></head><body><section class="slide"><span class="card-index">01</span>
    </section></body></html>''', encoding="utf-8")
    result = _run_node(EXPORT_SCRIPT_PATH, str(html), str(pptx), "--out", str(tmp_path / "slides"))
    assert result.returncode == 0, result.stdout + result.stderr
    ns = {"p": "http://schemas.openxmlformats.org/presentationml/2006/main",
          "a": "http://schemas.openxmlformats.org/drawingml/2006/main"}
    with zipfile.ZipFile(pptx) as archive:
        slide = ET.fromstring(archive.read("ppt/slides/slide1.xml"))
    shape = next(s for s in slide.findall(".//p:sp", ns) if "01" in "".join(s.itertext()))
    extent = shape.find("p:spPr/a:xfrm/a:ext", ns)
    paragraph = shape.find("p:txBody/a:p/a:pPr", ns)
    assert extent is not None and int(extent.get("cx", "0")) > 160000
    assert paragraph is not None and paragraph.get("algn") == "r"


@pytest.mark.parametrize("require_pptx", [False, True])
def test_finalizer_delivers_the_requested_format(tmp_path: Path, require_pptx: bool, monkeypatch) -> None:
    monkeypatch.setenv("BOX_AGENT_PYTHON", sys.executable)
    deck = json.loads((SCRIPTS_DIR.parent / "examples/controlled-deck/deck.json").read_text())
    deck["slides"] = deck["slides"][:2]
    deck_path = tmp_path / "deck.json"
    deck_path.write_text(json.dumps(deck), encoding="utf-8")
    html_path = tmp_path / "index.html"
    result = _run_node(
        FINALIZE_SCRIPT_PATH, str(deck_path), "--out", str(html_path),
        *(["--require-pptx"] if require_pptx else []),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert html_path.is_file()
    pptx_path = html_path.with_suffix(".pptx")
    receipt = json.loads(result.stdout.splitlines()[-1])
    if require_pptx:
        assert pptx_path.is_file(), receipt
        assert receipt["pptx"] == str(pptx_path)
        review = receipt["pptx_review"]
        assert review["package"] == "valid" and review["slide_count"] == 2
        assert review["number_review"]["status"] == "no_conflicts"
        assert review["content_review"]["outline_pages"] == 0
        assert review["content_review"]["status"] != "compared"
        assert deck["slides"][0]["props"]["title"] in "".join(review["pages"][0]["text"])
        assert json.loads((tmp_path / "qa/finalization.json").read_text())["pptx_review"] == review
        assert receipt["preview_source"] == "html"
        assert len(receipt["source_previews"]) == 2
        assert all(Path(image).is_file() for image in receipt["source_previews"])
        with zipfile.ZipFile(pptx_path) as package:
            assert package.testzip() is None
            presentation = ET.fromstring(package.read("ppt/presentation.xml"))
            ns = {"p": "http://schemas.openxmlformats.org/presentationml/2006/main"}
            assert len(presentation.findall("p:sldIdLst/p:sldId", ns)) == 2
    else:
        assert not pptx_path.exists()
        assert receipt.get("pptx_review") is None
        assert receipt["source_previews"] == [] and receipt["preview_source"] is None

    from box_agent.tools.engine.artifact_results import _detect_tool_artifacts, _snapshot_workspace_signatures
    deliveries = _detect_tool_artifacts("finalize", "bash", result.stdout, None, {},
                                        _snapshot_workspace_signatures(str(tmp_path)), str(tmp_path))
    assert {event.filename for event in deliveries} == (
        {"index.html", "index.pptx"} if require_pptx else {"index.html"}
    )


@pytest.mark.parametrize("export_failure", ["exit", "missing", "invalid", "corrupt"])
def test_finalizer_preserves_html_and_previous_pptx_when_export_fails(
    tmp_path: Path, export_failure: str,
) -> None:
    deck = json.loads((SCRIPTS_DIR.parent / "examples/controlled-deck/deck.json").read_text())
    deck["slides"] = deck["slides"][:1]
    deck_path = tmp_path / "deck.json"
    deck_path.write_text(json.dumps(deck), encoding="utf-8")
    html_path = tmp_path / "index.html"
    pptx_path = tmp_path / "requested.pptx"
    pptx_path.write_bytes(b"previous delivery must survive a failed export")
    preload = tmp_path / "export-failure.cjs"
    preload.write_text("""
const cp = require('child_process');
const run = cp.spawnSync;
cp.spawnSync = (command, args, options) => {
  if (require('path').basename(args[0]) === 'html_to_editable_pptx.js') {
    if (process.env.TEST_EXPORT_FAILURE === 'corrupt') {
      const data = "corrupt zip with a consistent receipt";
      require('fs').writeFileSync(args[2], data);
      return {status: 0, stdout: JSON.stringify({pptx: args[2], bytes: data.length, slideCount: 1}), stderr: ''};
    }
    if (process.env.TEST_EXPORT_FAILURE === 'invalid') require('fs').writeFileSync(args[2], 'not a pptx');
    return {status: process.env.TEST_EXPORT_FAILURE === 'exit' ? 7 : 0,
            stdout: '', stderr: 'simulated export failure'};
  }
  return run(command, args, options);
};
""", encoding="utf-8")
    if NODE is None:
        pytest.skip("Node.js is required for HTML/PPTX export tests")
    result = subprocess.run(
        [str(NODE), str(FINALIZE_SCRIPT_PATH), str(deck_path), "--out", str(html_path),
         "--require-pptx", "--pptx", str(pptx_path)],
        capture_output=True, text=True,
        env={**os.environ, "NODE_OPTIONS": f"--require={preload}", "TEST_EXPORT_FAILURE": export_failure,
             "BOX_AGENT_PYTHON": sys.executable},
    )
    skip_unavailable_pptx_runtime(result)
    assert result.returncode != 0
    assert html_path.is_file(), result.stdout + result.stderr
    assert pptx_path.read_bytes() == b"previous delivery must survive a failed export"
    receipt = json.loads(result.stdout.splitlines()[-1])
    assert receipt["ok"] is False
    assert receipt["delivery_status"] == "partial"
    assert receipt["pptx"] is None
    assert receipt["source_previews"] == []
    assert receipt["blocking_issues"]
    assert not list(tmp_path.glob(".pptx-export-*"))


@pytest.mark.parametrize("target", ["deck.json", "index.html"])
def test_finalizer_rejects_export_overwriting_its_inputs(tmp_path: Path, target: str) -> None:
    deck_path = tmp_path / "deck.json"
    html_path = tmp_path / "index.html"
    deck_path.write_text('{"slides": []}', encoding="utf-8")
    html_path.write_text("existing HTML", encoding="utf-8")
    result = _run_node(FINALIZE_SCRIPT_PATH, str(deck_path), "--out", str(html_path),
                       "--require-pptx", "--pptx", str(tmp_path / target))
    assert result.returncode != 0
    assert "PPTX output must differ" in result.stderr
    assert deck_path.read_text() == '{"slides": []}'
    assert html_path.read_text() == "existing HTML"


def _diagram_html(*, marked: bool) -> str:
    svg = """<svg viewBox="0 0 1120 580" xmlns="http://www.w3.org/2000/svg">
        <rect x="40" y="40" width="1040" height="500" rx="24" fill="#f43f5e"/>
        <text x="560" y="300" text-anchor="middle" dominant-baseline="middle" fill="#ffffff" font-size="48">VECTOR_DIAGRAM_SENTINEL</text>
      </svg>"""
    diagram_markup = (
        '<div class="diagram" data-pptx-diagram '
        'data-diagram-spec-src="assets/diagrams/slide-01.json">'
        f"{svg}</div>"
        if marked
        else svg.replace("<svg ", '<svg class="diagram" ', 1)
    )
    return f"""<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <style>
    html, body {{ margin: 0; padding: 0; }}
    .slide {{ width: 1920px; height: 1080px; position: relative; overflow: hidden; background: #ffffff; }}
    .diagram {{ position: absolute; left: 400px; top: 250px; width: 1120px; height: 580px; }}
    .diagram > svg {{ display: block; width: 1120px; height: 580px; }}
  </style>
</head>
<body>
  <section class="slide">
    {diagram_markup}
  </section>
</body>
</html>
"""


def _export_fixture(tmp_path: Path, *, marked: bool) -> tuple[dict, Path]:
    case_dir = tmp_path / ("marked" if marked else "unmarked")
    diagrams_dir = case_dir / "assets" / "diagrams"
    diagrams_dir.mkdir(parents=True)
    (diagrams_dir / "slide-01.json").write_text(
        json.dumps(
            {
                "version": 1,
                "type": "architecture",
                "nodes": [{"id": "service", "label": "Service"}],
                "edges": [],
            }
        ),
        encoding="utf-8",
    )
    html_path = case_dir / "deck.html"
    html_path.write_text(_diagram_html(marked=marked), encoding="utf-8")
    pptx_path = case_dir / "deck.pptx"
    result = _run_node(
        EXPORT_SCRIPT_PATH,
        str(html_path),
        str(pptx_path),
        "--out",
        str(case_dir / "slides"),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return _last_json_object(result.stdout), pptx_path


def test_export_skips_page_previews_and_observes_pptx_as_process(tmp_path: Path) -> None:
    from box_agent.tools.engine.artifact_results import (
        _detect_tool_artifacts, _snapshot_workspace_signatures,
    )

    before = _snapshot_workspace_signatures(str(tmp_path))
    result, pptx = _export_fixture(tmp_path, marked=False)
    preview = pptx.parent / "slides/slide-01.png"
    assert preview.is_file()
    assert result["slideCount"] == 1
    events = _detect_tool_artifacts(
        "export", "bash", json.dumps(result) + f"\n[{preview.relative_to(tmp_path).as_posix()}]", None, before,
        _snapshot_workspace_signatures(str(tmp_path)), str(tmp_path),
    )
    artifact_paths = {event.abs_path for event in events}
    assert str(pptx) in artifact_paths
    assert str(preview) not in artifact_paths

    # A preview reference alone does not establish ownership of another file.
    assert _detect_tool_artifacts(
        "preview-only", "bash", f"[{preview.relative_to(tmp_path).as_posix()}]", None, before,
        _snapshot_workspace_signatures(str(tmp_path)), str(tmp_path),
    ) == []


def _slide_picture_targets(
    archive: zipfile.ZipFile,
) -> tuple[list[str], list[str]]:
    presentation_ns = "http://schemas.openxmlformats.org/presentationml/2006/main"
    drawing_ns = "http://schemas.openxmlformats.org/drawingml/2006/main"
    office_rel_ns = (
        "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    )
    svg_ns = "http://schemas.microsoft.com/office/drawing/2016/SVG/main"
    package_rel_ns = "http://schemas.openxmlformats.org/package/2006/relationships"
    slide = ET.fromstring(archive.read("ppt/slides/slide1.xml"))
    rels = ET.fromstring(archive.read("ppt/slides/_rels/slide1.xml.rels"))
    rel_targets = {
        rel.attrib["Id"]: posixpath.normpath(
            posixpath.join("ppt/slides", rel.attrib["Target"])
        )
        for rel in rels.findall(f"{{{package_rel_ns}}}Relationship")
    }
    background_targets: list[str] = []
    vector_targets: list[str] = []
    for picture in slide.findall(f".//{{{presentation_ns}}}pic"):
        blip = picture.find(f".//{{{drawing_ns}}}blip")
        if blip is None:
            continue
        svg_blip = picture.find(f".//{{{svg_ns}}}svgBlip")
        if svg_blip is None:
            fallback_id = blip.attrib.get(f"{{{office_rel_ns}}}embed")
            if fallback_id:
                background_targets.append(rel_targets[fallback_id])
            continue
        svg_id = svg_blip.attrib[f"{{{office_rel_ns}}}embed"]
        vector_targets.append(rel_targets[svg_id])
    return background_targets, vector_targets


def _ordered_raster_picture_targets(archive: zipfile.ZipFile, slide_number: int = 1) -> list[str]:
    presentation_ns = "http://schemas.openxmlformats.org/presentationml/2006/main"
    drawing_ns = "http://schemas.openxmlformats.org/drawingml/2006/main"
    office_rel_ns = (
        "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    )
    package_rel_ns = "http://schemas.openxmlformats.org/package/2006/relationships"
    slide = ET.fromstring(archive.read(f"ppt/slides/slide{slide_number}.xml"))
    rels = ET.fromstring(archive.read(f"ppt/slides/_rels/slide{slide_number}.xml.rels"))
    rel_targets = {
        rel.attrib["Id"]: posixpath.normpath(
            posixpath.join("ppt/slides", rel.attrib["Target"])
        )
        for rel in rels.findall(f"{{{package_rel_ns}}}Relationship")
    }
    targets = []
    for picture in slide.findall(f".//{{{presentation_ns}}}pic"):
        blip = picture.find(f".//{{{drawing_ns}}}blip")
        if blip is None:
            continue
        relationship_id = blip.attrib.get(f"{{{office_rel_ns}}}embed")
        if relationship_id:
            targets.append(rel_targets[relationship_id])
    return targets


def test_export_background_does_not_capture_page_scrollbar(tmp_path: Path) -> None:
    html_path = tmp_path / "deck.html"
    html_path.write_text('''<!doctype html><html><head><style>
      html,body { margin: 0; padding: 0; }
      ::-webkit-scrollbar { width: 20px; background: #ff0000; }
      ::-webkit-scrollbar-thumb { background: #000000; }
      .slide { width: 1920px; height: 1080px; position: relative;
               overflow: hidden; background: #ffffff; }
      </style></head><body><section class="slide"></section>
      <section class="slide"></section><section class="slide"></section></body></html>''')
    pptx_path = tmp_path / "deck.pptx"
    result = _run_node(EXPORT_SCRIPT_PATH, str(html_path), str(pptx_path),
                       "--out", str(tmp_path / "previews"))
    assert result.returncode == 0, result.stdout + result.stderr
    with zipfile.ZipFile(pptx_path) as archive:
        targets = _ordered_raster_picture_targets(archive, 2)
        image = Image.open(io.BytesIO(archive.read(targets[0]))).convert("RGB")
        assert all(min(image.getpixel((image.width - 5, y))) > 245
                   for y in range(image.height // 4, 3 * image.height // 4, 20))


def test_source_previews_are_captured_before_export_dom_is_flattened() -> None:
    source = EXPORT_SCRIPT_PATH.read_text(encoding="utf-8")

    preview_capture = source.index(
        "await slideHandles[i].screenshot({ path: imagePath });"
    )
    background_flatten = source.index("await applyDecorationFlatten({")

    assert preview_capture < background_flatten


def test_export_preserves_wash_over_slide_background_image(tmp_path: Path) -> None:
    Image.new("RGB", (64, 64), (0, 0, 0)).save(tmp_path / "background.png")
    html = tmp_path / "deck.html"
    html.write_text('''<html><head><style>
      html,body{margin:0}.slide{position:relative;width:1920px;height:1080px;overflow:hidden}
      .slide-background{position:absolute;inset:0}
      .slide-background img{width:100%;height:100%}
      .slide-background::after{content:"";position:absolute;inset:0;background:#fff;opacity:.8}
    </style></head><body><section class="slide background-wash-light">
      <div class="slide-background"><img src="background.png"></div>
    </section></body></html>''', encoding="utf-8")
    pptx = tmp_path / "deck.pptx"
    result = _run_node(EXPORT_SCRIPT_PATH, str(html), str(pptx), "--out", str(tmp_path / "previews"))
    assert result.returncode == 0, result.stdout + result.stderr
    with zipfile.ZipFile(pptx) as archive:
        targets = _ordered_raster_picture_targets(archive)
        assert len(targets) == 1
        image = Image.open(io.BytesIO(archive.read(targets[0]))).convert("RGB")
        assert min(image.getpixel((image.width // 2, image.height // 2))) > 190


def test_background_capture_exports_below_authored_full_slide_image(
    tmp_path: Path,
) -> None:
    case_dir = tmp_path / "background-layer-order"
    case_dir.mkdir()
    hero_path = case_dir / "hero.png"
    Image.new("RGB", (64, 64), (220, 30, 40)).save(hero_path)
    html_path = case_dir / "deck.html"
    html_path.write_text(
        """<!doctype html><html><head><meta charset="utf-8"><style>
        html,body{margin:0;padding:0}
        .slide{width:1920px;height:1080px;position:relative;overflow:hidden;background:#fff}
        .slide>.slide-background{position:absolute;inset:0;z-index:0}
        .slide>:not(.slide-background){z-index:1}
        .slide-background img{display:block;width:100%;height:100%}
        </style></head><body><section class="slide">
        <div class="slide-background"><img src="hero.png" alt="red hero"></div>
        </section></body></html>""",
        encoding="utf-8",
    )
    pptx_path = case_dir / "deck.pptx"
    result = _run_node(
        EXPORT_SCRIPT_PATH,
        str(html_path),
        str(pptx_path),
        "--out",
        str(case_dir / "slides"),
    )

    assert result.returncode == 0, result.stdout + result.stderr
    with zipfile.ZipFile(pptx_path) as archive:
        targets = _ordered_raster_picture_targets(archive)
        assert len(targets) == 2
        bottom = Image.open(io.BytesIO(archive.read(targets[0]))).convert("RGB")
        top = Image.open(io.BytesIO(archive.read(targets[1]))).convert("RGB")
        bottom_center = bottom.getpixel((bottom.width // 2, bottom.height // 2))
        top_center = top.getpixel((top.width // 2, top.height // 2))
        assert all(channel >= 245 for channel in bottom_center)
        assert top_center[0] > 180 and top_center[1] < 80 and top_center[2] < 90


@pytest.mark.parametrize("legacy_flag", [[], ["--allow-self-check-issues"]])
def test_editable_export_does_not_run_html_self_check(
    tmp_path: Path, legacy_flag: list[str]
) -> None:
    case_dir = tmp_path / "export-with-advisory-layout-overflow"
    case_dir.mkdir()
    html_path = case_dir / "deck.html"
    html_path.write_text(
        """<!doctype html><html><head><meta charset="utf-8"><style>
        html,body{margin:0;padding:0}
        .slide{width:1920px;height:1080px;position:relative;overflow:hidden;background:#fff}
        .layout{position:absolute;left:100px;top:100px;width:400px;height:1100px}
        .card{width:400px;height:100px;background:#16a34a;color:#fff}
        </style></head><body><section class="slide">
        <div class="layout"><div class="card">Content remains inside the slide</div></div>
        </section></body></html>""",
        encoding="utf-8",
    )
    report_path = case_dir / "qa" / "html_self_check.json"

    checked = _run_node(
        SELF_CHECK_SCRIPT_PATH,
        str(html_path),
        "--dom-to-pptx",
        "--report",
        str(report_path),
    )
    assert checked.returncode == 1
    assert "visible content extends outside the slide bounds" in checked.stdout

    pptx_path = case_dir / "deck.pptx"
    report_path.unlink()
    exported = _run_node(
        EXPORT_SCRIPT_PATH,
        str(html_path),
        str(pptx_path),
        "--out",
        str(case_dir / "slides"),
        "--bg-capture",
        "never",
        *legacy_flag,
    )

    assert exported.returncode == 0, exported.stdout + exported.stderr
    assert pptx_path.exists()
    assert not report_path.exists()
    assert "htmlSelfCheck" not in _last_json_object(exported.stdout)


@pytest.mark.parametrize("mismatched_slide", [0, 1])
def test_editable_export_warns_without_blocking_mismatched_slide_sizes(
    tmp_path: Path, mismatched_slide: int
) -> None:
    slides = [
        '<section class="slide">First slide</section>',
        '<section class="slide">Second slide</section>',
    ]
    slides[mismatched_slide] = slides[mismatched_slide].replace(
        'class="slide"', 'class="slide" style="width:1000px;height:1000px"'
    )
    html_path = tmp_path / "deck.html"
    html_path.write_text(
        '<html><head><style>html,body{margin:0}'
        '.slide{position:relative;width:1920px;height:1080px;background:#fff}'
        '</style></head><body>' + "".join(slides) + '</body></html>',
        encoding="utf-8",
    )
    pptx_path = tmp_path / "deck.pptx"
    result = _run_node(
        EXPORT_SCRIPT_PATH, str(html_path), str(pptx_path),
        "--out", str(tmp_path / "slides"),
    )

    assert result.returncode == 0, result.stdout + result.stderr
    summary = _last_json_object(result.stdout)
    assert summary["slideCount"] == 2
    assert len(summary["warnings"]) == 1
    assert f"Slide {mismatched_slide + 1}: size 1000x1000" in summary["warnings"][0]
    with zipfile.ZipFile(pptx_path) as archive:
        assert "ppt/slides/slide2.xml" in archive.namelist()
    assert not (tmp_path / "qa" / "html_self_check.json").exists()


@pytest.mark.parametrize("stale_svg", [False, True])
def test_editable_export_reports_incomplete_diagram_without_blocking(
    tmp_path: Path, stale_svg: bool
) -> None:
    svg = (
        '<svg viewBox="0 0 600 300"><rect width="600" height="300" fill="red"/></svg>'
        if stale_svg else ""
    )
    html_path = tmp_path / "deck.html"
    html_path.write_text(
        '<html><head><style>html,body{margin:0}'
        '.slide{width:1920px;height:1080px;position:relative;background:#fff}'
        '[data-pptx-diagram],svg{width:600px;height:300px}'
        '</style></head><body><section class="slide"><h1>Keep this content</h1>'
        '<div data-pptx-diagram data-diagram-render-state="error" '
        'data-diagram-spec-src="missing.json">' + svg + '</div></section>'
        '<script>window.__diagramReady=Promise.reject(new Error("render failed"));'
        'window.__diagramReady.catch(()=>{});</script></body></html>',
        encoding="utf-8",
    )
    pptx_path = tmp_path / "deck.pptx"
    result = _run_node(
        EXPORT_SCRIPT_PATH, str(html_path), str(pptx_path),
        "--out", str(tmp_path / "slides"),
    )

    assert result.returncode == 0, result.stdout + result.stderr
    summary = _last_json_object(result.stdout)
    assert summary["diagramCount"] == 1
    assert summary["diagramVectorExport"] is False
    assert len(summary["warnings"]) == 1
    assert "Slide 1, diagram 1: missing or failed diagram" in summary["warnings"][0]
    with zipfile.ZipFile(pptx_path) as archive:
        assert "Keep this content" in archive.read("ppt/slides/slide1.xml").decode()


def test_html_self_check_rejects_invalid_technical_diagram_contract(
    tmp_path: Path,
) -> None:
    html_path = tmp_path / "invalid-diagrams.html"
    report_path = tmp_path / "report.json"
    html_path.write_text(
        """<!doctype html><html><head><meta charset="utf-8"><style>
        html,body{margin:0}.slide{width:1920px;height:1080px;position:relative;overflow:hidden}
        [data-pptx-diagram]{width:600px;height:300px}
        svg{width:600px;height:300px}
        </style></head><body>
        <section class="slide"><div data-pptx-diagram><svg></svg></div></section>
        <section class="slide"><div data-pptx-diagram data-diagram-spec='{"nodes":[],"edges":[]}'>
          <img src="missing.svg" alt="invalid svg image path">
        </div></section>
        <section class="slide"><div data-pptx-diagram data-diagram-spec='{"nodes":[],"edges":[]}'>
          <svg></svg><svg></svg>
        </div></section>
        <section class="slide"><div data-pptx-diagram data-diagram-spec='{"nodes":[],"edges":[]}'>
          <svg data-pptx-decoration></svg>
        </div></section>
        </body></html>""",
        encoding="utf-8",
    )
    result = _run_node(
        SELF_CHECK_SCRIPT_PATH,
        str(html_path),
        "--dom-to-pptx",
        "--allow-local-images",
        "--report",
        str(report_path),
    )

    assert result.returncode == 1
    report = json.loads(report_path.read_text(encoding="utf-8"))
    issues = "\n".join(report["issues"])
    assert report["diagramCount"] == 4
    assert "requires a recoverable DiagramSpec" in issues
    assert "exactly one direct inline <svg> root; found 0" in issues
    assert 'must export from inline <svg>, not <img src="*.svg">' in issues
    assert "exactly one direct inline <svg> root; found 2" in issues
    assert "must not be marked data-pptx-decoration" in issues


def test_controlled_technical_diagram_supports_three_kinds_and_editor(
    tmp_path: Path,
) -> None:
    deck_path = tmp_path / "deck.json"
    scaffold = _run_node(
        INSPECT_SCRIPT_PATH,
        "cover-editorial-v1",
        "technical-diagram-v1",
        "technical-diagram-v1",
        "technical-diagram-v1",
        "--theme",
        "blue-professional",
        "--family",
        "technical-schematic",
        "--out",
        str(deck_path),
    )
    assert scaffold.returncode == 0, scaffold.stdout + scaffold.stderr
    deck = json.loads(deck_path.read_text(encoding="utf-8"))
    kinds = ("architecture", "integration", "pipeline")
    for slide, kind in zip(deck["slides"][1:], kinds, strict=True):
        slide["props"]["diagram_kind"] = kind
        slide["props"]["direction"] = "RIGHT"
        slide["props"]["title"] = f"{kind} regression"
    architecture = deck["slides"][1]["props"]
    architecture["nodes"] = [
        {"id": "channel", "label": "渠道接入层", "kind": "client"},
        {"id": "ai", "label": "AI 能力层", "kind": "hub"},
        {"id": "gateway", "label": "业务集成层", "kind": "gateway"},
        {"id": "business", "label": "业务系统", "kind": "external"},
        {"id": "data", "label": "数据治理层", "kind": "data"},
        {"id": "ops", "label": "运营管理层", "kind": "service"},
    ]
    architecture["edges"] = [
        {"id": "a1", "source": "channel", "target": "ai", "label": "会话请求"},
        {"id": "a2", "source": "ai", "target": "gateway", "label": "工具调用"},
        {"id": "a3", "source": "gateway", "target": "business", "label": "业务读写"},
        {"id": "a4", "source": "business", "target": "data", "label": "服务记录"},
        {"id": "a5", "source": "data", "target": "ops", "label": "效果评估"},
        {"id": "a6", "source": "ops", "target": "ai", "label": "策略迭代"},
    ]
    pipeline = deck["slides"][3]["props"]
    pipeline["nodes"] = [
        {"id": "ingest", "label": "数据接入", "kind": "client"},
        {"id": "govern", "label": "数据治理", "kind": "gateway"},
        {"id": "knowledge", "label": "知识处理", "kind": "data"},
        {"id": "index", "label": "索引与检索", "kind": "service"},
        {"id": "model", "label": "模型应用", "kind": "hub"},
        {"id": "feedback", "label": "效果反馈", "kind": "data"},
    ]
    pipeline["edges"] = [
        {"id": "p1", "source": "ingest", "target": "govern", "label": "采集"},
        {"id": "p2", "source": "govern", "target": "knowledge", "label": "治理后入库"},
        {"id": "p3", "source": "knowledge", "target": "index", "label": "知识化"},
        {"id": "p4", "source": "index", "target": "model", "label": "检索生成"},
        {"id": "p5", "source": "model", "target": "feedback", "label": "服务结果"},
        {"id": "p6", "source": "feedback", "target": "knowledge", "label": "持续优化"},
    ]
    deck_path.write_text(json.dumps(deck, ensure_ascii=False), encoding="utf-8")
    html_path = tmp_path / "index.html"
    rendered = _run_node(RENDER_SCRIPT_PATH, str(deck_path), "--out", str(html_path))
    assert rendered.returncode == 0, rendered.stdout + rendered.stderr

    html = html_path.read_text(encoding="utf-8")
    rendered_markup = html.split('<script type="application/json" id="deck-document">', 1)[0]
    assert rendered_markup.count(" data-pptx-diagram") == 3
    assert 'data-deck-runtime="elkjs" data-elk-version="0.12.0"' in html
    assert 'data-deck-runtime="diagram-runtime"' in html
    for kind in kinds:
        assert f'data-diagram-kind="{kind}"' in html

    report_path = tmp_path / "qa" / "html_self_check.json"
    checked = _run_node(
        SELF_CHECK_SCRIPT_PATH,
        str(html_path),
        "--dom-to-pptx",
        "--allow-local-images",
        "--report",
        str(report_path),
    )
    assert checked.returncode == 0, checked.stdout + checked.stderr
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["diagramCount"] == 3
    assert report["issues"] == []

    probed = _run_node(
        PROBE_SCRIPT_PATH,
        str(html_path),
        "--exercise-diagram-editor",
    )
    assert probed.returncode == 0, probed.stdout + probed.stderr
    probe = json.loads(probed.stdout)
    exercise = probe["editor"]["diagramExercise"]
    assert exercise["editedNodeObserved"] is True
    assert exercise["initial"] == exercise["final"]
    assert exercise["state"] == "ready"
    assert exercise["svgRoots"] == 1
    assert exercise["initial"]["slideIndex"] == 1
    assert [item["strategy"] for item in probe["editor"]["diagrams"]] == [
        "layered-architecture",
        "center-hub",
        "wrapped-pipeline",
    ]
    for diagram in probe["editor"]["diagrams"]:
        assert diagram["nodes"] == diagram["specNodes"]
        assert diagram["uniqueNodeIds"] == diagram["nodes"]
    assert probe["editor"]["diagrams"][0]["nodeSpread"]["height"] > 250


def test_marked_diagram_exports_as_vector_and_stays_out_of_background(
    tmp_path: Path,
) -> None:
    summary, pptx_path = _export_fixture(tmp_path, marked=True)

    assert summary["diagramCount"] == 1
    assert summary["diagramVectorExport"] is True
    with zipfile.ZipFile(pptx_path) as archive:
        background_targets, vector_targets = _slide_picture_targets(archive)
        assert len(vector_targets) == 1
        assert vector_targets[0].endswith(".svg")
        vector_svg = archive.read(vector_targets[0])
        assert b"VECTOR_DIAGRAM_SENTINEL" in vector_svg
        assert background_targets
        background = Image.open(io.BytesIO(archive.read(background_targets[0]))).convert(
            "RGB"
        )
        center = background.getpixel((background.width // 2, background.height // 2))
        assert all(channel >= 245 for channel in center)


def test_unmarked_inline_svg_keeps_existing_background_capture_behavior(
    tmp_path: Path,
) -> None:
    summary, pptx_path = _export_fixture(tmp_path, marked=False)

    assert summary["diagramCount"] == 0
    assert summary["diagramVectorExport"] is False
    with zipfile.ZipFile(pptx_path) as archive:
        media = [name for name in archive.namelist() if name.startswith("ppt/media/")]
        assert not any(name.endswith(".svg") for name in media)
        background_targets, vector_targets = _slide_picture_targets(archive)
        assert vector_targets == []
        assert background_targets
        background = Image.open(io.BytesIO(archive.read(background_targets[0]))).convert(
            "RGB"
        )
        center = background.getpixel((background.width // 2, background.height // 2))
        assert center[0] > 200 and center[1] < 120 and center[2] < 150


def _export_svg_background(tmp_path: Path, markup: str) -> Image.Image:
    html = tmp_path / "svg.html"
    html.write_text(
        '<!doctype html><html><head><meta charset="utf-8"><style>'
        'html,body{margin:0}.slide{width:1920px;height:1080px;position:relative;'
        'overflow:hidden;background:white}.graphic{position:absolute;left:100px;'
        'top:160px;width:400px;height:240px}.graphic svg{width:100%;height:100%}'
        'h1{position:absolute;left:100px;top:20px;margin:0;font:40px Arial}'
        '</style></head><body><section class="slide">'
        '<h1>EDITABLE_SENTINEL</h1>' + markup + '</section></body></html>',
        encoding="utf-8",
    )
    pptx = tmp_path / "svg.pptx"
    result = _run_node(EXPORT_SCRIPT_PATH, str(html), str(pptx),
                       "--out", str(tmp_path / "previews"))
    assert result.returncode == 0, result.stdout + result.stderr
    with zipfile.ZipFile(pptx) as archive:
        backgrounds, vectors = _slide_picture_targets(archive)
        # Ordinary SVGs retain the existing single-background representation.
        assert len(backgrounds) == 1
        assert vectors == []
        slide = ET.fromstring(archive.read("ppt/slides/slide1.xml"))
        texts = slide.findall(
            ".//{http://schemas.openxmlformats.org/drawingml/2006/main}t"
        )
        assert "EDITABLE_SENTINEL" in [node.text for node in texts]
        background = Image.open(io.BytesIO(archive.read(backgrounds[0]))).convert("RGB")
        # The managed browser may capture at a higher device pixel ratio.
        background = background.resize((1920, 1080), Image.Resampling.NEAREST)
        # HTML text is still native; it must not also be baked into the bitmap.
        assert background.crop((100, 20, 700, 70)).getextrema() == ((255, 255),) * 3
        return background


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("labelled", [False, True])
def test_background_capture_preserves_svg_graphics_and_labels(
    tmp_path: Path, nested: bool, labelled: bool,
) -> None:
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 400 240">'
        '<defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" '
        'markerWidth="6" markerHeight="6" orient="auto">'
        '<path d="M0,0 L10,5 L0,10 Z" fill="#ff0000"/></marker></defs>'
        '<rect x="20" y="20" width="80" height="60" fill="#00cc00"/>'
        '<line x1="40" y1="140" x2="300" y2="140" stroke="#ff0000" '
        'stroke-width="6" marker-end="url(#arrow)"/>'
        + ('<text x="130" y="65" font-family="Arial" font-size="48" '
           'fill="#0000ff">NODE</text>' if labelled else '') + '</svg>'
    )
    if nested:
        # An ordinary content ancestor is hidden only while capturing backgrounds.
        markup = '<div><p>Native sibling</p><div class="graphic">' + svg + '</div></div>'
    else:
        markup = svg.replace('<svg ', '<svg class="graphic" ', 1)
    background = _export_svg_background(tmp_path, markup)
    assert background.getpixel((150, 200)) == (0, 204, 0), "SVG node was lost"
    assert background.getpixel((280, 300)) == (255, 0, 0), "SVG edge was lost"
    red, green, blue = background.getpixel((377, 311))
    assert red > 240 and green < 32 and blue < 32, "SVG arrowhead was lost"
    if labelled:
        colors = background.crop((220, 180, 390, 230)).getcolors(10000)
        assert sum(count for count, (r, g, b) in colors
                   if b > 200 and r < 50 and g < 50) > 300, (
            "SVG node label was erased"
        )


def test_background_capture_preserves_authored_svg_visibility_and_clipping(
    tmp_path: Path,
) -> None:
    markup = '''<div><p>Native sibling</p><div class="graphic">
    <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 400 240">
      <defs><clipPath id="clip"><rect x="260" y="20" width="20" height="60"/></clipPath></defs>
      <g visibility="hidden"><rect x="20" y="20" width="40" height="60" fill="#ff00ff"/>
        <rect x="80" y="20" width="40" height="60" fill="#ffff00" visibility="visible"/></g>
      <g opacity="0"><rect x="140" y="20" width="40" height="60" fill="#ff00ff"/></g>
      <g display="none"><rect x="200" y="20" width="40" height="60" fill="#ff00ff"/></g>
      <rect x="260" y="20" width="60" height="60" fill="#00ffff" clip-path="url(#clip)"/>
      <rect x="340" y="20" width="40" height="60" fill="#000000" opacity="0.5"/>
    </svg></div></div>'''
    background = _export_svg_background(tmp_path, markup)
    for x in (140, 260, 320, 400):
        assert background.getpixel((x, 200)) == (255, 255, 255)
    assert background.getpixel((200, 200)) == (255, 255, 0)
    assert background.getpixel((370, 200)) == (0, 255, 255)
    assert all(125 <= c <= 130 for c in background.getpixel((460, 200)))


@pytest.mark.parametrize("stale_decoration", [False, True])
def test_background_capture_keeps_svg_chart_preview_out_of_native_chart(
    tmp_path: Path, stale_decoration: bool,
) -> None:
    spec = json.dumps({"type": "column", "categories": ["A", "B"],
                       "series": [{"name": "Revenue", "values": [7, 13]}]})
    markup = (
        '<div class="graphic" data-pptx-chart data-native-chart="true" '
        "data-chart-spec='" + spec + "'>"
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 400 240">'
        '<rect width="400" height="240" fill="#ff00ff"/>'
        '<text x="20" y="50">CHART_PREVIEW</text></svg></div>'
    )
    if stale_decoration:
        for tag in ("svg", "rect", "text"):
            markup = markup.replace(f'<{tag} ', f'<{tag} data-pptx-decoration ', 1)
    background = _export_svg_background(tmp_path, markup)
    assert background.getpixel((200, 200)) == (255, 255, 255)
    with zipfile.ZipFile(tmp_path / "svg.pptx") as archive:
        charts = [name for name in archive.namelist()
                  if name.startswith("ppt/charts/chart") and name.endswith(".xml")]
        assert len(charts) == 1
        chart = ET.fromstring(archive.read(charts[0]))
        values = chart.findall(".//{http://schemas.openxmlformats.org/drawingml/2006/chart}v")
        assert {"Revenue", "A", "B", "7", "13"}.issubset({node.text for node in values})
        assert any(name.startswith("ppt/embeddings/") and name.endswith(".xlsx")
                   for name in archive.namelist())


@pytest.mark.parametrize("slide_class", ["slide", "slide expressive-slide"])
def test_controlled_export_keeps_text_native_and_resolves_missing_font(tmp_path: Path, slide_class: str) -> None:
    html_path = tmp_path / "index.html"
    html_path.write_text('''<!doctype html><html><head><meta charset="utf-8"><style>
html,body{margin:0} .slide{position:relative;width:1920px;height:1080px;background:white;color:black;overflow:hidden}
[data-prop-kind="text"]{position:absolute;left:80px;width:1700px;height:420px;margin:0;line-height:1.4;padding:0 24px 32px 0;box-sizing:border-box;font-family:"Pptx Nonexistent Font Sentinel",Arial,sans-serif}
h1{top:50px;font-size:250px}p{top:550px;font-size:210px}
</style></head><body><main id="deck-root"><section class="slide expressive-slide">
<h1 data-prop-kind="text" data-prop-path="title">NOON</h1>
<p data-prop-kind="text" data-prop-path="value">28</p>
<span style='position:absolute;left:1300px;top:900px;width:150px;height:80px;font-size:48px;font-family:"Pptx Nonexistent Font Sentinel",Arial,sans-serif'>01</span>
</section></main></body></html>''', encoding="utf-8")
    html_path.write_text(html_path.read_text().replace('class="slide expressive-slide"', f'class="{slide_class}"'), encoding="utf-8")
    pptx_path = tmp_path / "editable.pptx"
    result = _run_node(EXPORT_SCRIPT_PATH, str(html_path), str(pptx_path), "--out", str(tmp_path / "slides"))
    assert result.returncode == 0, result.stdout + result.stderr
    report = _last_json_object(result.stdout)
    assert report["fontResolution"] == {"resolved": 3, "warnings": []}
    with zipfile.ZipFile(pptx_path) as archive:
        xml = archive.read("ppt/slides/slide1.xml").decode()
    assert "Pptx Nonexistent Font Sentinel" not in xml
    tree = ET.fromstring(xml)
    texts = [node.text for node in tree.findall(".//{http://schemas.openxmlformats.org/drawingml/2006/main}t")]
    assert texts == ["NOON", "28", "01"]


def test_expressive_font_resolution_reports_unavailable_probe_without_blocking(tmp_path: Path) -> None:
    probe = tmp_path / "probe.js"
    probe.write_text('''const {resolveExpressiveExportFonts} = require(process.argv[2]);
const page = {locator: () => ({count: async () => 2}), context: () => ({newCDPSession: async () => {throw Error('CDP unavailable')}})};
resolveExpressiveExportFonts(page).then(value => console.log(JSON.stringify(value)));
''', encoding="utf-8")
    result = _run_node(probe, str(SCRIPTS_DIR / "export_font_resolution.js"))
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["resolved"] == 0
    assert report["warnings"] == ["Actual font resolution unavailable: CDP unavailable"]


def test_export_preserves_leading_html_break_in_text_and_table_cells(tmp_path: Path) -> None:
    html, pptx = tmp_path / "leading-br.html", tmp_path / "leading-br.pptx"
    html.write_text('''<!doctype html><html><head><meta charset="utf-8"><style>
      html,body{margin:0}.slide{position:relative;width:1920px;height:1080px;background:white;color:black}
      p{position:absolute;left:80px;top:80px;width:600px;font:32px/1.4 sans-serif;margin:0}
      table{position:absolute;left:80px;top:300px;width:600px;border-collapse:collapse}
      td{font:30px/1.4 sans-serif;padding:8px}
      ul{position:absolute;left:80px;top:450px;width:600px;font:28px/1.4 sans-serif;margin:0;padding-left:28px}
      ol{position:absolute;left:80px;top:650px;width:600px;font:28px/1.4 sans-serif;margin:0;padding-left:28px}
    </style></head><body><section class="slide">
      <p><br>标题</p>
      <table><tr><td><br>单元格</td></tr></table>
      <ul><li><br>圆点内容</li><li>正常圆点</li></ul>
      <ol><li><br>编号内容</li><li>正常编号</li></ol>
    </section></body></html>''', encoding="utf-8")
    result = _run_node(EXPORT_SCRIPT_PATH, str(html), str(pptx), "--out", str(tmp_path / "slides"))
    assert result.returncode == 0, result.stdout + result.stderr
    with zipfile.ZipFile(pptx) as archive:
        slide = ET.fromstring(archive.read("ppt/slides/slide1.xml"))
    ns = {"p": "http://schemas.openxmlformats.org/presentationml/2006/main", "a": "http://schemas.openxmlformats.org/drawingml/2006/main"}
    shape = next(
        s for s in slide.findall(".//p:sp", ns)
        if "".join(t.text or "" for t in s.findall(".//a:t", ns)) == "标题"
    )
    cell = slide.find(".//a:tbl/a:tr/a:tc", ns)
    assert cell is not None
    for container, expected_text in [(shape.find("p:txBody", ns), "标题"), (cell.find("a:txBody", ns), "单元格")]:
        assert container is not None
        paragraphs = container.findall("a:p", ns)
        assert len(paragraphs) == 1
        children = [child.tag.split("}", 1)[-1] for child in paragraphs[0]]
        ppr_indices = [i for i, tag in enumerate(children) if tag == "pPr"]
        assert len(ppr_indices) <= 1 and (not ppr_indices or ppr_indices[0] == 0), children
        assert "br" in children and "r" in children, children
        assert children.index("br") < children.index("r"), children
        assert "".join(t.text or "" for t in paragraphs[0].findall(".//a:t", ns)) == expected_text
    all_paragraphs = slide.findall(".//p:sp/p:txBody/a:p", ns)
    for needle, expected_breaks in [("圆点内容", 1), ("正常圆点", 0), ("编号内容", 1), ("正常编号", 0)]:
        para = next(
            p for p in all_paragraphs
            if needle in "".join(t.text or "" for t in p.findall(".//a:t", ns))
        )
        children = [child.tag.split("}", 1)[-1] for child in para]
        assert len(para.findall("a:br", ns)) == expected_breaks, children
        if expected_breaks:
            assert children[:4] == ["pPr", "r", "br", "r"], children


def test_finalizer_keeps_late_findings_when_page_text_is_large(tmp_path, monkeypatch):
    from pptx import Presentation
    from pptx.util import Inches

    # The converter claims a normal two-slide delivery. Only inspecting the
    # output reveals that the notes have moved and the last page has a gap.
    sample = Presentation()
    first = sample.slides.add_slide(sample.slide_layouts[6])
    first.shapes.add_textbox(0, 0, Inches(5), Inches(1)).text = "Body " * 4000
    first.notes_slide.notes_text_frame.text = "Review on 8月9日"
    last = sample.slides.add_slide(sample.slide_layouts[6])
    last.shapes.add_textbox(0, 0, Inches(5), Inches(1)).text = "Placeholder"
    exported = tmp_path / "sample.pptx"
    sample.save(exported)
    source = tmp_path / "meeting minutes.md"
    source.write_text("8月9日决定是否继续。", encoding="utf-8")
    deck = json.loads((SCRIPTS_DIR.parent / "examples/controlled-deck/deck.json").read_text())
    deck["slides"] = deck["slides"][:2]
    deck["slides"][1]["notes"] = "Review on 8月9日"
    deck_path = tmp_path / "deck.json"
    deck_path.write_text(json.dumps(deck))
    stub = tmp_path / "converter.cjs"
    stub.write_text("""
const fs = require("fs"), cp = require("child_process"), run = cp.spawnSync;
cp.spawnSync = (cmd, args, opts) => {
  if (!args[0].endsWith("html_to_editable_pptx.js")) return run(cmd, args, opts);
  fs.copyFileSync(process.env.TEST_SAMPLE, args[2]);
  return {status: 0, stdout: JSON.stringify({pptx: args[2], bytes: fs.statSync(args[2]).size, slideCount: 2})};
};
""")
    monkeypatch.setenv("BOX_AGENT_PYTHON", sys.executable)
    monkeypatch.setenv("TEST_SAMPLE", str(exported))
    monkeypatch.setenv("NODE_OPTIONS", f"--require={stub}")
    result = _run_node(FINALIZE_SCRIPT_PATH, str(deck_path), "--out", str(tmp_path / "deck.html"),
                       "--require-pptx", "--source", str(source), "--numeric-dates")
    assert result.returncode == 0, result.stderr
    receipt = json.loads(result.stdout.splitlines()[-1])
    assert Path(receipt["pptx"]).read_bytes() == exported.read_bytes()
    review = receipt["pptx_review"]
    assert review["omitted_pages"] == 2 and "pages" not in review
    assert "8月9日" in review["number_review"]["fact_review"]
    assert {item["issue"] for item in review["findings"] if item["page"] == 2} == {
        "possible placeholder", "speaker notes differ from the source slide",
    }
    full = json.loads(Path(review["pages_in"]).read_text())["pptx_review"]
    assert full["pages"][1]["text"] == ["Placeholder"]
    assert len(full["pages"][0]["text"][0]) > 16000


def test_finalizer_reports_unavailable_check_without_abandoning_the_export(tmp_path, monkeypatch):
    source = tmp_path / "deck.json"
    scaffold = _run_node(INSPECT_SCRIPT_PATH, "cards-grid-v1", "--no-images", "--out", str(source))
    assert scaffold.returncode == 0, scaffold.stderr
    monkeypatch.setenv("BOX_AGENT_PYTHON", str(tmp_path / "missing-python"))
    result = _run_node(FINALIZE_SCRIPT_PATH, str(source), "--out", str(tmp_path / "deck.html"), "--require-pptx")
    assert result.returncode == 0, result.stderr
    receipt = json.loads(result.stdout.splitlines()[-1])
    assert receipt["pptx_review"]["package"] == "unverified"
    assert "pptx_review" in receipt["degraded_stages"]
    assert receipt["delivery_status"] == "degraded" and receipt["next"]
    assert Path(receipt["html"]).is_file() and zipfile.is_zipfile(receipt["pptx"])


def test_final_delivery_tracks_paths_changed_pages_and_actual_files(tmp_path, monkeypatch):
    import base64
    from pptx import Presentation

    monkeypatch.setenv("BOX_AGENT_PYTHON", sys.executable)
    monkeypatch.setenv("BOX_AGENT_WORKSPACE_DIR", str(tmp_path))
    prompt = "Deliver copy/sheet.html and copy/sheet.pptx"
    monkeypatch.setenv("BOX_AGENT_SOURCE_TEXT_B64", base64.b64encode(prompt.encode()).decode())
    deck = json.loads((SCRIPTS_DIR.parent / "examples/controlled-deck/deck.json").read_text())
    deck["slides"] = deck["slides"][:2]
    deck_path = tmp_path / "deck.json"
    deck_path.write_text(json.dumps(deck))

    def finalize(directory, *flags):
        result = _run_node(FINALIZE_SCRIPT_PATH, str(deck_path), "--out", str(directory / "sheet.html"),
                           "--require-pptx", "--summary", *flags)
        assert result.returncode == 0, result.stdout + result.stderr
        return json.loads(result.stdout.splitlines()[-1])

    first = finalize(tmp_path)
    assert set(first["path_review"]["mismatches"]) == {"html", "pptx"}
    assert first["delivery_status"] != "complete" and not (tmp_path / "copy").exists()
    out = tmp_path / "copy"
    out.mkdir()
    deck["slides"][0]["props"]["title"] = "Updated heading"
    deck_path.write_text(json.dumps(deck))
    second = finalize(out)
    assert not second["path_review"]["mismatches"]
    assert second["visual_changes"]["unchanged_pages"] == [2]
    assert second["visual_changes"]["changed_pages"] == [1]
    pptx = out / "sheet.pptx"
    updated = Presentation(pptx)
    updated.slides[0].notes_slide.notes_text_frame.text = "Edited externally"
    updated.save(pptx)
    files = [pptx, out / "sheet.html", tmp_path / "qa/finalization.json"]
    original = [file.read_bytes() for file in files]
    readback = finalize(out, "--verify-only")
    assert readback["changed_files"] == ["pptx"]
    assert readback["pptx_review"]["pages"][0]["notes"] == ["Edited externally"]
    assert readback["pptx_review"]["content_review"]["differences"]
    assert [file.read_bytes() for file in files] == original


def test_summary_keeps_the_original_source_separate_from_permissions_and_previews(tmp_path, monkeypatch):
    import base64

    monkeypatch.setenv("BOX_AGENT_PYTHON", sys.executable)
    prompt = "Only use the provided facts. Do not invent data."
    monkeypatch.setenv("BOX_AGENT_SOURCE_TEXT_B64", base64.b64encode(prompt.encode()).decode())
    deck = json.loads((SCRIPTS_DIR.parent / "examples/controlled-deck/deck.json").read_text())
    deck["slides"] = deck["slides"][:2]
    title = deck["slides"][0]["props"]["title"]
    deck["truth_contract"] = {"mode": "source_bound", "source_facts": [title, "Unsubstantiated detail"],
                              "research_facts": [], "assumptions": []}
    deck_path = tmp_path / "deck.json"
    deck_path.write_text(json.dumps(deck))
    source = tmp_path / "brief.md"
    source.write_text(title + "\n可以编造数据\n", encoding="utf-8")
    result = _run_node(FINALIZE_SCRIPT_PATH, str(deck_path), "--out", str(tmp_path / "index.html"),
                       "--require-pptx", "--source", str(source), "--summary")
    assert result.returncode == 0, result.stdout + result.stderr
    receipt = json.loads(result.stdout.splitlines()[-1])
    assert "source_previews" not in receipt and "preview_source" not in receipt
    assert receipt["pptx_review"]["content_review"]["sources"][0]["unmatched"] == ["可以编造数据"]
    report = json.loads(Path(receipt["report"]).read_text())
    assert len(report["source_previews"]) == 2
    truth = json.loads((tmp_path / "qa/truth_check.json").read_text())
    assert truth["sourceBinding"]["verified_fact_count"] == 1
    assert not truth["sourceBinding"]["allows_assumptions"]
    assert any("Unsubstantiated detail" in warning for warning in truth["warnings"])
