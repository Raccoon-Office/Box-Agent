"""WebSocket connections separate live ACP updates from durable prompt results."""
import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import uvicorn
from websockets.asyncio.client import connect

import pytest

from box_agent.cloud.application import AssistantApplication
from box_agent.cloud.database import LostLease
from box_agent.cloud.server import Gateway, _Server
from box_agent.cloud.worker import Worker
from test_acp_exchange import prompt
from test_completed_turn import ContinuationModel
from test_runtime import Model, backend_for, discover, host
from test_stream_capacity import StreamingModel


HEADERS = {"Authorization": "Bearer service"}


def hello(scope, number=1, **extra):
    return dict(scope=scope.wire(), payerKey="personal", bindingId=str(number), **extra)


class Wire:
    def __init__(self, gateway, url):
        self.gateway, self.url = gateway, url
        self.links = {}
        self.displays = {}

    async def open(self, scope):
        ws = await connect(self.url, additional_headers=HEADERS, proxy=None)
        await ws.send(json.dumps(hello(scope)))
        await ws.send(json.dumps(dict(jsonrpc="2.0", id=0, method="initialize", params={"protocolVersion": 1})))
        init = json.loads(await asyncio.wait_for(ws.recv(), 8))
        assert init["id"] == 0 and init["result"]["protocolVersion"] == 1
        self.links[scope.key] = ws

    async def prompt(self, scope, number):
        if scope.key not in self.links:
            await self.open(scope)
        await self.enqueue_packet(scope, prompt(scope, number))

    async def enqueue_packet(self, scope, packet):
        await self.links[scope.key].send(json.dumps(packet))

    async def read(self, scope):
        ws = self.links[scope.key]
        packet = json.loads(await asyncio.wait_for(ws.recv(), 8))
        assert packet["jsonrpc"] == "2.0"
        assert packet.keys() <= {"jsonrpc", "method", "id", "params", "result", "error"}
        return packet

    async def update(self, scope, turn, kind):
        packet = await self.read(scope)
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

    async def terminal(self, scope, turn, reason="end_turn"):
        packet = await self.read(scope)
        assert packet["id"] == f"web/{turn}" and packet["result"]["stopReason"] == reason
        display = packet["result"]["_meta"]["messageDisplay"]
        assert display["version"] == 1
        if reason == "end_turn":
            mid, = display["finalMessageIds"]
            assert {message for message, _ in self.displays[scope.key, turn]} == {mid}
        else:
            assert display["finalMessageIds"] == []
        await self.wait_sent(scope)

    async def wait_sent(self, scope):
        async def wait():
            while any(item["scope"] == scope.wire() for item in self.gateway.worker.db.unsent(100)):
                await asyncio.sleep(.01)
        await asyncio.wait_for(wait(), 5)

    async def disconnect(self, scope):
        await self.links.pop(scope.key).close()
        async def wait():
            while scope.key in self.gateway.transport.links:
                await asyncio.sleep(.01)
        await asyncio.wait_for(wait(), 5)


@asynccontextmanager
async def service(db, model, gateway_url=""):
    api = backend_for(db, [])
    worker = Worker(AssistantApplication(api, host(db, model)), concurrency=2, drain_seconds=2)
    gateway = Gateway(worker, SimpleNamespace(token="service", gateway_url=gateway_url))
    serving = asyncio.create_task(worker.serve(gateway.transport))
    recovery = asyncio.create_task(gateway.transport.recover())
    server = _Server(uvicorn.Config(gateway.app, host="127.0.0.1", port=0, log_config=None, access_log=False,
                                    ws="websockets-sansio", lifespan="off"))
    http = asyncio.create_task(server.serve())
    try:
        while not server.started:
            if http.done():
                http.result()
            await asyncio.sleep(.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        yield Wire(gateway, f"ws://127.0.0.1:{port}/acp/ws")
    finally:
        worker.stopping.set()
        server.should_exit = True
        recovery.cancel()
        await gateway.close()
        await asyncio.gather(recovery, return_exceptions=True)
        await asyncio.wait_for(asyncio.gather(http, serving), 8)
        await api.close()


def outbox(db, scope):
    with db.tx() as tx:
        rows = tx.execute("SELECT body FROM agent_outbox WHERE sid=? ORDER BY seq", scope.key)
        return [json.loads(row["body"]) for row in rows]


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_live_deltas_are_isolated_and_only_finished_answers_are_saved(db, scope, cancel):
    peer = replace(scope, tenant_id="other", user_id="peer")
    model = StreamingModel()
    model.begin.set()
    async with service(db, model) as wire:
        await wire.prompt(scope, 1)
        await wire.text(scope, 1, "first ")
        # Identical session IDs and request IDs across tenants must never share a cursor.
        await wire.prompt(peer, 2)
        await wire.text(peer, 2, "peer")
        await wire.terminal(peer, 2)
        model.more.set()
        await wire.text(scope, 1, "second third")
        assert not outbox(db, scope)
        if cancel:
            await wire.enqueue_packet(scope, {
                "jsonrpc": "2.0", "method": "session/cancel",
                "params": {"sessionId": scope.session_id, "_meta": {"turnId": "T1"}}})
        else:
            model.finish.set()
        await wire.terminal(scope, 1, "cancelled" if cancel else "end_turn")
        await wire.prompt(scope, 2)
        await wire.text(scope, 2, "peer")
        await wire.terminal(scope, 2)
    first, second = outbox(db, scope)
    assert [first["packet"]["id"], second["packet"]["id"]] == ["web/1", "web/2"]
    assert first.get("message") == (None if cancel else "first second third")
    assert second["message"] == "peer"
    only, = outbox(db, peer)
    assert only["message"] == "peer"


@pytest.mark.asyncio
async def test_live_tool_progress_stays_out_of_the_outbox(db, scope):
    model = Model()
    model.responses = [discover(), "已查询设备"]
    async with service(db, model) as wire:
        await wire.prompt(scope, 1)
        start = await wire.update(scope, 1, "tool_call")
        end = await wire.update(scope, 1, "tool_call_update")
        assert start["toolCallId"] == end["toolCallId"] == "discover"
        assert end["status"] == "completed"
        await wire.text(scope, 1, "已查询设备")
        await wire.terminal(scope, 1)
    only, = outbox(db, scope)
    assert only["message"] == "已查询设备" and only["packet"]["id"] == "web/1"


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["plain", "continuation", "lost_marker"])
async def test_takeover_after_committed_turn_does_not_publish_the_visible_text_twice(db, scope, monkeypatch, scenario):
    model = ContinuationModel()
    model.responses = [("已完成", "stop")] if scenario == "plain" else [("已", "length"), ("完成", "stop")]
    expected = "".join(text for text, _ in model.responses)
    calls = len(model.responses)
    epochs = []
    finish = db.finish

    def lose_first_writer(batch, kind, payload, **kwargs):
        epochs.append(batch.lease.epoch)
        if len(epochs) == 1:
            # Session Log has turn/end and the live reply has drained, but no durable result yet.
            if scenario == "lost_marker":
                with db.tx() as tx:
                    tx.execute("UPDATE agent_runs SET stream_started=NULL WHERE rid=?", batch.run_id)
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
        packet = await wire.read(scope)
        assert packet["id"] == "web/1" and packet["error"]["code"] == -32603
        await wire.wait_sent(scope)
    assert len(epochs) == 2 and epochs[1] > epochs[0]
    assert len(model.requests) == len(pairs)
    only, = outbox(db, scope)
    assert "message" not in only and "result" not in only["packet"]


@pytest.mark.asyncio
async def test_reconnect_after_confirmed_reply_does_not_block_followup(db, scope):
    model = Model()
    model.responses = ["first", "second"]
    async with service(db, model) as wire:
        await wire.prompt(scope, 1)
        await wire.text(scope, 1, "first")
        await wire.terminal(scope, 1)
        await wire.disconnect(scope)
        await wire.prompt(scope, 2)
        await wire.text(scope, 2, "second")
        await wire.terminal(scope, 2)
        assert wire.displays[scope.key, 1].isdisjoint(wire.displays[scope.key, 2])
    assert [row["message"] for row in outbox(db, scope)] == ["first", "second"]
