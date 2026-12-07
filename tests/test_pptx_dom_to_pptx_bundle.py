from pathlib import Path
import hashlib
import json
import re


BUNDLE_PATH = (
    Path(__file__).resolve().parents[1]
    / "box_agent"
    / "skills"
    / "document-skills"
    / "pptx"
    / "scripts"
    / "dom-to-pptx.bundle.js"
)


def test_dom_to_pptx_bundle_documents_vendor_inflate_mode_resume() -> None:
    """Keep pako's upstream TYPEDO state documented as vendor code."""
    source = BUNDLE_PATH.read_text(encoding="utf-8")

    assert re.search(r"\bconst\s+TYPEDO\s*=\s*16192\b", source)
    assert "if (state.mode === TYPE) {" in source
    assert "state.mode = TYPEDO;" in source


def test_dom_to_pptx_bundle_exports_browser_api() -> None:
    source = BUNDLE_PATH.read_text(encoding="utf-8")

    assert re.search(r"global\.domToPptx\s*=\s*\{\}", source)
    assert "exports.exportToPptx = exportToPptx" in source


def test_dom_to_pptx_bundle_matches_its_source_build() -> None:
    manifest = json.loads(BUNDLE_PATH.with_suffix(".json").read_text(encoding="utf-8"))
    assert manifest["format"] == 1
    assert manifest["bundle_sha256"] == hashlib.sha256(BUNDLE_PATH.read_bytes()).hexdigest()
    assert manifest["source_repository"] == "https://github.com/Raccoon-Office/dom-to-pptx"
    assert len(manifest["source_sha256"]) == 64
    assert set(manifest["fixes"]) >= {
        "paragraph-properties", "table-row-heights", "unicode-fonts",
        "slide-notes", "native-chart-axes", "css-nowrap", "list-spacing", "soft-line-breaks",
    }
