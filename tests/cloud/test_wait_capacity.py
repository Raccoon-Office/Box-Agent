"""Deterministic foreground scheduling, independent of provider latency."""
import asyncio
import threading
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest

from box_agent.cloud.wait_capacity import remote_wait
from test_worker import Gate, setup


async def until(condition):
    async def poll():
        while not condition():
            await asyncio.sleep(.005)

    await asyncio.wait_for(poll(), 5)


@asynccontextmanager
async def scheduler(db, monkeypatch, process, *, slots=1, tenant=0):
    worker = setup(db, Gate())
    worker.concurrency = slots
    worker.tenant_concurrency = tenant
    worker.grant_slots = 0
    worker.lease_seconds = 30
    monkeypatch.setattr(worker.application, "process", process)
    job = asyncio.create_task(worker._schedule())
    try:
        yield worker
    finally:
        worker.stopping.set()
        worker._capacity.set()
        await asyncio.wait_for(job, 5)
        await worker.application.api.close()
    assert not worker._running and not worker._resuming and not worker._waiting
    assert not worker.stats["waiting_model"] and not worker.stats["waiting_tool"]
    assert not worker.stats["run_failures"] and not worker.stats["lost_lease"]


@pytest.mark.asyncio
async def test_at_capacity_new_wait_frees_the_last_slot_for_a_ready_owner_during_shutdown(
        db, scope, enqueue, monkeypatch):
    """A cannot resume until B parks. The cap must stop C, never B's transition."""
    peer = replace(scope, session_id="peer")
    ready, park_peer, finish, release = (asyncio.Event() for _ in range(4))
    signals = {}
    resumed = []

    async def process(batch):
        mine = batch.lease.scope
        notify = signals[mine] = remote_wait.get()
        if mine == scope:
            notify("model", 1)
            await ready.wait()
            ticket = notify("model", -1)
            assert ticket is notify("tool", 0)
            await ticket.wait()
            resumed.append(mine)
            await release.wait()
        else:
            await park_peer.wait()
            notify("tool", 1)
            await finish.wait()
            ticket = notify("tool", -1)
            if ticket:
                await ticket.wait()
            resumed.append(mine)
        db.finish(batch, "completed", {})

    enqueue()
    async with scheduler(db, monkeypatch, process) as worker:
        await until(lambda: scope in signals)
        enqueue(target=peer)
        worker.offer(peer.key)
        await until(lambda: peer in signals)
        enqueue(target=replace(scope, session_id="third"))
        ready.set()
        await until(lambda: worker.stats["resuming"] == 1)
        assert not resumed and worker.free == 0
        worker.stopping.set()
        worker._capacity.set()
        park_peer.set()
        await until(lambda: resumed == [scope])
        assert worker.free == 0 and len(worker._running) == 2
        finish.set()
        await until(lambda: worker.stats["resuming"] == 1)
        assert resumed == [scope]
        release.set()
    assert resumed == [scope, peer]
    for notify in signals.values():
        assert notify("model", 1) is None
    assert not worker._waiting and worker.stats["resumed"] == 2
    assert db.claim("another", 30).scope.session_id == "third"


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
            notify = remote_wait.get()
            notify("model", 1)
            await deliver.wait()
            ticket = notify("model", -1)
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
    async with scheduler(db, monkeypatch, process, slots=slots, tenant=2) as worker:
        await until(lambda: worker.stats["waiting_model"])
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
async def test_model_and_tool_replies_resume_in_ready_order_before_new_work(
        db, scope, enqueue, monkeypatch):
    tool = replace(scope, session_id="tool")
    blocker = replace(scope, session_id="blocker")
    newcomer = replace(scope, session_id="newcomer")
    gates = {target: asyncio.Event() for target in (scope, tool, blocker)}
    active = asyncio.Event()
    order = []

    async def process(batch):
        target = batch.lease.scope
        if target in (scope, tool):
            signal = remote_wait.get()
            kind = "model" if target == scope else "tool"
            signal(kind, 1)
            await gates[target].wait()
            ticket = signal(kind, -1)
            if ticket:
                await ticket.wait()
        elif target == blocker:
            active.set()
            await gates[target].wait()
        order.append(target)
        db.finish(batch, "completed", {})

    enqueue()
    async with scheduler(db, monkeypatch, process, slots=2) as worker:
        await until(lambda: worker.stats["waiting_model"])
        enqueue(target=tool)
        worker.offer(tool.key)
        await until(lambda: worker.stats["waiting_tool"])
        enqueue(target=blocker)
        worker.offer(blocker.key)
        await until(active.is_set)
        # Consume the second foreground slot with an independent PG claim.
        release = threading.Event()
        reserved = threading.Event()
        reserve = db.reserve

        def hold(*args, **kwargs):
            lease = reserve(*args, **kwargs)
            if lease and lease.scope == newcomer:
                reserved.set()
                assert release.wait(5)
            return lease

        monkeypatch.setattr(db, "reserve", hold)
        enqueue(target=newcomer)
        worker.offer(newcomer.key)
        try:
            await until(reserved.is_set)
            gates[tool].set()
            await until(lambda: worker.stats["resuming"] == 1)
            gates[scope].set()
            await until(lambda: worker.stats["resuming"] == 2)
            gates[blocker].set()
            await until(lambda: len(order) == 3)
            assert order == [blocker, tool, scope]
        finally:
            release.set()
        await until(lambda: len(order) == 4)
    assert order[-1] == newcomer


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
            notify = remote_wait.get()
            notify("tool", 1)
            await deliver.wait()
            ticket = notify("tool", -1)
            if ticket:
                await ticket.wait()
        db.finish(batch, "completed", {})

    enqueue()
    async with scheduler(db, monkeypatch, process, tenant=1) as worker:
        await until(lambda: worker.stats["waiting_tool"])
        enqueue(target=peer)
        enqueue(target=other)
        worker.offer("")
        await until(lambda: len(seen) == 2 and len(worker._running) == 1)
        assert seen == [scope, other]
        deliver.set()
        await until(lambda: len(seen) == 3)
    assert seen == [scope, other, peer]


@pytest.mark.asyncio
@pytest.mark.parametrize("ready", [False, True])
async def test_parked_peer_allows_handoff_but_ready_peer_goes_first(db, scope, enqueue, monkeypatch, ready):
    peer = replace(scope, session_id="peer")
    parked, resume, answered = (asyncio.Event() for _ in range(3))
    order = []
    leases = []

    async def process(batch):
        if batch.lease.scope == peer:
            notify = remote_wait.get()
            notify("model", 1)
            parked.set()
            await resume.wait()
            ticket = notify("model", -1)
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
    async with scheduler(db, monkeypatch, process) as worker:
        try:
            await asyncio.wait_for(parked.wait(), 3)
            enqueue()
            worker.offer(scope.key)
            await asyncio.wait_for(answered.wait(), 4)
        finally:
            resume.set()
    assert order == (["chat", "peer", "chat"] if ready else ["chat", "chat", "peer"])
    assert (leases[0] == leases[1]) is not ready
