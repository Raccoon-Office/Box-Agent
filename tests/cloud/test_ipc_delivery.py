"""Regression coverage for direct gateway to runner delivery."""
import asyncio
import json
import time
from collections import Counter
from dataclasses import replace
from types import SimpleNamespace

import pytest

from box_agent.cloud import wakeup
from box_agent.cloud.contracts import encode
from box_agent.cloud.rpc import CloudACPConnection
from box_agent.cloud.supervisor import RunnerChannel, RunnerPool, layout
from box_agent.cloud.transport import Connection, Transport
from test_acp_exchange import packets
from test_control_wakeup import request
from test_output_recovery import replies
from test_reverse_acp import answer
from test_worker import Gate, setup


@pytest.mark.asyncio
async def test_runner_inlines_one_committed_output_per_session_within_report_budget(monkeypatch):
    worker = SimpleNamespace(name="test", stats={}, free=3, changed=asyncio.Event())
    channel = RunnerChannel(worker)
    loop = asyncio.get_running_loop()
    reports = asyncio.Queue()
    monkeypatch.setattr(channel, "_write", lambda data: loop.call_soon_threadsafe(reports.put_nowait, data))
    channel.notify_output("one", "a", "small")
    channel.notify_output("two", "b", "first")
    channel.notify_output("two", "b", "second")
    channel.notify_output("large", "c", "x" * 100000)
    task = asyncio.create_task(channel.report())
    try:
        report = await asyncio.wait_for(reports.get(), 2)
        assert report["publish"] == {"one": ("a", "small"), "two": (None, None), "large": (None, None)}
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        channel.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["gap", "binding", "scope", "floor", "coalesced", "late_duplicate", "next_page"])
async def test_unusable_output_hint_drains_committed_page_in_order(db, scope, case):
    hub = Transport(db)
    sent = []

    async def send(frame):
        sent.append(json.loads(frame))
        if case == "late_duplicate" and len(sent) == 1:
            hub.notify_output(link.sid, link.token, encode(first))
        if case == "next_page" and len(sent) == 1:
            hub.notify_output(link.sid, link.token, encode(db.pending_outputs(link.sid, link.token, 66)[64]))

    link = Connection(hub, dict(scope=scope.wire(), bindingId="id", payerKey="personal"), send)
    link.deadline = time.monotonic() + 30
    hub.links[link.sid] = link
    assert db.bind(scope.user_id, link.token)
    ids = list(range(1, 67)) if case == "next_page" else [1, 2]
    first, second = replies(db, scope, link.token, ids=ids)[:2]
    hint = second if case in ("gap", "next_page") else first
    if case == "scope":
        hint = dict(first, scope=replace(scope, user_id="other").wire())
    hub.notify_output(link.sid, "old" if case == "binding" else link.token, encode(hint))
    if case == "floor":
        link.required = 2
    if case == "coalesced":
        hub.notify_output(link.sid)
    task = asyncio.create_task(link.publish())
    try:
        async with link.progress:
            await asyncio.wait_for(link.progress.wait_for(lambda: link.confirmed == len(ids)), 3)
        assert sent == [dict(jsonrpc="2.0", id=i, result={}) for i in ids]
        assert not db.unsent(1)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_parallel_calls_wait_without_polling_and_only_matched_receipt_wakes(db, scope, batch, monkeypatch):
    conn = CloudACPConnection(db, batch)
    reads = Counter()
    read = conn._read
    loop = asyncio.get_running_loop()
    subscribed = asyncio.Event()

    def observed(op):
        result = read(op)
        reads[op] += 1
        if len(reads) == 2:
            loop.call_soon_threadsafe(subscribed.set)
        return result

    monkeypatch.setattr(conn, "_read", observed)
    calls = {op: asyncio.create_task(conn.ext_method("device/request", request(batch, op))) for op in ("a", "b")}
    try:
        await asyncio.wait_for(subscribed.wait(), 3)
        rpc = {p["params"]["operationId"]: p for p in packets(db)}
        await asyncio.sleep(.25)
        answer(db, scope, 2, rpc["b"], {"device": "b"})
        assert await asyncio.wait_for(calls["b"], 2) == {"device": "b"}
        assert not calls["a"].done()
        answer(db, scope, 3, rpc["a"], {"device": "a"})
        assert await asyncio.wait_for(calls["a"], 2) == {"device": "a"}
        assert reads == {"a": 1, "b": 1}
    finally:
        for t in calls.values():
            t.cancel()
        await asyncio.gather(*calls.values(), return_exceptions=True)


@pytest.mark.asyncio
async def test_runner_fences_stale_messages_and_preserves_critical_pipe_capacity(db, batch):
    worker = setup(db, Gate())
    channel = RunnerChannel(worker)
    pool = RunnerPool(layout(2, 0, 0, 1))
    pool._names[0] = worker.name
    lease = replace(batch.lease, binding="current", worker=worker.name)
    sid = lease.key
    worker._revoked[lease] = asyncio.Event()
    size = 0
    sent = []

    async def drain():
        nonlocal size
        size = 0

    def write(data):
        sent.append(json.loads(data))
        channel._command(*sent[-1])

    pipe = SimpleNamespace(is_closing=lambda: False, write=write, drain=drain,
                           transport=SimpleNamespace(get_write_buffer_size=lambda: size))
    pool._children[0] = SimpleNamespace(stdin=pipe)
    try:
        with wakeup.listen(sid, lease) as box:
            for owner, binding, epoch in [("old", "current", lease.epoch), (worker.name, "old", lease.epoch),
                                          (worker.name, "current", lease.epoch - 1)]:
                pool.dispatch(sid, owner, binding, epoch, "control", {"id": "stale"})
            assert not box.is_set()
            pool.dispatch(sid, worker.name, "current", lease.epoch, "control", {"id": "active"})
            await asyncio.wait_for(wakeup.wait(box), 1)
            assert box.drain() == [{"id": "active"}]
            pool.dispatch(sid, worker.name, "current", lease.epoch, "control", {"data": "x" * 65536})
            assert sent[-1] == ["control", sid] and box.drain() is None
            size = 65536
            pool.dispatch(sid, worker.name, "current", lease.epoch, "control", {})
            assert 0 in pool._repair
            assert pool._command(0, "result", 4, "sent")
            size = 262144
            await pool.detach(sid, "current")
            assert worker._revoked[lease].is_set()
    finally:
        channel.close()
        await worker.application.api.close()


@pytest.mark.parametrize("tenant", [0, 2])
def test_fifo_prefers_warm_runner_only_without_quotas_or_extra_wait(tenant, monkeypatch):
    pool = RunnerPool(layout(4, 0, tenant, 2))
    dispatched = []
    monkeypatch.setattr(pool, "_command", lambda i, *args: dispatched.append((i, args)) or True)
    pool._reports = {i: (time.monotonic(), {}) for i in (0, 1)}
    pool._free = {0: 2, 1: 2}
    pool.offer("same", binding="b")
    pool.offer("same", binding="b")
    assert [i for i, args in dispatched if args[0] == "run"] == [0, 1 if tenant else 0]
    pool._free = {0: 0, 1: 1}
    pool.offer("same", binding="b")
    assert dispatched[-1] == (1, ("run", "same", "b"))


@pytest.mark.asyncio
async def test_queued_work_still_repairs_output_and_deferred_work_remains_eligible(db, batch):
    worker = setup(db, Gate())
    sid = batch.lease.key
    try:
        worker._deferred[sid] = ("binding", ("saturated",))
        assert not worker.queued(sid)
        db.finish(batch, "completed", {"text": "ok"})
        db.release(batch.lease)
        assert db.recovery_scopes(local_sids=(sid,), queued=frozenset([sid])) == [batch.lease.scope]
        db.mark_sent(db.unsent(10))
        with db.tx() as tx:
            tx.execute("UPDATE agent_sessions SET ready=0 WHERE sid=?", sid)
        assert db.recovery_scopes(local_sids=(sid,), queued=frozenset([sid])) == []
        assert db.recovery_scopes(local_sids=(sid,)) == [batch.lease.scope]
    finally:
        await worker.application.api.close()


@pytest.mark.asyncio
async def test_idle_monitor_needs_no_pg_until_explicit_repair(db, batch, monkeypatch):
    from box_agent.agent_run import InactiveRunError
    from box_agent.cloud.context import RunContext
    from test_runtime import Model, host

    async def cancel():
        raise InactiveRunError()

    def forbidden(*args):
        pytest.fail("a delivered control must not require a database scan")

    monkeypatch.setattr(db, "controls", forbidden)
    runtime = host(db, Model())
    lease = batch.lease
    with wakeup.listen(lease.key, lease) as changed:
        monitor = asyncio.create_task(runtime._control(
            SimpleNamespace(batch=batch), SimpleNamespace(cancel=cancel), RunContext(), {},
            asyncio.Queue(), changed=changed, initial=[]))
        await asyncio.sleep(.32)
        assert not monitor.done()
        wakeup.deliver(lease.key, lease.binding, lease.epoch, "control", dict(
            type="run.cancel", payload={"runId": batch.run_id}, schemaVersion=1,
            scope=lease.scope.wire(), eventId="stop"))
        await asyncio.wait_for(monitor, 2)
