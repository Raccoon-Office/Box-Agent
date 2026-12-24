"""Regression coverage for transaction coalescing on the assistant ACP path."""
import asyncio
import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from types import SimpleNamespace

import pytest

from box_agent.cloud import wakeup
from box_agent.cloud.acp import receive
from box_agent.cloud.context import RunContext
from box_agent.cloud.contracts import digest
from box_agent.cloud.database import LostLease, Tx
from cloud_db import LocalDatabase as Database
from box_agent.cloud.exchange import DuplicateTurn, admit, queue_outputs
from box_agent.events import ContentEvent, TokenUsageEvent
from test_acp_exchange import packets, prompt, send
from test_ask_user import answer, ask, cards
from test_ingress import message
from test_runtime import Model, host
from test_worker import setup


def test_plain_prompt_is_inserted_ready_once_and_duplicate_does_not_wake(db, scope):
    with db.tx() as tx:
        tx.execute("CREATE TRIGGER no_staging BEFORE UPDATE ON agent_inbox "
                   "BEGIN SELECT RAISE(ABORT,'unexpected rewrite'); END")
    event = send(db, scope, 1)
    assert admit(db, scope, [("retry", event)]) == ("", False)
    with db.tx() as tx:
        tx.execute("DROP TRIGGER no_staging")
    batch = db.start(db.claim("worker", 60), 8)
    assert batch.events == [event]
    db.finish(batch, "completed", {})
    db.release(batch.lease)
    assert admit(db, scope, [("late", event)]) == ("", False)
    assert db.claim("other", 60) is None


def test_connected_followup_updates_position_and_eligibility_together(db, scope):
    assert db.bind(scope.user_id, "ws")
    first = message(scope, 1)
    assert admit(db, scope, [("", first)], binding="ws") == ("", True)
    with db.tx() as tx:
        tx.execute("UPDATE agent_sessions SET ready=NULL")
    with pytest.raises(DuplicateTurn):
        admit(db, scope, [("", first)], binding="ws")
    with db.tx() as tx:
        row = tx.one("SELECT inputs,ready FROM agent_sessions")
        assert row["inputs"] == 1 and row["ready"] is None
    before = db.local.total_changes
    assert admit(db, scope, [("", message(scope, 2))], binding="ws") == ("", True)
    assert db.local.total_changes - before == 2
    with db.tx() as tx:
        row = tx.one("SELECT inputs,ready FROM agent_sessions")
        assert row["ready"] <= tx.now()
        assert tx.one("SELECT position FROM agent_inbox WHERE eid='e2'")["position"] == f"ws{row['inputs']:020d}"
    assert admit(db, scope, [("", message(scope, 3))], binding="ws") == ("", True)
    with db.tx() as tx:
        assert tx.one("SELECT ready FROM agent_sessions")["ready"] == row["ready"]


def test_settlement_retires_only_the_main_stop_and_rolls_back_on_a_stale_run(db, scope):
    send(db, scope, 1)
    batch = db.start(db.claim("worker", 60), 8)
    stops = [dict(runId=batch.run_id), dict(runId=batch.run_id, operationId="child"), dict(runId="other")]
    db.accept(scope, [(str(i), dict(scope=scope.wire(), eventId=f"stop-{i}", type="run.cancel", payload=data))
                      for i, data in enumerate(stops)])
    reply = dict(text="done", live=True, streamed=True)
    body = db.finish(batch, "completed", reply)
    assert json.loads(body)["message"] == "done"
    with pytest.raises(LostLease):
        db.finish(batch, "completed", reply)
    with db.tx() as tx:
        pending = tx.execute("SELECT eid FROM agent_inbox WHERE state='pending' ORDER BY eid")
        assert [r["eid"] for r in pending] == ["stop-1", "stop-2"]
        assert tx.one("SELECT outputs FROM agent_sessions")["outputs"] == 1
        only, = tx.execute("SELECT body FROM agent_outbox")
        assert only["body"] == body


def test_retry_by_turn_does_not_execute_twice_or_emit_a_second_terminal(db, scope):
    first = receive(scope, "p", prompt(scope, 1), {})
    retry = receive(scope, "p", prompt(scope, 1), {})
    assert first["eventId"] != retry["eventId"]
    assert admit(db, scope, [("1", first)]) == ("", True)
    assert admit(db, scope, [("2", retry)]) == ("", False)
    batch = db.start(db.claim("first", 60), 8)
    assert batch.events == [first]
    send(db, scope, 3, prompt(scope, 1, prompt=[{"type": "text", "text": "changed"}]))
    send(db, scope, 4, prompt(scope, 1), payer="different")
    assert not packets(db)
    db.finish(batch, "completed", {})
    db.release(batch.lease)
    send(db, scope, 5, prompt(scope, 1))
    other = prompt(scope, 6, _meta={"turnId": "T1"})
    send(db, scope, 6, other)
    send(db, scope, 7, other)
    assert db.claim("again", 60) is None
    success, conflict = packets(db)
    assert success["id"] == "web/1" and success["result"]["stopReason"] == "end_turn"
    assert conflict["id"] == "web/6" and conflict["error"]["code"] == -32602
    peer = replace(scope, tenant_id="peer")
    send(db, peer, 1)
    assert db.claim("peer", 60).scope == peer


@pytest.mark.asyncio
async def test_retried_decision_keeps_its_first_claim_and_sends_only_one_reply(db, scope):
    from test_ask_user import setup as setup_questions
    from test_runtime import Model

    model = Model()
    model.responses = [ask(), "OK"]
    worker = setup_questions(db, model)
    try:
        send(db, scope, 1)
        assert await worker.once()
        card, = cards(db)
        event = answer(db, scope, 2, card, selectedOptionId="pdf")
        assert not admit(db, scope, [("retry", dict(event, eventId="retry"))])[1]
        assert await worker.once()
        assert not admit(db, scope, [("late", dict(event, eventId="late"))])[1]
        assert not await worker.once()
        assert len(model.requests) == 2
        responses = [p for p in packets(db) if "id" in p]
        assert [p["id"] for p in responses] == ["web/1", "web/2"]
        assert all("result" in p for p in responses)
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await worker.application.api.close()


@pytest.mark.parametrize("field", ["deviceDelegation", "device_delegation", "historyEdit", "history_edit"])
def test_execution_only_prompt_never_reaches_the_assistant(db, scope, field):
    send(db, scope, 1, prompt(scope, 1, _meta={"turnId": "T1", field: {}}))
    send(db, scope, 2, prompt(scope, 2, **{field: {}}))
    send(db, scope, 3, **{field: {}})
    assert [p["error"]["code"] for p in packets(db)] == [-32602] * 3
    assert db.claim("never", 60) is None


def test_cancel_rejects_ambiguous_target_and_accepts_metadata_alone(db, scope):
    send(db, scope, 1)
    batch = db.start(db.claim("worker", 60), 1)
    send(db, scope, 2)
    turns = {"web/1": "T1", "web/2": "T2"}
    cancel = dict(jsonrpc="2.0", method="session/cancel", params={"sessionId": scope.session_id})
    assert receive(scope, "p", cancel, turns) is None
    cancel["params"]["_meta"] = {"turnId": "T1", "turn_id": "different"}
    assert receive(scope, "p", cancel, turns) is None
    send(db, scope, 4, prompt(scope, 4, _meta={"turnId": "T4", "turn_id": "T1"}))
    assert packets(db)[0]["error"]["code"] == -32602
    assert not db.controls(batch)
    del cancel["params"]["_meta"]["turn_id"]
    stop_event = receive(scope, "p", cancel, turns)
    admit(db, scope, [("5", stop_event)])
    stop, = db.controls(batch)
    assert stop["type"] == "run.cancel" and stop["payload"]["runId"] == batch.run_id


@pytest.mark.parametrize("state", ["active", "pending", "suspended"])
def test_turn_upgrade_skips_duplicate_history_but_fences_live_legacy_input(tmp_path, scope, state):
    path = str(tmp_path / "upgrade.db")
    db = Database(path)
    try:
        first = send(db, scope, 1, prompt(scope, 1, prompt=[{"type": "text", "text": "a\u0000b"}]))
    finally:
        db.close()
    with sqlite3.connect(path) as old:
        old.execute("DROP INDEX agent_prompt_turn")
        old.execute("ALTER TABLE agent_inbox DROP COLUMN turn_id")
        old.execute("UPDATE agent_inbox SET state=?", (state,))
        old.executemany("INSERT INTO agent_inbox (sid,eid,position,body,state,kind,received) "
                        "VALUES (?,?,?,?,'done','user.message',0)",
                        [(scope.key, str(i), str(i), json.dumps(first)) for i in range(100)])
        old.execute("CREATE TRIGGER no_history_update BEFORE UPDATE ON agent_inbox WHEN OLD.state='done' "
                    "BEGIN SELECT RAISE(ABORT,'unexpected history rewrite'); END")
    old.close()
    db = Database(path)
    try:
        assert admit(db, scope, [("retry", dict(first, eventId="new"))]) == ("", False)
        assert not packets(db)
        with db.tx() as tx:
            assert tx.one("SELECT count(*) AS n FROM agent_inbox")["n"] == 101
            assert tx.one("SELECT turn_id FROM agent_inbox WHERE state=?", state)["turn_id"] == "T1"
    finally:
        db.close()


@pytest.mark.parametrize("kind", ["timer.triggered", "memory.revoked", "acp.device"])
def test_background_input_reaches_pending_without_staging_or_duplicate_wakes(db, scope, kind):
    with db.tx() as tx:
        tx.execute("CREATE TRIGGER no_staging BEFORE UPDATE ON agent_inbox "
                   "BEGIN SELECT RAISE(ABORT,'unexpected rewrite'); END")
    event = dict(scope=scope.wire(), eventId="once", type=kind,
                 payload=dict(scheduleId="timer", scheduledAt="now"))
    assert admit(db, scope, [("1", event)]) == ("", True)
    assert admit(db, scope, [("2", event)]) == ("", False)
    with db.tx() as tx:
        assert tx.one("SELECT count(*) AS n FROM agent_inbox WHERE state='pending'")["n"] == 1


def test_acp_frame_group_allocates_one_range_and_rolls_back_as_a_unit(db, scope):
    send(db, scope, 1)
    batch = db.start(db.claim("worker", 60), 8)
    with db.tx() as tx:
        tx.execute("CREATE TABLE allocations (size INTEGER)")
        tx.execute("CREATE TRIGGER count_range AFTER UPDATE OF outputs ON agent_sessions "
                   "BEGIN INSERT INTO allocations VALUES (NEW.outputs-OLD.outputs); END")
        tx.execute("CREATE TRIGGER bad_output BEFORE INSERT ON agent_outbox WHEN NEW.seq=129 "
                   "BEGIN SELECT RAISE(ABORT,'last frame'); END")
    frames = [("text", {"delta": str(i), "messageStart": i == 0}) for i in range(129)]
    with pytest.raises(sqlite3.IntegrityError, match="last frame"):
        db.emit_many(batch, frames)
    assert not db.unsent(200)
    with db.tx() as tx:
        assert tx.one("SELECT outputs FROM agent_sessions")["outputs"] == 0
        tx.execute("DROP TRIGGER bad_output")
    db.emit_many(batch, frames)
    db.finish(batch, "completed", {"text": "done"})
    rows = db.unsent(200)
    assert [row["sequence"] for row in rows] == list(range(1, 131))
    assert [row["packet"]["params"]["update"]["content"]["text"] for row in rows[:-1]] == [
        str(i) for i in range(129)]
    assert rows[0]["boundary"] == "start" and rows[-1]["packet"]["id"] == "web/1"
    with db.tx() as tx:
        assert [r["size"] for r in tx.execute("SELECT size FROM allocations")] == [129, 1]


@pytest.fixture
def pg_turn(tmp_path, scope):
    pg = pytest.importorskip("pgserver").get_server(tmp_path / "turn")
    db = Database(pg.get_uri(), pool_size=2)
    try:
        scope = replace(scope, session_id='会话"\\一')
        send(db, scope, 1, prompt(scope, 1, _meta={"turnId": '回合"\\一'}))
        yield db, db.start(db.claim("worker", 60), 1)
    finally:
        db.close()
        pg.cleanup()


def test_postgres_turn_is_unique_across_concurrent_acp_retries(pg_turn):
    db, batch = pg_turn
    scope = replace(batch.lease.scope, session_id="peer")
    packet = prompt(scope, 1, prompt=[{"type": "text", "text": "a\x00b"}])
    # Independent connections assign different internal input IDs to the same prompt.
    with ThreadPoolExecutor(max_workers=2) as pool:
        retries = [pool.submit(admit, db, scope, [(position, receive(scope, "p", packet, {}))])
                   for position in ("10", "11")]
        for result in retries:
            result.result(timeout=10)
    with db.tx() as tx:
        assert tx.one("SELECT count(*) AS n FROM agent_inbox WHERE sid=?", scope.key)["n"] == 1
    lease = db.claim("peer", 60)
    assert lease.scope == scope
    only, = db.start(lease, 8).events
    assert only["acp"]["turnId"] == "T1"


def test_postgres_followup_and_streamed_terminal_bound_sql_round_trips(pg_turn, monkeypatch):
    db, batch = pg_turn
    scope = batch.lease.scope
    assert db.bind(scope.user_id, "ws")
    execute = Tx.execute
    statements = []

    def trace(tx, sql, *args):
        statements.append(sql)
        return execute(tx, sql, *args)

    monkeypatch.setattr(Tx, "execute", trace)
    assert admit(db, scope, [("", message(scope, 2))], binding="ws")[1]
    assert len(statements) <= 4
    statements.clear()
    body = db.finish(batch, "completed", dict(text="ok", live=True, streamed=True))
    assert len(statements) <= 5
    assert json.loads(body)["sequence"] == 1
    with db.tx() as tx:
        assert tx.one("SELECT body FROM agent_outbox")["body"] == body


def test_postgres_single_text_matches_queued_acp_packets_across_sequence_widths(pg_turn):
    db, batch = pg_turn
    sid = batch.lease.key
    frames = [("text", {"delta": f'{seq} 中文🙂 "引号" \\路径\\\n下一行\x00', "messageStart": seq in (1, 10, 100)})
              for seq in range(1, 102)]
    with db.owned(batch.lease) as tx:
        # Compare the same run, scope and sequence range without keeping a second copy.
        tx.execute("SAVEPOINT generic")
        expected = queue_outputs(tx, batch, frames)
        stored = tx.execute("SELECT seq,eid,rid,body FROM agent_outbox ORDER BY seq").fetchall()
        tx.execute("ROLLBACK TO SAVEPOINT generic")
    for seq, (frame, packet) in enumerate(zip(frames, expected, strict=True), 1):
        if seq % 2:
            assert db.emit(batch, *frame) == packet
        else:
            assert db.emit_many(batch, [frame]) == [packet]
    with db.tx() as tx:
        rows = tx.execute("SELECT seq,eid,rid,body FROM agent_outbox ORDER BY seq").fetchall()
        assert tx.one("SELECT outputs FROM agent_sessions")["outputs"] == len(frames)
        assert [r["eid"] for r in rows] == [digest(sid, seq) for seq in range(1, 102)]
        for row, reference in zip(rows, stored, strict=True):
            assert json.loads(row.pop("body")) == json.loads(reference.pop("body"))
            assert row == reference
    assert [e["sequence"] for e in db.unsent(101) if e.get("boundary") == "start"] == [1, 10, 100]


def test_postgres_rejected_text_never_consumes_a_sequence(pg_turn):
    db, batch = pg_turn
    psycopg = pytest.importorskip("psycopg")
    with db.tx() as tx:
        tx.execute("ALTER TABLE agent_outbox ADD CONSTRAINT fail_first CHECK (seq <> 1)")
    with pytest.raises(psycopg.errors.CheckViolation):
        db.emit(batch, "text", {"delta": "abort"})
    with db.tx() as tx:
        assert tx.one("SELECT outputs FROM agent_sessions")["outputs"] == 0
        tx.execute("ALTER TABLE agent_outbox DROP CONSTRAINT fail_first")

    db.release(batch.lease)
    # The same process can reclaim its old run. Only its new epoch may write.
    current = db.start(db.claim(batch.lease.worker, 60), 1)
    assert current.run_id == batch.run_id and current.lease.epoch > batch.lease.epoch
    with pytest.raises(LostLease):
        db.emit(batch, "text", {"delta": "stale"})
    db.emit(current, "text", {"delta": "valid"})
    db.finish(current, "completed", {})
    with pytest.raises(LostLease):
        db.emit_many(current, [("text", {"delta": "late"})])
    body, terminal = db.unsent(3)
    assert body["sequence"] == 1 and body["packet"]["params"]["update"]["content"]["text"] == "valid"
    assert terminal["sequence"] == 2 and terminal["packet"]["id"] == "web/1"
    with db.tx() as tx:
        assert tx.one("SELECT outputs FROM agent_sessions")["outputs"] == 2


@pytest.mark.parametrize("change", ["finished", "expired"])
def test_postgres_text_rechecks_run_and_clock_after_waiting_on_session(pg_turn, change):
    db, batch = pg_turn
    if change == "expired":
        db.renew(batch.lease, 1.5)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with db.owned(batch.lease) as tx:
            if change == "finished":
                # The writer's initial statement snapshot still sees the old active run.
                tx.execute("UPDATE agent_runs SET state='completed' WHERE rid=?", batch.run_id)
            waiting = pool.submit(db.emit, batch, "text", {"delta": "late"})
            deadline = time.monotonic() + 5
            while not tx.one("SELECT 1 FROM pg_locks WHERE NOT granted "
                             "AND pg_backend_pid()=ANY(pg_blocking_pids(pid))"):
                assert not waiting.done() and time.monotonic() < deadline
                time.sleep(.01)
            if change == "expired":
                # Keep the row unchanged so only a fresh timestamp can catch expiry.
                remaining = tx.one("SELECT expires-EXTRACT(EPOCH FROM clock_timestamp()) AS seconds "
                                   "FROM agent_sessions")["seconds"]
                assert remaining > 0
                tx.execute("SELECT pg_sleep(?)", remaining + .02)
        with pytest.raises(LostLease):
            waiting.result(timeout=5)
    with db.tx() as tx:
        assert tx.one("SELECT outputs FROM agent_sessions")["outputs"] == 0
        assert not tx.one("SELECT 1 FROM agent_outbox")


@pytest.mark.asyncio
@pytest.mark.parametrize("recover", [False, True])
async def test_start_markers_without_acp_frames_skip_outbox_transaction(db, scope, monkeypatch, recover):
    send(db, scope, 1)
    if recover:
        old = db.claim("old", 60)
        db.start(old, 1)
        db.release(old)
    worker = setup(db, Model())
    outputs = []
    original = db.emit_many

    def emit(batch, entries):
        outputs.extend(kind for kind, _ in entries)
        return original(batch, entries)

    monkeypatch.setattr(db, "emit_many", emit)
    try:
        assert await worker.once()
        assert outputs == ["text"]
        assert [p.get("id") for p in packets(db)] == [None, "web/1"]
        assert not worker.stats["run_failures"]
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await worker.application.api.close()


@pytest.mark.asyncio
async def test_acp_usage_flushes_buffered_text_without_empty_transaction(db, scope, monkeypatch):
    send(db, scope, 1)
    batch = db.start(db.claim("worker", 60), 1)
    runtime = host(db, Model())
    seen = []
    original = db.emit_many

    def emit(current, entries):
        seen.append(entries)
        return original(current, entries)

    async def events():
        for event in [ContentEvent("a"), ContentEvent("b"), TokenUsageEvent(12), TokenUsageEvent(13)]:
            yield SimpleNamespace(payload=event)

    monkeypatch.setattr(db, "emit_many", emit)
    await runtime._stream(batch, SimpleNamespace(events=events), None, {})
    assert [[kind for kind, _ in group] for group in seen] == [["text"], ["text"]]
    assert [p["params"]["update"]["content"]["text"] for p in packets(db)] == ["a", "b"]


@pytest.mark.asyncio
@pytest.mark.parametrize("notify", [True, False])
async def test_control_between_last_read_and_model_start_reaches_monitor(db, batch, enqueue, notify):
    runtime = host(db, Model())
    stopped = asyncio.Event()
    executor = SimpleNamespace(batch=batch)

    async def cancel():
        stopped.set()

    with wakeup.listen(batch.lease.key) as changed:
        assert db.controls(batch) == []
        enqueue("run.cancel", runId=batch.run_id)
        if notify:
            wakeup.signal(batch.lease.key)
        task = asyncio.create_task(runtime._control(
            executor, SimpleNamespace(cancel=cancel), RunContext(), {}, asyncio.Queue(),
            changed=changed, initial=[] if notify else None))
        try:
            await asyncio.wait_for(stopped.wait(), 2)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert not wakeup.signal(batch.lease.key)
