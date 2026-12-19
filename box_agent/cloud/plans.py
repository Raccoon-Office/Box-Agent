"""Validate 2c's scheduled wakeups before acquiring a model or invoking tools."""
from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .contracts import Json, digest


class InactiveTrigger(Exception):
    """A terminal, obsolete wakeup. Do not suspend the user's next turn."""


def _instant(value: object) -> datetime | None:
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp.astimezone(timezone.utc) if stamp.tzinfo else None
    except (ValueError, OverflowError):
        return None


def timer_key(payload: Json) -> str:
    # Keep the original event and original spelling for audit and model grants.
    stamp = _instant(payload["scheduledAt"])
    value = stamp.isoformat().replace("+00:00", "Z") if stamp else payload["scheduledAt"]
    return digest("timer", payload["scheduleId"], value)


def context_params(event: Json) -> Json:
    if event["type"] == "timer.triggered" and any(
            key in event["payload"] for key in ("version", "triggerId", "expiresAt")):
        return {"triggerEventId": event["eventId"]}
    return {}


def known_zone(name: object) -> bool:
    if name in ("Asia/Shanghai", "UTC"):  # Preserve the default on hosts without an IANA database.
        return True
    if not isinstance(name, str) or not name or len(name) > 128:
        return False
    try:
        ZoneInfo(name)
    except (ValueError, OSError, ZoneInfoNotFoundError):
        return False
    return True


def check_trigger(event: Json, snapshot: Json) -> None:
    if event["type"] != "timer.triggered":
        return
    data = event["payload"]
    if (data.get("executionMode", "assistant") != "assistant" or data.get("status", "active") != "active"
            or data.get("revoked", False) is not False or data.get("enabled", True) is not True
            or data.get("confirmed", True) is not True):
        raise InactiveTrigger
    strict = bool(context_params(event))
    plans = snapshot.get("schedules")
    # An old 2c host may send only an opaque, already authorized occurrence.
    if not strict and "schedules" not in snapshot:
        return
    if not isinstance(plans, list):
        raise InactiveTrigger
    matches = [p for p in plans if isinstance(p, dict) and p.get("scheduleId") == data["scheduleId"]]
    if len(matches) != 1:
        raise InactiveTrigger
    plan = matches[0]
    if (plan.get("status", "active") != "active" or plan.get("enabled", True) is not True
            or plan.get("executionMode", "assistant") != "assistant" or plan.get("confirmed", True) is not True
            or plan.get("revoked", False) is not False):
        raise InactiveTrigger
    if not strict and "triggerId" not in plan:
        if "timezone" in data and data["timezone"] != plan.get("timezone"):
            raise InactiveTrigger
        return
    for key in ("version", "triggerId", "timezone"):
        value = data.get(key)
        if not isinstance(value, str) or not value.strip() or len(value) > 256 or value != plan.get(key):
            raise InactiveTrigger
    scheduled, expiry = _instant(data.get("scheduledAt")), _instant(data.get("expiresAt"))
    now = datetime.now(timezone.utc)
    if (plan.get("status") != "active" or plan.get("executionMode") != "assistant" or plan.get("confirmed") is not True
            or not known_zone(data["timezone"]) or not scheduled or not expiry
            or scheduled != _instant(plan.get("scheduledAt")) or expiry != _instant(plan.get("expiresAt"))
            or not scheduled <= now < expiry):
        raise InactiveTrigger


class ScheduleDrafts:
    """Run-scoped hints. 2c must still verify ownership and version on confirmation."""

    def __init__(self) -> None:
        self.controls: tuple[str, ...] = ()
        self.plans: dict[str, Json] = {}

    def bind(self, snapshot: Json) -> None:
        actions = snapshot.get("scheduleDraftActions")
        if isinstance(actions, list):
            self.controls = tuple(a for a in ("pause", "resume") if a in actions)
        self.observe(snapshot.get("schedules"))

    def observe(self, rows: object) -> None:
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict) and isinstance(row.get("scheduleId"), str):
                    self.plans[row["scheduleId"]] = {
                        k: row[k] for k in ("version", "timezone", "status") if k in row
                    }

    def timezone(self, action: str, params: Json) -> str:
        plan = self.plans.get(params.get("scheduleId"), {})
        if "version" in plan and plan["version"] != params.get("version"):
            raise ValueError("计划版本已变化，请重新查询。")
        if action in ("pause", "resume"):
            required = "active" if action == "pause" else "paused"
            if (action not in self.controls or plan.get("status") != required or not plan.get("version")
                    or not plan.get("timezone")):
                raise ValueError("请先查询计划并核对当前状态与版本。")
        zone = plan.get("timezone", "Asia/Shanghai")
        if not known_zone(zone):
            raise ValueError("无法确认计划时区，请先核对。")
        return zone
