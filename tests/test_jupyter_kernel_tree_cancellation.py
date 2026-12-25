"""A stopped kernel owns its descendants without affecting a peer kernel."""

import asyncio
import ctypes
from ctypes import wintypes
from pathlib import Path
import os
import signal
import sys

import pytest

from box_agent.tools.jupyter_tool import JupyterKernelSession, SandboxEnvironment


class _ChildHandle:
    def __init__(self, pid):
        self.pid = pid
        if sys.platform != "win32":
            self.handle = None
            return
        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        self.api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.api.OpenProcess.restype = wintypes.HANDLE
        self.api.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        self.api.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        self.api.CloseHandle.argtypes = [wintypes.HANDLE]
        self.handle = self.api.OpenProcess(0x100000 | 0x0001, False, pid)
        assert self.handle

    def exited(self):
        if self.handle is None:
            try:
                os.kill(self.pid, 0)
            except ProcessLookupError:
                return True
            status = Path(f"/proc/{self.pid}/stat")
            return status.exists() and status.read_text().split(")", 1)[1].strip().startswith("Z")
        return self.api.WaitForSingleObject(self.handle, 0) == 0

    def close(self):
        if self.handle is None:
            if not self.exited():
                os.kill(self.pid, signal.SIGKILL)
            return
        if not self.exited():
            self.api.TerminateProcess(self.handle, 1)
        self.api.CloseHandle(self.handle)


async def _until(predicate):
    deadline = asyncio.get_running_loop().time() + 5
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline
        await asyncio.sleep(0.02)


@pytest.mark.parametrize("parent_exited", [False, True])
async def test_stopping_real_kernel_stops_its_child_and_preserves_peer(tmp_path, parent_exited):
    environment = SandboxEnvironment(base_dir=tmp_path / "env", python_path=Path(sys.executable))
    first = JupyterKernelSession("first", tmp_path / "a", environment)
    peer = JupyterKernelSession("peer", tmp_path / "b", environment)
    pid_file, heartbeat = tmp_path / "child.pid", tmp_path / "child.writes"
    child = None
    try:
        await first.start()
        await peer.start()
        result = await asyncio.to_thread(peer.execute, "peer_counter = 17", 10)
        assert result.error is None
        writer = (
            "import os,pathlib,time\n"
            f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
            "while True:\n"
            f" with pathlib.Path({str(heartbeat)!r}).open('a') as stream: stream.write('alive\\n')\n"
            " time.sleep(.02)\n"
        )
        result = await asyncio.to_thread(
            first.execute,
            "import subprocess,sys\n"
            f"child = subprocess.Popen([sys.executable, '-u', '-c', {writer!r}], "
            "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)", 10,
        )
        assert result.error is None
        await _until(lambda: pid_file.exists() and heartbeat.exists())
        child = _ChildHandle(int(pid_file.read_text()))
        if parent_exited:
            process = first._km.provisioner.process
            process.kill()
            if sys.platform != "win32":
                await _until(lambda: not first.is_alive())
                assert process.returncode is None, "liveness probing reaped the group leader"
            else:
                await asyncio.to_thread(process.wait, 5)
        await first.stop()
        result = await asyncio.to_thread(peer.execute, "print(peer_counter + 1)", 10)
        print({"parent_exited_before_stop": parent_exited, "child_exited": child.exited(),
               "peer_output": result.output, "peer_error": result.error})
        assert result.error is None and result.output.strip() == "18"
        assert child.exited(), "kernel stopped but its child continues writing"
        size = heartbeat.stat().st_size
        await asyncio.sleep(0.1)
        assert heartbeat.stat().st_size == size
    finally:
        if child is not None:
            child.close()
        await first.stop()
        await peer.stop()


@pytest.mark.parametrize("channel_error", [False, True])
async def test_kernel_stop_signals_owned_group_after_leader_already_exited(tmp_path, monkeypatch, channel_error):
    from box_agent.tools import jupyter_tool
    from types import SimpleNamespace

    session = JupyterKernelSession("orphaned", tmp_path, object())
    session._process_group_id = 31337
    if channel_error:
        def fail_channels():
            raise OSError("synthetic channels failure")
        session._kc = SimpleNamespace(stop_channels=fail_channels)
    calls = []
    gone = False

    def killpg(pgid, signum):
        nonlocal gone
        calls.append((pgid, signum))
        if gone:
            raise ProcessLookupError
        if signum == signal.SIGKILL:
            gone = True

    ticks = iter([0, 2, 3, 3])
    monkeypatch.setattr(jupyter_tool.os, "killpg", killpg, raising=False)
    monkeypatch.setattr(jupyter_tool.signal, "SIGKILL", 9, raising=False)
    monkeypatch.setattr(jupyter_tool, "monotonic", lambda: next(ticks))
    if channel_error:
        with pytest.raises(OSError, match="synthetic channels failure"):
            await session.stop()
    else:
        await session.stop()
    assert calls == [(31337, signal.SIGTERM), (31337, 0), (31337, 9), (31337, 0)]
    assert session._process_group_id is None


@pytest.mark.parametrize("live_child", [False, True])
async def test_kernel_reaps_zombie_only_after_owned_group_signals(tmp_path, monkeypatch, live_child):
    from box_agent.tools import jupyter_tool
    from types import SimpleNamespace

    session = JupyterKernelSession("zombie", tmp_path, object())
    session._process_group_id = 31337
    signals, reaped = [], False

    def killpg(pgid, signum):
        nonlocal live_child
        assert pgid == 31337
        if reaped:
            assert signum == 0, "a recycled PGID must never receive a late signal"
            raise ProcessLookupError
        if signum:
            signals.append(signum)
            if signum == signal.SIGKILL:
                live_child = False
        elif not live_child:
            raise PermissionError("unreaped zombie leader")

    async def shutdown(now):
        nonlocal reaped
        assert not live_child, "KernelManager reaped before the owned child stopped"
        reaped = True

    session._km = SimpleNamespace(_async_shutdown_kernel=shutdown)
    monkeypatch.setattr(jupyter_tool.os, "killpg", killpg, raising=False)
    ticks = iter(range(100))
    monkeypatch.setattr(jupyter_tool, "monotonic", lambda: next(ticks))
    await session.stop()
    assert reaped and signals[0] == signal.SIGTERM
    assert session._process_group_id is None


async def test_kernel_never_signals_a_group_after_external_reaping(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from box_agent.tools import jupyter_tool

    session = JupyterKernelSession("reaped", tmp_path, object())
    session._process_group_id = 31337
    session._km = SimpleNamespace(provisioner=SimpleNamespace(process=SimpleNamespace(returncode=0)))
    signals = []
    monkeypatch.setattr(jupyter_tool.os, "killpg", lambda *args: signals.append(args), raising=False)
    with pytest.raises(RuntimeError, match="already reaped"):
        await session.stop()
    assert not signals
    assert session._process_group_id == 31337
    assert session._km is not None


@pytest.mark.skipif(sys.platform != "win32", reason="Windows suspended startup ownership")
async def test_failed_kernel_assignment_preserves_suspended_process_for_cleanup(tmp_path, monkeypatch):
    from box_agent.tools.bash_windows_job import WindowsCommandJob

    def reject_assignment(self, pid):
        raise OSError("synthetic job assignment failure")

    monkeypatch.setattr(WindowsCommandJob, "assign", reject_assignment)
    environment = SandboxEnvironment(base_dir=tmp_path / "env", python_path=Path(sys.executable))
    session = JupyterKernelSession("failed-start", tmp_path, environment)
    try:
        with pytest.raises(OSError, match="synthetic job assignment failure"):
            await session.start()
        process = session._km.provisioner.process
        assert process.poll() is None and session._windows_job is not None
        await session.stop()
        assert process.poll() is not None
        assert session._windows_job is None and session._km is None
    finally:
        await session.stop()


async def test_failed_kernel_job_stop_keeps_handle_for_retry(tmp_path):
    class Job:
        attempts = 0
        closed = False

        async def terminate(self):
            self.attempts += 1
            if self.attempts == 1:
                raise TimeoutError("synthetic job exit delay")

        def close(self):
            self.closed = True

    session = JupyterKernelSession("delayed-stop", tmp_path, object())
    job = session._windows_job = Job()
    with pytest.raises(TimeoutError, match="synthetic job exit delay"):
        await session.stop()
    assert session._windows_job is job and not job.closed
    await session.stop()
    assert job.closed and job.attempts == 2 and session._windows_job is None


@pytest.mark.parametrize("retired_retry", [False, True])
@pytest.mark.parametrize("group_disappeared", [False, True])
async def test_group_cleanup_retry_without_context_clears_original_run_failure(
    tmp_path, monkeypatch, retired_retry, group_disappeared,
):
    from box_agent.run_control import RunControl
    from box_agent.tools import jupyter_tool
    from box_agent.tools.base import bind_tool_cancellation, current_tool_run_control
    from box_agent.tools.jupyter_tool import JupyterSandboxTool

    control = RunControl()
    session = JupyterKernelSession("group-retry", tmp_path, object())
    session._process_group_id = 31337
    attempts = 0

    def killpg(pgid, signum):
        if group_disappeared and attempts:
            raise ProcessLookupError

    async def group_stop():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("synthetic group cleanup failure")
        session._process_group_id = None

    monkeypatch.setattr(jupyter_tool.os, "killpg", killpg, raising=False)
    monkeypatch.setattr(session, "_stop_process_group", group_stop)

    async def stop():
        if retired_retry:
            await JupyterSandboxTool._stop_kernel("group-retry", session)
        else:
            await session.stop()

    with bind_tool_cancellation(lambda: control.cancelled, control):
        with pytest.raises(OSError, match="synthetic group cleanup failure"):
            await stop()
    assert control.cleanup_failed and not control.cleanup_confirmed
    assert current_tool_run_control() is None
    await stop()
    await control.wait_cleanup(1)
    print({"retired_retry": retired_retry, "group_disappeared": group_disappeared,
           "cleanup_confirmed": control.cleanup_confirmed})
    assert control.cleanup_confirmed
