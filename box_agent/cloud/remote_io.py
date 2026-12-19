"""Cooperative waits at cloud request boundaries. Only the Worker grants capacity."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import aclosing, contextmanager
from contextvars import ContextVar
from functools import wraps
from typing import Any, Iterator

from ..kernel.stream_controller import wait_for_stream_capacity
from ..llm.base import closing_llm_stream
from ..schema import StreamEvent
from .wait_capacity import WaitSignal, remote_wait

_DELAY = .030


async def resume(kind: str) -> None:
    # A cancelled provider read or tool invocation may be converted into a
    # recoverable result by its caller. The ticket belongs to the whole lease.
    notify = remote_wait.get()
    if notify is not None:
        ticket = notify(kind, 0)
        if ticket is not None:
            if kind == "model":
                await wait_for_stream_capacity(ticket)
            else:
                await ticket.wait()


class _Wait:
    def __init__(self, notify: WaitSignal, kind: str):
        self.notify = notify
        self.kind = kind
        self.parked = False
        self.timer = asyncio.get_running_loop().call_later(_DELAY, self._park)

    def _park(self) -> None:
        self.parked = True
        self.notify(self.kind, 1)

    def finish(self) -> asyncio.Event | None:
        self.timer.cancel()
        if self.parked:
            self.parked = False
            return self.notify(self.kind, -1)
        return None


_TEXT_FIELDS = frozenset({"type", "delta"})
_ACTIVITY_FIELDS = frozenset({"type", "activity"})


def _stream_only(event: StreamEvent) -> bool:
    if not isinstance(event, StreamEvent):
        return False
    if event.type == "text":
        return event.model_fields_set <= _TEXT_FIELDS
    # Both providers send this heartbeat *before* the first visible text.
    # Tool-argument activity must still return to the foreground.
    return (event.type == "activity" and event.model_fields_set <= _ACTIVITY_FIELDS
            and (event.activity or {}).get("phase") in ("provider_stream", "provider_wait"))


async def model_chunks(source: AsyncIterator[StreamEvent], *, stream_text: bool) -> AsyncIterator[StreamEvent]:
    """Keep one loan across consecutive display deltas, without reading ahead."""
    async with closing_llm_stream(source) as stream:
        notify = remote_wait.get()
        if notify is None:
            async for event in stream:
                yield event
            return
        iterator = aiter(stream)
        while True:
            wait = _Wait(notify, "model")
            interrupted = False
            try:
                event = await anext(iterator)
                # The timer spans the whole text sequence. A fast first token
                # followed by a long stream must also free the foreground.
                while stream_text and _stream_only(event):
                    yield event
                    event = await anext(iterator)
            except StopAsyncIteration:
                return
            except (asyncio.CancelledError, GeneratorExit):
                interrupted = True
                raise
            finally:
                ticket = wait.finish()
                if ticket is not None and not interrupted:
                    await wait_for_stream_capacity(ticket)
            # Including thinking, tool arguments, usage and the terminal event.
            yield event


class SummaryClient:
    """Pass through the selected client, including its exact stream and clone signatures."""

    def __init__(self, client: Any):
        self._client = client

        @wraps(client.generate_stream)
        async def stream(*args: Any, **kwargs: Any):
            await resume("model")
            source = client.generate_stream(*args, **kwargs)
            async with aclosing(model_chunks(source, stream_text=False)) as events:
                async for chunk in events:
                    yield chunk

        self.generate_stream = stream
        clone = getattr(client, "for_model", None)
        if callable(clone):
            @wraps(clone)
            def for_model(*args: Any, **kwargs: Any):
                return SummaryClient(clone(*args, **kwargs))

            self.for_model = for_model

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)


class _ToolCall:
    """Only the final RPC of a serial tool may lend its slot."""

    def __init__(self, operation: str, notify: WaitSignal):
        self.operation = operation
        self.notify = notify
        self.wait: _Wait | None = None
        self.reply: str | None = None
        self.ticket: asyncio.Event | None = None
        self.closed = False

    def finish_io(self) -> None:
        if self.wait is not None:
            self.ticket = self.wait.finish()
            self.wait = None


_call: ContextVar[_ToolCall | None] = ContextVar("cloud_tool_call", default=None)


def awaiting_reply(operation_id: str) -> None:
    # A slow initial PG check alone does not imply a remote device wait.
    call = _call.get()
    if call is not None and not call.closed and call.reply == operation_id and call.wait is None:
        call.wait = _Wait(call.notify, "tool")


async def before_retry(operation: str) -> None:
    call = _call.get()
    if call is not None and not call.closed and call.operation == operation and call.ticket is not None:
        await call.ticket.wait()
        call.ticket = None


@contextmanager
def tool_io(operation: str, *, reply: str | None = None) -> Iterator[None]:
    call = _call.get()
    if (call is None or call.closed or call.operation != operation or call.wait is not None
            or call.ticket is not None):
        yield
        return
    call.reply = reply
    if reply is None:
        call.wait = _Wait(call.notify, "tool")
    try:
        yield
    finally:
        call.reply = None
        # Do not await a ticket inside a device deadline or before the durable
        # operation receipt. The outer invocation owns re-entry to the kernel.
        call.finish_io()


def bind_tool(tool: Any, operation: str, stack: Any) -> None:
    from .rpc import grant_wait

    execute = tool.execute

    @wraps(execute)
    async def guarded(**arguments: Any):
        notify = remote_wait.get()
        if notify is None:
            return await execute(**arguments)
        await resume("tool")
        if operation == "session.wait" and len(arguments.get("targets") or []) != 1:
            # One branch waiting for permission cannot speak for its siblings.
            token = grant_wait.set(None)
            try:
                return await execute(**arguments)
            finally:
                grant_wait.reset(token)
        call = _ToolCall(operation, notify)
        binding = _call.set(call)
        cancelled = False
        try:
            return await execute(**arguments)
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            _call.reset(binding)
            # A shielded dispatch may outlive the cancelled invocation.
            call.closed = True
            call.finish_io()
            if not cancelled:
                if call.ticket is not None:
                    await call.ticket.wait()
                else:
                    await resume("tool")

    tool.execute = guarded
    stack.callback(delattr, tool, "execute")
