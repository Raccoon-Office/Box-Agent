"""Check isolation, recovery eligibility and health signals for log migrations."""
import asyncio
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import pytest

from box_agent.cloud.__main__ import probe
from box_agent.cloud.database import Database, LostLease, SessionStore
from box_agent.cloud.mongo_log import InvalidLogData, InvalidLogHead
from box_agent.session_log import SessionLogCorrupted
from test_log_compaction import _answer
from test_mongo_log import _event, store as store


async def _health(db, path):
    worker = SimpleNamespace(db=db, stopping=asyncio.Event(), stats={})

    async def ping():
        return True

    server = await asyncio.start_server(
        lambda r, w: probe(r, w, worker, SimpleNamespace(ping=ping)), "127.0.0.1", 0)
    async with server:
        reader, writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
        writer.write(f"GET /{path} HTTP/1.1\r\n\r\n".encode())
        status, body = (await reader.read()).split(b"\r\n\r\n")
        writer.close()
        await writer.wait_closed()
        return int(status.split()[1]), json.loads(body)


@pytest.mark.asyncio
async def test_ineligible_session_reports_age_and_does_not_spin_or_starve_others(db, enqueue, scope, store):
    enqueue()
    lease = db.claim("legacy", 30)
    with closing(SessionStore(db, lease).open()) as log:
        _answer(log, "old")
    db.release(lease)
    with db.tx() as tx:
        tx.execute("UPDATE agent_sessions SET ready=?", tx.now() - 20)
    db.mongo = store
    assert db.reserve("worker", 30) is None
    assert (await _health(db, "ready"))[0] == 503
    code, metrics = await _health(db, "metrics")
    assert code == 200 and metrics["migration_blocked"] == 1 and metrics["migration_oldest_seconds"] >= 20
    other = replace(scope, session_id="available")
    enqueue(target=other)
    fresh = db.claim("worker", 30)
    assert fresh.scope == other
    with db.tx() as tx:
        assert tx.one("SELECT epoch FROM agent_sessions WHERE sid=?", scope.key)["epoch"] == lease.epoch
    db.import_sql = True
    recovered = db.claim("copy", 30)
    assert recovered.scope == scope and db.input_committed(recovered, "old")
    assert await _health(db, "ready") == (200, {"ok": True})
    db.release(recovered)
    db.release(fresh)


@pytest.mark.parametrize("broken", ["{", "{}", '{"schemaVersion":1,"sequence":1,"record":{}}'])
def test_invalid_sql_events_are_quarantined_without_automatic_retries(db, enqueue, store, broken):
    enqueue()
    lease = db.claim("legacy", 30)
    with closing(SessionStore(db, lease).open()) as log:
        _answer(log, "existing")
    db.release(lease)
    with db.tx() as tx:
        tx.execute("UPDATE agent_session_events SET body=? WHERE seq=0", broken)
    db.mongo = store
    db.import_sql = True
    with pytest.raises(SessionLogCorrupted):
        db.claim("copy", 30)
    assert db.migration_backlog()["blocked"] == 1


@pytest.mark.parametrize("origin", ["sql", "receipt", "duplicate"])
def test_migration_rejects_conflicting_input_facts_before_binding(db, enqueue, scope, store, origin):
    enqueue()
    lease = db.claim("legacy", 30)
    with closing(SessionStore(db, lease).open()) as log:
        _answer(log, "a")
        _answer(log, "b")
    db.release(lease)
    with db.tx() as tx:
        if origin == "receipt":
            tx.execute("INSERT INTO agent_input_receipts VALUES(?,?,?,?)", scope.key, "a", None, "conflict")
        else:
            row = tx.one("SELECT seq,body FROM agent_session_events WHERE input_id='b'")
            body = json.loads(row["body"])
            facts = body["record"]["data"]["input_facts"]
            facts["id"] = "a"
            if origin == "duplicate":
                facts["fingerprint"] = "a"
            tx.execute("UPDATE agent_session_events SET input_id='a',body=? WHERE seq=?", json.dumps(body), row["seq"])
    db.mongo = store
    db.import_sql = True
    if origin == "duplicate":
        migrated = db.claim("import", 30)
        assert db.input_committed(migrated, "a")
        db.release(migrated)
        return
    with pytest.raises(SessionLogCorrupted, match="input"):
        db.claim("import", 30)
    with db.tx() as tx:
        assert not tx.one("SELECT 1 FROM agent_mongo_sessions")
        assert tx.one("SELECT reason FROM agent_log_quarantine")["reason"] == "SessionLogCorrupted"
        tx.execute("UPDATE agent_sessions SET expires=0,ready=0")
    assert db.migration_backlog()["blocked"] == 1
    assert db.reserve("loop", 30) is None


@pytest.mark.parametrize("missing", [False, True])
def test_missing_or_incompatible_bound_header_is_reported_by_readiness(db, enqueue, store, missing):
    db.mongo = store
    enqueue()
    lease = db.claim("owner", 30)
    db.release(lease)
    if missing:
        store._heads.delete_one({"_id": lease.key})
    else:
        store._heads.update_one({"_id": lease.key}, {"$inc": {"version": 1}})
    with pytest.raises(OSError):
        db.claim("recover", 30)
    assert db.migration_backlog()["blocked"] == 1


@pytest.mark.parametrize("field", ["generation", "size"])
def test_divergent_confirmed_mongo_head_quarantines_only_affected_session(db, enqueue, scope, store, field):
    db.mongo = store
    enqueue()
    lease = db.claim("first", 30)
    batch = db.start(lease, 1)
    with closing(SessionStore(db, lease).open()) as log:
        _answer(log, "first")
    db.finish(batch, "completed", {})
    db.release(lease)
    store._heads.update_one({"_id": scope.key}, {"$inc": {field: 1 if field == "generation" else -1}})
    enqueue()
    with pytest.raises(SessionLogCorrupted):
        db.claim("second", 30)
    assert db.migration_backlog()["blocked"] == 1
    other = replace(scope, session_id="available")
    enqueue(target=other)
    assert db.claim("third", 30).scope == other


@pytest.mark.parametrize("field,value", [
    ("epoch", [0, 1]), ("size", None), ("generation", 0), ("generation", 1.5),
])
def test_corrupt_persisted_position_is_quarantined_without_overwrite(db, enqueue, scope, store, field, value):
    db.mongo = store
    enqueue()
    db.release(db.claim("owner", 30))
    store._heads.update_one({"_id": scope.key}, {"$set": {field: value}})
    damaged = store._heads.find_one({"_id": scope.key})
    with pytest.raises(InvalidLogHead):
        db.claim("recovery", 30)
    assert store._heads.find_one({"_id": scope.key}) == damaged
    assert db.migration_backlog()["blocked"] == 1


@pytest.mark.parametrize("stage", ["tail", "cold", "replay"])
@pytest.mark.parametrize("damage", ["missing", "invalid_metadata", "checksum", "invalid_record"])
def test_corrupt_committed_chunks_isolate_only_the_affected_scope(db, enqueue, scope, store, stage, damage):
    from hashlib import sha256

    db.mongo = store
    enqueue()
    lease = db.claim("first", 30)
    source = SessionStore(db, lease)
    # Leave PG behind the Mongo commit, as after a lost acknowledgement.
    events = [_event(0)]
    if stage == "replay":
        store.append(lease, 1, 0, events)
    else:
        source.commit(0, events)
    query = {"sid": scope.key, "seq": 0}
    if damage == "missing":
        assert store._parts.delete_one(query).deleted_count == 1
    else:
        changes = {
            "invalid_metadata": {"count": True},
            "checksum": {"body": b"broken"},
            "invalid_record": {"body": b"{}", "checksum": sha256(b"{}").digest()},
        }
        store._parts.update_one(query, {"$set": changes[damage]})
    if stage == "tail":
        db.release(lease)
        with pytest.raises(InvalidLogData):
            db.claim("next", 30)
    else:
        if stage == "cold":
            with pytest.raises(InvalidLogData):
                source.open()
        else:
            with pytest.raises(OSError) as error:
                source.commit(0, events)
            assert isinstance(error.value.__cause__, InvalidLogData)
        db.release(lease)
    assert db.migration_backlog()["blocked"] == 1
    with db.tx() as tx:
        assert tx.one("SELECT reason FROM agent_log_quarantine WHERE sid=?", scope.key)["reason"] == "InvalidLogData"
        tx.execute("UPDATE agent_sessions SET expires=0,ready=0 WHERE sid=?", scope.key)
    other = replace(scope, session_id="healthy")
    enqueue(target=other)
    assert db.claim("healthy", 30).scope == other


@pytest.mark.parametrize("stage", ["tail", "cold", "replay"])
def test_interrupted_chunk_read_does_not_quarantine(db, enqueue, store, stage, monkeypatch):
    from pymongo.errors import AutoReconnect

    db.mongo = store
    enqueue()
    lease = db.claim("reader", 30)
    source = SessionStore(db, lease)
    events = [_event(0)]
    if stage == "replay":
        store.append(lease, 1, 0, events)
    else:
        source.commit(0, events)

    def disconnect(*args, **kwargs):
        raise AutoReconnect("temporary disconnect")

    with monkeypatch.context() as patch:
        patch.setattr(store._parts, "find", disconnect)
        with pytest.raises(OSError):
            if stage == "tail":
                db.release(lease)
                db.claim("retry", 30)
            elif stage == "cold":
                source.open()
            else:
                source.commit(0, events)
    with db.tx() as tx:
        assert not tx.one("SELECT 1 FROM agent_log_quarantine")
        tx.execute("UPDATE agent_sessions SET expires=0,ready=0")
    fresh = db.claim("fresh", 30)
    assert store.read(fresh, 1, 0, 1) == events
    db.release(fresh)


def test_temporary_schema_io_error_is_not_persisted_as_log_corruption(db, enqueue, store, monkeypatch):
    from box_agent.cloud import mongo_log

    db.mongo = store
    enqueue()
    lease = db.claim("reader", 30)
    source = SessionStore(db, lease)
    source.commit(0, [dict(_event(0), sourceEventSeqs=[])])

    def unavailable(*args):
        raise OSError("temporary schema read failure")

    with monkeypatch.context() as patch:
        patch.setattr(mongo_log, "checked", unavailable)
        with pytest.raises(OSError, match="temporary schema"):
            source.open()
    with db.tx() as tx:
        assert not tx.one("SELECT 1 FROM agent_log_quarantine")
    db.release(lease)


def test_corrupt_replacement_quarantines_before_retired_chunks_can_be_deleted(db, enqueue, store):
    from box_agent.cloud.log_binding import maintain_one

    db.mongo = store
    db.compact_interval, db.compact_min_events = 60, 1
    db.compact_mode, db.collect_retired, db.gc_grace = "apply", True, 0
    enqueue()
    lease = db.claim("writer", 30)
    batch = db.start(lease, 1)
    with closing(SessionStore(db, lease).open()) as log:
        _answer(log, "first")
        _answer(log, "second", summarize=True)
    db.finish(batch, "completed", {})
    db.release(lease)
    old = {"sid": lease.key, "generation": 1}
    count = store._parts.count_documents(old)
    assert count > 0
    assert maintain_one(db, "compact", 30) == "compacted"
    assert store._parts.delete_one({"sid": lease.key, "generation": 2, "seq": 0}).deleted_count == 1
    with db.tx() as tx:
        tx.execute("UPDATE agent_mongo_sessions SET compact_after=0")
    with pytest.raises(InvalidLogData):
        maintain_one(db, "gc", 30)
    assert store._parts.count_documents(old) == count
    with db.tx() as tx:
        assert tx.one("SELECT verify_size FROM agent_mongo_sessions")["verify_size"] > 0
        assert tx.one("SELECT reason FROM agent_log_quarantine")["reason"] == "InvalidLogData"
        tx.execute("UPDATE agent_mongo_sessions SET compact_after=0")
    assert maintain_one(db, "gc", 30) is None


def test_generation_switch_during_scan_cannot_quarantine_the_replacement(db, enqueue, store, monkeypatch):
    db.mongo = store
    enqueue()
    lease = db.claim("old", 30)
    source = SessionStore(db, lease)
    source.commit(0, [_event(0), _event(1)])
    find = store._parts.find

    def switch(*args, **kwargs):
        patch.setattr(store._parts, "find", find)
        store.replace(lease, 1, 2, [_event(0, "summary")])
        assert store.collect(lease, 0) == 2
        return find(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(store._parts, "find", switch)
        with pytest.raises(OSError, match="log changed"):
            source.open()
    with db.tx() as tx:
        assert not tx.one("SELECT 1 FROM agent_log_quarantine")
    assert store.read(lease, 2, 0, 1) == [_event(0, "summary")]
    db.release(lease)


def test_renew_waiting_on_postgres_row_lock_cannot_revive_expired_lease(tmp_path, scope):
    pg = pytest.importorskip("pgserver").get_server(tmp_path / "pgdata")
    try:
        with closing(Database(pg.get_uri())) as db, ThreadPoolExecutor(max_workers=1) as executor:
            message = dict(schemaVersion=1, scope=scope.wire(), eventId="first",
                           type="user.message", payload={"text": "hello"})
            db.accept(scope, [("1", message)])
            lease = db.reserve("slow", 1)
            started = threading.Event()

            def renew():
                started.set()
                db.renew(lease, 30)

            with db.tx() as tx:
                row = tx.one("SELECT expires FROM agent_sessions WHERE sid=? FOR UPDATE", scope.key)
                future = executor.submit(renew)
                assert started.wait(1)
                time.sleep(max(0, row["expires"] - tx.now()) + .15)
                assert not future.done()
            with pytest.raises(LostLease):
                future.result(3)
            assert db.reserve("replacement", 30).epoch > lease.epoch
    finally:
        pg.cleanup()
