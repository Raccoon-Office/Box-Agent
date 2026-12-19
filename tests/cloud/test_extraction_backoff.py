"""Only unsent candidates may defer an otherwise idle lease."""
import json
from unittest.mock import patch

import pytest

from box_agent.cloud.application import AssistantApplication
from box_agent.cloud.backend import BackendError
from box_agent.cloud.database import Tx
from box_agent.cloud.delegation import DelegationStore
from box_agent.cloud.worker import Worker
from tests.cloud.fake_backend import FakeBackend
from tests.cloud.test_runtime import Model, host


@pytest.fixture
async def candidate(db, batch, monkeypatch):
    with db.tx() as tx:
        clock = [tx.now()]
    monkeypatch.setattr(Tx, "now", lambda self: clock[0])
    calls = []
    api = FakeBackend(db, lambda op: calls.append(op) or {"accepted": True})
    app = AssistantApplication(api, host(db, Model()))
    try:
        assert db.finish(batch, "completed", {}, extraction_ids=[batch.events[0]["eventId"]])
        yield app, calls, clock
    finally:
        await api.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["reservation", "decode"])
async def test_idle_extraction_failure_waits_before_retrying_the_original_input(db, batch, candidate, fault):
    app, calls, clock = candidate
    worker = Worker(app)
    ids = [batch.events[0]["eventId"]]
    if fault == "decode":
        with db.tx() as tx:
            tx.execute("UPDATE agent_extractions SET input_ids='['")
    db.release(batch.lease)
    with patch.object(DelegationStore, "reserve", side_effect=OSError("reservation unavailable")) as reserve:
        assert await worker.once()
        assert reserve.call_count == int(fault == "reservation")
    assert not await worker.once()
    assert not calls and app.stats["extraction_failures"] == 1
    with db.tx() as tx:
        assert not tx.one("SELECT 1 FROM agent_operations")
        assert tx.one("SELECT 1 FROM agent_runs WHERE state='completed' AND failures=0")
        assert tx.execute("UPDATE agent_extractions SET input_ids=?", json.dumps(ids)).rowcount == 1
    clock[0] += 1
    assert await worker.once()
    assert [(op["method"], op["runId"], op["params"]["inputIds"]) for op in calls] == [
        ("memory.extract", batch.run_id, ids)]
    assert not await worker.once()


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before_failure", "before_release", "after_release"])
@pytest.mark.parametrize("kind", ["user.message", "memory.revoked"])
async def test_new_input_and_revocation_preempt_extraction_backoff(db, batch, candidate, enqueue, when, kind):
    app, calls, _ = candidate
    if when == "before_failure":
        enqueue(kind)
    with patch.object(DelegationStore, "reserve", side_effect=OSError("reservation unavailable")):
        await app._extract(batch.lease, batch)
    if when == "before_release":
        enqueue(kind)
    db.release(batch.lease)
    if when == "after_release":
        enqueue(kind)
    if kind == "memory.revoked":
        assert await Worker(app).once()
        with db.tx() as tx:
            assert not tx.one("SELECT 1 FROM agent_extractions")
    else:
        assert db.start(db.claim("next", 30), 1).events[0]["type"] == kind
    assert not calls


@pytest.mark.asyncio
@pytest.mark.parametrize("delay", [0, .25, 3])
async def test_release_keeps_an_earlier_operation_deadline(db, batch, candidate, delay):
    app, calls, clock = candidate
    with patch.object(DelegationStore, "reserve", side_effect=OSError("reservation unavailable")):
        await app._extract(batch.lease, batch)
    DelegationStore(db).reserve(batch, "other", "memory.write", {"key": "v"})
    with db.tx() as tx:
        tx.execute("UPDATE agent_operations SET check_at=? WHERE operation='other'", clock[0] + delay)
    db.release(batch.lease)
    with db.tx() as tx:
        assert tx.one("SELECT ready FROM agent_sessions")["ready"] == clock[0] + min(delay, 1)
    assert not calls


@pytest.mark.asyncio
async def test_reserved_unknown_write_keeps_its_reconciliation_schedule(db, batch, candidate, monkeypatch):
    app, calls, clock = candidate

    async def call(current, method, params, operation=None):
        calls.append(method)
        if method == "memory.extract":
            raise BackendError("backend_unavailable", uncertain=True)
        return {"state": "recorded", "result": {"accepted": True}}

    monkeypatch.setattr(app.api, "call", call)
    await app._extract(batch.lease, batch)
    db.release(batch.lease)
    clock[0] += 1
    worker = Worker(app)
    assert not await worker.once()
    clock[0] += 1
    assert await worker.once()
    assert calls == ["memory.extract", "operation.get"]
    assert not await worker.once()
