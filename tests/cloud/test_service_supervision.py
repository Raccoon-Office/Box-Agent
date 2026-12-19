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
async def test_five_slots_hold_at_most_ten_slow_model_calls_across_runners(tmp_path, store, scope):
    async with local_client(tmp_path, store, concurrency=5) as client:
        client.model_gate.clear()
        try:
            for i in range(11):
                key = f"capacity-{i}"
                client.script.append("ok")
                await client.send(replace(scope, session_id=key), key, dict(
                    id=key, method="session/prompt", params=dict(sessionId=key,
                        prompt=[dict(type="text", text=key)], _meta=dict(turnId=key))))
            await client.until(lambda: len(client.requests) >= 10)
            async with httpx.AsyncClient(trust_env=False) as http:
                for _ in range(30):
                    reply = await http.get(f"http://127.0.0.1:{client.worker.probe_port}/metrics")
                    metrics = reply.raise_for_status().json()
                    if metrics.get("waiting_model", 0) >= 10:
                        break
                    await asyncio.sleep(.1)
            assert metrics["worker_concurrency"] == 5
            assert metrics["active"] == metrics["waiting_model"] == len(client.requests) == 10
        finally:
            client.model_gate.set()
        await client.until(lambda: sum("result" in p for _, p in client.outputs) == 11)
        assert len(client.requests) == 11
