"""Recovery journal and identifier-only lineage, never a memory authority."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from contextlib import asynccontextmanager, contextmanager
from copy import copy
from pathlib import Path

from .models import EvidenceRejected, canonical, digest


class ExperienceStore:
    def __init__(self, path: Path, scope, *, busy_timeout: float = 30) -> None:
        self.busy_timeout = busy_timeout
        self.path, self.scope = Path(path), scope
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS jobs (
                    qa_id TEXT PRIMARY KEY, locator TEXT NOT NULL, state TEXT NOT NULL,
                    snapshot TEXT, progress TEXT NOT NULL DEFAULT '{}', error TEXT, attempts INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS sources (path TEXT PRIMARY KEY, cursor TEXT);
                CREATE TABLE IF NOT EXISTS links (
                    owner_type TEXT, owner_id TEXT, dep_type TEXT, dep_id TEXT,
                    PRIMARY KEY(owner_type,owner_id,dep_type,dep_id));
                CREATE TABLE IF NOT EXISTS merges (
                    old_id TEXT, keeper_id TEXT, op_id TEXT, confirmed INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(old_id,keeper_id,op_id));
                CREATE TABLE IF NOT EXISTS copies (
                    source_id TEXT, copy_id TEXT, PRIMARY KEY(source_id,copy_id));
                CREATE TABLE IF NOT EXISTS barriers (
                    kind TEXT, id TEXT, PRIMARY KEY(kind,id));
                CREATE TABLE IF NOT EXISTS forgetting (
                    intent_id TEXT PRIMARY KEY, progress TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            """)
            row = db.execute("SELECT value FROM meta WHERE key='scope'").fetchone()
            if row and row[0] != canonical(scope.__dict__):
                raise ValueError("journal scope mismatch")
            db.execute("INSERT OR IGNORE INTO meta VALUES ('scope',?)", (canonical(scope.__dict__),))
        os.chmod(self.path, 0o600)

    def background_view(self) -> ExperienceStore:
        """Connections are per operation. Only background I/O can wait out a busy writer."""
        store = copy(self)
        store.busy_timeout = 30
        return store

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=self.busy_timeout)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA secure_delete=ON")
            db.execute("PRAGMA synchronous=FULL")
            with db:
                yield db
        finally:
            db.close()

    @asynccontextmanager
    async def user_lock(self, name: str = "learning"):
        # All projects/processes of this user share this file and journal.
        fd = os.open(str(self.path) + "." + name + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except (BlockingIOError, PermissionError):
                    await asyncio.sleep(0.05)
            yield
        finally:
            os.close(fd)

    def watch(self, path: Path) -> None:
        with self.db() as db:
            db.execute("INSERT OR IGNORE INTO sources(path) VALUES (?)", (str(path),))

    def sources(self) -> dict:
        with self.db() as db:
            return {row[0]: json.loads(row[1]) if row[1] else None
                    for row in db.execute("SELECT path,cursor FROM sources ORDER BY rowid")}

    def enqueue_closed(self, path: str, previous: dict | None, boundary: dict, turns) -> bool:
        # Advancing the source cursor and assigning FIFO positions are one transaction.
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT cursor FROM sources WHERE path=?", (path,)).fetchone()
            cursor = json.loads(row[0]) if row and row[0] else None
            if cursor != previous:
                return False
            db.executemany("INSERT OR IGNORE INTO jobs(qa_id,locator,state) VALUES (?,?,'pending')",
                           [(turn.job["qa_id"], canonical(turn.job)) for turn in turns])
            db.execute("UPDATE sources SET cursor=? WHERE path=?", (canonical(boundary), path))
            return True

    def next_job(self, route: str) -> dict | None:
        with self.db() as db:
            # Finish prepared disk writes first, even after an endpoint switch.
            # Unknown or unavailable routes stay queued without blocking others.
            row = db.execute("""
                SELECT qa_id FROM jobs WHERE state = 'committing'
                    OR (state NOT IN ('completed','redacted','failed')
                        AND json_extract(locator, '$.learning_route') = ?)
                ORDER BY state = 'committing' DESC, rowid LIMIT 1
            """, (route,)).fetchone()
        return self.job(row[0]) if row else None

    def enqueue(self, locator: dict) -> None:
        with self.db() as db:
            db.execute("INSERT OR IGNORE INTO jobs(qa_id,locator,state) VALUES (?,?,'pending')",
                       (locator['qa_id'], canonical(locator)))

    def job(self, qa_id: str) -> dict | None:
        with self.db() as db:
            row = db.execute("SELECT * FROM jobs WHERE qa_id=?", (qa_id,)).fetchone()
        if not row:
            return None
        row = dict(row)
        for key in ('locator', 'snapshot', 'progress'):
            row[key] = json.loads(row[key]) if row[key] is not None else None
        return row

    def jobs(self) -> list[dict]:
        with self.db() as db:
            ids = [r[0] for r in db.execute("SELECT qa_id FROM jobs ORDER BY rowid")]
        return [self.job(i) for i in ids]

    def checkpoint(self, qa_id: str, **updates) -> None:
        if not updates or set(updates) - {'state', 'snapshot', 'progress', 'error', 'attempts'}:
            raise ValueError("invalid job checkpoint")
        values = [canonical(v) if k in {'snapshot', 'progress'} and v is not None else v
                  for k, v in updates.items()]
        with self.db() as db:
            db.execute("UPDATE jobs SET " + ','.join(k + '=?' for k in updates) + " WHERE qa_id=?",
                       (*values, qa_id))

    def checkpoint_learning(self, job: dict, **updates) -> None:
        job.update(updates)
        if job.get('workflow_key'):
            self.save_workflow(job['workflow_key'], job)
        else:
            self.checkpoint(job['qa_id'], **updates)

    def link(self, kind: str, identifier: str, deps: list[tuple[str, str]]) -> None:
        with self.db() as db:
            db.executemany("INSERT OR IGNORE INTO links VALUES (?,?,?,?)",
                           [(kind, identifier, k, i) for k, i in deps])

    def index_fact(self, fact: dict) -> None:
        self.link('fact', fact['fact_id'], [('qa', fact['source_qa_id'])])
        for replacement in fact.get('replacement_fact_ids', []):
            self.link('fact', replacement, [('correction', fact['fact_id'])])

    def index_observation(self, row: dict) -> None:
        oid = row['observation_id']
        self.link('observation', oid, [('fact', f) for f in row['fact_ids']])
        if row.get('superseded_by'):
            with self.db() as db:
                db.execute("INSERT OR IGNORE INTO merges VALUES (?,?,?,1)",
                           (oid, row['superseded_by'], 'observed:' + str(row['revision'])))

    def register_copy(self, source_id: str, copy_id: str):
        """Register a known semantic copy; do not infer copies from shared Facts."""
        with self.db() as db:
            db.execute('INSERT OR IGNORE INTO copies VALUES (?,?)', (source_id, copy_id))

    def barriers(self) -> set[tuple[str, str]]:
        with self.db() as db:
            return {tuple(r) for r in db.execute("SELECT kind,id FROM barriers")}

    def add_barriers(self, pairs) -> None:
        with self.db() as db:
            db.executemany("INSERT OR IGNORE INTO barriers VALUES (?,?)", list(pairs))

    def blocked(self, kind: str, identifier: str) -> bool:
        with self.db() as db:
            return db.execute("SELECT 1 FROM barriers WHERE kind=? AND id=?", (kind, identifier)).fetchone() is not None

    def pending_forget(self) -> bool:
        return any(not r.get('derived_cleaned') for r in self.forget_intents())

    def fact_usable(self, fact: dict) -> bool:
        return fact['status'] == 'active' and not any(
            self.blocked(kind, fact['fact_id']) for kind in ('fact', 'evidence')
        )

    @staticmethod
    def observation_barrier(row: dict, blocked) -> str | None:
        if blocked('observation', row['observation_id']):
            return 'forgotten_observation'
        if any(blocked(kind, fid) for fid in row['fact_ids'] for kind in ('fact', 'evidence')):
            return 'forgotten_evidence'
        return None

    def check_publish(self, facts=(), observations=()) -> None:
        if self.pending_forget():
            raise EvidenceRejected('forget_barrier_pending')
        for row in facts:
            if (self.blocked('qa', row['source_qa_id']) or self.blocked('fact', row['fact_id'])
                    or self.blocked('evidence', row['fact_id'])):
                raise EvidenceRejected('forgotten_source')
        for row in observations:
            reason = self.observation_barrier(row, self.blocked)
            if reason:
                raise EvidenceRejected(reason)

    def begin_forget(self, targets: list[dict], *, identity: str, coverage_confirmed=False) -> str:
        intent_id = 'forget-' + digest(self.scope.key, identity, targets)
        # This durable intent is the cross-process barrier BEFORE acquiring the
        # long-lived user lock or doing any remote I/O.
        value = {'intent_id': intent_id, 'status': 'pending', 'targets': targets,
                 'deleted': [], 'sources': [],
                 'coverage_confirmed': coverage_confirmed,
                 'local': 'pending', 'anti_relearn': 'blocked', 'backups': 'externally_managed'}
        with self.db() as db:
            db.execute("INSERT OR IGNORE INTO forgetting VALUES (?,?)", (intent_id, canonical(value)))
            db.executemany("INSERT OR IGNORE INTO barriers VALUES (?,?)",
                           [(t['record_type'], t['record_id']) for t in targets])
        return intent_id

    def forget_intents(self) -> list[dict]:
        with self.db() as db:
            return [json.loads(r[0]) for r in db.execute("SELECT progress FROM forgetting ORDER BY rowid")]

    def save_forget(self, progress: dict) -> None:
        with self.db() as db:
            db.execute("UPDATE forgetting SET progress=? WHERE intent_id=?",
                       (canonical(progress), progress['intent_id']))

    def expand(self, targets: list[dict]) -> list[dict]:
        pairs = {(t['record_type'], t['record_id']) for t in targets}
        with self.db() as db:
            links = [tuple(r) for r in db.execute('SELECT * FROM links')]
            edges = [tuple(r) for r in db.execute('SELECT old_id,keeper_id FROM merges')]
            edges.extend(tuple(r) for r in db.execute('SELECT source_id,copy_id FROM copies'))
        while True:
            before = len(pairs)
            for owner, oid, dep, did in links:
                if (dep, did) in pairs and dep == 'fact' and owner in {'fact', 'observation'}:
                    pairs.add((owner, oid))
                if dep == 'correction' and (('fact', did) in pairs or ('fact', oid) in pairs):
                    pairs.update({('fact', did), ('fact', oid)})
            for old, keeper in edges:
                if ('observation', old) in pairs or ('observation', keeper) in pairs:
                    pairs.update({('observation', old), ('observation', keeper)})
            if len(pairs) == before:
                break
        return [{'record_type': k, 'record_id': i} for k, i in sorted(pairs)]

    def scrub(self, targets: list[dict], *, requested: list[dict], retained: set[str]) -> list[str]:
        """Purge derived bodies; retain unrelated same-QA Facts."""
        pairs = {(t['record_type'], t['record_id']) for t in targets}
        # Only an explicit observation request follows its lineage back to
        # source facts. Withdrawing a fact must not follow sibling evidence
        # of a dependent observation into a different conversation.
        observations = [t for t in requested if t['record_type'] == 'observation']
        facts = {identifier for kind, identifier in pairs if kind == 'fact'}
        evidence, qas = facts.copy(), set()
        sources = self.expand(observations) if observations else []
        with self.db() as db:
            for source in sources:
                evidence.update(r[0] for r in db.execute(
                    "SELECT dep_id FROM links WHERE owner_type='observation' AND owner_id=? AND dep_type='fact'",
                    (source['record_id'],)))
            for fid in evidence:
                qas.update(r[0] for r in db.execute(
                    "SELECT dep_id FROM links WHERE owner_type='fact' AND owner_id=? AND dep_type='qa'", (fid,)))
            # Keep blocking replay of the original QA separately from reuse
            # of facts that support other, surviving observations.
            blocked = facts | (evidence - retained)
            db.executemany('INSERT OR IGNORE INTO barriers VALUES (?,?)',
                           [('evidence', f) for f in blocked] + [('qa', q) for q in qas] + list(pairs))
            # No second raw transcript is stored here. Snapshots/proposals that
            # mixed an affected source are removed in full; unrelated authoritative
            # Facts remain in their JSON file. Tombstones stop re-extracting this old source.
            for row in db.execute('SELECT qa_id,snapshot,progress FROM jobs').fetchall():
                serialized = (row['snapshot'] or '') + row['progress']
                if row['qa_id'] in qas or any(i in serialized for _, i in pairs | {('fact', f) for f in evidence}):
                    db.execute("UPDATE jobs SET snapshot=NULL,progress='{}',state='redacted',error=NULL WHERE qa_id=?", (row['qa_id'],))
            for row in db.execute('SELECT key,value FROM meta').fetchall():
                if row['key'] == 'scope':
                    continue
                if any(i in row['value'] for _, i in pairs | {('fact', f) for f in evidence} | {('qa', q) for q in qas}):
                    db.execute('UPDATE meta SET value=? WHERE key=?',
                               (canonical({'status': 'redacted'}), row['key']))
        with self.db() as db:
            db.execute('VACUUM')
        return sorted(qas)

    def workflow(self, key: str):
        with self.db() as db:
            row = db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def save_workflow(self, key: str, value: dict):
        with self.db() as db:
            db.execute('INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                       (key, canonical(value)))

    def workflows(self, prefix: str):
        with self.db() as db:
            return [(r[0], json.loads(r[1])) for r in db.execute('SELECT key,value FROM meta') if r[0].startswith(prefix)]
