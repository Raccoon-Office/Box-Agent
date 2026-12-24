"""Connection-fenced ACP ingress and tenant capacity."""

from dataclasses import replace

import pytest

from box_agent.cloud.database import LostLease
from box_agent.cloud.exchange import DuplicateTurn, admit


def message(scope, n):
    return dict(schemaVersion=1, scope=scope.wire(), eventId=f"e{n}", type="user.message",
                payload={"text": str(n)}, acp={"id": n, "turnId": f"T{n}"})


def test_connection_input_order_survives_reconnect_and_retry(db, scope):
    assert db.bind(scope.user_id, "ws-1")
    first, next_, last = [message(scope, n) for n in (9, 5, 2)]
    assert admit(db, scope, [("", first), ("", next_)], binding="ws-1") == ("", True)
    db.unbind(scope.user_id, "ws-1")
    assert db.bind(scope.user_id, "ws-2")
    with pytest.raises(DuplicateTurn):
        admit(db, scope, [("", first)], binding="ws-2")
    assert admit(db, scope, [("0", last)], binding="ws-2") == ("", True)
    with db.tx() as tx:
        assert tx.one("SELECT inputs FROM agent_sessions WHERE sid=?", scope.key)["inputs"] == 3
        events = tx.execute("SELECT eid FROM agent_inbox WHERE sid=? ORDER BY position", scope.key)
        assert [row["eid"] for row in events] == ["e9", "e5", "e2"]
    lease = db.reserve("worker", 30, sid=scope.key, binding="ws-2")
    assert db.start(lease, 1).events == [first]
    assert db.release(lease)


def test_failed_admission_rolls_back_sequence_and_input_as_one_unit(db, scope):
    assert db.bind(scope.user_id, "ws")
    event = message(scope, 1)
    with pytest.raises(ValueError, match="scope"):
        admit(db, scope, [("", event), ("", message(replace(scope, user_id="peer"), 2))], binding="ws")
    with db.tx() as tx:
        assert not tx.one("SELECT 1 FROM agent_sessions")
        assert not tx.one("SELECT 1 FROM agent_inbox")
    with pytest.raises(LostLease):
        admit(db, scope, [("", event)], binding="expired")
    assert admit(db, scope, [("", event)], binding="ws") == ("", True)
    with db.tx() as tx:
        assert tx.one("SELECT inputs FROM agent_sessions")["inputs"] == 1


def test_tenant_cap_preserves_other_chat_and_control_capacity(db, scope):
    peer = replace(scope, tenant_id="other")
    db.accept(scope, [("1", message(scope, 1))])
    db.accept(peer, [("2", message(peer, 2))])
    saturated = (scope.tenant_id,)
    assert db.reserve("free", 30, saturated=saturated, sid=peer.key).scope == peer
    assert db.reserve("full", 30, saturated=saturated, sid=scope.key) is None
    stop = dict(message(scope, 3), type="run.cancel", payload={"runId": "r"})
    db.accept(scope, [("3", stop)])
    assert db.reserve("control", 30, saturated=saturated, sid=scope.key).scope == scope


def test_waiting_approval_cannot_lend_the_control_slot_to_earlier_chat(db, scope, enqueue):
    enqueue()
    enqueue("acp.decision", operationId="approve", reply={})
    full = (scope.tenant_id,)
    lease = db.reserve("reply", 30, saturated=full, sid=scope.key)
    batch = db.start(lease, 4)
    assert [event["type"] for event in batch.events] == ["acp.decision"]
    db.finish(batch, "status", {}, silent=True)
    db.release(lease)
    with db.tx() as tx:
        tx.execute("INSERT INTO agent_operations (sid,operation,rid,method,request,cancel_requested,check_at) "
                   "VALUES (?,?,?,?,?,1,?)", scope.key, "op", batch.run_id, "session.start", "{}", tx.now()+3600)
    assert db.reserve("ordinary", 30, saturated=full, sid=scope.key) is None
    assert db.start(db.claim("ordinary", 30), 4).events[0]["type"] == "user.message"
