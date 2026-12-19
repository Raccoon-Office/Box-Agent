"""A publisher owns the next ordered page of a session, never the session's run."""
import asyncio
import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from threading import Barrier
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from box_agent.cloud.contracts import digest
from box_agent.cloud.database import Database
from box_agent.cloud.relay import queue_packet
from box_agent.cloud.transport import EventSource
from test_acp_relay import send


def enqueue(db, scope, count=1):
    with db.tx() as tx:
        tx.execute("INSERT INTO agent_sessions(sid,scope,created) VALUES (?,?,0) ON CONFLICT DO NOTHING",
                   scope.key, json.dumps(scope.wire()))
        for _ in range(count):
            queue_packet(tx, scope, {"jsonrpc": "2.0", "method": "session/update"})


@pytest.mark.asyncio
async def test_three_publishers_skip_a_busy_session_without_holding_sql_during_redis(db, scope, monkeypatch):
    first, second, third = [EventSource(MagicMock(), db, output_ack=True) for _ in range(3)]
    enqueue(db, scope, 4)
    publishing = asyncio.Event()
    release = asyncio.Event()
    observed = []

    async def send(events, *, retry):
        assert not retry
        observed.extend((e["scope"]["sessionId"], e["sequence"]) for e in events)
        if events[0]["scope"] == scope.wire():
            publishing.set()
            await release.wait()
        return events

    for publisher in (first, second, third):
        monkeypatch.setattr(publisher, "_publish", send)
    delayed = asyncio.create_task(first.publish(2))
    peer = replace(scope, session_id="other")
    try:
        await asyncio.wait_for(publishing.wait(), 3)
        # The next page of this session must not overtake the held Redis write.
        await asyncio.wait_for(asyncio.to_thread(enqueue, db, scope), 3)
        await asyncio.wait_for(asyncio.to_thread(enqueue, db, peer), 3)
        assert sum(await asyncio.gather(second.publish(), third.publish())) == 1
        assert observed == [("main", 1), ("main", 2), ("other", 1)]
    finally:
        release.set()
        published = await delayed
    assert published == 2
    assert sum(await asyncio.gather(first.publish(), second.publish(), third.publish())) == 3
    assert observed[3:] == [("main", 3), ("main", 4), ("main", 5)]
    assert not db.unsent(10)
    with db.tx() as tx:
        assert not tx.one("SELECT 1 FROM agent_output_queue")
    assert db.reconcile_outputs({scope.key: 5, peer.key: 1}, 8) == []


def test_expired_publisher_cannot_set_sent_or_advance_ack_after_takeover(db, scope):
    enqueue(db, scope, 4)
    old, original = db.claim_outputs(4)
    assert db.claim_outputs(1)[1] == []
    with db.tx() as tx:
        tx.execute("UPDATE agent_output_queue SET ready=0")
    assert not db.extend_outputs(old, original)
    assert db.mark_sent(original, 10, owner=old) == 0
    current, page = db.claim_outputs(2)
    assert current != old and page == original[:2]
    assert not db.extend_outputs(old, original)
    db.release_outputs(old, original)
    assert db.claim_outputs(4)[1] == []
    assert db.mark_sent(original, 10, owner=old) == 0
    assert db.unsent(4) == original
    assert db.mark_sent(page, 10, owner=current) == 2
    assert db.mark_sent(page, 10, owner=current) == 0
    assert db.reconcile_outputs({scope.key: 1}, 8) == [original[1]]
    _, tail = db.claim_outputs(4)
    assert tail == original[2:]


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["publish", "mark_sent"])
async def test_failed_page_is_immediately_available_to_another_publisher(db, scope, monkeypatch, phase):
    first, peer = [EventSource(MagicMock(), db, output_ack=True) for _ in range(2)]
    enqueue(db, scope, 3)
    original = db.unsent(3)
    pages = []

    async def publish(events, *, retry):
        assert not retry
        pages.append(events)
        if phase == "publish" and len(pages) == 1:
            raise TimeoutError("lost connection")
        return events

    def fail_commit(*args, **kwargs):
        raise TimeoutError("lost connection")

    monkeypatch.setattr(first, "_publish", publish)
    monkeypatch.setattr(peer, "_publish", publish)
    with monkeypatch.context() as patch:
        if phase == "mark_sent":
            patch.setattr(db, "mark_sent", fail_commit)
        with pytest.raises(TimeoutError, match="lost connection"):
            await first.publish(2)
    assert db.unsent(3) == original
    with db.tx() as tx:
        assert not tx.one("SELECT 1 FROM agent_output_progress")
        assert tx.one("SELECT owner FROM agent_output_queue")["owner"] is None
    assert await peer.publish(2) == 2
    assert pages == [original[:2], original[:2]]
    assert db.unsent(3) == original[2:]


@pytest.mark.asyncio
async def test_immediate_retry_uses_redis_cursor_after_partial_or_complete_write(db, scope, monkeypatch):
    redis = pytest.importorskip("redis.asyncio")
    server = pytest.importorskip("redislite").Redis()
    try:
        async with redis.Redis(unix_socket_path=server.socket_file, decode_responses=True) as client:
            first, peer = [EventSource(client, db, shards=1, output_ack=True) for _ in range(2)]
            publish = first._publish

            async def lost_response(events, *, retry):
                await publish(events[:written], retry=retry)
                raise TimeoutError("missing Redis reply")

            monkeypatch.setattr(first, "_publish", lost_response)
            for written in (1, 2):
                enqueue(db, scope, 2)
                with pytest.raises(TimeoutError, match="missing Redis reply"):
                    await first.publish()
                assert await peer.publish() == 2
            rows = await client.xrange(first.root(0) + ":out")
            assert [json.loads(row["route"])["sequence"] for _, row in rows] == [1, 2, 3, 4]
            assert not db.unsent(1)
    finally:
        server.shutdown()


def mock_publisher(db):
    redis = MagicMock()
    pipe = redis.pipeline.return_value
    pipe.__aenter__.return_value = pipe
    return EventSource(redis, db, output_ack=True), pipe


@pytest.mark.asyncio
async def test_slow_successful_redis_write_keeps_its_lease_until_settlement(db, scope):
    source, pipe = mock_publisher(db)

    async def slow_reply(**kwargs):
        await asyncio.sleep(3.1)  # Past a normal 3s claim, within Redis' 5s socket timeout.
        assert db.claim_outputs(1)[1] == []
        return [1]

    pipe.execute = slow_reply
    enqueue(db, scope)
    assert await asyncio.wait_for(source.publish(), 8) == 1
    assert source.output_stats["slow_publications"] == 1
    assert not db.unsent(1)
    with db.tx() as tx:
        assert tx.one("SELECT published FROM agent_output_progress WHERE sid=?", scope.key)["published"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("refill", [[1], TimeoutError("lost fallback reply"), []])
async def test_only_uncached_shard_retries_and_cannot_undo_an_accepted_peer(db, scope, refill):
    redis_errors = pytest.importorskip("redis.exceptions")
    source, pipe = mock_publisher(db)
    peer = next(p for p in (replace(scope, session_id=str(i)) for i in range(64))
                if source.shard(p.key) != source.shard(scope.key))
    enqueue(db, scope)
    enqueue(db, peer)
    pipe.execute = AsyncMock(side_effect=[[1, redis_errors.NoScriptError("miss")], refill])
    ok = refill == [1]
    assert await source.publish() == (2 if ok else 1)
    assert pipe.evalsha.call_count == 2 and pipe.eval.call_count == 1
    assert pipe.eval.call_args.args[1:] == pipe.evalsha.call_args_list[1].args[1:]
    remaining = db.unsent(2)
    if ok:
        assert not remaining
    else:
        assert [e["scope"] for e in remaining] == [json.loads(pipe.eval.call_args.args[-1])["scope"]]
        assert source.output_stats["publish_shard_failures"] == 1
        with db.tx() as tx:
            tx.execute("UPDATE agent_output_queue SET ready=0")
        pipe.execute = AsyncMock(return_value=[1])
        assert await source.publish() == 1
        assert not db.unsent(2)


@pytest.mark.asyncio
async def test_publish_uses_eval_when_evalsha_is_disabled(db, scope):
    redis_errors = pytest.importorskip("redis.exceptions")
    source, pipe = mock_publisher(db)
    pipe.execute = AsyncMock(side_effect=[[redis_errors.ResponseError("unknown command 'EVALSHA'")], [1], [1]])
    for _ in range(2):
        enqueue(db, scope)
        assert await source.publish() == 1
    assert pipe.evalsha.call_count == 1 and pipe.eval.call_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", [[0], [None], [True], [], [1, 1]], ids=["zero", "null", "bool", "missing", "extra"])
async def test_unexpected_redis_replies_never_settle_an_unconfirmed_page(db, scope, reply):
    source, pipe = mock_publisher(db)
    pipe.execute = AsyncMock(return_value=reply)
    enqueue(db, scope)
    original = db.unsent(1)
    if len(reply) != 1:
        with pytest.raises(RuntimeError):
            await source.publish()
    else:
        assert await source.publish() == 0
    assert db.unsent(1) == original
    with db.tx() as tx:
        assert not tx.one("SELECT 1 FROM agent_output_progress")
        owner = tx.one("SELECT owner FROM agent_output_queue")["owner"]
        assert bool(owner) == (len(reply) == 1)
        tx.execute("UPDATE agent_output_queue SET ready=0")
    pipe.execute.return_value = [1]
    assert await source.publish() == 1
    assert not db.unsent(1)


@pytest.mark.asyncio
async def test_wrongtype_shard_cannot_block_other_shards_terminal_or_repair(db, scope):
    redis = pytest.importorskip("redis.asyncio")
    server = pytest.importorskip("redislite").Redis()
    try:
        async with redis.Redis(unix_socket_path=server.socket_file, decode_responses=True) as client:
            source = EventSource(client, db, shards=2, output_ack=True)
            shard = source.shard(scope.key)
            other = next(peer for peer in (replace(scope, session_id=f"peer-{i}") for i in range(128))
                         if source.shard(peer.key) != shard)
            healthy = source.root(shard) + ":out"
            broken = source.root(1 - shard)
            send(db, scope, 1)
            batch = db.start(db.claim("owner", 30), 1)
            deltas = [str(i) for i in range(32)]
            db.emit_many(batch, [("text", {"delta": chunk}) for chunk in deltas])
            db.finish(batch, "completed", {"text": "".join(deltas)})
            db.release(batch.lease)
            enqueue(db, other)
            original = db.unsent(34)

            # Each session gets at most 32 packets from the first 64-packet claim.
            await client.set(broken + ":out", "wrong-type")
            assert await source.publish() == 32
            assert await source.publish() == 1
            assert db.unsent(2) == [original[-1]]
            rows = await client.xrange(healthy)
            assert [json.loads(row["packet"]) for _, row in rows] == [e["packet"] for e in original[:-1]]
            assert [json.loads(row["route"])["sequence"] for _, row in rows] == list(range(1, 34))
            assert json.loads(rows[-1][1]["packet"])["result"]["stopReason"] == "end_turn"
            with db.tx() as tx:
                assert tx.one("SELECT owner FROM agent_output_queue WHERE sid=?", other.key)["owner"]
                assert not tx.one("SELECT 1 FROM agent_output_progress WHERE sid=?", other.key)
                tx.execute("UPDATE agent_output_queue SET ready=0 WHERE sid=?", other.key)
            await client.delete(broken + ":out")
            assert await source.publish() == 1
            assert not db.unsent(1)
            (_, failed), = await client.xrange(broken + ":out")
            assert json.loads(failed["route"])["eventId"] == original[-1]["eventId"]

            # A failed confirmation lookup must not turn into a replay from zero.
            for _, row in rows[:-1]:
                assert await source.confirm_output(json.loads(row["route"]))
            terminal_id, terminal = rows[-1]
            assert await client.xdel(healthy, terminal_id) == 1
            await client.set(broken + ":confirmed", "wrong-type")
            with db.tx() as tx:
                tx.execute("UPDATE agent_output_progress SET retry_at=0")
            assert await source.reconcile() == 1
            (_, replay), = await client.xrange(healthy, min="(" + terminal_id)
            assert replay == terminal and await client.xlen(broken + ":out") == 1
            await client.delete(broken + ":confirmed")
            assert await source.confirm_output(json.loads(replay["route"]))
            assert await source.confirm_output(json.loads(failed["route"]))
            with db.tx() as tx:
                tx.execute("UPDATE agent_output_progress SET retry_at=0")
            assert await source.reconcile() == 0
            with db.tx() as tx:
                assert not tx.one("SELECT 1 FROM agent_output_progress WHERE confirmed<published")
    finally:
        server.shutdown()


def test_active_session_rotates_behind_waiting_sessions(db, scope):
    enqueue(db, scope, 100)
    owner, page = db.claim_outputs(1)
    peer = replace(scope, session_id="peer")
    enqueue(db, peer)
    assert db.mark_sent(page, owner=owner) == 1
    _, next_page = db.claim_outputs(1)
    assert next_page[0]["scope"] == peer.wire()


def test_upgrade_registers_unsent_history_and_retires_legacy_publisher_wakes(tmp_path, scope):
    path = str(tmp_path / "legacy.db")
    with sqlite3.connect(path) as old:
        old.execute("CREATE TABLE agent_outbox(sid TEXT, seq BIGINT, eid TEXT, body TEXT, sent INTEGER DEFAULT 0,"
                    "receipt TEXT, rid TEXT, channel TEXT, PRIMARY KEY(sid,seq))")
        for seq in (1, 2, 3):
            event = dict(eventId=digest(scope.key, seq), scope=scope.wire(), sequence=seq)
            old.execute("INSERT INTO agent_outbox(sid,seq,eid,body,sent) VALUES (?,?,?,?,?)",
                        (scope.key, seq, event["eventId"], json.dumps(event), int(seq == 1)))
    old.close()
    db = Database(path)
    try:
        owner, page = db.claim_outputs(1)
        assert [e["sequence"] for e in page] == [2]
        assert db.mark_sent(page, owner=owner) == 1
        with db.tx() as tx:
            tx.execute("UPDATE agent_outbox SET sent=1 WHERE seq=3")
        assert db.claim_outputs(5)[1] == []
        with db.tx() as tx:
            assert not tx.one("SELECT 1 FROM agent_output_queue")
    finally:
        db.close()


@pytest.mark.parametrize("producer_first", [True, False])
def test_postgres_last_page_and_concurrent_enqueue_never_lose_the_wake(tmp_path, scope, producer_first):
    pg = pytest.importorskip("pgserver").get_server(tmp_path / "handoff")
    db = Database(pg.get_uri(), pool_size=2)
    try:
        send(db, scope, 1)
        batch = db.start(db.claim("worker", 60), 1)
        enqueue(db, scope)
        owner, page = db.claim_outputs(1, seconds=30)

        def produce():
            db.finish(batch, "completed", {"text": "reply"})

        def settle():
            assert db.mark_sent(page, owner=owner) == 1

        first, second = (produce, settle) if producer_first else (settle, produce)
        with ThreadPoolExecutor(max_workers=1) as pool:
            with db.tx() as tx:
                # Hold the first transaction open after its last SQL statement.
                with patch.object(db, "tx", return_value=nullcontext(tx)):
                    first()
                waiting = pool.submit(second)
                deadline = time.monotonic() + 5
                while not tx.one("SELECT 1 FROM pg_locks WHERE NOT granted "
                                 "AND pg_backend_pid()=ANY(pg_blocking_pids(pid))"):
                    assert not waiting.done() and time.monotonic() < deadline
                    time.sleep(.01)
            waiting.result(timeout=5)
        owner, page = db.claim_outputs(2)
        assert [e["sequence"] for e in page] == [2, 3]
        assert page[0]["packet"]["params"]["update"]["content"]["text"] == "reply"
        assert page[1]["packet"]["id"] == "web/1"
        assert db.mark_sent(page, owner=owner) == 2
        assert not db.unsent(1)
    finally:
        db.close()
        pg.cleanup()


def test_postgres_three_publishers_take_disjoint_prefixes_and_count_each_packet_once(tmp_path, scope):
    pg = pytest.importorskip("pgserver").get_server(tmp_path / "outputs")
    db = Database(pg.get_uri(), pool_size=3)
    peers = [replace(scope, session_id=f"peer-{i}") for i in range(12)]
    start = Barrier(3, timeout=10)

    def claim(_):
        start.wait()
        return db.claim_outputs(4)

    def finish(page):
        start.wait()
        owner, events = page
        return db.mark_sent(events, 30, owner=owner)

    try:
        for peer in peers:
            enqueue(db, peer, 5)
        with ThreadPoolExecutor(max_workers=3) as pool:
            for seq in range(1, 6):
                pages = list(pool.map(claim, range(3)))
                assert {e["scope"]["sessionId"] for _, page in pages for e in page} == {
                    peer.session_id for peer in peers
                }
                assert all(e["sequence"] == seq for _, page in pages for e in page)
                assert sum(pool.map(finish, pages)) == 12
                assert sum(pool.map(finish, pages)) == 0
        assert not db.unsent(1) and not db.claim_outputs(1)[1]
        assert db.reconcile_outputs({peer.key: 5 for peer in peers}, 8) == []
        with db.tx() as tx:
            assert tx.one("SELECT COUNT(*) AS n FROM agent_output_progress WHERE confirmed=5")["n"] == 12
    finally:
        db.close()
        pg.cleanup()
