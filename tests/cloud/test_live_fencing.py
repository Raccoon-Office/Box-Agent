"""Prove the send boundary with real Redis, including lost pipeline replies."""
import asyncio
from contextlib import asynccontextmanager

import pytest

from box_agent.cloud.database import LostLease
from box_agent.cloud.live import LiveSender, LiveTurn
from box_agent.cloud.transport import EventSource
from test_acp_relay import packets, send
from test_ask_user import answer, ask, cards
from test_runtime import Model
from test_worker import setup

redis = pytest.importorskip("redis.asyncio")
redislite = pytest.importorskip("redislite")


@pytest.fixture(scope="module")
def server():
    instance = redislite.Redis()
    try:
        yield instance
    finally:
        instance.shutdown()


@asynccontextmanager
async def sender_for(db, server, scope):
    from redis.asyncio.retry import Retry
    from redis.backoff import NoBackoff

    # Reliable traffic may opt into retries. The live sender must not inherit them.
    async with redis.Redis(unix_socket_path=server.socket_file, decode_responses=True,
                           retry=Retry(NoBackoff(), 2)) as client:
        source = EventSource(client, db, prefix=scope.key, shards=1)
        sender = LiveSender(source, 1)
        task = asyncio.create_task(sender.serve())
        try:
            yield sender, client
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def text(value):
    return dict(delta=value, display=dict(version=1, messageId="message", outputId="output"))


@pytest.mark.asyncio
async def test_only_first_text_changes_marker_and_delayed_old_packets_cannot_cross_takeover(
        db, scope, server, monkeypatch):
    from redis.asyncio.client import Pipeline
    send(db, scope, 1)
    async with sender_for(db, server, scope) as (sender, client):
        old = LiveTurn(sender, db.start(db.claim("A", 60), 1))
        await old.open()
        stream, marker, _ = old.keys
        await old.send("tool.start", {"toolCallId": "d", "tool": "lookup"})
        assert (await client.get(marker)).endswith(":ready")
        await old.send("text", text("abc"))
        started = await client.get(marker)
        assert started == f"{old.batch.lease.epoch}:{old.batch.run_id}:started"
        await old.send("text", text("def"))
        await old.send("tool.end", dict(toolCallId="d", tool="lookup", success=True))
        assert await client.get(marker) == started
        # Delay an already constructed write until after transfer, keeping
        # A's original deadline valid. The server must reject that write.
        entered, release = asyncio.Event(), asyncio.Event()
        execute = Pipeline._execute_pipeline

        async def pause_once(pipe, *args, **kwargs):
            if not entered.is_set():
                entered.set()
                await release.wait()
            return await execute(pipe, *args, **kwargs)

        monkeypatch.setattr(Pipeline, "_execute_pipeline", pause_once)
        late = asyncio.create_task(old.send("text", text("late")))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            db.release(old.batch.lease)
            async with sender_for(db, server, scope) as (peer, _):
                replacement = LiveTurn(peer, db.start(db.claim("B", 60), 1))
                await replacement.open()
                assert replacement.prior == "started"
                db.finish(replacement.batch, "error", {"state": "stream_interrupted"})
        finally:
            release.set()
            await asyncio.gather(late, return_exceptions=True)
        with pytest.raises(LostLease):
            await late
        with pytest.raises(LostLease):
            await old.open()
        assert await client.xlen(stream) == 4
        assert (await client.get(marker)).startswith(str(replacement.batch.lease.epoch) + ":")


@pytest.mark.asyncio
async def test_expired_packet_cannot_change_ready_marker(db, scope, server):
    send(db, scope, 1)
    async with sender_for(db, server, scope) as (sender, client):
        turn = LiveTurn(sender, db.start(db.claim("A", 60), 1))
        await turn.open()
        turn.expires = 1
        with pytest.raises(LostLease):
            await turn.send("text", text("late"))
        assert not await client.xlen(turn.keys[0])
        assert (await client.get(turn.keys[1])).endswith(":ready")


@pytest.mark.asyncio
async def test_ambiguous_response_on_second_chunk_does_not_replay_redis_pipeline(db, scope, server, monkeypatch):
    from redis.asyncio.client import Pipeline
    from redis.exceptions import TimeoutError as RedisTimeout

    send(db, scope, 1)
    async with sender_for(db, server, scope) as (sender, client):
        turn = LiveTurn(sender, db.start(db.claim("A", 60), 1))
        await turn.open()
        await turn.send("text", text("a"))
        execute = Pipeline._execute_pipeline
        attempts = []

        async def lose_reply(pipe, *args, **kwargs):
            result = await execute(pipe, *args, **kwargs)
            attempts.append(result)
            if len(attempts) == 1:
                raise RedisTimeout("lost reply after XADD")
            return result

        monkeypatch.setattr(Pipeline, "_execute_pipeline", lose_reply)
        with pytest.raises(RedisTimeout):
            await turn.send("text", text("b"))
        assert attempts == [[1]]
        assert await client.xlen(turn.keys[0]) == 2
        db.release(turn.batch.lease)
        model = Model()
        worker = setup(db, model)
        worker.coordinator.sender = sender
        try:
            assert await worker.once()
            assert not model.requests and await client.xlen(turn.keys[0]) == 2
            assert packets(db)[-1]["error"]["code"] == -32603
        finally:
            worker.runtime.cache.evict(all_logs=True)
            await worker.application.api.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("before", ["no_open", "ready", "tool", "legacy_partial", "legacy_reset"])
async def test_only_unstarted_replies_can_begin_on_replacement(db, scope, server, before):
    send(db, scope, 1)
    async with sender_for(db, server, scope) as (sender, client):
        old = LiveTurn(sender, db.start(db.claim("A", 60), 1))
        if before != "no_open":
            await old.open()
        if before == "tool":
            await old.send("tool.start", {"toolCallId": "d", "tool": "lookup"})
        if before.startswith("legacy"):
            tail = "3:abc:message:output" if before == "legacy_partial" else ""
            await client.set(old.keys[1], f"{old.batch.lease.epoch}:{old.batch.run_id}:2:{tail}")
        db.release(old.batch.lease)
        model = Model()
        worker = setup(db, model)
        worker.coordinator.sender = sender
        try:
            assert await worker.once()
            terminal, = packets(db)
            if before.startswith("legacy"):
                assert terminal["error"]["code"] == -32603 and not model.requests
                assert not await client.xlen(old.keys[0])
            else:
                assert terminal["result"]["stopReason"] == "end_turn" and len(model.requests) == 1
                assert await client.xlen(old.keys[0]) == 1 + int(before == "tool")
        finally:
            worker.runtime.cache.evict(all_logs=True)
            await worker.application.api.close()


@pytest.mark.asyncio
async def test_committed_waiting_card_survives_interrupted_stream_and_can_be_answered(db, scope, server, monkeypatch):
    from box_agent.schema import StreamEvent

    class Asking(Model):
        async def generate_stream(self, **kwargs):
            if not self.requests:
                yield StreamEvent(type="text", delta="Let me check")
            async for event in super().generate_stream(**kwargs):
                yield event

    send(db, scope, 1)
    model = Asking()
    model.responses = [ask(), "Done"]
    worker = setup(db, model)
    finish = db.finish
    attempts = []

    def lose_after_log(batch, kind, payload, **kwargs):
        attempts.append(kind)
        if len(attempts) == 1:
            raise LostLease("before recording card")
        return finish(batch, kind, payload, **kwargs)

    monkeypatch.setattr(db, "finish", lose_after_log)
    async with sender_for(db, server, scope) as (sender, client):
        worker.coordinator.sender = sender
        try:
            assert await worker.once()
            assert not cards(db)
            assert await worker.once()
            assert attempts == ["waiting", "waiting"] and len(model.requests) == 1
            card, = cards(db)
            assert packets(db)[-1]["result"]["_meta"]["runStatus"] == "waiting_for_user"
            answer(db, scope, 2, card, selectedOptionId="pdf")
            # Simulate publication of the reliable card before the next prompt.
            db.mark_sent(db.unsent(100))
            assert await worker.once()
            assert packets(db)[-1]["result"]["_meta"]["runStatus"] == "completed"
            assert len(model.requests) == 2
            assert await client.xlen(sender.source.root(0) + ":out") == 3
        finally:
            worker.runtime.cache.evict(all_logs=True)
            await worker.application.api.close()
