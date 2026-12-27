"""Regression tests for lossless, consumable background Bash output via unified job tools."""

import asyncio
import sys
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import box_agent.tools.bash_tool as bash
from box_agent.injections import InjectionManager
from box_agent.tools.base import ToolInvocationContext
from box_agent.tools.jobs import (
    MAX_JOB_OUTPUT_CHARS,
    BackgroundJob,
    BackgroundJobRegistry,
    JobKillTool,
    JobOutputBuffer,
    JobOutputTool,
)


@pytest.fixture
def registry():
    reg = BackgroundJobRegistry(owner_id="owner")
    yield reg
    for job in reg._jobs.values():
        job.output.close()
    assert not any(job._task is not None and not job._task.done() for job in reg._jobs.values())


def make_job(
    registry: BackgroundJobRegistry,
    job_id: str = "shell",
    *,
    owner: str = "owner",
    returncode: int | None = None,
    start_monitor: bool = False,
) -> BackgroundJob:
    process = SimpleNamespace(returncode=returncode, pid=123456)
    return bash.attach_process_job(
        registry,
        process=process,
        command="test",
        owner_id=owner,
        lifetime="runtime",
        job_id=job_id,
        start_monitor=start_monitor,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("code, status", [(0, "completed"), (7, "failed")])
async def test_wait_wakes_on_silent_exit_and_retains_real_exit_status(registry, code, status):
    job = make_job(registry)
    tool = JobOutputTool(job_registry=registry, process_owner_id="owner")
    poll = await tool.execute(job.job_id)
    assert poll.raw_output["job"]["status"] == "running"
    assert "exitCode" not in poll.raw_output["job"]
    assert "status: running" in poll.content and "exit_code" not in poll.content
    pending = asyncio.create_task(tool.execute(job.job_id, wait=True, timeout_ms=30_000))
    await asyncio.sleep(0)
    assert not pending.done()
    registry.settle(job.job_id, status=status, cause="producer", exit_code=code)
    result = await asyncio.wait_for(pending, 1)
    assert result.success
    assert result.raw_output["job"]["status"] == status
    assert result.raw_output["job"]["exitCode"] == code
    assert f"status: {status}" in result.content and f"exit_code: {code}" in result.content
    again = await asyncio.wait_for(tool.execute(job.job_id, wait=True, timeout_ms=30_000), 1)
    assert again.raw_output["job"]["status"] == status


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX inherited stdout")
@pytest.mark.parametrize("code", [0, 7])
async def test_monitor_bounds_inherited_pipes_and_retains_leader_exit_code(registry, tmp_path, code):
    tool = bash.BashTool(workspace_dir=str(tmp_path), process_owner_id="owner", job_registry=registry)
    reader = JobOutputTool(job_registry=registry, process_owner_id="owner")
    started = await tool.execute(
        f"(sleep .1; printf tail >&2; sleep 30) & exit {code}", run_in_background=True,
    )
    job = registry.get(started.bash_id)
    try:
        result = await asyncio.wait_for(reader.execute(job.job_id, wait=True), 2)
        assert result.raw_output["job"]["exitCode"] == code
        assert result.raw_output["job"]["status"] == ("failed" if code else "completed")
        assert "tail" in result.content and job.is_live
        assert "(no new output)" in (await reader.execute(job.job_id)).content
    finally:
        await tool.cleanup_background_processes()
    assert not job.is_live


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell wait")
async def test_explicit_shell_wait_keeps_the_command_open_past_drain_deadline(tmp_path):
    tool = bash.BashTool(workspace_dir=str(tmp_path))
    result = await tool.execute("(sleep .65; printf done; printf warning >&2; exit 7) & wait $!")
    assert result.exit_code == 7 and not result.success
    assert result.stdout == "done" and result.stderr == "warning"


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX inherited stdout")
async def test_poll_during_drain_does_not_finish_or_duplicate_job(registry, tmp_path):
    queue = InjectionManager()
    registry.bind_run(inject_queue=queue)
    tool = bash.BashTool(workspace_dir=str(tmp_path), process_owner_id="owner", job_registry=registry)
    started = await tool.execute(
        "echo first; (while [ ! -f go ]; do sleep .01; done; echo tail) & exit 7",
        run_in_background=True,
    )
    job = registry.get(started.bash_id)
    try:
        async def drained_leader():
            while job.process.returncode is None or not job.output.size:
                await asyncio.sleep(.005)
        await asyncio.wait_for(drained_leader(), 2)
        assert (await registry.read_output(job.job_id)).output == "first"
        assert job.is_active and queue.empty()
        (tmp_path / "go").touch()
        notice = await asyncio.wait_for(queue.get(), 1)
        assert notice.content.split("Output:\n")[1].strip() == "tail\n</background_job_update>"
        assert job.exit_code == 7
        assert not (await registry.read_output(job.job_id)).output
        registry.mark_notice_committed(job.job_id)
        assert not job.unread_bytes and not (await registry.read_output(job.job_id)).output
    finally:
        (tmp_path / "go").touch()
        await tool.cleanup_background_processes()


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [2047, 2048, 2049])
@pytest.mark.parametrize("delivery", ["commit", "read", "next_turn"])
async def test_completion_boundary_delivers_utf8_output_once(registry, size, delivery):
    queue = InjectionManager()
    registry.bind_run(inject_queue=queue)
    job = registry.register_job(kind="bash", label="unicode")
    payload = "测🧪".encode().rjust(size, b"x")
    job.append_output(payload)
    registry.settle(job.job_id, status="completed", cause="producer")

    if delivery == "commit":
        notice = queue.get_nowait()
        assert (payload.decode() in notice.content) == (size <= 2048)
        registry.mark_notice_committed(job.job_id)
    elif delivery == "next_turn":
        registry.unbind_run()
        registry.bind_run(inject_queue=InjectionManager())

    expected = "" if delivery == "commit" and size <= 2048 else payload.decode()
    assert (await registry.read_output(job.job_id)).output == expected
    assert not (await registry.read_output(job.job_id)).output
    assert not job.unread_bytes and not job.notice_pending
    if delivery == "read":
        assert queue.empty()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_one", [False, True])
async def test_concurrent_waiters_share_one_delivery(registry, cancel_one):
    queue = InjectionManager()
    registry.bind_run(inject_queue=queue)
    job = registry.register_job(kind="bash", label="shared")
    readers = [asyncio.create_task(registry.read_output(job.job_id, wait=True)) for _ in range(2)]
    await asyncio.sleep(0)
    assert job._waiters == 2
    job.append_output(b"before\nafter")
    registry.settle(job.job_id, status="failed", cause="producer", exit_code=7)
    if cancel_one:
        cancelled = readers.pop()
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
    results = await asyncio.wait_for(asyncio.gather(*readers), 2)
    assert [r.output for r in results if r.output] == ["before\nafter"]
    assert all(r.job.exit_code == 7 for r in results)
    assert queue.empty() and not job.unread_bytes and not job._waiters


@pytest.mark.asyncio
async def test_cancel_last_reader_at_settlement_restores_notice(registry):
    queue = InjectionManager()
    registry.bind_run(inject_queue=queue)
    job = registry.register_job(kind="bash", label="cancel")
    reader = asyncio.create_task(registry.read_output(job.job_id, wait=True))
    await asyncio.sleep(0)
    job.append_output(b"last")
    registry.settle(job.job_id, status="completed", cause="producer")
    reader.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reader
    assert queue.qsize() == 1 and "last" in queue.get_nowait().content
    registry.mark_notice_committed(job.job_id)
    assert not (await registry.read_output(job.job_id)).output


@pytest.mark.asyncio
async def test_cancel_spool_read_preserves_reference_once(registry, tmp_path, monkeypatch):
    registry.bind_run(output_dir=tmp_path, inject_queue=InjectionManager())
    job = registry.register_job(kind="bash", label="spool")
    payload = b"record\n" * 50000
    job.append_output(payload)
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()
    consume = JobOutputBuffer.consume

    def pause(buffer, directory=None):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return consume(buffer, directory)

    monkeypatch.setattr(JobOutputBuffer, "consume", pause)
    reader = asyncio.create_task(registry.read_output(job.job_id))
    await asyncio.wait_for(entered.wait(), 3)
    job.append_output(b"tail\n")
    reader.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await reader
    stored, = tmp_path.glob("job-*.txt")
    assert stored.read_bytes() == payload
    result = await registry.read_output(job.job_id)
    assert str(stored) in result.output and result.output.endswith("tail")
    assert not job.unread_bytes and not (await registry.read_output(job.job_id)).output


@pytest.mark.asyncio
async def test_unchanged_result_hook_keeps_full_spool_for_read(registry, tmp_path):
    async def keep(result):
        assert len(result.content) <= 32 * 1024
        return result

    registry.bind_run(output_dir=tmp_path, inject_queue=InjectionManager())
    job = registry.register_job(kind="bash", label="large", process=SimpleNamespace(returncode=0),
                                invocation_context=ToolInvocationContext(background_result_hook=keep))
    payload = b"noise\n" * 40000 + b"middle\n" + b"noise\n" * 40000
    job.append_output(payload)
    await bash.start_process_monitor(registry, job)
    assert "<persisted-output>" in (await registry.read_output(job.job_id)).output
    assert next(tmp_path.glob("job-*.txt")).read_bytes() == payload
    assert not job.unread_bytes


@pytest.mark.asyncio
async def test_completion_includes_buffered_tail_if_shell_exited_before_reader_starts(registry):
    job = make_job(registry, returncode=7)
    job.process.stdout = SimpleNamespace(read=AsyncMock(side_effect=[b"final", b""]))
    job.process.stderr = None
    job.process.wait = AsyncMock(return_value=7)
    monitor = bash.start_process_monitor(registry, job)
    result = await JobOutputTool(job_registry=registry, process_owner_id="owner").execute(
        job.job_id, wait=True, timeout_ms=1_000,
    )
    await asyncio.wait_for(monitor, 1)
    assert result.raw_output["job"]["status"] == "failed"
    assert result.raw_output["job"]["exitCode"] == 7
    assert "final" in result.content and job.take_new_lines() == []


@pytest.mark.asyncio
async def test_wait_ignores_intermediate_output_and_delivers_all_lines_once(registry):
    queue = InjectionManager()
    registry.bind_run(inject_queue=queue)
    job = registry.register_job(kind="bash", label="progress")
    tool = JobOutputTool(job_registry=registry)
    job.append_output(b"frame 1\n")
    pending = asyncio.create_task(tool.execute(job.job_id, wait=True))
    await asyncio.sleep(0)
    job.append_output(b"frame 2\n")
    await asyncio.sleep(0)
    assert not pending.done()
    registry.settle(job.job_id, status="completed", cause="producer", exit_code=0)
    result = await asyncio.wait_for(pending, 1)
    assert result.raw_output["job"]["status"] == "completed"
    assert "frame 1\nframe 2" in result.content and queue.empty()
    assert "(no new output)" in (await tool.execute(job.job_id)).content


@pytest.mark.asyncio
async def test_wait_timeout_cancellation_and_invalid_requests_leave_shell_available(registry):
    job = make_job(registry)
    tool = JobOutputTool(job_registry=registry, process_owner_id="owner")
    result = await tool.execute(job.job_id, wait=True, timeout_ms=10)
    assert result.success and result.raw_output["job"]["status"] == "running"
    job.append_output(b"progress\n")
    result = await tool.execute(job.job_id, wait=True, timeout_ms=10)
    assert result.raw_output["job"]["status"] == "running" and "progress" in result.content
    assert result.raw_output["timed_out"] and not result.raw_output["user_steered"]
    job.append_output(b"retained\n")
    denied = await asyncio.wait_for(
        JobOutputTool(job_registry=registry, process_owner_id="peer").execute(
            job.job_id, wait=True, timeout_ms=30_000,
        ),
        1,
    )
    assert not denied.success and "Job not found" in denied.error
    for options in (
        {"timeout_ms": -1},
        {"timeout_ms": float("nan")},
        {"timeout_ms": 300_001},
        {"timeout_ms": True},
    ):
        assert not (await tool.execute(job.job_id, wait=True, **options)).success
    pending = asyncio.create_task(
        tool.execute(job.job_id, wait=True, timeout_ms=30_000)
    )
    await asyncio.sleep(0)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert job.status == "running" and "retained" in (await tool.execute(job.job_id)).content


def test_unterminated_utf8_line_survives_chunk_boundaries_and_polls():
    buffer = JobOutputBuffer(max_memory_bytes=64)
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


def test_poll_preserves_large_incomplete_tail_and_all_lines(monkeypatch):
    monkeypatch.setattr(bash, "_BACKGROUND_MEMORY_BYTES", 64)
    reg = BackgroundJobRegistry(owner_id="owner")
    job = make_job(reg)
    tail = b"z" * 100_000
    try:
        job.output.append(b"first\r\n\n" + tail)
        old_stream = job.output._stream
        assert job.take_new_lines() == ["first\r", ""]
        assert old_stream.closed
        assert job.output.size == len(tail)
        assert job.output._stream._rolled
        job.output.append(b"\nnext\nlast\n")
        assert job.take_new_lines() == [tail.decode(), "next", "last"]
        assert job.take_new_lines() == []
        assert job.output.size == 0
    finally:
        job.output.close()


@pytest.mark.asyncio
async def test_repeated_reads_release_consumed_output_without_exposing_peer_data(registry):
    job = make_job(registry)
    owner = JobOutputTool(job_registry=registry, process_owner_id="owner")
    peer = JobOutputTool(job_registry=registry, process_owner_id="peer")
    for batch in range(8):
        expected = f"batch-{batch}:" + "x" * (512 * 1024)
        job.append_output((expected + "\n").encode("utf-8"))
        stream = job.output._stream
        assert stream._rolled
        rejected = await peer.execute(job.job_id)
        assert not rejected.success
        result = await owner.execute(job.job_id)
        assert result.success
        assert expected in result.persistence_content
        assert "status: running" in result.persistence_content
        assert len(result.content) <= MAX_JOB_OUTPUT_CHARS + 500
        assert result.raw_output["original_output_chars"] == len(expected)
        assert stream.closed
        assert job.output.size == 0
        assert job.output._stream is None
        assert "(no new output)" in (await owner.execute(job.job_id)).content


@pytest.mark.asyncio
async def test_read_failure_is_reported_once_without_retrying_or_losing_prior_output(registry):
    job = make_job(registry)
    job.output.append(b"partial")
    job.process.stdout = SimpleNamespace(read=AsyncMock(side_effect=OSError("read failed")))
    job.process.stderr = None
    job.process.wait = AsyncMock(return_value=7)
    reader = JobOutputTool(job_registry=registry, process_owner_id="owner")
    pending = asyncio.create_task(reader.execute(job.job_id, wait=True, timeout_ms=30_000))
    await asyncio.sleep(0)
    assert not pending.done()
    monitor = bash.start_process_monitor(registry, job)
    await asyncio.wait_for(monitor, 5)
    result = await asyncio.wait_for(pending, 1)
    assert not result.success
    assert "read failed" in result.error
    assert "partial" in result.content and "exit_code: 7" in result.content
    assert "partial" not in result.error
    assert result.raw_output["job"]["status"] == "failed"
    assert result.raw_output["job"]["exitCode"] == 7
    assert registry.get(job.job_id) is job
    job.process.stdout.read.assert_awaited_once()
    job.process.wait.assert_awaited_once()
    job.process.returncode = 0
    later = await reader.execute(job.job_id)
    assert not later.success
    assert later.raw_output["job"]["exitCode"] == 7 and "partial" not in later.content


@pytest.mark.asyncio
async def test_stop_keeps_slow_attachment_finalization_owned_until_all_writes_finish(registry, monkeypatch):
    from box_agent.run_control import RunControl

    monkeypatch.setattr(bash.BashTool, "_kill_process_tree", AsyncMock())
    monkeypatch.setattr(bash, "_MONITOR_DRAIN_SECONDS", 0.01)
    monkeypatch.setattr(bash, "_PROCESS_CLEANUP_TIMEOUT", 0.05)
    control = RunControl()
    registry.bind_run(run_control=control)
    job = make_job(registry, returncode=0)
    started, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    writes = []

    def record_write():
        loop.call_soon_threadsafe(started.set)
        assert release.wait(8)
        writes.append("version")

    async def on_exit(code):
        assert code == 0
        await asyncio.to_thread(record_write)
        writes.append("grant")

    monitor = bash.start_process_monitor(registry, job, on_exit=on_exit)
    try:
        await asyncio.wait_for(started.wait(), 2)
        await asyncio.wait_for(registry.kill(job.job_id, preserve_output=False), 4)
        registry.unbind_run()
        assert not control.cleanup_confirmed
        assert job.status == "stopping"
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(monitor, return_exceptions=True), 2)
    assert await control.wait_cleanup(2)
    assert control.cleanup_confirmed and job.status == "cancelled"
    assert writes == ["version", "grant"]


@pytest.mark.asyncio
async def test_monitor_reports_write_finalization_separately_from_read_failures(registry):
    job = make_job(registry, returncode=0)
    on_exit = AsyncMock(side_effect=OSError("bookkeeping"))
    await bash.start_process_monitor(registry, job, on_exit=on_exit)
    on_exit.assert_awaited_once_with(0)
    assert job.exit_code == 0 and job.status == "completed"
    assert "bookkeeping" in job.output_error and "read background output" not in job.output_error


@pytest.mark.asyncio
async def test_stdout_eof_exposes_partial_line_while_process_is_still_running(registry):
    job = make_job(registry)
    job.process.stdout = SimpleNamespace(read=AsyncMock(side_effect=[b"last line", b""]))
    job.process.stderr = None
    waiting = asyncio.Event()
    finish = asyncio.Event()

    async def wait():
        waiting.set()
        await finish.wait()
        return 0

    job.process.wait = wait
    monitor = bash.start_process_monitor(registry, job)
    try:
        await asyncio.wait_for(waiting.wait(), 5)
        result = await JobOutputTool(job_registry=registry, process_owner_id="owner").execute(job.job_id)
        assert result.success
        assert "last line" in result.content
        assert job.status == "running"
    finally:
        finish.set()
        await asyncio.wait_for(monitor, 5)


@pytest.mark.asyncio
async def test_spool_write_failure_is_reported_and_does_not_retry(registry, monkeypatch):
    job = make_job(registry)
    job.process.stdout = SimpleNamespace(read=AsyncMock(return_value=b"line\n"))
    job.process.stderr = None
    job.process.wait = AsyncMock(return_value=1)

    def disk_full(*args, **kwargs):
        raise OSError("no space left")

    monkeypatch.setattr(bash.tempfile, "SpooledTemporaryFile", disk_full)
    monitor = bash.start_process_monitor(registry, job)
    await asyncio.wait_for(monitor, 5)
    result = await JobOutputTool(job_registry=registry, process_owner_id="owner").execute(job.job_id)
    assert not result.success
    assert "no space left" in result.error
    job.process.stdout.read.assert_awaited_once()


@pytest.mark.asyncio
async def test_completed_history_expires_only_after_output_is_consumed(monkeypatch):
    bounded_registry = BackgroundJobRegistry(owner_id="owner", max_retained_completed=2)

    def no_group(*args):
        raise ProcessLookupError

    monkeypatch.setattr(bash.os, "killpg", no_group, raising=False)
    for index in range(5):
        job = make_job(bounded_registry, str(index), returncode=0)
        job.append_output(f"result-{index}\n".encode("utf-8"))
        bounded_registry.settle(str(index), status="completed", cause="producer", exit_code=0)
    assert len(bounded_registry.list_jobs("owner")) == 5  # Unread results never expire.
    reader = JobOutputTool(job_registry=bounded_registry, process_owner_id="owner")
    for index in range(5):
        result = await reader.execute(str(index))
        assert result.success
        assert f"result-{index}" in result.content
    assert [j.job_id for j in bounded_registry.list_jobs("owner")] == ["3", "4"]
    expired = await reader.execute("0")
    assert not expired.success
    assert "Job not found" in expired.error
    assert (await reader.execute("4")).success


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process-group liveness")
def test_history_pruning_preserves_live_groups_readers_and_failed_reads(monkeypatch):
    reg = BackgroundJobRegistry(owner_id="owner", max_retained_completed=0)
    monkeypatch.setattr(bash.os, "killpg", lambda *args: None)

    group = make_job(reg, "child-group", returncode=0)
    reg.settle(group.job_id, status="completed", cause="producer", exit_code=0)

    running = make_job(reg, "running")

    failed = make_job(reg, "read-error", returncode=0)
    reg.settle(failed.job_id, status="failed", cause="producer", exit_code=0, output_error="disk full")

    draining = make_job(reg, "draining", returncode=0)
    draining._task = SimpleNamespace(done=lambda: False)
    reg.settle(draining.job_id, status="completed", cause="producer", exit_code=0)

    reg._prune_completed()
    assert set(reg._jobs) == {"child-group", "running", "read-error", "draining"}
    draining._task = None


@pytest.mark.asyncio
async def test_wait_reports_termination_even_if_monitor_observes_exit_before_kill_returns(registry, monkeypatch):
    job = make_job(registry)
    job.process.stdout = None
    job.process.stderr = None
    exited = asyncio.Event()

    async def wait():
        await exited.wait()
        return job.process.returncode

    async def kill(process):
        process.returncode = -15
        exited.set()
        await monitor
        wait_res = await asyncio.wait_for(pending, 1)
        assert wait_res.raw_output["job"]["status"] == "cancelled"

    job.process.wait = wait
    monitor = bash.start_process_monitor(registry, job)
    monkeypatch.setattr(bash.BashTool, "_kill_process_tree", kill)
    pending = asyncio.create_task(
        JobOutputTool(job_registry=registry, process_owner_id="owner").execute(
            job.job_id, wait=True, timeout_ms=30_000,
        )
    )
    result = await JobKillTool(job_registry=registry, process_owner_id="owner").execute(job.job_id)
    assert result.success, result.error
    assert result.raw_output["job"]["status"] == "cancelled"
    assert result.raw_output["job"]["exitCode"] == -15


@pytest.mark.asyncio
async def test_kill_drains_final_partial_output_and_closes_spool(registry, monkeypatch):
    job = make_job(registry)
    killed = asyncio.Event()
    expected = "final:" + "x" * (512 * 1024)

    async def final_read(size):
        await killed.wait()
        job.process.stdout.read.side_effect = None
        job.process.stdout.read.return_value = b""
        return expected.encode()

    async def kill_tree(process):
        process.returncode = -15
        killed.set()

    job.process.stdout = SimpleNamespace(read=AsyncMock(side_effect=final_read))
    job.process.stderr = None
    job.process.wait = AsyncMock(return_value=-15)
    monkeypatch.setattr(bash.BashTool, "_kill_process_tree", kill_tree)
    bash.start_process_monitor(registry, job)
    result = await asyncio.wait_for(
        JobKillTool(job_registry=registry, process_owner_id="owner").execute(job.job_id), 5
    )
    assert result.success
    assert expected in result.persistence_content
    assert len(result.content) <= MAX_JOB_OUTPUT_CHARS + 500
    assert result.raw_output["job"]["exitCode"] == -15
    assert result.raw_output["job"]["status"] == "cancelled"
    assert job.output._stream is None
    assert job._task is None


@pytest.mark.asyncio
@pytest.mark.parametrize("preserve", [True, False], ids=["job_kill", "session_end"])
async def test_slow_stop_keeps_unread_output_only_for_explicit_kill(registry, monkeypatch, preserve):
    from box_agent.run_control import RunControl

    monkeypatch.setattr(bash.BashTool, "_kill_process_tree", AsyncMock())
    monkeypatch.setattr(bash, "_PROCESS_CLEANUP_TIMEOUT", 0.02)
    control = RunControl()
    registry.bind_run(run_control=control)
    job = make_job(registry, returncode=0)
    job.append_output(b"unread diagnostic\nfinal fragment")
    stream = job.output._stream
    entered, release = asyncio.Event(), asyncio.Event()

    async def on_exit(code):
        entered.set()
        await release.wait()

    monitor = bash.start_process_monitor(registry, job, on_exit=on_exit)
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if preserve:
            result = await JobKillTool(job_registry=registry, process_owner_id="owner").execute(job.job_id)
            assert result.raw_output["job"]["status"] == "stopping"
            assert "unread diagnostic" not in result.content
        else:
            await registry.cancel_owner("owner", cause="session_end")
        assert not control.cleanup_confirmed
    finally:
        release.set()
        await asyncio.wait_for(monitor, 2)
        assert await control.wait_cleanup(2)
    assert job.status == "cancelled"
    if preserve:
        reader = JobOutputTool(job_registry=registry, process_owner_id="owner")
        output = await reader.execute(job.job_id)
        assert "unread diagnostic\nfinal fragment" in output.content
        assert output.success and result.success
        assert "unread diagnostic" not in (await reader.execute(job.job_id)).content
    assert stream.closed and not job.unread_bytes


@pytest.mark.asyncio
async def test_stop_timeout_then_pipe_deadline_settles_with_diagnostic(registry, monkeypatch):
    from box_agent.run_control import RunControl

    control = RunControl()
    registry.bind_run(run_control=control)
    job = make_job(registry)
    job.append_output(b"partial")
    started = asyncio.Event()

    async def read(size):
        started.set()
        await asyncio.Event().wait()

    job.process.stdout = SimpleNamespace(read=read)
    monkeypatch.setattr(bash.BashTool, "_kill_process_tree", AsyncMock())
    monkeypatch.setattr(bash, "_PROCESS_CLEANUP_TIMEOUT", 0.01)
    monkeypatch.setattr(bash, "_MONITOR_DRAIN_SECONDS", 0.1)
    bash.start_process_monitor(registry, job)
    await asyncio.wait_for(started.wait(), 2)
    await registry.kill(job.job_id)
    assert await control.wait_cleanup(2)
    assert job.status == "cancelled" and "Timed out draining" in job.output_error
    assert (await registry.read_output(job.job_id)).output == "partial"


@pytest.mark.asyncio
async def test_cleanup_closes_unread_spool_without_materializing_output(registry, monkeypatch):
    job = make_job(registry)
    job.append_output(("x" * (512 * 1024) + "\n").encode("utf-8"))
    stream = job.output._stream
    monkeypatch.setattr(bash.BashTool, "_kill_process_tree", AsyncMock())

    def unexpected_read(*args):
        pytest.fail("cleanup must not materialize unread output")

    monkeypatch.setattr(job, "take_new_lines", unexpected_read)
    assert await registry.cancel_owner("owner", cause="session_end") == [job.job_id]
    assert stream.closed
    assert job.output.size == 0


@pytest.mark.asyncio
async def test_blocked_reader_has_bounded_stop_and_explicit_drain_failure(registry, monkeypatch):
    job = make_job(registry)
    waiting = asyncio.Event()

    async def read(size):
        waiting.set()
        await asyncio.Event().wait()

    job.process.stdout = SimpleNamespace(read=AsyncMock(side_effect=read))
    job.process.stderr = None
    job.process._transport = Mock()
    monkeypatch.setattr(bash.BashTool, "_kill_process_tree", AsyncMock())
    bash.start_process_monitor(registry, job)
    await asyncio.wait_for(waiting.wait(), 5)
    result = await asyncio.wait_for(
        JobKillTool(job_registry=registry, process_owner_id="owner").execute(job.job_id), 5
    )
    assert not result.success
    assert "Timed out draining" in result.error
    assert job._task is None
    job.process._transport.close.assert_called_once()


@pytest.mark.asyncio
async def test_cancelled_drain_still_closes_process_transport(registry, monkeypatch):
    job = make_job(registry)
    waiting = asyncio.Event()
    terminated = asyncio.Event()

    async def read(size):
        waiting.set()
        await asyncio.Event().wait()

    async def kill_tree(process):
        terminated.set()

    job.process.stdout = SimpleNamespace(read=AsyncMock(side_effect=read))
    job.process.stderr = None
    job.process._transport = Mock()
    monkeypatch.setattr(bash.BashTool, "_kill_process_tree", kill_tree)
    bash.start_process_monitor(registry, job)
    await asyncio.wait_for(waiting.wait(), 5)
    stopped = asyncio.create_task(registry.kill(job.job_id, owner_id="owner", preserve_output=False))
    try:
        await asyncio.wait_for(terminated.wait(), 5)
        stopped.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(stopped, 5)
        # Wait for the retained cleanup task to finish closing the transport.
        for _ in range(100):
            if job.process._transport.close.called:
                break
            await asyncio.sleep(0.05)
        job.process._transport.close.assert_called_once()
        assert job._task is None
    finally:
        stopped.cancel()
        await asyncio.gather(stopped, return_exceptions=True)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX subprocess integration")
@pytest.mark.asyncio
@pytest.mark.parametrize("stop_scope", ["kill", "owner", "runtime"])
@pytest.mark.parametrize("fast_exit", [False, True], ids=["normal-exit", "fast-exit"])
async def test_stop_after_spool_failure_closes_paused_pipe_without_gc(
    registry, tmp_path, monkeypatch, stop_scope, fast_exit,
):
    script = tmp_path / "flood.py"
    script.write_text(
        "import sys,time\n"
        "try:\n    sys.stdout.buffer.write(b'x' * (1024 * 1024))\n"
        "    sys.stdout.buffer.flush()\nexcept BrokenPipeError:\n    pass\ntime.sleep(30)\n"
    )
    tool = bash.BashTool(process_owner_id="owner", job_registry=registry)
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
    started = await tool.execute("synthetic flood", run_in_background=True)
    assert started.success
    job = registry.get(started.bash_id)
    assert job is not None
    transport = job.process._transport
    pipe = transport.get_pipe_transport(1)
    pipe_file = pipe.get_extra_info("pipe")

    async def wait_for_pipe_failure():
        while not job.output_error or not pipe_file.closed:
            await asyncio.sleep(.01)

    try:
        await asyncio.wait_for(wait_for_pipe_failure(), 5)
        assert job.is_active and job.process.returncode is None
        if stop_scope == "kill":
            result = await asyncio.wait_for(
                JobKillTool(job_registry=registry, process_owner_id="owner").execute(job.job_id), 5
            )
            assert not result.success
            assert "synthetic disk full" in result.error
            assert result.persistence_content is not None
        elif stop_scope == "owner":
            assert await asyncio.wait_for(registry.cancel_owner("owner", cause="session_end"), 5) == [job.job_id]
        else:
            assert await asyncio.wait_for(registry.cancel_all(cause="shutdown"), 5) == [job.job_id]
        # Keep strong references so GC cannot make an incomplete cleanup pass.
        assert job.process.returncode is not None
        assert pipe.is_closing()
        assert pipe_file.closed
        assert job.output._stream is None
        assert not job.is_live
    finally:
        transport.close()
        await tool._kill_process_tree(job.process)
        await asyncio.sleep(0)
        await tool.cleanup_background_processes()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX subprocess integration")
@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["x" * 65537, "x" * 1048576, "中文🙂" * 100000],
                         ids=["64k-plus-one", "1m", "utf8"])
async def test_live_process_long_line_is_complete_before_exit(registry, tmp_path, monkeypatch, text):
    payload = tmp_path / "payload"
    expected_bytes = payload.write_bytes(text.encode() + b"\n")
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
    tool = bash.BashTool(process_owner_id="owner", job_registry=registry)
    reader = JobOutputTool(job_registry=registry, process_owner_id="owner")

    async def create_process(*args, **kwargs):
        return await asyncio.create_subprocess_exec(
            sys.executable, str(script), stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT, start_new_session=True,
        )

    monkeypatch.setattr(tool, "_create_subprocess", create_process)
    try:
        started = await tool.execute("synthetic producer", run_in_background=True)
        assert started.success
        job = registry.get(started.bash_id)
        assert job is not None
        async def output_ready():
            while job.output.size < expected_bytes:
                await asyncio.sleep(.01)
        await asyncio.wait_for(output_ready(), 5)
        result = await reader.execute(started.bash_id)
        assert result.success
        assert result.raw_output["job"]["status"] == "running"
        assert "exitCode" not in result.raw_output["job"]
        assert job.process.returncode is None
        assert text in result.persistence_content
        assert result.raw_output["original_output_chars"] == len(text)
        assert job.output.size == 0
        monitor = job._task
        assert monitor is not None
        release.touch()
        await asyncio.wait_for(asyncio.shield(monitor), 5)
        final = await reader.execute(started.bash_id)
        assert final.success
        assert "END" in final.content
        assert final.raw_output["job"]["exitCode"] == 0
    finally:
        release.touch()
        await tool.cleanup_background_processes()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell quoting")
async def test_promotion_preserves_split_utf8_character(registry, tmp_path):
    tool = bash.BashTool(workspace_dir=str(tmp_path), process_owner_id="owner", job_registry=registry)
    tool.default_timeout_seconds = .2
    try:
        started = await tool.execute(r"printf 'prefix\344'; while [ ! -f go ]; do sleep .01; done; printf '\270\255tail'")
        assert started.bash_id and "prefix" in started.stdout and "�" not in started.stdout
        (tmp_path / "go").touch()
        output = await registry.read_output(started.bash_id, wait=True, timeout_ms=3000)
        assert output.output == "中tail"
    finally:
        await tool.cleanup_background_processes()
