"""Durable host receipts for run-scoped supplements, separate from the Session Log."""
from __future__ import annotations

import json
from typing import TYPE_CHECKING

from ..acp_content import prompt_input
from ..injections import InjectionStatus
from .acp import project, response
from .contracts import Batch, Json, encode

if TYPE_CHECKING:
    from .database import Tx


def _supplements(tx: Tx, sid: str, rid: str) -> list[Json]:
    rows = tx.execute("SELECT body FROM agent_inbox WHERE sid=? AND run=? AND kind='user.supplement' "
                      "ORDER BY position", sid, rid)
    return [json.loads(row["body"]) for row in rows]


def input_facts(tx: Tx, sid: str, iid: str) -> Json | None:
    """Read business receipts only for migrated sessions, never the obsolete log."""
    row = tx.one("SELECT i.input_id,i.kind,i.fingerprint FROM agent_mongo_sessions m "
                 "LEFT JOIN agent_input_receipts i ON i.sid=m.sid AND i.input_id=? WHERE m.sid=?", iid, sid)
    if row is not None:
        return dict(row) if row["input_id"] is not None else None
    row = tx.one("SELECT body FROM agent_session_events WHERE sid=? AND input_id=? LIMIT 1", sid, iid)
    return json.loads(row["body"])["record"]["data"]["input_facts"] if row else None


def _committed(tx: Tx, sid: str, data: Json) -> bool | None:
    """None means not recorded. False means this ID committed with a different input."""
    iid = data["injectionId"]
    facts = input_facts(tx, sid, iid)
    if facts is None:
        return None
    return (facts.get("kind") == "user_supplement"
            and facts.get("fingerprint") == prompt_input(data["prompt"], {}, iid).fingerprint())


def admission(tx: Tx, sid: str, data: Json) -> Json:
    """Check both pending IDs and durable history before promising acceptance."""
    iid = data["injectionId"]
    receipt = {"ok": True, "injectionId": iid, "status": InjectionStatus.PENDING.value}
    conflict = {"error": "INJECTION_IDEMPOTENCY_CONFLICT", "injectionId": iid}
    for event in _supplements(tx, sid, data["runId"]):
        prior = event["payload"]
        if prior.get("injectionId") != iid:
            continue
        if any(prior.get(k) != data.get(k) for k in ("prompt", "artifacts", "turnId")):
            return conflict
        return dict(receipt, deduplicated=True, status=prior.get("status", receipt["status"]))
    committed = _committed(tx, sid, data)
    if committed:
        return dict(receipt, deduplicated=True, status=InjectionStatus.INJECTED.value)
    if committed is False or tx.one("SELECT 1 FROM agent_inbox WHERE sid=? AND eid=? AND kind='user.message'",
                                    sid, iid):
        return conflict
    return receipt


def can_withdraw(tx: Tx, sid: str, data: Json) -> bool:
    """One member of a merged reply may not withdraw a sibling's supplement."""
    return any(item["payload"].get("turnId") == data["turnId"]
               and item["payload"].get("injectionId") == data["injectionId"]
               and "status" not in item["payload"]
               for item in _supplements(tx, sid, data["runId"]))


def settle(tx: Tx, batch: Batch, event: Json, status: str) -> list[Json]:
    """Mark processed and emit its sole terminal update in the same transaction."""
    data = dict(event["payload"], status=status)
    updated = tx.execute("UPDATE agent_inbox SET state='done',run=?,body=? "
                         "WHERE sid=? AND eid=? AND state='pending' AND kind='user.supplement'",
                         batch.run_id, encode(dict(event, payload=data)), batch.lease.key, event["eventId"])
    if not updated.rowcount:
        return []
    if status == InjectionStatus.INJECTED.value:
        data["text"] = prompt_input(data["prompt"], {}, data["injectionId"]).user_text
    return project(batch, "input", data)


def withdraw(tx: Tx, batch: Batch, event: Json, removed: bool) -> list[Json]:
    updated = tx.execute("UPDATE agent_inbox SET state='done',run=? WHERE sid=? AND eid=? AND state='pending'",
                         batch.run_id, batch.lease.key, event["eventId"])
    if not updated.rowcount:
        return []
    packets = [response(event["acp"], {"ok": removed})]
    if removed:
        for item in _supplements(tx, batch.lease.key, batch.run_id):
            if item["payload"].get("injectionId") == event["payload"]["injectionId"]:
                packets.extend(settle(tx, batch, item, InjectionStatus.CANCELLED.value))
    return packets


def recover(tx: Tx, batch: Batch) -> list[Json]:
    """Restore attachment grants only for consumed inputs of this exact Run."""
    return [event for event in _supplements(tx, batch.lease.key, batch.run_id)
            if "injectionId" in event["payload"]
            and event["payload"].get("status", "injected") == "injected"
            and _committed(tx, batch.lease.key, event["payload"])]


def finish(tx: Tx, batch: Batch) -> list[Json]:
    """Resolve even the controls arriving after the last runtime poll, before the prompt result."""
    packets = []
    sid = batch.lease.key
    rows = tx.execute("SELECT eid,kind,body FROM agent_inbox WHERE sid=? AND state='pending' "
                      "AND (kind IN ('acp.withdraw','user.supplement') OR "
                      "(kind='run.cancel' AND operation IS NULL)) ORDER BY position", sid).fetchall()
    for row in rows:
        event = json.loads(row["body"])
        data = event["payload"]
        if data.get("runId") != batch.run_id:
            continue
        if row["kind"] == "run.cancel":
            tx.execute("UPDATE agent_inbox SET state='done',run=? WHERE sid=? AND eid=?",
                       batch.run_id, sid, row["eid"])
        elif "injectionId" not in data or not batch.events[0]["acp"].get("turnId"):
            continue
        elif event["type"] == "acp.withdraw":
            packets.extend(withdraw(tx, batch, event, False))
        else:
            status = InjectionStatus.INJECTED if _committed(tx, sid, data) else InjectionStatus.DISCARDED
            packets.extend(settle(tx, batch, event, status.value))
    return packets
