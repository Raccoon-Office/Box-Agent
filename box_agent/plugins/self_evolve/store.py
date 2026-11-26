"""Recovery journal and identifier-only lineage, never a memory authority."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import sqlite3
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

from .models import EvidenceRejected, canonical, digest


class ExperienceStore:
    def __init__(self, path: Path, scope) -> None:
        self.path, self.scope = Path(path), scope
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self.db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS jobs (
                    qa_id TEXT PRIMARY KEY, locator TEXT NOT NULL, state TEXT NOT NULL,
                    snapshot TEXT, progress TEXT NOT NULL DEFAULT '{}', error TEXT, attempts INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS operations (
                    op_id TEXT PRIMARY KEY, route TEXT NOT NULL, fingerprint TEXT NOT NULL,
                    payload TEXT, state TEXT NOT NULL, receipt TEXT);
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

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA secure_delete=ON")
        db.execute("PRAGMA synchronous=FULL")
        try:
            with db:
                yield db
        finally:
            db.close()

    @asynccontextmanager
    async def user_lock(self):
        # All projects/processes of this user share this file and journal.
        fd = os.open(str(self.path) + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(0.05)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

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

    def prepare(self, route: str, identity: str, body: dict, merges=()) -> str:
        op_id = 'se-' + digest(self.scope.key, route, identity, body)
        deps = []
        if route == 'facts/save':
            deps = [('fact', f['fact_id']) for f in body['items']]
        elif route == 'observations/save':
            for operation in body['operations']:
                row = operation['record']
                deps.extend([('observation', row['observation_id']), *[('fact', f) for f in row['fact_ids']]])
        elif route == 'facts/invalidate':
            deps = [('fact', f) for f in [*body['fact_ids'], *body['replacement_fact_ids']]]
        with self.db() as db:
            db.execute("INSERT OR IGNORE INTO operations VALUES (?,?,?,?,?,NULL)",
                       (op_id, route, digest(body), canonical(body), 'prepared'))
            db.executemany('INSERT OR IGNORE INTO links VALUES (?,?,?,?)',
                           [('operation', op_id, k, i) for k, i in deps])
            for old, keeper in merges:
                db.execute("INSERT OR IGNORE INTO merges VALUES (?,?,?,0)", (old, keeper, op_id))
        return op_id

    def operation_started(self, route: str, identity: str, body: dict) -> bool:
        op_id = 'se-' + digest(self.scope.key, route, identity, body)
        with self.db() as db:
            row = db.execute('SELECT state FROM operations WHERE op_id=?', (op_id,)).fetchone()
        return bool(row and row[0] in {'sent', 'uncertain', 'confirmed'})

    def operation_state(self, op_id: str, state: str, receipt=None) -> None:
        # Receipts retain only identifiers/status/counts; a confirmed operation's
        # original business payload is no longer needed for network recovery.
        with self.db() as db:
            db.execute("UPDATE operations SET state=?,receipt=?,payload=CASE WHEN ? IN "
                       "('confirmed','conflict','cancelled') THEN NULL ELSE payload END WHERE op_id=?",
                       (state, canonical(receipt) if receipt is not None else None, state, op_id))
            if state == 'confirmed':
                db.execute("UPDATE merges SET confirmed=1 WHERE op_id=?", (op_id,))

    def uncertain(self) -> list[dict]:
        with self.db() as db:
            return [dict(r) for r in db.execute("SELECT * FROM operations WHERE state IN ('prepared','sent','uncertain')")]

    def add_barriers(self, pairs) -> None:
        with self.db() as db:
            db.executemany("INSERT OR IGNORE INTO barriers VALUES (?,?)", list(pairs))

    def blocked(self, kind: str, identifier: str) -> bool:
        with self.db() as db:
            return db.execute("SELECT 1 FROM barriers WHERE kind=? AND id=?", (kind, identifier)).fetchone() is not None

    def pending_forget(self) -> bool:
        return any(r['status'] != 'completed' for r in self.forget_intents())

    def fact_usable(self, fact: dict) -> bool:
        return (fact['status'] == 'active' and not any(self.blocked(kind, value) for kind, value in (
            ('fact', fact['fact_id']), ('evidence', fact['fact_id']), ('qa', fact['source_qa_id']))))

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

    def publishable_observations(self, rows) -> list[dict]:
        if self.pending_forget():
            return []
        with self.db() as db:
            barriers = {(row['kind'], row['id']) for row in db.execute('SELECT kind,id FROM barriers')}

        def blocked(kind, identifier):
            return (kind, identifier) in barriers

        return [row for row in rows if self.observation_barrier(row, blocked) is None]

    def begin_forget(self, targets: list[dict], *, identity: str, coverage_confirmed=False) -> str:
        intent_id = 'forget-' + digest(self.scope.key, identity, targets)
        # This durable intent is the cross-process barrier BEFORE acquiring the
        # long-lived user lock or doing any remote I/O.
        value = {'intent_id': intent_id, 'status': 'pending', 'targets': targets,
                 'submitted': [], 'deleted': [], 'batches': [], 'sources': [],
                 'coverage_confirmed': coverage_confirmed, 'online': 'pending',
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

    def scrub(self, targets: list[dict]) -> list[str]:
        """Purge derived bodies; retain unrelated same-QA remote Facts."""
        pairs = {(t['record_type'], t['record_id']) for t in targets}
        evidence, qas = set(), set()
        with self.db() as db:
            for kind, identifier in pairs:
                if kind == 'observation':
                    evidence.update(r[0] for r in db.execute(
                        "SELECT dep_id FROM links WHERE owner_type='observation' AND owner_id=? AND dep_type='fact'", (identifier,)))
                elif kind == 'fact':
                    evidence.add(identifier)
            for fid in evidence:
                qas.update(r[0] for r in db.execute(
                    "SELECT dep_id FROM links WHERE owner_type='fact' AND owner_id=? AND dep_type='qa'", (fid,)))
            db.executemany('INSERT OR IGNORE INTO barriers VALUES (?,?)',
                           [('evidence', f) for f in evidence] + [('qa', q) for q in qas] + list(pairs))
            # No second raw transcript is stored here. Snapshots/proposals that
            # mixed an affected source are removed in full; unrelated authoritative
            # Facts remain remote. Tombstones stop re-extracting this old source.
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
            for kind, identifier in pairs | {('fact', f) for f in evidence}:
                db.execute("UPDATE operations SET payload=NULL,receipt=NULL,state='cancelled' WHERE op_id IN "
                           "(SELECT owner_id FROM links WHERE owner_type='operation' AND dep_type=? AND dep_id=?)",
                           (kind, identifier))
            # Scope-wide pending writes may contain a semantic copy. Cancellation
            # is conservative; unrelated jobs can be retried from their source.
            db.execute("UPDATE operations SET payload=NULL,receipt=NULL,state='cancelled' "
                       "WHERE state IN ('prepared','sent','uncertain')")
        with self.db() as db:
            db.execute('VACUUM')
        return sorted(qas)

    def statistics(self) -> dict:
        with self.db() as db:
            return {'qa_states': dict(db.execute('SELECT state,COUNT(*) FROM jobs GROUP BY state')),
                    'operation_states': dict(db.execute('SELECT state,COUNT(*) FROM operations GROUP BY state')),
                    'operations_by_route': dict(db.execute('SELECT route,COUNT(*) FROM operations GROUP BY route')),
                    'merge_edges': db.execute('SELECT COUNT(*) FROM merges').fetchone()[0]}

    def workflow(self, key: str):
        with self.db() as db:
            row = db.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def save_workflow(self, key: str, value: dict):
        with self.db() as db:
            db.execute('INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                       (key, canonical(value)))

    def record_deliveries(self, qa_id: str, rows: list[dict], delivery_ref: dict) -> None:
        if not rows:
            return
        key = 'deliveries:' + qa_id
        value = self.workflow(key) or {'status': 'recorded', 'items': [], 'fact_ids': []}
        if value['status'] == 'redacted':
            raise EvidenceRejected('forgotten_delivery')
        by_revision = {(r['observation_id'], r['revision']): r for r in value['items']}
        for row in rows:
            ref = {key: row[key] for key in ('observation_id', 'revision')}
            snapshot = by_revision.get((ref['observation_id'], ref['revision']))
            if snapshot is None:
                snapshot = {**ref, 'application_qa_id': qa_id,
                            'source_semantics': 'skill_entity_match', 'delivery_refs': []}
                value['items'].append(snapshot)
            snapshot['delivery_refs'].append(delivery_ref)
        self.save_workflow(key, value)

    def associate_delivery_facts(self, qa_id: str, fact_ids: list[str]) -> None:
        key = 'deliveries:' + qa_id
        value = self.workflow(key)
        if value and value['status'] != 'redacted':
            value['fact_ids'] = fact_ids
            self.save_workflow(key, value)

    def workflows(self, prefix: str):
        with self.db() as db:
            return [(r[0], json.loads(r[1])) for r in db.execute('SELECT key,value FROM meta') if r[0].startswith(prefix)]
