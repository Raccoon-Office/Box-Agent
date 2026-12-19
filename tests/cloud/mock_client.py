"""Local ACP peer. Only the model, 2c services and downstream devices are simulated."""
import asyncio
import json
import os
import sys
import time
from collections import deque
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime, timedelta, timezone

from box_agent.cloud.backend import WRITES
from box_agent.cloud.contracts import Scope, encode
from box_agent.cloud.database import DISPATCH_SECONDS, Database
from box_agent.cloud.transport import EventSource
from tests.cloud.conftest import directory
from test_service import healthy, local_port, pgserver, redis, redislite


class MockClient:
    def __init__(self, db, client):
        self.db = db
        self.bus = EventSource(client, db, shards=1, output_ack=True)
        self.stream = self.bus.root(0) + ":out"
        self.cursor = "0-0"
        self.outputs = []
        self.devices = []
        self.requests = []
        self.support = []
        self.support_receipts = {}
        self.extract_delay = 0.0
        self.extract_started = {}
        self.memory = {}
        self.schedules = {}
        self.script = deque()
        self.model_gate = asyncio.Event()
        self.model_gate.set()
        self.model_stream = None
        self.errors = []
        self.lost = None
        self.recovered = False
        self.repeat = None
        self.reused = set()
        self.offline_once = None
        with db.tx() as tx:
            tx.execute("CREATE TABLE mock_outputs (sid TEXT, seq BIGINT, eid TEXT UNIQUE, frame TEXT, "
                       "PRIMARY KEY(sid,seq))")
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
            "memory.extract": {},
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
            if header.startswith(b"POST /internal/assistant/v1/operations "):
                assert b"authorization: bearer test-service\r\n" in header.lower()
                raw, mime = self._support(body), "application/json"
                if self.extract_delay and body["method"] == "memory.extract":
                    # Delay only the first turn's response, after recording the operation.
                    ids = body["params"]["inputIds"]
                    if ids[0] in self.extract_started:
                        self.extract_started[ids[0]].set()
                        await asyncio.sleep(self.extract_delay)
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

    async def send(self, scope, eid, packet, **extras):
        route = dict(scope=scope.wire(), agentKind="assistant", eventId=eid, payerKey="personal", **extras)
        await self.bus.enqueue_packet(route, dict(jsonrpc="2.0", **packet))

    async def _device(self, scope, route, packet):
        p = packet["params"]
        assert p["version"] == 1 and p["sessionId"] == scope.session_id
        op, method = p["operationId"], p["operation"]
        with self.db.tx() as tx:
            reserved = tx.execute("INSERT INTO mock_operations VALUES(?,?,?,NULL) ON CONFLICT DO NOTHING",
                                  scope.key, op, encode(p)).rowcount
            if not reserved:
                prior = tx.one("SELECT request,result FROM mock_operations WHERE sid=? AND op=?", scope.key, op)
                assert prior["request"] == encode(p)
                result = json.loads(prior["result"])
                self.reused.add(op)
            else:
                assert route["deadlineAtMs"] > time.time() * 1000
                grant_until = time.monotonic() + DISPATCH_SECONDS
                allowed = await self.bus.check_authority(scope, route["runId"], route["ownerEpoch"], op)
                assert allowed, (method, route, tx.one(
                    "SELECT s.epoch,s.expires,r.state FROM agent_sessions s JOIN agent_runs r ON s.sid=r.sid "
                    "WHERE s.sid=? AND r.rid=?", scope.key, route["runId"]))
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
                assert time.monotonic() < grant_until and time.time() * 1000 < route["deadlineAtMs"]
        if reserved:
            self.devices.append((p, result))
        await self.send(scope, "reply-" + packet["id"], dict(id=packet["id"], result=result), source="system")

    def record_output(self, tx, fields):
        route, packet = json.loads(fields["route"]), json.loads(fields["packet"])
        scope = Scope.parse(route["scope"])
        assert route["agentKind"] == "assistant" and packet["jsonrpc"] == "2.0"
        if "method" in packet:
            assert packet["params"]["sessionId"] == scope.session_id
        assert "notification" not in packet
        assert packet.get("method") != "_session/event", packet
        eid = route["eventId"]
        if "sequence" not in route:
            assert packet["method"] == "session/update" and "id" not in packet
            return scope, route, packet, True
        fresh = tx.execute("INSERT INTO mock_outputs VALUES(?,?,?,?) ON CONFLICT DO NOTHING",
                           scope.key, route["sequence"], eid, encode(fields)).rowcount
        if not fresh:
            assert tx.one("SELECT frame FROM mock_outputs WHERE eid=?", eid)["frame"] == encode(fields)
        return scope, route, packet, fresh

    async def receive(self, fields):
        with self.db.tx() as tx:
            receipt = self.record_output(tx, fields)
        await self.confirm_committed(fields, *receipt)

    async def confirm_committed(self, fields, scope, route, packet, fresh):
        # Commit the peer receipt and any device result before acknowledging output.
        eid = route["eventId"]
        if fresh:
            self.outputs.append((route, packet))
        if packet.get("method") == "_device/request":
            await self._device(scope, route, packet)
            if packet["params"]["operation"] == "session.start" and not self.repeat:
                # Replay the exact reverse RPC over Redis. The operation receipt must be reused.
                self.repeat = packet["params"]["operationId"]
                await self.bus.redis.xadd(self.stream, fields)
        if packet.get("id") == "hold-ack":
            if self.lost is None:
                self.lost = eid
                return
            assert eid == self.lost and not fresh
            self.recovered = True
        if "sequence" in route:
            assert await self.bus.confirm_output(route)

    async def until(self, done, timeout=25):
        end = time.monotonic() + timeout
        while not done():
            if self.errors:
                raise self.errors[0]
            if time.monotonic() >= end:
                raise AssertionError(f"missing ACP output, last={self.outputs[-3:]}, pending={list(self.script)}")
            for _, rows in await self.bus.redis.xread({self.stream: self.cursor}, block=200, count=1):
                for pos, fields in rows:
                    await self.receive(fields)
                    self.cursor = pos

    async def request(self, scope, eid, method, params, **route):
        start = len(self.outputs)
        await self.send(scope, eid, dict(id=eid, method=method, params=params), **route)
        await self.until(lambda: any(p.get("id") == eid for _, p in self.outputs[start:]))
        envelope, packet = self.outputs[-1]
        assert envelope["scope"] == scope.wire()
        return packet

    def updates(self, scope, turn):
        return [p["params"]["update"] for route, p in self.outputs if route["scope"] == scope.wire()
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
            return [p["params"] for route, p in self.outputs[start:] if route["scope"] == scope.wire()
                    and p.get("method") == "_session/state_update"]
        await self.until(lambda: len(states()) == 2)
        running, idle = states()
        assert running["update"]["state"] == "running" and idle["update"]["state"] == "idle"
        turn = running["_meta"]["turnId"]
        assert idle["_meta"]["turnId"] == turn and idle["update"]["stopReason"] == "end_turn"
        updates = self.updates(scope, turn)
        assert "".join(u["content"]["text"] for u in updates if u["sessionUpdate"] == "agent_message_chunk") == expected


@asynccontextmanager
async def local_client(tmp_path, store, role="all", *, sql=False, concurrency=8, lease_seconds=30):
    """Run the actual worker with a throwaway PG, private Redis, and the Mongo test database."""
    async with AsyncExitStack() as stack:
        pg = pgserver.get_server(tmp_path / "pgdata")
        stack.callback(pg.cleanup)
        db = Database(pg.get_uri())
        stack.callback(db.close)
        port = local_port()
        server = redislite.Redis(serverconfig={"bind": "127.0.0.1", "port": str(port)})
        stack.callback(server.shutdown)
        server.ping()
        url = f"redis://127.0.0.1:{port}"
        client = await stack.enter_async_context(redis.Redis.from_url(url, decode_responses=True))
        peer = MockClient(db, client)
        http = await asyncio.start_server(peer.http, "127.0.0.1", 0)
        await stack.enter_async_context(http)
        base = f"http://127.0.0.1:{http.sockets[0].getsockname()[1]}"
        env = {k: v for k, v in os.environ.items() if not k.startswith("BOX_CLOUD_")}
        env.update(BOX_CLOUD_BIND="127.0.0.1", BOX_CLOUD_SHARDS="1", BOX_CLOUD_OUTPUT_ACK="on",
                   BOX_CLOUD_LEASE_SECONDS=str(lease_seconds),
                   BOX_CLOUD_DATABASE_URL=pg.get_uri(), BOX_CLOUD_REDIS_URL=url, BOX_CLOUD_DRAIN_SECONDS="3",
                   BOX_CLOUD_LOG_BACKEND="sql" if sql else "mongo", BOX_CLOUD_CONCURRENCY=str(concurrency),
                   BOX_CLOUD_BACKEND_URL=base, BOX_CLOUD_SERVICE_TOKEN="test-service", BOX_CLOUD_MEMORY="on",
                   BOX_CLOUD_MODEL_URL=base + "/v1", BOX_CLOUD_MODEL_KEY="mock-model", BOX_CLOUD_MODEL="mock",
                   NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost")
        if not sql:
            env.update(BOX_CLOUD_MONGO_URI=os.environ["BOX_CLOUD_TEST_MONGO_URI"],
                       BOX_CLOUD_MONGO_DATABASE=store._heads.database.name)

        async def stop(process):
            if process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), 10)
                except asyncio.TimeoutError:
                    process.kill()
                    await process.wait()
            assert process.returncode == 0

        async def spawn(role="all"):
            probe = local_port()
            settings = dict(env, BOX_CLOUD_PORT=str(probe), BOX_CLOUD_ROLE=role)
            if role in {"relay", "publisher", "receiver"}:
                for key in ("MONGO_URI", "MONGO_DATABASE", "SERVICE_TOKEN", "BACKEND_URL",
                            "MODEL_URL", "MODEL_KEY", "MODEL"):
                    settings.pop("BOX_CLOUD_" + key, None)
            process = await asyncio.create_subprocess_exec(sys.executable, "-m", "box_agent.cloud", env=settings)
            process.probe_port = probe
            stack.push_async_callback(stop, process)
            await healthy(probe, process)
            return process

        async def restart(role="all"):
            if hasattr(peer, "worker"):
                await stop(peer.worker)
            peer.worker = await spawn(role)
            return peer.worker

        peer.spawn = spawn
        peer.stop = stop
        peer.restart = restart
        await restart(role)
        yield peer
        assert not peer.errors, peer.errors
        assert not peer.script, peer.script
