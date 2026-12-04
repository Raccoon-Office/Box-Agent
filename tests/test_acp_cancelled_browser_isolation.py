"""Cancelling first browser use must release peers before old cleanup finishes."""

import asyncio
from copy import deepcopy

import pytest

from box_agent.schema import FunctionCall, StreamEvent, ToolCall
from box_agent.tools.base import Tool, ToolResult
from box_agent.tools.browser_runtime_scope import current_browser_session_key
from box_agent.tools.playwright_session_pool import PlaywrightSessionPool
from tests.test_acp_cancel_recovery import prompt
from tests.test_acp_history_edit import CaptureLLM, adapter
from tests.test_playwright_session_pool import FakeSession


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["warmup", "initialization"])
async def test_cancelled_browser_releases_peer_without_followup_or_cleanup(tmp_path, monkeypatch, phase):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    warming, stopping, release_call, call_exited, closing, release_close = (
        asyncio.Event() for _ in range(6)
    )
    sessions, navigations = [], []

    class Browser(FakeSession):
        async def call_tool(self, name, arguments=None):
            if (phase == "warmup" and self is sessions[0] and name == "browser_tabs"
                    and arguments == {"action": "list"}):
                warming.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    stopping.set()
                    await release_call.wait()
                    raise
                finally:
                    call_exited.set()
            if name == "browser_navigate":
                assert not self.closed
                navigations.append((current_browser_session_key(), self))
            return await super().call_tool(name, arguments)

    async def factory(stack):
        browser = Browser(f"browser-{len(sessions)}")
        sessions.append(browser)

        async def close():
            if browser is sessions[0]:
                closing.set()
                await release_close.wait()
            browser.closed = True

        stack.push_async_callback(close)
        if phase == "initialization" and browser is sessions[0]:
            warming.set()
            try:
                await release_call.wait()
            finally:
                call_exited.set()
        return browser

    pool = PlaywrightSessionPool(factory, idle_timeout=0)
    monkeypatch.setattr("box_agent.acp.get_playwright_session_pool", lambda: pool)

    class OpenBrowser(Tool):
        name = "fixture_open_browser"
        description = "Open the current session's browser."
        parameters = {"type": "object", "properties": {}}

        async def execute(self):
            try:
                async with pool.lease() as browser:
                    await browser.call_tool("browser_navigate", {"url": "about:blank"})
            except asyncio.CancelledError:
                stopping.set()
                raise
            return ToolResult(success=True, content="browser ready")

    class Model(CaptureLLM):
        async def generate_stream(self, messages, tools=None, **kwargs):
            self.requests.append(deepcopy(messages))
            user_index = max(i for i, message in enumerate(messages)
                             if message.role == "user" and message.source != "runtime")
            if "open-browser" in str(messages[user_index].content) and not any(
                message.role == "tool" for message in messages[user_index + 1:]
            ):
                yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                    ToolCall(id=f"browser-{len(messages)}", type="function", function=FunctionCall(
                        name=OpenBrowser.name, arguments={},
                    )),
                ])
            else:
                yield StreamEvent(type="text", delta="reply")
                yield StreamEvent(type="finish", finish_reason="stop")

    model = Model()
    host = adapter(tmp_path, model)
    host._base_tools = [OpenBrowser()]
    running = None
    peer = None
    try:
        a, b, c = [await host.new_session(str(tmp_path), session_id=key) for key in ("a", "b", "c")]
        running = asyncio.create_task(prompt(host, a, "open-browser A", "a-old"))
        await asyncio.wait_for(warming.wait(), 5)
        await host.cancel(a.session_id, cancelReason="user", turnId="a-old")
        cancelled = await asyncio.wait_for(running, 3)
        await asyncio.wait_for(stopping.wait(), 1)
        assert cancelled.stop_reason == "cancelled"
        assert cancelled.field_meta["cleanup_pending"] is True
        assert not call_exited.is_set()

        # A sends nothing: B must navigate while A's cancellation cleanup is held.
        peer = asyncio.create_task(prompt(host, b, "open-browser B", "b-first"))
        assert (await asyncio.wait_for(prompt(host, c, "plain chat C", "c-first"), 2)).stop_reason == "end_turn"
        assert (await asyncio.wait_for(asyncio.shield(peer), 2)).stop_reason == "end_turn"
        assert not release_call.is_set()
        assert not call_exited.is_set()
        assert any(key == b.session_id for key, _ in navigations)

        # Reusing A's key creates a fresh instance before the old close returns.
        assert (await asyncio.wait_for(prompt(host, a, "open-browser A again", "a-new"), 3)).stop_reason == "end_turn"
        assert any(key == a.session_id for key, _ in navigations), model.requests[-2:]
        replacement = next(browser for key, browser in reversed(navigations) if key == a.session_id)
        peer_browser = next(browser for key, browser in navigations if key == b.session_id)
        assert replacement is not sessions[0]
        assert not replacement.closed
        if phase == "warmup":
            await asyncio.wait_for(closing.wait(), 2)
        release_call.set()
        await asyncio.wait_for(closing.wait(), 2)
        assert not replacement.closed
        release_close.set()
        await asyncio.wait_for(call_exited.wait(), 2)
        await asyncio.wait_for(asyncio.gather(*tuple(host._cancelled_session_cleanup)), 3)
        assert sessions[0].closed
        assert not replacement.closed
        assert not peer_browser.closed
        assert (await prompt(host, a, "open-browser A after cleanup", "a-third")).stop_reason == "end_turn"
        assert (await prompt(host, b, "open-browser B after cleanup", "b-next")).stop_reason == "end_turn"
        assert len(sessions) == 3
    finally:
        release_call.set()
        release_close.set()
        await asyncio.gather(*(task for task in (running, peer) if task is not None), return_exceptions=True)
        await host.aclose()
        await pool.close_all(final=True)
