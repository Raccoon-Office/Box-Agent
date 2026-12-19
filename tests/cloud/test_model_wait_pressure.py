"""Opt in with BOX_CLOUD_MODEL_WAIT=96 and BOX_CLOUD_TEST_MONGO_URI, run pytest -s.

Each user waits for their own terminal response. No shared model barrier. Use this
file on both revisions. BOX_CLOUD_MODEL_SCALE=.01 for smoke.
BOX_CLOUD_MODEL_CONTINUOUS=1 streams 6.6 s of text per prompt after 0.6 s.
BOX_CLOUD_MODEL_BATCH_RECEIPTS=1 commits each XREAD together, confirming reliable frames.
BOX_CLOUD_MODEL_VERIFY_SEND=1 disables output ACKs, skips mock receipts, checks every Redis
frame and matches reliable packets to the outbox. Use cloud_* and model_last_to_terminal_redis for publication
latency and throughput. The original receiver/ACK timings are diagnostic only.
Use BOX_CLOUD_MODEL_WAIT=16 for one instance, 48 for BOX_CLOUD_MODEL_INSTANCES=3.
"""
import asyncio
import json
import math
import os
import re
import time
from collections import Counter, defaultdict
from pathlib import Path
from unittest.mock import patch

import pytest

from box_agent.cloud.contracts import Scope, digest, encode
from test_mongo_log import store as store
from test_scheduler_pressure import _delta, _drain, _pg, _redis, _settled_writes, _writes

pytestmark = pytest.mark.skipif(not os.getenv("BOX_CLOUD_MODEL_WAIT"), reason="opt-in model latency benchmark")
_GAUGES = ("waiting_model", "waiting_tool", "resuming", "active")
_COUNTS = ("model_yields", "tool_yields", "resume_ms", "claims", "processed", "received", "published",
           "reused_batches", "recoveries", "run_failures", "lost_lease", "worker_restarts", "worker_timeouts",
           "received_failures", "published_failures", "extraction_failures")
_ID = re.compile(r"WAIT(\d{4})R(\d{3})END")
_GAPS = (.015, .085, .020, .160)
_CONTINUOUS_GAPS = (.012,) * 550


def _first_delay(user, turn):
    # Permutation of 24 positions per turn. Mean total including gaps about 4 s.
    bucket = (5 * user + 11 * turn) % 24
    return 15 + (user // 24 + turn) % 6 if not bucket else 1.25 + .15 * bucket


def _dist(values):
    ordered = sorted(values)
    return dict(n=len(values), avg=round(sum(ordered) / len(ordered), 2),
                **{f"p{p}": round(ordered[math.ceil(len(ordered) * p / 100) - 1], 2) for p in (50, 95, 99)})


def _rss(processes):
    """Summed Linux service and child RSS, including shared pages in each process."""
    if not Path("/proc/self/stat").exists():
        return None
    pages = 0
    for proc in processes:
        children = Path(f"/proc/{proc.pid}/task/{proc.pid}/children").read_text().split()
        for pid in [proc.pid, *children]:
            pages += int(Path(f"/proc/{pid}/statm").read_text().split()[1])
    return round(pages * os.sysconf("SC_PAGE_SIZE") / 2**20, 2)


def _chunks(key, continuous):
    if continuous:
        # Include the turn identity in every fragment so cross-stream swaps
        # cannot pass even when two prompts produce the same number of chunks.
        user, turn = map(int, _ID.fullmatch(key).groups())
        tag = (user << 5) | turn
        parts = [f"reply-{key}"] + [f" {tag:04x}-{i:03d}" for i in range(1, len(_CONTINUOUS_GAPS) + 1)]
        parts[-1] += " done."
        return parts
    return [f"reply-{key}", " one", " two", " three", " done."]


def _event(delta, finish=None):
    chunk = dict(id="mock", model="mock", object="chat.completion.chunk", created=1,
                 choices=[dict(index=0, delta=delta, finish_reason=finish)])
    return ("data: " + encode(chunk) + "\n\n").encode()


class Traffic:
    def __init__(self, client, scale, continuous=False):
        self.client = client
        self.scale = scale
        self.continuous = continuous
        self.verify_send = os.getenv("BOX_CLOUD_MODEL_VERIFY_SEND") == "1"
        self.batch_receipts = not self.verify_send and os.getenv("BOX_CLOUD_MODEL_BATCH_RECEIPTS") == "1"
        self.raw_frames = {}
        self.expected = {}
        self.marks = {}
        self.pending = {}
        self.scopes = {}
        self.calls = Counter()
        self.sequence = Counter()
        self.fragments = Counter()
        self.text = defaultdict(str)
        self.active = self.peak = self.redeliveries = 0
        self.cursors = {client.bus.root(i) + ":out": "0-0" for i in range(client.bus.shards)}

    async def stream(self, body, writer):
        messages = body["messages"]
        match = _ID.search(json.dumps(messages[-1]))
        assert match
        key = match.group()
        user, turn = map(int, match.groups())
        m = self.marks[key]
        m["arrival"] = time.perf_counter()
        self.calls[key] += 1
        assert self.calls[key] == 1 and key in self.pending, key
        assert "private-" + self.scopes[key].tenant_id in json.dumps(messages[0]), key
        assert all(int(u) == user and int(t) <= turn for u, t in _ID.findall(json.dumps(messages)))
        first, gaps = (.6, _CONTINUOUS_GAPS) if self.continuous else (_first_delay(user, turn), _GAPS)
        m["target"] = self.scale * (first + sum(gaps))
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            parts = _chunks(key, self.continuous)
            self.expected[key] = "".join(parts)
            frames = [_event(dict(content=text, **({"role": "assistant"} if i == 0 else {})))
                      for i, text in enumerate(parts)]
            frames[-1] += _event({}, "stop") + b"data: [DONE]\n\n"
            size = sum(map(len, frames))
            header = (f"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {size}\r\n"
                      "Connection: close\r\n\r\n").encode()
            due = time.perf_counter()
            for i, (delay, frame) in enumerate(zip((first, *gaps), frames, strict=True)):
                # The mock model shares a loop with the 2c receipt writer.
                # Do not add its per-frame jitter to every subsequent token.
                due += self.scale * delay
                await asyncio.sleep(max(0, due - time.perf_counter()) if self.continuous else self.scale * delay)
                if i == 0:
                    m["first"] = time.perf_counter()
                    writer.write(header)
                m["last"] = time.perf_counter()
                writer.write(frame)
                await writer.drain()
        except ConnectionError as exc:
            self.client.errors.append(exc)
            raise
        finally:
            self.active -= 1

    async def send(self, user, rounds):
        scope = Scope(f"t{user % 6:03}", f"u{user:05}", "ws", f"session-{user}")
        for turn in range(rounds):
            key = f"WAIT{user:04}R{turn:03}END"
            self.scopes[key] = scope
            done = self.pending[key] = asyncio.Event()
            packet = dict(id=key, method="session/prompt", params=dict(
                sessionId=scope.session_id, prompt=[dict(type="text", text=key)], _meta=dict(turnId=key)))
            m = self.marks[key] = dict(sent=time.perf_counter(), turn=turn)
            await self.client.send(scope, key, packet)
            m["enqueued"] = time.perf_counter()
            await done.wait()

    def observe_raw(self, stream, fields):
        """Observe each XADD once. An otherwise valid retry fails this fault-free benchmark."""
        route, pkt = json.loads(fields["route"]), json.loads(fields["packet"])
        scope = Scope.parse(route["scope"])
        sid, eid = scope.key, route["eventId"]
        bus = self.client.bus
        assert stream == bus.root(bus.shard(sid)) + ":out"
        assert route["agentKind"] == "assistant"
        if "sequence" in route:
            seq = route["sequence"]
            assert type(seq) is int and eid == digest(sid, seq)
        else:
            assert set(route) == {"scope", "agentKind", "eventId"} and re.fullmatch("[0-9a-f]{64}", eid)
            assert pkt.get("method") == "session/update"
        assert eid not in self.raw_frames, ("duplicate Redis output", eid)
        assert pkt["jsonrpc"] == "2.0"
        if "method" in pkt:
            assert pkt["method"] == "session/update" and pkt["params"]["sessionId"] == scope.session_id
            assert set(pkt) == {"jsonrpc", "method", "params"}
        else:
            assert set(pkt) == {"jsonrpc", "id", "result"}
        self.raw_frames[eid] = fields
        self.client.outputs.append((route, pkt))

    def verify_outbox(self, tx):
        assert len(self.raw_frames) == len(self.client.outputs)
        reliable = {r["eventId"] for r, _ in self.client.outputs if "sequence" in r}
        live = len(reliable) < len(self.raw_frames)
        saved = {}
        if live:
            assert len(reliable) == len(self.marks)  # Only terminal responses in this workload.
        for row in tx.execute("SELECT sid,seq,eid,body,sent FROM agent_outbox"):
            sid, seq, eid = row["sid"], row["seq"], row["eid"]
            assert row["sent"] == 1 and eid == digest(sid, seq), (sid, seq)
            assert eid in reliable, ("missing Redis output", eid)
            reliable.remove(eid)
            envelope = json.loads(row["body"])
            assert Scope.parse(envelope["scope"]).key == sid and envelope["sequence"] == seq
            assert envelope["eventId"] == eid
            packet = envelope.pop("packet")
            if live:
                key = packet["id"]
                assert key not in saved
                saved[key] = envelope.pop("message")
            envelope.pop("boundary", None)  # Internal replay marker, excluded from the wire route.
            assert self.raw_frames[eid] == {"route": encode(dict(envelope, agentKind="assistant")),
                                            "packet": encode(packet)}, eid
        assert not reliable
        if live:
            assert saved == self.text

    async def pump(self):
        c = self.client
        # The lab Redis stream uses XADD * on this same host. Its ID gives
        # the publication time (millisecond resolution), before peer backlog.
        offset = time.time() - time.perf_counter()
        while True:
            assert not c.errors, c.errors
            batch = await c.bus.redis.xread(self.cursors, count=32, block=100)
            # Timestamp at 2c arrival, before serially persisting and ACKing
            # the batch. Redeliveries never count as another text fragment.
            arrived = time.perf_counter()
            receipts = None
            if self.batch_receipts and batch:
                # Only the mock consumer's PG transaction boundary changes.
                # The same per-frame checks and ordered Redis ACKs still apply.
                with c.db.tx() as tx:
                    receipts = iter([c.record_output(tx, fields) for _, rows in batch for _, fields in rows])
            for stream, rows in batch:
                for pos, fields in rows:
                    n = len(c.outputs)
                    if self.verify_send:
                        self.observe_raw(stream, fields)
                    elif receipts is None:
                        await c.receive(fields)
                    else:
                        await c.confirm_committed(fields, *next(receipts))
                    self.cursors[stream] = pos
                    if len(c.outputs) == n:
                        self.redeliveries += 1
                        continue
                    route, pkt = c.outputs[-1]
                    key = pkt["id"] if "id" in pkt else pkt["params"]["_meta"]["turnId"]
                    assert key in self.pending, key
                    scope = self.scopes[key]
                    assert route["scope"] == scope.wire()
                    if "sequence" in route:
                        self.sequence[scope.key] += 1
                        assert route["sequence"] == self.sequence[scope.key]
                    else:
                        assert pkt.get("method") == "session/update"
                    m = self.marks[key]
                    published = int(pos.split("-", 1)[0]) / 1000 - offset
                    if pkt.get("method") == "session/update":
                        update = pkt["params"]["update"]
                        assert update["sessionUpdate"] == "agent_message_chunk" and update["content"]["text"]
                        self.fragments[key] += 1
                        self.text[key] += update["content"]["text"]
                        assert self.expected[key].startswith(self.text[key]), key
                        m.setdefault("first_published", published)
                        m.setdefault("first_received", arrived)
                        if "last_received" in m:
                            m["publish_gap"] = max(m.get("publish_gap", 0), published - m["last_published"])
                            m["max_gap"] = max(m.get("max_gap", 0), arrived - m["last_received"])
                        m["last_published"] = published
                        m["last_received"] = arrived
                        m.setdefault("body", time.perf_counter())
                    else:
                        assert self.text[key] == self.expected.pop(key), key
                        assert pkt["result"]["stopReason"] == "end_turn", pkt
                        meta = pkt["result"]["_meta"]
                        assert meta["turnId"] == meta["primaryTurnId"] == key, pkt
                        m["terminal_published"] = published
                        m["terminal_received"] = arrived
                        m["ack"] = time.perf_counter()
                        self.pending.pop(key).set()

    def verify(self, expected):
        assert not self.pending and not self.expected and not self.active and not self.client.errors
        assert len(self.marks) == len(self.calls) == sum(self.calls.values()) == expected
        with self.client.db.tx() as tx:
            rows = tx.execute("SELECT i.eid,i.state AS input_state,r.state AS run_state,"
                              "i.received,r.started,r.finished "
                              "FROM agent_inbox i JOIN agent_runs r ON i.run=r.rid AND r.sid=i.sid").fetchall()
            assert len(rows) == expected
            offset = time.time() - time.perf_counter()
            for row in rows:
                assert row["input_state"] == "done" and row["run_state"] == "completed"
                self.marks[row["eid"]].update({k: row[k] / 1000 - offset for k in ("received", "started", "finished")})
            if self.verify_send:
                assert not tx.one("SELECT 1 FROM agent_output_progress"), "service sent with ACK tracking on"
                self.verify_outbox(tx)
            reliable = sum(self.sequence.values())
            for table, size in (("agent_inbox", expected), ("agent_runs", expected),
                                ("agent_outbox", reliable),
                                ("mock_outputs", 0 if self.verify_send else reliable),
                                ("agent_extractions", 0), ("agent_output_queue", 0)):
                assert tx.one(f"SELECT count(*) AS n FROM {table}")["n"] == size, table
            assert not tx.one("SELECT 1 FROM agent_operations WHERE result IS NULL OR cancel_requested=1")
            assert not tx.one("SELECT 1 FROM agent_outbox WHERE sent=0")
            assert not tx.one("SELECT 1 FROM agent_sessions WHERE owner IS NOT NULL")

    def timings(self, turn=None, *, followup=False):
        rows = [m for m in self.marks.values() if (turn is None or m["turn"] == turn)
                and (not followup or m["turn"] > 0)]
        pairs = dict(enqueue=("sent", "enqueued"), input=("sent", "received"), queue=("received", "started"),
                     prepare=("started", "arrival"), before_model=("sent", "arrival"), ttft=("arrival", "first"),
                     model=("arrival", "last"), settle=("last", "finished"), delivery=("finished", "ack"),
                     model_first_to_2c=("first", "first_received"),
                     model_first_to_redis=("first", "first_published"),
                     first_redis_to_2c=("first_published", "first_received"),
                     first_2c_to_ack=("first_received", "body"),
                     terminal_redis_to_2c=("terminal_published", "terminal_received"),
                     terminal_2c_to_ack=("terminal_received", "ack"),
                     cloud_first_body=("sent", "first_published"),
                     model_last_to_terminal_redis=("last", "terminal_published"),
                     cloud_terminal=("sent", "terminal_published"),
                     first_body=("sent", "body"), terminal=("sent", "ack"))
        return {key: _dist([1000 * (m[b] - m[a]) for m in rows]) for key, (a, b) in pairs.items()}

    def round_rate(self, turn, end="ack"):
        # Rounds overlap, so their rates are not additive.
        rows = [m for m in self.marks.values() if m["turn"] == turn]
        seconds = max(m[end] for m in rows) - min(m["sent"] for m in rows)
        return round(len(rows) / seconds, 3)


@pytest.mark.asyncio
async def test_model_wait_pressure(tmp_path, store):
    import httpx
    import psycopg
    from psycopg.rows import dict_row
    from mock_client import local_client

    users = int(os.environ["BOX_CLOUD_MODEL_WAIT"])
    instances = int(os.getenv("BOX_CLOUD_MODEL_INSTANCES", "1"))
    slots = int(os.getenv("BOX_CLOUD_MODEL_SLOTS", "8"))
    continuous = os.getenv("BOX_CLOUD_MODEL_CONTINUOUS") == "1"
    rounds = int(os.getenv("BOX_CLOUD_MODEL_ROUNDS", "1" if continuous else "2"))
    scale = float(os.getenv("BOX_CLOUD_MODEL_SCALE", "1"))
    assert 1 <= users <= 1000 and instances in (1, 3) and 1 <= slots <= 192
    assert 1 <= rounds <= 20 and 0 < scale <= 1
    total = users * rounds
    spawn = asyncio.create_subprocess_exec

    async def launch(*args, **kwargs):
        if args[-2:] == ("-m", "box_agent.cloud"):
            kwargs["env"] = dict(kwargs["env"], BOX_CLOUD_SHARDS="16")
            if os.getenv("BOX_CLOUD_MODEL_VERIFY_SEND") == "1":
                kwargs["env"]["BOX_CLOUD_OUTPUT_ACK"] = "off"
        return await spawn(*args, **kwargs)

    with patch.object(asyncio, "create_subprocess_exec", launch):
        async with local_client(tmp_path, store, role="all", concurrency=slots) as client:
            processes = [client.worker]
            for _ in range(instances - 1):
                processes.append(await client.spawn("all"))
            client.bus.shards = 16
            traffic = Traffic(client, scale, continuous)
            client.model_stream = traffic.stream
            with client.db.tx(single=True) as tx:
                database, dsn = tx.conn.info.dbname, tx.conn.info.dsn
            async with httpx.AsyncClient(trust_env=False, timeout=6) as http:
                async def metrics():
                    res = await asyncio.gather(*(http.get(f"http://127.0.0.1:{p.probe_port}/metrics")
                                                 for p in processes))
                    return [r.raise_for_status().json() for r in res]

                await asyncio.sleep(2.5)
                initial = await metrics()
                assert all(m["worker_concurrency"] == slots and m["workers_ready"] == m["worker_processes"]
                           for m in initial)
                samples = []

                async def sample():
                    while True:
                        await asyncio.sleep(.5)
                        samples.append((await metrics(), _rss(processes)))

                with psycopg.connect(dsn, dbname="template1", autocommit=True, row_factory=dict_row) as observer:
                    baseline = _writes(client, observer, database)
                    pg = _pg(observer, database)
                    redis = await _redis(client.bus.redis)
                    samples.append((initial, _rss(processes)))
                    pump = asyncio.create_task(traffic.pump())
                    watch = asyncio.create_task(sample())
                    start = time.perf_counter()
                    work = asyncio.gather(*(traffic.send(i, rounds) for i in range(users)))
                    timeout = max(120, 60 + total * (3 + 9 * scale) / (slots * instances))
                    try:
                        done, _ = await asyncio.wait([work, pump, watch], return_when=asyncio.FIRST_COMPLETED,
                                                     timeout=timeout)
                        for task in done:
                            await task
                        assert work in done, f"timeout, {len(traffic.pending)} pending"
                        elapsed = time.perf_counter() - start
                        last_redis = await _redis(client.bus.redis)
                        if watch.done():
                            await watch
                        watch.cancel()
                        await asyncio.gather(watch, return_exceptions=True)
                        await _drain(client)
                        final = await metrics()
                        for proc in processes:
                            await client.stop(proc)
                        if pump.done():
                            await pump
                    finally:
                        for task in (pump, watch, work):
                            task.cancel()
                        await asyncio.gather(pump, watch, work, return_exceptions=True)
                    pg_delta = _delta(pg, _pg(observer, database))
                    writes = _settled_writes(client, observer, database, baseline)
                    window = time.perf_counter() - start
            if traffic.verify_send:
                # All publishers have stopped. Catch late duplicates after the last terminal.
                assert not await client.bus.redis.xread(traffic.cursors, count=1), "unread Redis output"
                for i in range(client.bus.shards):
                    assert not await client.bus.redis.exists(client.bus.root(i) + ":confirmed")
            traffic.verify(total)
            assert not writes["cluster"]["deadlocks"]
            gauges = {k: [sum(m.get(k, 0) for m in snapshot) for snapshot, _ in samples] for k in _GAUGES}
            counters = {k: sum(b.get(k, 0) - a.get(k, 0) for a, b in zip(initial, final)) for k in _COUNTS}
            observed = set().union(*(m.keys() for snapshot, _ in samples for m in snapshot),
                                   *(m.keys() for m in final))
            tables = writes["service"]
            reliable = sum(traffic.sequence.values())
            redis_counts = _delta(redis[0], last_redis[0])
            calls = _delta(redis[1], last_redis[1])
            redis_counts["commandstats"] = {k: v for k, v in calls.items() if v}
            if traffic.verify_send:
                # This isolated benchmark enqueues unmetered prompts (EVAL, TIME, XADD,
                # PERSIST, ZADD) and sends no ACKs.
                # Only the mock client uses XREAD here. Include empty and still-blocked reads.
                assert calls.get("info") == 2
                peer = dict(enqueue=5 * total, ack=0, xread=calls["xread"], info=2)
                estimate = redis_counts["total_commands_processed"] - sum(peer.values())
                redis_counts.update(peer=peer, service_estimate=estimate)
            gaps = [1000 * m["max_gap"] for m in traffic.marks.values() if "max_gap" in m]
            pub_gaps = [1000 * m["publish_gap"] for m in traffic.marks.values() if "publish_gap" in m]
            cloud_seconds = max(m["terminal_published"] for m in traffic.marks.values()) - start
            report = dict(users=users, rounds=rounds, instances=instances, slots=slots, scale=scale,
                          verify_send=traffic.verify_send, output_ack=not traffic.verify_send,
                          cloud_seconds=round(cloud_seconds, 3),
                          cloud_turns_s=round(total / cloud_seconds, 3),
                          by_round_cloud_turns_s=[traffic.round_rate(i, "terminal_published") for i in range(rounds)],
                          continuous=continuous, batch_receipts=traffic.batch_receipts,
                          first_before_model_stop=sum(m["first_received"] < m["last"] for m in traffic.marks.values()),
                          max_body_gap_ms=(_dist(gaps) | {"max": round(max(gaps), 2)}) if gaps else None,
                          max_publish_gap_ms=_dist(pub_gaps) if pub_gaps else None,
                          workers=[m["worker_processes"] for m in initial], turns=total, seconds=round(elapsed, 3),
                          turns_s=round(total / elapsed, 3), models=sum(traffic.calls.values()),
                          peak_models=traffic.peak, frames=len(client.outputs), redeliveries=traffic.redeliveries,
                          min_body_frames=min(traffic.fragments.values()), reliable_frames=reliable,
                          live_frames=len(client.outputs) - reliable,
                          followup_ms=traffic.timings(followup=True) if rounds > 1 else None,
                          ideal_model_ms=_dist([1000 * m["target"] for m in traffic.marks.values()]),
                          ms=traffic.timings(), by_round_ms=[traffic.timings(i) for i in range(rounds)],
                          by_round_turns_s=[traffic.round_rate(i) for i in range(rounds)],
                          metrics_absent=sorted(set(_GAUGES + _COUNTS) - observed),
                          gauges={k: _dist(v) | {"max": max(v)} for k, v in gauges.items()}, counters=counters,
                          peak_rss_mib=max((v for _, v in samples if v is not None), default=None),
                          pg_window_s=round(window, 3), pg_xacts=pg_delta["xact_commit"] + pg_delta["xact_rollback"],
                          pg_rows=sum(tables[k] for k in ("n_tup_ins", "n_tup_upd", "n_tup_del")),
                          pg_writes=tables, pg_cluster=writes["cluster"], redis=redis_counts,
                          pg_by_table=writes["tables"], pg_reads=tables["seq_tup_read"] + tables["idx_tup_fetch"])
            if os.getenv("BOX_CLOUD_MODEL_RAW") == "1":
                report["marks"] = traffic.marks
            print(json.dumps(report, separators=(",", ":"), sort_keys=True), flush=True)
