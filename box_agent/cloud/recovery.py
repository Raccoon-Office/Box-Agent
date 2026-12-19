"""Recovery policy for an interrupted batch under the main session's writer lock."""
from __future__ import annotations

import json
from typing import TYPE_CHECKING

from .contracts import Batch, Json

if TYPE_CHECKING:
    from .database import Tx


def interruption(batch: Batch) -> tuple[str, Json]:
    first = batch.events[0]
    route = first.get("acp", {})
    notice = {"state": "needs_recovery", "runId": batch.run_id}
    if route.get("background"):
        notice["triggerEventId"] = first["eventId"]
    # A waiting foreground RPC owns a fixed log position. Later prompts may
    # still make progress when only a background trigger has failed.
    return ("blocked" if route.get("turnId") else "suspended"), notice


def can_resume(tx: Tx, sid: str, rid: str, log_size: int) -> bool:
    """Never replay an old turn over newer history or another blocked writer."""
    if tx.one("SELECT 1 FROM agent_runs WHERE sid=? AND rid<>? AND state IN ('active','blocked')", sid, rid):
        return False
    run = tx.one("SELECT base_seq,suspend_seq FROM agent_runs WHERE sid=? AND rid=? "
                 "AND state IN ('suspended','blocked')", sid, rid)
    if not run or run["suspend_seq"] is None:
        return False
    marker = tx.one("SELECT m.generation,m.replacing_size,r.generation AS original,r.device_only "
                    "FROM agent_mongo_sessions m LEFT JOIN agent_suspended_logs r ON m.sid=r.sid AND r.rid=? "
                    "WHERE m.sid=?", rid, sid)
    if marker and (marker["replacing_size"] is not None or marker["original"] != marker["generation"]):
        return False
    if log_size == run["suspend_seq"]:
        return True
    # Allow only unstarted system triggers to pick up later context. A device
    # acknowledgement may already have saved device/state, before model input.
    if log_size < run["suspend_seq"] or tx.one(
            "SELECT 1 FROM agent_operations WHERE sid=? AND rid=?", sid, rid):
        return False
    source = tx.one("SELECT body FROM agent_inbox WHERE sid=? AND run=? AND state='suspended'", sid, rid)
    event = json.loads(source["body"]) if source else {}
    if not event.get("acp", {}).get("background") or event["type"] not in ("timer.triggered", "session.updated"):
        return False
    if marker:
        return bool(marker["device_only"])
    rows = tx.execute("SELECT body FROM agent_session_events WHERE sid=? AND seq>=? AND seq<?",
                      sid, run["base_seq"], run["suspend_seq"]).fetchall()
    return (len(rows) == run["suspend_seq"] - run["base_seq"]
            and all(json.loads(row["body"])["record"]["type"] == "device/state" for row in rows))
