"""Deterministic local schema exposure over caller-owned capabilities and state."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import Any

from ..events import ArtifactEvent, SubAgentEvent, ToolCallResult
from .base import Tool, build_tool_name_index


PLANNING_TOOL_NAMES = frozenset({"todo_read", "todo_write", "goal_read", "goal_write"})
_COMMON_DISCOVERABLE_LOCAL_NAMES = frozenset({
    "append_file", "query_jsonl", "sandbox_status",
    # device_list stays direct and points to these operations by exact name.
    "session_list", "session_read", "session_start", "session_send",
    "session_get_turn", "session_wait", "session_cancel", "device_artifact_upload",
    "mcp_config", "report_execution_result", "mcp_app_followup",
    "cua_repl_js", "cua_repl_reset", "browser_repl_js", "browser_repl_reset",
    "mcp__computer-use__list_apps", "mcp__computer-use__get_app", "mcp__computer-use__list_windows",
    "mcp__computer-use__get_state", "mcp__computer-use__click", "mcp__computer-use__drag",
    "mcp__computer-use__scroll", "mcp__computer-use__set_value", "mcp__computer-use__type_text",
    "mcp__computer-use__paste", "mcp__computer-use__press_key",
    "goal_read", "goal_write",
    "memory_read", "memory_search", "memory_write", "memory_edit",
    "memory_list_corrections", "memory_write_correction", "memory_supersede_correction", "memory_delete_correction",
    "obsidian_create_note", "obsidian_update_note", "obsidian_daily_note",
    "search_skillhub", "install_skillhub_skill",
    # Delivered once a table completion gate detects an explicit CSV/TSV input;
    # the same detection enforces validation, so exposure and gate cannot diverge.
    "validate_table",
    "verify_excel",
})

# V1 discovers Todo until a list exists. V2 offers registered Todo tools from the first request.
DISCOVERABLE_LOCAL_NAMES = _COMMON_DISCOVERABLE_LOCAL_NAMES | {"todo_read", "todo_write"}

# Hints only apply to tools registered for the current session.
V2_CAPABILITY_HINTS = {
    "generate_image": "内置生图、改图",
    "sub_agent": "委派独立子任务",
    "local_environment": "检查本地环境、环境检查、环境准备",
    "install_python_packages": "安装 Python 依赖、补装缺失的包、pip install",
    "memory_managed_read": "按引用读取记忆",
    "memory_experience_search": "检索历史经验",
}

# V2 routes these tools through call_tool. V1 sessions retain their direct names.
V2_DISCOVERABLE_LOCAL_NAMES = _COMMON_DISCOVERABLE_LOCAL_NAMES | frozenset(V2_CAPABILITY_HINTS) | {
    "create_scheduled_task", "read_video",
    "read_email", "extract_email_attachment",
    "search_connectors", "suggest_connectors",
}

_SPREADSHEET_TOOLS = frozenset({"query_jsonl", "report_execution_result", "verify_excel"})

# These audited method hints change schema visibility only. They never register
# tools, enable configurations, or grant permission to resources or side effects.
SKILL_TOOL_HINTS: Mapping[str, frozenset[str]] = {
    "browser-use": frozenset({"mcp_config", "browser_repl_js", "browser_repl_reset"}),
    "computer-use": frozenset({"cua_repl_js", "cua_repl_reset"}),
    "mcp-config": frozenset({"mcp_config"}),
    "memory-guide": frozenset({"memory_read", "memory_search", "memory_write", "memory_edit", "memory_list_corrections", "memory_write_correction", "memory_supersede_correction", "memory_delete_correction"}),
    "ppt-fast": frozenset({"append_file", "query_jsonl", "report_execution_result"}),
    "docx": frozenset({"append_file", "report_execution_result"}),
    "pdf": frozenset({"append_file", "report_execution_result"}),
    "data-analysis-workflow": _SPREADSHEET_TOOLS,
    "xlsx": _SPREADSHEET_TOOLS,
    "hyperframes-video": frozenset({"append_file"}),
    "hyperframes-video-director": frozenset({"append_file"}),
    "obsidian": frozenset({"obsidian_create_note", "obsidian_update_note", "obsidian_daily_note"}),
}


# Tools that can change the workspace. After one runs (even if it fails), the turn may owe the
# host an execution receipt (ArtifactEvent alone misses in-place shell edits).
WORKSPACE_MUTATING_TOOLS = frozenset({"write_file", "edit_file", "apply_patch", "append_file", "bash", "execute_code"})


def triggered_local_tools(targets: Iterable[Tool], available: Mapping[str, Tool]) -> tuple[str, ...]:
    """Situational tools a completed step makes necessary for the next request.

    ``targets`` are the tools that actually ran, whether or not they succeeded:
    a failing command can still have changed files, and an App tool can return
    an error together with a card the model must then follow up on.

    Delivered through the normal required-tool path, so the model can call them
    without a tool_search round and the request prefix stays stable.
    """
    names: list[str] = []
    for tool in targets:
        if getattr(tool, "mcp_ui_resource_uri", None):
            # The call may have produced an App card; its workflow closes with
            # stop and the execution receipt in one response.
            names.extend(("mcp_app_followup", "report_execution_result"))
        if getattr(tool, "name", None) in WORKSPACE_MUTATING_TOOLS:
            names.append("report_execution_result")
    return tuple(name for name in dict.fromkeys(names) if name in available)


def event_reports_file_change(event: Any) -> bool:
    """Whether a tool-step event shows the turn may now owe an execution receipt.

    A child agent's work reaches the parent only as nested events, and its
    summary need not name the files it changed. Read-only delegation does not count.
    """
    if isinstance(event, SubAgentEvent):
        event = event.event
        if isinstance(event, ToolCallResult):
            return event.tool_name in WORKSPACE_MUTATING_TOOLS
    return isinstance(event, ArtifactEvent)


def v2_capability_hints(tools: Mapping[str, Tool]) -> dict[str, str]:
    from ..desktop_memory.tools import DesktopMemoryTool

    hints = {
        name: label for name, label in V2_CAPABILITY_HINTS.items()
        if name in tools and not getattr(tools[name], "_model_exposure_direct", False)
    }
    if isinstance(tools.get("memory_search"), DesktopMemoryTool):
        hints["memory_search"] = "长期记忆检索（项目代号、历史约定、用户偏好等信息不足时先用 general 模式）"
    # Other backends register the same memory_read name with a different path contract.
    if isinstance(tools.get("memory_read"), DesktopMemoryTool):
        hints["memory_read"] = "日期摘要、每日摘要、按日期读取摘要（先读 date-memory/YYYY-MM-DD.md，UTC）"
    return hints


class LocalToolExposurePolicy:
    """Read existing owners and stably append needed local tool definitions."""

    def __init__(
        self,
        tools_provider: Callable[[], Mapping[str, Tool]],
        *,
        goal_provider: Callable[[], Any],
        active_skills_provider: Callable[[], Iterable[str]],
    ) -> None:
        self._tools_provider = tools_provider
        self._goal_provider = goal_provider
        self._active_skills_provider = active_skills_provider
        self._required_names: set[str] = set()

    def require_tools(self, names: Iterable[str]) -> None:
        """Make host/method-required tools direct within the current allowed map."""
        index = build_tool_name_index(self._tools_provider().values())
        self._required_names.update(index[name].name for name in names if name in index)

    def candidate_tools(self) -> tuple[Tool, ...]:
        return tuple(
            tool for tool in self._tools_provider().values()
            if tool.name in DISCOVERABLE_LOCAL_NAMES
            and getattr(tool, "mcp_tool_id", None) is None
        )

    def deferred_names(self) -> frozenset[str]:
        tools = self._tools_provider()
        direct = {
            name for name, tool in tools.items()
            if getattr(tool, "_model_exposure_direct", False)
        }
        # JSONL is part of the file/data surface whenever ordinary file access
        # was already enabled by setup; a standalone diagnostic remains findable.
        if "read_file" in tools:
            direct.add("query_jsonl")
        for name in ("todo_read", "todo_write"):
            store = getattr(tools.get(name), "_store", None)
            if store is not None and store.list():
                direct.update(("todo_read", "todo_write"))
                break
        if self._goal_provider() is not None:
            direct.update(("goal_read", "goal_write"))
        for skill_name in self._active_skills_provider():
            direct.update(SKILL_TOOL_HINTS.get(skill_name, ()))
        self._required_names.update(direct & tools.keys())
        return frozenset(
            tool.name for tool in self.candidate_tools()
            if tool.name not in self._required_names
        )
