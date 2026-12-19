"""Faults at the boundary between the cloud outbox and the private 2c consumer."""
import asyncio
import json
import os
import time
from dataclasses import replace

import pytest

from box_agent.cloud.transport import EventSource
from test_acp_relay import prompt, route
from test_infrastructure import infrastructure as infrastructure, redis


async def _start(source, scope):
    await source.enqueue_packet(route(scope, 1, payerKey="personal"), prompt(scope, 1))
    assert await source.receive() == 1
    return source.db.start(source.db.claim("owner", 30), 1)


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("BOX_CLOUD_EGRESS_FRAMES"), reason="opt-in fixed-frame output benchmark")
async def test_fixed_frame_publication(infrastructure, scope):
    """16 concurrent foreground streams, no model sleeps or consumer storage in the timed loop."""
    from box_agent.cloud.contracts import Scope, digest

    db, server = infrastructure
    count = int(os.environ["BOX_CLOUD_EGRESS_FRAMES"])
    assert 1 <= count <= 512
    async with redis.Redis(unix_socket_path=server.socket_file, decode_responses=True) as client:
        source = EventSource(client, db, shards=16, output_ack=True)
        batches = [await _start(source, replace(scope, session_id=f"stream-{i}")) for i in range(16)]
        expected = {b.lease.key: b.lease.scope.wire() for b in batches}

        async def page(i):
            await asyncio.gather(*(asyncio.to_thread(db.emit, b, "text", {
                "delta": f"{b.lease.scope.session_id}/{i} 中文🙂", "messageStart": i == 0,
            }) for b in batches))
            written = time.perf_counter()
            assert await source.publish() == len(batches)
            return written

        await page(0)  # warm connection pools and script cache
        started = time.perf_counter()
        emit_ms = publish_ms = 0
        for i in range(1, count + 1):
            before = time.perf_counter()
            written = await page(i)
            emit_ms += (written - before) * 1000
            publish_ms += (time.perf_counter() - written) * 1000
        elapsed = time.perf_counter() - started
        seen = dict.fromkeys(expected, 0)
        for shard in range(source.shards):
            for _, fields in await client.xrange(source.root(shard) + ":out"):
                route = json.loads(fields["route"])
                sid = Scope.parse(route["scope"]).key
                seq = seen[sid] + 1
                assert route["scope"] == expected[sid] and shard == source.shard(sid)
                assert route["sequence"] == seq and route["eventId"] == digest(sid, seq)
                packet = json.loads(fields["packet"])
                assert packet["params"]["update"]["content"]["text"] == f"{expected[sid]['sessionId']}/{seq - 1} 中文🙂"
                seen[sid] = seq
        assert set(seen.values()) == {count + 1} and not db.unsent(1)
        with db.tx() as tx:
            assert not tx.one("SELECT 1 FROM agent_output_queue")
            assert tx.one("SELECT count(*) AS n FROM agent_output_progress WHERE published=?", count + 1)["n"] == 16
        print(json.dumps(dict(frames=count * 16, emit_ms=round(emit_ms, 2), publish_ms=round(publish_ms, 2),
                              frames_s=round(count * 16 / elapsed, 2)), separators=(",", ":")))


@pytest.mark.asyncio
async def test_missing_last_packet_replays_even_when_cursor_survives_without_followup(infrastructure, scope):
    db, server = infrastructure
    async with redis.Redis(unix_socket_path=server.socket_file, decode_responses=True) as client:
        source = EventSource(client, db, shards=1, output_ack=True, retry_seconds=30)
        peer = EventSource(client, db, shards=1, output_ack=True, retry_seconds=30)
        batch = await _start(source, scope)
        db.emit(batch, "text", {"delta": "one"})
        db.finish(batch, "completed", {"text": "one"})
        db.release(batch.lease)
        assert await source.publish() == 2
        root = source.root(0)
        stream = root + ":out"
        (first_id, first), (last_id, last) = await client.xrange(stream)
        old, tail = (json.loads(row["route"]) for row in (first, last))
        with pytest.raises(ValueError):
            await peer.confirm_output(dict(tail, scope=replace(scope, session_id="wrong").wire()))
        assert not await peer.confirm_output(tail)  # A later receipt cannot hide a missing first packet.
        assert await peer.confirm_output(old)
        assert await client.xdel(stream, last_id) == 1
        assert await client.hget(root + ":cursor", scope.key) == "2"
        assert await source.publish() == await source.reconcile() == 0

        async def tick():
            with db.tx() as tx:
                tx.execute("UPDATE agent_output_progress SET retry_at=0")
            return sum(await asyncio.gather(source.reconcile(), peer.reconcile()))

        assert await tick() == 1
        await client.delete(root + ":confirmed")  # Recover the prior PG-confirmed prefix.
        # A second crash after the consumer commits but before its ACK must
        # redeliver the same receipt. The 2c test peer settles by unique event ID.
        with db.tx() as tx:
            tx.execute("CREATE TABLE peer_receipts(eid TEXT PRIMARY KEY, displayed INTEGER, charged INTEGER)")
        for attempt in range(2):
            (received_id, received), = await client.xrange(stream, min="(" + first_id)
            assert received == last and received_id != last_id
            with db.tx() as tx:
                tx.execute("INSERT INTO peer_receipts VALUES(?,1,1) ON CONFLICT DO NOTHING", tail["eventId"])
            await client.xdel(stream, received_id)
            if attempt == 0:
                assert await tick() == 1
        assert await peer.confirm_output(tail)
        await peer.confirm_output(old)
        assert await tick() == 0
        await client.delete(root + ":confirmed", root + ":cursor", stream)
        assert await tick() == 0
        with db.tx() as tx:
            assert tx.one("SELECT confirmed FROM agent_output_progress")["confirmed"] == 2
            assert tx.one("SELECT SUM(displayed) AS n,SUM(charged) AS cost FROM peer_receipts") == {"n": 1, "cost": 1}


@pytest.mark.asyncio
async def test_receiver_checks_current_writer_before_accepting_delayed_operation(infrastructure, scope, monkeypatch):
    db, server = infrastructure
    async with redis.Redis(unix_socket_path=server.socket_file, decode_responses=True) as client:
        source = EventSource(client, db, shards=1)
        batch = await _start(source, scope)
        granted = set()

        async def accept(lease, *, rid=batch.run_id, op="dispatch", permitted=True):
            # The real receiver must protect permission and operation rows in
            # one transaction. A cached maximum ownerEpoch is insufficient.
            if not permitted or op in granted:
                return False
            request = source.check_authority(lease.scope, rid, lease.epoch, op)
            allowed, served = await asyncio.gather(request, source.answer_authority())
            assert served == 1
            if allowed:
                granted.add(op)
            return allowed

        assert not await accept(batch.lease, rid="wrong")
        assert not await accept(replace(batch.lease, scope=replace(scope, user_id="peer")))
        assert await accept(batch.lease, op="first")
        blpop = client.blpop

        async def delay_grant(key, **kwargs):
            item = await blpop(key, **kwargs)
            if ":authority:" in key:
                db.renew(batch.lease, -1)
                assert db.reserve("premature", 30) is None
                await asyncio.sleep(.27)
            return item

        with monkeypatch.context() as patch:
            patch.setattr(client, "blpop", delay_grant)
            assert not await accept(batch.lease)
        assert not await accept(batch.lease)
        new = db.claim("next", 30)
        assert not await accept(batch.lease)
        assert not await accept(new, permitted=False)
        assert await accept(new)
        assert not await accept(new, op="first")
        assert granted == {"first", "dispatch"}
        db.finish(db.start(new, 1), "completed", {})
        assert not await accept(new, op="late")
        db.release(new)


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("BOX_CLOUD_BENCH"), reason="opt-in output recovery benchmark")
async def test_batch_tail_loss_with_two_publishers(infrastructure, scope):
    db, server = infrastructure
    count = int(os.environ["BOX_CLOUD_BENCH"])
    async with redis.Redis(unix_socket_path=server.socket_file, decode_responses=True) as client:
        a, b = (EventSource(client, db, shards=1, output_ack=True) for _ in range(2))
        stream = a.root(0) + ":out"
        for i in range(count):
            batch = await _start(a, replace(scope, session_id=f"test-{i}"))
            db.emit_many(batch, [("text", {"delta": "x"})] * 5)
            db.finish(batch, "completed", {"text": "xxxxx"})
            db.release(batch.lease)
        start = time.perf_counter()
        while any(await asyncio.gather(a.publish(), b.publish())):
            pass
        published = time.perf_counter()
        rows = await client.xrange(stream)
        assert len(rows) == count * 6
        missing = {}
        for pos, fields in rows:
            r = json.loads(fields["route"])
            if r["sequence"] <= 5:
                assert await b.confirm_output(r)
            if r["sequence"] == 6:
                missing[r["eventId"]] = fields
                await client.xdel(stream, pos)
        assert len(missing) == count
        with db.tx() as tx:
            tx.execute("UPDATE agent_output_progress SET retry_at=0")
        began = time.perf_counter()
        while any(await asyncio.gather(a.reconcile(), b.reconcile())):
            pass
        elapsed = time.perf_counter() - began
        retried = await client.xrange(stream, min="(" + rows[-1][0])
        assert len(retried) == count
        for _, fields in retried:
            r = json.loads(fields["route"])
            assert missing.pop(r["eventId"]) == fields
            await a.confirm_output(r)
        for _ in range((count + 63) // 64):
            with db.tx() as tx:
                tx.execute("UPDATE agent_output_progress SET retry_at=0 WHERE confirmed<published")
            assert await a.reconcile() == 0
        with db.tx() as tx:
            assert not tx.one("SELECT 1 FROM agent_output_progress WHERE confirmed<published")
        print(f"output sessions={count} packets={len(rows)} publish_ms={(published-start)*1000:.1f} "
              f"replayed={len(retried)} repair_ms={elapsed*1000:.1f}")
