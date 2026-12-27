"""Check the separation between web design and deck styling."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from box_agent.tools.skill_loader import SkillLoader, SkillSelector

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


@pytest.mark.parametrize("query", ["Design conference posters", "Create a concert poster", "做一张海报"])
def test_poster_requests_recommend_html_templates_on_first_turn(tmp_path: Path, query: str) -> None:
    loader = SkillLoader(WEB.parent, skill_settings_path=tmp_path / "settings.json")
    loader.discover_skills()
    selector = SkillSelector(loader)
    selector.render_catalog(query)
    assert "html-templates" in selector.matched_skill_names


def _preview(tmp_path: Path, original: str) -> tuple[dict, dict]:
    node = os.getenv("BOX_AGENT_NODE") or shutil.which("node")
    if not node or not os.getenv("BOX_AGENT_PLAYWRIGHT_MODULE_PATH"):
        pytest.skip("Requires the desktop Playwright runtime")

    page = tmp_path / "本地 页面.html"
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
    for item in (desktop, phone):
        assert Path(item["screenshot"]).read_bytes().startswith(b"\x89PNG")
    assert page.read_text(encoding="utf-8") == original
    return desktop, phone


def test_preview_reports_asymmetric_accents_without_changing_html(tmp_path: Path) -> None:
    desktop, phone = _preview(tmp_path, """<!doctype html>
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <style>
        p { padding: 1em }
        .notice { border-left: 4px solid blue }
        .box { border: 2px solid black }
        .line { border-left: 1px solid gray }
        @media(max-width: 500px) { .notice { border: 0 } }
        </style><p class="notice">Notice</p><p class="box">Box</p><p class="line">Row</p>""")
    assert [item["classes"] for item in desktop["sideAccents"]] == ["notice"]
    assert not phone["sideAccents"]
    assert not desktop["overflow"] and not phone["overflow"]


def test_phone_preview_detects_touch_only_overflow(tmp_path: Path) -> None:
    desktop, phone = _preview(tmp_path, """<!doctype html>
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <style>@media (pointer: coarse) { nav { min-width: 500px; border-left: 4px solid red } }</style>
        <nav>Menu</nav>""")
    assert not desktop["overflow"] and not desktop["sideAccents"]
    assert phone["overflow"]
    assert [item["tag"] for item in phone["sideAccents"]] == ["nav"]
    assert phone["layoutWidth"] == 390


def test_phone_preview_exposes_default_layout_without_viewport_meta(tmp_path: Path) -> None:
    desktop, phone = _preview(tmp_path, """<!doctype html>
        <style>@media (min-width: 600px) { p { border-left: 4px solid blue } }</style>
        <p>No viewport declaration</p>""")
    assert [item["tag"] for item in phone["sideAccents"]] == ["p"]
    assert desktop["layoutWidth"] == desktop["width"]
    assert phone["layoutWidth"] > phone["width"]
    assert not phone["overflow"]


@pytest.mark.parametrize("profile", [[], ["soft-editorial"]])
def test_standalone_check_accepts_citations_but_rejects_remote_assets(tmp_path, profile):
    page = tmp_path / "page.html"
    command = [sys.executable, str(WEB / "scripts/check_html.py"), str(page), *profile,
               "--standalone", "--require", "资料来源"]
    body = '<a href="https://example.org/report">资料来源</a>'
    page.write_text(body, encoding="utf-8")
    result = subprocess.run(command, check=True, capture_output=True, text=True)
    assert ("Matched palette" in result.stdout) == bool(profile)
    page.write_text(body + '<img src="https://example.org/chart.png">', encoding="utf-8")
    result = subprocess.run(command, capture_output=True, text=True)
    assert result.returncode == 1 and "Inline linked resources" in result.stderr
