"""Opt in with BOX_CLOUD_PRESSURE=40 and BOX_CLOUD_TEST_MONGO_URI, run pytest -s.

The private PG cluster and Redis serve both the service and the simulated peer.
Observe PG from another database. Sample Redis with two INFO commands per boundary.
Throughput ends at the last validated client ACK, before delayed PG stats sampling.
"""
import asyncio
import json
import math
import os
import time
from collections import Counter
from contextlib import AsyncExitStack
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from test_mongo_log import store as store
from tests.cloud import scheduler_trace

pytestmark = pytest.mark.skipif(not os.getenv("BOX_CLOUD_PRESSURE"), reason="opt-in scheduler benchmark")

_PG_COUNTERS = "xact_commit, xact_rollback, tup_inserted, tup_updated, tup_deleted"
_NET = ("total_commands_processed", "total_net_input_bytes", "total_net_output_bytes")
# In this prompt-only workload these commands originate in the stream scripts.
# Keep raw commandstats so a changed transport can be classified independently.
_LUA_ONLY = {"time", "zrange", "zrangebyscore", "zadd", "zrem", "xadd", "xdel", "xlen",
             "persist", "expire", "hget", "hset", "hincrby", "hdel"}


def _pg(observer, database):
    row = observer.execute(
        f"SELECT {_PG_COUNTERS}, pg_wal_lsn_diff(pg_current_wal_insert_lsn(), '0/0')::bigint AS wal_bytes "
        "FROM pg_stat_database WHERE datname=%s", (database,)).fetchone()
    assert row and all(value is not None for value in row.values())
    return row


def _cpu(processes):
    """Linux process CPU seconds. Keep event-loop thread counts separate from pool threads."""
    if not Path("/proc/self/stat").is_file():
        return {}
    ticks = os.sysconf("SC_CLK_TCK")

    def seconds(stat):
        fields = stat.read_text().rsplit(")", 1)[1].split()
        return (int(fields[11]) + int(fields[12])) / ticks

    usage = {}
    for i, process in enumerate(processes):
        pid = process.pid
        children = Path(f"/proc/{pid}/task/{pid}/children").read_text().split()
        for name, p in [("host", pid), *((f"runner{j}", c) for j, c in enumerate(sorted(children)))]:
            usage[f"{i}.{name}"] = seconds(Path(f"/proc/{p}/stat"))
            usage[f"{i}.{name}.main"] = seconds(Path(f"/proc/{p}/task/{p}/stat"))
    return usage


def _writes(client, observer, database):
    """Collect cumulative user-table mutations separately from peer receipts."""
    with client.db.tx(single=True) as tx:
        tables = tx.execute(
            "SELECT s.relname,s.n_tup_ins,s.n_tup_upd,s.n_tup_del,s.n_tup_hot_upd,"
            "s.seq_tup_read,s.idx_tup_fetch,i.heap_blks_read,i.heap_blks_hit,"
            "COALESCE(i.idx_blks_read,0) AS idx_blks_read,COALESCE(i.idx_blks_hit,0) AS idx_blks_hit,"
            "COALESCE(i.toast_blks_read,0) AS toast_blks_read,COALESCE(i.toast_blks_hit,0) AS toast_blks_hit "
            "FROM pg_stat_user_tables s JOIN pg_statio_user_tables i USING(relid) "
            "WHERE s.schemaname=current_schema() ORDER BY s.relname").fetchall()
    wal = observer.execute(
        "SELECT pg_wal_lsn_diff(pg_current_wal_insert_lsn(), '0/0')::bigint AS bytes, "
        "wal_records,wal_fpi,wal_write,wal_sync,deadlocks FROM pg_stat_wal,pg_stat_database "
        "WHERE datname=%s", (database,)).fetchone()
    return {row.pop("relname"): row for row in tables}, wal


async def _drain(client):
    end = time.monotonic() + 25
    while True:
        with client.db.tx(single=True) as tx:
            if tx.one("SELECT NOT EXISTS (SELECT 1 FROM agent_sessions WHERE owner IS NOT NULL) "
                      "AND NOT EXISTS (SELECT 1 FROM agent_output_queue) "
                      "AND NOT EXISTS (SELECT 1 FROM agent_operations WHERE result IS NULL) "
                      "AND NOT EXISTS (SELECT 1 FROM agent_extractions) AS drained")["drained"]:
                break
        assert time.monotonic() < end, "undrained service work"
        await asyncio.sleep(.05)


def _settled_writes(client, observer, database, before):
    tables, wal = _writes(client, observer, database)
    changes = {table: _delta(before[0].get(table, {}), row) for table, row in tables.items()}
    service = Counter()
    for table, counts in changes.items():
        if table.startswith("agent_"):
            service.update(counts)
    return dict(service=service, tables={k: v for k, v in changes.items() if any(v.values())},
                cluster=_delta(before[1], wal))


async def _redis(redis):
    async with redis.pipeline(transaction=False) as pipe:
        pipe.info("stats")
        pipe.info("commandstats")
        stats, commands = await pipe.execute()
    return ({k: stats[k] for k in _NET},
            {k.removeprefix("cmdstat_"): v["calls"] for k, v in commands.items() if k.startswith("cmdstat_")})


def _delta(before, after):
    return {k: v - before.get(k, 0) for k, v in after.items()}


def _redis_report(before, after, peer):
    totals = _delta(before[0], after[0])
    calls = {k: n for k, n in _delta(before[1], after[1]).items() if n}
    lua = sum(n for k, n in calls.items() if k in _LUA_ONLY)
    # With cached reservations only EVALSHA reads a head inside Lua. The
    # remaining ZRANGEBYSCORE calls are direct, pipelined shard probes.
    if calls.get("evalsha") or not calls.get("time"):
        lua -= max(0, calls.get("zrangebyscore", 0) - calls.get("evalsha", 0))
    # Count client requests at redis-py's command boundary, including XREAD timeouts.
    # INFO and possible script internals are not extra service round trips.
    service = sum(calls.values()) - calls.get("info", 0) - lua - sum(peer.values())
    return dict(**totals, commandstats=calls, peer_direct=peer, info_calls=calls.get("info", 0),
                lua_calls_estimate=lua, service_direct_estimate=service)


def _subscribe(client, shards):
    """The private benchmark Redis supports a single blocking read across all streams."""
    client.bus.shards = shards
    cursors = {client.bus.root(i) + ":out": "0-0" for i in range(shards)}

    async def until(done, timeout=25):
        end = time.monotonic() + timeout
        while not done():
            if client.errors:
                raise client.errors[0]
            if time.monotonic() >= end:
                raise AssertionError(f"missing ACP output across {shards} shards, received={len(client.outputs)}")
            for stream, rows in await client.bus.redis.xread(cursors, block=200, count=1):
                for pos, fields in rows:
                    await client.receive(fields)
                    cursors[stream] = pos

    client.until = until


async def _load(client, scope, stage, count):
    """Send a second prompt at the first model or during the first extraction."""
    width = client.parallel_sessions
    sent, first, done, sessions = {}, {}, {}, {}
    inspected, requests = len(client.outputs), len(client.requests)
    overlap = stage == "overlap"
    during = overlap and client.extract_delay > 0

    def received():
        nonlocal inspected
        while inspected < len(client.outputs):
            route, packet = client.outputs[inspected]
            inspected += 1
            if packet.get("method") == "session/update":
                params = packet["params"]
                eid = params["_meta"]["turnId"]
                assert eid not in first and eid not in done
                assert params["update"]["sessionUpdate"] == "agent_message_chunk"
                assert params["update"]["content"]["text"] == "reply"
                first[eid] = time.perf_counter() - sent[eid]
            else:
                eid = packet["id"]
                assert eid in first and eid not in done
                assert packet["result"]["stopReason"] == "end_turn"
                meta = packet["result"]["_meta"]
                assert meta["turnId"] == meta["primaryTurnId"] == eid and "sequence" in route
                done[eid] = time.perf_counter() - sent[eid]
            assert route["scope"] == sessions[eid]
        return len(done) == len(sent)

    async def send_turn(i, wave):
        target = replace(scope, session_id=f"{scope.session_id}-{i}")
        eid = f"{stage}-{wave}-{target.session_id}"
        if during:
            if wave:
                await asyncio.wait_for(client.extract_started[f"{stage}-0-{target.session_id}"].wait(), 25)
            else:
                client.extract_started[eid] = asyncio.Event()
        sessions[eid] = target.wire()
        client.script.append("reply")
        sent[eid] = time.perf_counter()
        if client.trace:
            client.sent[eid] = sent[eid]
        await client.send(target, eid, dict(
            id=eid, method="session/prompt",
            params=dict(sessionId=target.session_id, prompt=[dict(type="text", text=eid)], _meta=dict(turnId=eid))))

    async def send_wave(start, wave):
        indices = range(start, start + width)
        if during and wave:
            # Each second question follows its own extraction, not the slowest peer.
            await asyncio.gather(*(send_turn(i, wave) for i in indices))
        else:
            for i in indices:
                await send_turn(i, wave)

    async def first_wave_in_model():
        while len(client.requests) < requests + len(sent):
            if client.errors:
                raise client.errors[0]
            await asyncio.sleep(.002)

    for start in range(0, count, width):
        if overlap and not during:
            client.model_gate.clear()
        try:
            await send_wave(start, 0)
            if during:
                expected = len(sent) + width
                await asyncio.gather(send_wave(start, 1),
                                     client.until(lambda: received() and len(done) == expected))
            elif overlap:
                await asyncio.wait_for(first_wave_in_model(), timeout=25)
                await send_wave(start, 1)
        finally:
            if overlap and not during:
                if client.trace:
                    client.gate_open.update({key: time.perf_counter() for key in sent if key not in done})
                client.model_gate.set()
        await client.until(received)
    assert not client.script and not client.errors
    assert len(client.requests) - requests == len(done) == count * (2 if overlap else 1)
    assert first.keys() == done.keys() == sent.keys()
    return first, done


async def _measure(client, scope, stage, count, observer, database, force_flush):
    redis = client.bus.redis
    client.sent, client.models, client.gate_open = {}, {}, {}
    peer = Counter()
    execute = redis.execute_command

    async def counted(command, *args, **kwargs):
        peer[command.lower()] += 1
        return await execute(command, *args, **kwargs)

    pg_start = _pg(observer, database)
    start_pg = time.perf_counter()
    redis_start = await _redis(redis)
    cpu_start = _cpu(client.processes)
    with patch.object(redis, "execute_command", counted):
        start = time.perf_counter()
        if stage == "idle":
            await asyncio.sleep(10)
            first, done = {}, {}
        else:
            prior = len(client.outputs)
            first, done = await _load(client, scope, stage, count)
        elapsed = time.perf_counter() - start
    cpu_end = _cpu(client.processes)
    redis_end = await _redis(redis)
    pg_end = _pg(observer, database)
    # pg_stat_force_next_flush only affects the current backend. Use it for
    # the peer's own receipt connection, never assume it flushes runner pools.
    flush = int(bool(done) and force_flush)
    if flush:
        with client.db.tx(single=True) as tx:
            tx.one("SELECT pg_stat_force_next_flush()")
    await asyncio.sleep(1.25)
    pg_settled = _pg(observer, database)
    window = time.perf_counter() - start_pg
    pg = _delta(pg_start, pg_settled)
    pg["xacts"] = pg["xact_commit"] + pg["xact_rollback"]
    pg["immediate"] = _delta(pg_start, pg_end)
    pg["wal_bytes"] = pg["immediate"]["wal_bytes"]
    pg["stats_window_s"] = round(window, 4)
    pg["stats_tail_s"] = round(window - elapsed, 4)
    pg["tail_delta"] = _delta(pg_end, pg_settled)
    pg["peer_flush_xacts"] = flush
    # The mock opens one transaction per frame but only stores/ACKs reliable frames.
    # Each enqueue and reliable ACK issues one EVAL. Retries are reliable only.
    fresh = sum("sequence" in route for route, _ in client.outputs[prior:]) if done else 0
    pg["peer_receipt_xacts"] = peer["eval"] + len(done) - fresh
    pg["peer_fresh_inserts"] = fresh
    report = dict(stage=stage, wall_s=round(elapsed, 4), turns=len(done), turns_s=round(len(done) / elapsed, 3),
                  cpu_s={k: round(v, 4) for k, v in _delta(cpu_start, cpu_end).items()},
                  pg=pg, redis=_redis_report(redis_start, redis_end, peer))
    if client.trace and done:
        report["trace"] = scheduler_trace.summarize(client.trace, start, start + elapsed, client.sent,
                                                    done, client.models, client.gate_open, client.parallel_sessions)
    if done:
        index = math.ceil(len(done) * .95) - 1
        report.update(body_p95_ms=round(1000 * sorted(first.values())[index], 2),
                      terminal_p95_ms=round(1000 * sorted(done.values())[index], 2))
        if stage == "overlap":
            second = [eid for eid in done if eid.startswith("overlap-1-")]
            assert len(second) == count
            for label, times in (("body", first), ("terminal", done)):
                samples = sorted(times[eid] for eid in second)
                report[f"second_{label}_p95_ms"] = round(1000 * samples[math.ceil(count * .95) - 1], 2)
    return report


async def _pair_start(directory: Path, side: str, repeat: int, stage: str) -> float:
    """Align two isolated test services before sampling, outside their measured windows."""
    assert side in ("before", "after")
    other = "after" if side == "before" else "before"
    prefix = f"{repeat}-{stage}-"
    (directory / (prefix + side)).touch(exist_ok=False)
    ready = directory / (prefix + other)
    deadline = time.monotonic() + 60
    while not ready.exists():
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Missing paired test signal: {ready.name}")
        await asyncio.sleep(.002)
    return time.perf_counter()


@pytest.mark.asyncio
async def test_scheduler_pressure(tmp_path, store, scope):
    import httpx
    import psycopg
    from psycopg.rows import dict_row
    from mock_client import local_client

    count = int(os.environ["BOX_CLOUD_PRESSURE"])
    width = int(os.getenv("BOX_CLOUD_PRESSURE_PARALLEL", "8"))
    instances = int(os.getenv("BOX_CLOUD_PRESSURE_INSTANCES", "1"))
    concurrency = int(os.getenv("BOX_CLOUD_PRESSURE_SLOTS", "8"))
    assert 1 <= concurrency <= 192
    shards = int(os.getenv("BOX_CLOUD_PRESSURE_SHARDS", "1"))
    repeats = int(os.getenv("BOX_CLOUD_PRESSURE_REPEAT", "1"))
    delay_ms = int(os.getenv("BOX_CLOUD_PRESSURE_EXTRACT_MS", "0"))
    pair = os.getenv("BOX_CLOUD_PRESSURE_PAIR_DIR")
    assert 1 <= width <= 192 and width <= count <= 1000 and count % width == 0
    assert instances in (1, 2, 3) and shards in (1, 16) and 1 <= repeats <= 10
    assert 0 <= delay_ms <= 400
    spawn = asyncio.create_subprocess_exec
    trace = tmp_path / "trace.jsonl" if os.getenv("BOX_CLOUD_TRACE") == "1" else None

    async def launch(*args, **kwargs):
        if args[-2:] == ("-m", "box_agent.cloud"):
            kwargs["env"] = dict(kwargs["env"], BOX_CLOUD_SHARDS=str(shards))
            if trace:
                args = scheduler_trace.command(args, kwargs["env"], trace)
        return await spawn(*args, **kwargs)

    async with AsyncExitStack() as stack:
        # The existing fixture fixes one shard. Override only service launches.
        with patch.object(asyncio, "create_subprocess_exec", launch):
            client = await stack.enter_async_context(local_client(tmp_path, store, role="all", concurrency=concurrency))
            processes = [client.worker]
            for _ in range(instances - 1):
                processes.append(await client.spawn("all"))
        client.extract_delay = delay_ms / 1000
        client.parallel_sessions = width
        client.processes = processes
        if shards > 1:
            _subscribe(client, shards)
        client.trace = trace
        if trace:
            model = client._model

            def timed_model(body):
                now = time.perf_counter()
                prompt = json.dumps(body["messages"][-1])
                key = next(key for key in reversed(client.sent) if key not in client.models and key in prompt)
                client.models[key] = now
                return model(body)

            client._model = timed_model
        layout = []
        async with httpx.AsyncClient(trust_env=False, timeout=3) as http:
            for process in processes:
                response = await http.get(f"http://127.0.0.1:{process.probe_port}/metrics")
                metrics = response.raise_for_status().json()
                layout.append({k: metrics[k] for k in ("worker_processes", "workers_ready", "worker_concurrency")})
        with client.db.tx(single=True) as tx:
            database, dsn = tx.conn.info.dbname, tx.conn.info.dsn
        monitor_db = "template1" if database != "template1" else "postgres"
        with psycopg.connect(dsn, dbname=monitor_db, autocommit=True, row_factory=dict_row) as observer:
            force_flush = observer.execute("SELECT to_regprocedure('pg_catalog.pg_stat_force_next_flush()') "
                                           "IS NOT NULL AS ok").fetchone()["ok"]
            if force_flush:
                with client.db.tx(single=True) as tx:
                    tx.one("SELECT pg_stat_force_next_flush()")
            await asyncio.sleep(2.5)
            initial = _writes(client, observer, database)
            for repeat in range(repeats):
                # Keep the shard distribution identical across independent launches.
                target = replace(scope, tenant_id="a" * 32, session_id=f"pressure-{repeat}")
                for stage in ("idle", "cold", "followup", "overlap"):
                    if pair:
                        aligned = await _pair_start(Path(pair), os.environ["BOX_CLOUD_PRESSURE_SIDE"], repeat, stage)
                    data = await _measure(client, target, stage, count, observer, database, force_flush)
                    if stage == "idle" and data["pg"]["tup_inserted"]:
                        # The first post-start sample can include delayed schema/catalog writes.
                        startup_inserts = data["pg"]["tup_inserted"]
                        data = await _measure(client, target, stage, count, observer, database, force_flush)
                        data["resampled_idle_inserts"] = startup_inserts
                    if pair:
                        data["paired_start_s"] = aligned
                    pg = data["pg"]
                    if stage == "idle":
                        idle_rate = pg["xacts"] / pg["stats_window_s"]
                    # Estimate only the idle polling component of the extra
                    # sampling interval. Late workload publication is not idle.
                    pg["tail_idle_xacts_estimate"] = round(idle_rate * pg["stats_tail_s"], 2)
                    pg["service_xacts_estimate"] = round(
                        pg["xacts"] - pg["peer_receipt_xacts"] - pg["peer_flush_xacts"]
                        - pg["tail_idle_xacts_estimate"], 2)
                    data.update(instances=instances, shards=shards, layout=layout, repeat=repeat, parallel_sessions=width,
                                extract_delay_ms=delay_ms)
                    if repeat == repeats - 1 and stage == "overlap":
                        # Read only after all PG/Redis windows, as /metrics can itself query PG.
                        totals = Counter()
                        await _drain(client)
                        extracted = [eid for call in client.support if call["method"] == "memory.extract"
                                     for eid in call["params"]["inputIds"]]
                        assert len(set(extracted)) == len(extracted) == 4 * count * repeats
                        totals["extracted_inputs"] = len(extracted)
                        async with httpx.AsyncClient(trust_env=False, timeout=3) as http:
                            for process in processes:
                                response = await http.get(f"http://127.0.0.1:{process.probe_port}/metrics")
                                counters = response.raise_for_status().json()
                                totals.update({k: counters.get(k, 0) for k in (
                                    "claims", "claims_polls", "processed", "reused_batches", "recoveries",
                                    "received_polls", "published_polls", "worker_restarts", "run_failures",
                                    "extraction_failures", "lost_lease", "received_failures", "published_failures",
                                    "extraction_overlap", "extraction_deferred")})
                        # Idle pool connections may not flush table stats on a timer.
                        # Close all service pools before counting, outside the latency window.
                        await asyncio.gather(*(client.stop(process) for process in processes))
                        data["writes"] = _settled_writes(client, observer, database, initial)
                        reliable = sum("sequence" in route for route, _ in client.outputs)
                        assert reliable in (4 * count * repeats, 8 * count * repeats)
                        assert data["writes"]["tables"]["mock_outputs"]["n_tup_ins"] == reliable
                        assert data["writes"]["tables"]["agent_outbox"]["n_tup_ins"] == reliable
                        assert not data["writes"]["cluster"]["deadlocks"]
                        totals["operation_lookups"] = sum(call["method"] == "operation.get" for call in client.support)
                        assert not client.errors
                        data["cumulative"] = totals
                    print(json.dumps(data, sort_keys=True, separators=(",", ":")), flush=True)
