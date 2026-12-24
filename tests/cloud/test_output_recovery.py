"""Durable delivery is scoped to the current connection and ordered within a session."""

import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest

from box_agent.cloud.database import Database
from box_agent.cloud.exchange import admit
from test_ingress import message


def replies(db, scope, binding, ids=(1, 2, 3)):
    events = [("", dict(message(scope, i), type="acp.reply",
                        payload={"packet": {"jsonrpc": "2.0", "id": i, "result": {}}})) for i in ids]
    assert admit(db, scope, events, binding=binding) == ("", False)
    return db.pending_outputs(scope.key, binding)


def test_reconnect_resends_only_unsent_business_outputs_in_order(db, scope):
    sid, uid = scope.key, scope.user_id
    assert db.bind(uid, "first")
    first, second, third = replies(db, scope, "first")
    assert db.pending_outputs(sid, "first", limit=2) == [first, second]
    assert not db.confirm_output(sid, "first", 2, second["eventId"])
    assert not db.confirm_output(sid, "first", 1, "wrong")
    assert db.confirm_output(sid, "first", 1, first["eventId"])
    assert db.confirm_output(sid, "first", 1, first["eventId"])
    db.unbind(uid, "first")
    assert db.recovery_scopes(unbound_only=True) == [scope]
    assert db.bind(uid, "second")
    assert not db.confirm_output(sid, "first", 2, second["eventId"])
    assert not db.pending_outputs(sid, "first")
    assert db.user_scopes(uid, "second") == [scope]
    assert db.pending_outputs(sid, "second") == [second, third]
    assert db.confirm_output(sid, "second", 2, second["eventId"])
    assert db.confirm_output(sid, "second", 3, third["eventId"])
    assert not db.user_scopes(uid, "second")
    assert not db.recovery_scopes()


def test_expired_or_other_user_connection_cannot_see_or_retire_output(db, scope):
    assert db.bind(scope.user_id, "ws")
    event, = replies(db, scope, "ws", (1,))
    peer = replace(scope, user_id="other")
    assert db.bind(peer.user_id, "peer")
    with db.tx() as tx:
        tx.execute("UPDATE agent_bindings SET expires=0 WHERE user_id=?", scope.user_id)
    for binding in ("ws", "peer"):
        assert not db.pending_outputs(scope.key, binding)
        assert not db.confirm_output(scope.key, binding, 1, event["eventId"])
    assert db.bind(scope.user_id, "new")
    assert db.pending_outputs(scope.key, "new") == [event]


def test_upgrade_keeps_unsent_history_and_legacy_streams_ambiguous(tmp_path, scope):
    path = str(tmp_path / "upgrade.db")
    with closing(Database(path)) as db:
        assert db.bind(scope.user_id, "ws")
        expected = replies(db, scope, "ws")
        admit(db, scope, [("", message(scope, 4))], binding="ws")
        first = db.start(db.reserve("old", 30, sid=scope.key, binding="ws"), 1)
        db.release(first.lease)
        db.unbind(scope.user_id, "ws")
    with closing(sqlite3.connect(path)) as old, old:
        old.execute("ALTER TABLE agent_runs DROP COLUMN stream_started")
        old.execute("ALTER TABLE agent_sessions DROP COLUMN binding")
        old.execute("ALTER TABLE agent_sessions DROP COLUMN inputs")
        old.execute("CREATE TABLE agent_output_progress (confirmed INTEGER, published INTEGER)")
        old.execute("CREATE TABLE agent_output_queue (sid TEXT PRIMARY KEY)")
        old.execute("CREATE TRIGGER agent_output_enqueued AFTER INSERT ON agent_outbox "
                    "BEGIN INSERT INTO agent_output_queue VALUES (NEW.sid); END")
        old.execute("INSERT INTO agent_output_progress VALUES (1,2)")
    with pytest.raises(RuntimeError, match="drain outstanding"):
        Database(path)
    with closing(sqlite3.connect(path)) as old, old:
        old.execute("UPDATE agent_output_progress SET confirmed=published")
    with closing(Database(path)) as db:
        assert db.bind(scope.user_id, "current")
        assert db.pending_outputs(scope.key, "current") == expected
        again = db.start(db.reserve("new", 30, sid=scope.key, binding="current"), 1)
        assert again.run_id == first.run_id and db.stream_state(again) == "unknown"
        with db.tx() as tx:
            assert not tx.one("SELECT 1 FROM sqlite_master WHERE name IN "
                              "('agent_output_progress','agent_output_queue','agent_output_enqueued')")
