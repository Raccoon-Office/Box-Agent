"""Keep blocking file reads off the loop without losing their run ownership."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeVar
from weakref import WeakKeyDictionary

from ..base import (
    ToolInvocationRejected,
    bind_tool_cancellation,
    current_tool_run_control,
    tool_cancellation_requested,
)

_T = TypeVar("_T")
# Slow user files must not occupy either session-history writers or the default
# executor used for protocol output on Windows.
_file_read_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="tool-file-read")

if TYPE_CHECKING:
    from ...run_control import RunControl


@dataclass
class _ReadPool:
    executor: ThreadPoolExecutor
    workers: int = 0


@dataclass
class _ReadFailure:
    error: Exception


_owned_read_pools: WeakKeyDictionary[RunControl, _ReadPool] = WeakKeyDictionary()


def check_read_cancellation() -> None:
    if tool_cancellation_requested():
        raise ToolInvocationRejected("TOOL_EXECUTION_CANCELLED", "File reading cancelled.")


async def run_read_worker(operation: Callable[..., _T], /, *args: Any, **kwargs: Any) -> _T:
    """Cancel the waiter promptly; retain the actual disk worker until it exits."""
    check_read_cancellation()
    control = current_tool_run_control()
    stopped = threading.Event()
    physical: Future[_T] | None = None

    def run() -> _T:
        with bind_tool_cancellation(stopped.is_set):
            check_read_cancellation()
            result = operation(*args, **kwargs)
            check_read_cancellation()
            return result

    async def work() -> _T | _ReadFailure:
        nonlocal physical
        if stopped.is_set():
            return _ReadFailure(ToolInvocationRejected("TOOL_EXECUTION_CANCELLED", "File reading cancelled."))
        owned = None
        executor = _file_read_pool
        if control is not None:
            owned = _owned_read_pools.get(control)
            if owned is None:
                owned = _ReadPool(ThreadPoolExecutor(
                    max_workers=4, thread_name_prefix=f"tool-file-read-{id(control):x}",
                ))
                _owned_read_pools[control] = owned
            owned.workers += 1
            executor = owned.executor
        cancellation = None
        try:
            physical = executor.submit(copy_context().run, run)
            future = asyncio.wrap_future(physical)
            while True:
                try:
                    result = await asyncio.shield(future)
                    break
                except asyncio.CancelledError as error:
                    stopped.set()
                    # Only the concurrent Future knows whether execution has
                    # started. Cancelling an asyncio wrapper proves nothing.
                    physical.cancel()
                    if future.done():
                        if not future.cancelled():
                            future.exception()
                        raise
                    cancellation = error
            if cancellation is not None:
                raise cancellation
            return result
        except Exception as error:
            # A settled read (including a parse/read error) has released its
            # resources. Keep its error for the caller, not cleanup ownership.
            return _ReadFailure(error)
        finally:
            if owned is not None:
                owned.workers -= 1
                if owned.workers == 0:
                    if _owned_read_pools.get(control) is owned:
                        del _owned_read_pools[control]
                    # Every submitted future has physically settled. Thread
                    # joining must not block this loop or another conversation.
                    owned.executor.shutdown(wait=False)

    worker = asyncio.create_task(work())
    cancelled = asyncio.create_task(control.wait_cancelled()) if control is not None else None
    try:
        if cancelled is not None:
            await asyncio.wait((worker, cancelled), return_when=asyncio.FIRST_COMPLETED)
            if control.cancelled:
                raise asyncio.CancelledError
        result = await asyncio.shield(worker)
        if isinstance(result, _ReadFailure):
            raise result.error
        return result
    except asyncio.CancelledError:
        stopped.set()
        if physical is not None:
            physical.cancel()
        if control is not None:
            control.retain_cleanup_task(worker)
        else:
            # Without an owner, preserve this task's ownership until the real
            # worker settles. Repeated cancellation must not cancel its Future.
            while not worker.done():
                try:
                    await asyncio.shield(worker)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            if not worker.cancelled():
                worker.exception()
        raise
    finally:
        if cancelled is not None:
            cancelled.cancel()
            await asyncio.gather(cancelled, return_exceptions=True)
