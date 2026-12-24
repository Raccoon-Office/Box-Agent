"""Apply the ordinary device protocol to a leased assistant session."""
from __future__ import annotations

import asyncio
from datetime import datetime
from typing import TYPE_CHECKING

from ..acp_content import device_state
from ..device_delegation import RESULT_FIELDS, turn_identity, valid_start_receipt
from ..session_log import run_session_write
from .acp import error, response
from .contracts import Json, encode
from .delegation import SessionExecutor
from .device_input import dispatch_payer
from .exchange import queue_packet

if TYPE_CHECKING:
    from .runtime import AgentRuntime


def request_approval(executor: SessionExecutor, progress: Json) -> None:
    """Queue a permission card once, then release the worker until its correlated reply."""
    lease = executor.batch.lease
    child = executor.store.child(lease, progress["operationId"])
    approval = progress["approval"]
    if (not child or child["stopped"] or child["status"] != "waiting_approval"
            or child["progress"].get("approval") != approval):
        return
    expiry = datetime.fromisoformat(approval["expiresAt"].replace("Z", "+00:00"))
    with executor.store.db.owned(lease) as tx:
        if expiry.timestamp() > tx.now():
            executor.connection.defer_approval(tx, child, approval, int(expiry.timestamp() * 1000))


async def accept_device_event(runtime: AgentRuntime, executor: SessionExecutor) -> bool:
    """Only acknowledge after the broker commits. Replay projects the last contiguous state."""
    batch = executor.batch
    lease, event = batch.lease, batch.events[0]
    data, rpc = event["payload"], event["acp"]
    operation = data["operationId"]

    def valid_payer() -> bool:
        with runtime.db.owned(lease) as tx:
            return bool(dispatch_payer(tx, batch))

    # Reject a mismatched account before advancing the shared device sequence.
    request = data.get("inputRequest")
    allowed = (not isinstance(request, dict) or "rawOutput" not in request
               or await asyncio.to_thread(valid_payer))
    child = await asyncio.to_thread(executor.store.child, lease, operation) if allowed else None
    supports_answer = child and child["progress"].get("_inputRespond") is True
    pending = None
    if allowed and not child and not data.get("statusOnly"):
        pending = await asyncio.to_thread(executor.store.unresolved_dispatch, lease, operation)
        supports_answer = pending and "input.respond" in pending[1].get("_deviceFeatures", [])
        if pending and pending[2] is not None:
            method, params, receipt = pending
            await asyncio.to_thread(executor.store.resolve, batch, operation, method, params, receipt)
            child, pending = receipt, None
        if pending:
            _, params, _ = pending
            accepted = {k: data.get(k) for k in ("deviceId", "sessionId", "turnId")}
            accepted["status"] = "accepted"
            if valid_start_receipt(accepted, params["deviceId"], params.get("sessionId")):
                child = accepted
    state = None
    progress = None
    reply = error(rpc, -32602, "Unknown or invalid device event")
    if child and turn_identity(child) == turn_identity(data):
        if isinstance(request, dict) and "rawOutput" in request and not supports_answer:
            # A task with no negotiated answer path can show its question,
            # but must not create a card the user cannot submit.
            data = {**data, "inputRequest": {"question": request.get("question")}}
        store, log = await runtime.cache.borrow(batch)
        broker = executor.bind_devices(log)
        try:
            record = broker.operations.get(operation)
            if (record and record["deviceId"] == child["deviceId"]
                    and not record.get("receiptVerificationRequired") and record["status"] != "rejected"):
                if not pending and record["status"] == "unknown_delivery":
                    # The original ACP receipt may have arrived after the dispatch deadline.
                    await run_session_write(log, broker.save, {
                        **record, "status": "accepted", "sessionId": child["sessionId"],
                        "turnId": child["turnId"], "startReceiptPending": False,
                        "receiptVerificationRequired": False,
                    })
                params = dict(version=1, sessionId=lease.scope.session_id, event=data)
                try:
                    ack = await run_session_write(log, broker.event, params)
                except (TypeError, ValueError, KeyError):
                    pass
                else:
                    if pending:
                        # The ordinary broker validated the event against the original
                        # operation and requested session. This is evidence of acceptance.
                        await asyncio.to_thread(executor.store.resolve, batch, operation, pending[0], pending[1],
                                                child, device_name=record.get("deviceName"))
                        current = broker.operations[operation]
                        if current.get("startReceiptPending"):
                            await run_session_write(log, broker.save, {**current, "startReceiptPending": False})
                    reply = response(rpc, ack)
                    current = broker.operations[operation]
                    snapshot = broker.state_snapshot(operation)
                    if snapshot and current["seq"] > 0:
                        state = device_state(lease.scope.session_id, snapshot, False, log.current_revision())
                        # Filter out buffered frames and private broker bookkeeping.
                        progress = {key: current[key] for key in (*RESULT_FIELDS, "operationId", "statusOnly")
                                    if key in current}
        finally:
            await broker.aclose()
            if log.failed:
                await asyncio.to_thread(log.close)
            else:
                runtime.cache.release(store, log)

    def commit() -> bool:
        with runtime.db.owned(lease) as tx:
            # The operation survives reconnection, the JSON-RPC ID does not.
            if event.pop("replyBinding", None) == lease.binding:
                queue_packet(tx, lease.scope, reply, batch.run_id)
            if state and tx.one("SELECT sid FROM agent_device_subscriptions WHERE sid=?", lease.key):
                queue_packet(tx, lease.scope, dict(jsonrpc="2.0", method="_session/device_state_update",
                                                   params=state), batch.run_id)
            # Persist the transition together with the ACK. A restarted worker resumes
            # the projection without answering the same request twice.
            if progress:
                event.update(type="session.updated", payload=progress)
            else:
                event.update(type="acp.recorded", payload={})
            tx.execute("UPDATE agent_inbox SET body=?,kind=? WHERE sid=? AND eid=? AND run=?",
                       encode(event), event["type"], lease.key, event["eventId"], batch.run_id)
            return progress is not None

    return await asyncio.to_thread(commit)
