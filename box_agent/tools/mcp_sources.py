"""Resolve isolated MCP configuration sources into one runtime registry."""

from __future__ import annotations

import hashlib
import json
import os
import re
from contextlib import AbstractAsyncContextManager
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
from .standard_plugin_projection import (
    PluginFileReader, enabled_installations, plugin_launch_snapshot,
    standard_plugin_resource, standard_plugins_enabled,
)


McpOwner = Literal["system", "connector", "user", "standard-plugin"]
# These names select first-party runtime behavior even in the absence of a config entry.
_PLUGIN_RESERVED_NAMES = {
    "playwright", "browser-gateway", "box-agent-web-extract", HOSTED_SEARCH_SERVER_NAME, "computer-use",
}
_CLOUD_KEY = "x-raccoon-standard-cloud"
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
    standard_cloud: dict | None = None

    @property
    def installed_plugin(self) -> bool:
        return self.owner == "standard-plugin" and Path(self.source_path).name == "installed.json"

    @property
    def binds_standard_apps(self) -> bool:
        # Older hosts published just the activation. This restricts reuse of saved
        # calls; it does not confer package identity, slots or read-only access.
        return self.owner == "standard-plugin" or (
            self.owner == "user" and (self.standard_package is not None or bool(
                re.fullmatch("raccoon-plugin-" + _UUID4, str(self.config.get(_ACTIVATION_KEY, "")))
            ))
        )


@dataclass(frozen=True)
class ResolvedMcpSources:
    sources: tuple[McpConfigSource, ...]
    servers: dict[str, ResolvedMcpServer]
    conflicts: tuple[str, ...]
    explicit_disables: frozenset[str] = frozenset()
    # A rejected declaration is absent from discovery, but is not a withdrawal.
    invalid_cloud_projections: frozenset[str] = frozenset()
    unavailable_installations: frozenset[str] = frozenset()

    def installation_unavailable(self, server: ResolvedMcpServer | None) -> bool:
        # Server names need not match their package. Use the last verified binding.
        return (server is not None and server.owner == "standard-plugin" and server.standard_package is not None
                and server.standard_package["id"] in self.unavailable_installations)


plugin_mcp_io = PluginFileReader(limit=4, timeout=1.0)
_installed_launch_workers = PluginFileReader(limit=4, timeout=1.0)
_legacy_cloud_io = PluginFileReader(limit=2, timeout=0.5)


def configured_mcp_sources(
    primary_path: str, *, strict_projection: bool = False, include_projection: bool = True,
) -> tuple[McpConfigSource, ...]:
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
    if not include_projection or not standard_plugins_enabled():
        return tuple(sources)
    if not (root := os.environ.get("BOX_AGENT_STANDARD_PLUGIN_ROOT")):
        return tuple(sources)

    def locate() -> Path | None:
        projected = standard_plugin_resource("mcp.json")
        if projected is None and strict_projection:
            # Missing roots are empty. Permission errors and invalid locations
            # must never be mistaken for explicit withdrawals.
            try:
                Path(root).lstat()
            except FileNotFoundError:
                return None
            raise ValueError("standard-plugin: unreadable projection")
        return projected

    try:
        projected = plugin_mcp_io.read(locate)
    except OSError:
        if strict_projection:
            raise ValueError("standard-plugin: unreadable projection") from None
        return tuple(sources)
    if projected is not None and all(s.path.resolve() != projected for s in sources):
        sources.append(McpConfigSource("standard-plugin", projected))
    return tuple(sources)


def _is_cloud_user_source(source: McpConfigSource, sources: tuple[McpConfigSource, ...]) -> bool:
    if source.owner != "user":
        return False
    system = next((s.path for s in sources if s.owner == "system"), None)
    if system is None:
        return False
    from .standard_plugin_cloud import cloud_layout

    try:
        cloud_layout(source.path, system)
    except ValueError:
        return False
    return True


def _read_servers(
    source: McpConfigSource, *, cloud_user: bool = False, projection_names: frozenset[str] | None = None,
) -> tuple[dict[str, dict], set[str]]:
    try:
        payload = json.loads(source.path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, set()
    if not isinstance(payload, dict):
        raise ValueError(f"MCP config must be an object: {source.path}")
    if (source.owner == "standard-plugin" or cloud_user) and payload and "mcpServers" not in payload:
        raise ValueError("Missing standard plugin server map")
    raw_servers = payload.get("mcpServers", {})
    if not isinstance(raw_servers, dict):
        raise ValueError(f"mcpServers must be an object: {source.path}")
    servers: dict[str, dict] = {}
    managed_defaults: set[str] = set()
    # Always validate the envelope. Within a local projection, keep case variants
    # together so a scoped refresh cannot bypass the normal name collision check.
    selected = None if projection_names is None else {name.casefold() for name in projection_names}
    for name, config in raw_servers.items():
        if selected is not None and name.casefold() not in selected:
            continue
        if not isinstance(name, str) or not name.strip() or not isinstance(config, dict):
            if source.owner == "standard-plugin":
                # Let per-server stdio validation reject just this declaration.
                servers[name] = {}
                continue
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
            or config.keys() - {"type", "command", "args", "env", "cwd", _ACTIVATION_KEY}
            or config.get("type", "stdio") != "stdio"):
        return False
    command, args, env = config.get("command"), config.get("args", []), config.get("env", {})
    if not isinstance(command, str) or not command.strip() or not isinstance(args, list) or not isinstance(env, dict):
        return False
    keys = {key.upper() for key in env}
    if (len(keys) != len(env) or not all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) for key in env)
            or any(re.search(r"TOKEN|PASSWORD|SECRET|CREDENTIAL|AUTH|API_?KEY|PRIVATE_?KEY", key) for key in keys)):
        return False
    if not all(isinstance(value, str) and not re.search(r"[\x00-\x1f\ud800-\udfff]", value)
               for value in (command, *args, *env.values(), config.get(_ACTIVATION_KEY, ""), config.get("cwd", ""))):
        return False
    if "cwd" not in config:
        return True  # Pre-working-directory host projection.
    cwd = Path(config["cwd"])
    root, data = Path(env.get("PLUGIN_ROOT", "")), Path(env.get("PLUGIN_DATA", ""))
    return (root.is_absolute() and root.name == "root" and data == root.with_name("data")
            and ".." not in cwd.parts and (cwd.is_relative_to(root) or cwd.is_relative_to(data)))


def projected_stdio_cwd(definition: ResolvedMcpServer) -> str:
    """Recheck the host-bound directory at launch, including after a reconnect."""
    cwd = Path(definition.config["cwd"])
    if (definition.owner != "standard-plugin" or not _valid_projected_stdio(definition.name, definition.config)
            or cwd.resolve(strict=True) != cwd or not cwd.is_dir()):
        raise ValueError("Invalid standard plugin working directory")
    return str(cwd)


def _cloud_projection(name: str, config: dict, metadata: object) -> tuple[dict, dict]:
    """Parse only the inert wire. No executable or package grant until connection setup."""
    from box_agent.plugins.standard_package import projected_standard_package

    activation = config.get(_ACTIVATION_KEY)
    marker = config.get(_CLOUD_KEY)
    if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}", name)
            or config.keys() != {"type", "command", _ACTIVATION_KEY, _CLOUD_KEY}
            or config["type"] != "stdio" or config["command"] != "/dev/null"
            or not isinstance(activation, str) or not re.fullmatch("raccoon-plugin-" + _UUID4, activation)
            or not isinstance(marker, dict) or marker.keys() != {"version", "installationId", "digest"}
            or type(marker["version"]) is not int or marker["version"] != 1
            or not isinstance(marker["installationId"], str) or not re.fullmatch(_UUID4, marker["installationId"])
            or not isinstance(marker["digest"], str) or not re.fullmatch("[0-9a-f]{64}", marker["digest"])):
        raise ValueError("Invalid cloud plugin declaration")
    return projected_standard_package(metadata), {**marker, "activation": activation.removeprefix("raccoon-plugin-")}


def _unsupported_cloud_paths(config: dict) -> bool:
    """Legacy cloud projections cannot supply executable files or a data root."""
    activation = config.get(_ACTIVATION_KEY)
    if not isinstance(activation, str) or not re.fullmatch("raccoon-plugin-" + _UUID4, activation):
        return False
    # Lab publishes bare interpreter names and fully bound argv/env only. Do not
    # let a rejected package path fall through to the ordinary user MCP launcher.
    command = config.get("command")
    if "cwd" in config or not isinstance(command, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", command):
        return True
    args, env = config.get("args"), config.get("env")
    return any(isinstance(v, str) and ("${PLUGIN_ROOT}" in v or "${PLUGIN_DATA}" in v)
               for values in (args if isinstance(args, list) else (), env.values() if isinstance(env, dict) else ())
               for v in values)


def _projected_package(source: McpConfigSource, name: str, config: dict, value: object,
                       cloud_plans: dict[Path, dict]) -> dict | None:
    """A package label is presentation metadata, never a new MCP owner or grant."""
    from box_agent.plugins.standard_package import (
        inspect_standard_plugin, needs_cloud_version_retry, projected_standard_package,
    )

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
                or os.environ.get("BOX_AGENT_SYSTEM_MCP_CONFIG_PATH") != str(home / "config/mcp.json")):
            return None
        root = home / "skills/cloud" / activation
        plans = cloud_plans.setdefault(root, {})

        def inspect(cloud_activation: str | None = None) -> dict:
            def read_plan() -> dict:
                try:
                    if source.path.resolve(strict=True) != source.path or root.resolve(strict=True) != root:
                        return {}
                    return inspect_standard_plugin(root, cloud_activation=cloud_activation)
                except (ValueError, OSError, RuntimeError):
                    return {}  # Invalid presentation metadata does not disable a valid transport.

            if cloud_activation not in plans:
                # Only the caller can publish the result. A timeout is not a
                # new unlabelled binding, even for siblings of the same package.
                plans[cloud_activation] = None
                plans[cloud_activation] = _legacy_cloud_io.read(read_plan)
            if plans[cloud_activation] is None:
                raise OSError("standard-plugin: cloud inspection unavailable")
            return plans[cloud_activation]

        plan = inspect()
        # Preserve exact matches; only a derived version can change on upload.
        if needs_cloud_version_retry(plan.get("version", ""), package["version"]):
            plan = inspect(activation.removeprefix("raccoon-plugin-"))
        if any(plan.get(key, [] if key == "slots" else None) != val for key, val in package.items()):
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
    except (ValueError, RuntimeError):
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
            "config": {key: value for key, value in config.items() if key != "_connectorName"},
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(f"{serialized}\0{credential_version}".encode("utf-8")).hexdigest()


def mcp_credential_key(owner: str, reference: str) -> str | tuple[str, str]:
    # Preserve all existing connector references, including the user-mcp: prefix.
    return (owner, reference) if owner == "user" else reference


def _bind_installed_server(server: dict, root: Path, data: Path) -> dict:
    variables = {"PLUGIN_ROOT": str(root), "PLUGIN_DATA": str(data)}

    def bind(value: str) -> str:
        # Substitute once, even if the user's profile path itself contains a token.
        return re.sub(r"\$\{(PLUGIN_ROOT|PLUGIN_DATA)\}", lambda m: variables[m[1]], value)

    return {
        **server,
        "command": str(Path(bind(server["command"]))),
        "cwd": str(Path(bind(server.get("cwd", "${PLUGIN_ROOT}")))),
        **({"args": [bind(arg) for arg in server["args"]]} if "args" in server else {}),
        "env": {**{k: bind(v) for k, v in server.get("env", {}).items()}, **variables},
    }


def installed_stdio(definition: ResolvedMcpServer) -> AbstractAsyncContextManager[dict]:
    """Bind only this stdio process to a private copy. Keep the catalog identity stable."""
    from box_agent.plugins.installed import snapshot_extension

    def prepare(directory: str) -> dict:
        index = Path(definition.source_path)
        package = definition.standard_package
        if not definition.installed_plugin or not package or standard_plugin_resource("mcp.json") != index:
            raise ValueError("Unavailable local plugin registration")
        projected_stdio_cwd(definition)
        activation = definition.config[_ACTIVATION_KEY]
        root = Path(directory).resolve(strict=True) / "root"
        plan = snapshot_extension(index.parent.parent, package["id"], activation, root)
        server = plan["mcpServers"].get(definition.name)
        original = index.parent / "packages" / package["id"]
        data = original / "data"
        if (not server or plan["version"] != package["version"]
                or {**_bind_installed_server(server, original / "root", data), _ACTIVATION_KEY: activation}
                != definition.config):
            raise ValueError("Local plugin definition changed before launch")
        return _bind_installed_server(server, root, data)

    return plugin_launch_snapshot(_installed_launch_workers, "box-local-plugin-", prepare)


def _installed_servers(
    index: Path, names: frozenset[str] | None, *, strict: bool,
) -> tuple[dict[str, dict], frozenset[str]]:
    """Bind portable declarations in memory. No executable config is published separately."""
    selected = None if names is None else {name.casefold() for name in names}
    result = {}
    rows, unavailable = enabled_installations(index.parent, strict_mcp=strict, servers=selected)
    for row in rows:
        plan = row["plan"]
        directory = index.parent / "packages" / row["id"]
        for name, server in plan["mcpServers"].items():
            if selected is not None and name.casefold() not in selected:
                continue
            result[name] = {
                **_bind_installed_server(server, directory / "root", directory / "data"),
                _ACTIVATION_KEY: row["activation"],
                _PACKAGE_KEY: {"id": row["id"], "version": row["version"], "slots": plan.get("slots", [])},
            }
    return result, unavailable


def _read_projection(
    source: McpConfigSource, names: frozenset[str] | None, *, strict: bool,
) -> tuple[dict[str, dict], frozenset[str]]:
    if source.path != standard_plugin_resource("mcp.json"):
        raise ValueError("Projection path is unavailable")
    if source.path.name == "installed.json":
        return _installed_servers(source.path, names, strict=strict)
    return _read_servers(source, projection_names=names)[0], frozenset()


def resolve_mcp_sources(
    sources: tuple[McpConfigSource, ...],
    credential_versions: dict[str | tuple[str, str], int] | None = None,
    reserved_names: set[str] | None = None,
    source_server_overrides: dict[McpOwner, dict[str, dict]] | None = None,
    *, strict_projection: bool = False, policy_only: bool = False,
    projection_names: frozenset[str] | None = None,
) -> ResolvedMcpSources:
    """Resolve sources without allowing lower-trust entries to shadow protected ones."""

    credential_versions = credential_versions or {}
    reserved_names = reserved_names or set()
    resolved: dict[str, ResolvedMcpServer] = {}
    conflicts: list[str] = []
    explicit_disables: set[str] = set()
    invalid_cloud_projections: set[str] = set()
    unavailable_installations: frozenset[str] = frozenset()
    cloud_plans: dict[Path, dict] = {}
    # The pre-handshake CUA/web policy read must not inspect plugin packages.
    plugins_enabled = not policy_only and standard_plugins_enabled()
    protected_names = {n.casefold() for n in (*reserved_names, *_PLUGIN_RESERVED_NAMES)}
    for source in sources:
        cloud_user = False
        managed_defaults: set[str] = set()
        if source.owner == "standard-plugin":
            if not plugins_enabled:
                continue
            try:
                servers, unavailable_installations = plugin_mcp_io.read(
                    lambda source=source: _read_projection(source, projection_names, strict=strict_projection)
                )
            except (OSError, ValueError, RecursionError):
                # Discovery can skip this source. A live update must not mistake
                # a failed read for the empty snapshot returned on FileNotFoundError.
                if strict_projection:
                    raise ValueError("standard-plugin: unreadable projection") from None
                conflicts.append("standard-plugin: unreadable projection")
                continue
            protected = {n.casefold() for n in (*resolved, *reserved_names, *_PLUGIN_RESERVED_NAMES)}
        elif source_server_overrides is not None and source.owner in source_server_overrides:
            servers = _copy_servers(
                source_server_overrides[source.owner],
                str(source.path),
            )
        else:
            cloud_user = plugins_enabled and _is_cloud_user_source(source, sources)
            servers, managed_defaults = _read_servers(source, cloud_user=cloud_user)
        for name, config in servers.items():
            # A lost marker can leave the inert placeholder or just a package
            # label. A label alone must not hide a usable ordinary transport.
            cloud_wire = _CLOUD_KEY in config or (
                config.get("command") == "/dev/null" and (_ACTIVATION_KEY in config or _PACKAGE_KEY in config)
            ) or (
                cloud_user and _PACKAGE_KEY in config and config.get("type", "stdio") == "stdio"
                and "command" not in config and "url" not in config
            )
            if not plugins_enabled and (cloud_wire or (source.owner == "user" and _ACTIVATION_KEY in config)):
                continue
            metadata = config.pop(_PACKAGE_KEY, None)
            package = cloud = None
            if cloud_wire or (source.owner == "user" and _unsupported_cloud_paths(config)):
                if source.owner == "standard-plugin" and strict_projection:
                    raise ValueError("standard-plugin: invalid cloud projection")
                if (not cloud_user or name.casefold() in protected_names
                        or any(n.casefold() == name.casefold() for n in resolved)):
                    conflicts.append("standard-plugin: invalid cloud projection")
                    continue
                try:
                    package, cloud = _cloud_projection(name, config, metadata)
                except ValueError:
                    invalid_cloud_projections.add(name)
                    conflicts.append("standard-plugin: invalid cloud projection" if cloud_wire
                                     else "standard-plugin: unsupported cloud paths")
                    continue
            # Preserve user/system opt-outs even when a protected definition wins the name.
            if source.owner in {"user", "system"} and config.get("disabled") is True:
                explicit_disables.add(name)
            if source.owner == "standard-plugin":
                if not _valid_projected_stdio(name, config):
                    if strict_projection:
                        raise ValueError("standard-plugin: invalid stdio definition")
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
            if plugins_enabled and cloud is None and metadata is not None and (source.owner == "standard-plugin" or (
                    source.owner == "user" and source.owner not in (source_server_overrides or {})
                    and name.casefold() not in protected_names)):
                try:
                    package = _projected_package(source, name, config, metadata, cloud_plans)
                except OSError:
                    invalid_cloud_projections.add(name)
                    conflicts.append("standard-plugin: cloud inspection unavailable")
                    continue
            config_id, connector_id, connector_name = _server_identity(source, name, config)
            credential_ref = config.get("credentialRef")
            if credential_ref is not None and source.owner != "connector":
                raise ValueError(f"MCP server {name}: credentialRef requires a connector-owned source")
            credential_version = (
                credential_versions.get(credential_ref, 0)
                if isinstance(credential_ref, str)
                else 0
            )
            # OAuth targets are URL-only. Clearing an old same-name credential
            # must not rotate a stdio plugin's binding on the next source sync.
            if source.owner == "user" and not config.get("command"):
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
                standard_cloud=cloud,
                managed_default=name in managed_defaults,
            )
    return ResolvedMcpSources(
        sources, resolved, tuple(conflicts), frozenset(explicit_disables), frozenset(invalid_cloud_projections),
        unavailable_installations,
    )
