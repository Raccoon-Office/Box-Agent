"""Offline regression tests for synthetic replay instrumentation."""
import asyncio
import json

import pytest

from scripts.probe_orchestrator import (
    Fixed, Meter, Trace, cases, recording, trial,
)
from box_agent.schema import Message, StreamEvent, TokenUsage
from tests.test_async_background_jobs import _ScriptedLLM, _reply
from tests.test_orchestrator_session import action, current, main_model


def test_failed_keys_preserve_overlapping_runs():
    failure = dict(idx=1, group=2, task=2, ok=False)
    assert cases({"matrix": [failure, dict(failure, ok=True)], "retry": [failure]},
                 "failures") == [("matrix", 2, 2, 1), ("retry", 2, 2, 1)]


@pytest.mark.asyncio
async def test_recording_dispatch_and_result(tmp_path):
    def worker(step, messages, tools):
        if messages[-1].role == "tool":
            return _reply("846")
        return action("execute_code", code="deduplicate()")

    main, other = _ScriptedLLM(main_model), _ScriptedLLM(worker)
    main.model, other.model = "main", "worker"
    with recording():
        result = await trial(tmp_path, ("matrix", 4, 2, 0), main, other)
    events = result["events"]
    assert result["ok"] and result["python"] == 1 and not result["bash"]
    assert result["dispatches"][0]["model"] == "worker"
    assert len([e for e in events if e["kind"] == "fixture" and e["accepted"]]) == 1
    assert {e["role"] for e in events if e["kind"] == "model_output"} == {"worker", "orchestrator"}
    for e in events:
        if e["kind"] == "model_input" and e["role"] == "orchestrator":
            assert "execute_code" not in e["tools"]
        if e["kind"] == "model_input" and e["role"] == "worker":
            assert e["dispatch"] == "D1" and e["request"] == "one"
            assert "execute_code" in e["tools"]
    assert {e["call"] for e in events if e["kind"] == "model_input"} == {
        e["call"] for e in events if e["kind"] == "model_output"
    }
    assert result["usage_missing"] > 0
    assert "846" in result["replies"][-1]["text"]


@pytest.mark.asyncio
async def test_unknown_shell_argument_is_only_logged(tmp_path):
    trace = Trace()
    cmd = "touch unrelated"
    result = await Fixed(tmp_path, True, trace).execute(command=cmd)
    assert not result.success and not (tmp_path / "unrelated").exists()
    assert trace.events[-1]["args"]["command"] == cmd
    assert not trace.events[-1]["accepted"]


@pytest.mark.asyncio
async def test_one_model_stream_can_be_driven_by_different_tasks():
    class Fake:
        model = "test"

        async def generate_stream(self, *args, **kwargs):
            yield StreamEvent(type="thinking", delta="internal-only")
            yield StreamEvent(type="text", delta="answer")
            yield StreamEvent(type="finish", finish_reason="stop", usage=TokenUsage(
                prompt_tokens=10, completion_tokens=2, total_tokens=12,
                cache_read_input_tokens_reported=True, cache_read_input_tokens=3))

    trace = Trace()
    stream = Meter(Fake(), trace, "primary").generate_stream([Message(role="user", content="q")])
    for _ in range(3):
        await asyncio.create_task(anext(stream))
    with pytest.raises(StopAsyncIteration):
        await asyncio.create_task(anext(stream))
    assert trace.events[-1]["usage"]["cached_tokens"] == 3
    assert trace.events[-1]["returned"] is None
    assert trace.events[-1]["text"] == "answer"
    assert "internal-only" not in json.dumps(trace.events)


@pytest.mark.asyncio
async def test_second_turn_has_original_tool_output(tmp_path):
    def worker(step, messages, tools):
        if "刚才那位" in current(messages).content:
            return _reply("MARBLE5180" if "MARBLE5180" in str(messages) else "missing")
        if messages[-1].role == "tool":
            return _reply("已读")
        return action("read_file", path="memo.txt")

    def root(step, messages, tools):
        msg = current(messages)
        last = next(m for m in reversed(messages) if m.source != "runtime")
        if msg.source != "runtime" and "刚才那位" in msg.content and last.role != "tool":
            return action("resume_worker", worker_id="W1", task=msg.content)
        return main_model(step, messages, tools)

    a, b = _ScriptedLLM(root), _ScriptedLLM(worker)
    a.model, b.model = "a", "b"
    with recording():
        row = await trial(tmp_path, ("retry", 4, 4, 1), a, b)
    assert row["ok"] and row["reads"] == ["memo.txt"]
    second = next(e for e in row["events"] if e["kind"] == "model_input" and e["dispatch"] == "D2")
    assert second["worker"] == "W1" and second["request"] == "two"
    assert any(m["role"] == "tool" and row["target"] in m["content"] for m in second["messages"])


@pytest.mark.asyncio
async def test_exact_fixture_is_stricter_than_a_count_returning_function(tmp_path):
    """Counterexample with fixed source only. Never evaluate generated commands."""
    from scripts.probe_orchestrator import prepare

    prepare(tmp_path, 1)
    tool = Fixed(tmp_path, False, Trace())
    wrapped = "result = deduplicate()\nprint(result)"
    assert not (await tool.execute(code=wrapped)).success
    assert not (tmp_path / "dedup.txt").exists()
    original = await tool.execute(code="deduplicate()")
    assert original.success and original.content.strip() == "847"
    # A real function returning an integer admits assignment and print.
    # The original exercise uses a script internally, so it has no such API.
    program = (
        "from pathlib import Path\n"
        "def deduplicate():\n"
        "    return len(set(Path('ids.txt').read_text().splitlines()))\n"
        + wrapped
    )
    import sys
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", program, cwd=tmp_path, stdout=asyncio.subprocess.PIPE)
    output, _ = await proc.communicate()
    assert proc.returncode == 0 and output.strip() == b"847"


def test_diagnostic_cases_are_separate_from_old_scores():
    controls = cases({}, "controls")
    context = cases({}, "context")
    assert len(set(controls)) == 30
    assert len(set(context)) == 12
    assert all(task == 4 and group in (2, 4) for _, group, task, _ in context)
    assert set(context).isdisjoint(controls)
