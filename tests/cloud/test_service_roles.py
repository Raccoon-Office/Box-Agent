"""Process boundary and end-to-end latency, including relay, mocked peers and durable output."""
import asyncio
import os
import statistics
import time
from dataclasses import replace

import httpx
import pytest

from mock_client import local_client
from test_mongo_log import store as store


@pytest.mark.asyncio
async def test_independent_relay_serves_real_runners_after_restart(tmp_path, store, scope):
    async with local_client(tmp_path, store, role="relay") as client:
        runner = await client.spawn("runner")
        await client.prompt(scope, "one", "remember maple", "ok")
        await client.stop(runner)
        # The relay must keep accepting while no execution role is available.
        event_id = "gap"
        client.script.append("maple")
        await client.send(scope, event_id, dict(
            id=event_id, method="session/prompt",
            params=dict(sessionId=scope.session_id, prompt=[dict(type="text", text="recall")],
                        _meta=dict(turnId=event_id))))
        for _ in range(100):
            with client.db.tx() as tx:
                row = tx.one("SELECT state FROM agent_inbox WHERE sid=? AND eid=?", scope.key, event_id)
            if row:
                break
            await asyncio.sleep(.05)
        assert row and row["state"] == "pending"
        await client.restart("receiver")
        await client.spawn("publisher")
        await client.spawn("runner")
        await client.until(lambda: any(p.get("id") == event_id for _, p in client.outputs))
        assert "remember maple" in str(client.requests[-1])
        assert not client.script
        await client.prompt(scope, "reverse", "list devices", [("device_list", {})], "listed")
        assert any(p.get("method") == "_device/request" for _, p in client.outputs)
        assert [p.get("id") for _, p in client.outputs if "result" in p] == ["one", "gap", "reverse"]


@pytest.mark.asyncio
@pytest.mark.skipif(not os.getenv("BOX_CLOUD_MOCK_RUNS"), reason="opt-in local ACP process benchmark")
async def test_cold_and_followup_through_redis(tmp_path, store, scope):
    count = int(os.environ["BOX_CLOUD_MOCK_RUNS"])
    assert 8 <= count <= 1000 and count % 8 == 0
    auto = os.getenv("BOX_CLOUD_MOCK_AUTO") == "1"
    runners = 0 if auto else int(os.getenv("BOX_CLOUD_MOCK_RUNNERS", "1"))
    assert auto or runners in (1, 2, 4)
    sql = os.getenv("BOX_CLOUD_MOCK_SQL") == "1"
    async with local_client(tmp_path, store, role="all" if auto else "relay", sql=sql,
                            concurrency=8 if auto else 8 // runners) as client:
        for _ in range(runners):
            await client.spawn("runner")
        for stage in ("cold", "followup"):
            sent, visible, terminal = {}, {}, {}
            inspected = len(client.outputs)
            started = time.monotonic()

            def received(expected):
                nonlocal inspected
                while inspected < len(client.outputs):
                    route, packet = client.outputs[inspected]
                    inspected += 1
                    key = route["scope"]["sessionId"]
                    elapsed = (time.monotonic() - sent[key]) * 1000
                    update = packet.get("params", {}).get("update", {})
                    if update.get("sessionUpdate") == "agent_message_chunk":
                        assert update["content"]["text"] == "reply"
                        visible.setdefault(key, elapsed)
                    if "id" in packet:
                        assert key not in terminal and packet["id"] == f"{stage}-{key}"
                        assert packet["result"]["stopReason"] == "end_turn"
                        terminal[key] = elapsed
                return len(terminal) == expected

            for start in range(0, count, 8):
                for i in range(start, start + 8):
                    key = f"mock-{i}"
                    target = replace(scope, session_id=key)
                    eid = f"{stage}-{key}"
                    client.script.append("reply")
                    sent[key] = time.monotonic()
                    await client.send(target, eid, dict(
                        id=eid, method="session/prompt",
                        params=dict(sessionId=key, prompt=[dict(type="text", text=eid)], _meta=dict(turnId=eid))))
                await client.until(lambda: received(start + 8))
            elapsed = time.monotonic() - started
            assert len(visible) == len(terminal) == count
            assert not client.script
            layout = f"runners={runners}"
            if auto:
                # Sample the process that actually served this stage, outside the timed interval.
                async with httpx.AsyncClient(trust_env=False, timeout=3) as http:
                    response = await http.get(f"http://127.0.0.1:{client.worker.probe_port}/metrics")
                    metrics = response.raise_for_status().json()
                layout = "role=all " + " ".join(f"{key}={metrics[key]}" for key in (
                    "worker_processes", "workers_ready", "worker_concurrency"))
            print(f"local ACP {'sql' if sql else 'mongo'} {stage} {layout} concurrency=8 n={count} "
                  f"runs/s={count/elapsed:.2f} first_p50_ms={statistics.median(visible.values()):.1f} "
                  f"first_p95_ms={sorted(visible.values())[int(count*.95)]:.1f} "
                  f"end_p50_ms={statistics.median(terminal.values()):.1f} "
                  f"end_p95_ms={sorted(terminal.values())[int(count*.95)]:.1f}", flush=True)
