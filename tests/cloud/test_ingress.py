"""Ingress accounting and receipt boundaries on the private assistant stream."""
import asyncio
from dataclasses import replace
from uuid import uuid4

import pytest

from box_agent.cloud import relay
from box_agent.cloud.transport import EventSource, IngressBusy, IngressLimits
from test_acp_relay import prompt, route

redis = pytest.importorskip("redis.asyncio")
try:
    from test_infrastructure import infrastructure as infrastructure, message
except pytest.skip.Exception as exc:
    # The probe tests use redis-py's command builder without a Linux server.
    @pytest.fixture
    def infrastructure(reason=str(exc)):
        pytest.skip(reason)


@pytest.mark.asyncio
async def test_admission_before_xadd_and_confirmation_only_after_commit(infrastructure, scope, monkeypatch):
    db, server = infrastructure
    peer = replace(scope, session_id="other")
    other = replace(scope, tenant_id="other")
    limits = IngressLimits(1, 1, 2, 4096, 8192, 16384, 10000)
    async with redis.Redis(unix_socket_path=server.socket_file, decode_responses=True) as client:
        bus = EventSource(client, db, shards=1)

        async def post(target, n, policy=limits):
            return await bus.enqueue_packet(route(target, n, payerKey="person"), prompt(target, n),
                                            confirm=True, limits=policy)

        with pytest.raises(IngressBusy):
            await post(scope, 1, replace(limits, session_bytes=1))
        await post(scope, 1)
        for target in (scope, peer):
            with pytest.raises(IngressBusy):
                await post(target, 2)
        assert not await bus.input_confirmed(scope, "event-1")
        with monkeypatch.context() as patch:
            def fail(*args):
                raise TimeoutError("PG unavailable")
            patch.setattr(relay, "admit", fail)
            with pytest.raises(TimeoutError):
                await bus.receive()
        assert not await bus.input_confirmed(scope, "event-1")
        await client.zadd(bus.root(0) + ":ready", {scope.key: 0})
        await post(other, 3)
        with pytest.raises(IngressBusy):
            await post(replace(scope, tenant_id="third"), 4)
        stop = dict(jsonrpc="2.0", method="session/cancel", params=dict(sessionId=scope.session_id,
                                                                     _meta={"turnId": "T1"}))
        await bus.enqueue_packet(route(scope, 5, payerKey="person"), stop, limits=limits)
        assert await bus.receive() == 2
        assert await bus.input_confirmed(scope, "event-1")
        assert not await bus.input_confirmed(other, "event-1")
        assert await bus.receive() == 1
        assert not await client.hlen(bus.root(0) + ":quotas")
        await post(scope, 1)
        await asyncio.sleep(.02)
        with pytest.raises(IngressBusy):
            await post(scope, 6, replace(limits, session_count=3, tenant_count=3, session_wait_ms=1))
        assert await bus.receive() == 1
        with db.tx() as tx:
            assert tx.one("SELECT COUNT(*) AS n FROM agent_inbox WHERE sid=? AND eid='event-1'", scope.key)["n"] == 1


def test_tenant_cap_preserves_other_chat_and_control_capacity(infrastructure, scope):
    db, _ = infrastructure
    peer = replace(scope, tenant_id="other")
    db.accept(scope, [("1", message(scope, 1))])
    db.accept(peer, [("2", message(peer, 2))])
    saturated = (scope.tenant_id,)
    assert db.reserve("free", 30, saturated=saturated).scope == peer
    assert db.reserve("full", 30, saturated=saturated) is None
    stop = dict(message(scope, 3), type="run.cancel", payload={"runId": "r"})
    db.accept(scope, [("3", stop)])
    assert db.reserve("control", 30, saturated=saturated).scope == scope


def test_waiting_approval_cannot_lend_the_control_slot_to_earlier_chat(db, scope, enqueue):
    enqueue()
    enqueue("acp.decision", operationId="approve", reply={})
    full = (scope.tenant_id,)
    lease = db.reserve("reply", 30, saturated=full)
    batch = db.start(lease, 4)
    assert [event["type"] for event in batch.events] == ["acp.decision"]
    db.finish(batch, "status", {}, silent=True)
    db.release(lease)
    with db.tx() as tx:
        tx.execute("INSERT INTO agent_operations (sid,operation,rid,method,request,cancel_requested,check_at) "
                   "VALUES (?,?,?,?,?,1,?)", scope.key, "op", batch.run_id, "session.start", "{}", tx.now()+3600)
    assert db.reserve("ordinary", 30, saturated=full) is None
    assert db.start(db.claim("ordinary", 30), 4).events[0]["type"] == "user.message"


@pytest.mark.asyncio
async def test_expired_or_overloaded_authority_queue_cannot_extend_grants(infrastructure, scope):
    db, server = infrastructure
    db.accept(scope, [("1", message(scope, 1))])
    batch = db.start(db.claim("writer", 60), 1)
    async with redis.Redis(unix_socket_path=server.socket_file, decode_responses=True) as client:
        bus = EventSource(client, db, shards=1)
        queue = bus.root(0) + ":authority"
        args = scope, batch.run_id, batch.lease.epoch, "op"
        request = asyncio.create_task(bus.check_authority(*args))
        for _ in range(50):
            if await client.llen(queue):
                break
            await asyncio.sleep(.01)
        await asyncio.sleep(.28)
        assert await bus.answer_authority()
        assert not await request
        with db.tx() as tx:
            assert not tx.one("SELECT 1 FROM agent_dispatch_grants")
        await client.rpush(queue, *(["queued"] * 256))
        assert not await bus.check_authority(*args)
        assert await client.llen(queue) == 256


@pytest.mark.asyncio
async def test_remote_control_reaches_original_owner_and_cache_flush_preserves_input(infrastructure, scope):
    db, server = infrastructure
    async with redis.Redis(unix_socket_path=server.socket_file, decode_responses=True) as client:
        sender, receiver = (EventSource(client, db, shards=1) for _ in range(2))
        signals = asyncio.Queue()
        stop = asyncio.Event()
        listener = asyncio.create_task(receiver.listen(lambda sid, owner: signals.put_nowait((sid, owner)), stop))
        try:
            for _ in range(100):
                if (await client.pubsub_numsub(receiver._channel))[0][1]:
                    break
                await asyncio.sleep(.01)
            await sender.enqueue_packet(route(scope, 1, payerKey="p"), prompt(scope, 1))
            assert await sender.receive() == 1
            lease = db.claim(uuid4().hex, 30)
            db.start(lease, 8)
            await client.script_flush()

            def admitted(sid, owner, ready, control):
                assert sid == scope.key and control and owner == lease.worker
                return owner + ":" + sid

            sender.on_admit = admitted
            stop_frame = dict(jsonrpc="2.0", method="session/cancel", params={"sessionId": scope.session_id})
            await sender.enqueue_packet(route(scope, 2, turnId="T1"), stop_frame, confirm=True)
            assert await sender.receive() == 1
            assert await sender.input_confirmed(scope, "event-2")
            assert await asyncio.wait_for(signals.get(), 2) == (scope.key, lease.worker)
            assert db.claim("not-the-owner", 30) is None
        finally:
            stop.set()
            await asyncio.wait_for(listener, 2)


@pytest.mark.asyncio
async def test_receiver_with_legacy_acl_keeps_admitting_without_script_cache_or_pubsub(
        infrastructure, scope, caplog):
    db, server = infrastructure
    connection = dict(unix_socket_path=server.socket_file, decode_responses=True)
    password = uuid4().hex
    async with redis.Redis(**connection) as peer:
        await peer.execute_command("ACL", "SETUSER", "receiver", "on", ">" + password, "~box:*",
                                   "+eval", "+time", "+zrangebyscore", "+zadd", "+xrange", "+set",
                                   "+xdel", "+xlen", "+zrem", "+expire")
        sender = EventSource(peer, db, shards=16)
        async with redis.Redis(**connection, username="receiver", password=password) as restricted:
            receiver = EventSource(restricted, db, shards=16)
            receiver.on_admit = lambda sid, *_: uuid4().hex + ":" + sid
            stop = asyncio.Event()
            listener = asyncio.create_task(receiver.listen(lambda *_: False, stop))
            try:
                for n in (1, 2):
                    await sender.enqueue_packet(route(scope, n, payerKey="p"), prompt(scope, n), confirm=True)
                    if n == 1:
                        # A peer has taken the session but disappears before PG admission.
                        ready = sender.root(sender.shard(scope.key)) + ":ready"
                        assert await sender._reserve(ready) == scope.key
                        assert await receiver.receive() == 0
                        assert not await sender.input_confirmed(scope, "event-1")
                        await peer.zadd(ready, {scope.key: 0})  # expire the peer reservation
                    assert await receiver.receive() == 1
                    assert await sender.input_confirmed(scope, f"event-{n}")
                for _ in range(100):
                    if "SUBSCRIBE unavailable" in caplog.text:
                        break
                    await asyncio.sleep(.01)
                assert not listener.done()
                for command in ("EXISTS", "EVALSHA", "SUBSCRIBE", "PUBLISH"):
                    assert caplog.text.count(f"{command} unavailable") == 1
            finally:
                stop.set()
                await asyncio.wait_for(listener, 2)
        with db.tx() as tx:
            assert tx.one("SELECT COUNT(*) AS n FROM agent_inbox WHERE sid=?", scope.key)["n"] == 2


@pytest.mark.asyncio
async def test_failed_admission_hint_cannot_block_ack_or_another_session(infrastructure, scope, monkeypatch):
    from redis.exceptions import ResponseError

    db, server = infrastructure
    async with redis.Redis(unix_socket_path=server.socket_file, decode_responses=True) as client:
        bus = EventSource(client, db, shards=1)
        other = replace(scope, session_id="peer")
        for n, target in enumerate((scope, other), 1):
            await bus.enqueue_packet(route(target, n, payerKey="p"), prompt(target, n), confirm=True)

        async def refused(*args):
            raise ResponseError("WRONGTYPE")

        with monkeypatch.context() as patch:
            patch.setattr(client, "evalsha", refused)
            with pytest.raises(ResponseError, match="WRONGTYPE"):
                await bus.receive()
        assert not await bus.input_confirmed(scope, "event-1")

        def broken(*args):
            raise RuntimeError("runner closed")

        bus.on_admit = broken
        assert await bus.receive() == 1
        assert await bus.receive() == 1
        assert await bus.input_confirmed(scope, "event-1")
        assert await bus.input_confirmed(other, "event-2")
        assert await client.zcard(bus.root(0) + ":ready") == 0


@pytest.mark.asyncio
async def test_shard_probes_leave_other_sessions_free_for_a_second_receiver(infrastructure, scope):
    db, server = infrastructure
    async with redis.Redis(unix_socket_path=server.socket_file, decode_responses=True) as client:
        a, b = (EventSource(client, db, shards=33) for _ in range(2))
        a.on_admit = b.on_admit = lambda *args: ""
        assert await a.receive() == 0
        targets = {}
        for index in range(2000):
            target = replace(scope, session_id=str(index))
            targets.setdefault(a.shard(target.key), target)
            if {0, 1, 32} <= targets.keys():
                break
        for number in (0, 1, 32):
            target = targets[number]
            await a.enqueue_packet(route(target, number + 1, payerKey="p"), prompt(target, number + 1),
                                   confirm=True)
        assert await a.receive() == 1
        assert await b.receive() == 1  # a's probe cannot hold a second reservation
        assert await a.receive() == 1  # stale head on shard 1, then cross the page boundary
        for number in (0, 1, 32):
            assert await b.input_confirmed(targets[number], f"event-{number + 1}")
        assert await b.receive() == 0


@pytest.mark.asyncio
async def test_late_input_on_previously_empty_shard_does_not_wait_another_poll(infrastructure, scope):
    db, server = infrastructure
    async with redis.Redis(unix_socket_path=server.socket_file, decode_responses=True) as client:
        bus = EventSource(client, db, shards=16)
        bus.on_admit = lambda *args: ""
        targets = {}
        for index in range(2000):
            candidate = replace(scope, session_id=str(index))
            targets.setdefault(bus.shard(candidate.key), candidate)
            if {3, 8} <= targets.keys():
                break
        for number, shard in enumerate((3, 8), 1):
            target = targets[shard]
            await bus.enqueue_packet(route(target, number, payerKey="p"), prompt(target, number))
            assert await bus.receive() == 1
        assert await bus.receive() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("denied", [None, "crossslot", "acl"])
async def test_idle_and_reserved_shards_use_bounded_probes_and_keep_finding_new_work(monkeypatch, denied):
    from redis.exceptions import ClusterCrossSlotError, NoPermissionError

    occupied, probes, attempted = set(), [], []

    async def execute(pipe, *, raise_on_error):
        assert not raise_on_error
        replies = []
        for (command, key, *args), _ in pipe.command_stack:
            probes.append(command)
            if command == "EXISTS":
                error = {"crossslot": ClusterCrossSlotError(), "acl": NoPermissionError()}.get(denied)
                replies.append(error or len(occupied.intersection([key, *args])))
            else:
                assert command == "ZRANGEBYSCORE"
                replies.append(["busy"] if key in occupied else [])
        await pipe.reset()
        return replies

    async def busy(key):
        attempted.append(key)
        return None  # Future score. The session belongs to another receiver.

    monkeypatch.setattr(redis.client.Pipeline, "execute", execute)
    async with redis.Redis(decode_responses=True) as client:
        bus = EventSource(client, None, shards=16)
        bus.on_admit = lambda *_: ""
        monkeypatch.setattr(bus, "_reserve", busy)
        assert await bus.receive() == 0
        assert probes == ["EXISTS"] + (["ZRANGEBYSCORE"] * 16 if denied else [])
        held = bus.root(3) + ":ready"
        occupied.add(held)
        assert await bus.receive() == 0
        assert attempted == [held]
        probes.clear()
        assert await bus.receive() == 0
        assert probes == (["ZRANGEBYSCORE"] * 16 if denied else ["ZRANGEBYSCORE", "EXISTS"])
        new = bus.root(8) + ":ready"
        occupied.add(new)
        assert await bus.receive() == 0
        assert attempted[-2:] == [held, new]
