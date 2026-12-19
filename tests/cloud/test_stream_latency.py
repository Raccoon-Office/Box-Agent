"""Check latency, drain and deployment boundaries without external services."""
import asyncio
from types import SimpleNamespace

import pytest

from box_agent.cloud.__main__ import Settings
from box_agent.events import ContentEvent
from test_worker import Gate, setup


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
async def test_drain_keeps_reverse_rpc_and_terminal_publication_alive(db, enqueue):
    model = Gate()
    worker = setup(db, model)
    worker.drain_seconds = 2
    worker.concurrency = 1
    relayed = asyncio.Event()
    sent = []

    async def receive():
        if worker.stopping.is_set():
            relayed.set()
        return 0

    async def publish():
        rows = db.unsent(100)
        db.mark_sent(rows)
        sent.extend(row["event"]["type"] for row in rows)
        return len(rows)

    transport = SimpleNamespace(receive=receive, publish=publish, answer_authority=receive, output_ack=False)
    enqueue()
    serving = asyncio.create_task(worker.serve(transport))
    try:
        await asyncio.wait_for(model.requested.wait(), 3)
        enqueue()
        worker.stopping.set()
        await asyncio.wait_for(relayed.wait(), 1)
        model.open.set()
        await asyncio.wait_for(serving, 4)
        assert sent[-1] == "completed" and len(model.requests) == 1
        assert worker.stats["claims"] == 1 and worker.stats["first_outbox_count"] == 1
        assert db.claim("successor", 30)
    finally:
        model.open.set()
        worker.stopping.set()
        await asyncio.gather(serving, return_exceptions=True)
        await worker.application.api.close()


@pytest.mark.asyncio
async def test_stop_during_lease_binding_returns_work_without_starting_a_run(db, enqueue, monkeypatch):
    import threading

    worker = setup(db, Gate())
    worker.role = "runner"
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


def test_relay_does_not_load_runner_credentials(monkeypatch):
    monkeypatch.setenv("BOX_CLOUD_DATABASE_URL", "postgresql://db")
    monkeypatch.setenv("BOX_CLOUD_REDIS_URL", "redis://redis")
    monkeypatch.setenv("BOX_CLOUD_MONGO_URI", "invalid")
    monkeypatch.setenv("BOX_CLOUD_SERVICE_TOKEN", "not-for-transport")
    monkeypatch.setenv("BOX_CLOUD_ROLE", "relay")
    config = Settings.load()
    assert not config.token and not config.mongo_uri and config.role == "relay"
    monkeypatch.setenv("BOX_CLOUD_ROLE", "other")
    with pytest.raises(ValueError, match="ROLE"):
        Settings.load()


@pytest.mark.asyncio
async def test_background_drafts_do_not_count_as_first_visible_output(db, scope):
    from test_acp_relay import send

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
