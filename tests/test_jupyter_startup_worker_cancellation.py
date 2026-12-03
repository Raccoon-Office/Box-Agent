"""Kernel readiness/setup workers remain owned after their async caller stops."""

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import jupyter_client
from jupyter_client.kernelspec import KernelSpec
import pytest

from box_agent.run_control import RunControl
from box_agent.tools import bash_windows_job, jupyter_tool
from box_agent.tools.base import bind_tool_cancellation
from box_agent.tools.jupyter_tool import JupyterKernelSession, JupyterSandboxTool


@pytest.mark.parametrize("phase", ["wait_for_ready", "setup_execute"])
@pytest.mark.parametrize("worker_error", [False, True])
async def test_cancelled_kernel_start_preserves_physical_worker(tmp_path, monkeypatch, phase, worker_error):
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    control = RunControl()

    def block(*args, **kwargs):
        entered.set()
        try:
            assert release.wait(5)
            if worker_error:
                raise ValueError("synthetic startup worker error")
            return "", [], None
        finally:
            finished.set()

    job = SimpleNamespace(assign=lambda _: None, resume=lambda _: None,
                          terminate=AsyncMock(), close=lambda: None)
    channels = SimpleNamespace(start_channels=lambda: None, stop_channels=lambda: None,
                               wait_for_ready=block if phase == "wait_for_ready" else lambda **kwargs: None)
    manager = SimpleNamespace(provisioner=SimpleNamespace(pid=123), client=lambda: channels,
                              _async_shutdown_kernel=AsyncMock())
    environment = SimpleNamespace(get_kernel_spec_dir=lambda: tmp_path, _subprocess_env=lambda **kwargs: {})
    session = JupyterKernelSession(phase, tmp_path, environment)
    monkeypatch.setattr(session, "execute", block if phase == "setup_execute" else lambda *args: ("", [], None))
    tool = JupyterSandboxTool(workspace_dir=str(tmp_path), process_owner_id="startup-worker-test")
    monkeypatch.setattr(jupyter_client, "KernelManager", lambda: manager)
    monkeypatch.setattr(KernelSpec, "from_resource_dir", lambda _: object())
    monkeypatch.setattr(session, "_patch_provisioner_factory", lambda: None)
    monkeypatch.setattr(jupyter_tool, "_start_sandbox_kernel", AsyncMock())
    monkeypatch.setattr(jupyter_tool, "assign_pid_to_job", lambda _: None)
    monkeypatch.setattr(bash_windows_job, "WindowsCommandJob", lambda: job)
    monkeypatch.setattr(jupyter_tool.os, "getpgid", lambda pid: pid, raising=False)
    monkeypatch.setattr(jupyter_tool.os, "getpgrp", lambda: 999, raising=False)

    def gone(*args):
        raise ProcessLookupError

    monkeypatch.setattr(jupyter_tool.os, "killpg", gone, raising=False)
    monkeypatch.setattr(tool, "_create_session", lambda *args: session)
    with bind_tool_cancellation(lambda: control.cancelled, control):
        task = asyncio.create_task(tool._start_session("startup-worker-test::kernel", tmp_path, environment))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        print({"phase": phase, "worker_error": worker_error, "stop_called": manager._async_shutdown_kernel.await_count,
               "physical_finished": finished.is_set(), "cleanup_pending": control.has_pending_cleanup})
        assert manager._async_shutdown_kernel.await_count == 1
        assert not finished.is_set() and control.has_pending_cleanup
        assert not control.cleanup_confirmed
        assert await asyncio.wait_for(asyncio.sleep(0, result="B replied"), .2) == "B replied"
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        assert await control.wait_cleanup(2)
    assert finished.is_set() and control.cleanup_confirmed
