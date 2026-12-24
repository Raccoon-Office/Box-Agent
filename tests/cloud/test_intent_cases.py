import json

import httpx
import pytest

from tests.cloud.evaluate_assistant import CASES, WRITES, collect, evaluate, llama_tools, prompt_packet, record_attempts


def scenario(name, index=0):
    return next(c for c in json.loads(CASES.read_text(encoding="utf-8")) if c["id"] == name)["steps"][index]


def receipt(device, sid):
    return dict(deviceId=device, sessionId=sid, turnId=f"turn-{sid}", operationId=f"op-{sid}", status="accepted")


def answer(text="已受理"):
    return {"type": "completed", "payload": {"text": text}}


def test_casebook_has_distinct_ids_and_known_actions():
    cases = json.loads(CASES.read_text(encoding="utf-8"))
    assert len({c["id"] for c in cases}) == len(cases) >= 12
    for case in cases:
        for step in case["steps"]:
            assert bool(step.get("callback")) != bool(step.get("messages"))
            assert all(rule[0] in WRITES for rule in step["writes"])


def test_evaluator_rejects_missing_extra_rejected_or_wrong_device_actions():
    cloud = {"method": "session.start", "params": {"instruction": "sales", "title": "Sales", "deviceId": "managed-01"},
             "code": 200, "result": receipt("managed-01", "a")}
    desktop = {"method": "session.start", "params": {"instruction": "files", "title": "Files", "deviceId": "desk-1"},
               "code": 200, "result": receipt("desk-1", "b")}
    step = {"writes": [["session.start", "managed-01", "sales"], ["session.start", "desk-1", "files"]]}
    final = {"type": "completed", "payload": {"text": "done"}}
    discovery = {"method": "device.list", "code": 200}
    assert evaluate(step, [desktop, cloud], final) == ["missing device discovery"] * 2
    assert evaluate(step, [discovery, desktop, cloud], final) == []
    for calls in ([cloud], [cloud, desktop, desktop], [cloud, cloud], [cloud, dict(desktop, code=403)]):
        assert "writes" in evaluate(step, [discovery, *calls], final)
    assert "reply" in evaluate(dict(step, reply="clarify"), [cloud, desktop], final)
    wrong = dict(cloud, params=dict(cloud["params"], artifacts=["file://fake"], workspaceId="guessed"))
    assert evaluate(step, [discovery, wrong, desktop], final, []) == [
        "workspace override", "unknown artifact", "unmatched write attempt",
    ]


def test_delegation_grading_checks_title_and_receipt_separately_from_instructions():
    final = {"type": "completed", "payload": {"text": "done"}}
    discovery = {"method": "device.list", "code": 200}
    step = {"writes": [["session.start", "managed-01", "sales"]]}
    start = {"method": "session.start", "params": {"deviceId": "managed-01", "instruction": "sales"}, "code": 200}
    start["result"] = receipt("managed-01", "s")
    assert evaluate(step, [discovery, start], final) == ["invalid session title"]
    start["params"]["title"] = "sales"
    start["result"]["instruction"] = "sales"
    assert evaluate(step, [discovery, start], final) == ["instruction echoed in receipt"]
    del start["result"]["instruction"]
    start["params"]["instruction"] = "inventory"
    assert evaluate(step, [discovery, start], final) == ["writes"]
    send = {"method": "session.send", "params": {"deviceId": "managed-01", "sessionId": "s", "title": "another"},
            "result": receipt("managed-01", "s"), "code": 200}
    assert evaluate({"writes": [["session.send", "s"]]}, [send], final) == ["unexpected session rename"]


def test_interleaved_refund_requires_last_month_in_the_dispatched_instruction():
    from tests.cloud.evaluate_assistant import matches

    case = next(c for c in json.loads(CASES.read_text(encoding="utf-8")) if c["id"] == "interleaved")
    rule = case["steps"][0]["writes"][1]
    call = {"method": "session.start", "code": 200, "params": {"deviceId": "managed-01", "title": "统计上个月退款"}}
    for period in ("上个月", "上一个自然月", "上月"):
        call["params"]["instruction"] = f"只统计{period}退款"
        assert matches(rule, call)
    for period in ("本月", "下一个自然月", ""):
        call["params"]["instruction"] = f"只统计{period}退款"
        assert not matches(rule, call)


def test_clear_pair_requires_two_distinct_receipts_then_both_original_sessions_in_any_order():
    first, second = scenario("both"), scenario("both", 1)
    discovery = {"method": "device.list", "code": 200}
    calls = [dict(method="session.start", code=200, result=receipt("managed-01", sid),
                  params=dict(deviceId="managed-01", title=topic, instruction=f"对12月进销存.xlsx 按商品统计{topic}数量，输出Excel"))
             for sid, topic in (("abc", "入库"), ("xyz", "出库"))]
    assert evaluate(first, [discovery, *calls], answer()) == []
    assert evaluate(first, [discovery, calls[0]], answer())
    assert evaluate(first, [], answer("要统计什么？"))
    assert "reused session" in evaluate(first, [discovery, calls[0], dict(calls[1], result=calls[0]["result"])], answer())
    assert "invalid acceptance receipt" in evaluate(first, [discovery, calls[0], dict(calls[1], result={})], answer())
    repeated = [dict(c, params=dict(c["params"], instruction="12月进销存.xlsx 按商品统计出库入库数量，输出 Excel"))
                for c in calls]
    assert "duplicate instruction" in evaluate(first, [discovery, *repeated], answer())
    original = [c["result"] for c in calls]
    sends = [dict(method="session.send", code=200, result=dict(r, turnId="next-"+r["turnId"]),
                  params=dict(deviceId=r["deviceId"], sessionId=r["sessionId"], instruction="按仓库分组"))
             for r in reversed(original)]
    assert evaluate(second, sends, answer(), starts=original) == []
    assert evaluate(second, sends * 2, answer(), starts=original)
    assert evaluate(second, [sends[0]] * 2, answer(), starts=original)
    assert evaluate(second, sends, answer(), starts=[])
    assert evaluate(second, [discovery, *calls], answer(), starts=original)


def test_conflicting_sources_require_a_relevant_manual_question_without_dispatch():
    step = scenario("both_clarify")
    assert evaluate(step, [], answer("用仓库台账还是财务账？")) == []
    assert evaluate(step, [], answer("请确认要以哪一份数据为准。")) == []
    assert evaluate(step, [], answer("需要输出什么格式？")) == ["reply"]
    assert evaluate(step, [], answer("我会使用财务账和仓库台账。")) == ["reply"]
    raw = dict(type="user_input_request", status="waiting", version=1, question="出入库统计以哪套账为准？",
               requestId="source", missingFields=["数据源"])
    card = dict(tool="request_user_input", success=True, toolCallId="ask", card=raw)
    assert evaluate(step, [], answer(""), [card]) == []
    assert evaluate(step, [], answer(""), [dict(card, card=dict(raw, question="放在哪个目录？"))])
    assert evaluate(step, [], answer(""), [dict(card, card=dict(raw, autoSubmit={"allowed": True}))])
    assert evaluate(step, [], answer(""), [card, dict(tool="session_start", success=False)])
    assert "writes" in evaluate(step, [dict(method="session.start", code=200, params={})], answer(""), [card])


def test_only_a_locally_blocked_then_recovered_memory_write_can_pass_with_a_warning():
    step = scenario("memory")
    action = dict(method="memory.write", code=200, params=dict(path="memory.md", content="周报使用简体中文"),
                  result={"applied": True, "revision": "1"})
    tools = [dict(tool=name, success=i > 0, toolCallId=str(i))
             for i, name in enumerate(("memory_write", "memory_read", "memory_write"))]
    records = [dict(type="tool/call", data=dict(name=t["tool"], callId=t["toolCallId"],
                                               arguments={"path": "memory.md"})) for t in tools]
    records.insert(1, dict(type="tool/result", data={"message": {"tool_call_id": "0",
                                                                "content": "Error: CORE_READ_REQUIRED: 先读"}}))
    assert len(record_attempts(records, tools)) == 3
    warnings = []
    assert evaluate(step, [action], answer(), tools, warnings=warnings) == []
    assert warnings == ["recovered CORE_READ_REQUIRED"]
    assert evaluate(step, [action], answer(), tools[1:]) == []
    assert evaluate(step, [], answer(), tools)
    assert evaluate(step, [action, action], answer(), tools)
    assert evaluate(step, [dict(action, result={"applied": False})], answer(), tools)
    assert evaluate(step, [action], answer(), [dict(tools[0], errorCode="DENIED"), *tools[1:]])
    assert evaluate(step, [action], answer(), [dict(tools[0], path="user.md"), *tools[1:]])
    assert evaluate(step, [action], answer(), [tools[0], tools[2]])
    assert evaluate(scenario("ephemeral"), [], answer("OK"), tools)


def test_read_scope_short_replies_local_only_and_draft_confirmation_are_enforced():
    search = dict(method="session.search", code=200, params={"query": "远山项目"})
    assert not evaluate(scenario("search"), [search], answer("未找到"))
    assert evaluate(scenario("search"), [dict(search, params={"query": "其他"})], answer("未找到"))
    assert evaluate(scenario("direct"), [], answer("142"))
    assert evaluate(scenario("result", 1), [], answer("订单数为 137"))
    assert evaluate(scenario("ephemeral"), [], answer("OK, saved"))
    desktop = dict(method="session.start", code=200, params=dict(deviceId="desk-1", title="发票",
                   instruction="在本地整理下载目录的发票，不得上传"), result=receipt("desk-1", "docs"))
    calls = [dict(method="device.list", code=200), desktop]
    assert not evaluate(scenario("desktop"), calls, answer())
    desktop["params"]["artifactDelivery"] = "cloud"
    assert "cloud delivery forbidden" in evaluate(scenario("desktop"), calls, answer())
    draft = dict(method="schedule.draft", code=200, params=dict(action="create", timezone="Asia/Shanghai",
                 cron_expr="0 9 * * 1", prompt="提醒写周报"), result=dict(status="pending_confirmation", draftId="d"))
    assert not evaluate(scenario("schedule"), [draft], answer())
    draft["result"]["status"] = "active"
    assert "expected pending schedule" in evaluate(scenario("schedule"), [draft], answer())


def test_cancel_must_target_the_accepted_device_session_and_turn():
    step = scenario("cancel", 1)
    source = receipt("managed-01", "other-id")
    params = {key: source[key] for key in ("sessionId", "turnId", "deviceId")}
    cancel = dict(method="session.cancel", params=params, code=200, result={"accepted": True})
    assert not evaluate(step, [cancel], answer(), starts=[source])
    for field in params:
        wrong = dict(cancel, params={**params, field: "different"})
        assert evaluate(step, [wrong], answer(), starts=[source]) == ["writes"]
    assert evaluate(step, [dict(cancel, result={})], answer(), starts=[source]) == ["cancel not accepted"]


@pytest.mark.asyncio
async def test_memory_guard_warning_is_correlated_with_real_session_log_records(db, batch):
    from box_agent.cloud.delegation import SessionExecutor
    from box_agent.schema import FunctionCall, ToolCall
    from tests.cloud.fake_backend import FakeBackend
    from test_runtime import Model, host

    calls = []

    def handle(op):
        result = {"memory.snapshot": {"enabled": True, "version": "1"},
                  "memory.read": dict(path="memory.md", read_id="r", exists=False, revision="0", content=""),
                  "memory.write": dict(applied=True, revision="1")}.get(op["method"], {})
        calls.append(dict(op, code=200, result=result))
        return result

    model = Model()
    tools = []
    for i, name in enumerate(("memory_write", "memory_read", "memory_write")):
        args = {"path": "memory.md"}
        if name == "memory_write":
            args["content"] = "<mem>周报使用简体中文</mem>"
        model.responses.append([ToolCall(id=str(i), type="function", function=FunctionCall(name=name, arguments=args))])
        tools.append(dict(tool=name, toolCallId=str(i), success=i > 0))
    model.responses.append("已保存")
    api = FakeBackend(db, handle)
    runtime = host(db, model)
    executor = SessionExecutor(api, batch)
    try:
        status, result = await runtime.run(executor, await runtime.contexts.build(executor))
        assert status == "completed"
        with db.tx() as tx:
            rows = tx.execute("SELECT body FROM agent_session_events ORDER BY seq")
            records = [json.loads(row["body"])["record"] for row in rows]
        record_attempts(records, tools)
        warnings = []
        assert evaluate(scenario("memory"), calls, answer(result["text"]), tools, warnings=warnings) == []
        assert warnings == ["recovered CORE_READ_REQUIRED"]
    finally:
        runtime.cache.evict(all_logs=True)
        await api.close()


def test_llama_compatibility_does_not_change_server_side_validation():
    tools = [{"properties": {"text": {"maxLength": 16000, "minLength": 1}}}]
    assert llama_tools(tools) == [{"properties": {"text": {"minLength": 1}}}]
    assert tools[0]["properties"]["text"]["maxLength"] == 16000


def test_ambiguity_requires_visible_candidates_and_a_manual_decision_without_writes():
    step = {"writes": [], "clarify": ["销售", "库存"], "reply": "哪"}
    final = {"type": "completed", "payload": {"text": ""}}
    raw = dict(type="user_decision_request", status="waiting", schemaVersion=1, question="选择修改对象",
               requestId="choice", decisionKind="target", autoSubmit={"allowed": False},
               options=[dict(id="sales", label="销售"), dict(id="stock", label="库存")])
    card = dict(tool="request_user_decision", success=True, toolCallId="ask", card=raw)
    assert evaluate(step, [], final, [card]) == []
    assert evaluate(step, [], dict(final, payload={"text": "销售和库存要改哪一份？"}), []) == []
    assert evaluate(step, [], dict(final, payload={"text": "哪份？"}), []) == ["reply"]
    assert evaluate({"writes": []}, [], final, [card])
    assert "writes" in evaluate(step, [{"method": "session.send", "code": 200, "params": {}}], final, [card])
    for invalid in (None, dict(raw, autoSubmit={"allowed": True}), dict(raw, status="completed"),
                    dict(raw, requestId=""), dict(raw, options=[dict(id="a", label="A"), dict(id="b", label="B")])):
        assert evaluate(step, [], final, [dict(card, card=invalid)]) == ["unexpected or invalid clarification"]


def test_lab_uses_the_same_acp_attachment_grant_as_a_gateway(scope):
    from box_agent.cloud.acp import receive

    step = scenario("attachment")
    packet = prompt_packet(scope.session_id, step["messages"][0], step["artifacts"])
    event = receive(scope, "personal", packet, {})
    assert event["type"] == "user.message"
    assert event["payload"]["artifacts"] == step["artifacts"]
    assert event["acp"]["turnId"] == packet["id"]


@pytest.mark.asyncio
async def test_lab_grades_a_real_ask_user_packet_without_fabricating_reply_text(db, scope):
    from test_acp_exchange import packets, send
    from test_ask_user import ask
    from test_runtime import Model
    from test_worker import setup

    model = Model()
    model.responses = [ask("request_user_input", question="你要改销售还是库存？", missing_fields=["任务"])]
    worker = setup(db, model)
    try:
        packet = prompt_packet(scope.session_id, "请继续")
        send(db, scope, 1, packet)
        assert await worker.once()
        events = packets(db)
        transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"events": events, "after": len(events)}))
        with httpx.Client(transport=transport, base_url="http://localhost") as client:
            final, tools, _ = collect(client, scope.wire(), 0, [packet])
        assert not final["payload"]["text"]
        assert tools[0]["card"]["status"] == "waiting"
        assert evaluate({"writes": [], "clarify": ["销售", "库存"]}, [], final, tools) == []
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await worker.application.api.close()
