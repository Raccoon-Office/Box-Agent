"""Regression tests for asynchronous background tool execution."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from box_agent.events import (
    ArtifactEvent,
    DoneEvent,
    InjectedMessageEvent,
    LLMActivityEvent,
    StopReason,
    ToolCallResult,
)
from box_agent.injections import InjectionKind, InjectionManager, MessageInjection
from box_agent.kernel.loop import AgentLoopKernel, run_agent_loop
from box_agent.kernel.ports import KernelServices
from box_agent.run_control import RunControl
from box_agent.schema import FunctionCall, LLMResponse, Message, StreamEvent, ToolCall
from box_agent.session_log import SessionLog, run_session_write
from box_agent.tools import bash_tool
from box_agent.tools.base import (
    CancelScope, Tool, ToolInterruptionReceipt, ToolInvocationContext, ToolResult, tool_cancellation_requested,
)
from box_agent.tools.bash_tool import (
    BASH_LIFETIME_RUNTIME,
    BASH_LIFETIME_TURN,
    BashTool,
)
from box_agent.tools.delegated_budget import DelegatedBudget, bind_budgets
from box_agent.tools.engine.engine import DefaultToolEngine
from box_agent.tools.engine.scheduler import ToolEngine, ToolInvocationRequest
from box_agent.tools.jobs import (
    BackgroundJobLimitError,
    BackgroundJobRegistry,
    JobKillTool,
    JobListTool,
    JobOutputTool,
    default_job_registry,
)
from box_agent.tools.jupyter_tool import ExecutionStatus, JupyterSandboxTool, KernelResult
from box_agent.tools.sub_agent_tool import SubAgentTool


@pytest.fixture(autouse=True)
async def _cleanup_background_shells():
    yield
    reg = default_job_registry()
    await reg.cancel_all(cause="shutdown")
    reg.release_completed()


class _DummyHooks:
    hooks: list[Any] = []

    async def fire_agent_start(self, **kwargs: Any) -> None: ...
    async def fire_step_start(self, **kwargs: Any) -> None: ...
    async def fire_llm_response(self, **kwargs: Any) -> None: ...
    async def fire_step_end(self, **kwargs: Any) -> None: ...
    async def fire_done(self, **kwargs: Any) -> None: ...
    async def fire_error(self, **kwargs: Any) -> None: ...
    async def fire_tool_start(self, **kwargs: Any) -> dict[str, Any]:
        return kwargs["arguments"]
    async def fire_tool_result(self, **kwargs: Any) -> tuple[str, str | None]:
        return kwargs["content"], kwargs["error"]


def _reply(content: str = "", tool_calls: list[ToolCall] | None = None) -> LLMResponse:
    return LLMResponse(
        content=content,
        tool_calls=tool_calls,
        finish_reason="tool_calls" if tool_calls else "stop",
    )


class _ScriptedLLM:
    """Minimal scripted LLM implementing LLMPort for loop-level tests."""

    def __init__(self, handler) -> None:
        self._handler = handler
        self.calls: list[list[Message]] = []

    async def generate(self, messages: list[Message], tools: list[Any] | None = None, **kwargs: Any) -> LLMResponse:
        self.calls.append(list(messages))
        result = self._handler(len(self.calls), list(messages), tools or [])
        if asyncio.iscoroutine(result):
            return await result
        return result

    async def generate_stream(self, messages: list[Message], tools: list[Any] | None = None, **kwargs: Any):
        response = await self.generate(messages, tools=tools, **kwargs)
        if response.content:
            yield StreamEvent(type="text", delta=response.content)
        yield StreamEvent(
            type="finish",
            finish_reason=response.finish_reason,
            tool_calls=response.tool_calls,
        )


class _SlowBackgroundTool(Tool):
    """Test double for generic background_capable + parallel handoff tools."""

    background_capable = True
    supports_parallel_handoff = True
    parallel_safe = True

    def __init__(self, *, name: str = "slow_work", fail: bool = False) -> None:
        self._name = name
        self._fail = fail
        self.completed_runs: list[str] = []

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return "Slow test tool that supports explicit background and handoff."

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "tag": {"type": "string"},
                "delay": {"type": "number", "default": 0.05},
                "run_in_background": {"type": "boolean", "default": False},
            },
            "required": ["tag"],
            "additionalProperties": False,
        }

    async def execute(self, tag: str, delay: float = 0.05, run_in_background: bool = False) -> ToolResult:
        await asyncio.sleep(delay)
        self.completed_runs.append(tag)
        if self._fail:
            return ToolResult(success=False, error=f"failed:{tag}")
        return ToolResult(success=True, content=f"done:{tag}")


def _services_for(llm: Any, tools: dict[str, Tool], session_log: SessionLog | None = None) -> KernelServices:
    return KernelServices(
        llm=llm,
        summary_llm=None,
        permission_gateway=None,
        memory_lookup=None,
        memory_extraction=None,
        memory_promotion=None,
        session_store=session_log,
        hook_bus=_DummyHooks(),
        tool_catalog=tools,
        tool_exposure=None,
        tool_result_store=None,
        tool_engine=DefaultToolEngine(tools=tools),
    )


def test_withdrawing_job_notices_preserves_user_steering_and_receipts():
    queue = InjectionManager()
    queue.put_nowait(MessageInjection(InjectionKind.BACKGROUND_JOB, "finished", "job-notice:one"))
    assert queue.item_ready_event.is_set() and not queue.user_steer_event.is_set()
    queue.put_nowait(MessageInjection(InjectionKind.USER_SUPPLEMENT, "continue", "user"))
    queue.begin_run()
    assert queue.cancel("job-notice:one")
    assert queue.item_ready_event.is_set() and queue.user_steer_event.is_set()
    assert queue.cancel("user")
    assert not queue.item_ready_event.is_set() and not queue.user_steer_event.is_set()
    assert queue.terminal_receipts() == [("user", "cancelled")]


def test_legacy_bash_output_and_bash_kill_are_removed():
    assert not hasattr(bash_tool, "BashOutputTool")
    assert not hasattr(bash_tool, "BashKillTool")
    assert set(SubAgentTool.parameters["properties"]) == {"task", "run_in_background"}
    assert "run_in_background" in JupyterSandboxTool.parameters.fget(object.__new__(JupyterSandboxTool))["properties"]


def test_background_examples_keep_foreground_defaults_and_kernel_order():
    bash = BashTool()
    python = object.__new__(JupyterSandboxTool)
    for tool in (bash, python):
        assert "run_in_background=true" in tool.description
        assert tool.parameters["properties"]["run_in_background"]["default"] is False
        assert not tool.is_concurrency_safe({})
    assert "separate calls" in bash.description
    background = bash.parameters["properties"]["run_in_background"]["description"]
    assert "TRUE for independent slow commands" in background
    assert "explicitly sequential" in background
    assert "Wait for completion before using its output or this kernel again" in python.description


def test_registry_from_tool_catalog_reuses_session_and_isolates_children():
    registry = BackgroundJobRegistry(owner_id="session")
    tools = {"job_output": JobOutputTool(), "job_list": JobListTool(job_registry=registry)}
    assert BackgroundJobRegistry.for_run(tools, nested=False) is registry
    child = BackgroundJobRegistry.for_run(tools, nested=True)
    assert child is not None and child is not registry and child is not default_job_registry()
    assert child.default_owner_id == registry.default_owner_id


@pytest.mark.parametrize("version", [1, 2])
async def test_child_job_controls_read_large_results_and_cannot_stop_parent(tmp_path, version):
    from box_agent.agent import Agent

    registry = BackgroundJobRegistry(owner_id="session")
    parent_job = registry.register_job(kind="bash", label="parent")
    controls = [cls(job_registry=registry, process_owner_id="session")
                for cls in (JobListTool, JobOutputTool, JobKillTool)]
    bash = BashTool(workspace_dir=str(tmp_path), process_owner_id="session", job_registry=registry)
    child_ids = []

    def worker(step, messages, tools):
        def invoke(name, **args):
            return _reply(tool_calls=[ToolCall(id=str(step), type="function",
                                               function=FunctionCall(name=name, arguments=args))])

        results = [str(m.content) for m in messages if m.role == "tool"]
        if step == 1:
            assert {t.name for t in controls} <= {t.name for t in tools}
            return invoke("job_kill", job_id=parent_job.job_id)
        if step == 2:
            assert "Job not found" in results[-1]
            return invoke("bash", command=f'''{sys.executable} -c "print('x'*3000)"''', run_in_background=True)
        if step == 3:
            child_ids.append(results[-1].split("ID: ")[1].split()[0])
            return invoke("job_list")
        if step == 4:
            assert child_ids[0] in results[-1] and parent_job.job_id not in results[-1]
            return invoke("job_output", job_id=child_ids[0], wait=True)
        assert results[-1].count("x" * 3000) == 1
        return _reply("verified")

    child = SubAgentTool(llm=_ScriptedLLM(worker), parent_tools={}, workspace_dir=str(tmp_path))
    agent = Agent(llm_client=child._llm, system_prompt="test", tools=[bash, *controls, child],
                  workspace_dir=str(tmp_path), tool_interface_version=version)
    assert all(child._resolve_child_tools()[t.name] is t for t in controls)
    result = await asyncio.wait_for(child.invoke({"task": "Check job output"}), 10)
    assert result.success and result.content == "verified", result.error
    assert registry.list_jobs() == [parent_job] and parent_job.is_active
    registry.settle(parent_job.job_id, status="completed", cause="producer")


@pytest.mark.asyncio
async def test_bash_background_lifecycle_with_job_tools_and_owner_fence(tmp_path: Path):
    registry = BackgroundJobRegistry(owner_id="sess-a", max_concurrent_jobs=2)
    bash = BashTool(workspace_dir=str(tmp_path), process_owner_id="sess-a", job_registry=registry)
    job_output = JobOutputTool(job_registry=registry, process_owner_id="sess-a")
    job_list = JobListTool(job_registry=registry, process_owner_id="sess-a")
    job_kill = JobKillTool(job_registry=registry, process_owner_id="sess-a")
    foreign_output = JobOutputTool(job_registry=registry, process_owner_id="sess-b")
    foreign_kill = JobKillTool(job_registry=registry, process_owner_id="sess-b")

    try:
        start = await bash.execute(
            command=f"{sys.executable} -u -c \"import time; print('hello-job', flush=True); time.sleep(0.15); print('bye-job', flush=True)\"",
            run_in_background=True,
        )
        assert start.success
        job_id = start.raw_output["job_id"]
        assert job_id.startswith("bash-")

        # Owner fence rejects foreign session without revealing existence.
        denied_out = await foreign_output.execute(job_id=job_id)
        assert not denied_out.success
        assert denied_out.raw_output["code"] == "JOB_NOT_FOUND"
        denied_kill = await foreign_kill.execute(job_id=job_id)
        assert not denied_kill.success
        assert denied_kill.raw_output["code"] == "JOB_NOT_FOUND"

        listed = await job_list.execute()
        assert listed.success
        assert job_id in listed.content
        assert "(turn)" not in listed.content
        assert "lifetime" not in listed.raw_output["jobs"][0]

        out = await job_output.execute(job_id=job_id, wait=True, timeout_ms=5000)
        assert out.success
        assert "hello-job" in out.content
        assert "bye-job" in out.content
        assert "status: completed" in out.content

        listed = await job_list.execute()
        assert "(turn)" not in listed.content and "producer" not in listed.content
        summary, = listed.raw_output["jobs"]
        assert set(summary) == {"jobId", "kind", "label", "status", "startedAt", "finishedAt", "exitCode"}
        assert summary["status"] == "completed" and summary["exitCode"] == 0
        assert out.raw_output["job"]["cause"] == "producer"

        # Killing an already finished job succeeds cleanly.
        killed = await job_kill.execute(job_id=job_id)
        assert killed.success
        assert "already finished" in killed.content
        for result in (out, killed):
            assert "lifetime" not in result.content and "lifetime" not in result.raw_output["job"]
    finally:
        await registry.cancel_all(cause="shutdown")


@pytest.mark.asyncio
async def test_bash_foreground_timeout_promotes_to_background_job(tmp_path: Path):
    registry = BackgroundJobRegistry(owner_id="sess-promote")
    bash = BashTool(
        workspace_dir=str(tmp_path),
        process_owner_id="sess-promote",
        job_registry=registry,
        default_timeout_seconds=1,
    )
    job_output = JobOutputTool(job_registry=registry, process_owner_id="sess-promote")

    try:
        res = await bash.execute(
            command=f"{sys.executable} -u -c \"import time; print('part1', flush=True); time.sleep(1.5); print('part2', flush=True)\"",
        )
        assert res.success
        assert res.raw_output["code"] == "BACKGROUND_JOB_PROMOTED"
        assert "lifetime" not in res.raw_output and "lifetime" not in res.content
        job_id = res.raw_output["job_id"]
        assert "part1" in res.stdout

        # Promoted process stays alive and delivers remaining output on completion.
        done = await job_output.execute(job_id=job_id, wait=True, timeout_ms=5000)
        assert done.success
        assert "part2" in done.content
        assert "status: completed" in done.content
    finally:
        await registry.cancel_all(cause="shutdown")


@pytest.mark.asyncio
@pytest.mark.parametrize("waiting, with_service", [
    ("Waiting for the background job to finish.", False), ("", False),
    ("Still waiting for the output " * 24, False), ("", True),
], ids=["text", "empty", "suspected-truncation", "with-service"])
async def test_turn_stays_open_for_turn_job_and_delivers_completion_notice(tmp_path: Path, waiting, with_service):
    registry = BackgroundJobRegistry(owner_id="sess-park")
    bash = BashTool(workspace_dir=str(tmp_path), process_owner_id="sess-park", job_registry=registry)
    tools: dict[str, Tool] = {
        "bash": bash,
        "job_output": JobOutputTool(job_registry=registry, process_owner_id="sess-park"),
        "job_list": JobListTool(job_registry=registry, process_owner_id="sess-park"),
        "job_kill": JobKillTool(job_registry=registry, process_owner_id="sess-park"),
    }
    inject_queue = InjectionManager()

    def llm_handler(step: int, messages: list[Message], _tools: list[Any]) -> LLMResponse:
        if step == 1:
            if with_service:
                registry.register_job(kind="bash", service=True, label="preview")
            return _reply(
                content="Starting background check.",
                tool_calls=[
                    ToolCall(
                        type="function",
                        id="call-bg-1",
                        function=FunctionCall(
                            name="bash",
                            arguments={
                                "command": f"{sys.executable} -u -c \"import time; time.sleep(0.25); print('bg-finished-ok', flush=True)\"",
                                "run_in_background": True,
                            },
                        ),
                    )
                ],
            )
        if step == 2:
            # Model returns plain text while the turn-scoped job is still running.
            # Loop must park rather than ending the turn!
            return _reply(content=waiting)
        assert step == 3
        notices = [
            m.content for m in messages
            if m.source == "runtime" and "<background_job_update>" in str(m.content)
        ]
        assert notices, f"Expected background_job_update notice in messages: {messages}"
        assert "bg-finished-ok" in notices[-1]
        assert registry.has_active_turn_jobs() == with_service
        assert not registry.has_blocking_turn_jobs()
        return _reply(content="Background job finished with bg-finished-ok.")

    llm = _ScriptedLLM(llm_handler)
    messages = [
        Message(role="system", content="System prompt"),
        Message(role="user", content="Run a background job and summarize the result."),
    ]
    events = await asyncio.wait_for(_collect_events(run_agent_loop(
        _services=_services_for(llm, tools), messages=messages, workspace_dir=str(tmp_path),
        inject_queue=inject_queue, max_steps=6, completion_checks_enabled=False,
    )), timeout=5)

    done = [e for e in events if isinstance(e, DoneEvent)][-1]
    assert done.stop_reason == StopReason.END_TURN
    assert "bg-finished-ok" in done.final_content
    assert len(llm.calls) == 3
    assert not registry.has_active_turn_jobs()
    # Internal job notice must never leak into user-visible terminal receipts.
    inject_queue.end_run()
    assert inject_queue.terminal_receipts() == []


@pytest.mark.parametrize("mode", ["turn", "runtime", "mixed", "worker"])
async def test_wait_guidance_distinguishes_service_readiness_from_job_completion(tmp_path, mode):
    registry = BackgroundJobRegistry()
    tools = {"job_output": JobOutputTool(job_registry=registry)}

    def respond(step, messages, _tools):
        if step == 1:
            registry.register_job(
                kind="bash", label="target", job_id="target", service=mode != "worker",
                lifetime="runtime" if mode == "runtime" else "turn",
            )
            if mode == "mixed":
                registry.register_job(kind="bash", label="export")
        if step <= 3:
            return _reply(tool_calls=[ToolCall(
                type="function", id=f"poll-{step}",
                function=FunctionCall(name="job_output", arguments={"job_id": "target"}),
            )])
        for job in registry.blocking_turn_jobs():
            registry.settle(job.job_id, status="completed", cause="producer")
        return _reply(content="Done.")

    llm = _ScriptedLLM(respond)
    try:
        events = await asyncio.wait_for(_collect_events(run_agent_loop(
            _services=_services_for(llm, tools), messages=[Message(role="user", content="Check progress.")],
            workspace_dir=str(tmp_path),
        )), timeout=3)
        assert events[-1].stop_reason == StopReason.END_TURN
        notice = llm.calls[3][-1].content
        assert "结果没有变化" in notice
        if mode == "worker":
            assert "自动唤醒" in notice
        else:
            assert "自动唤醒" not in notice and "停止调用工具" not in notice
            assert "服务" in notice and "job_output" in notice and "端口" in notice
            if mode == "mixed":
                assert "普通后台任务完成后会自动通知" in notice
    finally:
        await registry.cancel_all(cause="shutdown")


@pytest.mark.parametrize("explicit_stop", [False, True])
async def test_preview_service_allows_empty_reply_recovery_and_cleanup(tmp_path, explicit_stop):
    registry = BackgroundJobRegistry()
    tools = {
        "bash": BashTool(workspace_dir=str(tmp_path), job_registry=registry),
        "job_output": JobOutputTool(job_registry=registry),
        "job_kill": JobKillTool(job_registry=registry),
    }
    (tmp_path / "index.html").write_text("preview-ready")

    async def respond(step, messages, _tools):
        def call(name, **arguments):
            return _reply(tool_calls=[ToolCall(
                type="function", id=f"call-{step}", function=FunctionCall(name=name, arguments=arguments),
            )])

        if step == 1:
            prefix = "& " if tools["bash"].shell_name == "PowerShell" else ""
            return call("bash", command=f'{prefix}"{sys.executable}" -u -m http.server 0 --bind 127.0.0.1',
                        run_in_background=True, service=True)
        job, = registry.list_jobs()
        if step == 2:
            while job.is_active and not job.output.size:
                await asyncio.sleep(0.01)
            return call("job_output", job_id=job.job_id, wait=True, timeout_ms=50)
        if step == 3:
            assert "Serving HTTP" in messages[-1].content
            return _reply()
        if step == 4:
            assert job.is_active and job.service and job.lifetime == "turn"
            assert registry.has_active_turn_jobs() and not registry.has_blocking_turn_jobs()
            assert job.summary()["service"] is True
            assert messages[-1].source == "runtime"
            assert "no visible final answer" in messages[-1].content
            output = next(m.content for m in messages if m.name == "job_output")
            port = int(output.split(" port ")[1].split()[0])
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            try:
                writer.write(b"GET / HTTP/1.0\r\n\r\n")
                await writer.drain()
                assert b"preview-ready" in await reader.read()
            finally:
                writer.close()
                await writer.wait_closed()
            if explicit_stop:
                return call("job_kill", job_id=job.job_id, reason="Preview verified")
        else:
            assert step == 5 and not job.is_active
        return _reply(content="Preview verified.")

    llm = _ScriptedLLM(respond)
    try:
        events = await asyncio.wait_for(_collect_events(run_agent_loop(
            _services=_services_for(llm, tools), messages=[Message(role="user", content="Check the preview")],
            workspace_dir=str(tmp_path), completion_checks_enabled=False,
        )), timeout=5)
        assert events[-1].stop_reason == StopReason.END_TURN
        assert len(llm.calls) == (5 if explicit_stop else 4)
        job, = registry.list_jobs()
        assert not job.is_live and job.process.returncode is not None
        assert job.cause == ("model_kill" if explicit_stop else "session_end")
    finally:
        await registry.cancel_all(cause="shutdown")


async def test_service_early_exit_still_reports_failure(tmp_path):
    registry = BackgroundJobRegistry()
    queue = InjectionManager()
    registry.bind_run(inject_queue=queue)
    bash = BashTool(workspace_dir=str(tmp_path), job_registry=registry)
    try:
        result = await bash.execute(command="exit 7", run_in_background=True, service=True)
        assert result.success and result.raw_output["service"] is True
        job = registry.get(result.raw_output["job_id"])
        await asyncio.wait_for(job._finished.wait(), 3)
        assert job.status == "failed" and job.exit_code == 7
        notice = queue.get_nowait()
        assert notice.kind == InjectionKind.BACKGROUND_JOB
        assert job.job_id in notice.content and "failed" in notice.content
        assert queue.empty()
    finally:
        await registry.cancel_all(cause="shutdown")


@pytest.mark.parametrize("mode", ["bash", "promoted", "python", "python-preview", "spilled"])
@pytest.mark.parametrize("wait", [False, True])
async def test_background_script_reports_artifact_and_observes_result_once(tmp_path, monkeypatch, mode, wait):
    from box_agent.tools.engine.budget import ToolBudgetState
    from box_agent.tool_result_storage import ToolResultStorage

    registry = BackgroundJobRegistry()
    if mode in {"python", "python-preview"}:
        tool = JupyterSandboxTool(workspace_dir=str(tmp_path), job_registry=registry)
        monkeypatch.setitem(tool._sessions, tool._session_key("artifact"), SimpleNamespace(is_alive=lambda: True, workspace=tmp_path))
        monkeypatch.setattr(tool, "_get_sandbox_env", lambda: SimpleNamespace(ensure_ready=lambda **kw: asyncio.sleep(0)))

        async def execute(*args):
            (tmp_path / "out.csv").write_text("data")
            if mode == "python-preview":
                from box_agent.tools.output_capture import bound_output_text

                output = bound_output_text("x" * 70_000 + "\n[out.csv]\n", tmp_path / ".box-agent", with_reference=True)
                return KernelResult(ExecutionStatus.COMPLETED, output, [])
            return KernelResult(ExecutionStatus.COMPLETED, "", [])

        monkeypatch.setattr(tool, "_execute_owned_code", execute)
        arguments = {"code": "save()", "session_id": "artifact", "run_in_background": True}
    else:
        tool = BashTool(workspace_dir=str(tmp_path), job_registry=registry)
        if mode == "promoted":
            tool.default_timeout_seconds = .05
        code = "import time; time.sleep(.2); open('out.csv','w').write('data'); print('[out.csv]')"
        if mode == "spilled":
            code = f"print('a'*150000); {code}; print('b'*150000)"
        arguments = {"command": f'"{sys.executable}" -c "{code}"', "run_in_background": mode != "promoted"}
    tools = {tool.name: tool, "job_output": JobOutputTool(job_registry=registry)}
    observed = []
    observe = ToolBudgetState.observe_completed_call

    def record(self, name, arguments, result, **kwargs):
        if name == tool.name:
            observed.append(result.content)
        return observe(self, name, arguments, result, **kwargs)

    monkeypatch.setattr(ToolBudgetState, "observe_completed_call", record)

    def respond(step, messages, _tools):
        if step == 1:
            return _reply(tool_calls=[ToolCall(type="function", id="producer",
                                               function=FunctionCall(name=tool.name, arguments=arguments))])
        if wait and step in (2, 3):
            return _reply(tool_calls=[ToolCall(type="function", id=f"read-{step}", function=FunctionCall(
                name="job_output", arguments={"job_id": registry.list_jobs()[0].job_id, "wait": True},
            ))])
        return _reply(content="Done.")

    services = replace(_services_for(_ScriptedLLM(respond), tools), tool_result_store=ToolResultStorage(tmp_path))
    events = await _collect_events(run_agent_loop(
        _services=services, messages=[Message(role="user", content="Create CSV")],
        workspace_dir=str(tmp_path), max_steps=5, completion_checks_enabled=False, artifact_detection_enabled=True,
    ))
    assert events[-1].stop_reason == StopReason.END_TURN
    assert registry.list_jobs()[0].status == "completed"
    assert [(e.tool_call_id, e.filename) for e in events if isinstance(e, ArtifactEvent)] == [("producer", "out.csv")]
    if mode == "python-preview":
        assert len(observed) == 1 and observed[0].count("[out.csv]") == 1
        assert "Full output saved to:" in observed[0]
    elif mode == "spilled":
        assert len(observed) == 1 and "[out.csv]" not in observed[0]
        if wait:
            assert next(tmp_path.rglob("job-*.txt")).read_text().count("[out.csv]") == 1
    else:
        assert observed == ["[out.csv]"]
    registry.release_completed()


@pytest.mark.asyncio
async def test_background_failures_count_once_per_finished_command_despite_polling(tmp_path):
    registry = BackgroundJobRegistry()
    tools = {"bash": BashTool(workspace_dir=str(tmp_path), job_registry=registry),
             "job_output": JobOutputTool(job_registry=registry)}
    notices = []

    def respond(step, messages, _tools):
        notices[:] = [m.content for m in messages if "同一命令近期三次失败" in str(m.content)]
        if step > 9:
            return _reply(content="Retry with different arguments.")
        if (step - 1) % 3 == 0:
            assert not notices
            name = "bash"
            args = {"command": "echo invalid; exit 1", "run_in_background": True}
        else:
            name = "job_output"
            args = {"job_id": registry.list_jobs()[-1].job_id, "wait": True}
        return _reply(tool_calls=[ToolCall(type="function", id=f"call-{step}",
                                           function=FunctionCall(name=name, arguments=args))])

    events = await _collect_events(run_agent_loop(
        _services=_services_for(_ScriptedLLM(respond), tools), messages=[Message(role="user", content="Check")],
        workspace_dir=str(tmp_path), max_steps=12, completion_checks_enabled=False,
    ))
    assert events[-1].stop_reason == StopReason.END_TURN
    assert [job.status for job in registry.list_jobs()] == ["failed"] * 3
    assert len(notices) == 1
    registry.release_completed()


@pytest.mark.asyncio
async def test_nested_bash_cannot_leave_a_service_in_a_disposable_registry(tmp_path):
    tool = BashTool(workspace_dir=str(tmp_path), job_registry=BackgroundJobRegistry())
    nested = BackgroundJobRegistry()
    result = await tool.invoke(
        {"command": "echo leaked > unexpected", "run_in_background": True, "lifetime": "runtime"},
        context=ToolInvocationContext(job_registry=nested),
    )
    assert result.raw_output["code"] == "BACKGROUND_NOT_SUPPORTED"
    assert not nested.list_jobs() and not (tmp_path / "unexpected").exists()
    assert (await tool.execute("echo ok")).success


@pytest.mark.asyncio
async def test_runtime_job_does_not_block_turn_completion(tmp_path: Path):
    registry = BackgroundJobRegistry(owner_id="sess-runtime")
    job = registry.register_job(kind="service", label="host", lifetime=BASH_LIFETIME_RUNTIME)
    tools = {"job_list": JobListTool(job_registry=registry)}
    try:
        events = await asyncio.wait_for(_collect_events(run_agent_loop(
            _services=_services_for(_ScriptedLLM(lambda *_: _reply(content="done")), tools),
            messages=[Message(role="user", content="Go")],
            workspace_dir=str(tmp_path), max_steps=3, completion_checks_enabled=False,
        )), timeout=3)
        assert any(isinstance(event, DoneEvent) for event in events)
        assert job.is_active
    finally:
        await registry.cancel_all(cause="shutdown")


@pytest.mark.asyncio
async def test_steering_wakes_parked_turn_without_killing_job_and_releases_job_output_wait(tmp_path: Path):
    registry = BackgroundJobRegistry(owner_id="sess-steer")
    bash = BashTool(workspace_dir=str(tmp_path), process_owner_id="sess-steer", job_registry=registry)
    job_output = JobOutputTool(job_registry=registry, process_owner_id="sess-steer")
    job_kill = JobKillTool(job_registry=registry, process_owner_id="sess-steer")
    tools: dict[str, Tool] = {
        "bash": bash,
        "job_output": job_output,
        "job_list": JobListTool(job_registry=registry, process_owner_id="sess-steer"),
        "job_kill": job_kill,
    }
    inject_queue = InjectionManager()
    started_job_id: list[str] = []

    async def send_steer_soon() -> None:
        await asyncio.sleep(0.15)
        inject_queue.submit(
            MessageInjection(
                kind=InjectionKind.USER_SUPPLEMENT,
                content="Stop waiting and cancel the job.",
                injection_id="steer-1",
                user_visible=True,
            )
        )

    def llm_handler(step: int, messages: list[Message], _tools: list[Any]) -> LLMResponse:
        if step == 1:
            return _reply(
                content="",
                tool_calls=[
                    ToolCall(
                        type="function",
                        id="call-long",
                        function=FunctionCall(
                            name="bash",
                            arguments={
                                "command": f"{sys.executable} -u -c \"import time; time.sleep(15)\"",
                                "run_in_background": True,
                            },
                        ),
                    )
                ],
            )
        if step == 2:
            tool_msg = next(m for m in messages if m.role == "tool")
            jid = tool_msg.content.split("Background job started with ID: ")[1].splitlines()[0].strip()
            started_job_id.append(jid)
            asyncio.create_task(send_steer_soon())
            return _reply(content="Waiting for job...")
        if step == 3:
            # Woken immediately by user steer while job is STILL running!
            assert registry.get(started_job_id[0], "sess-steer").is_active
            return _reply(
                content="Cancelling as requested.",
                tool_calls=[
                    ToolCall(
                        type="function",
                        id="call-kill",
                        function=FunctionCall(
                            name="job_kill",
                            arguments={"job_id": started_job_id[0], "reason": "user requested"},
                        ),
                    )
                ],
            )
        return _reply(content="Cancelled the background job.")

    llm = _ScriptedLLM(llm_handler)
    messages = [
        Message(role="system", content="System"),
        Message(role="user", content="Run a long job."),
    ]
    try:
        events = await asyncio.wait_for(
            _collect_events(
                run_agent_loop(
                    _services=_services_for(llm, tools),
                    messages=messages,
                    workspace_dir=str(tmp_path),
                    inject_queue=inject_queue,
                    max_steps=6,
                    completion_checks_enabled=False,
                )
            ),
            timeout=4.0,
        )
        done = [e for e in events if isinstance(e, DoneEvent)][-1]
        assert done.stop_reason == StopReason.END_TURN
        assert len(llm.calls) == 4
        steer = next(e for e in events if isinstance(e, InjectedMessageEvent) and e.injection_id == "steer-1")
        assert not steer.after_answer

        # Also verify job_output(wait=true) returns early on user steer without killing job.
        q2 = InjectionManager()
        registry.bind_run(inject_queue=q2)
        start2 = await bash.execute(
            command=f"{sys.executable} -u -c \"import time; time.sleep(15)\"",
            run_in_background=True,
        )
        jid2 = start2.raw_output["job_id"]

        async def steer_wait() -> None:
            await asyncio.sleep(0.1)
            q2.submit(
                MessageInjection(
                    kind=InjectionKind.USER_SUPPLEMENT,
                    content="Hey!",
                    injection_id="steer-2",
                    user_visible=True,
                )
            )

        asyncio.create_task(steer_wait())
        waited = await asyncio.wait_for(
            job_output.execute(job_id=jid2, wait=True, timeout_ms=10_000),
            timeout=2.0,
        )
        assert waited.success
        assert "user steered" in waited.content
        assert registry.get(jid2, "sess-steer").is_active
    finally:
        await registry.cancel_all(cause="shutdown")


@pytest.mark.asyncio
async def test_generic_background_capable_tool_explicit_and_failure_isolation(tmp_path: Path):
    registry = BackgroundJobRegistry(owner_id="sess-gen")
    ok_tool = _SlowBackgroundTool(name="slow_ok", fail=False)
    fail_tool = _SlowBackgroundTool(name="slow_fail", fail=True)
    tools: dict[str, Tool] = {
        "slow_ok": ok_tool,
        "slow_fail": fail_tool,
        "job_output": JobOutputTool(job_registry=registry, process_owner_id="sess-gen"),
        "job_list": JobListTool(job_registry=registry, process_owner_id="sess-gen"),
        "job_kill": JobKillTool(job_registry=registry, process_owner_id="sess-gen"),
    }

    def llm_handler(step: int, messages: list[Message], _tools: list[Any]) -> LLMResponse:
        if step == 1:
            return _reply(
                content="",
                tool_calls=[
                    ToolCall(
                        type="function",
                        id="c1",
                        function=FunctionCall(
                            name="slow_ok",
                            arguments={"tag": "alpha", "delay": 0.12, "run_in_background": True},
                        ),
                    ),
                    ToolCall(
                        type="function",
                        id="c2",
                        function=FunctionCall(
                            name="slow_fail",
                            arguments={"tag": "beta", "delay": 0.12, "run_in_background": True},
                        ),
                    ),
                ],
            )
        if step == 2:
            return _reply(content="Both jobs launched; waiting for completion.")
        runtime_texts = "\n".join(
            str(m.content) for m in messages if m.source == "runtime"
        )
        assert "done:alpha" in runtime_texts
        assert "failed:beta" in runtime_texts
        return _reply(content="Alpha succeeded, beta failed; continuing cleanly.")

    llm = _ScriptedLLM(llm_handler)
    messages = [
        Message(role="system", content="System"),
        Message(role="user", content="Run alpha and beta in background."),
    ]
    events = await _collect_events(
        run_agent_loop(
            _services=_services_for(llm, tools),
            messages=messages,
            workspace_dir=str(tmp_path),
            max_steps=6,
            completion_checks_enabled=False,
        )
    )
    done = [e for e in events if isinstance(e, DoneEvent)][-1]
    assert done.stop_reason == StopReason.END_TURN
    assert "Alpha succeeded" in done.final_content
    # Both completed in the coalesce window so it took only 3 LLM calls total.
    assert len(llm.calls) == 3


@pytest.mark.asyncio
async def test_parallel_batch_timeout_adopts_handoff_tool_without_cancelling(tmp_path: Path):
    registry = BackgroundJobRegistry(owner_id="sess-adopt")
    slow = _SlowBackgroundTool(name="slow_handoff", fail=False)
    tools: dict[str, Tool] = {
        "slow_handoff": slow,
        "job_output": JobOutputTool(job_registry=registry, process_owner_id="sess-adopt"),
        "job_list": JobListTool(job_registry=registry, process_owner_id="sess-adopt"),
        "job_kill": JobKillTool(job_registry=registry, process_owner_id="sess-adopt"),
    }

    def llm_handler(step: int, messages: list[Message], _tools: list[Any]) -> LLMResponse:
        if step == 1:
            return _reply(
                content="",
                tool_calls=[
                    ToolCall(
                        type="function",
                        id="c-adopt",
                        function=FunctionCall(
                            name="slow_handoff",
                            arguments={"tag": "promoted-item", "delay": 0.35},
                        ),
                    )
                ],
            )
        if step == 2:
            tool_msg = next(m for m in messages if m.role == "tool")
            assert "moved to background job" in tool_msg.content
            return _reply(content="Tool promoted to background; waiting.")
        runtime_texts = "\n".join(str(m.content) for m in messages if m.source == "runtime")
        assert "done:promoted-item" in runtime_texts
        return _reply(content="Received promoted-item completion.")

    llm = _ScriptedLLM(llm_handler)
    messages = [
        Message(role="system", content="System"),
        Message(role="user", content="Run slow handoff."),
    ]
    events = await _collect_events(
        run_agent_loop(
            _services=_services_for(llm, tools),
            messages=messages,
            workspace_dir=str(tmp_path),
            parallel_tool_timeout_seconds=0.1,
            max_steps=6,
            completion_checks_enabled=False,
        )
    )
    done = [e for e in events if isinstance(e, DoneEvent)][-1]
    assert done.stop_reason == StopReason.END_TURN
    assert slow.completed_runs == ["promoted-item"]
    assert "Received promoted-item completion." in done.final_content


@pytest.mark.asyncio
async def test_session_log_persists_job_events_and_marks_unsettled_lost_on_resume(tmp_path: Path, monkeypatch):
    log_root = tmp_path / "sessions"
    session_log = SessionLog.create(
        session_id="sess-log-jobs",
        cwd=str(tmp_path),
        root=log_root,
    )
    try:
        with monkeypatch.context() as patch:
            patch.setattr(session_log, "_active_events", lambda: pytest.fail("no jobs to scan"))
            assert not session_log.unnotified_lost_jobs()
        registry = BackgroundJobRegistry(owner_id="sess-log-jobs")
        registry.bind_run(session_log=session_log, turn_id="turn-1")
        # Optional diagnostics can fill their queue, but the job fact is required.
        for _ in range(64):
            session_log.stage_ignorable("input/context", {})
        job = registry.register_job(
            kind="bash",
            label="pytest -q",
            owner_id="sess-log-jobs",
            lifetime=BASH_LIFETIME_TURN,
            origin_call_id="call-1",
        )
        session_log.flush()
    finally:
        session_log.close()

    # Reopen after simulated crash: prepare_resume marks unsettled job as lost (never re-run).
    reopened = SessionLog.open(session_id="sess-log-jobs", cwd=str(tmp_path), root=log_root)
    try:
        registered, = reopened.events_of_type("job/registered")
        assert registered["ignorable"] is True
        appended = reopened.prepare_resume()
        lost_events = [e for e in appended if e["type"] == "job/settled" and e["data"]["status"] == "lost"]
        assert len(lost_events) == 1
        assert lost_events[0]["data"]["job_id"] == job.job_id
        assert lost_events[0]["data"]["cause"] == "interrupted"

        unnotified = reopened.unnotified_lost_jobs()
        assert len(unnotified) == 1
        assert unnotified[0]["job_id"] == job.job_id

        # Resumed turn surfaces the lost job notice once and records job/notice.
        seen_lost: list[str] = []

        def llm_handler(step: int, messages: list[Message], _tools: list[Any]) -> LLMResponse:
            for msg in messages:
                if msg.source == "runtime" and job.job_id in str(msg.content) and "[status: lost]" in str(msg.content):
                    seen_lost.append(str(msg.content))
            return _reply(content="Acknowledged lost job.")

        llm = _ScriptedLLM(llm_handler)
        reg2 = BackgroundJobRegistry(owner_id="sess-log-jobs")
        tools: dict[str, Tool] = {
            "job_list": JobListTool(job_registry=reg2, process_owner_id="sess-log-jobs"),
        }
        messages = [
            Message(role="system", content="System"),
            Message(role="user", content="Continue after restart."),
        ]
        await _collect_events(
            run_agent_loop(
                _services=_services_for(llm, tools, session_log=reopened),
                messages=messages,
                workspace_dir=str(tmp_path),
                session_turn=2,
                max_steps=3,
                completion_checks_enabled=False,
            )
        )
        assert seen_lost
        assert reopened.unnotified_lost_jobs() == []
    finally:
        reopened.close()

    # An older reader knows no job events. It must still be able to continue the session.
    import box_agent.session_log as logs
    with monkeypatch.context() as patch:
        patch.setattr(logs, "KNOWN_EVENT_TYPES", {t for t in logs.KNOWN_EVENT_TYPES if not t.startswith("job/")})
        old = SessionLog.open(session_id="sess-log-jobs", cwd=str(tmp_path), root=log_root)
        try:
            old.append("session/end-seed", {})
            old.flush()
        finally:
            old.close()
    restored = SessionLog.open(session_id="sess-log-jobs", cwd=str(tmp_path), root=log_root)
    try:
        assert not restored.repair_unsettled_jobs()
        assert not restored.unnotified_lost_jobs()
        assert len(list(restored.events_of_type("job/notice"))) == 1
    finally:
        restored.close()


@pytest.mark.asyncio
async def test_execute_code_kernel_busy_guard_prevents_concurrent_corruption(tmp_path: Path):
    tool = JupyterSandboxTool(workspace_dir=str(tmp_path), process_owner_id="sess-jup")
    session_key = tool._session_key("k1")
    tool._busy_kernels.add(session_key)
    try:
        # Provide a minimal stub session so execute reaches the busy guard without booting a real kernel.
        class _AliveStub:
            def is_alive(self) -> bool:
                return True

        tool._sessions[session_key] = _AliveStub()  # type: ignore[assignment]
        tool._get_sandbox_env = lambda: type(  # type: ignore[method-assign]
            "_Env", (), {"ensure_ready": staticmethod(lambda **_kw: asyncio.sleep(0))}
        )()
        res = await tool.execute(code="print(1)", session_id="k1")
        assert not res.success
        assert res.raw_output["code"] == "KERNEL_BUSY"
    finally:
        tool._busy_kernels.discard(session_key)
        tool._sessions.pop(session_key, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["explicit", "handoff", "bash", "suppress"])
async def test_background_result_hook_precedes_notification_and_read(tmp_path, mode):
    from box_agent.hooks import HookBus
    from box_agent.kernel.hook_types import ResultTextDecision
    from box_agent.plugins.hooks import HookOwner, HookSpec

    registry = BackgroundJobRegistry()
    tool = (BashTool(workspace_dir=str(tmp_path), job_registry=registry)
            if mode == "bash" else _SlowBackgroundTool())
    tools = {tool.name: tool, "job_output": JobOutputTool(job_registry=registry)}
    seen = []
    bus = HookBus()

    async def replace_result(ctx):
        if "done:original" in ctx.payload["content"]:
            seen.append((ctx.tool_call_id, ctx.payload["tool_name"]))
            if mode == "suppress":
                return ResultTextDecision.suppress("test")
            return ResultTextDecision.replace("processed")
        return ResultTextDecision.keep()

    bus.register(HookSpec("replace", ("tool.after_execution",), "result_text", replace_result),
                 HookOwner("fixture.plugin", "1.0.0", "plugin:fixture.plugin", bus.context.run_id))
    bus.freeze()

    def handler(step, messages, _tools):
        if step == 1:
            args = ({"command": "printf done:; printf original"} if mode == "bash"
                    else {"tag": "original", "delay": .2})
            return _reply(tool_calls=[ToolCall(type="function", id="origin", function=FunctionCall(
                name=tool.name, arguments={**args, "run_in_background": mode != "handoff"},
            ))])
        return _reply(content="done")

    llm = _ScriptedLLM(handler)
    services = replace(_services_for(llm, tools), hook_dispatch=bus, hook_context=bus.context)
    try:
        await _collect_events(run_agent_loop(
            _services=services, messages=[Message(role="user", content="run")],
            workspace_dir=str(tmp_path), parallel_tool_timeout_seconds=.05,
            max_steps=5, completion_checks_enabled=False,
        ))
        notices = [m.content for m in llm.calls[-1] if m.source == "runtime" and "background_job_update" in m.content]
        assert len(notices) == 1 and "done:original" not in notices[0]
        if mode != "suppress":
            assert "processed" in notices[0]
        assert "authoritative runtime" not in notices[0]
        assert seen == [("origin", tool.name)]
        job, = registry.list_jobs()
        output = (await registry.read_output(job.job_id)).output
        assert "done:original" not in output
        if mode != "suppress":
            assert output == ("" if mode == "bash" else "processed")
    finally:
        await registry.cancel_all()
        await bus.close()


@pytest.mark.asyncio
async def test_pending_notice_withdrawn_by_job_output_without_losing_output():
    registry = BackgroundJobRegistry(owner_id="sess-dedupe")
    q = InjectionManager()
    registry.bind_run(inject_queue=q)

    job = registry.register_job(kind="bash", label="echo hi", owner_id="sess-dedupe")
    job.append_output(b"important-line\n")
    registry.settle(job.job_id, status="completed", cause="producer", exit_code=0)

    # Notice was queued into InjectionManager.
    assert not q.empty()

    # Model calls job_output before the next step drains the notice.
    res = await registry.read_output(job.job_id, owner_id="sess-dedupe")
    assert "important-line" in res.output
    # Notice was withdrawn so it will not be delivered a second time.
    assert q.empty()


@pytest.mark.asyncio
async def test_user_kill_notifies_model_while_model_kill_is_silent():
    registry = BackgroundJobRegistry(owner_id="sess-kill")
    q = InjectionManager()
    registry.bind_run(inject_queue=q)

    j_model = registry.register_job(kind="bash", label="cmd1", owner_id="sess-kill")
    await registry.kill(j_model.job_id, owner_id="sess-kill", cause="model_kill")
    assert q.empty()

    j_user = registry.register_job(kind="bash", label="cmd2", owner_id="sess-kill")
    await registry.kill(j_user.job_id, owner_id="sess-kill", cause="user_kill", reason="cancelled by user")
    assert not q.empty()
    item = q.get_nowait()
    assert "cancelled by user" in item.content


@pytest.mark.asyncio
async def test_run_control_cancel_stops_parked_turn_and_cancels_turn_jobs(tmp_path: Path):
    registry = BackgroundJobRegistry(owner_id="sess-cancel")
    bash = BashTool(workspace_dir=str(tmp_path), process_owner_id="sess-cancel", job_registry=registry)
    tools: dict[str, Tool] = {
        "bash": bash,
        "job_output": JobOutputTool(job_registry=registry, process_owner_id="sess-cancel"),
        "job_list": JobListTool(job_registry=registry, process_owner_id="sess-cancel"),
        "job_kill": JobKillTool(job_registry=registry, process_owner_id="sess-cancel"),
    }
    control = RunControl()

    def llm_handler(step: int, _messages: list[Message], _tools: list[Any]) -> LLMResponse:
        if step == 1:
            return _reply(
                content="",
                tool_calls=[
                    ToolCall(
                        type="function",
                        id="c-cancel-1",
                        function=FunctionCall(
                            name="bash",
                            arguments={
                                "command": f"{sys.executable} -u -c \"import time; time.sleep(20)\"",
                                "run_in_background": True,
                            },
                        ),
                    )
                ],
            )
        asyncio.get_running_loop().call_later(0.15, control.request_cancel)
        return _reply(content="Waiting on turn job...")

    llm = _ScriptedLLM(llm_handler)
    messages = [
        Message(role="system", content="System"),
        Message(role="user", content="Run job then cancel."),
    ]
    try:
        events = await asyncio.wait_for(
            _collect_events(
                AgentLoopKernel(
                    _services=_services_for(llm, tools),
                    messages=messages,
                    workspace_dir=str(tmp_path),
                    is_cancelled=lambda: control.cancelled,
                    run_control=control,
                    max_steps=4,
                    completion_checks_enabled=False,
                ).run()
            ),
            timeout=4.0,
        )
        done = [e for e in events if isinstance(e, DoneEvent)][-1]
        assert done.stop_reason == StopReason.CANCELLED
        assert not registry.has_active_turn_jobs("sess-cancel")
    finally:
        await registry.cancel_all(cause="shutdown")


@pytest.mark.asyncio
async def test_parallel_sub_agent_batch_timeout_promotes_to_background_without_wrapup(tmp_path: Path):
    """Parallel batch timeout adopts a sub_agent-like tool to background instead of stopping for wrap-up."""
    from unittest.mock import AsyncMock

    from box_agent.tools.base import current_parallel_tool_window
    from box_agent.tools.billing import confirmation, confirm_billing

    saw_parallel_window: list[bool] = []
    started_slow = asyncio.Event()
    release_slow = asyncio.Event()

    class _ParallelSubAgentLikeTool(Tool):
        parallel_safe = True
        supports_parallel_handoff = True
        background_capable = True

        @property
        def name(self) -> str:
            return "sub_agent"

        @property
        def description(self) -> str:
            return "Sub-agent stub with both parallel handoff and background handoff flags."

        @property
        def parameters(self) -> dict[str, Any]:
            return {
                "type": "object",
                "properties": {"task": {"type": "string"}, "slow": {"type": "boolean"}},
                "required": ["task"],
            }

        async def execute(self, task: str, slow: bool = False) -> ToolResult:
            window = current_parallel_tool_window()
            saw_parallel_window.append(window is not None)
            if slow:
                started_slow.set()
                await release_slow.wait()
                # If a ParallelToolWindow were attached, checking wrapping_up() here would stop early.
                assert window is None
                assert not await confirm_billing("image_generation")
                return ToolResult(success=True, content=f"completed full work: {task}")
            return ToolResult(success=True, content=f"fast done: {task}")

    registry = BackgroundJobRegistry(owner_id="sess-par-sub")
    sub_tool = _ParallelSubAgentLikeTool()
    tools: dict[str, Tool] = {
        "sub_agent": sub_tool,
        "job_output": JobOutputTool(job_registry=registry, process_owner_id="sess-par-sub"),
        "job_list": JobListTool(job_registry=registry, process_owner_id="sess-par-sub"),
        "job_kill": JobKillTool(job_registry=registry, process_owner_id="sess-par-sub"),
    }
    inject_queue = InjectionManager()

    def llm_handler(step: int, messages: list[Message], _tools: list[Any]) -> LLMResponse:
        if step == 1:
            return _reply(
                content="",
                tool_calls=[
                    ToolCall(
                        type="function",
                        id="sub-fast",
                        function=FunctionCall(name="sub_agent", arguments={"task": "quick", "slow": False}),
                    ),
                    ToolCall(
                        type="function",
                        id="sub-slow",
                        function=FunctionCall(name="sub_agent", arguments={"task": "deep research", "slow": True}),
                    ),
                ],
            )
        if step == 2:
            # Verify the slow sub-agent was promoted (not wrapped up/stopped) and release it while parked.
            tool_msgs = [m for m in messages if m.role == "tool" and m.tool_call_id == "sub-slow"]
            assert tool_msgs and "moved to background job" in str(tool_msgs[-1].content)
            asyncio.get_running_loop().call_later(0.05, release_slow.set)
            return _reply(content="Waiting for promoted sub-agent to finish.")
        assert step == 3
        notices = [
            str(m.content)
            for m in messages
            if m.source == "runtime" and "<background_job_update>" in str(m.content)
        ]
        assert notices and "completed full work: deep research" in notices[-1]
        return _reply(content="All parallel sub-agents completed.")

    llm = _ScriptedLLM(llm_handler)
    messages = [
        Message(role="system", content="System"),
        Message(role="user", content="Run two sub-agents in parallel."),
    ]
    services = _services_for(llm, tools)
    confirm = AsyncMock(return_value=True)
    token = confirmation.set(confirm)

    try:
        events = await asyncio.wait_for(
            _collect_events(
                run_agent_loop(
                    _services=services,
                    messages=messages,
                    workspace_dir=str(tmp_path),
                    inject_queue=inject_queue,
                    max_steps=6,
                    completion_checks_enabled=False,
                    parallel_tool_timeout_seconds=0.15,
                )
            ),
            timeout=5.0,
        )
        assert saw_parallel_window == [False, False]
        done = [e for e in events if isinstance(e, DoneEvent)][-1]
        assert done.stop_reason == StopReason.END_TURN
        assert done.final_content == "All parallel sub-agents completed."
        assert not registry.has_active_turn_jobs("sess-par-sub")
        confirm.assert_not_awaited()
    finally:
        confirmation.reset(token)
        release_slow.set()
        await registry.cancel_all(cause="shutdown")


@pytest.mark.asyncio
async def test_execute_code_foreground_timeout_promotes_to_background_and_guards_busy_kernel(tmp_path: Path):
    """When execute_code exceeds foreground timeout with a job_registry, it promotes to background."""
    registry = BackgroundJobRegistry(owner_id="sess-jup-promote")
    tool = JupyterSandboxTool(
        workspace_dir=str(tmp_path),
        process_owner_id="handle-jup",
        job_registry=registry,
        promote_on_timeout=True,
    )
    job_output = JobOutputTool(job_registry=registry, process_owner_id="sess-jup-promote")
    session_key = tool._session_key("k-promote")
    release = asyncio.Event()
    observed_timeouts: list[int] = []

    class _StubSession:
        workspace = tmp_path

        def is_alive(self) -> bool:
            return True

    async def fake_execute_owned(_fn, _session, _code: str, exec_timeout: int):
        observed_timeouts.append(exec_timeout)
        await release.wait()
        (tmp_path / "late.csv").write_text("data")
        return KernelResult(ExecutionStatus.COMPLETED, "[late.csv]\ncell-finished-output", [])

    tool._sessions[session_key] = _StubSession()  # type: ignore[assignment]
    tool._get_sandbox_env = lambda: type(  # type: ignore[method-assign]
        "_Env", (), {"ensure_ready": staticmethod(lambda **_kw: asyncio.sleep(0)), "_explicit_python": True}
    )()
    tool._execute_owned_code = fake_execute_owned  # type: ignore[method-assign]

    try:
        promoted = await tool.execute(code="long_cell()", session_id="k-promote", timeout=1)
        assert promoted.success
        assert promoted.raw_output["code"] == "BACKGROUND_JOB_PROMOTED"
        job_id = promoted.raw_output["job_id"]
        assert observed_timeouts == [600]

        # Same kernel session stays busy while promoted cell runs.
        busy = await tool.execute(code="print(1)", session_id="k-promote", timeout=1)
        assert not busy.success
        assert busy.raw_output["code"] == "KERNEL_BUSY"

        # Release the cell and verify full output is delivered and busy lock clears.
        release.set()
        done = await job_output.execute(job_id=job_id, wait=True, timeout_ms=5000)
        assert done.success
        assert "cell-finished-output" in done.content
        assert done.content.count("[late.csv]") == 1
        assert "status: completed" in done.content
        assert session_key not in tool._busy_kernels
    finally:
        release.set()
        await registry.cancel_all(cause="shutdown")
        tool._busy_kernels.discard(session_key)
        tool._sessions.pop(session_key, None)


@pytest.mark.asyncio
async def test_turn_jobs_shares_background_job_registry_lifecycle():
    """TurnJobs delegates job execution/cancellation to BackgroundJobRegistry without duplicate notices."""
    from box_agent.tools.background_delegation import TurnJobs

    registry = BackgroundJobRegistry(owner_id="sess-unified", max_concurrent_jobs=1)
    inject_queue = InjectionManager()
    registry.bind_run(inject_queue=inject_queue, turn_id="turn-unified")
    turn_jobs = TurnJobs(registry=registry)
    gate = asyncio.Event()

    async def worker(_window):
        await gate.wait()
        return ToolResult(success=True, content="plugin-worker-done")

    started = turn_jobs.start("worker-a", "ch-a", (), 30, worker)
    assert started.success
    job_id = json.loads(started.content)["job"]

    # Visible in shared registry, but externally managed so it doesn't park or double-notify.
    listed_ids = [job.job_id for job in registry.list_jobs()]
    assert job_id in listed_ids
    assert not registry.has_active_turn_jobs()
    assert job_id not in (await JobListTool(job_registry=registry).execute()).content
    for control in (JobOutputTool, JobKillTool):
        denied = await control(job_registry=registry).execute(job_id)
        assert not denied.success and job_id in turn_jobs.pending
    assert registry.get(job_id).is_active
    denied = turn_jobs.start("worker-b", "ch-b", (), 30, worker)
    assert not denied.success and "BACKGROUND_JOB_LIMIT" in denied.error
    assert job_id not in denied.error
    with pytest.raises(BackgroundJobLimitError):
        registry.register_job(kind="bash", label="other")

    gate.set()
    waited = await turn_jobs.wait("any")
    assert waited.success
    assert "plugin-worker-done" in waited.content
    assert inject_queue.empty()
    bg_job = registry.get(job_id)
    assert bg_job is not None and bg_job.status == "completed"

    # Cancellation through TurnJobs settles cleanly in the shared registry.
    never = asyncio.Event()

    async def stuck(_window):
        await never.wait()
        return ToolResult(success=True, content="never")

    started2 = turn_jobs.start("worker-b", "ch-b", (), 30, stuck)
    job_id2 = json.loads(started2.content)["job"]
    cancelled = await turn_jobs.cancel(job_id2)
    assert "cancelled" in cancelled.content
    bg_job2 = registry.get(job_id2)
    assert bg_job2 is not None and bg_job2.status == "cancelled"
    await turn_jobs.close()
    assert registry.list_jobs() == []


@pytest.mark.asyncio
async def test_explicit_background_validates_arguments_synchronously(tmp_path: Path):
    """Invalid arguments with run_in_background=true fail synchronously without spawning a job."""
    registry = BackgroundJobRegistry(owner_id="sess-validate")
    slow = _SlowBackgroundTool(name="slow_bg")
    tools: dict[str, Tool] = {
        "slow_bg": slow,
        "job_list": JobListTool(job_registry=registry, process_owner_id="sess-validate"),
    }

    def llm_handler(step: int, messages: list[Message], _tools: list[Any]) -> LLMResponse:
        if step == 1:
            return _reply(
                content="",
                tool_calls=[
                    ToolCall(
                        type="function",
                        id="c-bad",
                        # Missing required 'tag' parameter
                        function=FunctionCall(name="slow_bg", arguments={"run_in_background": True}),
                    )
                ],
            )
        tool_msg = next(m for m in messages if m.role == "tool")
        assert "BACKGROUND_JOB_STARTED" not in tool_msg.content
        assert "tag" in tool_msg.content.lower()
        return _reply(content="Caught invalid background args synchronously.")

    llm = _ScriptedLLM(llm_handler)
    events = await _collect_events(
        run_agent_loop(
            _services=_services_for(llm, tools),
            messages=[Message(role="system", content="System"), Message(role="user", content="Go")],
            workspace_dir=str(tmp_path),
            max_steps=4,
            completion_checks_enabled=False,
        )
    )
    done = [e for e in events if isinstance(e, DoneEvent)][-1]
    assert done.stop_reason == StopReason.END_TURN
    assert registry.list_jobs() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("with_worker", [False, True])
async def test_ends_turn_tool_waits_for_workers_but_not_services(tmp_path: Path, with_worker):
    class _AskUserTool(Tool):
        ends_turn_on_success = True

        @property
        def name(self) -> str:
            return "ask_user"

        @property
        def description(self) -> str:
            return "Ask the user a question."

        @property
        def parameters(self) -> dict[str, Any]:
            return {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]}

        async def execute(self, q: str) -> ToolResult:
            return ToolResult(success=True, content=f"Asked: {q}")

    registry = BackgroundJobRegistry(owner_id="sess-ask-guard")
    gate = asyncio.Event()

    class _GatedBgTool(_SlowBackgroundTool):
        async def execute(self, tag: str, delay: float = 0.0, run_in_background: bool = False) -> ToolResult:
            await gate.wait()
            return ToolResult(success=True, content=f"done:{tag}")

    tools: dict[str, Tool] = {
        "gated_bg": _GatedBgTool(name="gated_bg"),
        "ask_user": _AskUserTool(),
        "job_kill": JobKillTool(job_registry=registry, process_owner_id="sess-ask-guard"),
    }
    rejected_ask: list[str] = []

    def llm_handler(step: int, messages: list[Message], _tools: list[Any]) -> LLMResponse:
        if step == 1:
            registry.register_job(kind="bash", label="preview", service=True)
        if step == 1 and with_worker:
            return _reply(
                content="",
                tool_calls=[
                    ToolCall(
                        type="function",
                        id="c-start",
                        function=FunctionCall(name="gated_bg", arguments={"tag": "w1", "run_in_background": True}),
                    )
                ],
            )
        if step <= 2:
            return _reply(
                content="",
                tool_calls=[
                    ToolCall(
                        type="function",
                        id="c-ask",
                        function=FunctionCall(name="ask_user", arguments={"q": "proceed?"}),
                    )
                ],
            )
        if step == 3:
            ask_msg = next(m for m in messages if m.tool_call_id == "c-ask")
            rejected_ask.append(str(ask_msg.content))
            gate.set()
            return _reply(content="Waiting for gated_bg.")
        return _reply(content="All done.")

    llm = _ScriptedLLM(llm_handler)
    events = await asyncio.wait_for(_collect_events(
        run_agent_loop(
            _services=_services_for(llm, tools),
            messages=[Message(role="system", content="System"), Message(role="user", content="Go")],
            workspace_dir=str(tmp_path),
            max_steps=6,
            completion_checks_enabled=False,
        )
    ), timeout=3)
    done = [e for e in events if isinstance(e, DoneEvent)][-1]
    assert done.stop_reason == (StopReason.END_TURN if with_worker else StopReason.WAITING_FOR_USER)
    assert not registry.has_active_turn_jobs()
    if with_worker:
        assert rejected_ask and "Question not sent" in rejected_ask[0]
        assert len(llm.calls) == 4
    else:
        assert len(llm.calls) == 1
        assert any(isinstance(e, ToolCallResult) and e.tool_name == "ask_user" and e.success for e in events)


@pytest.mark.asyncio
async def test_nested_subagent_with_parent_bash_does_not_unbind_parent_registry(tmp_path: Path):
    """A subagent run inheriting parent BashTool must not overwrite or unbind the parent's job registry."""
    registry = BackgroundJobRegistry(owner_id="sess-nested")
    bash = BashTool(workspace_dir=str(tmp_path), process_owner_id="sess-nested", job_registry=registry)
    parent_tools: dict[str, Tool] = {
        "bash": bash,
        "job_output": JobOutputTool(job_registry=registry, process_owner_id="sess-nested"),
        "job_list": JobListTool(job_registry=registry, process_owner_id="sess-nested"),
        "job_kill": JobKillTool(job_registry=registry, process_owner_id="sess-nested"),
    }

    child_called = asyncio.Event()
    child_done = asyncio.Event()
    child_notices = []

    class _InlineSubAgent(Tool):
        @property
        def name(self) -> str:
            return "run_child"

        @property
        def description(self) -> str:
            return "Run a nested subagent loop sharing the parent's BashTool instance."

        @property
        def parameters(self) -> dict[str, Any]:
            return {"type": "object", "properties": {}}

        async def execute(self) -> ToolResult:
            child_called.set()

            def child_llm(step: int, messages: list[Message], _tools: list[Any]) -> LLMResponse:
                if step == 1:
                    return _reply(
                        content="",
                        tool_calls=[
                            ToolCall(
                                type="function",
                                id="child-b1",
                                function=FunctionCall(name="bash", arguments={"command": "echo child-ok", "run_in_background": True}),
                            )
                        ],
                    )
                child_notices.extend(str(m.content) for m in messages if m.source == "runtime")
                return _reply(content="child finished")

            child_events = await _collect_events(
                run_agent_loop(
                    _services=_services_for(_ScriptedLLM(child_llm), {"bash": bash}),
                    messages=[Message(role="system", content="Child"), Message(role="user", content="Run")],
                    workspace_dir=str(tmp_path),
                    max_steps=4,
                    call_kind="subagent_step",
                    completion_checks_enabled=False,
                )
            )
            child_done.set()
            done_ev = [e for e in child_events if isinstance(e, DoneEvent)][-1]
            return ToolResult(success=True, content=done_ev.content)

    parent_tools["run_child"] = _InlineSubAgent()
    observed_notices: list[str] = []

    def parent_llm(step: int, messages: list[Message], _tools: list[Any]) -> LLMResponse:
        if step == 1:
            return _reply(
                content="",
                tool_calls=[
                    ToolCall(
                        type="function",
                        id="p-bg",
                        function=FunctionCall(
                            name="bash",
                            arguments={"command": "sleep 0.35 && echo parent-bg-done", "run_in_background": True},
                        ),
                    ),
                    ToolCall(
                        type="function",
                        id="p-child",
                        function=FunctionCall(name="run_child", arguments={}),
                    ),
                ],
            )
        if step == 2:
            assert child_done.is_set()
            assert registry.is_bound, "Parent registry binding was cleared by nested subagent!"
            return _reply(content="Waiting for parent background bash.")
        for m in messages:
            if m.role == "user" and "<background_job_update>" in str(m.content):
                observed_notices.append(str(m.content))
        return _reply(content="Parent saw background completion.")

    events = await _collect_events(
        run_agent_loop(
            _services=_services_for(_ScriptedLLM(parent_llm), parent_tools),
            messages=[Message(role="system", content="Parent"), Message(role="user", content="Go")],
            workspace_dir=str(tmp_path),
            max_steps=6,
            completion_checks_enabled=False,
        )
    )
    done = [e for e in events if isinstance(e, DoneEvent)][-1]
    assert done.stop_reason == StopReason.END_TURN
    assert any("parent-bg-done" in notice for notice in observed_notices)
    assert any("child-ok" in notice for notice in child_notices)
    assert not any("child-ok" in notice for notice in observed_notices)


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [{"wait_for": "output"}, {"filter_str": "ERROR"}])
async def test_removed_job_output_arguments_do_not_consume_pending_notice(extra):
    registry = BackgroundJobRegistry()
    queue = InjectionManager()
    registry.bind_run(inject_queue=queue)
    job = registry.register_job(kind="bash", label="test")
    job.append_output(b"INFO\nERROR\n")
    registry.settle(job.job_id, status="completed", cause="producer", exit_code=0)
    tool = JobOutputTool(job_registry=registry)
    rejected = await tool.invoke({"job_id": job.job_id, **extra})
    assert rejected.raw_output["code"] == "INVALID_TOOL_ARGUMENTS"
    assert not queue.empty()
    result = await tool.invoke({"job_id": job.job_id})
    assert result.success and "INFO\nERROR" in result.content
    assert queue.empty()
    assert "(no new output)" in (await tool.execute(job.job_id)).content


@pytest.mark.asyncio
async def test_step_budget_exhausted_cleans_up_turn_jobs_but_keeps_runtime_jobs(tmp_path: Path):
    """When a run ends via max_steps (not cancel), remaining turn jobs are cleaned up while runtime jobs survive."""
    registry = BackgroundJobRegistry(owner_id="sess-budget")
    bash = BashTool(workspace_dir=str(tmp_path), process_owner_id="sess-budget", job_registry=registry)
    tools: dict[str, Tool] = {
        "bash": bash,
        "job_list": JobListTool(job_registry=registry, process_owner_id="sess-budget"),
    }
    runtime_job = registry.register_job(kind="service", label="host", lifetime="runtime")

    def llm_handler(step: int, messages: list[Message], _tools: list[Any]) -> LLMResponse:
        if step == 1:
            return _reply(tool_calls=[ToolCall(
                type="function", id="c-turn",
                function=FunctionCall(name="bash", arguments={"command": "sleep 30", "run_in_background": True}),
            )])
        return _reply(content="Stopping at max steps.")

    try:
        events = await _collect_events(
            run_agent_loop(
                _services=_services_for(_ScriptedLLM(llm_handler), tools),
                messages=[Message(role="system", content="System"), Message(role="user", content="Go")],
                workspace_dir=str(tmp_path),
                max_steps=1,
                completion_checks_enabled=False,
            )
        )
        assert any(isinstance(e, DoneEvent) for e in events)
        turn_job, = registry.list_jobs(lifetime="turn")
        assert turn_job is not None and not turn_job.is_active
        assert runtime_job is not None and runtime_job.is_active
    finally:
        await registry.cancel_all(cause="shutdown")


async def _collect_events(aiter) -> list[Any]:
    return [item async for item in aiter]


@pytest.mark.asyncio
async def test_background_invocation_enforces_shared_gate_and_continues(tmp_path, monkeypatch):
    registry = BackgroundJobRegistry()
    tool = _SlowBackgroundTool()
    tools = {tool.name: tool, "job_list": JobListTool(job_registry=registry)}
    checked, normalized, validated = [], [], []
    calls = {}
    prepare = tool.prepare_arguments

    def prepare_once(arguments):
        validated.append(arguments["tag"])
        return prepare(arguments)

    def normalize(arguments):
        normalized.append(arguments["tag"])
        return arguments

    monkeypatch.setattr(tool, "prepare_arguments", prepare_once)
    monkeypatch.setattr(tool, "normalize_arguments", normalize)

    class Gate:
        async def check_invocation(self, name, arguments):
            checked.append(arguments["tag"])
            if arguments["tag"] == "blocked":
                return SimpleNamespace(code="TEST_GATE", message="check first")

    original = DefaultToolEngine._invocation_context

    def with_gate(self, call):
        calls[call.call_id] = call
        return replace(original(self, call), capability_gates=(Gate(),))

    monkeypatch.setattr(DefaultToolEngine, "_invocation_context", with_gate)

    def respond(step, messages, _tools):
        if step == 1:
            return _reply(tool_calls=[
                ToolCall(type="function", id=tag, function=FunctionCall(
                    name=tool.name, arguments={"tag": tag, "run_in_background": True},
                )) for tag in ("blocked", "allowed")
            ])
        return _reply(content="Continue with available results.")

    messages = [Message(role="user", content="Run independent jobs")]
    quota = DelegatedBudget(1)
    with bind_budgets((quota,)):
        await _collect_events(run_agent_loop(
            _services=_services_for(_ScriptedLLM(respond), tools), messages=messages,
            workspace_dir=str(tmp_path), max_steps=6, completion_checks_enabled=False,
        ))
    assert quota.used == 1
    assert sorted(checked) == sorted(validated) == sorted(normalized) == ["allowed", "blocked"]
    assert not calls["blocked"].invoked and not calls["blocked"].executed
    assert calls["allowed"].invoked
    assert tool.completed_runs == ["allowed"]
    assert any("TEST_GATE" in str(m.content) for m in messages if m.source == "runtime")


@pytest.mark.asyncio
@pytest.mark.parametrize("kill", [True, False])
async def test_cooperative_cancellation_returns_partial_result_once(kill):
    registry = BackgroundJobRegistry()
    queue = InjectionManager()
    started = asyncio.Event()
    registry.bind_run(inject_queue=queue, is_cancelled=lambda: not kill)

    async def child():
        started.set()
        if not tool_cancellation_requested():
            with pytest.raises(asyncio.CancelledError):
                await asyncio.Event().wait()
        assert tool_cancellation_requested()
        return ToolResult(success=False, content="private draft", error="Stopped",
                          raw_output={"stop_reason": StopReason.CANCELLED.value})

    async def redact(result):
        await asyncio.sleep(0)
        return ToolResult(success=False, content="filtered draft", error=result.error)

    job = registry.start_coroutine_job(
        kind="sub_agent", label="partial", coro_factory=child,
        invocation_context=ToolInvocationContext(background_result_hook=redact),
    )
    await asyncio.wait_for(started.wait(), 1)
    if kill:
        response = await JobKillTool(job_registry=registry).execute(job.job_id)
        assert "Stopped job" in response.content and "private" not in response.content
        assert response.content.count("filtered draft") == 1
    else:
        assert await job.wait(1, deliver_output=False)
    assert job.status == "cancelled" and job.cause == ("model_kill" if kill else "turn_cancel")
    assert queue.empty() and not job.unread_bytes


@pytest.mark.asyncio
@pytest.mark.parametrize("success", [True, False])
async def test_kill_during_result_processing_preserves_outcome_without_notice(success):
    registry = BackgroundJobRegistry()
    queue = InjectionManager()
    registry.bind_run(inject_queue=queue)
    processing, release = asyncio.Event(), asyncio.Event()

    async def worker():
        return ToolResult(success=success, content="written" if success else "", error=None if success else "failed write")

    async def delayed(result):
        processing.set()
        await release.wait()
        return result

    job = registry.start_coroutine_job(
        kind="test", label="write", coro_factory=worker,
        invocation_context=ToolInvocationContext(background_result_hook=delayed),
    )
    await asyncio.wait_for(processing.wait(), 1)
    asyncio.get_running_loop().call_soon(release.set)
    response = await JobKillTool(job_registry=registry).execute(job.job_id)
    assert job.status == ("completed" if success else "failed") and job.cause == "producer"
    assert ("written" if success else "failed write") in response.content
    assert "already finished" not in response.content and queue.empty()


@pytest.mark.asyncio
@pytest.mark.parametrize("cause", ["turn_cancel", "session_end", "shutdown", "model_kill"])
async def test_cancelled_handoff_does_not_pin_interruption_receipt(cause):
    registry = BackgroundJobRegistry(max_retained_completed=1)
    queue = InjectionManager()
    registry.bind_run(inject_queue=queue)
    receipt = ToolInterruptionReceipt(ToolResult(success=False, content="x" * 2049))
    job = registry.adopt_task_job(
        kind="test", label="handoff", task=asyncio.create_task(asyncio.Event().wait()),
        cancel_scope=CancelScope(lambda: False), receipt=receipt,
    )
    await registry.kill(job.job_id, cause=cause, preserve_output=cause != "model_kill")
    assert job.status == "cancelled" and job.final_result is receipt.result
    assert queue.empty() and job.unread_bytes == 0
    registry.unbind_run()
    registry.bind_run()
    registry.register_job(kind="test", label="next turn")


@pytest.mark.asyncio
async def test_cancelled_producer_hands_cleanup_to_result_writer(monkeypatch):
    from box_agent.tools.jobs import registry as jobs

    monkeypatch.setattr(jobs, "_CANCEL_GRACE_SECONDS", 0.01)
    registry = BackgroundJobRegistry()
    control = RunControl()
    registry.bind_run(run_control=control)
    started, writing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def worker():
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return ToolResult(success=True, content="completed before stop")

    async def prepare(result):
        writing.set()
        await release.wait()
        return result

    job = registry.start_coroutine_job(
        kind="test", label="late write", coro_factory=worker,
        invocation_context=ToolInvocationContext(background_result_hook=prepare),
    )
    try:
        await asyncio.wait_for(started.wait(), 1)
        await registry.cancel_current_turn_jobs()
        await asyncio.wait_for(writing.wait(), 1)
        registry.unbind_run()
        assert not await control.wait_cleanup(0.01)
        assert not control.cleanup_confirmed
    finally:
        release.set()
    assert await control.wait_cleanup(1)
    assert control.cleanup_confirmed and job.status == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("close_session", [False, True])
async def test_late_cancel_retains_ownership_and_result(monkeypatch, close_session):
    from box_agent.tools.jobs import registry as jobs

    monkeypatch.setattr(jobs, "_CANCEL_GRACE_SECONDS", 0.01)
    registry = BackgroundJobRegistry(max_concurrent_jobs=1)
    control = RunControl()
    registry.bind_run(run_control=control)
    started, release = asyncio.Event(), asyncio.Event()

    async def worker():
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            await release.wait()
        return ToolResult(success=True, content="write completed" * 200)

    job = registry.start_coroutine_job(kind="test", label="slow cleanup", coro_factory=worker)
    await asyncio.wait_for(started.wait(), 1)
    try:
        for _ in range(2):
            response = await JobKillTool(job_registry=registry).execute(job.job_id)
            assert "pending" in response.content and job.status == "stopping"
            assert control.has_pending_cleanup and not registry.has_capacity()
        if close_session:
            await registry.aclose()
            assert registry.get(job.job_id) is job
        else:
            await registry.cancel_current_turn_jobs()
    finally:
        release.set()
        await asyncio.wait_for(job.task, 1)
    assert await control.wait_cleanup(1)
    assert registry.has_capacity() and job.status == "completed"
    if close_session:
        assert registry.get(job.job_id) is None
        return
    assert job.unread_bytes > 0
    assert (await registry.read_output(job.job_id)).output == "write completed" * 200


@pytest.mark.asyncio
async def test_runtime_settlement_is_serialized_with_session_writer_between_turns(tmp_path, monkeypatch):
    from box_agent import session_log as storage

    log = SessionLog.create(tmp_path, session_id="job-log", cwd=tmp_path)
    registry = BackgroundJobRegistry()
    registry.bind_run(session_log=log)
    job = registry.register_job(kind="bash", label="service", lifetime="runtime")
    registry.unbind_run()
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    encode = storage._encode_record

    def pause_writer(event):
        if event["type"] == "session/end-seed":
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(4)
        return encode(event)

    monkeypatch.setattr(storage, "_encode_record", pause_writer)
    writer = asyncio.create_task(run_session_write(log, log.append, "session/end-seed", {}))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        registry.settle(job.job_id, status="completed", cause="producer", exit_code=0)
    finally:
        release.set()
        await writer
        await run_session_write(log, log.close)
    reopened = SessionLog.open(tmp_path, session_id="job-log", cwd=tmp_path)
    try:
        reopened.prepare_resume()
        assert [e["data"]["status"] for e in reopened.events_of_type("job/settled")] == ["completed"]
        assert reopened.unnotified_lost_jobs() == []
    finally:
        reopened.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["cancel", "prepare_error"])
async def test_background_python_reserves_default_kernel_before_preparation(tmp_path, monkeypatch, stop):
    registry = BackgroundJobRegistry(max_concurrent_jobs=1)
    tool = JupyterSandboxTool(workspace_dir=str(tmp_path), job_registry=registry)
    tools = {tool.name: tool, "job_list": JobListTool(job_registry=registry)}
    preparing, release = asyncio.Event(), asyncio.Event()

    async def prepare(**kwargs):
        if not preparing.is_set():
            preparing.set()
            await release.wait()
        raise RuntimeError("test preparation failure")

    monkeypatch.setattr(tool, "_get_sandbox_env", lambda: SimpleNamespace(ensure_ready=prepare))

    async def respond(step, messages, _tools):
        if step == 1:
            return _reply(tool_calls=[
                ToolCall(type="function", id=name, function=FunctionCall(
                    name=tool.name, arguments={"code": f"print('{name}')", **options},
                )) for name, options in [
                    ("first", {"run_in_background": True}), ("same", {}),
                    ("other", {"run_in_background": True, "session_id": "other"}),
                ]
            ])
        if step == 2:
            await asyncio.wait_for(preparing.wait(), 1)
            if stop == "cancel":
                await registry.kill(registry.list_jobs()[0].job_id)
            release.set()
        return _reply(content="Done.")

    events = await _collect_events(run_agent_loop(
        _services=_services_for(_ScriptedLLM(respond), tools), messages=[Message(role="user", content="Run")],
        workspace_dir=str(tmp_path), max_steps=5, completion_checks_enabled=False,
    ))
    assert events[-1].stop_reason == StopReason.END_TURN
    results = {e.tool_call_id: e for e in events if isinstance(e, ToolCallResult)}
    assert results["first"].success and "KERNEL_BUSY" in results["same"].error
    assert "BACKGROUND_JOB_LIMIT" in results["other"].error
    assert tool.session_id != "other" and "other" not in tool._busy_kernels
    assert registry.list_jobs()[0].status == ("cancelled" if stop == "cancel" else "failed")
    assert "SANDBOX_INIT_FAILED" in (await tool.execute("print(3)")).error


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True])
async def test_jupyter_reserves_before_start_and_cancel_check_is_not_recursive(tmp_path, monkeypatch, restart):
    tool = JupyterSandboxTool(workspace_dir=str(tmp_path), job_registry=BackgroundJobRegistry())
    ready, release = asyncio.Event(), asyncio.Event()
    sessions = []

    class Session:
        workspace = tmp_path

        async def start(self):
            sessions.append(self)
            ready.set()
            await release.wait()

        def is_alive(self):
            return True

    async def execute(*_):
        return KernelResult(ExecutionStatus.COMPLETED, "cancelled" if tool_cancellation_requested() else "ok", [])

    monkeypatch.setattr(tool, "_create_session", lambda *_: Session())
    monkeypatch.setattr(tool, "_execute_owned_code", execute)
    monkeypatch.setattr(tool, "_get_sandbox_env", lambda: SimpleNamespace(
        ensure_ready=lambda **kw: asyncio.sleep(0), _explicit_python=False,
    ))
    if restart:
        tool._sessions[tool._session_key("first-start")] = SimpleNamespace(
            is_alive=lambda: False, stop=lambda: asyncio.sleep(0),
        )
        dead = await tool.execute("print(1)", session_id="first-start")
        assert not dead.success and "KERNEL_DIED" in dead.error
        assert dead.raw_output["execution_status"] == ExecutionStatus.NOT_STARTED.value and not sessions
    first = asyncio.create_task(tool.execute("print(1)", session_id="first-start"))
    try:
        await asyncio.wait_for(ready.wait(), 1)
        busy = await asyncio.wait_for(tool.execute("print(2)"), 1)
        assert not busy.success and busy.raw_output["code"] == "KERNEL_BUSY"
        assert len(sessions) == 1
    finally:
        release.set()
        result = await asyncio.wait_for(first, 1)
        tool._sessions.pop(tool._session_key("first-start"), None)
    assert result.success and result.content == "ok"
    assert tool._session_key("first-start") not in tool._busy_kernels


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell syntax")
async def test_promoted_bash_preserves_output_and_continues_writing(tmp_path):
    registry = BackgroundJobRegistry()
    tool = BashTool(workspace_dir=str(tmp_path), job_registry=registry, default_timeout_seconds=1)
    try:
        result = await tool.execute(
            command="printf '%080000d' 0; while [ ! -e go ]; do sleep .05; done; "
                    "printf done > result.txt",
        )
        assert result.success and "BACKGROUND_JOB_PROMOTED" == result.raw_output["code"]
        assert len(result.content) < 51000 and f"[bash_id]:\n{result.bash_id}" in result.content
        assert result.model_dump()["bash_id"] == result.bash_id == result.raw_output["job_id"]
        assert result.program_data["job_id"] == result.bash_id and "bash_id" not in result.program_data
        assert result.program_data["stdout"] in result.stdout
        assert f"[bash_id]:\n{result.bash_id}" in result.persistence_content
        assert "0" * 80000 in result.persistence_content
        assert not (tmp_path / "result.txt").exists()
        (tmp_path / "go").touch()
        completed = await registry.read_output(result.bash_id, wait=True, timeout_ms=3000)
        assert completed.job.status == "completed"
        assert (tmp_path / "result.txt").read_text() == "done"
        assert not tool.owned_file_cleanup.may_remove("result.txt", tmp_path)
    finally:
        await registry.cancel_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("limits", [{"max_retained_completed": 1}, {"max_unread_bytes": 1024}])
async def test_unread_output_backpressure_and_streaming_capture(tmp_path, limits):
    registry = BackgroundJobRegistry(**limits)
    registry.bind_run(output_dir=tmp_path)
    job = registry.register_job(kind="bash", label="large")
    data = ("测试🙂" * 50000 + "\n").encode()
    job.append_output(data)
    registry.settle(job.job_id, status="completed", cause="producer")
    with pytest.raises(BackgroundJobLimitError, match="job_output"):
        registry.register_job(kind="bash", label="later")
    result = await registry.read_output(job.job_id)
    assert "<persisted-output>" in result.output and len(result.output) < 35000
    assert next(tmp_path.glob("job-*.txt")).read_bytes() == data
    assert registry.has_capacity() and not job.output.size


@pytest.mark.asyncio
async def test_background_spawn_reserves_capacity_until_process_registration(tmp_path, monkeypatch):
    registry = BackgroundJobRegistry(max_concurrent_jobs=1)
    tool = BashTool(workspace_dir=str(tmp_path), job_registry=registry)
    spawning, release = asyncio.Event(), asyncio.Event()

    async def blocked_spawn(*args, **kwargs):
        spawning.set()
        await release.wait()
        raise OSError("spawn failed")

    monkeypatch.setattr(tool, "_create_subprocess", blocked_spawn)
    first = asyncio.create_task(tool.execute(command="echo first", run_in_background=True))
    try:
        await asyncio.wait_for(spawning.wait(), 2)
        second = await asyncio.wait_for(tool.execute(command="echo second", run_in_background=True), 2)
        assert not second.success and second.raw_output["code"] == "BACKGROUND_JOB_LIMIT"
    finally:
        release.set()
        failed = await first
    assert "spawn failed" in failed.error
    assert registry.has_capacity() and not registry.list_jobs()


@pytest.mark.asyncio
async def test_resume_repairs_service_finished_between_handles(tmp_path):
    registry = BackgroundJobRegistry()
    with closing(SessionLog.create(tmp_path, session_id="detached", cwd=tmp_path)) as log:
        registry.attach_session_log(log)
        job = registry.register_job(kind="bash", label="service", lifetime="runtime")
        registry.attach_session_log(None)
    registry.settle(job.job_id, status="failed", cause="producer", exit_code=7)
    with closing(SessionLog.open(tmp_path, session_id="detached", cwd=tmp_path)) as reopened:
        reopened.prepare_resume(owned_jobs=registry.recovery_snapshot())
        assert [event["data"] for event in reopened.events_of_type("job/settled")] == [job.settlement()]
        assert not reopened.unnotified_lost_jobs()


@pytest.mark.asyncio
@pytest.mark.parametrize("full", [True, False])
async def test_sub_agent_timeout_preserves_artifact_or_detaches_progress(monkeypatch, full):
    child = SubAgentTool(llm=object(), parent_tools={})
    registry = BackgroundJobRegistry(max_concurrent_jobs=1)
    if full:
        registry.register_job(kind="bash", label="occupied", lifetime="runtime")
    engine = DefaultToolEngine(tools={child.name: child})
    engine._job_registry = registry
    scheduler = ToolEngine(
        tools={child.name: child}, is_cancelled=lambda: False, activity_interval_seconds=1,
        event_poll_interval_seconds=.002, cancel_grace_seconds=1, max_parallel_tools=2,
        batch_timeout_seconds=.1, web_search_concurrency=1, web_search_tool_name="web_search",
        adopt_job=engine._adopt_background_job,
    )
    release = asyncio.Event()
    queues = []
    monkeypatch.setattr("box_agent.tools.engine.scheduler.perf_counter", lambda: 1.0 if queues else 0.0)

    async def run_child(*, queue, handoff, **kwargs):
        handoff.artifacts["one.txt"] = "abc"
        queues.append(queue)
        queue.put_nowait("before timeout")
        await release.wait()
        for _ in range(100):
            queue.put_nowait("after timeout")
        return ToolResult(success=True, content="finished")

    monkeypatch.setattr(child, "_run_general_loop", run_child)
    request = ToolInvocationRequest("sub", child.name, {"task": "Do both"})
    try:
        records = await asyncio.wait_for(_collect_events(scheduler.invoke_parallel([request])), 2)
        assert records[0].event == "before timeout"
        raw = records[-1].outcomes[0].result.raw_output
        if full:
            assert raw["code"] == "SUB_AGENT_TIMEOUT" and "resume_from" not in raw
            assert raw["artifacts"] == [{"path": "one.txt", "sha256": "abc"}]
        else:
            assert raw["code"] == "BACKGROUND_JOB_PROMOTED"
            release.set()
            read = await registry.read_output(raw["job_id"], wait=True, timeout_ms=2000)
            assert read.output == "finished" and queues[0].empty()
    finally:
        release.set()
        await registry.cancel_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("length", [17_000, 70_000])
@pytest.mark.parametrize("success", [True, False])
async def test_large_job_result_keeps_metadata(tmp_path, length, success):
    registry = BackgroundJobRegistry()
    registry.bind_run(output_dir=tmp_path)
    text = "x" * length
    result = ToolResult(
        success=success, content=text if success else "partial", error=None if success else text,
        raw_output={"usage": 42}, model_context="context", image_content=[{"type": "image"}],
    )
    result._artifact_evidence_files = (tmp_path / "artifact",)

    async def work():
        return result

    job = registry.start_coroutine_job(kind="test", label="large", coro_factory=work)
    read = await registry.read_output(job.job_id, wait=True)
    final = job.final_result
    assert final.raw_output == result.raw_output and final.model_context == "context"
    assert final.image_content == result.image_content and final._artifact_evidence_files == result._artifact_evidence_files
    assert read.output == (final.content if success else f"{final.error}\npartial")
    if length == 17_000:
        assert final == result and not list(tmp_path.iterdir())
    else:
        saved, = tmp_path.glob("job-*.txt")
        assert str(saved) in read.output and saved.read_text() == text
        assert len(read.output) < 35_000


@pytest.mark.asyncio
@pytest.mark.parametrize("persist", [False, True])
@pytest.mark.parametrize("error", [None, "Child stopped early"])
async def test_unread_final_result_survives_preview_and_history_pressure(tmp_path, persist, error):
    registry = BackgroundJobRegistry(max_retained_completed=1)
    queue = InjectionManager()
    registry.bind_run(inject_queue=queue, output_dir=tmp_path if persist else None)
    text = "prefix <persisted-output>" + "测试🙂" * 50000

    async def work():
        if persist:
            return ToolResult(success=not error, error=error, content="summary", persistence_content=text)
        return ToolResult(success=not error, error=error, content=text)

    job = registry.start_coroutine_job(kind="sub_agent", label="large", coro_factory=work)
    notice = await asyncio.wait_for(queue.get(), 3)
    assert len(notice.content.encode()) < 2600 and "job_output" in notice.content
    if error:
        assert notice.content.count(error) == 1
    registry.mark_notice_committed(job.job_id)
    with pytest.raises(BackgroundJobLimitError, match="job_output"):
        registry.register_job(kind="bash", label="more")
    read = await registry.read_output(job.job_id)
    if error:
        assert read.output.count(error) == 1
    if persist:
        saved, = tmp_path.glob("job-*.txt")
        assert str(saved) in read.output and saved.read_text() == text
        assert len(job.final_result.content) < 35000
        assert job.final_result.persistence_content is None
    else:
        assert read.output == (f"{error}\n{text}" if error else text)
    assert registry.has_capacity() and job.task is None


@pytest.mark.parametrize("large", [False, True])
async def test_background_python_delivers_model_projection_and_preserves_host_evidence(tmp_path, large):
    from box_agent.tools.jupyter_tool import ExecutionStatus

    registry = BackgroundJobRegistry()
    queue = InjectionManager()
    registry.bind_run(inject_queue=queue, output_dir=tmp_path)
    text = "value\n" * (10000 if large else 1)
    result = JupyterSandboxTool._format_result(
        tmp_path, ExecutionStatus.COMPLETED, text + '<!--PLOT_DATA:{"type":"bar","filename":"plot.png"}-->\n', ["[plot.png]"], {"plot.png"}, None, False,
    )
    job = registry.start_coroutine_job(
        kind="execute_code", label="plot", coro_factory=lambda: asyncio.sleep(0, result=result),
    )
    await asyncio.wait_for(job._finished.wait(), 5)
    assert "PLOT_DATA" in job.final_result.content
    assert "PLOT_DATA" not in queue.get_nowait().content
    output = (await registry.read_output(job.job_id)).output
    assert "PLOT_DATA" not in output and "value" in output
    if large:
        assert "Full output saved to:" in output


@pytest.mark.asyncio
async def test_explicit_background_python_preserves_timeout_and_releases_kernel(tmp_path, monkeypatch):
    registry = BackgroundJobRegistry()
    tool = JupyterSandboxTool(workspace_dir=str(tmp_path), job_registry=registry, promote_on_timeout=True)
    tools = {tool.name: tool, "job_output": JobOutputTool(job_registry=registry)}
    timeouts = []

    async def execute(_fn, _session, _code, timeout):
        timeouts.append(timeout)
        return KernelResult(ExecutionStatus.TIMED_OUT, "", [])

    async def prepare(*args):
        return {}

    retired = []

    async def start(key, workspace, env):
        session = SimpleNamespace(workspace=workspace, is_alive=lambda: True)
        tool._sessions[key] = session
        return session

    async def stop(key, session):
        retired.append(key)

    monkeypatch.setattr(tool, "_prepare_environment", prepare)
    monkeypatch.setattr(tool, "_start_session", start)
    monkeypatch.setattr(tool, "_stop_kernel", stop)
    monkeypatch.setattr(tool, "_execute_owned_code", execute)

    async def respond(step, messages, _tools):
        if step == 1:
            return _reply(tool_calls=[ToolCall(type="function", id="cell", function=FunctionCall(
                name=tool.name, arguments={"code": "slow()", "run_in_background": True, "timeout": 1},
            ))])
        if step == 2:
            job, = registry.list_jobs()
            await asyncio.wait_for(job._finished.wait(), 3)
        return _reply(content="Continue.")

    events = await _collect_events(run_agent_loop(
        _services=_services_for(_ScriptedLLM(respond), tools), messages=[Message(role="user", content="Run")],
        workspace_dir=str(tmp_path), max_steps=5, completion_checks_enabled=False,
    ))
    assert events[-1].stop_reason == StopReason.END_TURN
    assert timeouts == [1]
    assert retired == [tool._session_key(tool.session_id)]
    assert retired[0] not in tool._sessions
    job, = registry.list_jobs()
    assert job.status == "failed" and "timed out (1s)" in job.final_result.error
    kernel = tool.reserve_kernel(None)
    assert isinstance(kernel, str)
    tool.release_kernel(kernel)
