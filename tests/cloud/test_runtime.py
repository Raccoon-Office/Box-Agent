import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from box_agent.cloud.backend import BackendError
from box_agent.cloud.context import AssistantContextBuilder
from box_agent.cloud.delegation import SessionExecutor
from box_agent.cloud.runtime import AgentRuntime, cloud_config
from box_agent.cloud.application import AssistantApplication, AssistantProfile
from cloud_db import LocalWorker as Worker
from box_agent.config import LLMConfig
from box_agent.schema import FunctionCall, StreamEvent, ToolCall
from tests.cloud.conftest import directory
from tests.cloud.fake_backend import FakeBackend
from test_acp_exchange import packets, send


def discover():
    return [ToolCall(id="discover", type="function", function=FunctionCall(name="device_list", arguments={}))]


class Model:
    model = "test-model"
    max_output_tokens = 2048

    def __init__(self):
        self.requests = []
        self.responses = []

    async def generate_stream(self, *, messages, tools=None, **kw):
        self.requests.append(([m.model_copy(deep=True) for m in messages], tools))
        response = self.responses.pop(0) if self.responses else "hello back"
        if isinstance(response, str):
            yield StreamEvent(type="text", delta=response)
            yield StreamEvent(type="finish", finish_reason="stop")
        else:
            yield StreamEvent(type="finish", finish_reason="tool_calls", tool_calls=response)


def backend_for(db, calls):
    def callback(op):
        calls.append(op)
        return {"enabled": True, "version": "1", "instructions": "private-memory-marker",
                  "index": []} if op["method"] == "memory.snapshot" else (
            directory() if op["method"] == "device.list" else {"time": "runtime-time", "devices": ["private-device-marker"]})

    return FakeBackend(db, callback)


def host(db, model):
    return AgentRuntime(db, model, cloud_config(LLMConfig()), AssistantProfile(AssistantContextBuilder()))


@pytest.mark.asyncio
async def test_chat_uses_authorized_snapshot_and_settles_without_a_memory_write(db, scope):
    calls = []
    api = backend_for(db, calls)
    model = Model()
    app = AssistantApplication(api, host(db, model))
    worker = Worker(app)
    try:
        for n in (1, 2):
            send(db, scope, n)
            assert await worker.once()
            assert not await worker.once()
        assert [op["method"] for op in calls] == ["context.get", "memory.snapshot"] * 2
        assert calls[-1]["params"] == {"ifVersion": "1"}
        assert len(model.requests) == 2
        assert all("private-memory-marker" in str(request[0][0]) for request in model.requests)
        assert [p["id"] for p in packets(db) if "result" in p] == ["web/1", "web/2"]
        with db.tx() as tx:
            assert not tx.one("SELECT 1 FROM agent_operations")
            assert not tx.one("SELECT 1 FROM agent_sessions WHERE ready IS NOT NULL")
    finally:
        app.runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.asyncio
async def test_warm_chat_checks_control_and_model_authority_without_duplicate_lease_reads(db, scope, monkeypatch):
    from test_models import config

    send(db, scope, 1)
    batch = db.start(db.claim("worker", 60), 1)
    model = Model()
    model.aclose = AsyncMock()
    monkeypatch.setattr("box_agent.cloud.models.model_client", lambda *args, **kw: model)
    calls = []

    def respond(op):
        calls.append(op["method"])
        if op["method"] == "model.authorize":
            return {"accessToken": "test-token", "orgCode": None}
        return {"enabled": True}

    api = FakeBackend(db, respond)
    runtime = AgentRuntime(db, None, cloud_config(config()), AssistantProfile(AssistantContextBuilder()))
    try:
        runtime.cache.release(*await runtime.cache.borrow(batch))
        read, controls = db.controls, []

        def check(current):
            controls.append(current.run_id)
            return read(current)

        monkeypatch.setattr(db, "controls", check)
        monkeypatch.setattr(db, "check", lambda *_: pytest.fail("unexpected standalone lease read"))
        assert (await runtime.run(SessionExecutor(api, batch)))[0] == "completed"
        assert calls == ["context.get", "memory.snapshot", "model.authorize"]
        assert len(model.requests) == 1
        assert controls == [batch.run_id] * 4
    finally:
        runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.asyncio
async def test_runtime_reopens_with_continuous_history_and_no_persisted_snapshot(db, batch, enqueue):
    calls = []
    api = backend_for(db, calls)
    model = Model()
    runtime = host(db, model)
    executor = SessionExecutor(api, batch)
    try:
        context = await runtime.contexts.build(executor)
        status, result = await runtime.run(executor, context)
        assert status == "completed" and result["text"] == "hello back"
        db.finish(batch, status, result)
        db.release(batch.lease)
        runtime.cache.evict(all_logs=True)
        enqueue(text="revise it")
        second = db.start(db.claim("b", 30), 5)
        executor = SessionExecutor(api, second)
        status, result = await runtime.run(executor, await runtime.contexts.build(executor))
        assert status == "completed"
        messages = model.requests[-1][0]
        inputs = [m.content for m in messages]
        assert "hello" in inputs and "hello back" in inputs and "revise it" in inputs
        facts = next(i for i, text in enumerate(inputs) if "runtime-time" in (text or ""))
        assert inputs.index("hello back") < facts < inputs.index("revise it")
        assert "private-memory-marker" in inputs[0]
        assert "private-device-marker" not in str(inputs)
        with db.tx() as tx:
            saved = str([r["body"] for r in tx.execute("SELECT body FROM agent_session_events")])
        assert "private-device-marker" not in saved and "private-memory-marker" not in saved
    finally:
        runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.asyncio
async def test_real_agent_tool_loop_with_only_assistant_capabilities(db, batch):
    model, calls = Model(), []
    api = backend_for(db, calls)
    runtime = host(db, model)
    executor = SessionExecutor(api, batch)
    model.responses = [[ToolCall(id="call1", type="function",
                                 function=FunctionCall(name="device_list", arguments={}))], "listed"]
    try:
        status, result = await runtime.run(executor, await runtime.contexts.build(executor))
        assert status == "completed" and result["text"] == "listed"
        assert "device.list" in [c["method"] for c in calls]
        assert len(model.requests) == 2
        assert "private-memory-marker" in model.requests[1][0][0].content
        before = {t.name for t in model.requests[0][1]}
        assert "session_start" not in before and "device_list" in before and "session_send" in before
        after = next(t for t in model.requests[1][1] if t.name == "session_start")
        assert "current device directory" in after.description
        assert "artifactDelivery" not in after.parameters["properties"]
        assert "bash" not in str(model.requests[0][1])
        assert "tool.end" in [e["event"]["type"] for e in db.unsent(100)]
    finally:
        runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.asyncio
async def test_five_inputs_drive_three_sessions_and_a_followup_uses_send(db, enqueue):
    calls = []

    def respond(op):
        calls.append(op)
        params = op["params"]
        result = directory() if op["method"] == "device.list" else {}
        if op["method"] in ("session.start", "session.send"):
            result = dict(sessionId=params.get("sessionId", "s" + str(len(calls))),
                          turnId="t" + str(len(calls)), deviceId=params["deviceId"], status="accepted",
                          instruction=params["instruction"])  # legacy bridge echoes the dispatch
        return result

    def tool(index, instruction, **kwargs):
        args = dict(instruction=instruction, **kwargs)
        name = "session_send" if "sessionId" in args else "session_start"
        if name == "session_start":
            args["title"] = f"Task {index}"
        return ToolCall(id=f"c{index}", type="function", function=FunctionCall(name=name, arguments=args))

    api = FakeBackend(db, respond)
    model = Model()
    worker = Worker(AssistantApplication(api, host(db, model)))
    for text in ["analyse sales", "include totals", "sort local files", "research exchange rates", "use USD"]:
        enqueue(text=text)
    cloud, desktop = "managed-01", "d1"
    model.responses = [discover(), [tool(1, "analyse sales and totals", deviceName="云沙盒"),
                        tool(2, "sort files", deviceName="办公电脑"),
                        tool(3, "research rates in USD", deviceName="云沙盒")], "delegated"]
    try:
        assert await worker.once()
        starts = [op for op in calls if op["method"] == "session.start"]
        assert len(starts) == 3 and len({op["runId"] for op in starts}) == 1
        assert [op["params"]["deviceId"] for op in starts] == [cloud, desktop, cloud]
        with db.tx() as tx:
            first = tx.one("SELECT body FROM agent_delegations WHERE operation=?", starts[0]["operationId"])
        child = json.loads(first["body"])
        enqueue(text="change sales to quarterly")
        model.responses = [[tool(4, "aggregate by quarter", sessionId=child["sessionId"], deviceName="云沙盒")], "updated"]
        assert await worker.once()
        assert len([op for op in calls if op["method"] == "session.start"]) == 3
        sends = [op for op in calls if op["method"] == "session.send"]
        assert len(sends) == 1 and sends[0]["params"]["sessionId"] == child["sessionId"]
        assert any(child["sessionId"] in (msg.content or "") for msg in model.requests[-1][0])
        assert "title" not in sends[0]["params"]
        enqueue(text="status?")
        model.responses = ["accepted"]
        worker.runtime.cache.evict(all_logs=True)
        assert await worker.once()
        messages = model.requests[-1][0]
        snapshot = next(m.content for m in messages if m.content.startswith("Current runtime facts"))
        facts = json.loads(snapshot.split("\n", 1)[1])
        assert {s["subject"] for s in facts["sessions"]} == {"Task 1", "Task 2", "Task 3"}
        assert "latestInstruction" not in snapshot and "receipts" not in facts
        # Compaction may drop the call, leave only a receipt or retain an earlier version.
        from box_agent.cloud.context import RunContext
        latest = next(s for s in facts["sessions"] if s["sessionId"] == child["sessionId"])
        context = RunContext(facts={"sessions": [dict(latest, latestInstruction="aggregate by quarter")]})
        assert "latestInstruction" not in context.facts_block(messages)
        assert "aggregate by quarter" in context.facts_block([m for m in messages if m.role != "assistant"])
        assert "aggregate by quarter" in context.facts_block([m for m in messages if m.role != "tool"])
        assert not any("instruction" in m.content for m in messages if m.role == "tool")
        with db.tx() as tx:
            for row in tx.execute("SELECT body FROM agent_delegations"):
                assert "instruction" not in json.loads(row["body"])["progress"]
            for row in tx.execute("SELECT result FROM agent_operations WHERE method IN ('session.start','session.send')"):
                assert "instruction" not in json.loads(row["result"])
            for row in tx.execute("SELECT body FROM agent_session_events"):
                event = json.loads(row["body"])["record"]
                if event["type"] in {"tool/result", "device/state"}:
                    assert "aggregate by quarter" not in row["body"]
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.asyncio
async def test_output_lock_timeout_after_dispatch_recovers_without_cancelling_or_reissuing(db, enqueue, monkeypatch):
    calls = []
    first = True
    write = db.emit_many

    def emit(batch, events):
        nonlocal first
        if first and any(kind == "tool.end" and data.get("tool") == "session_start" for kind, data in events):
            first = False
            raise TimeoutError("simulated output lock timeout")
        return write(batch, events)

    def respond(op):
        calls.append(op["method"])
        result = {"sessionId": "child", "turnId": "turn", "deviceId": "managed-01", "status": "accepted"} if (
            op["method"] == "session.start") else directory()
        return result

    class Interrupted(Model):
        async def generate_stream(self, **kwargs):
            if len(self.requests) > 1 and first:
                await asyncio.Event().wait()
            async for item in super().generate_stream(**kwargs):
                yield item

    model = Interrupted()
    tool = ToolCall(id="dispatch", type="function", function=FunctionCall(
        name="session_start", arguments={"deviceName": "云沙盒", "title": "Device task", "instruction": "sales"}))
    model.responses = [discover(), [tool], "delegated once"]
    api = FakeBackend(db, respond)
    worker = Worker(AssistantApplication(api, host(db, model)))
    monkeypatch.setattr(db, "emit_many", emit)
    enqueue(text="delegate sales")
    lease = db.claim("first", 30)
    try:
        with pytest.raises(TimeoutError, match="simulated output"):
            await asyncio.wait_for(worker._run(lease), 8)
        db.renew(lease, -1)
        assert await asyncio.wait_for(worker.once(), 8)
        events = [o["event"] for o in db.unsent(30)]
        assert events[-1]["type"] == "completed"
        assert events[-1]["payload"]["text"] == "delegated once"
        assert calls.count("session.start") == 1
        assert len({event["runId"] for event in events}) == 1
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.asyncio
async def test_finished_turn_recovery_does_not_generate_twice(db, batch):
    api = backend_for(db, [])
    model = Model()
    runtime = host(db, model)
    executor = SessionExecutor(api, batch)
    try:
        assert (await runtime.run(executor, await runtime.contexts.build(executor)))[0] == "completed"
        db.renew(batch.lease, -1)
        replacement = host(db, model)
        restored = SessionExecutor(api, db.start(db.claim("replacement", 30), 1))
        status, result = await replacement.run(restored, await replacement.contexts.build(restored))
        assert result.get("restored") is True and result["text"] == "hello back"
        assert status == "completed" and len(model.requests) == 1
        replacement.cache.evict(all_logs=True)
    finally:
        runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.asyncio
async def test_failed_tool_does_not_end_other_work(db, enqueue):
    def respond(op):
        if op["method"] == "session.start":
            raise BackendError("permission_denied")
        return directory()

    model = Model()
    api = FakeBackend(db, respond)
    worker = Worker(AssistantApplication(api, host(db, model)))
    enqueue(text="analyse and check devices")
    model.responses = [
        discover(),
        [ToolCall(id="first", type="function", function=FunctionCall(
            name="session_start", arguments={"title": "Device task", "instruction": "report", "deviceName": "云沙盒"}))],
        [ToolCall(id="second", type="function", function=FunctionCall(name="device_list", arguments={}))],
        "cannot delegate but device available",
    ]
    try:
        assert await worker.once()
        results = [e["event"]["payload"] for e in db.unsent(40) if e["event"]["type"] == "tool.end"]
        assert [r["success"] for r in results] == [True, False, True]
        assert len(model.requests) == 4
        assert db.unsent(40)[-1]["event"]["type"] == "completed"
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await api.close()
