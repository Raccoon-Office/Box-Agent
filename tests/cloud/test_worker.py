import asyncio

import pytest

from box_agent.cloud.backend import BackendError
from box_agent.cloud.context import AssistantContextBuilder
from box_agent.cloud.delegation import SessionExecutor
from box_agent.cloud.runtime import AgentRuntime, cloud_config
from box_agent.cloud.application import AssistantApplication, AssistantProfile
from box_agent.cloud.worker import Worker
from box_agent.config import LLMConfig
from box_agent.schema import StreamEvent
from tests.cloud.fake_backend import FakeBackend


class Gate:
    model = "mock"
    max_output_tokens = 1024

    def __init__(self):
        self.open = asyncio.Event()
        self.requested = asyncio.Event()
        self.requests = []

    async def generate_stream(self, *, messages, **kwargs):
        self.requests.append([m.content for m in messages])
        self.requested.set()
        await self.open.wait()
        yield StreamEvent(type="text", delta="model reply")
        yield StreamEvent(type="finish", finish_reason="stop")


def setup(db, model, calls=None):
    def respond(op):
        if calls is not None:
            calls.append(op)
        method = op["method"]
        result = {}
        if method == "session.cancel":
            result = {"accepted": True}
        if method == "session.start":
            result = {"sessionId": "child", "turnId": "turn", "deviceId": "managed-01", "status": "accepted"}
        return result

    api = FakeBackend(db, respond)
    runtime = AgentRuntime(db, model, cloud_config(LLMConfig()), AssistantProfile(AssistantContextBuilder()), control_interval=.01)
    return Worker(AssistantApplication(api, runtime), lease_seconds=5)


@pytest.mark.asyncio
async def test_cancel_while_start_is_in_flight_survives_worker_exit(db, batch):
    calls = []
    model = Gate()
    worker = setup(db, model, calls)
    try:
        executor = SessionExecutor(worker.application.api, batch)
        params = {"deviceId": "managed-01", "instruction": "work"}
        operation, _, _ = executor.store.reserve(batch, "op", "session.start", params)
        assert (await executor.cancel_target(operation))["state"] == "cancellation_pending"
        executor.store.resolve(batch, operation, "session.start", params, {"sessionId": "c", "turnId": "t", "deviceId": "managed-01", "status": "accepted"})
        db.finish(batch, "completed", {})
        db.release(batch.lease)
        assert await worker.once()
        assert not await worker.once()
        assert [op["method"] for op in calls] == ["session.cancel"]
        assert calls[0]["operationId"] != "op"
        assert calls[0]["params"] == {"deviceId": "managed-01", "sessionId": "c", "turnId": "t"}
        assert not model.requests
    finally:
        await worker.application.api.close()


@pytest.mark.asyncio
async def test_active_followup_is_queued_other_worker_cannot_enter(db, enqueue):
    model = Gate()
    worker = setup(db, model)
    for i in range(5):
        enqueue(text=f"request-{i}")
    first = asyncio.create_task(worker.once())
    try:
        await asyncio.wait_for(model.requested.wait(), timeout=5)
        enqueue(text="follow-up")
        assert not await worker.once()
        model.open.set()
        assert await first
        assert await worker.once()
        assert not await worker.once()
        assert len(model.requests) == 2
        assert "follow-up" not in model.requests[0]
        assert "model reply" in model.requests[1]
        assert "follow-up" in model.requests[1]
        assert [v for v in model.requests[0] if v.startswith("request-")] == [f"request-{i}" for i in range(5)]
    finally:
        model.open.set()
        await first
        worker.runtime.cache.evict(all_logs=True)
        await worker.application.api.close()


@pytest.mark.asyncio
async def test_progress_and_duplicate_results_do_not_wake_parent(db, batch, enqueue):
    model = Gate()
    model.open.set()
    worker = setup(db, model)
    try:
        ex = SessionExecutor(worker.application.api, batch)
        child = await ex.call("session.start", {"deviceId": "managed-01", "title": "Report", "instruction": "report"})
        db.finish(batch, "completed", {})
        db.release(batch.lease)
        enqueue("session.updated", seq=1, **dict(child, status="running"))
        assert await worker.once() and not model.requests
        enqueue("session.completed", seq=2, **child)
        enqueue("session.completed", seq=2, **child)
        for _ in range(2):
            assert await worker.once()
        assert len(model.requests) == 1
        assert not await worker.once()
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await worker.application.api.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_worker_abort_recovers_unless_a_user_cancel_is_pending(db, batch, enqueue, cancel):
    model = Gate()
    worker = setup(db, model)
    executor = SessionExecutor(worker.application.api, batch)
    context = await worker.runtime.contexts.build(executor)
    active = asyncio.create_task(worker.runtime.run(executor, context))
    try:
        await asyncio.wait_for(model.requested.wait(), 5)
        active.cancel()
        await asyncio.gather(active, return_exceptions=True)
        if cancel:
            enqueue("run.cancel", runId=batch.run_id)
        db.renew(batch.lease, -1)
        model.open.set()
        assert await worker.once()
        terminal = db.unsent(50)[-1]["event"]
        assert terminal["runId"] == batch.run_id
        assert terminal["type"] == ("cancelled" if cancel else "completed")
        assert len(model.requests) == (1 if cancel else 2)
        assert model.requests[-1].count("hello") == 1
        assert not await worker.once()
    finally:
        model.open.set()
        active.cancel()
        await asyncio.gather(active, return_exceptions=True)
        worker.runtime.cache.evict(all_logs=True)
        await worker.application.api.close()


@pytest.mark.asyncio
async def test_active_cancel_does_not_prevent_subsequent_messages(db, enqueue):
    model = Gate()
    worker = setup(db, model)
    enqueue()
    active = asyncio.create_task(worker.once())
    try:
        await asyncio.wait_for(model.requested.wait(), timeout=5)
        with db.tx() as tx:
            rid = tx.one("SELECT rid FROM agent_runs WHERE state='active'")["rid"]
        enqueue("run.cancel", runId=rid)
        await asyncio.wait_for(active, timeout=4)
        assert "cancelled" in [row["event"]["type"] for row in db.unsent(10)]
        model.open.set()
        enqueue(text="can we proceed?")
        for _ in range(3):
            if not await worker.once():
                break
        assert "can we proceed?" in model.requests[-1]
        assert db.unsent(20)[-1]["event"]["type"] == "completed"
    finally:
        model.open.set()
        await asyncio.gather(active, return_exceptions=True)
        worker.runtime.cache.evict(all_logs=True)
        await worker.application.api.close()


@pytest.mark.asyncio
async def test_early_completion_survives_lost_start_receipt_until_reconciled(db, enqueue, batch):
    calls = []

    def respond(op):
        calls.append(op["method"])
        if op["method"] == "session.start":
            raise BackendError("lost response", uncertain=True)
        return {}

    model = Gate()
    model.open.set()
    api = FakeBackend(db, respond)
    worker = Worker(AssistantApplication(api, AgentRuntime(db, model, cloud_config(LLMConfig()), AssistantProfile(AssistantContextBuilder()))))
    try:
        executor = SessionExecutor(api, batch)
        with pytest.raises(BackendError):
            await executor.call("session.start", dict(deviceId="managed-01", title="Report", instruction="report"))
        op = executor.store.pending(batch.lease)[0]["operationId"]
        db.finish(batch, "completed", {})
        db.release(batch.lease)
        enqueue("session.completed", operationId=op, deviceId="managed-01", sessionId="child", turnId="turn", seq=1)
        assert await worker.once()
        assert not model.requests
        assert api.recoveries == [op]
        api.receipts[batch.lease.key, op] = dict(sessionId="child", turnId="turn",
                                               deviceId="managed-01", status="accepted")
        with db.tx() as tx:
            tx.execute("UPDATE agent_operations SET check_at=0 WHERE operation=?", op)
            tx.execute("UPDATE agent_sessions SET ready=0 WHERE sid=?", batch.lease.key)
        assert await worker.once()
        assert await worker.once()
        assert len(model.requests) == 1
        assert calls.count("session.start") == 1
        assert not await worker.once()
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.asyncio
async def test_supplement_is_admitted_once_and_timer_wakes_only_once(db, enqueue):
    model = Gate()
    worker = setup(db, model)
    enqueue(text="prepare the summary")
    first = asyncio.create_task(worker.once())
    try:
        await asyncio.wait_for(model.requested.wait(), 5)
        rid = db.unsent(1)[0]["event"]["runId"]
        enqueue("user.supplement", eid="add", runId=rid, text="include appendix")
        await asyncio.sleep(.1)
        model.open.set()
        assert await first
        for _ in range(2):
            if not await worker.once():
                break
        with db.tx() as tx:
            assert tx.one("SELECT COUNT(*) AS n FROM agent_session_events WHERE input_id='add'")["n"] == 1
        assert any("include appendix" in str(request) for request in model.requests)
        before = len(model.requests)
        for _ in range(2):
            enqueue("timer.triggered", scheduleId="daily", scheduledAt="2026-12-17T08:00:00+08:00",
                    instruction="report")
        assert await worker.once() and not await worker.once()
        assert len(model.requests) == before + 1
    finally:
        model.open.set()
        await asyncio.gather(first, return_exceptions=True)
        worker.runtime.cache.evict(all_logs=True)
        await worker.application.api.close()
