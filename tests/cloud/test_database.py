import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from box_agent.cloud.contracts import checked, parse_event
from box_agent.cloud.database import LostLease, SessionStore
from box_agent.schema import Message
from box_agent.session_log import SessionLogDurabilityError


def test_batch_is_ordered_and_transport_replay_is_idempotent(db, enqueue):
    first = enqueue(eid="one")
    enqueue(eid="one")
    second = enqueue(eid="two")
    timer = enqueue("timer.triggered", scheduleId="weekly", scheduledAt="2026-12-15")
    enqueue("timer.triggered", scheduleId="weekly", scheduledAt="2026-12-15")
    lease = db.claim("a", 30)
    batch = db.start(lease, 16)
    assert batch.events == [first, second]
    assert batch.request()["inputIds"] == ["one", "two"]
    db.finish(batch, "completed", {})
    db.release(lease)
    lease = db.claim("b", 30)
    batch = db.start(lease, 16)
    assert batch.events == [timer]
    db.finish(batch, "completed", {})
    db.release(lease)
    assert db.claim("c", 30) is None


def test_takeover_fences_old_log_and_outbox_and_preserves_run(db, batch):
    writer = SessionStore(db, batch.lease).open()
    db.emit(batch, "text", {"delta": "one"})
    assert db.claim("other", 30) is None
    db.renew(batch.lease, -1)
    new = db.claim("other", 30)
    assert new.epoch > batch.lease.epoch
    again = db.start(new, 1)
    assert again.run_id == batch.run_id and again.attempt == 2
    with pytest.raises(LostLease):
        db.finish(batch, "completed", {})
    writer.append("turn/start", {"turn": 1})
    with pytest.raises(SessionLogDurabilityError):
        writer.flush()
    writer.close()
    assert not SessionStore(db, new).open().events
    db.finish(again, "completed", {"text": "final"})
    outputs = db.unsent(5)
    assert [e["sequence"] for e in outputs] == [1, 2]
    assert checked("output_event", outputs[1])["event"]["sequence"] == 2
    db.mark_sent(outputs)
    assert not db.unsent(10)


def test_database_compaction_and_replay_without_file(db, batch):
    store = SessionStore(db, batch.lease)
    writer = store.open()
    messages = [Message(role="user", content="old"), Message(role="assistant", content="reply"),
                Message(role="user", content="latest")]
    writer.append_unlogged_messages(messages, turn=1, step=1)
    head = Message(role="user", source="runtime", content="summary", summary_body="summary",
                   compaction_node="summary_head")
    seqs = tuple(m._surface_seq for m in messages)
    plan = SimpleNamespace(source_seqs=seqs, head=head, cut_index=3, cut_seq=seqs[2], rewrites={}, appends=[])
    writer.append("compaction/start", {"format": 2})
    writer.commit_compaction(plan, turn=1, step=2)
    writer.flush()
    writer.close()
    assert not writer.path.exists()
    db.release(batch.lease)
    reader = SessionStore(db, db.claim("next", 30)).open()
    assert [m.content for m in reader.replay().messages] == ["summary", "latest"]
    reader.close()


def test_other_tenant_can_run_concurrently_and_receipts_do_not_regress(db, batch, enqueue, scope):
    other = replace(scope, tenant_id="another")
    enqueue(target=other)
    lease = db.claim("b", 30)
    assert lease.scope == other
    event = db.emit(batch, "text", {})
    for status in ("delivered", "read", "sent"):
        db.delivery(batch.lease, dict(outputEventId=event["eventId"], status=status))
    assert db.reported(batch.lease)[0]["status"] == "read"
    assert db.reported(lease) == []


def test_invalid_output_rolls_back_whole_batch_and_both_sequences(db, batch):
    with pytest.raises(ValueError):
        db.emit_many(batch, [("text", {"delta": "draft"}), ("invalid", {})])
    assert not db.unsent(3)
    events = db.emit_many(batch, [("text", {"delta": "hello"}), ("usage", {"totalTokens": 5})])
    assert [(e["sequence"], e["event"]["sequence"]) for e in events] == [(1, 1), (2, 2)]
    assert db.unsent(2) == events
    db.finish(batch, "completed", {})
    with pytest.raises(LostLease):
        db.emit(batch, "text", {"delta": "too late"})
    assert [e["sequence"] for e in db.unsent(10)] == [1, 2, 3]


def test_read_only_snapshots_reject_expired_owner(db, batch):
    db.renew(batch.lease, -1)
    for read in (lambda: db.controls(batch), lambda: db.check(batch.lease), SessionStore(db, batch.lease).open):
        with pytest.raises(LostLease):
            read()


def test_input_contract_requires_supported_version_and_valid_payload(enqueue):
    event = enqueue()
    assert parse_event(json.dumps(event)) == event
    for update in [{"schemaVersion": 2}, {"type": "unknown"}, {"payload": {}}]:
        with pytest.raises(ValueError):
            parse_event(json.dumps({**event, **update}))


def test_recovery_attempts_are_not_failures_and_suspended_inputs_remain_resumable(db, batch):
    for _ in range(5):
        db.renew(batch.lease, -1)
        batch = db.start(db.claim("next", 60), 16)
    assert batch.attempt == 6
    assert not db.record_failure(batch)
    assert not db.record_failure(batch)
    assert db.record_failure(batch)
    assert not db.resume(batch.lease.scope, batch.run_id)
    db.release(batch.lease)
    assert db.claim("next", 60) is None
    assert not db.resume(replace(batch.lease.scope, user_id="other"), batch.run_id)
    assert db.resume(batch.lease.scope, batch.run_id)
    restored = db.start(db.claim("next", 60), 16)
    assert restored.events == batch.events
    assert restored.run_id == batch.run_id


def test_old_suspended_batch_never_reopens_over_later_history(db, batch, enqueue):
    for _ in range(3):
        db.record_failure(batch)
    db.release(batch.lease)
    enqueue(text="new question")
    current = db.start(db.claim("new", 30), 8)
    writer = SessionStore(db, current.lease).open()
    writer.append_unlogged_messages([Message(role="user", content="question")], turn=1, step=1)
    writer.flush()
    writer.close()
    db.finish(current, "completed", {})
    db.release(current.lease)
    assert not db.resume(batch.lease.scope, batch.run_id)
