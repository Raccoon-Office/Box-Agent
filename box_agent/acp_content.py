"""ACP message content shared by the interactive and cloud hosts."""
from __future__ import annotations

import json
from typing import Any
from uuid import uuid4

from acp import PROTOCOL_VERSION, InitializeResponse, text_block, update_agent_message
from acp.schema import AgentCapabilities, Implementation

from . import __version__
from .api.input import UserInput


def initialize_response(capabilities: AgentCapabilities, meta: dict[str, Any] | None = None) -> InitializeResponse:
    return InitializeResponse(
        protocol_version=PROTOCOL_VERSION,
        agent_info=Implementation(name="box-agent", title="Box-Agent", version=__version__),
        agent_capabilities=capabilities,
        field_meta=meta,
    )


def prompt_input(blocks: Any, context: dict[str, Any], input_id: str | None) -> UserInput:
    return UserInput(tuple(blocks), context, input_id)


def decision_message(answer: dict[str, Any]) -> str:
    return ("[HOST_USER_DECISION_RESPONSE]\n" + json.dumps(answer, ensure_ascii=False)
            + "\n[/HOST_USER_DECISION_RESPONSE]")


def message_chunk(text: str):
    return update_agent_message(text_block(text))


def turn_update(update: Any, turn_id: str, **extra: Any) -> tuple[Any, dict[str, Any]]:
    """Build the SDK update and its matching outer session/update metadata."""
    outer = {**extra, "turnId": turn_id}
    metadata = dict(getattr(update, "field_meta", None) or {})
    metadata.pop("turn_id", None)
    return update.model_copy(update={"field_meta": {**metadata, **outer}}), outer


def prompt_outcome(reason: str, status: str, *, failed: bool = False) -> dict[str, Any]:
    """Keep the internal outcome distinct from the limited ACP StopReason enum."""
    return dict(ok=not failed, lastStopReason=reason, runStatus=status,
                completed=status == "completed" and not failed, paused=False)


def prompt_stop_reason(reason: str) -> str:
    if reason == "max_steps":
        return "max_turn_requests"
    if reason in ("max_tokens", "max_turn_requests", "cancelled", "refusal"):
        return reason
    return "end_turn"


def injected_marker(text: str, injection_id: str | None = None) -> str:
    if injection_id:
        return f"[Injected:{injection_id}] {text}"
    return f"[Injected] {text}"


def input_update(injection_id: str | None, status: str, text: str = ""):
    """Echo only consumed inputs. A terminal receipt must never echo a withdrawn message."""
    update = message_chunk(injected_marker(text, injection_id) if status == "injected" else "")
    if injection_id:
        update.field_meta = {"inputStatus": {"injectionId": injection_id, "status": status}}
    return update


def session_state(session_id: str, turn: str, state: str, **details: Any) -> dict[str, Any]:
    return {
        "sessionId": session_id, "_meta": {"turnId": turn},
        "update": {"sessionUpdate": "state_update", "state": state, **details},
    }


def device_permission(session_id: str, device: str, approval: dict) -> dict[str, Any]:
    from acp.schema import PermissionOption, ToolCallUpdate

    from .device_delegation import approval_options

    return dict(
        session_id=session_id,
        tool_call=ToolCallUpdate(tool_call_id=f"device-approval-{approval['approvalRequestId']}",
                                 title=f"{device} · {approval['title']}"),
        options=[PermissionOption.model_validate(item) for item in approval_options(approval)],
        deviceApproval={key: approval[key] for key in ("approvalRequestId", "expiresAt")},
    )


def permission_choice(reply: Any, approval: dict) -> str | None:
    from acp.schema import AllowedOutcome

    from .device_delegation import approval_options

    if isinstance(reply.outcome, AllowedOutcome):
        if reply.outcome.option_id not in {item["optionId"] for item in approval_options(approval)}:
            raise ValueError("unrecognized delegated permission option")
        return reply.outcome.option_id
    return None if "options" in approval else "deny"


async def ask_device_grant(conn: Any, session_id: str, language: str, device_id: str,
                            device_name: str, permission: str) -> bool:
    from acp.schema import AllowedOutcome, PermissionOption, ToolCallUpdate

    if permission != "execute":
        raise ValueError("unsupported device authorization")
    if language == "en":
        title = f'Allow the cloud agent to view sessions and run tasks on "{device_name}"?'
        grant, decline = "Enable for this account and continue", "Not now"
    elif language == "ja":
        title = f"クラウドから「{device_name}」のセッションを閲覧し、タスクを実行することを許可しますか？"
        grant, decline = "このアカウントで有効にして続ける", "今回は許可しない"
    else:
        title = f"允许云端查看「{device_name}」上的会话并执行任务？"
        grant, decline = "为此账号持续开启并继续", "这次不开启"
    reply = await conn.request_permission(
        session_id=session_id,
        tool_call=ToolCallUpdate(
            tool_call_id=f"device-grant-{uuid4().hex}", title=title,
            raw_input={"action": "grant_device_permission", "deviceId": device_id, "permission": permission},
        ),
        options=[
            PermissionOption(option_id="grant", kind="allow_always", name=grant),
            PermissionOption(option_id="decline", kind="reject_once", name=decline),
        ],
    )
    return isinstance(reply.outcome, AllowedOutcome) and reply.outcome.option_id == "grant"


def device_state(session_id: str, snapshot: dict, replay: bool, revision: str) -> dict[str, Any]:
    return {
        "version": 1, "sessionId": session_id, "update": snapshot,
        "_meta": {"turnId": snapshot["parentTurnId"], "replay": replay, "historyRevisionId": revision},
    }
