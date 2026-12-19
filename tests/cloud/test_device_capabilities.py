"""Cloud-only opt-in device operations against a scripted, authenticated peer."""
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from box_agent.cloud.application import AssistantApplication
from box_agent.cloud.backend import BackendError
from box_agent.cloud.delegation import DelegationStore, SessionExecutor
from box_agent.cloud.profile import assistant_tools
from box_agent.cloud.tool_updates import tool_update
from box_agent.events import ToolCallResult
from tests.cloud.conftest import directory
from tests.cloud.fake_backend import FakeBackend
from tests.cloud.test_runtime import Model, host
from tests.cloud.test_shared_capabilities import acceptance
from test_delegated_ask import choice, questions, service
import test_reverse_acp as reverse

TARGET = {"deviceName": "办公电脑", "sessionId": "child", "turnId": "t"}


def peer(db, batch, reply=None):
    page = directory()
    device = page["devices"][1]
    calls = []

    def handle(op):
        calls.append(op)
        if op["method"] == "device.list":
            return page
        if op["method"] in ("session.start", "session.send"):
            return acceptance(op)
        return reply(op)

    api = FakeBackend(db, handle)
    executor = SessionExecutor(api, batch)
    return executor, device, calls, {t.name: t for t in assistant_tools(executor)}


async def start(tools, **extra):
    assert (await tools["device_list"].invoke({})).success
    return await tools["session_start"].invoke(dict(deviceName=TARGET["deviceName"], title="Sales",
                                                    instruction="summarize", **extra))


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["legacy", "unversioned", "modern", "malformed"])
async def test_versioned_title_is_optional_only_on_wire(db, batch, mode):
    ex, device, calls, tools = peer(db, batch)
    if mode != "modern":
        device["capabilities"].remove("session.start.title")
    if mode == "unversioned":
        del device["deviceVersion"]
    if mode == "malformed":
        device["deviceVersion"] = []
    try:
        result = await start(tools)
        written = [op["params"] for op in calls if op["method"] == "session.start"]
        if mode == "malformed":
            assert not result.success and not written
            return
        assert result.success and len(written) == 1
        assert written[0] == {"deviceId": "d1", "instruction": "summarize",
                              **({} if mode == "legacy" else {"title": "Sales"})}
        assert ex.store.sessions(batch.lease)[0]["subject"] == "Sales"
    finally:
        await ex.devices.aclose()
        await ex.backend.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("versioned", [True, False])
async def test_missing_attachment_support_rejects_without_a_partial_dispatch(db, batch, versioned):
    ex, device, calls, tools = peer(db, batch)
    device["capabilities"].remove("session.artifacts")
    if not versioned:
        del device["deviceVersion"]
    ex.observe_artifacts({"artifacts": ["ref-1"]})
    try:
        assert not (await start(tools, artifacts=["ref-1"])).success
        assert all(op["method"] == "device.list" for op in calls)
        assert all(r["status"] == "rejected" for r in ex.devices.operations.values())
        assert not ex.store.pending(batch.lease)
    finally:
        await ex.devices.aclose()
        await ex.backend.close()


def control(op):
    pause = op["method"] == "session.pause"
    return dict(op["params"], operationId=op["operationId"], applied=True, checkpointId="opaque-checkpoint",
                status="paused" if pause else "running", **({"quiescent": True} if pause
                                                              else {"resumedFromCheckpoint": True}))


@pytest.mark.asyncio
async def test_no_input_capability_projects_only_the_question_and_never_forges_an_answer(db, scope, service, monkeypatch):
    worker, model = service
    page = directory()
    page["devices"][1]["capabilities"].remove("input.respond")
    monkeypatch.setattr(reverse, "directory", lambda: page)
    original = await reverse.delegate(db, scope, worker, model)
    reverse.callback(db, scope, 4, original, 1, "waiting_input", inputRequest=choice())
    assert await worker.once()
    assert not questions(db)
    assert any("Which format?" in (m.content or "") for m in model.requests[-1][0])
    assert all("local-id" not in (m.content or "") for m in model.requests[-1][0])
    with db.tx() as tx:
        assert not tx.one("SELECT 1 FROM agent_questions")
        assert not tx.one("SELECT 1 FROM agent_operations WHERE method IN ('session.send','input.respond')")


@pytest.mark.asyncio
async def test_applied_pause_survives_late_progress_and_resume_uses_same_checkpoint(db, batch, enqueue):
    ex, device, calls, tools = peer(db, batch, control)
    device["capabilities"].extend(["session.pause", "session.resume"])
    try:
        assert (await start(tools)).success
        child, = ex.store.list(batch.lease)
        result = await tools["session_pause"].invoke(TARGET)
        assert result.success and "opaque-checkpoint" not in result.content
        assert calls[-1]["params"]["parentOperationId"] == child["operationId"]
        pause = calls[-1]
        assert calls[-2]["method"] == "device.list"
        ex.store.observe(batch, "session.updated", dict(TARGET, operationId=child["operationId"],
                                                       deviceId="d1", status="running", seq=1))
        assert ex.store.sessions(batch.lease)[0]["status"] == "paused"
        db.finish(batch, "completed", {})
        db.release(batch.lease)
        enqueue(text="resume")
        resumed = db.start(db.claim("new", 30), 5)
        other = SessionExecutor(ex.backend, resumed)
        other.names.project({**child, "deviceName": TARGET["deviceName"]}, bind_session=True)
        next_tools = {t.name: t for t in assistant_tools(other)}
        try:
            out = await next_tools["session_resume"].invoke(TARGET)
            assert out.success and json.loads(out.content)["status"] == "running"
            assert calls[-1]["params"]["checkpointId"] == "opaque-checkpoint"
            other.store.resolve(resumed, pause["operationId"], "session.pause", pause["params"], control(pause))
            assert other.store.sessions(resumed.lease)[0]["status"] == "running"
            assert not (await next_tools["session_resume"].invoke(TARGET)).success
            assert [op["method"] for op in calls if op["method"].startswith("session.")] == [
                "session.start", "session.pause", "session.resume"]
        finally:
            await other.devices.aclose()
    finally:
        await ex.devices.aclose()
        await ex.backend.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["unsupported", "denied", "offline", "rejected", "missing_proof", "wrong_turn"])
async def test_refused_or_unproven_pause_never_cancels_or_restores_by_sending_work(db, batch, mode):
    def reply(op):
        receipt = control(op)
        if mode == "rejected":
            receipt["applied"] = False
        if mode == "missing_proof":
            receipt.pop("quiescent")
        if mode == "wrong_turn":
            receipt["turnId"] = "other"
        return receipt

    ex, device, calls, tools = peer(db, batch, reply)
    if mode != "unsupported":
        device["capabilities"].append("session.pause")
    try:
        assert (await start(tools)).success
        if mode == "denied":
            device["authorization"]["execute"] = False
        if mode == "offline":
            device["online"] = False
        assert not (await tools["session_pause"].invoke(TARGET)).success
        assert not (await tools["session_cancel"].invoke(TARGET)).success
        assert not any(r.get("cancelRequested") for r in ex.devices.operations.values())
        assert ex.store.sessions(batch.lease)[0]["status"] == "accepted"
        assert len([o for o in calls if o["method"] == "session.pause"]) == int(mode in (
            "rejected", "missing_proof", "wrong_turn"))
        assert not any(o["method"] in ("session.cancel", "session.send") for o in calls)
        assert bool(ex.store.pending(batch.lease)) == (mode in ("missing_proof", "wrong_turn"))
    finally:
        await ex.devices.aclose()
        await ex.backend.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["wrong_checkpoint", "missing_proof", "rejected", "unsupported"])
async def test_resume_never_restarts_a_task_when_proof_is_unavailable(db, batch, fault):
    def reply(op):
        receipt = control(op)
        if op["method"] == "session.resume":
            if fault == "wrong_checkpoint":
                receipt["checkpointId"] = "foreign"
            elif fault == "missing_proof":
                receipt.pop("resumedFromCheckpoint")
            elif fault == "rejected":
                receipt["applied"] = False
        return receipt

    ex, device, calls, tools = peer(db, batch, reply)
    device["capabilities"].extend(["session.pause", "session.resume"])
    try:
        assert (await start(tools)).success
        assert (await tools["session_pause"].invoke(TARGET)).success
        if fault == "unsupported":
            device["capabilities"].remove("session.resume")
        assert not (await tools["session_resume"].invoke(TARGET)).success
        assert ex.store.sessions(batch.lease)[0]["status"] == "paused"
        assert len([o for o in calls if o["method"] == "session.resume"]) == int(fault != "unsupported")
        assert not any(o["method"] in ("session.send", "session.cancel") for o in calls)
    finally:
        await ex.devices.aclose()
        await ex.backend.close()


@pytest.mark.asyncio
async def test_terminal_completion_beats_late_pause_and_unknown_writes_are_only_reconciled(db, batch):
    def missing(op):
        raise BackendError("lost_reply", uncertain=True)

    ex, device, calls, tools = peer(db, batch, missing)
    device["capabilities"].append("session.pause")
    try:
        assert (await start(tools)).success
        assert not (await tools["session_pause"].invoke(TARGET)).success
        assert not (await tools["session_pause"].invoke(TARGET)).success
        pending, = ex.store.pending(batch.lease)
        pause, = [op for op in calls if op["method"] == "session.pause"]
        child = ex.store.list(batch.lease)[0]
        ex.store.observe(batch, "session.updated", dict(TARGET, operationId=child["operationId"], deviceId="d1",
                                                        status="succeeded", seq=1, summary="finished"))
        ex.backend.receipts[batch.lease.key, pause["operationId"]] = control(pause)
        await ex.reconcile(pending["operationId"], pending["method"], pending["params"])
        assert not ex.store.pending(batch.lease)
        assert ex.store.sessions(batch.lease)[0]["status"] == "succeeded"
    finally:
        await ex.devices.aclose()
        await ex.backend.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["preview", "download", "expired", "long", "foreign", "url", "revoked", "unsupported"])
async def test_artifact_redemption_checks_manifest_and_returns_only_bound_reference(db, batch, mode):
    def reply(op):
        assert op["method"] == "artifact.get"
        expiry = datetime.now(timezone.utc) + timedelta(minutes={"expired": -1, "long": 60}.get(mode, 2))
        receipt = {**op["params"], "expiresAt": expiry.isoformat(), "reference": "opaque_1",
                   "path": "private", "url": "private"}
        if mode == "foreign":
            receipt["parentOperationId"] = "another"
        if mode == "url":
            receipt["reference"] = "https://private.invalid"
        return receipt

    ex, device, calls, tools = peer(db, batch, reply)
    if mode != "unsupported":
        device["capabilities"].append("artifact.get")
    try:
        assert (await start(tools)).success
        child, = ex.store.list(batch.lease)
        ex.store.observe(batch, "session.updated", dict(TARGET, deviceId="d1", seq=1, status="succeeded",
                         operationId=child["operationId"], result={"artifactRefs": [
                             {"deviceId": "d1", "name": "report.csv", "artifactId": "abc"}]}))
        get = tools["artifact_get"]
        args = dict(TARGET, action="download" if mode == "download" else "preview", artifactId="abc")
        assert not (await get.invoke(dict(args, artifactId="guessed"))).success
        assert not [c for c in calls if c["method"] == "artifact.get"]
        if mode == "revoked":
            device["authorization"]["execute"] = False
        result = await get.invoke(args)
        assert result.success == (mode in ("preview", "download"))
        assert len([c for c in calls if c["method"] == "artifact.get"]) == int(mode not in ("unsupported", "revoked"))
        if result.success:
            assert "opaque_1" not in result.content and "private" not in str(result.raw_output)
            event = ToolCallResult("call", "artifact_get", True, result.content,
                                   raw_output=dict(result.raw_output, url="private"))
            _, update = tool_update(event, ex)
            assert set(update["receipt"]) == {"name", "action", "reference", "expiresAt"}
            assert update["receipt"]["reference"] == "opaque_1"
            device["authorization"]["execute"] = False
            assert not (await get.invoke(args)).success
            assert len([c for c in calls if c["method"] == "artifact.get"]) == 1
    finally:
        await ex.devices.aclose()
        await ex.backend.close()


@pytest.mark.asyncio
async def test_unresolved_writes_back_off_and_rotate_beyond_first_page_without_redispatch(db, batch, monkeypatch):
    from box_agent.cloud.database import Tx

    store = DelegationStore(db)
    db.renew(batch.lease, 600)
    for i in range(35):
        store.reserve(batch, f"op-{i:02d}", "session.start", {"deviceId": "d1", "instruction": str(i)})
    with db.owned(batch.lease) as tx:
        now = tx.now()
        tx.execute("UPDATE agent_operations SET check_at=0,checks=5 WHERE operation='op-34'")
        tx.execute("UPDATE agent_operations SET check_at=1 WHERE operation!='op-34'")
    # Both pages observe the same due time, even on slow SQLite volumes.
    monkeypatch.setattr(Tx, "now", lambda self: now)
    assert store.pending(batch.lease, due_only=True)[0]["operationId"] == "op-34"
    api = FakeBackend(db, lambda op: pytest.fail("no re-dispatch"))
    try:
        app = AssistantApplication(api, host(db, Model()))
        await app.reconcile(batch.lease, due_only=True)
        assert len(api.recoveries) == 32 and len(store.pending(batch.lease, due_only=True)) == 3
        await app.reconcile(batch.lease, due_only=True)
        assert len(api.recoveries) == len(set(api.recoveries)) == 35
        with db.owned(batch.lease) as tx:
            row = tx.one("SELECT checks,check_at FROM agent_operations WHERE operation='op-34'")
            assert row["checks"] == 6 and now + 3000 <= row["check_at"] <= tx.now() + 4200
    finally:
        await api.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["session.start", "session.send"])
@pytest.mark.parametrize("mode", ["accepted", "legacy", "foreign_op", "foreign_method", "foreign_run",
                                  "foreign_device", "wrong_session", "unknown", "contradictory"])
async def test_missing_acp_receipt_uses_opt_in_lookup_without_reissuing_work(db, batch, method, mode):
    page = directory()
    if mode != "legacy":
        page["devices"][1]["capabilities"].append("device.operation.get")
    writes, queries = [], []

    def reply(op):
        if op["method"] == "device.list":
            return page
        if op["method"] == method:
            writes.append(op)
            raise BackendError("lost_receipt", uncertain=True)
        assert op["method"] == "operation.get"
        queries.append(op)
        original = writes[0]
        assert op["params"] == {"operationId": original["operationId"]}
        assert op["runId"] == original["runId"]
        response = dict(state="recorded", operationId=original["operationId"], method=method,
                        runId=original["runId"], result=dict(acceptance(original), instruction="not for replay"))
        if mode == "foreign_op":
            response["operationId"] = "another"
        if mode == "foreign_method":
            response["method"] = "session.cancel"
        if mode == "foreign_run":
            response["runId"] = "another"
        if mode == "foreign_device":
            response["result"]["deviceId"] = "other"
        if mode == "wrong_session":
            response["result"]["sessionId"] = batch.lease.scope.session_id if method == "session.start" else "other"
        if mode == "unknown":
            response["state"] = "unknown"
        if mode == "contradictory":
            response["result"]["accepted"] = False
        return response

    api = FakeBackend(db, reply)
    ex = SessionExecutor(api, batch)
    params = dict(deviceId="d1", instruction="work",
                  **({"title": "Report"} if method == "session.start" else {"sessionId": "child"}))
    try:
        await ex.call("device.list", {})
        with pytest.raises(BackendError, match="lost_receipt"):
            await ex.call(method, params)
        pending, = ex.store.pending(batch.lease)
        original = writes[0]["operationId"]
        assert "_deviceFeatures" not in writes[0]["params"]
        with pytest.raises(BackendError):
            await ex.reconcile(original, method, pending["params"])
        with pytest.raises(BackendError, match="internal_operation"):
            await ex.call("operation.get", {"operationId": original})
        bad = SessionExecutor(api, replace(batch, reconcile_operation=original, events=[], run_id="wrong"))
        with pytest.raises(BackendError):
            await bad.reconcile(original, method, pending["params"])
        assert not queries
        db.finish(batch, "completed", {})
        db.release(batch.lease)
        with db.tx() as tx:
            tx.execute("UPDATE agent_operations SET check_at=0 WHERE operation=?", original)
            tx.execute("UPDATE agent_sessions SET ready=0 WHERE sid=?", batch.lease.key)
        lease = db.claim("replacement", 30)
        app = AssistantApplication(api, host(db, Model()))
        await app.reconcile(lease, due_only=True)
        assert len(queries) == int(mode != "legacy")
        assert len(writes) == 1
        if mode == "accepted":
            assert not ex.store.pending(lease)
            child = ex.store.child(lease, original)
            assert child["sessionId"] == "child" and child["turnId"] == "t"
            assert "not for replay" not in str(child)
        else:
            assert ex.store.child(lease, original) is None
            assert ex.store.pending(lease)[0]["operationId"] == original
            assert not ex.store.pending(lease, due_only=True)
    finally:
        await api.close()
