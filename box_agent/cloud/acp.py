"""ACP on 2c's trusted service leg. Never consume the owner's gateway group."""
from __future__ import annotations

import json
from typing import Any

from acp import start_tool_call, update_tool_call

from ..acp_content import input_update, message_chunk, prompt_input, prompt_stop_reason, session_state, with_turn_id
from .contracts import Batch, Json, Scope, encode, parse_event
from .interactions import read_answer


def _id(value: Any, limit: int = 256) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.encode()) > limit or "\0" in value:
        raise ValueError("invalid identifier")
    return value


def _turn(value: Any) -> str:
    turn = _id(value, 100)
    if ":" in turn or turn != turn.strip():
        raise ValueError("invalid turn")
    return turn


def _target_turn(meta: Json, route: Json, *, prompt: bool = False) -> str:
    """A control can use the private route or ACP metadata, never conflicting targets."""
    turn = _turn(meta.get("turnId", meta.get("turn_id", None if prompt else route.get("turnId"))))
    if meta.get("turn_id", turn) != turn or route.get("turnId", turn) != turn:
        raise ValueError("conflicting turn identifiers")
    return turn


def _input(params: Json, route: Json, eid: str, inject: bool) -> Json:
    """Local file preparation must never run against a service worker's disk."""
    blocks = params.get("prompt")
    if inject and "text" in params:
        if "prompt" in params or not isinstance(params.get("resources", []), list):
            raise ValueError("ambiguous injection")
        blocks = [{"type": "text", "text": params["text"]}, *params.get("resources", [])]
    elif inject and ("resources" in params or "injectionId" not in params):
        raise ValueError("invalid structured injection")
    if not isinstance(blocks, list) or not blocks:
        raise ValueError("empty prompt")
    refs = route.get("resources", {})
    if not isinstance(refs, dict) or len(refs) > 32:
        raise ValueError("invalid authorized resources")
    safe, artifacts = [], []
    for block in blocks:
        if not isinstance(block, dict):
            raise ValueError("invalid content block")
        if block.get("type") == "text":
            safe.append({"type": "text", "text": block.get("text")})
        elif block.get("type") == "resource_link":
            uri = _id(block.get("uri"), 4096)
            if uri.lower().startswith("file:") or uri not in refs:
                raise ValueError("unauthorized resource")
            artifact = _id(refs[uri])
            artifacts.append(artifact)
            safe.append({"type": "text", "text": encode({
                "artifactId": artifact, "name": _id(block.get("name")),
            })})
        else:
            raise ValueError("unsupported block")
    value = prompt_input(safe, {}, eid)
    if not value.user_text.strip():
        raise ValueError("empty text")
    return {"prompt": list(value.blocks), "artifacts": artifacts}


def response(request: Json, result: Json) -> Json:
    return {"jsonrpc": "2.0", "id": request["id"], "result": result}


def error(request: Json, code: int, message: str) -> Json:
    return {"jsonrpc": "2.0", "id": request["id"], "error": {"code": code, "message": message}}


def decode(route: Json, raw: str) -> Json:
    """Only the authenticated relay supplies route, ownership and resource grants."""
    if route.get("agentKind") != "assistant":
        raise ValueError("not routed to this application")
    scope = Scope.parse(route["scope"])
    for value in scope.wire().values():
        _id(value)
    eid = _id(route["eventId"])
    packet = json.loads(raw)
    if not isinstance(packet, dict) or packet.get("jsonrpc") != "2.0":
        raise ValueError("invalid ACP envelope")
    method, params = packet.get("method"), packet.get("params", {})
    request: Json = {}
    if "id" in packet:
        if type(packet["id"]) not in (int, str):
            raise ValueError("invalid request ID")
        if isinstance(packet["id"], str):
            _id(packet["id"], 4096)
        request["id"] = packet["id"]
    event = dict(schemaVersion=1, scope=scope.wire(), eventId=eid, type="acp.reply", payload={})

    if "result" in packet or "error" in packet:
        # A response must never be answered with another response. The trusted
        # relay binds the responder and restores our original reverse-call ID.
        problem = packet.get("error")
        if (route.get("source") != "system" or not isinstance(request.get("id"), str)
                or "method" in packet or "params" in packet or ("result" in packet) == ("error" in packet)
                or ("result" in packet and not isinstance(packet["result"], dict))
                or ("error" in packet and (not isinstance(problem, dict) or type(problem.get("code")) is not int
                                           or not isinstance(problem.get("message"), str)))):
            raise ValueError("invalid ACP response")
        encode(packet).encode()
        return {**event, "type": "acp.response", "payload": packet, "acp": {"background": True}}

    def reply(frame: Json) -> Json:
        data = {"packet": frame}
        if method in ("session/new", "session/resume") and "result" in frame and "device" in meta:
            device = meta["device"]
            data["states"] = (isinstance(device, dict) and type(device.get("version")) is int
                              and device["version"] == 1 and type(device.get("stateUpdates")) is int
                              and device["stateUpdates"] == 1)
        return {**event, "payload": data}

    try:
        if len(raw.encode()) > 8 * 1024 * 1024:
            raise ValueError("oversized packet")
        if not isinstance(params, dict) or not isinstance(method, str) or "result" in packet or "error" in packet:
            raise ValueError("invalid request")
        meta = params.get("_meta", {})
        if not isinstance(meta, dict) or meta.get("agentKind", "assistant") != "assistant":
            raise ValueError("agent mismatch")
        background = {"background": True}
        if method in ("_device/event", "_session/event") and "payerKey" in route:
            background["payerKey"] = _id(route["payerKey"])
            if route.get("richCards") is True:
                background["richCards"] = True
        if method == "_device/event":
            if (route.get("source") != "system" or not request or params.get("sessionId") != scope.session_id
                    or type(params.get("version")) is not int or params["version"] != 1):
                raise ValueError("invalid device envelope")
            data = params["event"]
            if not isinstance(data, dict):
                raise ValueError("invalid device event")
            _id(data["operationId"])
            question = data.get("inputRequest")
            card = question.get("rawOutput") if isinstance(question, dict) else None
            if (isinstance(card, dict) and (card.get("selectionMode") == "multiple" or card.get("preview"))
                    and not background.get("richCards")):
                raise ValueError("unsupported device input card")
            encode(data).encode()
            return {**event, "type": "acp.device", "payload": data,
                    "acp": {**request, **background}}
        if method == "_session/event":
            # Only 2c may originate background events. No client-to-service passthrough.
            if route.get("source") != "system" or request or params.get("sessionId") != scope.session_id:
                raise ValueError("invalid system event")
            internal = parse_event(encode({**event, "type": params["type"], "payload": params["payload"]}))
            if internal["type"] not in ("timer.triggered", "memory.revoked"):
                raise ValueError("invalid system event type")
            internal["acp"] = background
            return internal
        if method != "session/cancel" and not request:
            raise ValueError("missing request ID")
        if method == "session/new":
            if ("sessionId" in params or meta.get("agentKind") != "assistant"
                    or not isinstance(params.get("cwd"), str) or params.get("mcpServers") != []):
                raise ValueError("invalid creation")
            return reply(response(request, {"sessionId": scope.session_id, "_meta": {"agentKind": "assistant"}}))
        if params.get("sessionId") != scope.session_id:
            raise ValueError("session mismatch")
        if method == "session/resume":
            return reply(response(request, {}))
        if method == "session/prompt":
            turn = _target_turn(meta, route, prompt=True)
            for fields in (meta, params, route):
                if {"historyEdit", "history_edit", "deviceDelegation", "device_delegation"}.intersection(fields):
                    raise ValueError("unsupported assistant input")
            data = _input(params, route, eid, False)
            answer = read_answer(meta)
            if answer is not None:
                if data["artifacts"]:
                    raise ValueError("attachments require a separate user message")
                data["decision"] = answer
            encode(data).encode()
            return {**event, "type": "user.message", "payload": data, "acp": {
                **request, "turnId": turn, "payerKey": _id(route["payerKey"]),
                **({"richCards": True} if route.get("richCards") is True else {}),
            }}
        if method in {"_inject", "_cancel_inject", "session/cancel"}:
            if "userDecision" in meta or "user_decision" in meta:
                raise ValueError("decisions require their own session/prompt")
            if method == "session/cancel" and request:
                raise ValueError("cancel must be a notification")
            data = {"turnId": _target_turn(meta, route)}
            if method == "session/cancel" and "operationId" in params:
                data["operationId"] = _id(params["operationId"])
            if method != "session/cancel":
                data["injectionId"] = _id(params.get("injectionId", eid) if method == "_inject"
                                          else params.get("injectionId"))
                if "]" in data["injectionId"]:
                    raise ValueError("invalid injection ID")
            if method == "_inject":
                data.update(_input(params, route, eid, True))
                encode(data).encode()
            return {**event, "type": "acp.control", "payload": data, "acp": {**request, "method": method}}
        return reply(error(request, -32601, "Unsupported ACP method"))
    except (KeyError, TypeError, ValueError):
        if not request:
            raise ValueError("invalid ACP notification") from None
        return reply(error(request, -32602, "Invalid ACP parameters or unapproved content"))


def _update(sid: str, turn: str, update: Any) -> Json:
    return {"jsonrpc": "2.0", "method": "session/update", "params": {
        "sessionId": sid, "_meta": {"turnId": turn},
        "update": with_turn_id(update, turn).model_dump(mode="json", by_alias=True, exclude_none=True),
    }}


def shared_reply(sid: str, turn: str, primary: str) -> Json:
    """A running batch has one shared reply. Point a secondary turn at its owner."""
    update = message_chunk("")
    update.field_meta = {"primaryTurnId": primary}
    packet = _update(sid, turn, update)
    packet["params"]["_meta"]["primaryTurnId"] = primary
    return packet


def project(batch: Batch, kind: str, data: Json) -> list[Json]:
    """Produce one shared stream of updates, then answer each original RPC exactly once."""
    sid = batch.lease.scope.session_id
    first = batch.events[0]["acp"]
    background = first.get("background")
    turn = batch.run_id if background else first["turnId"]
    if kind == "interrupted" and data.get("state") == "needs_recovery":
        # The relay must see recovery notices even when no user-visible turn was opened.
        return [{"jsonrpc": "2.0", "method": "_session/event", "params": {
            "sessionId": sid, "type": "run.interrupted", "payload": {**data, "turnId": turn},
        }}]
    cards = data.get("cards", []) if kind == "waiting" else []
    interactions = []
    for card in cards:
        call = card["toolCallId"]
        if background:
            interactions.append(_update(sid, turn, start_tool_call(call, card["tool"],
                                                                  kind="other", status="in_progress")))
        interactions.append(_update(sid, turn, update_tool_call(call, status="completed", raw_output=card["receipt"])))
    if kind in ("completed", "waiting", "cancelled"):
        # Match the sandbox prompt result. ACP has no waiting_for_user stop reason.
        status = "waiting_for_user" if kind == "waiting" else kind
        last = data.get("stopReason", "end_turn") if kind == "completed" else status
        reason = prompt_stop_reason(last)
        outcome = dict(ok=True, lastStopReason=last, runStatus=status, completed=kind == "completed", paused=False)
        if not background:
            return interactions + [response(e["acp"], {"stopReason": reason, "_meta": {
                "turnId": e["acp"]["turnId"], "primaryTurnId": turn, **outcome,
            }}) for e in batch.events]
        if kind == "cancelled" or not (data.get("text", "").strip() or interactions):
            return []
        # The relay projects an autonomous turn from the notification's outer metadata.
        idle = session_state(sid, turn, "idle", stopReason=reason)
        idle["_meta"].update(outcome)
        return [
            {"jsonrpc": "2.0", "method": "_session/state_update",
             "params": session_state(sid, turn, "running")},
            *([_update(sid, turn, message_chunk(data["text"]))] if data.get("text") else []),
            *interactions,
            {"jsonrpc": "2.0", "method": "_session/state_update", "params": idle},
        ]
    if background:
        return []
    if kind == "text":
        return [_update(sid, turn, message_chunk(data["delta"]))]
    if kind == "input":
        return [_update(sid, turn, input_update(data["injectionId"], data.get("status", "injected"),
                                                data.get("text", "")))]
    if kind == "tool.start":
        return [_update(sid, turn, start_tool_call(data["toolCallId"], data["tool"],
                                                    kind="other", status="in_progress"))]
    if kind == "tool.end":
        packets = [_update(sid, turn, update_tool_call(
            data["toolCallId"], status="completed" if data["success"] else "failed",
            raw_output=data.get("receipt"),
        ))]
        if "deviceState" in data:
            packets.append(dict(jsonrpc="2.0", method="_session/device_state_update", params=data["deviceState"]))
        return packets
    if kind == "device_input_error":
        if data.get("uncertain"):
            return [error(first, -32603, "Device answer delivery unconfirmed")]
        if data.get("notSent"):
            return [error(first, -32602, "Device answer not sent. Retry the original question.")]
        return [error(first, -32602, "Device answer not accepted")]
    if kind == "error":
        return [error(e["acp"], -32603, "Assistant execution failed") for e in batch.events]
    return []
