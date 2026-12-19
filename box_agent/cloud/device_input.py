"""Bridge a waiting child turn to the assistant's existing Ask User surface."""
from __future__ import annotations

import json
from typing import TYPE_CHECKING

from ..device_delegation import turn_identity
from .contracts import Batch, Json, digest

if TYPE_CHECKING:
    from .database import Tx


def device_card(child: Json, request: Json) -> Json:
    """Child-local request and tool IDs can collide on two simultaneous devices."""
    raw = request["rawOutput"]
    operation = child["operationId"]
    key = digest(operation, request)
    device = child["progress"].get("deviceName") or child["deviceId"]
    label = f"{device} · {child['sessionId'][-8:]}"
    receipt = dict(raw, requestId="device_" + key, question=f"{label}\n{raw['question']}")
    return {
        "tool": "request_user_input" if raw["type"] == "user_input_request" else "request_user_decision",
        "toolCallId": "ask_" + key,
        "receipt": receipt,
        # This binding is local to the database. The client cannot choose the reply destination.
        "binding": {"operationId": operation, "snapshot": digest(request)},
    }


def current_request(child: Json | None, binding: Json) -> Json | None:
    if (not child or child["stopped"] or child["status"] != "waiting_input"
            or child["operationId"] != binding["operationId"]):
        return None
    current = child["progress"].get("inputRequest")
    if not current or digest(current) != binding["snapshot"]:
        return None
    return current


def dispatch_payer(tx: Tx, batch: Batch) -> str | None:
    """Bind a device question to its originating turn, including events before the receipt."""
    event = batch.events[0]
    row = tx.one("SELECT i.body FROM agent_operations o JOIN agent_inbox i ON i.sid=o.sid AND i.run=o.rid "
                 "WHERE o.sid=? AND o.operation=? ORDER BY i.position LIMIT 1",
                 batch.lease.key, event["payload"]["operationId"])
    if not row:
        return None
    payer = event["acp"].get("payerKey")
    origin = json.loads(row["body"]).get("acp", {}).get("payerKey")
    if origin and payer and origin != payer:
        return None
    return origin or payer


def question_for_event(tx: Tx, batch: Batch) -> tuple[Json, str] | None:
    data = batch.events[0]["payload"]
    row = tx.one("SELECT body,stopped,version FROM agent_delegations WHERE sid=? AND operation=?",
                 batch.lease.key, data["operationId"])
    if not row or row["stopped"] or row["version"] != data["seq"]:
        return None
    child = json.loads(row["body"])
    request = child["progress"].get("inputRequest")
    if (child["status"] != "waiting_input" or turn_identity(child) != turn_identity(data)
            or child["progress"].get("_inputRespond") is not True
            or not request or request != data.get("inputRequest") or "rawOutput" not in request):
        return None
    principal = dispatch_payer(tx, batch)
    if not principal:
        return None
    return device_card(child, request), principal


def release_undelivered_answer(tx: Tx, sid: str, operation: str) -> None:
    """Only the submission behind this exact outbound operation may be retried."""
    row = tx.one("SELECT i.eid,i.body FROM agent_operations o JOIN agent_inbox i ON i.sid=o.sid AND i.run=o.rid "
                 "WHERE o.sid=? AND o.operation=? AND i.kind='user.message' ORDER BY i.position LIMIT 1",
                 sid, operation)
    if row:
        data = json.loads(row["body"])["payload"]
        if "deviceInput" in data:
            tx.execute("UPDATE agent_questions SET answer=NULL WHERE sid=? AND request_id=? AND answer=?",
                       sid, data["decision"]["request_id"], row["eid"])


def reply_args(child: Json, request: Json, answer: Json) -> Json:
    """Use the original child IDs, never the main-conversation alias or a client-supplied task."""
    decision = {
        "requestId": request["rawOutput"]["requestId"], "toolCallId": request["toolCallId"],
        "requestType": answer["request_type"], "decisionKind": answer["decision_kind"],
        "trigger": "user",
    }
    for key, wire_key in (("selected_option_id", "selectedOptionId"), ("selected_option_ids", "selectedOptionIds"),
                          ("custom_text", "customText"), ("missing_fields", "missingFields")):
        if answer.get(key):
            decision[wire_key] = answer[key]
    return {
        "deviceId": child["deviceId"], "sessionId": child["sessionId"], "turnId": child["turnId"],
        "parentOperationId": child["operationId"], "continuationOfTurnId": request["continuationOfTurnId"],
        "userDecision": decision,
    }
