"""Real per-command ownership checks; no provider or installed client needed."""

import asyncio
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from unittest.mock import AsyncMock

import pytest

from box_agent.tools import bash_windows_job
from box_agent.run_control import RunControl
from box_agent.tools.base import bind_tool_cancellation
from box_agent.tools.bash_tool import BashTool


windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object integration")


async def _wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "Process did not reach the expected state"
        await asyncio.sleep(0.02)


class _ProcessIdentity:
    """Hold a Windows process handle so the assertion cannot confuse reused PIDs."""

    def __init__(self, pid):
        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        self.api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.api.OpenProcess.restype = wintypes.HANDLE
        self.api.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        self.api.WaitForSingleObject.restype = wintypes.DWORD
        self.api.CloseHandle.argtypes = [wintypes.HANDLE]
        self.handle = self.api.OpenProcess(0x100000, False, pid)  # SYNCHRONIZE
        assert self.handle, f"Cannot retain test process {pid}"

    def exited(self):
        return self.api.WaitForSingleObject(self.handle, 0) == 0

    def close(self):
        self.api.CloseHandle(self.handle)


def _orphan_script(tmp_path, *, hold_pipe=False):
    script = tmp_path / "parent.py"
    child_code = "import os, pathlib, time; pathlib.Path('child.pid').write_text(str(os.getpid())); time.sleep(60)"
    stdio = "" if hold_pipe else ", stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL"
    script.write_text(
        "import pathlib, subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {child_code!r}]{stdio})\n"
        "while not pathlib.Path('child.pid').exists(): time.sleep(0.01)\n",
        encoding="utf-8",
    )
    return script


@windows_only
@pytest.mark.asyncio
async def test_job_kills_child_after_parent_exits_and_preserves_other_command(tmp_path):
    script = _orphan_script(tmp_path)
    command_a = await bash_windows_job.create_owned_windows_subprocess(
        sys.executable, str(script), cwd=tmp_path,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    command_b = None
    child = None
    try:
        await asyncio.wait_for(command_a.communicate(), timeout=5)
        assert command_a.returncode == 0
        child = _ProcessIdentity(int((tmp_path / "child.pid").read_text()))
        assert not child.exited()
        assert command_a._box_agent_windows_job.active_processes() >= 1
        command_b = await bash_windows_job.create_owned_windows_subprocess(
            sys.executable, "-c", "import time; time.sleep(60)", cwd=tmp_path,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        job_b = command_b._box_agent_windows_job
        await asyncio.wait_for(BashTool._kill_process_tree(command_a), timeout=5)
        assert child.exited(), "A's child must die even after A's parent was reaped"
        assert job_b.active_processes() >= 1, "Stopping A must not terminate B in the same directory"
        assert command_b.returncode is None
    finally:
        await BashTool._kill_process_tree(command_a)
        if command_b is not None:
            await BashTool._kill_process_tree(command_b)
        if child is not None:
            child.close()


@windows_only
@pytest.mark.asyncio
async def test_nested_command_jobs_preserve_agent_host_and_sibling(tmp_path):
    """Mirror Electron's outer Agent job and two inner Bash command jobs."""
    script = tmp_path / "host.py"
    script.write_text(
        "import asyncio, json, sys\n"
        "from pathlib import Path\n"
        "from box_agent.tools.bash_windows_job import create_owned_windows_subprocess\n"
        "from box_agent.tools.bash_tool import BashTool\n"
        "async def main():\n"
        "    a = b = None\n"
        "    try:\n"
        "        a = await create_owned_windows_subprocess(sys.executable, '-c', 'import time; time.sleep(60)')\n"
        "        b = await create_owned_windows_subprocess(sys.executable, '-c', 'import time; time.sleep(60)')\n"
        "        Path('ready.json').write_text(json.dumps({'a': a.pid, 'b': b.pid}))\n"
        "        while not Path('kill-a').exists(): await asyncio.sleep(0.01)\n"
        "        await BashTool._kill_process_tree(a)\n"
        "        Path('stopped.json').write_text(json.dumps({'a_returncode': a.returncode,\n"
        "            'b_running': b.returncode is None, 'b_members': b._box_agent_windows_job.active_processes()}))\n"
        "        while not Path('release-host').exists(): await asyncio.sleep(0.01)\n"
        "    finally:\n"
        "        if a is not None: await BashTool._kill_process_tree(a)\n"
        "        if b is not None: await BashTool._kill_process_tree(b)\n"
        "asyncio.run(main())\n",
        encoding="utf-8",
    )
    source_root = str(Path(__file__).resolve().parents[1])
    environment = {**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [
        source_root, os.environ.get("PYTHONPATH"),
    ]))}
    host = await bash_windows_job.create_owned_windows_subprocess(
        sys.executable, str(script), cwd=tmp_path, env=environment,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    outer = host._box_agent_windows_job
    identities = []
    try:
        ready = tmp_path / "ready.json"
        await _wait_until(lambda: ready.exists() or host.returncode is not None, timeout=10)
        assert ready.exists(), (await host.communicate())[1].decode(errors="replace")
        pids = json.loads(ready.read_text())
        for pid in [host.pid, pids["a"], pids["b"]]:
            handle = outer.api.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
            assert handle
            try:
                member = wintypes.BOOL()
                assert outer.api.IsProcessInJob(handle, outer.handle, ctypes.byref(member))
                assert member.value, "Host and both commands must belong to the outer Agent job"
            finally:
                outer.api.CloseHandle(handle)
            identities.append(_ProcessIdentity(pid))
        assert outer.active_processes() >= 3
        (tmp_path / "kill-a").touch()
        stopped = tmp_path / "stopped.json"
        await _wait_until(stopped.exists)
        result = json.loads(stopped.read_text())
        assert result["a_returncode"] is not None
        assert result["b_running"] and result["b_members"] >= 1
        assert identities[1].exited(), "Only A's inner job should terminate"
        assert not identities[0].exited(), "The shared Agent host must survive"
        assert not identities[2].exited(), "B in the same outer job must survive"
        assert outer.active_processes() >= 2
    finally:
        (tmp_path / "release-host").touch()
        await BashTool._kill_process_tree(host)
        await asyncio.wait_for(host.communicate(), timeout=2)
        for identity in identities:
            identity.close()


@windows_only
@pytest.mark.asyncio
async def test_foreground_cancel_reaps_orphan_that_keeps_pipe_open(tmp_path, monkeypatch):
    script = _orphan_script(tmp_path, hold_pipe=True)
    tool = BashTool(workspace_dir=str(tmp_path), non_interactive=True)
    tool._bundled_win_bash = None  # Exercise the Windows shell without requiring Git Bash.
    captured = []
    original = tool._create_subprocess

    async def capture(*args, **kwargs):
        process = await original(*args, **kwargs)
        captured.append(process)
        return process

    monkeypatch.setattr(tool, "_create_subprocess", capture)
    command = f"& '{sys.executable}' '{script}'"
    execution = asyncio.create_task(tool.execute(command=command, timeout=60))
    child = None
    try:
        await _wait_until(lambda: captured and captured[0].returncode is not None)
        child = _ProcessIdentity(int((tmp_path / "child.pid").read_text()))
        assert not child.exited()
        assert not execution.done(), "Child holds the pipe after shell exit"
        execution.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(execution, timeout=5)
        assert child.exited()
        assert captured[0]._box_agent_windows_job.handle is None
    finally:
        if not execution.done():
            execution.cancel()
        await asyncio.gather(execution, return_exceptions=True)
        if captured:
            await BashTool._kill_process_tree(captured[0])
        if child is not None:
            child.close()


@windows_only
@pytest.mark.asyncio
@pytest.mark.parametrize("failed_operation", ["assign", "resume"])
async def test_job_setup_failure_never_runs_command(tmp_path, monkeypatch, failed_operation):
    marker = tmp_path / "must-not-run"
    captured = []
    original_spawn = asyncio.create_subprocess_exec

    async def capture(*args, **kwargs):
        process = await original_spawn(*args, **kwargs)
        captured.append(process)
        return process

    def fail(*args):
        raise OSError("simulated job setup failure")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)
    monkeypatch.setattr(bash_windows_job.WindowsCommandJob, failed_operation, fail)
    with pytest.raises(OSError, match="simulated job setup failure"):
        await bash_windows_job.create_owned_windows_subprocess(
            sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).touch()",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
    assert not marker.exists()
    assert captured[0].returncode is not None
    assert captured[0]._box_agent_windows_job.handle is None


@windows_only
@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_count", [1, 3])
async def test_cancel_during_spawn_retains_ownership_until_shell_can_be_reaped(tmp_path, monkeypatch, cancel_count):
    ready, release = asyncio.Event(), asyncio.Event()
    captured = []
    original_spawn = asyncio.create_subprocess_exec

    async def delayed_spawn(*args, **kwargs):
        process = await original_spawn(*args, **kwargs)
        captured.append(process)
        ready.set()
        await release.wait()
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", delayed_spawn)
    tool = BashTool(workspace_dir=str(tmp_path), non_interactive=True)
    tool._bundled_win_bash = None
    task = asyncio.create_task(tool._create_subprocess("Start-Sleep -Seconds 60"))
    await asyncio.wait_for(ready.wait(), timeout=5)
    for _ in range(cancel_count):
        task.cancel()
        await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=5)
    assert captured[0].returncode is not None
    assert captured[0]._box_agent_windows_job.handle is None


@pytest.mark.asyncio
async def test_job_creation_failure_does_not_launch_unowned_command(monkeypatch):
    def fail():
        raise OSError("cannot create job")

    spawn = AsyncMock()
    monkeypatch.setattr(bash_windows_job, "WindowsCommandJob", fail)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(OSError, match="cannot create job"):
        await bash_windows_job.create_owned_windows_subprocess("never-run")
    spawn.assert_not_called()


@pytest.mark.asyncio
async def test_stalled_reap_does_not_wait_indefinitely(monkeypatch, caplog):
    class Process:
        pid = 123

        async def wait(self):
            await asyncio.Event().wait()

    monkeypatch.setattr(BashTool, "_kill_process_tree_windows", AsyncMock())
    monkeypatch.setattr(BashTool, "_kill_process_tree_unix", AsyncMock())
    await asyncio.wait_for(BashTool._kill_process_tree(Process()), timeout=3)
    assert "bash/reap_timeout" in caplog.text


@pytest.mark.asyncio
async def test_cleanup_error_converted_to_tool_result_remains_unconfirmed(tmp_path, monkeypatch):
    class Process:
        returncode = 0
        # Keep the foreground cleanup path active after the shell returns.
        _box_agent_windows_job = object()

        async def communicate(self):
            return b"command output", b""

    control = RunControl()
    tool = BashTool(workspace_dir=str(tmp_path), non_interactive=True)
    monkeypatch.setattr(tool, "_create_subprocess", AsyncMock(return_value=Process()))
    cleanup = AsyncMock(side_effect=OSError("process-tree exit could not be confirmed"))
    monkeypatch.setattr(tool, "_kill_process_tree", cleanup)
    with bind_tool_cancellation(lambda: False, control):
        result = await tool.execute(command="echo command output")
    assert not result.success
    assert "process-tree exit could not be confirmed" in result.error
    cleanup.assert_awaited_once()
    assert control.cleanup_failed
    assert not control.cleanup_confirmed
    assert control.needs_runtime_replacement


@pytest.mark.skipif(os.name == "nt", reason="Real POSIX process-group integration")
@pytest.mark.asyncio
async def test_unix_group_kills_child_after_parent_exits(tmp_path):
    script = _orphan_script(tmp_path, hold_pipe=True)
    process = await asyncio.create_subprocess_exec(
        sys.executable, str(script), cwd=tmp_path, start_new_session=True,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    communicate = asyncio.create_task(process.communicate())
    try:
        await _wait_until(lambda: process.returncode is not None)
        assert not communicate.done()
        await asyncio.wait_for(BashTool._kill_process_tree(process), timeout=6)
        await asyncio.wait_for(communicate, timeout=1)
    finally:
        await BashTool._kill_process_tree(process)
        if not communicate.done():
            communicate.cancel()
        await asyncio.gather(communicate, return_exceptions=True)
