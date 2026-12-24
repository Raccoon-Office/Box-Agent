"""Verify the same listener with real inbound and reverse ACP clients."""
import asyncio
import json
import time
from threading import Event

import httpx
import pytest
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed, InvalidStatus

from box_agent.cloud.contracts import encode
from box_agent.cloud.database import LostLease
from box_agent.cloud.exchange import admit
from box_agent.cloud.rpc import CloudACPConnection
from box_agent.cloud.transport import Connection, Transport
from test_acp_exchange import prompt
from test_control_wakeup import request
from test_ingress import message
from test_live_service import HEADERS, hello, service
from test_runtime import Model

pytestmark = pytest.mark.asyncio


def control(wire):
    return httpx.AsyncClient(base_url=wire.url.replace("ws://", "http://").removesuffix("/acp/ws"),
                             headers=HEADERS, trust_env=False)


async def receive(ws):
    return json.loads(await asyncio.wait_for(ws.recv(), 5))


async def test_only_authenticated_host_can_connect_and_cannot_change_identity(db, scope):
    async with service(db, Model()) as wire, control(wire) as client:
        assert (await client.get("/readyz")).status_code == 200
        assert (await client.get("/metrics")).json()["worker_concurrency"] == 2
        assert (await client.post("/internal/assistant/authority",
                                  headers={"Authorization": "bad"}, json={})).status_code == 403
        with pytest.raises(InvalidStatus):
            async with connect(wire.url, proxy=None):
                pytest.fail("unauthenticated socket")
        await wire.open(scope)
        ws = wire.links[scope.key]
        async with connect(wire.url, additional_headers=HEADERS, proxy=None) as duplicate:
            await duplicate.send(encode(hello(scope, 2)))
            with pytest.raises(ConnectionClosed) as error:
                await receive(duplicate)
            assert error.value.rcvd.code == 4409
        await ws.send(encode(hello(scope, 3)))
        with pytest.raises(ConnectionClosed) as error:
            await receive(ws)
        assert error.value.rcvd.code == 1008
        assert not db.recovery_scopes()


async def test_socket_starts_with_acp_initialize_and_preserves_request_id(db, scope):
    model = Model()
    model.responses = ["answer"]
    async with service(db, model) as wire, connect(wire.url, additional_headers=HEADERS, proxy=None) as ws:
        await ws.send(encode(hello(scope)))
        await ws.send(encode(dict(jsonrpc="2.0", id=0, method="initialize", params={"protocolVersion": 1})))
        init = await receive(ws)
        assert init["id"] == 0 and init["result"]["protocolVersion"] == 1
        request = prompt(scope, 1)
        request["params"].pop("_meta")
        await ws.send(encode(request))
        assert (await receive(ws))["params"]["update"]["content"]["text"] == "answer"
        terminal = await receive(ws)
        assert terminal["id"] == "web/1" and terminal["result"]["stopReason"] == "end_turn"


async def test_reverse_bootstrap_is_idempotent_and_directly_exchanges_acp(db, scope):
    incoming = asyncio.Queue()

    async def backend(ws):
        assert ws.request.headers["Authorization"] == HEADERS["Authorization"]
        await incoming.put(ws)
        await ws.wait_closed()

    async with serve(backend, "127.0.0.1", 0) as gateway:
        url = f"ws://127.0.0.1:{gateway.sockets[0].getsockname()[1]}/acp"
        model = Model()
        model.responses = ["hello"]
        async with service(db, model, url) as wire, control(wire) as client:
            path = "/internal/assistant/initialize"
            assert (await client.post(path, json=dict(hello(scope), url=url))).status_code == 400
            first, duplicate = await asyncio.gather(*(client.post(path, json=hello(scope)) for _ in range(2)))
            assert first.status_code == duplicate.status_code == 200
            ws = await asyncio.wait_for(incoming.get(), 3)
            assert await receive(ws) == hello(scope)
            assert incoming.empty()
            assert (await client.post(path, json=hello(scope, 2))).status_code == 409
            wire.links[scope.key] = ws
            await wire.prompt(scope, 1)
            await wire.text(scope, 1, "hello")
            await wire.terminal(scope, 1)
            assert not db.unsent(1)


async def test_contiguous_replies_use_committed_outputs_without_a_second_read(db, scope, monkeypatch):
    model = Model()
    model.responses = ["first", "next"]
    async with service(db, model) as wire:
        await wire.prompt(scope, 1)
        await wire.text(scope, 1, "first")
        await wire.terminal(scope, 1)
        reads = []
        pending = db.pending_outputs

        def track(*args):
            reads.append(args)
            return pending(*args)

        monkeypatch.setattr(db, "pending_outputs", track)
        monkeypatch.setattr(db, "recovery_scopes", lambda *args, **kwargs: [])
        await wire.prompt(scope, 2)
        await wire.text(scope, 2, "next")
        await wire.terminal(scope, 2)
        assert not reads and not db.unsent(2)


async def test_disconnect_after_socket_write_never_replays_a_response_id(db, scope, monkeypatch):
    model = Model()
    model.responses = ["once", "next"]
    async with service(db, model) as wire:
        confirm = db.confirm_output
        monkeypatch.setattr(db, "confirm_output", lambda *args: False)
        await wire.prompt(scope, 1)
        old = wire.gateway.transport.binding(scope.key)
        await wire.text(scope, 1, "once")
        packet = await wire.read(scope)
        assert packet["id"] == "web/1"
        await wire.disconnect(scope)
        monkeypatch.setattr(db, "confirm_output", confirm)
        await wire.open(scope)
        with pytest.raises(LostLease):
            await wire.gateway.transport.send_live(
                scope.key, old, dict(params=dict(sessionId=scope.session_id)), 0, time.time() + 10)
        await wire.prompt(scope, 2)
        await wire.text(scope, 2, "next")
        await wire.terminal(scope, 2)
        assert len(model.requests) == 2


async def test_disconnected_generation_cannot_restart_or_finish_into_a_new_socket(db, scope):
    started = asyncio.Event()
    cancelled = asyncio.Event()

    class Waiting(Model):
        async def generate_stream(self, **kwargs):
            if not started.is_set():
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()
            async for event in super().generate_stream(**kwargs):
                yield event

    model = Waiting()
    model.responses = ["new"]
    async with service(db, model) as wire:
        await wire.prompt(scope, 1)
        await asyncio.wait_for(started.wait(), 5)
        await wire.disconnect(scope)
        await asyncio.wait_for(cancelled.wait(), 5)
        await wire.open(scope)
        await wire.prompt(scope, 2)
        await wire.text(scope, 2, "new")
        await wire.terminal(scope, 2)
        assert len(model.requests) == 1
        with db.tx() as tx:
            assert tx.one("SELECT r.state FROM agent_runs r JOIN agent_inbox i ON r.rid=i.run "
                          "WHERE i.turn_id='T1'")["state"] == "interrupted"


async def test_authority_uses_registered_rpc_and_refuses_unrelated_identifiers(db, batch):
    scope = batch.lease.scope
    with db.owned(batch.lease) as tx:
        CloudACPConnection(db, batch).prepare(tx, request(batch, "probe"))
        rpc = tx.one("SELECT rpc FROM agent_acp_calls WHERE operation='probe'")["rpc"]
    async with service(db, Model()) as wire, control(wire) as client:
        path = "/internal/assistant/authority"
        data = dict(scope=scope.wire(), rpcId=rpc, operationId="probe")
        assert (await client.post(path, json=data)).json() == {"allowed": True}
        for bad in (dict(data, rpcId="bad"), dict(data, operationId="other")):
            assert (await client.post(path, json=bad)).json() == {"allowed": False}
        assert (await client.post(path, json=dict(scope=scope.wire(), operationId="probe"))).status_code == 400
        db.finish(batch, "completed", {})
        assert (await client.post(path, json=data)).json() == {"allowed": False}


async def test_request_ids_are_local_to_the_connection(db, scope):
    async with service(db, Model()) as wire:
        for _ in range(2):
            async with connect(wire.url, additional_headers=HEADERS, proxy=None) as ws:
                wire.links[scope.key] = ws
                await ws.send(encode(hello(scope)))
                await ws.send(encode(dict(jsonrpc="2.0", id=0, method="initialize", params={"protocolVersion": 1})))
                assert (await receive(ws))["id"] == 0
                await ws.send(encode(dict(jsonrpc="2.0", id=1, method="session/resume",
                                          params=dict(sessionId=scope.session_id))))
                assert (await receive(ws))["id"] == 1
                await wire.wait_sent(scope)
                await wire.disconnect(scope)


async def test_partial_report_is_recovered_as_a_whole_without_replaying_socket_frames(db, scope):
    assert db.bind(scope.user_id, "sender", sid=scope.key)
    timer = dict(message(scope, 1), type="timer.triggered", acp={"background": True},
                 payload={"scheduleId": "clock", "scheduledAt": "2026-12-23T09:00:00Z"})
    admit(db, scope, [("", timer)], binding="sender")
    lease = db.reserve("worker", 30, sid=scope.key, binding="sender")
    batch = db.start(lease, 1)
    db.finish(batch, "completed", {"text": "background result"})
    db.release(lease)
    first, body, last = db.pending_outputs(scope.key, "sender")
    assert db.confirm_output(scope.key, "sender", first["sequence"], first["eventId"])
    assert body["packet"]["method"] == "session/update"
    assert last["packet"]["params"]["update"]["state"] == "idle"
    db.close_socket(scope, "sender")
    async with service(db, Model()) as wire, control(wire) as client:
        await wire.open(scope)
        path = "/internal/assistant/reports"
        query = dict(scope=scope.wire(), completed=[])
        assert (await client.post(path, json=query, headers={"Authorization": "bad"})).status_code == 403
        assert (await client.post(path, json={})).status_code == 400
        assert (await client.post(path, json=query)).json() == {
            "reports": [{"turnId": batch.run_id, "text": "background result", "cards": []}]}
        assert (await client.post(path, json=dict(query, completed=[batch.run_id]))).json() == {"reports": []}
        await wire.prompt(scope, 2)
        await wire.text(scope, 2, "hello back")
        await wire.terminal(scope, 2)


async def test_pending_id_is_exclusive_until_reply_is_written_and_may_then_be_reused(db, scope):
    hub = Transport(db)
    sent, finish_write = asyncio.Event(), asyncio.Event()
    seen = []

    async def send(data):
        seen.append(json.loads(data))
        sent.set()
        await finish_write.wait()

    link = Connection(hub, hello(scope), send)
    link.deadline = time.monotonic() + 30
    hub.links[scope.key] = link
    assert db.bind(scope.user_id, link.token, sid=scope.key)
    incoming, admitted = asyncio.Queue(), asyncio.Queue()
    hub.on_admit = lambda *args: admitted.put_nowait(dict(link.turns))
    reader = asyncio.create_task(link.read(incoming.get))
    writer = asyncio.create_task(link.publish())
    try:
        rpc = "web/1"
        incoming.put_nowait(encode(prompt(scope, 1)))
        assert await asyncio.wait_for(admitted.get(), 3) == {rpc: "T1"}
        incoming.put_nowait(encode(dict(prompt(scope, 2), id=rpc)))
        incoming.put_nowait(encode(prompt(scope, 3)))
        assert await asyncio.wait_for(admitted.get(), 3) == {rpc: "T1", "web/3": "T3"}
        lease = db.reserve("runner", 20, sid=scope.key, binding=link.token)
        db.finish(db.start(lease, 1), "completed", {})
        db.release(lease)
        link.notify()
        await asyncio.wait_for(sent.wait(), 3)
        assert seen[0]["id"] == rpc
        incoming.put_nowait(encode(dict(prompt(scope, 4), id=rpc)))
        await asyncio.sleep(0)
        finish_write.set()
        assert await asyncio.wait_for(admitted.get(), 3) == {"web/3": "T3", rpc: "T4"}
        with db.tx() as tx:
            assert not tx.one("SELECT 1 FROM agent_inbox WHERE turn_id='T2'")
    finally:
        finish_write.set()
        for task in (reader, writer):
            task.cancel()
        await asyncio.gather(reader, writer, return_exceptions=True)
        db.close_socket(scope, link.token)


async def test_duplicate_turn_after_terminal_returns_error_and_releases_rpc_id(db, scope):
    model = Model()
    model.responses = ["first", "next"]
    async with service(db, model) as wire:
        await wire.prompt(scope, 1)
        await wire.text(scope, 1, "first")
        await wire.terminal(scope, 1)
        await wire.prompt(scope, 1)
        error = await wire.read(scope)
        assert error["id"] == "web/1" and error["error"]["code"] == -32602
        await wire.enqueue_packet(scope, dict(prompt(scope, 2), id="web/1"))
        await wire.text(scope, 2, "next")
        reply = await wire.read(scope)
        assert reply["id"] == "web/1" and reply["result"]["_meta"]["turnId"] == "T2"
        assert len(model.requests) == 2


async def test_cancelled_bootstrap_releases_a_late_database_binding(db, scope, monkeypatch):
    started, finish = Event(), Event()
    bind = db.bind

    def delayed(*args, **kwargs):
        started.set()
        assert finish.wait(4)
        return bind(*args, **kwargs)

    monkeypatch.setattr(db, "bind", delayed)
    hub = Transport(db)
    task = asyncio.create_task(hub.connect(hello(scope), asyncio.Queue().get, asyncio.Queue().put))
    try:
        assert await asyncio.to_thread(started.wait, 3)
        task.cancel()
    finally:
        finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert bind(scope.user_id, "next", sid=scope.key)
