"""Only background reports carry business references in their private 2c route."""
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from box_agent.cloud.application import AssistantApplication
from box_agent.cloud.transport import EventSource
from box_agent.cloud.worker import Worker
from test_acp_relay import packets, send
from test_ask_user import ask, cards
from test_reverse_acp import SupportingServices, callback, delegate
from test_runtime import Model, host
from tests.cloud.fake_backend import FakeBackend


def sources(db):
    rows = db.unsent(100)
    assert all("notification" not in row for row in rows)
    return [row for row in rows if {"operationId", "seq", "triggerEventId"}.intersection(row)]


def test_delivery_receipt_is_not_an_assistant_input(db, scope):
    frame = dict(jsonrpc="2.0", method="_session/event", params={
        "sessionId": scope.session_id, "type": "delivery.updated",
        "payload": {"outputEventId": "event-1", "status": "delivered"},
    })
    with pytest.raises(ValueError, match="invalid ACP notification"):
        send(db, scope, 1, frame, source="system")
    assert db.claim("worker", 30) is None


@pytest.mark.asyncio
async def test_pre_upgrade_delivery_receipt_drains_without_tools_or_reply(db, enqueue):
    api, model = FakeBackend(db, lambda _: pytest.fail("unexpected backend call")), Model()
    worker = Worker(AssistantApplication(api, host(db, model)))
    try:
        enqueue("delivery.updated", outputEventId="legacy", status="delivered")
        assert await worker.once()
        assert not await worker.once()
        assert not model.requests and not db.unsent(1)
    finally:
        await api.close()


@pytest.mark.asyncio
async def test_granted_capabilities_visible_but_recommendation_never_reflected(db, scope):
    def backend(op):
        if op["method"] != "context.get":
            return {}
        return {"assistantCapabilities": ["schedule.draft", "unrecognized"],
                "recommendation": {"eligible": True, "declinable": True, "runId": op["runId"],
                                   "recommendationId": "offer-1", "capabilityId": "schedule.draft",
                                   "title": "untrusted-copy"}}

    api, model = FakeBackend(db, backend), Model()
    worker = Worker(AssistantApplication(api, host(db, model)))
    try:
        send(db, scope, 1)
        send(db, scope, 2)
        assert await worker.once()
        assert not sources(db)
        contents = str([m.content for m in model.requests[0][0]])
        assert "起草定时计划" in contents and "unrecognized" not in contents and "untrusted-copy" not in contents
        assert "offer-1" not in contents and "offer-1" not in str(packets(db))
        assert "offer-1" not in str(db.unsent(100))
        assert all("notification" not in str(packet) for packet in packets(db))
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.asyncio
async def test_question_replay_uses_acp_card_identity_without_route_hint(db, scope):
    api, model = FakeBackend(db, lambda op: {}), Model()
    worker = Worker(AssistantApplication(api, host(db, model)))
    model.responses = [ask()]
    try:
        send(db, scope, 1)
        assert await worker.once()
        card, = cards(db)
        assert not sources(db)
        redis = MagicMock()
        pipeline = redis.pipeline.return_value.__aenter__.return_value
        pipeline.evalsha = MagicMock()
        pipeline.execute = AsyncMock(return_value=[1])
        source = EventSource(redis, db, output_ack=True)
        rows = db.unsent(100)
        await source._publish(rows, retry=False)
        await source._publish(rows, retry=True)
        questions = []
        for call in pipeline.evalsha.call_args_list:
            for pos in range(5, len(call.args), 4):
                packet, route = json.loads(call.args[pos + 2]), json.loads(call.args[pos + 3])
                assert "notification" not in str(packet)
                assert not {"notification", "triggerEventId", "operationId", "seq"}.intersection(route)
                if packet.get("params", {}).get("update", {}).get("rawOutput") == card:
                    questions.append((packet, route))
        first, replay = questions
        assert replay == first and first[1]["eventId"] != "event-1"
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["failed", "succeeded"])
async def test_device_facts_identify_original_sequence_without_copying_private_content(db, scope, status):
    api, model = SupportingServices(db), Model()
    worker = Worker(AssistantApplication(api, host(db, model)))
    try:
        start = await delegate(db, scope, worker, model)
        operation = start["params"]["operationId"]
        callback(db, scope, 4, start, 1, "running")
        assert await worker.once()
        assert not sources(db)
        approval = dict(approvalRequestId="approve", title="private-title",
                        expiresAt=(datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(),
                        options=[dict(optionId="approve-once", kind="allow_once", name="Allow")])
        callback(db, scope, 5, start, 3, "waiting_approval", approval=approval)
        assert await worker.once()
        assert not sources(db)
        callback(db, scope, 6, start, 2, "running")
        assert await worker.once()
        assert not sources(db)
        assert any(p.get("method") == "session/request_permission" for p in packets(db))
        callback(db, scope, 7, start, 4, status, summary="private-result")
        assert await worker.once()
        report, = sources(db)
        assert report["packet"]["method"] == "_session/state_update"
        assert report["operationId"] == operation and report["seq"] == 4
        assert not {"triggerEventId", "category", "requestIds"}.intersection(report)
        assert "private" not in str(report)
        callback(db, scope, 8, start, 4, status)
        assert await worker.once()
        assert sources(db) == [report]
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await api.close()
