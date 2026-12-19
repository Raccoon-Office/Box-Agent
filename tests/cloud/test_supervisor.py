"""One public concurrency budget, independent of the number of local processes."""
import asyncio
import os
import time
from types import SimpleNamespace

import pytest

from box_agent.cloud.supervisor import RunnerPool, layout, process_budget


@pytest.mark.parametrize("total,cpus,expected", [
    (1, 8, [1]), (2, 8, [2]), (3, 8, [3]), (4, 4, [2, 2]),
    (8, 1, [8]), (8, 2, [4, 4]), (8, 8, [2] * 4), (10, 16, [3, 3, 2, 2]),
    (512, 16, [128] * 4),
])
def test_cpu_and_concurrency_only_change_slot_distribution(total, cpus, expected):
    slots = layout(total, 1, 0, cpus)
    assert [s.concurrency for s in slots] == expected
    assert sum(s.grants for s in slots) == 1
    assert not any(s.tenant for s in slots)


@pytest.mark.parametrize("tenant", [1, 2, 3, 5, 64])
def test_tenant_and_grant_limits_are_not_multiplied(tenant):
    slots = layout(11, 3, tenant, 16)
    assert sum(s.concurrency for s in slots) == 11
    assert sum(s.tenant for s in slots) == tenant and all(s.tenant for s in slots)
    assert sum(s.grants for s in slots) == 3


def test_container_quota_and_affinity_limit_usable_cpu(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "cpu_count", lambda: 16)
    monkeypatch.setattr(os, "sched_getaffinity", lambda pid: {1, 2, 3}, raising=False)
    assert process_budget(tmp_path) == 3
    cpu = tmp_path / "cpu"
    cpu.mkdir()
    (cpu / "cpu.cfs_quota_us").write_text("250000")
    (cpu / "cpu.cfs_period_us").write_text("100000")
    assert process_budget(tmp_path) == 2
    (tmp_path / "cpu.max").write_text("50000 100000")
    assert process_budget(tmp_path) == 1
    (tmp_path / "cpu.max").write_text("max 100000")
    assert process_budget(tmp_path) == 3
    (tmp_path / "memory.max").write_text(str(512 * 1024**2))
    assert process_budget(tmp_path) == 1
    (tmp_path / "memory.max").write_text(str(768 * 1024**2))
    assert process_budget(tmp_path) == 2
    (tmp_path / "memory.max").write_text("max")
    assert process_budget(tmp_path) == 3


def test_startup_and_stale_reports_do_not_count_as_ready():
    pool = RunnerPool(layout(5, 1, 0, 16))
    assert pool.ready_count == 0
    now = time.monotonic()
    pool._reports[0] = now - 10, {"processed": 2, "active": 1}
    pool._reports[1] = now, {"processed": 3}
    metrics = pool.metrics()
    assert metrics["worker_processes"] == 2 and metrics["workers_ready"] == 1
    assert metrics["worker_concurrency"] == 5 and metrics["processed"] == 5


@pytest.mark.asyncio
async def test_stop_during_runner_start_does_not_double_signal_or_leave_it_running(monkeypatch):
    pool = RunnerPool(layout(2, 0, 0, 1))
    stopping = asyncio.Event()
    signalled = asyncio.Event()
    sent = []
    calls = []

    async def spawn(*args, **kwargs):
        stopping.set()

        async def wait():
            calls.append("wait")
            return 0

        async def readline():
            await signalled.wait()
            return b"[]\n"

        def write(data):
            sent.append(data)
            signalled.set()

        stdin = SimpleNamespace(write=write, is_closing=lambda: False)
        return SimpleNamespace(stdin=stdin, stdout=SimpleNamespace(readline=readline), returncode=None,
                               kill=lambda: calls.append("kill"), wait=wait)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    await asyncio.wait_for(pool.serve(stopping), 2)
    assert sent == [b"S"]
    assert calls == ["kill", "wait"] and not pool._children
    assert pool.metrics()["worker_restarts"] == 0


@pytest.mark.asyncio
async def test_monitor_failure_stops_pool_instead_of_silently_losing_capacity(monkeypatch):
    async def fail(*args):
        raise RuntimeError("failed monitor")

    pool = RunnerPool(layout(8, 1, 0, 4))
    monkeypatch.setattr(pool, "_watch", fail)
    with pytest.raises(RuntimeError, match="failed monitor"):
        await asyncio.wait_for(pool.serve(asyncio.Event()), 1)
