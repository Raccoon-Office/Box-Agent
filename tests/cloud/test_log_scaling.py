"""Equal-concurrency lifecycle benchmark. Isolated PostgreSQL and MongoDB only."""
import multiprocessing
import os
import statistics
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace

import pytest

from test_infrastructure import _measure_replica, infrastructure as infrastructure
from test_mongo_log import store as store


@pytest.mark.skipif(not os.getenv("BOX_CLOUD_SCALE_RUNS"), reason="opt-in process scaling benchmark")
def test_fixed_total_concurrency(infrastructure, store, scope):
    count = int(os.environ["BOX_CLOUD_SCALE_RUNS"])
    assert count >= 8
    db, _ = infrastructure
    ctx = multiprocessing.get_context("spawn")
    expected = 0
    with ctx.Manager() as manager, ProcessPoolExecutor(4, mp_context=ctx) as pool:
        for processes in (1, 2, 4):
            for name, database in (("sql", None), ("mongo", store._heads.database.name)):
                for flushes in (2, 16):
                    barrier = manager.Barrier(processes)
                    jobs = [
                        pool.submit(_measure_replica, db.pool.conninfo,
                                    replace(scope, session_id=f"{name}-{processes}-{flushes}-{i}"),
                                    len(range(i, count, processes)), 8 // processes, barrier, database, flushes)
                        for i in range(processes)
                    ]
                    results = [job.result(timeout=120) for job in jobs]
                    seconds = max(r[2] for r in results) - min(r[1] for r in results)
                    cpu = sum(r[3] for r in results)
                    rows = [row for r in results for row in r[0]]
                    times = sorted(row["total"] for row in rows)
                    assert len(times) == count
                    assert db.reserve("probe", 10, sid=scope.key) is None
                    expected += count
                    with db.tx() as tx:
                        assert tx.one("SELECT COUNT(*) AS n FROM agent_runs WHERE state='completed'")["n"] == expected
                        assert tx.one("SELECT COUNT(*) AS n FROM agent_outbox")["n"] == 6 * expected
                    print(f"{name} processes={processes} workers=8 flushes={flushes} samples={count} "
                          f"runs/s={count/seconds:.2f} p50={statistics.median(times):.1f}ms "
                          f"p95={times[int(count * .95)]:.1f}ms cpu={cpu/seconds:.2f} "
                          f"log_ms={statistics.mean(r['log'] for r in rows):.1f}", flush=True)
