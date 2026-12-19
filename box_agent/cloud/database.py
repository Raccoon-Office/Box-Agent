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
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator
from uuid import uuid4

from ..session_log import KNOWN_EVENT_TYPES, SESSION_LOG_VERSION, SessionLog, SessionLogCorrupted, SessionLogIncompatible
from .contracts import Batch, Json, Lease, Scope, checked, digest, encode
from .delegation import current_extraction, finish_receipts
from .inbox import assistant_prefix
from .interactions import SCHEMA as QUESTION_SCHEMA
from .mongo_log import InvalidLogHead
from .plans import timer_key
from .recovery import can_resume, interruption
from .relay import finish_acp, queue_outputs, queue_packet, queue_text
from . import input_receipts, log_binding

if TYPE_CHECKING:
    from .mongo_log import MongoLog

DISPATCH_SECONDS = 0.25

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
    turn_id TEXT, PRIMARY KEY(sid, eid)
);
CREATE INDEX IF NOT EXISTS agent_inbox_order ON agent_inbox(sid,state,position);
CREATE INDEX IF NOT EXISTS agent_inbox_runs ON agent_inbox(sid,run);
CREATE INDEX IF NOT EXISTS agent_stop_targets ON agent_inbox(sid,operation)
    WHERE kind='run.cancel' AND operation IS NOT NULL;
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
CREATE TABLE IF NOT EXISTS agent_stop_probes (
    sid TEXT NOT NULL, operation TEXT NOT NULL, target TEXT NOT NULL, epoch BIGINT NOT NULL,
    PRIMARY KEY(sid,operation),
    FOREIGN KEY(sid,operation) REFERENCES agent_acp_calls(sid,operation) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS agent_device_subscriptions (sid TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS agent_extractions (
    sid TEXT NOT NULL, rid TEXT NOT NULL, input_ids TEXT NOT NULL, PRIMARY KEY(sid,rid)
);
CREATE TABLE IF NOT EXISTS agent_operations (
    sid TEXT NOT NULL, operation TEXT NOT NULL, rid TEXT NOT NULL, method TEXT NOT NULL,
    request TEXT NOT NULL, result TEXT, cancel_requested INTEGER NOT NULL DEFAULT 0,
    check_at DOUBLE PRECISION, checks INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(sid,operation)
);
CREATE TABLE IF NOT EXISTS agent_outbox (
    sid TEXT NOT NULL, seq BIGINT NOT NULL, eid TEXT NOT NULL, body TEXT NOT NULL,
    sent INTEGER NOT NULL DEFAULT 0, rid TEXT NOT NULL, PRIMARY KEY(sid,seq)
);
CREATE UNIQUE INDEX IF NOT EXISTS agent_output_delivery ON agent_outbox(eid);
CREATE INDEX IF NOT EXISTS agent_output_run ON agent_outbox(sid,rid,seq);
CREATE INDEX IF NOT EXISTS agent_output_prefix ON agent_outbox(sid,seq) WHERE sent=0;
CREATE TABLE IF NOT EXISTS agent_output_queue (
    sid TEXT PRIMARY KEY, ready DOUBLE PRECISION NOT NULL, owner TEXT
);
CREATE INDEX IF NOT EXISTS agent_output_ready ON agent_output_queue(ready,sid);
CREATE TABLE IF NOT EXISTS agent_output_progress (
    sid TEXT PRIMARY KEY, published BIGINT NOT NULL, confirmed BIGINT NOT NULL DEFAULT 0,
    retry_at DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS agent_missing_output ON agent_output_progress(retry_at,sid)
    WHERE confirmed < published;
CREATE TABLE IF NOT EXISTS agent_dispatch_grants (
    sid TEXT PRIMARY KEY, until_at DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS agent_pending_checks ON agent_operations(sid,check_at)
    WHERE result IS NULL OR cancel_requested=1;
CREATE INDEX IF NOT EXISTS agent_active ON agent_runs(sid,state);
"""


class LostLease(OSError):
    """A different writer owns the session or its lease has expired."""


_CONTROLS = ("run.cancel", "memory.revoked", "acp.decision")
_STOP_DUE = "(o.cancel_requested=1 OR (o.method='session.cancel' AND o.result IS NULL))"


class ControlLease(Lease):
    """Local restriction survives new chat arriving while a recovery slot binds the log."""


@dataclass
class _Settlement:
    batch: Batch
    pending: bool = False
    due: bool = False
    extraction_queued: bool = False
    completed_at: float | None = None


_settlement: ContextVar[_Settlement | None] = ContextVar("cloud_settlement", default=None)


@contextmanager
def watch_settlement(batch: Batch) -> Iterator[_Settlement]:
    """asyncio.to_thread forwards the context to finish without changing its extraction result."""
    outcome = _Settlement(batch)
    token = _settlement.set(outcome)
    try:
        yield outcome
    finally:
        _settlement.reset(token)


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
    def __init__(self, dsn: str, pool_size: int = 3, *, mongo: MongoLog | None = None,
                 import_sql: bool = False, compact_interval: int = 0, compact_min_events: int = 2000,
                 gc_grace: int = 86400, compact_mode: str = "preview", collect_retired: bool = False,
                 cold_read_seconds: float = 120):
        self.mongo = mongo
        self.import_sql = import_sql
        self.compact_interval = compact_interval
        self.compact_min_events = compact_min_events
        self.gc_grace = gc_grace
        self.compact_mode = compact_mode
        self.collect_retired = collect_retired
        self.cold_read_seconds = cold_read_seconds
        self._writers: dict[Lease, log_binding.LogWriter] = {}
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
            for statement in (_SCHEMA + QUESTION_SCHEMA + log_binding.SCHEMA).split(";"):
                if statement.strip():
                    tx.execute(statement)
            if self.pg and not tx.one("SELECT 1 FROM pg_attribute WHERE attrelid='agent_outbox'::regclass "
                                      "AND attname='dispatch_order' AND NOT attisdropped"):
                # Existing unsent rows precede new traffic. A constant default
                # avoids rewriting the message history during the upgrade.
                tx.execute("CREATE SEQUENCE IF NOT EXISTS agent_dispatch_order")
                tx.execute("ALTER TABLE agent_outbox ADD COLUMN dispatch_order BIGINT NOT NULL DEFAULT 0")
                tx.execute("ALTER TABLE agent_outbox ALTER COLUMN dispatch_order "
                           "SET DEFAULT nextval('agent_dispatch_order')")
                tx.execute("CREATE INDEX agent_dispatch_queue ON agent_outbox(dispatch_order,sid,seq) WHERE sent=0")
            self._install_prompt_turns(tx)
            self._install_output_queue(tx)
            # Older workers stopped polling unknown outcomes after four attempts.
            # Re-arm only those rows, preserving earlier wakes and completed writes.
            pending = "check_at IS NULL AND (result IS NULL OR cancel_requested=1)"
            if tx.one(f"SELECT 1 FROM agent_operations WHERE {pending} LIMIT 1"):
                due = tx.now() + 300
                tx.execute("UPDATE agent_sessions SET ready=? WHERE (ready IS NULL OR ready>?) "
                           f"AND sid IN (SELECT sid FROM agent_operations WHERE {pending})", due, due)
                tx.execute(f"UPDATE agent_operations SET check_at=? WHERE {pending}", due)

    @staticmethod
    def _install_prompt_turns(tx: Tx) -> None:
        # Legacy IDs may be duplicated or embedded in JSON with escaped NULs.
        # Leave old bodies untouched. Live turns are bound under the session lock.
        if tx.postgres:
            if not tx.one("SELECT 1 FROM pg_attribute WHERE attrelid='agent_inbox'::regclass "
                          "AND attname='turn_id' AND NOT attisdropped"):
                tx.execute("ALTER TABLE agent_inbox ADD COLUMN turn_id TEXT")
            # Do not scan or block writes to a populated production inbox on startup.
            # Operators may build the same partial index CONCURRENTLY before rollout.
            # Admission also checks for prior turns under the session lock.
            if tx.one("SELECT 1 FROM agent_inbox LIMIT 1"):
                return
        elif not tx.one("SELECT 1 FROM pragma_table_info('agent_inbox') WHERE name='turn_id'"):
            tx.execute("ALTER TABLE agent_inbox ADD COLUMN turn_id TEXT")
        tx.execute("CREATE UNIQUE INDEX IF NOT EXISTS agent_prompt_turn ON agent_inbox(sid,turn_id) "
                   "WHERE turn_id IS NOT NULL")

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
            # PostgreSQL can evaluate a target expression before FOR UPDATE
            # waits. Sample the clock only after the locked row is returned.
            row = tx.one(f"SELECT expires,outputs,{clock} AS ts FROM (SELECT expires,outputs FROM agent_sessions "
                         "WHERE sid=? AND owner=? AND epoch=?" + tx.lock + ") AS locked",
                         lease.key, lease.worker, lease.epoch)
            if self.pg and row:
                tx._now = float(row["ts"])
            if not row or row["expires"] <= tx.now():
                raise LostLease("expired or superseded session writer")
            tx.expires, tx.outputs = row["expires"], row["outputs"]
            yield tx

    def check(self, lease: Lease) -> None:
        self.snapshot(lease, "check")

    def snapshot(self, lease: Lease, source: str) -> list[Any]:
        """Verify the lease and read a consistent view without taking a writer lock."""
        joins = {
            "check": "",
            "binding": " LEFT JOIN agent_mongo_sessions m ON m.sid=s.sid",
            "history": " LEFT JOIN agent_session_events e ON e.sid=s.sid",
            "controls": " LEFT JOIN agent_inbox e ON e.sid=s.sid AND e.state='pending' "
                        "AND e.kind IN ('run.cancel','user.supplement','memory.revoked','acp.withdraw')",
        }
        order = {"check": "", "binding": "", "history": " ORDER BY e.seq", "controls": " ORDER BY e.position"}
        columns = "s.created,s.log_version,s.log_size"
        if source == "binding":
            columns += ",m.generation,m.last_non_device,m.replacing_size"
        elif source != "check":
            columns += ",e.body"
        with self.tx(single=True) as tx:
            clock = "EXTRACT(EPOCH FROM statement_timestamp())" if self.pg else str(tx.now())
            if source in ("binding", "check"):
                columns += f",s.expires-{clock} AS remaining,s.ready"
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
                eid = timer_key(data)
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
        lease = self.reserve(worker, seconds)
        if lease is None:
            return None
        try:
            self.bind_log(lease, seconds)
            return lease
        except Exception:
            # Never hand a partially acquired lease to a worker. The next
            # claimant uses a higher epoch, even after an ambiguous timeout.
            # An ambiguous Mongo claim/import can still be in flight. Let the
            # original PG grant expire instead of exposing the slot early.
            if self.mongo is None:
                try:
                    self._release(lease, delay=1)
                except LostLease:
                    pass
            raise

    def bind_log(self, lease: Lease, seconds: float) -> None:
        if self.mongo is not None:
            try:
                self._writers[lease] = log_binding.acquire(self, lease, seconds)
            except (SessionLogCorrupted, InvalidLogHead, log_binding.InvalidLogData) as exc:
                log_binding.quarantine(self, lease, exc)
                raise

    def _unavailable_log(self) -> str:
        bound = "EXISTS (SELECT 1 FROM agent_mongo_sessions m WHERE m.sid=agent_sessions.sid)"
        conflict = "EXISTS (SELECT 1 FROM agent_log_quarantine q WHERE q.sid=agent_sessions.sid)"
        if self.mongo is None:
            return f"({conflict} OR {bound})"
        if self.import_sql:
            return conflict
        return f"({conflict} OR (log_size>0 AND NOT {bound}))"

    def migration_backlog(self) -> Json:
        """Only work that this instance cannot execute should block readiness."""
        with self.tx() as tx:
            row = tx.one("SELECT COUNT(*) AS blocked,MIN(ready) AS oldest FROM agent_sessions "
                         f"WHERE ready IS NOT NULL AND {self._unavailable_log()}")
            age = max(0, int(tx.now() - row["oldest"])) if row["blocked"] else 0
            return {"blocked": row["blocked"], "oldest_seconds": age}

    def _candidate_filter(self, tx: Tx, saturated: tuple[str, ...]) -> tuple[str, tuple[str, ...]]:
        """Use the same eligibility rules for a real claim and the reuse fairness check."""
        filters = f"AND NOT {self._unavailable_log()} "
        params = saturated
        clock = "EXTRACT(EPOCH FROM statement_timestamp())" if self.pg else str(tx.now())
        stop = ("EXISTS (SELECT 1 FROM agent_operations o WHERE o.sid=agent_sessions.sid "
                f"AND o.check_at<={clock} AND {_STOP_DUE})")
        eligible = (
            "AND (NOT EXISTS (SELECT 1 FROM agent_runs r WHERE r.sid=agent_sessions.sid AND r.state='blocked') "
            "OR EXISTS (SELECT 1 FROM agent_inbox i WHERE i.sid=agent_sessions.sid AND "
            "((i.kind='run.cancel' AND i.operation IS NOT NULL AND i.state='pending') OR "
            "(i.state='active' AND i.kind IN ('run.cancel','memory.revoked','acp.decision')))) "
            f"OR {stop}) "
        )
        if saturated:
            tenant = "(scope::jsonb->>'tenantId')" if self.pg else "json_extract(scope,'$.tenantId')"
            slots = ",".join("?" for _ in saturated)
            controls = ",".join("?" for _ in _CONTROLS)
            params = (*saturated, *_CONTROLS, *_CONTROLS)
            # A due stop may bypass queued chat, never a lost owner's active prompt.
            filters += (
                f"AND ({tenant} NOT IN ({slots}) OR (NOT EXISTS (SELECT 1 FROM agent_inbox a "
                "WHERE a.sid=agent_sessions.sid AND a.state='active' "
                f"AND a.kind NOT IN ({controls})) AND (EXISTS (SELECT 1 FROM agent_inbox i "
                "WHERE i.sid=agent_sessions.sid AND i.state IN ('active','pending') "
                f"AND i.kind IN ({controls})) OR {stop}))) "
            )
        return eligible + filters, params

    def reserve(self, worker: str, seconds: float, *, saturated: tuple[str, ...] = (),
                sid: str | None = None) -> Lease | None:
        """A local hint only narrows the same scheduler selection. Bind the log before use."""
        with self.tx(single=True) as tx:
            filters, params = self._candidate_filter(tx, saturated)
            if sid is not None:
                filters += "AND agent_sessions.sid=? "
                params = (*params, sid)
            if self.pg:
                row = tx.one(
                    "WITH candidate AS (SELECT sid FROM agent_sessions "
                    "WHERE ready<=EXTRACT(EPOCH FROM statement_timestamp()) "
                    "AND expires<=EXTRACT(EPOCH FROM statement_timestamp()) "
                    f"{filters}ORDER BY ready,sid LIMIT 1 FOR UPDATE SKIP LOCKED) "
                    "UPDATE agent_sessions SET owner=?,epoch=epoch+1,expires=EXTRACT(EPOCH FROM clock_timestamp())+? "
                    "WHERE sid=(SELECT sid FROM candidate) RETURNING scope,epoch", *params, worker, seconds,
                )
            else:
                now = tx.now()
                row = tx.one(
                    "UPDATE agent_sessions SET owner=?,epoch=epoch+1,expires=? WHERE sid=("
                    "SELECT sid FROM agent_sessions WHERE ready<=? AND expires<=? "
                    f"{filters}ORDER BY ready,sid LIMIT 1) RETURNING scope,epoch",
                    worker, now + seconds, now, now, *params,
                )
            if not row:
                return None
            scope = Scope.parse(json.loads(row["scope"]))
            grant = ControlLease if scope.tenant_id in saturated else Lease
            return grant(scope, worker, row["epoch"])

    def renew(self, lease: Lease, seconds: float) -> float:
        # Count connection checkout, row lock and commit against the Mongo budget.
        deadline = time.monotonic() + seconds
        if seconds <= 0 and self.mongo is not None:
            self.mongo.release(lease)
            self._writers.pop(lease, None)
        with self.owned(lease) as tx:
            if seconds <= 0:
                tx.execute("UPDATE agent_sessions SET owner=NULL,expires=COALESCE("
                           "(SELECT until_at FROM agent_dispatch_grants WHERE sid=?),0) WHERE sid=?",
                           lease.key, lease.key)
            else:
                tx.execute("UPDATE agent_sessions SET expires=COALESCE((SELECT until_at FROM agent_dispatch_grants "
                           "WHERE sid=? AND until_at>?),?) WHERE sid=?", lease.key, tx.now() + seconds,
                           tx.now() + seconds, lease.key)
        if seconds > 0 and self.mongo is not None and lease in self._writers:
            self.mongo.renew(lease, deadline - time.monotonic(), deadline=deadline)
        return deadline

    def release(self, lease: Lease, delay: float = 0) -> None:
        if self.mongo is not None:
            writer = self._writers.pop(lease, None)
            # Missing binding or an ambiguous revocation cannot justify an
            # early handoff. PG expires naturally even if the worker dies.
            if writer is None:
                return
            writer.backend.release(lease)
        self._release(lease, delay)

    def defer_extraction(self, lease: Lease, run_id: str | None) -> None:
        """Back off an unsent candidate without postponing a prompt or control."""
        with self.owned(lease) as tx:
            tx.execute("UPDATE agent_sessions SET ready=? WHERE sid=? "
                       "AND EXISTS (SELECT 1 FROM agent_extractions WHERE sid=? AND (?='' OR rid=?)) "
                       "AND NOT EXISTS (SELECT 1 FROM agent_inbox WHERE sid=? AND state IN ('pending','active'))",
                       tx.now() + 1, lease.key, lease.key, run_id or "", run_id or "", lease.key)

    def _release(self, lease: Lease, delay: float) -> None:
        # Take the row lock before taking the inbox snapshot. An overlapping
        # producer may have just committed while we waited for this row.
        with self.owned(lease) as tx:
            # A queued follow-up retains its own arrival across a voluntary yield.
            # Active recovery and explicit backoff still use the release deadline.
            # Only a deferred extraction can leave a future ready time on a
            # claimed session. An earlier operation check still takes priority.
            ready = tx.now() + delay
            tx.execute("UPDATE agent_sessions SET owner=NULL,expires=COALESCE("
                       "(SELECT until_at FROM agent_dispatch_grants WHERE sid=?),0),ready=COALESCE("
                       "(SELECT CASE WHEN state='pending' AND kind='user.message' AND ?=0 "
                       "THEN received/1000.0 ELSE ? END FROM agent_inbox "
                       "WHERE sid=? AND state IN ('pending','active') ORDER BY state,position LIMIT 1),"
                       "CASE WHEN EXISTS (SELECT 1 FROM agent_extractions WHERE sid=?) "
                       "THEN CASE WHEN ready>? THEN COALESCE((SELECT MIN(check_at) FROM agent_operations "
                       "WHERE sid=? AND (result IS NULL OR cancel_requested=1) AND check_at<agent_sessions.ready),"
                       "ready) ELSE ? END ELSE (SELECT MIN(check_at) FROM agent_operations "
                       "WHERE sid=? AND (result IS NULL OR cancel_requested=1)) END) WHERE sid=?",
                       lease.key, delay, ready, lease.key, lease.key, ready, lease.key, ready, lease.key, lease.key)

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

    def recovery_restricted(self, lease: Lease) -> bool:
        """Also cover a blocked turn reactivated by a stop just after start returned empty."""
        if isinstance(lease, ControlLease):
            return True
        with self.tx(single=True) as tx:
            return bool(tx.one("SELECT 1 FROM agent_runs WHERE sid=? AND "
                               "(state='blocked' OR (state='active' AND suspend_seq IS NOT NULL)) LIMIT 1",
                               lease.key))

    def next_due(self, lease: Lease, *, stops_only: bool = False) -> list[Json]:
        """One oldest operation at a busy boundary. A fresh control still takes priority."""
        sid = lease.key
        with self.owned(lease) as tx:
            if stops_only or isinstance(lease, ControlLease):
                # start() already tried all eligible controls, including on blocked sessions.
                condition = _STOP_DUE
            else:
                condition = "(o.result IS NULL OR o.cancel_requested=1)"
                if tx.one("SELECT 1 FROM agent_inbox WHERE sid=? AND state='pending' "
                          "AND kind IN ('run.cancel','memory.revoked','acp.decision') LIMIT 1", sid):
                    return []
            row = tx.one("SELECT operation,rid,method,request,result FROM agent_operations o "
                         f"WHERE o.sid=? AND o.check_at<=? AND {condition} "
                         "ORDER BY o.check_at,o.checks,o.operation LIMIT 1", sid, tx.now())
            if not row:
                return []
            return [dict(operationId=row["operation"], runId=row["rid"], method=row["method"],
                         bound=row["result"] is not None, params=json.loads(row["request"]))]

    def _can_reuse(self, tx: Tx, lease: Lease) -> bool:
        """Under the writer lock, yield recovery and unresolved work to the scheduler."""
        writer = self._writers.get(lease)
        if writer is not None and (writer.pending or writer.uncertain):
            return False
        sid = lease.key
        window = current_extraction(lease)
        # Only this holder's live candidate call and locally queued follow-ups
        # can overlap. Unknown writes, including other extractions, still block.
        active = window.active if window else None
        queued = (window.queued if window else ()) + (active[:1] if active else ())
        live = ("AND NOT (method='memory.extract' AND cancel_requested=0 AND rid=? AND operation=?)"
                if active else "")
        deferred = f"AND rid NOT IN ({','.join('?' for _ in queued)})" if queued else ""
        return bool(tx.one(
            f"SELECT 1 FROM agent_sessions WHERE sid=? AND ready<=? AND NOT {self._unavailable_log()} "
            "AND NOT EXISTS (SELECT 1 FROM agent_runs WHERE sid=? AND state IN ('active','blocked','suspended')) "
            "AND NOT EXISTS (SELECT 1 FROM agent_operations WHERE sid=? AND (result IS NULL OR cancel_requested=1) "
            f"{live}) AND NOT EXISTS (SELECT 1 FROM agent_extractions WHERE sid=? {deferred}) "
            "AND NOT EXISTS (SELECT 1 FROM agent_inbox WHERE sid=? AND state='held')",
            sid, tx.now(), sid, sid, *(active or ()), sid, *queued, sid,
        ))

    def start(self, lease: Lease, limit: int, select: Callable[[list[Json]], int] = assistant_prefix,
              *, continuing: bool = False, admit: Callable[[], bool] | None = None,
              saturated: tuple[str, ...] = ()) -> Batch | None:
        """One active batch per main session, including recovery after eviction."""
        sid = lease.key
        with self.owned(lease) as tx:
            if self.mongo is not None and lease not in self._writers:
                raise LostLease("Mongo writer not acquired")
            if continuing:
                window = current_extraction(lease)
                before = window.active if window else None
                if not self._can_reuse(tx, lease):
                    return None
                active = None
            else:
                active = tx.one("SELECT rid,attempt,failures,base_seq FROM agent_runs "
                                "WHERE sid=? AND state='active'", sid)
            if active:
                rid = active["rid"]
                rows = tx.execute("SELECT body FROM agent_inbox WHERE sid=? AND run=? AND state='active' "
                                  "ORDER BY position", sid, rid)
                events = [json.loads(row["body"]) for row in rows]
                if isinstance(lease, ControlLease) and any(e["type"] not in _CONTROLS for e in events):
                    return None
                if self.mongo is not None and active["failures"] >= 3:
                    # An ambiguous append may have committed. Only a fresh writer
                    # can distinguish a lost reply from a persistent write fault.
                    marker = tx.one("SELECT failed_at FROM agent_mongo_sessions WHERE sid=?", sid)
                    writer = self._writers[lease]
                    if marker["failed_at"] is not None:
                        if writer.uncertain:
                            raise LostLease("log commit requires a new writer")
                        if writer.size < marker["failed_at"]:
                            raise LostLease("confirmed log prefix is missing")
                        tx.execute("UPDATE agent_mongo_sessions SET failed_at=NULL WHERE sid=?", sid)
                        if (writer.size == marker["failed_at"]
                                and not (active["failures"] == 3 and self._pending_stops(tx, sid, rid))):
                            self._suspend(tx, Batch(lease, rid, events, active["attempt"]))
                            return None
                        if writer.size > marker["failed_at"]:
                            tx.execute("UPDATE agent_runs SET failures=0 WHERE sid=? AND rid=?", sid, rid)
                tx.execute("UPDATE agent_runs SET attempt=attempt+1 WHERE sid=? AND rid=?", sid, rid)
                return Batch(lease, rid, events, active["attempt"] + 1,
                             output_floor=tx.outputs, expires=tx.expires, base_seq=active["base_seq"])
            # Filter before LIMIT. A control-only reservation cannot take a model slot.
            allowed = ("AND kind IN ('run.cancel','memory.revoked','acp.decision') "
                       if isinstance(lease, ControlLease) else "")
            rows = tx.execute("SELECT eid,body,received FROM agent_inbox WHERE sid=? AND state='pending' "
                              f"{allowed}AND ((kind='run.cancel' AND operation IS NOT NULL) OR NOT EXISTS "
                              "(SELECT 1 FROM agent_runs WHERE sid=? AND state='blocked')) "
                              "ORDER BY CASE WHEN kind IN ('run.cancel','memory.revoked') THEN 0 "
                              "WHEN kind='acp.decision' THEN 1 ELSE 2 END, "
                              "position LIMIT ?", sid, sid, limit).fetchall()
            if not rows:
                return None
            rid = uuid4().hex
            pending = [json.loads(row["body"]) for row in rows]
            count = select(pending)
            if not 1 <= count <= len(pending):
                raise ValueError("invalid batch selection")
            events = pending[:count]
            if continuing and events[0]["type"] not in _CONTROLS:
                # A second prompt competes from its own arrival, not from the
                # original lease's ready time. Never lock a second session here.
                filters, params = self._candidate_filter(tx, saturated)
                if tx.one("SELECT 1 FROM agent_sessions WHERE ready<=? AND expires<=? AND sid<>? "
                          f"{filters}LIMIT 1", min(rows[0]["received"] / 1000, tx.now()), tx.now(), sid, *params):
                    return None
            slots = ",".join("?" for _ in events)
            # A long thread-pool or row-lock wait can outlast the reuse window.
            if continuing and before and window.active != before and not self._can_reuse(tx, lease):
                # The previous request may have timed out while selecting the batch.
                return None
            if continuing and admit is not None and not admit():
                return None
            tx.execute(f"UPDATE agent_inbox SET state='active',run=? WHERE sid=? AND eid IN ({slots})",
                       rid, sid, *(row["eid"] for row in rows[:len(events)]))
            tx.execute("INSERT INTO agent_runs(sid,rid,state,attempt,started,base_seq) "
                       "SELECT sid,?,'active',1,?,log_size FROM agent_sessions WHERE sid=?",
                       rid, int(tx.now() * 1000), sid)
            return Batch(lease, rid, events, 1, max(0, int(tx.now() * 1000) - rows[0]["received"]),
                         output_floor=tx.outputs, expires=tx.expires)

    def input_committed(self, lease: Lease, eid: str) -> bool:
        with self.owned(lease) as tx:
            if self.mongo is not None:
                writer = self._writers.get(lease)
                if writer and not writer.uncertain and eid in writer.inputs:
                    return True
                return bool(tx.one("SELECT 1 FROM agent_input_receipts WHERE sid=? AND input_id=?", lease.key, eid))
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
        if (self.pg and acp and batch.events[0]["acp"].get("turnId")
                and len(outputs) == 1 and outputs[0][0] == "text"):
            with self.tx(single=True) as tx:
                return queue_text(tx, batch, outputs[0][1])
        with (self.tx() if self.pg and not acp else self.owned(batch.lease)) as tx:
            return self._emit(tx, batch, outputs)

    def emit(self, batch: Batch, kind: str, payload: Json) -> Json | None:
        outputs = self.emit_many(batch, [(kind, payload)])
        return outputs[0] if outputs else None

    def finish(self, batch: Batch, kind: str, payload: Json, *, silent: bool = False,
               device_receipts: dict[str, int] | None = None, extraction_ids: list[str] | None = None,
               clear_extractions: bool = False) -> bool:
        """Commit the reply and return whether its candidate extraction was queued."""
        sid, rid = batch.lease.key, batch.run_id
        candidate = None
        writer = self._writers.get(batch.lease)
        outcome = _settlement.get()
        pending = None
        with self.owned(batch.lease) as tx:
            if self.mongo is not None and writer is None:
                raise LostLease("Mongo writer not acquired")
            if kind == "error" and batch.events[0].get("acp", {}).get("background"):
                self._suspend(tx, batch)
                return False
            # A control-only batch must not rewrite unchanged log metadata.
            acp = "acp" in batch.events[0]
            log_size = None
            if writer is not None and writer.pending:
                # Input receipts must precede ACP projection. Its sequence
                # allocation can also record the log size in the same row.
                writer.settle(tx, write_size=not acp)
                if acp:
                    log_size = writer.size
            if acp:
                finish_acp(tx, batch, kind, payload, silent, log_size=log_size)
            elif not silent:
                self._emit(tx, batch, [(kind, payload)])
            if clear_extractions or batch.events[0]["type"] == "memory.revoked":
                tx.execute("DELETE FROM agent_extractions WHERE sid=?", sid)
            elif extraction_ids and kind == "completed" and not silent:
                # Check this particular run's stop before _retire_stops consumes it.
                target = ("body::jsonb->'payload'->>'runId'" if self.pg else "json_extract(body,'$.payload.runId')")
                candidate = tx.one(
                    "INSERT INTO agent_extractions(sid,rid,input_ids) SELECT ?,?,? WHERE NOT EXISTS "
                    "(SELECT 1 FROM agent_inbox WHERE sid=? AND state IN ('pending','active') "
                    f"AND (kind='memory.revoked' OR (kind='run.cancel' AND operation IS NULL AND {target}=?))) "
                    "ON CONFLICT DO NOTHING RETURNING EXISTS (SELECT 1 FROM agent_extractions "
                    "WHERE sid=? AND rid<>?) AS older", sid, rid, encode(extraction_ids), sid, rid, sid, rid,
                )
            if kind == "cancelled" or batch.events[0].get("acp", {}).get("turnId"):
                self._retire_stops(tx, sid, rid)
            finish_receipts(tx, batch, kind, payload, silent, device_receipts)
            finish = "UPDATE agent_runs SET state=?,finished=? WHERE sid=? AND rid=? AND state='active'"
            args = kind, int(tx.now() * 1000), sid, rid
            # A control can borrow a saturated tenant's slot. Do not turn it into a chat slot.
            if (outcome is not None and outcome.batch is batch
                    and batch.events[0]["type"] not in _CONTROLS):
                pending = tx.one(
                    finish + " RETURNING EXISTS (SELECT 1 FROM agent_inbox WHERE sid=? AND state='pending') AS backlog,"
                    "EXISTS (SELECT 1 FROM agent_operations WHERE sid=? AND check_at<=? "
                    "AND (result IS NULL OR cancel_requested=1)) AS due",
                    *args, sid, sid, tx.now(),
                )
            else:
                tx.execute(finish, *args)
            tx.execute("UPDATE agent_inbox SET state='done' WHERE sid=? AND run=? AND state='active'", sid, rid)
            if batch.events[0]["type"] == "run.cancel" and batch.events[0]["payload"].get("operationId"):
                # A concurrent main stop could not activate the blocked run
                # while the independent child cancellation was active.
                blocked = tx.one("SELECT r.rid,s.log_size FROM agent_runs r JOIN agent_sessions s ON s.sid=r.sid "
                                 "WHERE r.sid=? AND r.state='blocked'", sid)
                if (blocked and self._pending_stops(tx, sid, blocked["rid"])
                        and can_resume(tx, sid, blocked["rid"], blocked["log_size"])):
                    self.activate_run(tx, sid, blocked["rid"], blocked["log_size"])
        if writer is not None:
            writer.inputs.clear()
            writer.pending = False
        if pending is not None and outcome is not None:
            # Publish the hint only after commit. start() rechecks eligibility and priority.
            if kind == "completed":
                outcome.completed_at = time.monotonic()
                outcome.pending = bool(pending["backlog"])
            outcome.due = bool(pending["due"])
            outcome.extraction_queued = candidate is not None
        if candidate is not None and (window := current_extraction(batch.lease)) is not None:
            window.older = bool(candidate["older"])
        return candidate is not None

    def extraction_backlog(self, lease: Lease, batch: Batch | None) -> bool:
        """A scheduling hint only. start() rechecks all admission conditions."""
        outcome = _settlement.get()
        if outcome is not None and outcome.batch is batch and outcome.pending:
            return True
        with self.tx(single=True) as tx:
            return bool(tx.one("SELECT 1 FROM agent_inbox WHERE sid=? AND state='pending' LIMIT 1", lease.key))

    @staticmethod
    def note_extraction_backlog(batch: Batch) -> None:
        """Only the original, committed turn may extend its own reuse hint."""
        outcome = _settlement.get()
        if outcome is not None and outcome.batch is batch and outcome.extraction_queued:
            outcome.pending = True

    @staticmethod
    def _pending_stops(tx: Tx, sid: str, rid: str) -> list[str]:
        # Retire only the stop sent to this shared reply. Targeted device stops remain pending.
        rows = tx.execute("SELECT eid,body FROM agent_inbox WHERE sid=? AND kind='run.cancel' "
                          "AND operation IS NULL AND state='pending'", sid).fetchall()
        return [row["eid"] for row in rows if json.loads(row["body"])["payload"].get("runId") == rid]

    @classmethod
    def _retire_stops(cls, tx: Tx, sid: str, rid: str) -> None:
        for eid in cls._pending_stops(tx, sid, rid):
            tx.execute("UPDATE agent_inbox SET state='done',run=? WHERE sid=? AND eid=?", rid, sid, eid)

    def _suspend(self, tx: Tx, batch: Batch) -> None:
        if self.mongo is not None:
            self._writers[batch.lease].suspend(tx, batch.run_id)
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
            writer = self._writers.get(batch.lease)
            if writer is not None and writer.uncertain:
                tx.execute("UPDATE agent_mongo_sessions SET failed_at=? WHERE sid=?", writer.size, sid)
                return False
            if row["failures"] == 3 and self._pending_stops(tx, sid, rid):
                # A stop can arrive after the final poll but before suspension.
                # Give recovery one attempt to project a committed reply or cancel.
                return False
            self._suspend(tx, batch)
            return True

    def resume(self, scope: Scope, rid: str) -> bool:
        """Operator retry of the original run after fixing a persistent infrastructure fault."""
        sid = scope.key
        with self.tx() as tx:
            row = tx.one("SELECT owner,expires,log_size FROM agent_sessions WHERE sid=?" + tx.lock, sid)
            if not row or row["expires"] > tx.now():
                return False
            if not can_resume(tx, sid, rid, row["log_size"]):
                return False
            self.activate_run(tx, sid, rid, row["log_size"])
            tx.execute("UPDATE agent_sessions SET owner=NULL,expires=0,ready=? WHERE sid=?", tx.now(), sid)
            return True

    @staticmethod
    def activate_run(tx: Tx, sid: str, rid: str, log_size: int) -> None:
        """Caller holds the session lock and has verified can_resume."""
        tx.execute("UPDATE agent_runs SET state='active',failures=0,base_seq="
                   "CASE WHEN suspend_seq=? THEN base_seq ELSE ? END WHERE sid=? AND rid=?",
                   log_size, log_size, sid, rid)
        tx.execute("UPDATE agent_inbox SET state='active' WHERE sid=? AND run=? AND state='suspended'", sid, rid)

    @staticmethod
    def _install_output_queue(tx: Tx) -> None:
        """Register pending sessions in the transaction that inserts each outbox packet."""
        if tx.postgres:
            if tx.one("SELECT 1 FROM pg_trigger WHERE tgrelid='agent_outbox'::regclass "
                      "AND tgname='agent_output_enqueued'"):
                return
            # Lock an existing queue row without rewriting it. A publisher can
            # remove that row when drained, so DO NOTHING alone can lose a wake.
            tx.execute("""
                CREATE OR REPLACE FUNCTION agent_enqueue_output() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    INSERT INTO agent_output_queue(sid,ready)
                    VALUES (NEW.sid,EXTRACT(EPOCH FROM clock_timestamp()))
                    ON CONFLICT (sid) DO UPDATE SET ready=excluded.ready WHERE FALSE;
                    RETURN NULL;
                END;
                $$
            """)
            tx.execute("CREATE TRIGGER agent_output_enqueued AFTER INSERT ON agent_outbox "
                       "FOR EACH ROW WHEN (NEW.sent=0) EXECUTE FUNCTION agent_enqueue_output()")
        else:
            if tx.one("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='agent_output_enqueued'"):
                return
            tx.execute("""
                CREATE TRIGGER agent_output_enqueued AFTER INSERT ON agent_outbox WHEN NEW.sent=0 BEGIN
                    INSERT INTO agent_output_queue(sid,ready) VALUES (NEW.sid,(julianday('now')-2440587.5)*86400)
                    ON CONFLICT (sid) DO NOTHING;
                END
            """)
        # Only the initial upgrade needs a backfill. Sent history stays untouched.
        tx.execute("INSERT INTO agent_output_queue(sid,ready) "
                   "SELECT DISTINCT sid,0 FROM agent_outbox WHERE sent=0 ON CONFLICT (sid) DO NOTHING")

    def claim_outputs(self, limit: int, seconds: float = 3) -> tuple[str, list[Json]]:
        """Lease whole sessions, returning a bounded prefix of each before any network I/O."""
        if limit < 1:
            return "", []
        owner = uuid4().hex
        events, empty = [], []
        with self.tx(single=self.pg) as tx:
            if self.pg:
                rows = tx.execute("""
                    WITH due AS (
                        SELECT sid FROM agent_output_queue
                        WHERE ready<=EXTRACT(EPOCH FROM statement_timestamp())
                        ORDER BY ready,sid LIMIT ? FOR UPDATE SKIP LOCKED
                    ), claimed AS (
                        UPDATE agent_output_queue SET owner=?, ready=EXTRACT(EPOCH FROM clock_timestamp())+?
                        WHERE sid IN (SELECT sid FROM due) RETURNING sid
                    )
                    SELECT c.sid,page.body FROM claimed c LEFT JOIN LATERAL (
                        SELECT seq,body FROM agent_outbox WHERE sid=c.sid AND sent=0 ORDER BY seq
                        LIMIT (SELECT ? / NULLIF(COUNT(*),0) FROM claimed)
                    ) page ON TRUE ORDER BY c.sid,page.seq
                """, limit, owner, seconds, limit)
                for row in rows:
                    if row["body"] is None:
                        empty.append(row["sid"])
                    else:
                        events.append(json.loads(row["body"]))
            else:
                sessions = tx.execute("UPDATE agent_output_queue SET owner=?,ready=? WHERE sid IN "
                                      "(SELECT sid FROM agent_output_queue WHERE ready<=? ORDER BY ready,sid LIMIT ?) "
                                      "RETURNING sid", owner, tx.now() + seconds, tx.now(), limit).fetchall()
                for session in sessions:
                    rows = tx.execute("SELECT body FROM agent_outbox WHERE sid=? AND sent=0 ORDER BY seq LIMIT ?",
                                      session["sid"], limit // len(sessions)).fetchall()
                    if not rows:
                        empty.append(session["sid"])
                    events.extend(json.loads(row["body"]) for row in rows)
        if empty:
            # An older publisher can drain a session without retiring its queue entry.
            self._settle_outputs({sid: [] for sid in empty}, owner, None)
        return owner, events

    def unsent(self, limit: int) -> list[Json]:
        with self.tx(single=True) as tx:
            # Session locks serialize inserts. Sequence numbers from different
            # sessions are unrelated and must not determine priority.
            order = "dispatch_order,sid,seq" if self.pg else "rowid"
            rows = tx.execute(f"SELECT body FROM agent_outbox WHERE sent=0 ORDER BY {order} LIMIT ?", limit)
            return [json.loads(row["body"]) for row in rows]

    def extend_outputs(self, owner: str, events: list[Json]) -> bool:
        """Keep a slow Redis page live without reclaiming an expired lease."""
        sids = sorted({Scope.parse(event["scope"]).key for event in events})
        slots = ",".join("?" for _ in sids)
        with self.tx() as tx:
            rows = tx.execute(f"SELECT sid,ready FROM agent_output_queue WHERE sid IN ({slots}) AND owner=? "
                              "ORDER BY sid" + tx.lock, *sids, owner).fetchall()
            now = tx.now()
            live = [row["sid"] for row in rows if row["ready"] > now]
            if live:
                slots = ",".join("?" for _ in live)
                tx.execute(f"UPDATE agent_output_queue SET ready=? WHERE sid IN ({slots})", now + 3, *live)
            return bool(live)

    def release_outputs(self, owner: str, events: list[Json]) -> None:
        """Return only this owner's sessions without settling any packet or ACK."""
        if events:
            self._settle_outputs({Scope.parse(e["scope"]).key: [] for e in events}, owner, None)

    def mark_sent(self, events: list[Json], retry_seconds: float | None = None, *, owner: str | None = None) -> int:
        """Fence stale publishers and advance the repair watermark with the same commit."""
        if not events:
            return 0
        grouped: dict[str, list[Json]] = {}
        for event in events:
            grouped.setdefault(Scope.parse(event["scope"]).key, []).append(event)
        return self._settle_outputs(grouped, owner, retry_seconds)

    def _settle_outputs(self, grouped: dict[str, list[Json]], owner: str | None, retry_seconds: float | None) -> int:
        with self.tx() as tx:
            slots = ",".join("?" for _ in grouped)
            fence = "owner IS NULL" if owner is None else "owner=?"
            args = () if owner is None else (owner,)
            rows = tx.execute(f"SELECT sid,ready FROM agent_output_queue WHERE sid IN ({slots}) AND {fence} "
                              "ORDER BY sid" + tx.lock, *grouped, *args).fetchall()
            # Read the database clock only after waiting for any concurrent enqueue.
            now = tx.now()
            sids = [r["sid"] for r in rows if owner is None or r["ready"] > now]
            if not sids:
                return 0
            eids = [e["eventId"] for sid in sids for e in grouped[sid]]
            sent = 0
            if eids:
                slots = ",".join("?" for _ in eids)
                sent = tx.execute(f"UPDATE agent_outbox SET sent=1 WHERE sent=0 AND eid IN ({slots})", *eids).rowcount
            slots = ",".join("?" for _ in sids)
            drained = tx.execute(f"DELETE FROM agent_output_queue WHERE sid IN ({slots}) AND NOT EXISTS "
                                 "(SELECT 1 FROM agent_outbox WHERE sid=agent_output_queue.sid AND sent=0)",
                                 *sids).rowcount
            if drained < len(sids):
                tx.execute(f"UPDATE agent_output_queue SET owner=NULL,ready=? WHERE sid IN ({slots})", now, *sids)
            if retry_seconds is None:
                return sent
            # One row per session, updated once per publication batch. A busy
            # session must not keep postponing repair of its first gap.
            high = {sid: max(e["sequence"] for e in grouped[sid]) for sid in sids}
            due = now + retry_seconds
            values = ",".join("(?,?,?)" for _ in high)
            tx.execute("INSERT INTO agent_output_progress(sid,published,retry_at) VALUES " + values +
                       " ON CONFLICT(sid) DO UPDATE SET published=excluded.published,retry_at=CASE "
                       "WHEN agent_output_progress.confirmed=agent_output_progress.published "
                       "THEN excluded.retry_at ELSE agent_output_progress.retry_at END "
                       "WHERE excluded.published>agent_output_progress.published",
                       *(v for sid in sorted(high) for v in (sid, high[sid], due)))
            return sent

    def due_outputs(self, limit: int, retry_seconds: float) -> dict[str, int]:
        """Reserve a bounded set of lagging sessions. No SQL lock during Redis I/O."""
        with self.tx(single=self.pg) as tx:
            if self.pg:
                rows = tx.execute("WITH due AS (SELECT sid FROM agent_output_progress WHERE confirmed<published "
                                  "AND retry_at<=EXTRACT(EPOCH FROM statement_timestamp()) "
                                  "ORDER BY retry_at,sid LIMIT ? FOR UPDATE SKIP LOCKED) "
                                  "UPDATE agent_output_progress SET retry_at=EXTRACT(EPOCH FROM clock_timestamp())+? "
                                  "WHERE sid IN (SELECT sid FROM due) RETURNING sid,confirmed", limit, retry_seconds)
                return {r["sid"]: r["confirmed"] for r in rows}
            rows = tx.execute("SELECT sid,confirmed FROM agent_output_progress WHERE confirmed<published AND retry_at<=? "
                              "ORDER BY retry_at,sid LIMIT ?",
                              tx.now(), limit).fetchall()
            keys = [r["sid"] for r in rows]
            if keys:
                slots = ",".join("?" for _ in keys)
                tx.execute(f"UPDATE agent_output_progress SET retry_at=? WHERE sid IN ({slots})",
                           tx.now() + retry_seconds, *keys)
            return {r["sid"]: r["confirmed"] for r in rows}

    def reconcile_outputs(self, received: dict[str, int], limit: int) -> list[Json]:
        """Persist cumulative ACKs, then replay the oldest unconfirmed prefix per session."""
        if not received:
            return []
        with self.tx() as tx:
            # One cumulative update for the batch. In the normal case no
            # packet bodies are loaded. Limit reads independently for each gap.
            values = ",".join("(?,?)" for _ in received)
            slots = ",".join("?" for _ in received)
            if tx.postgres:
                # Match the publisher's SID order even if UPDATE ... FROM uses a hash join.
                tx.execute(f"SELECT sid FROM agent_output_progress WHERE sid IN ({slots}) ORDER BY sid FOR UPDATE",
                           *received)
            tx.execute(f"WITH a(sid,seq) AS (VALUES {values}) UPDATE agent_output_progress AS p "
                       "SET confirmed=a.seq FROM a WHERE p.sid=a.sid AND a.seq>p.confirmed AND a.seq<=p.published",
                       *(v for sid in sorted(received) for v in (sid, received[sid])))
            gaps = tx.execute("SELECT sid,confirmed,published FROM agent_output_progress "
                              f"WHERE confirmed<published AND sid IN ({slots})", *received).fetchall()
            events = []
            for row in gaps:
                rows = tx.execute("SELECT body FROM agent_outbox WHERE sid=? AND seq>? AND seq<=? "
                                  "AND sent=1 ORDER BY seq LIMIT ?", row["sid"], row["confirmed"],
                                  row["published"], limit)
                events.extend(json.loads(r["body"]) for r in rows)
            return events

    def dispatch_remaining(self, scope: Scope, rid: str, epoch: int, operation: str) -> float:
        """Adjudicate at the receiver's request, even before a new writer sends its first RPC."""
        with self.tx() as tx:
            row = tx.one("SELECT expires FROM agent_sessions WHERE sid=? AND epoch=? AND owner IS NOT NULL"
                         + tx.lock, scope.key, epoch)
            # Run settlement may have completed while the session lock was
            # contended. Read its state in a new statement under that lock.
            clock = "EXTRACT(EPOCH FROM clock_timestamp())" if self.pg else str(tx.now())
            target = ("i.body::jsonb->'payload'->>'runId'" if self.pg else "json_extract(i.body,'$.payload.runId')")
            if not row or not tx.one(
                "SELECT 1 FROM agent_runs r WHERE r.sid=? AND r.rid=? AND "
                "(r.state='active' OR EXISTS (SELECT 1 FROM agent_operations o WHERE o.sid=r.sid "
                "AND o.rid=r.rid AND o.operation=? AND o.method='session.cancel' AND o.result IS NULL) "
                "OR (r.state='completed' AND EXISTS (SELECT 1 FROM agent_operations o JOIN agent_extractions e "
                "ON e.sid=o.sid AND e.rid=o.rid WHERE o.sid=r.sid AND o.rid=r.rid AND o.operation=? "
                "AND o.method='memory.extract' AND o.result IS NULL "
                "AND o.request=('{\"candidatesOnly\":true,\"inputIds\":' || e.input_ids || '}')) AND NOT EXISTS "
                "(SELECT 1 FROM agent_inbox i WHERE i.sid=r.sid AND i.state IN ('pending','active') "
                f"AND (i.kind='memory.revoked' OR (i.kind='run.cancel' AND i.operation IS NULL AND {target}=r.rid)))) "
                "OR EXISTS (SELECT 1 FROM agent_stop_probes p JOIN agent_acp_calls a "
                "ON a.sid=p.sid AND a.operation=p.operation JOIN agent_operations o "
                "ON o.sid=p.sid AND o.operation=p.target WHERE p.sid=r.sid AND o.rid=r.rid "
                f"AND p.operation=? AND p.epoch=? AND a.reply IS NULL AND a.deadline>1000*{clock} "
                "AND o.method IN ('session.start','session.send') AND o.cancel_requested=1))",
                scope.key, rid, operation, operation, operation, epoch,
            ):
                return 0.0
            # The receiver measures from BEFORE queueing the request. Never
            # hand off the epoch during the remaining life of a positive reply.
            # A fixed window lets the peer enforce the same deadline through
            # its transaction commit. Never grant a shorter undisclosed TTL.
            if row["expires"] - tx.now() < DISPATCH_SECONDS:
                return 0.0
            tx.execute("INSERT INTO agent_dispatch_grants(sid,until_at) VALUES(?,?) ON CONFLICT(sid) "
                       "DO UPDATE SET until_at=excluded.until_at WHERE agent_dispatch_grants.until_at<excluded.until_at",
                       scope.key, tx.now() + DISPATCH_SECONDS)
            return DISPATCH_SECONDS


class SessionStore:
    """Reuse SessionLog's projection, compaction and interruption repair with a fenced sink."""

    def __init__(self, db: Database, lease: Lease):
        self.db = db
        self.lease = lease
        self.generation = db._writers[lease].generation if lease in db._writers else None

    def matches(self, lease: Lease, size: int) -> bool:
        writer = self.db._writers.get(lease)
        return self.db.mongo is None or (writer is not None and not writer.uncertain
                                         and writer.generation == self.generation and writer.size == size)

    def open(self) -> SessionLog:
        if self.db.mongo is None:
            return self._open_sql()
        try:
            return self._open_mongo()
        except (SessionLogCorrupted, log_binding.InvalidLogData) as exc:
            log_binding.quarantine(self.db, self.lease, exc)
            raise

    def _open_mongo(self) -> SessionLog:
        writer = self.db._writers.get(self.lease)
        if not writer or writer.generation != self.generation or writer.uncertain:
            raise LostLease("Mongo writer not acquired")
        session = self.db.snapshot(self.lease, "check")[0]
        if session["log_version"] != SESSION_LOG_VERSION:
            raise SessionLogIncompatible("unsupported session log version")
        events = []
        end = time.monotonic() + self.db.cold_read_seconds
        upper, generation = writer.size, writer.generation
        for start in range(0, upper, 256):
            stop = min(start + 256, upper)
            page = writer.backend.read(self.lease, generation, start, stop)
            if time.monotonic() >= end:
                raise TimeoutError("cold session recovery exceeded total budget")
            if len(page) != stop - start:
                raise SessionLogCorrupted("incomplete Mongo log")
            for seq, event in enumerate(page, start):
                if event["seq"] != seq:
                    raise SessionLogCorrupted("invalid Mongo log sequence")
                if event["type"] not in KNOWN_EVENT_TYPES and event.get("ignorable") is not True:
                    raise SessionLogIncompatible("unknown required event")
            events.extend(page)
        if upper > 256:
            self.db.check(self.lease)
        return self._log(session, events)

    def _open_sql(self) -> SessionLog:
        rows = self.db.snapshot(self.lease, "history")
        session = rows[0]
        if session["log_version"] != SESSION_LOG_VERSION:
            raise SessionLogIncompatible("unsupported session log version")
        events = []
        for row in rows:
            if row["body"] is None:
                continue
            try:
                record = checked("session_event", json.loads(row["body"]))
            except (TypeError, ValueError, RecursionError) as exc:
                raise SessionLogCorrupted("invalid SQL session event") from exc
            if record["sequence"] != len(events) + 1 or record["record"]["seq"] != len(events):
                raise SessionLogCorrupted("invalid cloud log sequence")
            event = record["record"]
            if event["type"] not in KNOWN_EVENT_TYPES and event.get("ignorable") is not True:
                raise SessionLogIncompatible("unknown required event")
            events.append(event)
        if len(events) != session["log_size"]:
            raise SessionLogCorrupted("incomplete cloud log")
        return self._log(session, events)

    def _log(self, session: Any, events: list[Json]) -> SessionLog:
        sid = self.lease.key
        header = dict(type="session", version=SESSION_LOG_VERSION, id=self.lease.scope.session_id,
                      createdAt=session["created"], cwd=sid)
        log = SessionLog(Path(sid) / "session.jsonl", header, events, None, None, commit_events=self.commit)
        log._newly_created = not events
        return log

    def commit(self, start: int, events: list[Json]) -> None:
        try:
            if self.db.mongo is not None:
                writer = self.db._writers.get(self.lease)
                if not writer or writer.generation != self.generation:
                    raise LostLease("Mongo writer changed")
                try:
                    writer.append(start, events)
                except log_binding.InvalidLogData as exc:
                    # Only a failed replay of already committed bytes qualifies.
                    log_binding.quarantine(self.db, self.lease, exc)
                    raise
                return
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
