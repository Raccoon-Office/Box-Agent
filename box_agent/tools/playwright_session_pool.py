"""Per-session MCP clients for the managed Playwright browser.

``@playwright/mcp`` in HTTP mode with ``--isolated`` hands every connected MCP
client its own ``BrowserContext`` on one shared Chromium process. This pool
keeps one such client per *browser session key* (an ACP session id, or
``"cli"``), so concurrent local-agent sessions stop fighting over tabs and
cookies.

Lifecycle:

* clients are created lazily on the first Playwright tool call of a session
  (``initialize`` / ``list_tools`` do not launch a browser upstream);
* at most ``max_clients`` live at once — the least recently used idle client
  is closed to make room, and if none is idle the caller gets
  :class:`BrowserSessionLimitError` after a short wait;
* clients idle for ``idle_timeout`` seconds are closed by a background reaper;
* ``invalidate()`` bumps the generation so that clients bound to a previous
  server process are dropped and rebuilt on next use (hot reconnect).

Closing a client first closes its tabs: upstream ``factory.disposed`` returns
early while other clients are alive and never calls ``BrowserContext.close()``
(``program.js`` 88-98), so without this a headed session would leave orphan
windows behind.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import time
from weakref import WeakValueDictionary
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from anyio import BrokenResourceError, ClosedResourceError, EndOfStream
from mcp.shared.exceptions import McpError

from .base import current_tool_run_control
from .browser_runtime_scope import current_browser_session_key
from .mcp_session import HttpServerError

if TYPE_CHECKING:
    from ..run_control import RunControl

DEFAULT_SESSION_KEY = "__default__"

# ``session_factory(exit_stack)`` opens the transport + ClientSession on the
# given stack, runs ``initialize()`` and returns the ready session.
SessionFactory = Callable[[AsyncExitStack], Awaitable[Any]]

_MAX_TABS_TO_CLOSE = 32
_TAB_CLEANUP_TIMEOUT = 15.0
_PROBE_TIMEOUT = 5
_WARM_UP_TIMEOUT = 60.0  # first call may launch Chromium


async def close_all_tabs(
    session: Any,
    *,
    timeout: float = _TAB_CLEANUP_TIMEOUT,
    metadata: dict[str, Any] | None = None,
) -> int:
    """Close the calling client's tabs one by one via ``browser_tabs``.

    Upstream never calls ``BrowserContext.close()`` for a client while other
    clients share the browser, and ``Context.dispose`` does not close pages, so
    ``browser_close`` / disconnect would otherwise leave orphan windows. Stops
    at the first ``isError`` (no tab left). Returns the number of tabs closed.
    Explicit user calls carry their host metadata; lifecycle cleanup omits it.
    """
    closed = 0

    async def _close_until_empty() -> None:
        nonlocal closed
        for _ in range(_MAX_TABS_TO_CLOSE):
            arguments: dict[str, Any] = {"action": "close"}
            if metadata:
                arguments["_meta"] = dict(metadata)
            result = await session.call_tool("browser_tabs", arguments=arguments)
            if getattr(result, "isError", False):
                break
            closed += 1

    await asyncio.wait_for(_close_until_empty(), timeout=timeout)
    return closed


class BrowserSessionLimitError(RuntimeError):
    """Raised when every pooled browser context is busy and none can be evicted."""

    def __init__(self, max_clients: int):
        self.max_clients = max_clients
        super().__init__(
            f"BROWSER_SESSION_LIMIT: at most {max_clients} agent sessions may use the "
            "managed browser at the same time. Wait for another session to finish "
            "or use a non-browser fallback."
        )


class BrowserSessionExpiredError(RuntimeError):
    """The failed session was retired, without replaying the browser action."""

    def __init__(self):
        super().__init__(
            "BROWSER_SESSION_RESET: The browser connection ended and its cached "
            "session was discarded. The next browser call will create a fresh "
            "context. The failed action was not replayed and may have already "
            "taken effect. Navigate and inspect the page before deciding whether "
            "to retry. Reacquire the tab and element refs and verify the current login state."
        )


def _session_terminated(error: Exception) -> bool:
    if isinstance(error, (BrokenResourceError, ClosedResourceError, EndOfStream)):
        return True
    return (
        isinstance(error, McpError)
        and (
            (error.error.code == -32000 and error.error.message in {"Session terminated", "Connection closed"})
            # The Python SDK maps a Streamable HTTP 404 to positive 32600.
            or (error.error.code == 32600 and error.error.message == "Session terminated")
        )
    )


@dataclass
class _PooledClient:
    key: str
    session: Any
    generation: int
    created_at: float
    last_used: float
    # The transport context (anyio task group / cancel scope inside the MCP
    # SDK) must be exited by the same task that entered it. Each client is
    # therefore owned by a dedicated runner task that holds the AsyncExitStack
    # open until ``close_requested`` is set, then unwinds it in place.
    runner: asyncio.Task | None = None
    ready: asyncio.Future[Any] | None = None
    close_requested: asyncio.Event = field(default_factory=asyncio.Event)
    close_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    cleanup_task: asyncio.Task | None = None
    cleanup_control: RunControl | None = None
    in_use: int = 0
    calls: int = 0
    closing: bool = False
    closed: bool = False
    extra: dict[str, Any] = field(default_factory=dict)


_CLIENT_CLOSE_TIMEOUT = 10.0


class _SuppressClosedStreamNoise(logging.Filter):
    """Drop the SDK's 'Error parsing SSE message' traceback emitted on client close.

    ``mcp.client.streamable_http`` logs at ERROR with a full traceback when the
    server's GET/SSE stream delivers a message after our read stream was closed
    (``anyio.BrokenResourceError``). For a client we are deliberately closing
    that is expected, not an error; everything else passes through untouched.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.exc_info and record.exc_info[0] is not None:
            exc_type = record.exc_info[0]
            if exc_type.__name__ == "BrokenResourceError" and "SSE" in record.getMessage():
                return False
        return True


def _install_sdk_log_filter() -> None:
    sdk_logger = logging.getLogger("mcp.client.streamable_http")
    if not any(isinstance(f, _SuppressClosedStreamNoise) for f in sdk_logger.filters):
        sdk_logger.addFilter(_SuppressClosedStreamNoise())


async def _run_client(
    factory: SessionFactory,
    ready: "asyncio.Future[Any]",
    close_requested: asyncio.Event,
) -> None:
    """Own one MCP client for its whole lifetime inside a single task."""
    exit_stack = AsyncExitStack()
    try:
        async with exit_stack:
            try:
                session = await factory(exit_stack)
            except (TimeoutError, asyncio.TimeoutError):
                # Notify the caller before SDK teardown can block on DELETE.
                # The existing close task bounds cleanup by this same runner.
                if not ready.done():
                    ready.set_exception(RuntimeError(
                        "Browser session setup timed out. The browser action was not dispatched."
                    ))
                return
            if not ready.done():
                ready.set_result(session)
            await close_requested.wait()
    except BaseException as error:  # noqa: BLE001
        if not ready.done():
            ready.set_exception(error)
            return
        # Expected stream closure is harmless; preserve real teardown failures
        # so the owner cannot claim successful resource cleanup.
        if isinstance(error, Exception) and _session_terminated(error):
            return
        raise


class PlaywrightSessionPool:
    """One MCP client (and therefore one BrowserContext) per browser session key."""

    def __init__(
        self,
        session_factory: SessionFactory,
        *,
        max_clients: int = 4,
        idle_timeout: float = 1800.0,
        wait_timeout: float = 5.0,
        time_fn: Callable[[], float] = time.monotonic,
        default_mode: str = "headless",
        mode_factory: Callable[[AsyncExitStack, str], Awaitable[Any]] | None = None,
        session_alive: Callable[[Any], bool] | None = None,
    ):
        if max_clients < 1:
            raise ValueError("max_clients must be >= 1")
        self._factory = session_factory
        self._session_alive = session_alive
        self._default_mode = default_mode
        self._mode_factory = mode_factory
        self._modes: dict[str, str] = {}
        self._session_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._max_clients = max_clients
        self._idle_timeout = idle_timeout
        self._wait_timeout = wait_timeout
        self._time = time_fn
        self._clients: dict[str, _PooledClient] = {}
        self._detached: dict[int, _PooledClient] = {}
        self._generation = 0
        self._lock: asyncio.Lock | None = None
        self._condition: asyncio.Condition | None = None
        self._warming: _PooledClient | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._reaper: asyncio.Task | None = None
        self._closed = False
        _install_sdk_log_filter()

    # ------------------------------------------------------------------ props
    @property
    def max_clients(self) -> int:
        return self._max_clients

    @property
    def generation(self) -> int:
        return self._generation

    def active_keys(self) -> list[str]:
        return [key for key, client in self._clients.items() if not client.closing]

    def browser_status(self, key: str | None = None) -> dict[str, Any]:
        key = key or self._resolve_key()
        client = self._live(key)
        return {
            "mode": self._modes.get(key, self._default_mode),
            "scope": "session",
            "switch_supported": self._mode_factory is not None,
            "browser_started": bool(client and client.extra.get("browser_started")),
            "isolated": True,
        }

    def _session_lock(self, key: str) -> asyncio.Lock:
        return self._session_locks.setdefault(key, asyncio.Lock())

    async def set_browser_mode(self, mode: str) -> dict[str, Any]:
        """Restart only this session; never migrate cookies, forms or page refs."""
        if mode not in {"headed", "headless"}:
            raise ValueError("mode must be headed or headless")
        if self._mode_factory is None:
            raise RuntimeError("Session browser switching is unavailable")
        key = self._resolve_key()
        owner = self._session_lock(key)
        async with owner:
            if self._session_locks.get(key) is not owner:
                raise BrowserSessionExpiredError()
            if self._closed:
                raise RuntimeError("PlaywrightSessionPool is closed")
            changed = mode != self._modes.get(key, self._default_mode)
            previous = self._live(key)
            needs_page = changed or previous is None
            reset = False
            if changed:
                client = self._clients.get(key)
                if client is not None:
                    reset = client.calls > 0
                    await self._close_client(client, reason="window-mode-changed")
                if self._session_locks.get(key) is not owner:
                    raise BrowserSessionExpiredError()
                self._modes[key] = mode
            # Verify browser launch, not merely MCP initialize/list_tools.
            try:
                async with self._lease(key) as session:
                    result = await asyncio.wait_for(
                        session.call_tool(
                            "browser_navigate" if needs_page else "browser_tabs",
                            arguments={"url": "about:blank"} if needs_page else {"action": "list"},
                        ),
                        timeout=_WARM_UP_TIMEOUT,
                    )
                    if getattr(result, "isError", False):
                        raise RuntimeError("Browser launch failed; requested mode is not verified")
                    if self._session_locks.get(key) is not owner:
                        raise BrowserSessionExpiredError()
                    self._clients[key].extra["browser_started"] = True
            except BaseException:
                # Failed verification must not close a reused client's existing tabs.
                if self._session_locks.get(key) is owner and self._clients.get(key) is not previous:
                    await self._close_session(key)
                raise
            return {
                **self.browser_status(key),
                "changed": changed,
                "state_reset": reset,
                "note": "After state_reset, reopen the intended URL and obtain fresh refs. Verify login on the page. Embedded panel visibility is controlled by the host.",
            }

    def snapshot(self) -> dict[str, Any]:
        now = self._time()
        return {
            "mode": "per_session_context",
            "maxClients": self._max_clients,
            "idleTimeout": self._idle_timeout,
            "generation": self._generation,
            "activeClients": len(self.active_keys()),
            "clients": [
                {
                    "key": client.key,
                    "inUse": client.in_use,
                    "calls": client.calls,
                    "idleSeconds": round(max(0.0, now - client.last_used), 1),
                }
                for client in self._clients.values()
                if not client.closing
            ],
        }

    # --------------------------------------------------------------- internal
    def _sync(self) -> asyncio.Condition:
        loop = asyncio.get_running_loop()
        if self._condition is None or self._loop is not loop:
            self._lock = asyncio.Lock()
            self._condition = asyncio.Condition(self._lock)
            self._loop = loop
        return self._condition

    async def _notify_waiters(self) -> None:
        condition = self._sync()
        async with condition:
            condition.notify_all()

    def detach(self, key: str) -> Callable[[], Awaitable[None]] | None:
        """Revoke this incarnation synchronously and return its retryable cleanup.

        The returned callable owns the old client, not its reusable session key.
        Callers supervise cleanup separately from binding the replacement session.
        Old leases/queued operations keep their old lock and cannot use the new one.
        """
        self._session_locks.pop(key, None)
        client = self._clients.pop(key, None)
        if client is not None:
            client.closing = True
            self._detached[id(client)] = client
        clients = tuple(client for client in self._detached.values() if client.key == key)
        if not clients:
            return None
        asyncio.create_task(self._notify_waiters())

        async def cleanup() -> None:
            for client in clients:
                if client.cleanup_task is not None:
                    # Observe the original task's failure before a successful
                    # retry clears it from the original turn's RunControl.
                    await asyncio.shield(asyncio.gather(client.cleanup_task, return_exceptions=True))
                await self._close_client(client, reason="session-retired", strict=True)

        return cleanup

    @staticmethod
    def _resolve_key() -> str:
        return current_browser_session_key() or DEFAULT_SESSION_KEY

    def _current(self, key: str) -> _PooledClient | None:
        client = self._clients.get(key)
        if self._closed or client is None or client.closing or client.generation != self._generation:
            return None
        return client

    def _live(self, key: str) -> _PooledClient | None:
        client = self._current(key)
        if (
            client is None or (client.runner is not None and client.runner.done())
            or (client.session is not None and self._session_alive and not self._session_alive(client.session))
        ):
            return None
        return client

    def _evictable(self) -> _PooledClient | None:
        candidates = [
            c for c in self._clients.values()
            if c.in_use == 0 and not c.closing and c.session is not None
        ]
        if not candidates:
            return None
        return min(candidates, key=lambda c: c.last_used)

    async def _create(self, key: str) -> _PooledClient:
        owner = self._session_lock(key)
        condition = self._sync()
        async with condition:
            if self._closed:
                raise RuntimeError("PlaywrightSessionPool is closed")
            deadline = self._time() + self._wait_timeout
            while True:
                if self._closed:
                    raise RuntimeError("PlaywrightSessionPool is closed")
                if self._session_locks.get(key) is not owner:
                    raise BrowserSessionExpiredError()
                client = self._live(key)
                if client is not None:
                    break
                stale = self._clients.pop(key, None)
                if stale is not None:
                    self._schedule_close(stale, reason="stale-generation")
                if len(self.active_keys()) < self._max_clients:
                    break
                victim = self._evictable()
                if victim is not None:
                    self._clients.pop(victim.key)
                    self._schedule_close(victim, reason="lru-evict")
                    continue
                remaining = deadline - self._time()
                if remaining <= 0:
                    raise BrowserSessionLimitError(self._max_clients)
                try:
                    await asyncio.wait_for(condition.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    raise BrowserSessionLimitError(self._max_clients) from None

            if client is None:
                ready = asyncio.get_running_loop().create_future()
                # Consume factory errors even if every waiting caller was cancelled.
                ready.add_done_callback(lambda done: None if done.cancelled() else done.exception())
                close_requested = asyncio.Event()
                mode = self._modes.get(key, self._default_mode)
                factory = self._factory
                if mode != self._default_mode and self._mode_factory is not None:
                    async def factory(stack: AsyncExitStack) -> Any:
                        return await self._mode_factory(stack, mode)
                now = self._time()
                client = _PooledClient(
                    key=key, session=None, generation=self._generation,
                    created_at=now, last_used=now, ready=ready,
                    close_requested=close_requested,
                )
                client.runner = asyncio.create_task(
                    _run_client(factory, ready, close_requested),
                    name=f"playwright-session-client-{key}",
                )
                # Reserve capacity before initializing, without holding the pool lock
                # across network/transport setup or cancelled client's teardown.
                self._clients[key] = client
                self._ensure_reaper()
        try:
            if client.session is None:
                client.session = await asyncio.shield(client.ready)
            if self._closed:
                raise RuntimeError("PlaywrightSessionPool is closed")
            if self._clients.get(key) is not client or client.closing:
                raise BrowserSessionExpiredError()
            return client
        except BaseException:
            if self._clients.get(key) is client:
                self._clients.pop(key)
                self._schedule_close(
                    client, reason="initialization-interrupted", control=current_tool_run_control(),
                )
                await self._notify_waiters()
            raise

    def _schedule_close(
        self, client: _PooledClient, *, reason: str, control: RunControl | None = None,
    ) -> None:
        client.closing = True
        self._detached[id(client)] = client

        async def cleanup() -> None:
            await self._close_client(client, reason=reason)

        task = asyncio.create_task(cleanup(), name="playwright-client-cleanup")
        client.cleanup_task = task
        if control is not None:
            client.cleanup_control = control
            control.retain_cleanup_task(task, owner=id(client))
        task.add_done_callback(lambda done: None if done.cancelled() else done.exception())

    async def _close_tabs(self, client: _PooledClient) -> None:
        """Best-effort: close every tab so the upstream context leaves no windows."""
        if client.calls == 0:
            # No tool call happened → upstream never created a backend/browser
            # for this client. Calling browser_tabs now would *launch* one.
            return
        if self._session_alive and not self._session_alive(client.session):
            return
        await close_all_tabs(client.session)

    async def _close_client(self, client: _PooledClient, *, reason: str, strict: bool = False) -> None:
        async with client.close_lock:
            if not client.closed:
                await self._finish_close_client(client, reason=reason, strict=strict)
            if client.cleanup_control is not None:
                client.cleanup_control.clear_cleanup_failure(id(client))

    async def _finish_close_client(self, client: _PooledClient, *, reason: str, strict: bool) -> None:
        client.closing = True
        try:
            try:
                if reason != "session-terminated":
                    await self._close_tabs(client)
            except Exception as error:  # noqa: BLE001
                if strict:
                    # Preserve the owned transport for retry; never close a
                    # replacement looked up later by the stable session key.
                    raise
                sys.stderr.write(
                    f"[browser] tab cleanup skipped for session {client.key!r}: {error}\n"
                )
            except BaseException:
                await self._close_transport(client)
                raise
            await self._close_transport(client)
            client.closed = True
        finally:
            if self._clients.get(client.key) is client:
                self._clients.pop(client.key)
            if client.closed:
                self._detached.pop(id(client), None)
            await self._notify_waiters()
            if client.closed:
                sys.stderr.write(
                    f"[browser] closed managed browser context for session {client.key!r} "
                    f"({reason})\n"
                )

    async def _close_transport(self, client: _PooledClient) -> None:
        client.close_requested.set()
        if client.runner is not None:
            try:
                await asyncio.wait_for(
                    asyncio.shield(client.runner), timeout=_CLIENT_CLOSE_TIMEOUT
                )
            except (asyncio.TimeoutError, asyncio.CancelledError) as error:
                client.runner.cancel()
                done, _ = await asyncio.wait({client.runner}, timeout=_CLIENT_CLOSE_TIMEOUT)
                if not done:
                    raise TimeoutError("Browser transport has not finished closing") from error
                if not client.runner.cancelled():
                    client.runner.result()
                if isinstance(error, asyncio.CancelledError):
                    raise

    async def _discard_terminated(self, client: _PooledClient) -> None:
        # The caller holds this session's lease lock. Preserve its selected
        # mode and every other session; do not retry tools on a dead transport.
        await self._close_client(client, reason="session-terminated")

    def _ensure_reaper(self) -> None:
        if self._idle_timeout <= 0 or self._closed:
            return
        if self._reaper is not None and not self._reaper.done():
            return
        self._reaper = asyncio.create_task(
            self._reap_idle_loop(), name="playwright-session-pool-reaper"
        )

    async def _reap_idle_loop(self) -> None:
        interval = max(1.0, min(60.0, self._idle_timeout / 4))
        try:
            while not self._closed and self._clients:
                await asyncio.sleep(interval)
                await self.reap_idle()
        except asyncio.CancelledError:
            pass

    async def _warm_up(self, key: str, client: _PooledClient) -> _PooledClient:
        """Create the client's browser backend under a lock, one client at a time.

        Upstream builds a client's backend lazily on its FIRST tool call, and
        its shared-browser bookkeeping races: ``create()`` awaits
        ``createBrowser()`` before incrementing ``clientCount``, so N new
        clients whose first calls overlap launch N Chromium processes instead
        of sharing one. A cheap ``browser_tabs list`` issued here is that first
        call; serializing only this warm-up (not the caller's real call) keeps
        concurrent sessions on one browser without making them wait on each
        other's navigations. Failures are ignored — the real call reports them.
        """
        condition = self._sync()
        async with condition:
            while self._warming is not None and self._live(self._warming.key) is self._warming:
                if self._clients.get(key) is not client or client.closing:
                    raise BrowserSessionExpiredError()
                await condition.wait()
            if self._clients.get(key) is not client or client.closing:
                raise BrowserSessionExpiredError()
            if client.calls > 0:
                return client
            self._warming = client
        try:
            client.in_use += 1
            client.calls += 1
            try:
                result = await asyncio.wait_for(
                    client.session.call_tool("browser_tabs", arguments={"action": "list"}),
                    timeout=_WARM_UP_TIMEOUT,
                )
                client.extra["browser_started"] = not getattr(result, "isError", False)
            except Exception as error:  # noqa: BLE001
                if _session_terminated(error):
                    await self._discard_terminated(client)
                    raise BrowserSessionExpiredError() from error
                sys.stderr.write(
                    f"[browser] warm-up for session {client.key!r} failed: {error}\n"
                )
            finally:
                client.in_use -= 1
                client.last_used = self._time()
            if self._clients.get(key) is not client or client.closing:
                raise BrowserSessionExpiredError()
            return client
        finally:
            async with condition:
                if self._warming is client:
                    self._warming = None
                condition.notify_all()

    # ----------------------------------------------------------------- public
    async def reap_idle(self) -> list[str]:
        """Close clients idle for longer than ``idle_timeout``. Returns closed keys."""
        if self._idle_timeout <= 0:
            return []
        now = self._time()
        closed: list[str] = []
        for client in list(self._clients.values()):
            if client.in_use or client.closing or client.session is None:
                continue
            if now - client.last_used >= self._idle_timeout:
                await self._close_client(client, reason="idle-timeout")
                closed.append(client.key)
        return closed

    async def resolve(self, key: str | None = None) -> Any:
        """Return the ClientSession for ``key`` (default: current session key)."""
        if self._closed:
            raise RuntimeError("PlaywrightSessionPool is closed")
        key = key or self._resolve_key()
        return (await self._create(key)).session

    @asynccontextmanager
    async def lease(self, key: str | None = None) -> AsyncIterator[Any]:
        key = key or self._resolve_key()
        owner = self._session_lock(key)
        async with owner:
            if self._session_locks.get(key) is not owner:
                raise BrowserSessionExpiredError()
            async with self._lease(key) as session:
                yield session

    @asynccontextmanager
    async def _lease(self, key: str) -> AsyncIterator[Any]:
        """Replace an expired transport once, strictly before handing out a session."""
        owner = self._session_lock(key)
        for attempt in range(2):
            dispatched = False
            try:
                async with self._lease_once(key) as session:
                    dispatched = True
                    yield session
                return
            except BrowserSessionExpiredError as error:
                if (dispatched or attempt or self._session_locks.get(key) is not owner
                        or not isinstance(error.__cause__, Exception)
                        or not _session_terminated(error.__cause__)):
                    raise

    @asynccontextmanager
    async def _lease_once(self, key: str) -> AsyncIterator[Any]:
        """Keep the reserved client in use through the probe, warmup and real call."""
        if self._closed:
            raise RuntimeError("PlaywrightSessionPool is closed")
        key = key or self._resolve_key()
        client = await self._create(key)
        # Keep the reserved context in use while waiting for first-call warmup.
        client.in_use += 1
        client.last_used = self._time()
        try:
            if client.calls == 0:
                client = await self._warm_up(key, client)
            elif ping := getattr(client.session, "send_ping", None):
                # A server-side expiry can leave the HTTP transport locally open.
                # Only a confirmed disconnect warrants dropping the page state.
                try:
                    await asyncio.wait_for(ping(), timeout=_PROBE_TIMEOUT)
                except HttpServerError as error:
                    raise RuntimeError(
                        f"Browser connection check failed (HTTP {error.status_code}). "
                        "The browser action was not dispatched."
                    ) from error
                except TimeoutError as error:
                    if self._live(key) is client:
                        raise RuntimeError(
                            f"Browser connection check timed out after {_PROBE_TIMEOUT}s. "
                            "The browser action was not dispatched."
                        ) from error
            # A reply can race with either revocation or child exit. Only the
            # latter allows this still-authorized lease to recover before yield.
            if self._current(key) is not client:
                raise BrowserSessionExpiredError()
            if self._live(key) is not client:
                raise ClosedResourceError()
            client.calls += 1
            yield client.session
        except Exception as error:
            if _session_terminated(error):
                await self._discard_terminated(client)
                raise BrowserSessionExpiredError() from error
            raise
        finally:
            client.in_use -= 1
            client.last_used = self._time()
            if client.in_use == 0 and self._condition is not None:
                async with self._condition:
                    self._condition.notify_all()

    async def close(self, key: str) -> bool:
        owner = self._session_lock(key)
        async with owner:
            if self._session_locks.get(key) is not owner:
                return False
            self._modes.pop(key, None)
            return await self._close_session(key)

    async def _close_session(self, key: str) -> bool:
        """Close the client for ``key`` if present. Returns True when one was closed."""
        client = self._clients.get(key)
        if client is None or client.closing:
            return False
        await self._close_client(client, reason="session-closed")
        return True

    def invalidate(self) -> None:
        """Mark all current clients stale; they are rebuilt lazily on next use."""
        self._generation += 1

    async def close_all(self, *, final: bool = False) -> None:
        """Close every client (and stop the reaper when ``final``)."""
        if final:
            self._closed = True

        async def finish_close() -> None:
            reaper, self._reaper = self._reaper, None
            if reaper is not None:
                reaper.cancel()
                await asyncio.gather(reaper, return_exceptions=True)
            clients = {id(c): c for c in [*self._clients.values(), *self._detached.values()]}
            for client in clients.values():
                await self._close_client(client, reason="pool-shutdown")
            self._generation += 1
            self._modes.clear()

        cleanup = asyncio.create_task(finish_close())
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            # Finish every client, including those not reached when the caller
            # was cancelled, before propagating cancellation to the host.
            await cleanup
            raise
