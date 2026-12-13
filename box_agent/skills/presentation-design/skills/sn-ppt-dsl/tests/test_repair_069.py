"""Exercise the single deck-wide correction without changing ordinary repair limits."""

import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from repair import (RepairLimitError, begin_repair, close_issue, load_ledger, record_build,
                    record_issue, unresolved_status, validate_build, validate_pass)
from review import file_hash, save_json


def exhausted_deck(folder):
    slides = folder / "slides"
    slides.mkdir(parents=True)
    pptx = folder / "presentation.pptx"
    pptx.write_bytes(b"original editable presentation")
    for page in (1, 2):
        source = slides / f"slide_{page:02}.xml"
        source.write_text(f"original page {page}")
        record_issue(pptx, page, "标题遮住正文", [str(source)], f"image-{page}")
        for attempt in (1, 2):
            begin_repair(pptx, [page])
            source.write_text(f"page {page}, ordinary repair {attempt}")
            plan = validate_build(pptx)
            pptx.write_bytes(f"built page {page}, attempt {attempt}".encode())
            record_build(pptx, plan)
            record_issue(pptx, page, "标题仍遮住第二行正文", [str(source)], f"image-{page}")
    refresh_evidence(pptx)
    return pptx


def refresh_evidence(pptx, *, record_fixes: bool = True):
    from text_verification import checker_fingerprint, pdf_text_extractor
    from verify import executable

    preview = pptx.parent / "preview"
    preview.mkdir(exist_ok=True)
    (preview / "presentation.pdf").write_bytes(b"%PDF-1.7\nsynthetic preview metadata fixture")
    cover = preview / "contact-sheet.png"
    cover.write_bytes(b"synthetic cover")
    pages = []
    records = []
    sources = {}
    for page in (1, 2):
        source = pptx.parent / "slides" / f"slide_{page:02}.xml"
        sources[f"slides/{source.name}"] = file_hash(source)
        image = preview / f"slide_{page:02}.png"
        image.write_bytes(f"synthetic page {page}".encode())
        digest = file_hash(image)
        pages.append({"page": page, "file": image.name, "sha256": digest, "risks": []})
        if record_fixes:
            issue = record_issue(pptx, page, "标题仍遮住第二行正文", [str(source)], digest,
                                 issue_kind="text_overlap")
            records.append({"page": page, "status": "fix", "finding": issue["finding"],
                            "image_sha256": digest,
                            "evidence_images": [{"file": image.name, "sha256": digest, "scale": "full"}]})
    save_json(preview / "manifest.json", {"source_sha256": file_hash(pptx), "pages": pages,
        "batches": [], "contact_sheet": {"file": cover.name, "sha256": file_hash(cover)},
        "slide_count": 2, "risk_pages": [],
        "text_verification": {"ok": True, "checker_sha256": checker_fingerprint(),
                              "extractor": pdf_text_extractor(executable("pdftotext"))}})
    save_json(pptx.parent / "qa/build.json", {"verification": {"sha256": file_hash(pptx)},
                                              "slide_source_sha256": sources})
    if record_fixes:
        save_json(pptx.parent / "qa/visual_review.json", {"source_sha256": file_hash(pptx),
                                                         "preview_directory": "preview", "page_results": records})


def change_json(path, mutate):
    value = json.loads(path.read_text())
    mutate(value)
    save_json(path, value)


def test_critical_correction_keeps_two_ordinary_attempts_and_requires_review(tmp_path):
    pptx = exhausted_deck(tmp_path / "deck")
    result = begin_repair(pptx, [2, 1], critical=True)
    assert result["critical"] and result["remaining_critical_repairs"] == 0
    assert load_ledger(pptx)["critical_repair"]["pages"] == [1, 2]
    assert all(len(issue["attempts"]) == 2 for issue in load_ledger(pptx)["issues"].values())
    with pytest.raises(ValueError, match="须修改源文件"):
        validate_pass(pptx, 1)
    for page in (1, 2):
        (pptx.parent / "slides" / f"slide_{page:02}.xml").write_text(f"critical corrected page {page}")
    plan = validate_build(pptx)
    pptx.write_bytes(b"critical corrected editable presentation")
    record_build(pptx, plan)
    assert unresolved_status(pptx) == "needs_fix"
    assert load_ledger(pptx)["critical_repair"]["status"] == "awaiting_review"
    for page in (1, 2):
        validate_pass(pptx, page)
        close_issue(pptx, page)
    ledger = load_ledger(pptx)
    assert ledger["critical_repair"]["status"] == "closed"
    assert all(len(issue["attempts"]) == 2 for issue in ledger["issues"].values())
    assert unresolved_status(pptx) is None
    with pytest.raises(ValueError, match="已使用一次"):
        begin_repair(pptx, [1], critical=True)


def test_failed_build_can_resume_only_the_same_critical_binding(tmp_path):
    pptx = exhausted_deck(tmp_path / "deck")
    original = pptx.read_bytes()
    begin_repair(pptx, [1], critical=True)
    with pytest.raises(ValueError, match="源文件未修改"):
        validate_build(pptx)
    assert begin_repair(pptx, [1], critical=True)["resumed"]
    with pytest.raises(ValueError, match="已使用一次"):
        begin_repair(pptx, [1, 2], critical=True)
    source = pptx.parent / "slides/slide_01.xml"
    source.write_text("corrected first page")
    first = validate_build(pptx)
    # A renderer/package failure leaves the old file and binding available for this attempt.
    assert validate_build(pptx) == first
    assert pptx.read_bytes() == original
    assert begin_repair(pptx, [1], critical=True)["resumed"]
    assert len(load_ledger(pptx)["issues"]["1"]["attempts"]) == 2


@pytest.mark.parametrize("defect", ["stale_pptx", "stale_observation", "missing_evidence",
                                   "modified_image", "visual_polish", "unspecified", "empty_finding",
                                   "source_binding", "ordinary_budget_remaining"])
def test_critical_requires_current_specific_hard_issue_and_evidence(tmp_path, defect):
    pptx = exhausted_deck(tmp_path / "deck")
    ledger_path = pptx.parent / "qa/repair_ledger.json"
    report_path = pptx.parent / "qa/visual_review.json"
    if defect == "stale_pptx":
        pptx.write_bytes(b"a different presentation")
    elif defect == "stale_observation":
        change_json(report_path, lambda data: data["page_results"][0].update(image_sha256="stale"))
    elif defect == "missing_evidence":
        change_json(report_path, lambda data: data["page_results"][0].update(evidence_images=[]))
    elif defect == "modified_image":
        (pptx.parent / "preview/slide_01.png").write_bytes(b"unreviewed replacement")
    elif defect in {"visual_polish", "unspecified"}:
        change_json(ledger_path, lambda data: data["issues"]["1"].update(issue_kind=defect))
    elif defect == "empty_finding":
        change_json(ledger_path, lambda data: data["issues"]["1"].update(finding=" "))
    elif defect == "source_binding":
        change_json(ledger_path, lambda data: data["issues"]["1"]["source_files"].update(
            {str(pptx.parent / "slides/slide_01.xml"): "stale"}))
    elif defect == "ordinary_budget_remaining":
        change_json(ledger_path, lambda data: data["issues"]["1"].update(attempts=[]))
    before = ledger_path.read_bytes()
    with pytest.raises(ValueError):
        begin_repair(pptx, [1], critical=True)
    assert ledger_path.read_bytes() == before


def test_critical_does_not_expand_to_shared_asset_pages(tmp_path):
    pptx = exhausted_deck(tmp_path / "deck")
    shared = pptx.parent / "assets/shared.png"
    shared.parent.mkdir()
    shared.write_bytes(b"original asset")
    change_json(pptx.parent / "qa/build.json", lambda data: data.update(page_asset_sha256={
        "1": {"assets/shared.png": file_hash(shared)}, "2": {"assets/shared.png": file_hash(shared)}}))
    begin_repair(pptx, [1], critical=True)
    original_ledger = load_ledger(pptx)
    shared.write_bytes(b"new shared asset")
    with pytest.raises(ValueError, match=r"实际还影响第 \[2\] 页"):
        validate_build(pptx)
    assert load_ledger(pptx) == original_ledger
    shared.write_bytes(b"original asset")
    (pptx.parent / "slides/slide_01.xml").write_text("local corrected first page")
    assert validate_build(pptx)["critical_repair"]["pages"] == [1]


def test_critical_still_unfixed_cannot_get_another_attempt(tmp_path):
    pptx = exhausted_deck(tmp_path / "deck")
    begin_repair(pptx, [1], critical=True)
    source = pptx.parent / "slides/slide_01.xml"
    source.write_text("still has an issue")
    plan = validate_build(pptx)
    pptx.write_bytes(b"built critical draft")
    record_build(pptx, plan)
    record_issue(pptx, 1, "正文依然被遮挡", [str(source)], "new-image", issue_kind="text_overlap")
    assert unresolved_status(pptx) == "partial"
    with pytest.raises(ValueError, match="已使用一次"):
        begin_repair(pptx, [1], critical=True)
    with pytest.raises(RepairLimitError) as failure:
        begin_repair(pptx, [1])
    assert failure.value.details["critical_used"]
    assert failure.value.details["deliverable"] == str(pptx)
    assert failure.value.details["attempts_used"] == 2


def test_existing_unapproved_source_changes_do_not_consume_the_critical_budget(tmp_path):
    pptx = exhausted_deck(tmp_path / "deck")
    source = pptx.parent / "slides/slide_02.xml"
    old = source.read_bytes()
    source.write_text("a new unrelated modification")
    with pytest.raises(ValueError, match="先恢复这些改动"):
        begin_repair(pptx, [1], critical=True)
    assert "critical_repair" not in load_ledger(pptx)
    source.write_bytes(old)
    assert begin_repair(pptx, [1], critical=True)["ok"]


def test_missing_text_evidence_can_start_correction_but_cannot_mark_pass(tmp_path):
    from review import record_review

    pptx = exhausted_deck(tmp_path / "deck")
    change_json(pptx.parent / "preview/manifest.json", lambda data: data.update(
        text_verification={"ok": False, "pages": [{"page": 1, "missing": "关键数字"}]}))
    assert begin_repair(pptx, [1], critical=True)["critical"]
    with pytest.raises(ValueError, match="文字保真检查"):
        record_review(pptx, pptx.parent / "preview", [1], "pass", "still missing text",
                      [str(pptx.parent / "preview/slide_01.png")])
    source = pptx.parent / "slides/slide_01.xml"
    source.write_text("missing key number restored")
    plan = validate_build(pptx)
    pptx.write_bytes(b"critical corrected missing number")
    record_build(pptx, plan)
    assert load_ledger(pptx)["issues"]["1"]["status"] == "awaiting_review"
    assert unresolved_status(pptx) == "partial"  # Page 2 remains independently exhausted.
    # Supply metadata for the newly rendered, text-verified presentation.
    refresh_evidence(pptx, record_fixes=False)
    result = record_review(pptx, pptx.parent / "preview", [1], "pass", "关键数字完整可见",
                           [str(pptx.parent / "preview/slide_01.png")])
    assert result["reviewed_final_pages"] == [1]
    assert load_ledger(pptx)["critical_repair"]["status"] == "closed"


def test_review_current_pptx_after_edit_can_start_critical_without_reverting_source(tmp_path):
    from review import record_review

    pptx = exhausted_deck(tmp_path / "deck")
    source = pptx.parent / "slides/slide_01.xml"
    exported_source = file_hash(source)
    exported_pptx = pptx.read_bytes()
    source.write_text("already corrected the overlapping title in the working source")
    working_source = file_hash(source)
    with pytest.raises(RepairLimitError):
        validate_build(pptx)
    record_review(pptx, pptx.parent / "preview", [1], "fix", "标题仍遮住第二行正文",
                  [str(pptx.parent / "preview/slide_01.png")], [str(source)],
                  issue_kind="text_overlap")
    assert load_ledger(pptx)["issues"]["1"]["source_files"][str(source)] == working_source
    assert begin_repair(pptx, [1], critical=True)["critical"]
    critical = load_ledger(pptx)["issues"]["1"]["critical_attempt"]
    assert critical["before_source_sha256"][str(source)] == exported_source
    assert critical["working_source_sha256"][str(source)] == working_source
    assert file_hash(source) == working_source
    assert pptx.read_bytes() == exported_pptx
    plan = validate_build(pptx)
    pptx.write_bytes(b"now includes the approved existing working-source correction")
    record_build(pptx, plan)
    refresh_evidence(pptx, record_fixes=False)
    result = record_review(pptx, pptx.parent / "preview", [1], "pass", "新稿标题与正文已分开",
                           [str(pptx.parent / "preview/slide_01.png")])
    assert result["reviewed_final_pages"] == [1]
    assert len(load_ledger(pptx)["issues"]["1"]["attempts"]) == 2


def test_reviewed_working_shared_asset_cannot_expand_critical_pages(tmp_path):
    from review import record_review

    pptx = exhausted_deck(tmp_path / "deck")
    shared = pptx.parent / "assets/shared.png"
    shared.parent.mkdir()
    shared.write_bytes(b"original shared asset")
    change_json(pptx.parent / "qa/build.json", lambda data: data.update(page_asset_sha256={
        "1": {"assets/shared.png": file_hash(shared)}, "2": {"assets/shared.png": file_hash(shared)}}))
    shared.write_bytes(b"already edited shared asset")
    source = pptx.parent / "slides/slide_01.xml"
    record_review(pptx, pptx.parent / "preview", [1], "fix", "共用图片遮住正文",
                  [str(pptx.parent / "preview/slide_01.png")], [str(source), str(shared)],
                  issue_kind="text_overlap")
    with pytest.raises(ValueError, match="影响第 \\[2\\] 页"):
        begin_repair(pptx, [1], critical=True)
    assert "critical_repair" not in load_ledger(pptx)


def test_legacy_issue_defaults_to_unspecified_and_rejects_unknown_kind(tmp_path):
    folder = tmp_path / "deck"
    (folder / "slides").mkdir(parents=True)
    source = folder / "slides/slide_01.xml"
    source.write_text("original source")
    pptx = folder / "presentation.pptx"
    pptx.write_bytes(b"original presentation")
    issue = record_issue(pptx, 1, "正文重叠", [str(source)], "image")
    assert issue["issue_kind"] == "unspecified"
    with pytest.raises(ValueError, match="未知问题类型"):
        record_issue(pptx, 1, "正文重叠", [str(source)], "image", issue_kind="fake-pass")
    assert begin_repair(pptx, [1])["remaining_attempts"] == {"1": 1}


def test_failed_review_after_repair_cannot_pass_without_rebuild(tmp_path):
    from review import record_review

    folder = tmp_path / "deck"
    (folder / "slides").mkdir(parents=True)
    source = folder / "slides/slide_01.xml"
    source.write_text("original")
    pptx = folder / "presentation.pptx"
    pptx.write_bytes(b"original pptx")
    record_issue(pptx, 1, "正文重叠", [str(source)], "image")
    begin_repair(pptx, [1])
    source.write_text("ordinary fix 1")
    plan = validate_build(pptx)
    pptx.write_bytes(b"ordinary built 1")
    record_build(pptx, plan)
    record_issue(pptx, 1, "仍然重叠", [str(source)], "image-after-1")
    assert load_ledger(pptx)["issues"]["1"]["status"] == "needs_fix"
    with pytest.raises(ValueError, match="须修改源文件"):
        validate_pass(pptx, 1)

    critical_pptx = exhausted_deck(tmp_path / "critical-deck")
    begin_repair(critical_pptx, [1], critical=True)
    critical_source = critical_pptx.parent / "slides/slide_01.xml"
    critical_source.write_text("critical attempt")
    plan = validate_build(critical_pptx)
    critical_pptx.write_bytes(b"critical built pptx")
    record_build(critical_pptx, plan)
    refresh_evidence(critical_pptx, record_fixes=False)
    image = str(critical_pptx.parent / "preview/slide_01.png")
    record_review(critical_pptx, critical_pptx.parent / "preview", [1], "fix", "正文依然被遮挡",
                  [image], [str(critical_source)], issue_kind="text_overlap")
    assert load_ledger(critical_pptx)["issues"]["1"]["status"] == "exhausted"
    previous = load_ledger(critical_pptx)
    with pytest.raises(RepairLimitError, match="集中纠错均已用尽") as rejected:
        validate_pass(critical_pptx, 1)
    assert rejected.value.details["next_action"] == "deliver_partial"
    assert rejected.value.details["deliverable"] == str(critical_pptx)
    with pytest.raises(RepairLimitError, match="集中纠错均已用尽") as review:
        record_review(critical_pptx, critical_pptx.parent / "preview", [1], "pass", "强行通过", [image])
    assert review.value.details["next_action"] == "deliver_partial"
    assert load_ledger(critical_pptx) == previous
    assert load_ledger(critical_pptx)["critical_repair"]["status"] == "awaiting_review"
    assert unresolved_status(critical_pptx) == "partial"


def test_ordinary_repair_cannot_start_during_active_critical_repair(tmp_path):
    pptx = exhausted_deck(tmp_path / "deck")
    slide_3 = pptx.parent / "slides/slide_03.xml"
    slide_3.write_text("original page 3")
    change_json(pptx.parent / "qa/build.json",
                lambda data: data["slide_source_sha256"].update({"slides/slide_03.xml": file_hash(slide_3)}))
    record_issue(pptx, 3, "第3页需要普通返修", [str(slide_3)], "image-3")
    begin_repair(pptx, [1], critical=True)
    with pytest.raises(ValueError, match="集中硬伤纠错"):
        begin_repair(pptx, [3])
    assert load_ledger(pptx)["issues"]["3"]["status"] == "needs_fix"
    assert load_ledger(pptx)["issues"]["3"]["attempts"] == []

    (pptx.parent / "slides/slide_01.xml").write_text("critical corrected page 1")
    plan = validate_build(pptx)
    pptx.write_bytes(b"critical built pptx")
    record_build(pptx, plan)
    assert begin_repair(pptx, [3])["ok"]


def test_repeat_repair_after_critical_build_directs_inspection_not_another_correction(tmp_path):
    pptx = exhausted_deck(tmp_path / "deck")
    begin_repair(pptx, [1], critical=True)
    (pptx.parent / "slides/slide_01.xml").write_text("corrected page")
    plan = validate_build(pptx)
    pptx.write_bytes(b"corrected presentation")
    record_build(pptx, plan)
    before = load_ledger(pptx)
    with pytest.raises(RepairLimitError) as denied:
        begin_repair(pptx, [1])
    assert denied.value.details["next_action"] == "inspect_pending_pages"
    assert "repair-start" not in str(denied.value)
    assert load_ledger(pptx) == before
    validate_pass(pptx, 1)


def test_rejected_submit_returns_the_same_recovery_as_repair_start(tmp_path):
    from dsl import submit_page
    from repair import archive_sources

    pptx = exhausted_deck(tmp_path / "deck")
    page = pptx.parent / "slides/slide_01.xml"
    archive_sources(pptx, pptx.parent, file_hash(pptx), {page: page.read_bytes()})
    with pytest.raises(RepairLimitError) as denied:
        begin_repair(pptx, [1])
    rejected = submit_page(pptx.parent, 1, b"different source", False)
    assert not rejected["saved"]
    assert rejected["next_action"] == denied.value.details["next_action"]
    assert rejected["attempts_used"] == 2
    assert Path(rejected["exported_source"]).read_bytes() == page.read_bytes()
