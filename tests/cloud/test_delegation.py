import json

import pytest

from box_agent.cloud.backend import BackendError
from box_agent.cloud.delegation import SessionExecutor
from box_agent.cloud.profile import assistant_tools
from box_agent.schema import Message
from tests.cloud.conftest import directory
from tests.cloud.fake_backend import FakeBackend


@pytest.mark.asyncio
async def test_delegation_only_forwards_resource_ids_from_the_current_scope(db, batch):
    calls = []

    def callback(op):
        calls.append(op)
        if op["method"] == "session.read":
            return {"artifacts": ["ref-1"]}
        if op["method"] == "device.list":
            return directory()
        return {"sessionId": "s1", "turnId": "t1", "status": "accepted", "deviceId": "managed-01"}

    api = FakeBackend(db, callback)
    try:
        executor = SessionExecutor(api, batch)
        start = next(t for t in assistant_tools(executor) if t.name == "session_start")
        params = {"deviceId": "managed-01", "title": "Report", "instruction": "summarize"}
        assert "workspaceId" not in start.parameters["properties"]
        assert "artifacts" not in start.parameters["properties"]
        for extra in ({"workspaceId": "guessed"}, {"artifacts": ["file://fake"]}):
            with pytest.raises(BackendError, match="unknown_resource_reference"):
                await executor.call("session.start", dict(params, **extra))
        assert not calls
        await executor.call("session.read", {"sessionId": "s0"})
        assert "artifacts" in start.parameters["properties"]
        await executor.devices.query("list", {})
        assert (await start.invoke(dict(deviceName="云沙盒", title="Device task", instruction="file", artifacts=["ref-1"]))).success
        assert calls[-1]["params"]["artifacts"] == ["ref-1"]
    finally:
        await api.close()


@pytest.mark.asyncio
async def test_timeout_reconciles_by_original_operation_after_takeover(db, batch):
    calls = []

    def callback(op):
        calls.append(op)
        assert op["method"] == "session.start"
        raise BackendError("lost response", uncertain=True)

    api = FakeBackend(db, callback)
    executor = SessionExecutor(api, batch)
    args = {"deviceId": "managed-01", "title": "Report", "instruction": "report"}
    with pytest.raises(BackendError) as exc:
        await executor.call("session.start", args)
    assert exc.value.uncertain
    operation = calls[0]["operationId"]
    db.renew(batch.lease, -1)
    restored = db.start(db.claim("second", 30), 8)
    api.receipts[batch.lease.key, operation] = dict(sessionId="c", turnId="t", deviceId="managed-01", status="accepted")
    other = SessionExecutor(api, restored)
    result = await other.call("session.start", args)
    assert result["sessionId"] == "c"
    assert await other.call("session.start", args) == result
    assert len(calls) == 1 and api.recoveries == [operation]
    assert other.store.list(restored.lease)[0]["sessionId"] == "c"
    await api.close()


@pytest.mark.asyncio
async def test_outstanding_start_beyond_reconciliation_page_is_never_issued_again(db, batch, enqueue):
    calls = []

    def callback(op):
        calls.append(op)
        assert op["method"] == "session.start"
        raise BackendError("lost response", uncertain=True)

    api = FakeBackend(db, callback)
    try:
        executor = SessionExecutor(api, batch)
        for i in range(35):
            params = {"deviceId": "managed-01", "title": "Report", "instruction": str(i)}
            with pytest.raises(BackendError):
                await executor.call("session.start", params)
        last = calls[-1]["operationId"]
        assert last not in [p["operationId"] for p in executor.store.pending(batch.lease)]
        api.receipts[batch.lease.key, last] = dict(sessionId="c", turnId="t", deviceId="managed-01", status="accepted")
        db.finish(batch, "completed", {})
        db.release(batch.lease)
        enqueue()
        other = SessionExecutor(api, db.start(db.claim("next", 30), 8))
        assert (await other.call("session.start", dict(params, title="Reworded")))["operationId"] == last
        assert other.store.sessions(other.batch.lease)[0]["subject"] == "Report"
        assert len(calls) == 35 and api.recoveries == [last]
    finally:
        await api.close()


@pytest.mark.asyncio
async def test_denied_cancel_keeps_turn_live_and_wrong_device_receipt_is_not_bound(db, batch):
    def callback(op):
        if op["method"] == "session.cancel":
            raise BackendError("permission_denied")
        return {"sessionId": "c", "turnId": "t", "deviceId": "a", "status": "accepted"}

    api = FakeBackend(db, callback)
    try:
        executor = SessionExecutor(api, batch)
        with pytest.raises(BackendError, match="unconfirmed_delegation"):
            await executor.call("session.start", dict(deviceId="b", title="Report", instruction="fetch"))
        assert not executor.store.list(batch.lease)
        child = await executor.call("session.start", dict(deviceId="a", title="Report", instruction="fetch"))
        with pytest.raises(BackendError, match="operation_rejected"):
            await executor.cancel_target(child["operationId"])
        assert executor.store.observe(batch, "session.completed", dict(child, seq=1))
    finally:
        await api.close()


@pytest.mark.asyncio
async def test_accepted_cancel_blocks_new_approvals_but_keeps_a_racing_completion(db, batch):
    calls = []

    def callback(op):
        calls.append(op)
        if op["method"] == "session.start":
            return dict(sessionId=op["params"]["deviceId"], deviceId=op["params"]["deviceId"], turnId="t1", status="accepted")
        if op["method"] == "permission.apply_decision":
            return {"applied": True}
        return {"accepted": True}

    api = FakeBackend(db, callback)
    ex = SessionExecutor(api, batch)
    a = await ex.call("session.start", dict(deviceId="device1", title="Report", instruction="file"))
    b = await ex.call("session.start", dict(deviceId="managed-01", title="Report", instruction="chart"))
    approval = dict(approvalRequestId="r", title="write", expiresAt="2099-01-01T00:00:00Z",
                    options=[dict(optionId="no", kind="reject_once", name="Reject")])
    assert ex.store.observe(batch, "session.updated", dict(a, status="waiting_approval", approval=approval, seq=1))
    reply = {"outcome": {"outcome": "selected", "optionId": "no"}}
    with pytest.raises(BackendError, match="approval_expired"):
        await ex.approve(dict(a, requestId="stale", reply=reply))
    assert (await ex.approve(dict(a, requestId="r", reply=reply)))["applied"]
    await ex.call("session.cancel", a)
    assert not ex.store.observe(batch, "session.updated", dict(a, status="waiting_approval", approval=approval, seq=2))
    with pytest.raises(BackendError, match="approval_expired"):
        await ex.approve(dict(a, requestId="r", reply=reply))
    assert ex.store.observe(batch, "session.completed", dict(a, seq=3))
    assert ex.store.child(batch.lease, a["operationId"])["status"] == "completed"
    assert ex.store.observe(batch, "session.completed", dict(b, seq=3))
    assert not ex.store.observe(batch, "session.updated", dict(b, seq=1))
    assert not ex.store.observe(batch, "session.completed", dict(b, seq=4, turnId="wrong"))
    assert [op["method"] for op in calls] == ["session.start", "session.start",
                                               "permission.apply_decision", "session.cancel"]
    assert calls[2]["operationId"] == "r"
    assert calls[2]["params"]["approvalRequestId"] == "r"
    assert calls[2]["params"]["outcome"] == reply["outcome"]
    await api.close()


@pytest.mark.asyncio
async def test_bad_target_and_rejected_request_leave_other_tools_usable(db, batch):
    def callback(op):
        if op["method"] == "session.start":
            raise BackendError("permission_denied")
        return {"sessions": ["r"]}

    api = FakeBackend(db, callback)
    ex = SessionExecutor(api, batch)
    tools = {t.name: t for t in assistant_tools(ex)}
    assert not {"bash", "sub_agent", "read_file", "write_file", "browser", "jupyter"} & tools.keys()
    assert not (await tools["session_start"].invoke({"target": {"type": "desktop"}, "title": "Device task", "instruction": "a"})).success
    assert not (await tools["session_start"].invoke({"deviceId": "managed-01", "title": "Device task", "instruction": "a"})).success
    invalid = await tools["memory_write"].invoke({"path": "reported.md", "content": "ok"})
    assert json.loads(invalid.content) == {"applied": None}
    result = await tools["session_search"].invoke({"query": "chart"})
    assert result.success and json.loads(result.content) == {"sessions": ["r"]}
    await api.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["session.get_turn", "session.wait"])
async def test_read_result_suppresses_callback_for_same_turn_only(db, batch, method):
    result = {}

    def callback(op):
        if op["method"] == "session.start":
            return {"sessionId": "s", "turnId": "t", "deviceId": "managed-01", "status": "accepted"}
        if op["method"] == "device.list":
            devices = directory()
            devices["devices"][0]["online"] = True
            return devices
        if op["method"] == "session.wait":
            return {"results": [result], "timedOut": False}
        return result

    api = FakeBackend(db, callback)
    executor = SessionExecutor(api, batch)
    info = await executor.call("session.start", {"deviceId": "managed-01", "title": "Report", "instruction": "report"})
    result.update(info, seq=3, status="succeeded", complete=True, source="device")
    identity = {"sessionId": "s", "turnId": "t", "deviceName": "云沙盒"}
    tools = {t.name: t for t in assistant_tools(executor)}
    assert (await tools["device_list"].invoke({})).success
    args = {"targets": [identity], "timeoutMs": 0} if method == "session.wait" else identity
    got = await tools[method.replace(".", "_")].invoke(args)
    assert got.success
    assert not executor.store.observe(batch, "session.completed", result)
    assert executor.store.list(batch.lease)[0]["unreported"]
    devices = executor.devices
    devices.confirm_receipts(devices.response_receipts([Message(role="tool", content=got.content, tool_call_id="get")]))
    db.finish(batch, "completed", {"text": "result"}, device_receipts=devices.consumed)
    assert not executor.store.list(batch.lease)[0]["unreported"]
    with pytest.raises(BackendError, match="wrong_turn"):
        await executor.call("session.get_turn", dict(sessionId="s", deviceId="managed-01", turnId="another"))
    await devices.aclose()
    await api.close()
