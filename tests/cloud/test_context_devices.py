"""Identity reuse must never restore authorization from a previous assistant run."""
import json

import pytest

from box_agent.cloud.context import AssistantContextBuilder
from box_agent.cloud.delegation import SessionExecutor
from box_agent.cloud.profile import assistant_tools
from box_agent.schema import FunctionCall, ToolCall
from tests.cloud.conftest import directory
from tests.cloud.fake_backend import FakeBackend
from test_runtime import Model, host
from test_shared_capabilities import acceptance


def call(name, **kwargs):
    return [ToolCall(id=name, type="function", function=FunctionCall(name=name, arguments=kwargs))]


@pytest.mark.asyncio
@pytest.mark.parametrize("paged", [False, True])
async def test_prior_directory_survives_owner_change_and_only_host_checks_current_access(db, batch, enqueue, paged):
    calls = []

    def respond(op):
        calls.append(op)
        if op["method"] == "device.list":
            if paged:
                desk = directory()["devices"][1]
                if op["params"].get("cursor") == "second":
                    return {"devices": [directory()["devices"][0]]}
                return {"devices": [desk], "nextCursor": "second"}
            return directory()
        if op["method"] == "session.start":
            return acceptance(op)
        return {}

    api = FakeBackend(db, respond)
    model = Model()
    runtime = host(db, model)
    try:
        model.responses = [call("device_list")]
        if paged:
            model.responses.append(call("device_list", cursor="second"))
        model.responses.append("found")
        status, result = await runtime.run(SessionExecutor(api, batch))
        db.finish(batch, status, result)
        db.release(batch.lease)
        runtime.cache.evict(all_logs=True)
        calls.clear()
        enqueue(text="Use the desktop I just saw")
        batch = db.start(db.claim("replacement", 30), 1)
        model.responses = [call("session_start", deviceName="办公电脑", title="Device task", instruction="read files"), "sent"]
        status, _ = await runtime.run(SessionExecutor(api, batch))
        assert status == "completed" and len(model.requests) == 4 + int(paged)
        inputs, tools = model.requests[-2]
        facts = next(m.content for m in inputs if (m.content or "").startswith("Current runtime facts"))
        assert sorted(json.loads(facts.split("\n", 1)[1])["knownDevices"]) == sorted(["云沙盒", "办公电脑"])
        assert "managed-01" not in facts and "authorization" not in facts and "online" not in facts
        assert "Reuse a unique" in next(t.description for t in tools if t.name == "session_start")
        actions = [o["method"] for o in calls if o["method"] in ("device.list", "session.start")]
        assert actions == ["device.list"] * (1 + int(paged)) + ["session.start"]
        assert next(o for o in calls if o["method"] == "session.start")["params"]["deviceId"] == "d1"
    finally:
        runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["missing", "renamed", "duplicate", "offline", "revoked", "fresh"])
async def test_context_identity_does_not_bypass_current_checks(db, batch, change):
    calls = []

    def respond(op):
        calls.append(op["method"])
        if op["method"] == "context.get":
            return directory()
        if op["method"] == "device.list":
            page = directory()
            target = page["devices"][1]
            if change == "missing":
                page["devices"].pop()
            if change == "renamed":
                target["deviceName"] = "改名"
            if change == "duplicate":
                if op["params"].get("cursor"):
                    return {"devices": [dict(target, deviceId="other")]}
                page["nextCursor"] = "more"
            if change == "offline":
                target["online"] = False
            if change == "revoked":
                target["authorization"]["execute"] = False
            return page
        assert op["method"] == "session.start"
        return acceptance(op)

    api = FakeBackend(db, respond)
    ex = SessionExecutor(api, batch)
    try:
        await AssistantContextBuilder(memory_enabled=False).build(ex)
        tools = {t.name: t for t in assistant_tools(ex)}
        assert calls == ["context.get"]
        result = await tools["session_start"].invoke({"deviceName": "办公电脑", "title": "Device task", "instruction": "work"})
        assert result.success is (change == "fresh")
        assert calls.count("session.start") == int(change == "fresh")
        assert calls.count("device.list") == (2 if change == "duplicate" else 1)
    finally:
        await ex.devices.aclose()
        await api.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("ambiguous", [False, True])
async def test_known_session_allows_new_work_but_never_chooses_between_namesakes(db, batch, enqueue, ambiguous):
    events = []

    def respond(op):
        events.append(op["method"])
        if op["method"] == "context.get":
            return {"devices": [{"deviceId": "duplicate", "deviceName": "办公电脑"}]} if ambiguous else {}
        if op["method"] == "device.list":
            return directory()
        return dict(acceptance(op, str(len(events))), deviceName="办公电脑", sessionId=f"child-{len(events)}")

    api = FakeBackend(db, respond)
    try:
        first = SessionExecutor(api, batch)
        await first.call("session.start", dict(deviceId="d1", title="Report", instruction="one"))
        db.finish(batch, "completed", {"text": "sent"})
        db.release(batch.lease)
        enqueue(text="more work")
        current = SessionExecutor(api, db.start(db.claim("next", 30), 1))
        await AssistantContextBuilder(memory_enabled=False).build(current)
        tools = {t.name: t for t in assistant_tools(current)}
        assert current.names.context["d1"] == "办公电脑"
        events.clear()
        result = await tools["session_start"].invoke({"deviceName": "办公电脑", "title": "Device task", "instruction": "two"})
        assert result.success is not ambiguous
        assert events == ([] if ambiguous else ["device.list", "session.start"])
        await current.devices.aclose()
    finally:
        await api.close()
