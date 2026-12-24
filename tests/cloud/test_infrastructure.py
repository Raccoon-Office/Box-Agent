"""Linux opt-in integration tests with independent temporary database."""
import os
import statistics
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from box_agent.cloud.database import SessionStore
from cloud_db import LocalDatabase as Database
from box_agent.cloud.delegation import DelegationStore

pgserver = pytest.importorskip("pgserver")


@pytest.fixture
def infrastructure(tmp_path):
    pg = pgserver.get_server(tmp_path / "pgdata")
    db = Database(pg.get_uri(), pool_size=int(os.getenv("BOX_CLOUD_BENCH_POOL", "3")))
    try:
        yield db, pg
    finally:
        db.close()
        pg.cleanup()


def message(scope, number):
    return dict(schemaVersion=1, eventId=str(number), type="user.message", scope=scope.wire(),
                payload={"text": str(number)})


def test_postgres_resume_consumes_result_and_records_delivery_atomically(infrastructure, scope):
    db, _ = infrastructure
    store = DelegationStore(db)
    db.accept(scope, [("1", message(scope, 1))])
    batch = db.start(db.claim("original", 30), 8)
    params = {"instruction": "report", "deviceId": "managed-01"}
    op, first, _ = store.reserve(batch, "op", "session.start", params)
    assert first
    # Rolling upgrade: a title on a retry must not bypass a pending legacy start.
    assert store.reserve(batch, "another", "session.start", dict(params, title="Report")) == (op, False, None)
    db.finish(batch, "completed", {})
    db.release(batch.lease)

    data = {"operationId": op, "deviceId": "managed-01", "sessionId": "child", "turnId": "turn", "seq": 1}
    receipt = dict(message(scope, 2), type="session.completed", payload=data)
    db.accept(scope, [("2", receipt)])
    early = db.start(db.claim("other", 30), 8)
    assert db.hold_receipt(early, op)
    assert not db.start(early.lease, 8)
    store.resolve(early, op, "session.start", params, {"sessionId": "child", "turnId": "turn", "deviceId": "managed-01", "status": "accepted"})
    current = db.start(early.lease, 8)
    assert current.events == [receipt]
    assert store.observe(current, "session.completed", data)
    assert store.sessions(current.lease)[0]["subject"] == "report"
    for expected in (False, False, True):
        assert db.record_failure(current) is expected
    db.release(current.lease)
    assert db.resume(scope, current.run_id)
    resumed = db.start(db.claim("replacement", 30), 8)
    assert resumed.run_id == current.run_id
    assert store.observe(resumed, "session.completed", data)
    store.observe(resumed, "session.completed", data, read=True)
    assert store.list(resumed.lease)[0]["unreported"]
    db.finish(resumed, "completed", {"text": "done"})
    assert not store.list(resumed.lease)[0]["unreported"]
    assert db.unsent(10)[-1]["event"]["type"] == "completed"
    db.release(resumed.lease)
    assert db.claim("empty", 30) is None


def _measure(db, scope, count, workers, barrier=None, *, flushes=2):
    from box_agent.cloud.database import Tx

    state = threading.local()
    execute = Tx.execute

    def traced(tx, sql, *params):
        if not getattr(state, "measure", False):
            return execute(tx, sql, *params)
        state.count += 1
        if not sql.lstrip().upper().startswith("SELECT"):
            state.mutations += 1
        begin = time.perf_counter()
        try:
            return execute(tx, sql, *params)
        finally:
            state.query_seconds += time.perf_counter() - begin

    def run(index):
        state.measure, state.count, state.query_seconds, state.mutations = True, 0, 0.0, 0
        phases = Counter()
        begin = time.perf_counter()
        last = begin

        def mark(name):
            nonlocal last
            now = time.perf_counter()
            phases[name] += (now - last) * 1000
            last = now

        current = replace(scope, session_id=f"{scope.session_id}-{workers}-{index}")
        db.accept(current, [("1", message(current, index))])
        mark("accept")
        lease = db.reserve(str(index), 30, sid=current.key)
        assert lease is not None
        db.bind_log(lease, 30)
        mark("claim")
        batch = db.start(lease, 8)
        mark("start")
        log = SessionStore(db, lease).open()
        mark("open")
        log.append("turn/start", {"turn": 1})
        log.flush()
        for step in range(1, flushes - 1):
            log.append("request/context", {"turn": 1, "step": step, "model": "mock"})
            log.flush()
        mark("log")
        if os.getenv("BOX_CLOUD_BENCH_BATCH") == "1":
            db.emit_many(batch, [("text", {"delta": "x" * 100}) for _ in range(5)])
        else:
            for _ in range(5):
                db.emit(batch, "text", {"delta": "x" * 100})
        mark("emit")
        log.append("turn/end", {"turn": 1, "reason": {"kind": "completed"}})
        log.flush()
        log.close()
        mark("log")
        db.finish(batch, "completed", {"text": "x" * 500})
        mark("finish")
        db.release(lease)
        mark("release")
        state.measure = False
        phases["total"] = (last - begin) * 1000
        phases["sql_ms"] = state.query_seconds * 1000
        phases["queries"] = state.count
        phases["mutations"] = state.mutations
        return phases

    with pytest.MonkeyPatch.context() as patch, ThreadPoolExecutor(max_workers=workers) as pool:
        patch.setattr(Tx, "execute", traced)
        if barrier:
            barrier.wait(timeout=45)
        started = time.perf_counter()
        cpu = time.process_time()
        rows = list(pool.map(run, range(count)))
        return rows, started, time.perf_counter(), time.process_time() - cpu


def _measure_replica(dsn, scope, count, workers, barrier, mongo_db=None, flushes=2):
    from box_agent.cloud.mongo_log import MongoLog

    backend = MongoLog(os.environ["BOX_CLOUD_TEST_MONGO_URI"], mongo_db) if mongo_db else None
    db = Database(dsn, pool_size=int(os.getenv("BOX_CLOUD_BENCH_POOL", "3")), mongo=backend)
    try:
        return _measure(db, scope, count, workers, barrier, flushes=flushes)
    finally:
        db.close()
        if backend:
            backend.close()


@pytest.mark.skipif(not os.getenv("BOX_CLOUD_BENCH"), reason="set BOX_CLOUD_BENCH to measure transactional path")
def test_postgres_parallel_session_workload(infrastructure, scope):
    import multiprocessing
    from concurrent.futures import ProcessPoolExecutor

    db, _ = infrastructure
    count = int(os.environ["BOX_CLOUD_BENCH"])
    replicas = int(os.getenv("BOX_CLOUD_BENCH_PROCESSES", "1"))
    assert 1 <= replicas <= 16 and count >= replicas
    with db.tx() as tx:
        print("postgres", {k: next(iter(tx.one("SHOW " + k).values())) for k in
                           ("server_version", "fsync", "synchronous_commit", "wal_sync_method")})
    for workers in ((1, 8, 16) if replicas == 1 else (16,)):
        if replicas == 1:
            results = [_measure(db, scope, count, workers)]
        else:
            ctx = multiprocessing.get_context("spawn")
            with ctx.Manager() as manager, ProcessPoolExecutor(replicas, mp_context=ctx) as pool:
                barrier = manager.Barrier(replicas)
                jobs = [
                    pool.submit(_measure_replica, db.pool.conninfo, replace(scope, session_id=f"p{i}"),
                                len(range(i, count, replicas)), len(range(i, workers, replicas)), barrier)
                    for i in range(replicas)
                ]
                results = [job.result() for job in jobs]
        elapsed = max(r[2] for r in results) - min(r[1] for r in results)
        cpu = sum(r[3] for r in results)
        rows = [row for result in results for row in result[0]]
        samples = sorted(row["total"] for row in rows)
        print("means", {k: round(statistics.mean(row[k] for row in rows), 2) for k in rows[0]},
              f"python_cpu={cpu/elapsed:.2f} cores")
        print(f"processes={replicas} workers={workers} samples={count} runs/s={count/elapsed:.1f} "
              f"p50={statistics.median(samples):.1f}ms p95={samples[int(count * .95)]:.1f}ms")
        assert db.claim("final", 10) is None
        with db.tx() as tx:
            recorded = tx.one("SELECT COUNT(*) AS n FROM agent_runs WHERE state='completed'")
            outputs = tx.one("SELECT COUNT(*) AS n FROM agent_outbox")
            assert recorded["n"] == count * ((1, 8, 16).index(workers) + 1 if replicas == 1 else 1)
            assert outputs["n"] == 6 * recorded["n"]
