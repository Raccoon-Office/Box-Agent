"""Read-only ACP projections of the same effective history used by session/load."""

import base64
import os
import re
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from acp import RequestError, start_tool_call, text_block, tool_content, update_agent_message, update_tool_call
from acp.schema import ListSessionsResponse, SessionInfo, UserMessageChunk

from box_agent.image_store import SessionImageStore
from box_agent.schema import Message
from box_agent.session_history import current_revision, device_wake_turn_id, effective_events
from box_agent.session_log import (
    TOOL_OUTCOME_UNKNOWN, display_history, read_session_snapshot, session_directory,
)
from box_agent.user_paths import state_path

RootResolver = Callable[[str], Path]

_DEVICE_RUNTIME_INPUT_KINDS = {"device_delegation"}
_DEVICE_INPUT_KINDS = _DEVICE_RUNTIME_INPUT_KINDS | {"device_delegation_continuation"}


def replay_anchors(session_id, events, history, replay_device_inputs, checkpoint=None):
    replay_status = {}
    anchors = {}
    seen_wakes = set()
    bound_turn = None
    for event in events:
        if checkpoint is not None:
            checkpoint()
        kind, data = event["type"], event["data"]
        if kind == "surface/reset":
            bound_turn = None
            anchors.clear()
            seen_wakes.clear()
            replay_status.clear()
        elif (wake_id := device_wake_turn_id(kind, data)) is not None:
            # Legacy compaction copies may repeat the original input facts.
            if wake_id not in seen_wakes:
                bound_turn = wake_id
                seen_wakes.add(wake_id)
                anchors[event["seq"]] = wake_id
        elif kind == "turn/binding":
            bound_turn = data.get("turn_id")
        elif kind == "turn/end" and bound_turn:
            replay_status[bound_turn] = {"completed": "complete", "aborted": "cancelled",
                                         "error": "error"}.get(data.get("reason", {}).get("kind"), "interrupted")
    # Derive cursors only from the effective display history. Older logs
    # may have no input facts; a stable cursor keeps load and resume aligned.
    hidden_inputs = set()
    for seq, message, _ in history:
        facts = message.input_facts or {}
        delegated = facts.get("kind") in _DEVICE_INPUT_KINDS
        if message.role == "user" and facts.get("kind") != "user_supplement" and (
            message.source == "user" or delegated
        ):
            anchors[seq] = facts.get("id") or str(uuid5(NAMESPACE_URL, f"box-agent:{session_id}:{seq}"))
            if delegated and not replay_device_inputs and message.source != "user":
                # Replies retain their turn identity even if this host hides the runtime input.
                hidden_inputs.add(seq)
    if history and (not anchors or history[0][0] < min(anchors)):
        seq = history[0][0]
        anchors[seq] = str(uuid5(NAMESPACE_URL, f"box-agent:{session_id}:{seq}"))
    return replay_status, anchors, hidden_inputs


def history_updates(seq, message, saved_data, replay_device_inputs, replay_turn_id, replay_status,
                    request_id=None, image_store=None):
    updates = []
    record = message.input_facts or {}
    origin_kind = record.get("kind") if replay_device_inputs else None
    if message.role == "user" and (
        message.source == "user" or origin_kind in _DEVICE_INPUT_KINDS
    ):
        record = message.input_facts
        blocks = record["blocks"] if record else [{"type": "text", "text": str(message.content)}]
        for block in blocks:
            if block["type"] == "image":
                # Reuse retained immutable bytes; no attachment tool or upload.
                refs = (record or {}).get("images", [])
                index = block.get("imageIndex", -1)
                if 0 <= index < len(refs):
                    try:
                        image = image_store.load_block(refs[index])
                        block = {"type": "image", "data": image["data"], "mimeType": image["media_type"]}
                    except (OSError, ValueError):
                        block = {"type": "text", "text": "[Image unavailable in saved history]"}
                else:
                    block = {"type": "text", "text": "[Image unavailable in saved history]"}
            updates.append(UserMessageChunk(session_update="user_message_chunk", content=block))
        # Attachment preparation ran before user/message was committed.
        # Replay saved preparation results, never repeat an external request.
        for key in ("image_tool", "code_assistant_tool"):
            saved = (record or {}).get(key)
            if saved:
                updates.append(start_tool_call(saved["toolCallId"], saved["name"],
                                               kind="execute" if key == "code_assistant_tool" else None,
                                               raw_input=saved["arguments"]))
                updates.append(update_tool_call(saved["toolCallId"],
                    status="completed" if saved["success"] else "failed",
                    raw_output=saved.get("rawOutput"),
                    content=[tool_content(text_block(saved["content"]))]))
    elif message.role == "assistant":
        if message.content:
            updates.append(update_agent_message(text_block(str(message.content))))
        for call in message.tool_calls or []:
            updates.append(start_tool_call(call.id, call.function.name, raw_input=call.function.arguments))
    elif message.role == "tool":
        result = saved_data.get("result", {})
        failed = bool(saved_data.get("error")) or result.get("success") is False
        updates.append(update_tool_call(message.tool_call_id, status="failed" if failed else "completed",
                                        raw_output=(result.get("rawOutput")
                                                    if message.name == "delegate_to_code_agent" else None),
                                        content=[tool_content(text_block(str(message.content)))]))
    for index, update in enumerate(updates):
        update.field_meta = {
            "replay": True, "eventId": f"{seq}:{index}",
            "turnStatus": replay_status.get(replay_turn_id, "interrupted"),
        }
        if request_id is not None:
            update.field_meta["replayRequestId"] = request_id
        tool_error = saved_data.get("error")
        if (message.role == "tool" and isinstance(tool_error, dict)
                and tool_error.get("code") == TOOL_OUTCOME_UNKNOWN):
            update.field_meta["toolOutcomeUnknown"] = True
        if message.input_facts and message.input_facts.get("kind") == "user_supplement":
            update.field_meta.update(inputKind="user_supplement", inputId=message.input_facts["id"])
        elif origin_kind in _DEVICE_INPUT_KINDS:
            update.field_meta.update(inputKind=origin_kind, inputSource=message.source,
                                     inputId=message.input_facts["id"])
            update.field_meta["deviceDelegation"] = message.input_facts["deviceDelegation"]
    return updates


def _handle(identifier: str) -> str:
    try:
        parsed = UUID(identifier)
        if parsed.version == 7 and str(parsed) == identifier:
            return identifier
    except ValueError:
        pass
    encoded = base64.urlsafe_b64encode(identifier.encode()).decode().rstrip("=")
    return f"acp-v1-{encoded}"


def _timestamp(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _is_prompt(message: Message) -> bool:
    return (message.role == "user" and message.source == "user"
            and (message.input_facts or {}).get("kind") not in _DEVICE_INPUT_KINDS | {"user_supplement"})


def _summary(directory: Path, root_for: RootResolver, cwd: str | None) -> SessionInfo | None:
    header, events = read_session_snapshot(directory, summary=True)
    identifier = header["id"]
    if header.get("parentSession") or (cwd and header["cwd"] != cwd) or root_for(identifier) != directory.parent:
        return None
    handle = _handle(identifier)
    if len(handle) > 4096:
        return None
    active = effective_events(events)
    history = display_history(active)
    if not any(_is_prompt(message) for _, message, _ in history):
        return None
    title = next((event["data"]["title"] for event in events if event["type"] == "session/title"), None)
    return SessionInfo(session_id=handle, cwd=header["cwd"], title=title,
                       updated_at=_timestamp(events[history[-1][0]]["time"]))


def list_saved(root_for: RootResolver, cwd: str | None) -> ListSessionsResponse:
    sessions = []
    if cwd:
        cwd = os.path.normcase(os.path.abspath(cwd))
    for name in ("sessions", "recovered-sessions"):
        root = state_path(name)
        try:
            directories = list(root.iterdir())
        except FileNotFoundError:
            continue
        for directory in directories:
            if not re.fullmatch("[0-9a-f]{64}", directory.name):
                continue
            try:
                info = _summary(directory, root_for, cwd)
            except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError):
                continue  # A damaged session must not hide unrelated conversations.
            if info:
                sessions.append(info)
    sessions.sort(key=lambda info: (info.updated_at, info.session_id), reverse=True)
    return ListSessionsResponse(sessions=sessions)


def history_page(
    root_for: RootResolver, upstream: str, params: dict[str, Any], running: str | None,
) -> dict[str, Any]:
    """Return a chronological slice ending strictly before the supplied prompt."""
    limit = params.get("limit", 10)
    if type(limit) is not int or not 1 <= limit <= 50:
        raise RequestError(-32602, "INVALID_HISTORY_LIMIT", {"code": "INVALID_HISTORY_LIMIT"})
    for field, code in (("beforeTurnId", "INVALID_HISTORY_CURSOR"), ("historyRevisionId", "INVALID_HISTORY_REVISION")):
        if field in params and (not isinstance(params[field], str) or not params[field].strip()):
            raise RequestError(-32602, code, {"code": code})
    directory = session_directory(root_for(upstream), upstream)
    header, events = read_session_snapshot(directory)
    if header["id"] != upstream or header.get("parentSession"):
        raise FileNotFoundError(directory)
    active = effective_events(events)
    revision = current_revision(active)
    if params.get("historyRevisionId", revision) != revision:
        raise RequestError(-32011, "HISTORY_REVISION_CONFLICT", {
            "code": "HISTORY_REVISION_CONFLICT", "historyRevisionId": revision,
        })
    history = display_history(active)
    handle = params["sessionId"]
    statuses, anchors, _ = replay_anchors(handle, active, history, False)
    if running:
        statuses.setdefault(running, "running")
    starts = [(i, anchors[seq]) for i, (seq, message, _) in enumerate(history) if _is_prompt(message)]
    end = len(starts)
    if "beforeTurnId" in params:
        matches = [i for i, (_, turn_id) in enumerate(starts) if turn_id == params["beforeTurnId"]]
        if len(matches) != 1:
            raise RequestError(-32602, "HISTORY_CURSOR_NOT_FOUND", {"code": "HISTORY_CURSOR_NOT_FOUND"})
        end = matches[0]
    start = max(0, end - limit)
    turns = []
    images = SessionImageStore(directory / "images")
    # A device wake can have its own reply between user prompts. Preserve
    # its replay identity without counting it as another page boundary.
    boundaries = iter(sorted(anchors.items()))
    boundary = next(boundaries, None)
    replay_id = None
    for index in range(start, end):
        first, turn_id = starts[index]
        stop = starts[index + 1][0] if index + 1 < len(starts) else len(history)
        updates = []
        for seq, message, data in history[first:stop]:
            while boundary is not None and boundary[0] <= seq:
                replay_id = boundary[1]
                boundary = next(boundaries, None)
            for update in history_updates(seq, message, data, False, replay_id, statuses, image_store=images):
                update.field_meta["turnId"] = replay_id
                updates.append(update.model_dump(mode="json", by_alias=True, exclude_none=True))
        turns.append({"turnId": turn_id, "turnStatus": statuses.get(turn_id, "interrupted"),
                      "createdAt": _timestamp(events[history[first][0]]["time"]), "updates": updates})
    result = {"sessionId": handle, "historyRevisionId": revision, "hasMore": start > 0, "turns": turns}
    if start:
        result["nextBeforeTurnId"] = starts[start][1]
    return result
