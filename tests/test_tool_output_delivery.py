"""Output presentation failures must not prevent the next Agent model call."""

from __future__ import annotations

import asyncio
import json
import tracemalloc
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from box_agent.agent_run import AgentRunHandle
from box_agent.api import EventEnvelope
from box_agent.events import DoneEvent, ToolCallResult
from box_agent.kernel.tool_result_pipeline import ToolResultPipelineInput, process_tool_result
from box_agent.runtime import run_agent_loop
from box_agent.schema import FunctionCall, Message, StreamEvent, ToolCall
from box_agent.session_trace import SessionTraceWriter, reset_session_trace_writer, set_session_trace_writer
from box_agent.tool_result_storage import (
    MAX_INLINE_OUTPUT_BYTES, MAX_RAW_OUTPUT_BYTES, MAX_TOOL_RESULT_BYTES, ToolResultStorage,
)
from box_agent.tools.base import Tool, ToolResult
from box_agent.tools.file.read_tool import ReadTool
from box_agent.tools.todo_progress import TodoProgress
from box_agent.tools.web_search_runtime import _dedupe_web_search_content
from box_agent.tools.todo_tool import TodoReadTool, TodoStore, TodoWriteTool
from box_agent.tools.output_capture import OUTPUT_REPLY_BYTES, OutputCapture


def _pipeline(tmp_path, result, **kwargs):
    return ToolResultPipelineInput(
        messages=[], tool_call_id="python-1", tool_name="execute_code", arguments={},
        result=result, visible_content=result.content, visible_error=result.error,
        result_storage=ToolResultStorage(tmp_path), session_id="session-1", **kwargs,
    )


@pytest.mark.parametrize("size", [4000, 4001])
def test_python_model_context_uses_shared_character_budget(tmp_path, size):
    from box_agent.tools.jupyter_tool import JupyterSandboxTool

    tool = JupyterSandboxTool(workspace_dir=str(tmp_path))
    text = ("库存汇总\n" + "采购额 " * size)[:size - 4] + "核验完成"
    result = ToolResult(success=True, content="host-only output", model_context=text)
    request = _pipeline(tmp_path, result, tool=tool)
    delivered = process_tool_result(request)
    assert delivered.visible_content == "host-only output"
    if size == 4000:
        assert delivered.model_content == text
        assert not delivered.tool_message.tool_result_budget_exempt
        assert not list(tmp_path.rglob("*.txt"))
    else:
        path, = tmp_path.rglob("*.txt")
        assert path == tmp_path / "session-1/tool-results/python-1.txt"
        assert str(path) in delivered.model_content and len(delivered.model_content) < size
        assert path.read_text(encoding="utf-8") == text


@pytest.mark.parametrize("size", [4000, 4001, 80000])
@pytest.mark.parametrize("success", [True, False])
def test_python_final_context_is_one_recoverable_head_tail_preview(tmp_path, size, success):
    from box_agent.tools.jupyter_tool import JupyterSandboxTool, ExecutionStatus

    tool = JupyterSandboxTool(workspace_dir=str(tmp_path))
    error = None if success else "ValueError: invalid data"
    diagnostic = "" if success else f"\n\nError: {error}"
    warning = "findfont: Font family 'PingFang SC' not found."
    summary = warning + " (×2)\n"
    table = "库" * (size - len(summary) - len(diagnostic) - 4) + "核对完毕"
    expected = summary + table + diagnostic
    capture = OutputCapture(tmp_path / "raw")
    capture.append((warning + "\n") * 2 + table)
    status = ExecutionStatus.COMPLETED if success else ExecutionStatus.FAILED
    result = tool._format_result(tmp_path, status, capture.finish(with_reference=True), [], set(), error, False)
    request = _pipeline(tmp_path / "sessions", result, tool=tool)
    delivery = process_tool_result(request)
    assert result.model_context == delivery.model_content == request.messages[-1].content
    assert result._model_context_stream is None
    if size == 4000:
        assert result.model_context == expected
        assert not (tmp_path / "sessions").exists()
        return
    saved, = (tmp_path / "sessions").rglob("*.txt")
    assert saved.read_bytes() == expected.encode()
    preview = result.model_context.split("Preview (head + tail):\n", 1)[1].removesuffix("\n</persisted-output>")
    head, tail = preview.split(f"\n... [{size - 2000:,} characters omitted] ...\n")
    assert head == expected[:800] and tail == expected[-1200:]
    assert result.model_context.count("Full output saved to:") == 1
    assert result.model_context.count("ValueError: invalid data") == int(not success)


def test_python_preview_uses_whole_lines_and_one_file_even_if_batch_shrinks_it(tmp_path):
    from box_agent.tools.jupyter_tool import JupyterSandboxTool

    rows = "\r\n".join(f"{i:04},库存,100" for i in range(500))
    tool = JupyterSandboxTool(workspace_dir=str(tmp_path))
    request = _pipeline(tmp_path, ToolResult(success=True, content=rows), tool=tool)
    outcome = process_tool_result(request)
    preview = outcome.model_content.split("Preview (head + tail):\n")[1].removesuffix("\n</persisted-output>")
    head, marker, tail = preview.partition("\n... [")
    count, tail = tail.split(" characters omitted] ...\n")
    assert marker and int(count.replace(",", "")) == len(rows) - len(head) - len(tail)
    assert 400 < len(head) <= 800 and 600 < len(tail) <= 1200
    assert rows.startswith(head + "\r\n") and rows.endswith("\r\n" + tail)
    request.result_storage.aggregate_budget = 1500
    budget = request.result_storage.enforce_fresh_budget(request.messages, tools={tool.name: tool})
    assert budget.remaining_chars <= 1500
    path, = tmp_path.rglob("*.txt")
    assert str(path) in request.messages[-1].content
    assert path.read_bytes() == rows.encode()


def test_python_output_under_limit_is_not_a_log_preview_in_batch_checks(tmp_path, monkeypatch):
    from box_agent.tools.jupyter_tool import JupyterSandboxTool

    monkeypatch.setattr("box_agent.tools.engine.results.batch_checks_enabled", lambda: True)
    tool = JupyterSandboxTool(workspace_dir=str(tmp_path))
    rows = "\n".join(f"{i},华北,企业" for i in range(410))
    assert 3200 < len(rows) <= 4000
    outcome = process_tool_result(_pipeline(tmp_path, ToolResult(success=True, content=rows), tool=tool))
    assert outcome.model_content == rows
    assert not list(tmp_path.rglob("*.txt"))


def test_python_storage_failure_does_not_report_a_saved_clean_result(tmp_path):
    from box_agent.tools.jupyter_tool import JupyterSandboxTool

    tool = JupyterSandboxTool(workspace_dir=str(tmp_path))
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("unavailable")
    text = "HEAD\n" + "库存,10,90\n" * 1000 + "TAIL"
    result = ToolResult(success=True, content="host only", model_context=text)
    request = _pipeline(blocker, result, tool=tool)
    outcome = process_tool_result(request)
    assert outcome.events[0].success
    assert "storage failed" in outcome.model_content and "Full output saved to:" not in outcome.model_content
    assert len(outcome.model_content) < 4000 and "HEAD" in outcome.model_content and "TAIL" in outcome.model_content
    assert process_tool_result(_pipeline(blocker, ToolResult(success=True, content="ok"), tool=tool)).model_content == "ok"


@pytest.mark.parametrize("size", [4000, 4001])
def test_python_traceback_shares_the_output_budget_and_keeps_the_caller(tmp_path, size):
    from box_agent.tools.jupyter_output import append_exception
    from box_agent.tools.jupyter_tool import ExecutionStatus, JupyterSandboxTool

    tool = JupyterSandboxTool(workspace_dir=str(tmp_path))
    capture = OutputCapture(tmp_path / "captures", "error")
    code = "df['utc'] = pd.to_datetime(df['ts'], utc=True)"
    failure = "ValueError: invalid timestamp"
    frames = [
        "ValueError                                Traceback (most recent call last)",
        "Cell In[4], line 1", f"----> 1 {code}",
        "File /runtime/lib/python3.12/site-packages/pandas/core/tools/datetimes.py:435, in convert()",
        "--> 435 convert(values)", failure,
    ]
    append_exception(capture, {"ename": "ValueError", "evalue": "invalid timestamp", "traceback": frames}, code)
    error = capture.finish().strip()
    assert "convert(values)" in error and error.count(failure) == 1
    diagnostic = f"\n\nError: {failure}\nLine 1: {code}"
    stdout = "rows processed\n".ljust(size - len(diagnostic), "1")
    expected = stdout + diagnostic
    assert len(expected) == size and not list(tmp_path.rglob("*.txt"))
    result = tool._format_result(tmp_path, ExecutionStatus.FAILED, stdout, [], set(), error, False)
    assert result.error == error and result.model_context == expected
    outcome = process_tool_result(_pipeline(tmp_path, result, tool=tool))
    assert not outcome.events[0].success
    assert "rows processed" in outcome.model_content and code in outcome.model_content
    assert failure in outcome.model_content and "traceback-" not in outcome.model_content
    if size == 4000:
        assert outcome.model_content == expected
        assert not list(tmp_path.rglob("*.txt"))
    else:
        path, = tmp_path.rglob("*.txt")
        assert str(path) in outcome.model_content
        assert path.read_text() == expected


@pytest.mark.parametrize("mode", ["normal", "hook", "storage-failure"])
def test_spilled_python_diagnostic_respects_shared_delivery(tmp_path, mode):
    from box_agent.tools.jupyter_tool import JupyterSandboxTool, ExecutionStatus

    tool = JupyterSandboxTool(workspace_dir=str(tmp_path))
    capture = OutputCapture(tmp_path / "captures", "errors")
    detail = "ValueError: invalid rows\n" + "库存,10,90\n" * 6000 + "end of diagnostic"
    capture.append(detail)
    error = capture.finish(with_reference=True, preview_chars=1000)
    result = tool._format_result(tmp_path, ExecutionStatus.FAILED, "partial results", [], set(), error, False)
    root = tmp_path / "sessions"
    request = _pipeline(root, result, tool=tool)
    if mode == "hook":
        request = replace(request, visible_content="redacted", hook_text_modified=True)
    if mode == "storage-failure":
        root.write_text("not a directory")
    outcome = process_tool_result(request)
    assert not outcome.events[0].success
    if mode == "hook":
        assert outcome.model_content == "redacted\n\nTool reported failure."
        assert not root.exists()
    elif mode == "storage-failure":
        assert "Clean output storage failed" in outcome.model_content
        assert str(error.complete_path) in outcome.model_content
        assert error.complete_path.read_text() == detail
    else:
        path, = root.rglob("*.txt")
        assert path.read_text() == f"partial results\n\nError: {detail}"
        assert str(path) in outcome.model_content and outcome.model_content.count("Full output saved to:") == 1


@pytest.mark.parametrize("success", [False, True])
def test_oversized_results_are_bounded_for_model_event_and_trace(tmp_path, success):
    text = "HEAD\n" + "\\x00中文\n" * 500_000 + "TAIL\n"
    result = ToolResult(success=success, content=text, error=None if success else text)
    writer = SessionTraceWriter(session_id="s", acp_session_id="a", trace_dir=tmp_path / "traces", enabled=True)
    token = set_session_trace_writer(writer, turn_id="t")
    try:
        outcome = process_tool_result(_pipeline(tmp_path / "results", result))
    finally:
        reset_session_trace_writer(token)
    event = outcome.events[0]
    assert event.success is success
    assert len(event.content.encode("utf-8")) < OUTPUT_REPLY_BYTES
    assert len(outcome.model_content.encode("utf-8")) < OUTPUT_REPLY_BYTES
    assert "Full output saved to:" in outcome.model_content
    assert "HEAD" in outcome.model_content and "TAIL" in outcome.model_content
    encoded = json.dumps(EventEnvelope("r", "r:1", 1, event).to_dict(), ensure_ascii=False).encode("utf-8")
    assert len(encoded) < 4 * 1024 * 1024
    assert writer.file_path.stat().st_size < 1024 * 1024
    files = list((tmp_path / "results").rglob("*.txt"))
    assert files
    saved = [path.read_text(encoding="utf-8") for path in files]
    assert text in saved or f"Error: {text}" in saved


def test_existing_output_receipt_is_shared_without_duplicate_files(tmp_path):
    capture = OutputCapture(tmp_path / "outputs")
    capture.append("HEAD\n" + "x" * 200_000 + "\nTAIL")
    receipt = capture.finish()
    result = ToolResult(success=True, content=receipt, model_context=receipt)
    outcome = process_tool_result(_pipeline(tmp_path / "results", result))
    assert outcome.model_content == receipt
    assert outcome.events[0].content == receipt
    assert len(list(tmp_path.rglob("*.txt"))) == 1


def test_final_fallback_persists_identical_content_and_model_context_only_once(tmp_path):
    text = "x" * (MAX_INLINE_OUTPUT_BYTES + 1)
    result = ToolResult(success=True, content=text, model_context=text)
    outcome = process_tool_result(_pipeline(tmp_path, result))
    assert outcome.model_content == outcome.events[0].content
    assert len(list(tmp_path.rglob("*.txt"))) == 1


@pytest.mark.parametrize("raw,complete", [
    ({"stdout": "x" * 5_000_000}, True), ({"x": float("nan")}, False),
    ({"x": object()}, False), ({"x": "\ud800"}, True),
])
def test_oversized_or_invalid_metadata_does_not_break_event_serialization(tmp_path, raw, complete):
    outcome = process_tool_result(_pipeline(tmp_path, ToolResult(success=True, content="done", raw_output=raw)))
    event = outcome.events[0]
    reference = event.raw_output["_persisted_output"]
    assert reference["file_complete"] is complete
    assert reference["output_truncated"] is True
    if complete:
        assert json.loads(Path(reference["path"]).read_text(encoding="utf-8")) == raw
        assert reference["path"] in outcome.model_content
    else:
        assert Path(reference["partial_path"]).is_file()  # says where the unfinished copy is
        assert "cannot be recovered" in event.content
        assert "cannot be recovered" in outcome.model_content
    json.dumps(EventEnvelope("r", "r:1", 1, event).to_dict(), allow_nan=False, ensure_ascii=False).encode("utf-8")


def test_malformed_unicode_in_custom_kernel_output_remains_deliverable(tmp_path):
    result = ToolResult(success=True, content="before\ud800after")
    outcome = process_tool_result(_pipeline(tmp_path, result))
    assert "before" in outcome.model_content and "after" in outcome.model_content
    json.dumps(EventEnvelope("r", "r:1", 1, outcome.events[0]).to_dict(), ensure_ascii=False).encode("utf-8")


def test_normal_execute_code_metadata_and_small_output_are_unchanged(tmp_path):
    raw = {"status": "complete", "size": 123}
    outcome = process_tool_result(_pipeline(tmp_path, ToolResult(success=True, content="hello", raw_output=raw)))
    assert outcome.events[0].raw_output == raw
    assert outcome.model_content == outcome.events[0].content == "hello"
    assert not list(tmp_path.rglob("*.txt"))


@pytest.mark.parametrize("tool_name", ["execute_code", "bash", "mcp_query", "task"])
def test_failed_output_history_preparation_is_nonfatal_for_all_tools(tmp_path, monkeypatch, tool_name):
    def fail(*args, **kwargs):
        raise OSError("output storage failed")

    monkeypatch.setattr(ToolResultStorage, "process_message", fail)
    request = replace(_pipeline(tmp_path, ToolResult(success=True, content="hello")), tool_name=tool_name)
    outcome = process_tool_result(request)
    assert outcome.events[0].success
    assert "bounded output retained" in outcome.model_content
    assert "hello" in outcome.model_content


def test_durable_commit_failure_keeps_its_existing_semantics(tmp_path):
    def fail_commit(message, event, step):
        raise RuntimeError("durable commit failed")

    with pytest.raises(RuntimeError, match="durable commit failed"):
        process_tool_result(_pipeline(tmp_path, ToolResult(success=True, content="done"), commit_result=fail_commit))


def test_cancellation_is_not_converted_to_an_output_notice(tmp_path, monkeypatch):
    def cancel(*args, **kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(ToolResultStorage, "process_message", cancel)
    with pytest.raises(asyncio.CancelledError):
        process_tool_result(_pipeline(tmp_path, ToolResult(success=True, content="done")))


def test_raw_json_is_complete_and_small_status_fields_keep_their_types(tmp_path):
    raw = {
        "type": "query_result", "exit_code": 0, "path": "report.json",
        "rows": [{"name": "中文\n\"\\", "payload": "x" * 1024}] * 500,
        "nested": {"tail": [1, None, True]}, "_persisted_output": "original field",
    }
    result = ToolResult(success=True, content="500 records", raw_output=raw)
    request = replace(_pipeline(tmp_path, result), tool_name="mcp_query")
    outcome = process_tool_result(request)
    event = outcome.events[0]
    reference = event.raw_output["_persisted_output"]
    assert json.loads(Path(reference["path"]).read_text(encoding="utf-8")) == raw
    assert event.raw_output["type"] == "query_result"
    assert event.raw_output["exit_code"] == 0
    assert event.raw_output["path"] == "report.json"
    assert event.raw_output["nested"] == raw["nested"]
    assert "rows" not in event.raw_output  # Unknown arrays are not recursively rewritten.
    assert reference["path"] in outcome.model_content
    request.result_storage.enforce_fresh_budget(request.messages, tools={})
    assert reference["path"] in request.messages[-1].content
    assert result.raw_output == raw  # Internal tool data is never mutated.


async def test_parallel_todos_reach_model_and_event_with_both_active_ids(tmp_path):
    tool = TodoWriteTool(TodoStore())
    await tool.execute(action="create", todos=[
        {"task": "Prepare", "status": "in_progress"},
        {"task": "Generate", "status": "pending"},
        {"task": "Verify", "status": "pending"},
    ])
    result = await tool.execute(action="update", todos=[
        {"id": "2", "status": "completed"}, {"id": "3", "status": "in_progress"},
    ])
    request = replace(_pipeline(tmp_path, result), tool_name=tool.name, tool=tool)
    outcome = process_tool_result(request)
    event = outcome.events[0]
    assert event.success and event.raw_output["summary"]["in_progress"] == 2
    assert outcome.model_content == result.model_context
    rows = [json.loads(line) for line in outcome.model_content.splitlines()[1:]]
    assert [row["id"] for row in rows if row["status"] == "in_progress"] == ["1", "3"]


@pytest.mark.parametrize("read_back", [False, True])
async def test_todo_owns_its_large_snapshot_preview_and_keeps_active_work(tmp_path, read_back):
    store = TodoStore()
    tool = TodoWriteTool(store)
    result = await tool.execute(action="create", todos=[
        {"task": f"{index} " + "中文" * 2000, "status": "in_progress" if index >= 48 else "pending"}
        for index in range(50)
    ])
    if read_back:
        tool = TodoReadTool(store)
        result = await tool.execute()
    raw = result.raw_output
    request = replace(_pipeline(tmp_path, result), tool_name=tool.name, tool=tool)
    outcome = process_tool_result(request)
    projected = outcome.events[0].raw_output
    assert projected["summary"] == raw["summary"]
    assert isinstance(projected["items"], list) and 0 < len(projected["items"]) <= 64
    assert projected["summary"]["in_progress"] == 2
    assert [row["id"] for row in projected["items"][:2]] == [row["id"] for row in raw["items"][-2:]]
    assert all(row["status"] == "in_progress" and len(row["task"]) <= 500 for row in projected["items"][:2])
    assert projected["omitted_items"] == 50 - len(projected["items"])
    assert len(json.dumps(projected, ensure_ascii=False).encode()) <= MAX_RAW_OUTPUT_BYTES
    assert json.loads(Path(projected["_persisted_output"]["path"]).read_text(encoding="utf-8")) == raw
    assert "raw_output_preview" not in result.model_dump()


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["BACKGROUND_JOB_STARTED", "BACKGROUND_JOB_PROMOTED"])
async def test_progress_ignores_background_handoff_and_empty_polls(tmp_path, code):
    from box_agent.tools.jobs import BackgroundJobRegistry, JobOutputTool

    jobs = BackgroundJobRegistry()
    job = jobs.register_job(kind="bash", label="read")
    reader = JobOutputTool(job_registry=jobs)
    progress = TodoProgress(open_items=(("1", "in_progress"), ("2", "pending")))

    def observe(name, result):
        event = process_tool_result(replace(_pipeline(tmp_path, result), tool_name=name)).events[0]
        assert event.success
        assert "empty_job_poll" not in json.dumps(EventEnvelope("r", "r:1", 1, event).to_dict())
        progress.observe(event)

    observe("bash", ToolResult(success=True, raw_output={"code": code, "job_id": job.job_id}))
    observe("job_output", await reader.execute(job_id=job.job_id))
    assert progress.operations == 0 and progress.reminder() is None

    # Real output can match the placeholder shown for an empty poll.
    job.append_output(b"(no new output)\n")
    observe("job_output", await reader.execute(job_id=job.job_id))
    observe("job_output", await reader.execute(job_id=job.job_id))
    assert progress.operations == 1 and progress.reminder() is None
    observe("echo", ToolResult(success=True, content="done"))
    assert progress.operations == 2 and progress.reminder()


@pytest.mark.asyncio
@pytest.mark.parametrize("delivery, status, expected", [
    ("wait", "completed", 1),
    ("pending_notice", "completed", 1),
    ("committed_notice", "completed", 0),
    ("wait", "failed", 0),
    ("wait", "cancelled", 0),
])
async def test_progress_counts_silent_job_success_once(tmp_path, delivery, status, expected):
    from box_agent.injections import InjectionManager
    from box_agent.tools.jobs import BackgroundJobRegistry, JobOutputTool

    jobs, queue = BackgroundJobRegistry(), InjectionManager()
    jobs.bind_run(inject_queue=queue)
    job = jobs.register_job(kind="bash", label="check")
    reader = JobOutputTool(job_registry=jobs)
    progress = TodoProgress(open_items=(("1", "in_progress"),), operations=1)

    def finish():
        jobs.settle(job.job_id, status=status, cause="producer", exit_code=0 if status == "completed" else 1)

    if delivery == "wait":
        asyncio.get_running_loop().call_soon(finish)
    else:
        finish()
        assert not queue.empty()
        if delivery == "committed_notice":
            queue.get_nowait()
            jobs.mark_notice_committed(job.job_id)

    for _ in range(2):
        result = await reader.execute(job_id=job.job_id, wait=True)
        event = process_tool_result(replace(_pipeline(tmp_path, result), tool_name=reader.name)).events[0]
        assert event.success and event.raw_output["job"]["status"] == status
        assert queue.empty()
        progress.observe(event)
        assert progress.operations == 1 + expected
        assert bool(progress.reminder()) == bool(expected)


@pytest.mark.asyncio
@pytest.mark.parametrize("order, status, expected", [
    ("kill-read", "completed", 1),
    ("read-kill", "completed", 1),
    ("kill-kill", "completed", 1),
    ("kill-read", "failed", 0),
    ("kill-kill", "cancelled", 0),
    ("kill-kill", "running", 1),
])
async def test_progress_counts_silent_completion_once_across_job_controls(tmp_path, order, status, expected):
    from box_agent.injections import InjectionManager
    from box_agent.tools.jobs import BackgroundJobRegistry, JobKillTool, JobOutputTool

    jobs, queue = BackgroundJobRegistry(), InjectionManager()
    jobs.bind_run(inject_queue=queue)
    job = jobs.register_job(kind="bash", label="check")
    if status != "running":
        jobs.settle(job.job_id, status=status, cause="producer", exit_code=0 if status == "completed" else 1)
    progress = TodoProgress(open_items=(("1", "in_progress"),))
    tools = {"kill": JobKillTool(job_registry=jobs), "read": JobOutputTool(job_registry=jobs)}
    for action in order.split("-"):
        tool = tools[action]
        result = await tool.execute(job_id=job.job_id)
        event = process_tool_result(replace(_pipeline(tmp_path, result), tool_name=tool.name)).events[0]
        assert event.success and event.raw_output["job"]["status"] == ("cancelled" if status == "running" else status)
        assert queue.empty()
        progress.observe(event)
        assert progress.operations == expected and progress.reminder() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("leader_exited", [False, True])
async def test_progress_counts_one_stop_per_bash_cleanup(tmp_path, monkeypatch, leader_exited):
    from box_agent.injections import InjectionManager
    from box_agent.run_control import RunControl
    from box_agent.tools import bash_tool
    from box_agent.tools.jobs import BackgroundJobRegistry, JobKillTool

    jobs, queue, control = BackgroundJobRegistry(), InjectionManager(), RunControl()
    jobs.bind_run(inject_queue=queue, run_control=control)
    process = SimpleNamespace(returncode=0 if leader_exited else None)
    release = asyncio.Event()
    starts = []

    async def cleanup(proc):
        starts.append(proc)
        await release.wait()
        proc.returncode = 0

    monkeypatch.setattr(bash_tool.BashTool, "_kill_process_tree", cleanup)
    monkeypatch.setattr(bash_tool, "_PROCESS_CLEANUP_TIMEOUT", 0.02)
    monkeypatch.setattr(bash_tool, "is_process_group_alive", lambda *_: not release.is_set())
    job = bash_tool.attach_process_job(jobs, process=process, command="check", start_monitor=False)
    if leader_exited:
        jobs.settle(job.job_id, status="completed", cause="producer", exit_code=0)
        queue.get_nowait()
        jobs.mark_notice_committed(job.job_id)
        assert not job.is_active and job.is_live
    tool = JobKillTool(job_registry=jobs)
    progress = TodoProgress(open_items=(("1", "in_progress"),))
    try:
        for _ in range(2):
            result = await tool.execute(job_id=job.job_id)
            assert result.success and result.raw_output["was_active"] == (not leader_exited)
            progress.observe(process_tool_result(replace(_pipeline(tmp_path, result), tool_name=tool.name)).events[0])
            assert starts == [process] and control.has_pending_cleanup
            assert progress.operations == 1 and progress.reminder() is None
        if not leader_exited:
            job.append_output(b"last line\n")
    finally:
        release.set()
        assert await control.wait_cleanup(2)
    assert not job.is_live
    for _ in range(2):
        result = await tool.execute(job_id=job.job_id)
        progress.observe(process_tool_result(replace(_pipeline(tmp_path, result), tool_name=tool.name)).events[0])
        assert progress.operations == (1 if leader_exited else 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("size, expected", [(4, 0), (4096, 1)])
@pytest.mark.parametrize("kill_first", [False, True])
async def test_progress_counts_only_unread_output_after_job_notice(tmp_path, size, expected, kill_first):
    from box_agent.injections import InjectionManager
    from box_agent.tools.jobs import BackgroundJobRegistry, JobKillTool, JobOutputTool

    jobs, queue = BackgroundJobRegistry(), InjectionManager()
    jobs.bind_run(inject_queue=queue)
    job = jobs.register_job(kind="execute_code", label="check")
    final = ToolResult(success=True, content="x" * size)
    jobs.settle(job.job_id, status="completed", cause="producer", final_result=final)
    queue.get_nowait()
    jobs.mark_notice_committed(job.job_id)
    reader = JobOutputTool(job_registry=jobs)
    progress = TodoProgress(open_items=(("1", "in_progress"),))
    for tool in (JobKillTool(job_registry=jobs) if kill_first else reader, reader):
        result = await tool.execute(job_id=job.job_id)
        assert final.content in result.content
        progress.observe(process_tool_result(replace(_pipeline(tmp_path, result), tool_name=tool.name)).events[0])
        assert progress.operations == expected


@pytest.mark.asyncio
async def test_progress_ignores_unchanged_commits_but_counts_publish_and_changes(tmp_path):
    from box_agent.tools.publish_artifact_tool import PublishArtifactTool

    tool = PublishArtifactTool(tmp_path)
    progress = TodoProgress(open_items=(("1", "in_progress"), ("2", "pending")))
    target = tmp_path / "report.txt"
    target.write_bytes(b"original")

    async def publish(**args):
        result = await tool.invoke(args)
        request = replace(_pipeline(tmp_path, result), tool_name=tool.name, tool=tool, arguments=args)
        event = process_tool_result(request).events[0]
        assert event.success, event.error
        assert "artifact_commit" not in json.dumps(EventEnvelope("r", "r:1", 1, event).to_dict())
        progress.observe(event)
        return event.raw_output

    async def commit(data):
        staging = await publish(action="begin", path=target.name)
        Path(staging["staging_path"]).write_bytes(data)
        return await publish(action="commit", write_id=staging["write_id"])

    for _ in range(2):
        receipt = await commit(b"original")
        assert receipt["type"] == "artifact" and "file_changes" not in receipt
    assert progress.operations == 0 and progress.reminder() is None
    await publish(path=target.name)
    assert progress.operations == 1 and progress.reminder() is None
    changed = await commit(b"updated")
    assert changed["file_changes_version"] == 2 and target.read_bytes() == b"updated"
    assert progress.operations == 2 and progress.wrote_file and progress.reminder()


@pytest.mark.asyncio
async def test_progress_observes_changes_beyond_the_todo_preview(tmp_path):
    store = TodoStore()
    writer = TodoWriteTool(store)
    reader = TodoReadTool(store)
    progress = TodoProgress()

    async def observe(tool, **args):
        result = await tool.execute(**args)
        event = process_tool_result(replace(_pipeline(tmp_path, result), tool_name=tool.name, tool=tool)).events[0]
        assert event.success and event.raw_output["omitted_items"] > 0
        assert all(item["id"] != "70" for item in event.raw_output["items"])
        assert "todo_open_items" not in json.dumps(EventEnvelope("r", "r:1", 1, event).to_dict())
        progress.observe(event)

    await observe(writer, action="create", todos=[
        {"task": f"{i} " + "x" * 1000, "status": "pending" if i else "in_progress"} for i in range(70)
    ])
    for key in ("a", "b"):
        progress.observe(ToolCallResult(key, "echo", True, "ok"))
    await observe(reader, todo_id="1")
    assert progress.reminder()
    await observe(writer, action="update", todos=[{"id": "70", "status": "completed"}])
    assert store.get("70")["status"] == "completed"
    assert progress.reminder() is None


def test_invalid_tool_preview_falls_back_without_mutating_unknown_fields(tmp_path):
    raw = {"status": "done", "rows": ["x" * 100_000]}
    result = ToolResult(success=True, content="done", raw_output=raw,
                        raw_output_preview={"rows": {"changed_type": "x" * 100_000}})
    outcome = process_tool_result(_pipeline(tmp_path, result))
    projected = outcome.events[0].raw_output
    assert projected["status"] == "done"
    assert "rows" not in projected
    assert json.loads(Path(projected["_persisted_output"]["path"]).read_text(encoding="utf-8")) == raw


def test_many_small_structured_fields_obey_an_aggregate_budget(tmp_path):
    raw = {f"item_{n}": "x" * 3000 for n in range(100)}
    outcome = process_tool_result(_pipeline(tmp_path, ToolResult(success=True, content="done", raw_output=raw)))
    projected = outcome.events[0].raw_output
    assert len(json.dumps(projected, ensure_ascii=False).encode("utf-8")) < MAX_RAW_OUTPUT_BYTES
    path = projected["_persisted_output"]["path"]
    assert json.loads(Path(path).read_text(encoding="utf-8")) == raw


def test_small_status_fields_after_large_containers_are_preserved(tmp_path):
    raw = {f"rows_{index}": ["x" * 2000] for index in range(100)}
    raw["status"] = "ready"
    raw["path"] = "report.json"
    outcome = process_tool_result(_pipeline(tmp_path, ToolResult(success=True, content="done", raw_output=raw)))
    projected = outcome.events[0].raw_output
    assert projected["status"] == "ready"
    assert projected["path"] == "report.json"
    assert len(json.dumps(projected).encode()) <= MAX_RAW_OUTPUT_BYTES


def test_search_batch_with_raw_paths_stays_within_first_send_budget(tmp_path):
    storage = ToolResultStorage(tmp_path)
    storage.set_context_token_limit(128_000)
    messages = []
    for index in range(5):
        data = {"results": [{"Url": f"https://example.com/{index}", "Snippet": [{"Text": "x" * 23_000}]}]}
        result = ToolResult(success=True, content=json.dumps(data), raw_output={"body": "y" * 70_000})
        outcome = process_tool_result(replace(
            _pipeline(tmp_path, result), tool_name="web_search", tool_call_id=f"search-{index}",
            messages=messages, result_storage=storage,
        ))
        assert outcome.events[0].raw_output["_persisted_output"]["path"] in messages[-1].content
        assert not messages[-1].tool_result_budget_exempt

    originals = [message.content for message in messages]
    budget = storage.enforce_fresh_budget(messages, tools={}, session_id="session-1")

    assert budget.original_chars == sum(map(len, originals)) > 64_000
    assert budget.remaining_chars == sum(len(m.content) for m in messages) <= 64_000
    for index, edit in budget.edits.items():
        assert Path(edit["persistedPath"]).read_text(encoding="utf-8") == originals[index]


@pytest.mark.parametrize("with_raw", [False, True])
def test_search_summary_keeps_post_citation_eligibility_with_or_without_raw_path(tmp_path, with_raw):
    data = {"results": [{"url": "https://example.com/", "title": "Source"}]}
    content = _dedupe_web_search_content(json.dumps(data), set(), {})[0]
    result = ToolResult(success=True, content=content, model_context="Search summary",
                        raw_output={"body": "y" * 70_000} if with_raw else None)
    outcome = process_tool_result(replace(_pipeline(tmp_path, result), tool_name="web_search"))
    message = outcome.tool_message
    assert message.content.startswith("Search summary") and "ref_web_" in message.content
    assert ("Full JSON saved to:" in message.content) == with_raw
    # main checks model_context equality after citation binding.
    assert not message.tool_result_budget_exempt


@pytest.mark.parametrize("tool_name", ["execute_code", "web_search"])
def test_legacy_delivery_commits_and_protects_rewritten_model_text(tmp_path, tool_name):
    class LegacyStore(ToolResultStorage):
        def prepare_delivery(self, **kwargs):
            if tool_name == "web_search":
                assert "full_result_path" in json.loads(kwargs["model_content"])
            return SimpleNamespace(
                content=kwargs["content"], error=kwargs["error"], raw_output=kwargs["raw_output"],
                model_content="Legacy projection",
            )

    text = "ordinary result"
    if tool_name == "web_search":
        text = json.dumps({"results": [{"Url": "https://example.org", "Snippet": "Fact. " * 1000}]})
    result = ToolResult(success=True, content=text, raw_output={"status": "ok"})
    store = LegacyStore(tmp_path, default_result_limit=1000, aggregate_budget=5)
    pipeline = replace(_pipeline(tmp_path, result), result_storage=store, tool_name=tool_name)
    outcome = process_tool_result(pipeline)

    message, = pipeline.messages
    assert message.content == outcome.model_content == "Legacy projection"
    assert message.tool_result_budget_exempt
    assert outcome.events[0].success and outcome.events[0].raw_output == result.raw_output
    budget = store.enforce_fresh_budget(pipeline.messages, tools={}, session_id=pipeline.session_id)
    assert budget.original_chars == budget.remaining_chars == len(message.content)
    assert not budget.edits


def test_raw_path_does_not_reopen_text_bounded_during_delivery(tmp_path):
    text = "x" * (MAX_INLINE_OUTPUT_BYTES + 1)
    result = ToolResult(success=True, content=text, raw_output={"body": "y" * 70_000})
    storage = ToolResultStorage(tmp_path, default_result_limit=len(text))
    outcome = process_tool_result(replace(_pipeline(tmp_path, result), result_storage=storage))

    assert len(outcome.model_content) < len(text)
    assert outcome.events[0].raw_output["_persisted_output"]["path"] in outcome.model_content
    assert outcome.tool_message.tool_result_budget_exempt


@pytest.mark.parametrize("tool_name", ["execute_code", "mcp_query"])
def test_raw_path_counts_explicit_model_context_on_replay(tmp_path, tool_name):
    result = ToolResult(success=True, content="visible", model_context="s" * 4_000, raw_output={"body": "y" * 70_000})
    outcome = process_tool_result(replace(_pipeline(tmp_path, result), tool_name=tool_name))
    protected = Message.model_validate_json(outcome.tool_message.model_dump_json())
    assert protected.content.startswith(result.model_context)
    assert outcome.events[0].raw_output["_persisted_output"]["path"] in protected.content
    messages = [protected, Message(role="tool", tool_call_id="other", name="bash", content="x" * 3_000)]

    budget = ToolResultStorage(tmp_path, aggregate_budget=5_000).enforce_fresh_budget(messages, tools={})

    assert budget.original_chars == len(protected.content) + 3_000
    assert budget.remaining_chars == sum(len(m.content) for m in messages) <= 5_000
    if tool_name == "execute_code":
        assert 0 in budget.edits
        stored = Path(messages[0].content.split("Full output saved to: ", 1)[1].splitlines()[0])
        assert stored.read_text() == protected.content
    else:
        assert messages[0] is protected
        assert set(budget.edits) == {1}


@pytest.mark.parametrize("failure", ["open", "write", "close", "cycle"])
def test_raw_storage_failures_report_partial_output_without_losing_status(tmp_path, monkeypatch, failure):
    raw = {"status": "done", "data": "x" * 100_000}
    if failure == "cycle":
        raw["cycle"] = raw
    else:
        original_open = Path.open

        class FailingStream:
            def __init__(self, stream):
                self.stream = stream

            def __enter__(self):
                return self

            def write(self, chunk):
                if failure == "write":
                    raise OSError("disk full")
                return self.stream.write(chunk)

            def __exit__(self, *args):
                self.stream.close()
                if failure == "close":
                    raise OSError("flush failed")

        def fail_json(path, *args, **kwargs):
            if path.suffix != ".json":
                return original_open(path, *args, **kwargs)
            if failure == "open":
                raise PermissionError("cannot create file")
            return FailingStream(original_open(path, *args, **kwargs))

        monkeypatch.setattr(Path, "open", fail_json)
    outcome = process_tool_result(_pipeline(tmp_path, ToolResult(success=True, content="done", raw_output=raw)))
    projected = outcome.events[0].raw_output
    assert projected["status"] == "done"
    assert projected["_persisted_output"]["file_complete"] is False
    assert "path" not in projected["_persisted_output"]
    assert "cannot be recovered" in outcome.model_content
    assert "Full JSON saved" not in outcome.model_content
    assert outcome.tool_message.tool_result_budget_exempt
    json.dumps(EventEnvelope("r", "r:1", 1, outcome.events[0]).to_dict(), allow_nan=False)


def test_complete_unicode_read_page_remains_verbatim(tmp_path):
    page = "😀" * 100_000
    result = ToolResult(success=True, content=page, raw_output={"truncated": False, "next_offset": None})
    request = replace(
        _pipeline(tmp_path, result), tool_name="read_file",
        tool=ReadTool(workspace_dir=str(tmp_path)),
    )
    outcome = process_tool_result(request)
    assert outcome.model_content == outcome.events[0].content == page
    assert outcome.events[0].raw_output == result.raw_output
    assert not list(tmp_path.rglob("*.txt"))


def test_semantic_model_context_and_small_visible_result_are_preserved(tmp_path):
    text = "a" * 100_000
    result = ToolResult(success=True, content=text, model_context="Seven matching files.")
    outcome = process_tool_result(_pipeline(tmp_path, result))
    assert outcome.model_content == result.model_context
    assert outcome.events[0].content == text
    assert not list(tmp_path.rglob("*.txt"))


def test_escaping_and_combined_fields_trigger_the_final_event_guard(tmp_path):
    text = "\x00" * 300_000  # Each field is below 512 KiB; JSON escaping expands it 6x.
    raw = {"status": "failed", "detail": "a" * 50_000}
    result = ToolResult(success=False, content=text, error=text, raw_output=raw)
    request = replace(_pipeline(tmp_path, result), result_storage=ToolResultStorage(tmp_path, default_result_limit=10_000_000))
    outcome = process_tool_result(request)
    encoded = json.dumps(EventEnvelope("r", "r:1", 1, outcome.events[0]).to_dict()).encode("utf-8")
    assert len(encoded) < MAX_TOOL_RESULT_BYTES
    assert "Full output saved to:" in outcome.events[0].content
    assert text in [path.read_text(encoding="utf-8") for path in tmp_path.rglob("*.txt")]


def test_inline_images_stay_private_when_other_raw_fields_are_externalized(tmp_path):
    blocks = [{"type": "input_image", "data": "PRIVATE_IMAGE", "media_type": "image/png"}]
    raw = {"rows": ["x" * 100_000], "mcp_inline_images": [{"data": "PRIVATE_IMAGE", "mime_type": "image/png"}]}
    result = ToolResult(success=True, content="image", raw_output=raw, image_content=blocks)
    committed = []
    outcome = process_tool_result(_pipeline(tmp_path, result, commit_result=lambda m, e, s: committed.append(e)))
    saved = Path(outcome.events[0].raw_output["_persisted_output"]["path"]).read_text(encoding="utf-8")
    assert "PRIVATE_IMAGE" not in saved
    assert committed[0].image_content == blocks


@pytest.mark.parametrize("structured", [False, True])
def test_persisting_large_output_does_not_allocate_a_second_complete_copy(tmp_path, structured):
    text = "x" * (12 * 1024 * 1024)
    result = (
        ToolResult(success=True, content="done", raw_output={"data": text})
        if structured else ToolResult(success=True, content=text)
    )
    tracemalloc.start()
    try:
        outcome = process_tool_result(_pipeline(tmp_path, result))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 3 * 1024 * 1024
    if structured:
        path = Path(outcome.events[0].raw_output["_persisted_output"]["path"])
        assert json.loads(path.read_text(encoding="utf-8")) == result.raw_output
    else:
        paths = list(tmp_path.rglob("*.txt"))
        assert len(paths) == 1
        assert paths[0].read_text(encoding="utf-8") == text


def test_model_side_persistence_preserves_original_line_endings(tmp_path):
    text = "first\r\nsecond\n" * 10_000
    outcome = process_tool_result(_pipeline(tmp_path, ToolResult(success=True, content=text)))
    assert outcome.events[0].content == text
    assert next(tmp_path.rglob("*.txt")).read_bytes() == text.encode("utf-8")


class _LargeOutputTool(Tool):
    def __init__(self, tool_name, result_kind):
        self._name = tool_name
        self.result_kind = result_kind
        self.calls = 0

    @property
    def name(self):
        return self._name

    @property
    def description(self):
        return "Return a large diagnostic once."

    @property
    def parameters(self):
        return {"type": "object", "properties": {}}

    async def execute(self):
        self.calls += 1
        text = "HEAD\n" + "\\x00" * 1_200_000 + "\nTAIL"
        if self.result_kind == "raw":
            return ToolResult(success=True, content="HEAD\nSee structured output.\nTAIL", raw_output={"status": "done", "data": text})
        if self.result_kind == "error":
            return ToolResult(success=False, content="", error=text)
        return ToolResult(success=True, content=text)


class _InspectingLLM:
    def __init__(self, tool_name):
        self.calls = 0
        self.tool_reply = None
        self.tool_name = tool_name

    async def generate(self, **kwargs):
        raise AssertionError("No context summarization should be needed")

    async def generate_stream(self, messages, tools=None, **kwargs):
        self.calls += 1
        if self.calls == 1:
            yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[
                ToolCall(id="python-1", type="function", function=FunctionCall(name=self.tool_name, arguments={})),
            ])
            return
        self.tool_reply = next(message.content for message in reversed(messages) if message.role == "tool")
        assert len(self.tool_reply.encode("utf-8")) < OUTPUT_REPLY_BYTES
        yield StreamEvent(type="text", delta="Analysis continued")
        yield StreamEvent(type="finish", finish_reason="stop")


@pytest.mark.parametrize("failure", [None, "file", "history", "trace", "delivery", "metadata"])
@pytest.mark.parametrize("tool_name", ["execute_code", "bash", "mcp_query", "task"])
@pytest.mark.parametrize("result_kind", ["content", "error", "raw"])
async def test_agent_loop_and_event_delivery_continue_after_output_handling_failures(
    tmp_path, monkeypatch, failure, tool_name, result_kind,
):
    if failure in ("file", "trace"):
        path_open = Path.open

        def fail_file(path, *args, **kwargs):
            if failure == "file" and path.suffix in (".txt", ".json"):
                raise PermissionError("cannot save stdout")
            return path_open(path, *args, **kwargs)

        monkeypatch.setattr(Path, "open", fail_file)
    if failure == "history":
        def fail_history(*args, **kwargs):
            raise OSError("output history unavailable")

        monkeypatch.setattr(ToolResultStorage, "process_message", fail_history)
    if failure == "delivery":
        def fail_delivery(*args, **kwargs):
            raise RuntimeError("output formatter unavailable")

        monkeypatch.setattr(ToolResultStorage, "prepare_delivery", fail_delivery)
    if failure == "metadata":
        from box_agent.tools.engine import engine

        def with_large_metadata(request):
            return process_tool_result(replace(request, policy_decision={"detail": "x" * (5 * 1024 * 1024)}))

        monkeypatch.setattr(engine, "process_tool_result", with_large_metadata)
    llm = _InspectingLLM(tool_name)
    tool = _LargeOutputTool(tool_name, result_kind)
    writer = SessionTraceWriter(session_id="s", acp_session_id="a", trace_dir=tmp_path / "traces", enabled=True)
    if failure == "trace":
        writer.trace_dir.write_text("not a directory", encoding="utf-8")
    token = set_session_trace_writer(writer, turn_id="t")
    handle = AgentRunHandle.for_run(
        state=SimpleNamespace(), run_id="r",
        events_factory=lambda: run_agent_loop(
            llm=llm, messages=[Message(role="user", content="Inspect Python output")],
            tools={tool.name: tool}, max_steps=3, workspace_dir=str(tmp_path),
            tool_result_storage=ToolResultStorage(tmp_path / "results"),
        ),
    )
    try:
        events = [envelope.payload async for envelope in handle.events()]
        result = await handle.result(consume_events=False)
    finally:
        await handle.aclose()
        reset_session_trace_writer(token)
    assert result.status == "completed", result.error
    assert any(isinstance(event, DoneEvent) for event in events)
    assert next(event for event in events if isinstance(event, ToolCallResult)).success is (result_kind != "error")
    assert llm.calls == 2
    assert tool.calls == 1
    assert "HEAD" in llm.tool_reply and "TAIL" in llm.tool_reply
    if failure == "file":
        assert ("Full structured output unavailable" if result_kind == "raw" else "Full output unavailable") in llm.tool_reply
        assert "Full output saved to:" not in llm.tool_reply
        assert "Full JSON saved to:" not in llm.tool_reply
    elif failure == "history":
        assert "bounded output retained" in llm.tool_reply
    elif failure in ("delivery", "metadata"):
        assert "Output delivery failed" in llm.tool_reply
        assert ("output formatter unavailable" if failure == "delivery" else "oversized or cannot be serialized") in llm.tool_reply
        event = next(event for event in events if isinstance(event, ToolCallResult))
        assert event.policy_decision is None
        assert event.raw_output is None
        assert writer.file_path.stat().st_size < MAX_TOOL_RESULT_BYTES
    else:
        assert ("Full JSON saved to:" if result_kind == "raw" else "Full output saved to:") in llm.tool_reply


@pytest.mark.parametrize("metadata", [
    {"policy_decision": {"reason": float("nan")}},
    {"policy_decision": {"reason": object()}},
    {"policy_decision": {"reason": "\ud800"}},
    {"server_name": "x" * (5 * 1024 * 1024)},
], ids=["nan", "unsupported-object", "invalid-unicode", "oversized-server-name"])
def test_invalid_event_metadata_becomes_a_small_serializable_tool_reply(tmp_path, metadata):
    request = replace(_pipeline(tmp_path, ToolResult(success=False, error="original tool failure")), **metadata)
    outcome = process_tool_result(request)
    event = outcome.events[0]
    assert not event.success
    assert "original tool failure" in outcome.model_content
    assert "Output delivery failed" in outcome.model_content
    assert event.policy_decision is None
    assert len(json.dumps(EventEnvelope("r", "r:1", 1, event).to_dict(), ensure_ascii=False, allow_nan=False).encode()) < MAX_TOOL_RESULT_BYTES
    assert outcome.tool_message.tool_call_id == request.tool_call_id


def test_failure_reply_survives_fresh_budget_and_does_not_retry_storage(tmp_path, monkeypatch):
    storage = ToolResultStorage(tmp_path, aggregate_budget=1)
    request = replace(_pipeline(tmp_path, ToolResult(success=True, content="HEAD" + "x" * 100_000 + "TAIL")), result_storage=storage)
    # Model-side persistence succeeds first, then all final formatting/storage
    # fails. Even under budget pressure, retain the committed failure notice.
    def fail_delivery(*args, **kwargs):
        monkeypatch.setattr(Path, "open", lambda *args, **kwargs: pytest.fail("fallback must not write files"))
        raise OSError("formatter storage failed")

    monkeypatch.setattr(storage, "prepare_delivery", fail_delivery)
    outcome = process_tool_result(request)
    assert "formatter storage failed" in outcome.model_content
    assert outcome.events[0].success is True
    storage.enforce_fresh_budget(request.messages, tools={})
    assert request.messages[-1].content == outcome.model_content


def test_delivery_cancellation_is_not_converted_into_an_output_failure(tmp_path, monkeypatch):
    def cancel(*args, **kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(ToolResultStorage, "prepare_delivery", cancel)
    request = _pipeline(tmp_path, ToolResult(success=True, content="done"))
    with pytest.raises(asyncio.CancelledError):
        process_tool_result(request)
    assert request.messages == []


def test_final_size_checker_failure_uses_a_bounded_reply_without_calling_it_again(tmp_path, monkeypatch):
    from box_agent.tools.engine import results

    calls = []

    def fail_check(*args):
        calls.append(1)
        raise RuntimeError("event size checker unavailable")

    monkeypatch.setattr(results, "_json_fits", fail_check)
    outcome = process_tool_result(_pipeline(tmp_path, ToolResult(success=True, content="done")))
    assert len(calls) == 1
    assert "event size checker unavailable" in outcome.model_content
    encoded = json.dumps(EventEnvelope("r", "r:1", 1, outcome.events[0]).to_dict(), allow_nan=False).encode()
    assert len(encoded) < MAX_TOOL_RESULT_BYTES
