"""Speaker notes and visible citations survive the designer and PPTX export."""
import json
import xml.etree.ElementTree as ET
import zipfile

import pytest

from tests.test_pptx_design_plan import design_case, record_response, run, scaffold, write
from tests.test_pptx_design_recovery import decision, fresh


@pytest.mark.parametrize("degraded", [False, True])
def test_notes_and_visible_sources_survive_design_and_real_pptx_export(design_case, degraded):
    root, outline, _, plan = design_case
    notes = [f"讲者备注第 {i} 页：保留原始年份和条件。" for i in range(1, 4)]
    for i, slide in enumerate(outline["slides"]):
        slide["notes"] = notes[i]
        slide["bullets"].append(f"来源：PDF 第 {i + 1} 页")
    fresh(root, outline)
    if degraded:
        record_response(root, decision(4))
        assert run("design_plan.js", "accept", "design_input.json", cwd=root).returncode != 0
        record_response(root, {"theme_id": "not-registered", "slides": [{}] * 4})
        accepted = run("design_plan.js", "accept", "design_input.json", cwd=root)
        assert accepted.returncode == 0, accepted.stderr
        report = json.loads(accepted.stdout)
        assert report["terminal"] and report["status"] == "degraded"
        html_path = report["primary_artifact"]
        deck = json.loads((root / report["deck"]).read_text())
    else:
        valid = {key: plan[key] for key in ("theme_id", "palette", "reason") if key in plan}
        valid["slides"] = [{"layout_id": x["layout_id"], "visual_options": x["visual_options"]}
                           for x in plan["slides"]]
        record_response(root, valid)
        accepted = run("design_plan.js", "accept", "design_input.json", cwd=root)
        assert accepted.returncode == 0, accepted.stderr
        assert scaffold(root).returncode == 0
        deck = json.loads((root / "deck.json").read_text())
        for index, slide in enumerate(deck["slides"]):
            slide["props"]["items"] = [
                {"title": f"要点 {number}", "body": text}
                for number, text in enumerate(outline["slides"][index]["bullets"], 1)
            ]
        write(root / "deck.json", deck)
        html_path = str(root / "index.html")
        assert run("render_deck_html.js", "deck.json", "--out", html_path, cwd=root).returncode == 0
    assert [slide.get("notes") for slide in deck["slides"]] == notes
    output = root / "notes.pptx"
    exported = run("html_to_editable_pptx.js", html_path, output, cwd=root)
    assert exported.returncode == 0, exported.stdout + exported.stderr
    with zipfile.ZipFile(output) as package:
        for number, expected in enumerate(notes, 1):
            xml = ET.fromstring(package.read(f"ppt/notesSlides/notesSlide{number}.xml"))
            assert expected in "".join(xml.itertext())
            slide = ET.fromstring(package.read(f"ppt/slides/slide{number}.xml"))
            assert f"来源：PDF 第 {number} 页" in "".join(slide.itertext())
