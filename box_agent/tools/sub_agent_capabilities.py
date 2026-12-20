"""Capability resolution for delegated sub-agent tasks.

The public request stays intentionally small.  This module normalizes it,
derives a fail-closed child policy, and intersects the requested capabilities
with the parent's live tool map and selected Skills.

It deliberately does not execute tools or call an LLM.  The resolved bundle
contains the original live tool instances so their existing PermissionEngine
checks remain the final resource-level authority.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from .. import skill_dependencies
from ..config import ToolLimitsConfig
from .base import Tool
from .plugin_progress import ProgressReporter, resolve_reporter

_DEFAULT_SUB_AGENT_LIMITS = ToolLimitsConfig().sub_agent
GENERAL_LOOP_MAX_STEPS = _DEFAULT_SUB_AGENT_LIMITS.general_max_steps
GENERAL_LOOP_MAX_TOOL_CALLS = _DEFAULT_SUB_AGENT_LIMITS.general_max_tool_calls
BATCH_FILES_MAX_FILES = 32
BATCH_FILES_MAX_STEPS = 1
BATCH_AGGREGATE_MAX_CHARS = 200_000
# One long file may use the whole allowance; the model's context is checked separately.
BATCH_FILE_MAX_CHARS = BATCH_AGGREGATE_MAX_CHARS

_BATCH_FILES_ALLOWED_TOOLS = frozenset({"read_file"})
DEFAULT_SAFE_TOOL_NAMES = frozenset(
    {"glob", "grep", "query_jsonl", "read_email", "read_file", "search_files"}
)
DEFAULT_READ_TOOL_NAMES = DEFAULT_SAFE_TOOL_NAMES | frozenset({"web_extract", "web_search"})
SKILL_READ_TOOL_NAMES = frozenset({"get_skill", "list_skills"})
PATH_SCOPED_WRITE_TOOLS = frozenset({"append_file", "apply_patch", "edit_file", "write_file", "extract_email_attachment"})
TRUSTED_NETWORK_TOOL_NAMES = frozenset(
    {"generate_image", "inspect_images", "web_extract", "web_search"}
)
TRUSTED_UNSCOPED_WRITE_TOOLS = frozenset({"generate_image"})
EXECUTION_TOOL_NAMES = frozenset({"bash", "execute_code"})
DELEGABLE_PROCESS_TOOL_NAMES = EXECUTION_TOOL_NAMES | frozenset({"sandbox_status"})

MINIMAL_DELEGATION_EXAMPLE: dict[str, Any] = {
    "task": "Read the provided files and summarize them.",
    "required_tools": ["read_file"],
}


@dataclass(frozen=True)
class ToolCapabilityMetadata:
    """Security-relevant traits for built-in tools."""

    read: bool = False
    write: bool = False
    network: bool = False
    process: bool = False
    external_side_effect: bool = False


# Keep this map intentionally small and explicit.  Unknown live tools are
# treated conservatively rather than inferred from their description.
BUILTIN_TOOL_CAPABILITIES: dict[str, ToolCapabilityMetadata] = {
    "read_file": ToolCapabilityMetadata(read=True),
    "read_email": ToolCapabilityMetadata(read=True),
    "extract_email_attachment": ToolCapabilityMetadata(read=True, write=True),
    "query_jsonl": ToolCapabilityMetadata(read=True),
    "search_files": ToolCapabilityMetadata(read=True),
    "grep": ToolCapabilityMetadata(read=True),
    "glob": ToolCapabilityMetadata(read=True),
    "write_file": ToolCapabilityMetadata(write=True),
    "append_file": ToolCapabilityMetadata(write=True),
    "edit_file": ToolCapabilityMetadata(write=True),
    "apply_patch": ToolCapabilityMetadata(write=True),
    "bash": ToolCapabilityMetadata(read=True, write=True, network=True, process=True),
    "bash_output": ToolCapabilityMetadata(read=True, process=True),
    "bash_kill": ToolCapabilityMetadata(process=True),
    "execute_code": ToolCapabilityMetadata(read=True, write=True, network=True, process=True),
    "sandbox_status": ToolCapabilityMetadata(read=True, process=True),
    "web_search": ToolCapabilityMetadata(read=True, network=True),
    "web_extract": ToolCapabilityMetadata(read=True, network=True),
    "inspect_images": ToolCapabilityMetadata(read=True, network=True),
    "read_video": ToolCapabilityMetadata(read=True, network=True, process=True),
    "generate_image": ToolCapabilityMetadata(write=True, network=True),
    "get_skill": ToolCapabilityMetadata(read=True),
    "list_skills": ToolCapabilityMetadata(read=True),
    "memory_read": ToolCapabilityMetadata(read=True),
    "memory_search": ToolCapabilityMetadata(read=True),
    "memory_write": ToolCapabilityMetadata(write=True),
    "memory_edit": ToolCapabilityMetadata(write=True),
    "memory_list_corrections": ToolCapabilityMetadata(read=True),
    "memory_write_correction": ToolCapabilityMetadata(write=True),
    "memory_supersede_correction": ToolCapabilityMetadata(write=True),
    "memory_delete_correction": ToolCapabilityMetadata(write=True),
    "plan_read": ToolCapabilityMetadata(read=True),
    "plan_write": ToolCapabilityMetadata(write=True),
    "todo_read": ToolCapabilityMetadata(read=True),
    "todo_write": ToolCapabilityMetadata(write=True),
    "goal_read": ToolCapabilityMetadata(read=True),
    "goal_write": ToolCapabilityMetadata(write=True),
    "mcp_config": ToolCapabilityMetadata(write=True, external_side_effect=True),
    "create_scheduled_task": ToolCapabilityMetadata(external_side_effect=True),
    "obsidian_create_note": ToolCapabilityMetadata(write=True, external_side_effect=True),
    "obsidian_update_note": ToolCapabilityMetadata(write=True, external_side_effect=True),
    "obsidian_daily_note": ToolCapabilityMetadata(write=True, external_side_effect=True),
}

_GUI_SERVERS = frozenset({"browser-gateway", "computer-use", "cua-repl"})
_PLAYWRIGHT_BLOCKED_TOOLS = frozenset({"managed_browser_file_upload"})


def _is_disabled_gui_tool(name: str, tool: Tool) -> bool:
    """Shared user tabs, desktop input and parent-owned JS stay parent-only."""
    return (
        name.startswith(("user_browser_", "browser_repl_", "cua_repl_", "mcp__computer-use__"))
        or name == "ensure_cua_ready"
        or getattr(tool, "server_name", "") in _GUI_SERVERS
    )


def _is_managed_browser_tool(name: str) -> bool:
    return name.startswith("managed_browser_")


def _tool_capability_metadata(name: str, tool: Tool) -> ToolCapabilityMetadata | None:
    from ..desktop_memory.tools import DesktopMemoryTool
    from .memory_tool import (
        ExternalMemoryReadTool, ExternalMemorySearchTool,
        MemsenseMemoryMutationTool, is_memory_tool,
    )

    # Local and remote memory share names, but have different permission boundaries.
    if isinstance(tool, DesktopMemoryTool):
        if tool.operation in {"search", "managed_read", "experience_search"}:
            return ToolCapabilityMetadata(read=True, network=True)
        # Core reads establish candidates for parent-owned model qualification.
        return ToolCapabilityMetadata(read=tool.operation == "read", write=tool.operation != "read",
                                      network=True, external_side_effect=True)
    if isinstance(tool, (ExternalMemoryReadTool, ExternalMemorySearchTool)):
        return ToolCapabilityMetadata(read=True, network=True)
    if isinstance(tool, MemsenseMemoryMutationTool):
        return ToolCapabilityMetadata(write=True, network=True, external_side_effect=True)
    if name.startswith("memory_") and not is_memory_tool(tool):
        # An eager MCP tool can replace a built-in; its name cannot confer local trust.
        return None

    if isinstance(tool, ProgressReporter):
        return ToolCapabilityMetadata()
    metadata = BUILTIN_TOOL_CAPABILITIES.get(name)
    if metadata is not None:
        return metadata

    # Keep the existing explicit managed-browser grant. The session pool gives
    # each child its own pages; a tool name alone never grants MCP authority.
    if getattr(tool, "server_name", "") == "playwright":
        if name in _PLAYWRIGHT_BLOCKED_TOOLS:
            return ToolCapabilityMetadata(read=True, network=True, external_side_effect=True)
        return ToolCapabilityMetadata(read=True, network=True)
    return None


@dataclass(frozen=True)
class DelegationConstraints:
    read_only: bool = True
    network: bool = False
    write_scope: tuple[str, ...] | None = None
    external_side_effect: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "read_only": self.read_only,
            "network": self.network,
            "write_scope": list(self.write_scope) if self.write_scope else None,
            "external_side_effect": self.external_side_effect,
        }


@dataclass(frozen=True)
class DelegationBudget:
    max_steps: int
    max_tool_calls: int

    def to_dict(self) -> dict[str, int]:
        return {
            "max_steps": self.max_steps,
            "max_tool_calls": self.max_tool_calls,
        }


@dataclass(frozen=True)
class DelegationSpec:
    title: str | None
    task: str
    strategy: str
    required_tools: tuple[str, ...]
    skill_names: tuple[str, ...]
    files: tuple[str, ...]
    constraints: DelegationConstraints
    budget: DelegationBudget
    defaults_applied: tuple[str, ...]


@dataclass(frozen=True)
class CapabilityFailure:
    """Stable structured failure returned before a child LLM starts."""

    code: str
    message: str
    retryable: bool
    invalid_fields: tuple[str, ...] = ()
    defaults_applied: tuple[str, ...] = ()
    pending_source: str | None = None
    details: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "type": "sub_agent_delegation_error",
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
            "invalid_fields": list(self.invalid_fields),
            "defaults_applied": list(self.defaults_applied),
        }
        if self.pending_source:
            payload["pending_source"] = self.pending_source
        if self.details:
            payload.update(self.details)
        if self.code == "INVALID_DELEGATION_SPEC":
            payload["minimal_valid_example"] = MINIMAL_DELEGATION_EXAMPLE
            payload["retry_limit"] = 1
            field_corrections: dict[str, Any] = {}
            if any(field == "budget" or field.startswith("budget.") for field in self.invalid_fields):
                field_corrections["budget"] = {
                    "message": "Pass budget as a JSON object, never as a JSON string.",
                    "example": {"max_steps": 24, "max_tool_calls": 36},
                }
            if any(
                field == "write_scope" or field.startswith("write_scope[")
                for field in self.invalid_fields
            ):
                if (self.details or {}).get("write_scope_reason") == "missing_write_tool":
                    field_corrections["write_scope"] = {
                        "message": (
                            "write_scope declares outputs, but explicit required_tools "
                            "contains no file-write tool. For a write task, include "
                            "write_file, edit_file, apply_patch, append_file, or extract_email_attachment in required_tools, "
                            "or omit required_tools to use scoped file-tool defaults. "
                            "For a read-only task, remove write_scope."
                        ),
                    }
                    payload["minimal_valid_example"] = {
                        "task": "Read the inputs and write the assigned output.",
                        "required_tools": ["read_file", "write_file"],
                        "write_scope": ["research/dim01.md"],
                    }
                else:
                    field_corrections["write_scope"] = {
                        "message": (
                            "Path-based write tools require an exact, non-empty output "
                            "scope for this child. Parallel children need disjoint scopes."
                        ),
                        "example": ["research/dim01.md"],
                    }
            if field_corrections:
                payload["field_corrections"] = field_corrections
        elif self.code == "CAPABILITY_CONSTRAINT_CONFLICT" and self.details:
            denied_reason = self.details.get("denied_reason")
            denied_tool = self.details.get("tool")
            if denied_reason == "write_scope_required" and denied_tool in PATH_SCOPED_WRITE_TOOLS:
                payload["correction_hint"] = (
                    "Retry once with an exact session-cwd-relative write_scope for "
                    "only this child's output. Parallel children must use disjoint scopes."
                )
        return payload


@dataclass(frozen=True)
class ResolvedCapabilityBundle:
    spec: DelegationSpec
    tools: dict[str, Tool]
    skills: tuple[Any, ...]
    denied_tools: tuple[dict[str, str], ...]

    @property
    def resolved_tool_names(self) -> tuple[str, ...]:
        return tuple(self.tools)

    @property
    def resolved_skill_names(self) -> tuple[str, ...]:
        return tuple(skill.name for skill in self.skills)

    def diagnostic_payload(self) -> dict[str, Any]:
        return {
            "strategy": self.spec.strategy,
            "requested_tools": list(self.spec.required_tools),
            "resolved_tools": list(self.resolved_tool_names),
            "denied_tools": [dict(item) for item in self.denied_tools],
            "requested_skills": list(self.spec.skill_names),
            "resolved_skills": list(self.resolved_skill_names),
            "files": list(self.spec.files),
            "constraints": self.spec.constraints.to_dict(),
            "budget": self.spec.budget.to_dict(),
            "defaults_applied": list(self.spec.defaults_applied),
        }


def _normalized_string_list(
    value: Any,
    *,
    field_name: str,
    invalid_fields: list[str],
    required_non_empty: bool = False,
) -> tuple[str, ...]:
    if not isinstance(value, list):
        invalid_fields.append(field_name)
        return ()
    normalized: set[str] = set()
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            invalid_fields.append(f"{field_name}[{index}]")
            continue
        normalized.add(item.strip())
    if required_non_empty and not normalized:
        invalid_fields.append(field_name)
    return tuple(sorted(normalized))


def _unknown_fields(value: Mapping[str, Any], allowed: set[str], prefix: str) -> list[str]:
    return [f"{prefix}.{name}" for name in sorted(set(value) - allowed)]


def parse_delegation_spec(
    *,
    task: Any,
    title: Any = "",
    skills: Any = None,
    required_tools: Any = None,
    files: Any = None,
    write_scope: Any = None,
    budget: Any = None,
    default_required_tools: tuple[str, ...] = (),
    general_max_steps: int = GENERAL_LOOP_MAX_STEPS,
    general_max_tool_calls: int = GENERAL_LOOP_MAX_TOOL_CALLS,
) -> DelegationSpec | CapabilityFailure:
    """Validate a flat request and derive its internal child policy."""

    invalid_fields: list[str] = []
    defaults_applied: list[str] = []

    if not isinstance(task, str) or not task.strip():
        invalid_fields.append("task")
        normalized_task = ""
    else:
        normalized_task = task.strip()

    if title is None:
        title = ""
    if not isinstance(title, str):
        invalid_fields.append("title")
        normalized_title = None
    else:
        normalized_title = title.strip() if isinstance(title, str) and title.strip() else None
        if normalized_title is None:
            defaults_applied.append("title")

    if skills is None:
        skills = []
        defaults_applied.append("skills")
    skill_names = _normalized_string_list(
        skills,
        field_name="skills",
        invalid_fields=invalid_fields,
    )

    if files is None:
        normalized_files = ()
    else:
        normalized_files = _normalized_string_list(
            files,
            field_name="files",
            invalid_fields=invalid_fields,
        )
        if not normalized_files:
            invalid_fields.append("files")
        if len(normalized_files) > BATCH_FILES_MAX_FILES:
            invalid_fields.append("files")
    if write_scope is None:
        normalized_write_scope = None
    elif isinstance(write_scope, str):
        if write_scope.strip():
            normalized_write_scope = (write_scope.strip(),)
        else:
            invalid_fields.append("write_scope")
            normalized_write_scope = None
    elif isinstance(write_scope, list):
        normalized_write_scope = _normalized_string_list(
            write_scope,
            field_name="write_scope",
            invalid_fields=invalid_fields,
            required_non_empty=True,
        )
    else:
        invalid_fields.append("write_scope")
        normalized_write_scope = None

    if budget is None:
        budget = {}
    if not isinstance(budget, dict):
        invalid_fields.append("budget")
        budget = {}
    else:
        invalid_fields.extend(
            _unknown_fields(budget, {"max_steps", "max_tool_calls"}, "budget")
        )
    if "max_steps" not in budget:
        defaults_applied.append("budget.max_steps")
    raw_steps = budget.get("max_steps", general_max_steps)
    if not isinstance(raw_steps, int) or isinstance(raw_steps, bool) or raw_steps < 1:
        invalid_fields.append("budget.max_steps")
        raw_steps = general_max_steps

    if required_tools is None:
        default_names = DEFAULT_READ_TOOL_NAMES
        if skill_names:
            default_names |= SKILL_READ_TOOL_NAMES
        if normalized_write_scope:
            default_names |= PATH_SCOPED_WRITE_TOOLS
        selected_defaults = set(default_required_tools) & default_names
        if normalized_files:
            # Files require an actual reader; the resolver reports a missing
            # parent read_file instead of starting a child unable to read inputs.
            selected_defaults.add("read_file")
            if (not normalized_write_scope and min(raw_steps, general_max_steps) == 1
                    and not any(Path(file).suffix.casefold() == ".eml" for file in normalized_files)):
                # Preserve old one-call file summaries within their stated budget.
                selected_defaults = {"read_file"}
        normalized_required_tools = tuple(sorted(selected_defaults))
        defaults_applied.append("required_tools")
    else:
        normalized_required_tools = _normalized_string_list(
            required_tools,
            field_name="required_tools",
            invalid_fields=invalid_fields,
        )
    # Preserve the bounded batch path for file-only reads. Declared outputs
    # need the ordinary loop, even when the caller leaves tool selection to us.
    strategy = (
        "batch_files"
        if normalized_files
        and not normalized_write_scope
        and set(normalized_required_tools) == {"read_file"}
        else "general_loop"
    )
    if "sub_agent" in normalized_required_tools:
        invalid_fields.append("required_tools")

    requested_path_writes = set(normalized_required_tools) & PATH_SCOPED_WRITE_TOOLS
    missing_default_writers = bool(
        required_tools is None and normalized_write_scope and not requested_path_writes
    )
    scope_conflict = bool(
        required_tools is not None and normalized_write_scope and not requested_path_writes
    )
    if requested_path_writes and not normalized_write_scope:
        invalid_fields.append("write_scope")
    if scope_conflict:
        invalid_fields.append("write_scope")

    parsed_constraints = DelegationConstraints(
        read_only=not bool(
            requested_path_writes
            or set(normalized_required_tools) & TRUSTED_UNSCOPED_WRITE_TOOLS
            or set(normalized_required_tools) & EXECUTION_TOOL_NAMES
        ),
        network=bool(
            (
                set(normalized_required_tools)
                & (TRUSTED_NETWORK_TOOL_NAMES | EXECUTION_TOOL_NAMES)
            )
            or any(_is_managed_browser_tool(name) for name in normalized_required_tools)
        ),
        write_scope=normalized_write_scope,
        external_side_effect=False,
    )

    if strategy == "batch_files":
        max_steps = min(raw_steps, BATCH_FILES_MAX_STEPS)

        if "max_tool_calls" not in budget:
            defaults_applied.append("budget.max_tool_calls")
        raw_tool_calls = budget.get("max_tool_calls", len(normalized_files))
        if (
            not isinstance(raw_tool_calls, int)
            or isinstance(raw_tool_calls, bool)
            or raw_tool_calls < len(normalized_files)
        ):
            invalid_fields.append("budget.max_tool_calls")
            raw_tool_calls = len(normalized_files)
        max_tool_calls = min(
            raw_tool_calls,
            len(normalized_files),
            BATCH_FILES_MAX_FILES,
        )
    else:
        max_steps = min(raw_steps, general_max_steps)

        if "max_tool_calls" not in budget:
            defaults_applied.append("budget.max_tool_calls")
        raw_tool_calls = budget.get("max_tool_calls", general_max_tool_calls)
        if (
            not isinstance(raw_tool_calls, int)
            or isinstance(raw_tool_calls, bool)
            or raw_tool_calls < 1
        ):
            invalid_fields.append("budget.max_tool_calls")
            raw_tool_calls = general_max_tool_calls
        max_tool_calls = min(raw_tool_calls, general_max_tool_calls)

    if invalid_fields:
        return CapabilityFailure(
            code="INVALID_DELEGATION_SPEC",
            message="The sub-agent capability declaration is invalid; fix the listed fields and retry at most once.",
            retryable=True,
            invalid_fields=tuple(sorted(set(invalid_fields))),
            defaults_applied=tuple(sorted(set(defaults_applied))),
            details={"write_scope_reason": "missing_write_tool"} if scope_conflict else None,
        )

    if missing_default_writers:
        return CapabilityFailure(
            code="REQUIRED_TOOL_NOT_FOUND",
            message="A write_scope was provided, but the parent session has no available file-write tools.",
            retryable=False,
            defaults_applied=tuple(sorted(set(defaults_applied))),
            details={"required_any_of": sorted(PATH_SCOPED_WRITE_TOOLS)},
        )

    return DelegationSpec(
        title=normalized_title,
        task=normalized_task,
        strategy=strategy,
        required_tools=normalized_required_tools,
        skill_names=skill_names,
        files=normalized_files,
        constraints=parsed_constraints,
        budget=DelegationBudget(
            max_steps=max_steps,
            max_tool_calls=max_tool_calls,
        ),
        defaults_applied=tuple(sorted(set(defaults_applied))),
    )


def _mcp_state(value: Any) -> str:
    if isinstance(value, str) and value.lower() in {"loading", "ready"}:
        return value.lower()
    if isinstance(value, dict):
        state = value.get("state") or value.get("mcp")
        if isinstance(state, str) and state.lower() in {"loading", "ready"}:
            return state.lower()
    return "ready"


def _tool_denial_reason(
    name: str,
    tool: Tool,
    *,
    strategy: str,
    constraints: DelegationConstraints,
) -> str | None:
    if _is_disabled_gui_tool(name, tool):
        return "gui_delegation_disabled"
    if strategy == "batch_files" and name not in _BATCH_FILES_ALLOWED_TOOLS:
        return "not_allowed_by_strategy"

    metadata = _tool_capability_metadata(name, tool)
    if metadata is None:
        return "unknown_capability_metadata"

    from .mcp_loader import MCPTool
    if (isinstance(tool, MCPTool) and tool.server_name == "playwright"
            and not tool.supports_isolated_browser_context):
        return "browser_isolation_unavailable"

    if metadata.process and name not in DELEGABLE_PROCESS_TOOL_NAMES:
        return "process_not_delegable"

    if constraints.read_only and (metadata.write or name in EXECUTION_TOOL_NAMES):
        return "read_only"
    if not constraints.network and metadata.network:
        return "network_disabled"
    if not constraints.external_side_effect and metadata.external_side_effect:
        return "external_side_effect_disabled"
    if (
        constraints.write_scope is not None
        and metadata.write
        and name not in EXECUTION_TOOL_NAMES
        and name not in PATH_SCOPED_WRITE_TOOLS
    ):
        return "write_scope_unenforceable"
    return None


class CapabilityResolver:
    """Resolve a validated spec against live tools and the current SkillLoader."""

    def resolve(
        self,
        spec: DelegationSpec,
        *,
        parent_tools: Mapping[str, Tool],
        skill_loader: Any | None = None,
        skill_access_filter: Callable[[Any], bool] | None = None,
        capability_state: Any = "ready",
        permission_negotiator_available: bool = False,
        refresh_skills: bool = True,
    ) -> ResolvedCapabilityBundle | CapabilityFailure:
        # Keep permission_negotiator_available for existing callers. Execution
        # tools request approval through their inherited policy only when needed.
        skills_or_failure = self._resolve_skills(spec, skill_loader, skill_access_filter, refresh=refresh_skills)
        if isinstance(skills_or_failure, CapabilityFailure):
            return skills_or_failure
        skills = skills_or_failure

        requested_required = set(spec.required_tools)
        if "sub_agent" in requested_required:
            return CapabilityFailure(
                code="CAPABILITY_CONSTRAINT_CONFLICT",
                message="Recursive sub-agent delegation is not allowed.",
                retryable=True,
                details={
                    "tool": "sub_agent",
                    "denied_reason": "recursive_delegation_disabled",
                    "constraints": spec.constraints.to_dict(),
                },
            )
        candidates = set(requested_required)

        resolved: dict[str, Tool] = {}
        denied: list[dict[str, str]] = []
        mcp_state = _mcp_state(capability_state)

        for name in sorted(candidates):
            tool = parent_tools.get(name)
            if tool is None and name.startswith("report_progress_"):
                tool = resolve_reporter(name, parent_tools)
            origin = "required"
            if tool is None:
                reason = (
                    "not_ready"
                    if name not in BUILTIN_TOOL_CAPABILITIES and mcp_state == "loading"
                    else "not_found"
                )
                denied.append({"name": name, "origin": origin, "reason": reason})
                if reason == "not_ready":
                    return CapabilityFailure(
                        code="REQUIRED_TOOL_NOT_READY",
                        message=f"Required tool '{name}' is not ready while MCP capabilities are loading.",
                        retryable=True,
                        pending_source="mcp",
                        details={"tool": name},
                    )
                return CapabilityFailure(
                    code="REQUIRED_TOOL_NOT_FOUND",
                    message=f"Required tool '{name}' is not available in the parent session.",
                    retryable=False,
                    details={"tool": name},
                )

            reason = _tool_denial_reason(
                name,
                tool,
                strategy=spec.strategy,
                constraints=spec.constraints,
            )
            if reason:
                denied.append({"name": name, "origin": origin, "reason": reason})
                return CapabilityFailure(
                    code="CAPABILITY_CONSTRAINT_CONFLICT",
                    message=f"Required tool '{name}' conflicts with the derived child policy.",
                    retryable=True,
                    details={
                        "tool": name,
                        "denied_reason": reason,
                        "constraints": spec.constraints.to_dict(),
                    },
                )
            resolved[name] = tool

        return ResolvedCapabilityBundle(
            spec=spec,
            tools={name: resolved[name] for name in sorted(resolved)},
            skills=tuple(sorted(skills, key=lambda skill: skill.name)),
            denied_tools=tuple(denied),
        )

    def _resolve_skills(
        self,
        spec: DelegationSpec,
        skill_loader: Any | None,
        skill_access_filter: Callable[[Any], bool] | None,
        *, refresh: bool = True,
    ) -> tuple[Any, ...] | CapabilityFailure:
        if not spec.skill_names:
            return ()
        if skill_loader is None:
            return CapabilityFailure(
                code="SKILL_PROVIDER_UNAVAILABLE",
                message="This sub-agent declared Skills, but no live SkillLoader is available.",
                retryable=False,
            )

        try:
            if refresh:
                skill_loader.maybe_reload()
        except Exception as exc:
            return CapabilityFailure(
                code="SKILL_PROVIDER_UNAVAILABLE",
                message=f"The live SkillLoader could not be refreshed: {exc}",
                retryable=True,
            )

        try:
            resolved = skill_dependencies.resolve_required_skills(skill_loader, spec.skill_names)
            for skill in resolved:
                if skill_access_filter is not None and not skill_access_filter(skill):
                    return CapabilityFailure(
                        code="SKILL_NOT_ENABLED_FOR_CONVERSATION",
                        message=f"Required Skill '{skill.name}' is not enabled for this conversation.",
                        retryable=False, details={"skill": skill.name},
                    )
            return resolved
        except skill_dependencies.SkillDependencyError as exc:
            return CapabilityFailure(
                code=exc.code,
                message=exc.message,
                retryable=False,
                details=exc.details,
            )
