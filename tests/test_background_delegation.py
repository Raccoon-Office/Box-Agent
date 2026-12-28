"""Opt-in delegation must not change the ordinary child call contract."""
import asyncio
import json
from pathlib import Path

import pytest

from box_agent.tools.background_delegation import TurnJobs
from box_agent.tools.base import ToolResult
from box_agent.tools.sub_agent_tool import SubAgentTool


async def test_wait_any_is_early_drain_is_unique_and_long_results_are_readable():
    jobs = TurnJobs()
    gate = asyncio.Event()

    async def slow(window):
        await gate.wait()
        return ToolResult(success=True, content="slow")

    async def fast(window):
        return ToolResult(success=True, content="early" * 1000 + "tail", raw_output={"tool_calls": 3})

    receipt = json.loads(jobs.start("slow", "a", (), 90, slow).content)
    assert "wait_for='any'" in receipt["next"]
    assert "tool_search" in receipt["next"] and "plugin_delegate" in receipt["next"]
    one = receipt["job"]
    two = json.loads(jobs.start("fast", "b", (), 90, fast).content)["job"]
    assert not jobs.start("same", "b", (), 90, fast).success
    first = await asyncio.wait_for(jobs.wait("any"), 1)
    assert first.raw_output == {"type": "sub_agent_delegation", "tool_calls": 3}
    assert len(first.content) < 1900 and "early" in first.content and "tail" not in first.content
    assert json.loads(first.content)["completed"][0]["job"] == two
    assert not (await TurnJobs().wait(two)).success
    assert "tail" in jobs.read(two, 4900).content
    gate.set()
    second = await jobs.wait("all")
    assert [r["job"] for r in json.loads(second.content)["completed"]] == [one]
    assert not (await jobs.wait("any")).success
    await jobs.close()
    assert not jobs.read(two, 0).success


async def test_overlap_and_shutdown():
    stopped = asyncio.Event()
    jobs = TurnJobs()

    async def running(window):
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    assert jobs.start("a", "1", (Path("/tmp/test/root"),), 30, running).success
    await asyncio.sleep(0)
    assert not jobs.start("b", "2", (Path("/tmp/test/root/child"),), 30, running).success
    await jobs.close()
    assert stopped.is_set()
    assert not jobs.start("late", "3", (), 30, running).success


async def test_deadline_and_cancellation_do_not_end_other_jobs():
    jobs = TurnJobs()
    async def slow(window):
        await asyncio.Event().wait()
    key = json.loads(jobs.start("timed", "1", (), .02, slow).content)["job"]
    other = json.loads(jobs.start("stop", "2", (), 60, slow).content)["job"]
    assert "timeout" in (await jobs.wait(key)).content
    assert "cancelled" in (await jobs.cancel(other)).content
    await jobs.close()


async def test_no_async_schema_or_dispatch_by_default():
    child = SubAgentTool(llm=None, parent_tools={})
    assert "background" not in child.parameters["properties"]
    assert not (await child.invoke({"task": "do", "background": True})).success


async def test_background_wrapup_can_page_through_the_complete_handoff():
    from box_agent.tools.sub_agent_handoff import SubAgentHandoff

    jobs = TurnJobs()
    answer = "review " * 700 + "B.py pending."

    async def review(window):
        return SubAgentHandoff().result("SUB_AGENT_WRAPUP", "incomplete", child_id="child", answer=answer)

    try:
        key = json.loads(jobs.start("review", "a", (), 90, review).content)["job"]
        row = json.loads((await jobs.wait(key)).content)["completed"][0]
        assert not row["success"] and row["read_result"] == key and row["offset"] == 0
        assert "B.py pending." not in row["error"]
        first = json.loads(jobs.read(key, row["offset"]).content)
        last = json.loads(jobs.read(key, first["next_offset"]).content)
        assert last["next_offset"] is None
        assert json.loads(first["text"] + last["text"])["partial_answer"] == answer
    finally:
        await jobs.close()


async def test_background_timeout_points_to_partial_notes_beyond_error_preview():
    from box_agent.tools.sub_agent_handoff import SubAgentHandoff

    jobs = TurnJobs()

    async def review(window):
        notes = SubAgentHandoff(partial_answer="review " * 120 + "B.py pending.")
        window.timeout_result = lambda done: notes.result("SUB_AGENT_TIMEOUT", "timeout", child_id="child")
        await asyncio.Event().wait()

    try:
        key = json.loads(jobs.start("review", "a", (), .05, review).content)["job"]
        row = json.loads((await jobs.wait(key)).content)["completed"][0]
        assert "SUB_AGENT_TIMEOUT" in row["error"] and "B.py pending." not in row["error"]
        page = json.loads(jobs.read(row["read_result"], row["offset"]).content)
        assert not page["success"] and "B.py pending." in page["text"]
    finally:
        await jobs.close()
