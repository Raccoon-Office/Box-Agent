"""Select model entrypoints without changing internal Browser resolution."""
from __future__ import annotations

from collections.abc import Callable, Iterable

from box_agent.tools.base import Tool
from box_agent.tools.browser_tool_names import is_browser_tool_name


def _is_browser_backend(tool: Tool) -> bool:
    server = getattr(tool, "server_name", "") or getattr(tool, "_server_name", "")
    return server in {"playwright", "browser-gateway"} or is_browser_tool_name(tool.name)


def model_tool_filter(
    tools: Iterable[Tool], *, require_browser_repl: bool = False, cua_server: str | None = None,
) -> Callable[[Tool], bool]:
    from .tools import ReplTool
    from box_agent.plugins.cua.tools import NativeCuaTool
    from box_agent.tools.mcp_loader import get_retired_cua_server_names

    tools = tuple(tools)
    browser_repl_available = any(
        isinstance(tool, ReplTool) and tool.capability == "browser" and not tool.reset
        for tool in tools
    )
    # REPL adoption is additive. Existing tools retain capabilities that the
    # facade does not expose and supply explicitly delegated managed browsers.
    hide_browser = require_browser_repl and not browser_repl_available
    native_repl_available = any(
        isinstance(tool, ReplTool) and tool.capability == "cua" and not tool.reset
        for tool in tools
    )
    servers = {cua_server} if cua_server else set()

    def allowed(tool: Tool) -> bool:
        if isinstance(tool, NativeCuaTool):
            return not native_repl_available
        server = getattr(tool, "server_name", "") or getattr(tool, "_server_name", "")
        return not (
            server in servers or server in get_retired_cua_server_names()
            or (tool.name == "ensure_cua_ready" and native_repl_available)
            or (hide_browser and _is_browser_backend(tool))
        )

    return allowed
