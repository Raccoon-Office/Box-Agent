"""Local hints accelerate durable operations without owning replies or controls."""
import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

from box_agent.acp_content import ask_device_grant
from box_agent.agent_run import InactiveRunError
from box_agent.cloud import wakeup
from box_agent.cloud.backend import BackendError
from box_agent.cloud.context import RunContext
from box_agent.cloud.rpc import CloudACPConnection
from box_agent.events import ContentEvent
from test_acp_exchange import packets
from test_reverse_acp import answer
from test_runtime import Model, host


@pytest.mark.asyncio
async def test_session_hints_coalesce_per_listener_and_release_the_last_registration():
    assert not wakeup.signal("a")
    with wakeup.listen("a") as first, wakeup.listen("b") as other:
        with wakeup.listen("a") as second:
            for _ in range(100):
                assert wakeup.signal("a")
            assert first.is_set()
            await wakeup.wait(first, 60)
            assert not first.is_set() and second.is_set() and not other.is_set()
        assert wakeup.signal("a") and first.is_set()
    assert not wakeup.signal("a") and not wakeup.signal("b")


@pytest.mark.asyncio
@pytest.mark.parametrize("hint", [True, False])
async def test_control_arriving_during_read_revokes_before_stop_even_if_hint_is_lost(
        db, batch, enqueue, monkeypatch, hint):
    runtime = host(db, Model())
    executor = SimpleNamespace(batch=batch, memory_allowed=True, memory=None)
    context = RunContext(memory={"instructions": "private"})
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    controls = db.controls
    reads = []

    def read(current):
        rows = controls(current)
        reads.append(len(rows))
        if len(reads) == 1:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
        return rows

    async def cancel():
        assert not executor.memory_allowed and not context.memory
        raise InactiveRunError()

    monkeypatch.setattr(db, "controls", read)
    task = asyncio.create_task(runtime._control(executor, SimpleNamespace(cancel=cancel), context,
                                                {}, asyncio.Queue()))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        enqueue("run.cancel", runId=batch.run_id)
        enqueue("memory.revoked", reason="disabled")
        if hint:
            assert wakeup.signal(batch.lease.key)
        release.set()
        await asyncio.wait_for(task, 3)
        assert reads == [0, 2]
        assert not wakeup.signal(batch.lease.key)
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def request(batch, operation):
    return dict(version=1, operation="list", operationId=operation,
                sessionId=batch.lease.scope.session_id, args={})


@pytest.mark.asyncio
async def test_parallel_rpc_calls_reread_only_their_own_durable_replies(db, batch, scope, monkeypatch):
    conn = CloudACPConnection(db, batch)
    waiting = asyncio.Queue()
    original = wakeup.wait

    async def wait(event, timeout):
        waiting.put_nowait(event)
        await original(event, 60)

    monkeypatch.setattr(wakeup, "wait", wait)
    tasks = [asyncio.create_task(conn.ext_method("device/request", request(batch, op))) for op in ("a", "b")]
    try:
        for _ in tasks:
            await asyncio.wait_for(waiting.get(), 3)
        a, b = sorted(packets(db), key=lambda p: p["params"]["operationId"])
        answer(db, scope, 2, b, {"device": "b"})
        assert wakeup.signal(scope.key)
        assert await asyncio.wait_for(tasks[1], 3) == {"device": "b"}
        await asyncio.wait_for(waiting.get(), 3)
        assert not tasks[0].done()
        answer(db, scope, 3, a, {"device": "a"})
        assert wakeup.signal(scope.key)
        assert await asyncio.wait_for(tasks[0], 3) == {"device": "a"}
        assert not wakeup.signal(scope.key) and len(packets(db)) == 2
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_rpc_reply_committed_during_publish_needs_no_poll_or_resend(db, batch, scope, monkeypatch):
    conn = CloudACPConnection(db, batch)
    published = []

    def publish(sid, *_):
        assert sid == scope.key
        published.extend(packets(db))
        answer(db, scope, 2, published[0], {"ok": True})

    async def unexpected(*args):
        pytest.fail("already committed reply must not wait")

    monkeypatch.setattr(wakeup, "wait", unexpected)
    remove = wakeup.on_publish(publish)
    try:
        result = await conn.ext_method("device/request", request(batch, "early"))
        assert result == {"ok": True} and await conn.await_existing("early") == result
        with db.tx() as tx:
            tx.execute("UPDATE agent_acp_calls SET deadline=0 WHERE sid=?", scope.key)
        with pytest.raises(BackendError, match="outcome_unknown"):
            await conn._wait("early", 0)
        assert await conn.await_existing("early") == result
        assert len(published) == len(packets(db)) == 1
    finally:
        remove()


@pytest.mark.asyncio
async def test_grant_reply_during_first_read_is_not_lost_or_treated_as_authorization(
        db, batch, scope, monkeypatch):
    conn = CloudACPConnection(db, batch)
    published = []
    remove = wakeup.on_publish(lambda sid, *_: published.extend(packets(db)))
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    read = conn._read

    def paused(operation):
        result = read(operation)
        if result is None:
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
        return result

    async def expect_hint(event, timeout):
        assert event.is_set()
        event.clear()

    monkeypatch.setattr(conn, "_read", paused)
    monkeypatch.setattr(wakeup, "wait", expect_hint)
    task = asyncio.create_task(ask_device_grant(conn, scope.session_id, "en", "d1", "desktop", "execute"))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert published[0]["method"] == "session/request_permission"
        answer(db, scope, 2, published[0], {"outcome": {"outcome": "selected", "optionId": "decline"}})
        assert wakeup.signal(scope.key)
        release.set()
        assert await asyncio.wait_for(task, 3) is False
        assert not wakeup.signal(scope.key)
    finally:
        remove()
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_lost_rpc_hint_rechecks_and_timeout_or_cancellation_cleans_up(db, batch, scope, monkeypatch):
    conn = CloudACPConnection(db, batch)
    waiting = asyncio.Event()
    original = wakeup.wait

    async def wait(event, timeout):
        waiting.set()
        await original(event, timeout)

    monkeypatch.setattr(wakeup, "wait", wait)
    # Suppress the direct IPC and force a timeout-bound final reconciliation.
    monkeypatch.setattr(wakeup, "deliver", lambda *a: None)
    params = request(batch, "lost")
    conn._begin(params)
    task = asyncio.create_task(conn._wait("lost", int(time.time() * 1000) + 300))
    try:
        await asyncio.wait_for(waiting.wait(), 3)
        answer(db, scope, 2, packets(db)[0], {"recovered": True})
        assert await asyncio.wait_for(task, 3) == {"recovered": True}
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    with pytest.raises(BackendError, match="outcome_unknown") as exc:
        await conn._wait("missing", int(time.time() * 1000) + 25)
    assert exc.value.uncertain and not wakeup.signal(scope.key)
    waiting.clear()
    task = asyncio.create_task(conn._wait("missing", int(time.time() * 1000) + 60000))
    try:
        await asyncio.wait_for(waiting.wait(), 3)
        assert wakeup.signal(scope.key)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled() and not wakeup.signal(scope.key)


@pytest.mark.asyncio
async def test_stream_signals_after_commit_and_ignores_publisher_failure(db, batch, monkeypatch):
    runtime = host(db, Model())
    observed = []

    def broken(sid, *_):
        raise OSError("publisher offline")

    def failed(*args):
        raise RuntimeError("storage unavailable")

    async def events():
        for text in ("first", "second", "third"):
            yield SimpleNamespace(payload=ContentEvent(text))

    remove_broken = wakeup.on_publish(broken)
    remove = wakeup.on_publish(lambda sid, *_: observed.append((sid, len(db.unsent(10)))))
    try:
        stream = SimpleNamespace(events=events)
        await runtime._stream(batch, stream, None, {})
        assert observed == [(batch.lease.key, 1), (batch.lease.key, 2)]
        monkeypatch.setattr(db, "emit_many", lambda *a: [])
        await runtime._stream(batch, stream, None, {})
        monkeypatch.setattr(db, "emit_many", failed)
        with pytest.raises(RuntimeError, match="storage unavailable"):
            await runtime._stream(batch, stream, None, {})
    finally:
        remove_broken()
        remove()
        remove()
    wakeup.publish(batch.lease.key)
    assert observed == [(batch.lease.key, 1), (batch.lease.key, 2)]
