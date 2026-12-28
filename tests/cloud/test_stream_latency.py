"""Check latency, drain and deployment boundaries without external services."""
import asyncio
from types import SimpleNamespace

import pytest

from box_agent.agent_run import AgentRunHandle
from box_agent.cloud.__main__ import Settings
from box_agent.cloud.live import current
from box_agent.events import ContentEvent, DoneEvent, StopReason, ThinkingEvent, ToolCallResult, ToolCallStart
from test_runtime import Model, host
from test_worker import Gate, setup


@pytest.mark.asyncio
@pytest.mark.parametrize("padding,expected", [("", 64), ("大" * 12000, 2)], ids=["count", "bytes"])
async def test_ready_events_keep_order_and_yield_between_bounded_batches(db, batch, padding, expected):
    payloads = [ContentEvent("a"), ContentEvent(padding or "b"), ThinkingEvent(padding),
                *[ContentEvent("c") for _ in range(100)], ToolCallStart("id", "read", {}),
                ToolCallResult("id", "read", True, "ok"), ContentEvent("d"),
                DoneEvent(stop_reason=StopReason.END_TURN, final_content="d")]

    async def stream():
        for payload in payloads:
            yield payload

    handle = AgentRunHandle.for_run(state=SimpleNamespace(), run_id="r", events_factory=stream)
    await handle.result(consume_events=False)
    observed, checkpoints, sent = [], [], []

    def observe(event):
        if not observed:
            asyncio.get_running_loop().call_soon(lambda: checkpoints.append(len(observed)))
        observed.append(event)
        return {}

    async def send(kind, data):
        sent.append((kind, data.get("delta", "")))

    token = current.set(SimpleNamespace(display=SimpleNamespace(observe=observe), send=send))
    try:
        await host(db, Model())._stream(batch, handle, None, {})
    finally:
        current.reset(token)
        await handle.aclose()
    assert observed == payloads
    assert checkpoints == [expected]
    assert sent[0] == ("text", "a")
    assert "".join(text for _, text in sent[:-3]) == "a" + (padding or "b") + "c" * 100
    assert sent[-3:] == [("tool.start", ""), ("tool.end", ""), ("text", "d")]


@pytest.mark.asyncio
async def test_cancellation_interrupts_a_backlog_without_visible_output(db, batch):
    async def stream():
        for _ in range(200):
            yield ThinkingEvent("pending")
        yield DoneEvent(stop_reason=StopReason.END_TURN, final_content="")

    handle = AgentRunHandle.for_run(state=SimpleNamespace(), run_id="r", events_factory=stream)
    await handle.result(consume_events=False)
    observed = []

    def observe(event):
        if not observed:
            asyncio.get_running_loop().call_soon(consumer.cancel)
        observed.append(event)

    token = current.set(SimpleNamespace(display=SimpleNamespace(observe=observe)))
    try:
        consumer = asyncio.create_task(host(db, Model())._stream(batch, handle, None, {}))
        with pytest.raises(asyncio.CancelledError):
            await consumer
        assert len(observed) == 64
    finally:
        current.reset(token)
        await handle.aclose()


@pytest.mark.asyncio
async def test_stalled_channel_flushes_then_cancels_pending_read(db, batch):
    flushed = asyncio.Event()
    closed = asyncio.Event()
    sent = []

    async def stream():
        try:
            yield ContentEvent("a")
            yield ContentEvent("b")
            await asyncio.Event().wait()
        finally:
            closed.set()

    async def send(kind, data):
        sent.append(data["delta"])
        if len(sent) == 2:
            flushed.set()

    handle = AgentRunHandle.for_run(state=SimpleNamespace(), run_id="r", events_factory=stream)
    token = current.set(SimpleNamespace(display=SimpleNamespace(observe=lambda _: {}), send=send))
    consumer = asyncio.create_task(host(db, Model())._stream(batch, handle, None, {}))
    try:
        await asyncio.wait_for(flushed.wait(), 2)
        assert sent == ["a", "b"] and not closed.is_set()
        consumer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await consumer
        assert closed.is_set()
    finally:
        current.reset(token)
        consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
        await handle.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["延迟刷新", "长" * 6000], ids=["timer", "byte-limit"])
async def test_stalled_stream_flushes_without_cancelling_the_model(db, batch, suffix):
    release = asyncio.Event()
    waiting = asyncio.Event()
    worker = setup(db, Gate())

    async def stream():
        yield SimpleNamespace(payload=ContentEvent("a"))
        yield SimpleNamespace(payload=ContentEvent(suffix))
        waiting.set()
        await release.wait()
        yield SimpleNamespace(payload=ContentEvent("b"))

    pending = asyncio.create_task(worker.runtime._stream(batch, SimpleNamespace(events=stream), None, {}))
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        if len(suffix) < 100:
            await asyncio.sleep(.18)
        assert len(db.unsent(5)) == 2 and not pending.done()
        release.set()
        await pending
        assert [e["event"]["payload"]["delta"] for e in db.unsent(5)] == ["a", suffix, "b"]
        assert worker.stats["first_outbox_count"] == worker.stats["streams"] == 1
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)
        await worker.application.api.close()


@pytest.mark.asyncio
async def test_drain_settles_active_work_without_starting_followup(db, enqueue, scope):
    model = Gate()
    worker = setup(db, model)
    worker.drain_seconds = 2
    worker.concurrency = 1
    enqueue()
    worker.offer(scope.key)
    serving = asyncio.create_task(worker.serve(None))
    try:
        await asyncio.wait_for(model.requested.wait(), 3)
        enqueue()
        worker.stopping.set()
        assert not worker.offer(scope.key)
        model.open.set()
        await asyncio.wait_for(serving, 4)
        assert db.unsent(100)[-1]["event"]["type"] == "completed" and len(model.requests) == 1
        assert worker.stats["claims"] == 1 and worker.stats["first_outbox_count"] == 1
        assert db.claim("successor", 30)
    finally:
        model.open.set()
        worker.stopping.set()
        await asyncio.gather(serving, return_exceptions=True)
        await worker.application.api.close()


@pytest.mark.asyncio
async def test_stop_during_lease_binding_returns_work_without_starting_a_run(db, enqueue, monkeypatch, scope):
    import threading

    worker = setup(db, Gate())
    worker.concurrency = 1
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    bind = db.bind_log

    def pause(*args):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(3)
        return bind(*args)

    async def unexpected(*args):
        pytest.fail("started after stop")

    monkeypatch.setattr(db, "bind_log", pause)
    monkeypatch.setattr(worker, "_run", unexpected)
    enqueue()
    worker.offer(scope.key)
    serving = asyncio.create_task(worker.serve(None))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        worker.stopping.set()
        release.set()
        await asyncio.wait_for(serving, 3)
        assert "active" not in worker.stats
        assert db.claim("next", 30)
    finally:
        release.set()
        worker.stopping.set()
        await asyncio.gather(serving, return_exceptions=True)
        await worker.application.api.close()


def test_reverse_ws_requires_secure_or_loopback_destination(monkeypatch):
    monkeypatch.setenv("BOX_CLOUD_DATABASE_URL", "postgresql://db")
    monkeypatch.setenv("BOX_CLOUD_GATEWAY_URL", "ws://external.invalid/gateway")
    with pytest.raises(ValueError, match="GATEWAY_URL"):
        Settings.load()


@pytest.mark.asyncio
async def test_background_drafts_do_not_count_as_first_visible_output(db, scope):
    from test_acp_exchange import send

    send(db, scope, 1, dict(jsonrpc="2.0", method="_session/event", params=dict(
        sessionId=scope.session_id, type="timer.triggered", payload={"scheduleId": "weekly", "scheduledAt": "now"})),
        source="system")
    batch = db.start(db.claim("worker", 30), 1)
    worker = setup(db, Gate())

    async def events():
        yield SimpleNamespace(payload=ContentEvent("draft"))

    try:
        await worker.runtime._stream(batch, SimpleNamespace(events=events), None, {})
        assert not db.unsent(5)
        assert worker.stats["first_outbox_count"] == worker.stats["streams"] == 0
        db.finish(batch, "completed", {"text": "delivery"})
        assert len(db.unsent(5)) == 3
    finally:
        await worker.application.api.close()
