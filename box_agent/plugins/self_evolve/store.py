"""Recovery journal for background learning and corrections."""

from __future__ import annotations

import asyncio
import errno
import json
import os
import sqlite3
import time
from contextlib import asynccontextmanager, contextmanager
from copy import copy
from pathlib import Path

from .models import canonical


_LOCK_POLL_SECONDS = 0.05
# msvcrt reports a region held by another process as EACCES (or EDEADLOCK).
_WINDOWS_BUSY = {errno.EACCES, getattr(errno, "EDEADLOCK", errno.EDEADLK), errno.EDEADLK}


def _windows_lock(fd: int, blocking: bool, msvcrt, sleep=time.sleep) -> None:
    """Lock byte zero, waiting without limit when ``blocking`` like ``flock``.

    ``LK_LOCK`` gives up after ten one-second retries, so a caller that relies
    on blocking semantics would silently skip its work under contention.
    ``msvcrt.locking`` locks from the current file position: always use byte 0,
    because the lock file stores data after it.
    """
    while True:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return
        except OSError as error:
            if not blocking or error.errno not in _WINDOWS_BUSY:
                raise
        sleep(_LOCK_POLL_SECONDS)


def _windows_unlock(fd: int, msvcrt) -> None:
    os.lseek(fd, 0, os.SEEK_SET)
    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


def lock_file(fd: int, *, blocking: bool) -> None:
    """Exclusive inter-process lock. ``blocking`` waits indefinitely on every OS."""
    if os.name == "nt":
        import msvcrt
        _windows_lock(fd, blocking, msvcrt)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))


def unlock_file(fd: int) -> None:
    """Release explicitly. Windows does not promise to drop a region lock at close."""
    if os.name == "nt":
        import msvcrt
        _windows_unlock(fd, msvcrt)
    else:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_UN)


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
        locked = False
        try:
            while True:
                try:
                    lock_file(fd, blocking=False)
                    locked = True
                    break
                except (BlockingIOError, PermissionError):
                    await asyncio.sleep(_LOCK_POLL_SECONDS)
            yield
        finally:
            try:
                if locked:
                    unlock_file(fd)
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

    def claim_next(self, route: str) -> dict | None:
        """Called under the user lock. Consume the one attempt before any model I/O."""
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            # An interrupted request may already have reached the service. This
            # also retires unfinished retries from earlier versions of the queue.
            db.execute("""
                UPDATE jobs SET state='failed', error=coalesce(error, 'interrupted')
                WHERE state IN ('running', 'extracting', 'committing') OR (state='pending' AND attempts>0)
            """)
            row = db.execute("""
                SELECT qa_id FROM jobs WHERE state='pending' AND attempts=0
                    AND json_extract(locator, '$.learning_route') = ?
                ORDER BY rowid LIMIT 1
            """, (route,)).fetchone()
            if row is None:
                return None
            db.execute("UPDATE jobs SET state='running', attempts=1 WHERE qa_id=?", (row[0],))
        return self.job(row[0])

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

    def invalidated_fact_ids(self) -> set[str]:
        """A correction takes effect as soon as it is journaled, even before JSON saves finish."""
        with self.db() as db:
            return {row[0] for row in db.execute("""
                SELECT fact.value FROM meta AS m, json_each(m.value, '$.fact_ids') AS fact
                WHERE m.key GLOB 'invalidation:*'
            """)}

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
