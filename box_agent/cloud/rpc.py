"""Reverse ACP requests over the same durable Redis stream as ordinary updates."""
from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable
from contextvars import ContextVar
from typing import Any
from uuid import uuid4

from acp import RequestError
from acp.schema import RequestPermissionRequest, RequestPermissionResponse

from ..acp_content import device_permission
from ..device_delegation import DeviceDelegations, RPC_TIMEOUT_SECONDS
from . import wakeup
from .backend import BackendError
from .contracts import Batch, Json, Lease, digest, encode
from .database import Database, Tx
from .delegation import defer_grant_resume
from .relay import queue_packet
from .remote_io import awaiting_reply, tool_io

# One lease can ask about multiple devices in parallel. Account by lease,
# without sharing an event-loop primitive between worker processes.
grant_wait: ContextVar[Callable[[Lease, int], asyncio.Event | None] | None] = ContextVar(
    "grant_wait", default=None)


def _permission(session_id: str, tool_call: Any, options: list, **meta: Any) -> Json:
    request = RequestPermissionRequest(session_id=session_id, tool_call=tool_call, options=options,
                                       field_meta=meta or None)
    return request.model_dump(mode="json", by_alias=True, exclude_none=True)


class RedisACPConnection:
    """The agent side of ACP. Response admission does not require the caller's lease."""

    def __init__(self, db: Database, batch: Batch):
        self.db = db
        self.batch = batch

    def _register(self, tx: Tx, method: str, params: Json, operation: str, deadline: int,
                  binding: Json | None = None) -> int:
        lease = self.batch.lease
        if params["sessionId"] != lease.scope.session_id:
            raise ValueError("wrong ACP parent")
        signature = digest(method, params, binding)
        previous = tx.one("SELECT signature,deadline FROM agent_acp_calls WHERE sid=? AND operation=?",
                          lease.key, operation)
        if previous:
            if previous["signature"] != signature:
                raise BackendError("operation_conflict")
            return previous["deadline"]
        now = int(tx.now() * 1000)
        if deadline <= now:
            raise BackendError("delivery_not_sent")
        # Keep unanswered writes for reconciliation. Drop expired transient reads and grants.
        tx.execute("DELETE FROM agent_acp_calls WHERE sid=? AND deadline<? AND NOT EXISTS "
                   "(SELECT 1 FROM agent_operations o WHERE o.sid=agent_acp_calls.sid "
                   "AND o.operation=agent_acp_calls.operation AND o.result IS NULL)", lease.key, now - 60000)
        rpc_id = "as-" + uuid4().hex
        tx.execute("INSERT INTO agent_acp_calls(sid,rpc,operation,signature,deadline,binding) VALUES(?,?,?,?,?,?)",
                   lease.key, rpc_id, operation, signature, deadline, encode(binding) if binding else None)
        # Background cancellation must recheck the current device grant after
        # the prompt is complete. Authorize only this specific directory read.
        if self.batch.reconcile_operation and method == "_device/request" and params["operation"] == "list":
            tx.execute("INSERT INTO agent_stop_probes(sid,operation,target,epoch) VALUES(?,?,?,?)",
                       lease.key, operation, self.batch.reconcile_operation, lease.epoch)
        packet = dict(jsonrpc="2.0", id=rpc_id, method=method, params=params)
        queue_packet(tx, lease.scope, packet, self.batch.run_id, epoch=lease.epoch, deadline=deadline)
        return deadline

    def prepare(self, tx: Tx, payload: Json) -> int:
        """Reserve the operation and append its request in the same transaction."""
        limit = DeviceDelegations.dispatch_deadline()
        remaining = limit - time.monotonic() if limit is not None else RPC_TIMEOUT_SECONDS
        if payload["operation"] == "session.wait":
            remaining += min(60000, max(0, payload["args"].get("timeoutMs", 0))) / 1000
        return self._register(tx, "_device/request", payload, payload["operationId"],
                              int((time.time() + remaining) * 1000))

    def defer_approval(self, tx: Tx, child: Json, approval: Json, deadline: int) -> None:
        scope = self.batch.lease.scope
        params = _permission(**device_permission(scope.session_id, child["deviceId"], approval))
        binding = dict(operationId=child["operationId"], requestId=approval["approvalRequestId"])
        self._register(tx, "session/request_permission", params, digest("approval", binding), deadline, binding)

    def _begin(self, payload: Json) -> int:
        with self.db.owned(self.batch.lease) as tx:
            return self.prepare(tx, payload)

    def _read(self, operation: str) -> Json | None:
        lease = self.batch.lease
        with self.db.tx(single=True) as tx:
            row = tx.one("SELECT reply FROM agent_acp_calls WHERE sid=? AND operation=?", lease.key, operation)
        if not row or not row["reply"]:
            return None
        self.db.check(lease)
        packet = json.loads(row["reply"])
        if "error" in packet:
            error = packet["error"]
            raise RequestError(error["code"], error["message"], error.get("data"))
        return packet["result"]

    async def recover(self, operation: str) -> Json:
        result = await asyncio.to_thread(self._read, operation)
        if result is None:
            raise BackendError("outcome_unknown", uncertain=True)
        return result

    async def await_existing(self, operation: str) -> Json:
        """A replacement worker may wait for the original reply, never reissue a human answer."""
        def pending_deadline() -> int:
            with self.db.owned(self.batch.lease) as tx:
                row = tx.one("SELECT deadline FROM agent_acp_calls WHERE sid=? AND operation=?",
                             self.batch.lease.key, operation)
                if row is None:
                    raise BackendError("outcome_unknown", uncertain=True)
                return row["deadline"]

        deadline = await asyncio.to_thread(pending_deadline)
        if deadline <= time.time() * 1000:
            # A replacement may still recover a write's recorded outcome.
            return await self.recover(operation)
        return await self._wait(operation, deadline)

    async def _wait(self, operation: str, deadline: int) -> Json:
        if deadline <= time.time() * 1000:
            raise BackendError("outcome_unknown", uncertain=True)
        # A reply may already have committed before this worker started listening.
        # Later hints (including ones during a read) bypass the fallback delay.
        delay = 0.08
        with wakeup.listen(self.batch.lease.key) as changed:
            while True:
                result = await asyncio.to_thread(self._read, operation)
                if result is not None:
                    return result
                left = deadline / 1000 - time.time()
                if left <= 0:
                    raise BackendError("outcome_unknown", uncertain=True)
                awaiting_reply(operation)
                await wakeup.wait(changed, min(left, delay))
                delay = min(0.4, delay * 2)

    async def ext_method(self, method: str, params: Json) -> Json:
        if method != "device/request":
            raise ValueError("unsupported ACP extension")
        deadline = await asyncio.to_thread(self._begin, params)
        wakeup.publish()
        with tool_io(params["operation"], reply=params["operationId"]):
            return await self._wait(params["operationId"], deadline)

    async def request_permission(self, session_id: str, tool_call: Any, options: list,
                                 **kwargs: Any) -> RequestPermissionResponse:
        params = _permission(session_id, tool_call, options, **kwargs)
        operation = tool_call.tool_call_id

        def begin() -> int:
            with self.db.owned(self.batch.lease) as tx:
                return self._register(tx, "session/request_permission", params, operation,
                                      int((tx.now() + 120) * 1000))

        deadline = await asyncio.to_thread(begin)
        wakeup.publish()
        notify = grant_wait.get()
        if notify:
            notify(self.batch.lease, 1)
        cancelled = False
        try:
            result = await self._wait(operation, deadline)
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            if notify:
                ticket = notify(self.batch.lease, -1)
                if ticket is not None and not defer_grant_resume(ticket) and not cancelled:
                    await ticket.wait()
        return RequestPermissionResponse.model_validate(result)
