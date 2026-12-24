"""Full ACP frames on both sides. Only non-device services and the model are stubs."""
import asyncio
import json
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from acp import RequestError
from acp.agent.connection import AgentSideConnection

from box_agent.acp.stdio_compat import StdioTransport
from box_agent.acp_content import device_permission
from box_agent.cloud.acp import decode
from box_agent.cloud.application import AssistantApplication
from box_agent.cloud.backend import BackendClient, BackendError
from box_agent.cloud.delegation import SessionExecutor
from box_agent.cloud.profile import assistant_tools
from box_agent.cloud.rpc import CloudACPConnection
from cloud_db import LocalWorker as Worker
from box_agent.schema import FunctionCall, ToolCall
from tests.cloud.conftest import directory
from tests.cloud.fake_backend import FakeBackend
from test_acp_exchange import context, packets, send
from test_ask_user import ask, cards
from test_runtime import Model, discover, host


class SupportingServices(FakeBackend):
    acp = BackendClient.acp

    def __init__(self, db):
        def support(op):
            assert op["method"].startswith(("context.", "memory."))
            return {"enabled": False}

        super().__init__(db, support)


async def outbound(db, method, index=0):
    async def poll():
        while True:
            matches = [p for p in packets(db) if p.get("method") == method]
            if len(matches) > index:
                return matches[index]
            await asyncio.sleep(.01)

    return await asyncio.wait_for(poll(), 6)


def answer(db, scope, n, request, result):
    send(db, scope, n, dict(jsonrpc="2.0", id=request["id"], result=result), source="system")


def accepted(request):
    return dict(deviceId=request["params"]["deviceId"], sessionId="child", turnId="worker-turn", status="accepted")


def callback(db, scope, n, start, seq, status, **extra):
    event = dict(accepted(start), operationId=start["params"]["operationId"], seq=seq)
    event.update(status=status, **extra)
    send(db, scope, n, dict(jsonrpc="2.0", method="_device/event", id=f"device/{n}",
                           params=dict(version=1, sessionId=scope.session_id, event=event)), source="system")


@pytest.mark.asyncio
async def test_reverse_calls_are_correlated_by_scope_and_id_without_starting_a_run(db, scope):
    send(db, scope, 1)
    batch = db.start(db.claim("worker", 30), 8)
    conn = CloudACPConnection(db, batch)

    async def query(op):
        return await conn.ext_method("device/request", dict(
            version=1, operation="list", operationId=op, sessionId=scope.session_id, args={}))

    first, second = [asyncio.create_task(query(op)) for op in ("a", "b")]
    await outbound(db, "_device/request", 1)
    a, b = sorted(packets(db), key=lambda p: p["params"]["operationId"])
    assert a["id"] != b["id"]
    for bad in (dict(id=a["id"], result={}, error={}), dict(id=a["id"], error={"code": 5}),
                dict(id=a["id"], result={}, method="session/new")):
        with pytest.raises(ValueError):
            decode(scope, context(9, source="system"), dict(jsonrpc="2.0", **bad))
    with pytest.raises(ValueError):
        send(db, scope, 2, dict(jsonrpc="2.0", id=a["id"], result={}))
    answer(db, replace(scope, tenant_id="other"), 3, a, {"forged": True})
    send(db, scope, 4, dict(jsonrpc="2.0", id=b["id"], error=dict(code=-32004, message="offline",
                                                                data={"delivery": "not_sent"})), source="system")
    with pytest.raises(RequestError) as exc:
        await second
    assert exc.value.code == -32004 and exc.value.data["delivery"] == "not_sent"
    assert not first.done()
    answer(db, scope, 5, a, directory())
    answer(db, scope, 6, a, {"forged": True})
    assert await first == directory()
    db.finish(batch, "completed", {})
    db.release(batch.lease)
    assert not db.claim("no-echo", 10)


@pytest.mark.asyncio
async def test_late_start_response_survives_caller_loss_and_cannot_repeat_dispatch(db, scope):
    send(db, scope, 1)
    batch = db.start(db.claim("old", 30), 8)
    api = SupportingServices(db)
    params = dict(deviceId="d1", title="Report", instruction="work")
    try:
        task = asyncio.create_task(SessionExecutor(api, batch).call("session.start", params))
        original = await outbound(db, "_device/request")
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        db.renew(batch.lease, -1)
        resumed = db.start(db.claim("replacement", 30), 8)
        executor = SessionExecutor(api, resumed)
        with pytest.raises(BackendError, match="outcome_unknown"):
            await executor.call("session.start", params)
        answer(db, scope, 2, original, accepted(original))
        receipt = await executor.call("session.start", params)
        assert receipt["turnId"] == "worker-turn"
        assert receipt["operationId"] == original["params"]["operationId"]
        assert len(packets(db)) == 1
        assert await executor.call("session.start", params) == receipt
    finally:
        await api.close()


@pytest.mark.asyncio
async def test_approval_reuses_stdio_permission_packet_with_a_durable_id(db, scope):
    send(db, scope, 1)
    batch = db.start(db.claim("grant", 30), 1)
    expires = datetime.now(timezone.utc) + timedelta(minutes=5)
    approval = dict(approvalRequestId="approval", expiresAt=expires.isoformat(), title="Submit draft",
                    options=[dict(optionId="allow", kind="allow_once", name="Allow")])
    child = dict(operationId="start", deviceId="d1")
    cloud = CloudACPConnection(db, batch)
    with db.owned(batch.lease) as tx:
        for _ in range(2):
            cloud.defer_approval(tx, child, approval, int(expires.timestamp() * 1000))
    durable, = packets(db)
    assert durable["id"].startswith("as-")
    reader = asyncio.StreamReader()

    def handle(line):
        request = json.loads(line)
        assert durable == {**request, "id": durable["id"]}
        reply = dict(jsonrpc="2.0", id=request["id"], result={"outcome": {"outcome": "cancelled"}})
        reader.feed_data((json.dumps(reply) + "\n").encode())

    writer = SimpleNamespace(write=handle, drain=AsyncMock())
    async with AgentSideConnection(object(), StdioTransport(reader, writer)) as conn:
        await conn.request_permission(**device_permission(scope.session_id, "d1", approval))


@pytest.mark.asyncio
async def test_device_grant_uses_acp_and_rechecks_the_directory(db, scope):
    send(db, scope, 1)
    batch = db.start(db.claim("grant", 30), 8)
    api = SupportingServices(db)
    executor = SessionExecutor(api, batch)
    tools = {t.name: t for t in assistant_tools(executor)}
    denied = directory()
    denied["devices"][0]["authorization"]["execute"] = False
    try:
        listing = asyncio.create_task(tools["device_list"].invoke({}))
        answer(db, scope, 2, await outbound(db, "_device/request"), denied)
        assert (await listing).success
        task = asyncio.create_task(tools["session_start"].invoke(dict(deviceName="云沙盒", title="Sales report", instruction="work")))
        answer(db, scope, 3, await outbound(db, "_device/request", 1), denied)
        grant = await outbound(db, "session/request_permission")
        assert grant["params"]["toolCall"]["rawInput"] == {
            "action": "grant_device_permission", "deviceId": "managed-01", "permission": "execute"}
        answer(db, scope, 4, grant, {"outcome": {"outcome": "selected", "optionId": "grant"}})
        check = await outbound(db, "_device/request", 2)
        assert check["params"]["operation"] == "list"
        answer(db, scope, 5, check, directory())
        start = await outbound(db, "_device/request", 3)
        assert start["params"]["parentTurnId"] == "T1"
        with db.tx() as tx:
            call = tx.one("SELECT deadline FROM agent_acp_calls WHERE sid=? AND rpc=?", scope.key, start["id"])
        assert 25000 < call["deadline"] - time.time() * 1000 <= 30000
        assert "timeoutMs" not in start["params"]
        answer(db, scope, 6, start, accepted(start))
        assert (await task).success
    finally:
        await executor.devices.aclose()
        await api.close()


async def delegate(db, scope, worker, model):
    send(db, scope, 0, dict(jsonrpc="2.0", id="new", method="session/new", params={
        "cwd": "/", "mcpServers": [], "_meta": {"agentKind": "assistant", "device": {"version": 1, "stateUpdates": 1}}
    }))
    send(db, scope, 1)
    model.responses = [discover(), [ToolCall(id="start", type="function", function=FunctionCall(
        name="session_start", arguments=dict(deviceName="办公电脑", title="Sales report", instruction="sales")))], "accepted"]
    running = asyncio.create_task(worker.once())
    answer(db, scope, 2, await outbound(db, "_device/request"), directory())
    start = await outbound(db, "_device/request", 1)
    assert start["params"]["args"] == {"title": "Sales report", "instruction": "sales"}
    assert start["params"]["parentTurnId"] == "T1"
    answer(db, scope, 3, start, dict(accepted(start), instruction="sales"))
    assert await asyncio.wait_for(running, 6)
    with db.tx() as tx:
        reply = tx.one("SELECT reply FROM agent_acp_calls WHERE operation=?", start["params"]["operationId"])
        assert "instruction" not in json.loads(reply["reply"])["result"]
    state = await outbound(db, "_session/device_state_update")
    assert state["params"]["update"]["parentTurnId"] == "T1"
    assert state["params"]["update"]["status"] == "accepted"
    receipts = [p["params"]["update"]["rawOutput"] for p in packets(db)
                if "rawOutput" in p.get("params", {}).get("update", {})]
    assert receipts == [dict(accepted(start), operationId=start["params"]["operationId"])]
    return start


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", ["approve-once", "forged", "stale", "cancel-pending"])
async def test_child_approval_releases_worker_and_applies_only_a_current_offered_choice(db, scope, choice):
    api = SupportingServices(db)
    model = Model()
    worker = Worker(AssistantApplication(api, host(db, model)))
    try:
        start = await delegate(db, scope, worker, model)
        callback(db, scope, 4, start, 1, "running", deviceId="wrong")
        assert await worker.once()
        assert packets(db)[-1]["error"]["code"] == -32602
        approval = dict(approvalRequestId="confirm", title="Write report",
                        expiresAt=(datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
                        options=[dict(optionId="approve-once", kind="allow_once", name="Allow")])
        callback(db, scope, 5, start, 2, "waiting_approval", approval=approval)
        assert await worker.once()
        assert packets(db)[-1]["result"]["nextSeq"] == 1
        callback(db, scope, 6, start, 1, "running")
        assert await worker.once()
        card = await outbound(db, "session/request_permission")
        assert card["params"]["options"] == approval["options"]
        assert not await worker.once() and len(model.requests) == 3
        if choice == "stale":
            callback(db, scope, 7, start, 3, "running")
            assert await worker.once()
        if choice == "cancel-pending":
            with db.tx() as tx:
                tx.execute("INSERT INTO agent_operations(sid,operation,rid,method,request) VALUES(?,?,?,?,?)",
                           scope.key, "stop", "prior", "session.cancel", json.dumps(accepted(start)))
        answer(db, scope, 8, card, {"outcome": {"outcome": "selected",
                                                "optionId": "forged" if choice == "forged" else "approve-once"}})
        answer(db, scope, 9, card, {"outcome": {"outcome": "cancelled"}})
        if choice == "approve-once":
            task = asyncio.create_task(worker.once())
            action = await outbound(db, "_device/request", 2)
            assert action["params"] == dict(version=1, sessionId=scope.session_id, operationId="confirm",
                                            operation="permission.apply_decision", deviceId="d1", args={
                                                "sessionId": "child", "turnId": "worker-turn",
                                                "approvalRequestId": "confirm",
                                                "outcome": {"outcome": "selected", "optionId": "approve-once"}})
            answer(db, scope, 10, action, {"applied": True})
            assert await task
        else:
            assert await worker.once()
            assert len([p for p in packets(db) if p.get("method") == "_device/request"]) == 2
        assert not await worker.once() and len(model.requests) == 3
        callback(db, scope, 11, start, 3 if choice != "stale" else 4, "succeeded", summary="sales complete")
        assert await worker.once()
        assert len(model.requests) == 4
        assert packets(db)[-1]["params"]["update"]["state"] == "idle"
        callback(db, scope, 12, start, 3 if choice != "stale" else 4, "succeeded")
        assert await worker.once()
        assert len(model.requests) == 4
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.asyncio
async def test_background_question_reports_only_the_triggering_device_result(db, scope, monkeypatch):
    api = SupportingServices(db)
    model = Model()
    worker = Worker(AssistantApplication(api, host(db, model)))
    try:
        start = await delegate(db, scope, worker, model)
        model.responses = [ask(), "重复汇报"]
        run = worker.runtime.run

        async def read_other_result(executor):
            result = await run(executor)
            # The same run read another result without reporting it.
            with db.tx() as tx:
                tx.execute("INSERT INTO agent_delegations(sid,operation,rid,body,version,reader,read_seq,updated) "
                           "VALUES(?,?,?,?,?,?,?,?)", scope.key, "other", "old", "{}", 2,
                           executor.batch.run_id, 2, tx.now())
            return result

        with monkeypatch.context() as patch:
            patch.setattr(worker.runtime, "run", read_other_result)
            callback(db, scope, 4, start, 1, "succeeded", summary="ready")
            assert await worker.once()
        [question] = [card for card in cards(db) if card.get("status") == "waiting"]
        assert len(model.requests) == 4
        callback(db, scope, 5, start, 1, "succeeded")
        assert await worker.once()
        assert len(model.requests) == 4
        assert [card for card in cards(db) if card.get("status") == "waiting"] == [question]
        assert any(p.get("id") == "device/5" and "result" in p for p in packets(db))
        with db.tx() as tx:
            rows = tx.execute("SELECT operation,consumed FROM agent_delegations WHERE sid=?", scope.key)
            assert {r["operation"]: r["consumed"] for r in rows} == {start["params"]["operationId"]: 1, "other": 0}
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.asyncio
async def test_trusted_device_event_can_confirm_ambiguous_delivery_without_reissuing(db, scope):
    api = SupportingServices(db)
    model = Model()
    worker = Worker(AssistantApplication(api, host(db, model)))
    send(db, scope, 1)
    model.responses = [discover(), [ToolCall(id="start", type="function", function=FunctionCall(
        name="session_start", arguments=dict(deviceName="办公电脑", title="Sales report", instruction="sales")))], "unknown"]
    try:
        running = asyncio.create_task(worker.once())
        answer(db, scope, 2, await outbound(db, "_device/request"), directory())
        start = await outbound(db, "_device/request", 1)
        send(db, scope, 3, dict(jsonrpc="2.0", id=start["id"], error=dict(code=-32603, message="device failure")),
             source="system")
        assert await running
        with db.tx() as tx:
            assert tx.one("SELECT operation FROM agent_operations WHERE method='session.start' AND result IS NULL")
        callback(db, scope, 4, start, 1, "running", deviceId="wrong")
        assert await worker.once()
        assert packets(db)[-1]["error"]["code"] == -32602
        callback(db, scope, 5, start, 1, "succeeded", summary="sales complete")
        assert await worker.once()
        assert any(p.get("id") == "device/5" and p["result"]["recorded"] for p in packets(db))
        assert len(model.requests) == 4
        assert len([p for p in packets(db) if p.get("method") == "_device/request"]) == 2
        with db.tx() as tx:
            assert tx.one("SELECT operation FROM agent_delegations WHERE consumed=1")
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await api.close()
