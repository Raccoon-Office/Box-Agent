"""Candidate memory extraction is downstream of the durable user response."""
import asyncio
import json
from contextlib import contextmanager
from dataclasses import replace

import pytest

from box_agent.cloud.application import AssistantApplication
from box_agent.cloud.contracts import digest
from box_agent.cloud.backend import BackendError
from box_agent.cloud.database import Database, watch_settlement
from box_agent.cloud.delegation import DelegationStore, SessionExecutor
from box_agent.cloud.worker import Worker
from tests.cloud.fake_backend import FakeBackend
from tests.cloud.test_runtime import Model, host
from test_acp_relay import packets, send
from test_input_reliability import cancel


def queued(db):
    with db.tx() as tx:
        return [json.loads(row["input_ids"]) for row in tx.execute("SELECT input_ids FROM agent_extractions")]


@pytest.mark.asyncio
async def test_slow_extraction_cannot_delay_or_retry_the_committed_user_response(db, scope, monkeypatch):
    send(db, scope, 1)
    batch = db.start(db.claim("worker", 60), 8)
    calls = []
    started = asyncio.Event()
    api = FakeBackend(db, lambda op: {"enabled": True} if op["method"] == "memory.snapshot" else {})
    original = api.call
    model = Model()
    app = AssistantApplication(api, host(db, model))

    async def slow(current, method, params, operation=None):
        if method == "memory.extract":
            calls.append((current.run_id, params, operation))
            started.set()
            await asyncio.Event().wait()
        if method == "operation.get":
            calls.append((current.run_id, params))
            if len(calls) == 2:
                return {"state": "unknown"}
            return {"state": "recorded", "result": {"accepted": True}}
        return await original(current, method, params, operation)

    monkeypatch.setattr(api, "call", slow)
    worker = Worker(app)
    job = asyncio.create_task(worker.coordinator.run(batch.lease))
    try:
        await asyncio.wait_for(started.wait(), 8)
        rid, params, operation = calls[0]
        assert not job.done()
        assert rid == batch.run_id
        assert params == {"inputIds": [batch.events[0]["eventId"]], "candidatesOnly": True}
        assert queued(db) == [params["inputIds"]]
        with db.tx() as tx:
            row = tx.one("SELECT state,failures FROM agent_runs WHERE rid=?", rid)
            assert row["state"] == "completed" and row["failures"] == 0
        assert [p["id"] for p in packets(db) if "result" in p] == ["web/1"]
        assert not db.dispatch_remaining(batch.lease.scope, rid, batch.lease.epoch, "wrong")
        assert db.dispatch_remaining(batch.lease.scope, rid, batch.lease.epoch, operation) > 0
        await asyncio.wait_for(job, 2)
        assert not queued(db)
        assert not db.dispatch_remaining(batch.lease.scope, rid, batch.lease.epoch, operation)
        assert app.stats["extraction_failures"] == 1
        for _ in range(2):
            with db.tx() as tx:
                tx.execute("UPDATE agent_operations SET check_at=0 WHERE operation=?", operation)
            await app.reconcile(batch.lease, due_only=True)
        assert calls[1:] == [(rid, {"operationId": operation})] * 2
        assert len(model.requests) == 1 and not DelegationStore(db).pending(batch.lease)
    finally:
        job.cancel()
        await asyncio.gather(job, return_exceptions=True)
        app.runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["crash", "reserved", "revoked", "disabled", "revoked_before_finish"])
async def test_recovery_uses_only_input_ids_and_does_not_resend_reserved_writes(db, batch, enqueue, mode):
    calls = []
    model = Model()

    def reply(op):
        calls.append(op)
        if op["method"] == "operation.get":
            return {"state": "recorded", "result": {"accepted": True}}
        assert op["method"] == "memory.extract"
        return {"accepted": True}

    api = FakeBackend(db, reply)
    worker = Worker(AssistantApplication(api, host(db, model)))
    ids = [batch.events[0]["eventId"]]
    if mode == "revoked_before_finish":
        enqueue("memory.revoked", reason="privacy")
    db.finish(batch, "completed", {"text": "sent"}, extraction_ids=ids)
    assert queued(db) == ([] if mode == "revoked_before_finish" else [ids])
    params = {"inputIds": ids, "candidatesOnly": True}
    operation = digest(batch.lease.key, batch.run_id, "memory.extract", params)
    if mode == "reserved":
        DelegationStore(db).reserve(batch, operation, "memory.extract", params)
    if mode == "revoked":
        enqueue("memory.revoked", reason="privacy")
    if mode == "disabled":
        worker.runtime.contexts.memory_enabled = False
    db.release(batch.lease)
    try:
        assert await worker.once()
        assert not queued(db) and not model.requests
        if mode == "crash":
            [sent] = calls
            assert sent["method"] == "memory.extract" and sent["params"] == params
            assert sent["operationId"] == operation and sent["runId"] == batch.run_id
        elif mode == "reserved":
            assert [(c["method"], c["params"]) for c in calls] == [("operation.get", {"operationId": operation})]
        else:
            assert not calls
        assert not await worker.once()
    finally:
        await api.close()


@pytest.mark.asyncio
async def test_only_ordinary_user_inputs_can_become_candidates(db, batch):
    api = FakeBackend(db, lambda op: pytest.fail("unexpected remote access"))
    ctx = host(db, Model()).contexts
    seed, = batch.events
    events = [seed,
              dict(seed, eventId="decision", payload={"decision": {"private": True}}),
              dict(seed, eventId="answer", payload={"deviceInput": {"private": True}}),
              dict(seed, eventId="timer", type="timer.triggered"),
              dict(seed, eventId="background", acp={"background": True}),
              dict(seed, eventId="supplement", type="user.supplement")]
    executor = SessionExecutor(api, replace(batch, events=events))
    try:
        assert ctx.extraction_ids(executor) == [seed["eventId"], "supplement"]
        ctx.revoke(executor, None)
        assert ctx.extraction_ids(executor) == []
    finally:
        await api.close()


def test_revocation_stops_only_the_post_run_grant_and_queue_rolls_back_with_the_reply(db, batch, enqueue, monkeypatch):
    import box_agent.cloud.database as database
    ids = [batch.events[0]["eventId"]]
    with monkeypatch.context() as patch:
        patch.setattr(database, "finish_receipts", lambda *args: (_ for _ in ()).throw(ValueError("rollback")))
        with pytest.raises(ValueError, match="rollback"):
            db.finish(batch, "completed", {}, extraction_ids=ids)
    assert not queued(db) and not db.unsent(10)
    db.finish(batch, "completed", {}, extraction_ids=ids)
    store = DelegationStore(db)
    store.reserve(batch, "candidate", "memory.extract", {"inputIds": ids, "candidatesOnly": True})
    store.reserve(batch, "other", "memory.initialize", {"days": 30})
    store.reserve(batch, "tampered", "memory.extract", {"inputIds": ["other"], "candidatesOnly": True})
    def grant(op):
        return db.dispatch_remaining(batch.lease.scope, batch.run_id, batch.lease.epoch, op)

    assert not grant("other")
    assert not grant("tampered")
    assert grant("candidate")
    enqueue("memory.revoked", reason="privacy")
    assert not grant("candidate")


@pytest.mark.parametrize("stop", ["main", "child", "stale"])
def test_late_main_stop_blocks_extraction_before_retirement(db, batch, enqueue, stop):
    params = {"runId": batch.run_id if stop != "stale" else "older"}
    if stop == "child":
        params["operationId"] = "child"
    enqueue("run.cancel", **params)
    ids = [batch.events[0]["eventId"]]
    assert db.finish(batch, "completed", {}, extraction_ids=ids) is (stop != "main")
    assert queued(db) == ([] if stop == "main" else [ids])


def test_postgres_acp_reply_and_recovery_grant_share_exact_extraction_boundary(tmp_path, scope):
    pg = pytest.importorskip("pgserver").get_server(tmp_path / "pgdata")
    db = Database(pg.get_uri())
    try:
        send(db, scope, 1)
        batch = db.start(db.claim("first", 60), 1)
        cancel(db, scope, 2, "T1")
        assert not db.finish(batch, "completed", {"text": "done"}, extraction_ids=["event-1"])
        assert not queued(db) and not db.controls(batch)
        assert [frame["id"] for frame in packets(db) if "result" in frame] == ["web/1"]
        db.release(batch.lease)
        send(db, scope, 3)
        batch = db.start(db.claim("second", 60), 1)
        assert db.finish(batch, "completed", {"text": "ok"}, extraction_ids=["event-3"])
        db.release(batch.lease)
        lease = db.claim("replacement", 60)
        assert lease and db.start(lease, 1) is None
        current = replace(batch, lease=lease)
        store = DelegationStore(db)
        params = {"inputIds": ["event-3"], "candidatesOnly": True}
        store.reserve(current, "extract", "memory.extract", params)
        assert db.dispatch_remaining(scope, current.run_id, batch.lease.epoch, "extract") == 0
        assert db.dispatch_remaining(scope, current.run_id, lease.epoch, "other") == 0
        assert db.dispatch_remaining(scope, current.run_id, lease.epoch, "extract") > 0
        store.resolve(current, "extract", "memory.extract", params, {"accepted": True})
        assert db.dispatch_remaining(scope, current.run_id, lease.epoch, "extract") == 0
    finally:
        db.close()
        pg.cleanup()


@pytest.mark.asyncio
async def test_successful_extraction_has_three_transactions_after_finish_and_allows_reuse(db, batch, enqueue):
    calls = []

    def reply(op):
        # No SQL lock or transaction may span the supporting-service request.
        assert not db.local.in_transaction
        calls.append(op["method"])
        return {}  # The service's empty acknowledgement is still a confirmed result.

    api = FakeBackend(db, reply)
    app = AssistantApplication(api, host(db, Model()))
    ids = [batch.events[0]["eventId"]]
    next_event = enqueue()
    assert db.finish(batch, "completed", {}, extraction_ids=ids)
    statements = []
    try:
        db.local.set_trace_callback(statements.append)
        await app._extract(batch.lease, batch, ids)
    finally:
        db.local.set_trace_callback(None)
        await api.close()
    assert calls == ["memory.extract"]
    assert sum(sql.startswith("BEGIN") for sql in statements) == 3
    assert not any("state='held'" in sql for sql in statements)
    assert not queued(db) and not DelegationStore(db).pending(batch.lease)
    assert db.start(batch.lease, 1, continuing=True).events == [next_event]


@pytest.mark.asyncio
@pytest.mark.parametrize("control", ["revoked", "stop", "stale", "targeted"])
async def test_extraction_reservation_checks_post_commit_revocation_and_the_exact_stop(db, batch, enqueue, control):
    calls = []
    api = FakeBackend(db, lambda op: calls.append(op["method"]) or {})
    app = AssistantApplication(api, host(db, Model()))
    ids = [batch.events[0]["eventId"]]
    app.runtime.contexts._cache[batch.lease.key] = {"version": "before"}
    assert db.finish(batch, "completed", {}, extraction_ids=ids)
    if control == "revoked":
        enqueue("memory.revoked", reason="privacy")
    else:
        target = {"operationId": "other"} if control == "targeted" else {}
        enqueue("run.cancel", runId="older" if control == "stale" else batch.run_id, **target)
    try:
        await app._extract(batch.lease, batch, ids)
        assert calls == ([] if control in ("revoked", "stop") else ["memory.extract"])
        assert not queued(db)
        assert (batch.lease.key not in app.runtime.contexts._cache) == (control == "revoked")
        with db.tx() as tx:
            assert tx.one("SELECT COUNT(*) AS n FROM agent_operations")["n"] == len(calls)
        assert not app.stats["extraction_failures"]
    finally:
        await api.close()


def test_extraction_receipt_rolls_back_with_cleanup_and_cannot_retire_other_ids(db, batch, monkeypatch):
    from box_agent.cloud.database import Tx

    store = DelegationStore(db)
    ids = [batch.events[0]["eventId"]]
    params = {"inputIds": ids, "candidatesOnly": True}
    assert db.finish(batch, "completed", {}, extraction_ids=ids)
    for op, other in (("other", dict(params, inputIds=["other"])), ("extra", dict(params, extra=True))):
        store.reserve(batch, op, "memory.extract", other)
        store.resolve(batch, op, "memory.extract", other, {})
        assert queued(db) == [ids]
    store.reserve(batch, "correct", "memory.extract", params)
    with pytest.raises(BackendError, match="operation_conflict"):
        store.resolve(batch, "correct", "memory.extract", dict(params, inputIds=["other"]), {})
    assert queued(db) == [ids]
    execute = Tx.execute

    def fail_delete(self, sql, *args):
        if "DELETE FROM agent_extractions" in sql:
            raise OSError("queue unavailable")
        return execute(self, sql, *args)

    with monkeypatch.context() as patch:
        patch.setattr(Tx, "execute", fail_delete)
        with pytest.raises(OSError, match="queue unavailable"):
            store.resolve(batch, "correct", "memory.extract", params, {})
    assert queued(db) == [ids]
    assert [o["operationId"] for o in store.pending(batch.lease)] == ["correct"]
    store.resolve(batch, "correct", "memory.extract", params, {})
    assert not queued(db) and not store.pending(batch.lease)


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt", ["unknown", "recorded", "already_resolved"])
async def test_recovery_never_polls_the_same_extraction_twice_or_resends_it(db, batch, receipt):
    calls = []

    def reply(op):
        calls.append((op["method"], op["params"]))
        return {"state": receipt, "result": {}}

    api = FakeBackend(db, reply)
    app = AssistantApplication(api, host(db, Model()))
    ids = [batch.events[0]["eventId"]]
    params = {"inputIds": ids, "candidatesOnly": True}
    operation = digest(batch.lease.key, batch.run_id, "memory.extract", params)
    assert db.finish(batch, "completed", {}, extraction_ids=ids)
    store = DelegationStore(db)
    store.reserve(batch, operation, "memory.extract", params)
    with db.tx() as tx:
        # Simulate a crash before the old, separately committed queue cleanup.
        saved = "{}" if receipt == "already_resolved" else None
        tx.execute("UPDATE agent_operations SET check_at=0,result=? WHERE operation=?", saved, operation)
    db.release(batch.lease)
    lease = db.claim("replacement", 60)
    try:
        await app.reconcile(lease, due_only=True)
        assert not queued(db)
        assert calls == ([] if receipt == "already_resolved" else [("operation.get", {"operationId": operation})])
        assert bool(store.pending(lease)) == (receipt == "unknown")
        assert not app.stats["extraction_failures"]
        if receipt == "unknown":
            with db.tx() as tx:
                row = tx.one("SELECT check_at,checks FROM agent_operations WHERE operation=?", operation)
                assert row["checks"] == 1 and row["check_at"] > tx.now()
    finally:
        await api.close()


@pytest.mark.asyncio
async def test_followup_received_during_extraction_starts_on_the_same_lease(db, scope):
    send(db, scope, 1)
    calls = []

    def reply(op):
        if op["method"] == "memory.snapshot":
            return {"enabled": True}
        if op["method"] == "memory.extract":
            calls.append(op["runId"])
            if len(calls) == 1:
                # A concurrent backlog probe uses the same SQLite connection.
                # If extraction itself kept a transaction across the RPC, the
                # probe lock could never be acquired from this callback.
                assert db._mutex.acquire(timeout=1)
                try:
                    assert not db.local.in_transaction
                finally:
                    db._mutex.release()
                send(db, scope, 2)
        return {}

    api = FakeBackend(db, reply)
    app = AssistantApplication(api, host(db, Model()))
    lease = db.claim("worker", 60)
    try:
        await Worker(app).coordinator.run(lease, max_batches=4)
        assert len(set(calls)) == 2
        assert app.stats["reused_batches"] == 1
        assert [p["id"] for p in packets(db) if "result" in p] == ["web/1", "web/2"]
        assert not queued(db)
    finally:
        app.runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.parametrize("boundary", ["rollback", "copy", "error", "empty"])
def test_pending_hint_requires_original_completed_batch_and_committed_cleanup(db, batch, enqueue, monkeypatch, boundary):
    ids = [batch.events[0]["eventId"]]
    params = {"inputIds": ids, "candidatesOnly": True}
    store = DelegationStore(db)
    with watch_settlement(batch) as hint:
        status = "error" if boundary == "error" else "completed"
        db.finish(batch, status, {}, extraction_ids=ids)
        assert not hint.pending
        if boundary != "empty":
            enqueue()
        if boundary == "error":
            db.note_extraction_backlog(batch)
            assert not hint.pending
            return
        store.reserve(batch, "op", "memory.extract", params)
        if boundary == "rollback":
            owned = db.owned

            @contextmanager
            def abort(lease):
                with owned(lease) as tx:
                    yield tx
                    assert not tx.one("SELECT 1 FROM agent_extractions")
                    raise OSError("commit failed")

            with monkeypatch.context() as patch:
                patch.setattr(db, "owned", abort)
                with pytest.raises(OSError, match="commit failed"):
                    store.resolve(batch, "op", "memory.extract", params, {})
            assert queued(db) == [ids] and not hint.pending
        store.resolve(replace(batch) if boundary == "copy" else batch, "op", "memory.extract", params, {})
        assert not queued(db)
        assert hint.pending is (boundary == "rollback")


@pytest.mark.asyncio
@pytest.mark.parametrize("latency", [.1, .4, None])
async def test_followups_overlap_only_one_candidate_call_and_keep_their_own_ids(
        db, scope, monkeypatch, latency):
    send(db, scope, 1)
    api = FakeBackend(db, lambda op: {})
    app = AssistantApplication(api, host(db, Model()))
    worker = Worker(app)
    worker.coordinator.batch_size = 1
    lease = db.claim("same-owner", 60)
    turns, writes, reads = [], [], []
    inflight = False
    overlap = []
    started = asyncio.Event()

    async def run(executor):
        turns.append(executor.batch.events[0]["eventId"])
        if len(turns) > 1:
            overlap.append(inflight)
            assert not executor.store.context_facts(executor.batch.lease)[1]
        return "completed", {"text": "ok"}

    async def call(batch, method, params, operation=None):
        nonlocal inflight
        if method == "operation.get":
            reads.append(params["operationId"])
            return {"state": "recorded", "result": {"accepted": True}}
        assert method == "memory.extract"
        assert not inflight and not db.local.in_transaction
        writes.append((params["inputIds"], operation))
        if len(writes) == 1:
            inflight = True
            started.set()
            try:
                if latency is None:
                    await asyncio.Event().wait()
                else:
                    await asyncio.sleep(latency)
            finally:
                inflight = False
        return {"accepted": True}

    monkeypatch.setattr(app.runtime, "run", run)
    monkeypatch.setattr(api, "call", call)
    job = asyncio.create_task(worker.coordinator.run(lease, max_batches=4))
    try:
        await asyncio.wait_for(started.wait(), 3)
        send(db, scope, 2)
        if latency != .1:
            send(db, scope, 3)
            send(db, scope, 4)
        await asyncio.wait_for(job, 3)
        expected = [f"event-{i}" for i in range(1, 3 if latency == .1 else 5)]
        assert turns == expected and all(overlap)
        assert not inflight and len(writes) == 1
        assert sorted(queued(db)) == [[i] for i in expected[1:]]
        assert not reads
        if latency is None:
            assert app.stats["extraction_failures"] == 1
            with db.tx() as tx:
                tx.execute("UPDATE agent_operations SET check_at=0 WHERE operation=?", writes[0][1])
        db.release(lease)
        # A new holder drains unsent candidates, but never repeats the old write.
        for _ in expected:
            await worker.once()
        assert not queued(db)
        assert sorted(x for x, _ in writes) == [[i] for i in expected]
        assert len({op for _, op in writes}) == len(expected)
        assert reads == ([writes[0][1]] if latency is None else [])
    finally:
        job.cancel()
        await asyncio.gather(job, return_exceptions=True)
        await api.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", ["revoked", "unrelated", "cancelled", "idle", "probe_failure"])
async def test_extraction_overlap_respects_revocation_ambiguity_and_lease_cleanup(
        db, scope, enqueue, monkeypatch, cause):
    send(db, scope, 1)
    api = FakeBackend(db, lambda op: {})
    app = AssistantApplication(api, host(db, Model()))
    worker = Worker(app)
    lease = db.claim("host", 60)
    if cause == "idle":
        db.finish(db.start(lease, 1), "completed", {}, extraction_ids=["event-1"])
    if cause == "probe_failure":
        def unavailable(*_):
            raise OSError("temporary probe outage")

        monkeypatch.setattr(db, "extraction_backlog", unavailable)
    started, finished = asyncio.Event(), asyncio.Event()
    turns = []
    calls = []

    async def run(executor):
        turns.append(executor.batch.events[0]["eventId"])
        return "completed", {"text": "ok"}

    async def call(batch, method, params, operation=None):
        calls.append((method, batch))
        if cause == "probe_failure" and len(calls) > 1:
            return {"accepted": True}
        started.set()
        try:
            await asyncio.sleep(.25)
        finally:
            finished.set()
        return {"accepted": True}

    monkeypatch.setattr(app.runtime, "run", run)
    monkeypatch.setattr(api, "call", call)
    job = asyncio.create_task(worker.coordinator.run(lease, max_batches=4))
    try:
        await asyncio.wait_for(started.wait(), 3)
        first = calls[0][1]
        if cause == "revoked":
            enqueue("memory.revoked", reason="privacy")
        elif cause == "cancelled":
            job.cancel()
            with pytest.raises(asyncio.CancelledError):
                await job
            assert finished.is_set()
            assert len(calls) == 1
            return
        else:
            if cause == "unrelated":
                DelegationStore(db).reserve(first, "unrelated", "memory.write", {"key": "v"})
            send(db, scope, 2)
        await asyncio.wait_for(job, 3)
        assert finished.is_set()
        if cause == "probe_failure":
            # The ordinary completion receipt still carries a committed backlog
            # hint. Losing a probe must neither fail the run nor start it twice.
            assert app.stats["extraction_probe_failures"] == 1
            assert not app.stats["extraction_failures"] and not app.stats["extraction_overlap"]
            assert turns == ["event-1", "event-2"] and len(calls) == 2
            assert not queued(db)
            return
        assert len(calls) == 1
        if cause == "idle":
            assert turns == ["event-2"]
        elif cause == "unrelated":
            assert turns == ["event-1"]
            assert db.start(lease, 1).events[0]["eventId"] == "event-2"
        else:
            assert turns == ["event-1"] and not queued(db)
            assert app.stats["reused_batches"] == 1
    finally:
        job.cancel()
        await asyncio.gather(job, return_exceptions=True)
        await api.close()


@pytest.mark.asyncio
async def test_backlog_drains_oldest_candidates_even_without_an_idle_lease(db, scope, monkeypatch):
    api = FakeBackend(db, lambda op: {})
    app = AssistantApplication(api, host(db, Model()))
    worker = Worker(app)
    worker.coordinator.batch_size = 1
    turns, writes = [], []

    async def run(executor):
        turns.append(executor.batch.events[0]["eventId"])
        return "completed", {"text": "ok"}

    async def call(batch, method, params, operation=None):
        assert method == "memory.extract"
        writes.append(params["inputIds"])
        if len(writes) == 1:
            await asyncio.sleep(.3)
        return {}

    monkeypatch.setattr(app.runtime, "run", run)
    monkeypatch.setattr(api, "call", call)
    try:
        for i in range(1, 10):
            send(db, scope, i)
        for i in range(2):
            lease = db.claim(f"owner-{i}", 60)
            await worker.coordinator.run(lease, max_batches=4)
            db.release(lease)
            assert len(turns) == (i + 1) * 4
        # There is always another user waiting. The second owner still served
        # all three previous candidates before forwarding its own.
        assert writes[0] == ["event-1"]
        assert sorted(writes[1:4]) == [["event-2"], ["event-3"], ["event-4"]]
        assert writes[4] == ["event-5"]
        assert sorted(queued(db)) == [["event-6"], ["event-7"], ["event-8"]]
    finally:
        await api.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["backend_unavailable", "permission_denied", "disabled"])
async def test_only_loss_of_consent_discards_older_candidates(db, scope, monkeypatch, reason):
    send(db, scope, 1)
    lease = db.claim("first", 60)
    db.finish(db.start(lease, 1), "completed", {}, extraction_ids=["event-1"])
    send(db, scope, 2)
    api = FakeBackend(db, lambda op: {})
    app = AssistantApplication(api, host(db, Model()))
    model_calls = []

    async def call(batch, method, params, operation=None):
        if method == "context.get":
            return {}
        assert method == "memory.snapshot"
        if reason == "disabled":
            return {"enabled": False}
        raise BackendError(reason)

    async def run(executor):
        ctx = await app.runtime.contexts.build(executor)
        model_calls.append((executor.memory_allowed, ctx.memory))
        return "completed", {"text": "ok"}

    monkeypatch.setattr(api, "call", call)
    monkeypatch.setattr(app.runtime, "run", run)
    try:
        await Worker(app).coordinator.run(lease, max_batches=4)
        assert model_calls == [(False, {})]
        assert queued(db) == ([["event-1"]] if reason == "backend_unavailable" else [])
    finally:
        await api.close()


@pytest.mark.asyncio
async def test_extraction_becoming_unknown_while_selecting_a_followup_forces_reclaim(
        db, scope, monkeypatch):
    import threading

    send(db, scope, 1)
    lease = db.claim("worker", 60)
    api = FakeBackend(db, lambda op: {})
    app = AssistantApplication(api, host(db, Model()))
    selected = asyncio.Event()
    failed = threading.Event()
    loop = asyncio.get_running_loop()

    async def run(executor):
        return "completed", {"text": "ok"}

    async def call(batch, method, params, operation=None):
        assert method == "memory.extract"
        send(db, scope, 2)
        await selected.wait()
        loop.call_soon(failed.set)
        raise BackendError("backend_unavailable", uncertain=True)

    def select(events):
        if events[0]["eventId"] == "event-2":
            loop.call_soon_threadsafe(selected.set)
            assert failed.wait(1)
        return 1

    monkeypatch.setattr(api, "call", call)
    monkeypatch.setattr(app, "select", select)
    monkeypatch.setattr(app.runtime, "run", run)
    try:
        await asyncio.wait_for(Worker(app).coordinator.run(lease, max_batches=4), 3)
        assert selected.is_set() and app.stats["reused_batches"] == 0
        assert len(DelegationStore(db).pending(lease)) == 1
        assert db.start(lease, 1).events[0]["eventId"] == "event-2"
    finally:
        await api.close()
