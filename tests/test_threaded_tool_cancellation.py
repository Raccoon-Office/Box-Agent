"""Cancellation must not lose work still executing in a Python thread."""

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from box_agent.memory import MemoryManager
from box_agent.run_control import RunControl
from box_agent.tools.base import bind_tool_cancellation
from box_agent.tools import jupyter_tool
from box_agent.tools.jupyter_tool import JupyterSandboxTool, SandboxEnvironment


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback", [False, True])
async def test_cancelled_memory_merge_keeps_write_owned_until_finished(tmp_path, monkeypatch, fallback):
    manager = MemoryManager(memory_dir=str(tmp_path / "memory"))
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    method = "append_context" if fallback else "apply_context_operations"
    original = getattr(manager, method)

    def slow_write(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        try:
            return original(*args, **kwargs)
        finally:
            finished.set()

    monkeypatch.setattr(manager, method, slow_write)
    response = MagicMock()
    response.content = "bad json" if fallback else '{"operations":[{"action":"add","content":"retained write"}]}'
    llm = MagicMock()
    llm.generate = AsyncMock(return_value=response)
    operation = asyncio.create_task(manager.update_context_with_llm("retained write", llm))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        operation.cancel()
        await asyncio.sleep(0.03)
        assert not operation.done(), "cancelled caller lost ownership while its write thread is still running"
        assert not finished.is_set()
        # A different conversation's event loop work remains independent.
        assert await asyncio.wait_for(asyncio.sleep(0, result="B replied"), 0.2) == "B replied"
    finally:
        release.set()
        await asyncio.gather(operation, return_exceptions=True)
        assert await asyncio.to_thread(finished.wait, 2)
    assert "retained write" in manager.read_context()


def test_frozen_execution_requires_an_owned_subprocess(tmp_path, monkeypatch):
    monkeypatch.setattr(jupyter_tool, "IS_FROZEN", True)
    environment = SimpleNamespace(_bundled_override=False)
    tool = JupyterSandboxTool(workspace_dir=str(tmp_path))
    with pytest.raises(RuntimeError, match="ISOLATED_KERNEL_UNAVAILABLE"):
        tool._create_session("no-runtime", tmp_path, environment)


@pytest.mark.asyncio
async def test_frozen_pip_does_not_start_uncancellable_install_thread(tmp_path, monkeypatch):
    environment = SandboxEnvironment(base_dir=tmp_path)
    started = []
    monkeypatch.setattr(environment, "_frozen_pip_install_sync", lambda packages: (started.append(packages) or True, "installed"))
    success, detail = await environment._frozen_install(["requests"])
    assert not success
    assert "ISOLATED_KERNEL_UNAVAILABLE" in detail
    assert not started


@pytest.mark.asyncio
@pytest.mark.parametrize("worker_error", [False, True])
async def test_cancelled_kernel_call_keeps_execution_thread_until_it_exits(tmp_path, monkeypatch, worker_error):
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    control = RunControl()
    tool = JupyterSandboxTool(workspace_dir=str(tmp_path), process_owner_id="thread-regression")
    session_id = "slow-code"
    key = tool._session_key(session_id)
    session = SimpleNamespace(workspace=tmp_path, is_alive=lambda: True, stop=AsyncMock())
    environment = SimpleNamespace(ensure_ready=AsyncMock(), _explicit_python=True)
    monkeypatch.setattr(tool, "_get_sandbox_env", lambda: environment)
    monkeypatch.setitem(tool._sessions, key, session)

    def execute(*args, **kwargs):
        entered.set()
        try:
            assert release.wait(5)
            if worker_error:
                raise ValueError("execution failed after the thread physically settled")
            return jupyter_tool.KernelResult(jupyter_tool.ExecutionStatus.COMPLETED, "completed", [])
        finally:
            finished.set()

    monkeypatch.setattr(tool, "_execute_session_code", execute)
    with bind_tool_cancellation(lambda: control.cancelled, control):
        operation = asyncio.create_task(tool.execute("print('test')", session_id=session_id))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        operation.cancel()
        await asyncio.gather(operation, return_exceptions=True)
        assert not finished.is_set()
        assert control.has_pending_cleanup, "kernel close returned but the original execution thread was forgotten"
        assert await asyncio.wait_for(asyncio.sleep(0, result="B replied"), 0.2) == "B replied"
    finally:
        release.set()
        await asyncio.gather(operation, return_exceptions=True)
        assert await asyncio.to_thread(finished.wait, 2)
        await control.wait_cleanup(2)
        tool._sessions.pop(key, None)
    assert control.cleanup_confirmed
