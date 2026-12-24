"""Total session capacity, tenant limits and human permission waits."""
import asyncio
import threading
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest

from box_agent.cloud.rpc import grant_wait
from test_worker import Gate, setup


async def until(condition):
    async def poll():
        while not condition():
            await asyncio.sleep(.005)

    await asyncio.wait_for(poll(), 5)


@asynccontextmanager
async def scheduler(db, monkeypatch, process, target, *, slots=1, tenant=0, grants=0):
    worker = setup(db, Gate())
    worker.concurrency = slots
    worker.tenant_concurrency = tenant
    worker.grant_slots = grants
    worker.lease_seconds = 30
    monkeypatch.setattr(worker.application, "process", process)
    worker.offer(target.key)
    job = asyncio.create_task(worker._schedule())
    try:
        yield worker
    finally:
        worker.stopping.set()
        worker._capacity.set()
        await asyncio.wait_for(job, 5)
        await worker.application.api.close()
    assert not worker._running and not worker._resuming and not worker._waiting
    assert not worker.stats["waiting_grants"] and not worker.stats["resuming"]
    assert not worker.stats["run_failures"] and not worker.stats["lost_lease"]


@pytest.mark.asyncio
async def test_worker_defaults_to_32_sessions_including_remote_waits(db):
    worker = setup(db, Gate())
    try:
        assert worker.concurrency == worker.free == 32
    finally:
        await worker.application.api.close()


@pytest.mark.asyncio
async def test_parallel_permissions_lend_once_until_the_first_answer_resumes(
        db, scope, enqueue, monkeypatch):
    peer = replace(scope, session_id="peer")
    active = {}
    finish = {scope: asyncio.Event(), peer: asyncio.Event()}

    async def process(batch):
        active[batch.lease.scope] = (batch.lease, grant_wait.get())
        await finish[batch.lease.scope].wait()
        db.finish(batch, "completed", {})

    enqueue()
    async with scheduler(db, monkeypatch, process, scope, grants=3) as worker:
        try:
            await until(lambda: scope in active)
            lease, notify = active[scope]
            for _ in range(3):
                notify(lease, 1)
            assert worker.free == worker.stats["waiting_grants"] == 1
            enqueue(target=peer)
            worker.offer(peer.key)
            await until(lambda: peer in active)
            assert worker.free == 0
            assert notify(active[peer][0], 1) is None
            ticket = notify(lease, -1)
            assert ticket is not None and not ticket.is_set()
            assert ticket is notify(lease, -1)
            assert worker.stats["resuming"] == 1
            finish[peer].set()
            await until(ticket.is_set)
            assert worker.stats["resumed"] == 1 and worker.free == 0
            # A sibling is still waiting. Another permission cannot lend this
            # same session's slot while the first answer is being processed.
            notify(lease, 1)
            assert worker.free == 0 and not worker._waiting
            notify(lease, -1)
            notify(lease, -1)
            notify(lease, 1)
            assert worker.free == 1
            assert notify(lease, -1) is None and worker.free == 0
        finally:
            for event in finish.values():
                event.set()
    assert notify(lease, 1) is None and not worker._waiting


@pytest.mark.asyncio
@pytest.mark.parametrize("slots", [1, 2])
async def test_slow_pg_reservation_holds_exactly_one_slot(db, scope, enqueue, monkeypatch, slots):
    peer = replace(scope, session_id="peer")
    reserved, commit = threading.Event(), threading.Event()
    deliver, peer_active, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
    order = []
    reserve = db.reserve

    def hold_reservation(*args, **kwargs):
        lease = reserve(*args, **kwargs)
        if lease and lease.scope == peer:
            reserved.set()
            assert commit.wait(5)
        return lease

    async def process(batch):
        if batch.lease.scope == scope:
            notify = grant_wait.get()
            notify(batch.lease, 1)
            await deliver.wait()
            ticket = notify(batch.lease, -1)
            if ticket:
                await ticket.wait()
            order.append("resumed")
        else:
            peer_active.set()
            await finish.wait()
            order.append("peer")
        db.finish(batch, "completed", {})

    monkeypatch.setattr(db, "reserve", hold_reservation)
    enqueue()
    async with scheduler(db, monkeypatch, process, scope, slots=slots, grants=1) as worker:
        await until(lambda: worker.stats["waiting_grants"])
        enqueue(target=peer)
        worker.offer(peer.key)
        try:
            await until(reserved.is_set)
            deliver.set()
            if slots == 1:
                await until(lambda: worker.stats["resuming"] == 1)
                assert not order and worker.free == 0
            else:
                await until(lambda: order == ["resumed"])
        finally:
            commit.set()
        await until(peer_active.is_set)
        assert order == ([] if slots == 1 else ["resumed"])
        finish.set()
        await until(lambda: len(order) == 2)
    assert order == (["peer", "resumed"] if slots == 1 else ["resumed", "peer"])


@pytest.mark.asyncio
async def test_permission_answers_resume_in_order_before_new_work_even_during_drain(
        db, scope, enqueue, monkeypatch):
    second, blocker, newcomer = (replace(scope, session_id=sid) for sid in ("second", "busy", "next"))
    gates = {target: asyncio.Event() for target in (scope, second, blocker)}
    order = []

    async def process(batch):
        target = batch.lease.scope
        if target in (scope, second):
            signal = grant_wait.get()
            signal(batch.lease, 1)
            await gates[target].wait()
            ticket = signal(batch.lease, -1)
            if ticket:
                await ticket.wait()
        elif target == blocker:
            await gates[blocker].wait()
        order.append(target)
        db.finish(batch, "completed", {})

    enqueue()
    async with scheduler(db, monkeypatch, process, scope, grants=2) as worker:
        try:
            for target in (second, blocker, newcomer):
                enqueue(target=target)
                worker.offer(target.key)
            await until(lambda: worker.stats["active"] == 3 and worker.stats["waiting_grants"] == 2)
            assert not order and not worker.free
            gates[second].set()
            await until(lambda: worker.stats["resuming"] == 1)
            gates[scope].set()
            await until(lambda: worker.stats["resuming"] == 2)
            worker.stopping.set()
            worker._capacity.set()
        finally:
            for gate in gates.values():
                gate.set()
    assert order == [blocker, second, scope]
    assert db.claim("another", 30).scope == newcomer


@pytest.mark.asyncio
async def test_waiting_remote_keeps_tenant_quota_without_blocking_another_tenant(
        db, scope, enqueue, monkeypatch):
    peer = replace(scope, session_id="same")
    other = replace(scope, tenant_id="other")
    deliver = asyncio.Event()
    seen = []

    async def process(batch):
        seen.append(batch.lease.scope)
        if batch.lease.scope == scope:
            await deliver.wait()
        db.finish(batch, "completed", {})

    enqueue()
    async with scheduler(db, monkeypatch, process, scope, slots=2, tenant=1) as worker:
        await until(lambda: seen == [scope])
        enqueue(target=peer)
        enqueue(target=other)
        worker.offer(peer.key)
        worker.offer(other.key)
        await until(lambda: len(seen) == 2 and len(worker._running) == 1)
        assert seen == [scope, other]
        deliver.set()
        await until(lambda: len(seen) == 3)
    assert seen == [scope, other, peer]


@pytest.mark.asyncio
@pytest.mark.parametrize("ready", [False, True])
async def test_approval_wait_allows_handoff_but_answered_peer_goes_first(db, scope, enqueue, monkeypatch, ready):
    peer = replace(scope, session_id="peer")
    parked, resume, answered = (asyncio.Event() for _ in range(3))
    order = []
    leases = []

    async def process(batch):
        if batch.lease.scope == peer:
            notify = grant_wait.get()
            notify(batch.lease, 1)
            parked.set()
            await resume.wait()
            ticket = notify(batch.lease, -1)
            if ticket:
                await ticket.wait()
            order.append("peer")
        else:
            leases.append(batch.lease)
            order.append("chat")
            if len(leases) == 1:
                enqueue()
                if ready:
                    resume.set()
                    await until(lambda: worker.stats["resuming"] == 1)
            else:
                answered.set()
        db.finish(batch, "completed", {})

    enqueue(target=peer)
    async with scheduler(db, monkeypatch, process, peer, grants=1) as worker:
        try:
            await asyncio.wait_for(parked.wait(), 3)
            enqueue()
            worker.offer(scope.key)
            await asyncio.wait_for(answered.wait(), 4)
        finally:
            resume.set()
    assert order == (["chat", "peer", "chat"] if ready else ["chat", "chat", "peer"])
    assert (leases[0] == leases[1]) is not ready
