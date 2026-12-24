"""Cloud policy and durable routing around the same ACP SDK models as stdio."""
from __future__ import annotations

from typing import Any
from uuid import uuid4

from acp import RequestError, start_tool_call, update_tool_call
from acp.meta import CLIENT_METHODS
from acp.schema import (
    AgentCapabilities, CancelNotification, InitializeRequest, NewSessionRequest, NewSessionResponse,
    PromptRequest, PromptResponse, ResumeSessionRequest, ResumeSessionResponse, SessionCapabilities,
    SessionNotification, SessionResumeCapabilities,
)
from acp.utils import serialize_params
from pydantic import BaseModel

from ..acp_content import (
    initialize_response, input_update, message_chunk, prompt_input, prompt_outcome, prompt_stop_reason,
    session_state, turn_update,
)
from .contracts import Batch, Json, Scope, digest, encode, parse_event
from .plans import timer_key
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


def _target_turn(meta: Json, context: Json) -> str:
    """The authenticated context may supply a missing turn ID, never override an explicit one."""
    turn = _turn(meta.get("turnId", meta.get("turn_id", context.get("turnId"))))
    if meta.get("turn_id", turn) != turn or context.get("turnId", turn) != turn:
        raise ValueError("conflicting turn identifiers")
    return turn


def _input(params: Json, context: Json, eid: str, inject: bool) -> Json:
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
    # The SDK accepts extensions. Never silently drop a block or pass through
    # metadata that could grant access to files on the cloud host.
    prompt = PromptRequest.model_validate({**params, "prompt": blocks})
    if len(prompt.prompt) != len(blocks):
        raise ValueError("invalid content block")
    refs = context.get("resources", {})
    if not isinstance(refs, dict) or len(refs) > 32:
        raise ValueError("invalid authorized resources")
    safe, artifacts = [], []
    for block in prompt.prompt:
        if block.type == "text":
            safe.append({"type": "text", "text": block.text})
        elif block.type == "resource_link":
            uri = _id(block.uri, 4096)
            if uri.lower().startswith("file:") or uri not in refs:
                raise ValueError("unauthorized resource")
            artifact = _id(refs[uri])
            artifacts.append(artifact)
            safe.append({"type": "text", "text": encode({
                "artifactId": artifact, "name": _id(block.name),
            })})
        else:
            raise ValueError("unsupported block")
    value = prompt_input(safe, {}, eid)
    if not value.user_text.strip():
        raise ValueError("empty text")
    return {"prompt": list(value.blocks), "artifacts": artifacts}


def _request(packet: Json) -> Json:
    if not isinstance(packet, dict) or packet.get("jsonrpc") != "2.0":
        raise ValueError("invalid ACP envelope")
    if "id" not in packet:
        return {}
    rpc_id = packet["id"]
    if type(rpc_id) not in (int, str):
        raise ValueError("invalid request ID")
    if isinstance(rpc_id, str):
        _id(rpc_id, 4096)
    return {"id": rpc_id}


def response(request: Json, result: Json | BaseModel) -> Json:
    # Match the SDK's request handler while retaining the original durable RPC ID.
    if isinstance(result, BaseModel):
        result = result.model_dump(mode="json", by_alias=True, exclude_none=True, exclude_unset=True)
    return {"jsonrpc": "2.0", "id": request["id"], "result": result}


def error(request: Json, code: int, message: str) -> Json:
    return {"jsonrpc": "2.0", "id": request["id"], "error": RequestError(code, message).to_error_obj()}


def initialize(packet: Json) -> Json:
    """Negotiate on the socket, without creating a session, run or outbox record."""
    try:
        request = _request(packet)
        if not request or packet.get("method") != "initialize" or "result" in packet or "error" in packet:
            raise ValueError("invalid initialize request")
    except ValueError:
        return error({"id": None}, -32600, "Invalid request")
    try:
        InitializeRequest.model_validate(packet.get("params"))
    except ValueError:
        return error(request, -32602, "Invalid ACP parameters")
    capabilities = AgentCapabilities(session_capabilities=SessionCapabilities(resume=SessionResumeCapabilities()))
    return response(request, initialize_response(capabilities))


def receive(scope: Scope, payer_key: str, packet: Json, turns: dict[str | int, str]) -> Json | None:
    """Decode a packet from the authenticated gateway, never a public client socket.

    The gateway validates organization and artifact grants and reserves system
    methods for its own producers. No packet can change the connection scope.
    """
    method = packet.get("method")
    if method == "$/cancel_request" or (
            "id" not in packet and method not in ("session/cancel", "_session/event")):
        return None
    params = packet.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    meta = meta if isinstance(meta, dict) else {}
    context = {"payerKey": payer_key, "eventId": uuid4().hex}
    if method in ("_device/event", "_session/event") or method is None:
        context["source"] = "system"
    if method == "session/prompt":
        context["turnId"] = meta.get("turnId", meta.get("turn_id", context["eventId"]))
    elif method in ("session/cancel", "_inject", "_cancel_inject") and len(turns) == 1:
        if not {"turnId", "turn_id"}.intersection(meta):
            context["turnId"] = next(iter(turns.values()))
    try:
        event = decode(scope, context, packet)
    except (KeyError, TypeError, ValueError):
        if "id" not in packet or method is None:
            return None
        raise
    if event["type"] == "timer.triggered":
        event["eventId"] = timer_key(event["payload"])
    return event


def decode(scope: Scope, context: Json, packet: Json) -> Json:
    """Apply session policy and build an internal event before admission."""
    eid = _id(context["eventId"])
    request = _request(packet)
    method, params = packet.get("method"), packet.get("params", {})
    event = dict(schemaVersion=1, scope=scope.wire(), eventId=eid, type="acp.reply", payload={})

    if "result" in packet or "error" in packet:
        # Replies must match an outstanding reverse call in this scope.
        problem = packet.get("error")
        if (context.get("source") != "system" or not isinstance(request.get("id"), str)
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
        if not isinstance(params, dict) or not isinstance(method, str) or "result" in packet or "error" in packet:
            raise ValueError("invalid request")
        meta = params.get("_meta", {})
        if not isinstance(meta, dict) or meta.get("agentKind", "assistant") != "assistant":
            raise ValueError("agent mismatch")
        if "org" in meta:
            context = dict(context, payerKey=digest("org", _id(meta["org"])))
        if "resources" in meta:
            context = dict(context, resources=meta["resources"])
        if "richCards" in meta:
            context = dict(context, richCards=meta["richCards"] is True)
        background = {"background": True}
        if method in ("_device/event", "_session/event") and "payerKey" in context:
            background["payerKey"] = _id(context["payerKey"])
            if context.get("richCards") is True:
                background["richCards"] = True
        if method == "_device/event":
            if (context.get("source") != "system" or not request or params.get("sessionId") != scope.session_id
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
            if context.get("source") != "system" or request or params.get("sessionId") != scope.session_id:
                raise ValueError("invalid system event")
            internal = parse_event(encode({**event, "type": params["type"], "payload": params["payload"]}))
            if internal["type"] not in ("timer.triggered", "memory.revoked"):
                raise ValueError("invalid system event type")
            internal["acp"] = background
            return internal
        if method != "session/cancel" and not request:
            raise ValueError("missing request ID")
        if method == "session/new":
            creation = NewSessionRequest.model_validate(params)
            if "sessionId" in params or creation.additional_directories or params.get("mcpServers") != []:
                raise ValueError("invalid creation")
            return reply(response(request, NewSessionResponse(
                session_id=scope.session_id, field_meta={"agentKind": "assistant"},
            )))
        if params.get("sessionId") != scope.session_id:
            raise ValueError("session mismatch")
        if method == "session/resume":
            # Existing 2c clients omit cwd. Cloud never opens a local workspace.
            resume = ResumeSessionRequest.model_validate({"cwd": "/", **params})
            if resume.additional_directories or resume.mcp_servers:
                raise ValueError("unapproved workspace")
            return reply(response(request, ResumeSessionResponse()))
        if method == "session/prompt":
            turn = _target_turn(meta, context)
            for fields in (meta, params, context):
                if {"historyEdit", "history_edit", "deviceDelegation", "device_delegation"}.intersection(fields):
                    raise ValueError("unsupported assistant input")
            data = _input(params, context, eid, False)
            answer = read_answer(meta)
            if answer is not None:
                if data["artifacts"]:
                    raise ValueError("attachments require a separate user message")
                data["decision"] = answer
            encode(data).encode()
            return {**event, "type": "user.message", "payload": data, "acp": {
                **request, "turnId": turn, "payerKey": _id(context["payerKey"]),
                **({"richCards": True} if context.get("richCards") is True else {}),
            }}
        if method in {"_inject", "_cancel_inject", "session/cancel"}:
            if "userDecision" in meta or "user_decision" in meta:
                raise ValueError("decisions require their own session/prompt")
            if method == "session/cancel":
                if request:
                    raise ValueError("cancel must be a notification")
                CancelNotification.model_validate(params)
            data = {"turnId": _target_turn(meta, context)}
            if method == "session/cancel" and ("operationId" in params or "operationId" in meta):
                target = _id(params.get("operationId", meta.get("operationId")))
                if meta.get("operationId", target) != target:
                    raise ValueError("conflicting cancellation targets")
                data["operationId"] = target
            if method != "session/cancel":
                data["injectionId"] = _id(params.get("injectionId", eid) if method == "_inject"
                                          else params.get("injectionId"))
                if "]" in data["injectionId"]:
                    raise ValueError("invalid injection ID")
            if method == "_inject":
                data.update(_input(params, context, eid, True))
                encode(data).encode()
            return {**event, "type": "acp.control", "payload": data, "acp": {**request, "method": method}}
        return reply(error(request, -32601, "Unsupported ACP method"))
    except (KeyError, TypeError, ValueError):
        if not request:
            raise ValueError("invalid ACP notification") from None
        return reply(error(request, -32602, "Invalid ACP parameters or unapproved content"))


def _update(sid: str, turn: str, update: Any, **extra: Any) -> Json:
    update, meta = turn_update(update, turn, **extra)
    params = SessionNotification(session_id=sid, update=update, field_meta=meta)
    return {"jsonrpc": "2.0", "method": CLIENT_METHODS["session_update"], "params": serialize_params(params)}


def shared_reply(sid: str, turn: str, primary: str) -> Json:
    """A running batch has one shared reply. Point a secondary turn at its owner."""
    return _update(sid, turn, message_chunk(""), primaryTurnId=primary)


def project(batch: Batch, kind: str, data: Json) -> list[Json]:
    """Produce one shared stream of updates, then answer each original RPC exactly once."""
    sid = batch.lease.scope.session_id
    first = batch.events[0]["acp"]
    background = first.get("background")
    turn = batch.run_id if background else first["turnId"]
    if kind == "interrupted" and data.get("state") == "needs_recovery":
        # The gateway must see recovery notices even when no user-visible turn was opened.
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
        outcome = prompt_outcome(last, status)
        if not background:
            return interactions + [response(e["acp"], PromptResponse(
                stop_reason=reason,
                field_meta={"turnId": e["acp"]["turnId"], "primaryTurnId": turn, **outcome},
            )) for e in batch.events]
        if kind == "cancelled" or not (data.get("text", "").strip() or interactions):
            return []
        # The gateway projects an autonomous turn from the notification's outer metadata.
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
