"""Exercise real scheduling and reverse ACP while a user decides device access."""
import asyncio
from dataclasses import replace

import pytest

from box_agent.cloud.application import AssistantApplication
from box_agent.cloud.rpc import CloudACPConnection
from box_agent.cloud.worker import Worker
from box_agent.schema import FunctionCall, ToolCall
from test_acp_exchange import packets, send
from test_reverse_acp import SupportingServices, accepted, answer, outbound
from test_runtime import Model, discover, host
from test_worker import Gate
from tests.cloud.conftest import directory


async def terminal(db, number):
    async def poll():
        while True:
            for packet in packets(db):
                if packet.get("id") == f"web/{number}":
                    return packet["result"]["stopReason"]
            await asyncio.sleep(.01)

    return await asyncio.wait_for(poll(), 6)


def runner(db, api, model):
    return Worker(AssistantApplication(api, host(db, model)),
                  concurrency=1, grant_slots=1, drain_seconds=1)


async def request_grant(worker, db, scope, number, model, index=0):
    start = [ToolCall(id="start", type="function", function=FunctionCall(
        name="session_start", arguments=dict(deviceName="云沙盒", title="Report", instruction="work")))]
    model.responses.extend([discover(), start])
    denied = directory()
    denied["devices"][0]["authorization"]["execute"] = False
    send(db, scope, number)
    worker.offer(scope.key)
    for i in range(2):
        request = await outbound(db, "_device/request", index * 2 + i)
        assert request["params"]["operation"] == "list"
        answer(db, scope, number + i + 1, request, denied)
    grant = await outbound(db, "session/request_permission", index)
    assert grant["params"]["toolCall"]["rawInput"]["action"] == "grant_device_permission"
    return grant, denied


@pytest.mark.asyncio
async def test_model_waits_count_towards_total_concurrency_and_never_borrow_approval_slots(db, scope):
    api, model = SupportingServices(db), Gate()
    worker = runner(db, api, model)
    worker.concurrency = 2
    serving = asyncio.create_task(worker.serve(None))
    try:
        for index in range(1, 4):
            target = replace(scope, session_id=f"peer-{index}")
            send(db, target, index)
            worker.offer(target.key)
            if index <= worker.concurrency:
                await asyncio.wait_for(model.requested.wait(), 6)
                model.requested.clear()
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(model.requested.wait(), .15)
        assert len(model.requests) == worker.stats["active"] == 2
        assert not worker.stats["waiting_grants"] and worker.free == 0
        model.open.set()
        for index in range(1, 4):
            assert await terminal(db, index) == "end_turn"
        assert len(model.requests) == 3
    finally:
        model.open.set()
        worker.stopping.set()
        await asyncio.wait_for(serving, 5)
        await api.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["grant", "unapplied", "decline", "timeout", "cancel"])
async def test_human_grant_wait_allows_other_sessions_without_releasing_original_turn(
        db, scope, monkeypatch, outcome):
    api, model = SupportingServices(db), Model()
    worker = runner(db, api, model)
    expired = asyncio.Event()
    if outcome == "timeout":
        wait = CloudACPConnection._wait

        async def expire_grant(self, operation, deadline):
            if operation.startswith("device-grant-"):
                await expired.wait()
                deadline = 0
            return await wait(self, operation, deadline)

        monkeypatch.setattr(CloudACPConnection, "_wait", expire_grant)
    serving = asyncio.create_task(worker.serve(None))
    try:
        grant, denied = await request_grant(worker, db, scope, 1, model)
        model.responses.append("peer reply")
        send(db, scope, 4)
        peer = replace(scope, session_id="peer")
        send(db, peer, 5)
        worker.offer(peer.key)
        assert await terminal(db, 5) == "end_turn"
        assert worker.stats["waiting_grants"] == 1
        assert "question-5" in str(model.requests[-1][0])
        assert not any(p.get("id") in ("web/1", "web/4") for p in packets(db))
        with db.tx() as tx:
            assert tx.one("SELECT owner FROM agent_sessions WHERE sid=?", scope.key)["owner"] == worker.name
            assert tx.one("SELECT state FROM agent_inbox WHERE sid=? AND eid=?",
                          scope.key, "event-4")["state"] == "pending"

        if outcome == "cancel":
            send(db, scope, 6, dict(jsonrpc="2.0", method="session/cancel",
                                    params={"sessionId": scope.session_id}), turnId="T1")
        elif outcome == "timeout":
            expired.set()
        else:
            choice = "decline" if outcome == "decline" else "grant"
            answer(db, scope, 6, grant, {"outcome": {"outcome": "selected", "optionId": choice}})
            if choice == "grant":
                check = await outbound(db, "_device/request", 2)
                assert check["params"]["operation"] == "list"
                answer(db, scope, 7, check, directory() if outcome == "grant" else denied)
                if outcome == "grant":
                    dispatch = await outbound(db, "_device/request", 3)
                    assert dispatch["params"]["operation"] == "session.start"
                    assert dispatch["params"]["parentTurnId"] == "T1"
                    answer(db, scope, 8, dispatch, accepted(dispatch))
        assert await terminal(db, 1) == ("cancelled" if outcome == "cancel" else "end_turn")
        assert worker.stats["waiting_grants"] == 0
        # A repeated or late positive reply cannot create a second dispatch.
        answer(db, scope, 9, grant, {"outcome": {"outcome": "selected", "optionId": "grant"}})
        assert await terminal(db, 4) == "end_turn"
        assert "question-4" in str(model.requests[-1][0])
        output = packets(db)
        assert [p["id"] for p in output if str(p.get("id", "")).startswith("web/")] == ["web/5", "web/1", "web/4"]
        assert sum(p.get("method") == "session/request_permission" for p in output) == 1
        operations = [p["params"]["operation"] for p in output if p.get("method") == "_device/request"]
        assert operations == (["list", "list"] + (["list"] if outcome in ("grant", "unapplied") else [])
                              + (["session.start"] if outcome == "grant" else []))
        receipts = [p["params"]["update"]["rawOutput"] for p in output
                    if p.get("params", {}).get("update", {}).get("rawOutput")]
        assert len(receipts) == (1 if outcome == "grant" else 0)
        expected = {"decline": "DEVICE_PERMISSION_DENIED", "unapplied": "DEVICE_GRANT_NOT_APPLIED",
                    "timeout": "outcome_unknown"}
        if outcome in expected:
            assert expected[outcome] in str(model.requests[-2][0])
        assert not worker.stats["run_failures"]
    finally:
        expired.set()
        worker.stopping.set()
        await asyncio.wait_for(serving, 5)
        await api.close()


@pytest.mark.asyncio
async def test_multiple_human_waits_cannot_grow_worker_without_bound(db, scope):
    api, model = SupportingServices(db), Model()
    worker = runner(db, api, model)
    serving = asyncio.create_task(worker.serve(None))
    second = replace(scope, session_id="second")
    try:
        first_grant, _ = await request_grant(worker, db, scope, 1, model)
        second_grant, _ = await request_grant(worker, db, second, 4, model, index=1)
        third = replace(scope, session_id="third")
        send(db, third, 7)
        worker.offer(third.key)
        await asyncio.sleep(.2)
        assert worker.stats["waiting_grants"] == worker.stats["active"] == 2
        assert len(model.requests) == 4
        assert not any(p.get("id") == "web/7" for p in packets(db))
        decline = {"outcome": {"outcome": "selected", "optionId": "decline"}}
        answer(db, scope, 8, first_grant, decline)
        assert await terminal(db, 1) == await terminal(db, 7) == "end_turn"
        assert worker.stats["waiting_grants"] == 1
        answer(db, second, 9, second_grant, decline)
        assert await terminal(db, 4) == "end_turn"
        assert worker.stats["waiting_grants"] == 0
    finally:
        worker.stopping.set()
        await asyncio.wait_for(serving, 5)
        await api.close()
