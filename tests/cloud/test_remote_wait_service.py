"""Exercise foreground capacity through the real model, device tool and reverse ACP path."""
import asyncio
from dataclasses import replace

import pytest

from box_agent.cloud.application import AssistantApplication
from box_agent.cloud.contracts import Lease
from box_agent.cloud.rpc import RedisACPConnection
from box_agent.cloud.worker import Worker
from test_acp_relay import packets, send
from test_grant_capacity import terminal
from test_reverse_acp import SupportingServices, answer, outbound
from test_runtime import Model, discover, host
from tests.cloud.conftest import directory


async def until(predicate):
    async def poll():
        while not predicate():
            await asyncio.sleep(.01)

    await asyncio.wait_for(poll(), 6)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["resume", "stop", "takeover"])
async def test_device_reply_needs_foreground_capacity_and_the_original_lease(db, scope, monkeypatch, outcome):
    api, model = SupportingServices(db), Model()
    model.responses = [discover(), "peer reply", "primary reply"]
    peer = replace(scope, tenant_id="another-tenant", session_id="peer")
    runtime = host(db, model)
    worker = Worker(AssistantApplication(api, runtime), role="runner", concurrency=1,
                    tenant_concurrency=1, grant_slots=0, drain_seconds=1)
    peer_ready, release_peer = asyncio.Event(), asyncio.Event()
    run = runtime.run

    async def hold_peer_after_inference(executor):
        result = await run(executor)
        if executor.batch.lease.scope == peer:
            # Hold the foreground slot locally. A remote model wait could lend it again.
            peer_ready.set()
            await release_peer.wait()
        return result

    monkeypatch.setattr(runtime, "run", hold_peer_after_inference)
    serving = asyncio.create_task(worker.serve(None))
    try:
        send(db, scope, 1)
        request = await outbound(db, "_device/request")
        assert request["params"]["operation"] == "list"
        route, = [e for e in db.unsent(100) if e["packet"].get("id") == request["id"]]
        lease = Lease(scope, worker.name, route["ownerEpoch"])

        send(db, peer, 2)
        await asyncio.wait_for(peer_ready.wait(), 6)
        assert len(model.requests) == 2 and "question-2" in str(model.requests[1][0])
        assert worker.stats["waiting_tool"] == 1 and worker.stats["tool_yields"] >= 1
        assert db.claim("contender", 30) is None
        # A reply with the right RPC id in the wrong session cannot settle the tool.
        answer(db, peer, 3, request, {"devices": []})
        with db.tx() as tx:
            assert tx.one("SELECT 1 FROM agent_acp_calls WHERE sid=? AND rpc=? AND reply IS NULL",
                          scope.key, request["id"])
            assert tx.one("SELECT 1 FROM agent_sessions WHERE sid=? AND owner=? AND epoch=?",
                          scope.key, lease.worker, lease.epoch)

        answer(db, scope, 4, request, directory())
        answer(db, scope, 5, request, {"devices": []})
        await until(lambda: lease in worker._resuming)
        assert worker.stats["resuming"] == 1 and not worker._resuming[lease].is_set()
        assert len(model.requests) == 2
        assert not any(p.get("id") == "web/1" for p in packets(db))

        cancel = dict(jsonrpc="2.0", method="session/cancel", params={"sessionId": scope.session_id})
        if outcome == "stop":
            # A user stop must interrupt the ticket without waiting for the busy peer.
            send(db, scope, 6, cancel, turnId="T1")
            assert await terminal(db, 1) == "cancelled"
            assert len(model.requests) == 2
        elif outcome == "takeover":
            # Expire only the original owner while its capacity ticket is outstanding.
            db.renew(lease, -1)
            replacement = db.claim("replacement", 30)
            assert replacement.scope == scope and replacement.epoch > lease.epoch
            recovered = db.start(replacement, 1)
            assert recovered.run_id == route["runId"] and recovered.attempt == 2
            operation = request["params"]["operationId"]
            assert await RedisACPConnection(db, recovered).recover(operation) == directory()

        release_peer.set()
        assert await terminal(db, 2) == "end_turn"
        await until(lambda: not worker._running)
        if outcome == "takeover":
            assert len(model.requests) == 2
            assert not any(p.get("id") == "web/1" for p in packets(db))
            db.check(replacement)
            send(db, scope, 6, cancel, turnId="T1")
            successor = AssistantApplication(api, host(db, Model()))
            try:
                await successor.process(recovered)
                assert not successor.runtime.llm.requests
            finally:
                successor.runtime.cache.evict(all_logs=True)
                db.release(replacement)
            assert await terminal(db, 1) == "cancelled"
        elif outcome == "resume":
            assert await terminal(db, 1) == "end_turn"
            assert len(model.requests) == 3
            assert any(m.role == "tool" and "云沙盒" in str(m.content) for m in model.requests[2][0])
        output = packets(db)
        order = ["web/1", "web/2"] if outcome == "stop" else ["web/2", "web/1"]
        assert [p["id"] for p in output if "result" in p] == order
        assert [p for p in output if p.get("method") == "_device/request"] == [request]
        assert not worker._resuming and not worker.stats["waiting_tool"]
    finally:
        release_peer.set()
        worker.stopping.set()
        await asyncio.wait_for(serving, 5)
        await api.close()
