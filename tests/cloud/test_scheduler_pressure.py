"""Opt in with BOX_CLOUD_PRESSURE=40 and BOX_CLOUD_TEST_MONGO_URI, run pytest -s.

Observe the private PG cluster from another database. Throughput ends at the
last validated ACP response, before delayed PG stats sampling.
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

_PG_COUNTERS = ("xact_commit, xact_rollback, tup_inserted, tup_updated, tup_deleted, "
                "tup_returned, tup_fetched, blks_hit, blks_read")


def _ws(client):
    """ACP text messages and UTF-8 bytes from the simulated gateway's perspective."""
    return {key: getattr(client, key) for key in ("ws_rx_frames", "ws_tx_frames", "ws_rx_bytes", "ws_tx_bytes")}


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
    """Collect per-relation row and block counters independently of database-wide totals."""
    with client.db.tx(single=True) as tx:
        tables = tx.execute(
            "SELECT s.relname,s.n_tup_ins,s.n_tup_upd,s.n_tup_del,s.n_tup_hot_upd,"
            "s.seq_tup_read,s.idx_tup_fetch,i.heap_blks_read,i.heap_blks_hit,"
            "COALESCE(i.idx_blks_read,0) AS idx_blks_read,COALESCE(i.idx_blks_hit,0) AS idx_blks_hit,"
            "COALESCE(i.toast_blks_read,0) AS toast_blks_read,COALESCE(i.toast_blks_hit,0) AS toast_blks_hit,"
            "COALESCE(i.tidx_blks_read,0) AS tidx_blks_read,COALESCE(i.tidx_blks_hit,0) AS tidx_blks_hit "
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
                      "AND NOT EXISTS (SELECT 1 FROM agent_outbox WHERE sent=0) "
                      "AND NOT EXISTS (SELECT 1 FROM agent_operations WHERE result IS NULL) AS drained")["drained"]:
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


def _delta(before, after):
    return {k: v - before.get(k, 0) for k, v in after.items()}


def _target(scope, index):
    key = f"{scope.session_id}-{index}"
    return replace(scope, user_id=key, session_id=key)


async def _load(client, scope, stage, count):
    """Overlap the second prompt with the first model call when requested."""
    width = client.parallel_sessions
    sent, first, done, sessions = {}, {}, {}, {}
    inspected, requests = len(client.outputs), len(client.requests)
    overlap = stage == "overlap"

    def received():
        nonlocal inspected
        while inspected < len(client.outputs):
            source, packet = client.outputs[inspected]
            inspected += 1
            assert packet["jsonrpc"] == "2.0"
            if packet.get("method") == "session/update":
                assert set(packet) == {"jsonrpc", "method", "params"}
                params = packet["params"]
                assert params["sessionId"] == source.session_id
                eid = params["_meta"]["turnId"]
                assert eid not in first and eid not in done
                assert params["update"]["sessionUpdate"] == "agent_message_chunk"
                assert params["update"]["content"]["text"] == "reply"
                first[eid] = time.perf_counter() - sent[eid]
            else:
                assert set(packet) == {"jsonrpc", "id", "result"}
                eid = packet["id"]
                assert eid in first and eid not in done
                assert packet["result"]["stopReason"] == "end_turn"
                meta = packet["result"]["_meta"]
                assert meta["turnId"] == meta["primaryTurnId"] == eid
                done[eid] = time.perf_counter() - sent[eid]
            assert source == sessions[eid]
        return len(done) == len(sent)

    async def send_turn(i, wave):
        target = _target(scope, i)
        eid = f"{stage}-{wave}-{target.session_id}"
        sessions[eid] = target
        client.script.append("reply")
        sent[eid] = time.perf_counter()
        if client.trace:
            client.sent[eid] = sent[eid]
        await client.send(target, dict(
            id=eid, method="session/prompt",
            params=dict(sessionId=target.session_id, prompt=[dict(type="text", text=eid)], _meta=dict(turnId=eid))))

    async def send_wave(start, wave):
        for i in range(start, start + width):
            await send_turn(i, wave)

    async def first_wave_in_model():
        while len(client.requests) < requests + len(sent):
            if client.errors:
                raise client.errors[0]
            await asyncio.sleep(.002)

    for start in range(0, count, width):
        if overlap:
            client.model_gate.clear()
        try:
            await send_wave(start, 0)
            if overlap:
                await asyncio.wait_for(first_wave_in_model(), timeout=25)
                await send_wave(start, 1)
        finally:
            if overlap:
                if client.trace:
                    client.gate_open.update({key: time.perf_counter() for key in sent if key not in done})
                client.model_gate.set()
        await client.until(received)
    assert not client.script and not client.errors
    assert len(client.requests) - requests == len(done) == count * (2 if overlap else 1)
    assert first.keys() == done.keys() == sent.keys()
    return first, done


async def _measure(client, scope, stage, count, observer, database):
    client.sent, client.models, client.gate_open = {}, {}, {}
    ws_start = _ws(client)
    pg_start = _pg(observer, database)
    start_pg = time.perf_counter()
    cpu_start = _cpu(client.processes)
    start = time.perf_counter()
    if stage == "idle":
        await asyncio.sleep(10)
        first, done = {}, {}
    else:
        first, done = await _load(client, scope, stage, count)
    elapsed = time.perf_counter() - start
    cpu_end = _cpu(client.processes)
    pg_end = _pg(observer, database)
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
    wire = _delta(ws_start, _ws(client))
    assert wire["ws_tx_frames"] == len(done)
    assert wire["ws_rx_frames"] == len(first) + len(done)
    assert client.incoming.empty()
    report = dict(stage=stage, wall_s=round(elapsed, 4), turns=len(done), turns_s=round(len(done) / elapsed, 3),
                  cpu_s={k: round(v, 4) for k, v in _delta(cpu_start, cpu_end).items()},
                  pg=pg, **wire)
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
    repeats = int(os.getenv("BOX_CLOUD_PRESSURE_REPEAT", "1"))
    pair = os.getenv("BOX_CLOUD_PRESSURE_PAIR_DIR")
    assert 1 <= width <= 192 and width <= count <= 1000 and count % width == 0
    assert instances in (1, 2, 3) and 1 <= repeats <= 10
    spawn = asyncio.create_subprocess_exec
    trace = tmp_path / "trace.jsonl" if os.getenv("BOX_CLOUD_TRACE") == "1" else None

    async def launch(*args, **kwargs):
        if args[-2:] == ("-m", "box_agent.cloud"):
            if trace:
                args = scheduler_trace.command(args, kwargs["env"], trace)
        return await spawn(*args, **kwargs)

    async with AsyncExitStack() as stack:
        with patch.object(asyncio, "create_subprocess_exec", launch):
            client = await stack.enter_async_context(local_client(tmp_path, store, concurrency=concurrency))
            processes = [client.worker]
            for _ in range(instances - 1):
                processes.append(await client.spawn())
        client.parallel_sessions = width
        client.processes = processes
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
                target = replace(scope, tenant_id="a" * 32, session_id=f"pressure-{repeat}")
                await asyncio.gather(*(client.bind(_target(target, i), processes[i % instances]) for i in range(count)))
                for stage in ("idle", "cold", "followup", "overlap"):
                    if pair:
                        aligned = await _pair_start(Path(pair), os.environ["BOX_CLOUD_PRESSURE_SIDE"], repeat, stage)
                    data = await _measure(client, target, stage, count, observer, database)
                    if stage == "idle" and data["pg"]["tup_inserted"]:
                        # The first post-start sample can include delayed schema/catalog writes.
                        startup_inserts = data["pg"]["tup_inserted"]
                        data = await _measure(client, target, stage, count, observer, database)
                        data["resampled_idle_inserts"] = startup_inserts
                    if pair:
                        data["paired_start_s"] = aligned
                    pg = data["pg"]
                    if stage == "idle":
                        idle_rate = pg["xacts"] / pg["stats_window_s"]
                    # Estimate only the idle polling component of the extra
                    # sampling interval. Late workload publication is not idle.
                    pg["tail_idle_xacts_estimate"] = round(idle_rate * pg["stats_tail_s"], 2)
                    pg["service_xacts_estimate"] = round(pg["xacts"] - pg["tail_idle_xacts_estimate"], 2)
                    data.update(instances=instances, layout=layout, repeat=repeat, parallel_sessions=width)
                    if repeat == repeats - 1 and stage == "overlap":
                        # Read only after all PG windows, as /metrics can itself query PG.
                        totals = Counter()
                        await _drain(client)
                        async with httpx.AsyncClient(trust_env=False, timeout=3) as http:
                            for process in processes:
                                response = await http.get(f"http://127.0.0.1:{process.probe_port}/metrics")
                                counters = response.raise_for_status().json()
                                totals.update({k: counters.get(k, 0) for k in (
                                    "claims", "claims_polls", "processed", "reused_batches", "recoveries",
                                    "received_polls", "published_polls", "worker_restarts", "run_failures",
                                    "lost_lease", "received_failures", "published_failures")})
                        # Idle pool connections may not flush table stats on a timer.
                        # Close all service pools before counting, outside the latency window.
                        await asyncio.gather(*(client.stop(process) for process in processes))
                        data["writes"] = _settled_writes(client, observer, database, initial)
                        terminals = sum("result" in packet for _, packet in client.outputs)
                        assert terminals == 4 * count * repeats
                        assert data["writes"]["tables"]["agent_outbox"]["n_tup_ins"] == terminals
                        assert not data["writes"]["cluster"]["deadlocks"]
                        totals["operation_lookups"] = sum(call["method"] == "operation.get" for call in client.support)
                        assert not client.errors
                        data["cumulative"] = totals
                    print(json.dumps(data, sort_keys=True, separators=(",", ":")), flush=True)
