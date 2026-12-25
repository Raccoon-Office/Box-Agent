"""Cancelled resources are retried without waiting for another user prompt."""

import asyncio

import pytest
from acp import RequestError

from box_agent.run_control import RunControl
from box_agent.tools.playwright_session_pool import PlaywrightSessionPool
from tests.test_acp_cancel_recovery import prompt
from tests.test_acp_history_edit import CaptureLLM, adapter
from tests.test_playwright_session_pool import FakeFactory


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_by_prompt", [False, True])
async def test_history_seal_retry_keeps_original_detached_browser(tmp_path, monkeypatch, retry_by_prompt):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    monkeypatch.setattr("box_agent.acp._CANCELLED_CLEANUP_RETRY_DELAYS",
                        (10,) if retry_by_prompt else (0.01, 0.01, 0.01))
    host = adapter(tmp_path, CaptureLLM())
    factory = FakeFactory()
    pool = PlaywrightSessionPool(factory, idle_timeout=0)
    monkeypatch.setattr("box_agent.acp.get_playwright_session_pool", lambda: pool)
    notices = []
    confirmed = asyncio.Event()

    async def capture(**kwargs):
        if kwargs["update"].field_meta.get("cleanup_complete"):
            notices.append(kwargs)
            confirmed.set()

    host._conn.session_update = capture
    try:
        a = await host.new_session(str(tmp_path), session_id="a")
        b = await host.new_session(str(tmp_path), session_id="b")
        await prompt(host, a, "original", "old-turn")
        old = host._sessions[a.session_id]
        old.cancelled = True
        control = old.run_handle._control = RunControl()
        old_browser = await pool.resolve(a.session_id)
        close = old.agent.session_log.close
        attempts = 0

        def fail_seal_once():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError("temporary history close failure")
            close()

        monkeypatch.setattr(old.agent.session_log, "close", fail_seal_once)
        host._start_cancelled_retirement(a.session_id, old)
        with pytest.raises(OSError, match="temporary history"):
            await host._wait_for_retirement(a.session_id)
        assert not old_browser.closed
        assert control.needs_runtime_replacement
        assert not notices
        # Even if a replacement appears under the same key before retirement
        # retries, the saved callback must close only the original instance.
        replacement = await pool.resolve(a.session_id)
        assert replacement is not old_browser
        assert (await prompt(host, b, "peer", "b-turn")).stop_reason == "end_turn"
        if retry_by_prompt:
            assert (await prompt(host, a, "continue", "a-next")).stop_reason == "end_turn"
        await asyncio.wait_for(confirmed.wait(), 2)
        assert attempts == 2
        assert old_browser.closed
        assert not replacement.closed
        assert await pool.resolve(a.session_id) is replacement
        assert control.cleanup_confirmed
        assert id(old) not in host._failed_cancelled_cleanup
        assert len(notices) == 1
        assert notices[0]["update"].field_meta["turnId"] == "old-turn"
        assert (await prompt(host, a, "after cleanup", "a-last")).stop_reason == "end_turn"
    finally:
        await host.aclose()
        await pool.close_all(final=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("always_fail", [False, True])
async def test_background_cleanup_retries_are_bounded_and_do_not_block_peers(tmp_path, monkeypatch, always_fail):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    monkeypatch.setattr("box_agent.acp._CANCELLED_CLEANUP_RETRY_DELAYS", (0.01, 0.01, 0.01))
    host = adapter(tmp_path, CaptureLLM())
    notices = []
    teardown = False

    async def capture(**kwargs):
        if kwargs["update"].field_meta.get("cleanup_complete"):
            notices.append(kwargs)

    host._conn.session_update = capture
    try:
        a = await host.new_session(str(tmp_path), session_id="a")
        b = await host.new_session(str(tmp_path), session_id="b")
        await prompt(host, a, "original", "old-turn")
        old = host._sessions[a.session_id]
        old.cancelled = True
        control = old.run_handle._control = RunControl()
        close = old.aclose
        attempts = 0

        async def unreliable_close():
            nonlocal attempts
            attempts += 1
            if not teardown and (always_fail or attempts == 1):
                raise OSError("temporary resource close failure")
            await close()

        monkeypatch.setattr(old, "aclose", unreliable_close)
        host._start_cancelled_retirement(a.session_id, old)
        await host._wait_for_retirement(a.session_id)
        await asyncio.wait_for(asyncio.gather(*tuple(host._cancelled_session_cleanup)), 2)
        assert attempts == 1
        retries = host._cancelled_cleanup_retries[id(old)]
        assert (await prompt(host, b, "peer", "b-turn")).stop_reason == "end_turn"
        # No follow-up from A is needed to retry and confirm cleanup.
        await asyncio.wait_for(asyncio.shield(retries), 2)
        assert attempts == (4 if always_fail else 2)
        assert control.cleanup_confirmed is not always_fail
        assert bool(notices) is not always_fail
        assert (id(old) in host._failed_cancelled_cleanup) is always_fail
        if always_fail:
            with pytest.raises(RequestError) as error:
                await prompt(host, a, "continue A", "a-next")
            assert error.value.data["code"] == "SESSION_BUSY"
        else:
            assert (await prompt(host, a, "continue A", "a-next")).stop_reason == "end_turn"
        assert (await prompt(host, b, "continue B", "b-next")).stop_reason == "end_turn"
        await asyncio.sleep(0.05)
        assert attempts == (4 if always_fail else 2), "Exhausted retries must not restart on chat activity"
        if not always_fail:
            assert len(notices) == 1
            assert notices[0]["update"].field_meta["turnId"] == "old-turn"
    finally:
        teardown = True
        await host.aclose()


@pytest.mark.asyncio
async def test_slow_failed_retry_keeps_remaining_budget_without_blocking_chats(tmp_path, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    monkeypatch.setattr("box_agent.acp._CANCELLED_CLEANUP_RETRY_DELAYS", (0.01, 0.01, 0.01))
    host = adapter(tmp_path, CaptureLLM())
    entered, release, confirmed = (asyncio.Event() for _ in range(3))

    async def capture(**kwargs):
        if kwargs["update"].field_meta.get("cleanup_complete"):
            confirmed.set()

    host._conn.session_update = capture
    try:
        a = await host.new_session(str(tmp_path), session_id="a")
        b = await host.new_session(str(tmp_path), session_id="b")
        await prompt(host, a, "original", "old-turn")
        old = host._sessions[a.session_id]
        old.cancelled = True
        control = old.run_handle._control = RunControl()
        close = old.aclose
        attempts = 0

        async def slow_second_failure():
            nonlocal attempts
            attempts += 1
            if attempts == 2:
                entered.set()
                await release.wait()
            if attempts <= 2:
                raise OSError("slow temporary close failure")
            await close()

        monkeypatch.setattr(old, "aclose", slow_second_failure)
        host._start_cancelled_retirement(a.session_id, old)
        await host._wait_for_retirement(a.session_id)
        await asyncio.wait_for(entered.wait(), 2)
        following = asyncio.create_task(prompt(host, a, "continue A", "a-next"))
        assert (await asyncio.wait_for(prompt(host, b, "continue B", "b-next"), 2)).stop_reason == "end_turn"
        assert not following.done()
        await asyncio.sleep(5.1)  # Exceed the old retry supervisor's wait limit.
        with pytest.raises(RequestError) as error:
            await following
        assert error.value.data["code"] == "SESSION_BUSY"
        assert attempts == 2 and not confirmed.is_set()
        release.set()
        await asyncio.wait_for(confirmed.wait(), 2)
        assert attempts == 3
        assert (await prompt(host, a, "continue A", "a-next")).stop_reason == "end_turn"
        assert control.cleanup_confirmed
        assert id(old) not in host._failed_cancelled_cleanup
    finally:
        release.set()
        await host.aclose()
