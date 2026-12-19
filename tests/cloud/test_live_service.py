"""Real Redis streams separate live ACP updates from durable prompt results."""
import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace

import pytest

from box_agent.cloud.application import AssistantApplication
from box_agent.cloud.contracts import digest
from box_agent.cloud.database import LostLease
from box_agent.cloud.transport import EventSource
from box_agent.cloud.worker import Worker
from test_acp_relay import prompt, route
from test_completed_turn import ContinuationModel
from test_runtime import Model, backend_for, discover, host
from test_stream_capacity import StreamingModel


class Wire:
    def __init__(self, bus):
        self.bus = bus
        self.stream = bus.root(0) + ":out"
        self.cursor = "0-0"
        self.seen = set()
        self.displays = {}

    async def prompt(self, scope, number):
        await self.bus.enqueue_packet(route(scope, number, payerKey="personal"), prompt(scope, number))

    async def read(self, scope):
        rows = await self.bus.redis.xread({self.stream: self.cursor}, count=1, block=8000)
        assert rows, f"no output after {self.cursor}"
        (_, ((self.cursor, fields),)), = rows
        meta, packet = json.loads(fields["route"]), json.loads(fields["packet"])
        assert meta["scope"] == scope.wire() and meta["agentKind"] == "assistant"
        assert "message" not in meta and "message" not in packet
        assert meta["eventId"] and meta["eventId"] not in self.seen
        self.seen.add(meta["eventId"])
        return meta, packet

    async def update(self, scope, turn, kind):
        meta, packet = await self.read(scope)
        assert "sequence" not in meta
        assert packet["method"] == "session/update"
        params = packet["params"]
        assert params["sessionId"] == scope.session_id and params["_meta"]["turnId"] == f"T{turn}"
        assert params["update"]["sessionUpdate"] == kind
        return params["update"]

    async def text(self, scope, turn, expected):
        while expected:
            update = await self.update(scope, turn, "agent_message_chunk")
            display = update["_meta"]["messageDisplay"]
            assert display["version"] == 1 and display["messageId"] and display["outputId"]
            pair = display["messageId"], display["outputId"]
            self.displays.setdefault((scope.key, turn), set()).add(pair)
            delta = update["content"]["text"]
            assert delta and expected.startswith(delta)
            expected = expected[len(delta):]

    async def terminal(self, scope, turn, sequence, reason="end_turn"):
        meta, packet = await self.read(scope)
        assert meta["sequence"] == sequence and meta["eventId"] == digest(scope.key, sequence)
        assert packet["id"] == f"web/{turn}" and packet["result"]["stopReason"] == reason
        display = packet["result"]["_meta"]["messageDisplay"]
        assert display["version"] == 1
        if reason == "end_turn":
            mid, = display["finalMessageIds"]
            assert {message for message, _ in self.displays[scope.key, turn]} == {mid}
        else:
            assert display["finalMessageIds"] == []
        assert await self.bus.confirm_output(meta)


@asynccontextmanager
async def service(db, model):
    redis = pytest.importorskip("redis.asyncio")
    server = pytest.importorskip("redislite").Redis()
    try:
        async with redis.Redis(unix_socket_path=server.socket_file, decode_responses=True) as client:
            wire = Wire(EventSource(client, db, shards=1, output_ack=True))
            api = backend_for(db, [])
            worker = Worker(AssistantApplication(api, host(db, model)), concurrency=2, drain_seconds=2)
            serving = asyncio.create_task(worker.serve(wire.bus))
            try:
                yield wire
            finally:
                worker.stopping.set()
                try:
                    await asyncio.wait_for(serving, 6)
                finally:
                    await api.close()
            # Detect any extra sends after the last expected terminal, including drain.
            assert await client.xlen(wire.stream) == len(wire.seen)
    finally:
        server.shutdown()


def outbox(db, scope):
    with db.tx() as tx:
        rows = tx.execute("SELECT body FROM agent_outbox WHERE sid=? ORDER BY seq", scope.key)
        return [json.loads(row["body"]) for row in rows]


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_live_deltas_are_isolated_and_only_finished_answers_are_saved(db, scope, cancel):
    peer = replace(scope, tenant_id="other")
    model = StreamingModel()
    model.begin.set()
    async with service(db, model) as wire:
        await wire.prompt(scope, 1)
        await wire.text(scope, 1, "first ")
        # Identical session IDs and request IDs across tenants must never share a cursor.
        await wire.prompt(peer, 2)
        await wire.text(peer, 2, "peer")
        await wire.terminal(peer, 2, 1)
        model.more.set()
        await wire.text(scope, 1, "second third")
        assert not outbox(db, scope)
        if cancel:
            await wire.bus.enqueue_packet(route(scope, 3, turnId="T1"), {
                "jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": scope.session_id}})
        else:
            model.finish.set()
        await wire.terminal(scope, 1, 1, "cancelled" if cancel else "end_turn")
        await wire.prompt(scope, 2)
        await wire.text(scope, 2, "peer")
        await wire.terminal(scope, 2, 2)
    first, second = outbox(db, scope)
    assert [first["packet"]["id"], second["packet"]["id"]] == ["web/1", "web/2"]
    assert first.get("message") == (None if cancel else "first second third")
    assert second["message"] == "peer"
    only, = outbox(db, peer)
    assert only["message"] == "peer"


@pytest.mark.asyncio
async def test_tool_progress_does_not_consume_reliable_sequence_numbers(db, scope):
    model = Model()
    model.responses = [discover(), "已查询设备"]
    async with service(db, model) as wire:
        await wire.prompt(scope, 1)
        start = await wire.update(scope, 1, "tool_call")
        end = await wire.update(scope, 1, "tool_call_update")
        assert start["toolCallId"] == end["toolCallId"] == "discover"
        assert end["status"] == "completed"
        await wire.text(scope, 1, "已查询设备")
        await wire.terminal(scope, 1, 1)
    only, = outbox(db, scope)
    assert only["message"] == "已查询设备" and only["packet"]["id"] == "web/1"


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["plain", "continuation", "lost_marker"])
async def test_takeover_after_committed_turn_does_not_publish_the_visible_text_twice(db, scope, monkeypatch, scenario):
    model = ContinuationModel()
    model.responses = [("已完成", "stop")] if scenario == "plain" else [("已", "length"), ("完成", "stop")]
    expected = "".join(text for text, _ in model.responses)
    calls = len(model.responses)
    loop = asyncio.get_running_loop()
    epochs = []
    finish = db.finish

    def lose_first_writer(batch, kind, payload, **kwargs):
        epochs.append(batch.lease.epoch)
        if len(epochs) == 1:
            # Session Log has turn/end and the live reply has drained, but no durable result yet.
            if scenario == "lost_marker":
                key = wire.bus.root(0) + ":live:" + scope.key
                assert asyncio.run_coroutine_threadsafe(wire.bus.redis.delete(key), loop).result(5) == 1
            db.release(batch.lease)
            raise LostLease("handoff before settlement")
        return finish(batch, kind, payload, **kwargs)

    monkeypatch.setattr(db, "finish", lose_first_writer)
    async with service(db, model) as wire:
        await wire.prompt(scope, 1)
        await wire.text(scope, 1, expected)
        pairs = wire.displays[scope.key, 1]
        assert len({mid for mid, _ in pairs}) == 1
        assert len(pairs) == calls
        meta, packet = await wire.read(scope)
        assert meta["sequence"] == 1 and meta["eventId"] == digest(scope.key, 1)
        assert packet["id"] == "web/1" and packet["error"]["code"] == -32603
        assert await wire.bus.confirm_output(meta)
    assert len(epochs) == 2 and epochs[1] > epochs[0]
    assert len(model.requests) == len(pairs)
    only, = outbox(db, scope)
    assert "message" not in only and "result" not in only["packet"]


@pytest.mark.asyncio
async def test_lost_redis_cursor_after_confirmed_reply_does_not_block_followup(db, scope):
    model = Model()
    model.responses = ["first", "second"]
    async with service(db, model) as wire:
        await wire.prompt(scope, 1)
        await wire.text(scope, 1, "first")
        await wire.terminal(scope, 1, 1)
        assert await wire.bus.redis.delete(wire.bus.root(0) + ":cursor") == 1
        await wire.prompt(scope, 2)
        await wire.text(scope, 2, "second")
        await wire.terminal(scope, 2, 2)
        assert wire.displays[scope.key, 1].isdisjoint(wire.displays[scope.key, 2])
    assert [row["message"] for row in outbox(db, scope)] == ["first", "second"]
