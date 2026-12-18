from dataclasses import replace

import httpx
import pytest

from box_agent.cloud.backend import BackendError
from box_agent.cloud.context import AssistantContextBuilder
from box_agent.cloud.delegation import SessionExecutor
from box_agent.cloud.profile import assistant_tools
from tests.cloud.fake_backend import FakeBackend


def api_with(db, replies, calls):
    def respond(op):
        calls.append(op)
        reply = replies.get(op["method"], {})
        if isinstance(reply, BackendError):
            raise reply
        return httpx.Response(reply) if isinstance(reply, int) else reply

    return FakeBackend(db, respond)


@pytest.mark.asyncio
async def test_refresh_cache_cold_start_extraction_and_revocation(db, batch, enqueue):
    calls = []
    replies = {"memory.snapshot": dict(enabled=True, version="1", instructions="English",
                                        index=["finance"], needsInitialization=True)}
    api = api_with(db, replies, calls)
    builder = AssistantContextBuilder()
    current = SessionExecutor(api, batch)
    first = await builder.build(current)
    init = next(op for op in calls if op["method"] == "memory.initialize")
    assert init["params"] == {"days": 30, "sources": ["authorized_cloud_inputs", "questionnaire"],
                              "candidatesOnly": True}
    await current.call("memory.write", {"path": "instructions.md", "content": "Chinese"})
    await builder.extract(current)
    assert calls[-1]["method"] == "memory.extract"
    assert calls[-1]["params"]["inputIds"] == [batch.events[0]["eventId"]]
    db.finish(batch, "completed", {})
    db.release(batch.lease)
    enqueue(text="another")
    next_batch = db.start(db.claim("worker", 30), 5)
    next_ex = SessionExecutor(api, next_batch)
    replies["memory.snapshot"] = dict(enabled=True, version="1", unchanged=True)
    same = await builder.build(next_ex)
    assert same.memory["instructions"] == "English"
    assert calls[-1]["params"]["ifVersion"] == "1"
    replies["memory.snapshot"] = dict(enabled=True, version="2", instructions="Chinese")
    updated = await builder.build(next_ex)
    assert "English" in first.render() and "Chinese" in updated.render()
    builder.revoke(next_ex, updated)
    assert "Chinese" not in updated.render()
    assert all(not t.name.startswith("memory_") for t in assistant_tools(next_ex))
    with pytest.raises(BackendError, match="memory_disabled"):
        await next_ex.call("memory.search", {"query": "name"})
    replies["memory.snapshot"] = {"enabled": False}
    assert not (await builder.build(SessionExecutor(api, next_batch))).memory
    assert calls[-1]["params"]["ifVersion"] is None
    await api.close()


@pytest.mark.asyncio
async def test_cross_tenant_memory_and_optional_dependency_failure(db, batch, scope, enqueue):
    calls = []
    replies = {"memory.snapshot": dict(enabled=True, version="v1", instructions="org-A-only")}
    api = api_with(db, replies, calls)
    builder = AssistantContextBuilder()
    await builder.build(SessionExecutor(api, batch))
    enqueue(target=replace(scope, tenant_id="b"))
    b = db.start(db.claim("worker", 30), 1)
    replies.update({"memory.snapshot": 503, "context.get": 503})
    executor = SessionExecutor(api, b)
    ctx = await builder.build(executor)
    assert "org-A-only" not in ctx.render() and not executor.memory_allowed
    assert ctx.facts["contextUnavailable"]
    assert calls[-1]["params"]["ifVersion"] is None
    assert await executor.call("device.list", {}) == {}
    replies["context.get"] = 403
    with pytest.raises(BackendError, match="permission_denied"):
        await builder.build(executor)
    await api.close()


@pytest.mark.asyncio
async def test_delayed_binding_preserves_cancel_intent_and_does_not_repeat_start(db, batch):
    replies = {"session.start": BackendError("lost response", uncertain=True), "session.cancel": {"accepted": True}}
    calls = []
    api = api_with(db, replies, calls)
    ex = SessionExecutor(api, batch)
    params = {"title": "Report", "instruction": "analyse", "deviceId": "managed-01"}
    with pytest.raises(BackendError):
        await ex.call("session.start", params)
    op = calls[0]["operationId"]
    assert (await ex.cancel_target(op))["state"] == "cancellation_pending"
    api.receipts[batch.lease.key, op] = dict(sessionId="c1", turnId="t1", deviceId="managed-01", status="accepted")
    await ex.reconcile(op, "session.start", params)
    assert ex.store.cancellations(batch.lease) == [op]
    await ex.cancel_target(op)
    await ex.cancel_target(op)
    assert not ex.store.cancellations(batch.lease)
    assert api.recoveries == [op]
    assert [call["method"] for call in calls] == ["session.start", "session.cancel"]
    await api.close()
