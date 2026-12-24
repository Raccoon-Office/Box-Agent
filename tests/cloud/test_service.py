"""Exercise a manual retry and follow-up after losing the first service process."""
import asyncio
import json
import signal
from dataclasses import replace

import pytest

from mock_client import local_client
from test_mongo_log import store as store
from tests.cloud.conftest import directory


@pytest.mark.asyncio
@pytest.mark.parametrize(("reverse", "device_status"), [(False, "completed"), (True, "failed")])
async def test_lost_process_requires_a_new_turn(tmp_path, store, scope, reverse, device_status):
    peer = replace(scope, user_id="other", session_id="peer")
    async with local_client(tmp_path, store, reverse=reverse, concurrency=2, lease_seconds=4) as client:
        first, second = client.worker, await client.spawn()

        async def send(turn, text, target=scope):
            await client.send(target, dict(id=f"client/{turn}", method="session/prompt", params=dict(
                sessionId=target.session_id, _meta={"turnId": turn}, prompt=[{"type": "text", "text": text}])))

        def replies():
            return [p["id"] for owner, p in client.outputs if owner == scope and "stopReason" in p.get("result", {})]

        client.model_gate.clear()
        client.script.append("must never be sent")
        await send("m1", "initial user input")
        await client.until(lambda: len(client.requests) == 1)
        _, _, reader = client.links.pop(scope.key)
        first.expected_exit = -signal.SIGKILL
        first.kill()
        await asyncio.wait_for(first.wait(), 10)
        await asyncio.wait_for(reader, 10)
        client.model_gate.set()
        await client.wait_unbound(scope)
        client.worker = second
        assert len(client.requests) == 1 and not client.outputs
        await client.bind(scope, second)
        resumed = await client.request(scope, "resume", "session/resume", {"sessionId": scope.session_id})
        assert "result" in resumed
        assert len(client.requests) == 1
        client.script.extend([[("device_list", {})], "peer reply", "cloud reply"])
        await send("retry", "retry user input")
        _, owner, packet = await asyncio.wait_for(client.incoming.get(), 15)
        while packet.get("method") != "_device/request":
            await client.receive(owner, packet)
            _, owner, packet = await asyncio.wait_for(client.incoming.get(), 10)
        assert owner == scope
        params = packet["params"]
        assert params["operation"] == "list" and params["version"] == 1 and "args" in params
        assert not await client.check_authority(scope, "wrong-id", params["operationId"])
        assert await client.check_authority(scope, packet["id"], params["operationId"])

        # Keep the reverse request pending while the same service completes a second conversation.
        await send("peer", "a different session", peer)
        await client.until(lambda: any(p.get("id") == "client/peer" and p["result"]["stopReason"] == "end_turn"
                                       for _, p in client.outputs))
        assert not replies()
        reply = ({"result": directory()} if device_status == "completed"
                 else {"error": {"code": -32003, "message": "device listing denied"}})
        await client.send(scope, dict(id=packet["id"], **reply))
        await client.until(lambda: replies() == ["client/retry"])
        assert any(u["sessionUpdate"] == "tool_call_update" and u["status"] == device_status
                   for u in client.updates(scope, "retry"))
        with client.db.tx() as tx:
            runs = tx.execute("SELECT attempt,state FROM agent_runs WHERE sid=?", scope.key).fetchall()
            assert len(runs) == 2 and all(run["attempt"] == 1 for run in runs)
            assert {run["state"] for run in runs} == {"interrupted", "completed"}
        assert not any(op["method"].startswith(("device.", "session.")) for op in client.support)
        client.script.append("last reply")
        await send("m2", "follow up")
        await client.until(lambda: replies() == ["client/retry", "client/m2"])
        last = json.dumps(client.requests[-1])
        assert last.count("retry user input") == 1 and "cloud reply" in last and "follow up" in last
        assert "a different session" not in last and "must never be sent" not in last
        await client.until(client.all_sent)


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True])
async def test_running_prompt_accepts_injection_withdrawal_and_stop_over_real_ipc(tmp_path, store, scope, reverse):
    async with local_client(tmp_path, store, reverse=reverse, concurrency=4) as client:
        client.model_gate.clear()
        client.script.append("must not finish")
        await client.send(scope, dict(id="prompt", method="session/prompt", params=dict(
            sessionId=scope.session_id, _meta={"turnId": "turn"}, prompt=[{"type": "text", "text": "wait"}])))
        await client.until(lambda: len(client.requests) == 1)
        params = dict(sessionId=scope.session_id, injectionId="extra")
        await client.request(scope, "add", "_inject", dict(params, text="more"), turnId="turn")
        await client.request(scope, "undo", "_cancel_inject", params, turnId="turn")
        await client.send(scope, dict(method="session/cancel", params={"sessionId": scope.session_id}),
                          turnId="turn")
        await client.until(lambda: any(p.get("id") == "prompt" for _, p in client.outputs), timeout=6)
        replies = {p["id"]: p["result"] for _, p in client.outputs if "result" in p}
        assert replies["add"]["ok"] and replies["undo"]["ok"]
        assert replies["prompt"]["stopReason"] == "cancelled"
        assert len(client.requests) == 1
        client.model_gate.set()
