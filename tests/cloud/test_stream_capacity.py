"""ACP deltas flow while the session holds its slot until settlement."""
import asyncio
import json
from dataclasses import replace

import pytest

from box_agent.cloud.application import AssistantApplication
from box_agent.cloud.worker import Worker
from box_agent.schema import StreamEvent
from test_acp_exchange import packets, send
from test_grant_capacity import terminal
from test_remote_wait_service import until
from test_reverse_acp import SupportingServices
from test_runtime import Model, host


class StreamingModel(Model):
    def __init__(self):
        super().__init__()
        self.begin = asyncio.Event()
        self.more = asyncio.Event()
        self.finish = asyncio.Event()
        self.finishing = asyncio.Event()
        self.closed = asyncio.Event()

    async def generate_stream(self, *, messages, **kwargs):
        question = next(m.content for m in reversed(messages) if m.content in ("question-1", "question-2"))
        self.requests.append(question)
        if question == "question-2":
            yield StreamEvent(type="text", delta="peer")
            yield StreamEvent(type="finish", finish_reason="stop")
            return
        try:
            await self.begin.wait()
            heartbeat = StreamEvent(type="activity", activity={"protocol": "agent_activity_v1",
                                                              "phase": "provider_stream"})
            yield heartbeat
            yield StreamEvent(type="text", delta="first ")
            await self.more.wait()
            yield heartbeat
            yield StreamEvent(type="text", delta="second ")
            yield StreamEvent(type="text", delta="third")
            await self.finish.wait()
            self.finishing.set()
            yield StreamEvent(type="finish", finish_reason="stop")
        finally:
            self.closed.set()


def body(db, scope):
    chunks = []
    for packet in packets(db):
        if packet.get("method") != "session/update" or packet["params"]["sessionId"] != scope.session_id:
            continue
        params = packet["params"]
        update = params["update"]
        if update["sessionUpdate"] == "agent_message_chunk":
            assert params["_meta"]["turnId"] == "T1"
            chunks.append(update["content"]["text"])
    return "".join(chunks)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["resume", "stream_stop", "stop", "takeover_stop", "takeover"])
async def test_stream_holds_its_slot_through_cancellation_and_takeover(db, scope, outcome):
    api, model = SupportingServices(db), StreamingModel()
    peer = replace(scope, tenant_id="peer-tenant", user_id="peer", session_id="peer")
    worker = Worker(AssistantApplication(api, host(db, model)), concurrency=1,
                    tenant_concurrency=1, grant_slots=0, drain_seconds=1)
    serving = asyncio.create_task(worker.serve(None))
    try:
        send(db, scope, 1)
        worker.offer(scope.key)
        await until(lambda: model.requests == ["question-1"])
        lease, = worker._running.values()
        assert lease.scope == scope
        send(db, peer, 2)
        worker.offer(peer.key)

        model.begin.set()
        await until(lambda: body(db, scope) == "first ")
        expected = "first "
        if outcome != "stream_stop":
            model.more.set()
            expected += "second third"
            await until(lambda: body(db, scope) == expected)
        # The peer has been queued throughout multiple asynchronous reads
        # and a timed flush. Only the first session may enter the model.
        assert model.requests == ["question-1"] and worker.free == 0
        assert db.reserve("contender", 30, sid=scope.key) is None
        assert not any("result" in p for p in packets(db))
        with db.tx() as tx:
            rows = tx.execute("SELECT body FROM agent_session_events WHERE sid=?", lease.key)
            assert not any(json.loads(row["body"])["record"]["type"] == "turn/end" for row in rows)

        cancel = dict(jsonrpc="2.0", method="session/cancel", params={"sessionId": scope.session_id})
        interrupted = outcome in ("stream_stop", "stop")
        takeover = outcome in ("takeover_stop", "takeover")
        if interrupted:
            send(db, scope, 3, cancel, turnId="T1")
            worker.offer(scope.key, control=True)
            assert await terminal(db, 1) == "cancelled"
            assert not model.finish.is_set()
        else:
            if takeover:
                db.renew(lease, -1)
                replacement = db.reserve("replacement", 60, sid=scope.key)
                assert replacement.scope == scope and replacement.epoch > lease.epoch
                recovered = db.start(replacement, 1)
                assert recovered.attempt == 2
            model.finish.set()
            await asyncio.wait_for(model.finishing.wait(), 3)

        assert await terminal(db, 2) == "end_turn"
        await until(lambda: not worker._running)
        assert model.closed.is_set()
        if takeover:
            db.check(replacement)
            assert not any(p.get("id") == "web/1" for p in packets(db))
            assert body(db, scope) == expected
            assert model.requests == ["question-1", "question-2"]
            if outcome == "takeover_stop":
                # Exercise both a stop at the new owner and an unassisted recovery.
                send(db, scope, 3, cancel, turnId="T1")
            successor = AssistantApplication(api, host(db, model))
            try:
                await successor.process(recovered)
            finally:
                successor.runtime.cache.evict(all_logs=True)
                db.release(replacement)
        # A visible draft makes replay unsafe even without an explicit stop.
        assert model.requests == ["question-1", "question-2"]
        assert body(db, scope) == expected
        cancelled = interrupted or outcome == "takeover_stop"
        if outcome == "takeover":
            assert packets(db)[-1]["error"]["code"] == -32603
        else:
            assert await terminal(db, 1) == ("cancelled" if cancelled else "end_turn")
        frames = [e for e in db.unsent(100) if e["scope"] == scope.wire()]
        assert [e["sequence"] for e in frames] == list(range(1, len(frames) + 1))
        assert sum(e.get("boundary") == "start" for e in frames) == 1
        assert frames[-1]["packet"]["id"] == "web/1"
        final = [p["id"] for p in packets(db) if "result" in p or "error" in p]
        assert final == (["web/2", "web/1"] if takeover else ["web/1", "web/2"])
    finally:
        model.begin.set()
        model.more.set()
        model.finish.set()
        worker.stopping.set()
        await asyncio.wait_for(serving, 5)
        await api.close()
