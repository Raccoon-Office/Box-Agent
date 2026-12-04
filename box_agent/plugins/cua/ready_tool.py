"""CUA readiness seam registered alongside the existing MCP runtime owner."""
from __future__ import annotations

import json
import os

from box_agent.tools.base import Tool, ToolResult
from box_agent.tools.runtime_components import runtime_component_required
from .config import CuaConfig, CuaRuntimeConfig
from .driver import DriverAdapter, installed_driver
from .lifecycle import CuaRuntimeManager
from .runtime.connection import DriverConnection, HOST_RUNTIME_ENV


class CuaDisabledByMcp(ValueError):
    """The user or administrator disabled the legacy desktop control service."""


class CuaService:
    def __init__(self, settings: CuaConfig):
        self.settings = settings
        self.mcp_disabled = False
        runtime = settings.runtime
        assert runtime is not None
        from .pinned_release import installed_pinned_driver
        driver = runtime.driver_path or installed_pinned_driver() or installed_driver()
        self.adapter = DriverAdapter(driver or "cua-driver", runtime.endpoint)
        self.config = runtime.model_copy(update={"driver_path": driver})
        self.manager = CuaRuntimeManager(self.config, probe=self.adapter.ready, start=self.adapter.start)

    @property
    def name(self):
        return self.settings.server_name

    @property
    def uses_driver_tools(self) -> bool:
        return self.settings.tool_interface == "driver"

    @property
    def driver_server_config(self):
        command = self.driver_command()
        return {"command": command[0], "args": command[1:],
                "disabled": not self.config.enabled or self.mcp_disabled}

    def driver_command(self) -> list[str]:
        return DriverConnection(self.config.driver_path or "cua-driver", self.adapter.endpoint,
                                self.config.mode == "external").command()

    def check_mcp_policy(self):
        if self.mcp_disabled:
            raise CuaDisabledByMcp("Desktop control is disabled by MCP configuration")

    async def prepare(self, *, require_pinned: bool = True):
        # Keep the legacy keyword; every interface now uses ordinary readiness.
        self.check_mcp_policy()
        result = await self.manager.ensure_ready(probe=self.adapter.ready)
        if result.state != "ready":
            raise RuntimeError(result.detail or f"CUA runtime is {result.state}")

    async def close(self):
        await self.manager.close()
        await self.adapter.close_pending()
        self.adapter.cleanup()


class EnsureCuaReadyTool(Tool):
    """Keep the documented readiness name for clients without a native REPL."""

    name = "ensure_cua_ready"
    description = (
        "Prepare native desktop computer-use, then discover its actions with tool_search. "
        "Only for native apps, OS dialogs and desktop screenshots; not browser readiness. "
        "Never downloads drivers, grants OS permissions or enables local JavaScript."
    )
    parameters = {"type": "object", "properties": {}, "additionalProperties": False}

    def __init__(self, service):
        self.service = service

    async def execute(self, **kwargs):
        if kwargs:
            return ToolResult(success=False, error="ensure_cua_ready accepts no arguments")
        try:
            self.service.check_mcp_policy()
            if self.service.uses_driver_tools:
                from box_agent.tools.mcp_loader import reconnect_mcp_server
                from box_agent.tools.mcp_tool_catalog import get_mcp_tool_catalog

                if not await get_mcp_tool_catalog().wait_until_ready(timeout=30):
                    return ToolResult(success=False, error="MCP discovery is still loading; retry after readiness")
                result = await reconnect_mcp_server(self.service.name)
            else:
                await self.service.prepare(require_pinned=False)
                result = {"success": True}
        except (OSError, RuntimeError, ValueError) as error:
            result = {"success": False, "error": str(error)}
        if (not result.get("success") and not self.service.mcp_disabled
                and os.environ.get(HOST_RUNTIME_ENV, "").strip()):
            return runtime_component_required(
                "computer-use", code="COMPUTER_USE_UNAVAILABLE",
                message=result.get("error") or "Desktop control is not ready",
                guidance=("Ask the user to prepare Desktop control in the host plugin settings, "
                          "complete OS permissions and check readiness before retrying. "
                          "Do not install drivers, change settings, grant permissions, or start a daemon with other tools."),
            )
        instructions = ""
        if result.get("success"):
            instructions = (
                "CUA ready. Discover Driver actions and use only window_id, snapshot_id and element_token "
                "values from current observations.\n" if self.service.uses_driver_tools else
                "CUA ready. Use get_app to bind the application and get_state to observe it. "
                "Observe again after each action.\n"
            )
        return ToolResult(success=result.get("success", False),
                          content=instructions + json.dumps(result), error=result.get("error"))


def create_cua_service(config):
    raw = config.plugins.get("cua")
    host = os.environ.get(HOST_RUNTIME_ENV, "").strip()
    if host:
        runtime = json.loads(host)
        user_runtime = (raw or {}).get("runtime") or {}
        user_enabled = CuaRuntimeConfig(enabled=user_runtime.get("enabled", True)).enabled
        if not user_enabled:
            runtime["enabled"] = False
        settings = CuaConfig.model_validate({**(raw or {}), "runtime": runtime})
    elif raw is not None:
        settings = CuaConfig.model_validate(raw)
        if settings.runtime is None:
            settings.runtime = CuaRuntimeConfig(enabled=True)
    else:
        settings = CuaConfig(runtime=CuaRuntimeConfig(enabled=True))
    config.plugins["cua"] = settings.model_dump()
    return CuaService(settings)
