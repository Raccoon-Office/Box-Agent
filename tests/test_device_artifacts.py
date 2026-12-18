import asyncio
from copy import deepcopy

import pytest
from acp import RequestError

from box_agent.device_delegation import DeviceDelegations, DeviceTool


class Log:
    def __init__(self):
        self.events = []

    def append(self, kind, data, **kwargs):
        self.events.append({"type": kind, "data": deepcopy(data)})

    def flush(self):
        pass

    def has_committed_input(self, turn):
        return False


target = {"deviceId": "workstation", "sessionId": "child", "turnId": "child-turn"}
ref = {"deviceId": target["deviceId"], "artifactId": "revision", "name": "report.csv"}
uri = "file:///sandbox/report.csv"


@pytest.mark.asyncio
async def test_stop_during_pickup_permission_keeps_local_delivery_after_reopen():
    log = Log()
    asked = asyncio.Event()
    calls = []

    async def request(_, params):
        calls.append(params["operation"])
        return {"devices": [{"deviceId": target["deviceId"], "online": True,
                             "authorization": {"execute": False}, "capabilities": ["artifact.upload"]}]}

    async def approve(*args):
        asked.set()
        await asyncio.Future()

    def reopen():
        return DeviceDelegations("parent", request, lambda: "follow-up", log,
                                 cwd="/mnt/user/workspaces/cloud-reports")

    broker = reopen()
    broker.save({**target, "operationId": "op", "parentTurnId": "original", "status": "succeeded",
                 "seq": 2, "result": {"artifactRefs": [ref]}})
    broker.bind_grant_turn("follow-up", target["deviceId"], approve)
    task = asyncio.create_task(broker.query("artifact.upload", {
        "artifactId": ref["artifactId"], "destinationDir": "reports",
    }))
    await asyncio.wait_for(asked.wait(), 2)
    broker.stop("follow-up")
    with pytest.raises(asyncio.CancelledError):
        await task
    await broker.aclose()
    assert calls == ["list"]
    assert reopen().state_snapshot("op")["deliveryStatus"] == "local"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["rpc", "error", "wrong_directory", "timeout"])
async def test_pickup_card_tracks_destination_receipt_across_reopen_and_retry(failure):
    log = Log()
    attempts = []

    async def request(_, params):
        assert broker.state_snapshot("op")["deliveryStatus"] == "pending"
        directory = params["args"]["destinationDir"]
        attempts.append(directory)
        if len(attempts) == 1:
            if failure == "rpc":
                raise RequestError(-32603, "REQUEST_FAILED", {"serverCode": "INVALID_PATH"})
            if failure == "error":
                return {"error": {"code": "INVALID_PATH"}}
            if failure == "timeout":
                raise TimeoutError
            directory = "wrong"
        return {**target, **ref, "cloudFileRef": uri, "destinationDir": directory}

    def reopen():
        return DeviceDelegations("parent", request, lambda: "follow-up", log,
                                 cwd="/mnt/user/workspaces/cloud-reports")

    broker = reopen()
    broker.save({**target, "operationId": "op", "parentTurnId": "original", "status": "succeeded",
                 "seq": 2, "result": {"artifactRefs": [ref]}})
    initial = broker.state_snapshot("op")
    assert initial["deliveryStatus"] == "local"
    args = {"artifactId": ref["artifactId"], "destinationDir": "reports"}
    assert not (await DeviceTool(broker, "artifact.upload").invoke(args)).success
    failed = broker.state_snapshot("op")
    assert failed["deliveryStatus"] == ("pending" if failure == "timeout" else "failed")
    assert failed["revision"] > initial["revision"]
    assert failed["status"] == "succeeded" and failed["seq"] == 2 and failed["complete"]
    assert failed["parentTurnId"] == "original" and "reports" not in str(failed)
    broker = reopen()
    assert broker.state_snapshot("op") == failed
    assert attempts == ["reports"]
    assert (await broker.query("artifact.upload", args))["cloudFileRef"] == uri
    confirmed = reopen().state_snapshot("op")
    assert "deliveryStatus" not in confirmed and confirmed["revision"] > failed["revision"]
    assert attempts == ["reports", "reports"]


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [{"artifactRefs": []}, {"text": "done"}, None])
async def test_cloud_delivery_without_artifacts_fails_child_and_wakes_parent(result):
    log = Log()
    async def request(_, params):
        snapshot = {**event, "source": "device"}
        if params["operation"] == "session.wait":
            return {"timedOut": False, "results": [snapshot]}
        return snapshot

    broker = DeviceDelegations("parent", request, lambda: "turn", log)
    broker.save({**target, "operationId": "op", "parentTurnId": "turn",
                 "status": "accepted", "seq": 0, "artifactDelivery": "cloud"})
    event = {**target, "operationId": "op", "seq": 1, "status": "succeeded", "complete": True}
    if result is not None:
        event["result"] = result
    assert broker.event({"version": 1, "sessionId": "parent", "event": event}) == {"recorded": True}
    broker.end("turn")
    record = broker.operations["op"]
    assert record["status"] == "failed" and record["complete"] is True
    assert record["deliveryStatus"] == "failed"
    assert record["error"] == "NO_DELIVERABLE_ARTIFACTS"
    assert broker.next_wake() is not None
    assert "NO_DELIVERABLE_ARTIFACTS" in broker.request_injections([])[0].content
    snapshot = await broker.query("session.get_turn", target)
    assert snapshot["status"] == "failed" and snapshot["complete"] is True
    assert snapshot["error"] == "NO_DELIVERABLE_ARTIFACTS"
    waited = await broker.query("session.wait", {"targets": [target]})
    assert waited["results"][0]["error"] == "NO_DELIVERABLE_ARTIFACTS"


@pytest.mark.asyncio
@pytest.mark.parametrize("required", [True, False])
async def test_cloud_delivery_survives_restart_and_wakes_parent_once(required):
    state = {}
    calls = []

    async def request(_, params):
        calls.append(params)
        if params["operation"] == "session.start":
            return {**target, "status": "accepted"}
        if params["operation"] == "session.get_turn":
            return state
        if params["operation"] == "session.wait":
            return {"timedOut": False, "results": [state]}
        return {**target, **ref, "cloudFileRef": uri, "destinationDir": params["args"]["destinationDir"]}

    log = Log()
    def reopen():
        return DeviceDelegations("parent", request, lambda: "turn", log, cwd="/mnt/user/workspaces/cloud-reports")

    broker = reopen()
    broker.names.listed[target["deviceId"]] = "Work PC"
    args = {"deviceName": "Work PC", "title": "Report", "instruction": "prepare report"}
    if required:
        args["artifactDelivery"] = "cloud"
    assert (await DeviceTool(broker, "session.start").invoke(args)).success
    first = calls[0]
    assert first["args"] == {key: value for key, value in args.items() if key != "deviceName"}
    assert first.get("workspaceId") == ("cloud-reports" if required else None)
    op = first["operationId"]

    def update(seq, artifact):
        state.update({**target, "operationId": op, "status": "succeeded", "complete": True, "source": "device",
                      "seq": seq, "summary": "done", "result": {"artifactRefs": [artifact]}})
        return {"version": 1, "sessionId": "parent", "event": dict(state)}

    broker.event(update(1, ref))
    broker.end("turn")
    got = await broker.query("session.get_turn", target)
    if required:
        assert got["deliveryStatus"] == "pending" and got["complete"] is False
        assert broker.next_wake() is None
    else:
        assert got["status"] == "succeeded"
        assert broker.next_wake()
        broker.confirm_receipts({"device": {broker._cursor_key(target): 1}})
    enriched = update(2, {**ref, "cloudFileRef": uri})
    broker.event(enriched)
    broker.event(enriched)
    if not required:
        assert broker.next_wake() is None
    restored = reopen()
    assert restored.operations[op]["result"]["artifactRefs"] == [{**ref, "cloudFileRef": uri}]
    if required:
        assert restored.next_wake()
        assert restored.operations[op]["seq"] == 2
    for result in [
        await restored.query("session.get_turn", target),
        (await restored.query("session.wait", {"targets": [target]}))["results"][0],
    ]:
        assert result["result"]["artifactRefs"][0]["cloudFileRef"] == uri
    fetch = DeviceTool(restored, "artifact.upload")
    assert set(fetch.parameters["properties"]) == {"artifactId", "destinationDir"}
    assert (await fetch.invoke({"artifactId": ref["artifactId"], "destinationDir": "reports/2026"})).success
    assert calls[-1]["deviceId"] == target["deviceId"]
    assert calls[-1]["workspaceId"] == "cloud-reports"
    assert calls[-1]["args"] == {"sessionId": "child", "turnId": "child-turn",
                                "artifactId": ref["artifactId"], "destinationDir": "reports/2026"}
    with pytest.raises(ValueError, match="unknown or ambiguous"):
        await restored.query("artifact.upload", {"artifactId": "other", "destinationDir": "."})
    with pytest.raises(ValueError, match="conflicting"):
        restored.event(update(3, {**ref, "cloudFileRef": uri + "-other"}))
    with pytest.raises(ValueError, match="unknown terminal"):
        restored.event(update(3, {**ref, "artifactId": "other", "cloudFileRef": uri}))


@pytest.mark.asyncio
async def test_transfer_failure_wakes_parent_with_source_error():
    async def request(_, params):
        return {**target, "status": "accepted"}
    run = DeviceDelegations("p", request, lambda: "t", Log(), cwd="/mnt/user/workspaces/cloud-reports")
    ack = await run.start("workstation", "prepare", title="Device task", artifact_delivery="cloud")
    event = {**target, "operationId": ack["operationId"], "seq": 1, "status": "failed",
             "deliveryStatus": "failed", "error": "SOURCE_CHANGED", "result": {"artifactRefs": [ref]}}
    run.event({"version": 1, "sessionId": "p", "event": event})
    run.end("t")
    assert run.next_wake()
    assert "SOURCE_CHANGED" in run.request_injections([])[0].content


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["session.get_turn", "session.wait"])
async def test_fetch_resolves_observed_artifact_before_terminal_event_after_restart(operation):
    calls = []
    snapshot = {**target, "status": "succeeded", "source": "device", "complete": True,
                "seq": 2, "result": {"artifactRefs": [ref]}}
    async def request(_, params):
        calls.append(params["operation"])
        if params["operation"] == "session.wait":
            return {"timedOut": False, "results": [snapshot]}
        if params["operation"] == "session.get_turn":
            return snapshot
        if params["args"]["destinationDir"] == "existing.txt":
            return {"error": {"code": "INVALID_PATH"}}
        return {**target, **ref, "cloudFileRef": uri, "destinationDir": "."}

    log = Log()
    broker = DeviceDelegations("parent", request, lambda: "turn", log)
    broker.save({**target, "operationId": "op", "parentTurnId": "turn", "status": "accepted", "seq": 0})
    await broker.query(operation, {"targets": [target]} if operation == "session.wait" else target)
    restored = DeviceDelegations("parent", request, lambda: "turn", log, cwd="/mnt/user/workspaces/cloud-reports/subdir")
    args = {"artifactId": ref["artifactId"], "destinationDir": "."}
    assert (await restored.query("artifact.upload", args))["cloudFileRef"] == uri
    assert "error" in await restored.query("artifact.upload", {**args, "destinationDir": "existing.txt"})
    restored.event({"version": 1, "sessionId": "parent", "event": {
        **target, "operationId": "op", "seq": 1, "status": "running",
    }})
    restored.event({"version": 1, "sessionId": "parent", "event": {**snapshot, "operationId": "op"}})
    assert restored.state_snapshot("op")["deliveryStatus"] == "failed"
    with pytest.raises(ValueError, match="destinationDir"):
        await restored.query("artifact.upload", {**args, "destinationDir": "../outside"})
    restored.save({**target, "deviceId": "other", "turnId": "other-turn", "operationId": "op2",
                   "parentTurnId": "turn", "seq": 1, "status": "succeeded",
                   "result": {"artifactRefs": [{**ref, "deviceId": "other"}]}})
    with pytest.raises(ValueError, match="ambiguous"):
        await restored.query("artifact.upload", args)
    assert calls == [operation, "artifact.upload", "artifact.upload"]


@pytest.mark.asyncio
@pytest.mark.parametrize("cwd", [
    None, "../other", r"D:\RaccoonWork", "/tmp/my-project", "/mnt/user/workspaces",
    "/mnt/user/workspaces-other/project", "/mnt/user/workspaces/", "/mnt/user/workspaces//p",
    "/mnt/user/workspaces/p/../other", "/mnt/user/workspaces/p/reports%2fother",
    "/mnt/user/workspaces/p/box-agent-home", "/mnt/user/workspaces/p/\ud800",
])
async def test_missing_cloud_workspace_only_affects_file_delivery(cwd):
    calls = []
    async def request(_, params):
        calls.append(params)
        return {**target, "status": "accepted"}
    run = DeviceDelegations("parent", request, lambda: "t", cwd=cwd)
    ack = await run.start(target["deviceId"], "summary only", title="Device task")
    assert "workspaceId" not in calls[0]
    run.event({"version": 1, "sessionId": "parent", "event": {
        **target, "operationId": ack["operationId"], "seq": 1, "status": "succeeded",
        "result": {"artifactRefs": [ref]},
    }})
    with pytest.raises(ValueError, match="workspace unavailable"):
        await run.query("artifact.upload", {"artifactId": ref["artifactId"], "destinationDir": "."})
    with pytest.raises(ValueError, match="workspace unavailable"):
        await run.start(target["deviceId"], "deliver files", title="Device task", artifact_delivery="cloud")
    assert len(calls) == 1
