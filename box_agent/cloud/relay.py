"""Transactional admission for ACP packets already routed by 2c."""
from __future__ import annotations

import json
from typing import TYPE_CHECKING

from . import input_receipts
from .acp import error, project, response, shared_reply
from .contracts import Batch, Json, Scope, digest, encode
from .interactions import claim_answer, record_cards, release_unread_answer

if TYPE_CHECKING:
    from .database import Database, Tx


def queue_packet(tx: Tx, scope: Scope, packet: Json, rid: str = "", *,
                 epoch: int | None = None, deadline: int | None = None, boundary: str | None = None) -> None:
    """Non-model RPC responses share the session's durable output sequence."""
    seq = tx.one("UPDATE agent_sessions SET outputs=outputs+1 WHERE sid=? RETURNING outputs",
                 scope.key)["outputs"]
    eid = digest(scope.key, seq)
    envelope = dict(scope=scope.wire(), sequence=seq, eventId=eid, packet=packet)
    if boundary:
        # Outbox bookkeeping only. The Redis publisher forwards the ACP packet unchanged.
        envelope["boundary"] = boundary
    if epoch is not None:
        envelope.update(runId=rid, ownerEpoch=epoch, deadlineAtMs=deadline)
    tx.execute("INSERT INTO agent_outbox(sid,seq,eid,body,rid) VALUES (?,?,?,?,?)",
               scope.key, seq, eid, encode(envelope), rid)


def queue_outputs(tx: Tx, batch: Batch, outputs: list[tuple[str, Json]]) -> list[Json]:
    """Project streaming output under the same writer lock as the Run."""
    packets = []
    for kind, data in outputs:
        boundary = "start" if data.get("messageStart") else None
        if kind == "input" and data.get("status", "injected") == "injected":
            boundary = "input"
        if kind == "input" and "control" in data:
            frames = input_receipts.settle(tx, batch, data["control"], data["status"])
        else:
            frames = project(batch, kind, data)
        for packet in frames:
            if packet.get("method") == "_session/device_state_update" and not tx.one(
                    "SELECT sid FROM agent_device_subscriptions WHERE sid=?", batch.lease.key):
                continue
            queue_packet(tx, batch.lease.scope, packet, batch.run_id, boundary=boundary)
            packets.append(packet)
    return packets


def missing_reply(tx: Tx, batch: Batch, payload: Json) -> str:
    """Recover only the last model message, excluding prior drafts and user echoes."""
    rows = tx.execute("SELECT body FROM agent_outbox WHERE sid=? AND rid=? ORDER BY seq DESC",
                      batch.lease.key, batch.run_id)
    chunks = []
    for row in rows:
        entry = json.loads(row["body"])
        update = entry["packet"].get("params", {}).get("update", {})
        kind = update.get("sessionUpdate")
        if entry.get("boundary") == "input" or kind in ("tool_call", "tool_call_update"):
            break
        if kind != "agent_message_chunk" or update.get("_meta", {}).get("inputStatus"):
            continue
        text = update.get("content", {}).get("text", "")
        if text and not payload.get("restored"):
            return ""
        chunks.append(text)
        if entry.get("boundary") == "start":
            break
    prefix = "".join(reversed(chunks))
    # An incompatible draft belongs to an earlier attempt. Never suppress the final answer.
    return payload["text"].removeprefix(prefix)


def finish_acp(tx: Tx, batch: Batch, kind: str, payload: Json, silent: bool) -> None:
    """Settle input, card and output state while the session writer still holds the transaction."""
    from .database import LostLease

    sid, rid = batch.lease.key, batch.run_id
    if not tx.one("SELECT 1 FROM agent_runs WHERE sid=? AND rid=? AND state='active'", sid, rid):
        raise LostLease("run no longer active")
    foreground = batch.events[0]["acp"].get("turnId")
    if foreground:
        if payload.get("text") and kind in ("completed", "waiting"):
            missing = missing_reply(tx, batch, payload)
            if missing:
                queue_outputs(tx, batch, [("text", {"delta": missing})])
        for packet in input_receipts.finish(tx, batch):
            queue_packet(tx, batch.lease.scope, packet, rid)
    if not silent:
        if kind == "waiting":
            payload = dict(payload, cards=record_cards(tx, batch, payload.get("cards", [])))
        if kind in ("cancelled", "error"):
            release_unread_answer(tx, batch)
        queue_outputs(tx, batch, [(kind, payload)])


def _control(tx: Tx, scope: Scope, event: Json) -> bool:
    """Resolve the *original* ACP turn under the same lock as Run start and finish."""
    request, data = event["acp"], event["payload"]
    kind = request["method"]
    rows = tx.execute("SELECT eid,body,run,state FROM agent_inbox WHERE sid=? AND kind='user.message' "
                      "AND state IN ('active','pending') ORDER BY position", scope.key)
    target = primary = None
    for row in rows:
        message = json.loads(row["body"])
        if row["state"] == "active" and primary is None:
            primary = message.get("acp", {}).get("turnId")
        if message.get("acp", {}).get("turnId") == data["turnId"]:
            target = row
            break
    if kind == "session/cancel":
        if target is None:
            return False
        if "operationId" in data:
            # A missing, stale or unrelated child must never fall back to stopping the main turn.
            operation = data["operationId"]
            if not tx.one("SELECT 1 FROM agent_operations WHERE sid=? AND rid=? AND operation=? "
                          "AND method IN ('session.start','session.send')", scope.key, target["run"], operation):
                return False
            event.update(type="run.cancel", payload={"runId": target["run"], "operationId": operation},
                         acp={"background": True})
            return True
        if target["state"] == "pending":
            message["acp"]["cancelRequested"] = True
            tx.execute("UPDATE agent_inbox SET body=? WHERE sid=? AND eid=?",
                       encode(message), scope.key, target["eid"])
            return False
        if primary != data["turnId"]:
            queue_packet(tx, scope, shared_reply(scope.session_id, data["turnId"], primary), target["run"])
            return False
        event.update(type="run.cancel", payload={"runId": target["run"]})
    elif target is None or target["state"] != "active":
        queue_packet(tx, scope, error(request, -32602, "No matching active prompt"))
        return False
    else:
        data["runId"] = target["run"]
        if kind == "_cancel_inject":
            if not input_receipts.can_withdraw(tx, scope.key, data):
                queue_packet(tx, scope, response(request, {"ok": False}))
                return False
            event["type"] = "acp.withdraw"
        else:
            receipt = input_receipts.admission(tx, scope.key, data)
            queue_packet(tx, scope, response(request, receipt))
            if not receipt.get("ok") or receipt.get("deduplicated"):
                return False
            event["type"] = "user.supplement"
    if event["type"] != "acp.withdraw":
        del event["acp"]
    return True


def _match_response(tx: Tx, sid: str, event: Json) -> bool:
    """Match outside the Run queue, even when another instance owns the Run."""
    packet = event["payload"]
    result = packet.get("result")
    if isinstance(result, dict) and result.get("status") == "accepted" and "instruction" in result:
        # Older device bridges echo the request. Keep the receipt, not a second copy of the task.
        packet = {**packet, "result": {k: v for k, v in result.items() if k != "instruction"}}
    row = tx.one("UPDATE agent_acp_calls SET reply=? WHERE sid=? AND rpc=? AND reply IS NULL "
                 "RETURNING operation,binding,deadline", encode(packet), sid, packet["id"])
    if not row:
        return False
    if row["binding"]:
        if row["deadline"] <= int(tx.now() * 1000) or "error" in packet:
            return False
        # Delegated approvals do not retain a worker or block later user turns.
        event.update(type="acp.decision", payload={**json.loads(row["binding"]), "reply": packet["result"]})
        return True
    # A write may have timed out or lost its owner before the receipt arrived.
    updated = tx.execute("UPDATE agent_operations SET check_at=? WHERE sid=? AND operation=? AND result IS NULL",
                         tx.now(), sid, row["operation"])
    if updated.rowcount:
        tx.execute("UPDATE agent_sessions SET ready=? WHERE sid=? AND (ready IS NULL OR ready>?)",
                   tx.now(), sid, tx.now())
    return False


def admit(db: Database, scope: Scope, entries: list[tuple[str, Json]]) -> None:
    """Deduplication, immediate replies and any control admission commit together."""
    sid = scope.key
    with db.tx() as tx:
        now = tx.now()
        tx.execute("INSERT INTO agent_sessions (sid,scope,created) VALUES (?,?,?) ON CONFLICT DO NOTHING",
                   sid, encode(scope.wire()), int(now * 1000))
        tx.one("SELECT sid FROM agent_sessions WHERE sid=?" + tx.lock, sid)
        wake = False
        for position, event in entries:
            if event["scope"] != scope.wire():
                raise ValueError("mismatched relay scope")
            eid, kind, data = event["eventId"], event["type"], event["payload"]
            if kind == "acp.response":
                if not _match_response(tx, sid, event):
                    continue
                kind, data = event["type"], event["payload"]
            if kind == "timer.triggered":
                eid = digest("timer", data["scheduleId"], data["scheduledAt"])
            received = tx.execute(
                "INSERT INTO agent_inbox (sid,eid,position,body,kind,operation,received,state) "
                "VALUES (?,?,?,?,?,?,?,'done') ON CONFLICT DO NOTHING",
                sid, eid, position, "{}", kind, data.get("operationId"), int(now * 1000),
            )
            if not received.rowcount:
                continue
            if kind == "acp.reply":
                if data.get("states"):
                    tx.execute("INSERT INTO agent_device_subscriptions(sid) VALUES(?) ON CONFLICT DO NOTHING", sid)
                elif "states" in data:
                    tx.execute("DELETE FROM agent_device_subscriptions WHERE sid=?", sid)
                queue_packet(tx, scope, data["packet"])
                continue
            if kind == "user.message" and "decision" in data and not claim_answer(tx, sid, event):
                queue_packet(tx, scope, error(event["acp"], -32602, "Invalid, expired or answered user request"))
                continue
            if kind == "acp.control" and not _control(tx, scope, event):
                continue
            run = event["payload"]["runId"] if event["type"] == "user.supplement" else None
            tx.execute("UPDATE agent_inbox SET state='pending',kind=?,body=?,run=? WHERE sid=? AND eid=?",
                       event["type"], encode(event), run, sid, eid)
            wake = True
        if wake:
            tx.execute("UPDATE agent_sessions SET ready=? WHERE sid=? AND (ready IS NULL OR ready>?)",
                       now, sid, now)
