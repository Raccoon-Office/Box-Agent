"""The packaged HTML workflow works with the actual catalog, including descriptive palettes."""

import json
import re
import subprocess
import sys
from pathlib import Path

from box_agent.llm.token_estimator import estimate_text_tokens
from box_agent.tools.skill_loader import SkillLoader

SKILLS = Path(__file__).parents[1] / "box_agent" / "skills"
HTML = SKILLS / "html-templates"
CATALOG = HTML / "scripts" / "template_catalog.py"
CHECK = HTML / "scripts" / "check_html.py"


def test_html_template_examples_match_the_bundled_profiles():
    loader = SkillLoader(SKILLS)
    loader.discover_skills()
    content = loader.get_skill("html-templates").content
    assert "scripts/check_html.py" in content and "slides-and-posters.md" in content
    assert "scripts/template_catalog.py" in (HTML / "references/slides-and-posters.md").read_text(encoding="utf-8")
    assert "visual_dna.json" not in content


def test_catalog_compact_index_and_single_template_round_trip(tmp_path):
    dna = HTML / "references" / "visual_dna.json"
    templates = json.loads(dna.read_text(encoding="utf-8"))["templates"]
    assert len({t["template_id"] for t in templates}) == len(templates) == 32
    cmd = [sys.executable, str(CATALOG)]
    index = subprocess.check_output(cmd, cwd=tmp_path, text=True, timeout=10)
    header, *rows = index.splitlines()
    assert header == "template_id|industry_fit|mood_tone|visual_density|bg_main|accent"
    for row, template in zip(rows, templates, strict=True):
        template_id, industries, mood, density, background, accents = row.split("|")
        assert template_id == template["template_id"]
        profile = template["profile"]
        assert industries == "、".join(profile["industry_fit"])
        assert mood == profile["mood_tone"]
        assert density == profile["visual_density"].split("（")[0]
        for field, sample in (("bg_main", background), ("accent", accents)):
            description = template["color_palette"][field]
            colors = re.findall(r"#[0-9a-fA-F]{6}", description)
            assert sample == (",".join(colors) or description)

        detail = subprocess.check_output([*cmd, template_id], cwd=tmp_path, text=True, timeout=10)
        assert json.loads(detail) == template
        # Bound the two tool outputs together, independent of the model provider.
        assert estimate_text_tokens(index + detail) < 4000
        assert isinstance(template["typography"], str) and "font" not in template
        assert isinstance(template["decoration_tokens"], dict)
        assert all(isinstance(value, str) for value in template["color_palette"].values())


def test_unknown_template_returns_ids_without_dumping_profiles():
    bad = subprocess.run([sys.executable, str(CATALOG), "missing"], capture_output=True, text=True, timeout=10)
    assert bad.returncode == 2 and not bad.stdout
    assert "soft-editorial" in bad.stderr and "style_rules_text" not in bad.stderr


def test_copy_limit_excludes_css_markup_metadata_and_utf8_overhead(tmp_path):
    path = tmp_path / "invite.html"
    text = "春季读书会 10:00 签到 10:15 共读"
    path.write_text("<html><head><title>春季读书会</title><style>/*" + "x" * 1200 + "*/</style></head>"
                    '<body style="color:#1A1A1A"><h1>春季读书会</h1>\n'
                    "<p><time>10:00</time> 签到</p>\n<p>10:15 共读</p></body></html>", encoding="utf-8")
    cmd = [sys.executable, str(CHECK), str(path), "cartesian", "--standalone", "--require", text,
           "--max-text-chars"]
    ok = subprocess.run([*cmd, str(len(text))], capture_output=True, text=True, check=True)
    assert f"(normalized whitespace): {len(text)}" in ok.stdout
    failed = subprocess.run([*cmd, str(len(text) - 1)], capture_output=True, text=True)
    assert failed.returncode == 1 and "Shorten the body text" in failed.stderr


def test_html_static_check_uses_body_text_and_reports_all_missing_items_together(tmp_path):
    path = tmp_path / "my invite.html"
    cmd = [sys.executable, str(CHECK), str(path), "soft-editorial", "--standalone",
           "--require", "读书会", "--require", "19:00", "--require", "19:30"]
    path.write_text('<title>读书会</title><link rel="stylesheet" href="outside.css">'
                    '<script>throw Error("19:00")</script><!--19:30-->', encoding="utf-8")
    failed = subprocess.run(cmd, capture_output=True, text=True)
    assert failed.returncode == 1
    assert all(hint in failed.stderr for hint in ("读书会", "19:00", "19:30", "Inline linked resources"))
    path.write_text('<style>.card{background:#f2eedf}</style><h1>读书会</h1>'
                    '<p class="card step">19:00 分享 19:30 交流</p>', encoding="utf-8")
    ok = subprocess.run(cmd, capture_output=True, text=True, check=True)
    assert "['card', 'step']" in ok.stdout and "#f2eedf" in ok.stdout
    assert "Cormorant Garamond" in ok.stdout
    bad = subprocess.run([sys.executable, str(CHECK), str(path), "missing"], capture_output=True, text=True)
    assert bad.returncode == 2 and "soft-editorial" in bad.stderr
