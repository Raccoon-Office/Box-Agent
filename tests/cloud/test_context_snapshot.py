"""Lease-fenced, bounded device and unresolved operation facts for a single assistant turn."""
import asyncio
from contextlib import contextmanager
from dataclasses import replace

import httpx
import pytest

from box_agent.cloud.context import AssistantContextBuilder
from box_agent.cloud.contracts import encode
from box_agent.cloud.database import LostLease, Tx
from cloud_db import LocalDatabase as Database
from box_agent.cloud.delegation import DelegationStore, SessionExecutor
from tests.cloud.fake_backend import FakeBackend


def _seed(db, lease):
    sid = lease.key
    with db.owned(lease) as tx:
        for i in range(27):
            # The most recent send belongs to the oldest child. Its first turn
            # still owns the title and has an unread result.
            op = f"child-{i}"
            child = dict(deviceId="device", sessionId=f"session-{i % 26}", turnId=f"turn-{i}",
                         operationId=op, status="accepted", progress={})
            request = dict(instruction=f"task {i}", title=f"title {i}")
            tx.execute("INSERT INTO agent_operations(sid,operation,rid,method,request,result) "
                       "VALUES (?,?,?,?,?,'{}')", sid, op, "run",
                       "session.send" if i == 26 else "session.start", encode(request))
            tx.execute("INSERT INTO agent_delegations(sid,operation,rid,body,updated,version,stopped) "
                       "VALUES (?,?,?,?,?,?,?)", sid, op, "run", encode(child), i, int(i == 0), int(i == 25))
        for i in range(35):
            tx.execute("INSERT INTO agent_operations"
                       "(sid,operation,rid,method,request,result,cancel_requested,check_at) "
                       "VALUES (?,?,'run','session.start',?,?,?,?)", sid, f"unknown-{i}",
                       encode({"instruction": "not projected"}), "{}" if i == 34 else None, int(i == 34), 35 - i)


def _check_snapshot(db, lease, monkeypatch):
    store = DelegationStore(db)
    assert store.context_facts(lease) == ([], [])
    _seed(db, lease)
    transactions = []
    queries = []
    transaction, execute = db.tx, Tx.execute

    @contextmanager
    def trace(*, single=False):
        transactions.append(single)
        with transaction(single=single) as tx:
            yield tx

    def count(tx, sql, *args):
        queries.append(sql)
        return execute(tx, sql, *args)

    with monkeypatch.context() as patch:
        patch.setattr(db, "tx", trace)
        patch.setattr(Tx, "execute", count)
        children, unresolved = store.context_facts(lease)
    assert transactions == [db.pg]
    if db.pg:
        assert len(queries) == 1 and "FOR UPDATE" not in queries[0]
    assert len(children) == 24 and children == store.sessions(lease)
    assert children[0]["subject"] == "title 0" and children[0]["latestInstruction"] == "task 26"
    assert children[0]["unreported"] and children[1]["stopped"]
    assert not any("agent_outbox" in query for query in queries)
    assert len(unresolved) == 32 and unresolved == [
        {"operationId": row["operationId"], "method": row["method"]} for row in store.pending(lease)
    ]
    assert unresolved[0]["operationId"] == "unknown-34"
    assert "not projected" not in str(unresolved)
    peer = replace(lease.scope, tenant_id="other")
    event = dict(schemaVersion=1, eventId="peer", type="user.message", scope=peer.wire(), payload={"text": "hi"})
    db.accept(peer, [("0", event)])
    assert store.context_facts(db.claim(lease.worker, 60)) == ([], [])
    for invalid in (replace(lease, epoch=lease.epoch + 1), replace(lease, worker="another")):
        with pytest.raises(LostLease):
            store.context_facts(invalid)
    with db.owned(lease) as tx:
        tx.execute("UPDATE agent_sessions SET expires=0 WHERE sid=?", lease.key)
    with pytest.raises(LostLease):
        store.context_facts(lease)

    assert db.bind(lease.scope.user_id, "first")
    bound = db.reserve("worker", 60, sid=lease.key, binding="first")
    store.context_facts(bound)
    db.unbind(lease.scope.user_id, "first")
    assert db.bind(lease.scope.user_id, "second")
    with pytest.raises(LostLease):
        store.context_facts(bound)


def test_local_facts_share_one_transaction_and_preserve_order_limits_and_identity(db, batch, monkeypatch):
    _check_snapshot(db, batch.lease, monkeypatch)


def test_postgres_returns_local_context_in_one_statement(tmp_path, scope, monkeypatch):
    pg = pytest.importorskip("pgserver").get_server(tmp_path / "pgdata")
    db = Database(pg.get_uri(), pool_size=1)
    try:
        event = dict(schemaVersion=1, eventId="first", type="user.message", scope=scope.wire(), payload={"text": "hi"})
        db.accept(scope, [("0", event)])
        _check_snapshot(db, db.claim("worker", 60), monkeypatch)
    finally:
        db.close()
        pg.cleanup()


@pytest.mark.asyncio
async def test_context_keeps_memory_and_approval_checks_independent_of_local_snapshot(db, batch, monkeypatch):
    calls = []

    def reply(op):
        calls.append(op["method"])
        if op["method"] == "context.get":
            return {"approvals": [{"requestId": "confirm", "options": [{"optionId": "allow"}]}]}
        return {"enabled": True, "instructions": "authorized", "version": "v1"}

    backend = FakeBackend(db, reply)
    try:
        executor = SessionExecutor(backend, batch)
        for name in ("pending", "sessions"):
            monkeypatch.setattr(executor.store, name, lambda *_: pytest.fail("unexpected standalone read"))
        ctx = await AssistantContextBuilder().build(executor)
        assert calls == ["context.get", "memory.snapshot"]
        assert ctx.facts["approvals"][0]["options"] == [{"optionId": "allow"}]
        assert ctx.memory["instructions"] == "authorized"
        assert ctx.facts["unresolved"] == ctx.facts["sessions"] == []
        assert "receipts" not in ctx.facts
    finally:
        await backend.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", ["yield", "retry", "write", "other_batch", "used"])
async def test_startup_check_never_authorizes_a_later_request(db, batch, cause):
    calls = []

    def reply(op):
        calls.append(op["method"])
        if cause == "retry":
            db.renew(batch.lease, -1)
            return httpx.Response(503)
        return {}

    api = FakeBackend(db, reply)
    try:
        await api.startup_controls(batch, before="context.get")
        if cause == "yield":
            await asyncio.sleep(0)
        if cause == "used":
            await api.call(batch, "context.get", {})
        if cause != "retry":
            db.renew(batch.lease, -1)
        with pytest.raises(LostLease):
            if cause == "write":
                await api.call(batch, "memory.write", {}, "op")
            else:
                await api.call(replace(batch) if cause == "other_batch" else batch, "context.get", {})
        assert calls == (["context.get"] if cause in ("retry", "used") else [])
    finally:
        await api.close()
