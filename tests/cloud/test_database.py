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


def test_other_tenant_can_run_concurrently_without_sharing_outputs(db, batch, enqueue, scope):
    other = replace(scope, tenant_id="another")
    enqueue(target=other)
    lease = db.claim("b", 30)
    assert lease.scope == other
    first = db.emit(batch, "text", {"delta": "one"})
    second = db.emit(db.start(lease, 1), "text", {"delta": "two"})
    assert first["sequence"] == second["sequence"] == 1
    assert first["scope"] == scope.wire() and second["scope"] == other.wire()
    assert first["eventId"] != second["eventId"]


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


@pytest.mark.parametrize("concurrent_main_stop", [False, True])
def test_blocked_run_allows_only_targeted_child_stop_and_keeps_original_position(db, scope, concurrent_main_stop):
    from test_acp_exchange import send
    from test_control_recovery import bind_child
    from test_input_reliability import cancel

    send(db, scope, 1)
    original = db.start(db.claim("old", 30), 8)
    bind_child(db, original)
    for _ in range(3):
        db.record_failure(original)
    db.release(original.lease)
    send(db, scope, 2)
    assert db.reserve("no-prompts", 30, sid=scope.key) is None
    cancel(db, scope, 3, "T1", operationId="op")
    stop = db.start(db.claim("targeted", 30), 8)
    assert len(stop.events) == 1 and stop.events[0]["type"] == "run.cancel"
    assert stop.events[0]["payload"]["operationId"] == "op"
    assert stop.run_id != original.run_id
    if concurrent_main_stop:
        cancel(db, scope, 4, "T1")
    db.finish(stop, "status", {"state": "not_active"})
    db.release(stop.lease)
    if not concurrent_main_stop:
        assert db.reserve("still-blocked", 30, sid=scope.key) is None
        assert db.resume(scope, original.run_id)
    resumed = db.start(db.claim("resume", 30), 8)
    assert resumed.run_id == original.run_id and resumed.events == original.events
    assert bool(db.controls(resumed)) == concurrent_main_stop


def test_receiver_never_gets_an_undisclosed_shorter_dispatch_deadline(db, batch):
    from box_agent.cloud.database import DISPATCH_SECONDS

    args = batch.lease.scope, batch.run_id, batch.lease.epoch, "action"
    db.renew(batch.lease, DISPATCH_SECONDS / 2)
    assert db.dispatch_remaining(*args) == 0
    db.renew(batch.lease, 30)
    assert db.dispatch_remaining(*args) == DISPATCH_SECONDS
    db.renew(batch.lease, .01)
    with db.tx() as tx:
        row = tx.one("SELECT expires,until_at FROM agent_sessions JOIN agent_dispatch_grants USING(sid)")
        assert row["expires"] >= row["until_at"]
