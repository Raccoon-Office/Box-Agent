"""Format-specific rules for read-only package inspection. No filesystem or runtime access."""
from __future__ import annotations

import re
from typing import Literal


Dialect = Literal["native", "legacy", "codex", "claude"]
PLUGIN_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
MCP_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json"
_STRING_FIELDS = {"name", "version", "description", "homepage", "repository", "license"}
_METADATA = _STRING_FIELDS | {"author", "keywords"}
_UNSUPPORTED_DIRS = {"hooks", "agents", "commands", "rules", "sidecars"}
_UNSUPPORTED = _UNSUPPORTED_DIRS | {"outputStyles", "lspServers", "scripts", "themes"}


def native_manifest(manifest: dict, warnings: set[str]) -> dict:
    """Validate the closed 1.0.0 manifest, retaining only fields with portable semantics."""
    if manifest["$schema"] != PLUGIN_SCHEMA:
        raise ValueError("Unsupported Agent Plugins schema")
    name = manifest.get("name")
    if (not isinstance(name, str) or not 1 <= len(name) <= 64
            or not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", name)
            or "--" in name or ".." in name):
        raise ValueError("Invalid Agent Plugins name")
    author = manifest.get("author", {})
    keywords = manifest.get("keywords", [])
    if (any(not isinstance(manifest[k], str) for k in _STRING_FIELDS & manifest.keys())
            or not isinstance(author, dict) or author.keys() - {"name", "email", "url"}
            or not all(isinstance(v, str) for v in author.values())
            or not isinstance(keywords, list) or not all(isinstance(k, str) for k in keywords)):
        raise ValueError("Invalid Agent Plugins metadata")
    if manifest.keys() - _METADATA - {"$schema", "extensions"}:
        warnings.add("UNKNOWN_FIELDS")
    result = {key: manifest[key] for key in ("name", "version") if key in manifest}
    extensions = manifest.get("extensions", {})
    if not isinstance(extensions, dict):
        warnings.add("UNKNOWN_FIELDS")
    else:
        if extensions.keys() - {"com.raccoon"}:
            warnings.add("UNSUPPORTED_COMPONENTS")
        result["extensions"] = extensions
    return result


def component_warnings(manifest: dict, entries: set[str], dialect: Dialect) -> set[str]:
    """Report component kinds only; never echo values or open platform-specific files."""
    warnings = set()
    if ".app.json" in entries or (dialect in ("codex", "claude") and "apps" in manifest):
        warnings.add("PLATFORM_REQUIRED")
    if manifest.keys() & _UNSUPPORTED or entries & (_UNSUPPORTED_DIRS | {"output-styles", ".lsp.json"}):
        warnings.add("UNSUPPORTED_COMPONENTS")
    if dialect in ("codex", "claude") and manifest.keys() - _METADATA - _UNSUPPORTED - {
        "$schema", "id", "skills", "mcpServers", "apps", "extensions", "requiredCapabilities", "interface",
    }:
        warnings.add("UNKNOWN_FIELDS")
    return warnings


def _claude_value(value: object) -> object:
    if not isinstance(value, str):
        return value
    head, slash, tail = value.partition("/")
    if head in ("${CLAUDE_PLUGIN_ROOT}", "${CLAUDE_PLUGIN_DATA}"):
        return head.replace("CLAUDE_", "") + slash + tail
    return value


def adapt_server(definition: object, dialect: Dialect, warnings: set[str]) -> dict | None:
    """Translate supported stdio entries before applying the common host safety checks."""
    if not isinstance(definition, dict):
        raise ValueError("Expected an MCP server object")
    transport = definition.get("type", None if dialect == "native" else "stdio")
    if transport in ("http", "streamable-http", "sse") or ("url" in definition and "type" not in definition):
        warnings.add("UNSUPPORTED_TRANSPORT")
        return None
    if transport != "stdio":
        raise ValueError("Invalid MCP transport")
    allowed = {"type", "command", "args", "env"}
    if dialect == "native":
        allowed.add("cwd")
    if definition.keys() - allowed:
        warnings.add("UNSUPPORTED_OPTIONS")
        return None
    server = dict(definition)
    if "cwd" in server:
        cwd = server["cwd"]
        if not isinstance(cwd, str):
            raise ValueError("Invalid MCP working directory")
        if cwd.startswith("./"):
            cwd = "${PLUGIN_ROOT}/" + cwd[2:]
        if cwd.partition("/")[0] not in ("${PLUGIN_ROOT}", "${PLUGIN_DATA}"):
            raise ValueError("Expected a plugin working directory")
        server["cwd"] = cwd.rstrip("/")
    command = server.get("command")
    if not isinstance(command, str):
        raise ValueError("Invalid MCP command")
    if command.startswith("./"):
        server["command"] = "${PLUGIN_ROOT}/" + command[2:]
    elif dialect == "native" and "$" in command:
        raise ValueError("No placeholder expansion in Agent Plugins commands")
    elif dialect == "claude":
        server["command"] = _claude_value(command)
    env = server.get("env", {})
    if dialect == "claude":
        if not isinstance(env, dict) or {k.upper() for k in env} & {"CLAUDE_PLUGIN_ROOT", "CLAUDE_PLUGIN_DATA"}:
            raise ValueError("Invalid Claude MCP environment")
        if isinstance(server.get("args"), list):
            server["args"] = [_claude_value(v) for v in server["args"]]
        if "env" in server:
            server["env"] = {k: _claude_value(v) for k, v in env.items()}
    return server
