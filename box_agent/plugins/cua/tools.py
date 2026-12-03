"""Session-owned fixed native tools when a usable GUI REPL is not selected."""
from __future__ import annotations

import copy
import sys
from typing import TYPE_CHECKING, Any

from mcp.types import CallToolResult, Tool as MCPDefinition

from box_agent.tools.base import Tool, ToolInvocationContext, ToolResult
from box_agent.tools.mcp_loader import MCPTool

from .runtime.coordinator import SerialCoordinator

if TYPE_CHECKING:
    from box_agent.plugins.builtins import SessionResources
    from .ready_tool import CuaService


class _NativeSession:
    def __init__(self, runtime: CuaService) -> None:
        from box_agent._vendor.mac_cua.cua_adapter import cua_adapter as native
        from box_agent.mcp_servers.cua_server import CuaService

        self.runtime = runtime
        self.service = CuaService(
            lambda timeout: native.McpClient(runtime.driver_command(), timeout=timeout),
        )
        self.coordinator = SerialCoordinator(
            self._dispatch, invalidate=self.service.invalidate_after_cancellation,
            close=self.service.close,
        )

    def _check_enabled(self) -> None:
        self.runtime.check_mcp_policy()
        if not self.runtime.config.enabled:
            raise ValueError("Desktop control is disabled by CUA configuration")

    def _dispatch(self, name: str, arguments: dict[str, Any]) -> CallToolResult:
        # Recheck at the worker boundary, including requests queued before a
        # configuration refresh revoked desktop access.
        self._check_enabled()
        return self.service.call_result(name, arguments)

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> CallToolResult:
        self._check_enabled()
        await self.runtime.prepare(require_pinned=False)
        self._check_enabled()
        return await self.coordinator.call(name, arguments)


class NativeCuaTool(Tool):
    """Reuse the existing fixed native schemas and MCP result/image adapter."""

    uses_invocation_context = True
    cancel_on_agent_cancel = True
    name = ""
    description = ""
    parameters = {}

    def __init__(self, definition: MCPDefinition, session: _NativeSession) -> None:
        self.name = f"mcp__computer-use__{definition.name}"
        self.server_name = session.runtime.name
        self.aliases = (definition.name,)
        self.description = definition.description
        self.parameters = copy.deepcopy(definition.inputSchema)
        self._tool = MCPTool(
            name=self.name, remote_name=definition.name, server_name=self.server_name,
            description=self.description, parameters=self.parameters, session=session,
        )

    @property
    def transient_followup_allowed(self) -> bool:
        return self._tool.transient_followup_allowed

    async def execute(self, **kwargs) -> ToolResult:
        return await self.invoke(kwargs)

    async def _invoke_validated(
        self, arguments: dict[str, Any], *, context: ToolInvocationContext | None,
    ) -> ToolResult:
        return await self._tool.invoke(arguments, context=context)


def prepare_native_tools(resources: SessionResources, *, cua_service: CuaService | None) -> None:
    """Keep authorized native actions available without granting local JS execution."""
    from box_agent.mcp_servers.cua_server import TOOLS
    from box_agent.plugins.repl.tools import ReplTool

    if (sys.platform != "darwin" or cua_service is None or not cua_service.config.enabled
            or getattr(cua_service, "uses_driver_tools", False)
            or any(
                isinstance(tool, ReplTool) and tool.capability == "cua" and not tool.reset
                for tool in resources.tools
            ) or cua_service.mcp_disabled):
        return
    session = _NativeSession(cua_service)
    resources.tools.extend(NativeCuaTool(definition, session) for definition in TOOLS)
    resources.cleanup.push_async_callback(session.coordinator.aclose)
