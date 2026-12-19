"""Capacity is shared with older, actually runnable conversations at batch boundaries."""
import asyncio
from dataclasses import replace

import pytest

from test_acp_relay import send
from test_lease_reuse import Recorder
from test_worker import Gate, setup


def older_peer(db, enqueue, scope):
    peer = replace(scope, tenant_id="other", session_id="waiting")
    enqueue(target=peer)
    with db.tx() as tx:
        tx.execute("UPDATE agent_sessions SET ready=? WHERE sid=?", tx.now() - 2, peer.key)
    return peer


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [
    "pending", "lost", "busy", "delayed", "quarantine", "blocked", "full", "newer", "full_lost_with_stop",
])
async def test_new_prompt_yields_only_to_an_older_eligible_session(db, enqueue, scope, mode):
    first = enqueue()
    lease = db.claim("host", 60)
    second = enqueue()
    if mode == "blocked":
        peer = replace(scope, tenant_id="other", session_id="waiting")
        send(db, peer, 1)
    else:
        peer = older_peer(db, enqueue, scope)
    if mode in ("lost", "busy", "blocked", "full_lost_with_stop"):
        other = db.reserve("peer", 60, sid=peer.key)
        run = db.start(other, 1)
        if mode == "blocked":
            for _ in range(3):
                db.record_failure(run)
            db.release(other)
            send(db, peer, 2)
            with db.tx() as tx:
                assert tx.one("SELECT state FROM agent_runs WHERE sid=?", peer.key)["state"] == "blocked"
                tx.execute("UPDATE agent_sessions SET ready=? WHERE sid=?", tx.now() - 2, peer.key)
        elif mode in ("lost", "full_lost_with_stop"):
            if mode == "full_lost_with_stop":
                enqueue("run.cancel", target=peer, runId=run.run_id)
            with db.tx() as tx:
                tx.execute("UPDATE agent_sessions SET expires=0 WHERE sid=?", peer.key)
    if mode == "quarantine":
        with db.tx() as tx:
            tx.execute("INSERT INTO agent_log_quarantine VALUES (?, 'invalid', ?)", peer.key, tx.now())
    if mode in ("delayed", "newer"):
        with db.tx() as tx:
            if mode == "newer":
                tx.execute("UPDATE agent_inbox SET received=received-5000 WHERE sid=?", lease.key)
            else:
                tx.execute("UPDATE agent_sessions SET ready=? WHERE sid=?", tx.now() + 60, peer.key)
    app = Recorder(db)
    loop = asyncio.get_running_loop()

    def saturated():
        assert asyncio.get_running_loop() is loop
        return (peer.tenant_id,) if mode in ("full", "full_lost_with_stop") else ()

    await app.coordinator.run(lease, max_batches=4, saturated_after_release=saturated)
    assert app.batches[0].events == [first]
    if mode in ("pending", "lost"):
        assert len(app.batches) == 1
        db.release(lease)
        assert db.claim("next", 60).scope == peer
        assert db.start(db.claim("return", 60), 1).events == [second]
    else:
        assert [b.events for b in app.batches] == [[first], [second]]


def test_yield_preserves_followup_age_without_overriding_backoff(db, batch, scope, enqueue):
    db.finish(batch, "completed", {})
    first = older_peer(db, enqueue, scope)
    enqueue()
    last = replace(scope, session_id="newest")
    enqueue(target=last)
    with db.tx() as tx:
        tx.execute("UPDATE agent_inbox SET received=? WHERE sid=? AND state='pending'",
                   int((tx.now() - 1) * 1000), scope.key)
        tx.execute("UPDATE agent_sessions SET ready=? WHERE sid=?", tx.now() - .5, last.key)
    assert db.start(batch.lease, 1, continuing=True) is None
    db.release(batch.lease)
    assert db.claim("first", 60).scope == first
    middle = db.claim("middle", 60)
    assert middle.scope == scope
    db.release(middle, delay=60)
    assert db.claim("last", 60).scope == last
    assert db.claim("early", 60) is None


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
            older_peer(db, enqueue, scope)
            peer = replace(scope, session_id="recent")
            enqueue(target=peer)
            # Simulate an IPC hint that was already buffered when capacity filled.
            worker._hints[peer.key] = None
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
            worker._hints[peers[-1].key] = None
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
