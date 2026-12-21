"""Regression tests for lossless, consumable background Bash output."""

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import box_agent.tools.bash_tool as bash


@pytest.fixture
def manager(monkeypatch):
    monkeypatch.setattr(bash.BackgroundShellManager, "_shells", {})
    monkeypatch.setattr(bash.BackgroundShellManager, "_monitor_tasks", {})
    yield bash.BackgroundShellManager
    for shell in bash.BackgroundShellManager._shells.values():
        shell._output.close()
    assert not bash.BackgroundShellManager._monitor_tasks


def make_shell(bash_id="shell", *, owner="owner", returncode=None):
    process = SimpleNamespace(returncode=returncode, pid=123456)
    return bash.BackgroundShell(bash_id, "test", process, 0, owner_id=owner, lifetime="runtime")


@pytest.mark.asyncio
@pytest.mark.parametrize("code, status", [(0, "completed"), (7, "failed")])
async def test_wait_wakes_on_silent_exit_and_retains_real_exit_status(manager, code, status):
    shell = make_shell()
    manager.add(shell)
    tool = bash.BashOutputTool("owner")
    poll = await tool.execute(shell.bash_id)
    assert poll.status == "running" and poll.exit_code is None
    assert "[status]:\nrunning" in poll.content and "[exit_code]" not in poll.content
    pending = asyncio.create_task(tool.execute(shell.bash_id, wait_seconds=30))
    await asyncio.sleep(0)
    assert not pending.done()
    shell.update_status(False, code)
    result = await asyncio.wait_for(pending, 1)
    assert result.success and result.status == status and result.exit_code == code
    assert f"[status]:\n{status}" in result.content and f"[exit_code]:\n{code}" in result.content
    assert (await asyncio.wait_for(tool.execute(shell.bash_id, wait_seconds=30), 1)).status == status


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX inherited stdout")
@pytest.mark.parametrize("mode", ["output", "completion"])
@pytest.mark.parametrize("code", [0, 7])
async def test_shell_exit_wakes_wait_before_inherited_stdout_closes(manager, tmp_path, mode, code):
    tool = bash.BashTool(workspace_dir=str(tmp_path), process_owner_id="owner")
    reader = bash.BashOutputTool("owner")
    started = await tool.execute(
        "while [ ! -f go ]; do sleep 0.02; done; "
        "(while [ ! -f release ]; do sleep 0.02; done; printf tail) & "
        f"exit {code}",
        run_in_background=True,
    )
    assert started.success, started.error
    monitor = manager._monitor_tasks[started.bash_id]
    try:
        pending = asyncio.create_task(reader.execute(started.bash_id, wait_seconds=30, wait_for=mode))
        await asyncio.sleep(0)
        assert not pending.done()
        (tmp_path / "go").touch()
        result = await asyncio.wait_for(pending, 3)
        assert result.status == ("failed" if code else "completed")
        assert result.exit_code == code and not monitor.done()
        assert (await reader.execute(started.bash_id)).exit_code == code
        (tmp_path / "release").touch()
        await asyncio.wait_for(asyncio.shield(monitor), 3)
        tail = await reader.execute(started.bash_id)
        assert tail.stdout == "tail" and tail.exit_code == code
        assert (await reader.execute(started.bash_id)).stdout == ""
    finally:
        (tmp_path / "go").touch()
        (tmp_path / "release").touch()
        await tool.cleanup_background_processes()


@pytest.mark.asyncio
async def test_completion_includes_buffered_tail_if_shell_exited_before_reader_starts(manager):
    shell = make_shell(returncode=7)
    shell.process.stdout = SimpleNamespace(read=AsyncMock(side_effect=[b"final", b""]))
    shell.process.wait = AsyncMock(return_value=7)
    manager.add(shell)
    await manager.start_monitor(shell.bash_id)
    monitor = manager._monitor_tasks[shell.bash_id]
    result = await bash.BashOutputTool("owner").execute(shell.bash_id, wait_seconds=1, wait_for="completion")
    await asyncio.wait_for(monitor, 1)
    assert result.status == "failed" and result.exit_code == 7
    assert result.stdout == "final" and shell.get_new_output() == []


@pytest.mark.asyncio
async def test_wait_reads_matching_lines_or_waits_for_completion_without_losing_output(manager):
    shell = make_shell()
    manager.add(shell)
    tool = bash.BashOutputTool("owner")
    shell.add_output("unrelated")
    pending = asyncio.create_task(tool.execute(shell.bash_id, filter_str="frame", wait_seconds=30))
    await asyncio.sleep(0)
    assert not pending.done()
    shell.add_output("frame 1")
    result = await asyncio.wait_for(pending, 1)
    assert result.status == "running" and result.stdout == "frame 1"
    shell.add_output("frame 2")
    assert (await asyncio.wait_for(tool.execute(shell.bash_id, wait_seconds=30), 1)).stdout == "frame 2"
    shell.add_output("frame 3")
    pending = asyncio.create_task(tool.execute(shell.bash_id, wait_seconds=30, wait_for="completion"))
    await asyncio.sleep(0)
    assert not pending.done()
    shell.add_output("frame 4")
    shell.update_status(False, 0)
    result = await asyncio.wait_for(pending, 1)
    assert result.status == "completed" and result.stdout == "frame 3\nframe 4"
    assert (await tool.execute(shell.bash_id)).stdout == ""


@pytest.mark.asyncio
async def test_wait_timeout_cancellation_and_invalid_requests_leave_shell_available(manager):
    shell = make_shell()
    manager.add(shell)
    tool = bash.BashOutputTool("owner")
    result = await tool.execute(shell.bash_id, wait_seconds=0.01)
    assert result.success and result.status == "running"
    shell.add_output("progress")
    result = await tool.execute(shell.bash_id, wait_seconds=0.01, wait_for="completion")
    assert result.status == "running" and result.stdout == "progress"
    shell.add_output("retained")
    denied = await asyncio.wait_for(bash.BashOutputTool("peer").execute(shell.bash_id, wait_seconds=30), 1)
    assert not denied.success and "Shell not found" in denied.error
    for options in ({"wait_for": "never"}, {"wait_seconds": -1}, {"wait_seconds": float("nan")},
                    {"wait_seconds": 301}, {"wait_seconds": True}):
        assert not (await tool.execute(shell.bash_id, **options)).success
    pending = asyncio.create_task(tool.execute(shell.bash_id, wait_seconds=30, wait_for="completion"))
    await asyncio.sleep(0)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert shell.status == "running" and (await tool.execute(shell.bash_id)).stdout == "retained"


def test_unterminated_utf8_line_survives_chunk_boundaries_and_polls(monkeypatch):
    monkeypatch.setattr(bash, "_BACKGROUND_MEMORY_BYTES", 64)
    buffer = bash._BackgroundOutputBuffer()
    expected = "中文🙂" * 30_000
    payload = expected.encode()
    try:
        for start in range(0, len(payload), 65537):
            buffer.append(payload[start:start + 65537])
            assert buffer.take_lines() == []
        stream = buffer._stream
        assert stream._rolled
        buffer.finish()
        assert buffer.take_lines() == [expected]
        assert buffer.take_lines() == []
        assert buffer.size == 0
        assert stream.closed
        assert buffer._stream is None
    finally:
        buffer.close()


def test_poll_preserves_large_incomplete_tail_and_line_filter_semantics(monkeypatch):
    monkeypatch.setattr(bash, "_BACKGROUND_MEMORY_BYTES", 64)
    shell = make_shell()
    tail = b"z" * 100_000
    try:
        shell._output.append(b"first\r\n\n" + tail)
        old_stream = shell._output._stream
        assert shell.get_new_output() == ["first\r", ""]
        assert old_stream.closed
        assert shell._output.size == len(tail)
        assert shell._output._stream._rolled
        shell._output.append(b"\nkeep\nskip\n")
        assert shell.get_new_output("keep") == ["keep"]
        assert shell.get_new_output() == []
        assert shell._output.size == 0
        shell.add_output("invalid regex returns all lines")
        assert shell.get_new_output("[") == ["invalid regex returns all lines"]
    finally:
        shell._output.close()


@pytest.mark.asyncio
async def test_repeated_reads_release_consumed_output_without_exposing_peer_data(manager):
    shell = make_shell()
    manager.add(shell)
    owner = bash.BashOutputTool("owner")
    peer = bash.BashOutputTool("peer")
    for batch in range(8):
        expected = f"batch-{batch}:" + "x" * (512 * 1024)
        shell.add_output(expected)
        stream = shell._output._stream
        assert stream._rolled
        rejected = await peer.execute(shell.bash_id)
        assert not rejected.success
        result = await owner.execute(shell.bash_id)
        assert result.success
        assert expected in result.persistence_content
        assert "[status]:\nrunning" in result.persistence_content
        assert len(result.stdout) <= bash.MAX_BASH_OUTPUT_CHARS + 500
        assert result.raw_output["original_stdout_chars"] == len(expected)
        assert stream.closed
        assert shell._output.size == 0
        assert shell._output._stream is None
        assert (await owner.execute(shell.bash_id)).stdout == ""


@pytest.mark.asyncio
async def test_read_failure_is_reported_once_without_retrying_or_losing_prior_output(manager):
    shell = make_shell()
    shell._output.append(b"partial")
    shell.process.stdout = SimpleNamespace(read=AsyncMock(side_effect=OSError("read failed")))
    shell.process.wait = AsyncMock(return_value=0)
    manager.add(shell)
    pending = asyncio.create_task(bash.BashOutputTool("owner").execute(shell.bash_id, wait_seconds=30))
    await asyncio.sleep(0)
    assert not pending.done()
    await manager.start_monitor(shell.bash_id)
    await asyncio.wait_for(manager._monitor_tasks[shell.bash_id], 5)
    result = await asyncio.wait_for(pending, 1)
    assert not result.success
    assert "read failed" in result.error
    assert "[status]:\nerror" in result.content
    assert "partial" in result.content and "[exit_code]" not in result.content
    assert "partial" not in result.error and "[status]" not in result.error
    assert result.stdout == "partial"
    assert shell.status == "error"
    assert result.status == "error" and result.exit_code is None
    assert manager.get(shell.bash_id) is shell
    shell.process.stdout.read.assert_awaited_once()
    shell.process.wait.assert_not_awaited()
    shell.process.returncode = 7
    later = await bash.BashOutputTool("owner").execute(shell.bash_id)
    assert later.status == "error" and later.exit_code == 7 and later.stdout == ""
    assert "[exit_code]:\n7" in later.content and "partial" not in later.content
    assert later.error == result.error


@pytest.mark.asyncio
async def test_stdout_eof_exposes_partial_line_while_process_is_still_running(manager):
    shell = make_shell()
    shell.process.stdout = SimpleNamespace(read=AsyncMock(side_effect=[b"last line", b""]))
    waiting = asyncio.Event()
    finish = asyncio.Event()

    async def wait():
        waiting.set()
        await finish.wait()
        return 0

    shell.process.wait = wait
    manager.add(shell)
    await manager.start_monitor(shell.bash_id)
    monitor = manager._monitor_tasks[shell.bash_id]
    try:
        await asyncio.wait_for(waiting.wait(), 5)
        result = await bash.BashOutputTool("owner").execute(shell.bash_id)
        assert result.success
        assert result.stdout == "last line"
        assert shell.status == "running"
    finally:
        finish.set()
        await asyncio.wait_for(monitor, 5)


@pytest.mark.asyncio
async def test_spool_write_failure_is_reported_and_does_not_retry(manager, monkeypatch):
    shell = make_shell()
    shell.process.stdout = SimpleNamespace(read=AsyncMock(return_value=b"line\n"))
    shell.process.wait = AsyncMock()
    manager.add(shell)

    def disk_full(*args, **kwargs):
        raise OSError("no space left")

    monkeypatch.setattr(bash.tempfile, "SpooledTemporaryFile", disk_full)
    await manager.start_monitor(shell.bash_id)
    await asyncio.wait_for(manager._monitor_tasks[shell.bash_id], 5)
    result = await bash.BashOutputTool("owner").execute(shell.bash_id)
    assert not result.success
    assert "no space left" in result.error
    shell.process.stdout.read.assert_awaited_once()


@pytest.mark.asyncio
async def test_completed_history_expires_only_after_output_is_consumed(manager, monkeypatch):
    monkeypatch.setattr(bash, "_MAX_RETAINED_COMPLETED_SHELLS", 2)

    def no_group(*args):
        raise ProcessLookupError

    monkeypatch.setattr(bash.os, "killpg", no_group, raising=False)
    for index in range(5):
        shell = make_shell(str(index), returncode=0)
        shell.add_output(f"result-{index}")
        shell.update_status(False, 0)
        manager.add(shell)
    assert len(manager._shells) == 5  # Unread results never expire.
    for index in range(5):
        result = await bash.BashOutputTool("owner").execute(str(index))
        assert result.success
        assert result.stdout == f"result-{index}"
    assert manager.get_available_ids("owner") == ["3", "4"]
    expired = await bash.BashOutputTool("owner").execute("0")
    assert not expired.success
    assert "Shell not found" in expired.error
    assert (await bash.BashOutputTool("owner").execute("4")).success


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process-group liveness")
def test_history_pruning_preserves_live_groups_readers_and_failed_reads(manager, monkeypatch):
    monkeypatch.setattr(bash, "_MAX_RETAINED_COMPLETED_SHELLS", 0)
    group = make_shell("child-group", returncode=0)
    group.update_status(False, 0)
    monkeypatch.setattr(bash.os, "killpg", lambda *args: None)
    manager.add(group)
    running = make_shell("running")
    manager.add(running)
    failed = make_shell("read-error", returncode=0)
    failed.output_error = "disk full"
    failed.update_status(False, 0)
    manager.add(failed)
    reader = make_shell("draining", returncode=0)
    reader.update_status(False, 0)
    manager._monitor_tasks[reader.bash_id] = object()
    manager.add(reader)
    assert set(manager._shells) == {"child-group", "running", "read-error", "draining"}
    manager._monitor_tasks.clear()


@pytest.mark.asyncio
async def test_wait_reports_termination_even_if_monitor_observes_exit_before_kill_returns(manager, monkeypatch):
    shell = make_shell()
    shell.process.stdout = None
    exited = asyncio.Event()

    async def wait():
        await exited.wait()
        return shell.process.returncode

    async def kill(process):
        process.returncode = -15
        exited.set()
        await monitor
        assert (await asyncio.wait_for(pending, 1)).status == "terminated"

    shell.process.wait = wait
    manager.add(shell)
    await manager.start_monitor(shell.bash_id)
    monitor = manager._monitor_tasks[shell.bash_id]
    monkeypatch.setattr(bash.BashTool, "_kill_process_tree", kill)
    pending = asyncio.create_task(bash.BashOutputTool("owner").execute(shell.bash_id, wait_seconds=30))
    result = await bash.BashKillTool("owner").execute(shell.bash_id)
    assert result.success, result.error
    assert result.status == "terminated" and result.exit_code == -15


@pytest.mark.asyncio
async def test_kill_drains_final_partial_output_and_closes_spool(manager):
    shell = make_shell()
    killed = asyncio.Event()
    expected = "final:" + "x" * (512 * 1024)

    async def final_read(size):
        await killed.wait()
        shell.process.stdout.read.side_effect = None
        shell.process.stdout.read.return_value = b""
        return expected.encode()

    async def terminate():
        shell.status = "terminated"
        shell.process.returncode = shell.exit_code = -15
        killed.set()

    shell.process.stdout = SimpleNamespace(read=AsyncMock(side_effect=final_read))
    shell.process.wait = AsyncMock(return_value=-15)
    shell.terminate = terminate
    manager.add(shell)
    await manager.start_monitor(shell.bash_id)
    result = await asyncio.wait_for(bash.BashKillTool("owner").execute(shell.bash_id), 5)
    assert result.success
    assert expected in result.persistence_content
    assert len(result.stdout) <= bash.MAX_BASH_OUTPUT_CHARS + 500
    assert result.exit_code == -15
    assert result.status == "terminated"
    assert shell.status == "terminated"
    assert shell._output._stream is None
    assert not manager._shells
    assert not manager._monitor_tasks


@pytest.mark.asyncio
async def test_cleanup_closes_unread_spool_without_materializing_output(manager, monkeypatch):
    shell = make_shell()
    shell.add_output("x" * (512 * 1024))
    stream = shell._output._stream
    shell.terminate = AsyncMock()
    manager.add(shell)

    def unexpected_read(*args):
        pytest.fail("cleanup must not materialize unread output")

    monkeypatch.setattr(shell, "get_new_output", unexpected_read)
    assert await manager.terminate_owner("owner") == [shell.bash_id]
    assert stream.closed
    assert shell._output.size == 0


@pytest.mark.asyncio
async def test_blocked_reader_has_bounded_stop_and_explicit_drain_failure(manager):
    shell = make_shell()
    waiting = asyncio.Event()

    async def read(size):
        waiting.set()
        await asyncio.Event().wait()

    shell.process.stdout = SimpleNamespace(read=AsyncMock(side_effect=read))
    shell.process._transport = Mock()
    shell.terminate = AsyncMock()
    manager.add(shell)
    await manager.start_monitor(shell.bash_id)
    await asyncio.wait_for(waiting.wait(), 5)
    result = await asyncio.wait_for(bash.BashKillTool("owner").execute(shell.bash_id), 5)
    assert not result.success
    assert "Timed out draining" in result.error
    assert not manager._monitor_tasks
    assert not manager._shells
    shell.process._transport.close.assert_called_once()


@pytest.mark.asyncio
async def test_cancelled_drain_still_closes_process_transport(manager):
    shell = make_shell()
    waiting = asyncio.Event()
    terminated = asyncio.Event()

    async def read(size):
        waiting.set()
        await asyncio.Event().wait()

    async def terminate():
        terminated.set()

    shell.process.stdout = SimpleNamespace(read=AsyncMock(side_effect=read))
    shell.process._transport = Mock()
    shell.terminate = terminate
    manager.add(shell)
    await manager.start_monitor(shell.bash_id)
    await asyncio.wait_for(waiting.wait(), 5)
    stopped = asyncio.create_task(manager.terminate(shell.bash_id))
    try:
        await asyncio.wait_for(terminated.wait(), 5)
        stopped.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(stopped, 5)
        shell.process._transport.close.assert_called_once()
        assert not manager._monitor_tasks
        assert not manager._shells
    finally:
        stopped.cancel()
        await asyncio.gather(stopped, return_exceptions=True)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX subprocess integration")
@pytest.mark.asyncio
@pytest.mark.parametrize("stop_scope", ["kill", "owner", "runtime"])
@pytest.mark.parametrize("fast_exit", [False, True], ids=["normal-exit", "fast-exit"])
async def test_stop_after_spool_failure_closes_paused_pipe_without_gc(
    manager, tmp_path, monkeypatch, stop_scope, fast_exit,
):
    script = tmp_path / "flood.py"
    script.write_text(
        "import sys,time\n"
        "sys.stdout.buffer.write(b'x' * (1024 * 1024))\n"
        "sys.stdout.buffer.flush()\ntime.sleep(30)\n"
    )
    tool = bash.BashTool(process_owner_id="owner")
    spool_factory = bash.tempfile.SpooledTemporaryFile

    class FailingSpool:
        def __init__(self, *args, **kwargs):
            self.stream = spool_factory(*args, **kwargs)

        def __getattr__(self, name):
            return getattr(self.stream, name)

        def write(self, data):
            if self.stream.tell() + len(data) > 256 * 1024:
                raise OSError(28, "synthetic disk full")
            return self.stream.write(data)

    async def create_process(*args, **kwargs):
        return await asyncio.create_subprocess_exec(
            sys.executable, str(script), stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT, start_new_session=True,
        )

    monkeypatch.setattr(tool, "_create_subprocess", create_process)
    monkeypatch.setattr(bash.tempfile, "SpooledTemporaryFile", FailingSpool)
    if fast_exit:
        async def kill_before_exit_callback(process):
            # Model the group disappearing before the asyncio exit callback.
            import os
            import signal
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        monkeypatch.setattr(bash.BashTool, "_kill_process_tree_unix", kill_before_exit_callback)
    started = await tool.execute("synthetic flood", run_in_background=True, lifetime="runtime")
    assert started.success
    shell = manager.get(started.bash_id)
    transport = shell.process._transport
    pipe = transport.get_pipe_transport(1)
    pipe_file = pipe.get_extra_info("pipe")

    async def wait_for_backpressure():
        while shell.status != "error" or not shell.process.stdout._paused:
            await asyncio.sleep(.01)

    try:
        await asyncio.wait_for(wait_for_backpressure(), 5)
        assert shell.bash_id not in manager._monitor_tasks
        assert not pipe.is_closing()
        assert not pipe_file.closed
        if stop_scope == "kill":
            result = await asyncio.wait_for(bash.BashKillTool("owner").execute(shell.bash_id), 5)
            assert not result.success
            assert "synthetic disk full" in result.error
            assert result.persistence_content is not None
        elif stop_scope == "owner":
            assert await asyncio.wait_for(manager.terminate_owner("owner"), 5) == [shell.bash_id]
        else:
            assert await asyncio.wait_for(manager.terminate_all(), 5) == [shell.bash_id]
        # Keep strong references so GC cannot make an incomplete cleanup pass.
        assert shell.process.returncode is not None
        assert pipe.is_closing()
        assert pipe_file.closed
        assert shell._output._stream is None
        assert not manager._shells
        assert not manager._monitor_tasks
    finally:
        transport.close()
        await tool._kill_process_tree(shell.process)
        await asyncio.sleep(0)
        await tool.cleanup_background_processes()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX subprocess integration")
@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["x" * 65537, "x" * 1048576, "中文🙂" * 100000],
                         ids=["64k-plus-one", "1m", "utf8"])
async def test_live_process_long_line_is_complete_before_exit(manager, tmp_path, monkeypatch, text):
    payload = tmp_path / "payload"
    payload.write_bytes(text.encode() + b"\n")
    release = tmp_path / "release"
    script = tmp_path / "producer.py"
    script.write_text(
        "import sys,time\nfrom pathlib import Path\n"
        f"sys.stdout.buffer.write(Path({str(payload)!r}).read_bytes())\n"
        "sys.stdout.buffer.flush()\n"
        "for _ in range(1000):\n"
        f"    if Path({str(release)!r}).exists(): break\n"
        "    time.sleep(.01)\n"
        "sys.stdout.write('END')\nsys.stdout.flush()\n"
    )
    tool = bash.BashTool(process_owner_id="owner")

    async def create_process(*args, **kwargs):
        return await asyncio.create_subprocess_exec(
            sys.executable, str(script), stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT, start_new_session=True,
        )

    monkeypatch.setattr(tool, "_create_subprocess", create_process)
    try:
        started = await tool.execute("synthetic producer", run_in_background=True, lifetime="runtime")
        assert started.success
        shell = manager.get(started.bash_id)
        result = await asyncio.wait_for(
            bash.BashOutputTool("owner").execute(started.bash_id, wait_seconds=30), 5,
        )
        assert result.success
        assert result.status == "running" and result.exit_code is None
        assert shell.process.returncode is None
        assert text in result.persistence_content
        assert result.raw_output["original_stdout_chars"] == len(text)
        assert shell._output.size == 0
        monitor = manager._monitor_tasks[started.bash_id]
        release.touch()
        await asyncio.wait_for(asyncio.shield(monitor), 5)
        final = await bash.BashOutputTool("owner").execute(started.bash_id)
        assert final.success
        assert final.stdout == "END"
        assert final.exit_code == 0
    finally:
        release.touch()
        await tool.cleanup_background_processes()
