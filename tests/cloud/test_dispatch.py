"""Cloud dispatch hints are advisory, bounded, and separate from control delivery."""
import asyncio
from types import SimpleNamespace

import pytest

from box_agent.cloud import wakeup
from box_agent.cloud.supervisor import RunnerPool, layout
from test_worker import Gate, setup


@pytest.mark.asyncio
async def test_full_instance_routes_control_without_an_extra_execution_slot(db, scope):
    worker = setup(db, Gate())
    try:
        worker.concurrency = 1
        assert worker.offer(scope.key) and worker.offer(scope.key)
        assert not worker.offer("a" * 64)
        assert worker.free == 0 and len(worker._hints) == 1
        with wakeup.listen(scope.key) as event:
            assert worker.offer(scope.key, True)
            assert event.is_set() and worker.free == 0
    finally:
        await worker.application.api.close()


def test_parent_uses_live_capacity_and_addresses_controls_to_the_current_owner():
    import time

    pool = RunnerPool(layout(4, 0, 0, 4))
    sent = [[], []]
    for i, name in enumerate(("first", "second")):
        pipe = SimpleNamespace(is_closing=lambda: False, write=sent[i].append,
                               transport=SimpleNamespace(get_write_buffer_size=lambda: 0))
        pool._children[i] = SimpleNamespace(stdin=pipe)
        pool._reports[i] = time.monotonic(), {}
        pool._free[i] = 1
        pool._names[i] = name
    assert pool.offer("a" * 64) and pool.offer("b" * 64)
    assert not pool.offer("c" * 64)
    assert pool.offer("d" * 64, "second") and not pool.offer("d" * 64, "former")
    assert sent == [[b"T" + b"a" * 64], [b"T" + b"b" * 64, b"C" + b"d" * 64]]
    pool._reports[0] = time.monotonic() - 6, {}
    assert not pool.offer("e" * 64, "first")


@pytest.mark.asyncio
async def test_direct_wakeup_and_lost_hint_recover_with_the_same_scheduler(db, scope, enqueue, monkeypatch):
    worker = setup(db, Gate())
    worker.concurrency = 1
    calls = []
    idle = asyncio.Event()
    completed = asyncio.Event()
    original = db.reserve
    loop = asyncio.get_running_loop()

    def reserve(*args, **kwargs):
        lease = original(*args, **kwargs)
        calls.append(kwargs.get("sid"))
        if not lease:
            loop.call_soon_threadsafe(idle.set)
        return lease

    async def process(lease, **kwargs):
        batch = db.start(lease, 1)
        db.finish(batch, "completed", {})
        db.release(lease)
        completed.set()

    monkeypatch.setattr(db, "reserve", reserve)
    monkeypatch.setattr(worker, "_owned", process)
    task = asyncio.create_task(worker._schedule())
    try:
        await asyncio.wait_for(idle.wait(), 2)
        await asyncio.sleep(.17)
        assert calls == [None]
        idle.clear()
        enqueue()
        assert worker.offer(scope.key)
        await asyncio.wait_for(completed.wait(), 2)
        assert calls[1] == scope.key
        await asyncio.wait_for(idle.wait(), 2)
        completed.clear()
        enqueue()  # No IPC notification. Recover from the durable queue.
        await asyncio.wait_for(completed.wait(), 3)
        assert calls[-1] is None and worker.stats["claims"] == 2
    finally:
        worker.stopping.set()
        worker._capacity.set()
        await asyncio.wait_for(task, 2)
        await worker.application.api.close()


@pytest.mark.asyncio
async def test_oldest_work_gets_a_turn_during_continuous_local_traffic(db, monkeypatch):
    worker = setup(db, Gate())
    calls = []

    def reserve(*args, sid=None, **kwargs):
        calls.append(sid)
        return None

    monkeypatch.setattr(db, "reserve", reserve)
    worker.concurrency = 16
    for i in range(12):
        worker.offer(f"{i:064x}")
    task = asyncio.create_task(worker._schedule())
    try:
        for _ in range(200):
            if len(calls) >= 13:
                break
            await asyncio.sleep(.01)
        assert calls[8] is None and sum(s is not None for s in calls) == 12
    finally:
        worker.stopping.set()
        worker._capacity.set()
        await asyncio.wait_for(task, 2)
        await worker.application.api.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrency,tenant,extra", [(3, 1, 0), (1, 0, 2)])
async def test_simultaneous_permission_answers_resume_one_at_a_time(
        db, scope, enqueue, monkeypatch, concurrency, tenant, extra):
    from dataclasses import replace

    from box_agent.acp_content import ask_device_grant
    from box_agent.cloud.rpc import RedisACPConnection

    worker = setup(db, Gate())
    worker.concurrency, worker.tenant_concurrency, worker.grant_slots = concurrency, tenant, extra
    answers = asyncio.Event()
    waiting = asyncio.Queue()
    resumed = asyncio.Queue()
    release = asyncio.Queue()

    async def answer(self, operation, deadline):
        waiting.put_nowait(self.batch.lease.key)
        await answers.wait()
        return {"outcome": {"outcome": "selected", "optionId": "decline"}}

    async def process(batch):
        await ask_device_grant(RedisACPConnection(db, batch), batch.lease.scope.session_id,
                               "en", "d1", "desktop", "execute")
        resumed.put_nowait(batch.lease.key)
        await release.get()
        db.finish(batch, "completed", {})

    monkeypatch.setattr(RedisACPConnection, "_wait", answer)
    monkeypatch.setattr(worker.application, "process", process)
    for i in range(3):
        enqueue(target=replace(scope, session_id=f"session-{i}"))
    task = asyncio.create_task(worker._schedule())
    try:
        expected = {await asyncio.wait_for(waiting.get(), 3) for _ in range(3)}
        answers.set()
        for _ in range(3):
            expected.remove(await asyncio.wait_for(resumed.get(), 3))
            await asyncio.sleep(.035)
            assert resumed.empty()
            release.put_nowait(True)
        assert worker.stats["waiting_grants"] == 0
    finally:
        worker.stopping.set()
        worker._capacity.set()
        answers.set()
        for _ in range(3):
            release.put_nowait(True)
        await asyncio.wait_for(task, 3)
        await worker.application.api.close()


@pytest.mark.asyncio
async def test_worker_heartbeat_does_not_queue_behind_the_database_pool(monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from box_agent.cloud import supervisor

    loop = asyncio.get_running_loop()
    blocked = threading.Event()
    received = asyncio.Event()
    worker = SimpleNamespace(name="test", free=1, stats={}, changed=asyncio.Event(), published=asyncio.Event())
    pool = ThreadPoolExecutor(max_workers=1)
    loop.set_default_executor(pool)
    slow_call = loop.run_in_executor(None, blocked.wait, 5)

    def report(*args, **kwargs):
        loop.call_soon_threadsafe(received.set)

    monkeypatch.setattr(supervisor, "print", report, raising=False)
    task = asyncio.create_task(supervisor.report(worker))
    try:
        await asyncio.wait_for(received.wait(), 2)
        assert not slow_call.done()
    finally:
        blocked.set()
        await slow_call
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_postgres_saturated_tenant_reconciles_a_stop_without_starting_queued_chat(tmp_path, scope):
    from box_agent.cloud.database import Database
    from test_lease_reuse import pending_stop

    pg = pytest.importorskip("pgserver").get_server(tmp_path / "dispatch")
    db = Database(pg.get_uri())
    worker = setup(db, Gate())
    api = worker.application.api

    def chat(number):
        event = dict(schemaVersion=1, eventId=str(number), type="user.message", scope=scope.wire(),
                     payload={"text": str(number)})
        db.accept(scope, [(str(number), event)])
        return event

    try:
        chat(1)
        batch = db.start(db.claim("first", 30), 1)
        store = pending_stop(db, batch, transferred=True)
        second = chat(2)
        api.receipts[scope.key, "stop"] = {"accepted": True}
        full = (scope.tenant_id,)
        lease = db.reserve("control", 30, saturated=full, sid=scope.key)
        assert lease and db.reserve("racing", 30) is None
        await worker.coordinator.run(lease, max_batches=4)
        assert api.recoveries == ["stop"]
        assert store.child(lease, "op")["status"] == "cancellation_pending"
        db.release(lease)
        assert db.reserve("full", 30, saturated=full) is None
        lease = db.reserve("free", 30, sid=scope.key)
        assert db.start(lease, 1).events == [second]
        db.release(lease)
    finally:
        await api.close()
        db.close()
        pg.cleanup()
