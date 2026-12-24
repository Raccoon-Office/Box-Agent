"""A takeover may restore only this batch's own committed answer."""
from dataclasses import replace

import pytest

from box_agent.cloud.context import RunContext
from box_agent.cloud.delegation import SessionExecutor
from box_agent.schema import StreamEvent
from test_acp_exchange import send
from test_input_reliability import inject
from test_runtime import Model, backend_for, discover, host


class ContinuationModel(Model):
    async def generate_stream(self, *, messages, **kwargs):
        self.requests.append(messages)
        text, reason = self.responses.pop(0)
        yield StreamEvent(type="text", delta=text)
        yield StreamEvent(type="finish", finish_reason=reason,
                          tool_calls=discover() if reason == "tool_calls" else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["max_steps", "max_tokens"])
async def test_takeover_reports_budget_exhaustion_without_promoting_draft_or_rerunning(db, batch, reason):
    api, model = backend_for(db, []), ContinuationModel()
    runtime = host(db, model)
    if reason == "max_steps":
        runtime.config.agent.max_steps = 1
        model.responses = [("draft", "tool_calls"), ("wrapup", "stop")]
    else:
        model.responses = [("partial", "length")] * 4
    try:
        status, result = await runtime.run(SessionExecutor(api, batch), RunContext())
        assert status == "completed" and result["stopReason"] == reason
        calls = len(model.requests)
        db.release(batch.lease)
        retry = db.start(db.claim("next", 30), 5)
        assert await runtime.run(SessionExecutor(api, retry)) == (
            "completed", {"text": "", "stopReason": reason, "restored": True})
        assert len(model.requests) == calls
    finally:
        runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("draft,steps", [(False, 100), (True, 100), (False, 11)])
async def test_takeover_reassembles_only_text_continuations_after_last_tool(db, batch, draft, steps):
    api, model = backend_for(db, []), ContinuationModel()
    runtime = host(db, model)
    runtime.config.agent.max_steps = steps
    model.responses = ([("旧草稿", "length"), ("要使用工具", "tool_calls")] if draft else []) + [
        ("A ", "length"), ("B", "length"), ("C", "stop")]
    try:
        assert (await runtime.run(SessionExecutor(api, batch), RunContext()))[0] == "completed"
        runtime.cache.evict(all_logs=True)
        db.release(batch.lease)
        retry = db.start(db.claim("next", 30), 5)
        assert await runtime.run(SessionExecutor(api, retry)) == (
            "completed", {"text": "A BC", "restored": True})
        assert len(model.requests) == (5 if draft else 3)
    finally:
        runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("takeover", [False, True])
async def test_new_timer_cannot_reuse_old_injection_or_restore_its_answer(db, scope, takeover):
    send(db, scope, 1)
    batch = db.start(db.claim("first", 30), 5)
    inject(db, scope, 2, iid="event-3")
    api, model = backend_for(db, []), Model()
    model.responses = [discover(), "private old answer"]
    runtime = host(db, model)
    try:
        status, result = await runtime.run(SessionExecutor(api, batch), RunContext())
        assert status == "completed" and result["text"] == "private old answer"
        db.finish(batch, status, result)
        send(db, scope, 3, dict(jsonrpc="2.0", method="_session/event", params={
            "sessionId": scope.session_id, "type": "timer.triggered",
            "payload": {"scheduleId": "s", "scheduledAt": "2031-01-01T01:00:00Z"},
        }), source="system")
        timer = db.start(batch.lease, 5)
        assert timer.events[0]["eventId"] == "event-3"
        if takeover:
            db.release(batch.lease)
            timer = db.start(db.claim("next", 30), 5)
            assert timer.attempt == 2 and timer.base_seq > 0
        assert await runtime.run(SessionExecutor(api, timer), RunContext()) == (
            "error", {"state": "input_identity_conflict"})
        assert len(model.requests) == 2
    finally:
        runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.asyncio
async def test_takeover_rejects_earlier_log_range_and_mismatched_input_facts(db, batch):
    api, model = backend_for(db, []), Model()
    runtime = host(db, model)
    try:
        assert (await runtime.run(SessionExecutor(api, batch), RunContext()))[0] == "completed"
        db.release(batch.lease)
        retry = db.start(db.claim("next", 30), 5)
        changed = dict(retry.events[0], payload={"text": "different question"})
        for invalid in (replace(retry, base_seq=1), replace(retry, events=[changed])):
            assert await runtime.run(SessionExecutor(api, invalid)) == (
                "error", {"state": "input_identity_conflict"})
        assert len(model.requests) == 1
    finally:
        runtime.cache.evict(all_logs=True)
        await api.close()
