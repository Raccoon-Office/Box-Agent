"""ACP socket identity, targeted controls and autonomous delivery."""
from dataclasses import replace

import httpx
import pytest

from box_agent.cloud.acp import receive
from box_agent.cloud.exchange import admit
from box_agent.cloud.inbox import assistant_prefix
from box_agent.cloud.plans import timer_key
from box_agent.cloud.reports import reconcile_reports
from test_acp_exchange import prompt, send
from test_live_service import HEADERS, service
from test_runtime import Model


def test_only_prompts_with_the_same_authorized_payer_and_capabilities_can_share_a_reply(scope):
    def message(n, **meta):
        return receive(scope, "personal", prompt(scope, n, _meta=dict(turnId=f"T{n}", **meta)), {})

    personal, org_a, org_b = message(1), message(2, org="A"), message(3, org="B")
    assert assistant_prefix([personal, org_a]) == assistant_prefix([org_a, org_b]) == 1
    assert assistant_prefix([org_a, message(4, org="A"), org_b]) == 2
    assert assistant_prefix([personal, message(5, richCards=True)]) == 1
    assert message(6, org=[])["payload"]["packet"]["error"]["code"] == -32602
    assert message(7, payerKey="A", source="system")["acp"]["payerKey"] == "personal"


def test_resource_link_requires_gateway_mapping_and_never_grants_host_files(scope):
    def message(uri, grants):
        return receive(scope, "p", prompt(scope, 1, _meta=dict(resources=grants),
                       prompt=[dict(type="resource_link", uri=uri, name="table.xlsx")]), {})

    assert message("asset://x", {"asset://x": "a"})["payload"]["artifacts"] == ["a"]
    for event in (message("asset://x", {}), message("file:///x", {"file:///x": "a"})):
        assert event["payload"]["packet"]["error"]["code"] == -32602


def test_cancellation_is_unambiguous_and_never_changes_targets(scope):
    def cancel(turns, meta=None, **fields):
        return receive(scope, "p", dict(jsonrpc="2.0", method="session/cancel",
                       params=dict(sessionId=scope.session_id, _meta=meta or {}, **fields)), turns)

    active = {"r1": "T1", "r2": "T2"}
    assert cancel(active) is None
    assert cancel({"r1": "T1"})["payload"] == {"turnId": "T1"}
    assert cancel(active, {"turnId": "T2"})["payload"] == {"turnId": "T2"}
    expected = {"turnId": "T1", "operationId": "child"}
    assert cancel(active, expected)["payload"] == expected
    assert cancel(active, {"turnId": "T1"}, operationId="child")["payload"] == expected
    assert cancel(active, expected, operationId="different") is None


@pytest.mark.asyncio
async def test_unsupported_notification_and_bad_attachment_do_not_break_the_socket_or_its_peer(db, scope):
    other = replace(scope, user_id="other")
    model = Model()
    model.responses = ["other", "ok"]
    async with service(db, model) as wire:
        await wire.open(scope)
        await wire.enqueue_packet(scope, dict(jsonrpc="2.0", method="$/cancel_request", params={"requestId": 7}))
        await wire.enqueue_packet(scope, prompt(scope, 1, prompt=[dict(type="resource_link", uri="file:///x",
                                                                      name="denied")]))
        bad = await wire.read(scope)
        assert bad["id"] == "web/1" and bad["error"]["code"] == -32602
        await wire.prompt(other, 1)
        await wire.text(other, 1, "other")
        await wire.terminal(other, 1)
        await wire.prompt(scope, 2)
        await wire.text(scope, 2, "ok")
        await wire.terminal(scope, 2)


def timer(scope, when="2030-01-01T00:00:00Z"):
    return dict(jsonrpc="2.0", method="_session/event", params={
        "sessionId": scope.session_id, "type": "timer.triggered", "payload": {
            "scheduleId": "weekly", "scheduledAt": when,
        }})


def test_scheduled_trigger_identity_survives_connection_change(scope):
    a = receive(scope, "p", timer(scope), {})
    b = receive(scope, "p", timer(scope, "2030-01-01T08:00:00+08:00"), {})
    assert a["eventId"] == b["eventId"] == timer_key(a["payload"])
    assert receive(scope, "p", timer(replace(scope, session_id="wrong")), {}) is None


@pytest.mark.asyncio
async def test_reconcile_only_unprocessed_reports_under_the_exact_scope(db, scope):
    send(db, scope, 1, timer(scope), source="system")
    batch = db.start(db.claim("test", 30), 1)
    db.finish(batch, "completed", {"text": "ready"})
    db.release(batch.lease)
    query = dict(scope=scope.wire(), completed=[])
    path = "/internal/assistant/reports"
    async with service(db, Model()) as wire, httpx.AsyncClient(
            base_url=wire.url.replace("ws://", "http://").removesuffix("/acp/ws"),
            headers=HEADERS, trust_env=False) as api:
        assert (await api.post(path, json=query, headers={"Authorization": "bad"})).status_code == 403
        assert (await api.post(path, json=dict(query, completed=["x"] * 33))).status_code == 400
        await wire.open(scope)
        expected = dict(reports=[dict(turnId=batch.run_id, text="ready", cards=[])])
        assert (await api.post(path, json=query)).json() == expected
        wrong = dict(scope=replace(scope, tenant_id="other").wire(), completed=[batch.run_id])
        assert (await api.post(path, json=wrong)).json() == {"reports": []}
        assert (await api.post(path, json=query)).json() == expected
        for _ in range(2):
            result = await api.post(path, json=dict(query, completed=[batch.run_id]))
            assert result.json() == {"reports": []}


def test_report_queries_are_bounded_and_exclude_foreground_outputs(db, scope):
    send(db, scope, 1)
    lease = db.claim("test", 30)
    db.finish(db.start(lease, 1), "completed", {"text": "private"})
    for n in range(33):
        send(db, scope, 2 + n, timer(scope, str(n)), source="system")
        db.finish(db.start(lease, 1), "completed", {"text": f"report {n}"})
    with db.tx() as tx:
        tx.execute("UPDATE agent_outbox SET sent=1 WHERE sid=?", scope.key)
    first = reconcile_reports(db, dict(scope=scope.wire(), completed=[]))["reports"]
    assert [item["text"] for item in first] == [f"report {n}" for n in range(32)]
    done = [item["turnId"] for item in first]
    last = reconcile_reports(db, dict(scope=scope.wire(), completed=done))["reports"]
    assert [item["text"] for item in last] == ["report 32"]


def test_committed_report_is_available_after_a_crash_without_reconnecting(db, scope):
    send(db, scope, 1, timer(scope), source="system")
    batch = db.start(db.claim("test", 30), 1)
    db.finish(batch, "completed", {"text": "ready"})
    db.release(batch.lease)
    query = dict(scope=scope.wire(), completed=[])
    assert db.bind(scope.user_id, "stalled", sid=scope.key)
    assert reconcile_reports(db, query) == {"reports": []}
    with db.tx() as tx:
        tx.execute("UPDATE agent_bindings SET expires=0 WHERE binding='stalled'")
    expected = dict(reports=[dict(turnId=batch.run_id, text="ready", cards=[])])
    assert reconcile_reports(db, query) == expected
    db.collect_bindings()
    assert reconcile_reports(db, query) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("reconnect", [False, True])
async def test_device_event_only_replies_on_its_original_connection(db, scope, reconnect):
    from box_agent.cloud.application import AssistantApplication
    from test_runtime import host
    from tests.cloud.fake_backend import FakeBackend

    sid, uid = scope.key, scope.user_id
    assert db.bind(uid, "old", sid=sid)
    packet = dict(jsonrpc="2.0", method="_device/event", id="web/2", params=dict(
        version=1, sessionId=scope.session_id, event=dict(operationId="missing", seq=1)))
    event = receive(scope, "p", packet, {})
    assert event["type"] == "acp.device"
    admit(db, scope, [("", event)], binding="old")
    binding = "old"
    if reconnect:
        db.close_socket(scope, "old")
        binding = "new"
        assert db.bind(uid, binding, sid=sid)
        assert db.open_socket(scope, binding)
        admit(db, scope, [("", receive(scope, "p", prompt(scope, 2), {}))], binding=binding)
    lease = db.reserve("worker", 30, sid=sid, binding=binding)
    batch = db.start(lease, 1)
    assert batch.events[0]["type"] == "acp.device"
    api = FakeBackend(db, lambda _: {})
    app = AssistantApplication(api, host(db, Model()))
    try:
        await app.process(batch)
        replies = [r["packet"] for r in db.pending_outputs(sid, binding) if r["packet"].get("id") == "web/2"]
        if reconnect:
            assert not replies
        else:
            assert len(replies) == 1 and replies[0]["error"]["code"] == -32602
    finally:
        app.runtime.cache.evict(all_logs=True)
        await api.close()
