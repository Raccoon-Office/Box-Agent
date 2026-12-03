"""Resolve the exact Driver MCP connection from trusted host configuration."""
from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import PureWindowsPath
from typing import Mapping

from box_agent.plugins.cua.config import CuaRuntimeConfig


HOST_RUNTIME_ENV = "BOX_AGENT_CUA_RUNTIME_CONFIG"
DRIVER_ENV = "BOX_AGENT_CUA_DRIVER"
DEFAULT_DRIVER = "/Applications/CuaDriver.app/Contents/MacOS/cua-driver"


def is_legacy_cua_mcp(config: dict) -> bool:
    """Recognize legacy Agent registrations by command, never their server name."""
    command, args = config.get("command"), config.get("args", [])
    if not isinstance(command, str) or not isinstance(args, list):
        return False
    program = PureWindowsPath(command).name.lower()
    if program in {"cua-driver", "cua-driver.exe"}:
        return args[:1] == ["mcp"]
    if program in {"box-agent-cua-mcp", "box-agent-cua-mcp.exe"}:
        return args == []
    if program in {"box-agent", "box-agent.exe", "box-agent-acp", "box-agent-acp.exe"}:
        return args == ["--cua-mcp"]
    return program.startswith(("python", "pypy")) and args == ["-m", "box_agent.mcp_servers.cua_server"]


@dataclass(frozen=True)
class DriverConnection:
    driver_path: str
    endpoint: str | None = None
    embedded: bool = False

    def command(self) -> list[str]:
        command = [self.driver_path, "mcp"]
        if self.endpoint:
            command.extend(["--socket", self.endpoint])
        if self.embedded:
            if not self.endpoint:
                raise ValueError("External CUA connection requires a resolved host endpoint")
            command.append("--embedded")
        return command

    @classmethod
    def from_environment(cls, environment: Mapping[str, str]) -> DriverConnection:
        host = environment.get(HOST_RUNTIME_ENV, "").strip()
        if not host:
            # Compatibility for the existing standalone wrapper launcher.
            return cls(environment.get(DRIVER_ENV) or DEFAULT_DRIVER)
        runtime = CuaRuntimeConfig.model_validate(json.loads(host))
        if not runtime.enabled:
            raise ValueError("CUA runtime is disabled by the host")
        if not runtime.driver_path or not runtime.endpoint:
            raise ValueError("App CUA wrapper requires the host's resolved driver_path and endpoint; "
                             "refusing to connect to a different default Driver instance")
        return cls(runtime.driver_path, runtime.endpoint, runtime.mode == "external")
