"""Request-level checks through the real delegated loop and tool engine."""

import asyncio
import json
from pathlib import Path

import pytest

from box_agent.core import run_agent_loop
from box_agent.events import DoneEvent, LLMOutputEvent, StepStart, ToolCallResult
from box_agent.schema import Message, StreamEvent
from box_agent.session_log import SessionLog
from box_agent.tool_result_storage import ToolResultStorage
from box_agent.tools import sub_agent_tool
from box_agent.tools.base import ParallelToolWindow, ToolInvocationContext
from box_agent.tools.delegated_budget import DelegatedBudget, bind_budgets
from box_agent.tools.engine.call_contracts import ToolExecutionOptions
from box_agent.tools.file.read_tool import ReadTool
from box_agent.tools.sub_agent_handoff import SubAgentHandoff
from box_agent.tools.sub_agent_tool import SubAgentTool
from tests.test_sub_agent_handoff import invoke


class Reviewer:
    model = "reviewer"
    answer = "A.py:12 needs a guard."
    max_output_tokens = 100_000

    def __init__(self, *, truncate=False):
        self.requests = []
        self.truncate = truncate
        self.boosts = []

    def set_ephemeral_max_output_tokens(self, value):
        self.boosts.append(value)

    async def generate_stream(self, *, messages, tools, thinking_enabled, max_output_tokens=None, **kwargs):
        self.requests.append((thinking_enabled, max_output_tokens or self.max_output_tokens, bool(tools)))
        if len(self.requests) == 1:
            yield StreamEvent(type="text", delta="Checkpoint: A.py:12 has a missing guard.")
            yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                invoke("r", "read_file", path="A.py"),
            ])
            return
        if self.truncate == "empty":
            yield StreamEvent(type="finish", finish_reason="stop")
            return
        if self.truncate:
            yield StreamEvent(type="thinking", delta="PRIVATE")
            yield StreamEvent(type="finish", finish_reason="length")
            return
        yield StreamEvent(type="text", delta=self.answer)
        yield StreamEvent(type="finish", finish_reason="stop")


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", ["local", "shared", "step", "parent", "ordinary"])
@pytest.mark.parametrize("cap", [100_000, 8_192, 512])
async def test_only_child_final_request_changes(tmp_path, limit, cap):
    (tmp_path / "A.py").write_text("pass")
    llm = Reviewer()
    llm.max_output_tokens = cap
    quota = DelegatedBudget(1 if limit == "shared" else 5)
    with bind_budgets((quota,)):
        events = [e async for e in run_agent_loop(
            llm=llm, tools={"read_file": ReadTool(str(tmp_path))}, workspace_dir=str(tmp_path),
            messages=[Message(role="user", content="Review A.py")], thinking_enabled=True,
            call_kind="" if limit == "parent" else "subagent_step",
            max_tool_calls=1 if limit in {"local", "parent"} else None,
            max_steps=1 if limit == "step" else 4,
        )]
    assert isinstance(events[-1], DoneEvent) and events[-1].final_content == "A.py:12 needs a guard."
    normal = (True, cap, True)
    final = normal if limit in {"parent", "ordinary"} else (False, min(32_768, cap), False)
    assert llm.requests == [normal, final]
    assert quota.used == 1 and llm.max_output_tokens == cap


@pytest.mark.asyncio
@pytest.mark.parametrize("truncate", [True, "empty"])
async def test_retries_keep_cap_and_handoff(tmp_path, truncate):
    (tmp_path / "A.py").write_text("pass")
    llm = Reviewer(truncate=truncate)
    child = SubAgentTool(llm=llm, parent_tools={"read_file": ReadTool(str(tmp_path))},
                         workspace_dir=str(tmp_path), thinking_enabled=True)
    result = await child.execute(task="Review", _context=ToolInvocationContext(child_budgets=(DelegatedBudget(1),)))
    assert not result.success
    assert "A.py:12" in result.error and "PRIVATE" not in result.error
    assert result.raw_output["code"] == "SUB_AGENT_WRAPUP"
    assert llm.requests[1:] and all(r == (False, 32_768, False) for r in llm.requests[1:])
    assert not llm.boosts


@pytest.mark.asyncio
async def test_batch_window_allows_one_short_summary_after_work(tmp_path):
    (tmp_path / "A.py").write_text("pass")
    remaining = 300

    class TimedRead(ReadTool):
        async def execute(self, **kwargs):
            nonlocal remaining
            result = await super().execute(**kwargs)
            remaining = 40
            return result

    window = ParallelToolWindow(lambda: remaining, 50, 300)
    llm = Reviewer()
    child = SubAgentTool(llm=llm, parent_tools={"read_file": TimedRead(str(tmp_path))},
                         workspace_dir=str(tmp_path), thinking_enabled=True)
    result = await child.execute(task="Review", _context=ToolInvocationContext(parallel_window=window))
    assert llm.requests == [(True, 100_000, True), (False, 32_768, False)]
    assert not result.success and result.raw_output["code"] == "SUB_AGENT_WRAPUP"
    assert "A.py:12 needs a guard" in result.error


def test_handoff_only_returns_bounded_explicit_public_notes():
    handoff = SubAgentHandoff()
    for i in range(20):
        handoff.observe(LLMOutputEvent(
            step=i, content=f"unrelated\nCheckpoint: evidence {i} " + "x" * 800,
            thinking="PRIVATE", tool_calls=[{}], finish_reason="tool_use",
        ))
    handoff.observe(LLMOutputEvent(step=21, content="Checkpoint: filtered", finish_reason="content_filter"))
    result = handoff.result("SUB_AGENT_TIMEOUT", "Timeout", child_id="c")
    assert "evidence 19" in result.error and len(result.error) < 3000
    assert not any(s in result.error for s in ("PRIVATE", "unrelated", "filtered"))
    assert json.loads(result.error) == result.raw_output


@pytest.mark.asyncio
@pytest.mark.parametrize("steps, attempts", [(1, 1), (5, 2)])
async def test_parent_can_continue_after_text_only_child_truncates(tmp_path, steps, attempts):
    (tmp_path / "A.py").write_text("pass")
    llm = Reviewer(truncate=True)
    child = SubAgentTool(llm=llm, parent_tools={"read_file": ReadTool(str(tmp_path))},
                         workspace_dir=str(tmp_path), thinking_enabled=True)

    class Parent:
        max_output_tokens = 100_000
        calls = 0

        async def generate_stream(self, *, messages, tools, thinking_enabled, max_output_tokens=None, **kwargs):
            self.calls += 1
            assert thinking_enabled and tools and max_output_tokens in (None, 100_000)
            if self.calls == 1:
                yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                    invoke("child", "sub_agent", task="Review A.py"),
                ])
                return
            message = next(m for m in messages if m.tool_call_id == "child")
            assert "A.py:12" in message.content and "PRIVATE" not in message.content
            assert "SUB_AGENT_WRAPUP" in message.content
            yield StreamEvent(type="text", delta="Verify the reported guard.")
            yield StreamEvent(type="finish", finish_reason="stop")

    parent = Parent()
    events = [e async for e in run_agent_loop(
        llm=parent, tools={"sub_agent": child}, workspace_dir=str(tmp_path),
        messages=[Message(role="user", content="Delegate review")], thinking_enabled=True,
        max_delegated_tool_calls=1, max_steps=steps,
    )]
    assert parent.calls == 2 and events[-1].final_content == "Verify the reported guard."
    assert llm.requests == [(True, 100_000, True)] + [(False, 32_768, False)] * attempts


@pytest.mark.asyncio
@pytest.mark.parametrize("cross_at", ["step_log", "step_limit", "during_answer"])
async def test_timed_handoff_uses_the_request_decision_in_result_and_log(tmp_path, monkeypatch, cross_at):
    (tmp_path / "A.py").write_text("pass")
    remaining = 300
    original = sub_agent_tool.run_session_write

    async def write(log, fn, *args, **kwargs):
        nonlocal remaining
        if timed and args and isinstance(args[0], StepStart) and args[0].step == 2:
            remaining = 40
        return await original(log, fn, *args, **kwargs)

    class Review(Reviewer):
        async def generate_stream(self, *, max_output_tokens=None, **kwargs):
            nonlocal remaining
            if self.requests and cross_at == "during_answer":
                remaining = 40
            async for event in super().generate_stream(max_output_tokens=max_output_tokens, **kwargs):
                yield event

    monkeypatch.setattr(sub_agent_tool, "run_session_write", write)
    root = tmp_path / "sessions"
    parent = SessionLog.create(root, session_id="top", cwd=tmp_path)
    llm = Review()
    timed = cross_at != "during_answer"
    llm.answer = "Review incomplete. " + "details " * 400 + "B.py pending." if timed else "Review complete."
    child = SubAgentTool(llm=llm, parent_tools={"read_file": ReadTool(str(tmp_path))},
                         workspace_dir=str(tmp_path), thinking_enabled=True)
    child.set_parent_session_log(parent)
    window = ParallelToolWindow(lambda: remaining, 50, 300)
    options = ToolExecutionOptions(
        tool_call_limits={}, max_tool_calls=48, max_delegated_tool_calls=None,
        search_files_empty_result_limit=3, tool_concurrency_limits={"web_search": 1},
        max_parallel_tools=2, batch_timeout_seconds=300, activity_interval_seconds=1,
        event_poll_interval_seconds=.05, cancel_grace_seconds=1, max_steps=1,
    ) if cross_at == "step_limit" else None
    try:
        result = await child.execute(
            task="Review", _context=ToolInvocationContext(parallel_window=window, parent_options=options),
        )
    finally:
        parent.close()
    normal = (True, 100_000, True)
    assert llm.requests == [normal, (False, 32_768, False) if timed else normal]
    assert result.success is not timed
    reason = "max_steps" if cross_at == "step_limit" else "interrupted"
    assert result.raw_output["stop_reason"] == (reason if timed else "end_turn")
    log = SessionLog.open(root, session_id=result.raw_output["child_session_id"], cwd=tmp_path)
    try:
        assert log.events[-1]["data"]["reason"]["kind"] == (reason if timed else "completed")
    finally:
        log.close()
    if not timed:
        assert result.content == llm.answer
        return
    assert result.raw_output["code"] == "SUB_AGENT_WRAPUP"
    assert result.raw_output["checkpoints"] == ["A.py:12 has a missing guard."]
    assert result.raw_output["partial_answer"] == llm.answer[:2000]
    storage = ToolResultStorage(tmp_path / "results")
    message = storage.process_message(
        Message(role="tool", content=result.error, name="sub_agent", tool_call_id="review"),
        tool=child, session_id="parent", persistence_content=result.persistence_content,
    )
    saved = Path(message.content.split("Full output saved to: ", 1)[1].splitlines()[0])
    assert json.loads(saved.read_text())["partial_answer"] == llm.answer


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", [
    "timeout", "filtered", "eof", "provider_stale", "provider_error", "filter_error",
])
async def test_deadline_keeps_only_public_unfiltered_summary_text(tmp_path, ending):
    (tmp_path / "A.py").write_text("pass")
    remaining = 300
    streaming = asyncio.Event()

    class TimedRead(ReadTool):
        async def execute(self, **kwargs):
            nonlocal remaining
            result = await super().execute(**kwargs)
            remaining = 40
            return result

    class Stream(Reviewer):
        async def generate_stream(self, **kwargs):
            if not self.requests:
                async for event in super().generate_stream(**kwargs):
                    yield event
                return
            yield StreamEvent(type="thinking", delta="PRIVATE")
            yield StreamEvent(type="text", delta="Found a guard issue. ")
            yield StreamEvent(type="text", delta="Review pending.")
            streaming.set()
            if ending == "filter_error":
                raise RuntimeError("content_filter")
            if ending == "provider_error":
                raise RuntimeError("service overloaded")
            if ending == "filtered":
                yield StreamEvent(type="finish", finish_reason="content_filter")
            elif ending == "provider_stale":
                yield StreamEvent(type="finish", finish_reason=ending)
            elif ending == "timeout":
                await asyncio.Event().wait()

    child = SubAgentTool(llm=Stream(), parent_tools={"read_file": TimedRead(str(tmp_path))},
                         workspace_dir=str(tmp_path), thinking_enabled=True)
    window = ParallelToolWindow(lambda: remaining, 50, 300)
    task = asyncio.create_task(child.execute(task="Review", _context=ToolInvocationContext(parallel_window=window)))
    try:
        await asyncio.wait_for(streaming.wait(), 5)
        if ending != "timeout":
            result = await asyncio.wait_for(task, 5)
            assert not result.success and not result.persistence_content
            if ending in ("eof", "provider_stale", "provider_error"):
                assert result.raw_output["code"] == "SUB_AGENT_WRAPUP"
                assert result.raw_output["partial_answer"] == "Found a guard issue. Review pending."
                assert "PRIVATE" not in result.error
        else:
            remaining = 0
    finally:
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    timeout = window.timeout_result(True)
    assert "PRIVATE" not in timeout.error
    if ending in ("filtered", "filter_error"):
        assert "partial_answer" not in timeout.raw_output
    else:
        assert timeout.raw_output["partial_answer"] == "Found a guard issue. Review pending."


@pytest.mark.asyncio
@pytest.mark.parametrize("finish", [
    "length", "max_tokens", "eof", "disconnect", "empty_disconnect", "exception_only",
    "provider_stale", "stall", "mid_sentence", "provider_error",
])
async def test_parent_gets_visible_handoff_instead_of_just_the_continuation(tmp_path, finish, monkeypatch):
    from box_agent.retry import StreamInterrupted

    (tmp_path / "A.py").write_text("pass")
    if finish == "stall":
        monkeypatch.setenv("BOX_AGENT_PROVIDER_STALE_SECONDS", "0.2")
    finding = "B.py:17 missing a lock."
    text = finding + " details" * 400 + "C.py pending."
    if finish == "mid_sentence":
        text += " The remaining risk appears when the second writer"

    class InterruptedReview(Reviewer):
        async def generate_stream(self, *, max_output_tokens=None, **kwargs):
            if not self.requests:
                async for part in super().generate_stream(max_output_tokens=max_output_tokens, **kwargs):
                    yield part
                return
            self.requests.append((kwargs["thinking_enabled"], max_output_tokens, bool(kwargs["tools"])))
            if len(self.requests) > 2:
                yield StreamEvent(type="text", delta="End of review.")
                yield StreamEvent(type="finish", finish_reason="stop")
                return
            yield StreamEvent(type="thinking", delta="PRIVATE")
            if finish == "exception_only":
                raise StreamInterrupted(ConnectionError(), partial_text=text, partial_thinking="PRIVATE")
            if finish == "provider_error":
                yield StreamEvent(type="text", delta=finding)
                yield StreamEvent(type="text", delta=text[len(finding):])
                raise RuntimeError("provider stream failed")
            yield StreamEvent(type="text", delta=text)
            if finish == "mid_sentence":
                yield StreamEvent(type="finish", finish_reason="stop")
                return
            if finish == "stall":
                await asyncio.sleep(1)
            if finish in ("disconnect", "empty_disconnect"):
                partial = text if finish == "disconnect" else ""
                raise StreamInterrupted(ConnectionError(), partial_text=partial, partial_thinking="PRIVATE")
            if finish != "eof":
                yield StreamEvent(type="finish", finish_reason=finish)

    class Parent:
        max_output_tokens = 100_000
        received = None

        async def generate_stream(self, *, messages, **kwargs):
            if self.received is None and not any(m.tool_call_id == "review" for m in messages):
                yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                    invoke("review", "sub_agent", task="Review A.py"),
                ])
                return
            self.received = next(m.content for m in messages if m.tool_call_id == "review")
            yield StreamEvent(type="text", delta="Verify the partial findings.")
            yield StreamEvent(type="finish", finish_reason="stop")

    llm = InterruptedReview()
    child = SubAgentTool(llm=llm, parent_tools={"read_file": ReadTool(str(tmp_path))},
                         workspace_dir=str(tmp_path), thinking_enabled=True)
    parent = Parent()
    events = [event async for event in run_agent_loop(
        llm=parent, tools={"sub_agent": child}, workspace_dir=str(tmp_path),
        messages=[Message(role="user", content="Delegate")], max_delegated_tool_calls=1,
        max_steps=5, tool_result_storage=ToolResultStorage(tmp_path / "results"), session_id="top",
    )]
    receipt = next(e for e in events if isinstance(e, ToolCallResult) and e.tool_call_id == "review")
    assert not receipt.success
    assert finding in parent.received and "PRIVATE" not in parent.received
    assert "SUB_AGENT_WRAPUP" in parent.received
    assert events[-1].final_content == "Verify the partial findings."
    assert llm.requests == [(True, 100_000, True), (False, 32_768, False)]
    saved = Path(parent.received.split("Full output saved to: ", 1)[1].splitlines()[0])
    assert json.loads(saved.read_text())["partial_answer"] == text


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [None, "stop", "mid_sentence", "content_filter"])
async def test_wire_handoff_requires_an_upstream_finish_reason(tmp_path, reason):
    import httpx

    from tests.test_reasoning_disabled_policy import wire_client

    (tmp_path / "A.py").write_text("pass")
    answer = "B.py:17 needs a lock because " + "details " * 120 + "the writer"
    if reason == "stop":
        answer += " can race."

    def respond(params):
        first = len(calls) == 1
        delta = {"content": answer}
        if first:
            delta = {"tool_calls": [{
                "index": 0, "id": "read", "type": "function",
                "function": {"name": "read_file", "arguments": json.dumps({"path": "A.py"})},
            }]}
        upstream = "stop" if reason == "mid_sentence" else reason
        choice = {"index": 0, "finish_reason": "tool_calls" if first else upstream, "delta": delta}
        data = {"id": "response", "created": 1, "model": params["model"],
                "object": "chat.completion.chunk", "choices": [choice]}
        end = "data: [DONE]\n\n" if choice["finish_reason"] else ""
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              text="data: " + json.dumps(data) + "\n\n" + end)

    async with wire_client(model="sn-kimi-k3-2-flash", respond=respond) as (client, calls):
        child = SubAgentTool(llm=client, parent_tools={"read_file": ReadTool(str(tmp_path))},
                             workspace_dir=str(tmp_path), thinking_enabled=True)
        result = await child.execute(
            task="Review", _context=ToolInvocationContext(child_budgets=(DelegatedBudget(1),)),
        )
    assert len(calls) == 2
    if reason == "stop":
        assert result.success and result.content == answer
    elif reason == "content_filter":
        assert not result.success and answer not in str(result.raw_output)
        assert not result.persistence_content
    else:
        assert not result.success and result.raw_output["code"] == "SUB_AGENT_WRAPUP"
        assert result.raw_output["partial_answer"] == answer


@pytest.mark.asyncio
@pytest.mark.parametrize("reason, budget", [
    (None, 1), ("end_turn", 1), ("max_tokens", 1), (None, 5), ("refusal", 1), ("error", 1),
])
async def test_anthropic_handoff_uses_actual_stream_termination(tmp_path, reason, budget):
    import anthropic
    import httpx

    from box_agent.llm.anthropic_client import AnthropicClient

    (tmp_path / "A.py").write_text("pass")
    calls = []
    answer = "B.py:17 has a race when the reader"

    def respond(request):
        calls.append(json.loads(request.content))
        first = len(calls) == 1
        message = {"id": "test", "model": "claude-test", "type": "message", "role": "assistant",
                   "content": [], "stop_reason": None, "stop_sequence": None,
                   "usage": {"input_tokens": 10, "output_tokens": 1}}
        block = {"type": "text", "text": ""}
        delta = {"type": "text_delta", "text": answer}
        if first:
            block = {"type": "tool_use", "id": "read", "name": "read_file", "input": {}}
            delta = {"type": "input_json_delta", "partial_json": json.dumps({"path": "A.py"})}
        frames = [
            {"type": "message_start", "message": message},
            {"type": "content_block_start", "index": 0, "content_block": block},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
        ]
        if not first and reason == "error":
            frames.append({"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}})
        elif first or reason:
            frames += [
                {"type": "message_delta", "delta": {"stop_reason": "tool_use" if first else reason,
                                                    "stop_sequence": None}, "usage": {"output_tokens": 10}},
                {"type": "message_stop"},
            ]
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text="".join(
            f"event: {frame['type']}\ndata: {json.dumps(frame)}\n\n" for frame in frames
        ))

    client = AnthropicClient(api_key="test", api_base="https://example.test", model="claude-test",
                             max_output_tokens=100_000)
    await client.client.close()
    client.client = anthropic.AsyncAnthropic(
        api_key="test", base_url=client.api_base, max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    )
    try:
        child = SubAgentTool(llm=client, parent_tools={"read_file": ReadTool(str(tmp_path))},
                             workspace_dir=str(tmp_path), thinking_enabled=True)
        result = await child.execute(
            task="Review", _context=ToolInvocationContext(child_budgets=(DelegatedBudget(budget),)),
        )
    finally:
        await client.client.close()
    assert len(calls) == 2
    if budget > 1:
        assert calls[-1].get("tools") and result.success and result.content == answer
        return
    assert not calls[-1].get("tools") and calls[-1]["max_tokens"] == 32_768
    if reason == "end_turn":
        assert result.success and result.content == answer
    elif reason == "refusal":
        assert not result.success and not result.persistence_content
        assert answer not in str(result.raw_output) and answer not in result.error
    else:
        if reason == "error":
            assert result.raw_output["error_category"]
        assert not result.success and result.raw_output["code"] == "SUB_AGENT_WRAPUP"
        assert result.raw_output["partial_answer"] == answer


@pytest.mark.asyncio
async def test_handoff_eof_before_text_keeps_prior_checkpoint(tmp_path):
    (tmp_path / "A.py").write_text("pass")

    class EmptyStream(Reviewer):
        async def generate_stream(self, **kwargs):
            if self.requests:
                yield StreamEvent(type="thinking", delta="PRIVATE")
                return
            async for part in super().generate_stream(**kwargs):
                yield part

    child = SubAgentTool(llm=EmptyStream(), parent_tools={"read_file": ReadTool(str(tmp_path))},
                         workspace_dir=str(tmp_path), thinking_enabled=True)
    result = await child.execute(
        task="Review", _context=ToolInvocationContext(child_budgets=(DelegatedBudget(1),)),
    )
    assert not result.success and result.raw_output["code"] == "SUB_AGENT_WRAPUP"
    assert result.raw_output["checkpoints"] == ["A.py:12 has a missing guard."]
    assert "PRIVATE" not in result.error and "partial_answer" not in result.raw_output
