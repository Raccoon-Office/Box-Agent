"""Exercise the session limit through the real model, device tool and reverse ACP path."""
import asyncio
from dataclasses import replace

import pytest

from box_agent.cloud.application import AssistantApplication
from box_agent.cloud.contracts import Lease
from box_agent.cloud.rpc import CloudACPConnection
from box_agent.cloud.worker import Worker
from test_acp_exchange import packets, send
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
async def test_device_wait_holds_its_slot_and_reply_is_fenced_by_original_lease(db, scope, outcome):
    another_call = asyncio.Event()

    class ObservedModel(Model):
        async def generate_stream(self, **kwargs):
            if self.requests:
                another_call.set()
            async for event in super().generate_stream(**kwargs):
                yield event

    api, model = SupportingServices(db), ObservedModel()
    model.responses = [discover(), "primary reply", "peer reply"] if outcome == "resume" else [discover(), "peer reply"]
    peer = replace(scope, tenant_id="another-tenant", user_id="peer", session_id="peer")
    worker = Worker(AssistantApplication(api, host(db, model)), concurrency=1,
                    tenant_concurrency=1, grant_slots=0, drain_seconds=1)
    serving = asyncio.create_task(worker.serve(None))
    try:
        send(db, scope, 1)
        worker.offer(scope.key)
        request = await outbound(db, "_device/request")
        assert request["params"]["operation"] == "list"
        with db.tx() as tx:
            call = tx.one("SELECT rid,epoch FROM agent_acp_calls WHERE sid=? AND rpc=?", scope.key, request["id"])
        lease = Lease(scope, worker.name, call["epoch"])

        send(db, peer, 2)
        worker.offer(peer.key)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(another_call.wait(), .15)
        assert worker.free == 0 and len(model.requests) == 1
        assert db.reserve("contender", 30, sid=scope.key) is None
        # A reply with the right RPC id in the wrong session cannot settle the tool.
        answer(db, peer, 3, request, {"devices": []})
        with db.tx() as tx:
            assert tx.one("SELECT 1 FROM agent_acp_calls WHERE sid=? AND rpc=? AND reply IS NULL",
                          scope.key, request["id"])
            assert tx.one("SELECT 1 FROM agent_sessions WHERE sid=? AND owner=? AND epoch=?",
                          scope.key, lease.worker, lease.epoch)

        answer(db, scope, 4, request, directory())
        answer(db, scope, 5, request, {"devices": []})
        # Deliver the stop or transfer before the original coroutine can
        # consume the committed reply. Neither may start another inference.
        assert not any(p.get("id") == "web/1" for p in packets(db))
        cancel = dict(jsonrpc="2.0", method="session/cancel", params={"sessionId": scope.session_id})
        if outcome == "stop":
            send(db, scope, 6, cancel, turnId="T1")
            worker.offer(scope.key, control=True)
            assert await terminal(db, 1) == "cancelled"
        elif outcome == "takeover":
            db.renew(lease, -1)
            replacement = db.reserve("replacement", 30, sid=scope.key)
            assert replacement.scope == scope and replacement.epoch > lease.epoch
            recovered = db.start(replacement, 1)
            assert recovered.run_id == call["rid"] and recovered.attempt == 2
            operation = request["params"]["operationId"]
            assert await CloudACPConnection(db, recovered).recover(operation) == directory()

        assert await terminal(db, 2) == "end_turn"
        await until(lambda: not worker._running)
        assert "question-2" in str(model.requests[-1][0])
        if outcome == "takeover":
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
            assert any(m.role == "tool" and "云沙盒" in str(m.content) for m in model.requests[1][0])
        assert len(model.requests) == (3 if outcome == "resume" else 2)
        output = packets(db)
        order = ["web/2", "web/1"] if outcome == "takeover" else ["web/1", "web/2"]
        assert [p["id"] for p in output if "result" in p] == order
        assert [p for p in output if p.get("method") == "_device/request"] == [request]
    finally:
        worker.stopping.set()
        await asyncio.wait_for(serving, 5)
        await api.close()
