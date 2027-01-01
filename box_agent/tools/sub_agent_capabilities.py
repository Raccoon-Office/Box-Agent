"""Filter live parent tools using the existing child isolation boundaries."""

from __future__ import annotations

from contextvars import ContextVar

from .base import Tool, ToolInvocationContext

MAX_DELEGATION_DEPTH = 1
DELEGATION_TOOLS = frozenset({"sub_agent", "plugin_delegate", "delegate_to_code_agent"})
active_delegation: ContextVar[tuple[int, ToolInvocationContext | None]] = ContextVar(
    "active_delegation", default=(0, None),
)


def delegation_depth(session_log) -> int:
    """Honor both the running child and persisted lineage, including older child logs."""
    header = getattr(session_log, "header", None) or {}
    depth = header.get("delegationDepth", 0)
    if type(depth) is not int or depth < 0:
        return MAX_DELEGATION_DEPTH
    if header.get("origin") == "subagent" or header.get("parentSession"):
        depth = max(1, depth)
    return max(active_delegation.get()[0], depth)


_WEB_TOOLS = {"web_extract", "web_search"}
DEFAULT_READ_TOOL_NAMES = _WEB_TOOLS | {
    "glob", "grep", "query_jsonl", "read_email", "read_file", "search_files", "get_skill", "list_skills",
}
PATH_SCOPED_WRITE_TOOLS = {"append_file", "apply_patch", "edit_file", "write_file", "extract_email_attachment"}
DELEGABLE_TOOLS = DEFAULT_READ_TOOL_NAMES | PATH_SCOPED_WRITE_TOOLS | {
    "bash", "execute_code", "sandbox_status", "inspect_images", "generate_image",
    "job_list", "job_output", "job_kill",
}
_GUI_SERVERS = {"browser-gateway", "computer-use", "cua-repl"}


def can_delegate_tool(name: str, tool: Tool) -> bool:
    """Keep shared desktop state, external mutations and parent controls out of children."""
    from ..desktop_memory.tools import DesktopMemoryTool
    from .mcp_loader import MCPTool
    from .memory_tool import MemsenseMemoryMutationTool, is_memory_tool

    if getattr(tool, "server_name", "") in _GUI_SERVERS:
        return False
    if isinstance(tool, MCPTool):
        if tool.server_name == "playwright":
            return (
                name.startswith("managed_browser_") and name != "managed_browser_file_upload"
                and tool.supports_isolated_browser_context
            )
        return name in _WEB_TOOLS
    if isinstance(tool, DesktopMemoryTool):
        return tool.operation in {"search", "managed_read", "experience_search"}
    if is_memory_tool(tool):
        return not isinstance(tool, MemsenseMemoryMutationTool)
    return name in DELEGABLE_TOOLS
