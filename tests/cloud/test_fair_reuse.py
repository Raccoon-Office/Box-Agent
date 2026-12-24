"""Capacity is shared with older, actually runnable conversations at batch boundaries."""
import asyncio
from dataclasses import replace

import pytest

from test_lease_reuse import Recorder
from test_worker import Gate, setup


def older_peer(db, enqueue, scope):
    peer = replace(scope, tenant_id="other", session_id="waiting")
    enqueue(target=peer)
    with db.tx() as tx:
        tx.execute("UPDATE agent_sessions SET ready=? WHERE sid=?", tx.now() - 2, peer.key)
    return peer


@pytest.mark.asyncio
async def test_an_unrelated_database_row_does_not_preempt_the_local_session(db, enqueue, scope):
    first = enqueue()
    lease = db.claim("host", 60)
    second = enqueue()
    peer = older_peer(db, enqueue, scope)
    app = Recorder(db)
    await app.coordinator.run(lease, max_batches=4)
    assert [batch.events for batch in app.batches] == [[first], [second]]
    assert db.reserve("peer", 30, sid=peer.key).scope == peer


@pytest.mark.asyncio
async def test_local_peer_interrupts_reuse_and_followup_returns_to_the_queue(db, enqueue, scope, monkeypatch):
    worker = setup(db, Gate())
    worker.concurrency = 1
    seen = []

    async def process(batch):
        seen.append(batch.lease.scope)
        if len(seen) == 1:
            peer = older_peer(db, enqueue, scope)
            enqueue()
            worker.offer(peer.key)
        db.finish(batch, "completed", {})
        if len(seen) == 3:
            worker.stopping.set()

    monkeypatch.setattr(worker.application, "process", process)
    enqueue()
    worker.offer(scope.key)
    try:
        await asyncio.wait_for(worker._schedule(), 4)
        assert [s.session_id for s in seen] == [scope.session_id, "waiting", scope.session_id]
    finally:
        await worker.application.api.close()


def test_released_work_is_ready_immediately_unless_delayed(db, batch, scope, enqueue):
    db.finish(batch, "completed", {})
    enqueue()
    assert db.release(batch.lease)
    lease = db.reserve("next", 30, sid=scope.key)
    assert not db.release(lease, delay=60)
    assert db.reserve("early", 30, sid=scope.key) is None


@pytest.mark.parametrize("kind", ["memory.revoked", "run.cancel", "acp.decision"])
def test_control_can_still_run_ahead_of_an_older_peer(db, batch, scope, enqueue, kind):
    db.finish(batch, "completed", {})
    older_peer(db, enqueue, scope)
    enqueue()
    control = enqueue(kind, runId=batch.run_id)
    assert db.start(batch.lease, 1, continuing=True).events == [control]


@pytest.mark.asyncio
async def test_capacity_snapshot_excludes_own_slot_and_waiting_grants(db, scope, enqueue):
    worker = setup(db, Gate())
    worker.tenant_concurrency = 1
    try:
        enqueue()
        mine = db.claim("a", 60)
        peer = older_peer(db, enqueue, scope)
        other = db.claim("b", 60)
        worker._running = {object(): mine, object(): other}
        assert worker._saturated(mine) == (peer.tenant_id,)
        worker._waiting.add(other)
        assert worker._saturated(mine) == ()
        assert worker._saturated() == (scope.tenant_id,)
    finally:
        await worker.application.api.close()


@pytest.mark.asyncio
async def test_duplicate_hint_does_not_hide_a_free_slot_from_the_parent(db, scope, enqueue):
    worker = setup(db, Gate())
    worker.concurrency = 2
    try:
        enqueue()
        lease = db.claim("running", 60)
        # A recovery hint may reach the child while the initial offer is
        # reserving the very same session or after it started.
        worker._reserving = True
        worker._reservation = (scope.key, "ws")
        worker.offer(scope.key, binding="ws")
        assert worker.free == 1
        worker._reserving = False
        worker._reservation = None
        worker._running[object()] = lease
        assert worker.free == 1
        worker.offer("unrelated", binding="peer")
        assert worker.free == 0
        worker._running.clear()
        assert worker.free == 0  # Both hints are now independently runnable.
        worker.detach(scope.key, "ws")
        assert worker.free == 1
    finally:
        await worker.application.api.close()


@pytest.mark.asyncio
async def test_released_slot_prefers_waiting_session_over_fresh_local_hint(db, enqueue, scope, monkeypatch):
    worker = setup(db, Gate())
    worker.concurrency = 1
    enqueue()
    # Prior to startup there is a direct hint. Both subsequent sessions
    # are visible before the first task releases capacity.
    assert worker.offer(scope.key)
    seen = []

    async def process(lease, **kwargs):
        seen.append(lease.scope)
        current = db.start(lease, 1)
        if len(seen) == 1:
            worker.offer(older_peer(db, enqueue, scope).key)
            peer = replace(scope, session_id="recent")
            enqueue(target=peer)
            # Simulate an IPC hint that was already buffered when capacity filled.
            worker.offer(peer.key)
        db.finish(current, "completed", {})
        db.release(lease)
        if len(seen) == 3:
            worker.stopping.set()
            worker._capacity.set()

    monkeypatch.setattr(worker, "_owned", process)
    try:
        await asyncio.wait_for(worker._schedule(), 4)
        assert [s.session_id for s in seen] == [scope.session_id, "waiting", "recent"]
    finally:
        await worker.application.api.close()


@pytest.mark.asyncio
async def test_two_simultaneous_releases_drain_both_older_sessions_first(db, enqueue, scope, monkeypatch):
    worker = setup(db, Gate())
    worker.concurrency = 2
    gate = asyncio.Event()
    seen = []
    peers = [replace(scope, session_id=f"worker-{i}") for i in range(5)]
    for peer in peers[:2]:
        enqueue(target=peer)
        worker.offer(peer.key)

    async def process(lease, **kwargs):
        seen.append(lease.scope)
        current = db.start(lease, 1)
        if len(seen) == 2:
            for peer in peers[2:]:
                enqueue(target=peer)
                worker.offer(peer.key)
            gate.set()
        await gate.wait()
        db.finish(current, "completed", {})
        db.release(lease)
        if len(seen) == 5:
            worker.stopping.set()
            worker._capacity.set()

    monkeypatch.setattr(worker, "_owned", process)
    try:
        await asyncio.wait_for(worker._schedule(), 4)
        assert set(seen[2:4]) == set(peers[2:4])
        assert seen[-1] == peers[-1]
    finally:
        await worker.application.api.close()


@pytest.mark.asyncio
async def test_child_yields_followup_to_older_parent_queue_even_without_local_waiters(
        db, enqueue, scope, monkeypatch):
    from box_agent.cloud.supervisor import RunnerChannel, RunnerPool, layout

    worker = setup(db, Gate())
    worker._channel = channel = RunnerChannel(worker)
    pool = RunnerPool(layout(2, 0, 0, 1))
    pool._reports[0] = asyncio.get_running_loop().time(), {}
    monkeypatch.setattr(pool, "_command", lambda i, *args: channel._command(*args) or True)
    assert pool.offer("older", binding="other")
    assert channel.backlogged and not worker._hints
    assert db.bind(scope.user_id, "active", sid=scope.key)
    enqueue()
    lease = db.reserve(worker.name, 30, sid=scope.key, binding="active")
    seen = []

    async def process(batch):
        seen.append(batch.run_id)
        if len(seen) == 1:
            enqueue()
        db.finish(batch, "completed", {})

    monkeypatch.setattr(worker.application, "process", process)
    try:
        worker._revoked[lease] = asyncio.Event()
        await asyncio.wait_for(worker._owned(lease, reserved=True), 3)
        assert len(seen) == 1 and not worker._hints
        sent = asyncio.Queue()
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(channel, "_write", lambda data: loop.call_soon_threadsafe(sent.put_nowait, data))
        reporter = asyncio.create_task(channel.report())
        try:
            payload = await asyncio.wait_for(sent.get(), 2)
        finally:
            reporter.cancel()
            await asyncio.gather(reporter, return_exceptions=True)
        assert payload["requeue"] == {scope.key: "active"}
        pool._free[0] = 1
        for sid, binding in payload["requeue"].items():
            pool.offer(sid, binding=binding)
        assert list(worker._hints) == ["older"] and channel.backlogged
        pool._free[0] = 1
        pool._dispatch()
        assert list(worker._hints) == ["older", scope.key] and not channel.backlogged
    finally:
        channel.close()
        await worker.application.api.close()
