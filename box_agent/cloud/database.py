"""Transaction boundaries shared by scheduling, event log and outbox.

PostgreSQL in production. SQLite is for isolated tests and local development.
Each public operation is synchronous and runs on a worker thread.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator
from uuid import uuid4

from ..session_log import KNOWN_EVENT_TYPES, SESSION_LOG_VERSION, SessionLog, SessionLogCorrupted, SessionLogIncompatible
from .contracts import Batch, Json, Lease, Scope, checked, digest, encode
from .delegation import finish_receipts
from .inbox import assistant_prefix
from .interactions import SCHEMA as QUESTION_SCHEMA
from .recovery import can_resume, interruption
from .relay import finish_acp, queue_outputs, queue_packet
from . import input_receipts

_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_sessions (
    sid TEXT PRIMARY KEY, scope TEXT NOT NULL, epoch BIGINT NOT NULL DEFAULT 0,
    owner TEXT, expires DOUBLE PRECISION NOT NULL DEFAULT 0,
    ready DOUBLE PRECISION, log_size BIGINT NOT NULL DEFAULT 0,
    outputs BIGINT NOT NULL DEFAULT 0, created BIGINT NOT NULL,
    log_version INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS agent_ready ON agent_sessions (ready, expires);
CREATE TABLE IF NOT EXISTS agent_inbox (
    sid TEXT NOT NULL, eid TEXT NOT NULL, position TEXT NOT NULL, body TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending', run TEXT, kind TEXT NOT NULL, received BIGINT NOT NULL, operation TEXT,
    PRIMARY KEY(sid, eid)
);
CREATE INDEX IF NOT EXISTS agent_inbox_order ON agent_inbox(sid,state,position);
CREATE INDEX IF NOT EXISTS agent_inbox_runs ON agent_inbox(sid,run);
CREATE TABLE IF NOT EXISTS agent_session_events (
    sid TEXT NOT NULL, seq BIGINT NOT NULL, body TEXT NOT NULL, input_id TEXT, PRIMARY KEY(sid,seq)
);
CREATE INDEX IF NOT EXISTS agent_committed_inputs ON agent_session_events(sid,input_id);
CREATE TABLE IF NOT EXISTS agent_runs (
    sid TEXT NOT NULL, rid TEXT NOT NULL, state TEXT NOT NULL, attempt INTEGER NOT NULL,
    started BIGINT NOT NULL, finished BIGINT, base_seq BIGINT NOT NULL,
    outputs BIGINT NOT NULL DEFAULT 0, failures INTEGER NOT NULL DEFAULT 0, suspend_seq BIGINT,
    PRIMARY KEY(sid,rid)
);
CREATE TABLE IF NOT EXISTS agent_delegations (
    sid TEXT NOT NULL, operation TEXT NOT NULL, rid TEXT NOT NULL, body TEXT NOT NULL,
    version BIGINT NOT NULL DEFAULT 0, consumed BIGINT NOT NULL DEFAULT 0,
    reader TEXT, read_seq BIGINT,
    stopped INTEGER NOT NULL DEFAULT 0, updated DOUBLE PRECISION NOT NULL,
    PRIMARY KEY(sid,operation)
);
CREATE INDEX IF NOT EXISTS agent_recent_delegations ON agent_delegations (sid,updated DESC);
CREATE TABLE IF NOT EXISTS agent_acp_calls (
    sid TEXT NOT NULL, rpc TEXT NOT NULL, operation TEXT NOT NULL, signature TEXT NOT NULL,
    deadline BIGINT NOT NULL, binding TEXT, reply TEXT,
    PRIMARY KEY(sid,rpc), UNIQUE(sid,operation)
);
CREATE INDEX IF NOT EXISTS agent_acp_expiry ON agent_acp_calls(sid,deadline);
CREATE TABLE IF NOT EXISTS agent_device_subscriptions (sid TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS agent_operations (
    sid TEXT NOT NULL, operation TEXT NOT NULL, rid TEXT NOT NULL, method TEXT NOT NULL,
    request TEXT NOT NULL, result TEXT, cancel_requested INTEGER NOT NULL DEFAULT 0,
    check_at DOUBLE PRECISION, checks INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(sid,operation)
);
CREATE TABLE IF NOT EXISTS agent_outbox (
    sid TEXT NOT NULL, seq BIGINT NOT NULL, eid TEXT NOT NULL, body TEXT NOT NULL,
    sent INTEGER NOT NULL DEFAULT 0, receipt TEXT, rid TEXT NOT NULL, channel TEXT, PRIMARY KEY(sid,seq)
);
CREATE INDEX IF NOT EXISTS agent_unsent_order ON agent_outbox(seq,sid) WHERE sent=0;
CREATE UNIQUE INDEX IF NOT EXISTS agent_output_delivery ON agent_outbox(eid);
CREATE INDEX IF NOT EXISTS agent_output_run ON agent_outbox(sid,rid,seq);
CREATE INDEX IF NOT EXISTS agent_pending_checks ON agent_operations(sid,check_at)
    WHERE result IS NULL OR cancel_requested=1;
CREATE INDEX IF NOT EXISTS agent_active ON agent_runs(sid,state);
"""


class LostLease(OSError):
    """A different writer owns the session or its lease has expired."""


class Tx:
    def __init__(self, conn: Any, postgres: bool):
        self.conn = conn
        self.postgres = postgres
        self.lock = " FOR UPDATE" if postgres else ""
        self._now = None

    def execute(self, sql: str, *params: Any) -> Any:
        return self.conn.execute(sql.replace("?", "%s") if self.postgres else sql, params)

    def one(self, sql: str, *params: Any) -> Any:
        return self.execute(sql, *params).fetchone()

    def now(self) -> float:
        if self._now is None:
            self._now = (float(self.one("SELECT EXTRACT(EPOCH FROM clock_timestamp()) AS ts")["ts"])
                         if self.postgres else time.time())
        return self._now


class Database:
    def __init__(self, dsn: str, pool_size: int = 3):
        self.pg = dsn.startswith(("postgresql://", "postgres://"))
        self._mutex = threading.Lock()
        if self.pg:
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool

            self.pool = ConnectionPool(
                dsn, min_size=1, max_size=pool_size, timeout=8, open=True,
                kwargs={"row_factory": dict_row, "connect_timeout": 5,
                        "options": "-c statement_timeout=10000 -c lock_timeout=5000"},
            )
        else:
            self.local = sqlite3.connect(dsn, check_same_thread=False, isolation_level=None)
            self.local.row_factory = sqlite3.Row
        with self.tx() as tx:
            if self.pg:
                tx.execute("SELECT pg_advisory_xact_lock(271639821)")
            for statement in (_SCHEMA + QUESTION_SCHEMA).split(";"):
                if statement.strip():
                    tx.execute(statement)

    def close(self) -> None:
        if self.pg:
            self.pool.close()
        else:
            self.local.close()

    @contextmanager
    def tx(self, *, single: bool = False) -> Iterator[Tx]:
        if self.pg:
            with self.pool.connection() as conn:
                # Single-statement mutations are already atomic. Avoid explicit
                # BEGIN/COMMIT round trips and restore the pool's default mode.
                if single:
                    conn.autocommit = True
                try:
                    yield Tx(conn, True)
                finally:
                    if single and not conn.closed:
                        conn.autocommit = False
        else:
            with self._mutex, self.local:
                self.local.execute("BEGIN IMMEDIATE")
                yield Tx(self.local, False)

    @contextmanager
    def owned(self, lease: Lease) -> Iterator[Tx]:
        with self.tx() as tx:
            clock = "EXTRACT(EPOCH FROM clock_timestamp())" if self.pg else "0"
            row = tx.one(f"SELECT expires,{clock} AS ts FROM agent_sessions "
                         "WHERE sid=? AND owner=? AND epoch=?" + tx.lock, lease.key, lease.worker, lease.epoch)
            if self.pg and row:
                tx._now = float(row["ts"])
            if not row or row["expires"] <= tx.now():
                raise LostLease("expired or superseded session writer")
            yield tx

    def check(self, lease: Lease) -> None:
        self.snapshot(lease, "check")

    def snapshot(self, lease: Lease, source: str) -> list[Any]:
        """Verify the lease and read a consistent view without taking a writer lock."""
        joins = {
            "check": "",
            "history": " LEFT JOIN agent_session_events e ON e.sid=s.sid",
            "controls": " LEFT JOIN agent_inbox e ON e.sid=s.sid AND e.state='pending' "
                        "AND e.kind IN ('run.cancel','user.supplement','memory.revoked','acp.withdraw')",
        }
        order = {"check": "", "history": " ORDER BY e.seq", "controls": " ORDER BY e.position"}
        columns = "s.created,s.log_version,s.log_size" + (",e.body" if source != "check" else "")
        with self.tx(single=True) as tx:
            clock = "EXTRACT(EPOCH FROM statement_timestamp())" if self.pg else str(tx.now())
            rows = tx.execute(
                f"SELECT {columns} FROM agent_sessions s{joins[source]} "
                f"WHERE s.sid=? AND s.owner=? AND s.epoch=? AND s.expires>{clock}{order[source]}",
                lease.key, lease.worker, lease.epoch,
            ).fetchall()
        if not rows:
            raise LostLease("expired or superseded session writer")
        return rows

    def accept(self, scope: Scope, entries: list[tuple[str, Json]]) -> None:
        """Commit transport input before removing it from the sharded Redis stream."""
        sid = scope.key
        if not entries:
            return
        items = []
        for position, event in entries:
            if event["scope"] != scope.wire():
                raise ValueError("inbox scope mismatch")
            eid, data = event["eventId"], event["payload"]
            if event["type"] == "timer.triggered":
                eid = digest("timer", data["scheduleId"], data["scheduledAt"])
            items.append((sid, eid, position, encode(event), event["type"], data.get("operationId")))
        if self.pg:
            # No session lock is needed for duplicate input. Only a newly
            # inserted event may wake the session. Both writes commit together.
            values = ",".join("(?,?,?,?,?,?,floor(extract(epoch FROM statement_timestamp())*1000))"
                              for _ in items)
            with self.tx(single=True) as tx:
                tx.execute(
                    "WITH received AS (INSERT INTO agent_inbox (sid,eid,position,body,kind,operation,received) "
                    f"VALUES {values} ON CONFLICT DO NOTHING RETURNING received) "
                    "INSERT INTO agent_sessions (sid,scope,created,ready) "
                    "SELECT ?,?,received,extract(epoch FROM statement_timestamp()) FROM received LIMIT 1 "
                    "ON CONFLICT (sid) DO UPDATE SET ready=LEAST(agent_sessions.ready,excluded.ready)",
                    *(v for item in items for v in item), sid, encode(scope.wire()),
                )
            return
        with self.tx() as tx:
            now = tx.now()
            tx.execute("INSERT INTO agent_sessions (sid,scope,created) VALUES (?,?,?) ON CONFLICT DO NOTHING",
                       sid, encode(scope.wire()), int(now * 1000))
            tx.one("SELECT sid FROM agent_sessions WHERE sid=?" + tx.lock, sid)
            for item in items:
                inserted = tx.execute(
                    "INSERT INTO agent_inbox (sid,eid,position,body,kind,operation,received) VALUES (?,?,?,?,?,?,?) "
                    "ON CONFLICT DO NOTHING", *item, int(now * 1000),
                )
                if inserted.rowcount:
                    tx.execute("UPDATE agent_sessions SET ready=? WHERE sid=? AND (ready IS NULL OR ready>?)",
                               now, sid, now)

    def claim(self, worker: str, seconds: float) -> Lease | None:
        with self.tx(single=True) as tx:
            if self.pg:
                row = tx.one(
                    "WITH candidate AS (SELECT sid FROM agent_sessions "
                    "WHERE ready<=EXTRACT(EPOCH FROM statement_timestamp()) "
                    "AND expires<=EXTRACT(EPOCH FROM statement_timestamp()) "
                    "AND NOT EXISTS (SELECT 1 FROM agent_runs r WHERE r.sid=agent_sessions.sid AND r.state='blocked') "
                    "ORDER BY ready,sid LIMIT 1 FOR UPDATE SKIP LOCKED) "
                    "UPDATE agent_sessions SET owner=?,epoch=epoch+1,expires=EXTRACT(EPOCH FROM clock_timestamp())+? "
                    "WHERE sid=(SELECT sid FROM candidate) RETURNING scope,epoch", worker, seconds,
                )
                return Lease(Scope.parse(json.loads(row["scope"])), worker, row["epoch"]) if row else None
            now = tx.now()
            row = tx.one(
                "SELECT * FROM agent_sessions WHERE ready<=? AND expires<=? "
                "AND NOT EXISTS (SELECT 1 FROM agent_runs r WHERE r.sid=agent_sessions.sid AND r.state='blocked') "
                "ORDER BY ready,sid LIMIT 1", now, now,
            )
            if not row:
                return None
            tx.execute("UPDATE agent_sessions SET owner=?,epoch=epoch+1,expires=? WHERE sid=?",
                       worker, now + seconds, row["sid"])
            return Lease(Scope.parse(json.loads(row["scope"])), worker, row["epoch"] + 1)

    def renew(self, lease: Lease, seconds: float) -> None:
        with self.owned(lease) as tx:
            tx.execute("UPDATE agent_sessions SET expires=? WHERE sid=?", tx.now() + seconds, lease.key)

    def release(self, lease: Lease, delay: float = 0) -> None:
        # Take the row lock before taking the inbox snapshot. An overlapping
        # producer may have just committed while we waited for this row.
        with self.owned(lease) as tx:
            tx.execute("UPDATE agent_sessions SET owner=NULL,expires=0,ready=CASE WHEN EXISTS "
                       "(SELECT 1 FROM agent_inbox WHERE sid=? AND state IN ('pending','active')) "
                       "THEN ? ELSE (SELECT MIN(check_at) FROM agent_operations "
                       "WHERE sid=? AND (result IS NULL OR cancel_requested=1)) "
                       "END WHERE sid=?", lease.key, tx.now() + delay, lease.key, lease.key)

    def hold_receipt(self, batch: Batch, operation: str) -> bool:
        """Retain an early event until the original ACP response confirms the child binding."""
        with self.owned(batch.lease) as tx:
            sid = batch.lease.key
            if not tx.one("SELECT 1 FROM agent_operations WHERE sid=? AND operation=? AND result IS NULL "
                          "AND method IN ('session.start','session.send')", sid, operation):
                return False
            tx.execute("UPDATE agent_inbox SET state='held',run=NULL WHERE sid=? AND run=? AND operation=?",
                       sid, batch.run_id, operation)
            tx.execute("UPDATE agent_runs SET state='waiting',finished=? WHERE sid=? AND rid=?",
                       int(tx.now() * 1000), sid, batch.run_id)
            return True

    def start(self, lease: Lease, limit: int, select: Callable[[list[Json]], int] = assistant_prefix) -> Batch | None:
        """One active batch per main session, including recovery after eviction."""
        sid = lease.key
        with self.owned(lease) as tx:
            active = tx.one("SELECT rid,attempt FROM agent_runs WHERE sid=? AND state='active'", sid)
            if active:
                rid = active["rid"]
                rows = tx.execute("SELECT body FROM agent_inbox WHERE sid=? AND run=? AND state='active' "
                                  "ORDER BY position", sid, rid)
                events = [json.loads(row["body"]) for row in rows]
                tx.execute("UPDATE agent_runs SET attempt=attempt+1 WHERE sid=? AND rid=?", sid, rid)
                return Batch(lease, rid, events, active["attempt"] + 1)
            rows = tx.execute("SELECT eid,body,received FROM agent_inbox WHERE sid=? AND state='pending' "
                              "ORDER BY CASE WHEN kind IN ('run.cancel','memory.revoked') THEN 0 ELSE 1 END, "
                              "position LIMIT ?", sid, limit).fetchall()
            if not rows:
                return None
            rid = uuid4().hex
            pending = [json.loads(row["body"]) for row in rows]
            count = select(pending)
            if not 1 <= count <= len(pending):
                raise ValueError("invalid batch selection")
            events = pending[:count]
            slots = ",".join("?" for _ in events)
            tx.execute(f"UPDATE agent_inbox SET state='active',run=? WHERE sid=? AND eid IN ({slots})",
                       rid, sid, *(row["eid"] for row in rows[:len(events)]))
            tx.execute("INSERT INTO agent_runs(sid,rid,state,attempt,started,base_seq) "
                       "SELECT sid,?,'active',1,?,log_size FROM agent_sessions WHERE sid=?",
                       rid, int(tx.now() * 1000), sid)
            return Batch(lease, rid, events, 1, max(0, int(tx.now() * 1000) - rows[0]["received"]))

    def input_committed(self, lease: Lease, eid: str) -> bool:
        with self.owned(lease) as tx:
            return bool(tx.one("SELECT 1 FROM agent_session_events WHERE sid=? AND input_id=?", lease.key, eid))

    def controls(self, batch: Batch) -> list[Json]:
        result = []
        for row in self.snapshot(batch.lease, "controls"):
            if row["body"] is None:
                continue
            event = json.loads(row["body"])
            kind = event["type"]
            if (kind == "memory.revoked" or kind == "run.cancel" and event["payload"].get("operationId")
                    or event["payload"].get("runId") == batch.run_id):
                result.append(event)
        return result

    def ack_control(self, batch: Batch, event: Json) -> None:
        with self.owned(batch.lease) as tx:
            tx.execute("UPDATE agent_inbox SET state='done',run=? WHERE sid=? AND eid=? AND state='pending'",
                       batch.run_id, batch.lease.key, event["eventId"])

    def withdraw(self, batch: Batch, event: Json, removed: bool) -> None:
        with self.owned(batch.lease) as tx:
            for packet in input_receipts.withdraw(tx, batch, event, removed):
                queue_packet(tx, batch.lease.scope, packet, batch.run_id)

    def recover_inputs(self, batch: Batch) -> list[Json]:
        with self.owned(batch.lease) as tx:
            recovered = input_receipts.recover(tx, batch)
            for event in recovered:
                for packet in input_receipts.settle(tx, batch, event, "injected"):
                    queue_packet(tx, batch.lease.scope, packet, batch.run_id, boundary="input")
            return recovered

    def _emit(self, tx: Tx, batch: Batch, outputs: list[tuple[str, Json]]) -> list[Json]:
        lease, rid = batch.lease, batch.run_id
        sid, count = lease.key, len(outputs)
        if batch.events and "acp" in batch.events[0]:
            active = tx.one("SELECT rid FROM agent_runs WHERE sid=? AND rid=? AND state='active'", sid, rid)
            if not active:
                raise LostLease("run no longer active")
            return queue_outputs(tx, batch, outputs)
        if tx.postgres:
            row = tx.one(
                "WITH counter AS (UPDATE agent_sessions SET outputs=outputs+? "
                "WHERE sid=? AND owner=? AND epoch=? AND expires>EXTRACT(EPOCH FROM clock_timestamp()) "
                "RETURNING outputs) "
                "UPDATE agent_runs AS r SET outputs=r.outputs+? FROM counter "
                "WHERE r.sid=? AND r.rid=? AND r.state='active' RETURNING r.outputs,counter.outputs AS seq",
                count, sid, lease.worker, lease.epoch, count, sid, rid)
            end = row["seq"] if row else None
        else:
            end = tx.one("UPDATE agent_sessions SET outputs=outputs+? WHERE sid=? RETURNING outputs",
                         count, sid)["outputs"]
            row = tx.one("UPDATE agent_runs SET outputs=outputs+? WHERE sid=? AND rid=? AND state='active' "
                         "RETURNING outputs", count, sid, rid)
        if not row:
            raise LostLease("writer expired or run no longer active")
        events = []
        args = []
        for offset, (kind, payload) in enumerate(outputs, 1 - count):
            seq = end + offset
            event = dict(schemaVersion=1, runId=rid, type=kind, sequence=row["outputs"] + offset, payload=payload)
            envelope = checked("output_event", dict(
                schemaVersion=1, scope=lease.scope.wire(), eventId=digest(sid, seq), sequence=seq, event=event,
            ))
            events.append(envelope)
            args.extend((sid, seq, envelope["eventId"], encode(envelope), rid))
        values = ",".join("(?,?,?,?,?)" for _ in outputs)
        tx.execute(f"INSERT INTO agent_outbox(sid,seq,eid,body,rid) VALUES {values}", *args)
        return events

    def emit_many(self, batch: Batch, outputs: list[tuple[str, Json]]) -> list[Json]:
        """Persist already available events together, retaining each delivery ID."""
        if not outputs:
            return []
        acp = batch.events and "acp" in batch.events[0]
        with (self.tx() if self.pg and not acp else self.owned(batch.lease)) as tx:
            return self._emit(tx, batch, outputs)

    def emit(self, batch: Batch, kind: str, payload: Json) -> Json | None:
        outputs = self.emit_many(batch, [(kind, payload)])
        return outputs[0] if outputs else None

    def finish(self, batch: Batch, kind: str, payload: Json, *, silent: bool = False,
               device_receipts: dict[str, int] | None = None) -> None:
        sid, rid = batch.lease.key, batch.run_id
        with self.owned(batch.lease) as tx:
            if kind == "error" and batch.events[0].get("acp", {}).get("background"):
                self._suspend(tx, batch)
                return
            if "acp" in batch.events[0]:
                finish_acp(tx, batch, kind, payload, silent)
            elif not silent:
                self._emit(tx, batch, [(kind, payload)])
            if kind == "cancelled" or batch.events[0].get("acp", {}).get("turnId"):
                self._retire_stops(tx, sid, rid)
            finish_receipts(tx, batch, kind, payload, silent, device_receipts)
            tx.execute("UPDATE agent_runs SET state=?,finished=? WHERE sid=? AND rid=? AND state='active'",
                       kind, int(tx.now() * 1000), sid, rid)
            tx.execute("UPDATE agent_inbox SET state='done' WHERE sid=? AND run=? AND state='active'", sid, rid)

    @staticmethod
    def _retire_stops(tx: Tx, sid: str, rid: str) -> None:
        # Retire only the stop sent to this shared reply. Targeted device stops remain pending.
        rows = tx.execute("SELECT eid,body FROM agent_inbox WHERE sid=? AND kind='run.cancel' "
                          "AND operation IS NULL AND state='pending'", sid).fetchall()
        for row in rows:
            if json.loads(row["body"])["payload"].get("runId") == rid:
                tx.execute("UPDATE agent_inbox SET state='done',run=? WHERE sid=? AND eid=?",
                           rid, sid, row["eid"])

    def _suspend(self, tx: Tx, batch: Batch) -> None:
        sid, rid = batch.lease.key, batch.run_id
        state, notice = interruption(batch)
        self._emit(tx, batch, [("interrupted", notice)])
        tx.execute("UPDATE agent_runs SET state=?,suspend_seq="
                   "(SELECT log_size FROM agent_sessions WHERE sid=?) WHERE sid=? AND rid=?", state, sid, sid, rid)
        tx.execute("UPDATE agent_inbox SET state='suspended' WHERE sid=? AND run=? AND state='active'", sid, rid)

    def record_failure(self, batch: Batch) -> bool:
        """Bound automatic retries without acknowledging an unfinished input."""
        sid, rid = batch.lease.key, batch.run_id
        with self.owned(batch.lease) as tx:
            row = tx.one("UPDATE agent_runs SET failures=failures+1 WHERE sid=? AND rid=? AND state='active' "
                         "RETURNING failures", sid, rid)
            if not row or row["failures"] < 3:
                return False
            self._suspend(tx, batch)
            return True

    def resume(self, scope: Scope, rid: str) -> bool:
        """Operator retry of the original run after fixing a persistent infrastructure fault."""
        sid = scope.key
        with self.tx() as tx:
            row = tx.one("SELECT owner,expires,log_size FROM agent_sessions WHERE sid=?" + tx.lock, sid)
            if not row or (row["owner"] is not None and row["expires"] > tx.now()):
                return False
            if not can_resume(tx, sid, rid, row["log_size"]):
                return False
            tx.execute("UPDATE agent_runs SET state='active',failures=0,base_seq="
                       "CASE WHEN suspend_seq=? THEN base_seq ELSE ? END WHERE sid=? AND rid=?",
                       row["log_size"], row["log_size"], sid, rid)
            tx.execute("UPDATE agent_inbox SET state='active' WHERE sid=? AND run=? AND state='suspended'", sid, rid)
            tx.execute("UPDATE agent_sessions SET owner=NULL,expires=0,ready=? WHERE sid=?", tx.now(), sid)
            return True

    def unsent(self, limit: int) -> list[Json]:
        with self.tx(single=True) as tx:
            rows = tx.execute("SELECT body FROM agent_outbox WHERE sent=0 ORDER BY seq,sid LIMIT ?", limit)
            return [json.loads(row["body"]) for row in rows]

    def mark_sent(self, events: list[Json]) -> None:
        if not events:
            return
        with self.tx(single=True) as tx:
            slots = ",".join("?" for _ in events)
            tx.execute(f"UPDATE agent_outbox SET sent=1 WHERE eid IN ({slots})", *(e["eventId"] for e in events))

    def delivery(self, lease: Lease, data: Json) -> None:
        # A send acknowledgement cannot refute a later delivery failure. Only
        # positive evidence of delivery or reading supersedes that failure.
        ranks = ["sent", "failed", "delivered", "read"]
        with self.owned(lease) as tx:
            row = tx.one("SELECT receipt FROM agent_outbox WHERE sid=? AND eid=?", lease.key, data["outputEventId"])
            if row and (not row["receipt"] or ranks.index(data["status"]) > ranks.index(row["receipt"])):
                channel = data.get("channel")
                tx.execute("UPDATE agent_outbox SET receipt=?,channel=COALESCE(?,channel) WHERE sid=? AND eid=?",
                           data["status"], channel if isinstance(channel, str) else None,
                           lease.key, data["outputEventId"])

    def reported(self, lease: Lease) -> list[Json]:
        with self.owned(lease) as tx:
            rows = tx.execute(
                "SELECT o.eid,o.rid,o.receipt,o.channel,i.body FROM agent_outbox o LEFT JOIN agent_inbox i "
                "ON i.sid=o.sid AND i.run=o.rid AND i.kind LIKE ? "
                "WHERE o.sid=? AND o.receipt IS NOT NULL ORDER BY o.seq DESC LIMIT 16", "session.%", lease.key)
            deliveries = []
            for row in rows:
                delivery = dict(outputEventId=row["eid"], runId=row["rid"], channel=row["channel"],
                                status=row["receipt"])
                if row["body"]:
                    trigger = json.loads(row["body"])["payload"]
                    delivery.update({k: trigger[k] for k in ("operationId", "deviceId", "sessionId", "turnId", "seq")})
                deliveries.append(delivery)
            return deliveries


class SessionStore:
    """Reuse SessionLog's projection, compaction and interruption repair with a fenced sink."""

    def __init__(self, db: Database, lease: Lease):
        self.db = db
        self.lease = lease

    def open(self) -> SessionLog:
        sid = self.lease.key
        rows = self.db.snapshot(self.lease, "history")
        session = rows[0]
        if session["log_version"] != SESSION_LOG_VERSION:
            raise SessionLogIncompatible("unsupported session log version")
        events = []
        for row in rows:
            if row["body"] is None:
                continue
            record = checked("session_event", json.loads(row["body"]))
            if record["sequence"] != len(events) + 1 or record["record"]["seq"] != len(events):
                raise SessionLogCorrupted("invalid cloud log sequence")
            event = record["record"]
            if event["type"] not in KNOWN_EVENT_TYPES and event.get("ignorable") is not True:
                raise SessionLogIncompatible("unknown required event")
            events.append(event)
        if len(events) != session["log_size"]:
            raise SessionLogCorrupted("incomplete cloud log")
        header = dict(type="session", version=SESSION_LOG_VERSION, id=self.lease.scope.session_id,
                      createdAt=session["created"], cwd=sid)
        log = SessionLog(Path(sid) / "session.jsonl", header, events, None, None, commit_events=self.commit)
        log._newly_created = not events
        return log

    def commit(self, start: int, events: list[Json]) -> None:
        try:
            with self.db.owned(self.lease) as tx:
                sid = self.lease.key
                updated = tx.execute("UPDATE agent_sessions SET log_size=? WHERE sid=? AND log_size=?",
                                     start + len(events), sid, start)
                if not updated.rowcount:
                    raise LostLease("session log has advanced")
                writes = []
                for seq, record in enumerate(events, start):
                    if record["seq"] != seq:
                        raise ValueError("non-contiguous log append")
                    body = checked("session_event", dict(schemaVersion=1, sequence=seq + 1, record=record))
                    facts = (record["data"].get("input_facts") or {}) if record["type"] == "user/message" else {}
                    writes.append((sid, seq, encode(body), facts.get("id")))
                for offset in range(0, len(writes), 128):
                    group = writes[offset:offset + 128]
                    values = ",".join("(?,?,?,?)" for _ in group)
                    tx.execute(f"INSERT INTO agent_session_events(sid,seq,body,input_id) VALUES {values}",
                               *(value for row in group for value in row))
        except Exception as exc:
            raise OSError("cloud session commit failed") from exc
