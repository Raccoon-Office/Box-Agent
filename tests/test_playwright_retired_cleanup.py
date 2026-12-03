from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from types import SimpleNamespace

import pytest
from anyio import EndOfStream

from box_agent.run_control import RunControl
from box_agent.tools.base import bind_tool_cancellation
from box_agent.tools.playwright_session_pool import (
    BrowserSessionExpiredError,
    PlaywrightSessionPool,
)


class Browser:
    def __init__(self):
        self.closed = False
        self.actions = []

    async def call_tool(self, name, arguments=None):
        assert not self.closed
        self.actions.append((name, arguments))
        return SimpleNamespace(isError=arguments == {"action": "close"})


class Factory:
    def __init__(self):
        self.created = []

    async def __call__(self, stack: AsyncExitStack):
        browser = Browser()
        self.created.append(browser)

        async def close():
            browser.closed = True

        stack.push_async_callback(close)
        return browser


async def use(pool, key):
    async with pool.lease(key) as browser:
        await browser.call_tool("browser_navigate", {"url": "about:blank"})
        return browser


async def test_stuck_old_call_and_cleanup_leave_new_a_and_b_usable(monkeypatch):
    factory = Factory()
    pool = PlaywrightSessionPool(factory, idle_timeout=0)
    entered, release_call = asyncio.Event(), asyncio.Event()
    cleaning, release_cleanup = asyncio.Event(), asyncio.Event()
    original_close = pool._close_tabs

    async def old_call():
        async with pool.lease("A"):
            entered.set()
            await release_call.wait()
            raise EndOfStream()

    old_task = asyncio.create_task(old_call())
    await entered.wait()
    old_browser = factory.created[0]
    # These operations already refer to A's old lock before its retirement.
    queued_call = asyncio.create_task(use(pool, "A"))
    queued_close = asyncio.create_task(pool.close("A"))
    await asyncio.sleep(0)

    async def close_tabs(client):
        if client.session is old_browser:
            cleaning.set()
            await release_cleanup.wait()
        await original_close(client)

    monkeypatch.setattr(pool, "_close_tabs", close_tabs)
    cleanup = pool.detach("A")
    assert cleanup is not None
    cleanup_task = asyncio.create_task(cleanup())
    await cleaning.wait()
    try:
        fresh, other = await asyncio.wait_for(
            asyncio.gather(use(pool, "A"), use(pool, "B")), timeout=1,
        )
        assert fresh is not old_browser and other is not fresh
        assert not old_task.done() and not cleanup_task.done()
        release_call.set()
        release_cleanup.set()
        await cleanup_task
        with pytest.raises(BrowserSessionExpiredError):
            await old_task
        with pytest.raises(BrowserSessionExpiredError):
            await queued_call
        assert await queued_close is False
        assert old_browser.closed
        assert await use(pool, "A") is fresh and not fresh.closed
        assert await use(pool, "B") is other and not other.closed
    finally:
        release_call.set()
        release_cleanup.set()
        await asyncio.gather(old_task, queued_call, queued_close, cleanup_task, return_exceptions=True)
        await pool.close_all(final=True)


async def test_late_initialization_cannot_publish_over_replacement():
    factory = Factory()
    creating, release = asyncio.Event(), asyncio.Event()

    async def slow_first(stack):
        browser = await factory(stack)
        if len(factory.created) == 1:
            creating.set()
            await release.wait()
        return browser

    pool = PlaywrightSessionPool(slow_first, idle_timeout=0)
    old_task = asyncio.create_task(use(pool, "A"))
    await creating.wait()
    cleanup = pool.detach("A")
    assert cleanup is not None
    cleanup_task = asyncio.create_task(cleanup())
    try:
        fresh, other = await asyncio.wait_for(
            asyncio.gather(use(pool, "A"), use(pool, "B")), timeout=1,
        )
        assert not old_task.done() and not cleanup_task.done()
        release.set()
        with pytest.raises(BrowserSessionExpiredError):
            await old_task
        await cleanup_task
        assert factory.created[0].closed
        assert await use(pool, "A") is fresh and not fresh.closed
        assert await use(pool, "B") is other and not other.closed
    finally:
        release.set()
        await asyncio.gather(old_task, cleanup_task, return_exceptions=True)
        await pool.close_all(final=True)


async def test_retired_warmup_does_not_hold_new_or_already_waiting_session():
    factory = Factory()
    warming, release = asyncio.Event(), asyncio.Event()

    async def slow_first(stack):
        browser = await factory(stack)
        if len(factory.created) == 1:
            original = browser.call_tool

            async def call(name, arguments=None):
                if arguments == {"action": "list"}:
                    warming.set()
                    await release.wait()
                return await original(name, arguments)

            browser.call_tool = call
        return browser

    pool = PlaywrightSessionPool(slow_first, idle_timeout=0)
    old_task = asyncio.create_task(use(pool, "A"))
    await warming.wait()
    other_task = asyncio.create_task(use(pool, "B"))
    await asyncio.sleep(0)
    cleanup = pool.detach("A")
    assert cleanup is not None
    try:
        fresh, other = await asyncio.wait_for(
            asyncio.gather(use(pool, "A"), other_task), timeout=1,
        )
        assert not old_task.done()
        release.set()
        with pytest.raises(BrowserSessionExpiredError):
            await old_task
        await cleanup()
        assert await use(pool, "A") is fresh and not fresh.closed
        assert await use(pool, "B") is other and not other.closed
    finally:
        release.set()
        await asyncio.gather(old_task, other_task, return_exceptions=True)
        await pool.close_all(final=True)


async def test_failed_retired_cleanup_can_retry_only_the_captured_browser(monkeypatch):
    factory = Factory()
    pool = PlaywrightSessionPool(factory, idle_timeout=0)
    old = await use(pool, "A")
    cleanup = pool.detach("A")
    assert cleanup is not None
    fresh = await use(pool, "A")
    original_close = pool._close_tabs
    attempted = []

    async def fail_once(client):
        attempted.append(client.session)
        if len(attempted) == 1:
            raise RuntimeError("old tab cleanup unavailable")
        await original_close(client)

    monkeypatch.setattr(pool, "_close_tabs", fail_once)
    try:
        with pytest.raises(RuntimeError, match="unavailable"):
            await cleanup()
        assert not old.closed
        assert await use(pool, "A") is fresh and not fresh.closed
        await cleanup()
        await cleanup()  # successful cleanup is idempotent
        assert attempted == [old, old]
        assert old.closed and not fresh.closed
        assert await use(pool, "A") is fresh
    finally:
        await pool.close_all(final=True)


async def test_old_mode_switch_failure_cannot_close_replacement(monkeypatch):
    from box_agent.tools.browser_runtime_scope import reset_browser_session_key, set_browser_session_key

    factory = Factory()
    pool = PlaywrightSessionPool(factory, mode_factory=lambda stack, mode: factory(stack), idle_timeout=0)
    entered, release = asyncio.Event(), asyncio.Event()
    token = set_browser_session_key("A")
    old = await use(pool, "A")
    original = old.call_tool

    async def delayed_list(name, arguments=None):
        if arguments == {"action": "list"}:
            entered.set()
            await release.wait()
            raise RuntimeError("old mode verification failed")
        return await original(name, arguments)

    monkeypatch.setattr(old, "call_tool", delayed_list)
    task = asyncio.create_task(pool.set_browser_mode("headless"))
    await entered.wait()
    cleanup = pool.detach("A")
    try:
        fresh = await asyncio.wait_for(use(pool, "A"), timeout=1)
        release.set()
        with pytest.raises(RuntimeError, match="verification failed"):
            await task
        await cleanup()
        assert old.closed and not fresh.closed
        assert await use(pool, "A") is fresh
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        reset_browser_session_key(token)
        await pool.close_all(final=True)


async def test_cancelled_initialization_stays_pending_until_its_transport_closes():
    factory = Factory()
    creating, release = asyncio.Event(), asyncio.Event()

    async def slow_first(stack):
        browser = await factory(stack)
        if len(factory.created) == 1:
            creating.set()
            await release.wait()
        return browser

    pool = PlaywrightSessionPool(slow_first, idle_timeout=0)
    control = RunControl()
    with bind_tool_cancellation(lambda: control.cancelled, control):
        old_task = asyncio.create_task(use(pool, "A"))
    try:
        await asyncio.wait_for(creating.wait(), 1)
        control.request_cancel()
        old_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await old_task

        assert not factory.created[0].closed
        assert control.has_pending_cleanup
        assert control.needs_runtime_replacement
        fresh, other = await asyncio.wait_for(
            asyncio.gather(use(pool, "A"), use(pool, "B")), timeout=1,
        )
        assert fresh is not factory.created[0] and other is not fresh
        assert not control.cleanup_confirmed

        release.set()
        assert await control.wait_cleanup(timeout=1)
        assert control.cleanup_confirmed
        assert factory.created[0].closed
        assert await use(pool, "A") is fresh and not fresh.closed
        assert await use(pool, "B") is other and not other.closed
    finally:
        release.set()
        await asyncio.gather(old_task, return_exceptions=True)
        await pool.close_all(final=True)


async def test_failed_initialization_cleanup_can_retry_only_its_original_client(monkeypatch):
    factory = Factory()
    creating, release = asyncio.Event(), asyncio.Event()

    async def slow_first(stack):
        browser = await factory(stack)
        if len(factory.created) == 1:
            creating.set()
            await release.wait()
        return browser

    pool = PlaywrightSessionPool(slow_first, idle_timeout=0)
    original_close = pool._close_transport
    attempts = 0

    async def fail_first(client):
        nonlocal attempts
        if client.key == "A" and client.session is None:
            attempts += 1
            if attempts == 1:
                raise RuntimeError("temporary transport close failure")
        await original_close(client)

    monkeypatch.setattr(pool, "_close_transport", fail_first)
    control = RunControl()
    with bind_tool_cancellation(lambda: control.cancelled, control):
        old_task = asyncio.create_task(use(pool, "A"))
    try:
        await asyncio.wait_for(creating.wait(), 1)
        control.request_cancel()
        old_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await old_task
        assert await control.wait_cleanup(timeout=1)
        assert control.cleanup_failed

        # Initialization already removed A from the active pool. Retirement
        # must still capture its failed cleanup before A's replacement starts.
        cleanup = pool.detach("A")
        assert cleanup is not None
        fresh, other = await asyncio.wait_for(
            asyncio.gather(use(pool, "A"), use(pool, "B")), timeout=1,
        )
        control.mark_cleanup_failed("other-resource")
        release.set()
        await asyncio.wait_for(asyncio.gather(cleanup(), cleanup()), timeout=1)

        assert attempts == 2
        assert factory.created[0].closed
        assert await use(pool, "A") is fresh and not fresh.closed
        assert await use(pool, "B") is other and not other.closed
        assert control.cleanup_failed  # Retrying the browser cannot clear another resource.
        control.clear_cleanup_failure("other-resource")
        assert control.cleanup_confirmed
    finally:
        release.set()
        await asyncio.gather(old_task, return_exceptions=True)
        await pool.close_all(final=True)
