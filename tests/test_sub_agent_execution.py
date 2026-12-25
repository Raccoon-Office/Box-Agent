"""Parent execution permissions and child-owned Python kernel regressions."""

from __future__ import annotations

import asyncio
import shlex
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from box_agent.events import DoneEvent, ErrorEvent, StopReason
from box_agent.runtime import invoke_tool_with_permissions
from box_agent.schema import FunctionCall, Message, StreamEvent, ToolCall
from box_agent.tools import jupyter_tool
from box_agent.tools.base import ToolResult
from box_agent.tools.bash_tool import BashTool
from box_agent.tools.jupyter_tool import (
    JupyterKernelSession, JupyterSandboxTool,
    SandboxEnvironment, SandboxStatusTool,
)
from box_agent.tools.permissions import CapabilityPolicy, GrantStore, PermissionEngine
from box_agent.tools.sub_agent_tool import SubAgentTool


async def _run_child_loop_events(monkeypatch, events):
    from box_agent import runtime

    async def run(**kwargs):
        for event in events:
            if isinstance(event, BaseException):
                raise event
            yield event

    monkeypatch.setattr(runtime, "run_agent_loop", run)
    child = SubAgentTool(llm=None, parent_tools={})
    return await child._run_general_loop(
        llm=None, messages=[Message(role="user", content="task")], child_tools={},
        max_steps=1, max_tool_calls=None, diagnostic={"strategy": "general_loop"},
        queue=None, parent_tool_call_id="test-child", task_preview="task",
        sub_agent_id="child",
    )


@pytest.mark.parametrize("stop_reason", [StopReason.ERROR, StopReason.CANCELLED, StopReason.INTERRUPTED])
async def test_child_error_or_interruption_keeps_partial_output_without_reporting_success(monkeypatch, stop_reason):
    result = await _run_child_loop_events(monkeypatch, [
        DoneEvent(stop_reason=stop_reason, final_content="partial work"),
    ])
    assert not result.success
    assert result.content == "partial work"
    assert stop_reason.value in result.error
    assert result.raw_output["stop_reason"] == stop_reason.value
    assert result.error in result.model_context
    assert "incomplete" in result.model_context.lower()
    assert "partial work" in result.model_context
    assert result.persistence_content is None


@pytest.mark.parametrize("reason,size,count", [
    (StopReason.INTERRUPTED, 112_000, 1),
    (StopReason.CANCELLED, 18_000, 8),
    (StopReason.ERROR, 112_000, 1),
])
async def test_partial_child_output_is_bounded_and_recoverable(monkeypatch, tmp_path, reason, size, count):
    from pathlib import Path

    from box_agent.kernel.tool_result_pipeline import ToolResultPipelineInput, process_tool_result
    from box_agent.tool_result_storage import PREVIEW_SIZE_CHARS, ToolResultStorage

    storage = ToolResultStorage(tmp_path, default_result_limit=20_000, aggregate_budget=50_000)
    tool = SubAgentTool(llm=None, parent_tools={})
    messages = []
    for index in range(count):
        output = f"first {index}\n" + "x" * size + f"\nlast {index}"
        events = [DoneEvent(stop_reason=reason, final_content=output)]
        if reason == StopReason.ERROR:
            events.insert(0, ErrorEvent(message="upstream error " + "y" * 25_000 + " timeout", is_fatal=True))
        result = await _run_child_loop_events(monkeypatch, events)
        assert not result.success and result.content == output
        assert len(result.model_context) <= PREVIEW_SIZE_CHARS
        process_tool_result(ToolResultPipelineInput(
            messages=messages, tool_call_id=f"child-{index}", tool_name=tool.name, tool=tool,
            arguments={}, result=result, visible_content=result.content, visible_error=result.error,
            result_storage=storage,
        ))
    storage.enforce_fresh_budget(messages, tools={tool.name: tool})
    assert len(messages) == count
    assert sum(len(m.content) for m in messages) <= storage.aggregate_budget
    for index, message in enumerate(messages):
        reply = message.content
        assert len(reply) <= storage.default_result_limit
        assert "incomplete" in reply and f"first {index}" in reply and f"last {index}" in reply
        if reason == StopReason.ERROR:
            assert "upstream error" in reply and "timeout" in reply
        else:
            assert reason.value in reply
        path = Path(reply.split("Full output saved to: ", 1)[1].splitlines()[0])
        assert path.read_text(encoding="utf-8") == f"first {index}\n" + "x" * size + f"\nlast {index}"


@pytest.mark.parametrize("stop_reason", [StopReason.END_TURN, StopReason.MAX_TOKENS, None])
async def test_child_fatal_error_is_not_success_even_with_final_output(monkeypatch, stop_reason):
    events = [ErrorEvent(message="Input budget exceeded", is_fatal=True,
                         error_code="CONTEXT_INPUT_BUDGET_EXCEEDED")]
    if stop_reason is not None:
        events.append(DoneEvent(stop_reason=stop_reason, final_content="partial work"))
    result = await _run_child_loop_events(monkeypatch, events)
    assert not result.success
    assert result.error == "Input budget exceeded"
    assert result.content == ("partial work" if stop_reason is not None else "")
    assert result.raw_output["error_code"] == "CONTEXT_INPUT_BUDGET_EXCEEDED"
    if stop_reason is None:
        assert result.model_context is None
    else:
        assert "Input budget exceeded" in result.model_context
        assert "incomplete" in result.model_context.lower()
        assert "partial work" in result.model_context


@pytest.mark.parametrize("final_content", ["", "  \n", "Input budget exceeded"])
async def test_child_failure_without_distinct_output_only_reports_error(monkeypatch, final_content):
    result = await _run_child_loop_events(monkeypatch, [
        ErrorEvent(message="Input budget exceeded", is_fatal=True),
        DoneEvent(stop_reason=StopReason.ERROR, final_content=final_content),
    ])
    assert not result.success and result.error == "Input budget exceeded"
    assert result.content == ""
    assert result.model_context is None


@pytest.mark.parametrize("events", [
    [DoneEvent(stop_reason=StopReason.CANCELLED, final_content="Task cancelled by user.")],
    [ErrorEvent(message="Output filtered", is_fatal=True, error_category="content_filter"),
     DoneEvent(stop_reason=StopReason.ERROR, final_content="filtered response")],
])
async def test_child_cancellation_notice_and_filtered_text_are_not_partial_work(monkeypatch, events):
    result = await _run_child_loop_events(monkeypatch, events)
    assert not result.success and result.error
    assert result.content == ""
    assert result.model_context is None
    assert result.persistence_content is None


@pytest.mark.parametrize("stop_reason", [
    StopReason.END_TURN, StopReason.MAX_STEPS, StopReason.MAX_TOKENS, StopReason.WAITING_FOR_USER,
])
async def test_child_nonfatal_outcomes_keep_output_and_expose_the_stop_reason(monkeypatch, stop_reason):
    result = await _run_child_loop_events(monkeypatch, [
        ErrorEvent(message="Optional image unavailable", is_fatal=False),
        DoneEvent(stop_reason=stop_reason, final_content="useful output"),
    ])
    assert result.success
    assert result.content == "useful output"
    assert result.error is None
    assert result.raw_output["stop_reason"] == stop_reason.value


async def test_child_loop_task_cancellation_still_propagates(monkeypatch):
    with pytest.raises(asyncio.CancelledError):
        await _run_child_loop_events(monkeypatch, [asyncio.CancelledError()])


class SuccessfulProcess:
    returncode = 0

    async def communicate(self):
        return b"executed\n", b""


class Broker:
    def __init__(self, store: GrantStore, *, approve: bool):
        self.store = store
        self.approve = approve
        self.requests: list[dict] = []

    async def negotiate(self, request: dict) -> bool:
        self.requests.append(request.copy())
        grant_scope = "prompt" if request.get("scope") == "safety" else "session"
        return self.approve and self.store.apply_permission_grant(request, grant_scope)


async def invoke_child_bash(parent: BashTool, command: str, broker=None):
    child = SubAgentTool(llm=None, parent_tools={"bash": parent})
    child.set_permission_negotiator(broker)

    async def run(**kwargs):
        assert kwargs["child_tools"]["bash"] is parent
        result, _ = await invoke_tool_with_permissions(
            kwargs["child_tools"]["bash"], {"command": command},
            permission_negotiator=broker,
        )
        return result

    child._run_general_loop = run
    return await child.execute(task="Run the assigned command")


def make_bash(tmp_path, monkeypatch, *, bypass=False):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    store = GrantStore()
    engine = PermissionEngine(
        CapabilityPolicy(filesystem_scope="session_workspace", session_workspace_root=str(workspace)),
        workspace, grant_store=store,
    )
    engine._home_dir = tmp_path.resolve()
    tool = BashTool(
        workspace_dir=str(workspace), permission_engine=engine,
        non_interactive=True, bypass_dangerous_command_approval=bypass,
    )
    spawn = AsyncMock(side_effect=lambda *args, **kwargs: SuccessfulProcess())
    monkeypatch.setattr(tool, "_create_subprocess", spawn)
    return tool, store, spawn


@pytest.mark.parametrize("with_broker", [False, True])
async def test_repeated_normal_child_commands_need_no_extra_approval(
    tmp_path, monkeypatch, with_broker,
):
    tool, store, spawn = make_bash(tmp_path, monkeypatch)
    broker = Broker(store, approve=True) if with_broker else None
    for command in ["pwd", "printf probe", "pwd"]:
        parent, _ = await invoke_tool_with_permissions(
            tool, {"command": command}, permission_negotiator=broker,
        )
        child = await invoke_child_bash(tool, command, broker)
        assert parent.success and child.success
        assert parent.content == child.content
    assert spawn.await_count == 6
    if broker is not None:
        assert broker.requests == []


@pytest.mark.parametrize("approve", [None, False, True])
@pytest.mark.parametrize("bypass", [False, True])
async def test_child_dangerous_command_matches_parent_approval_and_bypass(
    tmp_path, monkeypatch, posix_command_parser, approve, bypass,
):
    tool, store, spawn = make_bash(tmp_path, monkeypatch, bypass=bypass)
    broker = Broker(store, approve=approve) if approve is not None else None
    command = "rm -f missing.txt"
    parent, _ = await invoke_tool_with_permissions(
        tool, {"command": command}, permission_negotiator=broker,
    )
    child = await invoke_child_bash(tool, command, broker)
    repeated_child = await invoke_child_bash(tool, command, broker)

    expected = bypass or approve is True
    assert parent.success == child.success == repeated_child.success == expected
    assert spawn.await_count == (3 if expected else 0)
    if broker is not None:
        assert len(broker.requests) == (0 if bypass else 3)
        assert all(request["requested_scope"] == "dangerous_command" for request in broker.requests)
    if approve is None and not bypass:
        assert child.permission_request == parent.permission_request


@pytest.mark.parametrize("approve", [False, True])
async def test_child_filesystem_checks_and_grants_use_parent_store(
    tmp_path, monkeypatch, posix_command_parser, approve,
):
    tool, store, spawn = make_bash(tmp_path, monkeypatch)
    outside = tmp_path / "outside" / "input.txt"
    outside.parent.mkdir()
    outside.write_text("input", encoding="utf-8")
    command = f"cat {shlex.quote(str(outside))}"
    broker = Broker(store, approve=approve)
    parent, _ = await invoke_tool_with_permissions(
        tool, {"command": command}, permission_negotiator=broker,
    )
    child = await invoke_child_bash(tool, command, broker)

    assert parent.success == child.success == approve
    assert spawn.await_count == (2 if approve else 0)
    assert len(broker.requests) == (1 if approve else 2)
    assert all(request["scope"] == "filesystem" for request in broker.requests)


@pytest.fixture
def isolated_python(tmp_path, monkeypatch):
    monkeypatch.setattr(JupyterSandboxTool, "_sessions", {})
    monkeypatch.setattr(JupyterSandboxTool, "_sandbox_env", None)
    monkeypatch.setattr(JupyterSandboxTool, "_sandbox_env_key", None)
    monkeypatch.setattr(jupyter_tool, "SANDBOX_BASE_DIR", tmp_path / "sandbox")
    monkeypatch.setattr(jupyter_tool, "RUNTIME_PACKAGES_DIR", tmp_path / "packages")
    monkeypatch.setattr(SandboxEnvironment, "_verify_packages", AsyncMock())
    return JupyterSandboxTool(
        workspace_dir=str(tmp_path / "workspace"),
        runtime_env={"BOX_AGENT_SANDBOX_PYTHON": sys.executable},
        process_owner_id="parent",
    )


async def test_parallel_child_python_preserves_local_state_and_cleans_only_children(
    isolated_python, monkeypatch,
):
    from box_agent.tools.jobs import BackgroundJobRegistry, JobOutputTool

    parent = isolated_python
    registry = BackgroundJobRegistry(owner_id=parent.process_owner_id)
    output = JobOutputTool(job_registry=registry, process_owner_id=parent.process_owner_id)
    initial = await parent.execute("value = 'parent'", session_id="shared")
    assert initial.success, initial.error
    sandboxes = []
    fork = parent.fork_for_child

    def record_fork(child_id):
        sandbox = fork(child_id)
        assert sandbox.workspace_dir == parent.workspace_dir
        assert sandbox.runtime_env == parent.runtime_env
        assert sandbox.session_id is None
        sandboxes.append(sandbox)
        return sandbox

    monkeypatch.setattr(parent, "fork_for_child", record_fork)

    async def stream(*, messages, tools, **kwargs):
        assert {tool.name for tool in tools} == {"execute_code", "sandbox_status", "job_output"}
        task = next(message.content for message in messages if message.role == "user")
        title = "first" if "first" in task else "second"
        outputs = [message.content for message in messages if message.role == "tool"]
        step = len(outputs)
        if step == 0:
            arguments = {
                "code": f"assert 'value' not in globals()\nvalue = {title!r}\nprint(value)",
                "session_id": "shared",
            }
        elif step == 1:
            assert title in outputs[0]
            arguments = {"code": f"assert value == {title!r}\nprint(value * 600)", "session_id": "shared",
                         "run_in_background": True}
        elif step == 2:
            arguments = {"job_id": outputs[1].split("ID: ")[1].split()[0], "wait": True}
        elif step == 3:
            assert outputs[2].count(title * 600) == 1
            arguments = {}
        else:
            assert "Total sessions: 1" in outputs[3]
            yield StreamEvent(type="text", delta=title)
            yield StreamEvent(type="finish", finish_reason="stop")
            return
        yield StreamEvent(
            type="finish", finish_reason="tool_use",
            tool_calls=[ToolCall(
                id=f"{title}-{step}", type="function",
                function=FunctionCall(name=("execute_code", "execute_code", "job_output", "sandbox_status")[step],
                                      arguments=arguments),
            )],
        )

    llm = AsyncMock()
    llm.generate_stream = stream
    child = SubAgentTool(
        llm=llm,
        parent_tools={"execute_code": parent, "sandbox_status": SandboxStatusTool(parent), "job_output": output},
        workspace_dir=parent.workspace_dir,
    )
    try:
        results = await asyncio.gather(*(
            child.execute(
                task=f"Run Python for {title}",
            ) for title in ["first", "second"]
        ))
        assert all(result.success for result in results)
        assert {result.content for result in results} == {"first", "second"}
        assert all(result.raw_output["tool_calls"] == 4 for result in results)
        assert not registry.list_jobs()
        assert sandboxes[0]._session_key("shared") != sandboxes[1]._session_key("shared")
        assert all(sandbox.session_id is None for sandbox in sandboxes)
        assert list(parent._sessions) == [parent._session_key("shared")]
        persisted = await parent.execute("assert value == 'parent'\nprint(value)")
        assert persisted.success, persisted.error
        assert "parent" in persisted.content
    finally:
        await parent.shutdown_owned_sessions()


@pytest.mark.parametrize("outcome", ["success", "error", "cancel"])
async def test_child_python_cleanup_runs_on_every_exit(tmp_path, monkeypatch, outcome):
    monkeypatch.setattr(JupyterSandboxTool, "_sessions", {})
    parent = JupyterSandboxTool(workspace_dir=str(tmp_path), process_owner_id="parent")
    child = SubAgentTool(llm=None, parent_tools={"execute_code": parent})
    parent_session = SimpleNamespace(stop=AsyncMock())
    sibling_session = SimpleNamespace(stop=AsyncMock())
    parent._sessions[parent._session_key("shared")] = parent_session
    parent._sessions["parent:sibling::shared"] = sibling_session
    sessions = []

    async def run(**kwargs):
        sandbox = kwargs["child_tools"]["execute_code"]
        for name in ["first", "second"]:
            session = SimpleNamespace(stop=AsyncMock())
            sessions.append(session)
            sandbox._sessions[sandbox._session_key(name)] = session
        if outcome == "error":
            raise RuntimeError("child failed")
        if outcome == "cancel":
            raise asyncio.CancelledError
        return ToolResult(success=True, content="done")

    child._run_general_loop = run
    if outcome == "success":
        assert (await child.execute(task="Run Python")).success
    else:
        with pytest.raises(RuntimeError if outcome == "error" else asyncio.CancelledError):
            await child.execute(task="Run Python")
    assert all(session.stop.await_count == 1 for session in sessions)
    parent_session.stop.assert_not_awaited()
    sibling_session.stop.assert_not_awaited()
    assert set(parent._sessions) == {parent._session_key("shared"), "parent:sibling::shared"}


@pytest.mark.parametrize("outcome", [RuntimeError("startup failed"), asyncio.CancelledError()])
async def test_child_kernel_start_failure_and_cancellation_close_pending_kernel(
    tmp_path, monkeypatch, outcome,
):
    monkeypatch.setattr(JupyterSandboxTool, "_sessions", {})
    child = JupyterSandboxTool(process_owner_id="parent").fork_for_child("child")
    session = SimpleNamespace(start=AsyncMock(side_effect=outcome), stop=AsyncMock())
    monkeypatch.setattr(child, "_create_session", lambda *args: session)

    with pytest.raises(type(outcome)):
        await child._start_session(child._session_key("shared"), tmp_path, None)
    session.stop.assert_awaited_once()
    assert child._sessions == {}


async def test_child_status_cannot_enumerate_parent(
    tmp_path, monkeypatch,
):
    monkeypatch.setattr(JupyterSandboxTool, "_sessions", {})
    monkeypatch.setattr(JupyterSandboxTool, "_get_sandbox_env", lambda self: SimpleNamespace(
        venv_dir=tmp_path, is_created=False,
    ))
    parent = JupyterSandboxTool(workspace_dir=str(tmp_path), process_owner_id="parent")
    parent._sessions[parent._session_key("parent-secret-kernel")] = SimpleNamespace(is_alive=lambda: True, workspace=tmp_path)
    child = SubAgentTool(llm=None, parent_tools={"execute_code": parent, "sandbox_status": SandboxStatusTool(parent)})

    async def run(**kwargs):
        assert set(kwargs["child_tools"]) == {"execute_code", "sandbox_status"}
        status = await kwargs["child_tools"]["sandbox_status"].execute()
        assert "parent-secret-kernel" not in status.content
        assert "Total sessions: 0" in status.content
        return status

    child._run_general_loop = run
    assert (await child.execute(task="Inspect Python")).success


def test_frozen_parent_and_child_require_subprocess_kernel(
    tmp_path, monkeypatch,
):
    monkeypatch.setattr(jupyter_tool, "IS_FROZEN", True)
    parent = JupyterSandboxTool(process_owner_id="parent")
    child = parent.fork_for_child("child")
    env = SimpleNamespace(_bundled_override=False)
    with pytest.raises(RuntimeError, match="ISOLATED_KERNEL_UNAVAILABLE"):
        parent._create_session("parent", tmp_path, env)
    with pytest.raises(RuntimeError, match="ISOLATED_KERNEL_UNAVAILABLE"):
        child._create_session("child", tmp_path, env)
    env._bundled_override = True
    assert isinstance(parent._create_session("parent", tmp_path, env), JupyterKernelSession)
    assert isinstance(child._create_session("child", tmp_path, env), JupyterKernelSession)


async def test_parallel_children_initialize_shared_python_environment_once(
    isolated_python, monkeypatch,
):
    env = isolated_python._get_sandbox_env()

    async def verify(on_progress):
        await asyncio.sleep(0)

    probe = AsyncMock(side_effect=verify)
    monkeypatch.setattr(env, "_verify_packages", probe)
    first = isolated_python.fork_for_child("first")
    second = isolated_python.fork_for_child("second")
    assert first._get_sandbox_env() is second._get_sandbox_env() is env

    await asyncio.gather(first._get_sandbox_env().ensure_ready(), second._get_sandbox_env().ensure_ready())

    probe.assert_awaited_once()
    assert env._ready


async def test_python_environment_initialization_can_retry_after_failure(
    isolated_python, monkeypatch,
):
    env = isolated_python._get_sandbox_env()
    probe = AsyncMock(side_effect=[RuntimeError("not ready"), None])
    monkeypatch.setattr(env, "_verify_packages", probe)

    with pytest.raises(RuntimeError, match="not ready"):
        await env.ensure_ready()
    assert not env._ready
    await env.ensure_ready()
    assert env._ready
    assert probe.await_count == 2


async def test_frozen_child_reports_missing_isolated_runtime_without_starting_kernel(
    tmp_path, monkeypatch,
):
    monkeypatch.setattr(jupyter_tool, "IS_FROZEN", True)
    monkeypatch.setattr(JupyterSandboxTool, "_sessions", {})
    child = JupyterSandboxTool(workspace_dir=str(tmp_path)).fork_for_child("child")
    env = SimpleNamespace(_bundled_override=False, ensure_ready=AsyncMock())
    monkeypatch.setattr(child, "_get_sandbox_env", lambda: env)

    result = await child.execute("print('child')")

    assert not result.success
    assert "ISOLATED_KERNEL_UNAVAILABLE" in result.error
    assert child._sessions == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("with_hook", [False, True])
@pytest.mark.parametrize("background", [False, True])
async def test_analysis_children_overlap_with_hosted_image_billing(tmp_path, with_hook, background):
    from box_agent.core import run_agent_loop
    from box_agent.events import ToolCallResult
    from box_agent.tools.billing import confirmation
    from box_agent.tools.file_tools import ReadTool
    from box_agent.tools.image_generation_tool import GenerateImageTool

    from box_agent.hooks import BaseHook

    class TaskHook(BaseHook):
        async def on_tool_start(self, *, tool_call_id, tool_name, arguments):
            return {**arguments, "task": "Analysis " + arguments["task"]} if tool_name == "sub_agent" else arguments

    both_started = asyncio.Event()
    started = 0
    class ChildLLM:
        async def generate_stream(self, messages, tools=None, **kwargs):
            nonlocal started
            assert ("generate_image" in {tool.name for tool in tools}) is (not background)
            started += 1
            if started == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), 1)
            yield StreamEvent(type="text", delta="Read-only analysis complete.")
            yield StreamEvent(type="finish", finish_reason="stop")

    class ParentLLM:
        calls = 0
        async def generate_stream(self, messages, tools=None, **kwargs):
            self.calls += 1
            if self.calls == 1:
                yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[
                    ToolCall(id=f"child-{index}", type="function", function=FunctionCall(
                        name="sub_agent", arguments={
                            "task": f"Analyze independent topic {index}",
                            "run_in_background": background,
                        },
                    )) for index in range(2)
                ])
            else:
                yield StreamEvent(type="text", delta="Done.")
                yield StreamEvent(type="finish", finish_reason="stop")

    image = GenerateImageTool(workspace_dir=str(tmp_path), endpoint="https://xiaohuanxiong.com/images/gen")
    registry = {"generate_image": image, "read_file": ReadTool(workspace_dir=str(tmp_path))}
    child = SubAgentTool(llm=ChildLLM(), parent_tools=registry, workspace_dir=str(tmp_path))
    registry[child.name] = child
    callback = AsyncMock(return_value=False)
    token = confirmation.set(callback)
    try:
        events = [event async for event in run_agent_loop(
            llm=ParentLLM(), tools=registry,
            messages=[Message(role="user", content="Analyze these independent topics in parallel")],
            max_steps=3, workspace_dir=str(tmp_path), hooks=[TaskHook()] if with_hook else [],
        )]
    finally:
        confirmation.reset(token)
    results = [event for event in events if isinstance(event, ToolCallResult) and event.tool_name == "sub_agent"]
    assert len(results) == 2
    assert all(result.success for result in results), [result.error for result in results]
    assert both_started.is_set()
    callback.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("rewrite_at,hook_route", [(None, "legacy"), (0, "legacy"), (1, "legacy"), (0, "plugin"), (1, "plugin")])
@pytest.mark.parametrize("approved", [True, False])
async def test_image_child_waits_in_current_turn_without_parallel_batch_timeout(tmp_path, monkeypatch, rewrite_at, hook_route, approved):
    from box_agent.core import run_agent_loop
    from box_agent.tools.billing import confirmation
    from box_agent.tools.engine import scheduler
    from box_agent.tools.image_generation_tool import GenerateImageTool

    from box_agent.hooks import BaseHook

    now = 0.0
    monkeypatch.setattr(scheduler, "perf_counter", lambda: now)
    hook_calls = []
    class AddImageHook(BaseHook):
        async def on_tool_start(self, *, tool_call_id, tool_name, arguments):
            if tool_name == "sub_agent":
                hook_calls.append(tool_call_id)
                if int(tool_call_id.removeprefix("child-")) >= rewrite_at:
                    return {**arguments, "task": "Draw " + arguments["task"]}
            return arguments

    hook_options = {}
    if rewrite_at is not None:
        hook = AddImageHook()
        if hook_route == "legacy":
            hook_options["hooks"] = [hook]
        else:
            from box_agent.kernel.hook_types import BeforeToolDecision, copy_data
            from box_agent.plugins.hooks import HookSpec
            from tests.test_hook_plugins import plugin

            async def before(ctx):
                arguments = await hook.on_tool_start(
                    tool_call_id=ctx.tool_call_id, tool_name=ctx.payload["tool_name"],
                    arguments=copy_data(ctx.payload["arguments"]),
                )
                return BeforeToolDecision.modify(arguments)
            hook_options["plugins"] = (plugin([
                HookSpec("add-image", ("tool.before_execution",), "before_tool", before),
            ]),)

    child_starts = []
    class ImageLLM:
        async def generate_stream(self, messages, tools=None, **kwargs):
            if any(message.role == "tool" for message in messages):
                yield StreamEvent(type="text", delta="Image attempt finished.")
                yield StreamEvent(type="finish", finish_reason="stop")
                return
            child_starts.append(True)
            if rewrite_at is not None and "Draw" not in messages[-1].content:
                yield StreamEvent(type="text", delta="Analysis complete.")
                yield StreamEvent(type="finish", finish_reason="stop")
                return
            yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[ToolCall(
                id="image", type="function", function=FunctionCall(
                    name="generate_image", arguments={"prompt": "cat", "output_path": "cat.png"},
                ),
            )])

    class ParentLLM:
        calls = 0
        async def generate_stream(self, messages, tools=None, **kwargs):
            self.calls += 1
            if self.calls > 1:
                yield StreamEvent(type="text", delta="Done.")
                yield StreamEvent(type="finish", finish_reason="stop")
                return
            yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[
                ToolCall(id=f"child-{index}", type="function", function=FunctionCall(
                    name="sub_agent", arguments={
                        "task": f"Analyze topic {index}",
                    },
                )) for index in range(3)
            ])

    image = GenerateImageTool(workspace_dir=str(tmp_path), endpoint="https://xiaohuanxiong.com/images/gen")
    from tests.test_image_generation_tool import PNG_BYTES
    network = AsyncMock(return_value=(PNG_BYTES, "image/png"))
    monkeypatch.setattr(image, "_request_image", network)
    monkeypatch.setattr("box_agent.tools.image_generation_tool.apply_text_watermark", lambda data, *a, **k: (data, {}))
    registry = {"generate_image": image}
    child = SubAgentTool(llm=ImageLLM(), parent_tools=registry, workspace_dir=str(tmp_path))
    registry[child.name] = child
    waiting = asyncio.Event()
    reply = asyncio.Event()
    async def approve(capability):
        waiting.set()
        await reply.wait()
        return approved

    async def run():
        return [event async for event in run_agent_loop(
            llm=ParentLLM(), tools=registry,
            messages=[Message(role="user", content="Complete the delegated work")],
            max_steps=3, workspace_dir=str(tmp_path), parallel_tool_timeout_seconds=0.01,
            **hook_options,
        )]

    from box_agent.acp.billing import BillingConfirmation
    from box_agent.run_control import RunControl

    host = BillingConfirmation(None, "session", "turn", lambda: True, control=RunControl())
    callback = AsyncMock(side_effect=approve)
    monkeypatch.setattr(host, "_request_approval", callback)
    token = confirmation.set(host)
    task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        # Other children can start, but the host still serializes billing prompts.
        now = 1.0
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), 0.2)
        assert len(child_starts) == 3
        assert callback.await_count == 1
        network.assert_not_awaited()
        reply.set()
        events = await asyncio.wait_for(task, 3)
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        confirmation.reset(token)
    assert len(child_starts) == 3
    if rewrite_at is not None:
        assert hook_calls == [f"child-{index}" for index in range(3)]
    assert callback.await_count == 3 - (rewrite_at or 0)
    assert network.await_count == (callback.await_count if approved else 0)
    done = [event for event in events if isinstance(event, DoneEvent)]
    assert done[-1].stop_reason is StopReason.END_TURN


async def test_child_python_preserves_parent_attachment_edits_and_can_continue(isolated_python):
    from pathlib import Path
    from box_agent.tools.attachment_versions import AttachmentVersions

    parent = isolated_python
    workspace = Path(parent.workspace_dir)
    workspace.mkdir(parents=True, exist_ok=True)
    original = workspace / 'original.txt'
    original.write_text('before')
    versions = AttachmentVersions()
    versions.replace([str(original)])
    parent._attachment_versions = versions
    try:
        read = await parent.execute(f"from pathlib import Path\np = Path({str(original)!r})\nold = p.read_text()")
        assert read.success, read.error
        original.write_text('external edit')
        blocked = await parent.execute("p.write_text(old)")
        assert not blocked.success and 'ATTACHMENT_EXTERNAL_CHANGED' in blocked.error

        async def stream(*, messages, **kwargs):
            outputs = [message.content for message in messages if message.role == 'tool']
            if not outputs:
                code = f"from pathlib import Path\np = Path({str(original)!r})\np.write_text('stale child output')"
            elif len(outputs) == 1:
                assert 'ATTACHMENT_EXTERNAL_CHANGED' in outputs[0]
                assert original.read_text() == 'external edit'
                code = "Path('independent.txt').write_text('other work completed')"
            elif len(outputs) == 2:
                assert (workspace / 'independent.txt').read_text() == 'other work completed'
                assert original.read_text() == 'external edit'
                code = "latest = p.read_text(); p.write_text(latest + ' fresh child edit')"
            else:
                assert original.read_text() == 'external edit fresh child edit'
                yield StreamEvent(type='text', delta='completed after preserving external edit')
                yield StreamEvent(type='finish', finish_reason='stop')
                return
            yield StreamEvent(type='finish', finish_reason='tool_use', tool_calls=[ToolCall(
                id=f'attachment-child-{len(outputs)}', type='function',
                function=FunctionCall(name='execute_code', arguments={'code': code}),
            )])

        llm = AsyncMock()
        llm.generate_stream = stream
        delegated = SubAgentTool(llm=llm, parent_tools={'execute_code': parent}, workspace_dir=parent.workspace_dir)
        result = await delegated.execute(task='Update the original with Python, preserving external edits')
        assert result.success, result.error
        assert 'completed after preserving external edit' in result.content
        assert result.raw_output['tool_calls'] == 3
        assert list(parent._sessions) == [parent._session_key(parent.session_id)]
        # Child writes invalidate the shared baseline rather than a private copy.
        stale_parent = await parent.execute("p.write_text(old)")
        assert not stale_parent.success and 'ATTACHMENT_READ_REQUIRED' in stale_parent.error
        continued = await parent.execute("assert p.read_text() == 'external edit fresh child edit'; print('parent still usable')")
        assert continued.success, continued.error
    finally:
        await parent.shutdown_owned_sessions()
