"""Cloud dispatch hints are advisory, bounded, and separate from control delivery."""
import asyncio
import json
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
        assert not worker.offer("")
        assert worker.offer("a" * 64)
        assert worker.free == 0 and len(worker._hints) == 2
        for i in range(1022):
            assert worker.offer(str(i))
        assert not worker.offer("overflow")
        with wakeup.listen(scope.key) as event:
            assert worker.offer(scope.key, True)
            assert event.is_set() and worker.free == 0
        worker._hints.popitem()
        worker._deferred["blocked"] = (None, ("tenant",))
        assert worker.offer("other") and not worker._deferred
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
    assert pool.offer("a", binding="one") and pool.offer("b", binding="two")
    assert pool.offer("c", binding="three")
    assert pool.offer("d", "second", binding="four") and not pool.offer("d", "former", binding="four")
    assert [list(map(json.loads, pipe)) for pipe in sent] == [
        [["run", "a", "one"], ["backlog", True]],
        [["run", "b", "two"], ["backlog", True], ["control", "d"]]]
    pool._free[0] = 1
    pool._dispatch()
    assert json.loads(sent[0][-2]) == ["run", "c", "three"]
    assert all(json.loads(pipe[-1]) == ["backlog", False] for pipe in sent)
    pool._reports[0] = time.monotonic() - 6, {}
    assert not pool.offer("e", "first", binding="five")


@pytest.mark.asyncio
async def test_only_local_notifications_trigger_a_targeted_reservation(db, scope, enqueue, monkeypatch):
    worker = setup(db, Gate())
    calls = []
    completed = asyncio.Event()
    original = db.reserve

    def reserve(*args, **kwargs):
        calls.append(kwargs["sid"])
        return original(*args, **kwargs)

    async def process(lease, **kwargs):
        batch = db.start(lease, 1)
        db.finish(batch, "completed", {})
        db.release(lease)
        completed.set()

    monkeypatch.setattr(db, "reserve", reserve)
    monkeypatch.setattr(worker, "_owned", process)
    task = asyncio.create_task(worker._schedule())
    try:
        enqueue()
        await asyncio.sleep(.17)
        assert not calls
        assert worker.offer(scope.key)
        await asyncio.wait_for(completed.wait(), 2)
        assert calls == [scope.key]
        completed.clear()
        enqueue()
        await asyncio.sleep(.05)
        assert not completed.is_set() and calls == [scope.key]
        worker.offer(scope.key)
        await asyncio.wait_for(completed.wait(), 2)
        assert calls == [scope.key, scope.key] and worker.stats["claims"] == 2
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
            if len(calls) >= 12:
                break
            await asyncio.sleep(.01)
        assert calls == [f"{i:064x}" for i in range(12)]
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
    from box_agent.cloud.rpc import CloudACPConnection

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
        await ask_device_grant(CloudACPConnection(db, batch), batch.lease.scope.session_id,
                               "en", "d1", "desktop", "execute")
        resumed.put_nowait(batch.lease.key)
        await release.get()
        db.finish(batch, "completed", {})

    monkeypatch.setattr(CloudACPConnection, "_wait", answer)
    monkeypatch.setattr(worker.application, "process", process)
    for i in range(3):
        target = replace(scope, session_id=f"session-{i}")
        enqueue(target=target)
        worker.offer(target.key)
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

    channel = supervisor.RunnerChannel(worker)
    monkeypatch.setattr(channel, "_write", report)
    task = asyncio.create_task(channel.report())
    try:
        await asyncio.wait_for(received.wait(), 2)
        assert not slow_call.done()
    finally:
        blocked.set()
        await slow_call
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        channel.close()


@pytest.mark.asyncio
async def test_postgres_saturated_tenant_reconciles_a_stop_without_starting_queued_chat(tmp_path, scope):
    from cloud_db import LocalDatabase as Database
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
        assert lease and db.reserve("racing", 30, sid=scope.key) is None
        await worker.coordinator.run(lease, max_batches=4)
        assert api.recoveries == ["stop"]
        assert store.child(lease, "op")["status"] == "cancellation_pending"
        db.release(lease)
        assert db.reserve("full", 30, sid=scope.key, saturated=full) is None
        lease = db.reserve("free", 30, sid=scope.key)
        assert db.start(lease, 1).events == [second]
        db.release(lease)
    finally:
        await api.close()
        db.close()
        pg.cleanup()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["reserving", "binding", "running"])
async def test_detaching_a_connection_revokes_only_the_matching_lease(
        db, scope, enqueue, monkeypatch, phase):
    import threading

    worker = setup(db, Gate())
    binding = "current"
    assert db.bind(scope.user_id, binding)
    entered, released = asyncio.Event(), asyncio.Event()
    resume = threading.Event()
    loop = asyncio.get_running_loop()
    action_release = "abandon_reservation" if phase == "reserving" else "release"
    original_release = getattr(db, action_release)
    processed = []

    def release(*args, **kwargs):
        ready = original_release(*args, **kwargs)
        loop.call_soon_threadsafe(released.set)
        return ready

    async def process(batch):
        processed.append(batch.lease.binding)
        entered.set()
        await asyncio.Event().wait()

    if phase != "running":
        action = "reserve" if phase == "reserving" else "bind_log"
        original = getattr(db, action)

        def hold(*args, **kwargs):
            result = original(*args, **kwargs)
            loop.call_soon_threadsafe(entered.set)
            assert resume.wait(5)
            return result

        monkeypatch.setattr(db, action, hold)
    monkeypatch.setattr(db, action_release, release)
    monkeypatch.setattr(worker.application, "process", process)
    transport = SimpleNamespace(binding=lambda sid: binding, notify_output=lambda sid: None)
    serving = asyncio.create_task(worker.serve(transport))
    try:
        await asyncio.sleep(0)
        enqueue()
        transport.on_admit(scope.key, "", True, False)
        transport.on_detach(scope.key, "old")
        await asyncio.wait_for(entered.wait(), 3)
        assert not released.is_set()
        transport.on_detach(scope.key, binding)
        resume.set()
        await asyncio.wait_for(released.wait(), 3)
        assert processed == ([binding] if phase == "running" else [])
        assert not worker._hints and not worker.stats["run_failures"]
    finally:
        resume.set()
        worker.stopping.set()
        await asyncio.wait_for(serving, 5)
        await worker.application.api.close()
