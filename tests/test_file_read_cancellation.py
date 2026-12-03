"""Slow file reads leave the shared loop free and retain real worker ownership."""

import asyncio
import builtins
import io
import threading
import time
from email.message import EmailMessage
from pathlib import Path

import pytest

from box_agent.run_control import RunControl
from box_agent.tools.base import ToolInvocationRejected, bind_tool_cancellation
from box_agent.tools.file.email_tool import ExtractEmailAttachmentTool, ReadEmailTool
from box_agent.tools.file.jsonl_tool import JsonlQueryTool
from box_agent.tools.file.read_tool import ReadTool


@pytest.mark.parametrize("tool_class", [
    ReadTool, JsonlQueryTool, ReadEmailTool, ExtractEmailAttachmentTool,
])
async def test_slow_read_cancel_leaves_other_turn_responsive_and_retains_worker(
    tmp_path, monkeypatch, tool_class,
):
    email = issubclass(tool_class, (ReadEmailTool, ExtractEmailAttachmentTool))
    source = tmp_path / ("source.eml" if email else "source.jsonl")
    message = EmailMessage()
    message.set_content("synthetic body")
    message.add_attachment(b"synthetic attachment", maintype="application",
                           subtype="octet-stream", filename="fixture.bin")
    source.write_bytes(message.as_bytes() if email else b'{"value": 1}\n' * 20)
    healthy = tmp_path / "healthy.txt"
    healthy.write_text("other turn can read", encoding="utf-8")
    arguments = {"path": str(source)}
    output = tmp_path / "output.bin"
    if tool_class is ExtractEmailAttachmentTool:
        arguments.update(attachment_index=1, output_path=str(output))
    entered, release, closed = threading.Event(), threading.Event(), threading.Event()
    original_open, original_path_open = builtins.open, Path.open

    class SlowStream:
        def __init__(self, stream):
            self.stream = stream

        def __getattr__(self, name):
            return getattr(self.stream, name)

        def __enter__(self):
            self.stream.__enter__()
            return self

        def __exit__(self, *args):
            try:
                return self.stream.__exit__(*args)
            finally:
                closed.set()

        def delay(self):
            if not entered.is_set():
                entered.set()
                release.wait(1)

        def read(self, *args):
            self.delay()
            return self.stream.read(*args)

        def readline(self, *args):
            self.delay()
            return self.stream.readline(*args)

    def wrap(path, mode, stream):
        return SlowStream(stream) if Path(path) == source and "r" in mode else stream

    def open_file(path, mode="r", *args, **kwargs):
        return wrap(path, mode, original_open(path, mode, *args, **kwargs))

    def open_path(path, mode="r", *args, **kwargs):
        return wrap(path, mode, original_path_open(path, mode, *args, **kwargs))

    monkeypatch.setattr(builtins, "open", open_file)
    monkeypatch.setattr(Path, "open", open_path)
    control = RunControl()
    tool = tool_class(workspace_dir=str(tmp_path))
    with bind_tool_cancellation(lambda: control.cancelled, control):
        task = asyncio.create_task(tool.invoke(arguments))
    started = time.monotonic()
    try:
        while not entered.is_set():
            await asyncio.sleep(0.005)
            assert time.monotonic() - started < 0.5
        # A different turn on this exact loop must respond before the disk read
        # is released; a wall-clock timeout alone cannot prove this isolation.
        other = await ReadTool(str(tmp_path)).execute(str(healthy))
        assert other.success and "other turn can read" in other.content
        assert not closed.is_set()
        control.request_cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(task), 0.5)
        assert control.has_pending_cleanup
        assert not control.cleanup_confirmed
        assert not closed.is_set()
        assert not output.exists()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        assert await control.wait_cleanup(2)
        await asyncio.sleep(0)
    assert closed.is_set()
    assert control.cleanup_confirmed
    assert not output.exists()


@pytest.mark.parametrize("scanner", ["text", "jsonl_oversize"])
def test_long_scan_stops_at_next_chunk_when_cancellation_is_requested(monkeypatch, scanner):
    from box_agent.tools.file import jsonl_tool, read_tool

    cancelled = threading.Event()

    class CancellingStream(io.BytesIO):
        def readline(self, *args):
            chunk = super().readline(*args)
            cancelled.set()
            return chunk

    if scanner == "text":
        stream = CancellingStream(b"first\nsecond\nthird\n")
        scan = lambda: read_tool._scan_read_page(stream, 1, 1)
    else:
        monkeypatch.setattr(jsonl_tool, "MAX_JSONL_RECORD_BYTES", 4)
        stream = CancellingStream(b"x" * 100 + b"\n")
        scan = lambda: jsonl_tool._read_bounded_jsonl_line(stream)
    with bind_tool_cancellation(cancelled.is_set):
        with pytest.raises(ToolInvocationRejected, match="cancelled"):
            scan()
    assert stream.tell() < len(stream.getvalue())


async def test_cancelled_file_worker_is_owned_until_its_actual_finally_exits():
    from box_agent.tools.file._read_worker import run_read_worker

    entered, release, exited = threading.Event(), threading.Event(), threading.Event()
    control = RunControl()

    def operation():
        entered.set()
        try:
            release.wait(2)
        finally:
            exited.set()

    with bind_tool_cancellation(lambda: control.cancelled, control):
        task = asyncio.create_task(run_read_worker(operation))
    try:
        while not entered.is_set():
            await asyncio.sleep(0.005)
        # Direct coroutine cancellation also sets the worker's cooperative stop
        # flag and must not turn its pending thread into a completed cleanup.
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert control.has_pending_cleanup and not exited.is_set()
        assert not await control.wait_cleanup(0)
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        assert await control.wait_cleanup(2)
        await asyncio.sleep(0)
    assert exited.is_set() and control.cleanup_confirmed


async def test_unowned_file_worker_settles_before_repeated_cancel_releases_caller():
    from box_agent.tools.file._read_worker import run_read_worker

    entered, release, exited = threading.Event(), threading.Event(), threading.Event()

    def operation():
        entered.set()
        try:
            release.wait(2)
        finally:
            exited.set()

    task = asyncio.create_task(run_read_worker(operation))
    try:
        while not entered.is_set():
            await asyncio.sleep(0.005)
        task.cancel()
        await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.sleep(0.01)
        assert not task.done() and not exited.is_set()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 2)
    assert exited.is_set()


async def test_cancelled_read_error_confirms_physical_cleanup_but_normal_error_propagates():
    from box_agent.tools.file._read_worker import run_read_worker

    control = RunControl()
    entered, release, exited = threading.Event(), threading.Event(), threading.Event()

    def operation():
        entered.set()
        try:
            release.wait(2)
            raise ValueError("synthetic parser failure")
        finally:
            exited.set()

    with bind_tool_cancellation(lambda: control.cancelled, control):
        task = asyncio.create_task(run_read_worker(operation))
    try:
        while not entered.is_set():
            await asyncio.sleep(0.005)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert control.has_pending_cleanup and not exited.is_set()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        assert await control.wait_cleanup(2)
    assert exited.is_set() and control.cleanup_confirmed
    with pytest.raises(ValueError, match="synthetic parser failure"):
        await run_read_worker(operation)


def test_email_mime_parser_checks_cancel_between_input_chunks(monkeypatch):
    from box_agent.tools.file import email_parser

    cancelled = threading.Event()
    fed = []
    original = email_parser.BytesFeedParser.feed

    def feed(parser, data):
        fed.append(len(data))
        original(parser, data)
        cancelled.set()

    monkeypatch.setattr(email_parser.BytesFeedParser, "feed", feed)
    with bind_tool_cancellation(cancelled.is_set):
        with pytest.raises(ToolInvocationRejected, match="cancelled"):
            email_parser.parse_email(b"Subject: fixture\n\n" + b"body\n" * 30_000)
    assert len(fed) == 1


@pytest.mark.parametrize("tool_class", [ReadEmailTool, ExtractEmailAttachmentTool])
async def test_cancel_during_email_decoding_retains_parser_and_prevents_extraction(
    tmp_path, monkeypatch, tool_class,
):
    from box_agent.tools.file import email_parser

    message = EmailMessage()
    message.set_content("fixture body")
    message.add_attachment(b"fixture", maintype="application", subtype="octet-stream", filename="a.bin")
    source = tmp_path / "source.eml"
    source.write_bytes(message.as_bytes())
    output = tmp_path / "output.bin"
    arguments = {"path": str(source)}
    if tool_class is ExtractEmailAttachmentTool:
        arguments.update(attachment_index=1, output_path=str(output))
    entered, release = threading.Event(), threading.Event()
    original = email_parser._decode

    def decode(*args):
        entered.set()
        release.wait(2)
        return original(*args)

    monkeypatch.setattr(email_parser, "_decode", decode)
    control = RunControl()
    with bind_tool_cancellation(lambda: control.cancelled, control):
        task = asyncio.create_task(tool_class(str(tmp_path)).invoke(arguments))
    try:
        while not entered.is_set():
            await asyncio.sleep(0.005)
        control.request_cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(task), 0.5)
        assert control.has_pending_cleanup
        assert not output.exists()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        assert await control.wait_cleanup(2)
        await asyncio.sleep(0)
    assert control.cleanup_confirmed
    assert not output.exists()


async def test_saturated_read_workers_leave_other_session_history_writable(tmp_path):
    import box_agent.session_log as session_log
    from box_agent.tools.file import _read_worker

    pool = getattr(_read_worker, "_file_read_pool", session_log._session_io_pool)
    count = pool._max_workers
    entered = [threading.Event() for _ in range(count)]
    release = threading.Event()
    controls = [RunControl() for _ in range(count)]
    log = session_log.SessionLog.create(tmp_path, session_id="other", cwd=tmp_path)

    async def read(index):
        def operation():
            entered[index].set()
            release.wait(3)

        control = controls[index]
        with bind_tool_cancellation(lambda: control.cancelled, control):
            await _read_worker.run_read_worker(operation)

    tasks = [asyncio.create_task(read(index)) for index in range(count)]
    write = None
    try:
        started = time.monotonic()
        while not all(item.is_set() for item in entered):
            await asyncio.sleep(0.005)
            assert time.monotonic() - started < 2
        write = asyncio.create_task(session_log.run_session_write(log, log.append, "goal/change", {}))
        done, _ = await asyncio.wait((write,), timeout=0.2)
        print({"read_workers": count, "other_session_write_done_before_release": bool(done)})
        assert done, "Read workers must not consume the session history writer pool"
        assert (await write)["type"] == "goal/change"
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        if write is not None:
            await write
        log.close()


async def test_saturated_cancelled_turn_does_not_block_peer_file_reads_or_leak_threads(tmp_path):
    import box_agent.session_log as session_log
    from box_agent.tools.file import _read_worker

    first, peer = RunControl(), RunControl()
    entered = [threading.Event() for _ in range(4)]
    release, queued_entered = threading.Event(), threading.Event()
    threads = []
    healthy = tmp_path / "healthy.txt"
    healthy.write_text("peer read remains available", encoding="utf-8")
    log = session_log.SessionLog.create(tmp_path, session_id="peer-history", cwd=tmp_path)

    def hold(index):
        threads.append(threading.current_thread())
        entered[index].set()
        release.wait(4)

    with bind_tool_cancellation(lambda: first.cancelled, first):
        tasks = [asyncio.create_task(_read_worker.run_read_worker(hold, index)) for index in range(4)]
    queued = other = None
    try:
        started = time.monotonic()
        while not all(event.is_set() for event in entered):
            await asyncio.sleep(0.005)
            assert time.monotonic() - started < 2
        with bind_tool_cancellation(lambda: first.cancelled, first):
            queued = asyncio.create_task(_read_worker.run_read_worker(queued_entered.set))
        await asyncio.sleep(0.01)
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        await asyncio.sleep(0.01)
        queued_cleanup_pending = first.has_pending_cleanup
        first.request_cancel()
        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 0.5)
        assert first.has_pending_cleanup and all(thread.is_alive() for thread in threads)
        with bind_tool_cancellation(lambda: peer.cancelled, peer):
            other = asyncio.create_task(ReadTool(str(tmp_path)).execute(str(healthy)))
        done, _ = await asyncio.wait((other,), timeout=0.2)
        history = await asyncio.wait_for(session_log.run_session_write(log, log.append, "goal/change", {}), 0.5)
        print({"a_blocked_read_slots": 4, "b_real_file_read_before_a_release": bool(done),
               "b_history_written": history["type"] == "goal/change",
               "cancelled_queued_cleanup_pending": queued_cleanup_pending})
        assert done, "A's four blocked readers must not block B's real file read"
        assert (await other).success and "peer read remains available" in other.result().content
        assert not queued_cleanup_pending, "A cancelled, never-started read must not await a pool slot"
        assert not queued_entered.is_set()
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        if queued is not None:
            await asyncio.gather(queued, return_exceptions=True)
        if other is not None:
            await other
        await first.wait_cleanup(2)
        await asyncio.sleep(0)
        log.close()
    assert first.cleanup_confirmed and not queued_entered.is_set()
    started = time.monotonic()
    while any(thread.is_alive() for thread in threads):
        await asyncio.sleep(0.01)
        assert time.monotonic() - started < 2, "Retired per-turn read threads leaked"
