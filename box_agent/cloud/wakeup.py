"""Process-local hints. Only durable state can satisfy a control or RPC wait."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager

_log = logging.getLogger(__name__)
_waiters: dict[tuple[asyncio.AbstractEventLoop, str], set[asyncio.Event]] = {}
_publishers: dict[asyncio.AbstractEventLoop, dict[object, Callable[[], None]]] = {}


@contextmanager
def listen(sid: str) -> Iterator[asyncio.Event]:
    """Register before reading. Each concurrent waiter consumes its own hint."""
    key = asyncio.get_running_loop(), sid
    event = asyncio.Event()
    listeners = _waiters.setdefault(key, set())
    listeners.add(event)
    try:
        yield event
    finally:
        listeners.remove(event)
        if not listeners:
            del _waiters[key]


def signal(sid: str) -> bool:
    listeners = _waiters.get((asyncio.get_running_loop(), sid))
    if not listeners:
        return False
    for event in listeners:
        event.set()
    return True


async def wait(event: asyncio.Event, timeout: float) -> None:
    """Consume all hints through this point, then immediately reread durable state."""
    if not event.is_set():
        timer = asyncio.get_running_loop().call_later(timeout, event.set)
        try:
            await event.wait()
        finally:
            timer.cancel()
    event.clear()


def on_publish(callback: Callable[[], None]) -> Callable[[], None]:
    """Register a synchronous publisher hint for this loop and return its disposer."""
    loop = asyncio.get_running_loop()
    key = object()
    callbacks = _publishers.setdefault(loop, {})
    callbacks[key] = callback

    def remove() -> None:
        if callbacks.pop(key, None) is not None and not callbacks:
            del _publishers[loop]

    return remove


def publish() -> None:
    """A failed hint cannot turn a committed output into a failed run."""
    for callback in tuple(_publishers.get(asyncio.get_running_loop(), {}).values()):
        try:
            callback()
        except Exception as exc:
            _log.warning("cloud publisher hint failed (%s)", type(exc).__name__)
