"""Exercise the public service command and private runner lifecycle on Linux."""
import asyncio
import os
import signal
import sys
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from box_agent.cloud.supervisor import process_budget
from mock_client import local_client
from test_mongo_log import store as store


def children(pid):
    path = Path(f"/proc/{pid}/task/{pid}/children")
    return {int(value) for value in path.read_text().split()}


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux" or process_budget() < 2, reason="requires Linux and two workers")
async def test_one_instance_replaces_failed_runner_and_keeps_serving(tmp_path, store, scope):
    # A final client frame can precede lease release. Exercise recovery even
    # when the killed process still owns that session, within the mock timeout.
    async with local_client(tmp_path, store, concurrency=5, lease_seconds=4) as client:
        parent = client.worker
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{parent.probe_port}", trust_env=False) as http:
            async def metrics():
                return (await http.get("/metrics")).raise_for_status().json()

            initial = await metrics()
            assert initial["worker_concurrency"] == 5
            assert initial["workers_ready"] == initial["worker_processes"] == 2
            await client.prompt(scope, "first", "remember maple", "ok")
            for restarts, fault in enumerate((signal.SIGKILL, signal.SIGSTOP), 1):
                before = children(parent.pid)
                assert len(before) == 2
                victim = min(before)
                os.kill(victim, fault)
                for _ in range(150):
                    if (await http.get("/ready")).status_code == 503:
                        break
                    await asyncio.sleep(.05)
                else:
                    pytest.fail("missing child was reported ready")
                assert (await http.get("/live")).is_success
                for _ in range(240):
                    current = await metrics()
                    if current["worker_restarts"] == restarts and current["workers_ready"] == 2:
                        break
                    await asyncio.sleep(.2)
                else:
                    pytest.fail(f"worker did not recover: {current}")
                after = children(parent.pid)
                assert len(after) == 2 and before - after == {victim}
                assert current["worker_concurrency"] == 5 and (await http.get("/ready")).is_success
                await client.prompt(scope, f"follow-{restarts}", "recall", "maple")
                assert "remember maple" in str(client.requests[-1])
            assert current["worker_timeouts"] == 1
            await client.stop(parent)
            assert all(not Path(f"/proc/{child}").exists() for child in after)


@pytest.mark.asyncio
async def test_five_slots_admit_only_five_slow_model_calls_across_runners(tmp_path, store, scope):
    capacity = 5
    sessions = [f"capacity-{i}" for i in range(2 * capacity + 1)]
    async with local_client(tmp_path, store, concurrency=capacity) as client:
        client.model_gate.clear()
        try:
            for key in sessions:
                client.script.append("ok")
                await client.send(replace(scope, session_id=key, user_id=key), dict(
                    id=key, method="session/prompt", params=dict(sessionId=key,
                        prompt=[dict(type="text", text=key)], _meta=dict(turnId=key))))
            await client.until(lambda: len(client.requests) >= capacity)
            async with httpx.AsyncClient(trust_env=False) as http:
                for _ in range(30):
                    reply = await http.get(f"http://127.0.0.1:{client.worker.probe_port}/metrics")
                    metrics = reply.raise_for_status().json()
                    if metrics.get("active", 0) >= capacity:
                        break
                    await asyncio.sleep(.1)
            assert metrics["worker_concurrency"] == metrics["active"] == capacity
            # Give the other accepted sessions time to contend for a slot
            # while all admitted model requests are still waiting for bytes.
            await asyncio.sleep(.3)
            assert len(client.requests) == capacity
            assert not any("result" in p or "error" in p for _, p in client.outputs)
        finally:
            client.model_gate.set()
        await client.until(lambda: sum("result" in p or "error" in p for _, p in client.outputs) >= len(sessions))
        await client.until(client.all_sent)
        assert len(client.requests) == len(sessions)
        replies = [(r, p) for r, p in client.outputs if "result" in p or "error" in p]
        assert sorted(p["id"] for _, p in replies) == sorted(sessions)
        for owner, packet in replies:
            assert owner.user_id == owner.session_id == packet["id"]
            assert packet["result"]["stopReason"] == "end_turn"
            assert packet["result"]["_meta"]["turnId"] == packet["id"]
