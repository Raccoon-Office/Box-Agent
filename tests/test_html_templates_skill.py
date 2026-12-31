"""Check the separation between web design and deck styling."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parents[1] / "box_agent" / "skills" / "html-templates"


def test_web_styles_exclude_slide_layout_and_decoration(tmp_path: Path) -> None:
    web = WEB
    guidance = (web / "SKILL.md").read_text(encoding="utf-8")
    assert "scripts/web_styles.py" in guidance
    assert "references/slides-and-posters.md" in guidance
    assert "visual_dna.json" not in guidance
    assert "decoration_tokens" not in guidance
    deck = (web / "references/slides-and-posters.md").read_text(encoding="utf-8")
    assert "references/visual_dna.json" in deck and "decoration_tokens" in deck
    profiles = json.loads((web / "references/visual_dna.json").read_text(encoding="utf-8"))
    script = web / "scripts/web_styles.py"

    def read(*args: str) -> dict:
        return json.loads(subprocess.check_output([sys.executable, script, *args], cwd=tmp_path))

    choices = read()
    assert len(choices) == len(profiles["templates"]) == 32
    for item in profiles["templates"]:
        name = item["template_id"]
        assert choices[name] == item["profile"]["mood_tone"]
        detail = read(name)
        assert detail == {
            "mood": choices[name],
            "palette": item["color_palette"],
            "typography": item["typography"],
        }
        assert "border-left" not in str(detail)


def test_preview_reports_asymmetric_accents_without_changing_html(tmp_path: Path) -> None:
    node = os.getenv("BOX_AGENT_NODE") or shutil.which("node")
    if not node or not os.getenv("BOX_AGENT_PLAYWRIGHT_MODULE_PATH"):
        pytest.skip("Requires the desktop Playwright runtime")

    page = tmp_path / "本地 页面.html"
    original = """<!doctype html><style>
        p { padding: 1em }
        .notice { border-left: 4px solid blue }
        .box { border: 2px solid black }
        .line { border-left: 1px solid gray }
        @media(max-width: 500px) { .notice { border: 0 } }
        </style><p class="notice">Notice</p><p class="box">Box</p><p class="line">Row</p>"""
    page.write_text(original, encoding="utf-8")
    output = subprocess.check_output(
        [node, WEB / "scripts/preview.cjs", page],
        cwd=tmp_path,
        env={**os.environ, "BOX_AGENT_SCRATCH_DIR": str(tmp_path)},
        encoding="utf-8",
        timeout=55,
    )
    desktop, phone = [json.loads(line) for line in output.splitlines()]
    assert desktop["width"] == 1366 and phone["width"] == 390
    assert [item["classes"] for item in desktop["sideAccents"]] == ["notice"]
    assert not phone["sideAccents"]
    for item in (desktop, phone):
        assert not item["overflow"]
        assert Path(item["screenshot"]).read_bytes().startswith(b"\x89PNG")
    assert page.read_text(encoding="utf-8") == original
