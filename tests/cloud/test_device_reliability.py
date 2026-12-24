"""Regression probes for late ACP receipts, model visibility and ordered device writes."""
import asyncio
import json
import threading

import pytest

from box_agent.cloud.application import AssistantApplication
from box_agent.cloud.backend import BackendError
from box_agent.cloud.database import LostLease, SessionStore
from box_agent.cloud.delegation import DelegationStore
from box_agent.cloud.rpc import CloudACPConnection
from cloud_db import LocalWorker as Worker
from box_agent.device_delegation import DeviceDelegations
from box_agent.schema import FunctionCall, ToolCall
from tests.cloud.conftest import directory
from tests.cloud.fake_backend import FakeBackend
from test_acp_exchange import packets, send
from test_reverse_acp import SupportingServices, accepted, answer, callback, delegate, outbound
from test_runtime import Model, discover, host


def tool(name, **arguments):
    return [ToolCall(id=name, type="function", function=FunctionCall(name=name, arguments=arguments))]


@pytest.mark.parametrize("frame", ["terminal", "conflicting", "status_only"])
async def test_original_receipt_arriving_after_reconciliation_cannot_drop_a_device_event(
    db, scope, monkeypatch, frame,
):
    api, model = SupportingServices(db), Model()
    worker = Worker(AssistantApplication(api, host(db, model)))
    wait = CloudACPConnection._wait

    async def delay_start(self, operation, deadline):
        if len([p for p in packets(db) if p.get("method") == "_device/request"]) > 1:
            raise BackendError("outcome_unknown", uncertain=True)
        return await wait(self, operation, deadline)

    monkeypatch.setattr(CloudACPConnection, "_wait", delay_start)
    send(db, scope, 1)
    model.responses = [discover(), tool("session_start", deviceName="办公电脑", title="Device task", instruction="report"), "uncertain"]
    try:
        running = asyncio.create_task(worker.once())
        answer(db, scope, 2, await outbound(db, "_device/request"), directory())
        start = await outbound(db, "_device/request", 1)
        assert await running
        reconcile = worker.application.reconcile

        async def race(lease, *, due_only):
            await reconcile(lease, due_only=due_only)
            answer(db, scope, 4, start, accepted(start))
            monkeypatch.setattr(worker.application, "reconcile", reconcile)

        monkeypatch.setattr(worker.application, "reconcile", race)
        extra = {"statusOnly": True} if frame == "status_only" else {"summary": "ready"}
        if frame == "conflicting":
            extra["turnId"] = "another-turn"
        callback(db, scope, 3, start, 1, "succeeded", **extra)
        assert await worker.once()
        if frame == "status_only":
            # The event waits for an independent accepted binding.
            assert await worker.once() and await worker.once()
        if frame == "conflicting":
            assert any(p.get("id") == "device/3" and "error" in p for p in packets(db))
            assert len(model.requests) == 3
            callback(db, scope, 5, start, 1, "succeeded", summary="ready")
            assert await worker.once()
        assert len([p for p in packets(db) if p.get("result", {}).get("recorded")]) == 1
        assert len(model.requests) == 4
        callback(db, scope, 6, start, 1, "succeeded", **({} if frame != "status_only" else extra))
        assert await worker.once() and len(model.requests) == 4
        assert len([p for p in packets(db) if p.get("method") == "_device/request"]) == 2
        with db.tx() as tx:
            row = tx.one("SELECT version,consumed,body FROM agent_delegations")
            assert row["version"] == row["consumed"] == 1
            assert json.loads(row["body"])["turnId"] == "worker-turn"
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await api.close()


async def test_device_question_is_bound_to_one_turn_and_cleared_on_resume(db, scope):
    api, model = SupportingServices(db), Model()
    worker = Worker(AssistantApplication(api, host(db, model)))
    try:
        start = await delegate(db, scope, worker, model)
        operation = start["params"]["operationId"]
        question = {"question": "Which report?", "private": "do not relay"}
        callback(db, scope, 4, start, 1, "waiting_input", inputRequest=question, turnId="another")
        assert await worker.once() and packets(db)[-1]["error"]["code"] == -32602
        callback(db, scope, 5, start, 1, "waiting_input", inputRequest=question)
        assert await worker.once() and len(model.requests) == 4
        message = next(m.content for m in model.requests[-1][0] if "Which report?" in (m.content or ""))
        assert all(item in message for item in (operation, "child", "worker-turn", "办公电脑"))
        assert "do not relay" not in message
        updates = [p["params"]["update"] for p in packets(db) if p.get("method") == "_session/device_state_update"]
        assert updates[-1]["status"] == "waiting_input" and updates[-1]["operationId"] == operation
        assert "inputRequest" not in updates[-1]
        callback(db, scope, 6, start, 1, "waiting_input", inputRequest=question)
        callback(db, scope, 7, start, 2, "running")
        assert await worker.once() and await worker.once() and len(model.requests) == 4
        with db.tx() as tx:
            row = tx.one("SELECT version,consumed,body FROM agent_delegations WHERE operation=?", operation)
            assert row["version"] == row["consumed"] == 2
            assert "inputRequest" not in json.loads(row["body"])["progress"]
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.parametrize("kind,reason,text", [
    ("cancelled", "cancelled", "partial"),
    ("completed", "max_tokens", "partial"),
    ("completed", "end_turn", ""),
    ("completed", "end_turn", "a different result"),
])
def test_read_without_a_full_committed_response_leaves_child_ready_for_callback(db, batch, kind, reason, text):
    store = DelegationStore(db)
    params = dict(deviceId="d1", instruction="report")
    receipt = dict(deviceId="d1", sessionId="child", turnId="t", status="accepted")
    store.reserve(batch, "op", "session.start", params)
    store.resolve(batch, "op", "session.start", params, receipt)
    result = dict(receipt, operationId="op", status="succeeded", seq=1, complete=True)
    store.observe(batch, "session.updated", result, read=True)
    cursors = {} if text == "a different result" else {DeviceDelegations._cursor_key(receipt): 1}
    db.finish(batch, kind, {"text": text, "stopReason": reason}, device_receipts=cursors)
    assert store.list(batch.lease)[0]["unreported"]
    assert store.observe(batch, "session.updated", result)


@pytest.mark.parametrize("takeover", [False, True])
async def test_full_tool_response_is_consumed_only_after_the_model_sees_it(db, enqueue, monkeypatch, takeover):
    calls = []

    def serve(op):
        calls.append(op["method"])
        if op["method"] == "device.list":
            return directory()
        if op["method"] == "session.start":
            return dict(deviceId="d1", sessionId="child", turnId="t", status="accepted")
        if op["method"] == "session.get_turn":
            return dict(deviceId="d1", sessionId="child", turnId="t", status="succeeded", seq=1,
                        complete=True, source="device", summary="report ready")
        return {"enabled": False}

    api, model = FakeBackend(db, serve), Model()
    worker = Worker(AssistantApplication(api, host(db, model)))
    enqueue(text="report")
    model.responses = [
        discover(), tool("session_start", deviceName="办公电脑", title="Device task", instruction="report"),
        tool("session_get_turn", deviceName="办公电脑", sessionId="child", turnId="t"), "report ready",
    ]
    try:
        if takeover:
            def lose_lease(*args, **kwargs):
                raise LostLease("after turn/end, before business settlement")

            with monkeypatch.context() as patch:
                patch.setattr(db, "finish", lose_lease)
                assert await worker.once()
            with db.tx() as tx:
                pending = tx.one("SELECT consumed,read_seq FROM agent_delegations")
                assert pending["consumed"] == 0 and pending["read_seq"] == 1
            worker.runtime.cache.evict(all_logs=True)
            worker = Worker(AssistantApplication(api, host(db, model)))
            prior_calls = list(calls)
        assert await worker.once()
        if takeover:
            assert calls == prior_calls and len(model.requests) == 4
        assert any("report ready" in (m.content or "") for m in model.requests[-1][0] if m.role == "tool")
        with db.tx() as tx:
            row = tx.one("SELECT operation,consumed FROM agent_delegations")
            assert row["consumed"] == 1
        enqueue("session.updated", operationId=row["operation"], deviceId="d1", sessionId="child",
                turnId="t", status="succeeded", seq=1, complete=True)
        assert await worker.once() and len(model.requests) == 4
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await api.close()


def test_failed_callback_attempt_cannot_suppress_recovery_after_it_read_the_child(db, batch, enqueue):
    store = DelegationStore(db)
    params = dict(deviceId="d1", instruction="report")
    receipt = dict(deviceId="d1", sessionId="child", turnId="t", status="accepted")
    store.reserve(batch, "op", "session.start", params)
    store.resolve(batch, "op", "session.start", params, receipt)
    db.finish(batch, "completed", {"text": "delegated"})
    result = dict(receipt, operationId="op", status="succeeded", seq=1, complete=True)
    enqueue("session.updated", **result)
    callback_batch = db.start(batch.lease, 1)
    assert store.observe(callback_batch, "session.updated", result)
    store.observe(callback_batch, "session.updated", result, read=True)
    db.renew(batch.lease, -1)
    recovered = db.start(db.claim("recovery", 30), 1)
    assert recovered.run_id == callback_batch.run_id and recovered.attempt == 2
    assert store.observe(recovered, "session.updated", result)
    db.finish(recovered, "completed", {"text": "report ready"})
    assert not store.list(recovered.lease)[0]["unreported"]


async def test_slow_commit_does_not_block_other_coroutines_and_precedes_device_dispatch(db, batch):
    store = SessionStore(db, batch.lease)
    commit = store.commit
    started, release = threading.Event(), threading.Event()
    threads, calls = [], []

    def slow_commit(start, events):
        threads.append(threading.get_ident())
        if not start:
            started.set()
            assert release.wait(4)
        commit(start, events)

    store.commit = slow_commit
    log = store.open()

    async def request(method, params):
        calls.append(method)
        assert release.is_set()
        with db.tx() as tx:
            assert tx.one("SELECT COUNT(*) AS n FROM agent_session_events")["n"] == 1
        return dict(deviceId="d1", sessionId="child", turnId="t", status="accepted")

    broker = DeviceDelegations("parent", request, lambda: "turn", log)
    dispatch = asyncio.create_task(broker.start("d1", "report", title="Device task"))
    try:
        assert await asyncio.to_thread(started.wait, 3)
        assert not calls
        release.set()
        assert (await dispatch)["status"] == "accepted"
        assert len(threads) == 2 and threading.get_ident() not in threads
        assert calls == ["device/request"]
    finally:
        release.set()
        await asyncio.gather(dispatch, return_exceptions=True)
        await broker.aclose()
        log.close()
