"""Local mock 2c, ACP client, model and real worker, with no schedule writer."""
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from box_agent.cloud.application import AssistantApplication
from box_agent.cloud.context import AssistantContextBuilder
from box_agent.cloud.delegation import SessionExecutor
from box_agent.cloud.profile import assistant_tools
from cloud_db import LocalWorker as Worker
from box_agent.schema import FunctionCall, ToolCall
from box_agent.tools.schedule_tool import create_schedule_tools
from test_acp_exchange import packets, send
from test_runtime import Model, host
from tests.cloud.fake_backend import FakeBackend


def occurrence():
    now = datetime.now(timezone.utc).replace(microsecond=0)
    return dict(scheduleId="workday", version="v3", timezone="Asia/Shanghai", triggerId="morning",
                scheduledAt=(now - timedelta(minutes=1)).isoformat(),
                expiresAt=(now + timedelta(minutes=5)).isoformat())


def timer(db, scope, n, payload):
    frame = dict(jsonrpc="2.0", method="_session/event",
                 params=dict(sessionId=scope.session_id, type="timer.triggered", payload=payload))
    send(db, scope, n, frame, source="system")


@pytest.mark.asyncio
@pytest.mark.parametrize(("action", "state"), [("pause", "active"), ("resume", "paused")])
async def test_confirmed_changes_stay_with_2c_and_client_only_receives_draft_id(db, scope, action, state):
    writes = []

    def backend(op):
        if op["method"] == "context.get":
            return {"scheduleDraftActions": [action],
                    "schedules": [dict(scheduleId="p", status=state, version="v4", timezone="Asia/Shanghai")]}
        if op["method"] == "schedule.draft":
            writes.append(op["params"])
            return {"draftId": "draft-42", "draft": {"name": "do-not-create"}, "private": "secret"}
        return {}

    api, model = FakeBackend(db, backend), Model()
    worker = Worker(AssistantApplication(api, host(db, model)))
    model.responses = [[ToolCall(id=version, type="function", function=FunctionCall(
        name="schedule_" + action, arguments=dict(scheduleId="p", version=version)))]
        for version in ("old", "v4")] + ["请确认草稿"]
    try:
        send(db, scope, 1)
        assert await worker.once()
        assert writes == [dict(scheduleId="p", version="v4", action=action, timezone="Asia/Shanghai")]
        receipts = [update["rawOutput"] for p in packets(db)
                    if (update := p.get("params", {}).get("update", {})).get("rawOutput")]
        assert receipts == [{"draftId": "draft-42"}]
        assert packets(db)[-1]["result"]["stopReason"] == "end_turn"
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.asyncio
async def test_old_host_has_no_pause_resume_or_commit_tool(db, batch):
    api = FakeBackend(db, lambda op: {})
    try:
        names = {t.name for t in assistant_tools(SessionExecutor(api, batch))}
        assert not names.intersection({"schedule_pause", "schedule_resume", "schedule_commit"})
        assert {t.name for t in create_schedule_tools(lambda *_: {})} == {
            "create_scheduled_task", "schedule_update", "schedule_cancel", "schedule_list"}
    finally:
        await api.close()


@pytest.mark.asyncio
async def test_authorized_list_supplies_version_and_zone_without_returning_private_fields(db, batch):
    calls = []

    def backend(op):
        calls.append(op)
        if op["method"] == "context.get":
            return {"scheduleDraftActions": ["resume", "commit"]}
        if op["method"] == "schedule.list":
            return {"items": [dict(scheduleId="p", status="paused", version="v3", timezone="UTC",
                                   history="private-message")], "nextCursor": "next", "secret": "private-key"}
        return {"draftId": "draft-42"}

    api = FakeBackend(db, backend)
    executor = SessionExecutor(api, batch)
    try:
        await AssistantContextBuilder(memory_enabled=False).build(executor)
        tools = {t.name: t for t in assistant_tools(executor)}
        assert "schedule_pause" not in tools and "schedule_commit" not in tools
        params = {"scheduleId": "p", "version": "v3"}
        assert not (await tools["schedule_resume"].invoke(params)).success
        page = await tools["schedule_list"].invoke({"limit": 10})
        assert page.success and "private" not in page.content and page.raw_output["nextCursor"] == "next"
        assert (await tools["schedule_resume"].invoke(params)).success
        assert [c["method"] for c in calls] == ["context.get", "schedule.list", "schedule.draft"]
        assert calls[-1]["params"] == dict(**params, action="resume", timezone="UTC")
    finally:
        await api.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"status": "paused"}, {"status": "cancelled"}, {"enabled": False}, {"revoked": True},
    {"confirmed": False}, {"version": "v4"}, {"timezone": "UTC"}, {"triggerId": "next"},
    {"executionMode": "direct"}, {"scheduledAt": "2001-01-01T00:00:00Z"}, {"expiresAt": "invalid"},
    "expired", "early", "deleted", "legacy_revoked", "missing_snapshot", "direct_event", "unknown_zone",
])
async def test_obsolete_trigger_never_reaches_model_or_blocks_next_prompt(db, scope, change):
    data = occurrence()
    now = datetime.now(timezone.utc)
    if change == "expired":
        data["expiresAt"] = (now - timedelta(seconds=5)).isoformat()
    if change == "early":
        data["scheduledAt"] = (now + timedelta(seconds=60)).isoformat()
    if change == "direct_event":
        data["executionMode"] = "direct"
    if change == "unknown_zone":
        data["timezone"] = "Unknown/Planet"
    if change == "legacy_revoked":
        data = {k: data[k] for k in ("scheduleId", "scheduledAt")}
        change = {"status": "paused"}
    row = dict(data, status="active", executionMode="assistant", confirmed=True)
    if isinstance(change, dict):
        row.update(change)
    snapshot = {"schedules": [] if change == "deleted" else [row]} if change != "missing_snapshot" else {}
    calls = []
    api = FakeBackend(db, lambda op: calls.append(op) or snapshot)
    model = Model()
    worker = Worker(AssistantApplication(api, host(db, model)))
    try:
        timer(db, scope, 1, data)
        send(db, scope, 2)
        assert await worker.once()
        assert [op["method"] for op in calls] == ["context.get"]
        assert not packets(db) and not model.requests
        assert await worker.once()
        assert len(model.requests) == 1 and packets(db)[-1]["id"] == "web/2"
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.asyncio
async def test_same_instant_from_both_inboxes_runs_once_and_preserves_source_event(db, scope, enqueue):
    data = occurrence()
    plan = dict(data, status="active", executionMode="assistant", confirmed=True)
    calls = []
    api = FakeBackend(db, lambda op: calls.append(op) or {"schedules": [plan]})
    model = Model()
    worker = Worker(AssistantApplication(api, host(db, model)))
    try:
        timer(db, scope, 1, data)
        local = datetime.fromisoformat(data["scheduledAt"]).astimezone(timezone(timedelta(hours=8)))
        same = dict(data, scheduledAt=local.isoformat())
        timer(db, scope, 2, same)
        enqueue("timer.triggered", **same)
        assert await worker.once()
        assert not await worker.once()
        assert len(model.requests) == 1
        assert calls[0]["params"] == {"triggerEventId": "event-1"}
        *updates, terminal = db.unsent(10)
        assert terminal["triggerEventId"] == "event-1"
        assert terminal["packet"]["method"] == "_session/state_update"
        assert all("triggerEventId" not in row for row in updates)
        assert not {"notification", "scheduleId", "triggerId", "operationId", "seq"}.intersection(terminal)
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.asyncio
async def test_unavailable_trigger_authority_requires_revalidation_on_recovery(db, scope):
    data = occurrence()
    api, model = FakeBackend(db, lambda op: httpx.Response(503)), Model()
    worker = Worker(AssistantApplication(api, host(db, model)))
    try:
        timer(db, scope, 1, data)
        assert await worker.once()
        interrupted, = db.unsent(10)
        assert "notification" not in interrupted and interrupted["triggerEventId"] == "event-1"
        assert interrupted["packet"]["params"]["type"] == "run.interrupted"
        assert db.resume(scope, interrupted["packet"]["params"]["payload"]["runId"])
        api.callback = lambda op: {"schedules": [dict(data, executionMode="assistant", status="paused")]}
        assert await worker.once()
        assert not model.requests and len(packets(db)) == 1
    finally:
        worker.runtime.cache.evict(all_logs=True)
        await api.close()
