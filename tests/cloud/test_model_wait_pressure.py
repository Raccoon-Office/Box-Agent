"""Opt in with BOX_CLOUD_MODEL_WAIT=96 and BOX_CLOUD_TEST_MONGO_URI, run pytest -s.

Each user waits for their own terminal response. No shared model barrier.
BOX_CLOUD_MODEL_SCALE=.01 for smoke.
BOX_CLOUD_MODEL_CONTINUOUS=1 streams 6.6 s of text per prompt after 0.6 s.
One real WS per user. Measure first body and terminal at the gateway's receive
boundary and compare the assembled reply with the service's committed message.
"""
import asyncio
import json
import math
import os
import re
import time
from collections import Counter, defaultdict
from pathlib import Path

import pytest

from box_agent.cloud.contracts import Scope, digest, encode
from test_mongo_log import store as store
from test_scheduler_pressure import _delta, _drain, _pg, _settled_writes, _writes, _ws

pytestmark = pytest.mark.skipif(not os.getenv("BOX_CLOUD_MODEL_WAIT"), reason="opt-in model latency benchmark")
_GAUGES = ("active", "waiting_grants")
_COUNTS = ("claims", "processed", "received", "published",
           "reused_batches", "recoveries", "run_failures", "lost_lease", "worker_restarts", "worker_timeouts",
           "received_failures", "published_failures")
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
        self.expected = {}
        self.marks = {}
        self.pending = {}
        self.scopes = {}
        self.calls = Counter()
        self.terminals = {}
        self.fragments = Counter()
        self.text = defaultdict(str)
        self.active = self.peak = 0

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
                # The mock model shares a loop with the gateway reader.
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

    @staticmethod
    def scope(user):
        return Scope(f"t{user % 6:03}", f"u{user:05}", "ws", f"session-{user}")

    async def send(self, user, rounds):
        scope = self.scope(user)
        for turn in range(rounds):
            key = f"WAIT{user:04}R{turn:03}END"
            self.scopes[key] = scope
            done = self.pending[key] = asyncio.Event()
            packet = dict(id=key, method="session/prompt", params=dict(
                sessionId=scope.session_id, prompt=[dict(type="text", text=key)], _meta=dict(turnId=key)))
            m = self.marks[key] = dict(sent=time.perf_counter(), turn=turn)
            m["sent_complete"] = await self.client.send(scope, packet)
            await done.wait()

    def observe_raw(self, scope, pkt):
        """Validate the ACP packet against the socket, pending request and exact expected stream."""
        assert pkt["jsonrpc"] == "2.0"
        if "method" in pkt:
            assert pkt["method"] == "session/update" and pkt["params"]["sessionId"] == scope.session_id
            assert set(pkt) == {"jsonrpc", "method", "params"}
            key = pkt["params"]["_meta"]["turnId"]
        else:
            assert set(pkt) == {"jsonrpc", "id", "result"}
            key = pkt["id"]
        assert key in self.pending and self.scopes[key] == scope, ("unexpected WS output", key)
        self.client.outputs.append((scope, pkt))
        return key

    def verify_outbox(self, tx):
        saved = {}
        assert self.terminals.keys() == self.marks.keys()
        for row in tx.execute("SELECT sid,seq,eid,body,sent FROM agent_outbox"):
            sid, seq, eid = row["sid"], row["seq"], row["eid"]
            assert row["sent"] == 1 and eid == digest(sid, seq), (sid, seq)
            envelope = json.loads(row["body"])
            assert Scope.parse(envelope["scope"]).key == sid and envelope["sequence"] == seq
            assert envelope["eventId"] == eid
            packet = envelope["packet"]
            key = packet["id"]
            assert key not in saved and self.scopes[key].key == sid
            assert seq == self.marks[key]["turn"] + 1 and self.terminals[key] == packet, key
            saved[key] = envelope["message"]
        assert saved == self.text

    async def pump(self):
        c = self.client
        while True:
            assert not c.errors, c.errors
            arrived, scope, pkt = await c.incoming.get()
            key = self.observe_raw(scope, pkt)
            m = self.marks[key]
            if pkt.get("method") == "session/update":
                update = pkt["params"]["update"]
                assert update["sessionUpdate"] == "agent_message_chunk" and update["content"]["text"]
                self.fragments[key] += 1
                self.text[key] += update["content"]["text"]
                assert self.expected[key].startswith(self.text[key]), key
                m.setdefault("first_received", arrived)
                if "last_received" in m:
                    m["max_gap"] = max(m.get("max_gap", 0), arrived - m["last_received"])
                m["last_received"] = arrived
                m.setdefault("body", time.perf_counter())
            else:
                assert self.text[key] == self.expected.pop(key), key
                assert pkt["result"]["stopReason"] == "end_turn", pkt
                meta = pkt["result"]["_meta"]
                assert meta["turnId"] == meta["primaryTurnId"] == key, pkt
                m["terminal_received"] = arrived
                self.terminals[key] = pkt
                m["terminal"] = time.perf_counter()
                self.pending.pop(key).set()

    def verify(self, expected):
        assert not self.pending and not self.expected and not self.active and not self.client.errors
        assert len(self.marks) == len(self.calls) == sum(self.calls.values()) == expected
        assert self.client.ws_tx_frames == expected
        assert self.client.ws_rx_frames == len(self.client.outputs) == expected + sum(self.fragments.values())
        with self.client.db.tx() as tx:
            rows = tx.execute("SELECT i.sid,i.turn_id,i.state AS input_state,r.state AS run_state,"
                              "i.received,r.started,r.finished "
                              "FROM agent_inbox i JOIN agent_runs r ON i.run=r.rid AND r.sid=i.sid").fetchall()
            assert len(rows) == expected
            offset = time.time() - time.perf_counter()
            for row in rows:
                assert row["input_state"] == "done" and row["run_state"] == "completed"
                key = row["turn_id"]
                assert self.scopes[key].key == row["sid"]
                self.marks[key].update({k: row[k] / 1000 - offset for k in ("received", "started", "finished")})
            self.verify_outbox(tx)
            for table in ("agent_inbox", "agent_runs", "agent_outbox"):
                assert tx.one(f"SELECT count(*) AS n FROM {table}")["n"] == expected, table
            assert not tx.one("SELECT 1 FROM agent_operations WHERE result IS NULL OR cancel_requested=1")
            assert not tx.one("SELECT 1 FROM agent_outbox WHERE sent=0")
            assert not tx.one("SELECT 1 FROM agent_sessions WHERE owner IS NOT NULL")

    def timings(self, turn=None, *, followup=False):
        rows = [m for m in self.marks.values() if (turn is None or m["turn"] == turn)
                and (not followup or m["turn"] > 0)]
        pairs = dict(send=("sent", "sent_complete"), input=("sent", "received"), queue=("received", "started"),
                     prepare=("started", "arrival"), before_model=("sent", "arrival"), ttft=("arrival", "first"),
                     model=("arrival", "last"), settle=("last", "finished"), delivery=("finished", "terminal_received"),
                     model_first_to_2c=("first", "first_received"),
                     model_last_to_2c=("last", "terminal_received"),
                     cloud_first_body=("sent", "first_received"),
                     cloud_terminal=("sent", "terminal_received"),
                     first_body=("sent", "body"), terminal=("sent", "terminal"))
        return {key: _dist([1000 * (m[b] - m[a]) for m in rows]) for key, (a, b) in pairs.items()}

    def round_rate(self, turn, end="terminal"):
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
    slots = int(os.getenv("BOX_CLOUD_MODEL_SLOTS", "32"))
    continuous = os.getenv("BOX_CLOUD_MODEL_CONTINUOUS") == "1"
    rounds = int(os.getenv("BOX_CLOUD_MODEL_ROUNDS", "1" if continuous else "2"))
    scale = float(os.getenv("BOX_CLOUD_MODEL_SCALE", "1"))
    assert 1 <= users <= 1000 and instances in (1, 3) and 1 <= slots <= 192
    assert 1 <= rounds <= 20 and 0 < scale <= 1
    total = users * rounds
    reverse = os.getenv("BOX_CLOUD_TAKE_REVERSE") == "1"
    async with local_client(tmp_path, store, reverse=reverse, concurrency=slots) as client:
        processes = [client.worker]
        for _ in range(instances - 1):
            processes.append(await client.spawn())
        traffic = Traffic(client, scale, continuous)
        client.model_stream = traffic.stream
        await asyncio.gather(*(client.bind(traffic.scope(i), processes[i % instances]) for i in range(users)))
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
        assert client.incoming.empty(), "unread WS output"
        traffic.verify(total)
        assert not writes["cluster"]["deadlocks"]
        gauges = {k: [sum(m.get(k, 0) for m in snapshot) for snapshot, _ in samples] for k in _GAUGES}
        counters = {k: sum(b.get(k, 0) - a.get(k, 0) for a, b in zip(initial, final)) for k in _COUNTS}
        observed = set().union(*(m.keys() for snapshot, _ in samples for m in snapshot),
                               *(m.keys() for m in final))
        tables = writes["service"]
        pg_hits = sum(value for key, value in tables.items() if key.endswith("_blks_hit"))
        pg_reads = sum(value for key, value in tables.items() if key.endswith("_blks_read"))
        gaps = [1000 * m["max_gap"] for m in traffic.marks.values() if "max_gap" in m]
        cloud_seconds = max(m["terminal_received"] for m in traffic.marks.values()) - start
        report = dict(users=users, rounds=rounds, instances=instances, slots=slots, scale=scale,
                      transport="reverse-ws" if reverse else "ws", **_ws(client),
                      cloud_seconds=round(cloud_seconds, 3),
                      cloud_turns_s=round(total / cloud_seconds, 3),
                      by_round_cloud_turns_s=[traffic.round_rate(i, "terminal_received") for i in range(rounds)],
                      continuous=continuous,
                      first_before_model_stop=sum(m["first_received"] < m["last"] for m in traffic.marks.values()),
                      max_body_gap_ms=(_dist(gaps) | {"max": round(max(gaps), 2)}) if gaps else None,
                      workers=[m["worker_processes"] for m in initial], turns=total, seconds=round(elapsed, 3),
                      turns_s=round(total / elapsed, 3), models=sum(traffic.calls.values()),
                      peak_models=traffic.peak, frames=len(client.outputs),
                      min_body_frames=min(traffic.fragments.values()), terminal_frames=len(traffic.terminals),
                      live_frames=sum(traffic.fragments.values()),
                      followup_ms=traffic.timings(followup=True) if rounds > 1 else None,
                      ideal_model_ms=_dist([1000 * m["target"] for m in traffic.marks.values()]),
                      ms=traffic.timings(), by_round_ms=[traffic.timings(i) for i in range(rounds)],
                      by_round_turns_s=[traffic.round_rate(i) for i in range(rounds)],
                      metrics_absent=sorted(set(_GAUGES + _COUNTS) - observed),
                      gauges={k: _dist(v) | {"max": max(v)} for k, v in gauges.items()}, counters=counters,
                      peak_rss_mib=max((v for _, v in samples if v is not None), default=None),
                      pg_window_s=round(window, 3), pg_xacts=pg_delta["xact_commit"] + pg_delta["xact_rollback"],
                      pg_rows=sum(tables[k] for k in ("n_tup_ins", "n_tup_upd", "n_tup_del")),
                      pg_writes=tables, pg_cluster=writes["cluster"],
                      pg_database={k: pg_delta[k] for k in ("tup_returned", "tup_fetched", "blks_hit", "blks_read")},
                      pg_blks_hit=pg_hits, pg_blks_read=pg_reads, pg_logical_blks=pg_hits + pg_reads,
                      pg_by_table=writes["tables"], pg_reads=tables["seq_tup_read"] + tables["idx_tup_fetch"])
        if os.getenv("BOX_CLOUD_MODEL_RAW") == "1":
            report["marks"] = traffic.marks
        print(json.dumps(report, separators=(",", ":"), sort_keys=True), flush=True)
