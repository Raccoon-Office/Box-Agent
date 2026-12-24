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
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Iterator
from uuid import uuid4

from ..session_log import KNOWN_EVENT_TYPES, SESSION_LOG_VERSION, SessionLog, SessionLogCorrupted, SessionLogIncompatible
from .contracts import Batch, Json, Lease, LogReservation, Scope, checked, digest, encode
from .delegation import finish_receipts
from .inbox import assistant_prefix
from .interactions import SCHEMA as QUESTION_SCHEMA
from .mongo_log import InvalidLogHead
from .recovery import can_resume, interruption
from .exchange import finish_acp, queue_outputs, queue_packet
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
    log_version INTEGER NOT NULL DEFAULT 1, binding TEXT, inputs BIGINT NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS agent_recoverable_sessions ON agent_sessions(sid) WHERE ready IS NOT NULL;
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
    outputs BIGINT NOT NULL DEFAULT 0, failures INTEGER NOT NULL DEFAULT 0, suspend_seq BIGINT, stream_started INTEGER,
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
    deadline BIGINT NOT NULL, binding TEXT, reply TEXT, rid TEXT, epoch BIGINT,
    PRIMARY KEY(sid,rpc), UNIQUE(sid,operation)
);
CREATE INDEX IF NOT EXISTS agent_acp_expiry ON agent_acp_calls(sid,deadline);
CREATE TABLE IF NOT EXISTS agent_stop_probes (
    sid TEXT NOT NULL, operation TEXT NOT NULL, target TEXT NOT NULL, epoch BIGINT NOT NULL,
    PRIMARY KEY(sid,operation),
    FOREIGN KEY(sid,operation) REFERENCES agent_acp_calls(sid,operation) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS agent_device_subscriptions (sid TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS agent_operations (
    sid TEXT NOT NULL, operation TEXT NOT NULL, rid TEXT NOT NULL, method TEXT NOT NULL,
    request TEXT NOT NULL, result TEXT, cancel_requested INTEGER NOT NULL DEFAULT 0,
    check_at DOUBLE PRECISION, checks INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(sid,operation)
);
CREATE TABLE IF NOT EXISTS agent_outbox (
    sid TEXT NOT NULL, seq BIGINT NOT NULL, eid TEXT NOT NULL, body TEXT NOT NULL,
    sent INTEGER NOT NULL DEFAULT 0, rid TEXT NOT NULL, report_turn TEXT, PRIMARY KEY(sid,seq)
);
CREATE UNIQUE INDEX IF NOT EXISTS agent_output_delivery ON agent_outbox(eid);
CREATE INDEX IF NOT EXISTS agent_output_run ON agent_outbox(sid,rid,seq);
CREATE INDEX IF NOT EXISTS agent_output_prefix ON agent_outbox(sid,seq) WHERE sent=0;
CREATE TABLE IF NOT EXISTS agent_bindings (
    user_id TEXT PRIMARY KEY, binding TEXT NOT NULL UNIQUE, expires DOUBLE PRECISION NOT NULL, sid TEXT
);
CREATE INDEX IF NOT EXISTS agent_expired_bindings ON agent_bindings(expires);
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
    completed_at: float | None = None


_settlement: ContextVar[_Settlement | None] = ContextVar("cloud_settlement", default=None)


@contextmanager
def watch_settlement(batch: Batch) -> Iterator[_Settlement]:
    """Expose scheduling hints only after this batch commits."""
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

    @property
    def clock(self) -> str:
        return "EXTRACT(EPOCH FROM clock_timestamp())" if self.postgres else str(self.now())

    @property
    def user(self) -> str:
        return "(scope::jsonb->>'userId')" if self.postgres else "json_extract(scope,'$.userId')"

    def binding_expiry(self, user_id: str, binding: str, sid: str | None = None) -> float:
        lock = " FOR SHARE" if self.postgres else ""
        row = self.one(f"SELECT sid,expires,{self.clock} AS ts FROM (SELECT sid,expires FROM agent_bindings "
                       f"WHERE user_id=? AND binding=?{lock}) AS locked", user_id, binding)
        if not row or row["expires"] <= float(row["ts"]) or (sid and row["sid"] not in (None, sid)):
            raise LostLease("connection expired or replaced")
        return row["expires"]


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

            # A paused runner may hold session and binding locks between SQL
            # statements. Roll it back before the gateway's lock wait expires.
            self.pool = ConnectionPool(
                dsn, min_size=1, max_size=pool_size, timeout=8, open=True,
                kwargs={"row_factory": dict_row, "connect_timeout": 5,
                        "options": ("-c statement_timeout=10000 -c lock_timeout=5000 "
                                    "-c idle_in_transaction_session_timeout=3000")},
            )
        else:
            self.local = sqlite3.connect(dsn, check_same_thread=False, isolation_level=None)
            self.local.row_factory = sqlite3.Row
        try:
            self._initialize()
        except Exception:
            self.close()
            raise

    def _initialize(self) -> None:
        with self.tx() as tx:
            if self.pg:
                tx.execute("SELECT pg_advisory_xact_lock(271639821)")
            for statement in (_SCHEMA + QUESTION_SCHEMA + log_binding.SCHEMA).split(";"):
                if statement.strip():
                    tx.execute(statement)
            self._install_connections(tx)
            self._install_prompt_turns(tx)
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
            join, guard, lock = "", "s.binding IS NULL", tx.lock
            binding_until = "NULL"
            expiry = "s.expires"
            args = ()
            if lease.binding is not None:
                join = " JOIN agent_bindings b ON b.binding=s.binding"
                binding_until = "b.expires"
                guard = "b.user_id=? AND s.binding=?"
                args = (lease.scope.user_id, lease.binding)
                lock = " FOR UPDATE OF s FOR SHARE OF b" if self.pg else ""
                expiry = "LEAST(s.expires,b.expires)" if self.pg else "MIN(s.expires,b.expires)"
            # The clock must be sampled after both row locks were granted.
            row = tx.one(
                f"SELECT expires,outputs,bound_until,{tx.clock} AS ts FROM (SELECT {expiry} AS expires,"
                f"s.outputs,{binding_until} AS bound_until "
                f"FROM agent_sessions s{join} WHERE s.sid=? AND s.owner=? AND s.epoch=? AND {guard}{lock}) AS locked",
                lease.key, lease.worker, lease.epoch, *args)
            if self.pg and row:
                tx._now = float(row["ts"])
            if not row or row["expires"] <= tx.now():
                raise LostLease("expired or superseded session writer")
            tx.expires, tx.outputs, tx.bound_until = row["expires"], row["outputs"], row["bound_until"]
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
            args = ()
            guard = "s.binding IS NULL"
            expires = "s.expires"
            if lease.binding is not None:
                guard = f"s.binding=? AND b.user_id=? AND b.expires>{clock}"
                args = (lease.binding, lease.scope.user_id)
                joins[source] += " JOIN agent_bindings b ON b.binding=s.binding"
                expires = "LEAST(s.expires,b.expires)" if self.pg else "MIN(s.expires,b.expires)"
            if source in ("binding", "check"):
                columns += f",{expires}-{clock} AS remaining,s.ready"
            rows = tx.execute(
                f"SELECT {columns} FROM agent_sessions s{joins[source]} "
                f"WHERE s.sid=? AND s.owner=? AND s.epoch=? AND s.expires>{clock} AND {guard}{order[source]}",
                lease.key, lease.worker, lease.epoch, *args,
            ).fetchall()
        if not rows:
            raise LostLease("expired or superseded session writer")
        return rows

    @staticmethod
    def _install_connections(tx: Tx) -> None:
        # Historical attempts have no trustworthy stream marker. Leave them
        # NULL so recovery never treats an ambiguous send as a fresh turn.
        for table, column, definition in (
            ("agent_sessions", "binding", "TEXT"),
            ("agent_sessions", "inputs", "BIGINT NOT NULL DEFAULT 0"),
            ("agent_runs", "stream_started", "INTEGER"),
            ("agent_bindings", "sid", "TEXT"),
            ("agent_acp_calls", "rid", "TEXT"),
            ("agent_acp_calls", "epoch", "BIGINT"),
            ("agent_outbox", "report_turn", "TEXT"),
        ):
            exists = (tx.one("SELECT 1 FROM pg_attribute WHERE attrelid=?::regclass "
                             "AND attname=? AND NOT attisdropped", table, column)
                      if tx.postgres else tx.one(f"SELECT 1 FROM pragma_table_info('{table}') WHERE name=?", column))
            if not exists:
                tx.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
        tx.execute("CREATE INDEX IF NOT EXISTS agent_output_reports ON agent_outbox(sid,seq) "
                   "WHERE report_turn IS NOT NULL")
        tx.execute(f"CREATE INDEX IF NOT EXISTS agent_user_sessions ON agent_sessions ({tx.user},sid)")

        # Switch over only after the legacy senders are stopped and all their
        # acknowledgement windows closed. Never discard pending logical output.
        legacy = (tx.one("SELECT to_regclass('agent_output_progress') AS name")["name"]
                  if tx.postgres else tx.one("SELECT 1 FROM sqlite_master WHERE name='agent_output_progress'"))
        if legacy and tx.one("SELECT 1 FROM agent_output_progress WHERE confirmed<published LIMIT 1"):
            raise RuntimeError("drain outstanding output acknowledgements before the WebSocket migration")
        if tx.postgres:
            if tx.one("SELECT 1 FROM pg_attribute WHERE attrelid='agent_outbox'::regclass "
                      "AND attname='dispatch_order' AND NOT attisdropped"):
                tx.execute("DROP TRIGGER IF EXISTS agent_output_enqueued ON agent_outbox")
                tx.execute("DROP FUNCTION IF EXISTS agent_enqueue_output()")
                tx.execute("ALTER TABLE agent_outbox DROP COLUMN dispatch_order")
                tx.execute("DROP SEQUENCE IF EXISTS agent_dispatch_order")
        else:
            tx.execute("DROP TRIGGER IF EXISTS agent_output_enqueued")
        tx.execute("DROP TABLE IF EXISTS agent_output_progress")
        tx.execute("DROP TABLE IF EXISTS agent_output_queue")
        tx.execute("DROP INDEX IF EXISTS agent_ready")

    def bind(self, user_id: str, binding: str, seconds: float = 30, *, sid: str | None = None) -> bool:
        """Only the first connection for a user, or a successor after expiry, wins."""
        if not user_id or not binding or seconds <= 0:
            raise ValueError("invalid connection binding")
        with self.tx(single=True) as tx:
            return bool(tx.one(
                f"INSERT INTO agent_bindings(user_id,binding,expires,sid) VALUES (?,?,{tx.clock}+?,?) "
                "ON CONFLICT(user_id) DO UPDATE SET binding=excluded.binding,expires=excluded.expires,sid=excluded.sid "
                f"WHERE agent_bindings.expires<={tx.clock} RETURNING user_id", user_id, binding, seconds, sid))

    def open_socket(self, scope: Scope, binding: str) -> bool:
        """Fence leftovers from an expired connection before accepting new RPC IDs."""
        with self.tx() as tx:
            session = tx.one("SELECT sid FROM agent_sessions WHERE sid=?" + tx.lock, scope.key)
            tx.binding_expiry(scope.user_id, binding, scope.key)
            if not session:
                return False
            self._interrupt_socket(tx, scope.key)
            return bool(tx.one(f"SELECT 1 FROM agent_sessions WHERE sid=? AND {self._recoverable(tx)}", scope.key))

    def close_socket(self, scope: Scope, binding: str) -> None:
        """Only the connection still owning this exact scope may interrupt its turns."""
        with self.tx() as tx:
            tx.one("SELECT sid FROM agent_sessions WHERE sid=?" + tx.lock, scope.key)
            if tx.one("DELETE FROM agent_bindings WHERE user_id=? AND binding=? AND sid=? RETURNING sid",
                      scope.user_id, binding, scope.key):
                self._interrupt_socket(tx, scope.key)

    @staticmethod
    def _interrupt_socket(tx: Tx, sid: str) -> None:
        # Lifecycle of the RPC is independent of the effects it may have started.
        # Do not release the writer here. Mongo revocation or expiry fences handoff.
        rows = tx.execute(
            "UPDATE agent_inbox SET state='done' WHERE sid=? AND state IN ('active','pending','suspended') "
            "AND (kind IN ('user.message','user.supplement','acp.withdraw') "
            "OR (kind='run.cancel' AND operation IS NULL)) RETURNING run,eid,kind", sid,
        ).fetchall()
        for rid in {r["run"] for r in rows if r["kind"] == "user.message" and r["run"]}:
            answer = tx.one("SELECT i.eid,i.body FROM agent_inbox i JOIN agent_questions q "
                            "ON q.sid=i.sid AND q.answer=i.eid WHERE i.sid=? AND i.run=? AND i.kind='user.message'",
                            sid, rid)
            if answer:
                eid = answer["eid"]
                if "deviceInput" in json.loads(answer["body"])["payload"]:
                    if not tx.one("SELECT 1 FROM agent_operations WHERE sid=? AND rid=? AND method='input.respond'",
                                  sid, rid):
                        tx.execute("UPDATE agent_questions SET answer=NULL WHERE sid=? AND answer=?", sid, eid)
                elif tx.one("SELECT 1 FROM agent_mongo_sessions WHERE sid=?", sid):
                    # An old Mongo write may still be in flight. Only the next
                    # fenced writer can prove the input was never committed.
                    tx.execute("UPDATE agent_inbox SET state='checking' WHERE sid=? AND eid=?", sid, eid)
                elif input_receipts.input_facts(tx, sid, eid) is None:
                    tx.execute("UPDATE agent_questions SET answer=NULL WHERE sid=? AND answer=?", sid, eid)
            tx.execute("UPDATE agent_runs SET state='interrupted',finished=? WHERE sid=? AND rid=? "
                       "AND state IN ('active','blocked','suspended')", int(tx.now() * 1000), sid, rid)
            tx.execute("UPDATE agent_delegations SET reader=NULL,read_seq=NULL WHERE sid=? AND reader=?", sid, rid)
            tx.execute("DELETE FROM agent_suspended_logs WHERE sid=? AND rid=?", sid, rid)
        if rows:
            # A queued answer can be submitted again. A submitted device decision
            # stays bound until the operation's outcome is known.
            pending = [r["eid"] for r in rows if r["kind"] == "user.message" and not r["run"]]
            for start in range(0, len(pending), 128):
                ids = pending[start:start + 128]
                slots = ",".join("?" for _ in ids)
                tx.execute(f"UPDATE agent_questions SET answer=NULL WHERE sid=? AND answer IN ({slots})", sid, *ids)
            tx.execute("UPDATE agent_sessions SET ready=CASE WHEN EXISTS (SELECT 1 FROM agent_inbox "
                       "WHERE sid=? AND state IN ('active','pending','checking')) THEN ? ELSE "
                       "(SELECT MIN(check_at) FROM agent_operations WHERE sid=? "
                       "AND (result IS NULL OR cancel_requested=1)) END WHERE sid=?", sid, tx.now(), sid, sid)
        tx.execute("UPDATE agent_outbox SET sent=-1 WHERE sid=? AND sent=0", sid)

        def field(column: str, path: str) -> str:
            if tx.postgres:
                return f"({column}::json #>> '{{{path.replace('.', ',')}}}')"
            return f"json_extract({column},'$.{path}')"

        # A socket write doesn't settle a child approval. Find its original RPC
        # by the live call's run, even if the previous socket finished writing.
        tx.execute(
            "UPDATE agent_outbox SET sent=0 WHERE sid=? AND seq IN ("
            "SELECT o.seq FROM agent_acp_calls a JOIN agent_delegations d ON d.sid=a.sid "
            f"AND d.operation={field('a.binding', 'operationId')} "
            "JOIN agent_outbox o ON o.sid=a.sid AND o.rid=a.rid "
            "WHERE a.sid=? AND a.deadline>? AND a.binding IS NOT NULL AND a.reply IS NULL "
            f"AND d.stopped=0 AND {field('d.body', 'status')}='waiting_approval' "
            f"AND {field('d.body', 'progress.approval.approvalRequestId')}={field('a.binding', 'requestId')} "
            f"AND {field('o.body', 'packet.method')}='session/request_permission' "
            f"AND {field('o.body', 'packet.id')}=a.rpc)", sid, sid, int(tx.now() * 1000))
        tx.execute("DELETE FROM agent_device_subscriptions WHERE sid=?", sid)

    def refresh_binding(self, user_id: str, binding: str, seconds: float = 30) -> bool:
        if seconds <= 0:
            raise ValueError("invalid connection duration")
        with self.tx(single=True) as tx:
            return bool(tx.one(
                f"UPDATE agent_bindings SET expires={tx.clock}+? WHERE user_id=? AND binding=? "
                f"AND expires>{tx.clock} RETURNING user_id", seconds, user_id, binding))

    def unbind(self, user_id: str, binding: str) -> None:
        with self.tx(single=True) as tx:
            tx.execute("DELETE FROM agent_bindings WHERE user_id=? AND binding=?", user_id, binding)

    def collect_bindings(self, limit: int = 64) -> int:
        """Bound cleanup after crashes. Reattachment never depends on this sweep."""
        with self.tx(single=True) as tx:
            clock = "EXTRACT(EPOCH FROM statement_timestamp())" if self.pg else str(tx.now())
            lock = " FOR UPDATE SKIP LOCKED" if self.pg else ""
            return tx.execute(
                "DELETE FROM agent_bindings WHERE user_id IN (SELECT user_id FROM agent_bindings "
                f"WHERE expires<={clock} ORDER BY expires LIMIT ?{lock}) AND expires<={clock}", limit,
            ).rowcount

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
        """Direct reservations and missed-wake discovery share eligibility checks."""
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

    def reserve(self, worker: str, seconds: float, *, sid: str, saturated: tuple[str, ...] = (),
                binding: str | None = None) -> Lease | None:
        """Fence exactly the session selected by this connection's local scheduler."""
        with self.tx(single=True) as tx:
            filters, params = self._candidate_filter(tx, saturated)
            share = " FOR SHARE" if self.pg else ""
            if binding is None:
                guard = (f"NOT EXISTS (SELECT 1 FROM agent_bindings WHERE user_id={tx.user} "
                         f"AND expires>{tx.clock})")
            else:
                guard = (f"EXISTS (SELECT 1 FROM agent_bindings WHERE user_id={tx.user} "
                         f"AND binding=? AND (sid IS NULL OR sid=agent_sessions.sid) AND expires>{tx.clock}{share})")
                params = (*params, binding)
            lock = " FOR UPDATE SKIP LOCKED" if self.pg else ""
            returning = "scope,epoch"
            with_log = self.pg and self.mongo is not None and binding is not None
            if with_log:
                # Lock the matching generation and binding in the claim statement.
                # A new log, migration or interrupted replacement needs full recovery.
                returning += (
                    ",log_size,log_version,(SELECT json_build_array(m.generation,m.last_non_device,"
                    f"LEAST(agent_sessions.expires,b.expires)-{tx.clock}) "
                    "FROM agent_mongo_sessions m JOIN agent_bindings b ON b.binding=agent_sessions.binding "
                    "WHERE m.sid=agent_sessions.sid AND m.replacing_size IS NULL FOR SHARE OF m,b) AS log"
                )
            started = time.monotonic()
            row = tx.one(
                f"UPDATE agent_sessions SET owner=?,binding=?,epoch=epoch+1,expires={tx.clock}+? "
                "WHERE sid=(SELECT sid FROM agent_sessions WHERE sid=? "
                f"AND ready<={tx.clock} AND expires<={tx.clock} {filters}AND {guard}{lock}) RETURNING {returning}",
                worker, binding, seconds, sid, *params,
            )
            if not row:
                return None
            scope = Scope.parse(json.loads(row["scope"]))
            grant = ControlLease if scope.tenant_id in saturated else Lease
            lease = grant(scope, worker, row["epoch"], binding)
            if with_log and row["log"] and row["log_version"] == SESSION_LOG_VERSION:
                generation, last, remaining = row["log"]
                snapshot = LogReservation(lease, started + float(remaining), generation, row["log_size"], last)
                lease = replace(lease, log=snapshot)
            return lease

    def _recoverable(self, tx: Tx, exclude: str = "") -> str:
        filters, _ = self._candidate_filter(tx, ())
        return (f"(({exclude}ready<={tx.clock} AND expires<={tx.clock} {filters}) OR EXISTS "
                "(SELECT 1 FROM agent_outbox o WHERE o.sid=agent_sessions.sid AND o.sent=0))")

    def recovery_scopes(self, limit: int = 64, *, after: str = "", unbound_only: bool = False,
                        local_sids: tuple[str, ...] | None = None, queued: frozenset[str] = frozenset()) -> list[Scope]:
        """Discover missed wakes and unsent output without claiming or mutating any session."""
        if local_sids is not None:
            if unbound_only:
                raise ValueError("choose either local or unbound scopes")
            # Point lookups never read another replica's queue. Limit both
            # the bind parameters and the time each page holds a connection.
            keys = sorted({sid for sid in local_sids if sid > after})
            found = []
            for start in range(0, len(keys), 256):
                group = keys[start:start + 256]
                slots = ",".join("?" for _ in group)
                skip = [sid for sid in group if sid in queued]
                exclude = "sid NOT IN (" + ",".join("?" for _ in skip) + ") AND " if skip else ""
                with self.tx(single=True) as tx:
                    rows = tx.execute(f"SELECT scope FROM agent_sessions WHERE sid IN ({slots}) "
                                      f"AND {self._recoverable(tx, exclude)} ORDER BY sid LIMIT ?",
                                      *group, *skip, limit - len(found))
                    found.extend(Scope.parse(json.loads(row["scope"])) for row in rows)
                if len(found) == limit:
                    break
            return found
        with self.tx(single=True) as tx:
            filters, _ = self._candidate_filter(tx, ())
            clock = "EXTRACT(EPOCH FROM statement_timestamp())" if self.pg else str(tx.now())
            # Only a connection serving this scope can suppress its routing
            # request. Legacy bindings without a scope retain user-wide coverage.
            unbound = (f"AND NOT EXISTS (SELECT 1 FROM agent_bindings b WHERE b.user_id={tx.user} "
                       f"AND b.expires>{clock} AND (b.sid IS NULL OR b.sid=agent_sessions.sid))"
                       if unbound_only else "")
            join = " JOIN agent_sessions ON agent_sessions.sid=o.sid" if unbound_only else ""
            # Filter before paging so live users cannot obscure offline work.
            # Each branch contributes at most one page to the final union.
            rows = tx.execute(
                "WITH due AS (SELECT sid FROM agent_sessions WHERE sid>? "
                f"AND ready IS NOT NULL AND ready<={clock} AND expires<={clock} {filters}{unbound} ORDER BY sid LIMIT ?), "
                f"pending AS (SELECT DISTINCT o.sid FROM agent_outbox o{join} WHERE o.sent=0 AND o.sid>? "
                f"{unbound} ORDER BY o.sid LIMIT ?), "
                "page AS (SELECT sid FROM due UNION SELECT sid FROM pending ORDER BY sid LIMIT ?) "
                "SELECT scope FROM page JOIN agent_sessions USING (sid) ORDER BY sid",
                after, limit, after, limit, limit,
            )
            return [Scope.parse(json.loads(row["scope"])) for row in rows]

    def user_scopes(self, user_id: str, binding: str) -> list[Scope]:
        """On reconnect, look up only this user's due scopes and durable replies."""
        with self.tx() as tx:
            tx.binding_expiry(user_id, binding)
            rows = tx.execute(f"SELECT scope FROM agent_sessions WHERE {tx.user}=? "
                              f"AND {self._recoverable(tx)} ORDER BY sid", user_id)
            return [Scope.parse(json.loads(row["scope"])) for row in rows]

    def renew(self, lease: Lease, seconds: float) -> float:
        # Count connection checkout, row lock and commit against the Mongo budget.
        started = time.monotonic()
        deadline = started + seconds
        if seconds <= 0 and self.mongo is not None:
            self.mongo.release(lease)
            self._writers.pop(lease, None)
        with self.owned(lease) as tx:
            if seconds <= 0:
                tx.execute("UPDATE agent_sessions SET owner=NULL,binding=NULL,expires=COALESCE("
                           "(SELECT until_at FROM agent_dispatch_grants WHERE sid=?),0) WHERE sid=?",
                           lease.key, lease.key)
            else:
                if tx.bound_until is not None:
                    # A fresh heartbeat may have extended the binding since
                    # the previous execution grant. Never write beyond it.
                    seconds = min(seconds, tx.bound_until - tx.now())
                    deadline = started + seconds
                tx.execute("UPDATE agent_sessions SET expires=COALESCE((SELECT until_at FROM agent_dispatch_grants "
                           "WHERE sid=? AND until_at>?),?) WHERE sid=?", lease.key, tx.now() + seconds,
                           tx.now() + seconds, lease.key)
        if seconds > 0 and self.mongo is not None and lease in self._writers:
            self.mongo.renew(lease, deadline - time.monotonic(), deadline=deadline)
        return deadline

    def release(self, lease: Lease, delay: float = 0) -> bool:
        if self.mongo is not None:
            writer = self._writers.pop(lease, None)
            # Missing binding or an ambiguous revocation cannot justify an
            # early handoff. PG expires naturally even if the worker dies.
            if writer is None:
                return False
            writer.backend.release(lease)
        try:
            return self._release(lease, delay)
        except LostLease:
            # The socket may already be gone. After Mongo release, relinquish
            # this exact grant without changing business state or retry delays.
            if lease.binding is None:
                raise
            self.abandon_reservation(lease)
            return False

    def abandon_reservation(self, lease: Lease) -> None:
        """Give up an unused SQL grant before log binding, or after confirmed log release."""
        if lease in self._writers:
            raise RuntimeError("cannot abandon a bound log writer")
        with self.tx() as tx:
            # A receiver may have just committed a short grant. Acquire the
            # session lock before taking the grant snapshot for handoff.
            tx.one("SELECT sid FROM agent_sessions WHERE sid=?" + tx.lock, lease.key)
            guard = "binding IS NULL" if lease.binding is None else "binding=?"
            args = () if lease.binding is None else (lease.binding,)
            tx.execute("UPDATE agent_sessions SET owner=NULL,binding=NULL,expires=COALESCE("
                       "(SELECT until_at FROM agent_dispatch_grants WHERE sid=?),0) "
                       f"WHERE sid=? AND owner=? AND epoch=? AND {guard}",
                       lease.key, lease.key, lease.worker, lease.epoch, *args)

    def _release(self, lease: Lease, delay: float) -> bool:
        # Take the row lock before taking the inbox snapshot. An overlapping
        # producer may have just committed while we waited for this row.
        with self.owned(lease) as tx:
            # A queued follow-up retains its own arrival across a voluntary yield.
            # Active recovery and explicit backoff still use the release deadline.
            ready = tx.now() + delay
            row = tx.one("UPDATE agent_sessions SET owner=NULL,binding=NULL,expires=COALESCE("
                       "(SELECT until_at FROM agent_dispatch_grants WHERE sid=?),0),ready=COALESCE("
                       "(SELECT CASE WHEN state='pending' AND kind='user.message' AND ?=0 "
                       "THEN received/1000.0 ELSE ? END FROM agent_inbox "
                       "WHERE sid=? AND state IN ('pending','active','checking') ORDER BY state,position LIMIT 1),"
                       "(SELECT MIN(check_at) FROM agent_operations "
                       "WHERE sid=? AND (result IS NULL OR cancel_requested=1))) WHERE sid=? RETURNING ready,expires",
                       lease.key, delay, ready, lease.key, lease.key, lease.key)
            return row["ready"] is not None and max(row["ready"], row["expires"]) <= tx.now()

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
        return bool(tx.one(
            f"SELECT 1 FROM agent_sessions WHERE sid=? AND ready<=? AND NOT {self._unavailable_log()} "
            "AND NOT EXISTS (SELECT 1 FROM agent_runs WHERE sid=? AND state IN ('active','blocked','suspended')) "
            "AND NOT EXISTS (SELECT 1 FROM agent_operations WHERE sid=? AND (result IS NULL OR cancel_requested=1)) "
            "AND NOT EXISTS (SELECT 1 FROM agent_inbox WHERE sid=? AND state='held')",
            sid, tx.now(), sid, sid, sid,
        ))

    def start(self, lease: Lease, limit: int, select: Callable[[list[Json]], int] = assistant_prefix,
              *, continuing: bool = False, admit: Callable[[], bool] | None = None) -> Batch | None:
        """One active batch per main session, including recovery after eviction."""
        sid = lease.key
        with self.owned(lease) as tx:
            if self.mongo is not None and lease not in self._writers:
                raise LostLease("Mongo writer not acquired")
            if continuing:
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
            rows = tx.execute("SELECT eid,body,received,state FROM agent_inbox WHERE sid=? AND state IN ('pending','checking') "
                              f"{allowed}AND ((kind='run.cancel' AND operation IS NOT NULL) OR NOT EXISTS "
                              "(SELECT 1 FROM agent_runs WHERE sid=? AND state='blocked')) "
                              "ORDER BY CASE WHEN kind IN ('run.cancel','memory.revoked') THEN 0 "
                              "WHEN kind='acp.decision' THEN 1 ELSE 2 END, "
                              "position LIMIT ?", sid, sid, limit).fetchall()
            if any(row["state"] == "checking" for row in rows):
                for row in rows:
                    if row["state"] == "checking":
                        eid = row["eid"]
                        if input_receipts.input_facts(tx, sid, eid) is None:
                            tx.execute("UPDATE agent_questions SET answer=NULL WHERE sid=? AND answer=?", sid, eid)
                        tx.execute("UPDATE agent_inbox SET state='done' WHERE sid=? AND eid=?", sid, eid)
                rows = [row for row in rows if row["state"] == "pending"]
            if not rows:
                return None
            rid = uuid4().hex
            pending = [json.loads(row["body"]) for row in rows]
            count = select(pending)
            if not 1 <= count <= len(pending):
                raise ValueError("invalid batch selection")
            events = pending[:count]
            slots = ",".join("?" for _ in events)
            # A long thread-pool or row-lock wait can outlast the reuse window.
            if continuing and admit is not None and not admit():
                return None
            activate = f"UPDATE agent_inbox SET state='active',run=? WHERE sid=? AND eid IN ({slots})"
            selected = (rid, sid, *(row["eid"] for row in rows[:count]))
            start = ("INSERT INTO agent_runs(sid,rid,state,attempt,started,base_seq,stream_started) "
                     "SELECT sid,?,'active',1,?,log_size,0 FROM agent_sessions WHERE sid=?")
            args = rid, int(tx.now() * 1000), sid
            if tx.postgres:
                tx.execute(f"WITH claimed AS ({activate}) {start}", *selected, *args)
            else:
                tx.execute(activate, *selected)
                tx.execute(start, *args)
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
        with self.owned(batch.lease) as tx:
            return self._emit(tx, batch, outputs)

    def emit(self, batch: Batch, kind: str, payload: Json) -> Json | None:
        outputs = self.emit_many(batch, [(kind, payload)])
        return outputs[0] if outputs else None

    def finish(self, batch: Batch, kind: str, payload: Json, *, silent: bool = False,
               device_receipts: dict[str, int] | None = None) -> str | None:
        sid, rid = batch.lease.key, batch.run_id
        writer = self._writers.get(batch.lease)
        outcome = _settlement.get()
        pending = envelope = None
        with self.owned(batch.lease) as tx:
            if self.mongo is not None and writer is None:
                raise LostLease("Mongo writer not acquired")
            if kind == "error" and batch.events[0].get("acp", {}).get("background"):
                self._suspend(tx, batch)
                return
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
                envelope = finish_acp(tx, batch, kind, payload, silent, log_size=log_size)
            elif not silent:
                self._emit(tx, batch, [(kind, payload)])
            if not acp and kind == "cancelled":
                self._retire_stops(tx, sid, rid)
            finish_receipts(tx, batch, kind, payload, silent, device_receipts)
            retire = "UPDATE agent_inbox SET state='done' WHERE sid=? AND run=? AND state='active'"
            clear = "UPDATE agent_delegations SET reader=NULL,read_seq=NULL WHERE sid=? AND reader=?"
            finish = "UPDATE agent_runs SET state=?,finished=? WHERE sid=? AND rid=? AND state='active'"
            args = kind, int(tx.now() * 1000), sid, rid
            if tx.postgres:
                finish = f"WITH retired AS ({retire}), cleared AS ({clear}) {finish}"
                args = sid, rid, sid, rid, *args
            else:
                tx.execute(retire, sid, rid)
                tx.execute(clear, sid, rid)
            # A control can borrow a saturated tenant's slot. Do not turn it into a chat slot.
            if (outcome is not None and outcome.batch is batch
                    and batch.events[0]["type"] not in _CONTROLS):
                pending = tx.one(
                    finish + " RETURNING EXISTS (SELECT 1 FROM agent_inbox WHERE sid=? AND state='pending') AS backlog,"
                    "EXISTS (SELECT 1 FROM agent_operations WHERE sid=? AND check_at<=? "
                    "AND (result IS NULL OR cancel_requested=1)) AS due",
                    *args, sid, sid, tx.now(),
                )
                settled = pending is not None
            else:
                settled = tx.execute(finish, *args).rowcount == 1
            if not settled:
                raise LostLease("run no longer active")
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
        return envelope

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
        sid, rid = batch.lease.key, batch.run_id
        state, notice = interruption(batch)
        if state == "blocked" and batch.lease.binding is not None:
            # An interactive RPC cannot wait for operator replay. A disputed
            # Mongo commit must be resolved before reaching this boundary.
            if self.mongo is not None:
                self._writers[batch.lease].settle(tx)
            submitted = "deviceInput" in batch.events[0]["payload"] and tx.one(
                "SELECT 1 FROM agent_operations WHERE sid=? AND rid=? AND method='input.respond'", sid, rid)
            kind = "device_input_error" if submitted else "error"
            finish_acp(tx, batch, kind, {"uncertain": bool(submitted)}, False)
            tx.execute("UPDATE agent_runs SET state='interrupted',finished=? WHERE sid=? AND rid=?",
                       int(tx.now() * 1000), sid, rid)
            tx.execute("UPDATE agent_inbox SET state='done' WHERE sid=? AND run=? AND state='active'", sid, rid)
            tx.execute("UPDATE agent_delegations SET reader=NULL,read_seq=NULL WHERE sid=? AND reader=?", sid, rid)
            return
        if self.mongo is not None:
            self._writers[batch.lease].suspend(tx, rid)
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
            tx.execute("UPDATE agent_sessions SET owner=NULL,binding=NULL,expires=0,ready=? WHERE sid=?", tx.now(), sid)
            return True

    @staticmethod
    def activate_run(tx: Tx, sid: str, rid: str, log_size: int) -> None:
        """Caller holds the session lock and has verified can_resume."""
        tx.execute("UPDATE agent_runs SET state='active',failures=0,base_seq="
                   "CASE WHEN suspend_seq=? THEN base_seq ELSE ? END WHERE sid=? AND rid=?",
                   log_size, log_size, sid, rid)
        tx.execute("UPDATE agent_inbox SET state='active' WHERE sid=? AND run=? AND state='suspended'", sid, rid)

    def stream_state(self, batch: Batch) -> str:
        """A previous run attempt may have emitted text, even if no terminal was committed."""
        with self.owned(batch.lease) as tx:
            row = tx.one("SELECT stream_started FROM agent_runs WHERE sid=? AND rid=? AND state='active'",
                         batch.lease.key, batch.run_id)
            if not row:
                raise LostLease("run no longer active")
            return {0: "ready", 1: "started"}.get(row["stream_started"], "unknown")

    def mark_stream_started(self, batch: Batch) -> None:
        """Fence the first live write once. No chunk or byte cursor is persisted."""
        with self.owned(batch.lease) as tx:
            if not tx.one("UPDATE agent_runs SET stream_started=1 WHERE sid=? AND rid=? "
                          "AND state='active' AND COALESCE(stream_started,0)=0 RETURNING rid", batch.lease.key, batch.run_id):
                raise LostLease("run no longer active or stream already started")

    def pending_outputs(self, sid: str, binding: str, limit: int = 64) -> list[Json]:
        with self.tx(single=True) as tx:
            rows = tx.execute(
                f"SELECT o.body FROM agent_sessions s JOIN agent_bindings b ON b.user_id={tx.user} "
                f"JOIN agent_outbox o ON o.sid=s.sid WHERE s.sid=? AND b.binding=? AND b.expires>{tx.clock} "
                "AND (b.sid IS NULL OR b.sid=s.sid) AND o.sent=0 ORDER BY o.seq LIMIT ?", sid, binding, limit)
            return [json.loads(row["body"]) for row in rows]

    def confirm_output(self, sid: str, binding: str, seq: int, event_id: str) -> bool:
        """Only the current connection may confirm; never skip a still-pending predecessor."""
        with self.tx(single=True) as tx:
            share = " FOR SHARE OF b" if self.pg else ""
            return bool(tx.one(
                "UPDATE agent_outbox SET sent=1 WHERE sid=? AND seq=? AND eid=? AND sent>=0 "
                "AND NOT EXISTS (SELECT 1 FROM agent_outbox WHERE sid=? AND seq<? AND sent=0) "
                f"AND EXISTS (SELECT 1 FROM agent_sessions s JOIN agent_bindings b ON b.user_id={tx.user} "
                f"WHERE s.sid=? AND b.binding=? AND (b.sid IS NULL OR b.sid=s.sid) AND b.expires>{tx.clock}{share}) "
                "RETURNING seq",
                sid, seq, event_id, sid, seq, sid, binding))

    def rpc_authority(self, scope: Scope, rpc_id: str, operation: str) -> float:
        """Use the original call's generation, never the latest writer's identity."""
        with self.tx() as tx:
            owner = tx.one("SELECT expires,binding,epoch FROM agent_sessions WHERE sid=? AND owner IS NOT NULL"
                           + tx.lock, scope.key)
            if not owner:
                return 0.0
            call = tx.one("SELECT rid,epoch,deadline FROM agent_acp_calls WHERE sid=? AND rpc=? "
                          "AND operation=? AND binding IS NULL AND reply IS NULL", scope.key, rpc_id, operation)
            if not call or call["epoch"] != owner["epoch"] or not call["rid"]:
                return 0.0
            return self._dispatch_grant(tx, scope, call["rid"], call["epoch"], operation, owner, call["deadline"])

    def dispatch_remaining(self, scope: Scope, rid: str, epoch: int, operation: str) -> float:
        """Adjudicate at the receiver's request, even before a new writer sends its first RPC."""
        with self.tx() as tx:
            row = tx.one("SELECT expires,binding FROM agent_sessions WHERE sid=? AND epoch=? AND owner IS NOT NULL"
                         + tx.lock, scope.key, epoch)
            return self._dispatch_grant(tx, scope, rid, epoch, operation, row)

    def _dispatch_grant(self, tx: Tx, scope: Scope, rid: str, epoch: int, operation: str,
                        row: Any, deadline: int | None = None) -> float:
        # Run settlement may have completed while the session lock was
        # contended. Read its state in a new statement under that lock.
        clock = "EXTRACT(EPOCH FROM clock_timestamp())" if self.pg else str(tx.now())
        if not row or not tx.one(
            "SELECT 1 FROM agent_runs r WHERE r.sid=? AND r.rid=? AND "
            "(r.state='active' OR EXISTS (SELECT 1 FROM agent_operations o WHERE o.sid=r.sid "
            "AND o.rid=r.rid AND o.operation=? AND o.method='session.cancel' AND o.result IS NULL) "
            "OR EXISTS (SELECT 1 FROM agent_stop_probes p JOIN agent_acp_calls a "
            "ON a.sid=p.sid AND a.operation=p.operation JOIN agent_operations o "
            "ON o.sid=p.sid AND o.operation=p.target WHERE p.sid=r.sid AND o.rid=r.rid "
            f"AND p.operation=? AND p.epoch=? AND a.reply IS NULL AND a.deadline>1000*{clock} "
            "AND o.method IN ('session.start','session.send') AND o.cancel_requested=1))",
            scope.key, rid, operation, operation, epoch,
        ):
            return 0.0
        # The receiver measures from BEFORE queueing the request. Never
        # hand off the epoch during the remaining life of a positive reply.
        # A fixed window lets the peer enforce the same deadline through
        # its transaction commit. Never grant a shorter undisclosed TTL.
        expiry = row["expires"]
        if deadline is not None:
            expiry = min(expiry, deadline / 1000)
        if row["binding"] is not None:
            try:
                expiry = min(expiry, tx.binding_expiry(scope.user_id, row["binding"], scope.key))
            except LostLease:
                return 0.0
        if expiry - tx.now() < DISPATCH_SECONDS:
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
