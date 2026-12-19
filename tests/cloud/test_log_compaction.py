from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from box_agent.cloud.contracts import checked, encode
from box_agent.cloud.log_compaction import compact_events
from box_agent.cloud.runtime import completed_turn
from box_agent.schema import Message
from box_agent.session_log import SessionLog


def _log(events):
    return closing(SessionLog(Path("session.jsonl"), {}, events, None, None, commit_events=lambda *_: None))


def _answer(log, identifier, *, summarize=False):
    turn = log.next_turn_number()
    step = {"turn": turn, "step": 1}
    user = Message(role="user", content=identifier, input_facts={"id": identifier, "fingerprint": identifier})
    log.append_unlogged_messages([*log.replay().messages, user], **step)
    log.append("turn/start", {"turn": turn})
    log.append("step/start", step)
    if summarize:
        source = tuple(message._surface_seq for message in log.replay().messages)
        head = Message(role="user", source="runtime", content="Summary", summary_body="Summary",
                       compaction_node="summary_head")
        plan = SimpleNamespace(source_seqs=source, head=head, cut_index=len(source), cut_seq=source[-1],
                               rewrites={}, appends=[])
        log.append("compaction/start", {**step, "format": 2})
        log.commit_compaction(plan, **step)
        log.append("compaction/end", {**step, "format": 2, "mode": "summary", "cutSeq": source[-1],
                                      "summaryInput": [min(source), max(source)], "summaryOmitted": []})
    log.append("request/header", {**step, "header": {"system": "x" * 5000}})
    log.append("request/context", {**step, "model": "test"})
    reply = Message(role="assistant", content=f"reply {turn}")
    log.mark_model_response(reply, turn)
    log.append_unlogged_messages([*log.replay().messages, reply], **step)
    log.append("step/end", step)
    log.append("turn/end", {"turn": turn, "reason": {"kind": "completed"}})
    log.flush()


@pytest.fixture
def events():
    with _log([]) as log:
        _answer(log, "first")
        _answer(log, "second", summarize=True)
        return list(log.events)


def test_cold_replay_and_retries_keep_inputs_after_cleaning_summarized_requests(events, batch):
    original = deepcopy(events)
    compacted = compact_events(events)
    assert compacted and events == original
    assert len(encode(compacted).encode()) < len(encode(events).encode()) - 5000
    for i, record in enumerate(compacted):
        assert record["seq"] == i
        checked("session_event", {"schemaVersion": 1, "sequence": i + 1, "record": record})
    with _log(events) as old, _log(compacted) as fresh:
        assert old.replay() == fresh.replay()
        assert fresh.replay().model_round == 2
        assert fresh.next_turn_number() == 3
        assert [e["data"]["turn"] for e in fresh.events_of_type("request/header")] == [2]
        assert fresh.has_committed_input("first")
        retry = replace(batch, attempt=2, events=[{"eventId": "first"}])
        assert completed_turn(fresh, retry) == ("completed", {"text": "reply 1", "restored": True})
        data = next(fresh.events_of_type("compaction/end"))["data"]
        assert compacted[data["cutSeq"]]["data"]["content"] == "second"
        assert [compacted[n]["data"]["content"] for n in data["summaryInput"]] == ["first", "second"]
        assert compact_events(compacted) is None
        _answer(fresh, "third", summarize=True)
        again = compact_events(list(fresh.events))
        assert again
        with _log(again) as final:
            assert final.replay() == fresh.replay()
            assert final.has_committed_input("second")
            assert final.next_turn_number() == 4


@pytest.mark.parametrize("kind", [
    "device/state", "tool/result", "tool/call", "history/revise", "surface/reset", "unknown/optional",
])
def test_cleanup_skips_unknown_dependencies_and_position_sensitive_events(events, kind):
    events.append({"seq": len(events), "type": kind, "data": {}, "time": 1, "ignorable": True})
    assert compact_events(events) is None


def test_incomplete_turn_or_uncommitted_summary_cannot_release_events(events):
    end = next(e for e in events if e["type"] == "compaction/end")
    assert compact_events(events[:end["seq"]]) is None
    assert compact_events(events[:-1]) is None
    end["data"]["mode"] = "error"
    assert compact_events(events) is None


@pytest.mark.parametrize(("kind", "extra"), [
    ("turn/end", {"reason": {"kind": "waiting_for_user"}}),
    ("turn/end", {"undispatchedHeaderSeq": 3}),
    ("step/end", {"step": 2}),
    ("request/context", {"inputContext": {"pending": True}}),
    ("compaction/end", {"headTruncated": True}),
    ("compaction/end", {"summaryOmitted": [[0, 1]]}),
    ("compaction/end", {"cutSeq": 0}),
])
def test_cleanup_preserves_traces_for_uncertain_replay_or_dispatch(events, kind, extra):
    next(e for e in events if e["type"] == kind)["data"].update(extra)
    assert compact_events(events) is None


def test_cleanup_rejects_dangling_or_inconsistent_sequence_references(events):
    end = next(e for e in events if e["type"] == "compaction/end")
    end["data"]["summaryInput"] = [0, 3000]
    assert compact_events(events) is None
    del end["data"]["summaryInput"]
    head = next(e for e in events if "sourceEventSeqs" in e)
    head["sourceEventSeqs"] = [0]
    assert compact_events(events) is None
