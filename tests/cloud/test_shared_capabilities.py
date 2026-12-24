"""Parity and host boundary checks using the tools actually exposed to the assistant."""
import asyncio
import json

import pytest

from box_agent.cloud.context import AssistantContextBuilder, RunContext
from box_agent.cloud.delegation import SessionExecutor
from box_agent.cloud.profile import PROMPT, assistant_tools
from box_agent.device_delegation import DeviceTool, TOOL_NAMES
from box_agent.schema import FunctionCall, ToolCall
from box_agent.tools.schedule_tool import CreateScheduledTaskTool
from tests.cloud.conftest import directory
from tests.cloud.fake_backend import FakeBackend
from tests.cloud.test_runtime import Model, host


def acceptance(op, turn="t"):
    return {"deviceId": op["params"]["deviceId"], "sessionId": "child", "turnId": turn, "status": "accepted"}


@pytest.mark.asyncio
async def test_same_device_contract_discovery_deadlines_and_distinct_operations(db, batch):
    calls = []

    def handle(op):
        calls.append(op)
        return directory() if op["method"] == "device.list" else acceptance(op, str(len(calls)))

    api = FakeBackend(db, handle)
    executor = SessionExecutor(api, batch)
    tools = {t.name: t for t in assistant_tools(executor)}
    try:
        # Operational syntax belongs to the registered tool, not a second list in the persona.
        assert all(name not in PROMPT for name in tools)
        assert "tool_search" not in tools and "tool_search" not in tools["device_list"].description
        assert TOOL_NAMES["artifact.upload"] not in tools["device_list"].description
        for action, name in TOOL_NAMES.items():
            if action == "artifact.upload":
                assert name not in tools
                continue
            tool = tools[name]
            assert type(tool) is DeviceTool
            assert tool.parameters == DeviceTool(None, action).parameters
            assert tool.description == DeviceTool(None, action, on_demand=False).description
            assert "deviceId" not in json.dumps(tool.parameters) + tool.description
            if action.startswith("session."):
                schema = tool.parameters
                if action == "session.wait":
                    schema = schema["properties"]["targets"]["items"]
                assert "deviceName" in schema["required"]
        start = tools["session_start"]
        assert "title" in start.parameters["required"]
        assert "title" not in tools["session_send"].parameters["properties"]
        assert "Use device_list" in start.description
        assert "authorized workspace" in start.parameters["properties"]["instruction"]["description"]
        assert "device context" in start.parameters["properties"]["deviceName"]["description"]
        assert "its receipt" in tools["session_send"].parameters["properties"]["deviceName"]["description"]
        for name in ("session_start", "session_send"):
            delivery = tools[name].parameters["properties"]["artifactDelivery"]
            assert "explicit request to upload" in delivery["description"]
        assert "earlier work" in tools["session_search"].description
        assert not (await start.invoke(dict(deviceId="managed-01", title="Device task", instruction="test"))).success
        assert not calls
        assert (await tools["device_list"].invoke({})).success
        assert "current device directory" in start.description
        assert set(start.parameters["properties"]["deviceName"]["enum"]) == {"云沙盒", "办公电脑"}
        for fields in ({}, {"title": ""}, {"title": "  "}, {"title": "a\nb"}, {"title": "a" * 33}):
            assert not (await start.invoke(dict(deviceName="云沙盒", instruction="test", **fields))).success
        assert "artifactDelivery" not in start.parameters["properties"]
        assert "artifactDelivery" in tools["session_send"].parameters["properties"]
        assert not (await start.invoke(dict(deviceName="云沙盒", title="Device task", instruction="test", artifactDelivery="cloud"))).success
        assert not (await start.invoke(dict(deviceId="managed-01", title="Device task", instruction="test"))).success
        for invalid in ("  ", "a" * 4097):
            assert not (await start.invoke(dict(deviceName="云沙盒", title="Device task", instruction=invalid))).success
        assert len(calls) == 1
        for device in ("云沙盒", "云沙盒", "办公电脑"):
            result = await start.invoke(dict(deviceName=device, title="Device task", instruction="test"))
            assert result.success, result.error
            assert "operationId" not in result.content
        starts = [c for c in calls if c["method"] == "session.start"]
        assert len({c["operationId"] for c in starts}) == 3
        assert set(executor.devices.operations) == {c["operationId"] for c in starts}
        assert all(29 < c["remaining"] <= 30 for c in starts[:2])
        assert 9 < starts[-1]["remaining"] <= 10
        assert all("target" not in c["params"] for c in calls)
    finally:
        await api.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [("authorization", {"execute": False}), ("capabilities", []),
                                         ("autoStartOnDispatch", False)])
async def test_offline_device_cannot_bypass_grant_or_capability(db, batch, field, value):
    calls = []

    def handle(op):
        calls.append(op["method"])
        result = directory()
        result["devices"][0][field] = value
        return result

    api = FakeBackend(db, handle)
    tools = {t.name: t for t in assistant_tools(SessionExecutor(api, batch))}
    try:
        assert (await tools["device_list"].invoke({})).success
        assert not (await tools["session_start"].invoke(dict(deviceName="云沙盒", title="Device task", instruction="test"))).success
        assert "session.start" not in calls
    finally:
        await api.close()


@pytest.mark.asyncio
async def test_one_session_projection_rejects_foreign_event_and_main_stop_keeps_children(db, batch):
    api = FakeBackend(db, lambda op: {} if op["method"] == "context.get" else acceptance(
        op, "t1" if op["method"] == "session.start" else "t2"))
    ex = SessionExecutor(api, batch)
    try:
        first = await ex.call("session.start", {"deviceId": "d1", "title": "Sales", "instruction": "Make a report"})
        second = await ex.call("session.send", {"deviceId": "d1", "instruction": "by region", "sessionId": "child"})
        assert not ex.store.observe(batch, "session.completed", dict(second, deviceId="other", seq=1))
        assert ex.store.observe(batch, "session.completed", dict(first, seq=1, summary="old"))
        ctx = await AssistantContextBuilder(memory_enabled=False).build(ex)
        task, = ctx.facts["sessions"]
        assert (task["turnId"], task["subject"], task["latestInstruction"]) == ("t2", "Sales", "by region")
        db.finish(batch, "cancelled", {})
        assert ex.store.observe(batch, "session.completed", dict(second, seq=1))
    finally:
        await api.close()


def test_fact_budget_preserves_valid_json_and_pending_work():
    ctx = RunContext(facts={"sessions": [{"sessionId": "child", "summary": "x" * 13000}],
                            "approvals": [{"requestId": "a"}], "unresolved": [{"operationId": "b"}]})
    raw = ctx.facts_block().split("\n", 1)[1]
    data = json.loads(raw)
    assert len(raw) <= 12000 and data["truncated"]
    assert data["approvals"] == ctx.facts["approvals"] and data["unresolved"] == ctx.facts["unresolved"]
    assert data["sessions"] == [{"sessionId": "child"}]


@pytest.mark.asyncio
async def test_registered_upload_capability_restores_delivery_without_authorizing_other_devices(db, batch):
    devices = directory()
    calls = []

    def handle(op):
        calls.append(op["method"])
        return devices

    api = FakeBackend(db, handle)
    executor = SessionExecutor(api, batch)
    tools = {t.name: t for t in assistant_tools(executor)}
    try:
        start = tools["session_start"]
        assert (await tools["device_list"].invoke({})).success
        assert "artifactDelivery" not in start.to_openai_schema()["function"]["parameters"]["properties"]
        devices["devices"][1]["capabilities"].append("artifact.upload")
        assert (await tools["device_list"].invoke({})).success
        assert "artifactDelivery" in start.to_schema()["input_schema"]["properties"]
        assert "artifactDelivery" in start.to_openai_schema()["function"]["parameters"]["properties"]
        assert not (await start.invoke(dict(deviceName="云沙盒", title="Device task", instruction="report", artifactDelivery="cloud"))).success
        assert "session.start" not in calls
    finally:
        await executor.devices.aclose()
        await api.close()


@pytest.mark.asyncio
async def test_plans_apply_shared_frequency_policy_and_only_submit_drafts(db, batch):
    calls = []
    api = FakeBackend(db, lambda op: calls.append(op) or {"draftId": "draft-1"})
    tools = {t.name: t for t in assistant_tools(SessionExecutor(api, batch))}
    try:
        tool = tools["create_scheduled_task"]
        assert type(tool) is CreateScheduledTaskTool
        assert tool.parameters == CreateScheduledTaskTool().parameters
        args = dict(name="周报", prompt="总结", cron_expr="*/5 * * * *")
        assert not (await tool.invoke(args)).success
        assert not (await tools["schedule_update"].invoke(dict(args, scheduleId="s", version="v"))).success
        assert not calls
        result = await tool.invoke(dict(args, cron_expr="0 9 * * 1"))
        assert result.success and "等待用户确认" in result.content
        assert calls[0]["params"]["cron_expr"] == "0 9 * * 1"
        update = dict(args, scheduleId="s", version="v", cron_expr="0 8 * * 1")
        assert (await tools["schedule_update"].invoke(update)).success
        assert (await tools["schedule_cancel"].invoke(dict(scheduleId="s", version="v"))).success
        assert [c["params"]["action"] for c in calls] == ["create", "update", "cancel"]
        assert all(c["method"] == "schedule.draft" for c in calls)
    finally:
        await api.close()


@pytest.mark.asyncio
async def test_core_write_requires_full_model_read_and_consumes_version_once(db, batch):
    calls = []

    def handle(op):
        calls.append(op)
        return {"memory.snapshot": {"enabled": True, "version": "1"},
                "memory.read": {"path": "memory.md", "exists": False, "read_id": "r", "revision": "v1",
                                "content": ""},
                "memory.write": {"applied": True}}.get(op["method"], {})

    def tool(i, name, **args):
        return [ToolCall(id=str(i), type="function", function=FunctionCall(
            name=name, arguments={"path": "memory.md", **args}))]

    api = FakeBackend(db, handle)
    model = Model()
    runtime = host(db, model)
    executor = SessionExecutor(api, batch)
    try:
        content = "<mem>use Chinese</mem>"
        model.responses = [tool(1, "memory_write", content=content), tool(2, "memory_read"),
                           tool(3, "memory_write", content=content), tool(4, "memory_write", content=content), "ok"]
        ctx = await runtime.contexts.build(executor)
        assert (await runtime.run(executor, ctx))[0] == "completed"
        assert [c["method"] for c in calls if c["method"].startswith("memory.")] == [
            "memory.snapshot", "memory.read", "memory.write"]
        mutation = calls[-1]["params"]
        assert (mutation["read_id"], mutation["base_revision"]) == ("r", "v1")
        assert mutation["model_request_id"] and mutation["content_sha256"]
    finally:
        runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.asyncio
async def test_malformed_cancellation_does_not_hide_completion(db, batch):
    from box_agent.cloud.backend import BackendError

    api = FakeBackend(db, lambda op: acceptance(op) if op["method"] == "session.start" else {})
    ex = SessionExecutor(api, batch)
    try:
        receipt = await ex.call("session.start", {"deviceId": "d1", "title": "Report", "instruction": "work"})
        with pytest.raises(BackendError, match="unconfirmed_cancel"):
            await ex.cancel_target(receipt["operationId"])
        assert ex.store.observe(batch, "session.completed", dict(receipt, seq=1))
    finally:
        await api.close()


@pytest.mark.asyncio
async def test_lost_cold_receipt_does_not_reissue_or_block_other_work(db, batch):
    from box_agent.cloud.backend import BackendError
    from box_agent.device_delegation import DeviceDelegations

    calls = []
    cold_sent = asyncio.Event()
    other_sent = asyncio.Event()

    async def serve(op):
        calls.append(op)
        if op["method"] == "session.start":
            if op["params"]["deviceId"] == "managed-01":
                # Lose the receipt only after dispatch, independent of local DB latency.
                cold_sent.set()
                await asyncio.wait_for(other_sent.wait(), 5)
                raise BackendError("lost receipt", uncertain=True)
            await asyncio.wait_for(cold_sent.wait(), 5)
            other_sent.set()
        return directory() if op["method"] == "device.list" else acceptance(op)

    api = FakeBackend(db, serve)
    ex = SessionExecutor(api, batch)
    tools = {t.name: t for t in assistant_tools(ex)}
    try:
        await tools["device_list"].invoke({})
        args = dict(deviceName="云沙盒", title="Device task", instruction="work")
        start = tools["session_start"]
        failed, other = await asyncio.gather(start.invoke(args),
                                            start.invoke(dict(deviceName="办公电脑", title="Device task", instruction="report")))
        assert not failed.success and "DEVICE_DELIVERY_UNKNOWN" in failed.error
        assert other.success and DeviceDelegations.dispatch_deadline() is None
        assert not (await start.invoke(args)).success
        writes = [c for c in calls if c["method"] == "session.start"]
        assert len(writes) == 2
        original = next(c for c in writes if c["params"]["deviceId"] == "managed-01")
        assert api.recoveries == [original["operationId"]]
    finally:
        await api.close()

@pytest.mark.asyncio
async def test_search_binds_only_the_authorized_session_and_preserves_internal_ids(db, batch):
    calls = []

    def respond(op):
        calls.append(op)
        if op["method"] == "session.search":
            return {"sessions": [{"deviceId": "d1", "deviceName": "办公电脑", "sessionId": "child"}]}
        if op["method"] == "device.list":
            return directory()
        assert op["method"] == "session.send"
        return acceptance(op)

    api = FakeBackend(db, respond)
    executor = SessionExecutor(api, batch)
    tools = {tool.name: tool for tool in assistant_tools(executor)}
    try:
        observed = await tools["session_search"].invoke({"query": "sales"})
        assert observed.raw_output["sessions"][0]["deviceId"] == "d1"
        target, = json.loads(observed.content)["sessions"]
        assert target == {"deviceName": "办公电脑", "sessionId": "child"}
        assert not (await tools["session_start"].invoke(dict(deviceName="办公电脑", title="Device task", instruction="new"))).success
        assert not (await tools["session_send"].invoke(dict(target, sessionId="other", instruction="new"))).success
        assert [op["method"] for op in calls] == ["session.search"]
        sent = await tools["session_send"].invoke(dict(target, instruction="revise"))
        assert sent.success and json.loads(sent.content)["deviceName"] == "办公电脑"
        assert "deviceId" not in sent.content
        assert calls[-1]["params"] == {"deviceId": "d1", "sessionId": "child", "instruction": "revise"}
    finally:
        await api.close()


@pytest.mark.asyncio
async def test_rebuilt_context_and_callback_use_the_same_name_for_legacy_session(db, batch, enqueue):
    from box_agent.cloud.application import input_text

    calls = []

    def respond(op):
        calls.append(op)
        if op["method"] == "device.list":
            return directory()
        if op["method"] == "context.get":
            return {"approvals": [{"deviceId": "d1", "sessionId": "child", "requestId": "approval"}]}
        return acceptance(op, "turn-1" if op["method"] == "session.start" else "turn-2")

    api = FakeBackend(db, respond)
    try:
        original = SessionExecutor(api, batch)
        receipt = await original.call("session.start", dict(deviceId="d1", title="Report", instruction="sales"))
        db.finish(batch, "completed", {"text": "accepted"})
        db.release(batch.lease)
        enqueue(text="continue")
        current = SessionExecutor(api, db.start(db.claim("worker-2", 30), 1))
        ctx = await AssistantContextBuilder(memory_enabled=False).build(current)
        session, = ctx.facts["sessions"]
        name = session["deviceName"]
        assert name and "deviceId" not in ctx.render() and "d1" not in name
        tools = {tool.name: tool for tool in assistant_tools(current)}
        text = input_text({"eventId": "event", "type": "session.completed", "payload": receipt}, current)
        assert name in text and "deviceId" not in text
        extra = await tools["session_send"].invoke(dict(deviceName=name, sessionId="child", instruction="revise"))
        assert extra.success and calls[-1]["params"]["deviceId"] == "d1"
        assert json.loads(extra.content)["deviceName"] == name
    finally:
        await api.close()
