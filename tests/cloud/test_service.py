"""Process boundary test with real workers, Redis and Postgres, and simulated peers."""
import asyncio
import json
import os
import socket
import sys
import time
from uuid import uuid4

import httpx
import pytest

from box_agent.cloud.contracts import Scope
from box_agent.cloud.database import Database
from box_agent.cloud.transport import EventSource
from tests.cloud.conftest import directory

pgserver = pytest.importorskip("pgserver")
redislite = pytest.importorskip("redislite")
redis = pytest.importorskip("redis.asyncio")


def local_port():
    with socket.socket() as port:
        port.bind(("127.0.0.1", 0))
        return port.getsockname()[1]


class Peers:
    def __init__(self):
        self.requests = []
        self.operations = []
        self.slow = asyncio.Event()
        self.release = asyncio.Event()

    async def respond(self, reader, writer):
        try:
            header = await reader.readuntil(b"\r\n\r\n")
            content_length = next(line.split(b":")[1] for line in header.lower().splitlines()
                                  if line.startswith(b"content-length:"))
            payload = json.loads(await reader.readexactly(int(content_length)))
            if header.startswith(b"POST /internal/assistant/v1/operations "):
                self.operations.append(payload)
                info = {"context.get": {}, "memory.snapshot": {"enabled": False}}.get(payload["method"], {})
                raw = json.dumps(dict(schemaVersion=1, operationId=payload["operationId"],
                                      scope=payload["scope"], result=info))
                mime = "application/json"
            else:
                self.requests.append(payload)
                if len(self.requests) == 1:
                    self.slow.set()
                    await self.release.wait()
                delta = {"role": "assistant", "content": "cloud reply"}
                reason = "stop"
                if len(self.requests) == 2:
                    delta = {"role": "assistant", "tool_calls": [{
                        "index": 0, "type": "function", "id": "query",
                        "function": {"name": "device_list", "arguments": "{}"},
                    }]}
                    reason = "tool_calls"
                raw = ""
                for chunk, why in ((delta, None), ({}, reason)):
                    choice = dict(index=0, delta=chunk, finish_reason=why)
                    item = dict(id="test", object="chat.completion.chunk", created=1, model="mock", choices=[choice])
                    raw += "data: " + json.dumps(item) + "\n\n"
                raw += "data: [DONE]\n\n"
                mime = "text/event-stream"
            writer.write(f"HTTP/1.1 200 OK\r\nContent-Type: {mime}\r\nContent-Length: {len(raw)}\r\n"
                         "Connection: close\r\n\r\n".encode() + raw.encode())
            await writer.drain()
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()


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


@pytest.mark.asyncio
@pytest.mark.parametrize("device_status", ["completed", "failed"])
async def test_worker_process_failover_and_followup(tmp_path, device_status):
    port = local_port()
    server = redislite.Redis(serverconfig={"bind": "127.0.0.1", "port": str(port)})
    server.ping()
    pg = pgserver.get_server(tmp_path / "pgdata")
    db = Database(pg.get_uri())
    peers = Peers()
    http = await asyncio.start_server(peers.respond, "127.0.0.1", 0)
    base = "http://127.0.0.1:" + str(http.sockets[0].getsockname()[1])
    url = f"redis://127.0.0.1:{port}"
    client = redis.Redis.from_url(url, decode_responses=True)
    transport = EventSource(client, db, shards=1)
    scope = Scope("org", "u", "ws", "s")
    peer = Scope("org", "u", "ws", "peer")
    workers = []

    # Run this same crash test against a real log replica set when supplied.
    mongo_uri = os.getenv("BOX_CLOUD_TEST_MONGO_URI")
    log_db = "cloud_service_test_" + uuid4().hex

    async def spawn():
        probe = local_port()
        concurrency = "4" if device_status == "completed" else "2"
        env = dict(os.environ, BOX_CLOUD_PORT=str(probe), BOX_CLOUD_CONCURRENCY=concurrency, BOX_CLOUD_LEASE_SECONDS="4",
                   BOX_CLOUD_SHARDS="1", BOX_CLOUD_DATABASE_URL=pg.get_uri(), BOX_CLOUD_REDIS_URL=url,
                   BOX_CLOUD_BACKEND_URL=base, BOX_CLOUD_SERVICE_TOKEN="test", BOX_CLOUD_MODEL_URL=base + "/v1",
                   BOX_CLOUD_MODEL="mock", BOX_CLOUD_MODEL_KEY="local-test", BOX_CLOUD_DRAIN_SECONDS="3")
        env["BOX_CLOUD_LOG_BACKEND"] = "mongo" if mongo_uri else "sql"
        env["BOX_CLOUD_OUTPUT_ACK"] = "on"
        if mongo_uri:
            env.update(BOX_CLOUD_MONGO_URI=mongo_uri, BOX_CLOUD_MONGO_DATABASE=log_db)
        process = await asyncio.create_subprocess_exec(sys.executable, "-m", "box_agent.cloud",
                                                       env=env, stdout=asyncio.subprocess.PIPE)
        workers.append(process)
        await healthy(probe, process)
        return process

    async def send(eid, text, target=scope):
        return await transport.enqueue_packet(
            dict(scope=target.wire(), eventId=eid, agentKind="assistant", payerKey="personal"),
            {"jsonrpc": "2.0", "id": f"client/{eid}", "method": "session/prompt",
             "params": {"sessionId": target.session_id, "_meta": {"turnId": eid},
                        "prompt": [{"type": "text", "text": text}]}})

    events = []
    cursor = "0-0"
    reverse_id = None

    async def answer_devices():
        reply = ({"result": directory()} if device_status == "completed"
                 else {"error": {"code": -32003, "message": "device listing denied"}})
        await transport.enqueue_packet(
            dict(agentKind="assistant", source="system", scope=scope.wire(), eventId="list-ack"),
            dict(jsonrpc="2.0", id=reverse_id, **reply))

    async def replies(count):
        nonlocal reverse_id, cursor
        until = time.monotonic() + 25
        while time.monotonic() < until:
            for _, rows in await client.xread({transport.root(0) + ":out": cursor}, block=200):
                for cursor, row in rows:
                    assert set(row) == {"route", "packet"}
                    route, packet = json.loads(row["route"]), json.loads(row["packet"])
                    if "sequence" in route:
                        assert await transport.confirm_output(route)
                    else:
                        assert packet["method"] == "session/update" and "id" not in packet
                    if route["scope"] == peer.wire():
                        # The same process must finish another conversation even
                        # while our first tool is waiting for a reverse RPC.
                        if packet.get("id") == "client/peer":
                            assert packet["result"]["stopReason"] == "end_turn"
                            await answer_devices()
                        continue
                    assert route["scope"] == scope.wire() and route["agentKind"] == "assistant"
                    if packet.get("method") == "_device/request":
                        assert reverse_id is None and packet["jsonrpc"] == "2.0"
                        assert route["runId"] and route["ownerEpoch"] > 0 and route["deadlineAtMs"] > 0
                        reverse_id = packet["id"]
                        params = packet["params"]
                        assert await transport.check_authority(scope, route["runId"], route["ownerEpoch"],
                                                               params["operationId"])
                        assert params["operation"] == "list" and params["version"] == 1
                        assert params["sessionId"] == scope.session_id and params["operationId"] and "args" in params
                        await send("peer", "a different session", peer)
                    else:
                        events.append(packet)
            if sum("result" in e for e in events) >= count:
                return events
        pytest.fail(f"missing reply, events={events}, requests={len(peers.requests)}")

    try:
        first = await spawn()
        await send("m1", "initial user input")
        await asyncio.wait_for(peers.slow.wait(), 15)
        second = await spawn()
        assert len(peers.requests) == 1
        first.kill()
        await first.wait()
        peers.release.set()
        events = await replies(1)
        assert [e["id"] for e in events if "result" in e] == ["client/m1"]
        updates = [e["params"]["update"] for e in events if e.get("method") == "session/update"]
        assert any(u["sessionUpdate"] == "tool_call_update" and u["status"] == device_status for u in updates)
        with db.tx() as tx:
            run = tx.one("SELECT attempt,state FROM agent_runs WHERE sid=?", scope.key)
            assert run["attempt"] > 1 and run["state"] == "completed"
        assert reverse_id is not None
        assert not any(op["method"].startswith(("device.", "session.")) for op in peers.operations)
        await send("m2", "follow up")
        all_events = await replies(2)
        assert [e["id"] for e in all_events if "result" in e] == ["client/m1", "client/m2"]
        last = json.dumps(peers.requests[-1]["messages"])
        assert last.count("initial user input") == 1 and "cloud reply" in last and "follow up" in last
        assert "a different session" not in last
        second.terminate()
        assert await asyncio.wait_for(second.wait(), 12) == 0
        for worker in workers:
            assert await worker.stdout.read() == b""
    finally:
        peers.release.set()
        for worker in workers:
            if worker.returncode is None:
                worker.kill()
                await worker.wait()
        http.close()
        await http.wait_closed()
        await client.aclose()
        db.close()
        server.shutdown()
        pg.cleanup()
        if mongo_uri:
            from pymongo import MongoClient

            with MongoClient(mongo_uri, timeoutMS=5000) as cleanup:
                cleanup.drop_database(log_db)
