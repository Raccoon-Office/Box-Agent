"""Small, single-purpose model tools backed by the session dispatcher."""
from __future__ import annotations

import json
from typing import Any, TYPE_CHECKING

from .base import Tool, ToolInvocationContext, ToolResult
from ..agent_profiles import Role

if TYPE_CHECKING:
    from ..orchestration_session import Conversation

_FIELDS = {
    "task": ("string", "Full task and acceptance criteria. Required, nonblank."),
    "title": ("string", "Optional user-visible label, up to 50 characters."),
    "model_alias": ("string", "Optional configured worker model alias. Omit for the role default."),
    "worker_id": ("string", "Direct member ID, e.g. W7. In list_workers, select its dispatch history."),
    "dispatch_id": ("string", "Exact dispatch ID such as D18, never a worker ID."),
    "cursor": ("string", "Copy next_cursor from the previous page, preserving the same worker filter."),
    "page": ("integer", "Result page starting at 1. Default 1."),
    "run_in_background": ("boolean", "Return immediately instead of waiting for this specialist. Default false."),
}
_ACTIONS = {
    "dispatch_worker": ("Assign work to a new member.", ("task",), ("title", "model_alias")),
    "resume_worker": ("Continue an idle member whose latest dispatch you have seen.",
                      ("worker_id", "task"), ("title",)),
    "list_workers": ("List direct members, or one member's dispatches. Five per page.",
                     (), ("worker_id", "cursor")),
    "get_worker_result": ("Read one dispatch now. Completion arrives automatically, do not poll.",
                          ("dispatch_id",), ("page",)),
    "stop_worker": ("Stop only this exact dispatch and its descendants.", ("dispatch_id",), ()),
}
DELEGATION_TOOL_NAMES = frozenset(_ACTIONS)


def reply(data: dict[str, Any]) -> ToolResult:
    content = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return ToolResult(success="error" not in data, content=content, raw_output=data,
                      error=content if "error" in data else None, model_context=content)


def failure(code: str, hint: str) -> ToolResult:
    return reply({"error": code, "hint": hint})


class DelegationTool(Tool):
    uses_invocation_context = True

    def __init__(self, scope: Conversation, name: str) -> None:
        self.scope = scope
        self._name = name
        desc, required, optional = _ACTIONS[name]
        self.parallel_safe = False
        self.supports_delegated_budget = "task" in required
        if self.supports_delegated_budget:
            if scope.role is Role.WORKER:
                optional += ("run_in_background",)
                self.parallel_safe = True
                self.needs_job_registry = True
                desc += " Wait by default. Separate independent calls can run in parallel."
            else:
                desc += " Runs in the session background. Acknowledge and finish this reply."
            if name == "dispatch_worker":
                desc += " Available aliases: " + ", ".join(scope.session.models.clients)
        self._description = desc
        self.optional = optional
        self._parameters = {
            "type": "object", "additionalProperties": False, "required": list(required),
            "properties": {
                key: {"type": _FIELDS[key][0], "description": _FIELDS[key][1]}
                for key in required + optional
            },
        }
        if "page" in optional:
            self._parameters["properties"]["page"]["description"] += (
                f" Up to {scope.session.detail_page_chars} characters per page."
            )

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return self._description

    @property
    def parameters(self) -> dict[str, Any]:
        return self._parameters

    def normalize_arguments(self, arguments: dict[str, Any]) -> dict[str, Any]:
        out = arguments.copy()
        for field in self.optional:
            value = out.get(field)
            if value is None or (field in ("title", "model_alias") and isinstance(value, str)
                                 and not value.strip()):
                out.pop(field, None)
        return out

    def prepare_arguments(self, arguments):
        args, error = super().prepare_arguments(arguments)
        if error or any(isinstance(v, str) and not v.strip() for v in args.values()) or (
            "page" in args and (type(args["page"]) is not int or args["page"] < 1)
        ):
            return args, failure("INVALID_ARGUMENTS", f"Check {self.name} fields. "
                                 "Use worker_id for resume/history and dispatch_id for result/stop.")
        return args, None

    async def _invoke_validated(self, arguments, *, context: ToolInvocationContext | None):
        return await self.scope.session.invoke(self.scope, self.name, arguments, context)

    async def execute(self, **kwargs: Any) -> ToolResult:
        return await self.invoke(kwargs)


def delegation_tools(scope: Conversation) -> dict[str, Tool]:
    if scope.role.child is None:
        return {}
    return {name: DelegationTool(scope, name) for name in _ACTIONS}

