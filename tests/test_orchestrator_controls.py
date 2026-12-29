"""Exercise controls with a real session, kernel, permission broker and nested loops."""
import asyncio
import pytest

from box_agent.cli_orchestrator import command
from box_agent.session_log import SessionLog
from box_agent.tools.base import ToolResult
from box_agent.tools.permissions import local_permission_request
from tests.test_orchestrator_session import Gate, make, current, action, call, reply_for, _reply


@pytest.mark.parametrize("yaml,overrides,expected,explicit", [
    ("", {}, (None, None), (False, False)),
    ("parallel_tool_timeout_seconds: null\n", {}, (None, None), (False, False)),
    ("tool_limits:\n  general:\n    max_delegated_tool_calls: null\n", {}, (None, None), (False, False)),
    ("parallel_tool_timeout_seconds: 1800\ntool_limits:\n  general:\n    max_delegated_tool_calls: 512\n",
     {}, (512, 1800), (True, True)),
    ("agent:\n  parallel_tool_timeout_seconds: 2.5\n", {}, (None, 2.5), (False, True)),
    ("tool_limits:\n  general:\n    max_delegated_tool_calls: 7\n", {}, (7, None), (True, False)),
    ("parallel_tool_timeout_seconds: 0\n", {}, (None, None), (False, True)),
    ("parallel_tool_timeout_seconds: 9\ntool_limits:\n  general:\n    max_delegated_tool_calls: 7\n",
     {"budget": 1, "batch_timeout": 0.5}, (1, 0.5), (True, True)),
    ("parallel_tool_timeout_seconds: 9\n", {"batch_timeout": -1}, (None, None), (False, True)),
])
async def test_orchestrator_inherits_only_explicit_yaml_limits(tmp_path, yaml, overrides, expected, explicit):
    from box_agent.agent_session import AgentSession
    from box_agent.config import Config
    from tests.test_cli_config import _write_config

    path = tmp_path / "config.yaml"
    _write_config(path)
    with path.open("a") as stream:
        stream.write(yaml)
    config = Config.from_yaml(path)
    assert ("max_delegated_tool_calls" in config.tool_limits.general.model_fields_set,
            "parallel_tool_timeout_seconds" in config.agent.model_fields_set) == explicit
    pool = make(tmp_path, Gate()).models
    host = AgentSession.create(config=config, tools=[], llm_client=pool.clients["primary"],
                               system_prompt="test", workspace_dir=tmp_path, utility=True,
                               skill_loader=object(), env_context=object(), skill_runtime_context=object())
    try:
        session = host.open_orchestrator(pool, **overrides)
        assert (session.budget, session.batch_timeout) == expected
        assert session.config is config and session.skill_loader is host.skill_loader
        assert session.skill_runtime_context is host.skill_runtime_context and session.env_context is host.env_context
    finally:
        await host.aclose()


@pytest.mark.parametrize("key,invalid", [
    *(("budget", value) for value in (True, False, 0, -1, 1.0, 1.5, float("nan"), "1")),
    *(("batch_timeout", value) for value in (True, False, float("nan"), float("inf"), -float("inf"), "1")),
])
def test_invalid_orchestrator_limits_rejected_by_both_sdk_paths(tmp_path, key, invalid):
    from box_agent.config import Config
    from box_agent.orchestration_session import orchestration_limits

    options = {key: invalid}
    with pytest.raises(ValueError, match=key):
        orchestration_limits(Config(llm={}, agent={}, tools={}), **options)
    with pytest.raises(ValueError, match=key):
        make(tmp_path, Gate(), **options)


@pytest.mark.parametrize("yaml", [
    *(f"parallel_tool_timeout_seconds: {value}" for value in ("true", "false", ".nan", ".inf", "-.inf", '"2"')),
    *(f"tool_limits:\n  general:\n    max_delegated_tool_calls: {value}"
      for value in ("true", "0", "-1", "1.0", ".nan", ".inf", '"2"')),
])
def test_invalid_orchestrator_yaml_limits_are_not_coerced(tmp_path, yaml):
    from box_agent.config import Config
    from box_agent.orchestration_session import orchestration_limits
    from tests.test_cli_config import _write_config

    path = tmp_path / "config.yaml"
    _write_config(path)
    with path.open("a") as stream:
        stream.write(yaml + "\n")
    with pytest.raises(ValueError, match="parallel_tool_timeout_seconds|max_delegated_tool_calls|budget|batch_timeout"):
        orchestration_limits(Config.from_yaml(path))


@pytest.mark.parametrize("timeout", [None, 0, -1, 0.05])
async def test_orchestrator_batch_limits_reach_all_runs(tmp_path, monkeypatch, timeout):
    from box_agent import orchestration_run

    loop = orchestration_run.run_agent_loop
    limits = []

    def capture(**options):
        limits.append((options["max_delegated_tool_calls"], options["parallel_tool_timeout_seconds"]))
        return loop(**options)

    def worker(step, messages, tools):
        if current(messages).content == "parent" and not any(m.role == "tool" for m in messages):
            return action("dispatch_worker", task="leaf")
        return _reply("done")

    monkeypatch.setattr(orchestration_run, "run_agent_loop", capture)
    options = {} if timeout is None else {"batch_timeout": timeout}
    async with make(tmp_path, Gate(), child=worker, **options) as session:
        await session.submit("parent")
        await asyncio.wait_for(session.wait_idle(), 4)
        assert limits == [(None, 0.05 if timeout == 0.05 else None)] * 4


async def test_explicit_batch_timeout_keeps_worker_and_completed_result(tmp_path):
    class ParallelRead(Gate):
        parallel_safe = True

    def worker(step, messages, tools):
        if step == 1:
            return _reply("", [call("read_file", tag=path, path=path) for path in ("slow", "fast")])
        return _reply(" ".join(str(m.content) for m in messages if m.role == "tool"))

    async with make(tmp_path, ParallelRead(), child=worker, batch_timeout=0.2) as session:
        await session.submit("work", "a")
        result = await reply_for(session, "a")
        assert "PRIVATE-fast" in result.text and "timed out" in result.text
        assert session.store.records["D1"].status == "completed"


async def test_delegated_log_cannot_start_another_orchestrator(tmp_path):
    from box_agent.agent_session import AgentSession
    from box_agent.config import Config

    log = SessionLog.create(tmp_path, session_id="nested", cwd=tmp_path, delegation_depth=1)
    pool = make(tmp_path, Gate()).models
    host = AgentSession.create(config=Config(llm={}, agent={}, tools={}), tools=[],
                               llm_client=pool.clients["primary"], system_prompt="test",
                               workspace_dir=tmp_path, session_log=log, utility=True)
    try:
        with pytest.raises(RuntimeError, match="delegated session"):
            host.open_orchestrator(pool)
        assert host.orchestration is None
    finally:
        await host.aclose()
        log.close()


@pytest.mark.parametrize("prebound", [False, True])
async def test_session_hooks_cover_root_worker_and_specialist_with_distinct_runs(tmp_path, monkeypatch, prebound):
    from box_agent.agent_session import AgentSession
    from box_agent.config import Config
    from box_agent.kernel.hook_types import BeforeToolDecision, ResultTextDecision
    from box_agent.plugins.hooks import HookSpec
    from box_agent.session_context import HostBindings, SessionOptions
    from tests.test_hook_plugins import plugin
    from tests.test_managed_kernel_services import managed_services

    gate = Gate()
    seen, legacy, disposed = [], [], []

    class Legacy:
        async def on_tool_start(self, *, tool_name, **kwargs):
            legacy.append(tool_name)

    async def before(ctx):
        seen.append((ctx.session_id, ctx.run_id, ctx.payload["tool_name"]))
        if ctx.payload["arguments"].get("path") == "blocked":
            return BeforeToolDecision.deny("forbidden", "READ_DENIED")
        return BeforeToolDecision.allow()

    async def after(ctx):
        if ctx.payload["tool_name"] == "read_file":
            return ResultTextDecision.replace("redacted")
        return ResultTextDecision.keep()

    def worker(step, messages, tools):
        results = [m for m in messages if m.role == "tool"]
        if not results:
            return action("read_file", path="blocked")
        if len(results) == 1:
            return action("read_file", path="allowed")
        if len(results) == 2 and current(messages).content == "parent":
            return action("dispatch_worker", task="leaf")
        return _reply(" ".join(str(m.content) for m in results))

    descriptor = plugin([
        HookSpec("block", ("tool.before_execution",), "before_tool", before),
        HookSpec("hide", ("tool.after_execution",), "result_text", after),
    ], disposer=disposed.append)
    pool = make(tmp_path, gate, child=worker).models
    host = await AgentSession.open(
        config=Config(llm={}, agent={}, tools={}),
        options=SessionOptions(workspace_dir=tmp_path, utility=True),
        host=HostBindings(llm_client=pool.clients["primary"], tools=[gate], system_prompt="test",
                          hooks=None if prebound else [Legacy()]), plugins=(descriptor,),
    )
    try:
        if prebound:
            services = managed_services(llm=host.agent.llm, tools=host.agent.tools, hooks=[Legacy()])
            options = host.build_run_options(kernel_services=services)
            monkeypatch.setattr(host, "build_run_options", lambda: options)
        async with host.open_orchestrator(pool) as session:
            await session.submit("parent")
            await asyncio.wait_for(session.wait_idle(), 4)
            assert gate.calls == ["allowed", "allowed"]
            assert {owner for owner, _, _ in seen} == {"root", "W1", "W2"}
            assert len({run for _, run, _ in seen}) == 3
            assert legacy == [name for _, _, name in seen]
            assert len(disposed) == 4  # root ack, worker, specialist, root notification
            for row in session.store.records.values():
                assert "READ_DENIED" in row.text and "redacted" in row.text
                assert "PRIVATE-" not in row.text
                n = 1 if row.parent_id else 2
                assert row.execution["rejected_calls"] == row.execution["ok_calls"] == n
                assert row.execution["tools"] == [dict(name="read_file", ok=n, rejected=n, failed=0)]
    finally:
        await host.aclose()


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
        assert session.store.records["D1"].execution == dict(
            total_calls=0, ok_calls=0, failed_calls=0, rejected_calls=1,
            tools=[dict(name="read_file", ok=0, failed=0, rejected=1)],
        )
        assert session.store.records["D2"].execution["ok_calls"] == 1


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
    waiting = asyncio.Event()

    def worker(step, messages, tools):
        who = current(messages).content
        observed[who] = {tool.name for tool in tools}
        if who == "branch":
            if not any(m.role == "tool" for m in messages):
                return action("dispatch_worker", task="leaf", run_in_background=bg)
            if "verified leaf" in str(messages):
                return _reply("leaf returned")
            waiting.set()
            return _reply("waiting")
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
        if bg:
            await until(waiting.is_set)
            assert session.store.records["D1"].status == "running"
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
            assert rows["D1"].status == rows["D2"].status == "completed"
            assert "leaf returned" in rows["D1"].text
            assert "leaf returned" in (await reply_for(session, "one")).text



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
async def test_observer_survives_failed_terminal_write(tmp_path, monkeypatch):
    log = SessionLog.create(tmp_path, session_id="save", cwd=tmp_path)
    try:
        async with make(tmp_path, Gate(), log=log) as session:
            original = session.store.save

            async def fail_once(row):
                if row.dispatch_id == "D1" and row.ended:
                    raise OSError("disk full")
                await original(row)

            monkeypatch.setattr(session.store, "save", fail_once)
            await session.submit("fast", "first")
            await asyncio.wait_for(session.wait_idle(), 2)
            assert "memory only" in session.store.records["D1"].activity
            assert not session.store.records["D1"].delivered
            await session.submit("fast", "second")
            await asyncio.wait_for(session.wait_idle(), 2)
            assert session.store.records["D2"].delivered
            assert [e["data"]["dispatches"] for e in log.events_of_type("orchestration/delivered")] == [["D2"]]
        log.close()
        log = SessionLog.open(tmp_path, session_id="save", cwd=tmp_path)
        async with make(tmp_path, Gate(), log=log) as recovered:
            assert (await reply_for(recovered, "first")).dispatches == ("D1",)
            assert recovered.store.records["D1"].status == "unknown"
    finally:
        log.close()


async def test_concurrent_workers_own_and_close_distinct_browser_sessions(tmp_path, monkeypatch):
    from box_agent.tools import browser_runtime_scope as browser, mcp_loader
    from box_agent.tools.playwright_session_pool import PlaywrightSessionPool
    from tests.test_playwright_session_pool import FakeFactory

    pool = PlaywrightSessionPool(FakeFactory(), idle_timeout=0)
    monkeypatch.setattr(mcp_loader, "get_playwright_session_pool", lambda: pool)
    keys, clients = {}, {}

    class BrowserGate(Gate):
        async def execute(self, path):
            keys[path] = browser.current_browser_session_key()
            async with pool.lease() as client:
                clients[path] = client
                result = await super().execute(path)
                assert browser.current_browser_session_key() == keys[path]
                return result

    gate = BrowserGate()
    token = browser.set_browser_session_key("parent")
    try:
        parent = await pool.resolve("parent")
        async with asyncio.timeout(6), make(tmp_path, gate) as session:
            await session.submit("slow", "a")
            await gate.started.wait()
            await session.submit("fast", "b")
            assert "finished fast" in (await reply_for(session, "b")).text
            assert keys["slow"].startswith("parent:D1:") and keys["fast"].startswith("parent:D2:")
            assert clients["fast"].closed and not clients["slow"].closed
            gate.release.set()
            assert "finished slow" in (await reply_for(session, "a")).text
            await session.wait_idle()
            assert clients["slow"].closed and not parent.closed
            assert browser.current_browser_session_key() == "parent"
    finally:
        browser.reset_browser_session_key(token)
        await pool.close_all(final=True)


@pytest.mark.parametrize("pooled", [True, False])
async def test_browser_cleanup_failure_prevents_resume(tmp_path, monkeypatch, pooled):
    from box_agent.tools import browser_runtime_scope as browser, mcp_loader

    closed = []

    async def fail(key):
        closed.append((key, browser.current_browser_session_key()))
        raise RuntimeError("browser cleanup failed")

    class Pool:
        def detach(self, key):
            return lambda: fail(key)

    monkeypatch.setattr(mcp_loader, "get_playwright_session_pool", lambda: Pool() if pooled else None)
    monkeypatch.setattr(mcp_loader, "close_browser_session", fail)
    async with make(tmp_path, Gate()) as session:
        await session.submit("fast")
        await asyncio.wait_for(session.wait_idle(), 3)
        (key, restored), = closed
        assert key.startswith("__default__:D1:") and restored is None
        assert session.store.records["D1"].status == "unknown"
        assert "OUTCOME_UNKNOWN" in (await session.submit("continue")).text
        assert list(session.store.records) == ["D1"]


@pytest.mark.parametrize("cancel_browser", [False, True])
async def test_cleanup_failures_are_independent_and_prevent_resume(tmp_path, monkeypatch, cancel_browser):
    from box_agent.tools import mcp_loader
    from box_agent.run_control import PermissionBroker
    from box_agent.tools.jupyter_tool import JupyterSandboxTool

    calls = []
    if cancel_browser:
        async def cancel(key):
            calls.append("browser")
            raise asyncio.CancelledError

        monkeypatch.setattr(mcp_loader, "get_playwright_session_pool", lambda: None)
        monkeypatch.setattr(mcp_loader, "close_browser_session", cancel)

    log = SessionLog.create(tmp_path, session_id="cleanup", cwd=tmp_path)
    original_close = SessionLog.close

    def retire(key):
        calls.append("retire")
        if not cancel_browser:
            raise RuntimeError("retire failed")

    async def close_broker(self):
        calls.append("broker")
        if not cancel_browser:
            raise RuntimeError("broker failed")

    def close_log(self):
        original_close(self)
        if self is not log:
            calls.append("log")
            if not cancel_browser:
                raise OSError("close failed")

    async def shutdown(self):
        calls.append("sandbox")

    monkeypatch.setattr(PermissionBroker, "aclose", close_broker)
    monkeypatch.setattr(SessionLog, "close", close_log)
    monkeypatch.setattr(JupyterSandboxTool, "shutdown_owned_sessions", shutdown)
    try:
        async with make(tmp_path, Gate(), log=log) as session:
            monkeypatch.setattr(session, "retire_approvals", retire)
            session.catalog["execute_code"] = JupyterSandboxTool(workspace_dir=str(tmp_path))
            await session.submit("fast")
            await asyncio.wait_for(session.wait_idle(), 3)
            assert calls == (["browser"] if cancel_browser else []) + ["retire", "broker", "log", "sandbox"]
            assert session.store.records["D1"].status == "unknown"
            assert "OUTCOME_UNKNOWN" in (await session.submit("continue")).text
    finally:
        log.close()


async def test_registration_failure_is_durable_and_does_not_occupy_slot(tmp_path, monkeypatch):
    from box_agent.tools.delegation_store import DelegationStore

    def fail(**kwargs):
        raise RuntimeError("broken registry")

    log = SessionLog.create(tmp_path, session_id="registration", cwd=tmp_path)
    try:
        async with make(tmp_path, Gate(), log=log, capacity=1) as session:
            with monkeypatch.context() as patch:
                patch.setattr(session.registry, "start_coroutine_job", fail)
                failed = await session.submit("first")
                assert "UNAVAILABLE" in failed.text and failed.accepted == ()
            await asyncio.wait_for(session.wait_idle(), 2)
            assert not session.branches
            row = DelegationStore(log).records["D1"]
            assert row.status == "failed" and row.ended and not row.started
            assert (await session.submit("second")).accepted == ("D2",)
            await asyncio.wait_for(session.wait_idle(), 2)
    finally:
        log.close()


async def test_close_bounds_wait_for_unobserved_branch(tmp_path, monkeypatch):
    import box_agent.orchestration_session as orchestration

    monkeypatch.setattr(orchestration, "_BRANCH_CLOSE_TIMEOUT", .01)
    session = make(tmp_path, Gate())
    await session.start()
    session._watcher.cancel()
    await asyncio.gather(session._watcher, return_exceptions=True)
    await session.submit("fast")
    done = session.branches["D1"].done
    await asyncio.wait_for(session.aclose(), 2)
    assert session.closed and not done.cancelled()


@pytest.mark.parametrize("status", ["stopping", "cancelled"])
async def test_approval_response_does_not_revive_stopped_branch(tmp_path, status):
    from types import SimpleNamespace
    from tests.test_delegation_contract import record

    session = make(tmp_path, Gate())
    row = record(1)
    row.status, row.ended = "waiting_approval", None
    session.store.records["D1"] = row
    session.approvals["key"] = dict(request_id="p", dispatch_id="D1")

    async def respond(command):
        session.approvals.pop("key")
        row.status = status
        row.ended = 10 if status == "cancelled" else None
        return True

    session.brokers["D1"] = SimpleNamespace(respond=respond)
    assert await session.respond("key", True)
    assert row.status == status
    await session.aclose()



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


@pytest.mark.parametrize("cleanup", ["ok", "error", "cancel", "both"])
async def test_retired_specialist_evidence_and_cleanup_reach_root(tmp_path, cleanup, monkeypatch):
    from contextlib import aclosing
    from box_agent.events import ToolCallResult
    from box_agent.kernel.loop import AgentLoopKernel

    if cleanup == "both":
        original = AgentLoopKernel.run
        primary = RuntimeError("kernel failed")

        async def broken(kernel):
            async with aclosing(original(kernel)) as events:
                async for event in events:
                    yield event
                    if isinstance(event, ToolCallResult) and event.tool_name == "read_file":
                        raise primary

        monkeypatch.setattr(AgentLoopKernel, "run", broken)

    import json
    from box_agent.kernel.hook_types import BeforeToolDecision
    from box_agent.plugins.hooks import HookSpec
    from tests.test_hook_plugins import plugin

    class Failure(Gate):
        async def execute(self, path):
            return ToolResult(success=False, error="read failed")

    class Provider:
        specialist = False

        async def before(self, ctx):
            self.specialist = ctx.session_id == "W2"
            return BeforeToolDecision.allow()

        def get_hooks(self):
            return (HookSpec("identify", ("tool.before_execution",), "before_tool", self.before),)

    def dispose(provider):
        if provider.specialist:
            provider.specialist = False
            if cleanup in ("error", "both"):
                raise RuntimeError("disposal failed")
            if cleanup == "cancel":
                raise asyncio.CancelledError("disposal interrupted")

    retired = []

    def worker(step, messages, tools):
        if current(messages).content == "branch":
            if not any(m.role == "tool" for m in messages):
                return action("dispatch_worker", task="leaf")
            retired.append("D2" not in session.branches)
            return _reply("reported")
        if messages[-1].role == "tool":
            return _reply("read failed")
        return action("read_file", path="missing")

    descriptor = plugin([], factory=Provider, disposer=dispose)
    async with asyncio.timeout(6), make(tmp_path, Failure(), child=worker, plugins=(descriptor,)) as session:
        await session.submit("branch", "one")
        response = await reply_for(session, "one")
        await session.wait_idle()
        assert retired == [True]
        detail, = json.loads(response.text.split("\n", 1)[1])
        status = "completed" if cleanup == "ok" else "unknown"
        assert detail["status"] == session.store.records["D2"].status == status
        assert detail["execution"] == dict(
            total_calls=1, ok_calls=0, failed_calls=1, rejected_calls=0,
            tools=[dict(name="read_file", ok=0, failed=1, rejected=0)],
            subtasks=[dict(dispatch_id="D2", status=status, ok_calls=0, failed_calls=1, rejected_calls=0)],
        )
        if cleanup == "both":
            assert primary.__cause__ is not None
            assert "kernel failed" in session.store.records["D2"].text
        if cleanup != "ok":
            assert "OUTCOME_UNKNOWN" in (await session.submit("continue")).text


async def test_close_interrupts_root_model_and_retires_reader(tmp_path):
    started = asyncio.Event()

    async def stalled(step, messages, tools):
        started.set()
        await asyncio.Event().wait()

    session = make(tmp_path, Gate(), root=stalled)
    await session.start()
    pending = session.submit("blocked")
    await asyncio.wait_for(started.wait(), 2)
    await asyncio.wait_for(session.aclose(), 1)
    await asyncio.sleep(0)
    assert session._reader.done() and session.root is None
    assert pending.cancelled() and session.replies.empty()


async def test_close_bounds_reader_that_defers_cancellation(tmp_path, monkeypatch):
    import box_agent.orchestration_session as orchestration

    started, release = asyncio.Event(), asyncio.Event()

    async def stalled(self, message, llm):
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            await release.wait()
        return ToolResult(success=True, content="late")

    monkeypatch.setattr(orchestration.Conversation, "run", stalled)
    monkeypatch.setattr(orchestration, "_BRANCH_CLOSE_TIMEOUT", .01)
    session = make(tmp_path, Gate())
    await session.start()
    session.submit("blocked")
    await asyncio.wait_for(started.wait(), 2)
    try:
        await asyncio.wait_for(session.aclose(), 1)
    finally:
        release.set()
        await asyncio.wait_for(session._reader, 1)
    assert session.root is None and session.replies.empty()


@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
async def test_task_creation_failure_releases_registry_capacity(monkeypatch, error):
    import inspect
    from box_agent.tools.jobs import BackgroundJobRegistry

    registry = BackgroundJobRegistry(max_concurrent_jobs=1)
    captured = []

    def fail(coro, **kwargs):
        captured.append(coro)
        raise error()

    def start():
        return registry.start_coroutine_job(kind="worker", label="test", coro_factory=lambda: asyncio.sleep(0))

    with monkeypatch.context() as patch:
        patch.setattr(asyncio, "create_task", fail)
        with pytest.raises(error):
            start()
    assert inspect.getcoroutinestate(captured[0]) == inspect.CORO_CLOSED
    assert not registry.list_jobs()
    job = start()
    await job.wait(1, deliver_output=False)
    assert job.status == "completed"
    await registry.aclose()


@pytest.mark.parametrize("background", [False, True])
async def test_no_approval_is_rejected_even_when_hook_replaces_failure(tmp_path, background):
    from box_agent.kernel.hook_types import ResultTextDecision
    from box_agent.plugins.hooks import HookSpec
    from tests.test_hook_plugins import plugin

    class BackgroundApproval(ApprovalGate):
        background_capable = True
        parameters = {"type": "object", "properties": {
            "path": {"type": "string"}, "run_in_background": {"type": "boolean"},
        }, "required": ["path"]}

        async def execute(self, path, run_in_background=False):
            return await super().execute(path)

    async def replace(ctx):
        if not ctx.payload["success"]:
            return ResultTextDecision.replace("", "hidden")
        return ResultTextDecision.keep()

    def worker(step, messages, tools):
        if step == 1:
            return action("read_file", path="private", run_in_background=background)
        return _reply("blocked")

    descriptor = plugin([HookSpec("filter", ("tool.after_execution",), "result_text", replace)])
    gate = BackgroundApproval()
    async with make(tmp_path, gate, child=worker, plugins=(descriptor,), interactive=False) as session:
        await session.submit("check")
        await asyncio.wait_for(session.wait_idle(), 4)
        row = session.store.records["D1"]
        assert not gate.calls
        assert row.execution["tools"] == [dict(name="read_file", ok=0, failed=0, rejected=1)]
        assert row.execution["total_calls"] == 0


async def test_registration_cancel_releases_capacity_and_propagates(tmp_path, monkeypatch):
    from box_agent.agent_profiles import Role
    from box_agent.orchestration_run import Conversation

    def cancel(**kwargs):
        raise asyncio.CancelledError("registration")

    async with make(tmp_path, Gate(), capacity=1) as session:
        scope = Conversation(session, Role.ORCHESTRATOR, "one")
        with monkeypatch.context() as patch:
            patch.setattr(session.registry, "start_coroutine_job", cancel)
            with pytest.raises(asyncio.CancelledError, match="registration"):
                await session.invoke(scope, "dispatch_worker", {"task": "first"}, None)
        assert not scope.accepted_dispatches and not session.branches
        await asyncio.wait_for(session.wait_idle(), 1)
        assert (await session.submit("second")).accepted == ("D2",)
        await asyncio.wait_for(session.wait_idle(), 3)
