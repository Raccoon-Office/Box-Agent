"""Local ACP peer. Only the model, 2c services and downstream devices are simulated."""
import asyncio
import json
import os
import secrets
import socket
import sys
import time
from collections import deque
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

from box_agent.cloud.backend import WRITES
from box_agent.cloud.contracts import Scope, encode
from box_agent.cloud.database import DISPATCH_SECONDS, Database
from tests.cloud.conftest import directory

_HEADERS = {"Authorization": "Bearer test-service"}


def local_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def healthy(port, process):
    async with httpx.AsyncClient(trust_env=False, timeout=2) as client:
        for _ in range(180):
            if process.returncode is not None:
                raise AssertionError(f"worker exited {process.returncode}")
            try:
                response = await client.get(f"http://127.0.0.1:{port}/ready")
                if response.status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(.2)
    pytest.fail("worker not ready")


class MockClient:
    def __init__(self, db, *, reverse=False):
        self.db = db
        self.reverse = reverse
        self.links = {}
        self.callbacks = {}
        self.incoming = asyncio.Queue(maxsize=4096)
        self.ws_rx_bytes = self.ws_tx_bytes = 0
        self.ws_rx_frames = self.ws_tx_frames = 0
        self.outputs = []
        self.wakes = []
        self.devices = []
        self.requests = []
        self.support = []
        self.support_receipts = {}
        self.memory = {}
        self.schedules = {}
        self.script = deque()
        self.model_gate = asyncio.Event()
        self.model_gate.set()
        self.model_stream = None
        self.errors = []
        self.repeat = None
        self.reused = set()
        self.offline_once = None
        with db.tx() as tx:
            tx.execute("CREATE TABLE mock_operations (sid TEXT, op TEXT, request TEXT, result TEXT, "
                       "PRIMARY KEY(sid,op))")

    def _model(self, body):
        self.requests.append(body["messages"])
        assert self.script, "unexpected model call"
        item = self.script.popleft()
        delta = {"role": "assistant"}
        if isinstance(item, str):
            delta["content"] = item
            reason = "stop"
        else:
            reason = "tool_calls"
            delta["tool_calls"] = []
            for index, (name, args) in enumerate(item):
                assert name in {tool["function"]["name"] for tool in body["tools"]}
                function = dict(name=name, arguments=encode(args))
                delta["tool_calls"].append(dict(index=index, id=f"call-{len(self.requests)}-{index}",
                                                type="function", function=function))
        frames = []
        for data, stop in [(delta, None), ({}, reason)]:
            chunk = dict(id="mock", model="mock", object="chat.completion.chunk", created=1,
                         choices=[dict(index=0, delta=data, finish_reason=stop)])
            frames.append("data: " + encode(chunk) + "\n\n")
        return "".join(frames) + "data: [DONE]\n\n"

    def _support(self, body):
        self.support.append(body)
        method = body["method"]
        sid = Scope.parse(body["scope"]).key
        if method == "memory.write":
            self.memory[sid] = body["params"]["content"]
        saved = self.memory.get(sid, "")
        services = {
            "context.get": {"schedules": self.schedules.get(sid, [])},
            "memory.snapshot": {"enabled": True, "version": "v2" if saved else "v1",
                                "instructions": "private-" + body["scope"]["tenantId"] + saved},
            "memory.read": {"path": "memory.md", "exists": False, "read_id": "read-1",
                            "revision": "rev-1", "content": saved},
            "memory.write": {"applied": True},
            "schedule.draft": {"draftId": "draft-weekly"},
            "artifact.get": dict(body["params"], reference="opaque-ref-1",
                                 expiresAt=(datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat()),
        }
        if method == "operation.get":
            key = sid, body["params"]["operationId"]
            result = self.support_receipts.get(key, {"state": "unknown"})
        else:
            result = services[method]
            if method in WRITES:
                self.support_receipts[sid, body["operationId"]] = dict(state="recorded", result=result)
        return encode(dict(schemaVersion=1, operationId=body["operationId"],
                           scope=body["scope"], result=result))

    async def http(self, reader, writer):
        try:
            header = await reader.readuntil(b"\r\n\r\n")
            length = next(line.split(b":")[1] for line in header.lower().splitlines()
                          if line.startswith(b"content-length:"))
            body = json.loads(await reader.readexactly(int(length)))
            if header.startswith(b"POST /internal/assistant/wake "):
                assert b"authorization: bearer test-service\r\n" in header.lower()
                self.wakes.append(Scope.parse(body["scope"]))
                raw, mime = "{}", "application/json"
            elif header.startswith(b"POST /internal/assistant/v1/operations "):
                assert b"authorization: bearer test-service\r\n" in header.lower()
                raw, mime = self._support(body), "application/json"
            else:
                assert header.startswith(b"POST /v1/chat/completions ")
                assert b"authorization: bearer mock-model\r\n" in header.lower()
                if self.model_stream is not None:
                    await self.model_stream(body, writer)
                    return
                raw, mime = self._model(body), "text/event-stream"
                await self.model_gate.wait()
            data = raw.encode()
            writer.write(f"HTTP/1.1 200 OK\r\nContent-Type: {mime}\r\nContent-Length: {len(data)}\r\n"
                         "Connection: close\r\n\r\n".encode() + data)
            await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        except Exception as exc:
            self.errors.append(exc)
        finally:
            writer.close()

    async def callback(self, ws):
        assert ws.request.headers["Authorization"] == _HEADERS["Authorization"]
        hello = json.loads(await asyncio.wait_for(ws.recv(), 8))
        expected, waiter = self.callbacks[hello["bindingId"]]
        assert expected == hello
        waiter.set_result(ws)
        await ws.wait_closed()

    async def bind(self, scope, process=None):
        process = process or self.worker
        if scope.key in self.links:
            await self.disconnect(scope.key)
            await self.wait_unbound(scope)
        port = process.probe_port
        bid = secrets.token_hex(16)
        hello = dict(scope=scope.wire(), payerKey="personal", bindingId=bid)
        if self.reverse:
            future = asyncio.get_running_loop().create_future()
            self.callbacks[bid] = (hello, future)
            try:
                response = await self.control.post(f"http://127.0.0.1:{port}/internal/assistant/initialize",
                                                   json=hello)
                response.raise_for_status()
                ws = await asyncio.wait_for(future, 10)
            finally:
                self.callbacks.pop(bid)
        else:
            ws = await connect(f"ws://127.0.0.1:{port}/acp/ws", proxy=None, additional_headers=_HEADERS)
        try:
            if not self.reverse:
                await ws.send(encode(hello))
            task = asyncio.create_task(self._reader(scope, ws))
            self.links[scope.key] = (process, ws, task)
        except BaseException:
            await ws.close()
            raise

    async def wait_unbound(self, scope):
        # A closed socket can precede PG release, or a crashed host can leave a live binding.
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            with self.db.tx(single=True) as tx:
                if not tx.one("SELECT 1 FROM agent_bindings WHERE user_id=? AND expires>" + tx.clock,
                              scope.user_id):
                    return
            await asyncio.sleep(.05)
        raise TimeoutError("binding did not expire")

    async def disconnect(self, sid):
        link = self.links.pop(sid, None)
        if link:
            _, ws, reader = link
            await ws.close()
            await reader

    async def _reader(self, scope, ws):
        try:
            async for raw in ws:
                arrived = time.perf_counter()
                assert isinstance(raw, str)
                packet = json.loads(raw)
                assert packet["jsonrpc"] == "2.0", packet
                if "method" in packet:
                    assert packet["params"]["sessionId"] == scope.session_id, packet
                self.ws_rx_frames += 1
                self.ws_rx_bytes += len(raw.encode())
                await self.incoming.put((arrived, scope, packet))
        except Exception as exc:
            if scope.key in self.links:
                self.errors.append(exc)

    async def send(self, scope, packet, **meta):
        if scope.key not in self.links:
            await self.bind(scope)
        _, ws, _ = self.links[scope.key]
        if meta:
            params = packet["params"]
            packet = dict(packet, params=dict(params, _meta={**params.get("_meta", {}), **meta}))
        raw = encode({"jsonrpc": "2.0", **packet})
        await ws.send(raw)
        sent = time.perf_counter()
        self.ws_tx_frames += 1
        self.ws_tx_bytes += len(raw.encode())
        return sent

    async def check_authority(self, scope, rpc_id, op):
        proc, _, _ = self.links[scope.key]
        url = f"http://127.0.0.1:{proc.probe_port}/internal/assistant/authority"
        body = dict(scope=scope.wire(), rpcId=rpc_id, operationId=op)
        return (await self.control.post(url, json=body)).raise_for_status().json()["allowed"]

    async def _device(self, scope, packet):
        p = packet["params"]
        assert p["version"] == 1 and p["sessionId"] == scope.session_id
        op, method = p["operationId"], p["operation"]
        with self.db.tx() as tx:
            seen = tx.one("SELECT 1 FROM mock_operations WHERE sid=? AND op=?", scope.key, op)
        if not seen:
            grant_until = time.monotonic() + DISPATCH_SECONDS
            assert await self.check_authority(scope, packet["id"], op), packet
        with self.db.tx() as tx:
            reserved = tx.execute("INSERT INTO mock_operations VALUES(?,?,?,NULL) ON CONFLICT DO NOTHING",
                                  scope.key, op, encode(p)).rowcount
            if not reserved:
                prior = tx.one("SELECT request,result FROM mock_operations WHERE sid=? AND op=?", scope.key, op)
                assert prior["request"] == encode(p)
                result = json.loads(prior["result"])
                self.reused.add(op)
            else:
                if method == "list":
                    result = directory()
                    for d in result["devices"]:
                        d["capabilities"].extend(["session.pause", "session.resume", "artifact.get"])
                        if any(req["operation"] == "session.start" and req["deviceId"] == d["deviceId"]
                               for req, _ in self.devices):
                            d["online"] = True
                        if d["deviceId"] == self.offline_once:
                            self.offline_once = None
                            d["online"] = False
                elif method == "session.start":
                    result = dict(deviceId=p["deviceId"], sessionId="child-" + op,
                                  turnId="task-" + op, status="accepted")
                elif method == "session.send":
                    result = dict(deviceId=p["deviceId"], sessionId=p["args"]["sessionId"],
                                  turnId="next-" + op, status="accepted")
                elif method == "permission.apply_decision":
                    result = {"applied": True}
                elif method == "session.cancel":
                    result = dict(accepted=True, sessionId=p["args"]["sessionId"], turnId=p["args"]["turnId"])
                elif method in ("session.pause", "session.resume"):
                    result = dict(p["args"], deviceId=p["deviceId"], operationId=op, applied=True)
                    if method == "session.pause":
                        result.update(checkpointId="checkpoint-1", status="paused", quiescent=True)
                    else:
                        assert result["checkpointId"] == "checkpoint-1"
                        result.update(status="running", resumedFromCheckpoint=True)
                else:
                    raise AssertionError(f"unexpected device method {method}")
                tx.execute("UPDATE mock_operations SET result=? WHERE sid=? AND op=?", encode(result), scope.key, op)
                # Abort the peer transaction if time ran out while persisting the result.
                assert time.monotonic() < grant_until
        if reserved:
            self.devices.append((p, result))
        await self.send(scope, dict(id=packet["id"], result=result))

    async def receive(self, scope, packet):
        self.outputs.append((scope, packet))
        if packet.get("method") == "_device/request":
            await self._device(scope, packet)
            if packet["params"]["operation"] == "session.start" and not self.repeat:
                # Repeating the same reverse RPC must reuse its recorded operation.
                self.repeat = packet["params"]["operationId"]
                await self._device(scope, packet)

    def all_sent(self):
        with self.db.tx(single=True) as tx:
            return not tx.one("SELECT 1 FROM agent_outbox WHERE sent=0")

    async def until(self, done, timeout=25):
        end = time.monotonic() + timeout
        while not done():
            if self.errors:
                raise self.errors[0]
            if time.monotonic() >= end:
                raise AssertionError(f"missing ACP output, last={self.outputs[-3:]}, pending={list(self.script)}")
            try:
                _, scope, packet = await asyncio.wait_for(self.incoming.get(), .2)
            except asyncio.TimeoutError:
                continue
            await self.receive(scope, packet)

    async def request(self, scope, rpc_id, method, params, **meta):
        start = len(self.outputs)
        await self.send(scope, dict(id=rpc_id, method=method, params=params), **meta)
        await self.until(lambda: any(owner == scope and p.get("id") == rpc_id and "method" not in p
                                     for owner, p in self.outputs[start:]))
        return self.outputs[-1][1]

    def updates(self, scope, turn):
        return [p["params"]["update"] for owner, p in self.outputs if owner == scope
                and p.get("method") == "session/update" and p["params"]["_meta"]["turnId"] == turn]

    async def prompt(self, scope, turn, text, *script, decision=None, invalid=False):
        assert not self.script
        self.script.extend(script)
        meta = {"turnId": turn}
        if decision:
            meta["userDecision"] = decision
        params = dict(sessionId=scope.session_id, prompt=[dict(type="text", text=text)], _meta=meta)
        reply = await self.request(scope, turn, "session/prompt", params)
        if invalid:
            assert reply["error"]["code"] == -32602
            return
        assert reply["result"]["stopReason"] == "end_turn" and not self.script
        outcome = reply["result"]["_meta"]
        assert outcome["turnId"] == outcome["primaryTurnId"] == turn
        assert outcome["runStatus"] == ("completed" if isinstance(script[-1], str) else "waiting_for_user")
        updates = self.updates(scope, turn)
        assert not any(u.get("status") == "failed" for u in updates), updates
        answer = "".join(u["content"]["text"] for u in updates if u["sessionUpdate"] == "agent_message_chunk")
        assert answer == (script[-1] if isinstance(script[-1], str) else "")
        return updates

    async def background(self, scope, start, expected):
        def states():
            return [p["params"] for owner, p in self.outputs[start:] if owner == scope
                    and p.get("method") == "_session/state_update"]
        await self.until(lambda: len(states()) == 2)
        running, idle = states()
        assert running["update"]["state"] == "running" and idle["update"]["state"] == "idle"
        turn = running["_meta"]["turnId"]
        assert idle["_meta"]["turnId"] == turn and idle["update"]["stopReason"] == "end_turn"
        updates = self.updates(scope, turn)
        assert "".join(u["content"]["text"] for u in updates if u["sessionUpdate"] == "agent_message_chunk") == expected
        owner, _, _ = self.links[scope.key]
        url = f"http://127.0.0.1:{owner.probe_port}/internal/assistant/reports"
        response = await self.control.post(url, json=dict(scope=scope.wire(), completed=[turn]))
        assert response.raise_for_status().json() == {"reports": []}


@asynccontextmanager
async def local_client(tmp_path, store, *, reverse=False, sql=False, concurrency=8, lease_seconds=30):
    """Run the actual worker with a throwaway PG, real WebSockets, and the Mongo test database."""
    async with AsyncExitStack() as stack:
        pgserver = pytest.importorskip("pgserver")
        pg = pgserver.get_server(tmp_path / "pgdata")
        stack.callback(pg.cleanup)
        db = Database(pg.get_uri())
        stack.callback(db.close)
        peer = MockClient(db, reverse=reverse)
        peer.control = await stack.enter_async_context(
            httpx.AsyncClient(headers=_HEADERS, timeout=15, trust_env=False))
        http = await asyncio.start_server(peer.http, "127.0.0.1", 0)
        await stack.enter_async_context(http)
        base = f"http://127.0.0.1:{http.sockets[0].getsockname()[1]}"
        env = {k: v for k, v in os.environ.items() if not k.startswith("BOX_CLOUD_")}
        env.update(BOX_CLOUD_BIND="127.0.0.1",
                   BOX_CLOUD_LEASE_SECONDS=str(lease_seconds),
                   BOX_CLOUD_DATABASE_URL=pg.get_uri(), BOX_CLOUD_DRAIN_SECONDS="3",
                   BOX_CLOUD_LOG_BACKEND="sql" if sql else "mongo", BOX_CLOUD_CONCURRENCY=str(concurrency),
                   BOX_CLOUD_BACKEND_URL=base, BOX_CLOUD_SERVICE_TOKEN="test-service", BOX_CLOUD_MEMORY="on",
                   BOX_CLOUD_MODEL_URL=base + "/v1", BOX_CLOUD_MODEL_KEY="mock-model", BOX_CLOUD_MODEL="mock",
                   NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost")
        if reverse:
            gateway = await stack.enter_async_context(serve(peer.callback, "127.0.0.1", 0))
            env["BOX_CLOUD_GATEWAY_URL"] = f"ws://127.0.0.1:{gateway.sockets[0].getsockname()[1]}/acp/ws"
        if not sql:
            env.update(BOX_CLOUD_MONGO_URI=os.environ["BOX_CLOUD_TEST_MONGO_URI"],
                       BOX_CLOUD_MONGO_DATABASE=store._heads.database.name)

        async def stop(process):
            await asyncio.gather(*(peer.disconnect(sid) for sid, (owner, _, _) in list(peer.links.items())
                                   if owner is process))
            if process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), 10)
                except asyncio.TimeoutError:
                    process.kill()
                    await process.wait()
            assert process.returncode == getattr(process, "expected_exit", 0)
            assert await process.stdout.read() == b""

        async def spawn():
            probe = local_port()
            settings = dict(env, BOX_CLOUD_PORT=str(probe))
            process = await asyncio.create_subprocess_exec(sys.executable, "-m", "box_agent.cloud", env=settings,
                                                           stdout=asyncio.subprocess.PIPE)
            process.probe_port = probe
            stack.push_async_callback(stop, process)
            await healthy(probe, process)
            return process

        async def restart():
            if hasattr(peer, "worker"):
                await stop(peer.worker)
            peer.worker = await spawn()
            return peer.worker

        peer.spawn = spawn
        peer.stop = stop
        peer.restart = restart
        await restart()
        yield peer
        assert not peer.errors, peer.errors
        assert not peer.script, peer.script
