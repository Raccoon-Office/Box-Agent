"""Provider stream liveness control for the stable agent kernel."""

from __future__ import annotations

import asyncio
import math
import os
from collections.abc import AsyncIterator, Awaitable, Callable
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
    last_provider_chunk = perf_counter()
    buffered_text = ""
    try:
        if wait_cancelled is not None:
            cancel_wait = asyncio.ensure_future(wait_cancelled())
        next_chunk = asyncio.create_task(iterator.__anext__())
        while True:
            await asyncio.wait(
                {next_chunk} if cancel_wait is None else {next_chunk, cancel_wait},
                timeout=min(activity_interval_seconds,
                            max(0.0, stale_seconds - (perf_counter() - last_provider_chunk))),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if cancel_wait is not None and cancel_wait.done():
                cancel_wait.result()
                return
            if not next_chunk.done():
                stale_seconds_elapsed = perf_counter() - last_provider_chunk
                if stale_seconds_elapsed >= stale_seconds:
                    # The pending read still owns the iterator. Use only the last
                    # delivered snapshot, never race it by accessing the filter.
                    if buffered_text:
                        yield StreamEvent(type="text", delta=buffered_text)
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
            last_provider_chunk = perf_counter()
            snapshot = getattr(chunk, "_buffered_text", None)
            if snapshot is not None:
                buffered_text = snapshot
            elif chunk.type == "finish" or (chunk.type == "text" and chunk.delta):
                buffered_text = ""
            yield chunk
            next_chunk = asyncio.create_task(iterator.__anext__())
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
