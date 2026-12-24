import pytest

from box_agent.cloud.backend import BackendError
from box_agent.cloud.database import SessionStore
from box_agent.cloud.delegation import SessionExecutor
from box_agent.cloud.profile import assistant_tools
from box_agent.schema import FunctionCall, ToolCall
from tests.cloud.fake_backend import FakeBackend
from tests.cloud.test_runtime import Model, host


@pytest.mark.asyncio
async def test_runtime_only_projects_facts_memory_and_execution_task_references(db, batch):
    parent = batch.lease.scope.session_id
    extra = {"history": ["display-only"], "messages": [{"content": "display-only"}]}
    child = {"deviceId": "d1", "deviceName": "office", "sessionId": "child", "title": "tax report"}
    replies = {
        "context.get": dict(extra, timezone="Asia/Shanghai", sessions=[{"summary": "display-only"}],
                            approvals=[dict(extra, requestId="a", options=[dict(extra, name="allow")])],
                            schedules=[dict(extra, scheduleId="s", name="daily")]),
        "memory.snapshot": dict(extra, enabled=True, instructions="English", version="v1", index=[
            dict(extra, title="finance"), {"source": "history", "title": "display-only"}]),
        "memory.search": dict(extra, results=[
            dict(extra, memory_type="user_item", excerpt="authorized note"),
            {"resource_type": "qa_chunk", "snippet": "display-only"},
            {"session_id": "other", "memory_type": "automatic", "snippet": "display-only"}]),
        "session.search": dict(extra, sessions=[
            dict(extra, **child), dict(child, sessionId=parent, title="display-only"),
            dict(child, sessionId="other", source="history", title="display-only")]),
    }
    api = FakeBackend(db, lambda op: replies.get(op["method"], {}))
    model = Model()
    runtime = host(db, model)
    executor = SessionExecutor(api, batch)
    model.responses = [[ToolCall(id=name, type="function", function=FunctionCall(
        name=name, arguments={"query": "tax"}))] for name in ("memory_search", "session_search")] + ["ok"]
    try:
        context = await runtime.contexts.build(executor)
        assert context.memory["index"] == [{"title": "finance"}]
        assert context.facts["approvals"] == [{"requestId": "a", "options": [{"name": "allow"}]}]
        assert context.facts["schedules"] == [{"scheduleId": "s", "name": "daily"}]
        assert (await runtime.run(executor, context))[0] == "completed"
        requests = str([msg.content for messages, _ in model.requests for msg in messages])
        assert all(s in requests for s in ("tax report", "authorized note", "English", "Asia/Shanghai"))
        assert "display-only" not in requests
        events = str(SessionStore(db, batch.lease).open().events)
        assert "tax report" in events and "display-only" not in events
    finally:
        runtime.cache.evict(all_logs=True)
        await api.close()


@pytest.mark.asyncio
async def test_original_search_is_unavailable_even_after_general_search(db, batch):
    calls = []
    reply = {"items": [
        {"memory_type": "automatic", "resource_type": "memory_fact", "snippet": "note"},
        {"memory_type": "automatic", "type": "date_session_title", "snippet": "summary"},
        {"memory_type": "user_item", "excerpt": "manual"},
        {"memory_type": "qa", "snippet": "display-only"},
        {"memory_type": "automatic", "resource_type": "qa_chunk", "snippet": "display-only"},
        {"snippet": "display-only"}, "display-only",
    ]}
    api = FakeBackend(db, lambda op: calls.append(op) or reply)
    executor = SessionExecutor(api, batch)
    tool = next(t for t in assistant_tools(executor) if t.name == "memory_search")
    try:
        assert tool.parameters["properties"]["mode"]["enum"] == ["general"]
        assert (await tool.invoke({"query": "q"})).raw_output == {
            "results": [{"snippet": "note"}, {"snippet": "summary"}, {"excerpt": "manual"}]}
        await tool.invoke({"query": "q", "mode": "original"})
        for extra in ({"mode": "original"}, {"include_qa": True}):
            with pytest.raises(BackendError, match="original_history_unavailable"):
                await executor.call("memory.search", {"query": "q", **extra})
        with pytest.raises(BackendError, match="invalid_memory_path"):
            await executor.call("memory.read", {"path": "memory://qa/raw"})
        assert [op["params"] for op in calls] == [{"query": "q", "limit": 6, "include_qa": False}]
        reply["mode"] = "general"  # Legacy hybrid results still include QA.
        with pytest.raises(BackendError, match="original_history_unavailable"):
            await executor.call("memory.search", {"query": "q"})
        assert len(calls) == 2
    finally:
        await api.close()


@pytest.mark.asyncio
async def test_unknown_memory_action_cannot_reserve_a_write(db, batch):
    api = FakeBackend(db, lambda op: pytest.fail(f"unexpected RPC {op['method']}"))
    try:
        with pytest.raises(BackendError, match="unsupported_operation"):
            await SessionExecutor(api, batch).call("memory.import", {})
        with db.tx() as tx:
            assert not tx.one("SELECT 1 FROM agent_operations")
    finally:
        await api.close()


@pytest.mark.asyncio
async def test_memory_write_keeps_only_receipts_including_recovery(db, batch):
    receipt = {"accepted": True, "history": ["display-only"], "candidates": ["display-only"]}
    api = FakeBackend(db, lambda op: ({"state": "recorded", "result": receipt}
                                     if op["method"] == "operation.get" else receipt))
    executor = SessionExecutor(api, batch)
    try:
        params = {"path": "memory.md", "content": "Chinese"}
        saved = await executor.call("memory.write", params)
        assert saved == {"accepted": True, "operationId": saved["operationId"]}
        executor.store.reserve(batch, "op", "memory.write", params)
        recovered = await executor.reconcile("op", "memory.write", params)
        assert recovered == {"accepted": True}
        with db.tx() as tx:
            receipts = [r["result"] for r in tx.execute("SELECT result FROM agent_operations")]
        assert len(receipts) == 2 and "display-only" not in str(receipts)
    finally:
        await api.close()


@pytest.mark.asyncio
async def test_parent_cannot_be_a_device_target_including_grouped_wait(db, batch):
    parent = {"deviceId": "d1", "sessionId": batch.lease.scope.session_id, "turnId": "t1"}
    api = FakeBackend(db, lambda op: pytest.fail(f"unexpected RPC {op['method']}"))
    executor = SessionExecutor(api, batch)
    try:
        for method in ("session.read", "session.get_turn", "session.send", "session.cancel"):
            with pytest.raises(BackendError, match="wrong_session"):
                await executor.call(method, parent)
        with pytest.raises(BackendError, match="wrong_session"):
            await executor.call("session.wait", {"targets": [dict(parent, sessionId="child"), parent]})
        for method in ("context.get", "memory.snapshot", "session.search"):
            with pytest.raises(BackendError, match="invalid_index_request"):
                await executor.call(method, {"includeHistory": True})
    finally:
        await api.close()


@pytest.mark.asyncio
async def test_device_session_routes_reject_history_sources_and_keep_child_results(db, batch):
    child = {"sessionId": "child", "deviceId": "d1", "turnId": "t1"}
    reply = dict(child, source="history", history=["display-only"],
                 messages=[{"role": "user", "content": "device task"}], sessions=[child])
    api = FakeBackend(db, lambda op: reply)
    executor = SessionExecutor(api, batch)
    try:
        for method in ("session.list", "session.read", "session.get_turn"):
            with pytest.raises(BackendError):
                await executor.call(method, child)
        with pytest.raises(BackendError, match="invalid_session_index"):
            await executor.call("session.search", {"query": "task"})
        reply["source"] = "device"
        reply["messages"].append({"sessionId": batch.lease.scope.session_id, "content": "display-only"})
        page = await executor.call("session.read", child)
        assert page["messages"] == [reply["messages"][0]] and "history" not in page
        turn = await executor.call("session.get_turn", child)
        assert turn["turnId"] == "t1" and "display-only" not in str(turn)
        assert (await executor.call("session.list", {}))["sessions"] == [child]
        reply["error"] = "display-only"
        with pytest.raises(BackendError, match="invalid_session_index"):
            await executor.call("session.search", {"query": "task"})
    finally:
        await api.close()


@pytest.mark.asyncio
async def test_parent_session_cannot_be_bound_by_a_start_receipt(db, batch):
    receipt = {"deviceId": "d1", "sessionId": batch.lease.scope.session_id, "turnId": "t", "status": "accepted"}
    api = FakeBackend(db, lambda op: receipt)
    executor = SessionExecutor(api, batch)
    try:
        with pytest.raises(BackendError, match="unconfirmed_delegation"):
            await executor.call("session.start", {"deviceId": "d1", "title": "report", "instruction": "draft"})
        assert not executor.store.sessions(batch.lease)
    finally:
        await api.close()
