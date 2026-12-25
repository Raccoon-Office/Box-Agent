"""Retired resources gate only their own session until cleanup succeeds."""

import asyncio

import pytest
from acp import RequestError

from box_agent.run_control import RunControl
from tests.test_acp_cancel_recovery import prompt
from tests.test_acp_history_edit import CaptureLLM, adapter


@pytest.mark.asyncio
@pytest.mark.parametrize("unrelated_failure", [False, True])
async def test_successful_retirement_retry_clears_only_its_resource_failure(
    tmp_path, monkeypatch, unrelated_failure,
):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    host = adapter(tmp_path, CaptureLLM())
    updates = []

    async def capture(**kwargs):
        updates.append(kwargs)

    host._conn.session_update = capture
    try:
        a = await host.new_session(str(tmp_path), session_id="a")
        await prompt(host, a, "original", "old-turn")
        old = host._sessions[a.session_id]
        old.cancelled = True
        control = old.run_handle._control = RunControl()
        if unrelated_failure:
            control.mark_cleanup_failed()
        close = old.aclose
        attempts = 0

        async def fail_once():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError("temporary close failure")
            await close()

        monkeypatch.setattr(old, "aclose", fail_once)
        updates.clear()
        host._start_cancelled_retirement(a.session_id, old)
        await host._wait_for_retirement(a.session_id)
        await asyncio.wait_for(asyncio.gather(*tuple(host._cancelled_session_cleanup)), 2)
        assert control.cleanup_failed
        assert id(old) in host._failed_cancelled_cleanup
        assert not any(item["update"].field_meta.get("cleanup_complete") for item in updates)
        assert any(item["update"].field_meta.get("cleanup_failed") for item in updates)
        await asyncio.wait_for(host._failed_cancelled_cleanup[id(old)](), 2)
        assert attempts == 2
        assert control.cleanup_failed is unrelated_failure
        notices = [item for item in updates if item["update"].field_meta.get("cleanup_complete")]
        if unrelated_failure:
            assert notices == []
            with pytest.raises(RequestError) as error:
                await prompt(host, a, "blocked", "next-turn")
            assert error.value.data["code"] == "SESSION_BUSY"
        else:
            assert id(old) not in host._failed_cancelled_cleanup
            assert len(notices) == 1
            assert notices[0]["update"].field_meta["turnId"] == "old-turn"
            assert (await prompt(host, a, "continued", "next-turn")).stop_reason == "end_turn"
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("resource", ["browser", "mcp_app"])
async def test_slow_retired_resource_blocks_only_same_session(
    tmp_path, monkeypatch, resource,
):
    from box_agent.acp.mcp_apps import _Interaction
    from box_agent.tools.playwright_session_pool import PlaywrightSessionPool
    from tests.test_playwright_session_pool import FakeFactory

    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    host = adapter(tmp_path, CaptureLLM())
    pool = PlaywrightSessionPool(FakeFactory(), idle_timeout=0)
    monkeypatch.setattr("box_agent.acp.get_playwright_session_pool", lambda: pool)
    entered, stopping, release = (asyncio.Event() for _ in range(3))
    running = None
    try:
        a = await host.new_session(str(tmp_path), session_id="a")
        b = await host.new_session(str(tmp_path), session_id="b")
        await prompt(host, a, "original", "old-turn")
        old = host._sessions[a.session_id]
        old.cancelled = True
        control = old.run_handle._control = RunControl()

        async def hold_after_cancel():
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                stopping.set()
                await release.wait()

        async def browser_call():
            async with pool.lease(a.session_id):
                await hold_after_cancel()

        running = asyncio.create_task(browser_call() if resource == "browser" else hold_after_cancel())
        await asyncio.wait_for(entered.wait(), 2)
        if resource == "mcp_app":
            interaction = _Interaction("old", cancellable=True, cancel_requested=True)
            interaction.task = running
            host._mcp_apps._interactions[(a.session_id, "interaction")] = interaction
        running.cancel()
        control.retain_cleanup_task(running)
        await asyncio.wait_for(stopping.wait(), 1)
        following = asyncio.create_task(prompt(host, a, "continue A", "a-next"))
        assert (await asyncio.wait_for(prompt(host, b, "continue B", "b-next"), 2)).stop_reason == "end_turn"
        assert not running.done() and not following.done()
        release.set()
        assert (await asyncio.wait_for(following, 2)).stop_reason == "end_turn"
        assert host._sessions[a.session_id] is not old
        async with pool.lease(a.session_id) as replacement_browser:
            assert not replacement_browser.closed
        await asyncio.wait_for(asyncio.gather(*tuple(host._cancelled_session_cleanup)), 2)
        assert await pool.resolve(a.session_id) is replacement_browser
        assert not replacement_browser.closed
        assert (await prompt(host, a, "still usable", "a-last")).stop_reason == "end_turn"
    finally:
        release.set()
        if running is not None:
            await asyncio.gather(running, return_exceptions=True)
        await host.aclose()
        await pool.close_all(final=True)


@pytest.mark.asyncio
async def test_cancelled_cleanup_waiter_does_not_strand_resource_completion(tmp_path, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    host = adapter(tmp_path, CaptureLLM())
    entered, release = asyncio.Event(), asyncio.Event()
    try:
        a = await host.new_session(str(tmp_path), session_id="a")
        await prompt(host, a, "original", "old-turn")
        old = host._sessions[a.session_id]
        old.cancelled = True
        control = old.run_handle._control = RunControl()
        close = old.aclose

        async def slow_close():
            entered.set()
            await release.wait()
            await close()

        monkeypatch.setattr(old, "aclose", slow_close)
        host._start_cancelled_retirement(a.session_id, old)
        await host._wait_for_retirement(a.session_id)
        await asyncio.wait_for(entered.wait(), 2)
        waiter = next(task for task in host._cancelled_session_cleanup
                      if task.get_name() == "acp-cancelled-session-cleanup")
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
        following = asyncio.create_task(prompt(host, a, "continue", "next-turn"))
        assert not (await asyncio.wait({following}, timeout=0.05))[0]
        release.set()
        assert (await asyncio.wait_for(following, 2)).stop_reason == "end_turn"
        await asyncio.wait_for(asyncio.gather(*tuple(host._cancelled_session_cleanup)), 2)
        assert control.cleanup_confirmed
        assert id(old) not in host._failed_cancelled_cleanup
    finally:
        release.set()
        await host.aclose()
