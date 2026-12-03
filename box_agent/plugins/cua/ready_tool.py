"""CUA readiness seam registered alongside the existing MCP runtime owner."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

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
        self.manager = CuaRuntimeManager(self.config, probe=self._ready, start=self.adapter.start)

    async def _ready(self, endpoint):
        if await self.adapter.probe(endpoint):
            from .driver import command
            from .pinned_release import require_build
            code, output = await command(self.adapter.driver, "call", "health_report",
                                         '{"include":["binary_version"]}', "--socket", endpoint)
            if code:
                raise RuntimeError("Cannot verify host Driver identity; restart with the pinned release")
            require_build(json.loads(output).get("build", {}), Path(self.adapter.driver))
        return await self.adapter.ready(endpoint)

    @property
    def name(self):
        return self.settings.server_name

    def driver_command(self) -> list[str]:
        return DriverConnection(self.config.driver_path or "cua-driver", self.adapter.endpoint,
                                self.config.mode == "external").command()

    def check_mcp_policy(self):
        if self.mcp_disabled:
            raise CuaDisabledByMcp("Desktop control is disabled by MCP configuration")

    async def prepare(self, *, require_pinned: bool = True):
        self.check_mcp_policy()
        if require_pinned and self.config.enabled:
            from .pinned_release import verify_source
            if not self.config.driver_path:
                raise RuntimeError("Matching CUA Driver is not installed; run box-agent install-cua "
                                   "or configure the desktop host's matching Driver")
            await asyncio.to_thread(verify_source, Path(self.config.driver_path))
        self.check_mcp_policy()
        if require_pinned:
            result = await self.manager.ensure_ready()
        else:
            # Fixed native APIs also support older host Drivers. REPL callers
            # retain source and daemon identity checks through the default path.
            result = await self.manager.ensure_ready(probe=self.adapter.ready)
        if result.state != "ready":
            raise RuntimeError(result.detail or f"CUA runtime is {result.state}")

    async def close(self):
        await self.manager.close()
        await self.adapter.close_pending()
        self.adapter.cleanup()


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
