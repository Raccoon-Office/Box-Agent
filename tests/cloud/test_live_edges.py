"""ACP append-only clients must be able to identify exactly what finished."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from box_agent.agent_run import AgentRunHandle
from box_agent.cloud.context import RunContext
from box_agent.cloud.delegation import SessionExecutor
from box_agent.cloud.live import LiveTurn, current
from box_agent.events import ContentEvent, DoneEvent, LLMOutputEvent, StopReason, ToolCallResult, ToolCallStart
from box_agent.run_result import RunResultCollector
from test_acp_relay import packets, send
from test_runtime import Model, backend_for, host


async def stream(db, scope, events, text, reason="end_turn"):
    send(db, scope, 1)
    batch = db.start(db.claim("worker", 30), 8)
    source = SimpleNamespace(root=lambda _: "box", shard=lambda _: 0, db=db)
    sender = SimpleNamespace(source=source, execute=AsyncMock(return_value=1))
    turn = LiveTurn(sender, batch)
    runtime = host(db, Model())

    async def read():
        for event in events:
            yield SimpleNamespace(payload=event)

    token = current.set(turn)
    try:
        await runtime._stream(batch, SimpleNamespace(events=read), None, {})
        payload = dict(text=text, stopReason=reason)
        runtime._execute = AsyncMock(return_value=("completed", payload))
        kind, result = await runtime.run(SimpleNamespace(batch=batch))
        db.finish(batch, kind, result)
    finally:
        current.reset(token)
    return [json.loads(call.args[1][-2]) for call in sender.execute.await_args_list] + packets(db)


@pytest.mark.asyncio
@pytest.mark.parametrize("delta", ["", "正文", "正文续写"])
async def test_whole_reply_and_streamed_prefix_share_one_final_identity(db, scope, delta):
    text = "正文续写"
    events = [
        ToolCallStart("x", "hidden", {}, user_visible=False),
        ToolCallResult("x", "hidden", False, "", user_visible=False),
        ContentEvent("private", _header=True),
        ContentEvent(delta), LLMOutputEvent(1, text), DoneEvent(StopReason.END_TURN, text),
    ]
    *chunks, terminal = await stream(db, scope, events, text)
    updates = [frame["params"]["update"] for frame in chunks]
    assert "".join(update["content"]["text"] for update in updates) == text
    mid, = terminal["result"]["_meta"]["messageDisplay"]["finalMessageIds"]
    assert mid and all(u["_meta"]["messageDisplay"]["messageId"] == mid for u in updates)
    rows = db.unsent(10)
    assert len(rows) == (1 if delta else 2)
    assert sum(text in json.dumps(row, ensure_ascii=False) for row in rows) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("snapshot", ["", "ab", "abd"])
async def test_append_only_consumer_never_gets_success_for_conflicting_text(db, scope, snapshot):
    chunk, terminal = await stream(db, scope, [
        ContentEvent("abc"), LLMOutputEvent(1, snapshot), DoneEvent(StopReason.END_TURN, snapshot),
    ], snapshot)
    assert chunk["params"]["update"]["content"]["text"] == "abc"
    assert terminal["error"]["code"] == -32603
    only, = db.unsent(10)
    assert "message" not in only


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["max_steps", "max_tokens", "end_turn"])
async def test_truncated_or_empty_answers_have_no_final_ids(db, scope, reason):
    text = "" if reason == "end_turn" else "partial"
    *_, terminal = await stream(db, scope, [ContentEvent(text), DoneEvent(StopReason(reason), text)], text, reason)
    assert terminal["result"]["_meta"]["messageDisplay"]["finalMessageIds"] == []
    only, = db.unsent(10)
    assert "message" not in only


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["max_steps", "max_tokens", "end_turn"])
async def test_autonomous_report_is_whole_or_suspended(db, scope, reason):
    send(db, scope, 1, dict(jsonrpc="2.0", method="_session/event", params={
        "sessionId": scope.session_id, "type": "timer.triggered",
        "payload": {"scheduleId": "s", "scheduledAt": "2030-01-01"},
    }), source="system")
    batch = db.start(db.claim("worker", 30), 8)
    runtime = host(db, Model())
    runtime._execute = AsyncMock(return_value=("completed", dict(text="report", stopReason=reason)))
    kind, payload = await runtime.run(SimpleNamespace(batch=batch))
    db.finish(batch, kind, payload)
    if reason == "end_turn":
        _, chunk, idle = packets(db)
        mid = chunk["params"]["update"]["_meta"]["messageDisplay"]["messageId"]
        assert idle["params"]["_meta"]["messageDisplay"]["finalMessageIds"] == [mid]
    else:
        assert kind == "error"
        assert all(p.get("method") != "session/update" for p in packets(db))
        with db.tx() as tx:
            assert tx.one("SELECT state FROM agent_runs WHERE rid=?", batch.run_id)["state"] == "suspended"


@pytest.mark.asyncio
async def test_interrupted_partial_from_shared_collector_never_marks_the_turn_successful(db, scope, monkeypatch):
    send(db, scope, 1)
    batch = db.start(db.claim("worker", 30), 8)
    collector = RunResultCollector(run_id=batch.run_id)
    collector.collect(DoneEvent(StopReason.INTERRUPTED, "partial"))
    monkeypatch.setattr(AgentRunHandle, "result", AsyncMock(return_value=collector.result))
    api, model = backend_for(db, []), Model()
    model.responses = ["partial"]
    runtime = host(db, model)
    try:
        kind, payload = await runtime.run(SessionExecutor(api, batch), RunContext())
        assert kind == "error"
        db.finish(batch, kind, payload)
        assert packets(db)[-1]["error"]["code"] == -32603
        assert not any("message" in row for row in db.unsent(10))
    finally:
        runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["max_tokens", "max_steps"])
async def test_recovered_budget_stop_never_republishes_a_partial_delta(db, scope, reason):
    send(db, scope, 1)
    batch = db.start(db.claim("worker", 30), 8)
    source = SimpleNamespace(root=lambda _: "box", shard=lambda _: 0, db=db)
    sender = SimpleNamespace(source=source, execute=AsyncMock(return_value="started"))
    turn = LiveTurn(sender, batch)
    await turn.open()
    kind, payload = await turn.settle("completed", dict(text="partial", stopReason=reason, restored=True))
    db.finish(batch, kind, payload)
    terminal, = packets(db)
    assert terminal["result"]["_meta"]["lastStopReason"] == reason
    assert terminal["result"]["_meta"]["messageDisplay"]["finalMessageIds"] == []
    sender.execute.assert_awaited_once()
