"""Track MCP request delivery and propagate cancellation at the SDK transport boundaries."""

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from typing import Any

import anyio
import httpx
from anyio import BrokenResourceError, ClosedResourceError, EndOfStream
from anyio.abc import ObjectReceiveStream, ObjectSendStream
from mcp import ClientSession as SDKClientSession, types
from mcp.shared.exceptions import McpError


class RequestNotSent(ClosedResourceError):
    """The transport did not accept the outgoing request."""


class SessionRejected(McpError):
    """The HTTP peer rejected this request's session ID."""


class HttpServerError(McpError):
    """An HTTP 5xx for one RPC, distinct from a server-sent JSON-RPC error."""

    def __init__(self, status_code: int):
        self.status_code = status_code
        super().__init__(types.ErrorData(code=-32000, message=f"HTTP {status_code}: MCP request outcome unknown"))


class ReplyBodyLost(Exception):
    """This POST lost its reply while other requests on the session can still complete."""


@dataclass
class _PendingRequest:
    handoff: asyncio.Future[None]
    request_id: int | str | None = None
    reply: types.JSONRPCResponse | types.JSONRPCError | None = None
    failure: Exception | None = None
    waiter: asyncio.Task | None = None
    app_tool: bool = False
    http_response: httpx.Response | None = None

    @property
    def http_server_error(self) -> bool:
        return self.http_response is not None and self.http_response.is_server_error

    @property
    def http_body_ended(self) -> bool:
        return self.http_response is not None and self.http_response.is_closed

    def transport_failure(self) -> Exception:
        if self.failure is not None:
            return self.failure
        if self.request_id is None:
            return RequestNotSent("MCP session closed before send")
        if self.http_body_ended:
            return ReplyBodyLost("MCP tool response body ended without a reply")
        return ClosedResourceError("MCP session closed without a reply")


# Only wait for the local writer to settle when EOF races a backpressured send.
_HANDOFF_CLOSE_TIMEOUT = 1.0
_sending: ContextVar[_PendingRequest | None] = ContextVar("mcp_sending_request", default=None)


@dataclass
class _ToolDeadline:
    recover: Callable[[], Awaitable[types.CallToolResult]] | None = None
    result: types.CallToolResult | None = None


_tool_deadline: ContextVar[_ToolDeadline | None] = ContextVar("mcp_tool_deadline", default=None)


@asynccontextmanager
async def preserve_tool_outcome_at_deadline(timer: AbstractAsyncContextManager) -> AsyncIterator[_ToolDeadline]:
    """Use this tools/call's recorded reply or transport loss only for its owning execution timeout."""
    deadline = _ToolDeadline()
    token = _tool_deadline.set(deadline)
    try:
        async with timer:
            yield deadline
    except TimeoutError:
        if deadline.recover is None:
            raise
        deadline.result = await deadline.recover()
    finally:
        deadline.recover = None
        _tool_deadline.reset(token)


class _SendStream(ObjectSendStream[Any]):
    def __init__(self, stream: ObjectSendStream[Any], register: Callable[[int | str, _PendingRequest], None]):
        self._stream = stream
        self._register = register

    async def send(self, item: Any) -> None:
        message = item.message.root
        request = _sending.get()
        if request is None or not isinstance(message, types.JSONRPCRequest):
            await self._stream.send(item)
            return
        self._register(message.id, request)
        try:
            await self._stream.send(item)
        except (ClosedResourceError, BrokenResourceError, EndOfStream) as error:
            request.failure = RequestNotSent("MCP request stream closed before send")
            raise request.failure from error
        finally:
            request.handoff.set_result(None)

    async def aclose(self) -> None:
        await self._stream.aclose()


class _ReceiveStream(ObjectReceiveStream[Any]):
    def __init__(self, stream: ObjectReceiveStream[Any], pending: dict[int | str, _PendingRequest],
                 on_eof: Callable[[], Awaitable[None]]):
        self._stream = stream
        self._pending = pending
        self._on_eof = on_eof

    async def receive(self) -> Any:
        try:
            item = await self._stream.receive()
        except (EndOfStream, ClosedResourceError, BrokenResourceError):
            await self._on_eof()
            raise
        if isinstance(item, Exception):
            # HTTPX keeps the originating POST even when the SDK drops its RPC ID.
            try:
                source = item.request
            except (AttributeError, RuntimeError):
                return item
            for call in self._pending.values():
                if (call.reply is None and call.app_tool and call.waiter is not None
                        and call.http_response is not None and call.http_response.request is source):
                    call.failure = ReplyBodyLost("MCP tool response body interrupted")
                    call.waiter.cancel()
                    break
        else:
            message = item.message.root
            if isinstance(message, (types.JSONRPCResponse, types.JSONRPCError)):
                request = self._pending.get(message.id)
                if request is not None:
                    request.reply = message
        return item

    async def aclose(self) -> None:
        await self._stream.aclose()


class ClientSession(SDKClientSession):
    """Keep wire replies and HTTP refusals distinct from errors synthesized during SDK teardown."""

    def __init__(self, read_stream: ObjectReceiveStream[Any], write_stream: ObjectSendStream[Any],
                 *args: Any, on_eof: Callable[[], None] | None = None, **kwargs: Any):
        self._pending_requests: dict[int | str, _PendingRequest] = {}
        self.http_ready = False
        self._close_signal: asyncio.Future[None] | None = None
        self._requests_closed = False
        self._drained: asyncio.Event | None = None

        async def read_eof() -> None:
            if on_eof is not None:
                on_eof()
            self._close_requests()
            if self._pending_requests:
                # Let the SDK's send_request calls release their waiters before
                # its receive loop iterates those same waiters in EOF cleanup.
                self._drained = asyncio.Event()
                await self._drained.wait()

        super().__init__(_ReceiveStream(read_stream, self._pending_requests, read_eof),
                         _SendStream(write_stream, self._register_request), *args, **kwargs)

    def _register_request(self, request_id: int | str, request: _PendingRequest) -> None:
        if self._requests_closed:
            raise RequestNotSent("MCP session closed before send")
        request.request_id = request_id
        self._pending_requests[request_id] = request

    def fail_http_request(self, request_id: int | str, response: httpx.Response) -> None:
        # Wake only the SDK waiter. Routing a synthetic response back through the
        # receive loop can close that loop if the request deadline just expired.
        call = self._pending_requests.get(request_id)
        if call is None or call.reply is not None or call.waiter is None:
            return
        call.http_response = response
        error = HttpServerError(response.status_code)
        call.failure = ReplyBodyLost(str(error)) if call.app_tool else error
        call.waiter.cancel()

    def observe_http_response(self, response: httpx.Response, get_session_id: Callable[[], str | None] | None) -> None:
        if response.request.method != "POST":
            return
        rejected = response.status_code == 404
        if rejected:
            session_id = response.request.headers.get("mcp-session-id")
            if not session_id or (get_session_id is not None and get_session_id() != session_id):
                return
        elif (not response.is_success or response.status_code == 202
              or not response.headers.get("content-type", "").lower().startswith(("application/json", "text/event-stream"))
              or not any(call.app_tool for call in self._pending_requests.values())):
            return
        try:
            frame = json.loads(response.request.content)
        except (RuntimeError, ValueError, TypeError):
            return
        # A response to a server-initiated request can share our request ID.
        if (not isinstance(frame, dict) or not isinstance(frame.get("method"), str)
                or type(frame.get("id")) not in (int, str)):
            return
        call = self._pending_requests.get(frame["id"])
        if call is None:
            return
        if rejected:
            call.failure = SessionRejected(types.ErrorData(code=32600, message="Session terminated"))
        elif call.app_tool:
            call.http_response = response

    def _close_requests(self) -> None:
        self._requests_closed = True
        if self._close_signal is not None and not self._close_signal.done():
            self._close_signal.set_result(None)

    async def send_request(self, request: Any, result_type: type[Any], *args: Any, **kwargs: Any) -> Any:
        if self._requests_closed:
            raise RequestNotSent("MCP session closed")
        if self._close_signal is None:
            self._close_signal = asyncio.get_running_loop().create_future()
        call = _PendingRequest(asyncio.get_running_loop().create_future())
        deadline = _tool_deadline.get() if isinstance(request.root, types.CallToolRequest) else None
        token = _sending.set(call)
        try:
            pending = asyncio.create_task(super().send_request(request, result_type, *args, **kwargs))
            call.waiter = pending
            call.app_tool = deadline is not None
        finally:
            _sending.reset(token)
        try:
            return await self._wait_for_reply(pending, call, result_type)
        except asyncio.CancelledError:
            if (deadline is not None
                    and (call.reply is not None or self._requests_closed or call.failure or call.http_body_ended)):
                deadline.recover = partial(self._recover_tool_result, request.root.params.name, call)
            if (isinstance(request.root, types.CallToolRequest) and call.request_id is not None
                    and call.reply is None and not self._requests_closed and not call.http_server_error
                    and not isinstance(call.failure, (RequestNotSent, SessionRejected))):
                # Use the actual outgoing ID, including a cancelled handoff. A
                # recorded reply or refusal leaves no in-flight call to cancel.
                notification = types.CancelledNotification(params=types.CancelledNotificationParams(
                    requestId=call.request_id, reason="Tool call interrupted by the client",
                ))

                async def send_cancel_notification() -> None:
                    with anyio.move_on_after(0.5, shield=True):
                        await self.send_notification(types.ClientNotification(notification))

                try:
                    # The notification's timeout must not cancel the task whose
                    # execution deadline or caller cancellation we are preserving.
                    notification_task = asyncio.create_task(
                        send_cancel_notification(), name="mcp-tool-cancellation",
                    )
                    try:
                        await asyncio.shield(notification_task)
                    finally:
                        if not notification_task.done():
                            notification_task.cancel()
                        await asyncio.gather(notification_task, return_exceptions=True)
                except Exception:
                    logging.getLogger(__name__).debug("Could not send MCP tool cancellation", exc_info=True)
            raise

    async def _recover_tool_result(self, name: str, call: _PendingRequest) -> types.CallToolResult:
        if isinstance(call.failure, SessionRejected) or call.reply is None:
            raise call.transport_failure()
        if isinstance(call.reply, types.JSONRPCError):
            raise McpError(call.reply.error)
        result = types.CallToolResult.model_validate(call.reply.result)
        if not result.isError:
            # Validate the received response just as the SDK would. Discovery already
            # cached this tool's schema; never send another request after the deadline.
            if name not in self._tool_output_schemas:
                raise ValueError("Cannot validate the received MCP tool result without its cached schema")
            await self._validate_tool_result(name, result)
        return result

    async def _wait_for_reply(self, pending: asyncio.Task, call: _PendingRequest, result_type: type[Any]) -> Any:
        try:
            await asyncio.wait((pending, self._close_signal), return_when=asyncio.FIRST_COMPLETED)
            if (not pending.done() and call.request_id is not None and not call.handoff.done()
                    and call.reply is None and call.failure is None):
                # A queued send may still receive a definite refusal from transport teardown.
                # A consumer may also have taken the message just before the sender wakes.
                await asyncio.wait((call.handoff,), timeout=_HANDOFF_CLOSE_TIMEOUT)
            if call.failure is not None and (call.reply is None or isinstance(call.failure, SessionRejected)):
                raise call.failure
            if isinstance(call.reply, types.JSONRPCError):
                raise McpError(call.reply.error)
            # The dispatcher can stop between reading a reply and waking its caller.
            if isinstance(call.reply, types.JSONRPCResponse) and (not pending.done() or pending.cancelled()):
                return result_type.model_validate(call.reply.result)
            if pending.done():
                try:
                    return pending.result()
                except McpError as error:
                    if (self._requests_closed and call.reply is None
                            and error.error.code == types.CONNECTION_CLOSED and error.error.message == "Connection closed"):
                        raise ClosedResourceError("MCP session closed") from error
                    raise
            raise call.transport_failure()
        finally:
            if not pending.done():
                pending.cancel()
            try:
                await asyncio.gather(pending, return_exceptions=True)
            finally:
                # The SDK task's copied _sending context already points to call.
                call.waiter = None
                if call.request_id is not None:
                    self._pending_requests.pop(call.request_id, None)
                if self._drained is not None and not self._pending_requests:
                    self._drained.set()

    async def __aexit__(self, *args: Any) -> bool | None:
        self._close_requests()
        return await super().__aexit__(*args)
