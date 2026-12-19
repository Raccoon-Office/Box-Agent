"""Recover the base version from a successful native Skill tool receipt."""

from __future__ import annotations

import re

from box_agent.skill_context import read_reference

from .attribution import SkillVersion
from .tool_evidence import original_event, result_call_id

SKILL_TOOLS = {"get_skill", "skill_view"}
_REUSE = re.compile(r"Skill '([^'\n]+)' revision [0-9a-f]{64} is fully present in this request; reuse that reference\.")


class SkillUsage:
    def __init__(self):
        self.calls: dict[str, int] = {}

    def observe(self, event: dict) -> SkillVersion | None:
        if not original_event(event):
            return None
        kind, data = event["type"], event["data"]
        if kind == "turn/end":
            self.calls.clear()
        elif kind == "tool/call" and data.get("name") in SKILL_TOOLS:
            if "not_needed_reason" not in (data.get("arguments") or {}):
                self.calls[data["callId"]] = data["turn"]
        elif kind == "tool/result":
            call_id = result_call_id(event)
            if call_id not in self.calls or self.calls.pop(call_id) != data.get("turn"):
                return None
            result = data["result"]
            if result["success"] is True:
                raw = result.get("rawOutput")
                if isinstance(raw, dict) and isinstance(raw.get("skill_reference"), dict):
                    return SkillVersion.from_reference(raw["skill_reference"])
                text = result.get("content") or data["message"].get("content")
                if isinstance(text, str):
                    parsed = read_reference(text)
                    if parsed and parsed[1].strip():
                        return SkillVersion.from_reference(parsed[0])
                    receipt = _REUSE.fullmatch(text)
                    if receipt:
                        return SkillVersion(receipt[1], None)
        return None
