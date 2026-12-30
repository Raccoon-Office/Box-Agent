"""Exercise the public CLI's inspection, diagnostics and delivery transitions."""

import json
from pathlib import Path
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).parent))

import dsl
from fixtures import create_deck
from review import file_hash
import verify


def cli(*arguments):
    result = subprocess.run([sys.executable, str(ROOT / "scripts/dsl.py"), *map(str, arguments)],
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_build_uses_project_roles_without_overriding_explicit_xml_fonts(tmp_path, monkeypatch):
    deck = create_deck(tmp_path / "deck")
    first = deck / "slides/slide_01.xml"
    first.write_text(first.read_text().replace('fontFamily="Noto Sans CJK SC"', '', 1))
    (deck / "materials").mkdir()
    (deck / "materials/font-config.json").write_text(json.dumps({"roles": {
        "body": {"kind": "builtin", "family": "Noto Serif SC"},
        "title": {"kind": "builtin", "family": "Noto Sans SC"},
    }}))
    monkeypatch.setenv("BOX_AGENT_PROJECT_FONTS", str(ROOT.parents[3] / "assets/project_fonts.py"))
    output = tmp_path / "export.pptx"
    cli("build", deck, "--output", output)
    with zipfile.ZipFile(output) as archive:
        theme = archive.read("ppt/theme/theme1.xml")
        slide = archive.read("ppt/slides/slide1.xml")
        assert b'typeface="Noto Serif SC"' in theme and b'typeface="Noto Sans SC"' in theme
        assert b'typeface="Noto Serif SC"' in slide and b'typeface="Noto Sans CJK SC"' in slide
        assert b'typeface="Noto Serif SC"' in archive.read("ppt/charts/chart1.xml")


def test_last_review_publishes_and_remaining_pages_have_direct_paths(tmp_path):
    deck = create_deck(tmp_path / "deck")
    (deck / "task_pack.json").write_text("{}")
    assert cli("build", deck)["next_action"] == "preview"
    pptx = deck / "presentation.pptx"
    digest = file_hash(pptx)
    structure = cli("verify", pptx)
    assert structure["ok"] and structure["next_action"] == "preview"
    result = cli("preview", pptx)
    assert result["next_action"] == "inspect_pending_pages"
    directory = Path(result["preview"]["directory"])
    manifest = json.loads((directory / "manifest.json").read_text())
    for page in range(1, result["slides"] + 1):
        image = directory / manifest["pages"][page - 1]["view_file"]
        result = cli("review", pptx, "--pages", page, "--status", "pass", "--finding",
                     f"第{page}页标题、正文和图形清楚，页面完整。", "--evidence-image", image)
        if page < manifest["slide_count"]:
            assert result["next_action"] == "inspect_pending_pages"
            assert "delivery_note" not in result
            assert {p["page"] for p in result["pages_to_inspect"]} == set(range(page + 1, manifest["slide_count"] + 1))
    assert result["next_action"] == "publish"
    assert "delivery_path" in result["delivery_note"] and "逐页" in result["delivery_note"]
    assert "除非用户指定" in result["delivery_note"] and "关键词出现页数" in result["delivery_note"]
    assert result["pending_pages"] == result["fix_pages"] == []
    assert file_hash(Path(result["delivery_path"])) == digest
    repreview = cli("preview", pptx)
    assert repreview["visual_review"] == "passed"
    assert repreview["next_action"] == "publish"
    assert file_hash(Path(repreview["delivery_path"])) == digest
    state = json.loads((deck / "task_pack.json").read_text())["state"]
    assert state["status"] == "reviewed" and state["current_stage"] == "delivery"


def test_diagnostic_fix_can_be_registered_but_pass_stays_blocked(tmp_path, monkeypatch, capsys):
    deck = create_deck(tmp_path / "deck")
    cli("build", deck)
    pptx = deck / "presentation.pptx"
    monkeypatch.setattr(verify, "extract_pdf_pages", lambda executable, path: ["wrong"] * 5)
    monkeypatch.setattr(sys, "argv", ["dsl.py", "preview", str(pptx)])
    assert dsl.main() == 1
    failed = json.loads(capsys.readouterr().err)
    assert failed["next_action"] == "inspect_text_diagnostics"
    assert Path(failed["preview"]["pdf"]).is_file()
    image = failed["preview"]["pages_to_inspect"][0]["inspect"]
    monkeypatch.setattr(sys, "argv", ["dsl.py", "review", str(pptx), "--pages", "1", "--status", "fix",
                                    "--issue-kind", "missing_content", "--finding", "标题在本次成品缺失，需要核对并修复。",
                                    "--evidence-image", image, "--source-file", "slides/slide_01.xml"])
    assert dsl.main() == 0
    recorded = json.loads(capsys.readouterr().out)
    assert recorded["next_action"] == "repair_recorded_issues"
    assert recorded["visual_review"] == "needs_fix"
    assert "delivery_path" not in recorded
    monkeypatch.setattr(sys, "argv", ["dsl.py", "review", str(pptx), "--pages", "1", "--status", "pass",
                                    "--finding", "标题可见。", "--evidence-image", image])
    assert dsl.main() == 1
    assert "文字保真" in capsys.readouterr().err
