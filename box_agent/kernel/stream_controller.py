"""Provider stream liveness control for the stable agent kernel."""

from __future__ import annotations

import asyncio
import math
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextvars import ContextVar
from time import perf_counter

from ..schema import StreamEvent


class StreamInterruptionRecovery:
    """Allow one continuation after a transport interruption per agent turn."""

    def __init__(self) -> None:
        self.attempts = 0

    def request(self, *, step: int, max_steps: int | None) -> str | None:
        if self.attempts >= 1 or (max_steps is not None and step + 1 >= max_steps):
            return None
        self.attempts += 1
        return (
            "[System recovery: The previous model response was interrupted by a "
            "connection failure and is incomplete. Continue the unfinished work now. "
            "The partial text has already been shown; do not repeat it. Preserve "
            "completed tool results and do not repeat successful tool actions. "
            "Tool calls from the interrupted response were not executed; regenerate "
            "any needed tool call with complete arguments. Return a final answer "
            "only after completing the requested work and verification.]"
        )


class RepetitiveStreamRecovery:
    """Allow one fresh response after discarding malformed repetitive output."""

    def __init__(self) -> None:
        self.attempts = 0

    def request(self, *, step: int, max_steps: int | None) -> str | None:
        if self.attempts >= 1 or (max_steps is not None and step + 1 >= max_steps):
            return None
        self.attempts += 1
        return (
            "[System recovery: The last model response was discarded because it "
            "repeated a short pattern. Generate a fresh valid response to continue "
            "the task. Preserve committed tool results and do not repeat completed "
            "actions. No tool calls from the discarded response were executed. "
            "Use the provided tool schemas for any remaining actions.]"
        )


def resolve_provider_stale_seconds(
    config_value: float | None = None,
    *,
    default_stale_seconds: float,
    environment_variable_name: str,
) -> float:
    """Resolve the provider-stale cutoff from environment, config, or default."""
    raw = os.environ.get(environment_variable_name)
    if raw is not None and raw.strip():
        try:
            parsed = float(raw)
        except ValueError:
            parsed = 0.0
        if math.isfinite(parsed) and parsed > 0:
            return parsed
    if config_value is not None and math.isfinite(config_value) and config_value > 0:
        return float(config_value)
    return default_stale_seconds


class _ReadClock:
    """Measure provider silence independently of local consumer backpressure."""

    def __init__(self) -> None:
        self.started = perf_counter()
        self.paused_at: float | None = None

    def elapsed(self) -> float:
        return (perf_counter() if self.paused_at is None else self.paused_at) - self.started

    def read(self, iterator: AsyncIterator[StreamEvent]) -> asyncio.Task[StreamEvent]:
        # Only the outstanding read inherits this clock, never the consumer.
        token = _read_clock.set(self)
        try:
            return asyncio.create_task(iterator.__anext__())
        finally:
            _read_clock.reset(token)


_read_clock: ContextVar[_ReadClock | None] = ContextVar("provider_read_clock", default=None)


async def wait_for_stream_capacity(ready: asyncio.Event) -> None:
    """Exclude an adapter's local wait from staleness, keeping cancellation live."""
    clock = _read_clock.get()
    if clock is None:
        await ready.wait()
        return
    paused = clock.paused_at = perf_counter()
    try:
        await ready.wait()
    finally:
        clock.started += perf_counter() - paused
        clock.paused_at = None


async def stream_with_activity(
    stream: AsyncIterator[StreamEvent],
    *,
    stale_seconds: float,
    activity_interval_seconds: float,
    wait_cancelled: Callable[[], Awaitable[None]] | None = None,
    retain_cleanup: Callable[[asyncio.Task], None] | None = None,
    cleanup_grace_seconds: float = 2.0,
) -> AsyncIterator[StreamEvent]:
    """Wake on cancellation as well as provider data, heartbeats, and staleness."""
    iterator = stream.__aiter__()
    next_chunk: asyncio.Task[StreamEvent] | None = None
    cancel_wait: asyncio.Future[None] | None = None
    try:
        if wait_cancelled is not None:
            cancel_wait = asyncio.ensure_future(wait_cancelled())
        clock = _ReadClock()
        next_chunk = clock.read(iterator)
        while True:
            # A read parked just before its deadline must not busy-poll.
            timeout = stale_seconds if clock.paused_at is not None else max(0.0, stale_seconds - clock.elapsed())
            await asyncio.wait(
                {next_chunk} if cancel_wait is None else {next_chunk, cancel_wait},
                timeout=min(activity_interval_seconds, timeout),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if cancel_wait is not None and cancel_wait.done():
                cancel_wait.result()
                return
            if not next_chunk.done():
                stale_seconds_elapsed = clock.elapsed()
                if stale_seconds_elapsed >= stale_seconds:
                    yield StreamEvent(
                        type="finish",
                        finish_reason="provider_stale",
                        activity={
                            "protocol": "agent_activity_v1",
                            "phase": "provider_wait",
                            "seconds_since_provider_chunk": round(stale_seconds_elapsed, 1),
                        },
                    )
                    return
                yield StreamEvent(
                    type="activity",
                    activity={
                        "protocol": "agent_activity_v1",
                        "phase": "provider_wait",
                        "seconds_since_provider_chunk": round(stale_seconds_elapsed, 1),
                    },
                )
                continue
            try:
                chunk = next_chunk.result()
            except StopAsyncIteration:
                return
            yield chunk
            # No provider read was outstanding while the consumer handled this chunk.
            clock = _ReadClock()
            next_chunk = clock.read(iterator)
    finally:
        async def drain_provider(read: asyncio.Task | None) -> None:
            try:
                if read is not None and not read.done():
                    read.cancel()
                    try:
                        await read
                    except (asyncio.CancelledError, StopAsyncIteration):
                        pass
                elif read is not None and not read.cancelled():
                    # Cancellation can interrupt asyncio.wait after this read finishes
                    # but before result() consumes it. Retain ownership of that outcome,
                    # including normal generator exhaustion, during consumer shutdown.
                    read.exception()
            finally:
                closer = getattr(iterator, "aclose", None)
                if closer is not None:
                    try:
                        await closer()
                    except RuntimeError:
                        if retain_cleanup is not None:
                            raise
                    except asyncio.CancelledError:
                        pass

        try:
            if cancel_wait is not None:
                cancel_wait.cancel()
                await asyncio.gather(cancel_wait, return_exceptions=True)
        finally:
            # A second cancellation while joining the waiter must still drain the read.
            try:
                if retain_cleanup is None:
                    await drain_provider(next_chunk)
                else:
                    # Never close a generator concurrently with an outstanding __anext__.
                    cleanup = asyncio.create_task(drain_provider(next_chunk))
                    retain_cleanup(cleanup)
                    done, _ = await asyncio.wait((cleanup,), timeout=cleanup_grace_seconds)
                    if done:
                        await cleanup
            finally:
                next_chunk = None
                cancel_wait = None
