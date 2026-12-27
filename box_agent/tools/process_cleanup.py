"""Bound tool cleanup waits while keeping the original run's resource ownership."""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import Coroutine, Hashable
from typing import Any

from .base import current_tool_run_control


_cleanup_tasks: set[asyncio.Task[Any]] = set()
_CURRENT_RUN = object()


class CleanupPending(TimeoutError):
    """The caller stopped waiting, but the retained cleanup is still running."""


def start_cleanup(
    operation: Coroutine[Any, Any, Any], *, name: str, owner: Hashable, control: Any = _CURRENT_RUN,
) -> asyncio.Task:
    """Capture the owning run before the caller can return or be cancelled again."""
    if control is _CURRENT_RUN:
        control = current_tool_run_control()
    task = asyncio.create_task(operation, name=name)
    _cleanup_tasks.add(task)
    if control is not None:
        control.retain_cleanup_task(task, owner=owner)

    def finished(done: asyncio.Task) -> None:
        _cleanup_tasks.discard(done)
        if done.cancelled():
            if control is not None:
                control.mark_cleanup_failed(owner)
        elif (error := done.exception()) is None:
            if control is not None:
                control.clear_cleanup_failure(owner)
        elif control is None:
            logging.getLogger(__name__).warning(
                "Tool cleanup failed", exc_info=(type(error), error, error.__traceback__),
            )

    task.add_done_callback(finished)
    return task


async def await_cleanup(task: asyncio.Task, *, timeout: float) -> None:
    """Never cancel cleanup to enforce a caller deadline, including repeated stop."""
    active_error = sys.exc_info()[1]
    cancellation = active_error if isinstance(active_error, asyncio.CancelledError) else None
    deadline = asyncio.get_running_loop().time() + timeout
    while not task.done():
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            break
        try:
            await asyncio.wait({task}, timeout=remaining)
        except asyncio.CancelledError as error:
            cancellation = error
    if cancellation is not None:
        raise cancellation
    if not task.done():
        raise CleanupPending("Tool resource cleanup is still pending")
    task.result()
