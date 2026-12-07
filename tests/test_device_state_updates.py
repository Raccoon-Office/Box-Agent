"""Host card state is durable and independent of model/tool-result delivery."""
import asyncio
from copy import deepcopy

import pytest

from box_agent.device_delegation import DeviceDelegations
from box_agent.session_log import SessionLog


IDENTITY = {"deviceId": "desktop", "sessionId": "child", "turnId": "child-turn", "operationId": "op"}


def accepted(**extra):
    return {**IDENTITY, "parentTurnId": "original-parent", "status": "accepted", "seq": 0, **extra}


def event(seq, status, **extra):
    return {"version": 1, "sessionId": "cloud", "event": {**IDENTITY, "seq": seq, "status": status, **extra}}


def approval():
    return {"approvalRequestId": "approval-1", "title": "Read outside workspace",
            "expiresAt": "2031-01-01T00:00:00Z", "options": [
                {"optionId": "reject-file", "kind": "reject_once", "name": "Reject"},
                {"optionId": "read-once", "kind": "allow_once", "name": "Allow"},
            ]}


async def no_request(*args):
    pytest.fail("State publication must not query the device or run the model")


async def drain(broker):
    while broker.pending:
        await asyncio.wait_for(asyncio.gather(*broker.pending), 2)
        await asyncio.sleep(0)  # Let tracked-task completion callbacks remove finished tasks.


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["succeeded", "failed", "cancelled", "interrupted"])
async def test_committed_terminal_is_published_and_replayed_without_queries(tmp_path, terminal):
    updates = []

    async def notify(snapshot, replay):
        updates.append((snapshot, replay))

    log = SessionLog.create(tmp_path / "logs", session_id="saved", cwd=tmp_path)
    broker = DeviceDelegations("cloud", no_request, lambda: "", log, notify_state=notify)
    try:
        broker.save(accepted(instruction="PRIVATE_INSTRUCTION", buffered={}))
        await drain(broker)
        assert updates[-1][0]["status"] == "accepted"
        broker.event(event(1, "running"))
        await drain(broker)
        before_gap = deepcopy(updates)
        broker.event(event(3, terminal, result={"text": "PRIVATE_RESULT"}, error="PRIVATE_ERROR"))
        await drain(broker)
        assert updates == before_gap
        broker.event(event(2, "running"))
        await drain(broker)
        snapshot, replay = updates[-1]
        assert not replay
        assert snapshot == {**IDENTITY, "parentTurnId": "original-parent", "seq": 3,
                            "status": terminal, "complete": True, "revision": log.events[-1]["seq"]}
        count = len(updates)
        broker.event(event(1, "running"))
        broker.event(event(3, terminal))
        broker.event(event(4, "running"))
        await drain(broker)
        assert len(updates) == count
    finally:
        await broker.aclose()
        log.close()
    reopened = SessionLog.open(tmp_path / "logs", session_id="saved", cwd=tmp_path)
    restored = DeviceDelegations("cloud", no_request, lambda: "", reopened, notify_state=notify)
    try:
        await restored.replay_states()
        assert updates[-1] == (snapshot, True)
    finally:
        await restored.aclose()
        reopened.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("progress_before_ack", [False, True])
async def test_denied_read_keeps_task_running_and_preserves_applied_decision(tmp_path, progress_before_ack):
    updates = []
    submitted, acknowledge = asyncio.Event(), asyncio.Event()

    async def notify(snapshot, replay):
        updates.append(snapshot)

    async def ask(*args):
        return "reject-file"

    async def request(method, params):
        assert params["operation"] == "permission.apply_decision"
        assert params["args"]["outcome"] == {"outcome": "selected", "optionId": "reject-file"}
        submitted.set()
        await acknowledge.wait()
        return {"applied": True}

    log = SessionLog.create(tmp_path / "logs", session_id="saved", cwd=tmp_path)
    broker = DeviceDelegations("cloud", request, lambda: "", log, ask_permission=ask, notify_state=notify)
    try:
        broker.save(accepted())
        broker.event(event(1, "waiting_approval", approval=approval()))
        await asyncio.wait_for(submitted.wait(), 1)
        selected = broker.state_snapshot("op")
        assert selected["status"] == "waiting_approval"
        assert selected["approvalDecision"]["deliveryStatus"] == "pending"
        if progress_before_ack:
            broker.event(event(2, "running"))
        acknowledge.set()
        await drain(broker)
        applied = broker.state_snapshot("op")
        assert applied["approvalDecision"] == {
            "approvalRequestId": "approval-1", "outcome": "selected", "optionId": "reject-file",
            "kind": "reject_once", "deliveryStatus": "applied",
        }
        assert applied["revision"] > selected["revision"]
        if not progress_before_ack:
            assert applied["seq"] == selected["seq"] == 1
            broker.event(event(2, "running"))
        await drain(broker)
        assert updates[-1]["status"] == "running"
        assert "approval" not in updates[-1]
        assert updates[-1]["approvalDecision"] == applied["approvalDecision"]
        broker.event(event(3, "succeeded"))
        await drain(broker)
        assert updates[-1]["status"] == "succeeded"
        expected = updates[-1]
    finally:
        await broker.aclose()
        log.close()
    log = SessionLog.open(tmp_path / "logs", session_id="saved", cwd=tmp_path)
    broker = DeviceDelegations("cloud", no_request, lambda: "", log, notify_state=notify)
    try:
        await broker.replay_states()
        assert updates[-1] == expected
    finally:
        await broker.aclose()
        log.close()


@pytest.mark.asyncio
async def test_failed_durable_write_does_not_publish_state(tmp_path, monkeypatch):
    updates = []

    async def notify(snapshot, replay):
        updates.append(snapshot)

    log = SessionLog.create(tmp_path / "logs", session_id="saved", cwd=tmp_path)
    broker = DeviceDelegations("cloud", no_request, lambda: "", log, notify_state=notify)
    try:
        broker.save(accepted())
        await drain(broker)
        before = deepcopy(updates)
        with monkeypatch.context() as patch:
            def fail():
                raise OSError("disk failure")
            patch.setattr(log, "flush", fail)
            with pytest.raises(OSError, match="disk failure"):
                broker.event(event(1, "succeeded"))
        await drain(broker)
        assert updates == before
    finally:
        await broker.aclose()
        log.close()


@pytest.mark.asyncio
async def test_failed_progress_send_retries_latest_terminal_without_resume(monkeypatch):
    import box_agent.device_delegation as module
    monkeypatch.setattr(module, "STATE_UPDATE_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(module, "STATE_UPDATE_RETRY_INITIAL_SECONDS", 0.01)
    entered = asyncio.Event()
    updates = []

    async def stalled(snapshot, replay):
        if not entered.is_set():
            entered.set()
            await asyncio.Event().wait()
        updates.append((snapshot, replay))

    broker = DeviceDelegations("cloud", no_request, lambda: "", notify_state=stalled)
    try:
        broker.save(accepted())
        await asyncio.wait_for(entered.wait(), 1)
        for seq in range(1, 101):
            broker.event(event(seq, "running"))
        broker.event(event(101, "succeeded"))
        assert len(broker._state_updates) == 1
        await drain(broker)
        assert updates[-1][0]["status"] == "succeeded"
        assert updates[-1][0]["seq"] == 101 and not updates[-1][1]
        assert len(updates) == 1
    finally:
        await broker.aclose()


@pytest.mark.asyncio
async def test_failing_card_cannot_starve_another_terminal_and_close_stops_retries(monkeypatch):
    import box_agent.device_delegation as module
    monkeypatch.setattr(module, "STATE_UPDATE_RETRY_INITIAL_SECONDS", 0.01)
    monkeypatch.setattr(module, "STATE_UPDATE_RETRY_MAX_SECONDS", 0.02)
    entered, release, delivered, retried = (asyncio.Event() for _ in range(4))
    attempts, updates = [], []

    async def notify(snapshot, replay):
        attempts.append(snapshot)
        if snapshot["operationId"] == "op":
            if entered.is_set():
                retried.set()
            entered.set()
            await release.wait()
            raise ConnectionError("temporarily unavailable")
        updates.append(snapshot)
        delivered.set()

    broker = DeviceDelegations("cloud", no_request, lambda: "", notify_state=notify)
    try:
        broker.save(accepted())
        await asyncio.wait_for(entered.wait(), 1)
        # Even a newer state queued for the failing operation cannot starve B.
        broker.event(event(1, "succeeded"))
        broker.save(accepted(operationId="op-2", turnId="child-2", status="succeeded", seq=1))
        release.set()
        await asyncio.wait_for(delivered.wait(), 1)
        await asyncio.wait_for(retried.wait(), 1)
        assert updates[0]["operationId"] == "op-2"
        assert updates[0]["status"] == "succeeded"
        assert attempts[-1]["operationId"] == "op" and attempts[-1]["status"] == "succeeded"
    finally:
        release.set()
        await asyncio.wait_for(broker.aclose(), 1)
    count = len(attempts)
    await asyncio.sleep(0.05)
    assert len(attempts) == count
    assert not broker.pending and not broker._state_updates


@pytest.mark.asyncio
async def test_resume_wait_is_bounded_and_background_retry_delivers_after_recovery(monkeypatch):
    import box_agent.device_delegation as module
    monkeypatch.setattr(module, "STATE_UPDATE_TIMEOUT_SECONDS", 0.03)
    monkeypatch.setattr(module, "STATE_UPDATE_RETRY_INITIAL_SECONDS", 0.01)
    monkeypatch.setattr(module, "STATE_UPDATE_RETRY_MAX_SECONDS", 0.02)
    available, delivered = asyncio.Event(), asyncio.Event()
    updates = []

    async def notify(snapshot, replay):
        if not available.is_set():
            raise ConnectionError("disconnected")
        updates.append((snapshot, replay))
        delivered.set()

    broker = DeviceDelegations("cloud", no_request, lambda: "")
    try:
        broker.save(accepted(status="succeeded", seq=1))
        broker.notify_state = notify
        await asyncio.wait_for(broker.replay_states(), 0.5)
        assert not updates and broker.pending
        available.set()
        await asyncio.wait_for(delivered.wait(), 1)
        await drain(broker)
        assert updates == [(broker.state_snapshot("op"), True)]
    finally:
        await broker.aclose()


@pytest.mark.asyncio
async def test_removed_operations_and_status_only_receipts_do_not_disclose_private_state():
    updates = []

    async def notify(snapshot, replay):
        updates.append(snapshot)

    broker = DeviceDelegations("cloud", no_request, lambda: "", notify_state=notify)
    try:
        broker.save(accepted(approvalChoice={"id": "private", "decision": "deny"}))
        broker.discarded_operations.add("op")
        await drain(broker)
        await broker.replay_states()
        assert updates == []
        broker.discarded_operations.clear()
        broker.event(event(9, "cancelled", statusOnly=True))
        await drain(broker)
        assert updates[-1] == {**IDENTITY, "parentTurnId": "original-parent", "seq": 9,
                              "status": "cancelled", "statusOnly": True, "complete": True,
                              "revision": broker.state_snapshot("op")["revision"]}
    finally:
        await broker.aclose()


@pytest.mark.asyncio
async def test_stopped_parent_keeps_late_terminal_card_without_rebinding_another_turn():
    updates = []

    async def notify(snapshot, replay):
        updates.append(snapshot)

    async def cancel(method, params):
        assert params["operation"] == "session.cancel"
        return {"accepted": True}

    broker = DeviceDelegations("cloud", cancel, lambda: "other-parent", notify_state=notify)
    try:
        broker.save(accepted())
        broker.save(accepted(operationId="other-op", parentTurnId="other-parent", turnId="other-child-turn"))
        broker.end("original-parent")
        broker.stop("original-parent")
        await drain(broker)
        broker.event(event(1, "succeeded"))
        await drain(broker)
        assert updates[-1]["parentTurnId"] == "original-parent"
        assert updates[-1]["status"] == "succeeded"
        assert broker.state_snapshot("other-op")["status"] == "accepted"
        assert broker.next_wake() is None
    finally:
        await broker.aclose()


@pytest.mark.asyncio
async def test_close_cancels_stalled_state_sender():
    entered = asyncio.Event()

    async def notify(*args):
        entered.set()
        await asyncio.Event().wait()

    broker = DeviceDelegations("cloud", no_request, lambda: "", notify_state=notify)
    broker.save(accepted())
    await asyncio.wait_for(entered.wait(), 1)
    await asyncio.wait_for(broker.aclose(), 1)
    assert not broker.pending and not broker._state_updates
    assert broker._state_update_task is None


def open_adapter(tmp_path, conn):
    from box_agent.acp import BoxACPAgent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from examples.device_parent_demo import DeterministicLLM
    return BoxACPAgent(conn, Config(agent=AgentConfig(workspace_dir=str(tmp_path)),
                                   tools=ToolsConfig(), llm=LLMConfig(api_key="test")),
                       DeterministicLLM(), [], "test")


class Connection:
    def __init__(self):
        self.updates = []

    ext_method = staticmethod(no_request)

    async def session_update(self, *args, **kwargs):
        pass

    async def ext_notification(self, method, params):
        self.updates.append((method, deepcopy(params)))


@pytest.mark.asyncio
@pytest.mark.parametrize("remove_task,fail_edit", [
    (False, None), (True, None), (False, "before_commit"), (False, "after_commit"),
])
async def test_history_edit_republishes_only_retained_cards_after_a_concurrent_terminal(
    tmp_path, monkeypatch, remove_task, fail_edit,
):
    from acp import RequestError, text_block
    import box_agent.acp as module

    conn = Connection()
    app = open_adapter(tmp_path, conn)
    entered, release = asyncio.Event(), asyncio.Event()
    original_close = module.close_browser_session
    original_revise = module.revise_agent_history

    async def paused_close(sid):
        entered.set()
        await release.wait()
        if fail_edit == "before_commit":
            raise ValueError("test history edit failure before revision")
        return await original_close(sid)

    async def failed_restore(*args, **kwargs):
        await original_revise(*args, **kwargs)
        raise ValueError("test history edit failure after revision")

    editing = None
    try:
        sid = (await app.new_session(str(tmp_path), [], device={"version": 1, "stateUpdates": 1})).session_id
        await app.prompt(sid, [text_block("hello")], turnId="original-parent")
        state = app._sessions[sid]
        state.device_auto_wake_enabled = False
        broker = state.device_delegations
        broker.save(accepted())
        await drain(broker)
        await app.prompt(sid, [text_block("hello")], turnId="later-parent")
        conn.updates.clear()
        with monkeypatch.context() as patch:
            patch.setattr(module, "close_browser_session", paused_close)
            if fail_edit == "after_commit":
                patch.setattr(module, "revise_agent_history", failed_restore)
            editing = asyncio.create_task(app.prompt(
                sid, [text_block("hello edited")], turnId="edited-parent",
                historyEdit={"targetTurnId": "original-parent" if remove_task else "later-parent",
                             "expectedRevisionId": "initial"},
            ))
            await asyncio.wait_for(entered.wait(), 2)
            assert state._history_edit_in_progress
            assert await app.ext_method("device/event", event(1, "succeeded") | {"sessionId": sid}) == {"recorded": True}
            await drain(broker)
            assert conn.updates == []
            release.set()
            if fail_edit:
                with pytest.raises(RequestError, match="test history edit failure"):
                    await asyncio.wait_for(editing, 5)
            else:
                response = await asyncio.wait_for(editing, 5)
                assert response.field_meta["historyRevisionId"] == "edited-parent"
        await drain(broker)
        cards = [params for method, params in conn.updates if method == "session/device_state_update"]
        if fail_edit == "after_commit":
            assert state._history_restore_failed
            assert cards == []
            # Failed restoration must not publish until a successful rebind.
            await broker.replay_states()
            assert conn.updates == []
            await app.load_session(str(tmp_path), sid, device={"version": 1, "stateUpdates": 1})
            broker = app._sessions[sid].device_delegations
            cards = [params for method, params in conn.updates if method == "session/device_state_update"]
        if remove_task:
            assert "op" in broker.discarded_operations
            assert cards == []
        else:
            assert len(cards) == 1
            assert cards[0]["update"] == broker.state_snapshot("op")
            assert cards[0]["update"]["status"] == "succeeded"
            assert cards[0]["_meta"] == {"turnId": "original-parent", "replay": True,
                                         "historyRevisionId": "initial" if fail_edit == "before_commit" else "edited-parent"}
    finally:
        release.set()
        if editing is not None and not editing.done():
            editing.cancel()
            await asyncio.gather(editing, return_exceptions=True)
        await app.aclose()


@pytest.mark.asyncio
async def test_cursor_replay_includes_card_started_before_the_cursor(tmp_path):
    from acp import text_block

    conn = Connection()
    dispatched = []

    async def request(method, params):
        assert params["operation"] == "session.start"
        dispatched.append(params)
        return {"deviceId": "desktop", "sessionId": "child", "turnId": "child-turn", "status": "accepted"}

    conn.ext_method = request
    app = open_adapter(tmp_path, conn)
    metadata = {"device": {"version": 1, "stateUpdates": 1}}
    try:
        sid = (await app.new_session(str(tmp_path), [], **metadata)).session_id
        await app.prompt(sid, [text_block('{"deviceId":"desktop","instruction":"work"}')], turnId="original-parent")
        await app.prompt(sid, [text_block("hello")], turnId="later-parent")
        broker = app._sessions[sid].device_delegations
        op = dispatched[0]["operationId"]
        params = event(1, "running")
        params["event"]["operationId"] = op
        await app.ext_method("device/event", {**params, "sessionId": sid})
        await drain(broker)
        expected = broker.state_snapshot(op)
        await app.aclose()
        app = open_adapter(tmp_path, conn)
        conn.updates.clear()
        result = await app.resume_session(str(tmp_path), sid, replayFromTurnId="later-parent", **metadata)
        assert result.field_meta["replayed"]
        notifications = [params for method, params in conn.updates if method == "session/device_state_update"]
        assert len(notifications) == 1
        assert notifications[0]["update"] == expected
        assert notifications[0]["_meta"]["replay"]
        assert notifications[0]["_meta"]["turnId"] == "original-parent"
        assert len(dispatched) == 1
    finally:
        await app.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["load", "resume", "running_resume"])
async def test_acp_replays_latest_card_with_original_parent_and_stable_revision(tmp_path, mode):
    conn = Connection()
    app = open_adapter(tmp_path, conn)
    metadata = {"device": {"version": 1, "stateUpdates": 1}}
    try:
        created = await app.new_session(str(tmp_path), [], **metadata)
        assert created.field_meta["capabilities"]["deviceStateUpdateVersions"] == [1]
        sid = created.session_id
        state = app._sessions[sid]
        broker = state.device_delegations
        broker.save(accepted())
        params = event(1, "succeeded") | {"sessionId": sid}
        assert await app.ext_method("device/event", params) == {"recorded": True}
        await drain(broker)
        method, live = conn.updates[-1]
        assert method == "session/device_state_update"
        assert live["sessionId"] == sid
        assert live["_meta"] == {"turnId": "original-parent", "replay": False, "historyRevisionId": "initial"}
        assert live["update"]["status"] == "succeeded"
        conn.updates.clear()
        if mode == "running_resume":
            state.turn_active = True
            await app.resume_session(str(tmp_path), sid, **metadata)
            state.turn_active = False
        else:
            await app.aclose()
            app = open_adapter(tmp_path, conn)
            if mode == "load":
                await app.load_session(str(tmp_path), sid, **metadata)
            else:
                await app.resume_session(str(tmp_path), sid, **metadata)
        assert len(conn.updates) == 1
        assert conn.updates[0] == (method, {**live, "_meta": {**live["_meta"], "replay": True}})
    finally:
        await app.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("opt_in", [None, 0, True, "1", 2])
async def test_old_or_unsupported_hosts_receive_no_device_state_extension(tmp_path, opt_in):
    conn = Connection()
    app = open_adapter(tmp_path, conn)
    device = {"version": 1}
    if opt_in is not None:
        device["stateUpdates"] = opt_in
    try:
        sid = (await app.new_session(str(tmp_path), [], device=device)).session_id
        broker = app._sessions[sid].device_delegations
        broker.save(accepted())
        await app.ext_method("device/event", event(1, "succeeded") | {"sessionId": sid})
        await broker.replay_states()
        assert conn.updates == []
    finally:
        await app.aclose()


@pytest.mark.asyncio
async def test_stdio_stalled_card_and_invalid_event_leave_second_session_responsive(tmp_path):
    import json
    import sys

    script = """
import asyncio
import box_agent.device_delegation as device
from box_agent.acp import BoxACPAgent
from examples.device_parent_demo import main
device.STATE_UPDATE_TIMEOUT_SECONDS = 0.25
original = BoxACPAgent._notify_device_state
async def delayed(self, sid, state, snapshot, replay):
    if snapshot['status'] == 'running':
        await self._conn.ext_notification('test/state_sender_stalled', {'sessionId': sid})
        await asyncio.Event().wait()
    await original(self, sid, state, snapshot, replay)
BoxACPAgent._notify_device_state = delayed
asyncio.run(main())
"""
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", script, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    frames = []

    async def send(identifier, method, params):
        proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": identifier,
                                     "method": method, "params": params}) + "\n").encode())
        await proc.stdin.drain()

    async def receive(predicate):
        async def read():
            while True:
                for frame in frames:
                    if predicate(frame):
                        return frame
                line = await proc.stdout.readline()
                if not line:
                    pytest.fail((await proc.stderr.read()).decode(errors="replace"))
                frames.append(json.loads(line))  # stdout must remain JSON-RPC only.
        return await asyncio.wait_for(read(), 10)

    try:
        await send(1, "initialize", {"protocolVersion": 1})
        await receive(lambda frame: frame.get("id") == 1)
        await send(2, "session/new", {"cwd": str(tmp_path), "mcpServers": [],
                                    "_meta": {"device": {"version": 1, "stateUpdates": 1}}})
        sid = (await receive(lambda frame: frame.get("id") == 2))["result"]["sessionId"]
        await send(3, "session/prompt", {"sessionId": sid, "_meta": {"turnId": "parent-original"},
                                       "prompt": [{"type": "text", "text": json.dumps({
                                           "deviceId": "desktop", "instruction": "write"})}]})
        request = await receive(lambda frame: frame.get("method") == "_device/request")
        assert request["params"]["operation"] == "session.start"
        identity = {**IDENTITY, "operationId": request["params"]["operationId"]}
        proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": {
            "deviceId": "desktop", "sessionId": "child", "turnId": "child-turn", "status": "accepted",
        }}) + "\n").encode())
        await proc.stdin.drain()
        await receive(lambda frame: frame.get("id") == 3)
        first = await receive(lambda frame: frame.get("method") == "_session/device_state_update")
        assert first["params"]["update"]["status"] == "accepted"
        assert first["params"]["_meta"]["turnId"] == "parent-original"

        await send(4, "_device/event", {"version": 1, "sessionId": sid,
                                      "event": {**identity, "seq": 1, "status": "running"}})
        assert (await receive(lambda frame: frame.get("id") == 4))["result"]["recorded"]
        await receive(lambda frame: frame.get("method") == "_test/state_sender_stalled")
        await send(5, "_device/event", {"version": 1, "sessionId": sid,
                                      "event": {**identity, "deviceId": "wrong", "seq": 2, "status": "failed"}})
        assert "error" in await receive(lambda frame: frame.get("id") == 5)
        await send(6, "session/new", {"cwd": str(tmp_path), "mcpServers": []})
        other = (await receive(lambda frame: frame.get("id") == 6))["result"]["sessionId"]
        await send(7, "session/prompt", {"sessionId": other, "prompt": [{"type": "text", "text": "hello"}]})
        assert "result" in await receive(lambda frame: frame.get("id") == 7)
        await send(8, "_device/event", {"version": 1, "sessionId": sid,
                                      "event": {**identity, "seq": 2, "status": "succeeded"}})
        assert (await receive(lambda frame: frame.get("id") == 8))["result"]["recorded"]
        await send(9, "session/resume", {"sessionId": sid, "cwd": str(tmp_path), "mcpServers": [],
                                        "_meta": {"device": {"version": 1, "stateUpdates": 1}}})
        assert "result" in await receive(lambda frame: frame.get("id") == 9)
        final = await receive(lambda frame: frame.get("method") == "_session/device_state_update"
                              and frame["params"]["update"]["status"] == "succeeded")
        assert final["params"]["update"]["seq"] == 2
        assert final["params"]["update"]["revision"] > first["params"]["update"]["revision"]
        assert final["params"]["update"]["parentTurnId"] == "parent-original"
        assert len([frame for frame in frames if frame.get("method") == "_device/request"]) == 1
    finally:
        proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), 5)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
