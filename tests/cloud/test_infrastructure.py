"""Linux opt-in integration tests with independent temporary database and Redis."""
import asyncio
import json
import os
import statistics
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from box_agent.cloud.database import Database, LostLease, SessionStore
from box_agent.cloud.delegation import DelegationStore
from box_agent.cloud.transport import EventSource

pgserver = pytest.importorskip("pgserver")
redislite = pytest.importorskip("redislite")
redis = pytest.importorskip("redis.asyncio")


@pytest.fixture
def infrastructure(tmp_path):
    pg = pgserver.get_server(tmp_path / "pgdata")
    server = redislite.Redis()
    db = Database(pg.get_uri(), pool_size=int(os.getenv("BOX_CLOUD_BENCH_POOL", "3")))
    try:
        yield db, server
    finally:
        db.close()
        server.shutdown()
        pg.cleanup()


def message(scope, number):
    return dict(schemaVersion=1, eventId=str(number), type="user.message", scope=scope.wire(),
                payload={"text": str(number)})


@pytest.mark.asyncio
async def test_assistant_stream_is_ordered_per_session_and_independent_of_gateway(infrastructure, scope):
    from test_acp_relay import prompt, route

    db, server = infrastructure
    other = replace(scope, session_id="sibling")
    async with redis.Redis(unix_socket_path=server.socket_file, decode_responses=True) as client:
        first, second = (EventSource(client, db, shards=1) for _ in range(2))
        root = first.root(0)
        gateway = "cloudagent:{users:user}:acp:stdin"
        ordinary = await client.xadd(gateway, {"packet": "ordinary-session"})
        for n in range(12):
            await first.enqueue_packet(route(scope, n, payerKey="personal"), prompt(scope, n))
        assert await first.receive(3) == 3
        await first.enqueue_packet(route(other, 20, payerKey="personal"), prompt(other, 20, sessionId="wrong"))
        stream = f"{root}:in:{scope.key}"
        # A newly arriving peer cannot jump ahead of a session awaiting its next page.
        assert await second.receive(3) == 3
        assert await client.xlen(stream) == 6 and await client.xlen(f"{root}:in:{other.key}") == 1
        assert await client.zcard(root + ":ready") == 2
        for _ in range(3):
            await asyncio.gather(first.receive(3), second.receive(3))
        assert await client.zcard(root + ":ready") == 0
        assert await client.xlen(stream) == 0
        lease = db.claim("first", 15)
        assert lease.scope == scope and db.claim("second", 15) is None
        batch = db.start(lease, 16)
        assert [e["acp"]["turnId"] for e in batch.events] == [f"T{n}" for n in range(12)]
        db.emit(batch, "text", {"delta": "shared reply"})
        db.finish(batch, "completed", {"text": "shared reply"})
        db.release(lease)
        await asyncio.gather(first.publish(), second.publish())
        output = await client.xrange(root + ":out")
        packets = [(json.loads(row["route"]), json.loads(row["packet"])) for _, row in output]
        mine = [(r, p) for r, p in packets if r["scope"] == scope.wire()]
        assert [r["sequence"] for r, _ in mine] == list(range(1, 14))
        assert mine[0][1]["method"] == "session/update"
        assert [p["id"] for _, p in mine[1:]] == [f"web/{n}" for n in range(12)]
        assert any(p.get("error", {}).get("code") == -32602 for _, p in packets)
        assert await client.xrange(gateway) == [(ordinary, {"packet": "ordinary-session"})]
        assert not await client.exists(gateway.replace("stdin", "stdout"))


@pytest.mark.asyncio
async def test_reverse_response_received_by_a_different_process_owner(infrastructure, scope):
    from box_agent.cloud.rpc import RedisACPConnection
    from test_acp_relay import prompt, route

    db, server = infrastructure
    peer = Database(db.pool.conninfo)
    try:
        async with redis.Redis(unix_socket_path=server.socket_file, decode_responses=True) as client:
            sender, receiver = (EventSource(client, store, shards=1) for store in (db, peer))
            await sender.enqueue_packet(route(scope, 1, payerKey="personal"), prompt(scope, 1))
            assert await receiver.receive() == 1
            lease = db.claim("owner", 15)
            batch = db.start(lease, 1)
            connection = RedisACPConnection(db, batch)
            call = asyncio.create_task(connection.ext_method("device/request", dict(
                version=1, sessionId=scope.session_id, operation="list", operationId="discover", args={})))
            async with asyncio.timeout(5):
                while not await receiver.publish():
                    await asyncio.sleep(.02)
            (_, fields), = await client.xrange(sender.root(0) + ":out")
            packet = json.loads(fields["packet"])
            assert packet["method"] == "_device/request"
            await sender.enqueue_packet(route(scope, 2, source="system"), dict(
                jsonrpc="2.0", id=packet["id"], result={"devices": []}))
            assert await receiver.receive() == 1
            assert await asyncio.wait_for(call, 3) == {"devices": []}
            db.finish(batch, "completed", {})
            db.release(lease)
            assert peer.claim("no-echo", 10) is None
    finally:
        peer.close()


@pytest.mark.asyncio
async def test_postgres_redis_replay_fencing_and_output_retries(infrastructure, scope):
    from test_acp_relay import prompt, route

    db, server = infrastructure
    async with redis.Redis(unix_socket_path=server.socket_file, decode_responses=True) as client:
        source = EventSource(client, db, shards=2)
        root = source.root(source.shard(scope.key))
        for n in [0, 1, 2, 3, 4, 0]:
            if n == 2:
                await client.xadd(f"{root}:in:{scope.key}", {"packet": b"\xff", "route": "{}"})
            await source.enqueue_packet(dict(route(scope, n, payerKey="p"), eventId=str(n)), prompt(scope, n))
        await client.xadd(f"{root}:in:{scope.key}", {"event": json.dumps(message(scope, 91))})
        assert await source.receive() == 8
        assert await client.xlen(root + ":rejected") == 2
        assert await source.receive() == 0
        with ThreadPoolExecutor(max_workers=16) as pool:
            leases = list(pool.map(lambda i: db.claim(str(i), 20), range(32)))
        assert len([l for l in leases if l]) == 1
        lease = next(l for l in leases if l)
        batch = db.start(lease, 10)
        assert batch.request()["inputIds"] == list("01234")
        first = SessionStore(db, lease).open()
        first.append("turn/start", {"turn": 1})
        first.flush()
        first.close()
        db.renew(lease, -1)
        new = db.claim("replacement", 20)
        with pytest.raises(LostLease):
            db.emit(batch, "text", {"delta": "stale"})
        assert SessionStore(db, new).open().events[0]["type"] == "turn/start"
        batch = db.start(new, 10)
        with pytest.raises(KeyError):
            db.emit_many(batch, [("text", {"delta": "draft"}), ("tool.start", {})])
        db.emit(batch, "text", {"delta": "ok"})
        db.finish(batch, "completed", {"text": "ok"})
        db.release(new)
        await asyncio.gather(source.publish(), source.publish())
        stream = source.root(source.shard(scope.key)) + ":out"
        output = [(json.loads(r["route"]), json.loads(r["packet"])) for _, r in await client.xrange(stream)]
        assert [r["sequence"] for r, _ in output] == list(range(1, 7))
        assert [p["id"] for _, p in output[1:]] == [f"web/{n}" for n in range(5)]
        assert not db.unsent(5)
        db.accept(scope, [("9", message(scope, 0))])
        assert db.claim("duplicate", 20) is None
        db.accept(scope, [("10", message(scope, 10))])
        later = db.start(db.claim("followup", 20), 5)
        group = db.emit_many(later, [("text", {"delta": "next"}), ("usage", {"totalTokens": 2})])
        assert [(e["sequence"], e["event"]["sequence"]) for e in group] == [(7, 1), (8, 2)]
        assert db.controls(later) == []
        for stale_read in (lambda: db.controls(batch), lambda: db.check(new), SessionStore(db, new).open):
            with pytest.raises(LostLease):
                stale_read()
        db.finish(later, "completed", {})
        db.release(later.lease)


@pytest.mark.asyncio
async def test_ask_user_redis_restart_and_two_clients_submit_the_same_card(infrastructure, scope):
    from test_acp_relay import prompt, route
    from test_ask_user import ask
    from test_runtime import Model
    from test_worker import setup

    db, server = infrastructure
    peer = Database(db.pool.conninfo)
    model = Model()
    model.responses = [ask(), "PDF selected"]
    workers = [setup(store, model) for store in (db, peer)]
    try:
        async with redis.Redis(unix_socket_path=server.socket_file, decode_responses=True) as client:
            sender, receiver = (EventSource(client, store, shards=1) for store in (db, peer))
            await sender.enqueue_packet(route(scope, 1, payerKey="p"), prompt(scope, 1))
            assert await sender.receive() == 1 and await workers[0].once()
            workers[0].runtime.cache.evict(all_logs=True)
            assert await receiver.publish() == 3
            stream = sender.root(0) + ":out"
            packets = [json.loads(row["packet"]) for _, row in await client.xrange(stream)]
            raw = packets[1]["params"]["update"]["rawOutput"]
            assert raw["status"] == "waiting"
            for number, selected in ((2, "pdf"), (3, "doc")):
                meta = {"turnId": f"T{number}", "userDecision": {
                    "requestId": raw["requestId"], "decisionKind": raw["decisionKind"],
                    "toolCallId": "choose", "selectedOptionId": selected, "trigger": "user"}}
                await sender.enqueue_packet(route(scope, number, payerKey="p"), prompt(scope, number, _meta=meta))
            assert await receiver.receive() == 2
            assert await workers[1].once() and not await workers[0].once()
            assert len(model.requests) == 2 and "PDF" in model.requests[-1][0][-1].content
            await sender.publish()
            packets = [json.loads(row["packet"]) for _, row in await client.xrange(stream)]
            replies = {p["id"]: p for p in packets if "id" in p}
            assert replies["web/2"]["result"]["stopReason"] == "end_turn"
            assert replies["web/3"]["error"]["code"] == -32602
            assert sum("PDF selected" in str(p) for p in packets) == 1
    finally:
        for worker in workers:
            worker.runtime.cache.evict(all_logs=True)
            await worker.application.api.close()
        peer.close()


@pytest.mark.asyncio
async def test_delegated_card_and_reply_use_main_redis_stream_across_instances(infrastructure, scope):
    from box_agent.cloud.application import AssistantApplication
    from box_agent.cloud.worker import Worker
    from test_acp_relay import prompt, route
    from test_delegated_ask import choice
    from test_reverse_acp import SupportingServices, accepted, delegate
    from test_runtime import Model, host

    db, server = infrastructure
    peer, model = Database(db.pool.conninfo), Model()
    workers = [Worker(AssistantApplication(SupportingServices(store), host(store, model))) for store in (db, peer)]
    pending = None
    try:
        start = await delegate(db, scope, workers[0], model)
        async with redis.Redis(unix_socket_path=server.socket_file, decode_responses=True) as client:
            sender, receiver = (EventSource(client, store, shards=1) for store in (db, peer))
            stream = sender.root(0) + ":out"

            async def frames():
                await sender.publish()
                return [json.loads(fields["packet"]) for _, fields in await client.xrange(stream)]

            event = dict(accepted(start), operationId=start["params"]["operationId"], seq=1,
                         status="waiting_input", inputRequest=choice())
            await sender.enqueue_packet(route(scope, 4, payerKey="p", source="system"), dict(
                jsonrpc="2.0", id="device/4", method="_device/event",
                params=dict(version=1, sessionId=scope.session_id, event=event)))
            assert await receiver.receive() == 1 and await workers[1].once()
            workers[1].runtime.cache.evict(all_logs=True)
            [params] = [p["params"] for p in await frames() if p.get("params", {}).get("update", {})
                        .get("rawOutput", {}).get("type") == "user_decision_request"]
            assert params["sessionId"] == scope.session_id
            card = params["update"]
            decision = dict(requestId=card["rawOutput"]["requestId"], toolCallId=card["toolCallId"],
                            decisionKind="delivery_format", selectedOptionId="pdf", trigger="user")
            await receiver.enqueue_packet(route(scope, 5, payerKey="p"), prompt(
                scope, 5, _meta={"turnId": "T5", "userDecision": decision}))
            assert await sender.receive() == 1
            pending = asyncio.create_task(workers[0].once())
            async with asyncio.timeout(6):
                while not (commands := [p for p in await frames()
                                        if p.get("params", {}).get("operation") == "input.respond"]):
                    await asyncio.sleep(.02)
            [command] = commands
            assert command["params"]["args"]["userDecision"]["requestId"] == "local-id"
            assert command["params"]["args"]["parentOperationId"] == event["operationId"]
            await sender.enqueue_packet(route(scope, 6, source="system"),
                                        dict(jsonrpc="2.0", id=command["id"], result={"applied": True}))
            assert await receiver.receive() == 1 and await asyncio.wait_for(pending, 5)
            reply = next(p for p in await frames() if p.get("id") == "web/5")
            assert reply["result"]["stopReason"] == "end_turn" and len(model.requests) == 3
    finally:
        if pending:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        for worker in workers:
            worker.runtime.cache.evict(all_logs=True)
            await worker.application.api.close()
        peer.close()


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
        lease = db.claim(str(index), 30)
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


def test_high_sequence_output_precedes_new_conversations(infrastructure, scope):
    db, _ = infrastructure
    db.accept(scope, [("1", message(scope, 1))])
    batch = db.start(db.claim("old", 30), 8)
    db.emit_many(batch, [("text", {"delta": "progress"}) for _ in range(70)])
    db.mark_sent(db.unsent(69))
    for i in range(4):
        new = replace(scope, session_id=f"new-{i}")
        db.accept(new, [("1", message(new, i))])
        peer = db.start(db.claim("next", 30), 8)
        db.emit(peer, "text", {"delta": "new"})
    assert [row["sequence"] for row in db.unsent(5)] == [70, 1, 1, 1, 1]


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
