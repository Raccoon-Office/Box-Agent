"""An execution lease may cover bounded, separately settled batches of the same session."""
import asyncio
from collections import Counter
from dataclasses import replace
from types import SimpleNamespace

import pytest

from box_agent.cloud import coordinator, database
from box_agent.cloud.coordinator import RunCoordinator
from box_agent.cloud.database import LostLease
from box_agent.cloud.inbox import assistant_prefix
from box_agent.cloud.log_binding import LogWriter
from test_acp_relay import packets, send
from test_input_reliability import cancel
from test_worker import Gate, setup


class Recorder:
    select = staticmethod(assistant_prefix)

    def __init__(self, db, process=None):
        self.db = db
        self.runtime = SimpleNamespace(stats=Counter())
        self.batches = []
        self.action = process
        self.coordinator = RunCoordinator(db, self, 1)

    async def process(self, batch):
        self.batches.append(batch)
        if self.action:
            self.action(batch)
        else:
            await asyncio.to_thread(self.db.finish, batch, "completed", {})

    async def reconcile(self, lease, *, due_only):
        pytest.fail("no reconciliation on the empty tail of a settled batch")


def test_local_hint_only_narrows_reservation(db, scope, enqueue):
    peer = replace(scope, tenant_id="other")
    enqueue()
    enqueue(target=peer)
    full = (scope.tenant_id,)
    assert db.reserve("bad", 30, sid="") is None
    assert db.reserve("full", 30, sid=scope.key, saturated=full) is None
    preferred = db.reserve("preferred", 30, sid=peer.key, saturated=full)
    assert preferred.scope == peer
    assert db.reserve("busy", 30, sid=peer.key) is None
    db.release(preferred, delay=60)
    assert db.reserve("early", 30, sid=peer.key) is None
    assert db.reserve("global", 30).scope == scope


def test_local_hint_respects_recovery_and_log_isolation(db, scope):
    send(db, scope, 1)
    batch = db.start(db.claim("old", 30), 1)
    for _ in range(3):
        db.record_failure(batch)
    db.release(batch.lease)
    send(db, scope, 2)
    assert db.reserve("blocked", 30, sid=scope.key) is None
    assert db.resume(scope, batch.run_id)
    with db.tx() as tx:
        tx.execute("INSERT INTO agent_log_quarantine VALUES (?, 'invalid', ?)", scope.key, tx.now())
    assert db.reserve("isolated", 30, sid=scope.key) is None


@pytest.mark.asyncio
async def test_single_batch_default_and_bounded_reuse_leave_the_next_run_ready(db, enqueue):
    events = [enqueue() for _ in range(6)]
    app = Recorder(db)
    first = db.claim("first", 30)
    await app.coordinator.run(first)
    assert len(app.batches) == 1
    db.release(first)
    second = db.claim("second", 30)
    await app.coordinator.run(second, max_batches=20)
    assert [b.lease for b in app.batches] == [first] + [second] * 4
    assert len({b.run_id for b in app.batches}) == 5
    assert [b.events[0] for b in app.batches] == events[:5]
    assert app.runtime.stats["reused_batches"] == 3
    db.release(second)
    assert db.start(db.claim("next", 30), 1).events == events[5:]


@pytest.mark.asyncio
async def test_no_extra_statement_or_reconciliation_for_empty_tail(db, enqueue):
    counts = []
    for limit in (1, 4):
        enqueue()
        lease = db.claim("worker", 30)
        statements = []
        db.local.set_trace_callback(statements.append)
        try:
            await Recorder(db).coordinator.run(lease, max_batches=limit)
        finally:
            db.local.set_trace_callback(None)
        counts.append(len(statements))
        db.release(lease)
    assert counts[0] == counts[1] > 0


@pytest.mark.asyncio
async def test_followup_during_run_observes_committed_history_and_pending_cancel(db, scope, monkeypatch):
    model = Gate()
    worker = setup(db, model)
    send(db, scope, 1)
    lease = db.claim("worker", 30)
    monkeypatch.setattr(coordinator, "_REUSE_SECONDS", 30)
    job = asyncio.create_task(worker.coordinator.run(lease, max_batches=4))
    try:
        await asyncio.wait_for(model.requested.wait(), timeout=5)
        send(db, scope, 2)
        send(db, scope, 3)
        cancel(db, scope, 4, "T3")
        send(db, scope, 5)
        assert db.reserve("peer", 30, sid=scope.key) is None
        model.open.set()
        await asyncio.wait_for(job, timeout=5)
        assert len(model.requests) == 2
        assert "model reply" in model.requests[1] and "question-2" in model.requests[1]
        results = {p["id"]: p["result"]["stopReason"] for p in packets(db) if "result" in p}
        assert results == {"web/1": "end_turn", "web/2": "end_turn", "web/3": "cancelled"}
        assert db.start(lease, 1).events[0]["acp"]["turnId"] == "T5"
    finally:
        model.open.set()
        await asyncio.gather(job, return_exceptions=True)
        worker.runtime.cache.evict(all_logs=True)
        await worker.application.api.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("control", ["run.cancel", "memory.revoked", "acp.decision"])
async def test_control_admission_cannot_lend_a_saturated_slot_to_chat(db, enqueue, scope, control):
    chat = enqueue()
    priority = enqueue(control, runId="run")
    lease = db.reserve("control", 30, sid=scope.key, saturated=(scope.tenant_id,))
    app = Recorder(db)
    await app.coordinator.run(lease, max_batches=4)
    assert [b.events for b in app.batches] == [[priority]]
    db.release(lease)
    assert db.reserve("full", 30, saturated=(scope.tenant_id,)) is None
    assert db.start(db.claim("free", 30), 1).events == [chat]


@pytest.mark.parametrize("targeted", [True, False])
def test_arrival_while_binding_recovery_slot_cannot_consume_saturated_capacity(db, scope, batch, enqueue, targeted):
    db.finish(batch, "completed", {})
    with db.tx() as tx:
        tx.execute("INSERT INTO agent_operations(sid,operation,rid,method,request,cancel_requested,check_at) "
                   "VALUES (?, 'op', ?, 'session.start', '{}', 1, 0)", scope.key, batch.run_id)
    db.release(batch.lease)
    lease = db.reserve("recovery", 30, sid=scope.key if targeted else None, saturated=(scope.tenant_id,))
    assert lease is not None
    chat = enqueue()
    assert db.start(lease, 1) is None
    db.release(lease)
    assert db.start(db.claim("free", 30), 1).events == [chat]


@pytest.mark.asyncio
@pytest.mark.parametrize("why", [
    "draining", "clock", "lost", "quarantine", "revoked", "unknown", "pending", "uncertain",
])
async def test_recheck_between_settlement_and_next_batch(db, enqueue, monkeypatch, why):
    enqueue()
    chat = enqueue()
    lease = db.claim("worker", 30)
    app = Recorder(db)
    now = 0
    clock = SimpleNamespace(monotonic=lambda: now, time=database.time.time)
    monkeypatch.setattr(coordinator, "time", clock)
    monkeypatch.setattr(database, "time", clock)

    def finish(batch):
        nonlocal now
        db.finish(batch, "completed", {})
        if why == "clock":
            now = 60

    def can_continue():
        if why == "lost":
            db.release(lease)
        if why == "quarantine":
            with db.tx() as tx:
                tx.execute("INSERT INTO agent_log_quarantine VALUES (?, 'invalid', ?)", lease.key, tx.now())
        if why == "unknown":
            with db.tx() as tx:
                tx.execute("INSERT INTO agent_operations(sid,operation,rid,method,request) "
                           "VALUES (?, 'op', ?, 'session.start', '{}')", lease.key, app.batches[0].run_id)
        if why in ("pending", "uncertain"):
            writer = LogWriter(None, lease, 1, 0, -1, 100)
            setattr(writer, why, True)
            db._writers[lease] = writer
        if why == "revoked":
            enqueue("memory.revoked")
        assert why != "clock"
        return why != "draining"

    app.action = finish
    if why == "lost":
        with pytest.raises(LostLease):
            await app.coordinator.run(lease, max_batches=4, can_continue=can_continue)
    else:
        await app.coordinator.run(lease, max_batches=4, can_continue=can_continue)
    assert [b.events[0]["type"] for b in app.batches] == (
        ["user.message", "memory.revoked"] if why == "revoked" else ["user.message"]
    )
    with db.tx() as tx:
        assert tx.one("SELECT state FROM agent_inbox WHERE sid=? AND eid=?", lease.key, chat["eventId"])[0] == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["cancelled", "waiting", "error", "unsettled", "suspended", "fault"])
async def test_only_a_successful_commit_can_start_another_batch(db, enqueue, state):
    enqueue()
    enqueue()
    lease = db.claim("worker", 30)

    def process(batch):
        if state == "suspended":
            for _ in range(3):
                db.record_failure(batch)
        elif state == "fault":
            raise TimeoutError
        elif state != "unsettled":
            db.finish(batch, state, {}, silent=True)

    app = Recorder(db, process)
    if state == "fault":
        with pytest.raises(TimeoutError):
            await app.coordinator.run(lease, max_batches=4)
        with db.tx() as tx:
            assert tx.one("SELECT failures FROM agent_runs WHERE sid=?", lease.key)[0] == 1
    else:
        await app.coordinator.run(lease, max_batches=4)
    assert len(app.batches) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["stop", "timeout", "committed"])
async def test_reuse_rechecks_admission_under_lock_but_drains_an_activated_batch(db, enqueue, monkeypatch, boundary):
    import threading

    for _ in range(3):
        enqueue()
    app = Recorder(db)
    lease = db.claim("runner", 30)
    loop = asyncio.get_running_loop()
    clock = 0
    stopping = threading.Event()
    selecting = asyncio.Event()
    resume = threading.Event()
    start = db.start

    def select(events):
        if app.batches:
            # This executes on the SQL thread with the row already locked.
            loop.call_soon_threadsafe(selecting.set)
            assert resume.wait(3)
        return 1

    def delayed(*args, **kwargs):
        batch = start(*args, **kwargs)
        if kwargs.get("continuing") and boundary == "committed":
            stopping.set()
        return batch

    def can_continue():
        assert asyncio.get_running_loop() is loop
        return not stopping.is_set()

    timer = SimpleNamespace(monotonic=lambda: clock, time=database.time.time)
    monkeypatch.setattr(coordinator, "time", timer)
    monkeypatch.setattr(database, "time", timer)
    monkeypatch.setattr(db, "start", delayed)
    app.select = select
    job = asyncio.create_task(app.coordinator.run(lease, max_batches=4, can_continue=can_continue,
                                                   stopping=stopping.is_set))
    try:
        await asyncio.wait_for(selecting.wait(), 3)
        if boundary == "stop":
            stopping.set()
        if boundary == "timeout":
            clock = 2
    finally:
        resume.set()
        await asyncio.wait_for(job, 3)
    expected = 2 if boundary == "committed" else 1
    assert len(app.batches) == expected
    with db.tx() as tx:
        assert tx.one("SELECT COUNT(*) FROM agent_runs")[0] == expected
        assert tx.one("SELECT COUNT(*) FROM agent_inbox WHERE state='pending'")[0] == 3 - expected


def test_lost_active_prompt_and_its_stop_cannot_borrow_a_control_lease(db, scope):
    send(db, scope, 1)
    old = db.start(db.claim("old", 30), 8)
    cancel(db, scope, 2, "T1")
    db.renew(old.lease, -1)
    assert db.reserve("full", 30, saturated=(scope.tenant_id,), sid=scope.key) is None
    recovered = db.start(db.claim("free", 30), 8)
    assert recovered.run_id == old.run_id and recovered.attempt == 2
    assert [e["type"] for e in db.controls(recovered)] == ["run.cancel"]


def pending_stop(db, batch, *, transferred):
    from box_agent.cloud.delegation import DelegationStore
    from test_control_recovery import bind_child

    store = DelegationStore(db)
    child = bind_child(db, batch)
    store.request_stop(batch.lease, "op")
    if transferred:
        # The original request loses its flag when cancellation takes ownership.
        params = {k: child[k] for k in ("deviceId", "sessionId", "turnId")}
        store.reserve(batch, "stop", "session.cancel", dict(params, operationId="op"))
        assert store.cancellations(batch.lease) == []
    db.finish(batch, "completed", {})
    with db.tx() as tx:
        tx.execute("UPDATE agent_operations SET check_at=0 WHERE sid=?", batch.lease.key)
    db.release(batch.lease)
    return store


@pytest.mark.asyncio
@pytest.mark.parametrize("transferred", [True, False])
async def test_saturated_control_priority_then_due_stop_then_no_empty_claims(db, scope, batch, enqueue, transferred):
    store = pending_stop(db, batch, transferred=transferred)
    chat = enqueue()
    enqueue("timer.triggered", scheduleId="timer", scheduledAt="now")
    enqueue("memory.revoked")
    calls = []
    worker = setup(db, Gate(), calls)
    api = worker.application.api
    api.receipts[scope.key, "stop"] = {"accepted": True}
    full = (scope.tenant_id,)
    try:
        lease = db.reserve("control", 30, saturated=full, sid=scope.key)
        await worker.coordinator.run(lease, max_batches=4)
        db.release(lease)
        assert not calls and not api.recoveries
        lease = db.reserve("stop", 30, saturated=full)
        assert lease is not None
        await worker.coordinator.run(lease, max_batches=4)
        assert store.child(lease, "op")["status"] == "cancellation_pending"
        assert api.recoveries == (["stop"] if transferred else [])
        assert [op["method"] for op in calls] == ([] if transferred else ["session.cancel"])
        db.release(lease)
        assert db.reserve("empty", 30, sid=scope.key, saturated=full) is None
        assert db.start(db.claim("chat", 30), 1).events == [chat]
    finally:
        await api.close()


@pytest.mark.asyncio
async def test_busy_session_advances_one_due_check_and_chat_without_reissuing_a_cancel(db, scope, batch, enqueue):
    store = pending_stop(db, batch, transferred=True)
    for _ in range(2):
        enqueue()
    calls = []
    model = Gate()
    model.open.set()
    worker = setup(db, model, calls)
    api = worker.application.api
    worker.coordinator.batch_size = 1
    try:
        for i in range(4):
            # Even if the check is due again on every claim, chat must make progress.
            enqueue()
            with db.tx() as tx:
                tx.execute("UPDATE agent_operations SET check_at=0 WHERE operation='stop'")
            if i == 3:
                api.receipts[scope.key, "stop"] = {"accepted": True}
            lease = db.claim("runner", 30)
            await worker.coordinator.run(lease, max_batches=4)
            assert len(model.requests) == i + 1
            assert api.recoveries == ["stop"] * (i + 1)
            if i < 3:
                with db.tx() as tx:
                    row = tx.one("SELECT check_at,checks FROM agent_operations WHERE operation='stop'")
                    assert row["check_at"] > tx.now() and row["checks"] == i + 1
            else:
                assert not store.pending(lease)
            db.release(lease)
        assert not any(op["method"] == "session.cancel" for op in calls)
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("control", ["run.cancel", "acp.decision"])
@pytest.mark.parametrize("confirmed", [False, True])
async def test_lost_control_checks_its_own_write_only(db, scope, batch, enqueue, control, confirmed):
    from box_agent.cloud.backend import BackendError
    from box_agent.cloud.delegation import DelegationStore, SessionExecutor
    from tests.cloud.conftest import directory
    from test_control_recovery import bind_child

    child = bind_child(db, batch)
    store = DelegationStore(db)
    store.reserve(batch, "other", "session.start", {"deviceId": "d1", "instruction": "unrelated"})
    data = dict(operationId="op", runId=batch.run_id)
    if control == "acp.decision":
        approval = dict(approvalRequestId="r", title="write", expiresAt="2099-01-01T00:00:00Z",
                        options=[dict(optionId="no", kind="reject_once", name="Reject")])
        store.observe(batch, "session.updated", dict(child, operationId="op", seq=1,
                                                     status="waiting_approval", approval=approval))
        data.update(requestId="r", reply={"outcome": {"outcome": "selected", "optionId": "no"}})
    db.finish(batch, "completed", {})
    db.release(batch.lease)
    enqueue(control, **data)
    enqueue()
    full = (scope.tenant_id,)
    first = db.start(db.reserve("old", 30, saturated=full), 1)
    writes = []

    def lose_reply(op):
        if op["method"] == "device.list":
            return directory()
        writes.append(op["operationId"])
        raise BackendError("lost_reply", uncertain=True)

    worker = setup(db, Gate())
    api = worker.application.api
    api.callback = lose_reply
    try:
        executor = SessionExecutor(api, first)
        with pytest.raises(BackendError, match="lost_reply"):
            if control == "run.cancel":
                await executor.cancel_target("op")
            else:
                await executor.approve(data)
        assert len(writes) == 1
        if confirmed:
            api.receipts[scope.key, writes[0]] = {"accepted": True} if control == "run.cancel" else {"applied": True}
        with db.tx() as tx:
            later = tx.now() + 3600
            tx.execute("UPDATE agent_operations SET check_at=?,checks=4 WHERE operation='other'", later)
        db.renew(first.lease, -1)
        lease = db.reserve("replacement", 30, saturated=full, sid=scope.key)
        await worker.coordinator.run(lease, max_batches=4)
        assert api.recoveries == writes and len(writes) == 1
        assert not worker.runtime.llm.requests
        with db.tx() as tx:
            assert tuple(tx.one("SELECT checks,check_at FROM agent_operations WHERE operation='other'")) == (4, later)
            row = tx.one("SELECT result FROM agent_operations WHERE operation=?", writes[0])
            assert (row["result"] is not None) == confirmed
            assert tuple(tx.one("SELECT state,attempt FROM agent_runs WHERE rid=?", first.run_id)) == ("status", 2)
    finally:
        await api.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("saturated", [False, True])
async def test_blocked_session_recovers_one_due_stop_without_unrelated_reads_or_extraction(
        db, scope, monkeypatch, saturated):
    from box_agent.cloud.delegation import DelegationStore
    from test_control_recovery import bind_child

    send(db, scope, 1)
    original = db.start(db.claim("old", 30), 1)
    child = bind_child(db, original)
    store = DelegationStore(db)
    store.reserve(original, "other", "session.start", {"deviceId": "d1", "instruction": "unrelated"})
    store.request_stop(original.lease, "op")
    target = {k: child[k] for k in ("deviceId", "sessionId", "turnId")}
    store.reserve(original, "stop", "session.cancel", dict(target, operationId="op"))
    for _ in range(3):
        db.record_failure(original)
    with db.tx() as tx:
        tx.execute("UPDATE agent_operations SET check_at=0 WHERE operation='other'")
        tx.execute("UPDATE agent_operations SET check_at=1 WHERE operation='stop'")
        tx.execute("INSERT INTO agent_operations(sid,operation,rid,method,request,check_at) "
                   "VALUES (?, 'later-stop', ?, 'session.cancel', '{}', 2)", scope.key, original.run_id)
        tx.execute("INSERT INTO agent_extractions VALUES (?, ?, '[]')", scope.key, original.run_id)
    db.release(original.lease)
    send(db, scope, 2)
    worker = setup(db, Gate())
    api = worker.application.api

    async def unexpected(*args):
        pytest.fail("blocked session cannot run memory extraction")

    monkeypatch.setattr(worker.application, "_extract", unexpected)
    try:
        lease = db.reserve("recovery", 30, sid=scope.key, saturated=(scope.tenant_id,) if saturated else ())
        assert lease is not None
        await worker.coordinator.run(lease, max_batches=4)
        assert api.recoveries == ["stop"]
        with db.tx() as tx:
            assert tx.one("SELECT state FROM agent_runs WHERE rid=?", original.run_id)[0] == "blocked"
            assert tx.one("SELECT state FROM agent_inbox WHERE eid='event-2'")[0] == "pending"
            assert tx.one("SELECT COUNT(*) FROM agent_extractions")[0] == 1
            assert tx.one("SELECT SUM(checks) FROM agent_operations")[0] == 1
    finally:
        await api.close()


@pytest.mark.asyncio
async def test_long_first_turn_gets_one_bounded_handoff_after_commit(db, enqueue, monkeypatch):
    first, second, third = (enqueue() for _ in range(3))
    lease = db.claim("runner", 30)
    now = 0
    timer = SimpleNamespace(monotonic=lambda: now, time=database.time.time)
    monkeypatch.setattr(coordinator, "time", timer)
    monkeypatch.setattr(database, "time", timer)

    def settle(batch):
        nonlocal now
        now += 7.2
        db.finish(batch, "completed", {})

    app = Recorder(db, settle)
    await app.coordinator.run(lease, max_batches=4)
    assert [b.events[0] for b in app.batches] == [first, second]
    assert app.runtime.stats["reused_batches"] == 1
    db.release(lease)
    assert db.start(db.claim("next", 30), 1).events == [third]
