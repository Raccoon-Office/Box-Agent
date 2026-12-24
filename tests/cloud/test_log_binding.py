"""Run these with BOX_CLOUD_TEST_MONGO_URI pointing at an isolated replica set."""
import os
from contextlib import closing
from dataclasses import replace
from unittest.mock import patch

import pytest

from box_agent.cloud.database import LostLease, SessionStore
from cloud_db import LocalDatabase as Database
from box_agent.cloud.log_binding import maintain_one
from box_agent.session_log import SessionLogDurabilityError
from test_device_reliability import test_full_tool_response_is_consumed_only_after_the_model_sees_it as _consume
from test_input_reliability import test_duplicate_and_conflicting_ids_do_not_block_recovery_or_followup as _duplicate
from test_log_compaction import _answer
from test_mongo_log import store as store
from test_recovery_fixes import (
    test_background_failure_notifies_gateway_and_unstarted_timer_can_resume_after_chat as _resume,
    test_replacement_does_not_append_a_tail_even_with_logged_final_answer as _recover,
)


@pytest.fixture
def db(tmp_path, store):
    with closing(Database(str(tmp_path / "host.db"), mongo=store, compact_interval=60, compact_min_events=1,
                          compact_mode="apply", collect_retired=True)) as host:
        yield host


def _flushes(db, batch):
    lease = batch.lease
    with closing(SessionStore(db, lease).open()) as log:
        with patch.object(db, "tx", side_effect=AssertionError("SQL during flush")) as sql:
            _answer(log, "first")
            _answer(log, "second", summarize=True)
            sql.assert_not_called()
        before = log.replay()
        size = log.event_count
    with db.tx() as tx:
        assert tx.one("SELECT log_size FROM agent_sessions WHERE sid=?", lease.key)["log_size"] == 0
        assert not tx.one("SELECT 1 FROM agent_input_receipts WHERE sid=?", lease.key)
        assert not tx.one("SELECT 1 FROM agent_session_events WHERE sid=?", lease.key)
    assert db.input_committed(lease, "first")
    db.finish(batch, "completed", {})
    db.release(lease)
    with db.tx() as tx:
        assert tx.one("SELECT log_size FROM agent_sessions WHERE sid=?", lease.key)["log_size"] == size
        assert tx.one("SELECT count(*) AS n FROM agent_input_receipts WHERE sid=?", lease.key)["n"] == 2
    return before, size


def test_postgres_flushes_do_not_use_sql_and_idle_session_is_compacted(tmp_path, store, scope):
    pg = pytest.importorskip("pgserver").get_server(tmp_path / "pgdata")
    try:
        with closing(Database(pg.get_uri(), mongo=store, compact_interval=60, compact_min_events=1,
                              compact_mode="apply")) as db:
            event = dict(schemaVersion=1, scope=scope.wire(), eventId="first", type="user.message",
                         payload={"text": "first"})
            db.accept(scope, [("1", event)])
            _flushes(db, db.start(db.claim("a", 30), 8))
            assert maintain_one(db, "gc", 30) == "compacted"
            assert maintain_one(db, "gc", 30) is None
    finally:
        pg.cleanup()


@pytest.mark.parametrize("crash", [True, False])
def test_compaction_recovers_even_if_worker_dies_before_sql_confirmation(db, batch, enqueue, crash):
    before, size = _flushes(db, batch)
    if crash:
        replace = db.mongo.replace

        def lost_reply(*args):
            replace(*args)
            raise TimeoutError("confirmation lost")

        with patch.object(db.mongo, "replace", side_effect=lost_reply), pytest.raises(TimeoutError):
            maintain_one(db, "gc", 30)
    else:
        assert maintain_one(db, "gc", 30) == "compacted"
        with db.tx() as tx:
            tx.execute("UPDATE agent_mongo_sessions SET compact_after=0")
        assert maintain_one(db, "gc", 30) == "protected"
    enqueue()
    lease = db.claim("b", 30)
    assert lease.key == batch.lease.key and db.input_committed(lease, "first")
    with closing(SessionStore(db, lease).open()) as cold:
        assert cold.event_count < size and cold.replay() == before
        _answer(cold, "third")
    with db.tx() as tx:
        row = tx.one("SELECT generation,replacing_size FROM agent_mongo_sessions WHERE sid=?", lease.key)
        assert row["generation"] == 2 and row["replacing_size"] is None
        assert not tx.one("SELECT 1 FROM agent_session_events")


def test_arrival_while_planning_defers_compaction_and_keeps_ready_message(db, batch, enqueue):
    _, size = _flushes(db, batch)
    from box_agent.cloud.log_compaction import compact_events

    def racing(events):
        enqueue(eid="urgent")
        return compact_events(events)

    with patch("box_agent.cloud.log_compaction.compact_events", side_effect=racing):
        assert maintain_one(db, "gc", 30) == "deferred"
    lease = db.claim("serve", 30)
    assert db.start(lease, 1).events[0]["eventId"] == "urgent"
    with closing(SessionStore(db, lease).open()) as cold:
        assert cold.event_count == size


def test_full_size_scan_yields_after_first_page_and_next_owner_can_cold_open(db, batch, enqueue):
    size = 8192
    SessionStore(db, batch.lease).commit(0, [
        dict(seq=i, time=1, type="session/end-seed", data={}) for i in range(size)
    ])
    db.finish(batch, "completed", {})
    db.release(batch.lease)
    read = db.mongo.read

    def interrupt(*args):
        page = read(*args)
        enqueue(eid="urgent")
        return page

    with patch.object(db.mongo, "read", side_effect=interrupt) as pages:
        assert maintain_one(db, "gc", 30) == "deferred"
        assert pages.call_count == 1 and pages.call_args.args[-2:] == (0, 128)
    lease = db.claim("serve", 30)
    assert db.start(lease, 1).events[0]["eventId"] == "urgent"
    with patch.object(db.mongo, "read", wraps=read) as pages, closing(SessionStore(db, lease).open()) as cold:
        assert cold.event_count == size
        assert pages.call_count == 32
    db.release(lease)


def test_oversized_replacement_does_not_reserve_or_block_execution(db, batch, enqueue):
    _flushes(db, batch)
    with patch.object(db.mongo, "can_replace", return_value=False):
        assert maintain_one(db, "gc", 30) == "oversized"
    enqueue()
    assert db.start(db.claim("b", 30), 1).events
    with db.tx() as tx:
        assert tx.one("SELECT replacing_size FROM agent_mongo_sessions")["replacing_size"] is None


def test_gc_reopens_once_and_only_deletes_the_retired_version(db, batch):
    _flushes(db, batch)
    assert maintain_one(db, "gc", 30) == "compacted"
    with db.tx() as tx:
        tx.execute("UPDATE agent_mongo_sessions SET compact_after=0")
    with patch.object(db.mongo, "read", side_effect=AssertionError("verification before grace elapsed")):
        assert maintain_one(db, "gc", 30) == "protected"
    db.gc_grace = 0
    with db.tx() as tx:
        assert tx.one("SELECT verify_size FROM agent_mongo_sessions")["verify_size"] > 0
        tx.execute("UPDATE agent_mongo_sessions SET compact_after=0")
    with patch.object(db.mongo, "read", side_effect=OSError("missing prefix")), pytest.raises(OSError):
        maintain_one(db, "gc", 30)
    with db.tx() as tx:
        assert tx.one("SELECT verify_size FROM agent_mongo_sessions")["verify_size"] > 0
        tx.execute("UPDATE agent_mongo_sessions SET compact_after=0")
    with patch("box_agent.cloud.mongo_log._COLLECT_CHUNKS", 1):
        assert maintain_one(db, "gc", 30) == "collected"
    with db.tx() as tx:
        assert tx.one("SELECT verify_size FROM agent_mongo_sessions")["verify_size"] is None
        tx.execute("UPDATE agent_mongo_sessions SET compact_after=0")
    with patch.object(db.mongo, "read", side_effect=AssertionError("repeated cold scan")):
        assert maintain_one(db, "gc", 30) == "collected"
    assert not db.mongo._parts.count_documents({"sid": batch.lease.key, "generation": 1})
    assert db.mongo._parts.count_documents({"sid": batch.lease.key, "generation": 2})


def test_preview_publish_and_physical_gc_have_separate_switches(db, batch):
    db.compact_mode, db.collect_retired = "preview", False
    _flushes(db, batch)
    with patch.object(db.mongo, "replace", side_effect=AssertionError("published preview")):
        assert maintain_one(db, "gc", 30) == "preview"
    db.compact_mode = "apply"
    with db.tx() as tx:
        tx.execute("UPDATE agent_mongo_sessions SET compact_after=0")
    assert maintain_one(db, "gc", 30) == "compacted"
    with db.tx() as tx:
        tx.execute("UPDATE agent_mongo_sessions SET compact_after=0")
    with patch.object(db.mongo, "collect", side_effect=AssertionError("unexpected deletion")):
        assert maintain_one(db, "gc", 30) == "protected"


def test_ambiguous_append_is_reconciled_by_next_owner(db, batch):
    append = db.mongo.append

    def lost_reply(*args):
        append(*args)
        raise TimeoutError("confirmation lost")

    with closing(SessionStore(db, batch.lease).open()) as log:
        with patch.object(db.mongo, "append", side_effect=lost_reply), pytest.raises(SessionLogDurabilityError):
            _answer(log, "first")
    with pytest.raises(OSError):
        db.finish(batch, "completed", {})
    db.release(batch.lease)
    retry = db.start(db.claim("other", 30), 1)
    assert retry.run_id == batch.run_id and retry.attempt == 2
    assert db.input_committed(retry.lease, "first")
    with closing(SessionStore(db, retry.lease).open()) as cold:
        assert cold.has_committed_input("first")
    db.finish(retry, "completed", {})
    assert len(db.unsent(10)) == 1


def test_takeover_revokes_old_mongo_writer_even_before_its_local_expiry(db, batch):
    with closing(SessionStore(db, batch.lease).open()) as old:
        with db.tx() as tx:
            tx.execute("UPDATE agent_sessions SET expires=0 WHERE sid=?", batch.lease.key)
        lease = db.claim("replacement", 30)
        assert lease.epoch > batch.lease.epoch
        with pytest.raises(SessionLogDurabilityError):
            _answer(old, "stale")
        with pytest.raises(LostLease):
            db.finish(batch, "completed", {})
        with closing(SessionStore(db, lease).open()) as cold:
            assert cold.event_count == 0


def test_no_log_writes_leave_business_watermarks_untouched(db, batch):
    with patch("box_agent.cloud.log_binding.LogWriter.settle", side_effect=AssertionError("redundant settlement")):
        db.finish(batch, "cancelled", {})
    assert len(db.unsent(8)) == 1


@pytest.mark.parametrize("silent", [False, True])
def test_acp_settlement_advances_log_and_output_counter_with_one_session_write(db, scope, silent):
    from test_acp_exchange import send

    send(db, scope, 1)
    batch = db.start(db.claim("worker", 60), 1)
    with closing(SessionStore(db, batch.lease).open()) as log:
        _answer(log, "first")
        size = log.event_count
    with db.tx() as tx:
        tx.execute("CREATE TABLE settlements (size INTEGER, outputs INTEGER)")
        tx.execute("CREATE TRIGGER record_settlement AFTER UPDATE ON agent_sessions "
                   "BEGIN INSERT INTO settlements VALUES (NEW.log_size,NEW.outputs); END")
    with patch("box_agent.cloud.database.finish_receipts", side_effect=OSError("rollback")), pytest.raises(OSError):
        db.finish(batch, "completed", {"text": "reply"}, silent=silent)
    assert not db.unsent(10)
    db.finish(batch, "completed", {} if silent else {"text": "reply"}, silent=silent)
    with db.tx() as tx:
        rows = tx.execute("SELECT size,outputs FROM settlements").fetchall()
        assert [(r["size"], r["outputs"]) for r in rows] == [(size, 0 if silent else 2)]
        assert tx.one("SELECT input_id FROM agent_input_receipts")["input_id"] == "first"
    assert len(db.unsent(10)) == (0 if silent else 2)


def test_failed_business_tx_preserves_pending_receipts_for_retry(db, batch):
    with closing(SessionStore(db, batch.lease).open()) as log:
        _answer(log, "first")
    with patch("box_agent.cloud.database.finish_receipts", side_effect=OSError("rollback")), pytest.raises(OSError):
        db.finish(batch, "completed", {})
    with db.tx() as tx:
        assert not tx.one("SELECT 1 FROM agent_input_receipts")
    db.finish(batch, "completed", {})
    with db.tx() as tx:
        assert tx.one("SELECT input_id FROM agent_input_receipts")["input_id"] == "first"
    assert len(db.unsent(8)) == 1


def test_sql_import_is_explicit_and_never_falls_back_after_binding(db, store, enqueue):
    db.mongo = None
    enqueue()
    original = db.claim("legacy", 30)
    with closing(SessionStore(db, original).open()) as log:
        _answer(log, "existing")
        before = log.replay()
    db.release(original)
    db.mongo = store
    assert db.claim("wrong", 30) is None
    assert db.migration_backlog()["blocked"] == 1
    db.import_sql = True
    lease = db.claim("copy", 30)
    with closing(SessionStore(db, lease).open()) as cold:
        assert cold.replay() == before and cold.has_committed_input("existing")
    assert db.input_committed(lease, "existing")
    db.release(lease)
    db.mongo = None
    assert db.claim("legacy", 30) is None
    db.mongo = store
    store._heads.delete_one({"_id": lease.key})
    with pytest.raises(OSError, match="missing log"):
        db.claim("lost", 30)


@pytest.mark.asyncio
async def test_failover_does_not_repeat_partial_reply_under_mongo(db, scope, monkeypatch):
    await _recover(db, scope, monkeypatch)


@pytest.mark.asyncio
async def test_supplements_deduplicate_across_mongo_takeover(db, scope):
    await _duplicate(db, scope)


@pytest.mark.asyncio
async def test_device_receipt_restored_without_second_notification(db, enqueue, monkeypatch):
    await _consume(db, enqueue, monkeypatch, takeover=True)


def test_background_trigger_can_resume_after_later_chat_under_mongo(db, scope):
    _resume(db, scope, "exception")


@pytest.mark.parametrize("committed", [False, True])
def test_ambiguous_outcome_defers_suspension_until_reconciliation(db, enqueue, committed):
    enqueue()
    append = db.mongo.append

    def fail(*args):
        if committed and attempt == 3:
            append(*args)
        raise TimeoutError("unknown outcome")

    for attempt in range(1, 4):
        batch = db.start(db.claim("worker", 30), 1)
        with closing(SessionStore(db, batch.lease).open()) as log:
            with patch.object(db.mongo, "append", side_effect=fail), pytest.raises(SessionLogDurabilityError):
                _answer(log, "first")
        assert not db.record_failure(batch)
        db.release(batch.lease)
    fresh = db.claim("worker", 30)
    retry = db.start(fresh, 1)
    if committed:
        assert retry.attempt == 4 and db.input_committed(fresh, "first")
    else:
        assert retry is None
        with db.tx() as tx:
            assert tx.one("SELECT state FROM agent_runs")["state"] == "suspended"
        db.release(fresh)
        assert db.claim("loop", 30) is None


@pytest.mark.skipif(not os.getenv("BOX_CLOUD_BENCH"), reason="opt-in SQL amplification benchmark")
def test_pg_statements_are_independent_of_mongo_flush_count(tmp_path, store, scope):
    from test_infrastructure import _measure

    pg = pytest.importorskip("pgserver").get_server(tmp_path / "pgdata")
    count = int(os.environ["BOX_CLOUD_BENCH"])
    try:
        for name, backend in (("sql", None), ("mongo", store)):
            with closing(Database(pg.get_uri(), mongo=backend)) as db:
                statements = []
                for flushes in (2, 16):
                    session = replace(scope, session_id=f"{name}-{flushes}")
                    rows, begin, end, _ = _measure(db, session, count, 8, flushes=flushes)
                    queries, = {row["queries"] for row in rows}
                    mutations, = {row["mutations"] for row in rows}
                    statements.append((queries, mutations))
                    p95 = sorted(row["total"] for row in rows)[int(count * .95)]
                    print(f"{name} flushes={flushes} samples={count} SQL/run={queries} "
                          f"mutations/run={mutations} runs/s={count / (end - begin):.1f} p95={p95:.1f}ms")
                if backend is None:
                    assert statements[1][1] > statements[0][1]
                else:
                    assert statements[1] == statements[0]
    finally:
        pg.cleanup()
