"""With BOX_CLOUD_TEST_MONGO_URI set, run pytest -s tests/cloud/test_mock_client.py."""
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from box_agent.cloud.contracts import encode
from mock_client import MockClient, local_client
from test_mongo_log import store as store


def test_mock_peer_only_confirms_known_writes_in_the_same_scope(db, scope):
    client = MockClient(db, MagicMock())

    def lookup(target, operation):
        reply = client._support(dict(method="operation.get", scope=target.wire(),
                                     operationId="lookup", params=dict(operationId=operation)))
        return json.loads(reply)["result"]

    assert lookup(scope, "extract") == {"state": "unknown"}
    client._support(dict(method="memory.extract", scope=scope.wire(), operationId="extract", params={}))
    assert lookup(scope, "extract") == {"state": "recorded", "result": {}}
    assert lookup(scope, "other") == {"state": "unknown"}
    assert lookup(replace(scope, tenant_id="other"), "extract") == {"state": "unknown"}


async def _chat(client, scope):
    peer = replace(scope, tenant_id="peer")
    await client.prompt(scope, "hello", "项目代号是 Blue-Finch", "已记下项目代号。")
    await client.prompt(peer, "hold-ack", "另一租户的 Red-Panda", "另一个会话。")
    other = encode(client.requests[-1])
    assert "Red-Panda" in other and "Blue-Finch" not in other and "private-peer" in other
    await client.prompt(scope, "follow-up", "刚才的代号是什么？", "Blue-Finch")
    current = encode(client.requests[-1])
    assert current.count("Blue-Finch") == 1 and "Red-Panda" not in current
    assert "private-peer" not in current and "private-" + scope.tenant_id in current
    assert client.lost
    print("Chat verified scoped history and memory, follow-up and a delayed receipt")


async def _approval(client, scope, child):
    expiry = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    approval = dict(approvalRequestId="export", title="导出报告", expiresAt=expiry,
                    options=[dict(optionId="once", kind="allow_once", name="允许一次")])
    event = dict(child, status="waiting_approval", seq=1, approval=approval)
    params = dict(version=1, sessionId=scope.session_id, event=event)
    callback = await client.request(scope, "approve", "_device/event", params, source="system")
    assert callback["result"]["recorded"]
    await client.until(lambda: any(p.get("method") == "session/request_permission" for _, p in client.outputs))
    route, card = client.outputs[-1]
    assert not {"notification", "operationId", "seq", "triggerEventId"}.intersection(route)
    assert card["params"]["options"] == approval["options"]
    decision = {"outcome": "selected", "optionId": "once"}
    answer = dict(id=card["id"], result={"outcome": decision})
    await client.send(scope, "allow", answer, source="system")
    await client.send(scope, "allow-retry", answer, source="system")
    await client.until(lambda: any(p["operation"] == "permission.apply_decision" for p, _ in client.devices))
    applied, = [p for p, _ in client.devices if p["operation"] == "permission.apply_decision"]
    assert applied["operationId"] == "export" and applied["args"]["outcome"] == decision
    assert all(applied["args"][k] == child[k] for k in ("sessionId", "turnId"))


async def _cancel(client, scope, stop, target):
    cancel = dict(method="session/cancel", params=dict(sessionId=scope.session_id, operationId=stop["operationId"]))
    await client.send(scope, "wrong-turn", cancel, turnId="aside")
    await client.prompt(scope, "barrier", "继续", "好的。")
    assert not any(p["operation"] == "session.cancel" for p, _ in client.devices)
    start = len(client.outputs)
    client.offline_once = target["deviceId"]
    await client.send(scope, "stop", cancel, turnId="dispatch")
    await client.until(lambda: any(p["operation"] == "session.cancel" for p, _ in client.devices))
    probes = [route for route, packet in client.outputs[start:]
              if packet.get("method") == "_device/request" and packet["params"]["operation"] == "list"]
    assert len(probes) == 2 and probes[0]["ownerEpoch"] < probes[1]["ownerEpoch"]
    await client.send(scope, "duplicate-stop", cancel, turnId="dispatch")


async def _delegate(client, scope):
    created = await client.request(scope, "new", "session/new", {
        "cwd": "/", "mcpServers": [], "_meta": {"agentKind": "assistant", "device": {"version": 1, "stateUpdates": 1}}
    })
    assert created["result"]["sessionId"] == scope.session_id
    starts = [("session_start", dict(deviceName="办公电脑", title="销售分析", instruction="汇总销售额")),
              ("session_start", dict(deviceName="云沙盒", title="库存分析", instruction="汇总库存"))]
    updates = await client.prompt(scope, "dispatch", "分别汇总销售额和库存",
                                  [("device_list", {})], starts, "两项任务已提交。")
    children = {p["deviceId"]: (p, result) for p, result in client.devices if p["operation"] == "session.start"}
    assert set(children) == {"d1", "managed-01"}
    operations = {p["operationId"] for p, _ in children.values()}
    assert len(operations) == 2 and client.repeat in operations and client.repeat in client.reused
    assert sum(p["operation"] == "session.start" for p, _ in client.devices) == 2
    assert all(p["parentTurnId"] == "dispatch" for p, _ in children.values())
    receipts = [u["rawOutput"] for u in updates if u.get("rawOutput", {}).get("status") == "accepted"]
    assert {r["operationId"] for r in receipts} == operations
    for route, packet in client.outputs:
        if packet.get("method") == "_device/request" and packet["params"]["operationId"] in operations:
            assert not await client.bus.check_authority(scope, route["runId"], route["ownerEpoch"],
                                                        packet["params"]["operationId"])
    p, result = children["d1"]
    task = dict(deviceName="办公电脑", sessionId=result["sessionId"], turnId=result["turnId"])
    await client.prompt(scope, "pause", "暂停销售分析", [("session_pause", task)], "已暂停。")
    await client.prompt(scope, "resume", "恢复销售分析", [("session_resume", task)], "已恢复。")
    controls = [req for req, _ in client.devices if req["operation"] in ("session.pause", "session.resume")]
    assert [req["operation"] for req in controls] == ["session.pause", "session.resume"]
    assert all(req["args"]["parentOperationId"] == p["operationId"] for req in controls)
    await client.prompt(scope, "aside", "先聊别的", "好的。")
    stop, target = children["managed-01"]
    await _cancel(client, scope, stop, target)
    await _approval(client, scope, dict(result, operationId=p["operationId"]))
    artifact = dict(deviceId="d1", artifactId="report-1", name="sales.pdf")
    event = dict(result, operationId=p["operationId"], status="succeeded", seq=2, summary="销售合计42万元",
                 result={"artifactRefs": [artifact]})
    params = dict(version=1, sessionId=scope.session_id, event=event)
    start = len(client.outputs)
    client.script.append("销售合计42万元。")
    callback = await client.request(scope, "done", "_device/event", params, source="system")
    assert callback["result"]["recorded"]
    await client.background(scope, start, "销售合计42万元。")
    route = client.outputs[-1][0]
    assert route["operationId"] == p["operationId"] and route["seq"] == 2
    assert "notification" not in route and "triggerEventId" not in route
    assert "销售合计42万元" in encode(client.requests[-1])
    duplicate = await client.request(scope, "done-again", "_device/event", params, source="system")
    assert duplicate["result"]["recorded"]
    preview = [("artifact_get", dict(task, artifactId="report-1", action="preview"))]
    updates = await client.prompt(scope, "preview", "预览销售报告", preview, "可以预览了。")
    redemption, = [op["params"] for op in client.support if op["method"] == "artifact.get"]
    assert redemption["parentOperationId"] == p["operationId"] and redemption["artifactId"] == "report-1"
    reference, = [u["rawOutput"] for u in updates if "rawOutput" in u]
    assert set(reference) == {"name", "action", "reference", "expiresAt"}
    assert reference["reference"] == "opaque-ref-1" and reference["name"] == "sales.pdf"
    follow = dict(deviceName="办公电脑", sessionId=result["sessionId"], instruction="按省份拆分")
    await client.prompt(scope, "continue", "把销售额按省份拆分", [("session_send", follow)], "已追加。")
    followup, = [r for req, r in client.devices if req["operation"] == "session.send"]
    assert followup["sessionId"] == result["sessionId"] and followup["turnId"] != result["turnId"]
    stops = [p for p, _ in client.devices if p["operation"] == "session.cancel"]
    assert len(stops) == 1 and stops[0]["deviceId"] == target["deviceId"]
    assert all(stops[0]["args"][key] == target[key] for key in ("sessionId", "turnId"))
    print("Devices verified two starts, replay deduplication, stale authority denial, checkpoint resume, "
          "offline stop retry, approval, duplicate completion, artifact preview and follow-up")


async def _same_device(client, scope):
    before = len(client.devices)
    tasks = [("session_start", dict(deviceName="办公电脑", title=title, instruction=instruction))
             for title, instruction in (("采购汇总", "汇总采购额"), ("合同统计", "统计合同数"))]
    await client.prompt(scope, "siblings", "在办公电脑分开统计采购额和合同数",
                        [("device_list", {})], tasks, "已安排两个独立任务。")
    children = [dict(r, operationId=p["operationId"]) for p, r in client.devices[before:]
                if p["operation"] == "session.start"]
    assert len(children) == 2 and all(child["deviceId"] == "d1" for child in children)
    for key in ("operationId", "sessionId", "turnId"):
        assert children[0][key] != children[1][key]
    # A terminal event arrives first on both child streams. Fill their gaps in reverse order.
    for i, child in enumerate(children):
        event = dict(child, status="succeeded", seq=2, summary=f"outcome-{i}")
        reply = await client.request(scope, f"early-{i}", "_device/event",
                                     dict(version=1, sessionId=scope.session_id, event=event), source="system")
        assert reply["result"]["nextSeq"] == 1
    for i in (1, 0):
        start = len(client.outputs)
        event = dict(children[i], status="running", seq=1)
        client.script.append(f"结果 {i}")
        reply = await client.request(scope, f"gap-{i}", "_device/event",
                                     dict(version=1, sessionId=scope.session_id, event=event), source="system")
        assert reply["result"]["recorded"] and reply["result"]["throughSeq"] == 2
        await client.background(scope, start, f"结果 {i}")
        route = client.outputs[-1][0]
        assert route["operationId"] == children[i]["operationId"] and route["seq"] == 2
        assert "notification" not in route and "triggerEventId" not in route
        assert f"outcome-{i}" in encode(client.requests[-1])
    print("Same-device tasks kept distinct bindings and recovered both out-of-order completions")


async def _decision(client, scope):
    options = [{"id": "pdf", "label": "PDF"}, {"id": "doc", "label": "Word"}]
    ask = [("request_user_decision", dict(question="选择交付格式", decision_kind="delivery_format", options=options))]
    updates = await client.prompt(scope, "question", "输出报告", ask)
    card, = [u for u in updates if u.get("rawOutput", {}).get("status") == "waiting"]
    raw = card["rawOutput"]
    decision = dict(requestId=raw["requestId"], decisionKind=raw["decisionKind"], toolCallId=card["toolCallId"],
                    trigger="user", selectedOptionId="pdf")
    await client.restart()
    resumed = await client.request(scope, "reconnect", "session/resume", {"sessionId": scope.session_id})
    assert resumed["result"] == {}
    await client.prompt(scope, "invalid-choice", "无效答案", decision=dict(decision, selectedOptionId="unknown"),
                        invalid=True)
    await client.prompt(scope, "valid-choice", "确认选择", "将使用 PDF。", decision=decision)
    last = encode(client.requests[-1])
    assert "HOST_USER_DECISION_RESPONSE" in last and "PDF" in last
    await client.prompt(scope, "stale-choice", "重复选择", decision=decision, invalid=True)
    print("Decision survived restart, rejected unknown and stale choices, and accepted one valid answer")


async def _memory_and_timer(client, scope):
    read = [("memory_read", {"path": "memory.md"})]
    write = [("memory_write", {"path": "memory.md", "content": "<mem>use Chinese</mem>"})]
    await client.prompt(scope, "remember", "记住我想用中文", read, write, "已保存。")
    mutation, = [op["params"] for op in client.support if op["method"] == "memory.write"]
    assert (mutation["read_id"], mutation["base_revision"]) == ("read-1", "rev-1")
    assert mutation["model_request_id"] and mutation["content_sha256"]
    draft = [("create_scheduled_task", dict(name="周报", prompt="总结", cron_expr="0 9 * * 1"))]
    updates = await client.prompt(scope, "plan", "每周一上午九点总结", draft, "请确认周报草稿。")
    receipt, = [u["rawOutput"] for u in updates if "rawOutput" in u]
    assert receipt["draftId"] == "draft-weekly" and receipt["draft"]["cron_expr"] == "0 9 * * 1"
    assert "use Chinese" in encode(client.requests[-1])
    start = len(client.outputs)
    client.script.append("定时任务提醒。")
    now = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(seconds=5)
    tick = dict(scheduleId="daily", scheduledAt=now.isoformat(), version="v1", triggerId="trigger-1",
                expiresAt=(now + timedelta(minutes=5)).isoformat(), timezone="Asia/Shanghai")
    client.schedules[scope.key] = [dict(tick, executionMode="assistant", status="active", confirmed=True)]
    local = now.astimezone(timezone(timedelta(hours=8)))
    for eid, stamp in (("tick", now), ("tick-retry", local)):
        event = dict(method="_session/event", params=dict(sessionId=scope.session_id, type="timer.triggered",
                     payload=dict(tick, scheduledAt=stamp.isoformat())))
        await client.send(scope, eid, event, source="system")
    await client.background(scope, start, "定时任务提醒。")
    route = client.outputs[-1][0]
    assert route["triggerEventId"] == "tick"
    assert not {"notification", "operationId", "seq", "scheduleId", "triggerId"}.intersection(route)
    assert [op["params"] for op in client.support if op["method"] == "context.get" and op["params"]] == [
        {"triggerEventId": "tick"}]
    await client.prompt(scope, "after", "继续讨论", "可以。")
    print("Memory write carried the read revision, schedule created a draft and two deliveries fired once")


@pytest.mark.asyncio
async def test_mock_client_acceptance(tmp_path, scope, store):
    async with local_client(tmp_path, store) as client:
        await _chat(client, scope)
        await _delegate(client, replace(scope, session_id="delegated"))
        await _same_device(client, replace(scope, session_id="delegated"))
        await _decision(client, scope)
        await _memory_and_timer(client, scope)
        await client.until(lambda: client.recovered, timeout=45)
        with client.db.tx() as tx:
            assert not tx.one("SELECT 1 FROM agent_session_events")
            assert not tx.one("SELECT 1 FROM agent_runs WHERE state IN ('active','blocked','suspended')")
            assert not tx.one("SELECT 1 FROM agent_log_quarantine")
            assert tx.one("SELECT count(*) AS n FROM agent_output_progress")["n"] == 3
            rows = tx.execute("SELECT sid,COUNT(*) AS n,MAX(seq) AS last FROM mock_outputs GROUP BY sid").fetchall()
            assert len(rows) == 3
            for row in rows:
                assert row["n"] == row["last"]
                assert store._heads.find_one({"_id": row["sid"]})["size"] > 0
                assert int(await client.bus.redis.hget(client.bus.root(0) + ":confirmed", row["sid"])) == row["last"]
        assert not await client.bus.redis.xlen(client.bus.root(0) + ":rejected")
        print(f"Delivery verified {len(client.outputs)} unique ACP outputs, recovered missing final ACK, "
              f"{len(client.requests)} model calls, 3 isolated Mongo histories")
