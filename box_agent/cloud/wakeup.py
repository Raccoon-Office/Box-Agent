"""Post-commit control and reply delivery to local subscribers."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from .contracts import Json, Lease


class Mailbox(asyncio.Event):
    """Bounded notifications for a single live subscription, after durable admission."""

    def __init__(self, lease: Lease | None, channel: str):
        super().__init__()
        self.lease = lease
        self.channel = channel
        self.pending: list[Json] = []
        self.recheck = False

    def drain(self) -> list[Json] | None:
        items = None if self.recheck else self.pending
        self.pending = []
        self.recheck = False
        return items


def deliver(sid: str, binding: str | None, epoch: int, channel: str, event: Json) -> None:
    for box in _waiters.get((asyncio.get_running_loop(), sid), ()):
        if box.lease and (box.lease.epoch != epoch or box.lease.binding != binding):
            continue
        if box.channel != channel:
            continue
        if len(box.pending) >= 16:
            box.recheck = True
        elif not box.recheck:
            box.pending.append(event)
        box.set()


_log = logging.getLogger(__name__)
_waiters: dict[tuple[asyncio.AbstractEventLoop, str], set[Mailbox]] = {}
_Publisher = Callable[[str, str | None, str | None], None]
_publishers: dict[asyncio.AbstractEventLoop, dict[object, _Publisher]] = {}


@contextmanager
def listen(sid: str, lease: Lease | None = None, channel: str = "control") -> Iterator[Mailbox]:
    """Register before reading. Each concurrent waiter consumes its own hint."""
    key = asyncio.get_running_loop(), sid
    event = Mailbox(lease, channel)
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
        event.recheck = True
        event.set()
    return True


async def wait(event: asyncio.Event, timeout: float | None = None) -> None:
    """Wait for delivery, explicit repair or a caller-defined deadline."""
    if timeout is None:
        await event.wait()
    elif not event.is_set():
        timer = asyncio.get_running_loop().call_later(timeout, event.set)
        try:
            await event.wait()
        finally:
            timer.cancel()
    event.clear()


def on_publish(callback: _Publisher) -> Callable[[], None]:
    """Register a synchronous publisher hint for this loop and return its disposer."""
    loop = asyncio.get_running_loop()
    key = object()
    callbacks = _publishers.setdefault(loop, {})
    callbacks[key] = callback

    def remove() -> None:
        if callbacks.pop(key, None) is not None and not callbacks:
            del _publishers[loop]

    return remove


def publish(sid: str, binding: str | None = None, output: str | None = None) -> None:
    """A failed hint cannot turn a committed output into a failed run."""
    for callback in tuple(_publishers.get(asyncio.get_running_loop(), {}).values()):
        try:
            callback(sid, binding, output)
        except Exception as exc:
            _log.warning("cloud publisher hint failed (%s)", type(exc).__name__)
