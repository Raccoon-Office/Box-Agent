"""Progress hints are local to the current run and advisory only."""

import pytest

from box_agent.events import DoneEvent, StopReason, ToolCallResult
from box_agent.runtime import run_agent_loop
from box_agent.schema import FunctionCall, LLMResponse, ToolCall
from box_agent.tools.todo_progress import TodoProgress
from box_agent.tools.todo_tool import TodoStore, TodoWriteTool
from tests.test_core import CapturingStreamLLM, EchoTool, _msgs, collect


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

    def response(*calls):
        return LLMResponse(content="", tool_calls=list(calls), finish_reason="tool")

    def call(key, name="echo", **args):
        return ToolCall(id=key, type="function", function=FunctionCall(name=name, arguments=args))

    create = call("create", "todo_write", action="create", todos=[
        {"task": "Research", "status": "in_progress"}, {"task": "Verify", "status": "pending"},
    ])
    conflict = call("conflict", "todo_write", action="update", todos=[{"id": "2", "status": "in_progress"}])
    switch = call("switch", "todo_write", action="update", todos=[
        {"id": "1", "status": "completed"}, {"id": "2", "status": "in_progress"},
    ])
    llm = CapturingStreamLLM([
        response(create, call("a", text="a")),
        response(conflict, call("b", text="b")),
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
    assert [e.tool_call_id for e in events if isinstance(e, ToolCallResult) and not e.success] == ["conflict"]
    assert [e.stop_reason for e in events if isinstance(e, DoneEvent)] == [StopReason.END_TURN]
    hints = [(i, m.source) for i, request in enumerate(llm.message_calls)
             for m in request if "待办进度核对" in str(m.content)]
    assert hints == ([] if tight_budget else [(2, "runtime")])
    assert not any("待办进度核对" in str(m.content) for m in messages)
    assert [item["status"] for item in store.list()] == ["completed", "in_progress"]


def result(tool="read_file", **kwargs):
    return ToolCallResult("call", tool, kwargs.pop("success", True), "ok", **kwargs)


def snapshot(*statuses, tool="todo_write"):
    return result(tool, raw_output={"type": "todo_snapshot", "items": [
        {"id": str(i), "status": status, "task": "private title"}
        for i, status in enumerate(statuses, 1)
    ]})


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


def test_file_handoff_rechecks_less_often_and_limits_total_per_run():
    progress = TodoProgress()
    progress.observe(snapshot("in_progress", "pending", "pending"))
    progress.observe(result("write_file"))
    assert progress.reminder()
    progress.mark_sent()
    for _ in range(4):
        progress.observe(result("write_file"))
        assert not progress.reminder()
    progress.observe(result())
    assert progress.reminder()
    progress.mark_sent()
    progress.observe(snapshot("completed", "in_progress", "pending"))
    progress.observe(result("write_file"))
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
    progress.observe(result("write_file"))
    assert progress.reminder() is None
    progress.observe(result())
    assert progress.reminder()
    for status in ["completed", "blocked", "cancelled"]:
        progress.observe(snapshot("completed", status))
        progress.observe(result("write_file"))
        progress.observe(result())
        assert not progress.reminder()
