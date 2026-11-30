"""Propagate cancellation of an in-flight tools/call on its own MCP connection."""

from __future__ import annotations

import asyncio
import logging
from contextvars import ContextVar
from typing import Any

import anyio
from anyio.abc import ObjectSendStream
from mcp import ClientSession as SdkClientSession, types
from mcp.shared.message import SessionMessage


_sent_tool_request: ContextVar[types.RequestId | None] = ContextVar("sent_mcp_tool_request", default=None)


class _ToolRequestWriter(ObjectSendStream[SessionMessage]):
    def __init__(self, stream: ObjectSendStream[SessionMessage]) -> None:
        self._stream = stream

    async def send(self, item: SessionMessage) -> None:
        frame = item.message.root
        if isinstance(frame, types.JSONRPCRequest) and frame.method == "tools/call":
            # A receiver can take this frame while the sender is being
            # cancelled. Use its ID even if the handoff was not acknowledged.
            _sent_tool_request.set(frame.id)
        await self._stream.send(item)

    async def aclose(self) -> None:
        await self._stream.aclose()


class ClientSession(SdkClientSession):
    def __init__(self, read_stream, write_stream, *args, **kwargs) -> None:
        super().__init__(read_stream, _ToolRequestWriter(write_stream), *args, **kwargs)

    async def send_request(self, request, *args, **kwargs) -> Any:
        if not isinstance(request.root, types.CallToolRequest):
            return await super().send_request(request, *args, **kwargs)

        # The SDK assigns IDs inside send_request. Capture the actual outgoing
        # frame in this task, even when other calls share the same session.
        token = _sent_tool_request.set(None)
        try:
            return await super().send_request(request, *args, **kwargs)
        except asyncio.CancelledError:
            request_id = _sent_tool_request.get()
            if request_id is not None:
                notification = types.CancelledNotification(params=types.CancelledNotificationParams(
                    requestId=request_id, reason="Tool call interrupted by the client",
                ))
                try:
                    with anyio.move_on_after(0.5, shield=True):
                        await self.send_notification(types.ClientNotification(notification))
                except Exception:
                    logging.getLogger(__name__).debug("Could not send MCP tool cancellation", exc_info=True)
            raise
        finally:
            _sent_tool_request.reset(token)
