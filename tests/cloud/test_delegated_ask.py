"""Parent Ask User routing with real worker, session log and reverse ACP transport."""
import asyncio
import json

import pytest

from box_agent.cloud.application import AssistantApplication
from box_agent.cloud.contracts import Batch
from box_agent.cloud.delegation import DelegationStore
from cloud_db import LocalWorker as Worker
from box_agent.schema import FunctionCall, ToolCall
from box_agent.tools.request_user_input_tool import RequestUserInputTool
from tests.cloud.conftest import directory
from test_acp_exchange import packets, prompt, send
from test_reverse_acp import SupportingServices, accepted, answer, callback, delegate, outbound
from test_runtime import Model, discover, host


def choice(previous="worker-turn"):
    return dict(question="Which format?", toolCallId="choose", continuationOfTurnId=previous,
                rawOutput=dict(type="user_decision_request", schemaVersion=1, status="waiting",
                               question="Which format?", requestId="local-id", decisionKind="delivery_format",
                               options=[{"id": "pdf", "label": "PDF"}, {"id": "doc", "label": "Word"}],
                               allowFreeform=False, autoSubmit={"allowed": True}, secret="do not forward"))


def questions(db):
    return [u for p in packets(db) if (u := p.get("params", {}).get("update", {}))
            .get("rawOutput", {}).get("type") in ("user_decision_request", "user_input_request")]


def submit(db, scope, n, card, *, payer="p", **fields):
    raw = card["rawOutput"]
    meta = dict(turnId=f"T{n}", userDecision=dict(
        requestId=raw["requestId"], toolCallId=card["toolCallId"], trigger=fields.pop("trigger", "user"),
        decisionKind=raw.get("decisionKind", "missing_input"), **fields))
    send(db, scope, n, prompt(scope, n, _meta=meta), payer=payer)


@pytest.fixture
async def service(db):
    api, model = SupportingServices(db), Model()
    worker = Worker(AssistantApplication(api, host(db, model)))
    try:
        yield worker, model
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await api.close()


async def test_two_devices_reuse_local_ids_but_only_selected_child_resumes(db, scope, service):
    worker, model = service
    send(db, scope, 1)
    calls = [ToolCall(id=f"start{i}", type="function", function=FunctionCall(name="session_start",
             arguments={"deviceName": device, "title": "Device task", "instruction": f"report {i}"}))
             for i, device in enumerate(("办公电脑", "云沙盒"))]
    model.responses = [discover(), calls, "accepted"]
    run = asyncio.create_task(worker.once())
    answer(db, scope, 2, await outbound(db, "_device/request"), directory())
    starts = {}
    for i in (1, 2):
        request = await outbound(db, "_device/request", i)
        device = request["params"]["deviceId"]
        starts[device] = request
        answer(db, scope, 2 + i, request, accepted(request))
    assert await run
    for i, device in enumerate(("d1", "managed-01"), 5):
        callback(db, scope, i, starts[device], 1, "waiting_input", inputRequest=choice())
        assert await worker.once()
    desktop, sandbox = questions(db)
    assert desktop["toolCallId"] != sandbox["toolCallId"]
    assert desktop["rawOutput"]["requestId"] != sandbox["rawOutput"]["requestId"]
    for card, name in ((desktop, "办公电脑"), (sandbox, "云沙盒")):
        assert name in card["rawOutput"]["question"]
        assert card["rawOutput"]["autoSubmit"] == {"allowed": False}
        assert "do not forward" not in str(card)
        assert next(p for p in packets(db) if p.get("params", {}).get("update") == card)["params"]["sessionId"] == scope.session_id
    assert not await worker.once()
    assert len(model.requests) == 3
    worker.runtime.cache.evict(all_logs=True)
    worker = Worker(AssistantApplication(worker.application.api, host(db, model)))
    try:
        submit(db, scope, 7, desktop, selectedOptionId="pdf", payer="other")
        submit(db, scope, 8, desktop, selectedOptionId="bad")
        submit(db, scope, 9, desktop, selectedOptionId="pdf", trigger="timeout")
        submit(db, scope, 10, desktop, selectedOptionId="pdf", deviceId="managed-01", sessionId="injected",
               parentOperationId="wrong", continuationOfTurnId="wrong", selectedOptionLabel="wrong")
        submit(db, scope, 11, desktop, selectedOptionId="doc")
        assert [p["id"] for p in packets(db) if "error" in p] == ["web/7", "web/8", "web/9", "web/11"]
        for index, (device, option) in enumerate((("d1", "pdf"), ("managed-01", "doc")), 3):
            if index == 4:
                submit(db, scope, 14, sandbox, selectedOptionId="doc")
            run = asyncio.create_task(worker.once())
            command = await outbound(db, "_device/request", index)
            params = command["params"]
            assert params["operation"] == "input.respond" and params["deviceId"] == device
            assert params["sessionId"] == scope.session_id
            assert params["args"] == {
                "sessionId": "child", "turnId": "worker-turn", "continuationOfTurnId": "worker-turn",
                "parentOperationId": starts[device]["params"]["operationId"],
                "userDecision": {"requestId": "local-id", "toolCallId": "choose", "trigger": "user",
                                 "decisionKind": "delivery_format", "requestType": "decision",
                                 "selectedOptionId": option}}
            answer(db, scope, 12 + index, command, {"applied": True})
            assert await run
            assert packets(db)[-1]["result"]["stopReason"] == "end_turn"
        assert len(model.requests) == 3
    finally:
        worker.runtime.cache.evict(all_logs=True)


@pytest.mark.parametrize("late", [False, True])
async def test_continued_input_uses_real_local_turn_and_survives_loss_of_the_sender(db, scope, service, late):
    worker, model = service
    start = await delegate(db, scope, worker, model)
    raw = (await RequestUserInputTool().execute("Project?", ["code"])).raw_output
    request = dict(question="Project?", continuationOfTurnId="child-turn-2", toolCallId="call-2", rawOutput=raw)
    callback(db, scope, 4, start, 1, "waiting_input", inputRequest=request)
    assert await worker.once()
    callback(db, scope, 5, start, 2, "waiting_input", inputRequest=request)
    assert await worker.once()
    [card] = questions(db)
    submit(db, scope, 6, card, customText="ARC-004")
    run = asyncio.create_task(worker.once())
    command = await outbound(db, "_device/request", 2)
    assert command["params"]["args"]["continuationOfTurnId"] == "child-turn-2"
    assert command["params"]["args"]["userDecision"] == {
        "requestType": "input", "decisionKind": "missing_input", "toolCallId": "call-2",
        "requestId": "call-2", "trigger": "user", "missingFields": ["code"], "customText": "ARC-004"}
    run.cancel()
    await asyncio.gather(run, return_exceptions=True)
    if not late:
        answer(db, scope, 7, command, {"applied": True})
    resume = asyncio.create_task(worker.once())
    if late:
        await asyncio.sleep(.1)
        assert not resume.done()
        answer(db, scope, 7, command, {"applied": True})
    assert await asyncio.wait_for(resume, 5)
    assert packets(db)[-1]["id"] == "web/6" and "result" in packets(db)[-1]
    assert sum(p.get("params", {}).get("operation") == "input.respond" for p in packets(db)) == 1
    assert len(model.requests) == 3


@pytest.mark.parametrize("mode", ["replaced", "running", "cancel_pending", "wrong_receipt", "offline"])
async def test_stale_stopped_or_unconfirmed_never_turns_into_a_new_prompt(db, scope, service, mode):
    worker, model = service
    start = await delegate(db, scope, worker, model)
    callback(db, scope, 4, start, 1, "waiting_input", inputRequest=choice())
    assert await worker.once()
    [old] = questions(db)
    if mode == "cancel_pending":
        with db.tx() as tx:
            tx.execute("INSERT INTO agent_operations(sid,operation,rid,method,request) VALUES(?,?,?,?,?)",
                       scope.key, "stop", "prior", "session.cancel", json.dumps(accepted(start)))
    if mode == "replaced":
        callback(db, scope, 5, start, 2, "waiting_input", inputRequest=choice("next-turn"))
    if mode == "running":
        callback(db, scope, 5, start, 2, "running")
    submit(db, scope, 6, old, selectedOptionId="pdf")
    if mode in ("replaced", "running"):
        assert await worker.once()
    if mode in ("offline", "wrong_receipt"):
        run = asyncio.create_task(worker.once())
        command = await outbound(db, "_device/request", 2)
        if mode == "wrong_receipt":
            answer(db, scope, 7, command, {"applied": True, "deviceId": "another"})
        else:
            send(db, scope, 7, dict(jsonrpc="2.0", id=command["id"], error={
                "code": -32004, "message": "DEVICE_OFFLINE", "data": {"deviceId": "d1", "delivery": "not_sent"}}),
                source="system")
        assert await run
    else:
        assert await worker.once()
        assert not any(p.get("params", {}).get("operation") == "input.respond" for p in packets(db))
    result = next(p for p in packets(db) if p.get("id") == "web/6")
    assert "error" in result
    if mode == "offline":
        submit(db, scope, 8, old, selectedOptionId="pdf")
        retry = asyncio.create_task(worker.once())
        retried = await outbound(db, "_device/request", 3)
        assert retried["params"]["operationId"] != command["params"]["operationId"]
        answer(db, scope, 9, retried, {"applied": True})
        assert await retry
        assert any(p.get("id") == "web/8" and "result" in p for p in packets(db))
    elif mode == "wrong_receipt":
        submit(db, scope, 8, old, selectedOptionId="pdf")
        assert any(p.get("id") == "web/8" and "error" in p for p in packets(db))
        await worker.once()  # A reconciliation check may be due. It must never re-send the answer.
        assert sum(p.get("params", {}).get("operation") == "input.respond" for p in packets(db)) == 1
    assert len(model.requests) == 3


async def test_late_proof_of_non_delivery_reopens_only_the_original_answer(db, scope, service):
    worker, model = service
    start = await delegate(db, scope, worker, model)
    callback(db, scope, 4, start, 1, "waiting_input", inputRequest=choice())
    assert await worker.once()
    [card] = questions(db)
    submit(db, scope, 5, card, selectedOptionId="pdf")
    run = asyncio.create_task(worker.once())
    command = await outbound(db, "_device/request", 2)
    run.cancel()
    await asyncio.gather(run, return_exceptions=True)
    with db.tx() as tx:
        tx.execute("UPDATE agent_acp_calls SET deadline=0 WHERE sid=? AND operation=?",
                   scope.key, command["params"]["operationId"])
    assert await worker.once()
    assert next(p for p in packets(db) if p.get("id") == "web/5")["error"]["code"] == -32603
    submit(db, scope, 6, card, selectedOptionId="doc")
    assert next(p for p in packets(db) if p.get("id") == "web/6")["error"]["code"] == -32602
    late = dict(jsonrpc="2.0", id=command["id"], error={
        "code": -32004, "message": "DEVICE_OFFLINE", "data": {"deviceId": "d1", "delivery": "not_sent"}})
    send(db, scope, 7, late, source="system")
    assert await worker.once()
    submit(db, scope, 8, card, selectedOptionId="doc")
    assert not any(p.get("id") == "web/8" for p in packets(db))
    send(db, scope, 9, late, source="system")
    submit(db, scope, 10, card, selectedOptionId="pdf")
    assert next(p for p in packets(db) if p.get("id") == "web/10")["error"]["code"] == -32602
    retry = asyncio.create_task(worker.once())
    retried = await outbound(db, "_device/request", 3)
    assert retried["params"]["args"]["userDecision"]["selectedOptionId"] == "doc"
    answer(db, scope, 11, retried, {"applied": True})
    assert await retry
    assert next(p for p in packets(db) if p.get("id") == "web/8")["result"]["stopReason"] == "end_turn"
    assert len(model.requests) == 3


async def test_status_read_cannot_hide_a_card_and_changed_options_invalidate_the_old_card(db, scope, service):
    worker, model = service
    start = await delegate(db, scope, worker, model)
    callback(db, scope, 4, start, 1, "waiting_input", inputRequest=choice())
    lease = db.claim("reader", 30)
    read = dict(accepted(start), operationId=start["params"]["operationId"], seq=1,
                status="waiting_input", inputRequest={"question": "Which format?"})
    DelegationStore(db).observe(Batch(lease, "reader", [], 1), "session.updated", read, read=True)
    with db.owned(lease) as tx:
        tx.execute("UPDATE agent_delegations SET consumed=version WHERE sid=?", scope.key)
    db.release(lease)
    assert await worker.once()
    [old] = questions(db)
    changed = choice()
    changed["rawOutput"]["options"][0]["label"] = "Other PDF"
    callback(db, scope, 5, start, 2, "waiting_input", inputRequest=changed)
    assert await worker.once()
    _, new = questions(db)
    assert new["rawOutput"]["requestId"] != old["rawOutput"]["requestId"]
    submit(db, scope, 6, old, selectedOptionId="pdf")
    assert any(p.get("id") == "web/6" and "error" in p for p in packets(db))
    assert len(model.requests) == 3


async def test_multiple_choice_requires_support_on_main_client_and_forwards_original_ids(db, scope, service):
    worker, model = service
    start = await delegate(db, scope, worker, model)
    request = choice()
    request["rawOutput"].update(selectionMode="multiple", preview="Report")
    event = dict(accepted(start), operationId=start["params"]["operationId"], seq=1,
                 status="waiting_input", inputRequest=request)
    for n, rich in ((4, False), (5, True)):
        send(db, scope, n, dict(jsonrpc="2.0", method="_device/event", id=f"device/{n}",
                                params=dict(version=1, sessionId=scope.session_id, event=event)),
             source="system", richCards=rich)
    assert next(p for p in packets(db) if p.get("id") == "device/4")["error"]["code"] == -32602
    assert await worker.once()
    [card] = questions(db)
    assert card["rawOutput"]["preview"] == "Report"
    submit(db, scope, 6, card, selectedOptionIds=["pdf", "doc"])
    run = asyncio.create_task(worker.once())
    command = await outbound(db, "_device/request", 2)
    assert command["params"]["args"]["userDecision"]["selectedOptionIds"] == ["pdf", "doc"]
    answer(db, scope, 7, command, {"applied": True})
    assert await run
    assert len(model.requests) == 3


async def test_foreign_payer_cannot_receive_the_original_dispatch_question(db, scope, service):
    worker, model = service
    start = await delegate(db, scope, worker, model)
    event = dict(accepted(start), operationId=start["params"]["operationId"], seq=1,
                 status="waiting_input", inputRequest=choice())
    send(db, scope, 4, dict(jsonrpc="2.0", method="_device/event", id="foreign",
                           params=dict(version=1, sessionId=scope.session_id, event=event)),
         source="system", payer="other")
    assert await worker.once()
    assert not questions(db)
    assert next(p for p in packets(db) if p.get("id") == "foreign")["error"]["code"] == -32602
    callback(db, scope, 5, start, 1, "waiting_input", inputRequest=choice())
    assert await worker.once()
    assert len(questions(db)) == 1
    assert len(model.requests) == 3
