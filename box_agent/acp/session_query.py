"""Read-only ACP projections of the same effective history used by session/load."""

import base64
import re
import stat
from bisect import bisect_right
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from acp import RequestError, start_tool_call, text_block, tool_content, update_agent_message, update_tool_call
from acp.schema import ListSessionsResponse, SessionInfo, UserMessageChunk

from box_agent.acp.debug_logger import acp_logger as log
from box_agent.acp.session_title import saved_title
from box_agent.image_store import SessionImageStore
from box_agent.schema import Message
from box_agent.session_history import current_revision, device_wake_turn_id, effective_events
from box_agent.session_log import (
    TOOL_OUTCOME_UNKNOWN, _normalize_cwd, display_history, read_session_snapshot, session_directory,
)
from box_agent.user_paths import state_path

RootResolver = Callable[[str], Path]

_DEVICE_RUNTIME_INPUT_KINDS = {"device_delegation"}
_DEVICE_INPUT_KINDS = _DEVICE_RUNTIME_INPUT_KINDS | {"device_delegation_continuation"}
_INVOCATION_FIELDS = (
    "invocationId", "skillName", "status", "activationSource", "usageRole", "dependencyOf",
    "skillVersion", "skillSource", "instructionDigest", "contextExpertId", "contextTeamId",
)


def _merge_skill_usage(
    usage: dict[str, tuple[str | None, dict[str, dict[str, str]]]], data: dict[str, Any],
) -> None:
    """Retain only confirmed public receipts. Missing or malformed is not an empty array."""
    turn_id = data.get("turnId")
    rows = data.get("skillInvocations")
    if not isinstance(turn_id, str) or not turn_id or not isinstance(rows, list):
        return
    task_id = data.get("taskId") if isinstance(data.get("taskId"), str) else None
    if not rows:
        usage.setdefault(turn_id, (task_id, {}))
    for row in rows:
        if not isinstance(row, dict) or row.get("status") != "succeeded":
            continue
        if not all(isinstance(row.get(k), str) and row[k] for k in ("invocationId", "skillName")):
            continue
        _, seen = usage.setdefault(turn_id, (task_id, {}))
        if row["invocationId"] not in seen:
            seen[row["invocationId"]] = {k: row[k] for k in _INVOCATION_FIELDS if isinstance(row.get(k), str)}


def replay_anchors(session_id, events, history, replay_device_inputs, checkpoint=None):
    replay_status = {}
    durations = {}
    receipts = []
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
            durations.clear()
            receipts.clear()
        elif (wake_id := device_wake_turn_id(kind, data)) is not None:
            # Legacy compaction copies may repeat the original input facts.
            if wake_id not in seen_wakes:
                bound_turn = wake_id
                seen_wakes.add(wake_id)
                anchors[event["seq"]] = wake_id
        elif kind == "turn/binding":
            bound_turn = data.get("turn_id")
        elif kind == "turn/duration" and isinstance(bound_turn, str) and data.get("turnId") == bound_turn:
            elapsed = data.get("durationMs")
            if type(elapsed) is int and elapsed >= 0:
                durations[bound_turn] = elapsed
        elif kind == "turn/skill_usage" and isinstance(bound_turn, str) and data.get("turnId") == bound_turn:
            # Retain references only. Pagination hasn't selected the visible turns yet.
            receipts.append(data)
        elif kind == "turn/end" and bound_turn:
            replay_status[bound_turn] = {"completed": "complete", "aborted": "cancelled",
                                         "error": "error"}.get(data.get("reason", {}).get("kind"), "interrupted")
    # Derive cursors only from the effective display history. Older logs
    # may have no input facts; a stable cursor keeps load and resume aligned.
    hidden_inputs = set()
    elapsed_by_seq = {}
    for seq, message, _ in history:
        if checkpoint is not None:
            checkpoint()
        facts = message.input_facts or {}
        delegated = facts.get("kind") in _DEVICE_INPUT_KINDS
        if message.role == "user" and facts.get("kind") != "user_supplement" and (
            message.source == "user" or delegated
        ):
            anchors[seq] = facts.get("id") or str(uuid5(NAMESPACE_URL, f"box-agent:{session_id}:{seq}"))
            if delegated and not replay_device_inputs and message.source != "user":
                # Replies retain their turn identity even if this host hides the runtime input.
                hidden_inputs.add(seq)
            elif anchors[seq] in durations:
                elapsed_by_seq[seq] = durations.pop(anchors[seq])
    if history and (not anchors or history[0][0] < min(anchors)):
        seq = history[0][0]
        anchors[seq] = str(uuid5(NAMESPACE_URL, f"box-agent:{session_id}:{seq}"))
    return replay_status, anchors, hidden_inputs, receipts, elapsed_by_seq


def replay_skill_usage(session_id, receipts, anchors, hidden_inputs, checkpoint, *, page=None):
    """Merge bound receipts only for visible inputs in the requested slice."""
    if not receipts:
        return {}
    selected = None
    if page is not None:
        selected = {}
        for seq, _, _ in page:
            checkpoint()
            if seq in anchors and seq not in hidden_inputs:
                selected.setdefault(anchors[seq], seq)
        if not selected:
            return {}
    usage = {}
    for data in receipts:
        checkpoint()
        if selected is None or data["turnId"] in selected:
            _merge_skill_usage(usage, data)
    # As in full replay, only the first visible anchor owns a turn's receipt,
    # even if a repeated anchor falls on a different page.
    skill_usage = {}
    for seq, turn_id in anchors.items():
        checkpoint()
        if turn_id in usage and seq not in hidden_inputs:
            task_id, rows = usage.pop(turn_id)
            if selected is not None and selected[turn_id] != seq:
                continue
            payload = {
                "type": "turn_usage", "version": 3, "acpSessionId": session_id,
                "turnId": turn_id, "skillInvocations": list(rows.values()),
                "skills": [row["skillName"] for row in rows.values()],
            }
            if task_id is not None:
                payload["taskId"] = task_id
            skill_usage[seq] = payload
    return skill_usage


def _tool_identity(name, data):
    fields = {"toolName": name, "toolId": data.get("tool_id"), "serverName": data.get("server_name")}
    return {key: value for key, value in fields.items() if isinstance(value, str) and value.strip()}


def replay_tool_identities(events, history, checkpoint):
    """Join each displayed assistant batch to its own effective execution records."""
    identities = {}
    for seq, message, _ in history:
        checkpoint()
        if message.role != "assistant" or not message.tool_calls:
            continue
        counts = Counter(call.id for call in message.tool_calls)
        calls, results = {}, {}
        # Revisions can leave gaps in seq. Call IDs can recur even within a turn.
        start = bisect_right(events, seq, key=lambda event: event["seq"])
        for i in range(start, len(events)):
            checkpoint()
            event = events[i]
            kind, data = event["type"], event["data"]
            if kind in {"assistant/message", "turn/binding", "turn/start", "turn/end", "surface/reset"}:
                break
            if kind == "user/message" and (data.get("input_facts") or {}).get("kind") != "user_supplement":
                break
            if kind == "tool/call":
                key = data.get("callId")
                if isinstance(key, str) and key in counts:
                    calls[key] = data if key not in calls else None
            elif kind == "tool/result" and event.get("surfaceOp") == "append" and not data.get("surfaceDerived"):
                key = data["message"].get("tool_call_id")
                if isinstance(key, str) and key in counts:
                    results[key] = event if key not in results else None

        for key, count in counts.items():
            checkpoint()
            call = calls.get(key, {})
            result = results.get(key, {})
            if count != 1 or call is None or result is None:
                continue
            data = result.get("data", {})
            fallback = data.get("result") or {}
            primary = _tool_identity(call.get("name"), call)
            secondary = _tool_identity(data.get("message", {}).get("name"), fallback)
            # A reused call ID alone cannot establish that partial identities
            # belong together. Only fill gaps when all shared fields agree.
            shared = primary.keys() & secondary.keys()
            identity = primary or secondary
            if shared and all(primary[k] == secondary[k] for k in shared):
                identity = secondary | primary
            if identity:
                identities[seq, key] = identity
                if result and "serverName" in identity and "toolName" in identity:
                    identities[result["seq"], key] = {
                        "tool_name": identity["toolName"], "server_name": identity["serverName"],
                    }
    return identities


def history_updates(seq, message, saved_data, replay_device_inputs, replay_turn_id, replay_status,
                    request_id=None, image_store=None, *, checkpoint=None, skill_usage=None, tool_identities=None,
                    duration_ms=None):
    updates = []
    record = message.input_facts or {}
    origin_kind = record.get("kind") if replay_device_inputs else None
    if message.role == "user" and (
        message.source == "user" or origin_kind in _DEVICE_INPUT_KINDS
    ):
        record = message.input_facts
        blocks = record["blocks"] if record else [{"type": "text", "text": str(message.content)}]
        for block in blocks:
            if checkpoint is not None:
                checkpoint()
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
            if checkpoint is not None:
                checkpoint()
            identity = (tool_identities or {}).get((seq, call.id), {})
            update = start_tool_call(call.id, identity.get("toolName", call.function.name),
                                     raw_input=call.function.arguments)
            update.field_meta = identity
            updates.append(update)
    elif message.role == "tool":
        result = saved_data.get("result", {})
        failed = bool(saved_data.get("error")) or result.get("success") is False
        updates.append(update_tool_call(message.tool_call_id, status="failed" if failed else "completed",
                                        raw_output=(result.get("rawOutput")
                                                    if message.name == "delegate_to_code_agent" else None),
                                        content=[tool_content(text_block(str(message.content)))]))
        updates[-1].field_meta = (tool_identities or {}).get((seq, message.tool_call_id))
    if skill_usage is not None:
        updates.append(update_tool_call(f"turn-usage-replay-{seq}", raw_output=skill_usage))
    for index, update in enumerate(updates):
        if checkpoint is not None:
            checkpoint()
        update.field_meta = {
            **(update.field_meta or {}),
            "replay": True, "eventId": f"{seq}:{index}",
            "turnStatus": replay_status.get(replay_turn_id, "interrupted"),
        }
        if index == 0 and duration_ms is not None and isinstance(update, UserMessageChunk):
            update.field_meta["durationMs"] = duration_ms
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
    return _encoded_handle(identifier)


def _encoded_handle(identifier: str) -> str:
    encoded = base64.urlsafe_b64encode(identifier.encode()).decode().rstrip("=")
    return f"acp-v1-{encoded}"


def _timestamp(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _is_prompt(message: Message) -> bool:
    return (message.role == "user" and message.source == "user"
            and (message.input_facts or {}).get("kind") not in _DEVICE_INPUT_KINDS | {"user_supplement"})


def _query_root(root_for: RootResolver, session_id: str) -> Path:
    """Keep writer routing authoritative unless its sibling probe fails."""
    try:
        return root_for(session_id)
    except OSError:
        # Probe only this ID, never enumerate the roots for a page. The snapshot
        # still checks the header, parent session and cwd before reading events.
        candidates = []
        for name in ("sessions", "recovered-sessions"):
            try:
                root = state_path(name)
                mode = session_directory(root, session_id).lstat().st_mode
            except OSError:
                continue
            if stat.S_ISDIR(mode):
                candidates.append(root)
        if len(candidates) != 1:
            raise
        return candidates[0]


def _summary(directory: Path, root_for: RootResolver, cwd: str | None) -> SessionInfo | None:
    def visible(header: dict[str, Any]) -> bool:
        return (
            not header.get("parentSession")
            and (not cwd or _normalize_cwd(header["cwd"]) == cwd)
            and _query_root(root_for, header["id"]) == directory.parent
        )

    snapshot = read_session_snapshot(directory, summary=True, include_header=visible)
    if snapshot is None:
        return None
    header, events = snapshot
    handle = _handle(header["id"])
    if len(handle) > 4096:
        return None
    active = effective_events(events)
    history = display_history(active)
    # Pagination starts at the first prompt and hides runtime user inputs.
    last_visible = None
    started = False
    for seq, message, data in history:
        started = started or _is_prompt(message)
        if not started or not data["hasDisplayContent"]:
            continue
        if message.role != "user" or message.source == "user":
            last_visible = seq
    if last_visible is None:
        return None
    stored = saved_title(events)
    title = stored.title if stored else None
    task_id = header.get("scheduleTaskId")
    meta = {"scheduleTaskId": task_id} if isinstance(task_id, str) and task_id.strip() else None
    return SessionInfo(session_id=handle, cwd=header["cwd"], title=title,
                       updated_at=_timestamp(events[last_visible]["time"]), field_meta=meta)


def list_saved(root_for: RootResolver, cwd: str | None, title: str = "") -> ListSessionsResponse:
    keyword = title.strip().casefold()
    sessions = []
    if cwd:
        cwd = _normalize_cwd(cwd)
    roots = {}
    failure = None
    for name in ("sessions", "recovered-sessions"):
        try:
            root = state_path(name)
            roots[root] = list(root.iterdir())
        except FileNotFoundError:
            continue
        except OSError as exc:
            failure = failure or exc
            log.warn("session/list_root_unavailable", root=name, error_type=type(exc).__name__, errno=exc.errno)
    if failure is not None and not roots:
        raise failure

    for directories in roots.values():
        for directory in directories:
            if not re.fullmatch("[0-9a-f]{64}", directory.name):
                continue
            try:
                info = _summary(directory, root_for, cwd)
            except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError, RecursionError):
                continue  # A damaged session must not hide unrelated conversations.
            if info and (not keyword or keyword in (info.title or "").casefold()):
                sessions.append(info)
    sessions.sort(key=lambda info: (info.updated_at, info.session_id), reverse=True)
    return ListSessionsResponse(sessions=sessions)


def history_page(
    root_for: RootResolver, upstream: str, handle: str, source: dict[str, Any],
    *, cwd: str, request_id: int | str, checkpoint: Callable[[], None],
) -> tuple[list[Any], dict[str, Any]]:
    """Return a chronological slice ending strictly before the supplied prompt."""
    checkpoint()
    limit = source.get("count", 10)
    if type(limit) is not int or not 1 <= limit <= 50:
        raise RequestError(-32602, "INVALID_HISTORY_LIMIT", {"code": "INVALID_HISTORY_LIMIT"})
    for field, code in (("cursor", "INVALID_HISTORY_CURSOR"), ("historyRevisionId", "INVALID_HISTORY_REVISION")):
        if field in source and (not isinstance(source[field], str) or not source[field].strip()):
            raise RequestError(-32602, code, {"code": code})
    directory = session_directory(_query_root(root_for, upstream), upstream)

    def matches_session(header: dict[str, Any]) -> bool:
        if header["id"] != upstream or header.get("parentSession"):
            return False
        if _normalize_cwd(cwd) != _normalize_cwd(header["cwd"]):
            raise RequestError(-32012, "SESSION_WORKSPACE_MISMATCH", {"code": "SESSION_WORKSPACE_MISMATCH"})
        return True

    snapshot = read_session_snapshot(directory, include_header=matches_session, checkpoint=checkpoint)
    if snapshot is None:
        raise FileNotFoundError(directory)
    _, events = snapshot
    active = effective_events(events, checkpoint=checkpoint)
    revision = current_revision(active)
    if source.get("historyRevisionId", revision) != revision:
        raise RequestError(-32011, "HISTORY_REVISION_CONFLICT", {
            "code": "HISTORY_REVISION_CONFLICT", "historyRevisionId": revision,
        })
    history = display_history(active, checkpoint=checkpoint)
    statuses, anchors, hidden_inputs, receipts, durations = replay_anchors(handle, active, history, False, checkpoint)
    starts = []
    cursor = source.get("cursor")
    cursor_index = None
    for i, (seq, message, _) in enumerate(history):
        checkpoint()
        if not _is_prompt(message):
            continue
        if cursor is not None and anchors[seq] == cursor:
            if cursor_index is not None:
                raise RequestError(-32602, "HISTORY_CURSOR_NOT_FOUND", {"code": "HISTORY_CURSOR_NOT_FOUND"})
            cursor_index = len(starts)
        starts.append((i, anchors[seq]))
    if cursor is not None and cursor_index is None:
        raise RequestError(-32602, "HISTORY_CURSOR_NOT_FOUND", {"code": "HISTORY_CURSOR_NOT_FOUND"})
    end = len(starts) if cursor_index is None else cursor_index
    start = max(0, end - limit)
    updates = []
    app_markers = None
    images = SessionImageStore(directory / "images")
    # A device wake can have its own reply between user prompts. Preserve
    # its replay identity without counting it as another page boundary.
    checkpoint()
    boundaries = iter(sorted(anchors.items()))
    boundary = next(boundaries, None)
    replay_id = None
    first = starts[start][0] if start < end else len(history)
    stop = starts[end][0] if end < len(starts) else len(history)
    page = history[first:stop]
    tool_identities = replay_tool_identities(active, page, checkpoint)
    skill_usage = replay_skill_usage(handle, receipts, anchors, hidden_inputs, checkpoint, page=page)
    for seq, message, data in page:
        checkpoint()
        while boundary is not None and boundary[0] <= seq:
            checkpoint()
            replay_id = boundary[1]
            boundary = next(boundaries, None)
        for update in history_updates(
            seq, message, data, False, replay_id, statuses, request_id, image_store=images, checkpoint=checkpoint,
            skill_usage=skill_usage.get(seq), tool_identities=tool_identities, duration_ms=durations.get(seq),
        ):
            # Only pagination defers the missing-end fallback until after I/O.
            # A persisted turn/end (including an explicit interruption) wins.
            if replay_id not in statuses:
                del update.field_meta["turnStatus"]
            update.field_meta["turnId"] = replay_id
            call_id = getattr(update, "tool_call_id", None)
            if isinstance(call_id, str) and getattr(update, "raw_output", None) is None:
                if app_markers is None:
                    # An off-page call with the same ID also makes ownership ambiguous.
                    from box_agent.acp.mcp_apps import history_app_markers

                    app_markers = history_app_markers(active, checkpoint)
                if call_id in app_markers:
                    update.field_meta["mcpApp"] = app_markers[call_id]
            updates.append(update)
    info = {"count": end - start, "historyRevisionId": revision, "hasMore": start > 0}
    if start:
        info["nextCursor"] = starts[start][1]
    return updates, info
