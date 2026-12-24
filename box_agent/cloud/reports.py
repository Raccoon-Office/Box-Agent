"""Reconcile complete autonomous reports, independently of WebSocket lifetimes."""
from __future__ import annotations

import json
from typing import TYPE_CHECKING

from .contracts import Json, Scope

if TYPE_CHECKING:
    from .database import Database


def reconcile_reports(db: Database, data: Json) -> Json:
    """Retire processed turn IDs and return complete outstanding reports in order."""
    if not isinstance(data, dict) or set(data) != {"scope", "completed"}:
        raise ValueError("expected scope and completed")
    scope = Scope.parse(data["scope"])
    completed = data["completed"]
    if (scope.wire() != data["scope"] or not isinstance(completed, list) or len(completed) > 32
            or any(not isinstance(t, str) or not t.strip() or len(t) > 100 or "\0" in t for t in completed)):
        raise ValueError("invalid report identities")
    reports = {}
    with db.tx() as tx:
        if completed:
            slots = ",".join("?" for _ in completed)
            tx.execute(f"UPDATE agent_outbox SET report_turn=NULL WHERE sid=? AND report_turn IN ({slots})",
                       scope.key, *completed)
        # An expired connection may never close cleanly. Only defer reconciliation
        # while the live connection is still sending this report.
        rows = tx.execute(
            "WITH pending AS (SELECT sid,rid,seq,report_turn FROM agent_outbox "
            "WHERE sid=? AND report_turn IS NOT NULL AND (sent<>0 OR NOT EXISTS "
            f"(SELECT 1 FROM agent_bindings WHERE user_id=? AND sid=? AND expires>{tx.clock})) "
            "ORDER BY seq LIMIT 32) "
            "SELECT p.report_turn,o.body FROM pending p JOIN agent_outbox o "
            "ON o.sid=p.sid AND o.rid=p.rid AND o.seq<=p.seq ORDER BY p.seq,o.seq",
            scope.key, scope.user_id, scope.key,
        )
        for row in rows:
            turn = row["report_turn"]
            packet = json.loads(row["body"])["packet"]
            params = packet.get("params", {})
            if packet.get("method") != "session/update" or params.get("_meta", {}).get("turnId") != turn:
                continue
            report = reports.setdefault(turn, {"turnId": turn, "text": "", "cards": []})
            update = params["update"]
            if update["sessionUpdate"] == "agent_message_chunk":
                report["text"] += update["content"]["text"]
            elif update["sessionUpdate"] == "tool_call_update" and "rawOutput" in update:
                report["cards"].append({"toolCallId": update["toolCallId"], "rawOutput": update["rawOutput"]})
    return {"reports": list(reports.values())}
