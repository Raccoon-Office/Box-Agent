"""Uploaded fonts retain their original family through real subsetting and PPTX export.

Install the Standard skill's Python requirements for font checks. Node checks use
PPTX_TEST_NODE_MODULES pointing to an npm-ci install of its locked exporter deps;
only temporary exporter copies receive a node_modules symlink.
"""

import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import struct
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile

import pytest


REPO = Path(__file__).resolve().parents[1]
SUITE = REPO / "box_agent/skills/presentation-suite"
STANDARD = SUITE / "skills/sn-ppt-standard"
FONTS = REPO / "box_agent/assets/fonts"
EMBEDDER = STANDARD / "scripts/export_pptx/lib/embed_fonts.py"


@pytest.fixture
def font_module(monkeypatch):
    pytest.importorskip("fontTools")
    monkeypatch.setenv("PPT_FONT_SOURCE_DIRS", str(FONTS))
    monkeypatch.setenv("PATH", str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
    return runpy.run_path(str(STANDARD / "scripts/font_bundle.py"))


def _upload(root, filename="BebasNeue-Regular.ttf", font_id="corporate", weight=400):
    source = root / "materials" / f"{font_id}.ttf"
    source.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(FONTS / filename, source)
    return {"id": font_id, "source_path": source.relative_to(root).as_posix(),
            "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
            "family": "Untrusted configured display name", "weight": weight}


def _config(root, fonts, roles=None, acknowledged=True):
    config = {"license_acknowledged": acknowledged, "fonts": fonts,
              "roles": roles or {"title": {"kind": "custom", "font_id": fonts[0]["id"]}}}
    (root / "materials/font-config.json").write_text(json.dumps(config))


def _bundle(root, module):
    pytest.importorskip("brotli", reason="Real WOFF2 subsetting requires fonttools[woff]")
    assert shutil.which("pyftsubset"), "Install the Standard skill's fonttools[woff] requirement"
    css = ":root {" + "".join(f"{token}: 'Noto Sans SC';" for token in module["DEFAULT_TOKENS"]) + "}"
    css = module["bundle_fonts"](root, css, ["<h1>Corporate Growth 2026</h1>"], scan_named_families=False)
    (root / "base.css").write_text(css)
    manifest = json.loads((root / "assets/fonts/manifest.json").read_text())
    return css, manifest


def test_upload_manifest_uses_original_name_table_and_keeps_registry_and_subset_alias(font_module, tmp_path):
    from fontTools.ttLib import TTFont

    upload = _upload(tmp_path)
    _config(tmp_path, [upload])
    css, manifest = _bundle(tmp_path, font_module)
    custom = next(face for face in manifest["faces"] if face["user_authorized"])
    assert custom["source_family"] == "Bebas Neue"
    assert manifest["token_families"]["--font-title"] == "User::corporate"
    assert custom["delivery_family"] == manifest["delivery_families"]["User::corporate"]
    assert custom["delivery_family"].startswith("Deck-")
    assert custom["delivery_family"] in css
    with TTFont(tmp_path / custom["path"]) as subset:
        assert subset["name"].getBestFamilyName() == custom["delivery_family"]
    assert custom["original_sha256"] == upload["sha256"]
    assert custom["source_path"] == upload["source_path"]
    assert custom["license"] == "user-provided"
    assert all(face["source_family"] == "Noto Sans SC" for face in manifest["faces"] if not face["user_authorized"])
    assert font_module["validate_font_bundle"](tmp_path) == []


@pytest.mark.parametrize("records, expected", [
    ([(1, 3, 1, 0x409, "Legacy Family"), (16, 3, 1, 0x409, "Typographic Family")], "Typographic Family"),
    ([(16, 3, 1, 0x804, "中文字体"), (16, 3, 1, 0x409, "English Family")], "English Family"),
    ([(16, 3, 1, 0x804, "中文字体")], "中文字体"),
    ([(16, 3, 1, 0x409, " "), (1, 3, 1, 0x409, "Legacy Family")], "Legacy Family"),
    ([(16, 3, 1, 0x409, "User::internal"), (1, 1, 0, 0, "Macintosh Family")], "Macintosh Family"),
    ([(16, 3, 1, 0x409, "Broken\ufffdName"), (1, 3, 1, 0x409, "Legacy Family")], "Legacy Family"),
])
def test_original_family_uses_valid_typographic_then_legacy_names(font_module, tmp_path, records, expected):
    from fontTools.ttLib import TTFont

    source = tmp_path / "misleading-filename.ttf"
    with TTFont(FONTS / "BebasNeue-Regular.ttf") as font:
        font["name"].names = []
        for name_id, platform, encoding, language, value in records:
            font["name"].setName(value, name_id, platform, encoding, language)
        font.save(source)
    metadata = font_module["_font_source_metadata"](str(source))
    assert metadata.get("source_family") == expected


@pytest.mark.parametrize("invalid", [None, "", "User::corporate", " deck-private ", "\ufffd", "\x00Font", "---"])
def test_original_font_without_usable_family_is_rejected(font_module, tmp_path, invalid):
    from fontTools.ttLib import TTFont

    source = tmp_path / "corporate.ttf"
    with TTFont(FONTS / "BebasNeue-Regular.ttf") as font:
        if invalid is None:
            del font["name"]
        else:
            font["name"].names = []
            font["name"].setName(invalid, 1, 3, 1, 0x409)
        font.save(source)
    with pytest.raises(ValueError, match="(?i)source font.*family.*name table"):
        font_module["_font_source_metadata"](str(source))


def test_upload_family_validation_preserves_authorization_hash_and_path_checks(font_module, tmp_path):
    upload = _upload(tmp_path)
    for updates, acknowledged, error in [
        ({}, False, "authorization"),
        ({"sha256": "0" * 64}, True, "hash mismatch"),
        ({"source_path": "../../outside.ttf"}, True, "escapes workspace"),
    ]:
        _config(tmp_path, [{**upload, **updates}], acknowledged=acknowledged)
        with pytest.raises(ValueError, match=error):
            font_module["_load_custom_config"](tmp_path)


def test_multiple_uploaded_weights_keep_same_original_family(font_module, tmp_path):
    uploads = [_upload(tmp_path, "IBMPlexMono-Regular.ttf", "regular", 400),
               _upload(tmp_path, "IBMPlexMono-SemiBold.ttf", "semibold", 600)]
    _config(tmp_path, uploads, {"title": {"kind": "custom", "font_id": "semibold"},
                              "body": {"kind": "custom", "font_id": "regular"}})
    _, manifest = _bundle(tmp_path, font_module)
    custom = [face for face in manifest["faces"] if face["user_authorized"]]
    assert {face["source_family"] for face in custom} == {"IBM Plex Mono"}
    assert {face["weight"] for face in custom} == {"400", "600"}
    assert len({face["delivery_family"] for face in custom}) == 2


def _embedded_styles(root, family, styles):
    from fontTools.ttLib import TTFont

    slots = runpy.run_path(str(EMBEDDER))["_subsets"](root.resolve(), {family: styles})[family]
    result = {}
    for slot, eot in slots.items():
        size, = struct.unpack_from("<I", eot, 4)
        with TTFont(io.BytesIO(eot[-size:])) as font:
            result[slot] = (font["OS/2"].usWeightClass, font["post"].italicAngle)
    return result


def test_pptx_keeps_upright_and_italic_outlines_in_either_manifest_order(font_module, tmp_path):
    uploads = [
        {**_upload(tmp_path, f"CrimsonPro-{style}.ttf", style), "subfamily": style}
        for style in ("Italic", "Regular")
    ]
    _config(tmp_path, uploads, {"title": {"kind": "custom", "font_id": "Italic"},
                                "body": {"kind": "custom", "font_id": "Regular"}})
    _, manifest = _bundle(tmp_path, font_module)
    expected = {0: (400, 0), 2: (400, -12)}
    assert _embedded_styles(tmp_path, "Crimson Pro", {0, 2}) == expected
    manifest["faces"].reverse()
    (tmp_path / "assets/fonts/manifest.json").write_text(json.dumps(manifest))
    assert _embedded_styles(tmp_path, "Crimson Pro", {0, 2}) == expected


def test_pptx_uses_exact_bold_instead_of_first_semibold_subset(font_module, tmp_path):
    (tmp_path / "materials").mkdir()
    _config(tmp_path, [], {"title": {"kind": "builtin", "family": "Barlow Condensed"}})
    _, manifest = _bundle(tmp_path, font_module)
    assert _embedded_styles(tmp_path, "Barlow Condensed", {1}) == {1: (700, 0)}
    # A missing preferred subset must not block a valid substitute.
    bold = next(face for face in manifest["faces"]
                if face["source_family"] == "Barlow Condensed" and face["weight"] == "700")
    (tmp_path / bold["path"]).unlink()
    assert _embedded_styles(tmp_path, "Barlow Condensed", {1}) == {1: (600, 0)}


@pytest.mark.parametrize("missing", [("brotli", "brotlicffi"), ("fontTools",)])
def test_pptx_survives_missing_optional_woff2_support(tmp_path, missing):
    # A deck with an existing web bundle can be exported on another machine.
    for module in missing:
        (tmp_path / f"{module}.py").write_text("raise ImportError('unavailable in this environment')\n")
    fonts = tmp_path / "assets/fonts"
    fonts.mkdir(parents=True)
    # Opening the WOFF2 signature already requires a decoder, before any tables are read.
    data = b"wOF2"
    (fonts / "title.woff2").write_bytes(data)
    face = {"source_family": "Bebas Neue", "path": "assets/fonts/title.woff2",
            "weight": "400", "license": "OFL-1.1", "sha256": hashlib.sha256(data).hexdigest()}
    (fonts / "manifest.json").write_text(json.dumps({"faces": [face]}))
    output = tmp_path / "existing.pptx"
    with zipfile.ZipFile(output, "w") as deck:
        deck.writestr("ppt/slides/slide1.xml", '<slide><run><latin typeface="Bebas Neue"/></run></slide>')
    original = output.read_bytes()
    result = subprocess.run([sys.executable, str(EMBEDDER), str(tmp_path), str(output)],
                            env={**os.environ, "PYTHONPATH": str(tmp_path)},
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert "[WARN]" in result.stderr and "WOFF2" in result.stderr
    assert output.read_bytes() == original


@pytest.mark.parametrize("family", [None, "", " User::corporate ", "Deck-old-subset", "\ufffd", "\x00Font", "---"])
def test_validation_rejects_legacy_bad_source_family_before_export(font_module, tmp_path, family):
    _config(tmp_path, [_upload(tmp_path)])
    _, manifest = _bundle(tmp_path, font_module)
    custom = next(face for face in manifest["faces"] if face["user_authorized"])
    custom["source_family"] = family
    (tmp_path / "assets/fonts/manifest.json").write_text(json.dumps(manifest))
    errors = font_module["validate_font_bundle"](tmp_path)
    assert any("source font family" in error and "rebuild" in error for error in errors), errors


def test_missing_uploaded_font_and_preferred_fallback_use_available_cjk_font(font_module, tmp_path, monkeypatch):
    upload = _upload(tmp_path)
    _config(tmp_path, [upload])
    (tmp_path / upload["source_path"]).unlink()
    fonts = tmp_path / "available"
    fonts.mkdir()
    shutil.copyfile(FONTS / "NotoSerifSC.ttf", fonts / "NotoSerifSC.ttf")
    monkeypatch.setitem(font_module["bundle_fonts"].__globals__, "_font_source_dirs", lambda: [fonts])

    css, manifest = _bundle(tmp_path, font_module)
    assert manifest["token_families"]["--font-title"] == "Noto Serif SC"
    assert {face["source_family"] for face in manifest["faces"]} == {"Noto Serif SC"}
    assert manifest["delivery_families"]["Noto Serif SC"] in css
    assert any("custom font source is missing" in warning for warning in manifest["font_warnings"])
    assert font_module["validate_font_bundle"](tmp_path) == []


def test_unavailable_subsetter_uses_system_fonts_without_broken_css_links(font_module, tmp_path, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _: None)
    css = font_module["bundle_fonts"](tmp_path, ':root { --font-title: "Noto Sans SC"; }', ["<h1>Yecla 新</h1>"])
    (tmp_path / "base.css").write_text(css)
    manifest = json.loads((tmp_path / "assets/fonts/manifest.json").read_text())
    assert manifest["faces"] == []
    assert "--font-title: sans-serif;" in css and "url(" not in css
    assert any("system fonts" in warning for warning in manifest["font_warnings"])
    assert font_module["validate_font_bundle"](tmp_path) == []


@pytest.fixture
def node_exporter(tmp_path):
    if not shutil.which("node"):
        pytest.skip("Node is required for the actual PPTX export regression")
    installed = os.environ.get("PPTX_TEST_NODE_MODULES")
    if not installed:
        pytest.skip("Set PPTX_TEST_NODE_MODULES to the exporter's locked npm-ci node_modules")
    dependencies = Path(installed).resolve()
    lock = json.loads((STANDARD / "scripts/export_pptx/package-lock.json").read_text())
    for name in ("pptxgenjs", "jszip", "playwright"):
        actual = json.loads((dependencies / name / "package.json").read_text())["version"]
        assert actual == lock["packages"][f"node_modules/{name}"]["version"]
    exporter = tmp_path / "exporter"
    shutil.copytree(STANDARD / "scripts/export_pptx/lib", exporter / "lib")
    (exporter / "node_modules").symlink_to(dependencies, target_is_directory=True)
    runner = exporter / "font-regression.mjs"
    runner.write_text("""
import assert from 'node:assert/strict';
import { buildPptx } from './lib/pptx_builder.mjs';
const [deck, primary, fallback] = process.argv.slice(2);
const styles = { color: 'rgb(0, 0, 0)', fontSize: '32px', fontFamily: `"${primary}", ${fallback}` };
const ir = { canvasWidth: 1600, canvasHeight: 900, ct: {
  tag: 'DIV', bounds: { x: 80, y: 80, w: 900, h: 150 }, styles, text: 'Corporate Growth 2026',
  textRuns: [{ text: 'Corporate Growth ', ...styles },
             { text: '2026', ...styles, fontFamily: 'Arial', fontWeight: '700' }],
} };
const original = JSON.stringify(ir);
const output = `${deck}/fonts.pptx`;
const result = await buildPptx([{ path: 'slide_01.html', ir }], deck, output);
assert.equal(result.successCount, 1);
assert.equal(result.failCount, 0);
assert.equal(JSON.stringify(ir), original, 'export must not mutate browser IR');
""")
    return runner


def _export(runner, root, primary, fallback="sans-serif"):
    result = subprocess.run(["node", str(runner), str(root), primary, fallback],
                            text=True, capture_output=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    with zipfile.ZipFile(root / "fonts.pptx") as pptx:
        for name in pptx.namelist():
            if name.endswith(".xml"):
                ET.fromstring(pptx.read(name))
        xml = ET.fromstring(pptx.read("ppt/slides/slide1.xml"))
    return {node.attrib["typeface"] for node in xml.iter() if "typeface" in node.attrib}


def test_real_uploaded_subset_exports_original_family_and_preserves_ir(font_module, node_exporter, tmp_path):
    upload = _upload(tmp_path)
    _config(tmp_path, [upload])
    _, manifest = _bundle(tmp_path, font_module)
    custom = next(face for face in manifest["faces"] if face["user_authorized"])
    families = _export(node_exporter, tmp_path, custom["delivery_family"])
    assert "Bebas Neue" in families
    assert "Arial" in families
    assert not any(name.startswith(("User::", "Deck-")) for name in families)
    with zipfile.ZipFile(tmp_path / "fonts.pptx") as deck:
        assert b'font typeface="Bebas Neue"' in deck.read("ppt/presentation.xml")
        assert len([name for name in deck.namelist() if name.endswith(".fntdata")]) == 1
    # An earlier browser bundle must not outlive a withdrawn authorization.
    _config(tmp_path, [upload], acknowledged=False)
    _export(node_exporter, tmp_path, custom["delivery_family"])
    with zipfile.ZipFile(tmp_path / "fonts.pptx") as deck:
        assert not any(name.endswith(".fntdata") for name in deck.namelist())


def test_pptx_does_not_embed_subsets_marked_restricted_or_outside_the_deck(
    font_module, node_exporter, tmp_path,
):
    from fontTools.ttLib import TTFont

    _, manifest = _bundle(tmp_path, font_module)
    face = manifest["faces"][0]
    path = tmp_path / face["path"]
    with TTFont(path) as font:
        font["OS/2"].fsType = 0x100
        font.save(path)
    face["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    (tmp_path / "assets/fonts/manifest.json").write_text(json.dumps(manifest))
    _export(node_exporter, tmp_path, face["delivery_family"])
    with zipfile.ZipFile(tmp_path / "fonts.pptx") as deck:
        assert not any(name.endswith(".fntdata") for name in deck.namelist())
    with TTFont(path) as font:
        font["OS/2"].fsType = 0
        font.save(tmp_path / "other.woff2")
    face["path"] = "assets/fonts/../../other.woff2"
    face["sha256"] = hashlib.sha256((tmp_path / "other.woff2").read_bytes()).hexdigest()
    (tmp_path / "assets/fonts/manifest.json").write_text(json.dumps(manifest))
    _export(node_exporter, tmp_path, face["delivery_family"])
    with zipfile.ZipFile(tmp_path / "fonts.pptx") as deck:
        assert not any(name.endswith(".fntdata") for name in deck.namelist())


@pytest.mark.parametrize("family", ["User::corporate", "Deck-old-subset", " user::corporate ", "", None])
def test_export_uses_css_fallback_for_invalid_legacy_source_family(node_exporter, tmp_path, family):
    fonts = tmp_path / "assets/fonts"
    fonts.mkdir(parents=True)
    (fonts / "manifest.json").write_text(json.dumps({"faces": [
        {"delivery_family": "Deck-test-font", "source_family": family}]}))
    families = _export(node_exporter, tmp_path, "Deck-test-font", fallback="serif")
    assert "Times New Roman" in families and "Deck-test-font" not in families


@pytest.mark.parametrize("family", ["Noto Sans SC", "Xiaolai", "Caveat", "Corporate, Inc", 'Corporate "Display"', r"Corporate\Display", "Corporate & Co"])
def test_export_preserves_valid_source_family_exactly(node_exporter, tmp_path, family):
    fonts = tmp_path / "assets/fonts"
    fonts.mkdir(parents=True)
    (fonts / "manifest.json").write_text(json.dumps({"faces": [
        {"delivery_family": "Deck-test-font", "source_family": family}]}))
    families = _export(node_exporter, tmp_path, "Deck-test-font")
    assert family in families
    assert "Arial" in families
    assert "Deck-test-font" not in families


@pytest.mark.parametrize("manifest", ["{broken", '{"faces":{}}', '{}'])
def test_export_uses_css_fallback_when_font_manifest_is_broken(node_exporter, tmp_path, manifest):
    fonts = tmp_path / "assets/fonts"
    fonts.mkdir(parents=True)
    (fonts / "manifest.json").write_text(manifest)
    families = _export(node_exporter, tmp_path, "Deck-test-font", fallback="serif")
    assert "Times New Roman" in families and "Deck-test-font" not in families


def test_export_skips_unmapped_private_alias_and_keeps_plain_fonts(node_exporter, tmp_path):
    assert "Arial" in _export(node_exporter, tmp_path, "Arial")
    (tmp_path / "fonts.pptx").unlink()
    families = _export(node_exporter, tmp_path, "Deck-missing", fallback='"Courier New"')
    assert "Courier New" in families and "Deck-missing" not in families


def test_standard_ppt_prefers_authorized_matching_face_in_configured_directory(font_module, tmp_path, monkeypatch):
    from box_agent.assets import project_fonts

    folder = tmp_path / "项目字体"
    folder.mkdir()
    source = folder / "正文.ttf"
    shutil.copyfile(FONTS / "NotoSansSC.ttf", source)
    font = {
        "id": "body",
        "source_path": "项目字体/正文.ttf",
        "sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
    }
    (tmp_path / "materials").mkdir()
    _config(tmp_path, [font])
    config = tmp_path / "materials/font-config.json"
    config.write_text(json.dumps({**json.loads(config.read_text()), "font_dir": folder.name}), encoding="utf-8")
    monkeypatch.setenv("BOX_AGENT_PROJECT_FONTS", project_fonts.__file__)
    monkeypatch.setattr(shutil, "which", lambda name: "/test/pyftsubset")

    def subset_stub(tool, path, target, *args):
        target.write_bytes(b"known face from " + str(path).encode())

    monkeypatch.setitem(font_module["_stage_family_faces"].__globals__, "_subset", subset_stub)
    font_module["bundle_fonts"](tmp_path, ":root {--font-sans: 'Noto Sans SC'}", ["<p>季度报告</p>"])
    manifest = json.loads((tmp_path / "assets/fonts/manifest.json").read_text())
    assert any(face["source_path"] == font["source_path"] and face["user_authorized"] for face in manifest["faces"])


@pytest.fixture
def remote_title(tmp_path, monkeypatch):
    """Simulate an isolated Runtime and an on-demand font using real OFL source bytes."""
    from box_agent.assets import project_fonts

    pytest.importorskip("brotli")
    assets = tmp_path / "runtime/assets"
    fonts = assets / "fonts"
    fonts.mkdir(parents=True)
    helper = shutil.copyfile(project_fonts.__file__, assets / "project_fonts.py")
    shutil.copyfile(FONTS / "NotoSansSC.ttf", fonts / "NotoSansSC.ttf")
    data = (FONTS / "BebasNeue-Regular.ttf").read_bytes()
    url = "https://cdn.example.org/BebasNeue-Regular.ttf"
    row = {"url": url, "aliases": ["测试标题"], "license": "OFL-1.1",
           "sha256": hashlib.sha256(data).hexdigest()}
    (fonts / "catalog.json").write_text(json.dumps({"fonts": {
        "Bebas Neue": row, "Kalam": {**row, "url": "https://cdn.example.org/unrequested.ttf"},
    }}))
    monkeypatch.delenv("PPT_FONT_SOURCE_DIRS", raising=False)
    monkeypatch.setenv("BOX_AGENT_PROJECT_FONTS", str(helper))
    monkeypatch.setenv("BOX_AGENT_PYTHON", sys.executable)
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path / "profile"))
    (tmp_path / "materials").mkdir()
    _config(tmp_path, [], {"title": {"kind": "builtin", "family": "Bebas Neue"}})
    return url, data


def test_standard_ppt_downloads_only_used_face_and_embeds_real_subset(
    font_module, node_exporter, remote_title, tmp_path, monkeypatch,
):
    from fontTools.ttLib import TTFont

    url, data = remote_title
    calls = []
    # A previous version of the installer may have left a font with the same name.
    legacy = tmp_path / "old-home/.fonts/BebasNeue-Regular.ttf"
    legacy.parent.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(legacy.parents[1]))
    monkeypatch.setenv("USERPROFILE", str(legacy.parents[1]))
    shutil.copyfile(FONTS / "Kalam-Regular.ttf", legacy)

    def fetch(address, *, timeout):
        calls.append(address)
        result = io.BytesIO(data)
        result.headers = {}
        return result

    monkeypatch.setattr("urllib.request.urlopen", fetch)
    css, manifest = _bundle(tmp_path, font_module)
    assert calls == [url]
    assert manifest["token_families"]["--font-title"] == "Bebas Neue"
    assert "https://" not in css
    subset = next(face for face in manifest["faces"] if face["source_family"] == "Bebas Neue")
    assert subset["license"] == "OFL-1.1" and not subset["user_authorized"]
    assert subset["source"] == "BebasNeue-Regular.ttf"
    assert font_module["validate_font_bundle"](tmp_path) == []
    assert (tmp_path / subset["path"]).stat().st_size < len(data)
    _bundle(tmp_path, font_module)
    assert calls == [url]
    assert "Bebas Neue" in _export(node_exporter, tmp_path, subset["delivery_family"])
    with zipfile.ZipFile(tmp_path / "fonts.pptx") as deck:
        presentation = ET.fromstring(deck.read("ppt/presentation.xml"))
        assert presentation.get("embedTrueTypeFonts") == "1"
        fonts = presentation.findall(".//{*}embeddedFont")
        assert [font.find("{*}font").get("typeface") for font in fonts] == ["Bebas Neue"]
        relationship = next(iter(fonts[0].find("{*}regular").attrib.values()))
        rels = ET.fromstring(deck.read("ppt/_rels/presentation.xml.rels"))
        target, = [rel.get("Target") for rel in rels if rel.get("Id") == relationship
                   and rel.get("Type").endswith("/font")]
        assert b'application/x-fontdata' in deck.read("[Content_Types].xml")
        eot = deck.read("ppt/" + target)
        size, ttf_size, version = struct.unpack_from("<III", eot)
        assert size == len(eot) and version == 0x20001 and eot[34:36] == b"LP"
        with TTFont(io.BytesIO(eot[-ttf_size:])) as font:
            assert font["name"].getBestFamilyName() == "Bebas Neue"
            assert ord("C") in font.getBestCmap()
            assert ttf_size < len(data)


def test_standard_ppt_uses_offline_chinese_when_cdn_is_unavailable(
    font_module, remote_title, tmp_path, monkeypatch,
):
    def offline(*args, **kwargs):
        raise TimeoutError

    monkeypatch.setattr("urllib.request.urlopen", offline)
    _, manifest = _bundle(tmp_path, font_module)
    assert manifest["token_families"]["--font-title"] == "Noto Sans SC"
    assert any("Bebas Neue" in warning for warning in manifest["font_warnings"])
    assert font_module["validate_font_bundle"](tmp_path) == []
    assert not list((tmp_path / "profile").rglob("*.ttf"))


def test_standard_uses_chinese_aliases_in_css_and_role_config(font_module, remote_title, tmp_path):
    _config(tmp_path, [], {"title": {"kind": "builtin", "family": "测试标题"}})
    _, roles = font_module["_load_custom_config"](tmp_path)
    assert roles["--font-title"] == "Bebas Neue"
    tokens = font_module["_active_tokens"](':root {--font-title: "测试标题";}', ["<h1>Title</h1>"])
    assert tokens["--font-title"] == "Bebas Neue"


def test_preview_fonts_are_private_and_leave_export_and_existing_embeddings_alone(tmp_path, monkeypatch):
    from pptx import Presentation
    from pptx.util import Inches

    DSL = REPO / "box_agent/skills/presentation-design/skills/sn-ppt-dsl/scripts"

    pytest.importorskip("fontTools")
    monkeypatch.syspath_prepend(str(DSL))
    scratch = runpy.run_path(str(DSL / "render_scratch.py"))
    original = tmp_path / "input.pptx"
    deck = Presentation()
    page = deck.slides.add_slide(deck.slide_layouts[6])
    page.shapes.add_textbox(0, 0, Inches(4), Inches(1)).text = "Monthly briefing"
    deck.save(original)
    data = original.read_bytes()
    font = FONTS / "BebasNeue-Regular.ttf"
    office = tmp_path / "office"
    office.mkdir()
    # The DSL serializes its next source page without a prefix in this same process.
    monkeypatch.setattr(ET, "_namespace_map", ET._namespace_map.copy())
    ET.register_namespace("", "urn:page-source")
    source_page = ET.Element("{urn:page-source}slide")
    expected = ET.tostring(source_page)
    copy = scratch["preview_with_fonts"](original, office, {font})
    assert ET.tostring(source_page) == expected
    assert copy == office / original.name and original.read_bytes() == data
    with zipfile.ZipFile(original) as source, zipfile.ZipFile(copy) as rendered:
        assert source.read("ppt/slides/slide1.xml") == rendered.read("ppt/slides/slide1.xml")
        listing = ET.fromstring(rendered.read("ppt/presentation.xml"))
        assert listing.find(".//{*}embeddedFont/{*}font").get("typeface") == "Bebas Neue"
        assert rendered.read("ppt/fonts/font1.fntdata").endswith(font.read_bytes())
    other = tmp_path / "other"
    other.mkdir()
    assert scratch["preview_with_fonts"](copy, other, {font}) == copy
    assert not (other / original.name).exists()
    assert scratch["preview_with_fonts"](original, other, {tmp_path / "missing.ttf"}) == original
    assert original.read_bytes() == data
