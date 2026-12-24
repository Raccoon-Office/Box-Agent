"""Prompt control tests through the same JSON-RPC boundary as the 2c gateway."""
import asyncio

import pytest

from box_agent.agent_run import AgentRunHandle, InactiveRunError
from box_agent.cloud.backend import BackendError
from box_agent.cloud.context import RunContext
from box_agent.cloud.delegation import DelegationStore, SessionExecutor
from box_agent.schema import FunctionCall, ToolCall
from tests.cloud.conftest import directory
from tests.cloud.fake_backend import FakeBackend
from test_acp_exchange import packets, prompt, send
from test_runtime import Model, discover, host


def inject(db, scope, n, iid="note", text="extra", *, turn="T1", refs=()):
    resources = {f"asset://{ref}": ref for ref in refs}
    blocks = [dict(type="resource_link", uri=uri, name=ref) for uri, ref in resources.items()]
    args = dict(sessionId=scope.session_id, injectionId=iid, text=text, resources=blocks)
    return send(db, scope, n, dict(jsonrpc="2.0", id=n, method="_inject", params=args),
                turnId=turn, resources=resources)


def withdraw(db, scope, n, iid, turn="T1"):
    args = dict(sessionId=scope.session_id, injectionId=iid)
    send(db, scope, n, dict(jsonrpc="2.0", id=n, method="_cancel_inject", params=args), turnId=turn)


def cancel(db, scope, n, turn, **params):
    send(db, scope, n, dict(jsonrpc="2.0", method="session/cancel",
                            params=dict(sessionId=scope.session_id, **params)), turnId=turn)


def statuses(db):
    updates = [p["params"]["update"] for p in packets(db) if p.get("method") == "session/update"]
    return [u["_meta"]["inputStatus"] for u in updates if "inputStatus" in u.get("_meta", {})]


def test_late_supplement_gets_discarded_receipt_before_prompt_result(db, scope):
    send(db, scope, 1)
    batch = db.start(db.claim("worker", 30), 8)
    inject(db, scope, 2)
    withdraw(db, scope, 3, "note")
    db.finish(batch, "completed", {"text": "original answer"})
    assert packets(db)[0]["result"] == {"ok": True, "injectionId": "note", "status": "pending"}
    assert statuses(db) == [{"injectionId": "note", "status": "discarded"}]
    assert "extra" not in str(packets(db))
    assert packets(db)[-2]["result"] == {"ok": False}
    assert packets(db)[-1]["id"] == "web/1"
    assert not db.start(batch.lease, 8)


def test_only_primary_can_stop_shared_reply_and_pending_cancel_is_individual(db, scope):
    send(db, scope, 1)
    send(db, scope, 2)
    batch = db.start(db.claim("worker", 30), 8)
    cancel(db, scope, 3, "T2")
    assert not db.controls(batch)
    assert packets(db)[0]["params"]["_meta"] == {"turnId": "T2", "primaryTurnId": "T1"}
    send(db, scope, 4)
    send(db, scope, 5)
    cancel(db, scope, 6, "T4")
    assert not db.controls(batch)
    cancel(db, scope, 7, "T1")
    assert [e["payload"] for e in db.controls(batch)] == [{"runId": batch.run_id}]
    db.finish(batch, "cancelled", {})
    revoked = db.start(batch.lease, 8)
    assert len(revoked.events) == 1 and revoked.events[0]["acp"]["cancelRequested"]
    db.finish(revoked, "cancelled", {})
    follow = db.start(batch.lease, 8)
    assert follow.events[0]["acp"]["turnId"] == "T5" and not db.controls(follow)


def test_targeted_cancel_never_stops_main_or_unrelated_turn(db, scope):
    send(db, scope, 1)
    batch = db.start(db.claim("worker", 30), 8)
    cancel(db, scope, 2, "T1", operationId="unknown")
    assert not db.controls(batch)
    DelegationStore(db).reserve(batch, "child", "session.start", {"deviceId": "d1", "instruction": "job"})
    cancel(db, scope, 3, "T1", operationId="child")
    assert [e["payload"] for e in db.controls(batch)] == [{"runId": batch.run_id, "operationId": "child"}]


def test_sibling_turn_cannot_withdraw_a_supplement_in_the_same_batch(db, scope):
    send(db, scope, 1)
    send(db, scope, 2)
    batch = db.start(db.claim("worker", 30), 8)
    inject(db, scope, 3)
    withdraw(db, scope, 4, "note", turn="T2")
    assert packets(db)[-1]["result"] == {"ok": False}
    assert [e["type"] for e in db.controls(batch)] == ["user.supplement"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [ValueError, InactiveRunError])
async def test_rejected_supplement_does_not_retry_or_cancel_the_main_reply(db, scope, monkeypatch, failure):
    send(db, scope, 1)
    batch = db.start(db.claim("worker", 30), 8)
    inject(db, scope, 2, refs=["rejected"])
    rejected = asyncio.Event()

    async def reject(self, command):
        rejected.set()
        raise failure("cannot inject")

    class WaitingModel(Model):
        async def generate_stream(self, **kwargs):
            await asyncio.wait_for(rejected.wait(), 5)
            async for event in super().generate_stream(**kwargs):
                yield event

    monkeypatch.setattr(AgentRunHandle, "send", reject)
    api = FakeBackend(db, lambda op: {})
    model = WaitingModel()
    runtime = host(db, model)
    executor = SessionExecutor(api, batch)
    try:
        status, result = await runtime.run(executor, RunContext())
        db.finish(batch, status, result)
        assert status == "completed" and len(model.requests) == 1
        assert not executor.artifacts
        assert statuses(db) == [{"injectionId": "note", "status": "discarded"}]
        assert not db.start(batch.lease, 8)
    finally:
        runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.asyncio
async def test_duplicate_and_conflicting_ids_do_not_block_recovery_or_followup(db, scope):
    send(db, scope, 1)
    batch = db.start(db.claim("worker", 30), 8)
    inject(db, scope, 2)
    inject(db, scope, 3)
    inject(db, scope, 4, text="other")
    assert len(db.controls(batch)) == 1
    assert packets(db)[1]["result"]["deduplicated"] is True
    assert packets(db)[2]["result"] == {"error": "INJECTION_IDEMPOTENCY_CONFLICT", "injectionId": "note"}
    api = FakeBackend(db, lambda op: {})
    model = Model()
    model.responses = [discover(), "done"]
    runtime = host(db, model)
    try:
        status, result = await runtime.run(SessionExecutor(api, batch), RunContext())
        assert status == "completed", result
        assert statuses(db) == [{"injectionId": "note", "status": "injected"}]
        assert sum(m.role == "user" and "extra" in m.content for m in model.requests[-1][0]) == 1
        db.release(batch.lease)
        retry = db.start(db.claim("replacement", 30), 8)
        assert [item["eventId"] for item in db.recover_inputs(retry)] == ["event-2"]
        db.finish(retry, "completed", result)
        assert len(statuses(db)) == 1
        send(db, scope, 5)
        follow = db.start(retry.lease, 8)
        inject(db, scope, 6, turn="T5")
        inject(db, scope, 7, turn="T5", text="changed")
        assert packets(db)[-2]["result"]["status"] == "injected"
        assert packets(db)[-1]["result"]["error"] == "INJECTION_IDEMPOTENCY_CONFLICT"
        assert not db.controls(follow)
        assert (await runtime.run(SessionExecutor(api, follow), RunContext()))[0] == "completed"
    finally:
        runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.asyncio
async def test_withdrawn_artifacts_never_reach_dispatch_and_other_grants_survive(db, scope):
    blocks = [dict(type="resource_link", uri="asset://base", name="base")]
    send(db, scope, 1, prompt(scope, 1, prompt=blocks), resources={"asset://base": "base"})
    batch = db.start(db.claim("worker", 30), 8)
    generating = asyncio.Event()
    calls = []

    def serve(op):
        calls.append(op)
        if op["method"] == "device.list":
            return directory()
        return dict(deviceId="d1", sessionId="child", turnId="turn", status="accepted")

    class GatedModel(Model):
        async def generate_stream(self, **kwargs):
            generating.set()
            await release.wait()
            async for event in super().generate_stream(**kwargs):
                yield event

    def start(name, artifacts):
        args = dict(deviceName="办公电脑", title="Device task", instruction=name, artifacts=artifacts)
        return [ToolCall(id=name, type="function", function=FunctionCall(name="session_start", arguments=args))]

    release = asyncio.Event()
    api = FakeBackend(db, serve)
    executor = SessionExecutor(api, batch)
    model = GatedModel()
    model.responses = [discover(), start("rejected", ["withdrawn"]), start("ok", ["base", "added"]), "done"]
    runtime = host(db, model)
    task = asyncio.create_task(runtime.run(executor, RunContext()))

    async def withdrawn():
        while not statuses(db):
            await asyncio.sleep(.01)

    try:
        # Inject during generation. Before the first call, a successful injection
        # can already be part of the initial model context and grant its artifact.
        await asyncio.wait_for(generating.wait(), 5)
        inject(db, scope, 2, iid="kept", refs=["added"])
        inject(db, scope, 3, iid="revoked", refs=["base", "withdrawn"])
        withdraw(db, scope, 4, "revoked")
        await asyncio.wait_for(withdrawn(), 5)
        assert executor.artifacts == {"base"}
        with pytest.raises(BackendError, match="unknown_resource_reference"):
            await executor.call("session.start", dict(deviceId="d1", title="Report", instruction="test", artifacts=["withdrawn"]))
        release.set()
        assert (await asyncio.wait_for(task, 8))[0] == "completed"
        assert executor.artifacts == {"base", "added"}
        assert [op["params"]["artifacts"] for op in calls if op["method"] == "session.start"] == [["base", "added"]]
        assert statuses(db) == [{"injectionId": "revoked", "status": "cancelled"},
                                {"injectionId": "kept", "status": "injected"}]
        assert [e["payload"]["artifacts"] for e in db.recover_inputs(batch)] == [["added"]]
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        runtime.cache.evict(all_logs=True)
        await api.close()
