"""Search hints for inactive standard MCP services. Never dispatch from cached data."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from box_agent.user_paths import configured_box_agent_home, state_path

from .mcp_bootstrap import _atomic_write_json
from .mcp_sources import ResolvedMcpServer

_MAX_TOOLS = 32
_MAX_BYTES = 64 * 1024


def _cache_path(server: ResolvedMcpServer) -> Path | None:
    if configured_box_agent_home() is None:
        return None
    # One replaceable record per principal and service, not one per activation.
    key = hashlib.sha256(f"{server.source_path}\0{server.name}".encode()).hexdigest()
    return state_path(f"cache/standard-plugin-tools/{key}.json")


def save_hints(server: ResolvedMcpServer, tools: list[dict[str, str]]) -> None:
    path = _cache_path(server)
    if path is not None:
        _atomic_write_json(path, {"fingerprint": server.fingerprint, "tools": tools[:_MAX_TOOLS]})


def load_hints(server: ResolvedMcpServer) -> list[dict[str, str]]:
    try:
        path = _cache_path(server)
        if path is None:
            return []
        with path.open("rb") as stream:
            raw = stream.read(_MAX_BYTES + 1)
        if len(raw) > _MAX_BYTES:
            return []
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("fingerprint") != server.fingerprint:
            return []
        tools = data.get("tools")
        if not isinstance(tools, list) or len(tools) > _MAX_TOOLS:
            return []
        return [
            {"name": t["name"], "description": t["description"]}
            for t in tools if isinstance(t, dict) and isinstance(t.get("name"), str)
            and 0 < len(t["name"]) <= 128 and isinstance(t.get("description"), str)
            and len(t["description"]) <= 160
        ]
    except (OSError, ValueError, RuntimeError, RecursionError):
        return []
