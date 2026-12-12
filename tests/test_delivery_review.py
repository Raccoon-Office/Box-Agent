"""Independent readback should help the next step without overriding tool results."""

from pathlib import Path
import runpy
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from box_agent.tools.engine.delivery_review import DeliveryReview
from box_agent.tools.engine.presentation_review import PresentationReview
from box_agent.tools.skill_loader import SkillLoader
from box_agent.tools.skill_tool import GetSkillTool


SKILLS = Path(__file__).parents[1] / "box_agent/skills"


@pytest.mark.parametrize("text", [
    "分组 39 + 42 + 19 = 100，工期两周。", "归还 21 件，剩余 79 件。", "年度 R24 单量与 1 个月前相同。",
    "W14 单量为 100，第一组 39 件、第二组 42 件，合计 81 件。", "0.1+0.2=0.3，实际 79 件由100−21推得。",
])
def test_supported_numbers_and_partial_expressions_need_no_repair(tmp_path, text):
    review = PresentationReview()
    review.source("共100件，分为 A 39、B 42、C 19。归还21件，计划工期两周。")
    outline = tmp_path / "outline.md"
    outline.write_text(text)
    assert review.check(outline) == ""


def test_slide_and_notes_readback_spans_runs_but_not_paragraphs(tmp_path):
    review = PresentationReview()
    review.source("产量 270 台，退回 43 台。")
    path = tmp_path / "report.pptx"
    with ZipFile(path, "w") as z:
        z.writestr("ppt/slides/slide1.xml", "<s><p><t>1</t></p><p><t>270 台</t></p></s>")
        z.writestr("ppt/notesSlides/notesSlide3.xml",
                   "<s><p><t>270 − </t><t>43 = 224 台，工期三周</t></p></s>")
        z.writestr("ppt/slideMasters/slideMaster1.xml", "<s><t>35台</t></s>")
    hint = review.check(path)
    assert "第3页备注" in hint and "227" in hint and "三周" in hint
    assert "第1页" not in hint and "35台" not in hint


def test_unavailable_or_unrelated_files_dont_fail_a_tool_or_read_more_materials(tmp_path):
    review = DeliveryReview()
    review.pending.add(tmp_path / "missing.html")
    deck = tmp_path / "corrupt.pptx"
    deck.write_bytes(b"invalid zip")
    review.pending.add(deck)
    review.observe(SimpleNamespace(name="read_file", arguments={"path": "output.md"}),
                   None, "发货 333 件", str(tmp_path), {str(tmp_path / "output.md")})
    assert not review.presentation.amounts
    assert "未能" in review.flush(str(tmp_path), [], {})[0]
    assert not review.pending


def test_disabled_browser_skill_never_suggests_its_script(tmp_path):
    loader = SkillLoader(sources=[(SKILLS, "builtin")])
    loader.discover_skills()
    html = tmp_path / "demo.html"
    html.write_text('<input type=range><script>requestAnimationFrame(draw)</script>')
    review = DeliveryReview()
    review.pending.add(html)
    tools = {"bash": object(), "get_skill": GetSkillTool(loader, allowed_skill_names=frozenset())}
    assert not review.flush(str(tmp_path), [], tools)


def test_motion_probe_separates_final_jumps_from_slow_capture_and_still_frames():
    findings = runpy.run_path(str(SKILLS / "browser-use/scripts/check_motion.py"))["findings"]
    record = dict(first=0, last=9, end=9, distance=720, sceneWidth=900,
                  outside=0, maxMove=5, jump={"ms": 17})
    assert findings(record) == []
    assert "跳变" in findings(dict(record, maxMove=190))[0]
    assert "采样间隔" in findings(dict(record, maxMove=190, jump={"ms": 120}))[0]
    assert "越出" in findings(dict(record, outside=4))[0]
    assert len(findings(dict(record, distance=0, last=0))) == 2
