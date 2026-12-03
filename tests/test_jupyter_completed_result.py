"""Completed Python commands keep their results independently of stop cleanup."""

import asyncio
import sys
from pathlib import Path
from time import monotonic

import pytest

from box_agent.run_control import RunControl
from box_agent.tools import jupyter_tool
from box_agent.tools.base import bind_tool_cancellation


@pytest.mark.parametrize("kind", ["python_success", "python_error", "pip"])
async def test_completed_command_returns_original_result_without_entering_stop_cleanup(
    tmp_path, monkeypatch, kind,
):
    original_spawn = jupyter_tool._create_sandbox_process
    original_close = jupyter_tool._close_sandbox_process
    process_created, release = asyncio.Event(), asyncio.Event()
    processes, cleanup_calls = [], []
    control = RunControl()

    async def create(*args, **kwargs):
        process = await original_spawn(*args, **kwargs)
        processes.append(process)
        process_created.set()
        return process

    async def stalled_cleanup(process):
        cleanup_calls.append(process)
        await release.wait()
        await original_close(process)

    monkeypatch.setattr(jupyter_tool, "_create_sandbox_process", create)
    monkeypatch.setattr(jupyter_tool, "_close_sandbox_process", stalled_cleanup)

    async def run():
        if kind == "pip":
            # A real, offline pip invocation with no packages to install.
            requirements = tmp_path / "empty-requirements.txt"
            requirements.write_text("", encoding="utf-8")
            environment = jupyter_tool.SandboxEnvironment(
                base_dir=tmp_path, python_path=Path(sys.executable),
            )
            return await environment.install_packages([
                "--no-index", "--no-deps", "--no-cache-dir", "--disable-pip-version-check",
                "--target", str(tmp_path / "packages"), "-r", str(requirements),
            ])
        process = await jupyter_tool._create_sandbox_process(
            sys.executable, "-c",
            "import sys; print('original output'); print('original stderr', file=sys.stderr); "
            + ("sys.exit(7)" if kind == "python_error" else "sys.exit(0)"),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        return await jupyter_tool._communicate_sandbox_process(
            process, operation="completed result regression", timeout=15,
        )

    with bind_tool_cancellation(lambda: control.cancelled, control):
        task = asyncio.create_task(run())
    try:
        await asyncio.wait_for(process_created.wait(), 5)
        process = processes[0]
        await asyncio.wait_for(process.wait(), 15)
        expected_exit = 7 if kind == "python_error" else 0
        assert process.returncode == expected_exit
        started = monotonic()
        done, _ = await asyncio.wait({task}, timeout=1)
        assert done, "completed command waited for unrelated stop cleanup"
        result = await task
        if kind == "pip":
            assert result[0] is True
        else:
            assert result[0].strip() == b"original output"
            assert result[1].strip() == b"original stderr"
        assert not cleanup_calls
        assert control.cleanup_confirmed and not control.cancelled
        job = getattr(process, "_box_agent_windows_job", None)
        assert job is None or job.handle is None
        print({"kind": kind, "exit_code": process.returncode,
               "seconds_after_exit": round(monotonic() - started, 4),
               "stop_cleanup_called": False, "result_preserved": True})
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await control.wait_cleanup(5)
        for process in processes:
            await original_close(process)
