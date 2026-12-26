"""The schemas given to a provider and actual host-side validation."""
import json

import pytest

from box_agent.agent_profiles import PROMPTS, Role
from box_agent.orchestration_run import Conversation
from box_agent.tools.delegation_store import Dispatch
from box_agent.tools.delegations import delegation_tools
from tests.test_orchestrator_session import Gate, make


def test_dispatch_before_execution_ledger(tmp_path):
    from dataclasses import asdict
    from box_agent.session_log import SessionLog
    from box_agent.tools.delegation_store import DelegationStore

    log = SessionLog.create(tmp_path, session_id="legacy", cwd=tmp_path)
    try:
        data = asdict(record(1))
        del data["execution"]
        log.append("orchestration/dispatch", data)
        log.flush()
        row = DelegationStore(log).records["D1"]
        detail = row.detail()
        assert detail["execution"] is row.execution is None and detail["artifacts"] == []
        assert "note" not in detail
        assert "null execution" in PROMPTS[Role.ORCHESTRATOR]
    finally:
        log.close()


def test_zero_call_note_only_for_completed_dispatches():
    row = record(1)
    assert row.detail()["note"] == "No business tool was executed in this dispatch."
    row.status = "failed"
    assert "note" not in row.detail()
    row.status, row.ended = "running", None
    assert "note" not in row.detail()
    row.status = "completed"
    assert "note" not in row.detail()
    row.ended = 101
    row.record_result("read_file", executed=True, success=True)
    assert "note" not in row.detail()


def test_business_ledger_excludes_coordination_and_detail_is_an_independent_snapshot():
    from box_agent.tools.delegations import DELEGATION_TOOL_NAMES

    row = record(1)
    for name in DELEGATION_TOOL_NAMES:
        row.record_result(name, executed=True, success=True)
    assert row.execution == dict(total_calls=0, ok_calls=0, failed_calls=0, rejected_calls=0, tools=[])
    child = record(2)
    child.record_result("read_file", executed=True, success=False)
    row.include_subtask(child)
    snapshot = row.detail()["execution"]
    snapshot["tools"][0]["failed"] = 5
    snapshot["subtasks"][0]["status"] = "unknown"
    assert row.execution["tools"][0]["failed"] == 1
    assert row.execution["subtasks"][0]["status"] == "completed"


def record(i, *, owner="root", worker=None):
    return Dispatch(worker or f"W{i}", f"D{i}", owner, "", "a", str(i), "fast", "fast", f"log{i}",
                    "", "", started=True, status="completed", ended=100+i)


@pytest.mark.asyncio
async def test_parameter_schema_and_host_normalization(tmp_path):
    session = make(tmp_path, Gate())
    for role in Role:
        scope = Conversation(session, role, "a")
        tools = delegation_tools(scope)
        if role == Role.SPECIALIST:
            assert not tools
            continue
        assert len(tools) == 5
        for tool in tools.values():
            props = tool.parameters["properties"]
            assert all(p["description"] and "type" in p and "anyOf" not in p for p in props.values())
            for key in tool.optional:
                assert key not in tool.normalize_arguments({key: None})
        dispatch = tools["dispatch_worker"]
        assert dispatch.normalize_arguments({"model_alias":"  ", "title":None}) == {}
        assert bool(dispatch.prepare_arguments({"task":"x", "run_in_background":False})[1]) == (role == Role.ORCHESTRATOR)
        assert dispatch.prepare_arguments({"task":"  "})[1]
        assert tools["stop_worker"].prepare_arguments({"worker_id":"W1"})[1]
        assert tools["get_worker_result"].prepare_arguments({"dispatch_id":"D1", "page":0})[1]
        assert tools["list_workers"].prepare_arguments({"cursor":" "})[1]
        assert tools["resume_worker"].prepare_arguments({"task":"go", "worker_id":"W1"})[1] is None


@pytest.mark.asyncio
async def test_sixth_member_and_history_seen_latest(tmp_path):
    async with make(tmp_path, Gate()) as session:
        store = session.store
        for i in range(1,14):
            row = record(i)
            store.records[row.dispatch_id] = row
        scope = Conversation(session, Role.ORCHESTRATOR, "next")
        tools = delegation_tools(scope)
        assert len(json.loads(store.recent("root", scope.seen))) == 5
        assert "W8" not in scope.seen
        stale = await tools["resume_worker"].execute(worker_id="W8",task="new")
        assert stale.raw_output["error"] == "STALE"
        listed = await tools["list_workers"].execute(worker_id="W8")
        assert listed.raw_output["items"][0]["dispatch_id"] == "D8"
        assert scope.seen["W8"] == "D8"
        resumed = await tools["resume_worker"].execute(worker_id="W8",task="new",title=None)
        assert resumed.success and resumed.raw_output["worker_id"] == "W8"
        assert (await tools["stop_worker"].execute(dispatch_id="D8")).raw_output["status"] == "completed"
        await session.wait_idle()
        assert store.records["D14"].status=="completed"
        await tools["get_worker_result"].execute(dispatch_id="D8")
        assert (await tools["resume_worker"].execute(worker_id="W8",task="x")).raw_output["error"]=="STALE"
        first=store.listing("root",scope.seen)
        second=store.listing("root",scope.seen,cursor=first["next_cursor"])
        assert len(second["items"])==5
        assert store.listing("root",scope.seen,worker_id="W8",cursor=first["next_cursor"])["error"]=="STALE"


@pytest.mark.asyncio
async def test_invoking_on_older_member_and_wrong_owner(tmp_path):
    async with make(tmp_path, Gate()) as session:
        scope = Conversation(session, Role.ORCHESTRATOR, "x")
        tools = delegation_tools(scope)
        row = record(1)
        row.text = "中"*2000+"😀"
        other = record(2, owner="W1")
        session.store.records = {"D1":row, "D2":other}
        assert (await tools["get_worker_result"].execute(dispatch_id="D1",page=2)).raw_output["text"]=="😀"
        assert (await tools["get_worker_result"].execute(dispatch_id="D1",page=3)).raw_output["error"]=="INVALID_ARGUMENTS"
        assert (await tools["stop_worker"].execute(dispatch_id="D2")).raw_output["error"]=="NOT_VISIBLE"
        unstarted = record(3,worker="W1")
        unstarted.started=False
        unstarted.status="cancelled"
        session.store.records["D3"]=unstarted
        assert session.store.members("root")["W1"] is row
        assert len(session.store.listing("root",scope.seen,worker_id="W1")["items"])==2


@pytest.mark.asyncio
async def test_call_id_replay_capacity_and_poll_guard(tmp_path):
    from box_agent.tools.base import ToolInvocationContext
    gate=Gate()
    async with make(tmp_path,gate,capacity=1) as session:
        scope = Conversation(session, Role.ORCHESTRATOR, "x")
        tools=delegation_tools(scope)
        context=ToolInvocationContext(parent_tool_call_id="call_1")
        async def send(task):
            return await tools["dispatch_worker"].invoke({"task":task},context=context)
        original=await send("slow")
        assert (await send("slow")).raw_output["dispatch_id"]==original.raw_output["dispatch_id"]
        assert (await send("other")).raw_output["error"]=="INVALID_ARGUMENTS"
        await gate.started.wait()
        assert (await tools["dispatch_worker"].execute(task="fast")).raw_output["error"]=="BUSY"
        for _ in range(2):
            detail=await tools["get_worker_result"].execute(dispatch_id="D1")
        assert "Unchanged" in detail.raw_output["activity"]
        gate.release.set()
        await session.wait_idle()
        assert gate.calls==["slow"]

