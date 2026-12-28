"""Provider stream liveness control for the stable agent kernel."""

from __future__ import annotations

import asyncio
import math
import os
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from time import perf_counter

from ..api.delivery import allow_delta_batching
from ..schema import StreamEvent

_READ_AHEAD = 32
_MAX_DELTA_CHARS = 16384
_IMMEDIATE_DELTAS = 8
_BATCH_WINDOW = .032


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


@dataclass(frozen=True, slots=True)
class DeltaBatch:
    """Same-kind provider fragments. Guards still inspect each original boundary."""

    type: str
    parts: tuple[str, ...]


def _plain(chunk: StreamEvent) -> bool:
    return (type(chunk) is StreamEvent and chunk.type in ("text", "thinking")
            and bool(chunk.delta) and chunk.model_fields_set <= {"type", "delta"})


class _StreamReader:
    """One provider reader per request. Bound both read-ahead and synchronous bursts."""

    def __init__(self, batch_deltas: bool) -> None:
        self.pending: deque[StreamEvent] = deque()
        self.ready: asyncio.Future[None] | None = None
        self.space = asyncio.Event()
        self.closed = False
        self.batch_deltas = batch_deltas
        self.kind = ""
        self.immediate = 0
        self.timer: asyncio.TimerHandle | None = None

    def _signal(self, chunk: StreamEvent) -> None:
        if not self.batch_deltas or self.immediate or not _plain(chunk) or self.kind != chunk.type:
            self.notify()
        elif self.timer is None and self.ready is not None:
            self.timer = asyncio.get_running_loop().call_later(_BATCH_WINDOW, self.notify)

    def notify(self) -> None:
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None
        if self.ready is not None and not self.ready.done():
            self.ready.set_result(None)

    async def pump(self, iterator: AsyncIterator[StreamEvent]) -> None:
        try:
            while not self.closed:
                # Allow one large chunk or metadata event on its own. Never
                # prefetch across a control, usage, error or tool boundary.
                chars = 0
                while len(self.pending) < _READ_AHEAD and chars < _MAX_DELTA_CHARS:
                    try:
                        chunk = await anext(iterator)
                    except StopAsyncIteration:
                        return
                    if self.closed:
                        return
                    self.pending.append(chunk)
                    self._signal(chunk)
                    if not _plain(chunk):
                        break
                    chars += len(chunk.delta or "")
                self.notify()
                while self.pending:
                    self.space.clear()
                    await self.space.wait()
        finally:
            self.notify()

    def pop(self) -> StreamEvent | DeltaBatch:
        chunk = self.pending.popleft()
        if self.batch_deltas:
            if not _plain(chunk):
                self.kind = ""
            elif self.kind != chunk.type:
                # Stream short replies and the start of each new phase immediately.
                self.kind = chunk.type
                self.immediate = _IMMEDIATE_DELTAS - 1
            elif self.immediate:
                self.immediate -= 1
            elif self.pending:
                parts = [chunk.delta]
                remaining = _MAX_DELTA_CHARS - len(chunk.delta)
                while self.pending and self.pending[0].type == chunk.type and _plain(self.pending[0]):
                    remaining -= len(self.pending[0].delta)
                    if remaining < 0:
                        break
                    parts.append(self.pending.popleft().delta)
                if len(parts) > 1:
                    chunk = DeltaBatch(chunk.type, tuple(parts))
        if not self.pending:
            self.space.set()
        return chunk


async def stream_with_activity(
    stream: AsyncIterator[StreamEvent],
    *,
    stale_seconds: float,
    activity_interval_seconds: float,
    wait_cancelled: Callable[[], Awaitable[None]] | None = None,
    retain_cleanup: Callable[[asyncio.Task], None] | None = None,
    cleanup_grace_seconds: float = 2.0,
    batch_deltas: bool = False,
) -> AsyncIterator[StreamEvent | DeltaBatch]:
    """Wake on cancellation as well as provider data, heartbeats, and staleness."""
    iterator = stream.__aiter__()
    buffer = _StreamReader(batch_deltas and allow_delta_batching.get())
    reader: asyncio.Task[None] | None = None
    cancel_wait: asyncio.Future[None] | None = None
    try:
        if wait_cancelled is not None:
            cancel_wait = asyncio.ensure_future(wait_cancelled())
        read_started = perf_counter()
        reader = asyncio.create_task(buffer.pump(iterator))
        while True:
            if not buffer.pending and not reader.done():
                timeout = max(0.0, stale_seconds - (perf_counter() - read_started))
                ready = buffer.ready = asyncio.get_running_loop().create_future()
                try:
                    await asyncio.wait(
                        (ready,) if cancel_wait is None else (ready, cancel_wait),
                        timeout=min(activity_interval_seconds, timeout),
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    buffer.ready = None
                    buffer.notify()
            if cancel_wait is not None and cancel_wait.done():
                cancel_wait.result()
                return
            if not buffer.pending:
                if reader.done():
                    reader.result()
                    return
                stale_seconds_elapsed = perf_counter() - read_started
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
            yield buffer.pop()
            # Time spent delivering buffered events isn't provider inactivity.
            read_started = perf_counter()
    finally:
        buffer.closed = True
        buffer.notify()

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
                    await drain_provider(reader)
                else:
                    # Never close a generator concurrently with an outstanding __anext__.
                    cleanup = asyncio.create_task(drain_provider(reader))
                    retain_cleanup(cleanup)
                    done, _ = await asyncio.wait((cleanup,), timeout=cleanup_grace_seconds)
                    if done:
                        await cleanup
            finally:
                reader = None
                cancel_wait = None
