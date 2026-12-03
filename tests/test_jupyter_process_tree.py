"""Sandbox preparation owns compiler/build descendants as well as the pip PID."""

import asyncio
import ctypes
import os
from pathlib import Path
import signal
import subprocess
import sys

import pytest

from box_agent.run_control import RunControl
from box_agent.tools import jupyter_tool
from box_agent.tools.base import bind_tool_cancellation


class _ChildIdentity:
    def __init__(self, pid):
        self.pid = pid
        self.handle = None
        if sys.platform == "win32":
            from ctypes import wintypes
            self.api = ctypes.WinDLL("kernel32", use_last_error=True)
            self.api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            self.api.OpenProcess.restype = wintypes.HANDLE
            self.api.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
            self.api.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
            self.api.CloseHandle.argtypes = [wintypes.HANDLE]
            self.handle = self.api.OpenProcess(0x100000 | 0x0001, False, pid)
            assert self.handle, "could not retain the test child's identity"

    def exited(self):
        if self.handle is not None:
            return self.api.WaitForSingleObject(self.handle, 0) == 0
        try:
            os.kill(self.pid, 0)
        except ProcessLookupError:
            return True
        # An orphan can briefly remain a zombie until init reaps it.
        status = Path(f"/proc/{self.pid}/stat")
        return status.is_file() and status.read_text().split(")", 1)[1].strip().startswith("Z")

    def close(self):
        if self.handle is not None:
            if not self.exited():
                self.api.TerminateProcess(self.handle, 1)
            self.api.CloseHandle(self.handle)
        elif not self.exited():
            os.kill(self.pid, signal.SIGKILL)


async def _until(predicate, timeout=5):
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, "test process did not become ready"
        await asyncio.sleep(0.01)


@pytest.mark.parametrize("exit_parent,interrupt", [(False, "cancel"), (True, "cancel"), (True, "timeout")])
async def test_sandbox_prepare_stops_build_descendant_and_preserves_peer(tmp_path, monkeypatch, exit_parent, interrupt):
    pid_path, heartbeat = tmp_path / "build.pid", tmp_path / "build.writes"
    writer = (
        "import os,pathlib,time\n"
        f"pathlib.Path({str(pid_path)!r}).write_text(str(os.getpid()))\n"
        "while True:\n"
        f" with pathlib.Path({str(heartbeat)!r}).open('a') as stream: stream.write('writing\\n')\n"
        " time.sleep(.02)\n"
    )
    script = tmp_path / "preparation.py"
    script.write_text(
        "import subprocess,sys,time\n"
        f"subprocess.Popen([sys.executable, '-u', '-c', {writer!r}])\n"
        + ("sys.exit(0)\n" if exit_parent else "time.sleep(60)\n"), encoding="utf-8",
    )
    spawn = asyncio.create_subprocess_exec
    parents = []

    async def create(*args, **kwargs):
        proc = await spawn(sys.executable, str(script), **kwargs)
        parents.append(proc)
        return proc

    monkeypatch.setattr(jupyter_tool.asyncio, "create_subprocess_exec", create)
    monkeypatch.setattr(jupyter_tool, "_KERNEL_STOP_TIMEOUT_SECONDS", 0.2)
    # Give the synthetic build enough time to spawn before its operation deadline.
    monkeypatch.setattr(jupyter_tool, "_SANDBOX_INSTALL_TIMEOUT_SECONDS", 1.0 if interrupt == "timeout" else 60)
    environment = jupyter_tool.SandboxEnvironment(base_dir=tmp_path / "environment")
    control = RunControl()
    with bind_tool_cancellation(lambda: control.cancelled, control):
        operation = asyncio.create_task(environment._create_venv(None))
    child = peer = None
    try:
        await _until(lambda: pid_path.exists() and heartbeat.exists())
        child = _ChildIdentity(int(pid_path.read_text()))
        if exit_parent:
            await _until(lambda: parents[0].returncode == 0)
        peer = await spawn(sys.executable, "-c", "import time; time.sleep(60)",
                           stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                           **({"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" else {}))
        if interrupt == "cancel":
            operation.cancel()
        with pytest.raises(asyncio.CancelledError if interrupt == "cancel" else RuntimeError):
            await asyncio.wait_for(operation, 4)
        await control.wait_cleanup(3)
        assert child.exited(), "the pip/preparation parent stopped but its build child is still writing"
        size = heartbeat.stat().st_size
        await asyncio.sleep(0.08)
        assert heartbeat.stat().st_size == size
        assert peer.returncode is None, "cleanup stopped an independent preparation process"
        assert control.cleanup_confirmed
    finally:
        if child is not None:
            child.close()
        await control.wait_cleanup(2)
        if peer is not None:
            if peer.returncode is None:
                peer.kill()
            await peer.wait()
        operation.cancel()
        for proc in parents:
            if proc.returncode is None:
                proc.kill()
            await proc.communicate()
        await asyncio.gather(operation, return_exceptions=True)
        await control.wait_cleanup(2)


async def test_successful_sandbox_preparation_reaps_detached_build_worker(tmp_path):
    pid_path, heartbeat = tmp_path / "build.pid", tmp_path / "build.writes"
    writer = (
        "import os,pathlib,time\n"
        f"pathlib.Path({str(pid_path)!r}).write_text(str(os.getpid()))\n"
        "while True:\n"
        f" with pathlib.Path({str(heartbeat)!r}).open('a') as stream: stream.write('writing\\n')\n"
        " time.sleep(.02)\n"
    )
    script = (
        "import pathlib,subprocess,sys,time\n"
        f"subprocess.Popen([sys.executable,'-u','-c',{writer!r}], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"while not pathlib.Path({str(heartbeat)!r}).exists(): time.sleep(.01)\n"
        "print('prepared', flush=True)\n"
    )
    proc = await jupyter_tool._create_sandbox_process(
        sys.executable, "-c", script, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    child = None
    try:
        await _until(lambda: heartbeat.exists())
        child = _ChildIdentity(int(pid_path.read_text()))
        output, errors = await jupyter_tool._communicate_sandbox_process(proc, operation="preparation", timeout=5)
        assert output.strip() == b"prepared" and not errors
        assert proc.returncode == 0
        assert child.exited(), "successful preparation leaked a detached build worker"
        if sys.platform == "win32":
            assert proc._box_agent_windows_job.handle is None
    finally:
        if child is not None:
            child.close()
        if proc.returncode is None:
            proc.kill()
        await proc.communicate()


async def test_cancelled_sandbox_spawn_keeps_original_owner_until_late_handle_is_reaped(monkeypatch):
    spawn = asyncio.create_subprocess_exec
    created, release = asyncio.Event(), asyncio.Event()
    processes = []

    async def delayed_spawn(*args, **kwargs):
        proc = await spawn(*args, **kwargs)
        processes.append(proc)
        created.set()
        await release.wait()
        return proc

    monkeypatch.setattr(jupyter_tool.asyncio, "create_subprocess_exec", delayed_spawn)
    monkeypatch.setattr(jupyter_tool, "_KERNEL_STOP_TIMEOUT_SECONDS", 0.05)
    owner, next_run = RunControl(), RunControl()
    with bind_tool_cancellation(lambda: owner.cancelled, owner):
        operation = asyncio.create_task(jupyter_tool._create_sandbox_process(
            sys.executable, "-c", "import time; time.sleep(60)",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        ))
    try:
        await asyncio.wait_for(created.wait(), 3)
        operation.cancel()
        await asyncio.sleep(0.01)
        operation.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(operation, 1)
        assert not owner.cleanup_confirmed
        with bind_tool_cancellation(lambda: next_run.cancelled, next_run):
            release.set()
            await owner.wait_cleanup(3)
        assert owner.cleanup_confirmed
        assert next_run.cleanup_confirmed
        assert processes[0].returncode is not None
        if sys.platform == "win32":
            assert processes[0]._box_agent_windows_job.handle is None
    finally:
        release.set()
        operation.cancel()
        await asyncio.gather(operation, return_exceptions=True)
        await owner.wait_cleanup(3)
        for proc in processes:
            if proc.returncode is None:
                proc.kill()
            await proc.communicate()


async def test_sandbox_pipe_error_still_closes_owned_process_tree(monkeypatch):
    proc = await jupyter_tool._create_sandbox_process(
        sys.executable, "-c", "import time; time.sleep(60)",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    communicate = proc.communicate
    failed = False

    async def broken_pipe_once():
        nonlocal failed
        if not failed:
            failed = True
            raise OSError("synthetic read pipe failure")
        return await communicate()

    monkeypatch.setattr(proc, "communicate", broken_pipe_once)
    try:
        with pytest.raises(OSError, match="synthetic read pipe failure"):
            await jupyter_tool._communicate_sandbox_process(proc, operation="preparation", timeout=5)
        assert proc.returncode is not None
        if sys.platform == "win32":
            assert proc._box_agent_windows_job.handle is None
    finally:
        if proc.returncode is None:
            proc.kill()
        await communicate()
