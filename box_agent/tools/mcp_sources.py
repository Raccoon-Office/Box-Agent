"""Resolve isolated MCP configuration sources into one runtime registry."""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .mcp_bootstrap import (
    HOSTED_SEARCH_SERVER_NAME,
    MANAGED_MCP_SCHEMA_KEY,
    MANAGED_MCP_SCHEMA_VERSION,
    MANAGED_SEARCH_DEFAULT_KEY,
    is_managed_search_default,
)
from .standard_plugin_projection import standard_plugin_resource


McpOwner = Literal["system", "connector", "user", "standard-plugin"]
# These names select first-party runtime behavior even in the absence of a config entry.
_PLUGIN_RESERVED_NAMES = {
    "playwright", "browser-gateway", "box-agent-web-extract", HOSTED_SEARCH_SERVER_NAME, "computer-use",
}
_PACKAGE_KEY = "x-raccoon-standard-package"
_ACTIVATION_KEY = "x-raccoon-standard-plugin"
_UUID4 = r"[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}"
_CONNECTOR_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


@dataclass(frozen=True)
class McpConfigSource:
    owner: McpOwner
    path: Path


@dataclass(frozen=True)
class ResolvedMcpServer:
    name: str
    config: dict
    owner: McpOwner
    config_id: str
    connector_id: str | None
    connector_name: str | None
    source_path: str
    fingerprint: str
    managed_default: bool = False
    standard_package: dict | None = None


@dataclass(frozen=True)
class ResolvedMcpSources:
    sources: tuple[McpConfigSource, ...]
    servers: dict[str, ResolvedMcpServer]
    conflicts: tuple[str, ...]
    explicit_disables: frozenset[str] = frozenset()


def configured_mcp_sources(primary_path: str) -> tuple[McpConfigSource, ...]:
    """Return source paths in protected-owner precedence order.

    Standalone Box-Agent keeps its historical single-file behavior. The Officev3
    host opts into physical source isolation through explicit environment paths.
    """

    user_path = os.environ.get("BOX_AGENT_USER_MCP_CONFIG_PATH", "").strip()
    system_path = os.environ.get("BOX_AGENT_SYSTEM_MCP_CONFIG_PATH", "").strip()
    connector_path = os.environ.get("BOX_AGENT_CONNECTOR_MCP_CONFIG_PATH", "").strip()

    sources: list[McpConfigSource] = []
    if system_path:
        sources.append(McpConfigSource("system", Path(system_path).expanduser()))
    if connector_path:
        sources.append(McpConfigSource("connector", Path(connector_path).expanduser()))
    sources.append(McpConfigSource("user", Path(user_path or primary_path).expanduser()))
    projected = standard_plugin_resource("mcp.json")
    if projected is not None and all(s.path.resolve() != projected for s in sources):
        sources.append(McpConfigSource("standard-plugin", projected))
    return tuple(sources)


def _read_servers(source: McpConfigSource) -> tuple[dict[str, dict], set[str]]:
    try:
        payload = json.loads(source.path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, set()
    if not isinstance(payload, dict):
        raise ValueError(f"MCP config must be an object: {source.path}")
    raw_servers = payload.get("mcpServers", {})
    if not isinstance(raw_servers, dict):
        raise ValueError(f"mcpServers must be an object: {source.path}")
    servers: dict[str, dict] = {}
    managed_defaults: set[str] = set()
    for name, config in raw_servers.items():
        if not isinstance(name, str) or not name.strip() or not isinstance(config, dict):
            raise ValueError(f"Invalid MCP server entry in {source.path}")
        servers[name] = dict(config)
        if (
            os.environ.get("RACCOON_PRIVATE_DEPLOYMENT") == "true"
            and source.owner == "user"
            and name == HOSTED_SEARCH_SERVER_NAME
            and is_managed_search_default(
                config, payload.get(MANAGED_MCP_SCHEMA_KEY) == MANAGED_MCP_SCHEMA_VERSION,
                payload.get(MANAGED_SEARCH_DEFAULT_KEY),
            )
        ):
            # 单文件的 user 表示物理来源，旧的程序默认项仍需保留托管身份。
            managed_defaults.add(name)
    return servers, managed_defaults


def _copy_servers(raw_servers: object, source_label: str) -> dict[str, dict]:
    if not isinstance(raw_servers, dict):
        raise ValueError(f"mcpServers must be an object: {source_label}")
    servers: dict[str, dict] = {}
    for name, config in raw_servers.items():
        if not isinstance(name, str) or not name.strip() or not isinstance(config, dict):
            raise ValueError(f"Invalid MCP server entry in {source_label}")
        servers[name] = dict(config)
    return servers


def _valid_projected_stdio(name: str, config: dict) -> bool:
    """Accept the host's bound stdio literals, not the user/connector config dialect."""
    if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", name)
            or config.keys() - {"type", "command", "args", "env", _ACTIVATION_KEY}
            or config.get("type", "stdio") != "stdio"):
        return False
    command, args, env = config.get("command"), config.get("args", []), config.get("env", {})
    if not isinstance(command, str) or not command.strip() or not isinstance(args, list) or not isinstance(env, dict):
        return False
    keys = {key.upper() for key in env}
    if (len(keys) != len(env) or not all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) for key in env)
            or any(re.search(r"TOKEN|PASSWORD|SECRET|CREDENTIAL|AUTH|API_?KEY|PRIVATE_?KEY", key) for key in keys)):
        return False
    return all(isinstance(value, str) and not re.search(r"[\x00-\x1f\ud800-\udfff]", value)
               for value in (command, *args, *env.values(), config.get(_ACTIVATION_KEY, "")))


def _projected_package(source: McpConfigSource, name: str, config: dict, value: object,
                       cloud_plans: dict[Path, dict]) -> dict | None:
    """A package label is presentation metadata, never a new MCP owner or grant."""
    from box_agent.plugins.standard_package import inspect_standard_plugin, projected_standard_package

    if len(name) > 128 or not _valid_projected_stdio(name, config):
        return None
    activation = config.get(_ACTIVATION_KEY, "")
    try:
        package = projected_standard_package(value)
        if source.owner == "standard-plugin" and re.fullmatch(_UUID4, activation):
            return package  # Already checked the principal's physical file in the resolver.
        if source.owner != "user" or not re.fullmatch("raccoon-plugin-" + _UUID4, activation):
            return None
        # The gateway copies the complete activated package and a separate user MCP
        # file. A label in ordinary user config (or on a different command) is not proof.
        home = Path(os.environ.get("BOX_AGENT_HOME", ""))
        if (not home.is_absolute() or source.path != home / "config/user-mcp.json"
                or os.environ.get("BOX_AGENT_USER_MCP_CONFIG_PATH") != str(source.path)
                or os.environ.get("BOX_AGENT_SYSTEM_MCP_CONFIG_PATH") != str(home / "config/mcp.json")
                or source.path.resolve(strict=True) != source.path):
            return None
        root = home / "skills/cloud" / activation
        if root.resolve(strict=True) != root:
            return None
        if root not in cloud_plans:
            cloud_plans[root] = {}  # Do not repeatedly scan an invalid activation.
            cloud_plans[root] = inspect_standard_plugin(root)
        plan = cloud_plans[root]
        if any(plan.get(key) != val for key, val in package.items()):
            return None
        declared = plan["mcpServers"].get(name)
        if declared is None:
            return None

        def bind(literal: str) -> str:
            head, _, tail = literal.partition("/")
            return str(root / tail) if head == "${PLUGIN_ROOT}" else literal

        expected = dict(declared)
        if "args" in declared:
            expected["args"] = [bind(arg) for arg in declared["args"]]
        if "env" in declared:
            expected["env"] = {key: bind(arg) for key, arg in declared["env"].items()}
        if expected == {key: val for key, val in config.items() if key != _ACTIVATION_KEY}:
            return package
    except (ValueError, OSError, RuntimeError):
        pass  # A malformed optional label must not hide another server.
    return None


def _server_identity(
    source: McpConfigSource,
    name: str,
    config: dict,
) -> tuple[str, str | None, str | None]:
    connector_id = config.get("_connectorId")
    if source.owner == "connector":
        if not isinstance(connector_id, str):
            raise ValueError(f"Connector MCP server {name} is missing _connectorId")
        normalized_connector_id = connector_id.strip().lower()
        if not _CONNECTOR_ID_PATTERN.fullmatch(normalized_connector_id):
            raise ValueError(f"Connector MCP server {name} has an invalid _connectorId")
        connector_name = config.get("_connectorName")
        normalized_connector_name = (
            connector_name.strip()
            if isinstance(connector_name, str) and connector_name.strip()
            else normalized_connector_id
        )
        return (
            f"connector:{normalized_connector_id}",
            normalized_connector_id,
            normalized_connector_name,
        )
    if source.owner in {"system", "standard-plugin"}:
        return f"{source.owner}:{name}", None, None
    return f"custom-mcp:{name}", None, None


def _fingerprint(
    source: McpConfigSource,
    config_id: str,
    config: dict,
    credential_version: int,
) -> str:
    serialized = json.dumps(
        {
            "owner": source.owner,
            "sourcePath": str(source.path),
            "configId": config_id,
            "config": config,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(f"{serialized}\0{credential_version}".encode("utf-8")).hexdigest()


def mcp_credential_key(owner: str, reference: str) -> str | tuple[str, str]:
    # Preserve all existing connector references, including the user-mcp: prefix.
    return (owner, reference) if owner == "user" else reference


def resolve_mcp_sources(
    sources: tuple[McpConfigSource, ...],
    credential_versions: dict[str | tuple[str, str], int] | None = None,
    reserved_names: set[str] | None = None,
    source_server_overrides: dict[McpOwner, dict[str, dict]] | None = None,
) -> ResolvedMcpSources:
    """Resolve sources without allowing lower-trust entries to shadow protected ones."""

    credential_versions = credential_versions or {}
    reserved_names = reserved_names or set()
    resolved: dict[str, ResolvedMcpServer] = {}
    conflicts: list[str] = []
    explicit_disables: set[str] = set()
    cloud_plans: dict[Path, dict] = {}
    protected_names = {n.casefold() for n in (*reserved_names, *_PLUGIN_RESERVED_NAMES)}
    for source in sources:
        managed_defaults: set[str] = set()
        if source.owner == "standard-plugin":
            if source.path != standard_plugin_resource("mcp.json"):
                continue
            try:
                servers, _ = _read_servers(source)
            except (OSError, ValueError, RecursionError):
                conflicts.append("standard-plugin: unreadable projection")
                continue
            protected = {n.casefold() for n in (*resolved, *reserved_names, *_PLUGIN_RESERVED_NAMES)}
        elif source_server_overrides is not None and source.owner in source_server_overrides:
            servers = _copy_servers(
                source_server_overrides[source.owner],
                str(source.path),
            )
        else:
            servers, managed_defaults = _read_servers(source)
        for name, config in servers.items():
            metadata = config.pop(_PACKAGE_KEY, None)
            # Preserve user/system opt-outs even when a protected definition wins the name.
            if source.owner in {"user", "system"} and config.get("disabled") is True:
                explicit_disables.add(name)
            if source.owner == "standard-plugin":
                if not _valid_projected_stdio(name, config):
                    conflicts.append("standard-plugin: invalid stdio definition")
                    continue
                if name.casefold() in protected:
                    conflicts.append(f"standard-plugin:{name} uses a protected server name")
                    continue
                protected.add(name.casefold())
            if source.owner == "user" and name in reserved_names:
                conflicts.append(f"user:{name} uses a protected server name")
                continue
            if name in resolved:
                conflicts.append(
                    f"{source.owner}:{name} conflicts with {resolved[name].owner}:{name}"
                )
                continue
            package = None
            if metadata is not None and (source.owner == "standard-plugin" or (
                    source.owner == "user" and source.owner not in (source_server_overrides or {})
                    and name.casefold() not in protected_names)):
                package = _projected_package(source, name, config, metadata, cloud_plans)
            config_id, connector_id, connector_name = _server_identity(source, name, config)
            credential_ref = config.get("credentialRef")
            if credential_ref is not None and source.owner != "connector":
                raise ValueError(f"MCP server {name}: credentialRef requires a connector-owned source")
            credential_version = (
                credential_versions.get(credential_ref, 0)
                if isinstance(credential_ref, str)
                else 0
            )
            if source.owner == "user":
                credential_version = credential_versions.get(mcp_credential_key("user", f"user-mcp:{name}"), 0)
            resolved[name] = ResolvedMcpServer(
                name=name,
                config=config,
                owner=source.owner,
                config_id=config_id,
                connector_id=connector_id,
                connector_name=connector_name,
                source_path=str(source.path),
                fingerprint=_fingerprint(source, config_id, {**config, _PACKAGE_KEY: package} if package else config,
                                         credential_version),
                standard_package=package,
                managed_default=name in managed_defaults,
            )
    return ResolvedMcpSources(sources, resolved, tuple(conflicts), frozenset(explicit_disables))
