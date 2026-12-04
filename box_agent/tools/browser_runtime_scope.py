"""Session/turn scoping for the managed Playwright MCP browser.

Two cooperating mechanisms live here:

* ``browser session key`` — identifies which agent session (ACP session id, or
  ``"cli"``) is currently executing. ``PlaywrightSessionPool`` reads it to hand
  every session its own MCP client, i.e. its own ``BrowserContext``. This is
  the primary isolation model.
* ``BrowserRuntimeCoordinator`` — legacy turn-scoped lease used only in the
  fallback mode where the playwright entry cannot be multiplexed (no
  ``--isolated``, ``--shared-browser-context`` present, or the feature is
  disabled). There one stdio session is shared by all turns, so the first
  Playwright call in a turn gets an exclusive lease until the turn ends.
"""

from __future__ import annotations

import asyncio
from contextvars import ContextVar, Token

_current_owner: ContextVar[str | None] = ContextVar(
    "box_agent_browser_runtime_owner", default=None
)

_current_session_key: ContextVar[str | None] = ContextVar(
    "box_agent_browser_session_key", default=None
)

_current_host_binding: ContextVar[str | None] = ContextVar(
    "box_agent_browser_host_binding", default=None
)
_current_page_identity: ContextVar[dict[str, str] | None] = ContextVar(
    "box_agent_browser_page_identity", default=None,
)


def set_browser_page_identity(identity: dict[str, str] | None) -> Token:
    return _current_page_identity.set(identity)


def reset_browser_page_identity(token: Token) -> None:
    _current_page_identity.reset(token)


def current_browser_page_identity() -> dict[str, str] | None:
    identity = _current_page_identity.get()
    return dict(identity) if identity is not None else None


def set_browser_host_binding(binding: str | None) -> Token[str | None]:
    """Carry an opaque host capability for this turn, including its child tasks.

    It is transport metadata, never a model argument or durable session state.
    The host owns validation and revocation when the originating turn ends.
    """
    return _current_host_binding.set(binding)


def reset_browser_host_binding(token: Token[str | None]) -> None:
    _current_host_binding.reset(token)


def current_browser_host_binding() -> str | None:
    return _current_host_binding.get()


def set_browser_session_key(key: str) -> Token[str | None]:
    """Bind the current task (and its children) to a browser session key."""
    return _current_session_key.set(key)


def reset_browser_session_key(token: Token[str | None]) -> None:
    _current_session_key.reset(token)


def current_browser_session_key() -> str | None:
    return _current_session_key.get()


class BrowserRuntimeCoordinator:
    """Serialize distinct ACP turns that share one Playwright MCP session."""

    _condition: asyncio.Condition | None = None
    _loop: asyncio.AbstractEventLoop | None = None
    _owner: str | None = None

    @classmethod
    def _condition_for_current_loop(cls) -> asyncio.Condition:
        loop = asyncio.get_running_loop()
        if cls._condition is None or cls._loop is not loop:
            if cls._owner is not None:
                raise RuntimeError("cannot move an active browser lease between event loops")
            cls._condition = asyncio.Condition()
            cls._loop = loop
        return cls._condition

    @classmethod
    async def acquire(cls, owner: str) -> None:
        condition = cls._condition_for_current_loop()
        async with condition:
            await condition.wait_for(lambda: cls._owner in (None, owner))
            cls._owner = owner

    @classmethod
    async def release(cls, owner: str) -> None:
        condition = cls._condition_for_current_loop()
        async with condition:
            if cls._owner != owner:
                return
            cls._owner = None
            condition.notify_all()


def set_browser_runtime_owner(owner: str) -> Token[str | None]:
    return _current_owner.set(owner)


def reset_browser_runtime_owner(token: Token[str | None]) -> None:
    _current_owner.reset(token)


async def acquire_browser_runtime_for_current_turn() -> None:
    owner = _current_owner.get()
    if owner is not None:
        await BrowserRuntimeCoordinator.acquire(owner)


async def release_browser_runtime_for_current_turn() -> None:
    owner = _current_owner.get()
    if owner is not None:
        await BrowserRuntimeCoordinator.release(owner)


async def release_browser_runtime(owner: str) -> None:
    await BrowserRuntimeCoordinator.release(owner)
