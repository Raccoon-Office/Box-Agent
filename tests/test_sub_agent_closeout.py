"""Request-level checks through the real delegated loop and tool engine."""

import json

import pytest

from box_agent.core import run_agent_loop
from box_agent.events import DoneEvent, LLMOutputEvent
from box_agent.schema import Message, StreamEvent
from box_agent.tools.base import ParallelToolWindow, ToolInvocationContext
from box_agent.tools.delegated_budget import DelegatedBudget, bind_budgets
from box_agent.tools.file.read_tool import ReadTool
from box_agent.tools.sub_agent_handoff import SubAgentHandoff
from box_agent.tools.sub_agent_tool import SubAgentTool
from tests.test_sub_agent_handoff import invoke


class Reviewer:
    model = "reviewer"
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
        yield StreamEvent(type="text", delta="A.py:12 needs a guard.")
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
