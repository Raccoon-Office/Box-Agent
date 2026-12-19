"""Project only public, client-facing fields from shared tool results."""
from __future__ import annotations

from ..acp_content import device_state
from ..events import ToolCallResult, ToolCallStart
from .contracts import Json
from .delegation import SessionExecutor
from .interactions import TOOLS


def tool_update(event: ToolCallStart | ToolCallResult, executor: SessionExecutor) -> tuple[str, Json] | None:
    name = event.tool_name
    payload = {"tool": name, "toolCallId": event.tool_call_id}
    if isinstance(event, ToolCallStart):
        return "tool.start", payload
    payload["success"] = event.success
    raw = event.raw_output
    if not event.success or not isinstance(raw, dict):
        return "tool.end", payload
    if name in TOOLS and raw.get("status") == "waiting":
        # Publish only at durable turn/end, in the same transaction as the answer binding.
        return None
    if name == "artifact_get":
        payload["receipt"] = {k: raw[k] for k in ("name", "action", "reference", "expiresAt")}
    if name in ("session_start", "session_send") and executor.devices:
        snapshot = executor.devices.state_for_target(raw)
        if snapshot:
            payload["receipt"] = {k: snapshot[k] for k in ("deviceId", "sessionId", "turnId", "operationId")}
            payload["receipt"]["status"] = "accepted"
            payload["deviceState"] = device_state(executor.batch.lease.scope.session_id, snapshot, False,
                                                  executor.devices.log.current_revision())
    if name in ("create_scheduled_task", "schedule_update", "schedule_cancel",
                "schedule_pause", "schedule_resume") and raw.get("draftId"):
        receipt = {"draftId": raw["draftId"]}
        if isinstance(raw.get("draft"), dict):
            receipt["kind"] = "officev3_schedule_draft"
            receipt["draft"] = {k: raw["draft"][k] for k in ("name", "prompt", "trigger_type", "cron_expr", "fire_at")
                                if k in raw["draft"]}
        payload["receipt"] = receipt
    return "tool.end", payload
