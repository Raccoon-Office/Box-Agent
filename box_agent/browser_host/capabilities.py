"""Native capability discovery restricted to the dedicated test profile."""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

from ..config import Config
from ..skill_paths import bundled_gui_skill_dirs, resolve_builtin_skills_dir
from ..tools import mcp_loader
from ..tools.base import Tool
from ..tools.mcp_apps import mcp_tool_allows
from ..tools.mcp_sources import configured_mcp_sources
from ..tools.setup import register_mcp_tools
from ..tools.skill_catalog_tool import ListSkillsTool
from ..tools.skill_loader import SkillLoader
from ..tools.skill_tool import GetSkillTool
from ..user_paths import configured_box_agent_home, state_path

_log = logging.getLogger(__name__)


@dataclass
class BrowserCapabilities:
    """One workspace owns discovery and connections. Each turn borrows fresh tools."""

    skill_loader: SkillLoader | None = None
    mcp_tools: list[Tool] = field(default_factory=list)
    owns_mcp: bool = False

    @property
    def base_tools(self) -> list[Tool]:
        if self.skill_loader is None:
            return []
        return [GetSkillTool(self.skill_loader), ListSkillsTool(self.skill_loader)]

    def bind(self, tools: dict[str, Tool]) -> None:
        register_mcp_tools(tools, [
            tool for tool in self.mcp_tools
            if tool.name not in tools and tool.name != "sub_agent" and mcp_tool_allows(tool, "model")
        ])

    async def close(self) -> None:
        if self.owns_mcp:
            await mcp_loader.cleanup_mcp_connections()
            self.owns_mcp = False
            self.mcp_tools.clear()


def _skills(config: Config) -> SkillLoader:
    builtin = resolve_builtin_skills_dir(config)
    sources = [
        (state_path("skills"), "user"),
        (state_path("connectors/skills"), "connector"),
        *((path, "builtin") for path in bundled_gui_skill_dirs(builtin)),
        (builtin, "builtin"),
    ]
    loader = SkillLoader(sources=sources, skill_settings_path=state_path("config/skill-settings.json"))
    loader.discover_skills()
    return loader


def _mcp_path(home: Path, config: Config) -> Path | None:
    # Never feed a missing path into the standalone loader: its normal fallback
    # includes mcp-example.json and inherited desktop sources.
    path = state_path("config/mcp.json", home / "config" / config.tools.mcp_config_path)
    if not path.is_file():
        return None
    # Projection discovery can itself read files, so check the root before invoking it.
    projection = os.environ.get("BOX_AGENT_STANDARD_PLUGIN_ROOT")
    if projection and not Path(projection).expanduser().resolve().is_relative_to(home):
        raise ValueError("Plugin projections must belong to the test profile")
    if any(not source.path.resolve().is_relative_to(home)
           for source in configured_mcp_sources(str(path))):
        raise ValueError("MCP sources must belong to the test profile")
    return path


async def prepare_capabilities(root: Path, config: Config) -> BrowserCapabilities:
    """Load the configured Skill catalog and explicit MCP sources off the HTTP loop."""
    capabilities = BrowserCapabilities()
    home = configured_box_agent_home()
    if home is None:
        return capabilities
    if config.tools.enable_skills:
        try:
            capabilities.skill_loader = await asyncio.to_thread(_skills, config)
        except (OSError, ValueError, RuntimeError):
            _log.warning("Could not load browser Skill sources")
    if config.tools.enable_mcp:
        try:
            path = await asyncio.to_thread(_mcp_path, home, config)
            if path:
                limits = config.tools.mcp
                mcp_loader.set_mcp_timeout_config(
                    connect_timeout=limits.connect_timeout, execute_timeout=limits.execute_timeout,
                    sse_read_timeout=limits.sse_read_timeout,
                )
                capabilities.owns_mcp = True
                capabilities.mcp_tools = await mcp_loader.load_mcp_tools_async(
                    str(path), auth_file=str(state_path("config/auth.json")),
                )
        except asyncio.CancelledError:
            await capabilities.close()
            raise
        except (OSError, ValueError, RuntimeError):
            _log.warning("Could not load browser MCP sources")
    return capabilities
