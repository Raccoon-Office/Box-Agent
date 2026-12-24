"""Cross-instance connection ownership, scope recovery and execution fencing."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from threading import Barrier

import pytest

from box_agent.cloud.contracts import encode
from box_agent.cloud.database import Database, LostLease
from box_agent.cloud.exchange import admit
from box_agent.cloud.rpc import CloudACPConnection
from test_control_wakeup import request
from test_ingress import message


@pytest.mark.parametrize("postgres", [False, True])
def test_only_one_process_can_bind_a_user_and_stale_teardown_cannot_revoke_successor(tmp_path, scope, postgres):
    pg = pytest.importorskip("pgserver").get_server(tmp_path / "owner") if postgres else None
    dsn = pg.get_uri() if pg else str(tmp_path / "owner.db")
    uid = scope.user_id
    barrier = Barrier(2)

    def try_bind(db, key):
        barrier.wait(timeout=10)
        return db.bind(uid, key)

    try:
        with closing(Database(dsn)) as first, closing(Database(dsn)) as second, ThreadPoolExecutor(2) as pool:
            results = [pool.submit(try_bind, db, token) for db, token in ((first, "a"), (second, "b"))]
            won = [f.result(timeout=10) for f in results]
            assert won.count(True) == 1
            token = "a" if won[0] else "b"
            assert first.refresh_binding(uid, token)
            assert not second.refresh_binding(uid, "wrong")
            with second.tx() as tx:
                tx.execute("UPDATE agent_bindings SET expires=0 WHERE user_id=?", uid)
            assert not first.refresh_binding(uid, token)
            assert second.bind(uid, "replacement")
            first.unbind(uid, token)
            assert second.refresh_binding(uid, "replacement")
            assert not first.bind(uid, "duplicate")
            admit(second, scope, [("", message(scope, 1))], binding="replacement")
            lease = second.reserve("worker", 30, sid=scope.key, binding="replacement")
            batch = second.start(lease, 1)
            second.mark_stream_started(batch)
            assert second.stream_state(batch) == "started"
            second.finish(batch, "completed", {"text": "yes"})
            assert not second.release(lease)
            assert first.user_scopes(uid, "replacement") == [scope]
            for event in first.pending_outputs(scope.key, "replacement"):
                assert second.confirm_output(scope.key, "replacement", event["sequence"], event["eventId"])
            assert not second.recovery_scopes()
    finally:
        if pg:
            pg.cleanup()


def test_idle_runner_is_rolled_back_before_blocking_gateway_renewal(tmp_path, scope):
    pg = pytest.importorskip("pgserver").get_server(tmp_path / "paused")
    try:
        import psycopg

        with closing(Database(pg.get_uri())) as runner, closing(Database(pg.get_uri())) as gateway:
            uid = scope.user_id
            assert gateway.bind(uid, "ws")
            admit(gateway, scope, [("", message(scope, 1))], binding="ws")
            lease = runner.reserve("runner", 30, sid=scope.key, binding="ws")
            renewed = False
            # Some libpq versions expose SQLSTATE 25P03, others report a closed socket.
            with pytest.raises((psycopg.errors.IdleInTransactionSessionTimeout, psycopg.OperationalError)) as error:
                with runner.owned(lease) as tx:
                    tx.execute("UPDATE agent_sessions SET owner='uncommitted' WHERE sid=?", scope.key)
                    # Simulate SIGSTOP with the runner idle inside its transaction.
                    renewed = gateway.refresh_binding(uid, "ws")
                    tx.execute("SELECT 1")
            assert renewed and error.value.sqlstate in (None, "25P03")
            gateway.check(lease)
            assert gateway.refresh_binding(uid, "ws")
    finally:
        pg.cleanup()


def test_connection_can_drive_multiple_scopes_but_only_for_its_user(db, scope):
    peer = replace(scope, session_id="other")
    foreign = replace(scope, user_id="other")
    assert db.bind(scope.user_id, "ws")
    for target in (scope, peer):
        admit(db, target, [("", message(target, 1))], binding="ws")
    with pytest.raises(LostLease):
        admit(db, foreign, [("", message(foreign, 2))], binding="ws")
    assert db.bind(foreign.user_id, "peer")
    admit(db, foreign, [("", message(foreign, 1))], binding="peer")
    assert set(db.user_scopes(scope.user_id, "ws")) == {scope, peer}
    assert db.reserve("stale", 30, sid=scope.key, binding="peer") is None
    assert db.reserve("local", 30, sid=scope.key) is None
    assert db.reserve("owner", 30, sid=scope.key, binding="ws").scope == scope
    assert db.reserve("other", 30, sid=peer.key, binding="ws").scope == peer
    assert db.reserve("foreign", 30, sid=foreign.key, binding="ws") is None


def test_lost_connection_cannot_dispatch_renew_or_commit_during_old_session_lease(db, scope):
    assert db.bind(scope.user_id, "old")
    admit(db, scope, [("", message(scope, 1))], binding="old")
    lease = db.reserve("runner", 30, sid=scope.key, binding="old")
    batch = db.start(lease, 1)
    assert db.dispatch_remaining(scope, batch.run_id, lease.epoch, "op") > 0
    db.unbind(scope.user_id, "old")
    assert db.bind(scope.user_id, "new")
    assert not db.dispatch_remaining(scope, batch.run_id, lease.epoch, "op")
    assert db.reserve("new-runner", 30, sid=scope.key, binding="new") is None
    for operation in (lambda: db.check(lease), lambda: db.renew(lease, 30),
                      lambda: db.emit(batch, "text", {"delta": "stale"}),
                      lambda: db.finish(batch, "completed", {"text": "stale"}),
                      lambda: db.mark_stream_started(batch),
                      lambda: db.user_scopes(scope.user_id, "old")):
        with pytest.raises(LostLease):
            operation()
    assert not db.pending_outputs(scope.key, "new")
    with db.tx() as tx:
        tx.execute("UPDATE agent_sessions SET expires=0")
    fresh = db.reserve("new-runner", 30, sid=scope.key, binding="new")
    assert fresh.epoch > lease.epoch
    assert db.start(fresh, 1).run_id == batch.run_id


def test_recovery_pagination_only_lists_due_work_and_unsent_outputs(db, scope, enqueue):
    scopes = [replace(scope, user_id=f"user-{i}") for i in range(7)]
    for target in scopes:
        enqueue(target=target)
    assert db.bind(scopes[0].user_id, "live")
    with db.tx() as tx:
        tx.execute("UPDATE agent_sessions SET ready=? WHERE sid=?", tx.now()+1000, scopes[1].key)
    busy = db.reserve("busy", 60, sid=scopes[2].key)
    finished = db.reserve("done", 60, sid=scopes[3].key)
    db.finish(db.start(finished, 1), "completed", {})
    assert not db.release(finished)
    expected = sorted([t for t in scopes if t not in (scopes[1], busy.scope)], key=lambda s: s.key)
    page = db.recovery_scopes(2)
    assert page + db.recovery_scopes(after=page[-1].key) == expected
    assert db.recovery_scopes(unbound_only=True) == [t for t in expected if t != scopes[0]]
    assert db.recovery_scopes() == expected
    assert not db.recovery_scopes(local_sids=())
    local = [f"000000-{i}" for i in range(512)] + [s.key for s in expected[1:]]
    assert db.recovery_scopes(local_sids=tuple(local), limit=2) == expected[1:3]
    assert db.recovery_scopes(local_sids=tuple(local), after=expected[2].key) == expected[3:]


def test_disconnected_writer_can_give_up_its_own_grant_but_not_its_successor(db, scope):
    assert db.bind(scope.user_id, "old")
    admit(db, scope, [("", message(scope, 1))], binding="old")
    first = db.reserve("runner", 30, sid=scope.key, binding="old")
    db.unbind(scope.user_id, "old")
    assert db.bind(scope.user_id, "next")
    assert not db.release(first)
    new = db.reserve("runner", 30, sid=scope.key, binding="next")
    assert new.epoch > first.epoch
    db.abandon_reservation(first)
    db.check(new)


def test_binding_cleanup_is_bounded_and_leaves_live_owner_untouched(db):
    for n in range(3):
        assert db.bind(f"user{n}", f"token{n}")
    with db.tx() as tx:
        tx.execute("UPDATE agent_bindings SET expires=0 WHERE user_id != 'user0'")
    assert db.collect_bindings(1) == 1
    assert db.collect_bindings() == 1
    assert not db.collect_bindings()
    assert db.refresh_binding("user0", "token0")


def test_execution_renewal_uses_current_connection_deadline(db, scope):
    assert db.bind(scope.user_id, "ws", 10)
    admit(db, scope, [("", message(scope, 1))], binding="ws")
    lease = db.reserve("runner", 30, sid=scope.key, binding="ws")
    short = db.renew(lease, 30)
    assert db.refresh_binding(scope.user_id, "ws", 30)
    extended = db.renew(lease, 30)
    assert extended - short > 15


def test_another_scope_can_request_routing_without_replacing_the_active_connection(db, scope, enqueue):
    due = replace(scope, session_id="waiting")
    report = replace(scope, session_id="report")
    enqueue(target=scope)
    enqueue(target=due)
    reply = dict(message(report, 1), type="acp.reply", payload={"packet": {"jsonrpc": "2.0", "id": 1, "result": {}}})
    admit(db, report, [("", reply)])
    assert db.bind(scope.user_id, "current", sid=scope.key)
    expected = sorted((due, report), key=lambda item: item.key)
    assert db.recovery_scopes(unbound_only=True) == expected
    assert db.recovery_scopes(1, after=expected[0].key, unbound_only=True) == [expected[1]]
    assert not db.bind(scope.user_id, "attempt", sid=due.key)
    assert db.refresh_binding(scope.user_id, "current")
    assert db.recovery_scopes(local_sids=(scope.key,)) == [scope]
    with db.tx() as tx:
        tx.execute("UPDATE agent_bindings SET expires=0")
    assert db.bind(scope.user_id, "replacement", sid=report.key)
    assert set(db.recovery_scopes(unbound_only=True)) == {scope, due}


def test_upgrade_keeps_unscoped_bindings_until_reconnection(tmp_path, scope):
    path = str(tmp_path / "old-bindings.db")
    with closing(Database(path)) as db:
        assert db.bind(scope.user_id, "legacy")
        admit(db, scope, [("", message(scope, 1))], binding="legacy")
        with db.tx() as tx:
            tx.execute("ALTER TABLE agent_bindings DROP COLUMN sid")
    with closing(Database(path)) as db:
        assert db.refresh_binding(scope.user_id, "legacy")
        assert not db.recovery_scopes(unbound_only=True)
        db.unbind(scope.user_id, "legacy")
        assert db.bind(scope.user_id, "next", sid=replace(scope, session_id="new").key)
        assert db.recovery_scopes(unbound_only=True) == [scope]


@pytest.mark.parametrize("crashed", [False, True])
def test_socket_replacement_retires_ordinary_prompts_but_preserves_background_work(db, scope, crashed):
    sid, uid = scope.key, scope.user_id
    assert db.bind(uid, "old", sid=sid)
    assert not db.open_socket(scope, "old")
    admit(db, scope, [("", message(scope, 1))], binding="old")
    lease = db.reserve("runner", 30, sid=sid, binding="old")
    batch = db.start(lease, 1)
    db.mark_stream_started(batch)
    timer = dict(message(scope, 3), type="timer.triggered", acp={"background": True},
                 payload={"scheduleId": "clock", "scheduledAt": "2026-12-23T09:00:00Z"})
    control = dict(message(scope, 4), type="acp.control", acp={"method": "session/cancel"}, payload={"turnId": "T1"})
    admit(db, scope, [("", message(scope, 2)), ("", timer), ("", control)], binding="old")
    if crashed:
        with db.tx() as tx:
            tx.execute("UPDATE agent_bindings SET expires=0")
    else:
        db.close_socket(scope, "old")
    assert db.bind(uid, "next", sid=sid)
    db.open_socket(scope, "next")
    with pytest.raises(LostLease):
        db.finish(batch, "completed", {"text": "late"})
    assert not db.reserve("premature", 30, sid=sid, binding="next")
    db.release(lease)
    admit(db, scope, [("", message(scope, 5))], binding="next")
    db.close_socket(scope, "old")
    with db.tx() as tx:
        assert tx.one("SELECT state FROM agent_runs WHERE rid=?", batch.run_id)["state"] == "interrupted"
        rows = tx.execute("SELECT kind FROM agent_inbox WHERE state!='done' ORDER BY position")
        assert [r["kind"] for r in rows] == ["timer.triggered", "user.message"]
    fresh = db.reserve("fresh", 30, sid=sid, binding="next")
    assert db.start(fresh, 1).events[0]["type"] == "timer.triggered"


@pytest.mark.parametrize("written", [False, True])
def test_only_live_deferred_approval_survives_disconnect(db, scope, written):
    _check_deferred_approval(db, scope, written)


def test_postgres_reconnect_recovers_only_the_current_approval(tmp_path, scope):
    pg = pytest.importorskip("pgserver").get_server(tmp_path / "approvals")
    try:
        with closing(Database(pg.get_uri())) as db:
            _check_deferred_approval(db, scope, True)
    finally:
        pg.cleanup()


def _check_deferred_approval(db, scope, written):
    sid, uid = scope.key, scope.user_id
    assert db.bind(uid, "old", sid=sid)
    admit(db, scope, [("", message(scope, 1))], binding="old")
    lease = db.reserve("runner", 30, sid=sid, binding="old")
    batch = db.start(lease, 1)
    rpc = CloudACPConnection(db, batch)
    expires = datetime.now(timezone.utc) + timedelta(minutes=5)
    approval = dict(approvalRequestId="approval", expiresAt=expires.isoformat(), title="Send",
                    options=[dict(optionId="allow", kind="allow_once", name="Allow")])
    with db.owned(lease) as tx:
        rpc.prepare(tx, request(batch, "old-rpc"))
        for case in ("live", "replaced", "stopped", "completed", "expired", "answered"):
            child = dict(operationId=case, deviceId="d1")
            original = dict(approval, approvalRequestId=case)
            rpc.defer_approval(tx, child, original, int(expires.timestamp() * 1000))
            current = approval if case == "replaced" else original
            status = "completed" if case == "completed" else "waiting_approval"
            body = dict(child, status=status, progress=dict(approval=current))
            tx.execute("INSERT INTO agent_delegations(sid,operation,rid,body,updated,stopped) VALUES (?,?,?,?,?,?)",
                       sid, case, batch.run_id, encode(body), tx.now(), int(case == "stopped"))
        calls = tx.execute("SELECT rpc,operation FROM agent_acp_calls WHERE binding IS NOT NULL")
        operations = {row["rpc"]: row["operation"] for row in calls}
    outputs = db.pending_outputs(sid, "old")
    original = outputs[1]
    request_id = original["packet"]["id"]
    assert not db.rpc_authority(scope, request_id, operations[request_id])
    if written:
        for item in outputs:
            assert db.confirm_output(sid, "old", item["sequence"], item["eventId"])
    with db.owned(lease) as tx:
        tx.execute("UPDATE agent_acp_calls SET deadline=0 WHERE rpc=?", outputs[-2]["packet"]["id"])
        tx.execute("UPDATE agent_acp_calls SET reply='{}' WHERE rpc=?", outputs[-1]["packet"]["id"])
    # The two directions may use the same JSON-RPC identifier.
    reply = dict(message(scope, 2), type="acp.reply", payload={"packet": {
        "jsonrpc": "2.0", "id": request_id, "result": {}}})
    admit(db, scope, [("", reply)], binding="old")
    db.finish(batch, "completed", {"text": "old answer"})
    db.release(lease)
    if written:
        with db.tx() as tx:
            tx.execute("UPDATE agent_bindings SET expires=0 WHERE binding='old'")
    else:
        db.close_socket(scope, "old")
    assert db.bind(uid, "next", sid=sid)
    assert db.open_socket(scope, "next")
    permission, = db.pending_outputs(sid, "next")
    assert permission["packet"]["method"] == "session/request_permission"
    assert permission == original
    assert db.confirm_output(sid, "next", permission["sequence"], permission["eventId"])
    assert not db.pending_outputs(sid, "next")
    with db.tx() as tx:
        tx.execute("UPDATE agent_acp_calls SET reply='{}' WHERE rpc=?", request_id)
    db.close_socket(scope, "next")
    assert db.bind(uid, "last", sid=sid)
    assert not db.open_socket(scope, "last")
    assert not db.pending_outputs(sid, "last")


def test_dispatch_proof_requires_original_unanswered_rpc_scope_and_epoch(db, batch):
    lease = batch.lease
    scope = lease.scope
    with db.owned(lease) as tx:
        rpc = CloudACPConnection(db, batch)
        for op in ("probe", "expired"):
            rpc.prepare(tx, request(batch, op))
        ids = {r["operation"]: r["rpc"] for r in tx.execute("SELECT operation,rpc FROM agent_acp_calls")}
        tx.execute("UPDATE agent_acp_calls SET deadline=0 WHERE operation='expired'")
    assert db.rpc_authority(scope, ids["probe"], "probe")
    assert not db.rpc_authority(replace(scope, workspace_id="other"), ids["probe"], "probe")
    assert not db.rpc_authority(scope, ids["probe"], "other")
    assert not db.rpc_authority(scope, ids["expired"], "expired")
    with db.owned(lease) as tx:
        tx.execute("UPDATE agent_acp_calls SET epoch=epoch-1")
    assert not db.rpc_authority(scope, ids["probe"], "probe")
    with db.owned(lease) as tx:
        tx.execute("UPDATE agent_acp_calls SET epoch=?,reply='{}'", lease.epoch)
    assert not db.rpc_authority(scope, ids["probe"], "probe")


def test_same_user_other_session_cannot_clean_up_or_consume_a_bound_session(db, scope):
    other = replace(scope, session_id="another")
    admit(db, scope, [("", message(scope, 1))])
    assert db.bind(scope.user_id, "other", sid=other.key)
    with pytest.raises(LostLease):
        db.open_socket(scope, "other")
    db.close_socket(scope, "other")
    assert db.refresh_binding(scope.user_id, "other")
    assert not db.reserve("worker", 30, sid=scope.key, binding="other")
    db.close_socket(other, "other")
    assert db.recovery_scopes() == [scope]


def test_stale_socket_cannot_dispatch_an_unsettled_device_write(db, scope):
    from box_agent.cloud.delegation import DelegationStore

    sid = scope.key
    assert db.bind(scope.user_id, "socket", sid=sid)
    admit(db, scope, [("", message(scope, 1))], binding="socket")
    lease = db.reserve("worker", 30, sid=sid, binding="socket")
    batch = db.start(lease, 1)
    args = {"deviceId": "pc", "instruction": "inspect"}
    packet = dict(request(batch, "start"), operation="session.start", args=args)
    store = DelegationStore(db)
    store.reserve(batch, "start", "session.start", args, CloudACPConnection(db, batch).prepare, packet)
    call, = db.pending_outputs(sid, "socket")
    rpc = call["packet"]["id"]
    assert db.rpc_authority(scope, rpc, "start")
    db.close_socket(scope, "socket")
    assert not db.rpc_authority(scope, rpc, "start")
    assert db.bind(scope.user_id, "new", sid=sid)
    db.open_socket(scope, "new")
    assert not db.pending_outputs(sid, "new")
    assert not db.confirm_output(sid, "new", call["sequence"], call["eventId"])
    with db.tx() as tx:
        op = tx.one("SELECT result,check_at FROM agent_operations WHERE operation='start'")
        assert op["result"] is None and op["check_at"] is not None
        assert tx.one("SELECT ready FROM agent_sessions WHERE sid=?", sid)["ready"] == op["check_at"]


def test_repeated_socket_failure_finishes_all_prompt_ids_without_reissuing_side_effects(db, scope):
    from box_agent.cloud.delegation import DelegationStore

    sid = scope.key
    assert db.bind(scope.user_id, "ws", sid=sid)
    admit(db, scope, [("", message(scope, i)) for i in (1, 2, 3)], binding="ws")
    lease = db.reserve("worker", 30, sid=sid, binding="ws")
    batch = db.start(lease, 2)
    store = DelegationStore(db)
    args = {"deviceId": "pc", "instruction": "inspect"}
    store.reserve(batch, "start", "session.start", args)
    for index in range(3):
        assert db.record_failure(batch) is (index == 2)
    failures = [row["packet"] for row in db.pending_outputs(sid, "ws")]
    assert [(p["id"], p["error"]["code"]) for p in failures] == [(1, -32603), (2, -32603)]
    assert db.release(lease)
    fresh = db.reserve("runner", 30, sid=sid, binding="ws")
    next_turn = db.start(fresh, 1)
    assert next_turn.events[0]["acp"]["turnId"] == "T3"
    assert store.reserve(next_turn, "another", "session.start", args) == ("start", False, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["queued", "active", "device", "dispatched", "mongo", "mongo_committed"])
async def test_disconnect_reopens_only_provably_unconsumed_answers(db, scope, case, monkeypatch):
    from types import SimpleNamespace

    from test_acp_exchange import send
    from test_ask_user import answer, ask, cards
    from test_runtime import Model
    from test_worker import setup

    sid = scope.key
    model = Model()
    model.responses = [ask()]
    worker = setup(db, model)
    try:
        send(db, scope, 1)
        assert await worker.once()
        card, = cards(db)
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await worker.application.api.close()
    assert db.bind(scope.user_id, "first", sid=sid)
    answer(db, scope, 2, card, selectedOptionId="pdf")
    lease = db.reserve("worker", 30, sid=sid, binding="first")
    if case != "queued":
        batch = db.start(lease, 1)
        eid = batch.events[0]["eventId"]
        if case in ("device", "dispatched"):
            with db.owned(lease) as tx:
                from box_agent.cloud.contracts import encode

                event = batch.events[0]
                event["payload"]["deviceInput"] = {"operationId": "child"}
                tx.execute("UPDATE agent_inbox SET body=? WHERE eid=?", encode(event), eid)
                if case == "dispatched":
                    tx.execute("INSERT INTO agent_operations(sid,operation,rid,method,request) VALUES(?,?,?,?,?)",
                               sid, "answer", batch.run_id, "input.respond", "{}")
        elif case.startswith("mongo"):
            with db.owned(lease) as tx:
                tx.execute("INSERT INTO agent_mongo_sessions(sid,generation) VALUES(?,1)", sid)
                size = tx.one("SELECT log_size FROM agent_sessions WHERE sid=?", sid)["log_size"]
    db.close_socket(scope, "first")
    db.release(lease)
    if case.startswith("mongo"):
        with db.tx() as tx:
            assert tx.one("SELECT answer FROM agent_questions WHERE sid=?", sid)["answer"] == eid
            if case == "mongo_committed":
                tx.execute("INSERT INTO agent_input_receipts(sid,input_id) VALUES(?,?)", sid, eid)
        mongo = SimpleNamespace(claim=lambda *args, **kwargs: (1, size), release=lambda lease: None)
        monkeypatch.setattr(db, "mongo", mongo)
        assert db.bind(scope.user_id, "new", sid=sid)
        assert db.open_socket(scope, "new")
        fresh = db.reserve("runner", 30, sid=sid, binding="new")
        db.bind_log(fresh, 30)
        assert db.start(fresh, 8) is None
        db.release(fresh)
    answer(db, scope, 3, card, selectedOptionId="doc")
    with db.tx() as tx:
        state = tx.one("SELECT state FROM agent_inbox WHERE sid=? AND turn_id='T3'", sid)["state"]
        assert state == ("done" if case in ("dispatched", "mongo_committed") else "pending")
