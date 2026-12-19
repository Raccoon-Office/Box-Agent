"""Recovery and permission boundaries for controls coming from the ACP relay."""
import asyncio

import pytest
from acp import RequestError

from box_agent.cloud.application import AssistantApplication
from box_agent.cloud.backend import BackendError
from box_agent.cloud.database import SessionStore
from box_agent.cloud.delegation import DelegationStore, SessionExecutor
from box_agent.schema import FunctionCall, ToolCall
from tests.cloud.conftest import directory
from tests.cloud.fake_backend import FakeBackend
from test_acp_relay import packets, send
from test_delegated_ask import choice, questions, service, submit
from test_input_reliability import cancel
from test_reverse_acp import answer, callback, delegate, outbound
from test_runtime import Model, discover, host
from test_worker import Gate


def revoke(db, scope, n):
    send(db, scope, n, dict(jsonrpc="2.0", method="_session/event", params={
        "sessionId": scope.session_id, "type": "memory.revoked", "payload": {},
    }), source="system")


def bind_child(db, batch):
    store = DelegationStore(db)
    args = {"deviceId": "d1", "instruction": "work"}
    store.reserve(batch, "op", "session.start", args)
    receipt = {"deviceId": "d1", "sessionId": "child", "turnId": "task", "status": "accepted"}
    store.resolve(batch, "op", "session.start", args, receipt)
    return receipt


def test_settled_run_can_only_probe_for_its_pending_stop_on_this_lease(db, batch):
    from dataclasses import replace

    from box_agent.cloud.rpc import RedisACPConnection

    bind_child(db, batch)
    lease = batch.lease
    store = DelegationStore(db)
    db.finish(batch, "completed", {"text": "accepted"})
    store.request_stop(lease, "op")
    rpc = RedisACPConnection(db, replace(batch, events=[], reconcile_operation="op"))
    with db.owned(lease) as tx:
        for name, method in (("probe", "list"), ("read", "session.get_turn"), ("late", "list")):
            rpc.prepare(tx, dict(sessionId=lease.scope.session_id, operation=method, operationId=name, args={}))
        tx.execute("UPDATE agent_acp_calls SET deadline=0 WHERE operation='late'")
    args = lease.scope, batch.run_id, lease.epoch
    for name in ("unrelated", "read", "op", "late"):
        assert not db.dispatch_remaining(*args, name)
    assert not db.dispatch_remaining(lease.scope, "other", lease.epoch, "probe")
    assert not db.dispatch_remaining(lease.scope, batch.run_id, lease.epoch - 1, "probe")
    assert db.dispatch_remaining(*args, "probe")
    store.retire_stop(lease, "op")
    assert not db.dispatch_remaining(*args, "probe")


def test_reopen_rearms_legacy_unknown_operations_and_preserves_prior_wakes(tmp_path, db, batch):
    from box_agent.cloud.database import Database

    store = DelegationStore(db)
    store.reserve(batch, "unresolved", "session.start", {"deviceId": "d1", "instruction": "test"})
    db.finish(batch, "completed", {})
    db.release(batch.lease)
    path = str(tmp_path / "assistant.db")
    with db.tx() as tx:
        tx.execute("UPDATE agent_operations SET checks=4,check_at=NULL")
        tx.execute("UPDATE agent_sessions SET ready=NULL")
    other = Database(path)
    try:
        with other.tx() as tx:
            due = tx.one("SELECT check_at FROM agent_operations")["check_at"]
            assert tx.now() < due <= tx.now() + 300
            assert tx.one("SELECT ready FROM agent_sessions")["ready"] == due
            tx.execute("UPDATE agent_sessions SET ready=0")
            tx.execute("UPDATE agent_operations SET check_at=NULL")
    finally:
        other.close()
    Database(path).close()
    with db.tx() as tx:
        assert tx.one("SELECT ready FROM agent_sessions")["ready"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["active", "takeover", "blocked"])
async def test_main_stop_settles_original_prompt_without_grants_or_new_work(db, scope, stage):
    send(db, scope, 1)
    batch = db.start(db.claim("old", 60), 8)
    rid = batch.run_id
    bind_child(db, batch)
    if stage == "blocked":
        for _ in range(3):
            db.record_failure(batch)
        db.release(batch.lease)
    send(db, scope, 2)
    cancel(db, scope, 3, "T1")
    if stage == "takeover":
        db.renew(batch.lease, -1)
    if stage != "active":
        batch = db.start(db.claim("replacement", 60), 8)
    api = FakeBackend(db, lambda op: pytest.fail(f"unexpected {op['method']}"))
    model = Model()
    runtime = host(db, model)
    try:
        assert batch.run_id == rid
        await AssistantApplication(api, runtime).process(batch)
        assert packets(db)[-1]["id"] == "web/1"
        assert packets(db)[-1]["result"]["stopReason"] == "cancelled"
        assert not model.requests
        assert not DelegationStore(db).child(batch.lease, "op")["stopped"]
        following = db.start(batch.lease, 8)
        assert following.events[0]["acp"]["turnId"] == "T2" and not db.controls(following)
    finally:
        runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.asyncio
async def test_main_stop_received_just_before_last_failure_remains_runnable(db, scope):
    send(db, scope, 1)
    failed = db.start(db.claim("old", 60), 8)
    for _ in range(2):
        assert not db.record_failure(failed)
    cancel(db, scope, 2, "T1")
    assert not db.record_failure(failed)
    db.release(failed.lease)
    recovered = db.start(db.claim("replacement", 60), 8)
    assert recovered.run_id == failed.run_id
    api = FakeBackend(db, lambda op: pytest.fail(f"unexpected {op['method']}"))
    runtime = host(db, Model())
    try:
        await AssistantApplication(api, runtime).process(recovered)
        assert packets(db)[-1]["result"]["stopReason"] == "cancelled"
        assert not db.controls(recovered)
    finally:
        runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.asyncio
async def test_takeover_honors_stop_after_streaming_without_replaying_logged_reply(db, scope):
    send(db, scope, 1)
    batch = db.start(db.claim("old", 60), 8)
    api = FakeBackend(db, lambda op: {})
    model = Model()
    runtime = host(db, model)
    try:
        assert (await runtime.run(SessionExecutor(api, batch)))[0] == "completed"
        before = packets(db)
        assert any(p.get("params", {}).get("update", {}).get("sessionUpdate") == "agent_message_chunk"
                   for p in before)
        db.renew(batch.lease, -1)
        cancel(db, scope, 2, "T1")
        recovered = db.start(db.claim("replacement", 60), 8)
        await AssistantApplication(api, runtime).process(recovered)
        # Session Log completion cannot prove that a partial stream was delivered in full.
        after = packets(db)
        assert after[:-1] == before
        assert after[-1]["id"] == "web/1" and after[-1]["result"]["stopReason"] == "cancelled"
        assert len(model.requests) == 1 and not db.controls(recovered)
    finally:
        runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["blocked", "snapshot", "tool"])
async def test_revocation_fences_memory_initialization_next_step_and_extraction(db, scope, stage):
    send(db, scope, 1)
    batch = db.start(db.claim("old", 60), 8)
    calls = []

    def respond(op):
        method = op["method"]
        calls.append(method)
        if method == "memory.snapshot":
            if stage == "snapshot":
                revoke(db, scope, 2)
            return {"enabled": True, "version": "2", "instructions": "private-note",
                    "needsInitialization": stage != "tool"}
        if method == "device.list":
            revoke(db, scope, 2)
            return directory()
        return {}

    if stage == "blocked":
        for _ in range(3):
            db.record_failure(batch)
        db.release(batch.lease)
        revoke(db, scope, 2)
        assert db.claim("premature", 60) is None
        assert db.resume(scope, batch.run_id)
        batch = db.start(db.claim("replacement", 60), 8)
    model = Model()
    if stage == "tool":
        model.responses = [discover(), "ok"]
    runtime = host(db, model)
    runtime.control_interval = 30
    api = FakeBackend(db, respond)
    try:
        await AssistantApplication(api, runtime).process(batch)
        if stage == "tool":
            assert "private-note" in str(model.requests[0][0]) and len(model.requests) == 2
        assert "private-note" not in str(model.requests[-1][0])
        assert [m for m in calls if m.startswith("memory.")] == ([] if stage == "blocked" else ["memory.snapshot"])
        assert batch.lease.key not in runtime.contexts._cache
    finally:
        runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.asyncio
async def test_memory_tool_rechecks_revocation_during_model_generation(db, scope):
    send(db, scope, 1)
    batch = db.start(db.claim("worker", 60), 8)
    calls = []

    class RevokingModel(Model):
        async def generate_stream(self, **kwargs):
            async for event in super().generate_stream(**kwargs):
                if event.tool_calls:
                    revoke(db, scope, 2)
                yield event

    model = RevokingModel()
    model.responses = [[ToolCall(id="lookup", type="function", function=FunctionCall(
        name="memory_search", arguments={"query": "project"}))], "ok"]
    api = FakeBackend(db, lambda op: calls.append(op["method"]) or {
        "enabled": True, "version": "1", "instructions": "private-note"})
    runtime = host(db, model)
    runtime.control_interval = 30
    try:
        await AssistantApplication(api, runtime).process(batch)
        assert len(model.requests) == 2
        assert "private-note" not in str(model.requests[-1][0])
        assert calls == ["context.get", "memory.snapshot"]
    finally:
        runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("granted,accepted", [(False, False), (True, True), (True, False)])
async def test_targeted_stop_after_main_reply_checks_origin_and_current_grant(db, scope, granted, accepted):
    send(db, scope, 1)
    send(db, scope, 2)
    initial = db.start(db.claim("old", 60), 8)
    child = bind_child(db, initial)
    db.finish(initial, "completed", {"text": "accepted"})
    db.release(initial.lease)
    cancel(db, scope, 3, "T2", operationId="op")
    cancel(db, scope, 4, "T1", operationId="unknown")
    assert db.claim("unrelated", 60) is None
    cancel(db, scope, 5, "T1", operationId="op")
    batch = db.start(db.claim("replacement", 60), 8)
    calls = []

    def respond(op):
        calls.append(op["method"])
        if op["method"] == "device.list":
            page = directory()
            page["devices"][1]["authorization"]["execute"] = granted
            return page
        assert op["method"] == "session.cancel"
        assert op["params"] == {"deviceId": "d1", "sessionId": "child", "turnId": "task"}
        return {"accepted": accepted, "sessionId": "child", "turnId": "task"}

    api = FakeBackend(db, respond)
    store = DelegationStore(db)
    try:
        await AssistantApplication(api, host(db, Model())).process(batch)
        assert calls == (["device.list", "session.cancel"] if granted else ["device.list"])
        saved = store.child(batch.lease, "op")
        assert not saved["stopped"]
        assert saved["status"] == ("cancellation_pending" if accepted else "accepted")
        assert not store.pending(batch.lease)
        wake = store.observe(batch, "session.completed", dict(child, operationId="op", seq=1))
        assert wake and store.child(batch.lease, "op")["status"] == "completed"
        assert store.sessions(batch.lease)[0]["unreported"]
    finally:
        await api.close()


@pytest.mark.asyncio
async def test_device_cancel_wait_cannot_block_main_stop_or_revocation(db, scope):
    send(db, scope, 1)
    batch = db.start(db.claim("worker", 60), 8)
    bind_child(db, batch)
    dispatching = asyncio.Event()
    gate = Gate()

    async def slow_cancel():
        dispatching.set()
        await gate.open.wait()
        return {"accepted": True}

    def respond(op):
        if op["method"] == "device.list":
            return directory()
        if op["method"] == "session.cancel":
            return slow_cancel()
        return {"enabled": True, "version": "1"}

    api = FakeBackend(db, respond)
    runtime = host(db, gate)
    runtime.control_interval = .01
    executor = SessionExecutor(api, batch)
    running = asyncio.create_task(runtime.run(executor))
    try:
        await asyncio.wait_for(gate.requested.wait(), 5)
        cancel(db, scope, 2, "T1", operationId="op")
        await asyncio.wait_for(dispatching.wait(), 5)
        revoke(db, scope, 3)
        cancel(db, scope, 4, "T1")
        assert (await asyncio.wait_for(running, 3))[0] == "cancelled"
        assert not executor.memory_allowed
        assert any(row["method"] == "session.cancel" for row in executor.store.pending(batch.lease))
    finally:
        gate.open.set()
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
        runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.asyncio
async def test_late_main_stop_does_not_reopen_a_submitted_device_answer(db, scope, service):
    worker, model = service
    start = await delegate(db, scope, worker, model)
    callback(db, scope, 4, start, 1, "waiting_input", inputRequest=choice())
    assert await worker.once()
    card, = questions(db)
    submit(db, scope, 5, card, selectedOptionId="pdf")
    run = asyncio.create_task(worker.once())
    try:
        command = await outbound(db, "_device/request", 2)
        assert command["params"]["operation"] == "input.respond"
    finally:
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)
    cancel(db, scope, 6, "T5")
    answer(db, scope, 7, command, {"applied": True})
    assert await worker.once()
    assert packets(db)[-1]["result"]["stopReason"] == "end_turn"
    submit(db, scope, 8, card, selectedOptionId="doc")
    assert "error" in packets(db)[-1]
    assert sum(p.get("params", {}).get("operation") == "input.respond" for p in packets(db)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("granted", [True, False])
async def test_cancel_before_late_binding_checks_grant_again_after_takeover(db, scope, granted):
    send(db, scope, 1)
    batch = db.start(db.claim("old", 60), 8)
    params = {"deviceId": "d1", "instruction": "work"}
    store = DelegationStore(db)
    store.reserve(batch, "op", "session.start", params)
    cancel(db, scope, 2, "T1", operationId="op")
    db.finish(batch, "completed", {"text": "checking"})
    control = db.start(batch.lease, 8)
    calls = []

    def respond(op):
        calls.append(op["method"])
        if op["method"] == "device.list":
            page = directory()
            page["devices"][1]["authorization"]["execute"] = granted
            return page
        return {"accepted": True}

    api = FakeBackend(db, respond)
    app = AssistantApplication(api, host(db, Model()))
    try:
        await app.process(control)
        assert not calls
        db.renew(batch.lease, -1)
        lease = db.claim("new", 60)
        api.receipts[lease.key, "op"] = dict(deviceId="d1", sessionId="child", turnId="task", status="accepted")
        await app.reconcile(lease, due_only=False)
        assert calls == (["device.list", "session.cancel"] if granted else ["device.list"])
        assert not store.child(lease, "op")["stopped"]
        assert store.child(lease, "op")["status"] == ("cancellation_pending" if granted else "accepted")
        assert not store.pending(lease)
    finally:
        await api.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [BackendError("outcome_unknown", uncertain=True),
                                     RequestError(-32008, "DEVICE_DELIVERY_UNKNOWN")])
async def test_directory_timeout_leaves_a_durable_stop_for_exactly_one_dispatch(db, scope, timeout):
    send(db, scope, 1)
    batch = db.start(db.claim("old", 60), 8)
    child = bind_child(db, batch)
    db.finish(batch, "completed", {"text": "accepted"})
    cancel(db, scope, 2, "T1", operationId="op")
    control = db.start(batch.lease, 8)
    calls = []

    def respond(op):
        calls.append(op["method"])
        if len(calls) == 1:
            raise timeout
        return directory() if op["method"] == "device.list" else {"accepted": True}

    api = FakeBackend(db, respond)
    app = AssistantApplication(api, host(db, Model()))
    store = DelegationStore(db)
    try:
        await app.process(control)
        assert store.cancellations(batch.lease) == ["op"]
        with db.tx() as tx:
            row = tx.one("SELECT check_at FROM agent_operations WHERE operation='op'")
            assert row["check_at"] is not None
            tx.execute("UPDATE agent_operations SET check_at=0 WHERE operation='op'")
        db.release(batch.lease)
        lease = db.claim("replacement", 60)
        await app.reconcile(lease, due_only=True)
        await app.reconcile(lease, due_only=False)
        assert calls == ["device.list", "device.list", "session.cancel"]
        assert not store.pending(lease)
        assert store.child(lease, "op")["status"] == "cancellation_pending"
        send(db, scope, 3)
        current = db.start(lease, 8)
        data = dict(child, operationId="op", status="cancelled", seq=1)
        assert not store.observe(current, "session.updated", data)
        assert store.child(lease, "op")["stopped"]
        assert not store.sessions(lease)[0]["unreported"]
    finally:
        await api.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,args", [("memory_search", {"query": "x"}), ("memory_read", {"path": "memory.md"})])
async def test_inflight_revoked_memory_never_reaches_model_or_log(db, scope, tool, args):
    send(db, scope, 1)
    batch = db.start(db.claim("worker", 60), 8)
    calls = []

    def respond(op):
        calls.append(op["method"])
        if op["method"] in ("memory.search", "memory.read"):
            revoke(db, scope, 2)
            return {"path": "memory.md", "content": "private-result", "read_id": "r", "revision": "v",
                    "results": [{"memory_type": "user_item", "excerpt": "private-result"}]}
        return {"enabled": True, "version": "1"}

    api, model = FakeBackend(db, respond), Model()
    runtime = host(db, model)
    runtime.control_interval = 30
    model.responses = [[ToolCall(id="lookup", type="function", function=FunctionCall(name=tool, arguments=args))], "ok"]
    try:
        await AssistantApplication(api, runtime).process(batch)
        assert calls == ["context.get", "memory.snapshot", tool.replace("_", ".")]
        assert len(model.requests) == 2 and "private-result" not in str(model.requests[-1][0])
        log = SessionStore(db, batch.lease).open()
        try:
            assert "private-result" not in str(log.events)
        finally:
            log.close()
    finally:
        runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.asyncio
async def test_stop_during_discovery_prevents_next_step_and_device_writes_without_memory(db, scope):
    send(db, scope, 1)
    batch = db.start(db.claim("worker", 60), 8)
    calls = []

    def respond(op):
        calls.append(op["method"])
        if op["method"] == "device.list":
            cancel(db, scope, 2, "T1")
            return directory()
        return {"enabled": False}

    api, model = FakeBackend(db, respond), Model()
    runtime = host(db, model)
    runtime.control_interval = 30
    model.responses = [discover(), "should never run"]
    try:
        await AssistantApplication(api, runtime).process(batch)
        assert calls == ["context.get", "memory.snapshot", "device.list"]
        assert len(model.requests) == 1
        assert packets(db)[-1]["result"]["stopReason"] == "cancelled"
        send(db, scope, 3)
        other = db.start(batch.lease, 8)
        cancel(db, scope, 4, "T3")
        ex = SessionExecutor(api, other)
        for method, fields in (("session.start", {"title": "Report"}), ("session.send", {"sessionId": "child"})):
            with pytest.raises(BackendError, match="run_cancelled"):
                await ex.call(method, dict(deviceId="d1", instruction="work", **fields))
        assert not ex.store.pending(batch.lease)
    finally:
        runtime.cache.evict(all_logs=True)
        await api.close()
