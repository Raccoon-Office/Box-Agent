"""Progress hints are local to the current run and advisory only."""

import json

import pytest

from box_agent.api import EventEnvelope
from box_agent.context_input import DefaultContextEngine
from box_agent.events import DoneEvent, StopReason, SummarizationEvent, ToolCallResult
from box_agent.image_context import ImageContext
from box_agent.runtime import run_agent_loop
from box_agent.schema import FunctionCall, LLMResponse, StreamEvent, ToolCall
from box_agent.tools.file_tools import WriteTool
from box_agent.tools.publish_artifact_tool import PublishArtifactTool
from box_agent.tools.staged_file_write_tool import StagedFileWriteTool
from box_agent.tools.todo_progress import TodoProgress
from box_agent.tools.todo_tool import TodoStore, TodoWriteTool
from tests.test_core import CapturingStreamLLM, EchoTool, _msgs, collect
from tests.test_image_context import image_block, image_blocks


def response(*calls):
    return LLMResponse(content="", tool_calls=list(calls), finish_reason="tool")


def call(key, name="echo", **args):
    return ToolCall(id=key, type="function", function=FunctionCall(name=name, arguments=args))


def create_todos():
    return call("create", "todo_write", action="create", todos=[
        {"task": "Research", "status": "in_progress"}, {"task": "Verify", "status": "pending"},
    ])


@pytest.mark.parametrize("tight_budget", [False, True])
@pytest.mark.asyncio
async def test_progress_check_reaches_only_the_next_model_request(monkeypatch, tight_budget):
    if tight_budget:
        from box_agent.kernel import loop

        estimate = loop.request_input_tokens

        def count(messages, *args, **kwargs):
            if any("待办进度核对" in str(m.content) for m in messages):
                return 113400
            return estimate(messages, *args, **kwargs)

        monkeypatch.setattr(loop, "request_input_tokens", count)

    invalid = call("invalid", "todo_write", action="update", todos=[{"id": "2", "status": "blocked"}])
    switch = call("switch", "todo_write", action="update", todos=[
        {"id": "1", "status": "completed"}, {"id": "2", "status": "in_progress"},
    ])
    llm = CapturingStreamLLM([
        response(create_todos(), call("a", text="a")),
        response(invalid, call("b", text="b")),
        response(call("c", text="c")),
        response(call("d", text="d"), call("e", text="e"), switch),
        LLMResponse(content="done", finish_reason="stop"),
    ])
    messages = _msgs()
    store = TodoStore()
    events = await collect(run_agent_loop(
        llm=llm, messages=messages, tools={"todo_write": TodoWriteTool(store), "echo": EchoTool()},
        max_steps=20,
    ))
    assert [e.tool_call_id for e in events if isinstance(e, ToolCallResult) and not e.success] == ["invalid"]
    assert [e.stop_reason for e in events if isinstance(e, DoneEvent)] == [StopReason.END_TURN]
    hints = [(i, m.source) for i, request in enumerate(llm.message_calls)
             for m in request if "待办进度核对" in str(m.content)]
    assert hints == ([] if tight_budget else [(2, "runtime")])
    assert not any("待办进度核对" in str(m.content) for m in messages)
    assert [item["status"] for item in store.list()] == ["completed", "in_progress"]


@pytest.mark.parametrize("limit, wire, expected", [
    (4250, None, False), (113400, None, True), (113400, "full", False), (113400, "error", False),
])
@pytest.mark.asyncio
async def test_optional_check_yields_to_projected_uploads(limit, wire, expected, monkeypatch):
    llm = CapturingStreamLLM([
        response(create_todos(), call("a", text="a"), call("b", text="b")),
        LLMResponse(content="done", finish_reason="stop"),
    ])
    llm.capabilities = {"image_input": True}
    if wire:
        def preflight(messages, tools, **kwargs):
            has_check = any("待办进度核对" in str(m.content) for m in messages)
            if has_check and wire == "error":
                raise ValueError("Optional message rejected")
            return {"fits": not has_check}

        llm.preflight_image_request = preflight
    messages = _msgs()
    images = ImageContext()
    uploads = [image_block((i, 0, 0)) for i in range(5)]
    images.register(messages[-1], uploads, source="user_upload")
    progress = TodoProgress()
    monkeypatch.setattr("box_agent.kernel.loop.TodoProgress", lambda: progress)
    events = await collect(run_agent_loop(
        llm=llm, messages=messages, tools={"todo_write": TodoWriteTool(TodoStore()), "echo": EchoTool()},
        context_engine=DefaultContextEngine(image_context=images, llm=llm), token_limit=limit, max_steps=20,
    ))
    assert not any(isinstance(e, SummarizationEvent) for e in events)
    assert [e.stop_reason for e in events if isinstance(e, DoneEvent)] == [StopReason.END_TURN]
    assert len(llm.message_calls) == 2
    assert [b["data"] for b in image_blocks(llm.message_calls[-1])] == [b["data"] for b in uploads]
    assert any("待办进度核对" in str(m.content) for m in llm.message_calls[-1]) is expected
    assert progress.checks == int(expected)
    assert not any("待办进度核对" in str(m.content) for m in messages)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode, status", [
    ("overflow", 400), ("overflow", 413), ("partial", 400), ("partial", 413), ("repeated", None),
])
async def test_recovery_does_not_repeat_progress_check(mode, status):
    class Overflow(Exception):
        status_code = status
        code = "context_length_exceeded" if status == 400 else None

    class Provider(CapturingStreamLLM):
        capabilities = {"image_input": True}

        async def generate_stream(self, messages, tools=None, **kwargs):
            if len(self.message_calls) == 1:
                self.message_calls.append(list(messages))
                if mode == "repeated":
                    for _ in range(12):
                        yield StreamEvent(type="text", delta="</think>")
                    return
                if mode == "partial":
                    yield StreamEvent(type="text", delta="partial")
                if status == 413:
                    raise Overflow("Request body too large")
                raise Overflow("This model's maximum context length is 4250 tokens. "
                               "However, your messages resulted in 4390 tokens.")
            async for chunk in super().generate_stream(messages, tools, **kwargs):
                yield chunk

    replies = [response(create_todos(), call("a", text="a"), call("b", text="b"))]
    if mode == "overflow":
        replies.append(response(call("c", text="c")))
    llm = Provider([*replies, LLMResponse(content="done", finish_reason="stop")])
    messages = _msgs()
    images = ImageContext()
    images.register(messages[-1], [image_block((i, 0, 0)) for i in range(5)], source="user_upload")
    events = await collect(run_agent_loop(
        llm=llm, messages=messages, tools={"todo_write": TodoWriteTool(TodoStore()), "echo": EchoTool()},
        context_engine=DefaultContextEngine(image_context=images, llm=llm), max_steps=8,
    ))
    assert not any(isinstance(e, SummarizationEvent) for e in events)
    expected = ["create", "a", "b", "c"] if mode == "overflow" else ["create", "a", "b"]
    assert [e.tool_call_id for e in events if isinstance(e, ToolCallResult)] == expected
    assert len(llm.message_calls) == {"partial": 2, "repeated": 3, "overflow": 4}[mode]
    assert events[-1].stop_reason == (StopReason.ERROR if mode == "partial" else StopReason.END_TURN)
    rejected = llm.message_calls[1]
    assert len(image_blocks(rejected)) == 5 and "待办进度核对" in str(rejected[-1].content)
    if mode == "overflow":
        assert llm.message_calls[2] == rejected[:-1]
    if mode != "partial":
        assert all("待办进度核对" not in str(m.content) for m in llm.message_calls[-1])


@pytest.mark.asyncio
@pytest.mark.parametrize("text, thinking", [("", ""), ("partial", ""), ("", "thought")])
async def test_only_empty_stale_stream_keeps_the_pending_check(text, thinking):
    llm = CapturingStreamLLM([
        response(create_todos(), call("a", text="a"), call("b", text="b")),
        LLMResponse(content=text, thinking=thinking, finish_reason="provider_stale"),
        LLMResponse(content="done", finish_reason="stop"),
    ])
    events = await collect(run_agent_loop(
        llm=llm, messages=_msgs(), tools={"todo_write": TodoWriteTool(TodoStore()), "echo": EchoTool()},
        max_steps=8,
    ))
    assert events[-1].stop_reason == StopReason.END_TURN
    assert [e.tool_call_id for e in events if isinstance(e, ToolCallResult)] == ["create", "a", "b"]
    hints = [any("待办进度核对" in str(m.content) for m in request) for request in llm.message_calls]
    assert hints == [False, True, not (text or thinking)]


def result(tool="read_file", **kwargs):
    return ToolCallResult("call", tool, kwargs.pop("success", True), "ok", **kwargs)


def snapshot(*statuses, tool="todo_write"):
    return result(tool, raw_output={"type": "todo_snapshot", "items": [
        {"id": str(i), "status": status, "task": "private title"}
        for i, status in enumerate(statuses, 1)
    ]})


@pytest.mark.asyncio
async def test_only_committed_file_changes_count_as_progress(tmp_path):
    writer = WriteTool(workspace_dir=str(tmp_path))
    progress = TodoProgress()
    progress.observe(snapshot("in_progress", "pending"))

    async def write(content, **options):
        receipt = await writer.invoke({"path": "a.txt", "content": content, **options})
        assert receipt.success, receipt.error
        progress.observe(result("write_file", raw_output=receipt.raw_output))

    await write("a", chunk_index=0, final=False)
    assert not (tmp_path / "a.txt").exists()
    assert progress.reminder() is None
    await write("a", chunk_index=0, final=False)
    await write("", cancel=True)
    assert progress.operations == 0
    await write("a", chunk_index=0, final=False)
    await write("b", chunk_index=1, final=True)
    assert (tmp_path / "a.txt").read_text() == "ab"
    assert progress.operations == 1 and progress.reminder()
    progress.mark_sent()
    await write("b", chunk_index=1, final=True)
    assert progress.operations == 0


@pytest.mark.asyncio
async def test_staged_file_counts_only_the_commit(tmp_path):
    writer = StagedFileWriteTool(workspace_dir=str(tmp_path))
    progress = TodoProgress()
    progress.observe(snapshot("in_progress", "pending"))

    async def stage(**args):
        receipt = await writer.invoke(args)
        assert receipt.success, receipt.error
        progress.observe(result(writer.name, raw_output=receipt.raw_output))
        return receipt.raw_output

    first = await stage(action="begin", path="a.txt", expected_chunks=1)
    await stage(action="append_text", write_id=first["write_id"], chunk_index=0, content="ok")
    assert not (tmp_path / "a.txt").exists()
    assert progress.operations == 0 and progress.reminder() is None
    await stage(action="commit", write_id=first["write_id"])
    assert progress.operations == 1 and progress.reminder()


@pytest.mark.asyncio
async def test_publication_counts_only_a_committed_change(tmp_path):
    publisher = PublishArtifactTool(tmp_path)
    progress = TodoProgress()
    progress.observe(snapshot("in_progress", "pending"))

    async def publish(**args):
        receipt = await publisher.invoke(args)
        assert receipt.success
        progress.observe(result(publisher.name, raw_output=receipt.raw_output))
        return receipt.raw_output

    first = await publish(action="begin", path="a.txt")
    await publish(action="abort", write_id=first["write_id"])
    assert progress.operations == 0
    second = await publish(action="begin", path="a.txt")
    assert progress.operations == 0
    with open(second["staging_path"], "w") as staged:
        staged.write("hello")
    await publish(action="commit", write_id=second["write_id"])
    assert progress.operations == 1 and progress.reminder()
    progress.mark_sent()
    # Unchanged commits do not count, while an explicit publish does.
    for _ in range(2):
        same = await publish(action="begin", path="a.txt")
        with open(same["staging_path"], "w") as staged:
            staged.write("hello")
        receipt = await publish(action="commit", write_id=same["write_id"])
        assert receipt["type"] == "artifact" and "file_changes" not in receipt
    assert progress.operations == 0
    await publish(path="a.txt")
    assert progress.operations == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("before", [None, "old", "ok"])
async def test_full_access_counts_only_content_changes_without_workspace_receipt(tmp_path, before):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    path = tmp_path / "outside.txt"
    if before is not None:
        path.write_text(before)
    writer = WriteTool(workspace_dir=str(workspace), allow_full_access=True)
    args = dict(path=str(path), content="ok", chunk_index=0, final=True)
    llm = CapturingStreamLLM([
        response(create_todos()), response(call("write", writer.name, **args)),
        response(call("replay", writer.name, **args)), LLMResponse(content="done", finish_reason="stop"),
    ])
    events = await collect(run_agent_loop(
        llm=llm, messages=_msgs(), tools={"todo_write": TodoWriteTool(TodoStore()), writer.name: writer},
        max_steps=8,
    ))
    assert path.read_text() == "ok"
    writes = [e for e in events if isinstance(e, ToolCallResult) and e.tool_name == writer.name]
    assert len(writes) == 2 and writes[1].raw_output["replayed"]
    progress = TodoProgress()
    progress.observe(snapshot("in_progress", "pending"))
    for event in writes:
        assert event.success and "file_changes" not in event.raw_output
        assert "file_changed" not in json.dumps(EventEnvelope("r", "r:1", 1, event).to_dict())
        progress.observe(event)
    assert progress.operations == (0 if before == "ok" else 1)
    assert ("待办进度核对" in str(llm.message_calls[2][-1].content)) == (before != "ok")


def test_checks_ignore_setup_failures_repeated_snapshots_and_hidden_results():
    progress = TodoProgress()
    for event in [result(), result("write_file"), result("todo_write", raw_output={}),
                  result("todo_write", raw_output={"type": "todo_snapshot", "items": None})]:
        progress.observe(event)
    assert progress.reminder() is None
    progress.observe(snapshot("pending", "in_progress"))
    for event in [result("get_skill"), result("tool_search"), result("memory_edit"), result("goal_read"),
                  result("write_file", success=False), result(user_visible=False), result()]:
        progress.observe(event)
    assert progress.reminder() is None
    progress.observe(snapshot("pending", "in_progress", tool="todo_read"))
    progress.observe(snapshot("pending", "in_progress"))
    progress.observe(result())
    hint = progress.reminder()
    assert "ID 2" in hint and "private title" not in hint
    assert TodoProgress().reminder() is None


def test_preview_without_full_state_does_not_keep_a_stale_check():
    progress = TodoProgress()
    progress.observe(snapshot("in_progress", "pending"))
    progress.observe(result())
    progress.observe(result())
    assert progress.reminder()
    event = snapshot("in_progress", "pending")
    event.raw_output.update(preview=True, omitted_items=68, summary={"total": 70})
    progress.observe(event)
    assert progress.reminder() is None


@pytest.mark.parametrize("tool", ["write_file", "extract_email_attachment"])
def test_file_handoff_rechecks_less_often_and_limits_total_per_run(tool):
    progress = TodoProgress()
    progress.observe(snapshot("in_progress", "pending", "pending"))
    changed = result(tool, raw_output={"file_changes": [{"path": "a.txt"}]})
    progress.observe(changed)
    assert progress.reminder()
    progress.mark_sent()
    for _ in range(4):
        progress.observe(changed)
        assert not progress.reminder()
    progress.observe(result())
    assert progress.reminder()
    progress.mark_sent()
    progress.observe(snapshot("completed", "in_progress", "pending"))
    progress.observe(changed)
    assert progress.reminder()
    progress.mark_sent()
    for _ in range(20):
        progress.observe(result())
    assert not progress.reminder()


def test_same_batch_completion_clears_due_check_and_paused_items_stay_quiet():
    progress = TodoProgress()
    progress.observe(snapshot("pending", "pending"))
    progress.observe(result())
    progress.observe(result())
    assert "没有进行中项" in progress.reminder()
    progress.observe(snapshot("completed", "in_progress"))
    assert progress.reminder() is None
    progress.observe(result("write_file", raw_output={"file_changes": [{"path": "a.txt"}]}))
    assert progress.reminder() is None
    progress.observe(result())
    assert progress.reminder()
    for status in ["completed", "blocked", "cancelled"]:
        progress.observe(snapshot("completed", status))
        progress.observe(result("write_file"))
        progress.observe(result())
        assert not progress.reminder()


@pytest.mark.asyncio
async def test_parallel_progress_tracks_independent_updates_in_the_same_batch():
    create = call("create", "todo_write", action="create", todos=[
        {"id": "1", "task": "Research", "status": "in_progress"},
        {"id": "draft", "task": "Write", "status": "in_progress"},
        {"task": "Verify", "status": "pending"},
    ])
    handoff = call("handoff", "todo_write", action="update", todos=[
        {"id": "draft", "status": "completed"}, {"id": "#3", "status": "in_progress"},
    ])
    llm = CapturingStreamLLM([
        response(create, call("a", text="a"), call("b", text="b")),
        response(*(call(f"c{i}", text=str(i)) for i in range(5)), handoff),
        response(call("d", text="d"), call("e", text="e")),
        LLMResponse(content="done", finish_reason="stop"),
    ])
    store = TodoStore()
    messages = _msgs()
    events = await collect(run_agent_loop(
        llm=llm, messages=messages, tools={"todo_write": TodoWriteTool(store), "echo": EchoTool()},
        max_steps=12,
    ))
    assert events[-1].stop_reason == StopReason.END_TURN
    assert all(e.success for e in events if isinstance(e, ToolCallResult))
    assert [row["status"] for row in store.list()] == ["in_progress", "completed", "in_progress"]
    hints = [(i, m.content) for i, request in enumerate(llm.message_calls)
             for m in request if "待办进度核对" in str(m.content)]
    assert [i for i, _ in hints] == [1, 3]
    assert "ID 1、2" in hints[0][1] and "ID 1、3" in hints[1][1]
    assert not any("待办进度核对" in str(m.content) for m in messages)


def test_parallel_progress_bounds_large_lists_without_singling_out_one_task():
    progress = TodoProgress()
    progress.observe(snapshot(*(["in_progress"] * 100)))
    progress.observe(result())
    progress.observe(result())
    hint = progress.reminder()
    assert "100 项" in hint and "ID 1" not in hint and "private title" not in hint


@pytest.mark.asyncio
async def test_progress_skips_reminder_when_tool_call_budget_is_exhausted():
    llm = CapturingStreamLLM([
        response(create_todos(), call("a", text="a"), call("b", text="b")),
        LLMResponse(content="done", finish_reason="stop"),
    ])
    events = await collect(run_agent_loop(
        llm=llm, messages=_msgs(), tools={"todo_write": TodoWriteTool(TodoStore()), "echo": EchoTool()},
        max_steps=8, max_tool_calls=3,
    ))
    assert events[-1].stop_reason == StopReason.END_TURN
    assert len(llm.message_calls) == 2
    assert not any("待办进度核对" in str(m.content) for m in llm.message_calls[-1])


@pytest.mark.asyncio
async def test_progress_filters_job_controls_and_counts_each_completed_job_once():
    from box_agent.tools.jobs import BackgroundJobRegistry, JobKillTool, JobListTool, JobOutputTool

    jobs = BackgroundJobRegistry()
    lister = JobListTool(job_registry=jobs)
    reader = JobOutputTool(job_registry=jobs)
    killer = JobKillTool(job_registry=jobs)
    progress = TodoProgress(open_items=(("1", "in_progress"), ("2", "pending")))

    def observe(name, res):
        assert res.success
        progress.observe(ToolCallResult("call", name, res.success, res.content, raw_output=res.raw_output))

    # Empty and non-empty job_list, background handoff, empty poll and job_kill never count.
    observe("job_list", await lister.execute())
    observe("job_list", await lister.execute())
    job = jobs.register_job(kind="bash", label="check")
    observe("job_list", await lister.execute())
    progress.observe(result("bash", raw_output={"code": "BACKGROUND_JOB_STARTED", "job_id": job.job_id}))
    progress.observe(result("bash", raw_output={"code": "BACKGROUND_JOB_PROMOTED", "job_id": job.job_id}))
    observe("job_output", await reader.execute(job_id=job.job_id))
    assert progress.operations == 0 and progress.reminder() is None

    # Failed or cancelled jobs do not count; silent completed job counts once across repeated reads.
    cancelled_job = jobs.register_job(kind="bash", label="cancel")
    observe("job_kill", await killer.execute(job_id=cancelled_job.job_id))
    observe("job_output", await reader.execute(job_id=cancelled_job.job_id))
    failed_job = jobs.register_job(kind="bash", label="fail")
    jobs.settle(failed_job.job_id, status="failed", cause="producer", exit_code=1)
    observe("job_output", await reader.execute(job_id=failed_job.job_id))
    assert progress.operations == 0

    jobs.settle(job.job_id, status="completed", cause="producer", exit_code=0)
    observe("job_output", await reader.execute(job_id=job.job_id))
    observe("job_output", await reader.execute(job_id=job.job_id))
    assert progress.operations == 1 and progress.reminder() is None

    # Running job with real output counts once.
    live_job = jobs.register_job(kind="bash", label="stream")
    live_job.append_output(b"progress line\n")
    observe("job_output", await reader.execute(job_id=live_job.job_id))
    assert progress.operations == 2 and progress.reminder()
