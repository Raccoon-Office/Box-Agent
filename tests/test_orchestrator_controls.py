"""Exercise controls with a real session, kernel, permission broker and nested loops."""
import asyncio
import pytest

from box_agent.cli_orchestrator import command
from box_agent.tools.base import ToolResult
from box_agent.tools.permissions import local_permission_request
from tests.test_orchestrator_session import Gate, make, current, action, reply_for, _reply


class ApprovalGate(Gate):
    def __init__(self):
        super().__init__()
        self.approved = set()

    def approve_permission_request(self, request):
        self.approved.add(request["command"])

    async def execute(self, path):
        if path not in self.approved:
            return ToolResult(success=False, permission_request=local_permission_request(
                {"scope": "safety", "requested_scope": "command", "command": path,
                 "reason": "synthetic permission check", "risk": "test only"}))
        self.approved.remove(path)
        self.calls.append(path)
        return ToolResult(success=True, content="approved")


async def until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(.01)


@pytest.mark.asyncio
async def test_out_of_order_approval_does_not_occupy_root(tmp_path):
    gate = ApprovalGate()
    async with asyncio.timeout(10), make(tmp_path, gate) as session:
        await session.submit("left", "a")
        await session.submit("right", "b")
        await until(lambda: len(session.approvals) == 2)
        ids = {a["command"]: key for key,a in session.approvals.items()}
        assert ids.keys() == {"left", "right"}
        assert "waiting_approval" in await command(session, "/status")
        assert (await session.submit("question")).text == "independent answer"
        assert gate.calls == []
        assert "sent" in await command(session, "/approve " + ids["right"])
        await until(lambda: gate.calls == ["right"])
        assert "sent" in await command(session, "/deny " + ids["left"])
        await session.wait_idle()
        assert not await session.respond(ids["left"], True)
        assert not session.approvals and gate.calls == ["right"]


@pytest.mark.asyncio
async def test_stop_revokes_unresolved_approval(tmp_path):
    gate = ApprovalGate()
    async with asyncio.timeout(10), make(tmp_path, gate) as session:
        await session.submit("left", "a")
        await until(lambda: session.approvals)
        token = next(iter(session.approvals))
        assert "Stopping" in await command(session, "/stop D1")
        assert not await session.respond(token, True)
        await session.wait_idle()
        assert gate.calls == []
        assert session.store.records["D1"].status == "cancelled"


@pytest.mark.asyncio
@pytest.mark.parametrize("bg", [True, False])
@pytest.mark.parametrize("interrupt", [True, False])
async def test_third_level_live_progress_and_control(tmp_path, bg, interrupt):
    gate = Gate()
    events = []
    observed = {}
    def worker(step, messages, tools):
        who = current(messages).content
        observed[who] = {tool.name for tool in tools}
        if who == "branch":
            if not any(m.role == "tool" for m in messages):
                return action("dispatch_worker", task="leaf", run_in_background=bg)
            return _reply("leaf returned" if "verified leaf" in str(messages) else "waiting")
        if who == "leaf":
            if messages[-1].role == "tool":
                return _reply("verified leaf")
            return action("read_file", path="slow")
        return _reply("other branch")
    async with asyncio.timeout(10), make(tmp_path, gate, child=worker,
                on_state=lambda k, d: events.append((k, d))) as session:
        await session.submit("branch", "one")
        await until(lambda: gate.started.is_set() or not session.branches)
        assert gate.started.is_set(), (events, session.store.records, observed)
        assert any(d.get("activity")=="Executing read_file" and d["dispatch_id"]=="D2"
                   for k,d in events)
        status = await command(session, "/status")
        assert "D1 → [D2" in status and "elapsed" in status and "idle" in status
        assert "dispatch_worker" in observed["branch"]
        assert "dispatch_worker" not in observed["leaf"]
        assert (await session.submit("question")).text == "independent answer"
        await session.submit("another", "two")
        assert "other branch" in (await reply_for(session, "two")).text
        if interrupt:
            session.stop("D1")
        else:
            gate.release.set()
        await session.wait_idle()
        rows = session.store.records
        assert rows["D3"].status == "completed"
        if interrupt:
            assert rows["D1"].status == rows["D2"].status == "cancelled"
        else:
            assert "leaf returned" in rows["D1"].text
            assert rows["D2"].status == "completed"



@pytest.mark.asyncio
async def test_stop_during_stalled_model_generation(tmp_path):
    started=asyncio.Event()
    release=asyncio.Event()
    async def stalled(step,messages,tools):
        started.set()
        await release.wait()
        return _reply("too late")
    async with make(tmp_path,Gate(),child=stalled) as session:
        try:
            await session.submit("stalled")
            await until(started.is_set)
            assert session.stop("D1")
            await asyncio.wait_for(session.wait_idle(), 1)
            assert session.store.records["D1"].status=="cancelled"
        finally:
            release.set()


@pytest.mark.asyncio
async def test_observer_survives_failed_terminal_write(tmp_path,monkeypatch):
    gate=Gate()
    async with make(tmp_path,gate) as session:
        original=session.store.save
        async def fail_once(row):
            if row.dispatch_id=="D1" and row.ended:
                raise OSError("disk full")
            await original(row)
        monkeypatch.setattr(session.store,"save",fail_once)
        await session.submit("fast", "first")
        await asyncio.wait_for(session.wait_idle(),2)
        assert "memory only" in session.store.records["D1"].activity
        await session.submit("fast", "second")
        await asyncio.wait_for(session.wait_idle(),2)
        assert session.store.records["D2"].delivered



@pytest.mark.asyncio
async def test_temporary_directory_decision_belongs_only_to_one_dispatch(tmp_path):
    from box_agent.tools.file.read_tool import ReadTool
    from box_agent.tools.permissions import CapabilityPolicy, GrantStore, PermissionEngine

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    external = tmp_path / "outside"
    external.mkdir()
    target = external / "orders.txt"
    target.write_text("ORDER-4412")
    grants = GrantStore()
    policy = CapabilityPolicy(filesystem_scope="session_workspace",
                              session_workspace_root=str(workspace))
    engine = PermissionEngine(policy, workspace, grant_store=grants)
    engine._home_dir = tmp_path.resolve()
    tool = ReadTool(workspace_dir=workspace, permission_engine=engine, allow_full_access=False)
    hold = asyncio.Event()
    approved = asyncio.Event()

    async def worker(step, messages, tools):
        if messages[-1].role != "tool":
            return action("read_file", path=str(target))
        if current(messages).content == "right" and "ORDER-4412" in str(messages[-1].content):
            approved.set()
            await hold.wait()
        return _reply(str(messages[-1].content))

    async with make(workspace, tool, grant_store=grants, child=worker) as session:
        try:
            await session.submit("left")
            await session.submit("right")
            await until(lambda: len(session.approvals) == 2)
            ids = {v["dispatch_id"]: k for k, v in session.approvals.items()}
            assert await session.respond(ids["D2"], True)
            await until(approved.is_set)
            assert not grants.has_filesystem_dir_grant(target)
            assert await session.respond(ids["D1"], False)
            await until(lambda: "D1" not in session.branches)
            assert not grants.prompt_path_denied(target)
            await session.submit("third")
            await until(lambda: session.approvals)
            token, request = next(iter(session.approvals.items()))
            assert request["dispatch_id"] == "D3"
            assert await session.respond(token, False)
        finally:
            hold.set()
        await session.wait_idle()
        assert "ORDER-4412" in session.store.records["D2"].text
        assert "ORDER-4412" not in session.store.records["D1"].text


@pytest.mark.asyncio
async def test_notification_cannot_reset_delegated_quota(tmp_path):
    from tests.test_orchestrator_session import main_model

    def root(step, messages, tools):
        message = current(messages)
        if message.source == "runtime" and '"dispatch_id": "D1"' in message.content:
            last = next(m for m in reversed(messages) if m is message or m.source != "runtime")
            if last.role == "tool":
                return _reply(str(last.content))
            return action("dispatch_worker", task="repeat")
        return main_model(step, messages, tools)

    gate = Gate()
    async with make(tmp_path, gate, budget=1, root=root) as session:
        await session.submit("first", "one")
        await asyncio.wait_for(session.wait_idle(), 3)
        assert "quota exhausted" in (await reply_for(session, "one")).text
        await session.submit("second", "two")
        await asyncio.wait_for(session.wait_idle(), 3)
        assert gate.calls == ["first", "second"]


@pytest.mark.asyncio
async def test_unconfirmed_cleanup_blocks_resume_without_blocking_sibling(tmp_path):
    gate = Gate()
    async with make(tmp_path, gate) as session:
        await session.submit("slow")
        await gate.started.wait()
        control = session.branches["D1"].scope.control
        pending = asyncio.Event()
        control.retain_cleanup_task(asyncio.create_task(pending.wait()))
        try:
            session.stop("D1")
            await session.submit("fast", "other")
            assert "finished fast" in (await reply_for(session, "other")).text
            assert "D1" in session.branches
            control.mark_cleanup_failed()
        finally:
            pending.set()
        await asyncio.wait_for(session.wait_idle(), 3)
        assert session.store.records["D1"].status == "unknown"
        assert "OUTCOME_UNKNOWN" in (await session.submit("continue")).text
