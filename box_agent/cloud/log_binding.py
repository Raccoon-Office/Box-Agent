"""Bridge business boundaries, never individual log writes, to the SQL scheduler."""
from __future__ import annotations

import json
import time
from bisect import bisect_left
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..session_log import SESSION_LOG_VERSION, SessionLogCorrupted, SessionLogIncompatible
from .contracts import Json, Lease, Scope
from .mongo_log import InvalidLogData

if TYPE_CHECKING:
    from .database import Database, Tx
    from .mongo_log import MongoLog

# These are host facts. None of the tables contain a Session Log or a per-flush index.
SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_log_quarantine (
    sid TEXT PRIMARY KEY, reason TEXT NOT NULL, detected DOUBLE PRECISION NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_mongo_sessions (
    sid TEXT PRIMARY KEY, generation BIGINT NOT NULL,
    last_non_device BIGINT NOT NULL DEFAULT -1,
    compact_after DOUBLE PRECISION,
    replacing_size BIGINT, verify_size BIGINT, failed_at BIGINT
);
CREATE INDEX IF NOT EXISTS agent_compaction_due ON agent_mongo_sessions (compact_after,sid)
    WHERE compact_after IS NOT NULL;
CREATE TABLE IF NOT EXISTS agent_input_receipts (
    sid TEXT NOT NULL, input_id TEXT NOT NULL, kind TEXT, fingerprint TEXT,
    PRIMARY KEY(sid,input_id)
);
CREATE TABLE IF NOT EXISTS agent_suspended_logs (
    sid TEXT NOT NULL, rid TEXT NOT NULL, generation BIGINT NOT NULL,
    device_only INTEGER NOT NULL, PRIMARY KEY(sid,rid)
);
"""


@dataclass
class LogWriter:
    """One acquired Mongo writer. SQL records only how far business processing got."""

    backend: MongoLog
    lease: Lease
    generation: int
    size: int
    last_non_device: int
    compact_min_events: int
    inputs: dict[str, tuple[str | None, str | None]] = field(default_factory=dict)
    uncertain: bool = False
    pending: bool = False

    def observe(self, records: list[Json]) -> None:
        for event in records:
            if event["type"] != "device/state":
                self.last_non_device = event["seq"]
            if event["type"] == "user/message":
                facts = event["data"].get("input_facts")
                if facts is None:
                    continue
                if not isinstance(facts, dict) or any(
                        facts.get(k) is not None and not isinstance(facts[k], str)
                        for k in ("id", "kind", "fingerprint")):
                    raise SessionLogCorrupted("invalid input receipt")
                if facts.get("id"):
                    pair = facts.get("kind"), facts.get("fingerprint")
                    if self.inputs.setdefault(facts["id"], pair) != pair:
                        raise SessionLogCorrupted("conflicting input identity within session")

    def append(self, start: int, events: list[Json]) -> None:
        if self.uncertain or start != self.size:
            raise OSError("log writer requires recovery")
        # Even an exception may mean the server committed. Only a fenced reopen
        # can resolve that ambiguity. Do not settle the batch from stale memory.
        self.uncertain = self.pending = True
        self.observe(events)
        self.backend.append(self.lease, self.generation, start, events)
        self.size += len(events)
        self.uncertain = False

    def settle(self, tx: Tx, *, write_size: bool = True) -> None:
        if self.uncertain:
            raise OSError("ambiguous log commit")
        sid = self.lease.key
        if write_size:
            tx.execute("UPDATE agent_sessions SET log_size=? WHERE sid=?", self.size, sid)
        tx.execute("UPDATE agent_mongo_sessions SET last_non_device=?,compact_after=CASE "
                   "WHEN ? >= ? OR generation>1 THEN COALESCE(compact_after,?) ELSE NULL END WHERE sid=?",
                   self.last_non_device, self.size, self.compact_min_events, tx.now(), sid)
        facts = list(self.inputs.items())
        for offset in range(0, len(facts), 128):
            group = facts[offset:offset + 128]
            values = ",".join("(?,?,?,?)" for _ in group)
            inserted = tx.execute("INSERT INTO agent_input_receipts(sid,input_id,kind,fingerprint) VALUES "
                                  + values + " ON CONFLICT DO NOTHING",
                                  *(v for iid, pair in group for v in (sid, iid, *pair)))
            if inserted.rowcount != len(group):
                slots = ",".join("?" for _ in group)
                rows = tx.execute("SELECT input_id,kind,fingerprint FROM agent_input_receipts "
                                  f"WHERE sid=? AND input_id IN ({slots})", sid, *(iid for iid, _ in group))
                if {r["input_id"]: (r["kind"], r["fingerprint"]) for r in rows} != dict(group):
                    raise SessionLogCorrupted("input receipt conflicts with session log")

    def suspend(self, tx: Tx, rid: str) -> None:
        self.settle(tx)
        tx.execute("INSERT INTO agent_suspended_logs(sid,rid,generation,device_only) "
                   "SELECT sid,rid,?,CASE WHEN base_seq>? THEN 1 ELSE 0 END FROM agent_runs "
                   "WHERE sid=? AND rid=? ON CONFLICT(sid,rid) DO UPDATE SET "
                   "generation=excluded.generation,device_only=excluded.device_only",
                   self.generation, self.last_non_device, self.lease.key, rid)


def quarantine(db: Database, lease: Lease, error: Exception) -> None:
    """Only the current owner may isolate a proven storage conflict. Never store payloads."""
    with db.owned(lease) as tx:
        tx.execute("INSERT INTO agent_log_quarantine(sid,reason,detected) VALUES(?,?,?) "
                   "ON CONFLICT DO NOTHING", lease.key, type(error).__name__, tx.now())


def acquire(db: Database, lease: Lease, seconds: float) -> LogWriter:
    """Only called after a successful SQL claim. Never hold a SQL lock over Mongo I/O."""
    from .database import SessionStore

    backend = db.mongo
    assert backend is not None
    sid = lease.key
    started = time.monotonic()
    reservation = lease.log
    if reservation and reservation.lease == lease and reservation.deadline > started:
        deadline = min(started + seconds, reservation.deadline)
        row = dict(log_version=SESSION_LOG_VERSION, generation=reservation.generation,
                   log_size=reservation.size, last_non_device=reservation.last_non_device, replacing_size=None)
    else:
        row = db.snapshot(lease, "binding")[0]
        deadline = started + min(seconds, float(row["remaining"]))
    if row["log_version"] != SESSION_LOG_VERSION:
        raise SessionLogIncompatible("unsupported session log version")
    new = row["generation"] is None
    previous = row["log_size"]
    if new and previous and not db.import_sql:
        raise OSError("existing SQL log requires explicit migration")
    generation, size = backend.claim(lease, deadline - time.monotonic(), create=new, deadline=deadline)
    renew_at = deadline - seconds * 2 / 3

    def renew_if_due() -> None:
        nonlocal renew_at
        if time.monotonic() >= renew_at:
            # The writer is not in db._writers until both sides have recovered.
            renewed = db.renew(lease, seconds)
            backend.renew(lease, renewed - time.monotonic(), deadline=renewed)
            renew_at = renewed - seconds * 2 / 3

    writer = LogWriter(backend, lease, generation, size, -1 if new else row["last_non_device"],
                       db.compact_min_events)
    imported_non_device = []
    if new:
        # Copy exactly once at a fenced boundary. If the prior importer died
        # before the binding committed, verify its prefix before continuing.
        if generation != 1 or size > previous:
            raise SessionLogCorrupted("unbound Mongo log is not an import prefix")
        if previous:
            source = SessionStore(db, lease)._open_sql()
            try:
                for start in range(0, previous, 64):
                    renew_if_due()
                    chunk = list(source.event_page(start, limit=64))
                    copied = max(0, min(size - start, len(chunk)))
                    if copied and backend.read(lease, generation, start, start + copied) != chunk[:copied]:
                        raise SessionLogCorrupted("import prefix differs from SQL log")
                    if copied < len(chunk):
                        backend.append(lease, generation, start + copied, chunk[copied:])
                    if backend.read(lease, generation, start, start + len(chunk)) != chunk:
                        raise SessionLogCorrupted("import verification failed")
                    imported_non_device.extend(e["seq"] for e in chunk if e["type"] != "device/state")
                    writer.observe(chunk)
            finally:
                source.close()
            writer.size = previous
    elif generation != row["generation"]:
        # A replacement can have committed just before the holder crashed.
        # An explicit SQL maintenance reservation is required for this change.
        if row["replacing_size"] != size or generation != row["generation"] + 1:
            raise SessionLogCorrupted("unrecognized log generation")
        writer.last_non_device = size - 1
    elif size < previous:
        raise SessionLogCorrupted("Mongo log is behind a confirmed business boundary")
    elif size > previous:
        for start in range(previous, size, 256):
            renew_if_due()
            writer.observe(backend.read(lease, generation, start, min(start + 256, size)))
    elif row["replacing_size"] is None:
        renew_if_due()
        return writer

    renew_if_due()
    with db.owned(lease) as tx:
        if new:
            tx.execute("INSERT INTO agent_mongo_sessions(sid,generation) VALUES(?,?)", sid, generation)
            suspended = tx.execute("SELECT rid,base_seq,suspend_seq FROM agent_runs WHERE sid=? "
                                   "AND state IN ('blocked','suspended')", sid).fetchall()
            for run in suspended:
                left, right = run["base_seq"], run["suspend_seq"]
                if right is None or not 0 <= left <= right <= previous:
                    raise SessionLogCorrupted("invalid suspended SQL boundary")
                device_only = bisect_left(imported_non_device, left) == bisect_left(imported_non_device, right)
                tx.execute("INSERT INTO agent_suspended_logs VALUES(?,?,?,?)",
                           sid, run["rid"], generation, int(device_only))
        elif row["replacing_size"] is not None:
            verify = size if generation != row["generation"] else None
            tx.execute("UPDATE agent_mongo_sessions SET generation=?,replacing_size=NULL,verify_size=? WHERE sid=?",
                       generation, verify, sid)
        if (new and size) or size != previous:
            writer.settle(tx)
    writer.inputs.clear()
    return writer


def maintain_one(db: Database, worker: str, seconds: float) -> str | None:
    """Claim one idle session. Advance its due time even when this pass cannot finish."""
    if db.mongo is None or not db.compact_interval:
        return None
    with db.tx() as tx:
        now = tx.now()
        row = tx.one("SELECT s.sid,s.scope,s.epoch FROM agent_mongo_sessions m "
                     "JOIN agent_sessions s ON s.sid=m.sid WHERE m.compact_after<=? "
                     "AND NOT EXISTS (SELECT 1 FROM agent_log_quarantine q WHERE q.sid=s.sid) "
                     "AND s.ready IS NULL AND s.expires<=? ORDER BY m.compact_after,m.sid LIMIT 1"
                     + (" FOR UPDATE OF s SKIP LOCKED" if db.pg else ""), now, now)
        if not row:
            return None
        sid = row["sid"]
        tx.execute("UPDATE agent_mongo_sessions SET compact_after=? WHERE sid=?", now + db.compact_interval, sid)
        if _busy(tx, sid):
            return "deferred"
        lease = Lease(Scope.parse(json.loads(row["scope"])), worker, row["epoch"] + 1)
        tx.execute("UPDATE agent_sessions SET owner=?,epoch=?,expires=?,binding=NULL WHERE sid=?",
                   worker, lease.epoch, now + seconds, sid)
    try:
        db.bind_log(lease, seconds)
        try:
            return _maintain(db, db._writers[lease], seconds)
        except (InvalidLogData, SessionLogCorrupted) as exc:
            quarantine(db, lease, exc)
            raise
    finally:
        db.release(lease)


def _scan(db: Database, writer: LogWriter, count: int, seconds: float) -> list[Json] | str:
    """Read one immutable prefix or return a deferral reason. Never lock SQL during Mongo I/O."""
    from .contracts import encode

    source: list[Json] = []
    size = 0
    poll_at = 0.0
    for start in range(0, count, 128):
        end = min(start + 128, count)
        page = writer.backend.read(writer.lease, writer.generation, start, end)
        if len(page) != end - start:
            raise OSError("incomplete maintenance scan")
        # Check after the first page, periodically during a slow scan and
        # immediately before replay. Fast scans need at most two extra checks.
        if end == count or time.monotonic() >= poll_at:
            row = db.snapshot(writer.lease, "check")[0]
            if row["ready"] is not None:
                return "deferred"
            if float(row["remaining"]) < 2 * seconds / 3:
                db.renew(writer.lease, seconds)
            poll_at = time.monotonic() + 0.05
        size += sum(len(encode(event).encode()) for event in page)
        if size > 32 * 1024 * 1024:
            return "oversized"
        source.extend(page)
    return source


def _maintain(db: Database, writer: LogWriter, seconds: float) -> str:
    from .log_compaction import compact_events

    lease, sid = writer.lease, writer.lease.key
    if writer.generation > 1 and writer.backend.has_retired(lease):
        if (db.compact_mode != "apply" or not db.collect_retired
                or not writer.backend.collect_due(lease, db.gc_grace)):
            return "protected"
        # Reopen the immutable replacement once. Appending new events, including
        # growing beyond the maintenance budget, must not strand the old chunks.
        with db.owned(lease) as tx:
            session = tx.one("SELECT s.log_version,s.created,m.verify_size FROM agent_sessions s "
                             "JOIN agent_mongo_sessions m ON m.sid=s.sid WHERE s.sid=?", sid)
        if session["log_version"] != SESSION_LOG_VERSION:
            raise SessionLogIncompatible("unsupported session log version")
        verify = session["verify_size"]
        if verify is not None:
            from contextlib import closing
            from .database import SessionStore

            if not 0 < verify <= writer.size:
                raise OSError("invalid replacement boundary")
            prefix = _scan(db, writer, verify, seconds)
            if isinstance(prefix, str):
                return prefix
            with closing(SessionStore(db, lease)._log(session, prefix)) as cold:
                cold.replay()
        with db.owned(lease) as tx:
            if _busy(tx, sid):
                return "deferred"
        # An ambiguous or rejected first deletion must leave verification
        # pending for the next fenced owner.
        if not writer.backend.collect(lease, db.gc_grace):
            return "protected"
        if verify is not None:
            with db.owned(lease) as tx:
                tx.execute("UPDATE agent_mongo_sessions SET verify_size=NULL WHERE sid=?", sid)
        return "collected"
    if writer.size < db.compact_min_events:
        with db.owned(lease) as tx:
            tx.execute("UPDATE agent_mongo_sessions SET compact_after=NULL WHERE sid=?", sid)
        return "small"
    if writer.size > 8192:
        return "oversized"
    source = _scan(db, writer, writer.size, seconds)
    if isinstance(source, str):
        return source
    candidate = compact_events(source)
    if candidate is None or not 0 < len(candidate) < writer.size:
        return "unchanged"
    if not writer.backend.can_replace(candidate):
        return "oversized"
    if db.compact_mode != "apply":
        return "preview"
    with db.owned(lease) as tx:
        if _busy(tx, sid):
            return "deferred"
        tx.execute("UPDATE agent_mongo_sessions SET replacing_size=? WHERE sid=?", len(candidate), sid)
    generation = writer.backend.replace(lease, writer.generation, writer.size, candidate)
    if generation != writer.generation + 1:
        raise OSError("unexpected replacement generation")
    writer.generation, writer.size = generation, len(candidate)
    writer.last_non_device = writer.size - 1
    with db.owned(lease) as tx:
        tx.execute("UPDATE agent_mongo_sessions SET generation=?,verify_size=?,replacing_size=NULL WHERE sid=?",
                   generation, writer.size, sid)
        writer.settle(tx)
    return "compacted"


def _busy(tx: Tx, sid: str) -> bool:
    if any(tx.one(query, sid) for query in (
        "SELECT 1 FROM agent_runs WHERE sid=? AND state IN ('active','blocked','suspended') LIMIT 1",
        "SELECT 1 FROM agent_operations WHERE sid=? AND (result IS NULL OR cancel_requested=1) LIMIT 1",
        "SELECT 1 FROM agent_questions WHERE sid=? AND answer IS NULL LIMIT 1",
        "SELECT 1 FROM agent_inbox WHERE sid=? AND state IN ('held','pending','active') LIMIT 1",
    )):
        return True
    # Match CloudACPConnection._register's retention of transient reads and
    # grants. Unresolved writes above remain protected regardless of deadline.
    return bool(tx.one("SELECT 1 FROM agent_acp_calls WHERE sid=? AND reply IS NULL AND deadline>=? LIMIT 1",
                       sid, int(tx.now() * 1000) - 60000))
