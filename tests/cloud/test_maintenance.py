"""Exercise the SQL maintenance scheduler without starting a MongoDB server."""
from contextlib import closing
from dataclasses import replace
from time import monotonic
from unittest.mock import Mock

import pytest

from box_agent.cloud.contracts import Lease, encode
from cloud_db import LocalDatabase as Database
from box_agent.cloud.log_binding import LogWriter, maintain_one
from box_agent.session_log import SessionLogIncompatible


@pytest.fixture
def db():
    with closing(Database(":memory:", mongo=Mock(), compact_interval=60, compact_min_events=1,
                          compact_mode="apply", collect_retired=True)) as host:
        yield host


def _idle(db, scope, size=1, generation=1):
    db.mongo.claim.return_value = generation, size
    writer = LogWriter(db.mongo, Lease(scope, "writer", 1), generation, size, size - 1, db.compact_min_events)
    with db.tx() as tx:
        tx.execute("INSERT INTO agent_sessions(sid,scope,created) VALUES(?,?,0)", scope.key, encode(scope.wire()))
        tx.execute("INSERT INTO agent_mongo_sessions(sid,generation,verify_size) VALUES(?,?,?)",
                   scope.key, generation, size if generation > 1 else None)
        writer.settle(tx)


def _page(lease, generation, start, end):
    return [dict(seq=i, type="session/end-seed", time=0, data={}) for i in range(start, end)]


@pytest.mark.parametrize("generation", [1, 2])
def test_long_scan_yields_to_new_prompt_between_pages(db, scope, enqueue, generation):
    _idle(db, scope, 4096, generation)

    def interrupt(*args):
        enqueue(eid="urgent")
        return _page(*args)

    db.mongo.read.side_effect = interrupt
    assert maintain_one(db, "gc", 30) == "deferred"
    assert db.mongo.read.call_count == 1 and db.mongo.read.call_args.args[-1] < 4096
    db.mongo.replace.assert_not_called()
    db.mongo.collect.assert_not_called()
    assert db.start(db.claim("serving", 30), 1).events[0]["eventId"] == "urgent"


def test_prompt_arriving_mid_scan_is_picked_up_on_next_poll(db, scope, enqueue, monkeypatch):
    _idle(db, scope, 8192)
    clock = Mock()
    clock.monotonic.return_value = monotonic()
    monkeypatch.setattr("box_agent.cloud.log_binding.time", clock)

    def interrupt(lease, generation, start, end):
        if start == 128:
            enqueue(eid="urgent")
            clock.monotonic.return_value += 0.06
        return _page(lease, generation, start, end)

    db.mongo.read.side_effect = interrupt
    assert maintain_one(db, "gc", 30) == "deferred"
    assert db.mongo.read.call_count == 2
    assert db.start(db.claim("serving", 30), 1).events[0]["eventId"] == "urgent"


def test_existing_due_session_precedes_new_candidates(db, scope):
    _idle(db, scope)
    with db.tx() as tx:
        tx.execute("UPDATE agent_mongo_sessions SET compact_after=1")
    for i in range(10):
        _idle(db, replace(scope, session_id=f"new-{i}"))
    db.mongo.read.side_effect = _page
    assert maintain_one(db, "gc", 30) == "unchanged"
    assert db.mongo.claim.call_args.args[0].scope == scope


def test_long_idle_scan_renews_before_lease_runs_out(db, scope):
    _idle(db, scope, 512)

    def slow_page(*args):
        if args[2] == 0:
            with db.tx() as tx:
                tx.execute("UPDATE agent_sessions SET expires=? WHERE sid=?", tx.now() + 10, scope.key)
        return _page(*args)

    db.mongo.read.side_effect = slow_page
    assert maintain_one(db, "gc", 30) == "unchanged"
    db.mongo.renew.assert_called_once()


@pytest.mark.parametrize(("age", "unresolved", "expected"), [
    (5, False, "deferred"), (120, True, "deferred"), (120, False, "unchanged"),
])
def test_expired_transient_read_cannot_pin_idle_log_but_unknown_write_can(db, scope, age, unresolved, expected):
    _idle(db, scope)
    with db.tx() as tx:
        tx.execute("INSERT INTO agent_acp_calls(sid,rpc,operation,signature,deadline) VALUES(?,?,?,?,?)",
                   scope.key, "rpc", "op", "signature", int((tx.now() - age) * 1000))
        if unresolved:
            tx.execute("INSERT INTO agent_operations(sid,operation,rid,method,request) VALUES(?,?,?,?,?)",
                       scope.key, "op", "rid", "session.start", "{}")
    db.mongo.read.side_effect = _page
    assert maintain_one(db, "gc", 30) == expected


def test_incompatible_log_version_cannot_authorize_deletion(db, scope):
    _idle(db, scope, generation=2)
    with db.tx() as tx:
        tx.execute("UPDATE agent_sessions SET log_version=999")
    db.mongo.read.side_effect = _page
    with pytest.raises(SessionLogIncompatible):
        maintain_one(db, "gc", 30)
    db.mongo.collect.assert_not_called()
    with db.tx() as tx:
        assert tx.one("SELECT 1 FROM agent_log_quarantine WHERE sid=?", scope.key)
        tx.execute("UPDATE agent_mongo_sessions SET compact_after=0")
    assert maintain_one(db, "other", 30) is None


def test_collection_failure_keeps_verification_required_for_new_owner(db, scope):
    _idle(db, scope, generation=2)
    db.mongo.read.side_effect = _page
    db.mongo.collect.side_effect = TimeoutError("unknown commit")
    with pytest.raises(TimeoutError):
        maintain_one(db, "gc", 30)
    with db.tx() as tx:
        assert tx.one("SELECT verify_size FROM agent_mongo_sessions")["verify_size"] == 1
        tx.execute("UPDATE agent_mongo_sessions SET compact_after=0")
    db.mongo.read.side_effect = OSError("damaged replacement")
    with pytest.raises(OSError, match="damaged replacement"):
        maintain_one(db, "other", 30)
    assert db.mongo.collect.call_count == 1


def test_recheck_log_version_before_deleting_the_last_known_good_copy(db, scope):
    _idle(db, scope, generation=2)

    def version_changed(*args):
        with db.tx() as tx:
            tx.execute("UPDATE agent_sessions SET log_version=999")
        return True

    db.mongo.collect_due.side_effect = version_changed
    with pytest.raises(SessionLogIncompatible):
        maintain_one(db, "gc", 30)
    db.mongo.collect.assert_not_called()
