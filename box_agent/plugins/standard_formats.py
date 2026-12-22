"""Single-package import adapters. No filesystem, process, network or runtime access."""
from __future__ import annotations

from collections.abc import Callable, Set
from dataclasses import dataclass
import hashlib
import re


PLUGIN_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
MCP_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json"
_STRING_FIELDS = {"name", "version", "description", "homepage", "repository", "license"}
_METADATA = _STRING_FIELDS | {"author", "keywords"}
_UNSUPPORTED_DIRS = {"hooks", "agents", "commands", "rules", "sidecars"}
_UNSUPPORTED = _UNSUPPORTED_DIRS | {"outputStyles", "lspServers", "scripts", "themes"}

IMPORT_EXTENSION = "com.raccoon.import"


def _native_name(name: str) -> bool:
    return (len(name) <= 64 and bool(re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", name))
            and "--" not in name and ".." not in name)


def portable_id(name: str) -> str:
    """Generate a portable name for an already validated legacy identifier."""
    if _native_name(name):
        return name
    prefix = re.sub("[^a-z0-9]+", "-", name.lower())[:47].rstrip("-")
    return f"{prefix}-{hashlib.sha256(name.encode()).hexdigest()[:16]}"


def matches_identity(manifest: dict, expected: object) -> bool:
    """An alias can verify an existing grant, never supply an identity to a new installation."""
    if not isinstance(expected, str) or not expected:
        return False
    if manifest.get("name") == expected:
        return True
    extensions = manifest.get("extensions")
    imported = extensions.get(IMPORT_EXTENSION) if isinstance(extensions, dict) else None
    return (isinstance(imported, dict) and imported.get("originalName") == expected
            and manifest.get("$schema") == PLUGIN_SCHEMA
            and manifest.get("name") == portable_id(expected))


def _declares_agent_plugins(document: dict) -> bool:
    schema = document.get("$schema")
    return isinstance(schema, str) and schema.startswith("https://agent-plugins.org/")


def _native_manifest(manifest: dict, warnings: set[str]) -> dict:
    """Validate the closed 1.0.0 manifest, retaining only fields with portable semantics."""
    if manifest["$schema"] != PLUGIN_SCHEMA:
        raise ValueError("Unsupported Agent Plugins schema")
    name = manifest.get("name")
    if not isinstance(name, str) or not _native_name(name):
        raise ValueError("Invalid Agent Plugins name")
    author = manifest.get("author", {})
    keywords = manifest.get("keywords", [])
    if (any(not isinstance(manifest[k], str) for k in _STRING_FIELDS & manifest.keys())
            or not isinstance(author, dict) or author.keys() - {"name", "email", "url"}
            or not all(isinstance(v, str) for v in author.values())
            or not isinstance(keywords, list) or not all(isinstance(k, str) for k in keywords)):
        raise ValueError("Invalid Agent Plugins metadata")
    if manifest.keys() - _METADATA - {"$schema", "extensions"} or not isinstance(manifest.get("extensions", {}), dict):
        warnings.add("UNKNOWN_FIELDS")
    return {key: manifest[key] for key in ("name", "version") if key in manifest}


def native_version_metadata(raw: dict) -> dict:
    """Unknown fields and other clients' data must not rotate the derived plugin version."""
    metadata = {key: raw[key] for key in (_METADATA | {"$schema"}) & raw.keys()}
    extensions = raw.get("extensions")
    if isinstance(extensions, dict) and "com.raccoon" in extensions:
        metadata["extensions"] = {"com.raccoon": extensions["com.raccoon"]}
    return metadata


def validate_native_skill(frontmatter: dict, directory: str) -> None:
    """Apply Agent Skills field constraints only to the fixed native layout."""
    name = frontmatter["name"]
    metadata = frontmatter.get("metadata", {})
    if "compatibility" in frontmatter:
        compatibility = frontmatter["compatibility"]
        if not isinstance(compatibility, str) or not 1 <= len(compatibility) <= 500:
            raise ValueError("Invalid Agent Skill compatibility")
    if (name != directory or len(name) > 64 or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name)
            or len(frontmatter["description"]) > 1024 or not isinstance(metadata, dict)
            or not all(isinstance(k, str) and isinstance(v, str) for k, v in metadata.items())
            or any(not isinstance(frontmatter[k], str) for k in {"license", "allowed-tools"} & frontmatter.keys())):
        raise ValueError("Invalid Agent Skill metadata")


def _native_stdio(server: dict) -> None:
    if "$" in server["command"]:
        raise ValueError("No placeholder expansion in Agent Plugins commands")
    if "cwd" in server:
        cwd = server["cwd"]
        if not isinstance(cwd, str):
            raise ValueError("Invalid MCP working directory")
        if cwd.startswith("./"):
            cwd = "${PLUGIN_ROOT}/" + cwd[2:]
        if cwd.partition("/")[0] not in ("${PLUGIN_ROOT}", "${PLUGIN_DATA}"):
            raise ValueError("Expected a plugin working directory")
        server["cwd"] = cwd.rstrip("/")


def _claude_value(value: object) -> object:
    if not isinstance(value, str):
        return value
    head, slash, tail = value.partition("/")
    if head in ("${CLAUDE_PLUGIN_ROOT}", "${CLAUDE_PLUGIN_DATA}"):
        return head.replace("CLAUDE_", "") + slash + tail
    return value


def _claude_stdio(server: dict) -> None:
    env = server.get("env", {})
    if not isinstance(env, dict) or {k.upper() for k in env} & {"CLAUDE_PLUGIN_ROOT", "CLAUDE_PLUGIN_DATA"}:
        raise ValueError("Invalid Claude MCP environment")
    server["command"] = _claude_value(server["command"])
    if isinstance(server.get("args"), list):
        server["args"] = [_claude_value(v) for v in server["args"]]
    if "env" in server:
        server["env"] = {k: _claude_value(v) for k, v in env.items()}


@dataclass(frozen=True, slots=True)
class PackageFormat:
    """One selected adapter owns discovery and translation, not host authorization."""

    manifest_path: str
    mcp_defaults: tuple[str, ...]
    translate_stdio: Callable[[dict], None] | None = None

    def manifest(self, raw: dict, entries: Set[str], warnings: set[str]) -> dict:
        if raw.keys() & _UNSUPPORTED:
            warnings.add("UNSUPPORTED_COMPONENTS")
        if self is NATIVE:
            return _native_manifest(raw, warnings)  # Foreign directories are not declarations.
        if _declares_agent_plugins(raw):
            raise ValueError("Agent Plugins requires a root manifest")
        if ".app.json" in entries or (self is not LEGACY and "apps" in raw):
            warnings.add("PLATFORM_REQUIRED")
        if entries & (_UNSUPPORTED_DIRS | {"output-styles", ".lsp.json"}):
            warnings.add("UNSUPPORTED_COMPONENTS")
        if self is not LEGACY and raw.keys() - _METADATA - _UNSUPPORTED - {
            "$schema", "id", "skills", "mcpServers", "apps", "extensions", "requiredCapabilities", "interface",
        }:
            warnings.add("UNKNOWN_FIELDS")
        return raw

    def server_map(self, manifest: dict, entries: Set[str], read: Callable[[str], dict], warnings: set[str]) -> dict:
        """Select one inline map or document. A bad selection never triggers another search."""
        if self is not NATIVE and "mcpServers" in manifest:
            source = manifest["mcpServers"]
        else:
            files = [name for name in self.mcp_defaults if name in entries]
            if len(files) > 1:
                raise ValueError("Ambiguous default MCP config")
            if not files:
                return {}
            source = files[0]
        if isinstance(source, str):
            if source.rstrip("/").rsplit("/", 1)[-1].casefold() == ".app.json":
                warnings.add("PLATFORM_REQUIRED")
                return {}
            config = read(source)
            if self is NATIVE:
                if config.keys() != {"$schema", "mcpServers"} or config["$schema"] != MCP_SCHEMA:
                    raise ValueError("Invalid Agent Plugins MCP config")
            elif _declares_agent_plugins(config):
                raise ValueError("Agent Plugins MCP config requires a native manifest")
            elif self is CLAUDE and "mcpServers" not in config and "$schema" not in config:
                # Claude also ships bare server maps. Never fall back from a malformed wrapper.
                return config
            source = config.get("mcpServers")
        if not isinstance(source, dict):
            raise ValueError("Expected an mcpServers object")
        return source

    def adapt_server(self, definition: object, warnings: set[str]) -> dict | None:
        """Translate supported stdio entries before applying the common host safety checks."""
        if not isinstance(definition, dict):
            raise ValueError("Expected an MCP server object")
        if self is LEGACY:
            return definition  # Strict legacy validation rejects rather than skips unsupported entries.
        transport = definition.get("type", None if self is NATIVE else "stdio")
        if transport in ("http", "streamable-http", "sse") or ("url" in definition and "type" not in definition):
            warnings.add("UNSUPPORTED_TRANSPORT")
            return None
        if transport != "stdio":
            raise ValueError("Invalid MCP transport")
        allowed = {"type", "command", "args", "env"}
        if self is NATIVE:
            allowed.add("cwd")
        if definition.keys() - allowed:
            warnings.add("UNSUPPORTED_OPTIONS")
            return None
        if not isinstance(definition.get("command"), str):
            raise ValueError("Invalid MCP command")
        server = dict(definition)
        if self.translate_stdio:
            self.translate_stdio(server)
        if server["command"].startswith("./"):
            server["command"] = "${PLUGIN_ROOT}/" + server["command"][2:]
        return server


NATIVE = PackageFormat("plugin.json", ("mcp.json",), _native_stdio)
LEGACY = PackageFormat("plugin.json", (".mcp.json", "mcp_config.json"))
CODEX = PackageFormat(".codex-plugin/plugin.json", (".mcp.json",))
CLAUDE = PackageFormat(".claude-plugin/plugin.json", (".mcp.json",), _claude_stdio)


def select_manifest(entries: Set[str], read: Callable[[str], dict]) -> tuple[dict, PackageFormat]:
    """Commit to one format before reading components. Never consult a losing manifest."""
    if NATIVE.manifest_path in entries:
        manifest = read(NATIVE.manifest_path)
        if "$schema" in manifest:
            return manifest, NATIVE
        if CLAUDE.manifest_path in entries:
            raise ValueError("Ambiguous legacy plugin manifest")
        return manifest, LEGACY
    for adapter in (CODEX, CLAUDE):
        if adapter.manifest_path in entries:
            return read(adapter.manifest_path), adapter
    raise ValueError("Missing plugin manifest")
