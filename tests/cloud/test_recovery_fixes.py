"""Recovery across ACP admission, the durable outbox and a replacement writer."""

from types import SimpleNamespace

import httpx
import pytest

from box_agent.cloud.application import AssistantApplication
from box_agent.cloud.database import LostLease, SessionStore
from box_agent.cloud.delegation import SessionExecutor
from box_agent.cloud.worker import Worker
from box_agent.events import ContentEvent, StepStart
from box_agent.schema import Message, StreamEvent
from test_acp_relay import packets, send
from test_reverse_acp import SupportingServices, callback, delegate
from test_runtime import Model, backend_for, discover, host
from test_worker import Gate, setup


def start_timer(db, scope):
    frame = dict(jsonrpc="2.0", method="_session/event", params={
        "sessionId": scope.session_id, "type": "timer.triggered",
        "payload": {"scheduleId": "calendar", "scheduledAt": "2026-12-17"},
    })
    send(db, scope, 1, frame, source="system")
    return db.start(db.claim("worker", 30), 8)


def append_user_message(db, lease, body):
    log = SessionStore(db, lease).open()
    try:
        log.append_unlogged_messages([Message(role="user", content=body)], turn=1, step=1)
        log.flush()
    finally:
        log.close()


@pytest.mark.parametrize("boundary", ["tool", "input"])
@pytest.mark.parametrize("prefix", ["", "完成", "完成了"])
def test_restored_answer_resumes_only_final_message_after_drafts(db, scope, boundary, prefix):
    send(db, scope, 1)
    batch = db.start(db.claim("original", 30), 8)
    db.emit(batch, "text", {"delta": "checking"})
    if boundary == "tool":
        tool = {"tool": "session_get_turn", "toolCallId": "lookup"}
        db.emit(batch, "tool.start", tool)
        db.emit(batch, "tool.end", {**tool, "success": True})
    else:
        db.emit(batch, "input", {"injectionId": "hint", "text": "also check the date"})
    if prefix:
        db.emit_many(batch, [("text", {"delta": c}) for c in prefix])
    db.mark_sent(db.unsent(100))
    db.renew(batch.lease, -1)
    replacement = db.start(db.claim("next", 30), 8)
    db.finish(replacement, "completed", {"text": "完成了", "restored": True})
    *updates, terminal = packets(db)
    assert terminal["id"] == "web/1"
    assert terminal["result"]["stopReason"] == "end_turn"
    assert [u["params"]["update"]["content"]["text"] for u in updates] == (
        ["完成了"[len(prefix):]] if prefix != "完成了" else []
    )


@pytest.mark.asyncio
async def test_multiple_generations_within_one_run_use_current_step_for_recovery(db, scope):
    async def stream():
        for n in (1, 2):
            yield SimpleNamespace(payload=StepStart(n, 10))
            yield SimpleNamespace(payload=ContentEvent("同"))

    send(db, scope, 1)
    batch = db.start(db.claim("first", 30), 8)
    worker = setup(db, Gate())
    try:
        await worker.runtime._stream(batch, SimpleNamespace(events=stream), None, {})
    finally:
        await worker.application.api.close()
    db.renew(batch.lease, -1)
    batch = db.start(db.claim("next", 30), 8)
    db.finish(batch, "completed", {"text": "同同答复", "restored": True})
    chunks = [p["params"]["update"]["content"]["text"] for p in packets(db)[:-1]]
    assert chunks == ["同", "同", "同答复"]


@pytest.mark.asyncio
async def test_replacement_replays_logged_final_message_without_repeating_tool_or_model(db, scope, monkeypatch):
    class Draft(Model):
        async def generate_stream(self, **kwargs):
            if not self.requests:
                yield StreamEvent(type="text", delta="checking...")
            async for event in super().generate_stream(**kwargs):
                yield event

    model = Draft()
    model.responses = [discover(), "Final answer"]
    calls = []
    api = backend_for(db, calls)
    original, replacement = host(db, model), host(db, model)
    send(db, scope, 1)
    batch = db.start(db.claim("first", 30), 8)
    executor = SessionExecutor(api, batch)
    persist = db.emit_many

    def partial(current, updates):
        return persist(current, [(kind, dict(data, delta="Fi") if data.get("delta") == "Final answer" else data)
                                 for kind, data in updates])

    try:
        with monkeypatch.context() as patch:
            patch.setattr(db, "emit_many", partial)
            await original.run(executor, await original.contexts.build(executor))
        db.renew(batch.lease, -1)
        assert await Worker(AssistantApplication(api, replacement)).once()
        chunks = [p["params"]["update"]["content"]["text"] for p in packets(db)
                  if p.get("params", {}).get("update", {}).get("sessionUpdate") == "agent_message_chunk"]
        assert chunks == ["checking...", "Fi", "nal answer"]
        assert packets(db)[-1]["id"] == "web/1"
        assert len(model.requests) == 2
        assert sum(op["method"] == "device.list" for op in calls) == 1
    finally:
        original.cache.evict(all_logs=True)
        replacement.cache.evict(all_logs=True)
        await api.close()


def test_expired_owner_cannot_strand_a_blocked_prompt_after_last_failure(db, scope):
    send(db, scope, 1)
    batch = db.start(db.claim("old", 30), 8)
    for _ in range(3):
        db.record_failure(batch)
    send(db, scope, 2)
    assert not db.resume(scope, batch.run_id)
    db.renew(batch.lease, -1)
    assert db.claim("waiting", 30) is None
    assert db.resume(scope, batch.run_id)
    assert not db.resume(scope, batch.run_id)
    with pytest.raises(LostLease):
        db.finish(batch, "completed", {"text": "expired"})
    lease = db.claim("replacement", 30)
    assert lease.epoch > batch.lease.epoch
    resumed = db.start(lease, 8)
    assert resumed.run_id == batch.run_id
    db.finish(resumed, "completed", {"text": "done"})
    assert db.start(lease, 8).events[0]["acp"]["turnId"] == "T2"


@pytest.mark.parametrize("failure", ["backend", "exception"])
def test_background_failure_notifies_relay_and_unstarted_timer_can_resume_after_chat(db, scope, failure):
    timer = start_timer(db, scope)
    if failure == "backend":
        db.finish(timer, "error", {"state": "backend_unavailable"})
    else:
        for _ in range(3):
            db.record_failure(timer)
    db.release(timer.lease)
    notice, = packets(db)
    assert notice["method"] == "_session/event"
    assert notice["params"]["type"] == "run.interrupted"
    data = notice["params"]["payload"]
    assert data["runId"] == timer.run_id and data["state"] == "needs_recovery"
    assert data["triggerEventId"] == timer.events[0]["eventId"]
    assert db.claim("no-auto-retry", 30) is None
    send(db, scope, 2)
    chat = db.start(db.claim("other", 30), 8)
    append_user_message(db, chat.lease, "new prompt")
    db.finish(chat, "completed", {"text": "ok"})
    db.release(chat.lease)
    assert db.resume(scope, timer.run_id)
    resumed = db.start(db.claim("next", 30), 8)
    assert resumed.events == timer.events
    assert resumed.run_id == timer.run_id
    db.finish(resumed, "completed", {"text": "reminder"})
    assert packets(db)[-2]["params"]["update"]["content"]["text"] == "reminder"


@pytest.mark.asyncio
async def test_device_completion_survives_context_failure_and_followup_without_repeating_ack(db, scope, monkeypatch):
    api = SupportingServices(db)
    model = Model()
    worker = Worker(AssistantApplication(api, host(db, model)))
    try:
        start = await delegate(db, scope, worker, model)
        callback(db, scope, 4, start, 1, "succeeded", summary="sales complete")
        with monkeypatch.context() as patch:
            patch.setattr(api, "callback", lambda op: httpx.Response(403))
            assert await worker.once()
        notice = packets(db)[-1]["params"]
        assert notice["type"] == "run.interrupted"
        assert notice["payload"]["triggerEventId"] == "event-4"
        send(db, scope, 5)
        assert await worker.once()
        assert db.resume(scope, notice["payload"]["runId"])
        model.responses = ["sales results"]
        assert await worker.once()
        assert packets(db)[-2]["params"]["update"]["content"]["text"] == "sales results"
        assert sum(p.get("id") == "device/4" for p in packets(db)) == 1
        assert sum(p.get("method") == "_device/request" for p in packets(db)) == 2
        assert not await worker.once()
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.parametrize("progress", ["history", "dispatch"])
def test_background_run_with_history_or_a_dispatch_cannot_replay_over_later_chat(db, scope, progress):
    timer = start_timer(db, scope)
    if progress == "history":
        append_user_message(db, timer.lease, "already started")
    else:
        with db.owned(timer.lease) as tx:
            tx.execute("INSERT INTO agent_operations(sid,operation,rid,method,request) VALUES(?,?,?,?,?)",
                       scope.key, "pending-device", timer.run_id, "session.start", "{}")
    for _ in range(3):
        db.record_failure(timer)
    db.release(timer.lease)
    send(db, scope, 2)
    chat = db.start(db.claim("other", 30), 8)
    append_user_message(db, chat.lease, "new chat")
    db.finish(chat, "completed", {})
    db.release(chat.lease)
    assert not db.resume(scope, timer.run_id)


def test_failed_delivery_overrides_sent_without_downgrading_delivery_or_read(db, batch):
    output = db.emit(batch, "text", {"delta": "test"})
    for status, expected in [
        ("sent", "sent"), ("failed", "failed"), ("sent", "failed"),
        ("delivered", "delivered"), ("failed", "delivered"), ("read", "read"), ("failed", "read"),
    ]:
        db.delivery(batch.lease, {"outputEventId": output["eventId"], "status": status})
        assert db.reported(batch.lease)[0]["status"] == expected
