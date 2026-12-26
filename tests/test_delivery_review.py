"""Independent readback should help the next step without overriding tool results."""

from pathlib import Path
import runpy
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from box_agent.tools.engine.delivery_review import PublicationDrafts


SKILLS = Path(__file__).parents[1] / "box_agent/skills"
numbers = runpy.run_path(str(SKILLS / "document-skills/pptx/scripts/check_numbers.py"))
PresentationReview = numbers["PresentationReview"]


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
        z.writestr("ppt/notesSlides/notesSlide1.xml",
                   "<s><p><t>270 − </t><t>43 = 224 台，工期三周</t></p></s>")
        z.writestr("ppt/slideMasters/slideMaster1.xml", "<s><t>35台</t></s>")
        _write_slide_order(z, (1, 2, 3), notes_on=3)
    hint = review.check(path)
    assert "第3页备注" in hint and "227" in hint and "三周" not in hint
    assert "第1页" not in hint and "35台" not in hint


def _write_slide_order(deck, order, *, notes_on=None):
    ids = "".join(f'<sldId id="{255+i}" r:id="s{i}"/>' for i in order)
    rels = "".join(f'<Relationship Id="s{i}" Type="urn:r/slide" Target="slides/slide{i}.xml"/>'
                   for i in sorted(order))
    deck.writestr("ppt/presentation.xml",
                  f'<presentation xmlns:r="urn:r"><sldIdLst>{ids}</sldIdLst></presentation>')
    deck.writestr("ppt/_rels/presentation.xml.rels", f"<Relationships>{rels}</Relationships>")
    for i in order:
        name = f"ppt/slides/slide{i}.xml"
        if name not in deck.namelist():
            deck.writestr(name, "<s/>")
    if notes_on:
        deck.writestr(f"ppt/slides/_rels/slide{notes_on}.xml.rels",
                      '<Relationships><Relationship Id="n" Type="urn:r/notesSlide" '
                      'Target="../notesSlides/notesSlide1.xml"/></Relationships>')


@pytest.mark.parametrize("order", [(1, 2, 3), (3, 1, 2)])
def test_presentation_uses_slide_order_and_notes_relationships(tmp_path, order):
    path = tmp_path / "ordered.pptx"
    with ZipFile(path, "w") as deck:
        deck.writestr(f"ppt/slides/slide{order[0]}.xml", "<s><p><t>99-30=60</t></p></s>")
        deck.writestr("ppt/notesSlides/notesSlide1.xml", "<s><p><t>25+11=30</t></p></s>")
        deck.writestr("ppt/notesSlides/notesSlide2.xml", "<s><p><t>10+12=21</t></p></s>")
        _write_slide_order(deck, order, notes_on=order[2])
    hint = PresentationReview().check(path)
    assert "第3页备注 25+11=36" in hint and "第1页备注" not in hint
    assert "第1页 99-30=69" in hint and "10+12" not in hint


def test_corrupt_deck_is_reported_as_unverified(tmp_path):
    deck = tmp_path / "corrupt.pptx"
    deck.write_bytes(b"invalid zip")
    assert numbers["check_numbers"](deck)["status"] == "unverified"


def test_streaks_recomputed_from_unique_consecutive_source_periods(tmp_path):
    review = PresentationReview()
    review.source("完成率 Q1 70%、Q2 69%、Q3 60%、Q4 65%。")
    outline = tmp_path / "outline.md"
    outline.write_text("连续四季度低于 70%。")
    assert "最长连续3" in review.check(outline)
    outline.write_text("连续三季度低于70%。")
    assert review.check(outline) == ""
    review.source("另一区域 Q1 65%、Q2 51%、Q3 52%、Q4 69%。")
    outline.write_text("连续四季度低于70%。")
    assert review.check(outline) == ""  # Multiple source series, no confident attribution.


def test_period_check_handles_ties_and_does_not_infer_missing_months(tmp_path):
    review = PresentationReview()
    outline = tmp_path / "outline.md"
    outline.write_text("连续3个月超过80%")
    review.source("M5 88% M6 80% M8 90%")
    assert review.check(outline) == ""
    review.source("M2 88% M3 80% M4 90%")
    assert "最长连续1" in review.check(outline)


def test_subtraction_in_markdown_list_still_gets_recomputed(tmp_path):
    outline = tmp_path / "outline.md"
    outline.write_text("计算依据如下。\n- 82 − 19 = 62件")
    assert "63" in PresentationReview().check(outline)


def test_dates_retain_source_spelling_without_mistaking_ratios_or_page_numbers(tmp_path):
    review = PresentationReview()
    review.source("计划 3月7日启动，11 月 18 日验收，成品 7/25 入库。")
    outline = tmp_path / "outline.md"
    outline.write_text("第 3/7 页。完成 7/25。验收 11月18日。比例 3/7。")
    assert not review.check(outline)
    outline.write_text("03/07 启动，11/18 验收。")
    hint = review.check(outline)
    assert "3月7日" in hint and "11月18日" in hint
    outline.write_text("3月7日启动，11月18日验收。")
    assert not review.check(outline)


def test_date_preference_is_advisory_and_respects_explicit_user_format(tmp_path):
    review = PresentationReview()
    review.source("4月19日开始。")
    deck = tmp_path / "rollout.pptx"
    with ZipFile(deck, "w") as z:
        z.writestr("ppt/slides/slide2.xml", "<s><p><t>4/</t><t>19 启动</t></p></s>")
        _write_slide_order(z, (1, 2))
    assert not review.check(deck, numeric_dates=True)
    hint = review.check(deck)
    assert "第2页" in hint and "4月19日" in hint


@pytest.mark.parametrize("action", ["abort", "commit"])
def test_finished_transaction_no_longer_scans_its_temp_file(tmp_path, action):
    from box_agent.artifact_publication import STAGING_DIRECTORY

    review = PublicationDrafts()
    draft = tmp_path / STAGING_DIRECTORY / "unit" / "demo.html"
    draft.parent.mkdir(parents=True)
    draft.write_text("<input type=range><script>requestAnimationFrame(draw)</script>")

    def observe(name, arguments, raw):
        review.observe(name, arguments, SimpleNamespace(success=True, raw_output=raw))

    observe("publish_artifact", {"action": "begin"}, {"write_id": "draft", "staging_path": str(draft)})
    observe("publish_artifact", {"action": action, "write_id": "draft"}, {})
    observe("bash", {}, {})
    assert not review.needs_flush and not review.drafts


@pytest.mark.parametrize(("claim", "detail", "ratio"), [
    ("七成来自渠道推广", "渠道推广\n26 人 · 52%", "70%"),
    ("四成半用于物流", "物流：30万元（30%）", "45%"),
    ("32.5%集中在制造业", "制造业 24.5％", "32.5%"),
    ("两成归因于设备老化", "设备老化占比 15%", "20%"),
])
def test_share_claims_use_the_corresponding_rate_across_text_runs(tmp_path, claim, detail, ratio):
    path = tmp_path / "summary.pptx"
    paragraphs = "".join(f"<p><t>{p}</t></p>" for p in detail.splitlines())
    with ZipFile(path, "w") as z:
        z.writestr("ppt/slides/slide4.xml", f"<s><p><t>{claim[:1]}</t><t>{claim[1:]}</t></p>{paragraphs}</s>")
        _write_slide_order(z, (1, 2, 3, 4))
    hint = PresentationReview().check(path)
    assert "第4页" in hint and ratio in hint and "分母" in hint


@pytest.mark.parametrize("content", [
    "三成来自运营组\n运营组 30%\n其他 70%",
    "六成来自直营\n非直营 40%",
    "七成用于研发\n研发 69.8%",
    "两成用于物流\n物流 25%\n物流 35%",
    "约 6成用于人力\n人力 61%",
    "超过两成来自售后\n售后 29%",
    "## 月报\n四成用于物料\n## 季报\n物料 50%",
])
def test_share_review_ignores_other_labels_pages_rounding_and_ambiguous_rates(tmp_path, content):
    outline = tmp_path / "outline.md"
    outline.write_text(content)
    assert not PresentationReview().check(outline)


@pytest.mark.parametrize(("text", "expected"), [
    ("订单完成率已连续两个月低于90%。", "末尾连续3个月"),
    ("目前连续1个月未达到90%。", "末尾连续3个月"),
    ("最长连续两个月低于90%。", "最长连续3个月"),
    ("已连续三个月低于90%。", ""),
    ("前两个月连续两个月低于90%。", ""),
    ("至少连续两个月低于90%。", ""),
    ("曾连续两个月低于90%。", ""),
])
def test_streak_review_distinguishes_current_longest_and_subset(tmp_path, text, expected):
    review = PresentationReview()
    review.source("M3 91%、M4 88%、M5 82%、M6 84%。")
    outline = tmp_path / "outline.md"
    outline.write_text(text)
    result = review.check(outline)
    if expected:
        assert expected in result
    else:
        assert result == ""


def test_current_streak_can_be_shorter_than_an_earlier_run(tmp_path):
    review = PresentationReview()
    review.source("Q1 71%、Q2 74%、Q3 69%、Q4 72%。")
    deck = tmp_path / "quarterly.pptx"
    with ZipFile(deck, "w") as z:
        z.writestr("ppt/slides/slide1.xml", "<s><p><t>最长连续两季度超过70%</t></p></s>")
        z.writestr("ppt/notesSlides/notesSlide1.xml", "<s><p><t>已连续两季度超过70%</t></p></s>")
        _write_slide_order(z, (1,), notes_on=1)
    hint = review.check(deck)
    assert "第1页备注" in hint and "末尾连续1季度" in hint and "最长连续" not in hint
