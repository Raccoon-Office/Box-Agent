"""A failed child resource cleanup remains retryable by its original owner."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from box_agent.acp import BoxACPAgent, _RetiredCleanup
from box_agent.run_control import RunControl
from box_agent.tools.base import ToolResult, bind_tool_cancellation
from box_agent.tools.sub_agent_tool import SubAgentTool
from box_agent.tools.jupyter_tool import JupyterSandboxTool


async def make_failed_child(monkeypatch):
    from box_agent.tools import mcp_loader

    close = AsyncMock(side_effect=[OSError("temporary child browser close failure"), True])
    monkeypatch.setattr(mcp_loader, "get_playwright_session_pool", lambda: None)
    monkeypatch.setattr(mcp_loader, "close_browser_session", close)
    child = SubAgentTool(llm=None, parent_tools={})
    child._run_general_loop = AsyncMock(return_value=ToolResult(success=True, content="done"))
    original = RunControl()
    with bind_tool_cancellation(lambda: False, original):
        with pytest.raises(OSError, match="temporary child"):
            await child.execute(task="Inspect the input", required_tools=[])
    assert original.cleanup_failed
    return child, original, close


@pytest.mark.asyncio
async def test_child_cleanup_retry_clears_only_the_captured_run_failure(monkeypatch):
    child, original, close = await make_failed_child(monkeypatch)
    replacement = RunControl()
    with bind_tool_cancellation(lambda: False, replacement):
        await child.shutdown_owned_resources()
    assert close.await_count == 2
    assert original.cleanup_confirmed
    assert replacement.cleanup_confirmed
    await child.shutdown_owned_resources()
    assert close.await_count == 2


@pytest.mark.asyncio
async def test_acp_retirement_retries_failed_child_cleanup_and_reports_confirmation(monkeypatch):
    child, control, close = await make_failed_child(monkeypatch)
    monkeypatch.setattr("box_agent.acp.get_playwright_session_pool", lambda: None)
    host = object.__new__(BoxACPAgent)
    host._conn = SimpleNamespace(session_update=AsyncMock())
    host._mcp_apps = SimpleNamespace(detach_session=lambda _: AsyncMock())
    host._cancelled_session_cleanup = set()
    host._cancelled_resource_tasks = set()
    host._cancelled_cleanup_retries = {}
    host._closing = False
    host._failed_cancelled_cleanup = {}
    host._retain_failed_cancelled_cleanup = lambda key, callback: host._failed_cancelled_cleanup.update({key: callback})
    state = SimpleNamespace(aclose=AsyncMock(), agent=SimpleNamespace(tools={"sub_agent": child}))
    host._retired_cleanups = {("old-session", "old-turn"): _RetiredCleanup(state, ("tenant", "user"))}
    finish = host._prepare_cancelled_resource_cleanup("old-session", state, "old-turn", control)
    await asyncio.wait_for(finish(), 1)
    assert close.await_count == 2
    assert control.cleanup_confirmed
    host._conn.session_update.assert_awaited_once()
    assert host._conn.session_update.call_args.kwargs["update"].field_meta == {
        "turn_id": "old-turn", "cleanup_complete": True,
    }


@pytest.mark.asyncio
async def test_child_retry_captures_old_browser_and_skips_already_closed_kernel(monkeypatch, tmp_path):
    from box_agent.tools import mcp_loader

    old_close = AsyncMock(side_effect=[OSError("old browser close failed"), None])
    replacement_close = AsyncMock()
    live = {"close": old_close}

    def detach(key):
        captured = live["close"]
        live["close"] = replacement_close
        return captured

    pool = SimpleNamespace(detach=detach)
    monkeypatch.setattr(mcp_loader, "get_playwright_session_pool", lambda: pool)
    close_by_key = AsyncMock()
    monkeypatch.setattr(mcp_loader, "close_browser_session", close_by_key)
    parent = JupyterSandboxTool(workspace_dir=str(tmp_path), process_owner_id="parent")
    child = SubAgentTool(llm=None, parent_tools={"execute_code": parent})
    close_kernel = AsyncMock()

    async def run(**kwargs):
        kwargs["child_tools"]["execute_code"].shutdown_owned_sessions = close_kernel
        return ToolResult(success=True, content="done")

    child._run_general_loop = run
    control = RunControl()
    with bind_tool_cancellation(lambda: False, control):
        with pytest.raises(OSError, match="old browser"):
            await child.execute(task="Run Python", required_tools=["execute_code"])
    await child.shutdown_owned_resources()
    assert old_close.await_count == 2
    close_kernel.assert_awaited_once()
    replacement_close.assert_not_awaited()
    close_by_key.assert_not_awaited()
    assert control.cleanup_confirmed


@pytest.mark.asyncio
async def test_retirement_started_before_child_finally_keeps_cleanup_handle(monkeypatch):
    from box_agent.tools import mcp_loader

    child = SubAgentTool(llm=None, parent_tools={})
    running, finish = asyncio.Event(), asyncio.Event()
    close = AsyncMock(side_effect=[OSError("first close failed"), None])
    monkeypatch.setattr(mcp_loader, "get_playwright_session_pool", lambda: None)
    monkeypatch.setattr(mcp_loader, "close_browser_session", close)

    async def run(**kwargs):
        running.set()
        await finish.wait()
        return ToolResult(success=True, content="done")

    child._run_general_loop = run
    control = RunControl()
    with bind_tool_cancellation(lambda: False, control):
        execution = asyncio.create_task(child.execute(task="Inspect input", required_tools=[]))
    await running.wait()
    retirement = asyncio.create_task(child.shutdown_owned_resources())
    await asyncio.sleep(0)
    assert not retirement.done()
    finish.set()
    try:
        results = await asyncio.wait_for(asyncio.gather(execution, retirement, return_exceptions=True), 1)
        assert any(isinstance(result, OSError) for result in results)
        await child.shutdown_owned_resources()
        assert close.await_count == 2
        assert control.cleanup_confirmed
    finally:
        finish.set()
        execution.cancel()
        retirement.cancel()
        await asyncio.gather(execution, retirement, return_exceptions=True)
