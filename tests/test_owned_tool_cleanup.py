"""Cancellation cannot release ownership while a tool's resource is still closing."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from box_agent.run_control import RunControl
from box_agent.tools import bash_tool, obsidian_tool, python_environment, ripgrep_tool, sub_agent_tool, video_tool
from box_agent.tools.base import ToolResult, bind_tool_cancellation
from box_agent.tools.jupyter_tool import JupyterSandboxTool


class _DelayedProcess:
    def __init__(self):
        self.returncode = None
        self.started = asyncio.Event()
        self.killed = asyncio.Event()
        self.release = asyncio.Event()
        self.stdout = self.stderr = self

    async def read(self, _size):
        self.started.set()
        await self.release.wait()
        return b""

    async def communicate(self):
        self.started.set()
        await self.release.wait()
        self.returncode = -9
        return b"", b""

    def terminate(self):
        pass

    def kill(self):
        self.killed.set()

    async def wait(self):
        if not self.killed.is_set():
            raise asyncio.TimeoutError
        await self.release.wait()
        self.returncode = -9
        return self.returncode


@pytest.mark.parametrize("kind", ["ripgrep", "video", "obsidian", "python_probe"])
@pytest.mark.parametrize("repeat", [False, True])
async def test_repeated_cancel_bounds_process_cleanup_and_retains_original_run(tmp_path, monkeypatch, kind, repeat):
    module = {"ripgrep": ripgrep_tool, "video": video_tool, "obsidian": obsidian_tool,
              "python_probe": python_environment}[kind]
    monkeypatch.setattr(module, "_PROCESS_CLEANUP_TIMEOUT", 0.02, raising=False)
    process = _DelayedProcess()
    monkeypatch.setattr(module.asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    control, replacement = RunControl(), RunControl()
    with bind_tool_cancellation(lambda: False, control):
        if kind == "python_probe":
            executable = tmp_path / "controlled-python.exe"
            executable.touch()
            operation = python_environment.probe_python(str(executable))
        else:
            operation = (ripgrep_tool._RipgrepTool._stop_process(process) if kind == "ripgrep"
                         else module._run_process(["controlled-process"]))
        task = asyncio.create_task(operation)
    try:
        if kind != "ripgrep":
            await asyncio.wait_for(process.started.wait(), 0.5)
            task.cancel()
        await asyncio.wait_for(process.killed.wait(), 0.5)
        with bind_tool_cancellation(lambda: False, replacement):
            if kind == "ripgrep":
                task.cancel()
            if repeat:
                task.cancel()
                await asyncio.sleep(0)
                task.cancel()
            done, _ = await asyncio.wait({task}, timeout=0.2)
        assert done, "the tool is still blocked in process cleanup"
        with pytest.raises(asyncio.CancelledError):
            await task
        assert control.has_pending_cleanup, "the live process lost its original run owner"
        assert not control.cleanup_confirmed
        assert replacement.cleanup_confirmed
        process.release.set()
        assert await control.wait_cleanup(0.5)
        assert control.cleanup_confirmed
        assert process.returncode is not None
    finally:
        process.release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await control.wait_cleanup(0.5)


async def test_repeated_cancel_of_job_kill_keeps_termination_owned(monkeypatch):
    from box_agent.tools.jobs import BackgroundJobRegistry, JobKillTool

    monkeypatch.setattr(bash_tool, "_PROCESS_CLEANUP_TIMEOUT", 0.02, raising=False)
    monkeypatch.setattr(bash_tool.BackgroundShellManager, "_shells", {})
    monkeypatch.setattr(bash_tool.BackgroundShellManager, "_monitor_tasks", {})
    entered, release = asyncio.Event(), asyncio.Event()
    process = SimpleNamespace(returncode=None)

    async def stop_tree(target):
        assert target is process
        entered.set()
        await release.wait()
        target.returncode = -9

    monkeypatch.setattr(bash_tool.BashTool, "_kill_process_tree", stop_tree)
    registry = BackgroundJobRegistry(owner_id="owner")
    job = registry.register_job(
        kind="bash",
        label="command",
        owner_id="owner",
        job_id="owned",
        cancel_fn=lambda _r, preserve: bash_tool.BackgroundShellManager.terminate(
            "owned", "owner", preserve_output=preserve,
        ),
    )
    shell = bash_tool.BackgroundShell(
        "owned", "command", process, 0, owner_id="owner", job=job, registry=registry,
    )
    bash_tool.BackgroundShellManager.add(shell)
    control = RunControl()
    with bind_tool_cancellation(lambda: False, control):
        task = asyncio.create_task(
            JobKillTool(job_registry=registry, process_owner_id="owner").execute("owned")
        )
    try:
        await asyncio.wait_for(entered.wait(), 0.5)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=0.2)
        assert done, "job_kill did not bound its cleanup wait"
        with pytest.raises(asyncio.CancelledError):
            await task
        assert control.has_pending_cleanup, "bash tree termination was abandoned"
        assert not control.cleanup_confirmed
        release.set()
        assert await control.wait_cleanup(0.5)
        assert control.cleanup_confirmed
        assert process.returncode == -9
        assert "owned" not in bash_tool.BackgroundShellManager._shells
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await control.wait_cleanup(0.5)
        shell._output.close()


async def test_child_kernel_cleanup_failure_does_not_skip_browser_cleanup(tmp_path, monkeypatch):
    from box_agent.tools import mcp_loader

    parent = JupyterSandboxTool(workspace_dir=str(tmp_path), process_owner_id="parent")
    child = sub_agent_tool.SubAgentTool(llm=None, parent_tools={"execute_code": parent})
    close_browser = AsyncMock(return_value=True)
    monkeypatch.setattr(mcp_loader, "close_browser_session", close_browser)

    async def run(**kwargs):
        sandbox = kwargs["child_tools"]["execute_code"]
        sandbox.shutdown_owned_sessions = AsyncMock(side_effect=RuntimeError("kernel close failed"))
        return ToolResult(success=True, content="done")

    child._run_general_loop = run
    control = RunControl()
    with bind_tool_cancellation(lambda: False, control):
        with pytest.raises(RuntimeError, match="kernel close failed"):
            await child.execute(task="Run Python", required_tools=["execute_code"])
    close_browser.assert_awaited_once()
    assert control.cleanup_failed


async def test_child_cleanup_cancellation_still_closes_browser_and_retains_kernel(tmp_path, monkeypatch):
    from box_agent.tools import mcp_loader

    monkeypatch.setattr(sub_agent_tool, "_CHILD_CLEANUP_TIMEOUT", 0.02, raising=False)
    parent = JupyterSandboxTool(workspace_dir=str(tmp_path), process_owner_id="parent")
    child = sub_agent_tool.SubAgentTool(llm=None, parent_tools={"execute_code": parent})
    entered, release = asyncio.Event(), asyncio.Event()
    close_browser = AsyncMock(return_value=True)
    monkeypatch.setattr(mcp_loader, "close_browser_session", close_browser)

    async def close_kernel():
        entered.set()
        await release.wait()

    async def run(**kwargs):
        kwargs["child_tools"]["execute_code"].shutdown_owned_sessions = close_kernel
        return ToolResult(success=True, content="done")

    child._run_general_loop = run
    control = RunControl()
    with bind_tool_cancellation(lambda: False, control):
        task = asyncio.create_task(child.execute(task="Run Python", required_tools=["execute_code"]))
    try:
        await asyncio.wait_for(entered.wait(), 0.5)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=0.2)
        assert done, "sub-agent cleanup blocked the caller"
        with pytest.raises(asyncio.CancelledError):
            await task
        close_browser.assert_awaited_once()
        assert control.has_pending_cleanup
        assert not control.cleanup_confirmed
        release.set()
        assert await control.wait_cleanup(0.5)
        assert control.cleanup_confirmed
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await control.wait_cleanup(0.5)


@pytest.mark.parametrize("failure", ["error", "cancel"])
async def test_failed_retained_cleanup_never_confirms_the_original_run(failure):
    from box_agent.tools.process_cleanup import await_cleanup, start_cleanup

    control, replacement = RunControl(), RunControl()
    release = asyncio.Event()

    async def cleanup():
        await release.wait()
        raise OSError("could not close the original resource")

    with bind_tool_cancellation(lambda: False, control):
        cleanup_task = start_cleanup(cleanup(), name="controlled-cleanup", owner="original-resource")
        with pytest.raises(TimeoutError, match="still pending"):
            await await_cleanup(cleanup_task, timeout=0.01)
    assert control.has_pending_cleanup and not control.cleanup_confirmed
    with bind_tool_cancellation(lambda: False, replacement):
        if failure == "cancel":
            cleanup_task.cancel()
        else:
            release.set()
        assert await control.wait_cleanup(0.5)
    assert not control.cleanup_confirmed and control.cleanup_failed
    assert replacement.cleanup_confirmed


async def test_bash_cleanup_retry_clears_only_the_original_runs_failure(monkeypatch):
    monkeypatch.setattr(bash_tool.BackgroundShellManager, "_shells", {})
    monkeypatch.setattr(bash_tool.BackgroundShellManager, "_monitor_tasks", {})
    stop = AsyncMock(side_effect=[OSError("tree could not stop"), None])
    monkeypatch.setattr(bash_tool.BashTool, "_kill_process_tree", stop)
    process = SimpleNamespace(returncode=-9)
    shell = bash_tool.BackgroundShell("retry", "command", process, 0, owner_id="owner")
    bash_tool.BackgroundShellManager.add(shell)
    original, replacement = RunControl(), RunControl()
    try:
        with bind_tool_cancellation(lambda: False, original):
            with pytest.raises(OSError, match="tree could not stop"):
                await bash_tool.BackgroundShellManager.terminate("retry", "owner")
        assert original.cleanup_failed
        with bind_tool_cancellation(lambda: False, replacement):
            await bash_tool.BackgroundShellManager.terminate("retry", "owner")
        assert original.cleanup_confirmed
        assert replacement.cleanup_confirmed
        assert stop.await_count == 2
    finally:
        shell._output.close()
