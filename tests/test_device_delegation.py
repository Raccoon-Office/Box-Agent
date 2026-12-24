import asyncio
from copy import deepcopy
from uuid import UUID

import pytest
from acp import RequestError
from box_agent.auth import scoped_request_org
from box_agent.device_delegation import DeviceDelegations, DeviceTool


def target(device="d", session="s", turn="t"):
    return {"deviceId": device, "sessionId": session, "turnId": turn}


def fixture_directory(device="d"):
    return {"devices": [{"deviceId": device, "deviceName": "Work PC", "online": True,
                         "capabilities": ["session.execute", "session.history"], "authorization": {"execute": True}}]}


def named_args(broker, wire):
    """Build model arguments from a fixture's expected wire identity."""
    if "targets" in wire:
        return {**wire, "targets": [named_args(broker, row) for row in wire["targets"]]}
    if "deviceId" not in wire:
        return wire
    device_id = wire["deviceId"]
    name = broker.names.listed.setdefault(device_id, f"PC-{device_id}")
    return {**{k: v for k, v in wire.items() if k != "deviceId"}, "deviceName": name}


async def invoke_named(tool, wire):
    if tool.name == "session_start":
        wire = {"title": "Device task", **wire}
    return await tool.invoke(named_args(tool.delegations, wire))


def bind_wait_targets(broker, *targets):
    for index, identity in enumerate(targets, 1):
        broker.save({**identity, "operationId": f"wait-fixture-{index}", "parentTurnId": "prior-turn",
                     "status": "accepted", "seq": 0})


@pytest.mark.asyncio
async def test_expert_selection_reaches_only_the_first_device_turn():
    requests = []

    async def request(method, payload):
        requests.append(payload)
        return {**target(), "status": "accepted"}

    broker = DeviceDelegations("parent", request, lambda: "parent-turn")
    await broker.start("d", "find suppliers", title="Device task", expert_id="official-1688")
    await broker.start("d", "compare prices", session_id="s")
    assert requests[0]["args"] == {"title": "Device task", "instruction": "find suppliers", "expertId": "official-1688"}
    assert requests[1]["args"] == {"instruction": "compare prices", "sessionId": "s"}


@pytest.mark.asyncio
async def test_cloud_expert_turn_uses_current_device_and_reuses_child_session(tmp_path):
    from acp import text_block
    from box_agent.acp import BoxACPAgent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from examples.device_parent_demo import DeterministicLLM

    requests = []
    updates = []

    class Conn:
        async def ext_method(self, method, payload):
            requests.append((method, payload))
            if payload["operation"] == "list":
                return {"devices": [{"deviceId": "current-device", "online": True,
                         "authorization": {"execute": True},
                         "capabilities": ["session.execute", "session.history"]}]}
            assert payload["deviceId"] == "current-device"
            if payload["operation"] == "session.wait":
                child = payload["args"]["targets"][0]
                return {"timedOut": False, "results": [{**child, "source": "device", "seq": 1,
                        "status": "succeeded", "complete": True,
                        "summary": f"result {len([item for _, item in requests if item['operation'] == 'session.wait'])}"}]}
            return {"deviceId": "current-device", "sessionId": "local-expert-session",
                    "turnId": f"child-{len([item for _, item in requests if item['operation'] in ('session.start', 'session.send')])}", "status": "accepted"}

        async def session_update(self, *args, **kwargs):
            updates.append(kwargs["update"])

    adapter = BoxACPAgent(
        Conn(), Config(agent=AgentConfig(workspace_dir=str(tmp_path)),
                       tools=ToolsConfig(), llm=LLMConfig(api_key="test")),
        DeterministicLLM(), [], "test",
    )
    try:
        created = await adapter.new_session(
            str(tmp_path), [], device={"version": 1},
            deviceExpert={"id": "official-1688"},
        )
        sid = created.session_id
        for turn, instruction in (("first", "找两家供应商"), ("second", "比较报价")):
            response = await adapter.prompt(
                sid, [text_block(instruction)], turnId=turn,
                sourceDeviceId="current-device",
            )
            assert response.field_meta["completed"] is True
        work = [item for _, item in requests if item["operation"] != "list"]
        assert [item["operation"] for item in work] == [
            "session.start", "session.wait", "session.send", "session.wait"]
        assert work[0]["args"] == {"title": "找两家供应商", "instruction": "找两家供应商", "expertId": "official-1688"}
        assert work[2]["args"] == {"instruction": "比较报价", "sessionId": "local-expert-session"}
        assert [update.content.text for update in updates if update.session_update == "agent_message_chunk"] == [
            "result 1", "result 2"]
        state = adapter._sessions[sid]
        state.device_delegations.next_wake = lambda: "first"
        adapter._schedule_device_wake(sid, state)
        assert state.device_wake_task is None
    finally:
        await adapter.aclose()
    reopened = BoxACPAgent(
        Conn(), Config(agent=AgentConfig(workspace_dir=str(tmp_path)),
                       tools=ToolsConfig(), llm=LLMConfig(api_key="test")),
        DeterministicLLM(), [], "test",
    )
    try:
        restored = await reopened.resume_session(str(tmp_path), sid, device={"version": 1})
        assert restored.field_meta["deviceExpert"] == {"id": "official-1688"}
        with pytest.raises(RequestError, match="DEVICE_EXPERT_DEVICE_MISMATCH"):
            await reopened.prompt(sid, [text_block("另一台设备继续")], turnId="wrong-device",
                                  sourceDeviceId="different-device")
        response = await reopened.prompt(sid, [text_block("继续比较")], turnId="third",
                                         sourceDeviceId="current-device")
        assert response.field_meta["completed"] is True
        work = [item for _, item in requests if item["operation"] in ("session.start", "session.send")]
        assert len(work) == 3
        assert work[-1]["operation"] == "session.send"
        assert work[-1]["args"] == {"instruction": "继续比较", "sessionId": "local-expert-session"}
    finally:
        await reopened.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("intermediate_status", ["waiting_input", "waiting_approval"])
async def test_cloud_expert_waits_without_spinning_on_local_interaction(tmp_path, intermediate_status):
    from acp import text_block
    from box_agent.acp import BoxACPAgent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from examples.device_parent_demo import DeterministicLLM

    first_wait = asyncio.Event()
    released = asyncio.Event()
    waits = 0

    class Conn:
        async def ext_method(self, method, payload):
            nonlocal waits
            if payload["operation"] == "list":
                return {"devices": [{"deviceId": "d", "online": True,
                         "authorization": {"execute": True},
                         "capabilities": ["session.execute", "session.history"]}]}
            if payload["operation"] == "session.wait":
                waits += 1
                first_wait.set()
                status = "succeeded" if released.is_set() else intermediate_status
                return {"timedOut": False, "results": [{"deviceId": "d", "sessionId": "local", "turnId": "child",
                         "source": "device", "seq": waits, "status": status,
                         "complete": status == "succeeded", "summary": "完成结果",
                         **({"approval": approval()} if status == "waiting_approval" else {})}]}
            return {"deviceId": "d", "sessionId": "local", "turnId": "child", "status": "accepted"}

        async def session_update(self, *args, **kwargs):
            pass

    adapter = BoxACPAgent(
        Conn(), Config(agent=AgentConfig(workspace_dir=str(tmp_path)),
                       tools=ToolsConfig(), llm=LLMConfig(api_key="test")),
        DeterministicLLM(), [], "test",
    )
    try:
        created = await adapter.new_session(str(tmp_path), [], device={"version": 1},
                                            deviceExpert={"id": "official-1688"})
        pending = asyncio.create_task(adapter.prompt(created.session_id, [text_block("找供应商")],
                                                     turnId="first", sourceDeviceId="d"))
        await asyncio.wait_for(first_wait.wait(), 5)
        await asyncio.sleep(0.02)
        assert waits == 1
        assert not pending.done()
        resumed = await adapter.resume_session(str(tmp_path), created.session_id, device={"version": 1})
        assert resumed.field_meta["deviceExpert"] == created.field_meta["deviceExpert"]
        assert resumed.field_meta["capabilities"] == created.field_meta["capabilities"]
        assert resumed.field_meta["turnId"] == "first"
        assert adapter._sessions[created.session_id].device_expert_id == "official-1688"
        assert not pending.done() and waits == 1
        released.set()
        assert (await asyncio.wait_for(pending, 5)).field_meta["completed"] is True
    finally:
        released.set()
        if 'pending' in locals() and not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        await adapter.aclose()


@pytest.mark.asyncio
async def test_cloud_expert_requires_a_current_device_before_dispatch(tmp_path):
    from acp import text_block
    from box_agent.acp import BoxACPAgent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from examples.device_parent_demo import DeterministicLLM

    class Conn:
        async def ext_method(self, *args):
            pytest.fail("must not dispatch without a current device")

        async def session_update(self, *args, **kwargs):
            pass

    adapter = BoxACPAgent(
        Conn(), Config(agent=AgentConfig(workspace_dir=str(tmp_path)),
                       tools=ToolsConfig(), llm=LLMConfig(api_key="test")),
        DeterministicLLM(), [], "test",
    )
    try:
        created = await adapter.new_session(str(tmp_path), [], device={"version": 1},
                                            deviceExpert={"id": "official-1688"})
        with pytest.raises(RequestError, match="DEVICE_NOT_SELECTED"):
            await adapter.prompt(created.session_id, [text_block("找供应商")], turnId="first")
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["succeeded", "failed", "interrupted"])
async def test_cloud_expert_waits_for_local_terminal_result(tmp_path, status):
    from acp import text_block
    from box_agent.acp import BoxACPAgent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from examples.device_parent_demo import DeterministicLLM

    waiting = asyncio.Event()
    release = asyncio.Event()
    updates = []
    operations = []
    waits = []

    class Conn:
        async def ext_method(self, method, payload):
            if payload["operation"] == "list":
                return {"devices": [{"deviceId": "d", "online": True,
                         "authorization": {"execute": True},
                         "capabilities": ["session.execute", "session.history"]}]}
            if payload["operation"] == "session.wait":
                waits.append(payload)
                waiting.set()
                await release.wait()
                return {"timedOut": False, "results": [{"deviceId": "d", "sessionId": "local",
                         "turnId": "child", "source": "device", "seq": 1, "status": status,
                         "complete": True, "summary": "完成结果", "error": "本地任务失败"}]}
            operations.append(payload["operation"])
            return {"deviceId": "d", "sessionId": "local", "turnId": "child", "status": "accepted"}

        async def session_update(self, *args, **kwargs):
            updates.append(kwargs["update"])

    adapter = BoxACPAgent(
        Conn(), Config(agent=AgentConfig(workspace_dir=str(tmp_path)),
                       tools=ToolsConfig(), llm=LLMConfig(api_key="test")),
        DeterministicLLM(), [], "test",
    )
    try:
        created = await adapter.new_session(str(tmp_path), [], device={"version": 1},
                                            deviceExpert={"id": "official-1688"})
        pending = asyncio.create_task(adapter.prompt(created.session_id, [text_block("找供应商")],
                                                     turnId="first", sourceDeviceId="d"))
        await asyncio.wait_for(waiting.wait(), 5)
        assert not pending.done()
        assert not any(update.session_update == "agent_message_chunk" for update in updates)
        release.set()
        if status != "succeeded":
            with pytest.raises(RequestError, match="DEVICE_EXPERT_TASK_FAILED"):
                await asyncio.wait_for(pending, 2.5)
            assert len(waits) == 1
            assert not any(update.session_update == "agent_message_chunk" for update in updates)
            with pytest.raises(RequestError, match="DEVICE_EXPERT_TASK_FAILED"):
                await asyncio.wait_for(adapter.prompt(
                    created.session_id, [text_block("继续")], turnId="second", sourceDeviceId="d",
                ), 2.5)
            assert len(waits) == 2
            assert operations == ["session.start", "session.send"]
        else:
            assert (await pending).field_meta["completed"] is True
            assert [update.content.text for update in updates if update.session_update == "agent_message_chunk"] == [
                "完成结果"]
    finally:
        release.set()
        await adapter.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome,expected", [
    ("decline", "DEVICE_PERMISSION_DENIED"), ("uncommitted", "DEVICE_GRANT_NOT_APPLIED"),
    ("granted", None), ("offline", "DEVICE_OFFLINE"),
    ("unsupported", "DEVICE_CAPABILITY_UNAVAILABLE"),
])
async def test_device_execute_grant_controls_dispatch_without_reprompting_on_rejection(outcome, expected):
    calls, cards = [], []
    row = {"deviceId": "d", "online": outcome != "offline",
           "capabilities": [] if outcome == "unsupported" else ["session.execute"],
           "authorization": {"execute": False}}

    async def request(method, payload):
        calls.append(payload["operation"])
        if payload["operation"] == "session.send":
            assert outcome == "granted"
            return {"deviceId": "d", "sessionId": "s", "turnId": "child", "status": "accepted"}
        assert payload["operation"] == "list"
        return {"devices": [row]}

    async def approve(device, name, permission):
        cards.append((device, permission))
        if outcome == "granted":
            row["authorization"]["execute"] = True
        return outcome != "decline"

    broker = DeviceDelegations("parent", request, lambda: "t")
    broker.bind_grant_turn("t", "d", approve)
    tool = DeviceTool(broker, "session.send")
    args = {"deviceId": "d", "sessionId": "s", "instruction": "continue"}
    result = await invoke_named(tool, args)
    if outcome == "granted":
        assert result.success
    else:
        assert not result.success and expected in result.error
        assert not (await invoke_named(tool, args)).success
    assert cards == ([] if outcome in {"offline", "unsupported"} else [("d", "execute")])
    assert set(calls) == ({"list", "session.send"} if outcome == "granted" else {"list"})


@pytest.mark.asyncio
async def test_parallel_history_reads_share_one_execute_grant_for_the_exact_paginated_device():
    cards, reads = [], []
    granted = False

    async def request(method, payload):
        if payload["operation"] == "list":
            if "cursor" not in payload["args"]:
                return {"devices": [], "nextCursor": "page2"}
            return {"devices": [{"deviceId": "A", "deviceName": "Work", "online": True,
                                 "authorization": {"execute": granted},
                                 "capabilities": ["session.history"]}]}
        assert payload["deviceId"] == "A" and payload["operation"] == "session.read"
        reads.append(payload["args"]["sessionId"])
        return {"sessionId": payload["args"]["sessionId"], "messages": []}

    async def approve(device, name, permission):
        nonlocal granted
        cards.append((device, name, permission))
        await asyncio.sleep(0)
        granted = True
        return True

    broker = DeviceDelegations("parent", request, lambda: "t")
    broker.bind_grant_turn("t", "A", approve)
    results = await asyncio.gather(*(invoke_named(DeviceTool(broker, "session.read"),
        {"deviceId": "A", "sessionId": session}) for session in ("s1", "s2")))
    assert all(result.success for result in results)
    assert cards == [("A", "Work", "execute")] and reads == ["s1", "s2"]
    granted = False
    assert not (await invoke_named(DeviceTool(broker, "session.read"), {"deviceId": "A", "sessionId": "s3"})).success
    assert len(cards) == 1 and len(reads) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,capability", [
    ("session.list", "session.history"),
    ("session.read", "session.history"),
    ("session.get_turn", "session.execute"),
    ("session.wait", "session.execute"),
])
async def test_device_reads_require_execute_and_reject_new_reads_after_revocation(operation, capability):
    row = {"deviceId": "d", "online": True, "capabilities": [capability],
           "authorization": {"execute": True}}
    cards = []

    async def request(method, payload):
        assert payload["operation"] == "list"
        return {"devices": [row]}

    async def approve(device, name, permission):
        cards.append(permission)
        return False

    broker = DeviceDelegations("parent", request, lambda: "turn")
    broker.bind_grant_turn("turn", "d", approve)
    await broker.check_grant(operation, "d")
    assert not cards

    row["authorization"]["execute"] = False
    with pytest.raises(RequestError) as denied:
        await broker.check_grant(operation, "d")
    assert denied.value.data == {"deviceId": "d", "permission": "execute", "delivery": "not_sent"}
    assert not cards


@pytest.mark.asyncio
async def test_stop_while_device_grant_pending_retires_card_without_dispatch():
    shown = asyncio.Event()
    closed = asyncio.Event()
    async def request(method, payload):
        assert payload["operation"] == "list"
        return {"devices": [{"deviceId": "d", "online": True, "authorization": {"execute": False},
                             "capabilities": ["session.execute"]}]}
    async def approve(*args):
        shown.set()
        try:
            await asyncio.Future()
        finally:
            closed.set()
    broker = DeviceDelegations("parent", request, lambda: "t")
    broker.bind_grant_turn("t", "", approve)
    task = asyncio.create_task(broker.start("d", "go", title="Device task"))
    await asyncio.wait_for(shown.wait(), 1)
    broker.stop("t")
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 1)
    assert closed.is_set() and list(broker.operations.values())[0]["status"] == "rejected"


def test_revoked_terminal_receipt_closes_sequence_gap_without_exposing_child_output():
    broker = DeviceDelegations("parent", None, lambda: "t")
    bind_wait_targets(broker, target())
    envelope = {"version": 1, "sessionId": "parent"}
    event = {**target(), "operationId": "wait-fixture-1", "seq": 5, "status": "succeeded", "statusOnly": True}
    for changes in ({"summary": "private"}, {"status": "running"}, {"turnId": "other"}):
        with pytest.raises(ValueError):
            broker.event({**envelope, "event": {**event, **changes}})
    assert broker.event({**envelope, "event": event}) == {"recorded": True}
    assert broker.event({**envelope, "event": event}) == {"recorded": True}
    late = {key: value for key, value in event.items() if key != "statusOnly"}
    broker.event({**envelope, "event": {**late, "seq": 6, "summary": "private"}})
    state = broker.operations[event["operationId"]]
    assert state["status"] == "succeeded" and state["seq"] == 5 and "summary" not in state


@pytest.mark.asyncio
@pytest.mark.parametrize("session_id", [None, "existing-child"])
async def test_stop_after_admission_before_wire_send_leaves_device_task_unstarted(session_id, monkeypatch):
    sent = []

    async def request(method, payload):
        sent.append(payload["operation"])
        return {**target("d", session_id or "new-child", "child-turn"), "status": "accepted"}

    broker = DeviceDelegations("parent", request, lambda: "parent-turn")

    async def admitted(*args, **kwargs):
        asyncio.get_running_loop().call_soon(broker.stop, "parent-turn")

    monkeypatch.setattr(broker, "check_grant", admitted)
    with pytest.raises(RequestError, match="PARENT_TURN_INACTIVE"):
        await broker.start("d", "work", session_id=session_id, title=None if session_id else "Work")
    assert sent == []
    assert list(broker.operations.values())[0]["status"] == "rejected"


def approval():
    return {"approvalRequestId": "approval-1", "title": "Write a file",
            "expiresAt": "2031-01-01T00:00:00Z", "decisions": ["allow_once", "deny"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["allow_once", "deny", "approve_session", "reject", None])
async def test_delegated_approval_uses_one_card_and_delivers_only_its_users_choice(decision):
    card = approval()
    if decision not in ("allow_once", "deny"):
        del card["decisions"]
        card["options"] = [
            {"optionId": "approve_session", "kind": "allow_always", "name": "Allow this directory"},
            {"optionId": "reject", "kind": "reject_once", "name": "Reject"},
        ]
    cards, calls = [], []
    shown = asyncio.Event()
    clicked = asyncio.get_running_loop().create_future()
    async def ask(*args):
        cards.append(args)
        shown.set()
        return await clicked
    async def deliver(method, params):
        calls.append((method, params))
        return {"applied": True}
    log = Log()
    broker = DeviceDelegations("cloud", deliver, lambda: "parent", log, ask_permission=ask)
    broker.save({**target(), "operationId": "op", "parentTurnId": "parent", "status": "running", "seq": 0})
    event = {"version": 1, "sessionId": "cloud", "event": {
        **target(), "operationId": "op", "seq": 1, "status": "waiting_approval", "approval": card}}
    assert broker.event(event) == {"recorded": True}
    broker.event(event)
    await asyncio.wait_for(shown.wait(), 1)
    broker.end("parent")
    assert cards == [("cloud", "d", card)] and not calls
    with pytest.raises(ValueError, match="conflicting device approval descriptor"):
        broker.event({**event, "event": {**event["event"], "seq": 2,
                      "approval": {**card, "title": "A different request"}}})
    clicked.set_result(decision)
    await asyncio.gather(*broker.pending)
    expected = {"outcome": "selected", "optionId": decision} if decision else {"outcome": "cancelled"}
    assert calls == [("device/request", {
        "version": 1, "sessionId": "cloud", "deviceId": "d", "operation": "permission.apply_decision",
        "operationId": "approval-1", "args": {"sessionId": "s", "turnId": "t",
        "approvalRequestId": "approval-1", "outcome": expected},
    })]
    assert broker.next_wake() is None
    reopened = DeviceDelegations("cloud", deliver, lambda: "", log, ask_permission=ask)
    reopened.restore_approvals()
    assert not reopened.pending


@pytest.mark.asyncio
@pytest.mark.parametrize("rpc_error", [False, True])
@pytest.mark.parametrize("earlier_unknown", [False, True])
async def test_rejected_child_cancel_only_keeps_approval_blocked_after_unknown_delivery(rpc_error, earlier_unknown):
    cancel_started = asyncio.Event()
    reject_cancel = asyncio.Event()
    viewer_requests = []
    applied = []
    unknown = earlier_unknown

    async def ask(*args):
        viewer_requests.append(args)
        return "allow_once"

    async def request(_method, params):
        nonlocal unknown
        if params["operation"] == "permission.apply_decision":
            applied.append(params["args"])
            return {"applied": True}
        assert params["operation"] == "session.cancel"
        if unknown:
            unknown = False
            raise RequestError(-32008, "DEVICE_DELIVERY_UNKNOWN", {"deviceId": "d", "delivery": "unknown"})
        cancel_started.set()
        await reject_cancel.wait()
        if rpc_error:
            raise RequestError(-32602, "TURN_NOT_AUTHORIZED")
        return {"error": {"code": "TURN_NOT_AUTHORIZED"}}

    broker = DeviceDelegations("cloud", request, lambda: "parent", Log(), ask_permission=ask)
    broker.save({**target(), "operationId": "op", "parentTurnId": "parent", "status": "running", "seq": 0})
    cancel_task = None
    try:
        if earlier_unknown:
            with pytest.raises(RequestError, match="DEVICE_DELIVERY_UNKNOWN"):
                await broker.cancel_target(target())
        cancel_task = asyncio.create_task(broker.cancel_target(target()))
        await asyncio.wait_for(cancel_started.wait(), 1)
        card = approval()
        assert broker.event({"version": 1, "sessionId": "cloud", "event": {
            **target(), "operationId": "op", "seq": 1, "status": "waiting_approval", "approval": card,
        }}) == {"recorded": True}
        assert not broker.pending

        reject_cancel.set()
        if rpc_error:
            with pytest.raises(RequestError, match="TURN_NOT_AUTHORIZED"):
                await cancel_task
        else:
            assert await cancel_task == {"error": {"code": "TURN_NOT_AUTHORIZED"}}
        await asyncio.wait_for(asyncio.gather(*broker.pending), 1)
        if earlier_unknown:
            assert not viewer_requests and not applied
        else:
            assert viewer_requests == [("cloud", "d", card)]
            assert applied == [{"sessionId": "s", "turnId": "t", "approvalRequestId": "approval-1",
                                "outcome": {"outcome": "selected", "optionId": "allow_once"}}]
    finally:
        reject_cancel.set()
        if cancel_task is not None:
            await asyncio.gather(cancel_task, return_exceptions=True)
        await broker.aclose()


@pytest.mark.asyncio
async def test_delegation_ending_while_card_is_open_cannot_authorize_a_stale_file_request():
    async def ask(*args):
        await asyncio.Future()
    async def deliver(*args):
        pytest.fail("stale decision reached the device")
    broker = DeviceDelegations("cloud", deliver, lambda: "parent", ask_permission=ask)
    broker.save({**target(), "operationId": "op", "parentTurnId": "parent", "status": "running", "seq": 0})
    envelope = {"version": 1, "sessionId": "cloud"}
    child = {**target(), "operationId": "op"}
    broker.event({**envelope, "event": {**child, "seq": 1, "status": "waiting_approval", "approval": approval()}})
    await asyncio.sleep(0)
    broker.event({**envelope, "event": {**child, "seq": 2, "status": "cancelled"}})
    await broker.aclose()
    assert not broker.pending


@pytest.mark.asyncio
async def test_reopening_card_does_not_deliver_an_unoffered_recorded_choice():
    async def unexpected(*args):
        pytest.fail("an unoffered option must not be delivered or displayed")
    broker = DeviceDelegations("cloud", unexpected, lambda: "", Log(), ask_permission=unexpected)
    broker.save({**target(), "operationId": "op", "parentTurnId": "parent", "status": "waiting_approval",
                 "seq": 1, "approval": approval(), "approvalChoice": {"id": "approval-1", "decision": "other"}})
    broker.restore_approvals()
    await asyncio.gather(*broker.pending)
    assert "approvalApplied" not in broker.operations["op"]


@pytest.mark.asyncio
async def test_resume_retries_recorded_decision_without_asking_user_again():
    async def ask(*args):
        pytest.fail("the user's choice was already recorded")
    calls = []
    async def deliver(method, params):
        calls.append(params.copy())
        if len(calls) == 1:
            raise ConnectionError("ack lost")
        return {"applied": True}
    log = Log()
    first = DeviceDelegations("cloud", None, lambda: "parent", log)
    first.save({**target(), "operationId": "op", "parentTurnId": "parent", "status": "waiting_approval",
                "seq": 1, "approval": approval(), "approvalChoice": {"id": "approval-1", "decision": "deny"}})
    broker = DeviceDelegations("cloud", deliver, lambda: "", log, ask_permission=ask)
    broker.restore_approvals()
    await asyncio.gather(*broker.pending)
    assert len(calls) == 2 and calls[0] == calls[1] and calls[1]["args"]["outcome"] == {"outcome": "selected", "optionId": "deny"}
    assert broker.operations["op"]["approvalApplied"] == "approval-1"


@pytest.mark.asyncio
@pytest.mark.parametrize(("entry", "recorded"), [
    ("new", False), ("new", True), ("resume", False), ("prompt", False),
])
async def test_loaded_approval_is_record_only_until_execution_binding(tmp_path, entry, recorded):
    from acp import text_block
    from acp.schema import AllowedOutcome, RequestPermissionResponse
    from box_agent.acp import BoxACPAgent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from examples.device_parent_demo import DeterministicLLM

    cards, decisions = [], []

    class Connection:
        async def session_update(self, *args, **kwargs):
            pass

        async def request_permission(self, **kwargs):
            cards.append(kwargs["session_id"])
            return RequestPermissionResponse(outcome=AllowedOutcome(outcome="selected", option_id="allow_once"))

        async def ext_method(self, method, params):
            assert method == "device/request" and params["operation"] == "permission.apply_decision"
            decisions.append(params["args"]["outcome"]["optionId"])
            return {"applied": True}

    config = Config(tools=ToolsConfig(), llm=LLMConfig(api_key="test"),
                    agent=AgentConfig(workspace_dir=str(tmp_path)))
    adapter = BoxACPAgent(Connection(), config, DeterministicLLM(), [], "test")
    opts = {"device": {"version": 1}}
    child = {**target(), "operationId": "op"}
    try:
        await adapter.initialize(1, deviceApprovalRelay=True)
        created = await adapter.new_session(str(tmp_path), **opts)
        sid = created.session_id
        adapter._sessions[sid].device_delegations.save({
            **child, "status": "running", "seq": 0, "parentTurnId": "first",
        })
        await adapter.load_session(str(tmp_path), sid, **opts)
        broker = adapter._sessions[sid].device_delegations
        await adapter.ext_method("device/event", {"version": 1, "sessionId": sid, "event": {
            **child, "seq": 1, "status": "waiting_approval", "approval": approval(),
        }})
        assert broker.operations["op"]["status"] == "waiting_approval"
        assert not broker.pending and not cards and not decisions
        if recorded:
            broker.save({**broker.operations["op"], "approvalChoice": {"id": "approval-1", "decision": "deny"}})
        if entry == "new":
            other = await adapter.new_session(str(tmp_path), **opts)
            assert other.session_id != sid and not cards and not decisions
            return
        elif entry == "resume":
            await adapter.resume_session(str(tmp_path), sid, **opts)
        else:
            await adapter.prompt(sid, [text_block('{"operation":"unavailable"}')])
        broker = adapter._sessions[sid].device_delegations
        await asyncio.wait_for(asyncio.gather(*broker.pending), 5)
        assert cards == ([] if recorded else [sid])
        assert decisions == (["deny"] if recorded else ["allow_once"])
        assert broker.operations["op"]["approvalApplied"] == "approval-1"
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [
    "not_sent", "not_sent_before_click", "error_result", "unknown", "not_sent_after_unknown", "accepted", "stopped",
])
async def test_click_during_cancel_is_delivered_only_after_definite_non_delivery(outcome):
    shown, cancelling, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    click = asyncio.get_running_loop().create_future()
    decisions, cancel_ids = [], []

    async def ask(*args):
        shown.set()
        return await click

    async def request(method, params):
        if method == "device/request" and params["operation"] == "permission.apply_decision":
            decisions.append(params["args"]["outcome"]["optionId"])
            return {"applied": True}
        cancelling.set()
        await release.wait()
        cancel_ids.append(params["operationId"])
        data = {"deviceId": "d", "delivery": "not_sent"}
        if outcome == "unknown" or (outcome == "not_sent_after_unknown" and len(cancel_ids) == 1):
            raise ConnectionError("lost ack")
        if outcome == "accepted":
            return {"accepted": True}
        if outcome == "error_result":
            return {"error": {"code": -32004, "message": "DEVICE_OFFLINE", "data": data}}
        raise RequestError(-32004, "DEVICE_OFFLINE", data)

    broker = DeviceDelegations("cloud", request, lambda: "parent", Log(), ask_permission=ask)
    try:
        child = {**target(), "operationId": "op"}
        broker.save({**child, "parentTurnId": "parent", "seq": 0, "status": "running"})
        broker.event({"version": 1, "sessionId": "cloud", "event": {
            **child, "seq": 1, "status": "waiting_approval", "approval": approval(),
        }})
        await asyncio.wait_for(shown.wait(), 1)
        cancel = asyncio.create_task(broker.cancel_target(target()))
        await asyncio.wait_for(cancelling.wait(), 1)
        if outcome != "not_sent_before_click":
            click.set_result("allow_once")
            await asyncio.wait_for(asyncio.gather(*broker.pending), 1)
            assert broker.operations["op"]["approvalChoice"]["decision"] == "allow_once"
        assert not decisions
        if outcome == "stopped":
            broker.stop("parent")
        release.set()
        if outcome not in {"accepted", "error_result"}:
            with pytest.raises(RequestError):
                await cancel
        else:
            await cancel
        if outcome == "not_sent_before_click":
            click.set_result("allow_once")
        if outcome == "not_sent_after_unknown":
            with pytest.raises(RequestError) as refused:
                await broker.cancel_target(target())
            assert refused.value.data["delivery"] == "not_sent"
            assert len(cancel_ids) == 2 and cancel_ids[0] == cancel_ids[1]
        if outcome != "stopped":
            await asyncio.wait_for(asyncio.gather(*broker.pending), 1)
        assert decisions == (["allow_once"] if outcome in {"not_sent", "not_sent_before_click", "error_result"} else [])
    finally:
        release.set()
        await asyncio.wait_for(broker.aclose(), 1)
    await asyncio.sleep(0)  # Drain the tracked tasks' completion callbacks.
    assert not broker.pending
    assert not broker.stop_cancels


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["offline", "connection_lost"])
async def test_close_settles_inflight_cancel_and_stop_retry_without_approval(failure):
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def request(method, params):
        calls.append(params.copy())
        entered.set()
        await release.wait()
        if failure == "connection_lost":
            raise ConnectionError("cancel acknowledgement lost")
        raise RequestError(-32004, "DEVICE_OFFLINE", {"deviceId": "d", "delivery": "not_sent"})

    broker = DeviceDelegations("cloud", request, lambda: "parent", Log())
    broker.save({**target(), "operationId": "op", "parentTurnId": "parent",
                 "status": "running", "seq": 0})
    cancel = asyncio.create_task(broker.cancel_target(target()))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        broker.stop("parent")
        release.set()
        with pytest.raises(RequestError):
            await cancel
    finally:
        release.set()
        await asyncio.wait_for(broker.aclose(), 1)

    await asyncio.sleep(0)  # Drain the tracked tasks' completion callbacks.
    assert not broker.pending
    assert not broker.stop_cancels
    assert "parent" in broker.stopped_turns
    assert not broker.operations["op"].get("stopCancelAcknowledged")
    before = len(calls)
    broker.retry_stopped_cancellations()
    await asyncio.sleep(0)
    assert not broker.pending and len(calls) == before


class Log:
    def __init__(self):
        self.events = []
    def flush(self):
        pass
    def append(self, kind, data, **kwargs):
        self.events.append({"type": kind, "data": deepcopy(data)})


@pytest.mark.asyncio
async def test_pending_wake_uses_parent_turn_or_resume_identity(tmp_path):
    from box_agent.session_log import SessionLog

    async def request(*args):
        return {}

    log = SessionLog.create(tmp_path / "logs", session_id="parent", cwd=tmp_path)
    broker = DeviceDelegations("cloud", request, lambda: "parent", log)
    try:
        broker.save({**target(), "operationId": "op", "parentTurnId": "parent",
                     "status": "accepted", "seq": 0})
        broker.end("parent")
        broker.bind_turn_org("parent", "origin-team")
        def event(seq, status):
            return {"version": 1, "sessionId": "cloud", "event": {
                **target(), "operationId": "op", "seq": seq, "status": status}}
        broker.event(event(2, "succeeded"))
        broker.event(event(2, "succeeded"))
        reopened_gap = DeviceDelegations("cloud", request, lambda: "next", log)
        reopened_gap.bind_pending_org("resume-team", replace=True)
        reopened_gap.event(event(1, "running"))
        assert reopened_gap.next_wake() is not None
        assert reopened_gap.wake_org(reopened_gap.next_wake()) == "resume-team"
        broker.event(event(1, "running"))
        broker.bind_pending_org("finishing-team")
        turn = broker.next_wake()
        assert turn is not None
        assert broker.wake_org(turn) == "origin-team"
        # Org is not a durable session default; reopening must select it anew.
        assert all("origin-team" not in str(e["data"]) for e in log.events)
        restored = DeviceDelegations("cloud", request, lambda: "next", log)
        restored.bind_pending_org("", replace=True)
        assert restored.next_wake() is not None
        assert restored.wake_org(restored.next_wake()) == ""
        broker.confirm_receipts({"device": {broker._cursor_key(target()): 2}})
        assert broker.next_wake() is None
    finally:
        await broker.aclose()
        log.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,session_id", [
    ("session.start", None), ("session.send", "local-9"),
])
async def test_device_turn_keeps_parent_org_and_restores_without_reexecution(operation, session_id):
    calls = []
    async def request(method, params):
        calls.append((method, params))
        return {"deviceId": "FixtureDesktopA", "sessionId": "local-9", "turnId": "t1", "status": "accepted"}
    log = Log()
    broker = DeviceDelegations("cloud-3", request, lambda: "parent-1", log)
    with scoped_request_org("origin-team"):
        args = {"deviceId": "FixtureDesktopA", "instruction": "write"}
        if session_id is not None:
            args["sessionId"] = session_id
        result = await invoke_named(DeviceTool(broker, operation), args)
    assert result.success
    op = calls[0][1]["operationId"]
    assert calls[0][0] == "device/request"
    assert calls[0][1]["operation"] == operation
    event = {"version": 1, "sessionId": "cloud-3", "event": {
        "operationId": op, "deviceId": "FixtureDesktopA", "sessionId": "local-9", "turnId": "t1", "seq": 1, "status": "succeeded", "result": {"text": "ok"}}}
    assert broker.event(event) == {"recorded": True}
    broker.end("parent-1")
    turn = broker.next_wake()
    assert turn is not None and broker.wake_org(turn) == "origin-team"
    count = len(log.events)
    broker.event(event)
    assert len(log.events) == count
    restored = DeviceDelegations("cloud-3", request, lambda: "parent-2", log)
    assert restored.operations[op]["status"] == "succeeded"
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_cancel_before_start_receipt_cancels_only_original_child_turn():
    gate = asyncio.Event()
    request_started = asyncio.Event()
    calls = []
    turn = "parent-1"
    async def request(method, params):
        calls.append(params)
        if params["operation"] == "session.start":
            request_started.set()
            await gate.wait()
        return {"deviceId": "FixtureDesktopA", "sessionId": "local-9", "turnId": "t1", "status": "accepted"}
    broker = DeviceDelegations("cloud-3", request, lambda: turn)
    pending = asyncio.create_task(broker.start("FixtureDesktopA", "wait", title="Device task"))
    # Stop after dispatch, while its acceptance receipt is still blocked.
    await asyncio.wait_for(request_started.wait(), 5)
    broker.stop("parent-1")
    turn = "parent-2"
    gate.set()
    result = await pending
    await asyncio.wait_for(asyncio.gather(*broker.pending), 5)
    assert calls[-1]["operation"] == "session.cancel"
    assert calls[-1]["operationId"] != result["operationId"]
    assert calls[-1]["args"] == {"sessionId": "local-9", "turnId": "t1"}
    assert broker.operations[result["operationId"]]["status"] == "accepted"
    assert broker.operations[result["operationId"]]["parentTurnId"] == "parent-1"


@pytest.mark.asyncio
async def test_invalid_tool_arguments_and_wrong_event_identity_are_rejected():
    async def request(*args):
        return {"deviceId": "d", "sessionId": "s", "turnId": "t", "status": "accepted"}
    broker = DeviceDelegations("p", request, lambda: "turn")
    assert not (await DeviceTool(broker, "session.start").invoke({"deviceId": "d"})).success
    result = await broker.start("d", "work", title="Device task")
    with pytest.raises(ValueError, match="identity mismatch"):
        broker.event({"version": 1, "sessionId": "p", "event": {"operationId": result["operationId"], "deviceId": "other"}})

@pytest.mark.asyncio
@pytest.mark.parametrize("cloud_workspace", [False, True])
@pytest.mark.parametrize("runtime_location", ["local", "cloud"])
async def test_acp_device_collaboration_registers_all_tools_before_discovery(
    tmp_path, monkeypatch, cloud_workspace, runtime_location,
):
    import json
    from box_agent.acp import BoxACPAgent
    from box_agent.config import Config, ToolsConfig, LLMConfig, AgentConfig
    from box_agent.tools.engine.engine import DefaultToolEngine
    from examples.device_parent_demo import DeterministicLLM

    monkeypatch.setenv("BOX_AGENT_RUNTIME_LOCATION", runtime_location)

    class Conn:
        async def ext_method(self, method, params):
            pytest.fail("registering the tools must not require a connected device")
        async def session_update(self, *args, **kwargs):
            pass
    adapter = BoxACPAgent(Conn(), Config(tools=ToolsConfig(), llm=LLMConfig(api_key="test"), agent=AgentConfig(workspace_dir=str(tmp_path))), DeterministicLLM(), [], "test")
    try:
        cwd = "/mnt/user/workspaces/季度报告/inputs" if cloud_workspace else str(tmp_path)
        if cloud_workspace:
            monkeypatch.setattr("box_agent.acp._session_workspace_path", lambda path: tmp_path / path.split("/")[-1])
        plain = await adapter.new_session(cwd, [])
        enabled = await adapter.new_session(cwd, [], device={"version": 1})
        state = adapter._sessions[enabled.session_id]
        assert state.device_delegations.workspace_id == ("季度报告" if cloud_workspace else None)
        expected = {"device_list", "session_list", "session_read", "session_start",
                    "session_send", "session_get_turn", "session_wait", "session_cancel", "device_artifact_upload"}
        assert expected == {name for name, tool in state.agent.tools.items() if isinstance(tool, DeviceTool)}
        for name in ("session_start", "session_send"):
            schema = state.agent.tools[name].parameters
            assert schema["properties"]["artifactDelivery"]["enum"] == ["cloud"]
            assert "artifactDelivery" not in schema["required"]
        default_tools = expected if runtime_location == "cloud" else set()
        assert expected.intersection(adapter._sessions[plain.session_id].agent.tools) == default_tools
        await adapter.resume_session(cwd, plain.session_id, [])
        assert expected.intersection(adapter._sessions[plain.session_id].agent.tools) == default_tools
        if cloud_workspace:
            with pytest.raises(RequestError, match="SESSION_WORKSPACE_MISMATCH"):
                await adapter.resume_session("/mnt/user/workspaces/季度报告/other", enabled.session_id, [])
        await adapter.resume_session(cwd, enabled.session_id, [], device={"version": 1, "workspaceId": "other"})
        restored = adapter._sessions[enabled.session_id]
        assert restored.device_delegations.workspace_id == ("季度报告" if cloud_workspace else None)
        assert expected == {name for name, tool in restored.agent.tools.items() if isinstance(tool, DeviceTool)}
        agent = restored.agent
        engine = DefaultToolEngine(tools=agent.tools, tool_exposure=agent.mcp_tool_exposure)
        assert expected.intersection(engine.prepare_tools().targets) == {"device_list"}
        deferred = expected - {"device_list"}
        search = await agent.tools["tool_search"].invoke({"tool_names": sorted(deferred)})
        matches = json.loads(search.content)["activated"]
        assert {item["name"] for item in matches} == deferred
        assert all(item["tool_ref"] and item["input_schema"] == agent.tools[item["name"]].parameters
                   for item in matches)
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("version, on_demand, granted", [
    (1, True, True), (2, True, True), (2, True, False), (1, False, True), (2, False, True),
])
async def test_device_history_discovery_preserves_execution_grants(tmp_path, version, on_demand, granted):
    import json
    from acp import text_block
    from acp.schema import AllowedOutcome, RequestPermissionResponse
    from box_agent.acp import BoxACPAgent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from box_agent.device_delegation import TOOL_NAMES
    from examples.device_parent_demo import DeterministicLLM

    requests, calls, cards = [], [], []

    class Model(DeterministicLLM):
        async def generate_stream(self, messages, tools=None, **kwargs):
            requests.append((list(messages), {tool.name: tool for tool in tools}))
            async for event in super().generate_stream(messages, tools=tools, **kwargs):
                yield event

    class Conn:
        async def ext_method(self, method, params):
            calls.append(params)
            if params["operation"] == "list":
                return {"devices": [{"deviceId": "d", "deviceName": "Work PC", "online": True,
                                     "capabilities": ["session.history"], "authorization": {"execute": granted}}]}
            return {"sessionId": "child", "messages": [{"text": "history result"}]}

        async def request_permission(self, **kwargs):
            cards.append(kwargs["tool_call"].raw_input)
            return RequestPermissionResponse(outcome=AllowedOutcome(outcome="selected", option_id="decline"))

        async def session_update(self, *args, **kwargs):
            pass

    config = Config(agent=AgentConfig(workspace_dir=str(tmp_path), tool_interface_version=version),
                    tools=ToolsConfig(on_demand_tool_exposure=on_demand), llm=LLMConfig(api_key="test"))
    adapter = BoxACPAgent(Conn(), config, Model(), [], "test")
    try:
        sid = (await adapter.new_session(str(tmp_path), [], device={"version": 1})).session_id
        prompt = {"operation": "session.read", "deviceName": "Work PC", "args": {"sessionId": "child"}}
        await adapter.prompt(sid, [text_block(json.dumps(prompt))], sourceDeviceId="d")
        first_messages, first_tools = requests[0]
        device_names = set(TOOL_NAMES.values())
        history = requests[-1][0]
        results = [m for m in history if m.role == "tool"]
        assert results[0].name == "device_list"
        device, = json.loads(results[0].content)["devices"]
        assert device["deviceName"] == prompt["deviceName"] and "deviceId" not in device
        assert device["authorization"]["execute"] is granted
        if granted:
            assert not cards
            assert [call["operation"] for call in calls] == ["list", "session.read"]
            assert calls[-1]["deviceId"] == "d" and calls[-1]["args"] == prompt["args"]
            assert "history result" in results[-1].content
        else:
            assert cards == [{"action": "grant_device_permission", "deviceId": "d", "permission": "execute"}]
            # A negative discovery result is rechecked before requesting a grant.
            assert [call["operation"] for call in calls] == ["list", "list"]
            assert "DEVICE_PERMISSION_DENIED" in results[-1].content

        if not on_demand:
            assert device_names <= first_tools.keys()
            assert "tool_search" not in first_tools["device_list"].description
            assert [m.name for m in results] == ["device_list", "session_read"]
            return
        assert device_names.intersection(first_tools) == {"device_list"}
        assert "tool_search" in first_tools
        for name in device_names - {"device_list"}:
            assert name in first_tools["device_list"].description
            assert not any(name in str(m.content) for m in first_messages if m.name == "tool_descriptions")
        assert [m.name for m in results] == ["device_list", "tool_search", "session_read"]
        found = json.loads(results[1].content)["activated"]
        assert [row["name"] for row in found] == ["session_read"]
        if version == 2:
            assert all(tools.keys() == first_tools.keys() for _, tools in requests)
            assert any(call.function.name == "call_tool" and
                       call.function.arguments["tool_ref"] == found[0]["tool_ref"]
                       for m in history for call in m.tool_calls or ())
        else:
            assert device_names.intersection(requests[-1][1]) == {"device_list", "session_read"}
    finally:
        await adapter.aclose()


@pytest.mark.parametrize("meta", [{"device": {"version": "1"}}, {"device": None}, {"utility": True}])
def test_cloud_default_preserves_explicit_device_validation_and_tool_free_utility_sessions(monkeypatch, meta):
    from box_agent.acp import _device_enabled

    monkeypatch.setenv("BOX_AGENT_RUNTIME_LOCATION", "cloud")
    assert not _device_enabled(meta)


@pytest.mark.asyncio
@pytest.mark.parametrize("barrier", ["encode", "fsync"])
async def test_acp_device_event_waits_for_worker_checkpoint_and_acknowledges_durable_order(
    tmp_path, monkeypatch, barrier,
):
    import threading

    import box_agent.session_log as session_log
    from box_agent.acp import BoxACPAgent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from examples.device_parent_demo import DeterministicLLM

    class Connection:
        async def ext_method(self, *args):
            pytest.fail("recording progress should not issue another device request")

        async def session_update(self, *args, **kwargs):
            pass

    loop = asyncio.get_running_loop()
    worker_blocked = asyncio.Event()
    release = threading.Event()
    original_encode = session_log._encode_record
    original_fsync = session_log._timed_fsync
    loop_thread = threading.get_ident()

    def pause_worker():
        loop.call_soon_threadsafe(worker_blocked.set)
        assert release.wait(10)

    def encode(record):
        if record.get("type") == "assistant/chunk":
            assert threading.get_ident() != loop_thread
            if barrier == "encode":
                pause_worker()
        if record.get("type") == "device/state":
            assert asyncio.get_running_loop() is loop
        return original_encode(record)

    def fsync(fd):
        if barrier == "fsync" and threading.get_ident() != loop_thread:
            pause_worker()
        original_fsync(fd)

    config = Config(agent=AgentConfig(workspace_dir=str(tmp_path)), tools=ToolsConfig(),
                    llm=LLMConfig(api_key="test"))
    adapter = BoxACPAgent(Connection(), config, DeterministicLLM(), [], "test")
    tasks = []
    try:
        session = await adapter.new_session(str(tmp_path), [], device={"version": 1})
        broker = adapter._sessions[session.session_id].device_delegations
        log = broker.log
        bind_wait_targets(broker, target())
        operation_id = next(iter(broker.operations))
        next_seq = log.event_count
        monkeypatch.setattr(session_log, "_encode_record", encode)
        monkeypatch.setattr(session_log, "_timed_fsync", fsync)

        def checkpoint():
            log.append("assistant/chunk", {"turn": 1, "step": 1, "kind": "text", "content": "checkpoint"})
            log.flush()

        worker = asyncio.create_task(session_log.run_session_write(log, checkpoint))
        tasks.append(worker)
        await asyncio.wait_for(worker_blocked.wait(), 5)
        device_event = asyncio.create_task(adapter.ext_method("device/event", {
            "version": 1, "sessionId": session.session_id, "event": {
                **target(), "operationId": operation_id, "seq": 1, "status": "running",
            },
        }))
        tasks.append(device_event)
        await asyncio.sleep(0)
        assert not device_event.done()
        assert broker.operations[operation_id]["status"] == "accepted"

        release.set()
        assert await asyncio.wait_for(device_event, 5) == {"recorded": True}
        await asyncio.wait_for(worker, 5)
        assert log._durable_event_count == log.event_count
        path = log.path
        log_id = log.header["id"]
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await adapter.aclose()

    reopened = session_log.SessionLog.open(path.parent.parent, session_id=log_id, cwd=tmp_path)
    try:
        assert [(event["seq"], event["type"]) for event in reopened.events[-2:]] == [
            (next_seq, "assistant/chunk"), (next_seq + 1, "device/state"),
        ]
        assert reopened.events[-1]["data"]["status"] == "running"
    finally:
        reopened.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", ["unique", "named", "ambiguous", "missing"])
async def test_real_parent_discovers_and_targets_registered_device_name(tmp_path, selection):
    import json
    from uuid import uuid4
    from acp import text_block
    from box_agent.acp import BoxACPAgent
    from box_agent.config import Config, ToolsConfig, LLMConfig, AgentConfig
    from examples.device_parent_demo import DeterministicLLM
    calls = []
    device_id = str(uuid4())
    device_name = "FixtureDesktop"
    eligible = {"online": True, "capabilities": ["session.execute"], "authorization": {"execute": True}}
    earlier_devices = [
        {**eligible, "deviceId": "OfflineFixture", "online": False},
        {**eligible, "deviceId": "ReadOnlyFixture", "authorization": {"execute": False}},
        {**eligible, "deviceId": "HistoryFixture", "capabilities": ["session.history"]},
    ]
    if selection in {"named", "ambiguous"}:
        earlier_devices.append({**eligible, "deviceId": "AnotherFixture"})

    class Conn:
        async def ext_method(self, method, params):
            calls.append((method, params))
            if params["operation"] == "list":
                if not params["args"]:
                    return {"devices": earlier_devices, "nextCursor": "page-2"}
                assert params["args"] == {"cursor": "page-2"}
                return {"devices": [{**eligible, "deviceId": device_id, "deviceName": device_name}]}
            assert params["deviceId"] == device_id
            return {**target(device_id, "local", "child"), "status": "accepted"}
        async def session_update(self, *args, **kwargs):
            pass
    adapter = BoxACPAgent(Conn(), Config(tools=ToolsConfig(), llm=LLMConfig(api_key="test"), agent=AgentConfig(workspace_dir=str(tmp_path))), DeterministicLLM(), [], "test")
    try:
        response = await adapter.new_session(str(tmp_path), [], device={"version": 1})
        sid = response.session_id
        prompt = {"instruction": "write"}
        if selection == "named":
            prompt["deviceName"] = device_name
        elif selection == "missing":
            prompt["deviceName"] = device_name.lower()
        await asyncio.wait_for(adapter.prompt(sid, [text_block(json.dumps(prompt))]), 20)
        operations = [params["operation"] for _, params in calls]
        if selection in {"ambiguous", "missing"}:
            assert operations == ["list", "list"]
            return
        assert operations == ["list", "list", "session.start"]
        assert calls[-1][1]["args"] == {"title": "Device task", "instruction": "write"}
        op = calls[-1][1]["operationId"]
        assert await adapter.ext_method("device/event", {"version": 1, "sessionId": sid, "event": {
            **target(device_id, "local", "child"), "operationId": op, "seq": 1,
            "status": "succeeded", "result": {"text": "ok"}}}) == {"recorded": True}
    finally:
        await adapter.aclose()

@pytest.mark.asyncio
async def test_cancelled_parent_tool_still_processes_late_start_receipt():
    gate = asyncio.Event()
    started = asyncio.Event()
    calls = []
    async def request(method, params):
        calls.append(params)
        if params["operation"] == "session.start":
            started.set()
            await gate.wait()
        return {"deviceId": "d", "sessionId": "s", "turnId": "old", "status": "accepted"}
    broker = DeviceDelegations("p", request, lambda: "old-parent")
    task = asyncio.create_task(broker.start("d", "wait", title="Device task"))
    await started.wait()
    broker.stop("old-parent")
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    gate.set()
    await asyncio.gather(*broker.pending)
    assert calls[-1]["operation"] == "session.cancel"
    assert calls[-1]["args"]["turnId"] == "old"

@pytest.mark.asyncio
@pytest.mark.parametrize("selection", ["authorized", "current", "named"])
async def test_stdio_parent_emits_id_bearing_device_request_and_acknowledges_event(tmp_path, selection):
    import json
    import sys
    from uuid import uuid4
    device_id = "StdioDesktop-" + uuid4().hex[:8]
    requires_grant = selection != "authorized"
    proc = await asyncio.create_subprocess_exec(sys.executable, "-m", "examples.device_parent_demo", stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    async def send(payload):
        proc.stdin.write((json.dumps({"jsonrpc": "2.0", **payload}) + "\n").encode())
        await proc.stdin.drain()
    async def until(predicate):
        while True:
            line = await asyncio.wait_for(proc.stdout.readline(), 20)
            if not line:
                raise AssertionError((await proc.stderr.read()).decode(errors="replace"))
            msg = json.loads(line)
            if predicate(msg):
                return msg
    try:
        await send({"id": 1, "method": "initialize", "params": {"protocolVersion": 1, "clientCapabilities": {}}})
        assert "result" in await until(lambda m: m.get("id") == 1)
        await send({"id": 2, "method": "session/new", "params": {"cwd": str(tmp_path), "mcpServers": [], "_meta": {"device": {"version": 1}}}})
        response = await until(lambda m: m.get("id") == 2)
        sid = response["result"]["sessionId"]
        instruction = {"instruction": "write"}
        if selection == "named":
            instruction["deviceName"] = "Work desktop"
        await send({"id": 3, "method": "session/prompt", "params": {"sessionId": sid,
                    **({"_meta": {"sourceDeviceId": device_id}} if selection == "current" else {}),
                    "prompt": [{"type": "text", "text": json.dumps(instruction)}]}})
        discovery = await until(lambda m: m.get("method") == "_device/request")
        assert discovery["params"]["operation"] == "list"
        assert "deviceId" not in discovery["params"]
        directory = {"devices": [{
            "deviceId": device_id, "deviceName": "Work desktop", "online": True,
            "authorization": {"execute": not requires_grant},
            "capabilities": ["session.execute"],
        }]}
        await send({"id": discovery["id"], "result": directory})
        if requires_grant:
            preflight = await until(lambda m: m.get("method") == "_device/request")
            assert preflight["params"]["operation"] == "list"
            await send({"id": preflight["id"], "result": directory})
            card = await until(lambda m: m.get("method") == "session/request_permission")
            params = card["params"]
            assert params["sessionId"] == sid and "_meta" not in params
            assert params["toolCall"]["toolCallId"].startswith("device-grant-")
            assert params["toolCall"]["rawInput"] == {
                "action": "grant_device_permission", "deviceId": device_id, "permission": "execute",
            }
            assert [o["optionId"] for o in params["options"]] == ["grant", "decline"]
            await send({"id": 51, "method": "session/new", "params": {"cwd": str(tmp_path), "mcpServers": []}})
            other = (await until(lambda m: m.get("id") == 51))["result"]["sessionId"]
            await send({"id": 52, "method": "session/prompt", "params": {"sessionId": other,
                        "prompt": [{"type": "text", "text": "hello"}]}})
            assert "result" in await until(lambda m: m.get("id") == 52)
            await send({"id": card["id"], "result": {"outcome": {"outcome": "selected", "optionId": "grant"}}})
            verified = await until(lambda m: m.get("method") == "_device/request")
            assert verified["params"]["operation"] == "list"
            directory["devices"][0]["authorization"] = {"execute": True}
            await send({"id": verified["id"], "result": directory})
        request = await until(lambda m: m.get("method") == "_device/request")
        assert "id" in request
        assert request["params"]["operation"] == "session.start"
        assert request["params"]["deviceId"] == device_id
        await send({"id": request["id"], "result": {**target(device_id, "local", "child"), "status": "accepted"}})
        await until(lambda m: m.get("id") == 3)
        await send({"id": 4, "method": "_device/event", "params": {"version": 1, "sessionId": sid, "event": {
            **target(device_id, "local", "child"), "operationId": request["params"]["operationId"],
            "seq": 1, "status": "succeeded", "result": {"text": "ok"},
        }}})
        assert (await until(lambda m: m.get("id") == 4))["result"] == {"recorded": True}
    finally:
        proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), 10)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()

@pytest.mark.asyncio
async def test_real_parent_stop_targets_direct_child_and_waits_for_cancelled_event(tmp_path):
    from acp import text_block
    from box_agent.acp import BoxACPAgent
    from box_agent.config import Config, ToolsConfig, LLMConfig, AgentConfig
    from examples.device_parent_demo import DeterministicLLM
    started = asyncio.Event()
    cancel_dispatched = asyncio.Event()
    remote_release = asyncio.Event()
    calls = []
    class Conn:
        async def ext_method(self, method, params):
            if params["operation"] == "list":
                return fixture_directory("FixtureDesktopA")
            calls.append(params)
            if params["operation"] == "session.cancel":
                cancel_dispatched.set()
                await remote_release.wait()
            else:
                started.set()
            return {"deviceId": "FixtureDesktopA", "sessionId": "local", "turnId": "child", "status": "accepted"}
        async def session_update(self, *args, **kwargs):
            pass
    adapter = BoxACPAgent(Conn(), Config(tools=ToolsConfig(), llm=LLMConfig(api_key="test"), agent=AgentConfig(workspace_dir=str(tmp_path))), DeterministicLLM(), [], "test")
    try:
        response = await adapter.new_session(str(tmp_path), [], device={"version": 1})
        sid = response.session_id
        task = asyncio.create_task(adapter.prompt(sid, [text_block('{"deviceName":"Work PC","instruction":"wait","hold":true}')]))
        await asyncio.wait_for(started.wait(), 20)
        turn_id = calls[0]["parentTurnId"]
        accepted = await asyncio.wait_for(
            adapter.ext_method("device/cancel_turn", {"sessionId": sid, "turnId": turn_id}), 1,
        )
        assert accepted == {"accepted": True}
        assert (await asyncio.wait_for(task, 20)).stop_reason == "cancelled"
        await asyncio.wait_for(cancel_dispatched.wait(), 5)
        assert not remote_release.is_set()
        assert [c["operation"] for c in calls] == ["session.start", "session.cancel"]
        broker = adapter._sessions[sid].device_delegations
        op = calls[0]["operationId"]
        assert broker.operations[op]["status"] == "accepted"
        broker.event({"version": 1, "sessionId": sid, "event": {"operationId": op, "deviceId": "FixtureDesktopA", "sessionId": "local", "turnId": "child", "seq": 1, "status": "cancelled"}})
        assert broker.operations[op]["status"] == "cancelled"
        assert broker.operations[op]["parentTurnId"] in broker.stopped_turns
        assert broker.next_wake() is None
        assert broker.request_injections([]) == ()
    finally:
        remote_release.set()
        await adapter.aclose()


@pytest.mark.asyncio
async def test_deterministic_child_uses_real_file_tool_in_session_workspace(tmp_path):
    from acp import text_block
    from box_agent.acp import BoxACPAgent
    from box_agent.config import Config, ToolsConfig, LLMConfig, AgentConfig
    from examples.device_parent_demo import DeterministicLLM
    class Conn:
        async def session_update(self, *args, **kwargs):
            pass
    adapter = BoxACPAgent(Conn(), Config(tools=ToolsConfig(), llm=LLMConfig(api_key="test"), agent=AgentConfig(workspace_dir=str(tmp_path))), DeterministicLLM(), [], "test")
    try:
        response = await adapter.new_session(str(tmp_path), [])
        await asyncio.wait_for(adapter.prompt(response.session_id, [text_block('write result.txt')]), 20)
        assert (tmp_path / "result.txt").read_text() == "ok"
    finally:
        await adapter.aclose()

@pytest.mark.asyncio
async def test_real_session_log_restores_device_state_and_stop_intent(tmp_path):
    from box_agent.session_log import SessionLog
    async def request(method, params):
        return {"deviceId": "d", "sessionId": "s", "turnId": "child", "status": "accepted"}
    root = tmp_path / "logs"
    log = SessionLog.create(root, session_id="parent", cwd=tmp_path)
    broker = DeviceDelegations("parent-acp", request, lambda: "turn-1", log)
    result = await broker.start("d", "wait", title="Device task")
    broker.stop("turn-1")
    await asyncio.wait_for(asyncio.gather(*broker.pending), 5)
    log.close()
    reopened = SessionLog.open(root, session_id="parent", cwd=tmp_path)
    try:
        restored = DeviceDelegations("parent-acp", request, lambda: "turn-2", reopened)
        record = restored.operations[result["operationId"]]
        assert record["turnId"] == "child"
        assert record["cancelRequested"] is True
        assert "turn-1" in restored.stopped_turns
        assert record["status"] == "accepted"
    finally:
        reopened.close()

@pytest.mark.asyncio
async def test_events_before_acceptance_preserve_terminal_state_and_reject_late_progress():
    broker = None
    async def request(method, params):
        broker.event({"version": 1, "sessionId": "p", "event": {
            "operationId": params["operationId"], "deviceId": "d", "sessionId": "s", "turnId": "t", "seq": 2, "status": "succeeded", "result": {"text": "ok"}}})
        return {"deviceId": "d", "sessionId": "s", "turnId": "t", "status": "accepted"}
    broker = DeviceDelegations("p", request, lambda: "parent")
    result = await broker.start("d", "work", title="Device task")
    op = result["operationId"]
    assert broker.operations[op]["status"] == "accepted"
    for seq in (1, 2, 3):
        broker.event({"version": 1, "sessionId": "p", "event": {
            "operationId": op, "deviceId": "d", "sessionId": "s", "turnId": "t", "seq": seq, "status": "running", "parentTurnId": "forged"}})
    assert broker.operations[op]["status"] == "succeeded"
    assert broker.operations[op]["parentTurnId"] == "parent"
    assert broker.operations[op]["seq"] == 2

@pytest.mark.asyncio
@pytest.mark.parametrize("operation,arguments,response", [
    ("list", {"cursor": "page-1", "limit": 2}, {"devices": [{"deviceId": "history-only", "online": False, "capabilities": ["session.history"], "authorization": {"execute": False}}], "nextCursor": "page-2"}),
    ("session.list", {"deviceId": "d", "cursor": "p1", "limit": 1}, {"sessions": [{"sessionId": "s", "title": "authorized", "workspaceDir": "/original", "status": "idle"}], "nextCursor": "p2"}),
    ("session.read", {"deviceId": "d", "sessionId": "s", "limit": 1}, {"sessionId": "s", "messages": [{"role": "user", "content": "hello", "turnId": "t"}], "nextCursor": "p2"}),
    ("session.get_turn", target(), {**target(), "status": "running", "deviceOnline": True, "source": "device", "observedAt": "2026-11-18T10:00:00Z", "seq": 1}),
    ("session.wait", {"targets": [target()], "timeoutMs": 0}, {"results": [], "timedOut": True, "states": [{**target(), "status": "running", "source": "device"}]}),
])
async def test_query_tools_route_valid_arguments_and_deliver_full_response(operation, arguments, response):
    calls = []
    async def request(method, params):
        calls.append((method, params))
        return response
    broker = DeviceDelegations("parent", request, lambda: "turn")
    if operation == "session.wait":
        bind_wait_targets(broker, *arguments["targets"])
    tool = DeviceTool(broker, operation)
    result = await invoke_named(tool, arguments)
    assert result.success
    assert result.raw_output == response
    import json
    assert json.loads(result.content) == broker.model_target(response)
    assert "deviceId" not in result.content
    assert calls[0][0] == "device/request"
    payload = calls[0][1]
    assert payload["operation"] == operation
    assert payload["sessionId"] == "parent"
    assert payload["operationId"]
    assert payload["args"] == {k: v for k, v in arguments.items() if k != "deviceId"}
    assert broker.consumed == {}
    assert len(calls) == 1  # wait timeout never sends cancellation


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,arguments", [
    ("list", {"limit": 0}), ("session.list", {}),
    ("session.read", {"deviceName": "Work PC"}),
    ("session.start", {"deviceName": "Work PC", "title": "Device task", "instruction": ""}),
    ("session.start", {"deviceName": "Work PC", "title": "Device task", "instruction": "  "}),
    ("session.start", {"deviceName": "Work PC", "title": "Device task", "instruction": "x" * 4097}),
    ("session.send", {"deviceName": "Work PC", "instruction": "hi"}),
    ("session.get_turn", {"operationId": 1}),
    ("session.wait", {"targets": [{"deviceName": "Work PC", "sessionId": "s", "turnId": "t", "afterSeq": 1}]}),
    ("session.cancel", {"operationId": "x", "turnId": "untrusted"}),
])
async def test_each_device_tool_validates_before_rpc(operation, arguments):
    async def request(*args):
        pytest.fail("invalid arguments reached transport")
    result = await DeviceTool(DeviceDelegations("p", request, lambda: "t"), operation).invoke(arguments)
    assert not result.success
    assert result.raw_output["code"] == "INVALID_TOOL_ARGUMENTS"


@pytest.mark.asyncio
async def test_send_tracks_new_child_turn_and_get_carries_exact_local_identity():
    calls = []
    async def request(method, params):
        calls.append(params)
        if params["operation"] == "session.send":
            return {"deviceId": "d", "sessionId": "original", "turnId": "new-turn", "status": "accepted"}
        return {"deviceId": "d", "sessionId": "original", "turnId": "new-turn", "status": "running", "seq": 1, "deviceOnline": True, "source": "device", "observedAt": "now"}
    broker = DeviceDelegations("p", request, lambda: "parent-turn")
    sent = await invoke_named(DeviceTool(broker, "session.send"), {"deviceId": "d", "sessionId": "original", "instruction": "continue"})
    assert sent.success
    assert "operationId" not in sent.raw_output
    op = calls[0]["operationId"]
    assert calls[0]["args"] == {"sessionId": "original", "instruction": "continue"}
    got = await invoke_named(DeviceTool(broker, "session.get_turn"), target("d", "original", "new-turn"))
    assert got.raw_output["source"] == "device"
    assert calls[1]["deviceId"] == "d"
    assert calls[1]["args"] == {"sessionId": "original", "turnId": "new-turn"}
    assert broker.operations[op]["parentTurnId"] == "parent-turn"


@pytest.mark.asyncio
@pytest.mark.parametrize("discovery", ["session.list", "session.read"])
async def test_new_parent_can_send_and_cancel_discovered_turn_without_rebinding_its_result(discovery):
    calls = []
    previous = target("d", "shared-child", "old-turn")
    current = target("d", "shared-child", "new-turn")

    async def request(method, payload):
        calls.append(payload)
        operation = payload["operation"]
        if operation not in {"session.cancel", "session.wait"}:
            assert payload["sessionId"] == "cloud-b"
        if operation == "session.list":
            return {"sessions": [{"sessionId": "shared-child", "status": "idle"}]}
        if operation == "session.read":
            return {"sessionId": "shared-child", "messages": [{"text": "old result"}]}
        if operation == "session.send":
            return {**current, "status": "accepted"}
        if operation == "session.cancel":
            return {**payload["args"], "accepted": True}
        if operation == "session.wait":
            assert payload["sessionId"] in {"cloud-a", "cloud-b"}
            return {"timedOut": True, "results": [], "states": [
                {**item, "status": "running", "seq": 1, "source": "device"}
                for item in payload["args"]["targets"]
            ]}
        assert operation == "session.get_turn"
        return {**current, "status": "running", "seq": 1, "source": "device"}

    original = DeviceDelegations("cloud-a", request, lambda: "parent-a")
    original.save({**previous, "operationId": "old-operation", "parentTurnId": "parent-a",
                   "status": "succeeded", "seq": 1, "summary": "old result"})
    before = deepcopy(original.operations)
    broker = DeviceDelegations("cloud-b", request, lambda: "parent-b")
    args = {"deviceId": "d"}
    if discovery == "session.read":
        args["sessionId"] = "shared-child"
    assert (await invoke_named(DeviceTool(broker, discovery), args)).success
    assert broker.operations == {}

    sent = await invoke_named(DeviceTool(broker, "session.send"), {
        "deviceId": "d", "sessionId": "shared-child", "instruction": "new work",
    })
    assert sent.success and sent.raw_output["turnId"] == "new-turn"
    dispatch = calls[-1]
    assert dispatch["parentTurnId"] == "parent-b"
    assert dispatch["args"] == {"sessionId": "shared-child", "instruction": "new work"}
    operation = dispatch["operationId"]
    assert operation != "old-operation"
    assert broker.operations[operation]["parentTurnId"] == "parent-b"

    event = {**current, "operationId": operation, "seq": 1, "status": "running"}
    assert broker.event({"version": 1, "sessionId": "cloud-b", "event": event}) == {"recorded": True}
    with pytest.raises(ValueError, match="unknown device operation"):
        original.event({"version": 1, "sessionId": "cloud-a", "event": event})
    assert (await invoke_named(DeviceTool(broker, "session.get_turn"), current)).success
    assert (await invoke_named(DeviceTool(broker, "session.wait"), {"targets": [current]})).success
    assert (await invoke_named(DeviceTool(broker, "session.cancel"), current)).success
    assert calls[-1]["args"] == {"sessionId": "shared-child", "turnId": "new-turn"}
    for parent, foreign in ((original, current), (broker, previous)):
        waited = await invoke_named(DeviceTool(parent, "session.wait"), {"targets": [foreign], "timeoutMs": 0})
        assert waited.success and waited.raw_output["states"][0]["turnId"] == foreign["turnId"]
        cancelled = await invoke_named(DeviceTool(parent, "session.cancel"), foreign)
        assert cancelled.success and cancelled.raw_output["accepted"] is True
        assert calls[-1]["args"] == {"sessionId": foreign["sessionId"], "turnId": foreign["turnId"]}
    assert original.operations == before
    await broker.aclose()
    await original.aclose()


@pytest.mark.asyncio
async def test_discovered_session_approval_is_relayed_by_the_parent_that_sent_the_new_turn():
    calls, cards = [], []
    child = target("d", "shared-child", "new-turn")

    async def request(method, payload):
        calls.append(payload)
        assert payload["sessionId"] == "cloud-b"
        if payload["operation"] == "session.send":
            return {**child, "status": "accepted"}
        assert payload["operation"] == "permission.apply_decision"
        return {"applied": True}

    async def ask(session_id, device_id, card):
        cards.append((session_id, device_id, card["approvalRequestId"]))
        return "allow_once"

    broker = DeviceDelegations("cloud-b", request, lambda: "parent-b", Log(), ask_permission=ask)
    try:
        receipt = await broker.start("d", "new work", session_id="shared-child")
        broker.event({"version": 1, "sessionId": "cloud-b", "event": {
            **child, "operationId": receipt["operationId"], "seq": 1,
            "status": "waiting_approval", "approval": approval(),
        }})
        await asyncio.wait_for(asyncio.gather(*broker.pending), 1)
        assert cards == [("cloud-b", "d", "approval-1")]
        assert calls[-1]["args"] == {
            "sessionId": "shared-child", "turnId": "new-turn", "approvalRequestId": "approval-1",
            "outcome": {"outcome": "selected", "optionId": "allow_once"},
        }
    finally:
        await broker.aclose()


@pytest.mark.asyncio
async def test_discovered_session_artifacts_stay_with_the_new_parent_after_reopen():
    calls = []
    log = Log()
    child = target("d", "shared-child", "new-turn")
    artifact = {"deviceId": "d", "artifactId": "new-artifact", "name": "report.csv"}

    async def request(method, payload):
        calls.append(payload)
        assert payload["sessionId"] == "cloud-b"
        if payload["operation"] == "session.send":
            return {**child, "status": "accepted"}
        if payload["operation"] == "session.get_turn":
            return {**child, "source": "device", "seq": 1, "status": "succeeded", "complete": True,
                    "result": {"artifactRefs": [artifact]}}
        assert payload["operation"] == "artifact.upload"
        return {**child, **artifact, "destinationDir": "reports",
                "cloudFileRef": "file:///sandbox/cloud-b/reports/report.csv"}

    broker = DeviceDelegations("cloud-b", request, lambda: "parent-b", log,
                               cwd="/mnt/user/workspaces/cloud-b/inputs")
    await broker.start("d", "new work", session_id="shared-child")
    assert (await invoke_named(DeviceTool(broker, "session.get_turn"), child)).success
    await broker.aclose()
    restored = DeviceDelegations("cloud-b", request, lambda: "later-b", log,
                                 cwd="/mnt/user/workspaces/cloud-b/inputs")
    try:
        uploaded = await DeviceTool(restored, "artifact.upload").invoke({
            "artifactId": "new-artifact", "destinationDir": "reports",
        })
        assert uploaded.success
        assert calls[-1]["workspaceId"] == "cloud-b"
        assert calls[-1]["args"] == {"sessionId": "shared-child", "turnId": "new-turn",
                                      "artifactId": "new-artifact", "destinationDir": "reports"}
        sent_count = len(calls)
        assert not (await DeviceTool(restored, "artifact.upload").invoke({
            "artifactId": "old-parent-artifact", "destinationDir": "reports",
        })).success
        assert len(calls) == sent_count
    finally:
        await restored.aclose()


@pytest.mark.asyncio
async def test_discovery_ignores_unknown_capability_groups():
    async def request(*args):
        return {"devices": [{"deviceId": "d", "capabilities": [
            "session.history", "session.execute", "future.capability", "artifact.upload",
        ]}]}

    broker = DeviceDelegations("p", request, lambda: "t")
    result = await DeviceTool(broker, "list").invoke({})
    assert result.success
    assert result.raw_output["devices"][0]["capabilities"] == [
        "session.history", "session.execute", "artifact.upload",
    ]


@pytest.mark.asyncio
async def test_legacy_directory_and_reopened_receipt_use_one_stable_name_without_wire_ids():
    import json

    log = Log()
    calls = []
    page = [{"deviceId": "old-installation"}, {"deviceId": "another", "deviceName": "Office"}]

    async def request(_, params):
        calls.append(params)
        if params["operation"] == "list":
            return {"devices": page}
        assert params["deviceId"] == "old-installation"
        assert "deviceName" not in params["args"]
        if params["operation"] == "session.list":
            return {"sessions": [{"deviceId": "old-installation", "sessionId": "child"}]}
        return {**target("old-installation", "child", "turn"), "status": "accepted"}

    broker = DeviceDelegations("parent", request, lambda: "turn", log)
    listing = await DeviceTool(broker, "list").invoke({})
    name = json.loads(listing.content)["devices"][0]["deviceName"]
    assert name and "old-installation" not in listing.content and "deviceId" not in listing.content
    assert listing.raw_output["devices"][0]["deviceId"] == "old-installation"
    listed = await DeviceTool(broker, "session.list").invoke({"deviceName": name})
    assert json.loads(listed.content)["sessions"] == [{"deviceName": name, "sessionId": "child"}]
    start = DeviceTool(broker, "session.start")
    for invalid in ({"deviceId": "old-installation"}, {"deviceName": "old-installation"}, {"deviceName": "  "}):
        assert not (await start.invoke({**invalid, "title": "Device task", "instruction": "work"})).success
    assert [item["operation"] for item in calls] == ["list", "session.list"]
    receipt = await start.invoke({"deviceName": name, "title": "Device task", "instruction": "work"})
    assert json.loads(receipt.content)["deviceName"] == name
    # A historical device/state record may predate the deviceName field.
    for event in log.events:
        if event["type"] == "device/state":
            event["data"].pop("deviceName", None)
    restored = DeviceDelegations("parent", request, lambda: "next", log)
    assert name in restored.request_injections([])[0].model_content()
    page.reverse()
    relisted = await DeviceTool(restored, "list").invoke({})
    assert json.loads(relisted.content)["devices"][1]["deviceName"] == name
    page[:] = [{"deviceId": "replacement", "deviceName": name}]
    await DeviceTool(restored, "list").invoke({})
    sent = await DeviceTool(restored, "session.send").invoke({
        "deviceName": name, "sessionId": "child", "instruction": "continue",
    })
    assert sent.success and calls[-1]["deviceId"] == "old-installation"
    assert json.loads(sent.content)["deviceName"] == name


@pytest.mark.asyncio
async def test_named_child_keeps_original_device_on_resume_after_directory_reassigns_name():
    import json
    log = Log()
    original = target("installation-a", "child", "t1")
    page = [{"deviceId": original["deviceId"], "deviceName": "Work-PC"}]
    calls = []

    async def request(method, params):
        calls.append(params)
        if params["operation"] == "list":
            return {"devices": page}
        assert params["deviceId"] == original["deviceId"]
        assert "deviceName" not in params["args"]
        if params["operation"] == "session.wait":
            assert params["args"]["targets"] == [original]
            return {"timedOut": True, "results": [], "states": [{**original, "source": "device", "status": "running"}]}
        if params["operation"] == "session.cancel":
            return {"accepted": True}
        return {**original, "status": "accepted"}

    broker = DeviceDelegations("p", request, lambda: "parent", log)
    listed = await DeviceTool(broker, "list").invoke({})
    assert listed.raw_output["devices"][0]["deviceId"] == original["deviceId"]
    assert json.loads(listed.content)["devices"] == [{"deviceName": "Work-PC", "capabilities": []}]
    receipt = await DeviceTool(broker, "session.start").invoke({"deviceName": "Work-PC", "title": "Device task", "instruction": "write"})
    child = {"deviceName": "Work-PC", "sessionId": "child", "turnId": "t1"}
    assert receipt.raw_output == {**original, "status": "accepted"}
    assert json.loads(receipt.content) == {**child, "status": "accepted"}
    assert "installation-a" not in broker.request_injections([])[0].model_content()

    broker = DeviceDelegations("p", request, lambda: "parent", log)
    page[:] = [{"deviceId": "installation-b", "deviceName": "Work-PC"}]
    await DeviceTool(broker, "list").invoke({})
    waited = await DeviceTool(broker, "session.wait").invoke({"targets": [child], "timeoutMs": 0})
    assert json.loads(waited.content)["states"][0]["deviceName"] == "Work-PC"
    assert "installation-a" not in waited.content
    assert (await DeviceTool(broker, "session.cancel").invoke(child)).success
    assert [call["operation"] for call in calls] == ["list", "session.start", "list", "session.wait", "session.cancel"]


@pytest.mark.asyncio
async def test_unresolved_device_name_never_becomes_a_wire_id():
    calls = []
    async def request(method, params):
        calls.append(params["operation"])
        return {"devices": [{"deviceId": key, "deviceName": "PC"} for key in ("a", "b")]}

    broker = DeviceDelegations("p", request, lambda: "parent")
    await DeviceTool(broker, "list").invoke({})
    for fields in ({"deviceName": "PC"}, {"deviceName": "missing"}, {"deviceName": "PC", "deviceId": "a"}):
        result = await DeviceTool(broker, "session.start").invoke({**fields, "title": "Device task", "instruction": "write"})
        assert not result.success
    assert calls == ["list"]


@pytest.mark.asyncio
async def test_unconfirmed_start_never_retries_on_another_installation_with_the_same_name():
    device_id = "original"
    starts = []
    async def request(method, params):
        if params["operation"] == "list":
            return {"devices": [{"deviceId": device_id, "deviceName": "Work-PC"}]}
        starts.append(params["deviceId"])
        raise ConnectionError("connection lost after dispatch")

    broker = DeviceDelegations("p", request, lambda: "parent")
    for device_id in ("original", "replacement"):
        await DeviceTool(broker, "list").invoke({})
        result = await DeviceTool(broker, "session.start").invoke({"deviceName": "Work-PC", "title": "Device task", "instruction": "write"})
        assert not result.success
    assert starts == ["original"]


@pytest.mark.asyncio
async def test_send_busy_and_unauthorized_history_remain_tool_failures():
    class BusyError(Exception):
        code = -32001
    async def request(method, params):
        if params["operation"] == "session.send":
            raise BusyError("SESSION_BUSY")
        return {"error": {"code": "FORBIDDEN", "message": "unauthorized history"}}
    broker = DeviceDelegations("p", request, lambda: "t")
    busy = await invoke_named(DeviceTool(broker, "session.send"), {"deviceId": "d", "sessionId": "s", "instruction": "continue"})
    assert not busy.success and "SESSION_BUSY" in busy.error
    assert busy.raw_output["code"] == -32001
    forbidden = await invoke_named(DeviceTool(broker, "session.read"), {"deviceId": "d", "sessionId": "s"})
    assert not forbidden.success and "FORBIDDEN" in forbidden.error


@pytest.mark.asyncio
async def test_authorized_cloud_parent_can_cancel_another_parents_device_turn():
    calls = []

    async def request(method, params):
        calls.append((method, params))
        return {"accepted": True, "sessionId": "child", "turnId": "original"}

    broker = DeviceDelegations("cloud-c", request, lambda: "parent-turn")
    target = {"deviceId": "desk", "sessionId": "child", "turnId": "original"}
    result = await invoke_named(DeviceTool(broker, "session.cancel"), target)

    assert result.success
    assert result.raw_output["accepted"] is True
    assert calls[0][1]["operation"] == "session.cancel"
    assert calls[0][1]["sessionId"] == "cloud-c"
    assert calls[0][1]["args"] == {"sessionId": "child", "turnId": "original"}
    assert (await invoke_named(DeviceTool(broker, "session.cancel"), target)).success
    assert calls[1][1]["operationId"] == calls[0][1]["operationId"]


@pytest.mark.asyncio
async def test_cross_parent_cancel_rejects_receipt_from_another_device():
    async def request(method, params):
        return {"accepted": True, "deviceId": "other-desk",
                "sessionId": "child", "turnId": "original"}

    broker = DeviceDelegations("cloud-c", request, lambda: "parent-turn")
    target = {"deviceId": "desk", "sessionId": "child", "turnId": "original"}
    with pytest.raises(ValueError, match="identity mismatch"):
        await broker.cancel_target(target)


@pytest.mark.asyncio
async def test_consumption_suppresses_push_but_repeated_wait_returns_same_result():
    from box_agent.schema import Message
    calls = []
    result = {"operationId": "op", "deviceId": "d", "sessionId": "s", "turnId": "t", "status": "succeeded", "seq": 9, "complete": True, "source": "device", "result": {"text": "full output"}}
    async def request(method, params):
        calls.append(params)
        return result if params["operation"] == "session.get_turn" else {"results": [result], "timedOut": False}
    broker = DeviceDelegations("p", request, lambda: "parent")
    got = await invoke_named(DeviceTool(broker, "session.get_turn"), target())
    broker.save({**result, "parentTurnId": "parent"})
    assert broker.request_injections([])
    assert not broker.request_injections([
        Message(role="tool", content=got.content, tool_call_id="full"),
    ])
    assert broker.request_injections([
        Message(role="tool", content=got.content[:20], tool_call_id="preview"),
    ])
    assert broker.consumed == {}
    broker.confirm_receipts(broker.response_receipts([Message(role="tool", content=got.content[:20], tool_call_id="short")]))
    assert broker.consumed == {}
    broker.confirm_receipts(broker.response_receipts([Message(role="tool", content=got.content, tool_call_id="full")]))
    assert broker._consumed_seq(target()) == 9
    for _ in range(2):
        reply = await invoke_named(DeviceTool(broker, "session.wait"), {"targets": [target()], "timeoutMs": 0})
        assert reply.raw_output["results"][0]["status"] == "succeeded"
        assert reply.raw_output["results"][0]["result"] == result["result"]
    assert calls[-1]["args"]["targets"] == [target()]
    assert broker.request_injections([]) == ()
    assert all(c["operation"] != "session.cancel" for c in calls)


@pytest.mark.asyncio
async def test_incomplete_tool_result_is_not_consumed_even_after_model_delivery():
    from box_agent.schema import Message
    async def request(*args):
        return {**target(), "status": "succeeded", "seq": 2, "complete": False, "source": "device", "result": "preview"}
    broker = DeviceDelegations("p", request, lambda: "t")
    result = await invoke_named(DeviceTool(broker, "session.get_turn"), target())
    assert broker.offered == {}
    broker.confirm_receipts(broker.response_receipts([Message(role="tool", content=result.content, tool_call_id="x")]))
    assert broker.consumed == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,args,device_id,response", [
    ("list", {}, None, {"devices": []}),
    ("session.list", {"limit": 1}, "d", {"sessions": [], "nextCursor": "p2"}),
    ("session.read", {"sessionId": "existing", "limit": 1}, "d", {"sessionId": "existing", "messages": []}),
    ("session.start", {"title": "Device task", "instruction": "write"}, "d", {"deviceId": "d", "sessionId": "existing", "turnId": "child", "status": "accepted"}),
    ("session.send", {"sessionId": "existing", "instruction": "continue"}, "d", {"deviceId": "d", "sessionId": "existing", "turnId": "child", "status": "accepted"}),
    ("session.get_turn", {"sessionId": "existing", "turnId": "child"}, "d", {"operationId": "op-existing", "deviceId": "d", "sessionId": "existing", "turnId": "child", "seq": 2, "status": "succeeded", "complete": True, "result": {"text": "ok"}, "source": "device", "deviceOnline": True, "observedAt": "now"}),
    ("session.wait", {"targets": [target("d", "existing", "child")], "timeoutMs": 0}, None, {"results": [], "timedOut": True, "states": [{**target("d", "existing", "child"), "status": "running", "source": "device"}]}),
    ("session.cancel", {"sessionId": "existing", "turnId": "child"}, "d", {"deviceId": "d", "sessionId": "existing", "turnId": "child", "status": "accepted"}),
])
async def test_each_device_operation_runs_through_real_parent_model_dispatch(tmp_path, operation, args, device_id, response):
    import json
    from acp import text_block
    from box_agent.acp import BoxACPAgent
    from box_agent.config import Config, ToolsConfig, LLMConfig, AgentConfig
    from examples.device_parent_demo import DeterministicLLM
    calls = []
    class Conn:
        async def ext_method(self, method, params):
            if params["operation"] == "list" and operation != "list":
                return fixture_directory()
            calls.append((method, params))
            return response
        async def session_update(self, *args, **kwargs):
            pass
    adapter = BoxACPAgent(Conn(), Config(tools=ToolsConfig(), llm=LLMConfig(api_key="test"), agent=AgentConfig(workspace_dir=str(tmp_path))), DeterministicLLM(), [], "test")
    try:
        created = await adapter.new_session(str(tmp_path), [], device={"version": 1})
        state = adapter._sessions[created.session_id]
        state.device_delegations.save({"operationId": "op-existing", "deviceId": "d", "sessionId": "existing", "turnId": "child", "parentTurnId": "older-parent", "seq": 0, "status": "accepted"})
        payload = {"operation": operation, "args": args}
        if device_id:
            payload["deviceName"] = "Work PC"
        elif operation == "session.wait":
            payload["args"] = {**args, "targets": [state.device_delegations.model_target(t) for t in args["targets"]]}
        await asyncio.wait_for(adapter.prompt(created.session_id, [text_block(json.dumps(payload))]), 20)
        assert len(calls) == 1
        assert calls[0][0] == "device/request"
        assert calls[0][1]["operation"] == operation
        assert calls[0][1].get("deviceId") == ("d" if operation == "session.wait" else device_id)
        if operation == "session.get_turn":
            assert state.device_delegations._consumed_seq(target("d", "existing", "child")) == 2
    finally:
        await adapter.aclose()

@pytest.mark.asyncio
async def test_consumed_sequences_restore_and_do_not_regress_on_old_results(tmp_path):
    import json
    from box_agent.session_log import SessionLog
    from box_agent.schema import Message
    async def request(*args):
        return {"results": [], "timedOut": True}
    root = tmp_path / "logs"
    log = SessionLog.create(root, session_id="parent", cwd=tmp_path)
    broker = DeviceDelegations("p", request, lambda: "parent", log)
    messages = []
    responses = []
    for seq in (4, 9, 4):
        result = {"operationId": "op", "status": "succeeded", "seq": seq, "complete": True, "result": "full"}
        content = json.dumps(result)
        broker.offer(content, result)
        message = Message(role="tool", content=content, tool_call_id=str(seq))
        messages.append(message)
        receipts = broker.response_receipts([message])
        if receipts:
            response = Message(role="assistant", content=f"Response for {seq}")
            log.mark_runtime_input_receipts(response, receipts)
            log.append_unlogged_messages(
                [*responses, response], turn=1, step=seq,
            )
            log.flush()
            responses.append(response)
            broker.confirm_receipts(receipts)
    assert broker.consumed == {"op": 9}
    log.close()
    reopened = SessionLog.open(root, session_id="parent", cwd=tmp_path)
    try:
        restored = DeviceDelegations("p", request, lambda: "next-parent", reopened)
        assert restored.consumed == {"op": 9}
        restored.confirm_receipts(restored.response_receipts(messages))
        assert restored.consumed == {"op": 9}
    finally:
        reopened.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,args,response", [
    ("list", {}, {"devices": "malformed"}),
    ("session.read", {"deviceId": "d", "sessionId": "s"}, {"sessionId": "other", "messages": []}),
    ("session.get_turn", target(), {**target("other"), "status": "running"}),
    ("session.wait", {"targets": [target()]}, {"results": [], "timedOut": "false"}),
])
async def test_query_tools_reject_malformed_or_mismatched_responses(operation, args, response):
    async def request(*args):
        return response
    broker = DeviceDelegations("p", request, lambda: "t")
    if operation == "session.wait":
        bind_wait_targets(broker, *args["targets"])
    result = await invoke_named(DeviceTool(broker, operation), args)
    assert not result.success


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [asyncio.TimeoutError, TimeoutError, ConnectionError])
async def test_transport_failure_is_not_reported_as_offline_or_child_failure(failure):
    async def request(*args):
        raise failure("device RPC response lost")
    broker = DeviceDelegations("p", request, lambda: "t")
    result = await invoke_named(DeviceTool(broker, "session.get_turn"), target())
    assert not result.success
    assert "DEVICE_DELIVERY_UNKNOWN" in result.error
    assert result.raw_output == {"code": -32008, "message": "DEVICE_DELIVERY_UNKNOWN",
                                 "data": {"deviceId": "d", "delivery": "unknown"}}
    assert broker.operations == {}
    assert broker.consumed == {}

@pytest.mark.asyncio
async def test_real_provider_failure_before_output_does_not_consume_runtime_injection(tmp_path):
    from acp import text_block
    from box_agent.acp import BoxACPAgent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from box_agent.schema import StreamEvent
    from examples.device_parent_demo import DeterministicLLM

    class Model(DeterministicLLM):
        async def generate_stream(self, messages, *args, **kwargs):
            assert any("pending evidence" in str(m.content) for m in messages)
            yield StreamEvent(type="activity", activity={"phase": "provider_wait"})
            raise RuntimeError("provider failed before output")

    class Conn:
        async def ext_method(self, *args):
            return {}
        async def session_update(self, *args, **kwargs):
            pass

    config = Config(agent=AgentConfig(workspace_dir=str(tmp_path)),
                    tools=ToolsConfig(), llm=LLMConfig(api_key="test"))
    adapter = BoxACPAgent(Conn(), config, Model(), [], "test")
    try:
        created = await adapter.new_session(str(tmp_path), [], device={"version": 1})
        state = adapter._sessions[created.session_id]
        broker = state.device_delegations
        broker.save({**target(), "operationId": "op", "parentTurnId": "p",
                     "status": "succeeded", "seq": 2, "result": "pending evidence"})
        await adapter.prompt(created.session_id, [text_block("Review the device result.")], turnId="C2")
        assert broker.consumed == {}
        assert broker.request_injections([])
        assert not any("pending evidence" in str(m.content) for m in state.agent.messages)
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_terminal_gap_survives_restart_and_wake_intent_reuses_id(tmp_path):
    from box_agent.session_log import SessionLog
    async def request(*args):
        return {}
    root = tmp_path / "logs"
    log = SessionLog.create(root, session_id="parent", cwd=tmp_path)
    broker = DeviceDelegations("p", request, lambda: "C1", log)
    broker.save({"operationId": "op", "deviceId": "d", "parentTurnId": "C1",
                 "status": "accepted", "seq": 0})
    broker.end("C1")
    def event(seq, status):
        return {"version": 1, "sessionId": "p", "event": {
            "operationId": "op", "deviceId": "d", "sessionId": "s",
            "turnId": "t", "seq": seq, "status": status}}
    terminal = event(3, "interrupted")
    assert broker.event(terminal) == {"recorded": True, "throughSeq": 0, "nextSeq": 1}
    assert broker.next_wake() is None
    log.close()
    log = SessionLog.open(root, session_id="parent", cwd=tmp_path)
    try:
        broker = DeviceDelegations("p", request, lambda: "C2", log)
        assert broker.event(terminal)["nextSeq"] == 1
        assert broker.event(event(1, "approval_required"))["nextSeq"] == 2
        assert broker.operations["op"]["status"] == "waiting_approval"
        assert broker.event(event(2, "running"))["throughSeq"] == 3
        assert broker.operations["op"]["status"] == "interrupted"
        turn = broker.next_wake()
        assert UUID(turn).version == 7
        assert broker.next_wake() == turn
    finally:
        log.close()
    log = SessionLog.open(root, session_id="parent", cwd=tmp_path)
    try:
        assert DeviceDelegations("p", request, lambda: "C2", log).next_wake() == turn
    finally:
        log.close()


@pytest.mark.asyncio
async def test_real_parent_wakes_once_and_stale_stop_cannot_cancel_next_turn(tmp_path, monkeypatch):
    from acp import text_block
    from box_agent.acp import BoxACPAgent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from examples.device_parent_demo import DeterministicLLM
    from box_agent.injections import InjectionKind, MessageInjection
    seen = []
    injected = []
    original_apply = MessageInjection.apply

    def observe_injection(self, messages):
        event = original_apply(self, messages)
        if self.injection_id and self.injection_id.startswith("device-state-"):
            injected.append((event, messages[-1].source))
        return event

    monkeypatch.setattr(MessageInjection, "apply", observe_injection)
    wake_started = asyncio.Event()
    release_wake = asyncio.Event()

    class Model(DeterministicLLM):
        async def generate_stream(self, messages, *args, **kwargs):
            snapshot = [m.content for m in messages if isinstance(m.content, str)]
            seen.extend(snapshot)
            if any("Review the device delegation updates" in text for text in snapshot):
                wake_started.set()
                await release_wake.wait()
            async for event in super().generate_stream(messages, *args, **kwargs):
                yield event

    class Conn:
        async def ext_method(self, method, params):
            if params["operation"] == "list":
                return fixture_directory()
            assert params["operation"] == "session.start"
            return {"deviceId": "d", "sessionId": "s", "turnId": "child", "status": "accepted"}
        async def session_update(self, *args, **kwargs):
            pass

    def open_adapter():
        return BoxACPAgent(Conn(), Config(agent=AgentConfig(workspace_dir=str(tmp_path)),
            tools=ToolsConfig(), llm=LLMConfig(api_key="test")), Model(), [], "test")

    adapter = open_adapter()
    session = await adapter.new_session(str(tmp_path), [], device={"version": 1})
    sid = session.session_id
    try:
        response = await adapter.prompt(sid, [text_block('{"deviceName":"Work PC","instruction":"write"}')], turnId="C1")
        assert response.stop_reason == "end_turn"
        assert any('"status": "accepted"' in text for text in seen)
        state = adapter._sessions[sid]
        broker = state.device_delegations
        op = next(iter(broker.operations))
        payload = {"version": 1, "sessionId": sid, "event": {"operationId": op,
            "deviceId": "d", "sessionId": "s", "turnId": "child", "seq": 1,
            "status": "succeeded", "result": {"text": "from actual device"}}}
        assert await adapter.ext_method("device/event", payload) == {"recorded": True}
        await asyncio.wait_for(wake_started.wait(), 10)
        assert UUID(state.current_turn_id).version == 7
        assert await adapter.ext_method("device/cancel_turn", {"sessionId": sid, "turnId": "C1"}) == {"accepted": False}
        assert not state.cancelled
        release_wake.set()
        await asyncio.wait_for(state.device_wake_task, 10)
        assert any("from actual device" in text for text in seen)
        assert not any("from actual device" in str(m.content) for m in state.agent.messages)
        assert any(event.kind == InjectionKind.RUNTIME_STATE.value and not event.user_visible
                   and source == "runtime" for event, source in injected)
        assert broker._consumed_seq(target("d", "s", "child")) == 1
        assert len(broker.wakes) == 1
        await adapter.ext_method("device/event", payload)
        supplement = {**payload, "event": {**payload["event"], "seq": 2, "summary": "artifact retry"}}
        await adapter.ext_method("device/event", supplement)
        if state.device_wake_task:
            await state.device_wake_task
        assert broker.operations[op]["seq"] == 1
        assert len(broker.wakes) == 1
    finally:
        release_wake.set()
        await adapter.aclose()
    reopened = open_adapter()
    try:
        await reopened.resume_session(str(tmp_path), session.session_id, device={"version": 1})
        restored = session
        broker = reopened._sessions[restored.session_id].device_delegations
        assert len(broker.wakes) == 1
        assert broker.next_wake() is None
    finally:
        await reopened.aclose()

@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["completed", "error", "model_error", "cancelled"])
async def test_reopened_parent_reports_outcome_of_durable_uncommitted_wake(tmp_path, monkeypatch, outcome):
    from acp import text_block
    from box_agent.acp import BoxACPAgent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from examples.device_parent_demo import DeterministicLLM

    class Conn:
        def __init__(self):
            self.finished = asyncio.Event()
            self.notifications = []
            self.chunks = []

        async def ext_method(self, method, params):
            if params["operation"] == "list":
                return fixture_directory()
            return {"deviceId": "d", "sessionId": "s", "turnId": "child", "status": "accepted"}

        async def session_update(self, *args, **kwargs):
            update = kwargs["update"]
            if update.session_update == "agent_message_chunk":
                self.chunks.append(update)

        async def ext_notification(self, method, params):
            assert method == "session/state_update"
            self.notifications.append(params)
            if params["update"]["state"] == "idle":
                self.finished.set()

    def open_adapter(conn):
        config = Config(agent=AgentConfig(workspace_dir=str(tmp_path)), tools=ToolsConfig(),
                        llm=LLMConfig(api_key="test"))
        return BoxACPAgent(conn, config, DeterministicLLM(), [], "test")

    conn = Conn()
    adapter = open_adapter(conn)
    session = await adapter.new_session(str(tmp_path), [], device={"version": 1})
    sid = session.session_id
    try:
        await adapter.prompt(sid, [text_block('{"deviceName":"Work PC","instruction":"write"}')], turnId="C1")
        state = adapter._sessions[sid]
        if state.device_wake_task:
            await state.device_wake_task
        broker = state.device_delegations
        op = next(iter(broker.operations))
        broker.event({"version": 1, "sessionId": sid, "event": {"operationId": op,
            "deviceId": "d", "sessionId": "s", "turnId": "child", "seq": 1,
            "status": "succeeded", "result": "ready before restart"}})
        turn = broker.next_wake()
        assert not broker.log.has_committed_device_wake(turn)
    finally:
        await adapter.aclose()
    conn = Conn()
    adapter = open_adapter(conn)
    try:
        if outcome != "completed":
            async def interrupt_wake(*args, **kwargs):
                if outcome == "model_error":
                    from acp.schema import PromptResponse

                    return PromptResponse(stop_reason="end_turn", _meta={"ok": False, "error": "model failed"})
                if outcome == "cancelled":
                    raise asyncio.CancelledError()
                raise RequestError(-32000, "test wake failure", {"reason": "test interruption"})

            monkeypatch.setattr(adapter, "_prompt_for_session", interrupt_wake)
        await adapter.resume_session(str(tmp_path), session.session_id, device={"version": 1})
        await asyncio.wait_for(conn.finished.wait(), 10)
        started, finished = conn.notifications
        identity = {"sessionId": session.session_id, "_meta": {"turnId": turn}}
        assert started == {**identity, "update": {"sessionUpdate": "state_update", "state": "running"}}
        update = finished["update"]
        assert finished == {**identity, "update": update}
        assert update["sessionUpdate"] == "state_update" and update["state"] == "idle"
        if outcome == "completed":
            assert update["stopReason"] == "end_turn"
            assert "_meta" in update
            assert conn.chunks and all(chunk.field_meta["turnId"] == turn for chunk in conn.chunks)
            assert any("messageDisplay" in chunk.field_meta for chunk in conn.chunks)
            broker = adapter._sessions[session.session_id].device_delegations
            assert broker.log.has_committed_device_wake(turn)
            assert not broker.log.has_committed_input(turn)
            assert broker._consumed_seq(target("d", "s", "child")) == 1
        elif outcome == "cancelled":
            assert update["stopReason"] == "cancelled"
        elif outcome == "model_error":
            assert update["stopReason"] == "error"
            assert update["error"] == {"code": -32603, "message": "model failed"}
            assert update["_meta"]["ok"] is False
        else:
            assert update["stopReason"] == "error"
            assert update["error"] == {"code": -32000, "message": "test wake failure",
                                       "data": {"reason": "test interruption"}}
    finally:
        await adapter.aclose()

@pytest.mark.asyncio
async def test_turn_ids_scope_wait_and_cancel_to_exact_device_and_round(tmp_path):
    from box_agent.schema import Message
    from box_agent.session_log import SessionLog
    calls = []
    first = target("FixtureDesktopA", "same-session", "same-turn")
    other_device = target("FixtureDesktopB", "same-session", "same-turn")
    next_turn = target("FixtureDesktopA", "same-session", "next-turn")

    async def request(method, params):
        calls.append(params)
        operation = params["operation"]
        if operation == "session.get_turn":
            return {**first, "status": "succeeded", "seq": 7, "complete": True, "source": "device", "result": "ok"}
        if operation == "session.wait":
            if params["deviceId"] == other_device["deviceId"]:
                return {"results": [{**other_device, "status": "waiting_approval", "seq": 1,
                                     "complete": False, "source": "device", "approval": approval()}],
                        "timedOut": False}
            return {"results": [], "timedOut": True, "states": [
                {**item, "status": "running", "source": "device"} for item in params["args"]["targets"]
            ]}
        return {"accepted": False, "sessionId": first["sessionId"], "turnId": first["turnId"]}

    root = tmp_path / "logs"
    log = SessionLog.create(root, session_id="parent", cwd=tmp_path)
    broker = DeviceDelegations("cloud", request, lambda: "parent", log)
    for idx, identity in enumerate((first, other_device, next_turn)):
        broker.save({**identity, "operationId": f"private-{idx}", "seq": 0,
                     "parentTurnId": "parent", "status": "accepted"})
    result = await invoke_named(DeviceTool(broker, "session.get_turn"), first)
    assert result.success
    assert calls[-1]["args"] == {"sessionId": first["sessionId"], "turnId": first["turnId"]}
    receipts = broker.response_receipts([Message(role="tool", content=result.content, tool_call_id="get")])
    response = Message(role="assistant", content="read")
    log.mark_runtime_input_receipts(response, receipts)
    log.append_unlogged_messages([response], turn=1, step=1)
    log.flush()
    # Crash after commit and before in-memory confirmation.
    assert broker.consumed == {}
    log.close()
    log = SessionLog.open(root, session_id="parent", cwd=tmp_path)
    try:
        broker = DeviceDelegations("cloud", request, lambda: "parent-2", log)
        wait = await invoke_named(DeviceTool(broker, "session.wait"), {"targets": [first, other_device, next_turn]})
        assert wait.success
        wait_calls = {call["deviceId"]: call["args"]["targets"] for call in calls if call["operation"] == "session.wait"}
        assert wait_calls == {first["deviceId"]: [first, next_turn], other_device["deviceId"]: [other_device]}
        assert broker._consumed_seq(first) == 7
        assert broker._consumed_seq(other_device) == 0
        for _ in range(2):
            cancelled = await invoke_named(DeviceTool(broker, "session.cancel"), first)
            assert cancelled.success and cancelled.raw_output["accepted"] is False
        assert calls[-1] == calls[-2]
        assert calls[-1]["deviceId"] == "FixtureDesktopA"
        assert calls[-1]["args"]["turnId"] == "same-turn"
        assert calls[-1]["operationId"] != "private-0"
        assert not broker.operations["private-1"].get("cancelRequested")
        assert not broker.operations["private-2"].get("cancelRequested")
        denied = await invoke_named(DeviceTool(broker, "session.cancel"), target("FixtureDesktopC"))
        assert not denied.success
    finally:
        log.close()

@pytest.mark.asyncio
async def test_start_rejection_leaves_no_phantom_delegation_and_unknown_retries_same_key(tmp_path):
    from acp import RequestError
    from box_agent.session_log import SessionLog

    outcomes = iter((
        RequestError(-32001, "SESSION_BUSY"),
        asyncio.TimeoutError("lost acceptance"),
        {"deviceId": "d", "sessionId": "s", "turnId": "child", "status": "accepted"},
    ))
    calls = []

    async def request(method, params):
        calls.append(params)
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    root = tmp_path / "session-store"
    with_log = SessionLog.create(root, session_id="cloud", cwd=tmp_path)
    broker = DeviceDelegations("cloud", request, lambda: "C1", with_log)
    try:
        with pytest.raises(RequestError, match="SESSION_BUSY"):
            await broker.start("d", "continue", session_id="s")
        assert broker.operations[calls[0]["operationId"]]["status"] == "rejected"
        assert broker.request_injections([]) == ()
        with pytest.raises(RequestError, match="DEVICE_DELIVERY_UNKNOWN"):
            await broker.start("d", "continue", session_id="s")
        assert calls[0]["operationId"] != calls[1]["operationId"]
        assert broker.operations[calls[1]["operationId"]]["status"] == "unknown_delivery"
    finally:
        with_log.close()
    with_log = SessionLog.open(root, session_id="cloud", cwd=tmp_path)
    try:
        restored = DeviceDelegations("cloud", request, lambda: "C1", with_log)
        accepted = await restored.start("d", "continue", session_id="s")
        assert calls[1] == calls[2]
        assert accepted["turnId"] == "child"
        assert restored.operations[calls[2]["operationId"]]["parentTurnId"] == "C1"
    finally:
        with_log.close()


@pytest.mark.asyncio
async def test_delegation_provenance_requires_trusted_host_and_survives_load(tmp_path):
    from acp import RequestError, text_block
    from box_agent.acp import BoxACPAgent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from examples.device_parent_demo import DeterministicLLM

    class Conn:
        def __init__(self):
            self.updates = []

        async def session_update(self, session_id, update, **meta):
            self.updates.append(update)

    conn = Conn()
    config = Config(agent=AgentConfig(workspace_dir=str(tmp_path)),
                    tools=ToolsConfig(), llm=LLMConfig(api_key="test"))
    adapter = BoxACPAgent(conn, config, DeterministicLLM(), [], "test")
    try:
        session = await adapter.new_session(str(tmp_path), [])
        sid = session.session_id
        origin = {"parentSessionId": "cloud", "operationId": "start-id", "parentTurnId": "C1"}
        with pytest.raises(RequestError, match="DEVICE_DELEGATION_RECEIVER_REQUIRED"):
            await adapter.prompt(sid, [text_block("same text")], turnId="first", deviceDelegation=origin)
        await adapter.initialize(1, deviceDelegationReceiver={"version": 1})
        with pytest.raises(RequestError, match="INVALID_DEVICE_DELEGATION"):
            await adapter.prompt(sid, [text_block("same text")], turnId="first", deviceDelegation={})
        await adapter.prompt(sid, [text_block("same text")], turnId="first", deviceDelegation=origin)
        with pytest.raises(RequestError, match="DEVICE_DELEGATION_TURN_MISMATCH"):
            await adapter.prompt(sid, [text_block("same text")], turnId="forged-rebind", deviceDelegation=origin)
        with pytest.raises(ValueError, match="TURN_ALREADY_ACCEPTED"):
            await adapter.prompt(sid, [text_block("same text")], turnId="first", deviceDelegation=origin)
        await adapter.prompt(sid, [text_block("same text")], turnId="manual")
        history = adapter._sessions[sid].agent.session_log.history_messages()
        sources = {m.input_facts["id"]: m.source for _, m, _ in history if m.input_facts}
        assert sources == {"first": "runtime", "manual": "user"}
        conn.updates.clear()
        await adapter.load_session(str(tmp_path), sid)
        inputs = [update.field_meta for update in conn.updates if update.session_update == "user_message_chunk"]
        assert inputs[0]["inputKind"] == "device_delegation"
        assert inputs[0]["inputSource"] == "runtime"
        assert inputs[0]["deviceDelegation"] == origin
        assert "inputKind" not in inputs[1]
        conn.updates.clear()
        await adapter.resume_session(str(tmp_path), sid, replayFromTurnId="first")
        resumed = [update.field_meta for update in conn.updates if update.session_update == "user_message_chunk"]
        assert resumed[0]["inputKind"] == "device_delegation"
        assert resumed[0]["turnId"] == "first"
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_restart_after_wake_admission_before_model_response_reconciles_once(tmp_path):
    from acp import text_block
    from box_agent.acp import BoxACPAgent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from examples.device_parent_demo import DeterministicLLM

    inflight = asyncio.Event()
    original_requests = []
    recovery_requests = []

    class BlockWakeModel(DeterministicLLM):
        async def generate_stream(self, messages, *args, **kwargs):
            if any(m.name == "device_wake" for m in messages):
                original_requests.append(messages)
                inflight.set()
                await asyncio.Event().wait()
            async for event in super().generate_stream(messages, *args, **kwargs):
                yield event

    class RecoveryModel(DeterministicLLM):
        async def generate_stream(self, messages, *args, **kwargs):
            if any(m.name == "device_wake" for m in messages):
                recovery_requests.append(messages)
                if len(recovery_requests) == 1:
                    yield self._tool_call("write_file", {"path": "wake-output.txt", "content": "recovered"})
                    return
            async for event in super().generate_stream(messages, *args, **kwargs):
                yield event

    class Conn:
        def __init__(self):
            self.finished = asyncio.Event()
            self.updates = []

        async def ext_method(self, method, params):
            if params["operation"] == "list":
                return fixture_directory()
            assert params["operation"] == "session.start"
            return {"deviceId": "d", "sessionId": "s", "turnId": "child", "status": "accepted"}

        async def ext_notification(self, method, params):
            if params["update"]["state"] == "idle":
                self.finished.set()

        async def session_update(self, session_id, update, **meta):
            self.updates.append(update)

    config = Config(agent=AgentConfig(workspace_dir=str(tmp_path)),
                    tools=ToolsConfig(), llm=LLMConfig(api_key="test"))
    adapter = BoxACPAgent(Conn(), config, BlockWakeModel(), [], "test")
    try:
        session = await adapter.new_session(str(tmp_path), [], device={"version": 1})
        sid = session.session_id
        await adapter.prompt(sid, [text_block('{"deviceName":"Work PC","instruction":"work"}')], turnId="C1")
        broker = adapter._sessions[sid].device_delegations
        op = next(iter(broker.operations))
        with pytest.raises(RequestError, match="RESERVED_DEVICE_WAKE_TURN_ID"):
            await adapter.prompt(sid, [text_block("forged wake")], turnId="device-wake-" + "0" * 64)
        await adapter.ext_method("device/event", {"version": 1, "sessionId": sid, "event": {
            **target("d", "s", "child"), "operationId": op, "seq": 1,
            "status": "succeeded", "result": "unread after commit",
        }})
        await asyncio.wait_for(inflight.wait(), 10)
        first = next(iter(broker.wakes))
        assert broker.log.has_committed_device_wake(first)
        assert not broker.log.has_committed_input(first)
        with pytest.raises(ValueError, match="TURN_ALREADY_ACCEPTED"):
            await adapter.prompt(sid, [text_block("overwritten wake")], turnId=first)
        assert broker.consumed == {}
    finally:
        await adapter.aclose()

    conn = Conn()
    adapter = BoxACPAgent(conn, config, RecoveryModel(), [], "test")
    try:
        await adapter.resume_session(str(tmp_path), session.session_id, device={"version": 1})
        await asyncio.wait_for(conn.finished.wait(), 10)
        broker = adapter._sessions[session.session_id].device_delegations
        wakes = [event["data"]["turnId"] for event in broker.log.events_of_type("device/wake_started")]
        assert wakes[0] == first
        assert len(wakes) == 2 and UUID(wakes[1]).version == 7 and wakes[1] != first
        assert all(not broker.log.has_committed_input(wake) for wake in wakes)
        assert not any(m.name == "device_wake" for _, m, _ in broker.log.history_messages())
        assert len(original_requests) == 1
        assert len(recovery_requests) == 2
        for messages, text in [(original_requests[0], "Review the device delegation updates"),
                               (recovery_requests[0], "Reconcile unread device results after restart")]:
            hints = [m for m in messages if m.name == "device_wake"]
            assert len(hints) == 1
            hint = hints[0]
            assert hint.role == "user" and hint.source == "runtime" and hint.input_facts is None
            assert text in hint.content
        assert broker._consumed_seq(target("d", "s", "child")) == 1
        assert broker.next_wake() is None
        sid = session.session_id
        assert (tmp_path / "wake-output.txt").read_text() == "recovered"
        await adapter.prompt(sid, [text_block("write a file")], turnId="C2")
        assert len(recovery_requests) == 2
        conn.updates.clear()
        await adapter.resume_session(str(tmp_path), sid, replayFromTurnId=first)
        assert adapter._sessions[sid].device_delegations is None
        inputs = [update for update in conn.updates if update.session_update == "user_message_chunk"]
        assert [(update.field_meta["turnId"], update.content.text) for update in inputs] == [("C2", "write a file")]
        recovered = [update for update in conn.updates if update.field_meta["turnId"] == wakes[1]]
        assert [update.session_update for update in recovered] == ["tool_call", "tool_call_update", "agent_message_chunk"]
        assert all(update.field_meta["turnStatus"] == "complete" for update in recovered)
        assert not any(update.field_meta["turnId"] in {"C1", first} for update in conn.updates)
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_admitted", [False, True])
async def test_legacy_wake_resumes_without_its_persisted_instruction(tmp_path, legacy_admitted):
    from acp import text_block
    from box_agent.acp import BoxACPAgent
    from box_agent.api.input import UserInput
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from box_agent.input_preparation import prepare_user_input
    from examples.device_parent_demo import DeterministicLLM

    class Conn:
        def __init__(self):
            self.finished = asyncio.Event()
            self.updates = []

        async def ext_method(self, method, params):
            if params["operation"] == "list":
                return fixture_directory()
            assert params["operation"] == "session.start"
            return {**target("d", "s", "child"), "status": "accepted"}

        async def ext_notification(self, method, params):
            if params["update"]["state"] == "idle":
                self.finished.set()

        async def session_update(self, session_id, update, **meta):
            self.updates.append(update)

    config = Config(agent=AgentConfig(workspace_dir=str(tmp_path)),
                    tools=ToolsConfig(), llm=LLMConfig(api_key="test"))
    session_args = {"device": {"version": 1}}
    legacy_text = "Review the device delegation updates and continue the existing task as needed."
    adapter = BoxACPAgent(Conn(), config, DeterministicLLM(), [], "test")
    try:
        session = await adapter.new_session(str(tmp_path), [], **session_args)
        sid = session.session_id
        await adapter.prompt(sid, [text_block('{"deviceName":"Work PC","instruction":"work"}')], turnId="C1")
        state = adapter._sessions[sid]
        broker = state.device_delegations
        broker.event({"version": 1, "sessionId": sid, "event": {
            **target("d", "s", "child"), "operationId": next(iter(broker.operations)), "seq": 1,
            "status": "succeeded", "result": "unread legacy result",
        }})
        first = broker.next_wake()
        broker.log.append("turn/binding", {"turn_id": first, "input_fingerprint": "legacy"})
        broker.log.flush()
        if legacy_admitted:
            value = UserInput.text(legacy_text, input_id=first)
            facts, _ = prepare_user_input(value, tmp_path)
            facts["kind"] = "device_wake"
            await state.agent.aadd_user_message(value, input_facts=facts, input_source="runtime")
            assert broker.log.has_committed_input(first)
        assert broker.log.has_committed_device_wake(first) == legacy_admitted
    finally:
        await adapter.aclose()

    requests = []

    class Model(DeterministicLLM):
        async def generate_stream(self, messages, *args, **kwargs):
            requests.append(messages)
            async for event in super().generate_stream(messages, *args, **kwargs):
                yield event

    conn = Conn()
    adapter = BoxACPAgent(conn, config, Model(), [], "test")
    try:
        await adapter.resume_session(str(tmp_path), sid, **session_args)
        await asyncio.wait_for(conn.finished.wait(), 10)
        state = adapter._sessions[session.session_id]
        broker = state.device_delegations
        admitted = list(broker.log.events_of_type("device/wake_started"))
        assert len(admitted) == 1
        wake = admitted[0]["data"]["turnId"]
        assert (wake != first) == legacy_admitted
        assert not any(legacy_text in str(message.content) for message in state.agent.messages)
        assert len(requests) == 1
        hints = [message for message in requests[0] if message.name == "device_wake"]
        assert len(hints) == 1
        assert ("Reconcile unread device results" in hints[0].content) == legacy_admitted
        assert all(legacy_text not in str(message.content) for message in requests[0] if message is not hints[0])
        conn.updates.clear()
        await adapter.resume_session(str(tmp_path), session.session_id, replayFromTurnId=first, device={"version": 1})
        visible = [update for update in conn.updates if update.field_meta.get("replay")]
        assert [update.session_update for update in visible] == ["agent_message_chunk"]
        assert visible[0].field_meta["turnId"] == wake
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_unknown_delivery_does_not_claim_identical_instruction_in_a_new_parent_turn():
    calls = []
    turn = "C1"

    async def request(method, params):
        calls.append(params)
        if len(calls) == 1:
            raise asyncio.TimeoutError("unknown")
        if params["operation"] == "session.start":
            return {"deviceId": "d", "sessionId": "s", "turnId": "new-child", "status": "accepted"}
        return {"accepted": True}

    broker = DeviceDelegations("cloud", request, lambda: turn)
    with pytest.raises(RequestError, match="DEVICE_DELIVERY_UNKNOWN"):
        await broker.start("d", "same instruction", title="Device task")
    turn = "C2"
    accepted = await broker.start("d", "same instruction", title="Device task")
    assert calls[0]["operationId"] != calls[1]["operationId"]
    assert broker.operations[accepted["operationId"]]["parentTurnId"] == "C2"
    broker.stop("C2")
    await asyncio.wait_for(asyncio.gather(*broker.pending), 5)
    assert calls[-1]["operation"] == "session.cancel"
    assert calls[-1]["args"] == {"sessionId": "s", "turnId": "new-child"}
    assert broker.operations[calls[0]["operationId"]]["status"] == "unknown_delivery"
    assert "cancelRequested" not in broker.operations[calls[0]["operationId"]]

@pytest.mark.asyncio
async def test_stdio_hard_kill_after_wake_commit_recovers_without_replaying_tools(tmp_path):
    import json
    import os
    import sys

    script = """
import asyncio, sys, threading
from examples import device_parent_demo as demo
from box_agent.session_log import SessionLog
original_mark = SessionLog.mark_runtime_input_receipts
def block_before_write(self, message, receipts):
    original_mark(self, message, receipts)
    print("WAKE_RESPONSE_BEFORE_LOG_WRITE", file=sys.stderr, flush=True)
    threading.Event().wait()
SessionLog.mark_runtime_input_receipts = block_before_write
asyncio.run(demo.main())
"""
    env = {**os.environ, "BOX_AGENT_HOME": str(tmp_path / "profile"),
           "PYTHONPATH": os.pathsep.join(path for path in sys.path if path),
           "PYTHONIOENCODING": "utf-8"}
    cmd = sys._base_executable
    processes = []

    async def launch(*args):
        proc = await asyncio.create_subprocess_exec(
            cmd, *args, env=env, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        processes.append(proc)
        return proc

    async def send(proc, **payload):
        proc.stdin.write((json.dumps({"jsonrpc": "2.0", **payload}) + "\n").encode())
        await proc.stdin.drain()

    async def receive(proc, predicate, *, forbid_device_request=False):
        async def read():
            while line := await proc.stdout.readline():
                frame = json.loads(line)
                if forbid_device_request:
                    assert frame.get("method") != "_device/request", frame
                if predicate(frame):
                    return frame
            pytest.fail("ACP stdio closed before expected frame")

        return await asyncio.wait_for(read(), 20)

    async def open_session(proc, sid=None):
        await send(proc, id=1, method="initialize", params={"protocolVersion": 1})
        await receive(proc, lambda m: m.get("id") == 1)
        await send(proc, id=2, method="session/resume" if sid else "session/new", params={
            **({"sessionId": sid} if sid else {}),
            "cwd": str(tmp_path), "mcpServers": [],
            "_meta": {"device": {"version": 1}},
        })
        response = await receive(proc, lambda m: m.get("id") == 2)
        return sid or response["result"]["sessionId"]

    async def prompt(proc, request_id, sid, turn_id, text):
        await send(proc, id=request_id, method="session/prompt", params={
            "sessionId": sid, "prompt": [{"type": "text", "text": text}],
            "_meta": {"turnId": turn_id},
        })

    def load_log():
        path = next((tmp_path / "profile" / "sessions").glob("*/session.jsonl"))
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    try:
        crashed = await launch("-c", script)
        sid = await open_session(crashed)
        await prompt(crashed, 3, sid, "prior-write", "write a file")
        await receive(crashed, lambda m: m.get("id") == 3)
        assert (tmp_path / "result.txt").read_text() == "ok"
        await prompt(crashed, 4, sid, "C1", '{"deviceName":"Work PC","instruction":"child task"}')
        listing = await receive(crashed, lambda m: m.get("method") == "_device/request")
        assert listing["params"]["operation"] == "list"
        await send(crashed, id=listing["id"], result=fixture_directory())
        request = await receive(crashed, lambda m: m.get("method") == "_device/request")
        await send(crashed, id=request["id"], result={**target("d", "s", "child"), "status": "accepted"})
        await receive(crashed, lambda m: m.get("id") == 4)
        await send(crashed, id=5, method="_device/event", params={"version": 1, "sessionId": sid, "event": {
            **target("d", "s", "child"), "operationId": request["params"]["operationId"],
            "seq": 1, "status": "succeeded", "result": "result was unread at crash",
        }})
        async def wait_for_barrier():
            while b"WAKE_RESPONSE_BEFORE_LOG_WRITE" not in (line := await crashed.stderr.readline()):
                assert line, "model never reached the crash barrier"

        await asyncio.wait_for(wait_for_barrier(), 20)
        before = load_log()
        first = next(e["data"]["turnId"] for e in before if e["type"] == "device/wake")
        assert {"turnId": first} in [e["data"] for e in before if e["type"] == "device/wake_started"]
        assert not any(e["type"] == "user/message" and (e["data"].get("input_facts") or {}).get("id") == first
                       for e in before)
        assert "Review the device delegation updates" not in json.dumps(before)
        assert not any(e["data"].get("runtimeInputReceipts") for e in before if e["type"] == "assistant/message")
        crashed.kill()
        await asyncio.wait_for(crashed.wait(), 10)

        restarted = await launch("-m", "examples.device_parent_demo")
        assert await open_session(restarted, sid) == sid
        finished = await receive(restarted, lambda m: m.get("method") == "_session/state_update"
                                 and m["params"]["update"]["state"] == "idle", forbid_device_request=True)
        assert finished["params"]["update"]["stopReason"] == "end_turn"
        assert "_meta" in finished["params"]["update"]
        after = load_log()
        recovery = [e["data"] for e in after if e["type"] == "device/wake" and e["data"].get("recoveryOf")]
        assert len(recovery) == 1 and recovery[0]["recoveryOf"] == first
        assert "Reconcile unread device results" not in json.dumps(after)
        assert any(e["data"].get("runtimeInputReceipts") for e in after if e["type"] == "assistant/message")
        original_tools = [e for e in before if e["type"] == "tool/result"]
        assert original_tools == [e for e in after if e["type"] == "tool/result"]
    finally:
        for proc in processes:
            if proc.returncode is None:
                proc.kill()
                await asyncio.wait_for(proc.wait(), 10)

@pytest.mark.asyncio
async def test_late_running_event_cancels_stopped_unknown_delivery_without_blocking_ack():
    calls = []
    release = asyncio.Event()
    dispatched = asyncio.Event()
    async def request(method, params):
        calls.append(params)
        if params["operation"] == "session.start":
            raise asyncio.TimeoutError("lost response")
        dispatched.set()
        await release.wait()
        return {"accepted": True}

    broker = DeviceDelegations("cloud", request, lambda: "C1")
    with pytest.raises(RequestError, match="DEVICE_DELIVERY_UNKNOWN"):
        await broker.start("d", "work", title="Device task")
    op = calls[0]["operationId"]
    broker.stop("C1")
    assert len(calls) == 1
    update = {"version": 1, "sessionId": "cloud", "event": {
        **target("d", "s", "late-child"), "operationId": op, "seq": 1, "status": "running",
    }}
    assert broker.event(update) == {"recorded": True}
    assert broker.event(update) == {"recorded": True}
    await asyncio.wait_for(dispatched.wait(), 5)
    assert calls[-1]["operation"] == "session.cancel"
    assert calls[-1]["operationId"] != op
    assert calls[-1]["args"] == {"sessionId": "s", "turnId": "late-child"}
    assert len(calls) == 2
    release.set()
    await asyncio.gather(*broker.pending)
    assert broker.event(update) == {"recorded": True}
    assert len(calls) == 2

@pytest.mark.asyncio
async def test_wait_timeout_only_returns_current_status_without_followup_get():
    calls = []
    first, second = target(), target("d2")

    async def request(method, params):
        calls.append((method, params))
        state = ({**first, "status": "running", "seq": 3, "summary": "intermediate tool output",
                  "toolCalls": [{"name": "ignored"}]} if params["deviceId"] == "d"
                 else {**second, "status": "unknown"})
        return {"timedOut": True, "results": [], "states": [{**state, "source": "device"}]}

    broker = DeviceDelegations("p", request, lambda: "turn")
    bind_wait_targets(broker, first, second)
    tool = DeviceTool(broker, "session.wait")
    result = await invoke_named(tool, {"targets": [first, second], "timeoutMs": 0})
    assert result.success
    assert result.raw_output == {"timedOut": True, "results": [], "states": [
        {**first, "status": "running", "seq": 3, "source": "device"},
        {**second, "status": "unknown", "source": "device"},
    ]}
    assert {params["deviceId"] for _, params in calls} == {"d", "d2"}
    assert len({params["operationId"] for _, params in calls}) == 2
    for _, params in calls:
        assert params["operation"] == "session.wait"
        assert params["args"] == {"targets": [target(params["deviceId"])], "timeoutMs": 0}


@pytest.mark.asyncio
async def test_wait_returns_ready_group_while_other_devices_are_offline_or_silent():
    silent_started = asyncio.Event()
    silent_released = asyncio.Event()
    offline_replied = asyncio.Event()
    ready = {**target("ready"), "status": "succeeded", "source": "device",
             "seq": 2, "complete": True, "result": "available"}
    calls = []

    async def request(_, params):
        calls.append(params)
        if params["deviceId"] == "offline":
            offline_replied.set()
            raise RequestError(-32004, "DEVICE_OFFLINE", {"deviceId": "offline", "delivery": "not_sent"})
        if params["deviceId"] == "silent":
            silent_started.set()
            try:
                await asyncio.Future()
            finally:
                silent_released.set()
        await silent_started.wait()
        await offline_replied.wait()
        return {"timedOut": False, "results": [ready]}

    broker = DeviceDelegations("p", request, lambda: "parent")
    bind_wait_targets(broker, target("offline"), target("silent"), target("ready"))
    before = deepcopy(broker.operations)
    result = await asyncio.wait_for(invoke_named(DeviceTool(broker, "session.wait"), {
        "targets": [target("offline"), target("silent"), target("ready")],
    }), 1)
    assert result.success
    assert result.raw_output == {"timedOut": False, "results": [ready], "unavailable": [
        {"deviceId": "offline", "reason": "DEVICE_OFFLINE", "delivery": "not_sent"},
    ]}
    assert silent_released.is_set()
    assert {item["operation"] for item in calls} == {"session.wait"}
    assert broker.operations == before


@pytest.mark.asyncio
@pytest.mark.parametrize("has_business_reply", [False, True])
async def test_wait_reports_only_observed_states_and_preserves_delivery_errors(has_business_reply):
    observed = {**target("online"), "status": "running", "source": "device", "seq": 1}

    async def request(_, params):
        device_id = params["deviceId"]
        if has_business_reply and device_id == "online":
            return {"timedOut": True, "results": [], "states": [observed]}
        name, delivery = (("DEVICE_OFFLINE", "not_sent") if device_id == "offline"
                          else ("DEVICE_DELIVERY_UNKNOWN", "unknown"))
        raise RequestError(-32004 if delivery == "not_sent" else -32008, name, {
            "deviceId": device_id, "delivery": delivery,
        })

    broker = DeviceDelegations("p", request, lambda: "parent")
    bind_wait_targets(broker, target("offline"), target("online"))
    result = await asyncio.wait_for(invoke_named(DeviceTool(broker, "session.wait"), {
        "targets": [target("offline"), target("online")], "timeoutMs": 60000,
    }), 1)
    assert result.success == has_business_reply
    assert result.raw_output["unavailable"][0] == {
        "deviceId": "offline", "reason": "DEVICE_OFFLINE", "delivery": "not_sent",
    }
    if has_business_reply:
        assert result.raw_output["timedOut"] is True
        assert result.raw_output["states"] == [observed]
    else:
        assert result.raw_output["error"][1] == {
            "code": -32008, "message": "DEVICE_DELIVERY_UNKNOWN",
            "data": {"deviceId": "online", "delivery": "unknown"},
        }


@pytest.mark.asyncio
@pytest.mark.parametrize("granted", [True, False])
async def test_wait_budget_includes_device_lookup_and_approval(monkeypatch, granted):
    monkeypatch.setattr("box_agent.device_delegation.RPC_TIMEOUT_SECONDS", 0.2)
    sent = []

    async def request(_, params):
        if params["operation"] == "list":
            await asyncio.sleep(0.02)
            return {"devices": [{"deviceId": "d", "online": True, "authorization": {"execute": granted},
                                 "capabilities": ["session.execute"]}]}
        sent.append(params["args"]["timeoutMs"])
        await asyncio.Future()

    async def approve(*args):
        await asyncio.Future()

    broker = DeviceDelegations("p", request, lambda: "parent")
    broker.bind_grant_turn("parent", "d", approve)
    expected = "DEVICE_DELIVERY_UNKNOWN" if granted else "DEVICE_GRANT_TIMED_OUT"
    with pytest.raises(RequestError, match=expected):
        await asyncio.wait_for(broker.query("session.wait", {"targets": [target()], "timeoutMs": 1}), 1)
    assert sent == ([0] if granted else [])
    assert not broker.wait_requests and not broker.pending


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout_ms", [0, 500])
async def test_wait_preserves_peer_state_when_another_device_lookup_stalls(monkeypatch, timeout_ms):
    monkeypatch.setattr("box_agent.device_delegation.RPC_TIMEOUT_SECONDS", 0.1)
    observed = {**target("online"), "status": "running", "source": "device", "seq": 1}

    async def request(_, params):
        if params["operation"] == "list":
            await asyncio.Future()
        assert params["deviceId"] == "online"
        return {"timedOut": True, "results": [], "states": [observed]}

    async def approve(*args):
        pytest.fail("no permission card was requested")

    broker = DeviceDelegations("p", request, lambda: "parent")
    broker.bind_grant_turn("parent", "online", approve)
    broker._listed_grants["online"] = {"online": True, "capabilities": ["session.execute"],
                                       "authorization": {"execute": True}}
    targets = [target("online"), target("silent")]
    bind_wait_targets(broker, *targets)
    result = await broker.query("session.wait", {"targets": targets, "timeoutMs": timeout_ms})
    assert result["states"] == [observed]
    assert result["unavailable"] == [{"deviceId": "silent", "reason": "DEVICE_GRANT_TIMED_OUT",
                                      "delivery": "not_sent"}]


@pytest.mark.asyncio
async def test_wait_shares_a_hard_deadline_and_reports_silence_as_unknown(monkeypatch):
    monkeypatch.setattr("box_agent.device_delegation.RPC_TIMEOUT_SECONDS", 0.02)
    observed = {**target("online"), "status": "running", "source": "device", "seq": 1}
    arrivals = []
    cancelled = []
    all_arrived = asyncio.Event()

    async def request(_, params):
        device_id = params["deviceId"]
        arrivals.append(device_id)
        if len(arrivals) == 3:
            all_arrived.set()
        await all_arrived.wait()
        if device_id == "online":
            return {"timedOut": True, "results": [], "states": [observed]}
        try:
            await asyncio.Future()
        finally:
            cancelled.append(device_id)

    broker = DeviceDelegations("p", request, lambda: "parent")
    targets = [target("silent-a"), target("online"), target("silent-b")]
    bind_wait_targets(broker, *targets)
    result = await asyncio.wait_for(invoke_named(DeviceTool(broker, "session.wait"), {
        "targets": targets, "timeoutMs": 10,
    }), 1)
    assert result.success
    assert result.raw_output["timedOut"] is True
    assert result.raw_output["states"] == [observed]
    assert {item["deviceId"]: item["delivery"] for item in result.raw_output["unavailable"]} == {
        "silent-a": "unknown", "silent-b": "unknown",
    }
    assert set(cancelled) == {"silent-a", "silent-b"}


@pytest.mark.asyncio
async def test_acp_stop_cancels_all_wait_groups_without_cancelling_other_parent_turns(tmp_path):
    import json
    import threading

    from acp import text_block
    from box_agent.acp import BoxACPAgent
    from box_agent.config import Config, ToolsConfig, LLMConfig, AgentConfig
    from box_agent.session_log import run_session_write
    from examples.device_parent_demo import DeterministicLLM

    entered = asyncio.Event()
    checkpoint_started = asyncio.Event()
    release_checkpoint = threading.Event()
    waits_released = asyncio.Event()
    loop = asyncio.get_running_loop()
    started = set()
    released = set()
    targets = [target("first"), target("second")]

    class Conn:
        async def ext_method(self, method, params):
            assert params["operation"] == "session.wait"
            device = params["deviceId"]
            started.add(device)
            if started == {"first", "second"}:
                entered.set()
            try:
                await asyncio.Future()
            finally:
                released.add(device)
                if released == {"first", "second"}:
                    waits_released.set()

        async def session_update(self, *args, **kwargs):
            pass

    config = Config(tools=ToolsConfig(), llm=LLMConfig(api_key="test"),
                    agent=AgentConfig(workspace_dir=str(tmp_path)))
    adapter = BoxACPAgent(Conn(), config, DeterministicLLM(), [], "test")
    tasks = []
    try:
        session = await adapter.new_session(str(tmp_path), [], device={"version": 1})
        sid = session.session_id
        broker = adapter._sessions[sid].device_delegations
        bind_wait_targets(broker, *targets)
        named = [broker.model_target(t) for t in targets]
        text = json.dumps({"operation": "session.wait", "args": {"targets": named, "timeoutMs": 60000}})
        prompt = asyncio.create_task(adapter.prompt(sid, [text_block(text)], turnId="waiting"))
        tasks.append(prompt)
        await asyncio.wait_for(entered.wait(), 5)

        def checkpoint():
            loop.call_soon_threadsafe(checkpoint_started.set)
            assert release_checkpoint.wait(10)

        tasks.append(asyncio.create_task(run_session_write(broker.log, checkpoint)))
        await asyncio.wait_for(checkpoint_started.wait(), 5)
        stop = asyncio.create_task(adapter.ext_method("device/cancel_turn", {"sessionId": sid, "turnId": "waiting"}))
        tasks.append(stop)
        await asyncio.wait_for(waits_released.wait(), 5)
        assert not stop.done()
        assert "waiting" not in broker.stopped_turns
        release_checkpoint.set()
        assert await asyncio.wait_for(stop, 5) == {"accepted": True}
        assert "waiting" in broker.stopped_turns
        await asyncio.wait_for(prompt, 5)
        assert released == started == {"first", "second"}
        assert {record["status"] for record in broker.operations.values()} == {"accepted"}
        assert all("cancelOperationId" not in record for record in broker.operations.values())
    finally:
        release_checkpoint.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await adapter.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["duplicate", "different_device", "unknown_target"])
async def test_invalid_wait_batch_fails_before_contacting_any_device(invalid):
    async def request(*args):
        pytest.fail("invalid wait reached the transport")

    broker = DeviceDelegations("p", request, lambda: "parent")
    broker.save({**target(), "operationId": "known", "status": "accepted", "seq": 0,
                 "parentTurnId": "p1"})
    other = {"duplicate": target(), "different_device": target("wrong-device"),
             "unknown_target": target("unknown-device", "unknown-session", "unknown-turn")}[invalid]
    result = await invoke_named(DeviceTool(broker, "session.wait"), {"targets": [target(), other]})
    assert not result.success


@pytest.mark.asyncio
@pytest.mark.parametrize("defect", ["wrong_group", "backend_source", "incomplete", "invalid_seq"])
async def test_wait_does_not_expose_an_invalid_ready_snapshot(defect):
    snapshot = {**target(), "status": "succeeded", "source": "device",
                "complete": True, "seq": 1, "result": "should not be exposed"}
    snapshot.update({"wrong_group": {"deviceId": "other"}, "backend_source": {"source": "backend"},
                     "incomplete": {"complete": False}, "invalid_seq": {"seq": True}}[defect])

    async def request(*args):
        return {"timedOut": False, "results": [snapshot]}

    broker = DeviceDelegations("p", request, lambda: "parent")
    bind_wait_targets(broker, target(), target("other"))
    result = await invoke_named(DeviceTool(broker, "session.wait"), {"targets": [target(), target("other")]})
    assert not result.success
    assert result.raw_output is None
    assert "should not be exposed" not in result.error
    assert not broker.offered


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["session.start", "session.send"])
@pytest.mark.parametrize("event_first,error_frame", [(True, True), (True, False), (False, False)])
async def test_lost_acceptance_uses_child_evidence_without_dispatching_twice(operation, event_first, error_frame):
    calls = []
    child = target()
    def report():
        broker.event({"version": 1, "sessionId": "parent", "event": {
            **child, "operationId": calls[0]["operationId"], "seq": 1, "status": "running"}})

    async def request(_, params):
        calls.append(params)
        if event_first:
            report()
        if error_frame:
            return {"error": {"code": -32008, "message": "DEVICE_DELIVERY_UNKNOWN",
                              "data": {"deviceId": "d", "delivery": "unknown"}}}
        raise ConnectionError("receipt lost")

    log = Log()
    broker = DeviceDelegations("parent", request, lambda: "C1", log)
    args = {"deviceId": "d", "instruction": "append", **({"sessionId": "s"} if operation == "session.send" else {})}
    answer = await invoke_named(DeviceTool(broker, operation), args)
    if not event_first:
        assert not answer.success
        report()
        broker = DeviceDelegations("parent", request, lambda: "C1", log)
        answer = await invoke_named(DeviceTool(broker, operation), args)
    assert answer.success and answer.raw_output == {**child, "status": "accepted"}
    assert len(calls) == 1
    assert broker.operations[calls[0]["operationId"]]["status"] == "running"


@pytest.mark.asyncio
@pytest.mark.parametrize("committed", [True, False])
async def test_resume_distinguishes_durable_child_identity_from_a_committed_start_result(committed):
    log, calls = Log(), []
    async def request(_, params):
        calls.append(params)
        return {**target(turn=f"T{len(calls)}"), "status": "accepted"}

    broker = DeviceDelegations("parent", request, lambda: "C1", log)
    args = {"deviceId": "d", "instruction": "append"}
    first = await invoke_named(DeviceTool(broker, "session.start"), args)
    if committed:
        log.append("tool/result", {"message": {"name": "session_start"},
                                   "result": {"success": True, "rawOutput": first.raw_output}})
    broker = DeviceDelegations("parent", request, lambda: "C1", log)
    second = await invoke_named(DeviceTool(broker, "session.start"), args)
    assert second.success
    assert second.raw_output["turnId"] == ("T2" if committed else "T1")
    assert len(calls) == (2 if committed else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["forbidden", "mismatched", "cancelled"])
async def test_early_child_evidence_does_not_mask_explicit_refusal_bad_receipt_or_cancellation(failure):
    log, calls = Log(), []
    async def request(_, params):
        calls.append(params)
        if len(calls) == 2:
            return {**target(), "status": "accepted"}
        broker.event({"version": 1, "sessionId": "parent", "event": {
            **target(), "operationId": params["operationId"], "seq": 1, "status": "running"}})
        if failure == "mismatched":
            return {**target(turn="wrong"), "status": "accepted"}
        if failure == "cancelled":
            raise asyncio.CancelledError()
        raise RequestError(-32003, "DEVICE_NOT_AUTHORIZED")

    broker = DeviceDelegations("parent", request, lambda: "C1", log)
    expected = {"forbidden": RequestError, "mismatched": ValueError, "cancelled": asyncio.CancelledError}
    with pytest.raises(expected[failure]):
        await broker.start("d", "append", title="Device task")
    assert next(iter(broker.operations.values()))["status"] == "running"
    if failure != "cancelled":
        broker = DeviceDelegations("parent", request, lambda: "C1", log)
        result = await broker.start("d", "append", title="Device task")
        assert result["status"] == "accepted"
        assert len(calls) == 2 and calls[0] == calls[1]
        assert broker.operations[result["operationId"]]["status"] == "running"


@pytest.mark.asyncio
@pytest.mark.parametrize("late_event", [True, False])
async def test_retry_restores_cloud_delivery_workspace_from_first_dispatch(late_event):
    log, calls = Log(), []
    async def request(_, params):
        calls.append(params)
        if len(calls) == 1:
            raise ConnectionError("lost reply")
        return {**target(), "status": "accepted"}

    broker = DeviceDelegations("p", request, lambda: "C1", log, cwd="/mnt/user/workspaces/original/inputs")
    with pytest.raises(RequestError):
        await broker.start("d", "create file", title="Device task", artifact_delivery="cloud")
    if late_event:
        broker.event({"version": 1, "sessionId": "p", "event": {
            **target(), "operationId": calls[0]["operationId"], "seq": 1, "status": "running"}})
    restored = DeviceDelegations("p", request, lambda: "C1", log)
    assert (await restored.start("d", "create file", title="Retry title", artifact_delivery="cloud"))["turnId"] == "t"
    assert calls[0]["args"]["title"] == "Device task"
    assert all("instruction" not in e["data"] for e in log.events if e["type"] == "device/state")
    assert calls == [calls[0]] * (1 if late_event else 2)
    assert calls[0]["workspaceId"] == "original"


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["session.start", "session.send"])
async def test_start_and_send_retry_unknown_delivery_after_a_not_sent_attempt(operation):
    returned = iter(["not_sent", "unknown", "not_sent", "accepted"])
    calls = []

    async def request(_, params):
        calls.append(params)
        delivery = next(returned)
        if delivery == "accepted":
            return {**target(), "status": "accepted"}
        code, message = ((-32004, "DEVICE_OFFLINE") if delivery == "not_sent"
                         else (-32008, "DEVICE_DELIVERY_UNKNOWN"))
        raise RequestError(code, message, {"deviceId": "d", "delivery": delivery})

    broker = DeviceDelegations("p", request, lambda: "p1")
    tool = DeviceTool(broker, operation)
    args = {"deviceId": "d", "instruction": "write"}
    if operation == "session.send":
        args["sessionId"] = "s"
    for expected in ("not_sent", "unknown", "not_sent"):
        result = await invoke_named(tool, args)
        assert not result.success
        assert result.raw_output["data"] == {"deviceId": "d", "delivery": expected}
        assert expected in result.error
    assert broker.operations[calls[0]["operationId"]]["status"] == "rejected"
    assert broker.operations[calls[1]["operationId"]]["status"] == "unknown_delivery"
    assert (await invoke_named(tool, args)).success
    assert calls[0]["operationId"] != calls[1]["operationId"]
    assert calls[1] == calls[2] == calls[3]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["session.start", "session.send"])
@pytest.mark.parametrize("rpc_error", [True, False], ids=["rpc-denial", "negative-receipt"])
async def test_retry_after_lost_receipt_and_denial_executes_child_once(operation, rpc_error):
    received = []
    executions = {}
    log = Log()

    async def request(_, params):
        operation_id = params["operationId"]
        received.append(operation_id)
        if len(received) == 2:
            if rpc_error:
                raise RequestError(-32003, "DEVICE_NOT_AUTHORIZED")
            return {"accepted": False, "error": "DEVICE_NOT_AUTHORIZED"}
        # The desktop durably accepts the first attempt before its reply gets lost.
        receipt = executions.setdefault(operation_id, {**target(), "status": "accepted"})
        if len(received) == 1:
            raise ConnectionError("receipt lost")
        return receipt

    args = {"deviceId": "d", "instruction": "append a row"}
    if operation == "session.send":
        args["sessionId"] = "s"
    broker = DeviceDelegations("p", request, lambda: "p1", log)
    tool = DeviceTool(broker, operation)
    assert not (await invoke_named(tool, args)).success
    assert not (await invoke_named(tool, args)).success
    assert broker.operations[received[0]]["status"] == "unknown_delivery"
    reopened = DeviceDelegations("p", request, lambda: "p1", log)
    assert (await invoke_named(DeviceTool(reopened, operation), args)).success
    assert received == [received[0]] * 3
    assert list(executions) == [received[0]]
    assert reopened.operations[received[0]]["status"] == "accepted"


@pytest.mark.asyncio
async def test_pending_approval_survives_reopen_and_is_consumed_without_hiding_repeat_wait(tmp_path):
    from box_agent.schema import Message
    from box_agent.session_log import SessionLog

    async def request(method, params):
        assert params["operation"] == "session.wait"
        return {"timedOut": False, "results": [
            {**target(), "status": "waiting_approval", "approval": approval(),
             "seq": 1, "complete": False, "source": "device"},
        ]}

    root = tmp_path / "log"
    log = SessionLog.create(root, session_id="p", cwd=tmp_path)
    broker = DeviceDelegations("p", request, lambda: "parent", log)
    broker.save({**target(), "operationId": "op", "parentTurnId": "parent",
                 "status": "accepted", "seq": 0})
    envelope = {"version": 1, "sessionId": "p"}
    frame = {**target(), "operationId": "op", "seq": 1, "status": "waiting_approval"}
    with pytest.raises(ValueError, match="approval descriptor"):
        broker.event({**envelope, "event": frame})
    assert broker.event({**envelope, "event": {**frame, "approval": approval()}}) == {"recorded": True}
    log.close()
    log = SessionLog.open(root, session_id="p", cwd=tmp_path)
    try:
        restored = DeviceDelegations("p", request, lambda: "parent", log)
        assert restored.operations["op"]["approval"] == approval()
        assert approval()["approvalRequestId"] in restored.request_injections([])[0].content
        wait = DeviceTool(restored, "session.wait")
        first = await invoke_named(wait, {"targets": [target()]})
        receipt = restored.response_receipts([Message(role="tool", content=first.content)])
        assert receipt
        restored.confirm_receipts(receipt)
        assert restored.request_injections([]) == ()
        again = await invoke_named(wait, {"targets": [target()]})
        assert again.raw_output == first.raw_output
        restored.event({**envelope, "event": {**frame, "seq": 2, "status": "running"}})
        assert "approval" not in restored.operations["op"]
    finally:
        log.close()


@pytest.mark.asyncio
async def test_legacy_approval_without_descriptor_waits_for_actionable_update(tmp_path):
    from box_agent.schema import Message
    from box_agent.session_log import SessionLog

    async def request(*args):
        return {}

    log = SessionLog.create(tmp_path / "log", session_id="p", cwd=tmp_path)
    broker = DeviceDelegations("p", request, lambda: "parent", log)
    try:
        broker.save({**target(), "operationId": "op", "parentTurnId": "parent",
                     "status": "accepted", "seq": 0})
        broker.end("parent")
        envelope = {"version": 1, "sessionId": "p"}
        frame = {**target(), "operationId": "op", "seq": 1, "status": "approval_required"}
        assert broker.event({**envelope, "event": frame}) == {"recorded": True}
        assert broker.operations["op"]["status"] == "waiting_approval"
        assert broker.next_wake() is None
        injection = broker.request_injections([])[0]
        assert broker.response_receipts([Message(
            role="user", source="runtime", content=injection.model_content(),
        )]) == {}

        restored = DeviceDelegations("p", request, lambda: "next", log)
        assert restored.next_wake() is None
        assert restored.event({**envelope, "event": {
            **frame, "seq": 2, "status": "waiting_approval", "approval": approval(),
        }}) == {"recorded": True}
        assert restored.next_wake() is None
        actionable = restored.request_injections([])[0]
        assert approval()["approvalRequestId"] in actionable.content
        receipts = restored.response_receipts([Message(
            role="user", source="runtime", content=actionable.model_content(),
        )])
        assert receipts
        restored.confirm_receipts(receipts)
        assert restored.next_wake() is None
    finally:
        await broker.aclose()
        log.close()


@pytest.mark.asyncio
async def test_legacy_approval_snapshot_without_descriptor_remains_readable():
    from box_agent.device_delegation import current_snapshot

    snapshot = {**target(), "status": "approval_required", "seq": 1,
                "complete": False, "source": "device"}
    with pytest.raises(ValueError, match="approval descriptor"):
        current_snapshot({**snapshot, "status": "waiting_approval"})

    async def request(_, params):
        if params["operation"] == "session.wait":
            return {"timedOut": False, "results": [snapshot]}
        return snapshot

    broker = DeviceDelegations("p", request, lambda: "parent", Log())
    broker.save({**target(), "operationId": "op", "parentTurnId": "parent",
                 "status": "accepted", "seq": 0})
    result = await broker.query("session.get_turn", target())
    assert result["status"] == "waiting_approval" and "approval" not in result
    waited = await broker.query("session.wait", {"targets": [target()]})
    assert waited["results"] == [result]


@pytest.mark.asyncio
async def test_box_cannot_submit_permission_decision_from_tool_or_extension(tmp_path):
    from box_agent.acp import BoxACPAgent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from examples.device_parent_demo import DeterministicLLM

    class Conn:
        async def ext_method(self, *args):
            pytest.fail("approval control must never route from Box")

    cfg = Config(agent=AgentConfig(workspace_dir=str(tmp_path)), tools=ToolsConfig(),
                 llm=LLMConfig(api_key="test"))
    agent = BoxACPAgent(Conn(), cfg, DeterministicLLM(), [], "test")
    try:
        session = await agent.new_session(str(tmp_path), [], device={"version": 1})
        tools = agent._sessions[session.session_id].agent.tools
        assert {"device_permission_decision", "permission_apply_decision", "permission.apply_decision"}.isdisjoint(tools)
        response = await agent.ext_method("device/request", {
            "version": 1, "sessionId": session.session_id, "deviceId": "d",
            "operation": "permission.apply_decision", "operationId": "approval-1",
            "args": {"sessionId": "s", "turnId": "t", "approvalRequestId": "approval-1",
                     "outcome": {"outcome": "selected", "optionId": "allow_once"}},
        })
        assert response == {"error": "unknown_method: device/request"}
    finally:
        await agent.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("decision,fallback", [("allow_once", False), ("deny", False), ("deny", True)])
async def test_demo_uses_real_acp_permission_and_only_allow_once_writes(tmp_path, decision, fallback):
    import json
    import os
    import sys

    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    home.mkdir()
    workspace.mkdir()
    target_file = home / "device-demo-approval.txt"
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "examples.device_parent_demo",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env={**os.environ, "HOME": str(home), "USERPROFILE": str(home),
             "DEVICE_DEMO_APPROVAL_HOME": str(home)},
    )
    async def send(**payload):
        proc.stdin.write((json.dumps({"jsonrpc": "2.0", **payload}) + "\n").encode())
        await proc.stdin.drain()

    async def receive(predicate):
        async def read():
            while line := await proc.stdout.readline():
                frame = json.loads(line)
                if predicate(frame):
                    return frame
            pytest.fail((await proc.stderr.read()).decode(errors="replace"))
        return await asyncio.wait_for(read(), 20)

    try:
        await send(id=1, method="initialize", params={
            "protocolVersion": 1, "_meta": {"deviceDelegationReceiver": {"version": 1}},
        })
        await receive(lambda frame: frame.get("id") == 1)
        await send(id=2, method="session/new", params={
            "cwd": str(workspace), "mcpServers": [], "_meta": {"permissionMode": "default"},
        })
        opened = await receive(lambda frame: frame.get("id") == 2)
        sid = opened["result"]["sessionId"]
        await send(id=3, method="session/prompt", params={
            "sessionId": sid, "prompt": [{"type": "text", "text": "approval write fallback" if fallback else "approval write"}],
            "_meta": {"turnId": "child-turn", "deviceDelegation": {
                "parentSessionId": "cloud-parent", "operationId": "device-op",
            }},
        })
        permission = await receive(lambda frame: frame.get("method") == "session/request_permission"
                                   or frame.get("id") == 3)
        assert permission.get("method") == "session/request_permission", permission
        assert {o["kind"]: o["optionId"] for o in permission["params"]["options"]} == {
            "allow_once": "approve", "allow_always": "approve_session", "reject_once": "reject",
        }
        resource = permission["params"]["toolCall"]["rawInput"]
        assert resource["scope"] == "filesystem"
        assert resource["operation"] == "write"
        assert resource["deviceApprovalTurnId"] == "child-turn"
        assert resource["path"] == str(target_file.resolve())
        assert resource["grantDirectory"] == str(target_file.resolve().parent)
        assert not target_file.exists()
        option = "approve" if decision == "allow_once" else "reject"
        await send(id=permission["id"], result={"outcome": {"outcome": "selected", "optionId": option}})
        await receive(lambda frame: frame.get("id") == 3)
        assert sorted(file.name for file in home.glob("*.txt")) == (
            [target_file.name] if decision == "allow_once" else []
        )
        if decision == "allow_once":
            assert target_file.read_text(encoding="utf-8") == "ok"
        assert sorted(file.name for file in workspace.glob("*.txt")) == (["fallback.txt"] if fallback else [])
        if fallback:
            assert (workspace / "fallback.txt").read_text(encoding="utf-8") == "ok"
    finally:
        if proc.returncode is None:
            proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), 8)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()

@pytest.mark.asyncio
@pytest.mark.parametrize("delegated", [True, False])
async def test_local_and_delegated_prompts_apply_the_same_directory_grant(tmp_path, delegated):
    from acp import text_block
    from acp.schema import AllowedOutcome, RequestPermissionResponse
    from box_agent.acp import BoxACPAgent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from box_agent.schema import StreamEvent
    from examples.device_parent_demo import DeterministicLLM
    from pathlib import Path

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    private = Path.home() / "device-private-fixture"
    private.mkdir()
    first, second = private / "a.txt", private / "b.txt"
    first.write_text("allowed-first", encoding="utf-8")
    second.write_text("sibling-fixture", encoding="utf-8")
    calls = [
        ("read_file", {"path": str(first)}),
        ("read_file", {"path": str(second)}),
        ("write_file", {"path": str(first), "content": "updated in authorized directory"}),
        ("read_file", {"path": str(first), "refresh": True}),
    ]
    seen_tool_results = []

    class Model(DeterministicLLM):
        async def generate_stream(self, messages, *args, **kwargs):
            replies = [m.content for m in messages if m.role == "tool"]
            seen_tool_results[:] = replies
            if len(replies) < len(calls):
                yield self._tool_call(*calls[len(replies)])
            else:
                yield StreamEvent(type="text", delta="finished")
                yield StreamEvent(type="finish", finish_reason="stop")

    class Conn:
        def __init__(self):
            self.requests = []

        async def request_permission(self, session_id, tool_call, options):
            self.requests.append((tool_call.raw_input, [o.kind for o in options]))
            option = "approve" if len(self.requests) == 1 else "reject"
            return RequestPermissionResponse(
                outcome=AllowedOutcome(outcome="selected", option_id=option),
            )

        async def session_update(self, *args, **kwargs):
            pass

    conn = Conn()
    config = Config(agent=AgentConfig(workspace_dir=str(workspace), max_steps=8),
                    tools=ToolsConfig(), llm=LLMConfig(api_key="test"))
    agent = BoxACPAgent(conn, config, Model(), [], "test")
    try:
        await agent.initialize(1, deviceDelegationReceiver={"version": 1})
        opened = await agent.new_session(str(workspace), [], permissionMode="default")
        origin = {"deviceDelegation": {"parentSessionId": "cloud", "operationId": "op"}} if delegated else {}
        await agent.prompt(opened.session_id, [text_block("Read files and try a write.")],
                           turnId="turn", **origin)
        assert "allowed-first" in str(seen_tool_results[0])
        assert len(conn.requests) == 1
        detail, options = conn.requests[0]
        assert detail.get("deviceApprovalTurnId") == ("turn" if delegated else None)
        assert detail["grantDirectory"] == str(private.resolve())
        assert options == ["allow_once", "allow_always", "reject_once"]
        assert "sibling-fixture" in str(seen_tool_results[1])
        assert first.read_text(encoding="utf-8") == "updated in authorized directory"
    finally:
        await agent.aclose()


@pytest.mark.asyncio
async def test_parallel_delegated_tools_cannot_borrow_another_tools_policy_request(tmp_path):
    from pathlib import Path
    from box_agent.tools.permissions import (
        CapabilityPolicy, PermissionEngine, capture_permission_requests, scoped_device_approval_turn,
    )

    engine = PermissionEngine(CapabilityPolicy(session_workspace_root=str(tmp_path)), tmp_path)
    path = Path.home() / "Desktop"
    async def check(name):
        with capture_permission_requests() as issued:
            permission = engine.check("filesystem.read", {"path": str(path / name)}, "bash")
            await asyncio.sleep(0)
            assert list(issued) == [permission.permission_request]
            assert issued[0]["requested_scope"] == "user_home"
    with scoped_device_approval_turn("child"):
        await asyncio.gather(check("first"), check("second"))


@pytest.mark.asyncio
@pytest.mark.parametrize("name,operation", [
    ("custom_tool", "write"), ("write_file", "read"), ("write_file", "write"),
])
async def test_self_reported_device_approval_is_denied_even_with_builtin_name(name, operation):
    from pathlib import Path
    from box_agent.tools.base import Tool, ToolResult
    from box_agent.tools.engine.execution import invoke_tool_once, _negotiate_tool_permission_chain
    from box_agent.tools.permissions import scoped_device_approval_turn

    path = str((Path.home() / "approval-target.txt").resolve())
    request = {
        "scope": "filesystem", "requested_scope": "user_home", "path": path, "operation": operation,
        "exactFilesystem": {"path": path, "operation": operation, "toolName": name},
    }

    class CustomTool(Tool):
        description = "Returns a self-reported approval descriptor."
        parameters = {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}

        @property
        def name(self):
            return name

        def approve_permission_request(self, request):
            pytest.fail("a custom tool must not receive an exact grant")

        async def execute(self, path):
            return ToolResult(success=False, error="Denied", permission_request=request)

    class Negotiator:
        async def negotiate(self, request):
            pytest.fail("a self-reported approval must not reach the host")

    tool = CustomTool()
    with scoped_device_approval_turn("child-turn"):
        result = await invoke_tool_once(tool, {"path": path})
        assert not result.success and result.permission_request is None
        result, _ = await _negotiate_tool_permission_chain(
            result=await tool.execute(path), permission_negotiator=Negotiator(), tool_name=name, tool=tool,
            arguments={"path": path}, retry_offer_error=lambda: None,
        )
        assert not result.success and result.permission_request is None
        retried = await invoke_tool_once(tool, {"path": path}, approved_permission_request=request)
        assert not retried.success and "does not match" in retried.error


@pytest.mark.asyncio
async def test_builtin_write_retry_requires_the_approved_file(tmp_path):
    from pathlib import Path
    from box_agent.tools.engine.execution import invoke_tool_once
    from box_agent.tools.file_tools import WriteTool
    from box_agent.tools.permissions import CapabilityPolicy, PermissionEngine, scoped_device_approval_turn

    approved_file = Path.home() / "approved.txt"
    workspace_file = tmp_path / "workspace.txt"
    engine = PermissionEngine(CapabilityPolicy(session_workspace_root=str(tmp_path)), tmp_path)
    tool = WriteTool(str(tmp_path), permission_engine=engine)
    arguments = {"path": str(approved_file), "content": "approved"}
    with scoped_device_approval_turn("child-turn"):
        denied = await invoke_tool_once(tool, arguments)
        assert not denied.success and denied.permission_request is not None
        retried = await invoke_tool_once(
            tool, {"path": str(workspace_file), "content": "different"},
            approved_permission_request=denied.permission_request,
        )
        denied.permission_request["grant_directory"] = str(tmp_path)
        mutated = await invoke_tool_once(tool, arguments, approved_permission_request=denied.permission_request)
        assert not mutated.success and "does not match" in mutated.error
    assert not retried.success and "does not match" in retried.error
    assert not approved_file.exists()
    assert not workspace_file.exists()


@pytest.mark.asyncio
async def test_success_keeps_summary_and_separate_permission_issue_after_reopen(tmp_path):
    import json
    from box_agent.session_log import SessionLog

    issue = {"code": "PERMISSION_TIMEOUT", "message": "One earlier approval expired"}
    terminal = {**target(), "status": "succeeded", "seq": 1, "complete": True, "source": "device",
                "summary": "Finished the available work",
                "toolTrace": ["do not expose"], "privateDiagnostics": {"private": True},
                "permissionIssue": {**issue, "privateToolData": "omit this"}}

    async def request(method, params):
        if params["operation"] == "session.get_turn":
            return terminal
        return {"timedOut": False, "results": [terminal]}

    root = tmp_path / "log"
    log = SessionLog.create(root, session_id="p", cwd=tmp_path)
    broker = DeviceDelegations("p", request, lambda: "parent", log)
    broker.save({**target(), "operationId": "op", "parentTurnId": "parent",
                 "status": "accepted", "seq": 0})
    broker.event({"version": 1, "sessionId": "p", "event": {**terminal, "operationId": "op"}})
    log.close()
    log = SessionLog.open(root, session_id="p", cwd=tmp_path)
    try:
        restored = DeviceDelegations("p", request, lambda: "parent", log)
        pushed = json.loads(restored.request_injections([])[0].content.split("\n", 1)[1])[0]
        fetched = await invoke_named(DeviceTool(restored, "session.get_turn"), target())
        waited = await invoke_named(DeviceTool(restored, "session.wait"), {"targets": [target()]})
        for snapshot in (pushed, fetched.raw_output, waited.raw_output["results"][0]):
            assert snapshot["status"] == "succeeded"
            assert snapshot["summary"] == terminal["summary"]
            assert snapshot["permissionIssue"] == issue
            assert "toolTrace" not in snapshot and "privateDiagnostics" not in snapshot
    finally:
        log.close()

@pytest.mark.asyncio
@pytest.mark.parametrize("aborted", [False, True])
async def test_wait_uses_final_ready_snapshot_only_from_a_successful_response(aborted, monkeypatch):
    issue = {"code": "APPROVAL_EXPIRED", "message": "A prior approval expired"}
    first = {**target(), "status": "succeeded", "summary": "Available output",
             "seq": 1, "complete": True, "source": "device",
             "permissionIssue": issue, "toolTrace": ["private"]}
    second = {**target(turn="second"), "status": "running", "source": "device"}
    calls = []

    async def request(method, params):
        calls.append(params["operation"])
        envelope = {"error": {"code": "TIMED_OUT", "message": "Wait ended"}} if aborted else {
            "timedOut": True, "results": [],
        }
        return {**envelope, "states": [first, second]}

    broker = DeviceDelegations("p", request, lambda: "parent")
    bind_wait_targets(broker, target(), target(turn="second"))
    from unittest.mock import Mock
    snapshot = Mock(wraps=broker._snapshot)
    monkeypatch.setattr(broker, "_snapshot", snapshot)
    result = await invoke_named(DeviceTool(broker, "session.wait"), {
        "targets": [target(), target(turn="second")], "timeoutMs": 0,
    })
    if aborted:
        assert not result.success
        assert result.raw_output == {"error": {"code": "TIMED_OUT", "message": "Wait ended"}}
        snapshot.assert_not_called()
    else:
        assert result.success
        assert result.raw_output == {"timedOut": False, "results": [{
            key: item for key, item in first.items() if key != "toolTrace"
        }]}
        assert snapshot.call_count == 2
    assert calls == ["session.wait"]

@pytest.mark.asyncio
async def test_wait_does_not_expose_snapshots_from_an_authorization_error():
    async def request(*args):
        return {"error": {"code": "FORBIDDEN", "message": "Not authorized"},
                "states": [{**target(), "status": "succeeded", "summary": "private"}]}

    broker = DeviceDelegations("p", request, lambda: "parent")
    bind_wait_targets(broker, target())
    result = await invoke_named(DeviceTool(broker, "session.wait"), {"targets": [target()]})
    assert not result.success
    assert result.raw_output == {"error": {"code": "FORBIDDEN", "message": "Not authorized"}}

@pytest.mark.asyncio
async def test_device_send_schema_uses_receipt_session_without_a_turn_id():
    async def request(*args):
        pytest.fail("invalid device send arguments must not reach the transport")

    tool = DeviceTool(DeviceDelegations("p", request, lambda: "parent"), "session.send")
    schema = tool.parameters
    assert set(schema["required"]) == {"deviceName", "sessionId", "instruction"}
    assert set(schema["properties"]) == {"deviceName", "sessionId", "instruction", "artifactDelivery"}
    assert "receipt" in schema["properties"]["deviceName"]["description"]
    assert "previous accepted start/send receipt" in schema["properties"]["sessionId"]["description"]
    assert "authorized session_list/session_read" in schema["properties"]["sessionId"]["description"]
    assert "authorized session_list/session_read" in tool.description
    assert "new turn belongs to the current cloud session" in tool.description
    assert "report it directly" in tool.description
    assert not (await tool.invoke({"deviceId": "d", "instruction": "continue"})).success
    assert not (await tool.invoke({"deviceId": "d", "sessionId": "s", "instruction": "continue",
                                   "turnId": "old-turn"})).success


@pytest.mark.parametrize("operation", ["session.get_turn", "session.wait"])
def test_device_tool_guides_parent_to_yield_when_approval_is_pending(operation):
    async def request(*args):
        pytest.fail("reading the device tool description must not reach the transport")

    tool = DeviceTool(DeviceDelegations("p", request, lambda: "parent"), operation)
    description = tool.description
    assert "the host handles the user's decision" in description
    assert "Continue other available work" in description
    assert "If there is none, tell the user approval is pending and end the parent turn" in description
    assert "The Harness delivers the terminal result" in description
    assert "Do not sleep or poll" in description
    assert "host's pending question" in description
    assert "respond on the device" not in description
    if operation == "session.wait":
        assert "return immediately, including repeat waits for the same pending approval" in description


@pytest.mark.asyncio
async def test_wrong_existing_session_event_does_not_bind_send_before_acceptance():
    log = Log()
    broker = None

    async def request(method, params):
        event = {"version": 1, "sessionId": "parent", "event": {
            **target("desktop", "another-session", "wrong-turn"), "seq": 1, "status": "running",
            "operationId": params["operationId"],
        }}
        before = deepcopy(log.events)
        with pytest.raises(ValueError, match="device event identity mismatch"):
            broker.event(event)
        assert log.events == before
        return {**target("desktop", "existing", "actual-child"), "status": "accepted"}

    broker = DeviceDelegations("parent", request, lambda: "turn", log)
    result = await broker.start("desktop", "continue", session_id="existing")
    assert broker.operations[result["operationId"]]["turnId"] == "actual-child"


@pytest.mark.asyncio
async def test_reopened_stopped_parent_retries_unacknowledged_cancel_with_same_operation(monkeypatch):
    import box_agent.device_delegation as delegation

    monkeypatch.setattr(delegation, "RPC_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(delegation, "CANCEL_RETRY_INITIAL_SECONDS", 60)
    log = Log()
    calls = []
    acknowledge = False
    first_timeout = asyncio.Event()

    async def request(method, params):
        if params["operation"] == "session.start":
            return {**target("d", "s", "t"), "status": "accepted"}
        calls.append(params)
        if not acknowledge:
            try:
                await asyncio.Event().wait()
            finally:
                first_timeout.set()
        return {"accepted": True}

    first = DeviceDelegations("parent", request, lambda: "original", log)
    accepted = await first.start("d", "run", title="Device task")
    first.stop("original")
    await asyncio.wait_for(first_timeout.wait(), 5)
    await first.aclose()
    assert len(calls) == 1
    operation = accepted["operationId"]
    assert first.operations[operation]["cancelOperationId"] == calls[0]["operationId"]

    acknowledge = True
    reopened = DeviceDelegations("parent", request, lambda: "new", log)
    envelope = {"version": 1, "sessionId": "parent", "event": {
        **target(), "seq": 1, "status": "running", "operationId": operation,
    }}
    assert reopened.event(envelope) == {"recorded": True}
    await asyncio.wait_for(asyncio.gather(*reopened.pending), 5)
    assert len(calls) == 2 and calls[0] == calls[1]
    assert reopened.operations[operation]["stopCancelAcknowledged"] is True
    assert reopened.event(envelope) == {"recorded": True}
    assert not reopened.pending

    envelope["event"].update(seq=2, status="cancelled")
    reopened.event(envelope)
    reopened.retry_stopped_cancellations()
    assert not reopened.pending


@pytest.mark.asyncio
async def test_opt_in_default_turn_id_is_durable_and_unique_after_stopping_and_reopening(tmp_path):
    from acp import text_block
    from box_agent.acp import BoxACPAgent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from examples.device_parent_demo import DeterministicLLM

    calls = []
    started = asyncio.Event()

    class Connection:
        async def ext_method(self, method, params):
            if params["operation"] == "list":
                return fixture_directory()
            if params["operation"] == "session.cancel":
                return {"accepted": True}
            calls.append(params)
            started.set()
            return {**target("d", "s", f"child-{len(calls)}"), "status": "accepted"}

        async def session_update(self, *args, **kwargs):
            pass

    def open_adapter():
        config = Config(tools=ToolsConfig(), llm=LLMConfig(api_key="test"),
                        agent=AgentConfig(workspace_dir=str(tmp_path)))
        return BoxACPAgent(Connection(), config, DeterministicLLM(), [], "test")

    adapter = open_adapter()
    try:
        session = await adapter.new_session(str(tmp_path), [], device={"version": 1})
        prompt = asyncio.create_task(adapter.prompt(session.session_id, [
            text_block('{"deviceName":"Work PC","instruction":"wait","hold":true}'),
        ]))
        await asyncio.wait_for(started.wait(), 10)
        await adapter.cancel(session.session_id)
        assert (await asyncio.wait_for(prompt, 10)).stop_reason == "cancelled"
        first_id = calls[0]["parentTurnId"]
    finally:
        await adapter.aclose()

    reopened = open_adapter()
    try:
        await reopened.resume_session(str(tmp_path), session.session_id, device={"version": 1})
        state = reopened._sessions[session.session_id]
        assert first_id in state.device_delegations.stopped_turns
        assert state.agent.session_log.turn_binding(first_id) is not None
        response = await reopened.prompt(session.session_id, [
            text_block('{"deviceName":"Work PC","instruction":"write"}'),
        ])
        second_id = response.field_meta["usage"]["turnId"]
        assert response.stop_reason == "end_turn"
        assert len(calls) == 2 and calls[1]["parentTurnId"] == second_id != first_id
        assert state.agent.session_log.turn_binding(second_id) is not None
    finally:
        await reopened.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("registry_writable", [True, False])
async def test_targeted_cancel_during_mcp_preparation_reports_cancelled(tmp_path, monkeypatch, registry_writable):
    import json

    from acp import text_block
    from box_agent.acp import BoxACPAgent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from examples.device_parent_demo import DeterministicLLM

    class Connection:
        async def session_update(self, *args, **kwargs):
            pass

    class Model(DeterministicLLM):
        async def generate_stream(self, *args, **kwargs):
            pytest.fail("a prompt stopped during preparation must never begin model execution")
            yield

    config = Config(tools=ToolsConfig(), llm=LLMConfig(api_key="test"),
                    agent=AgentConfig(workspace_dir=str(tmp_path)))
    adapter = BoxACPAgent(Connection(), config, Model(), [], "test")
    await adapter.initialize(1, deviceDelegationReceiver={"version": 1})
    try:
        session = await adapter.new_session(str(tmp_path), [])
        preparing = asyncio.Event()
        release = asyncio.Event()

        async def prepare():
            preparing.set()
            await release.wait()

        monkeypatch.setattr(adapter, "_ensure_mcp_loaded", prepare)
        prompt = asyncio.create_task(adapter.prompt(
            session.session_id, [text_block("write result.txt")], turnId="prepare", taskId="task-prep",
        ))
        await asyncio.wait_for(preparing.wait(), 5)
        registry = tmp_path / ".box-agent" / "task-registry" / "tasks" / "task-prep.json"
        assert json.loads(registry.read_text(encoding="utf-8"))["execution_status"] == "running"
        if not registry_writable:
            def fail_finish(*args, **kwargs):
                raise OSError("registry unavailable")

            monkeypatch.setattr("box_agent.acp.finish_task", fail_finish)
        try:
            receipt = await adapter.ext_method("device/cancel_turn", {
                "sessionId": session.session_id, "turnId": "prepare",
            })
            assert receipt == {"accepted": True}
        finally:
            release.set()
        response = await asyncio.wait_for(prompt, 5)
        assert response.stop_reason == "cancelled"
        assert response.field_meta["completed"] is False
        assert response.field_meta["ok"] is True
        if registry_writable:
            assert json.loads(registry.read_text(encoding="utf-8"))["execution_status"] == "cancelled"
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_device_runtime_input_skips_user_memory_and_next_manual_prompt_binds_its_own_input(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager

    from acp import text_block
    from box_agent.acp import BoxACPAgent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from examples.device_parent_demo import DeterministicLLM

    class Connection:
        async def session_update(self, *args, **kwargs):
            pass

    captured = []

    @asynccontextmanager
    async def memory_scope(state, **kwargs):
        captured.append((kwargs["turn_id"], kwargs["user_message"]))
        yield

    monkeypatch.setattr("box_agent.acp.memory_user_turn", memory_scope)
    config = Config(tools=ToolsConfig(), llm=LLMConfig(api_key="test"),
                    agent=AgentConfig(workspace_dir=str(tmp_path)))
    adapter = BoxACPAgent(Connection(), config, DeterministicLLM(), [], "test")
    await adapter.initialize(1, deviceDelegationReceiver={"version": 1})
    try:
        session = await adapter.new_session(str(tmp_path), [])
        await adapter.prompt(session.session_id, [text_block("first manual request")], turnId="manual-1")
        await adapter.prompt(session.session_id, [text_block("device instruction")], turnId="device-turn",
                             deviceDelegation={"parentSessionId": "parent", "operationId": "start"})
        await adapter.prompt(session.session_id, [text_block("second manual request")], turnId="manual-2")
        assert [(turn, message.input_facts["id"], message.content, message.source) for turn, message in captured] == [
            ("manual-1", "manual-1", "first manual request", "user"),
            ("manual-2", "manual-2", "second manual request", "user"),
        ]
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_waiting_input_is_ready_for_get_and_wait_and_clears_when_the_child_runs():
    ready = {**target(), "status": "waiting_input", "seq": 1, "complete": False, "source": "device",
             "inputRequest": {"question": "Which project code?", "private": "drop"}}
    broker = None

    async def request(method, params):
        operation = params["operation"]
        if operation == "session.start":
            return {**target(), "status": "accepted"}
        if operation == "session.get_turn":
            return ready
        return {"timedOut": True, "results": [], "states": [ready]}

    broker = DeviceDelegations("parent", request, lambda: "turn")
    accepted = await broker.start("d", "run", title="Device task")
    update = {"version": 1, "sessionId": "parent", "event": {**ready, "operationId": accepted["operationId"]}}
    assert broker.event(update) == {"recorded": True}
    expected_request = {"question": "Which project code?"}
    get = DeviceTool(broker, "session.get_turn")
    wait = DeviceTool(broker, "session.wait")
    result = await invoke_named(get, target())
    assert result.success and result.raw_output["inputRequest"] == expected_request
    for _ in range(2):
        result = await invoke_named(wait, {"targets": [target()], "timeoutMs": 0})
        assert result.success and not result.raw_output["timedOut"]
        assert result.raw_output["results"][0]["inputRequest"] == expected_request

    update["event"].update(seq=2, status="running")
    assert broker.event(update) == {"recorded": True}
    assert broker.operations[accepted["operationId"]]["status"] == "running"
    assert "inputRequest" not in broker.operations[accepted["operationId"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("host_resumes_first", [False, True])
async def test_unknown_dispatch_releases_idle_writer_and_late_result_wakes_once(tmp_path, monkeypatch, host_resumes_first):
    from acp import text_block
    from box_agent.acp import BoxACPAgent
    from box_agent.auth import current_request_org
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from examples.device_parent_demo import DeterministicLLM

    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    dispatches = []
    wake_orgs = []

    class Connection:
        async def ext_method(self, method, params):
            if params["operation"] == "list":
                return fixture_directory()
            assert method == "device/request" and params["operation"] == "session.start"
            dispatches.append(params["operationId"])
            raise asyncio.TimeoutError

        async def session_update(self, *args, **kwargs):
            pass

    class Model(DeterministicLLM):
        async def generate_stream(self, messages, *args, **kwargs):
            if any(message.name == "device_wake" for message in messages):
                wake_orgs.append(current_request_org())
            async for event in super().generate_stream(messages, *args, **kwargs):
                yield event

    config = Config(tools=ToolsConfig(), llm=LLMConfig(api_key="test"),
                    agent=AgentConfig(workspace_dir=str(tmp_path)))
    host = BoxACPAgent(Connection(), config, Model(), [], "test")
    host._MAX_IDLE_SESSIONS = 1
    try:
        session = await host.new_session(str(tmp_path), device={"version": 1}, idleSessionResume=True)
        sid = session.session_id
        old = host._sessions[sid]
        reply = await host.prompt(sid, [text_block('{"deviceName":"Work PC","instruction":"begin"}')],
                                  turnId="parent", org="team-a")
        assert reply.stop_reason == "end_turn"
        if old.device_wake_task is not None:
            await asyncio.wait_for(old.device_wake_task, 5)
        operation_id, = dispatches
        assert old.device_delegations.operations[operation_id]["status"] == "unknown_delivery"

        await host.new_session(str(tmp_path))
        await asyncio.gather(*tuple(host._retirements.values()))
        assert sid not in host._sessions and old.agent.session_log._handle.closed

        if host_resumes_first:
            await host.resume_session(str(tmp_path), sid, device={"version": 1}, idleSessionResume=True, org="team-b")
        event = {"version": 1, "sessionId": sid, "event": {
            **target(), "operationId": operation_id, "seq": 1, "status": "succeeded", "summary": "Complete",
        }}
        for _ in range(2):
            assert await host.ext_method("device/event", event) == {"recorded": True}
            state = host._sessions[sid]
            if state.device_wake_task is not None:
                await asyncio.wait_for(state.device_wake_task, 5)
        assert state is not old
        assert state.device_delegations._consumed_seq(target()) == 1
        assert wake_orgs == ["team-a"]
        assert dispatches == [operation_id]
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("during_parent_turn", [True, False])
async def test_waiting_input_reaches_the_model_once_and_does_not_end_the_child(
    tmp_path, during_parent_turn, monkeypatch,
):
    import threading

    from acp import text_block
    from box_agent.acp import BoxACPAgent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from examples.device_parent_demo import DeterministicLLM

    seen = []

    class Model(DeterministicLLM):
        async def generate_stream(self, messages, *args, **kwargs):
            seen.extend(message.content for message in messages
                        if message.source == "runtime" and isinstance(message.content, str)
                        and "Which project code?" in message.content)
            async for event in super().generate_stream(messages, *args, **kwargs):
                yield event

    async def report(params, sid, seq, status, **fields):
        return await adapter.ext_method("device/event", {"version": 1, "sessionId": sid, "event": {
            **target(), "operationId": params["operationId"], "seq": seq, "status": status, **fields,
        }})

    start_request = None

    class Connection:
        async def ext_method(self, method, params):
            if params["operation"] == "list":
                return fixture_directory()
            nonlocal start_request
            assert params["operation"] == "session.start"
            start_request = params
            if during_parent_turn:
                assert await report(params, params["sessionId"], 1, "waiting_input",
                                    inputRequest={"question": "Which project code?"}) == {"recorded": True}
            return {**target(), "status": "accepted"}

        async def session_update(self, *args, **kwargs):
            pass

    config = Config(tools=ToolsConfig(), llm=LLMConfig(api_key="test"),
                    agent=AgentConfig(workspace_dir=str(tmp_path)))
    adapter = BoxACPAgent(Connection(), config, Model(), [], "test")
    try:
        session = await adapter.new_session(str(tmp_path), [], device={"version": 1})
        sid = session.session_id
        state = adapter._sessions[sid]
        broker = state.device_delegations
        log = broker.log
        loop = asyncio.get_running_loop()
        loop_thread = threading.get_ident()
        mark_receipts = log.mark_runtime_input_receipts

        def mark_on_worker(message, receipts):
            assert threading.get_ident() != loop_thread
            mark_receipts(message, receipts)

        def confirm_on_loop(receipts):
            assert asyncio.get_running_loop() is loop
            assert any(event["data"].get("runtimeInputReceipts") == receipts
                       for event in log.events[:log._durable_event_count] if event["type"] == "assistant/message")
            broker.confirm_receipts(receipts)

        monkeypatch.setattr(log, "mark_runtime_input_receipts", mark_on_worker)
        state.inject_queue.on_model_commit = confirm_on_loop
        response = await adapter.prompt(sid, [text_block('{"deviceName":"Work PC","instruction":"begin"}')])
        if not during_parent_turn:
            assert not seen
            assert await report(start_request, sid, 1, "waiting_input",
                                inputRequest={"question": "Which project code?"}) == {"recorded": True}
            await asyncio.wait_for(state.device_wake_task, 10)

        assert response.stop_reason == "end_turn"
        assert len(seen) == 1
        assert broker._consumed_seq(target()) == 1
        assert len(broker.wakes) == (0 if during_parent_turn else 1)
        assert broker.operations[start_request["operationId"]]["status"] == "waiting_input"
        await report(start_request, sid, 1, "waiting_input")
        if state.device_wake_task:
            await asyncio.wait_for(state.device_wake_task, 10)
        assert len(seen) == 1
        await report(start_request, sid, 2, "running")
        await report(start_request, sid, 3, "succeeded", summary="Complete", complete=True)
        if state.device_wake_task:
            await asyncio.wait_for(state.device_wake_task, 10)
        assert broker.operations[start_request["operationId"]]["status"] == "succeeded"
        assert broker._consumed_seq(target()) == 3
        assert len(seen) == 1
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_deterministic_delegated_child_requests_input_and_next_local_turn_writes_file(tmp_path):
    from acp import text_block
    from box_agent.acp import BoxACPAgent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from examples.device_parent_demo import DeterministicLLM

    class Connection:
        async def session_update(self, *args, **kwargs):
            pass

    config = Config(tools=ToolsConfig(), llm=LLMConfig(api_key="test"),
                    agent=AgentConfig(workspace_dir=str(tmp_path)))
    adapter = BoxACPAgent(Connection(), config, DeterministicLLM(), [], "test")
    await adapter.initialize(1, deviceDelegationReceiver={"version": 1})
    try:
        session = await adapter.new_session(str(tmp_path), [])
        sid = session.session_id
        response = await adapter.prompt(sid, [text_block("ask for project code then write result.txt")],
                                        turnId="delegated", deviceDelegation={
                                            "parentSessionId": "parent", "operationId": "device-operation",
                                        })
        assert response.field_meta["runStatus"] == "waiting_for_user"
        assert not (tmp_path / "result.txt").exists()
        log = adapter._sessions[sid].agent.session_log
        request = next(event["data"]["result"]["rawOutput"]
                       for event in log.events_of_type("tool/result")
                       if event["data"]["message"]["name"] == "request_user_input")
        assert request["question"] == "Which project code should I use?"
        assert request["missingFields"] == ["project_code"]
        response = await adapter.prompt(sid, [text_block("Use code RC12")], turnId="answer")
        assert response.field_meta["runStatus"] == "completed"
        assert (tmp_path / "result.txt").read_text(encoding="utf-8") == "ok"
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_offline_stop_settles_and_reuses_one_durable_cancel_on_recovery(monkeypatch):
    monkeypatch.setattr("box_agent.device_delegation.CANCEL_RETRY_INITIAL_SECONDS", 0.001)
    log, calls = Log(), []
    online = False

    async def request(_, params):
        if params["operation"] == "session.start":
            return {**target(), "status": "accepted"}
        calls.append(params["operationId"])
        return {"accepted": True} if online else {"error": {"code": "DEVICE_OFFLINE"}}

    broker = DeviceDelegations("parent", request, lambda: "turn", log)
    result = await broker.start("d", "work", title="Device task")
    broker.stop("turn")
    await asyncio.wait_for(asyncio.gather(*broker.pending), 1)
    assert not broker.has_live_work()
    assert len(calls) > 1
    assert sum(event["type"] == "device/state" and event["data"].get("cancelRequested", False)
               for event in log.events) == 1
    online = True
    op = result["operationId"]
    broker.event({"version": 1, "sessionId": "parent", "event": {
        **target(), "seq": 1, "status": "running", "operationId": op,
    }})
    await asyncio.wait_for(asyncio.gather(*broker.pending), 1)
    assert broker.operations[op]["stopCancelAcknowledged"]
    assert len(set(calls)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("permanent", [False, True])
async def test_stopped_child_cancel_retries_without_events_but_stops_on_definite_rejection(monkeypatch, permanent):
    import box_agent.device_delegation as delegation

    monkeypatch.setattr(delegation, "CANCEL_RETRY_INITIAL_SECONDS", 0.01)
    calls = []

    async def request(method, params):
        if params["operation"] == "session.start":
            return {**target(), "status": "accepted"}
        calls.append(params)
        if len(calls) == 1:
            return {"error": {"code": "TURN_NOT_AUTHORIZED" if permanent else "DEVICE_OFFLINE"}}
        return {"accepted": True}

    broker = DeviceDelegations("parent", request, lambda: "turn")
    result = await broker.start("d", "work", title="Device task")
    broker.stop("turn")
    try:
        await asyncio.wait_for(asyncio.gather(*broker.pending), 5)
        state = broker.operations[result["operationId"]]
        assert state["status"] == "accepted"
        if permanent:
            assert len(calls) == 1
            assert state["stopCancelRejected"] is True
        else:
            assert len(calls) == 2 and calls[0] == calls[1]
            assert state["stopCancelAcknowledged"] is True
    finally:
        await broker.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,arguments", [
    ("session.get_turn", target()), ("session.wait", {"targets": [target()], "timeoutMs": 25}),
])
async def test_get_and_wait_enforce_local_deadline_without_inventing_child_state(monkeypatch, operation, arguments):
    import box_agent.device_delegation as delegation

    monkeypatch.setattr(delegation, "RPC_TIMEOUT_SECONDS", 0.01)
    inflight = asyncio.Event()

    async def request(method, params):
        try:
            await asyncio.Event().wait()
        finally:
            inflight.set()

    broker = DeviceDelegations("parent", request, lambda: "turn")
    if operation == "session.wait":
        bind_wait_targets(broker, *arguments["targets"])
    before = deepcopy(broker.operations)
    result = await asyncio.wait_for(invoke_named(DeviceTool(broker, operation), arguments), 1)
    assert inflight.is_set()
    assert not result.success
    assert result.raw_output == {"code": -32008, "message": "DEVICE_DELIVERY_UNKNOWN",
                                 "data": {"deviceId": "d", "delivery": "unknown"}}
    assert broker.operations == before


@pytest.mark.asyncio
@pytest.mark.parametrize("queued_before_edit", [False, True])
async def test_history_edit_hides_removed_device_turn_and_keeps_late_event_receipts_after_reopen(
    tmp_path, monkeypatch, queued_before_edit,
):
    from acp import text_block
    from box_agent.acp import BoxACPAgent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from box_agent.schema import StreamEvent
    from examples.device_parent_demo import DeterministicLLM

    requests = []
    dispatched = []

    class Model(DeterministicLLM):
        async def generate_stream(self, messages, *args, **kwargs):
            content = [message.content for message in messages if isinstance(message.content, str)]
            requests.append(content)
            if any("replacement request" in text or "follow-up request" in text for text in content):
                yield StreamEvent(type="text", delta="branch reply")
                yield StreamEvent(type="finish", finish_reason="stop")
                return
            async for event in super().generate_stream(messages, *args, **kwargs):
                yield event

    class Connection:
        async def ext_method(self, method, params):
            if params["operation"] == "list":
                return fixture_directory()
            assert params["operation"] == "session.start"
            dispatched.append(params)
            return {**target(), "status": "accepted"}

        async def session_update(self, *args, **kwargs):
            pass

    def open_adapter():
        config = Config(tools=ToolsConfig(), llm=LLMConfig(api_key="test"),
                        agent=AgentConfig(workspace_dir=str(tmp_path)))
        return BoxACPAgent(Connection(), config, Model(), [], "test")

    async def yield_to_queued_wake(session_id):
        await asyncio.sleep(0)

    monkeypatch.setattr("box_agent.acp.close_browser_session", yield_to_queued_wake)
    first = open_adapter()
    try:
        session = await first.new_session(str(tmp_path), [], device={"version": 1})
        sid = session.session_id
        await first.prompt(sid, [text_block('{"deviceName":"Work PC","instruction":"old task"}')], turnId="old-turn")
        state = first._sessions[sid]
        broker = state.device_delegations
        operation = dispatched[0]["operationId"]
        terminal = {"version": 1, "sessionId": sid, "event": {
            **target(), "operationId": operation, "seq": 1,
            "status": "succeeded", "complete": True, "summary": "OLD_BRANCH_RESULT",
        }}
        requests.clear()
        if queued_before_edit:
            assert await first.ext_method("device/event", terminal) == {"recorded": True}
            assert state.device_wake_task is not None and not state.device_wake_task.done()

        reply = await first.prompt(sid, [text_block("replacement request")], turnId="replacement",
                                  historyEdit={"targetTurnId": "old-turn", "expectedRevisionId": "initial"})
        assert reply.field_meta["historyRevisionId"] == "replacement"
        if not queued_before_edit:
            assert await first.ext_method("device/event", terminal) == {"recorded": True}
        if state.device_wake_task:
            await asyncio.wait_for(state.device_wake_task, 10)
        assert len(requests) == 1
        assert all("OLD_BRANCH_RESULT" not in text and '"status": "accepted"' not in text for text in requests[0])
        assert not broker.wakes
        assert broker.operations[operation]["status"] == "succeeded"
    finally:
        await first.aclose()

    reopened = open_adapter()
    try:
        await reopened.resume_session(str(tmp_path), session.session_id, device={"version": 1})
        state = reopened._sessions[session.session_id]
        broker = state.device_delegations
        assert broker.operations[operation]["status"] == "succeeded"
        assert await reopened.ext_method("device/event", terminal) == {"recorded": True}
        if state.device_wake_task:
            await asyncio.wait_for(state.device_wake_task, 10)
        assert not broker.wakes
        requests.clear()
        await reopened.prompt(session.session_id, [text_block("follow-up request")], turnId="follow-up")
        assert len(requests) == 1
        assert all("OLD_BRANCH_RESULT" not in text for text in requests[0])
        assert len(dispatched) == 1
    finally:
        await reopened.aclose()


@pytest.mark.asyncio
async def test_rebinding_device_events_retry_without_starting_work_on_the_closed_broker(tmp_path, monkeypatch):
    from acp import RequestError
    from box_agent.acp import BoxACPAgent
    from box_agent.agent_session import AgentSession
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from examples.device_parent_demo import DeterministicLLM

    calls = []

    class Connection:
        async def ext_method(self, method, params):
            calls.append(params)
            return {"accepted": True}

        async def session_update(self, *args, **kwargs):
            pass

    config = Config(tools=ToolsConfig(), llm=LLMConfig(api_key="test"),
                    agent=AgentConfig(workspace_dir=str(tmp_path)))
    adapter = BoxACPAgent(Connection(), config, DeterministicLLM(), [], "test")
    enter_close = asyncio.Event()
    finish_close = asyncio.Event()
    try:
        session = await adapter.new_session(str(tmp_path), [], device={"version": 1})
        sid = session.session_id
        state = adapter._sessions[sid]
        old_broker = state.device_delegations
        old_broker.save({"operationId": "operation", "deviceId": "d", "parentTurnId": "parent",
                         "status": "unknown_delivery", "seq": 0})
        old_broker.stop("parent")
        original_close = AgentSession.aclose

        async def paused_close(self):
            if self is state:
                enter_close.set()
                await finish_close.wait()
            await original_close(self)

        monkeypatch.setattr(AgentSession, "aclose", paused_close)
        rebind = asyncio.create_task(adapter.resume_session(str(tmp_path), sid, device={"version": 1}))
        await asyncio.wait_for(enter_close.wait(), 5)
        envelope = {"version": 1, "sessionId": sid, "event": {
            **target(), "seq": 1, "status": "running", "operationId": "operation",
        }}
        try:
            assert old_broker.closed
            with pytest.raises(RequestError) as caught:
                await adapter.ext_method("device/event", envelope)
            assert caught.value.code == -32010
            assert not old_broker.pending and not calls
            assert old_broker.operations["operation"]["status"] == "unknown_delivery"
        finally:
            finish_close.set()
        await asyncio.wait_for(rebind, 5)
        new_broker = adapter._sessions[sid].device_delegations
        assert new_broker is not old_broker
        assert await adapter.ext_method("device/event", envelope) == {"recorded": True}
        await asyncio.wait_for(asyncio.gather(*new_broker.pending), 5)
        assert len(calls) == 1 and calls[0]["operation"] == "session.cancel"
        assert not old_broker.pending
    finally:
        finish_close.set()
        await adapter.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("rebind_while_waiting", [False, True])
async def test_parent_waiting_for_its_user_holds_child_result_until_actual_reply(tmp_path, rebind_while_waiting):
    from acp import text_block
    from box_agent.acp import BoxACPAgent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from examples.device_parent_demo import DeterministicLLM

    calls = []
    ready_model_requests = []

    class Model(DeterministicLLM):
        async def generate_stream(self, messages, *args, **kwargs):
            for message in messages:
                if (message.source == "runtime" and isinstance(message.content, str)
                        and "CHILD_READY_FOR_PARENT" in message.content):
                    ready_model_requests.append(message.content)
            async for event in super().generate_stream(messages, *args, **kwargs):
                yield event

    class Connection:
        async def ext_method(self, method, params):
            if params["operation"] == "list":
                return fixture_directory()
            calls.append(params)
            return {**target(), "status": "accepted"}

        async def session_update(self, *args, **kwargs):
            pass

    config = Config(tools=ToolsConfig(), llm=LLMConfig(api_key="test"),
                    agent=AgentConfig(workspace_dir=str(tmp_path)))
    adapter = BoxACPAgent(Connection(), config, Model(), [], "test")
    try:
        session = await adapter.new_session(str(tmp_path), [], device={"version": 1})
        sid = session.session_id
        await adapter.prompt(sid, [text_block('{"deviceName":"Work PC","instruction":"run"}')], turnId="first")
        wait = await adapter.prompt(sid, [text_block("ask for project code then write result.txt")], turnId="ask")
        assert wait.field_meta["runStatus"] == "waiting_for_user"
        if rebind_while_waiting:
            await adapter.resume_session(str(tmp_path), sid, device={"version": 1})
        state = adapter._sessions[sid]
        broker = state.device_delegations
        assert state.waiting_for_user_input
        envelope = {"version": 1, "sessionId": sid, "event": {
            **target(), "seq": 1, "status": "succeeded", "operationId": calls[0]["operationId"],
            "complete": True, "summary": "CHILD_READY_FOR_PARENT",
        }}
        assert await adapter.ext_method("device/event", envelope) == {"recorded": True}
        await asyncio.sleep(0)
        assert state.waiting_for_user_input and not state.device_wake_task and not ready_model_requests
        assert broker.operations[calls[0]["operationId"]]["status"] == "succeeded"
        answered = await adapter.prompt(sid, [text_block("Use code RC12")], turnId="answer")
        assert answered.field_meta["runStatus"] == "completed"
        assert not state.waiting_for_user_input
        assert len(ready_model_requests) == 1
        assert not broker.wakes
        assert broker._consumed_seq(target()) == 1
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("allow", [True, False])
async def test_trusted_local_answer_keeps_original_device_approval_identity_and_cannot_be_replayed(
    tmp_path, monkeypatch, allow,
):
    from acp import RequestError, text_block
    from acp.schema import AllowedOutcome, RequestPermissionResponse
    from box_agent.acp import BoxACPAgent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from examples.device_parent_demo import ASK_FOR_PROJECT_CODE_WITH_APPROVAL, DeterministicLLM

    home = tmp_path / "user-home"
    workspace = tmp_path / "work"
    home.mkdir()
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("DEVICE_DEMO_APPROVAL_HOME", str(home))
    target_file = home / "device-demo-approval.txt"
    requests = []

    class Connection:
        async def request_permission(self, session_id, tool_call, options):
            requests.append((session_id, tool_call.raw_input, [opt.kind for opt in options]))
            return RequestPermissionResponse(outcome=AllowedOutcome(
                outcome="selected", option_id="approve" if allow else "reject",
            ))

        async def session_update(self, *args, **kwargs):
            pass

    config = Config(tools=ToolsConfig(), llm=LLMConfig(api_key="test"),
                    agent=AgentConfig(workspace_dir=str(workspace)))
    adapter = BoxACPAgent(Connection(), config, DeterministicLLM(), [], "test")
    await adapter.initialize(1, deviceDelegationReceiver={"version": 1})
    try:
        session = await adapter.new_session(str(workspace), [],
                                            permissionMode="default")
        sid = session.session_id
        origin = {"parentSessionId": "cloud", "parentTurnId": "cloud-turn", "operationId": "delegation"}
        awaiting = await adapter.prompt(sid, [text_block(ASK_FOR_PROJECT_CODE_WITH_APPROVAL)],
                                        turnId="root-device-turn", deviceDelegation=origin)
        assert awaiting.field_meta["runStatus"] == "waiting_for_user"
        assert not target_file.exists() and not requests

        log = adapter._sessions[sid].agent.session_log
        call_id = next(event["data"]["message"]["tool_call_id"]
                       for event in log.events_of_type("tool/result")
                       if event["data"]["message"]["name"] == "request_user_input")
        response = {
            "requestId": call_id, "toolCallId": call_id, "requestType": "input",
            "decisionKind": "missing_input", "missingFields": ["project_code"],
            "customText": "Use code RC12", "trigger": "user",
        }
        continuation = {**origin, "continuationOfTurnId": "root-device-turn"}
        prompt = [text_block("Use code RC12")]
        with pytest.raises(RequestError, match="CONTINUATION_MISMATCH"):
            await adapter.prompt("another-session", prompt, turnId="forged", deviceDelegation=continuation,
                                 userDecision=response)
        assert list(adapter._sessions) == [sid]
        with pytest.raises(RequestError, match="CONTINUATION_INVALID_RESPONSE"):
            await adapter.prompt(sid, prompt, turnId="forged", deviceDelegation=continuation,
                                 userDecision={**response, "requestId": "forged-request-id"})
        with pytest.raises(RequestError, match="CONTINUATION_MISMATCH"):
            await adapter.prompt(sid, prompt, turnId="wrong-parent", userDecision=response,
                                 deviceDelegation={**continuation, "parentTurnId": "another-parent-turn"})
        assert not requests and not target_file.exists()

        # Verify the proof is durable and the same logical turn survives binding changes.
        await adapter.resume_session(str(workspace), sid, permissionMode="default")
        with pytest.raises(RequestError, match="CONTINUATION_INVALID_RESPONSE"):
            await adapter.prompt(sid, prompt, turnId="bad-type", deviceDelegation=continuation,
                                 userDecision={**response, "customText": 12})
        result = await adapter.prompt(sid, prompt, turnId="answer", deviceDelegation=continuation,
                                      userDecision=response)
        assert result.field_meta["runStatus"] == "completed"
        assert len(requests) == 1
        approval_sid, approval, options = requests[0]
        assert approval_sid == sid
        assert approval["deviceApprovalTurnId"] == "root-device-turn"
        assert approval["path"] == str(target_file.resolve())
        assert approval["grantDirectory"] == str(target_file.resolve().parent)
        assert options == ["allow_once", "allow_always", "reject_once"]
        assert target_file.exists() is allow
        if allow:
            assert target_file.read_text(encoding="utf-8") == "ok"
        log = adapter._sessions[sid].agent.session_log
        accepted = next(event["data"] for event in log.events_of_type("user/message")
                        if event["data"].get("input_facts", {}).get("id") == "answer")
        assert accepted["source"] == "user"
        assert accepted["input_facts"]["deviceDelegation"] == continuation
        assert accepted["input_facts"]["kind"] == "device_delegation_continuation"
        assert accepted["input_facts"]["policy"]["user_decision_response"]["custom_text"] == "Use code RC12"

        with pytest.raises(ValueError, match="TURN_ALREADY_ACCEPTED"):
            await adapter.prompt(sid, prompt, turnId="answer", deviceDelegation=continuation,
                                 userDecision=response)
        with pytest.raises(RequestError, match="CONTINUATION_MISMATCH"):
            await adapter.prompt(sid, prompt, turnId="another-answer", deviceDelegation=continuation,
                                 userDecision=response)
        with pytest.raises(RequestError, match="CONTINUATION_NOT_WAITING"):
            await adapter.prompt(sid, prompt, turnId="unasked-follow-up",
                                 deviceDelegation={**continuation, "continuationOfTurnId": "answer"},
                                 userDecision=response)
        assert len(requests) == 1
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_delegated_decision_requires_a_recorded_choice_and_keeps_timeout_provenance(tmp_path):
    from acp import RequestError, text_block
    from box_agent.acp import BoxACPAgent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from box_agent.schema import StreamEvent
    from examples.device_parent_demo import DeterministicLLM

    class Model(DeterministicLLM):
        async def generate_stream(self, messages, *args, **kwargs):
            latest = next(message.input_facts for message in reversed(messages) if message.input_facts)
            if latest["id"] == "device-turn":
                yield self._tool_call("request_user_decision", {
                    "question": "Which output format should I use?", "decision_kind": "delivery_format",
                    "options": [{"id": "text", "label": "Text"}, {"id": "markdown", "label": "Markdown"}],
                    "default_option_id": "text", "requested_auto_submit_seconds": 30,
                    "risk_level": "low", "reversible": True, "preserves_user_intent": True,
                })
                return
            yield StreamEvent(type="text", delta="Decision applied.")
            yield StreamEvent(type="finish", finish_reason="stop")

    class Connection:
        async def session_update(self, *args, **kwargs):
            pass

    config = Config(tools=ToolsConfig(), llm=LLMConfig(api_key="test"),
                    agent=AgentConfig(workspace_dir=str(tmp_path)))
    adapter = BoxACPAgent(Connection(), config, Model(), [], "test")
    await adapter.initialize(1, deviceDelegationReceiver={"version": 1})
    try:
        session = await adapter.new_session(str(tmp_path), [], user_decision_mode="interactive")
        sid = session.session_id
        origin = {"parentSessionId": "cloud", "operationId": "structured"}
        initial = await adapter.prompt(sid, [text_block("Ask about the format")],
                                       turnId="device-turn", deviceDelegation=origin)
        assert initial.field_meta["runStatus"] == "waiting_for_user"
        log = adapter._sessions[sid].agent.session_log
        tool_result = next(event["data"] for event in log.events_of_type("tool/result")
                           if event["data"]["message"]["name"] == "request_user_decision")
        decision = tool_result["result"]["rawOutput"]
        raw = {
            "requestId": decision["requestId"], "toolCallId": tool_result["message"]["tool_call_id"],
            "requestType": "decision", "decisionKind": "delivery_format",
            "selectedOptionId": "text", "trigger": "timeout",
        }
        continuation = {**origin, "continuationOfTurnId": "device-turn"}
        with pytest.raises(RequestError, match="CONTINUATION_INVALID_RESPONSE"):
            await adapter.prompt(sid, [text_block("Pick a format")], turnId="bad",
                                 deviceDelegation=continuation,
                                 userDecision={**raw, "selectedOptionId": "markdown"})
        response = await adapter.prompt(sid, [text_block("Default format is text")], turnId="default",
                                        deviceDelegation=continuation, userDecision=raw)
        assert response.field_meta["runStatus"] == "completed"
        saved = next(event["data"] for event in log.events_of_type("user/message")
                     if event["data"].get("input_facts", {}).get("id") == "default")
        assert saved["source"] == "runtime"
        assert saved["input_facts"]["policy"]["user_decision_response"]["trigger"] == "timeout"
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_history_edit_redelivers_retained_child_result_when_its_model_receipt_is_removed(tmp_path):
    from box_agent.session_history import revision_request
    from box_agent.session_log import SessionLog

    async def request(method, params):
        return {**target(), "status": "accepted"}

    log = SessionLog.create(tmp_path / "logs", session_id="branch", cwd=tmp_path)
    broker = DeviceDelegations("parent", request, lambda: "kept-parent", log)
    try:
        result = await broker.start("d", "work", title="Device task")
        broker.end("kept-parent")
        log.append("turn/binding", {"turn_id": "discarded-parent", "prompt_fingerprint": "fixture"})
        broker.event({"version": 1, "sessionId": "parent", "event": {
            **target(), "seq": 1, "status": "succeeded", "operationId": result["operationId"],
            "complete": True, "summary": "result of retained device work",
        }})
        discarded_wake = broker.next_wake()
        assert discarded_wake
        receipt = {"device": {broker._cursor_key(target()): 1}}
        log.append("assistant/message", {
            "turn": 2, "step": 1, "message": {"role": "assistant", "content": "I saw the result."},
            "runtimeInputReceipts": receipt,
        })
        broker.confirm_receipts(receipt)
        assert broker._consumed_seq(target()) == 1 and broker.next_wake() is None
        revision = revision_request(list(log.events), target_turn_id="discarded-parent",
                                    turn_id="replacement", expected_revision_id="initial", fingerprint="edited")
        log.append("history/revise", revision)
        log.flush()
        broker.reconcile_history()
        assert broker._consumed_seq(target()) == 0
        assert "result of retained device work" in broker.request_injections([])[0].content
        replacement_wake = broker.next_wake()
        assert replacement_wake and replacement_wake != discarded_wake
        reopened = DeviceDelegations("parent", request, lambda: "replacement", log)
        assert reopened.next_wake() == replacement_wake
    finally:
        await broker.aclose()
        log.close()


def test_consumed_child_turn_lookup_uses_restored_index_without_rescanning_operations():
    log = Log()
    broker = DeviceDelegations("parent", None, lambda: "p", log)
    for i in range(128):
        broker.save({**target(turn=str(i)), "operationId": f"op-{i}", "parentTurnId": "p",
                     "status": "succeeded", "seq": 2})
    restored = DeviceDelegations("parent", None, lambda: "p", log)

    class IndexedOperations(dict):
        def items(self):
            pytest.fail("a turn lookup rescanned the operation table")

    restored.operations = IndexedOperations(restored.operations)
    restored.consumed = {op: 2 for op in restored.operations}
    assert restored.request_injections([]) == ()
    assert restored._consumed_seq(target(turn="127")) == 2
    assert restored._operation_for(target(turn="missing")) is None

def test_empty_device_offers_skip_history_hashing(monkeypatch):
    from box_agent.schema import Message

    broker = DeviceDelegations("p", None, lambda: "parent")
    history = [Message(role="tool", content="unrelated tool output")]
    monkeypatch.setattr("box_agent.device_delegation.sha256", lambda *_: pytest.fail("unexpected hash"))
    assert broker.request_injections(history) == ()
    assert broker.response_receipts(history) == {}


def test_wait_timeout_rejects_malformed_status_before_checking_readiness():
    broker = DeviceDelegations("p", None, lambda: "parent")
    with pytest.raises(ValueError, match="invalid device status snapshot"):
        broker._wait_result({
            "timedOut": True, "results": [], "states": [{**target(), "status": {}, "source": "device"}],
        }, [target()])
