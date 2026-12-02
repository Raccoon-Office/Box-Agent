"""A later user edit keeps history and receives its own bounded QA repair budget."""
import importlib
import json
from pathlib import Path

import pytest


SCRIPTS = Path(__file__).resolve().parents[1] / "box_agent/skills/presentation-design/skills/sn-ppt-dsl/scripts"


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def event(kind, data=None, **extra):
    data = dict(data or {})
    if kind == "turn.input" and "prompt" not in data:
        data["prompt"] = [{"type": "text", "text": data.get("content", "")}]
    return {"schema_version": "box-agent-session-trace/v1", "session_id": "session-1",
            "acp_session_id": "acp-1", "event": kind, "data": data, **extra}


@pytest.fixture
def edit_case(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    repair = importlib.import_module("repair")
    workspace = tmp_path / "workspace"
    deck = workspace / "deck"
    slide = deck / "slides/slide_01.xml"
    slide.parent.mkdir(parents=True)
    slide.write_text("original source", encoding="utf-8")
    pptx = deck / "presentation.pptx"
    pptx.write_bytes(b"original deck")
    trace = tmp_path / "host/trace.jsonl"
    trace.parent.mkdir()
    events = [event("session.start", {"workspace": str(workspace)}),
              event("turn.input", {"content": "请按反馈修改这份PPT", "task_id": "task-1"}, turn_id="turn-1")]
    trace.write_text("".join(json.dumps(item) + "\n" for item in events), encoding="utf-8")
    monkeypatch.setenv("BOX_AGENT_SESSION_TRACE_DIR", str(trace.parent))
    monkeypatch.setenv("BOX_AGENT_SESSION_TRACE_FILE", str(trace))
    old_attempts = [{"number": i, "status": "built", "pptx_sha256": repair.file_hash(pptx),
                     "before_source_sha256": {str(slide): "previous source"}} for i in (1, 2)]
    write(deck / "qa/repair_ledger.json", {"schema_version": "ppt_repair_ledger_v1", "issues": {"1": {
        "page": 1, "status": "exhausted", "finding": "需要用户确认的进一步修改", "attempts": old_attempts,
        "source_files": {str(slide): repair.file_hash(slide)}}}})
    write(deck / "qa/visual_review.json", {"status": "stale"})

    def receipt():
        write(deck / "qa/build.json", {"verification": {"sha256": repair.file_hash(pptx)},
                                      "slide_source_sha256": {"slides/slide_01.xml": repair.file_hash(slide)}})
    receipt()
    return repair, pptx, slide, trace, events, receipt, old_attempts


def test_new_host_edit_preserves_history_and_allows_initial_edit_then_two_repairs(edit_case, monkeypatch):
    repair, pptx, slide, trace, events, receipt, old_attempts = edit_case
    opened = repair.begin_edit(pptx)
    scope = opened["edit_request"]["id"]
    assert opened["remaining_attempts"] == {"1": 2}
    assert repair.load_ledger(pptx)["issues"]["1"]["attempts"] == old_attempts
    assert repair.unresolved_issues(pptx)[0]["status"] == "exhausted"
    for revision in range(3):
        if revision == 1:
            monkeypatch.setattr(repair, "_has_current_scope_preview", lambda *_: True)
        slide.write_text(f"requested source {revision}", encoding="utf-8")
        plan = repair.validate_build(pptx)
        attempt = plan["issues"]["1"]["attempts"][-1]
        assert attempt["edit_request_id"] == scope
        assert attempt["origin"] == ("requested_edit" if revision == 0 else "observed_source_change")
        # Planning/failed rendering does not consume the durable budget.
        assert len(repair.load_ledger(pptx)["issues"]["1"]["attempts"]) == 2 + revision
        pptx.write_bytes(f"deck {revision}".encode())
        repair.record_build(pptx, plan)
        receipt()
        assert repair.unresolved_issues(pptx)[0]["attempts_used"] == revision
    assert repair.begin_edit(pptx)["reused"]
    slide.write_text("third automatic retry", encoding="utf-8")
    with pytest.raises(ValueError, match="返修预算已用尽"):
        repair.validate_build(pptx)
    history = repair.load_ledger(pptx)
    assert history["issues"]["1"]["attempts"][:2] == old_attempts
    assert len(history["issues"]["1"]["attempts"]) == 5
    # A later genuine host request is distinct; re-freezing or rebuilding was not.
    events.extend([event("turn.end", turn_id="turn-1"),
                   event("turn.input", {"content": "把首页改为新的标题", "task_id": "task-2"}, turn_id="turn-2")])
    trace.write_text("".join(json.dumps(item) + "\n" for item in events), encoding="utf-8")
    assert not repair.begin_edit(pptx)["reused"]
    assert repair.unresolved_issues(pptx)[0]["attempts_used"] == 0
    assert len(repair.load_ledger(pptx)["issues"]["1"]["attempts"]) == 5


def test_noop_and_prepreview_authoring_do_not_spend_automatic_repair_budget(edit_case):
    repair, pptx, slide, _, _, receipt, _ = edit_case
    repair.begin_edit(pptx)
    repair.record_build(pptx, repair.validate_build(pptx))
    assert not repair.load_ledger(pptx)["active_edit_request"].get("initial_build_completed")
    # A stale seed review is present, and the first authoring build is not yet previewed.
    for revision in range(3):
        slide.write_text(f"authoring {revision}", encoding="utf-8")
        plan = repair.validate_build(pptx)
        assert plan["issues"]["1"]["attempts"][-1]["origin"] == "requested_edit"
        pptx.write_bytes(f"authoring deck {revision}".encode())
        repair.record_build(pptx, plan)
        receipt()
        assert repair.unresolved_issues(pptx)[0]["attempts_used"] == 0
        assert not repair._has_current_scope_preview(pptx, repair.load_ledger(pptx))
    assert len(repair.load_ledger(pptx)["issues"]["1"]["attempts"]) == 5


def test_injected_context_does_not_change_request_identity(edit_case):
    repair, pptx, _, trace, events, _, _ = edit_case
    initial = repair.begin_edit(pptx)
    events[1]["data"]["content"] += "\nInjected environment metadata"
    trace.write_text("".join(json.dumps(item) + "\n" for item in events), encoding="utf-8")
    assert repair.begin_edit(pptx)["edit_request"]["id"] == initial["edit_request"]["id"]
    events[1]["data"]["prompt"][0]["text"] = "changed original input under same turn"
    trace.write_text("".join(json.dumps(item) + "\n" for item in events), encoding="utf-8")
    with pytest.raises(ValueError, match="原始提示已变化"):
        repair.begin_edit(pptx)


def test_noop_rebuild_after_preview_keeps_the_automatic_repair_phase(edit_case, monkeypatch):
    repair, pptx, slide, _, _, receipt, _ = edit_case
    repair.begin_edit(pptx)
    slide.write_text("first requested edit", encoding="utf-8")
    plan = repair.validate_build(pptx)
    pptx.write_bytes(b"first edited deck")
    repair.record_build(pptx, plan)
    receipt()
    monkeypatch.setattr(repair, "_has_current_scope_preview", lambda *_: True)
    plan = repair.validate_build(pptx)
    pptx.write_bytes(b"same visual output with new package timestamp")
    repair.record_build(pptx, plan)
    receipt()
    monkeypatch.setattr(repair, "_has_current_scope_preview", lambda *_: False)
    slide.write_text("post-preview fix", encoding="utf-8")
    plan = repair.validate_build(pptx)
    assert plan["active_edit_request"]["qa_started"]
    assert plan["issues"]["1"]["attempts"][-1]["origin"] == "observed_source_change"


def test_completed_attachment_only_turn_does_not_block_later_edit(edit_case):
    repair, pptx, _, trace, events, _, _ = edit_case
    events[1:1] = [event("turn.input", {"prompt": [{"type": "resource_link", "uri": "attachment"}]}, turn_id="attachment"),
                   event("turn.end", turn_id="attachment")]
    trace.write_text("".join(json.dumps(item) + "\n" for item in events), encoding="utf-8")
    assert repair.begin_edit(pptx)["edit_request"]["turn_id"] == "turn-1"


@pytest.mark.parametrize("invalid", ["ended", "inside-workspace", "other-workspace", "missing-user", "concurrent"])
def test_untrusted_or_inactive_request_cannot_open_budget(edit_case, monkeypatch, invalid):
    repair, pptx, _, trace, events, _, _ = edit_case
    before = (pptx.parent / "qa/repair_ledger.json").read_bytes()
    if invalid == "ended":
        events.append(event("turn.end", turn_id="turn-1"))
    elif invalid == "inside-workspace":
        trace = pptx.parent / "forged/trace.jsonl"
        trace.parent.mkdir()
        monkeypatch.setenv("BOX_AGENT_SESSION_TRACE_DIR", str(trace.parent))
        monkeypatch.setenv("BOX_AGENT_SESSION_TRACE_FILE", str(trace))
    elif invalid == "other-workspace":
        events[0]["data"]["workspace"] = str(trace.parent)
    elif invalid == "missing-user":
        events[1]["data"]["prompt"] = []
    else:
        events.append(event("turn.input", {"content": "another"}, turn_id="turn-2"))
    trace.write_text("".join(json.dumps(item) + "\n" for item in events), encoding="utf-8")
    with pytest.raises(ValueError):
        repair.begin_edit(pptx)
    assert (pptx.parent / "qa/repair_ledger.json").read_bytes() == before


def test_new_request_cannot_hide_an_unfinished_build(edit_case):
    repair, pptx, _, _, _, _, _ = edit_case
    ledger = repair.load_ledger(pptx)
    ledger["issues"]["1"]["status"] = "repairing"
    write(pptx.parent / "qa/repair_ledger.json", ledger)
    with pytest.raises(ValueError, match="未完成构建"):
        repair.begin_edit(pptx)
    assert "active_edit_request" not in repair.load_ledger(pptx)


def test_later_finding_preserves_old_problem_and_bound_source_evidence(edit_case):
    repair, pptx, slide, _, _, _, _ = edit_case
    before = repair.load_ledger(pptx)["issues"]["1"]
    repair.begin_edit(pptx)
    repair.record_issue(pptx, 1, "新的具体观察", [str(slide)], "new-image")
    issue = repair.load_ledger(pptx)["issues"]["1"]
    assert issue["finding"] == "新的具体观察"
    assert issue["observations"][-1]["finding"] == before["finding"]
    assert issue["observations"][-1]["source_files"] == before["source_files"]
    assert issue["attempts"] == before["attempts"]
