"""Durable index of ACP Ask User cards, projected from committed tool results."""
from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from ..tools.request_user_decision_tool import decision_response_fields, matches_input_response
from .contracts import Batch, Json, digest, encode
from .device_input import current_request, question_for_event

if TYPE_CHECKING:
    from ..session_log import SessionLog
    from .database import Tx


SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_questions (
    sid TEXT NOT NULL, request_id TEXT NOT NULL, rid TEXT NOT NULL, payer TEXT NOT NULL,
    opened DOUBLE PRECISION NOT NULL, body TEXT NOT NULL, answer TEXT,
    PRIMARY KEY(sid, request_id)
);
"""

TOOLS = {"request_user_input", "clarify", "request_user_decision"}


def read_answer(meta: Json) -> Json | None:
    if "userDecision" not in meta and "user_decision" not in meta:
        return None
    if "userDecision" in meta and "user_decision" in meta and meta["userDecision"] != meta["user_decision"]:
        raise ValueError("ambiguous user decision")
    answer = decision_response_fields(meta.get("userDecision", meta.get("user_decision")), strict=True)
    for field in ("request_id", "decision_kind"):
        value = answer.get(field)
        if not isinstance(value, str) or not value.strip() or len(value) > 256 or "\0" in value:
            raise ValueError("invalid decision identifier")
    if "custom_text" in answer and (not isinstance(answer["custom_text"], str)
                                    or len(answer["custom_text"]) > 8000):
        raise ValueError("invalid decision text")
    answer["trigger"] = answer["trigger"] if answer["trigger"] is not None else "user"
    return answer


def waiting_cards(log: SessionLog, batch: Batch, turn: Any = None) -> list[Json]:
    """Rebuild the exact cards after a crash between turn/end and Outbox commit."""
    if turn is None:
        turn = next((e["data"]["turn"] for e in log.events_of_type("turn/end", reverse=True)), None)
    cards = []
    for row in log.events_of_type("tool/result", reverse=True):
        data = row["data"]
        if data.get("turn") != turn:
            break
        msg, result = data["message"], data["result"]
        name, call = msg.get("name"), msg.get("tool_call_id")
        raw = result.get("rawOutput")
        if (name not in TOOLS or not call or result.get("success") is not True
                or not isinstance(raw, dict) or raw.get("status") != "waiting"):
            continue
        receipt = dict(raw)
        receipt.setdefault("requestId", "input_" + digest(batch.run_id, call))
        cards.append({"tool": name, "toolCallId": call, "receipt": receipt})
    cards.reverse()
    return cards


def record_cards(tx: Tx, batch: Batch, cards: list[Json]) -> list[Json]:
    event = batch.events[0]
    payer = event["acp"].get("payerKey")
    if not cards and event["type"] == "session.updated" and event["payload"].get("status") == "waiting_input":
        pair = question_for_event(tx, batch)
        if not pair:
            return []
        card, payer = pair
        cards = [card]
    published = []
    for card in cards:
        inserted = tx.execute(
            "INSERT INTO agent_questions(sid,request_id,rid,payer,opened,body) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT DO NOTHING", batch.lease.key, card["receipt"]["requestId"],
            batch.run_id, payer, tx.now(), encode(card))
        if inserted.rowcount:
            published.append(card)
        if "binding" in card:
            # Only a queued or previously published card counts as a report. Reads by a
            # model and callbacks with a mismatched payer cannot suppress the real card.
            tx.execute("UPDATE agent_delegations SET consumed=version WHERE sid=? AND operation=? AND version=?",
                       batch.lease.key, card["binding"]["operationId"], event["payload"]["seq"])
    return published


def claim_answer(tx: Tx, sid: str, event: Json) -> bool:
    """Validate before claiming. Only the first valid answer can enter the inbox."""
    data = event["payload"]
    answer = data["decision"]
    request = answer["request_id"]
    row = tx.one("SELECT body,payer,opened FROM agent_questions WHERE sid=? AND request_id=? AND answer IS NULL",
                 sid, request)
    if not row or not row["payer"] or row["payer"] != event["acp"]["payerKey"]:
        return False
    card = json.loads(row["body"])
    raw = card["receipt"]
    # Older clients only carry requestId. Derive optional fields from the stored card.
    answer.setdefault("tool_call_id", card["toolCallId"])
    answer.setdefault("request_type", "input" if raw["type"] == "user_input_request" else "decision")
    if (answer["tool_call_id"] != card["toolCallId"]
            or not matches_input_response(card["tool"], raw, answer)):
        return False
    if answer["trigger"] == "timeout":
        policy = raw["autoSubmit"]
        delay = policy.get("effectiveSeconds")
        if (policy.get("behavior") != "submit_default" or type(delay) is not int or not 10 <= delay <= 120
                or tx.now() < row["opened"] + delay):
            return False
    labels = {option["id"]: option["label"] for option in raw.get("options", [])}
    answer.pop("selected_option_label", None)
    if answer.get("selected_option_id"):
        answer["selected_option_label"] = labels[answer["selected_option_id"]]
    if answer.get("selected_option_ids"):
        answer["selected_option_labels"] = [labels[key] for key in answer["selected_option_ids"]]
    if "missingFields" in raw:
        answer["missing_fields"] = raw["missingFields"]
    else:
        answer.pop("missing_fields", None)
    if "binding" in card:
        binding = card["binding"]
        child = tx.one("SELECT body,stopped FROM agent_delegations WHERE sid=? AND operation=?",
                       sid, binding["operationId"])
        if (answer["trigger"] != "user" or not child or
                not current_request(dict(json.loads(child["body"]), stopped=child["stopped"]), binding)):
            return False
        data["deviceInput"] = binding
    data["question"] = raw["question"]
    return bool(tx.execute("UPDATE agent_questions SET answer=? WHERE sid=? AND request_id=? AND answer IS NULL",
                           event["eventId"], sid, request).rowcount)


def release_unread_answer(tx: Tx, batch: Batch) -> None:
    event = batch.events[0]
    if event["type"] != "user.message" or "decision" not in event["payload"]:
        return
    sid, eid = batch.lease.key, event["eventId"]
    tx.execute("UPDATE agent_questions SET answer=NULL WHERE sid=? AND request_id=? AND answer=? "
               "AND NOT EXISTS (SELECT 1 FROM agent_session_events WHERE sid=? AND input_id=?)",
               sid, event["payload"]["decision"]["request_id"], eid, sid, eid)
