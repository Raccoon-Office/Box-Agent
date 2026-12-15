"""Read-only projection of one host-selected, stable standard package directory."""
from __future__ import annotations

from collections import Counter
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import stat

import yaml

from .standard_formats import MCP_SCHEMA, Dialect, adapt_server, component_warnings, native_manifest


STANDARD_TOOL_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._+-]{0,127}")
_MAX_PACKAGE_ENTRIES = 4096
_MAX_METADATA_BYTES = 1024 * 1024
_MAX_TOTAL_METADATA_BYTES = 8 * 1024 * 1024


def _unique_mapping(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate metadata key")
        result[key] = value
    return result


class _SkillMetadataLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        return _unique_mapping(self.construct_pairs(node, deep=deep))


def _invalid_constant(_value):
    raise ValueError("Expected standard JSON")


class _MetadataReader:
    def __init__(self, cloud_activation: str | None) -> None:
        self.cloud_activation = cloud_activation
        self.remaining_bytes = _MAX_TOTAL_METADATA_BYTES
        self.digest = hashlib.sha256()

    def read_text(self, path: Path) -> str:
        info = path.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_METADATA_BYTES:
            raise ValueError(f"Missing or oversized metadata: {path.name}")
        if info.st_size > self.remaining_bytes:
            raise ValueError("Package exceeds cumulative metadata byte limit")
        self.remaining_bytes -= info.st_size
        if self.cloud_activation and path.name == "SKILL.md":
            # Match Lab's literal upload suffix before universal newline conversion.
            marker = f"\n<!-- raccoon-standard-plugin:{self.cloud_activation} -->\n".encode("utf-8")
            original = path.read_bytes().removesuffix(marker)
            text = original.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        else:
            text = path.read_text(encoding="utf-8")
        # Fingerprint only metadata already read, never scripts or absolute paths.
        data = text.encode("utf-8")
        self.digest.update(len(data).to_bytes(8, "big"))
        self.digest.update(data)
        return text

    def read_json(self, path: Path) -> dict:
        try:
            value = json.loads(self.read_text(path), object_pairs_hook=_unique_mapping,
                               parse_constant=_invalid_constant)
        except RecursionError:
            raise ValueError(f"Metadata nesting too deep: {path.name}") from None
        if not isinstance(value, dict):
            raise ValueError(f"Expected JSON object in {path.name}")
        return value


def _portable_component(value: str) -> bool:
    return (value not in {"", ".", ".."} and not value.endswith((".", " "))
            and not re.search(r'[<>:"/\\|?*\x00-\x1f\ud800-\udfff]', value)
            and not PureWindowsPath(value).is_reserved())


def _relative(value: object) -> Path:
    if not isinstance(value, str):
        raise ValueError("Expected a package-relative path")
    parts = value.removeprefix("./").rstrip("/").split("/")
    if not all(_portable_component(p) for p in parts):
        raise ValueError("Expected a portable package-relative path")
    return Path(*parts)


def _identifier(value: object, field: str) -> str:
    if (not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", value)
            or not _portable_component(value) or value.lower() in {"constructor", "prototype"}):
        raise ValueError(f"Invalid {field}")
    return value


def _is_link(info) -> bool:
    return (stat.S_ISLNK(info.st_mode)
            or bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT))


def _package_entries(root: Path) -> dict[str, Path]:
    # Hosts may copy the entire selected package, not just the metadata files.
    # Never follow a link/junction or open a special file (e.g. a named pipe).
    # String keys keep lookup case-sensitive even on Windows and macOS.
    entries = {}
    pending = [root]
    while pending:
        directory = pending.pop()
        names = set()
        with os.scandir(directory) as children:
            for child in children:
                if len(entries) >= _MAX_PACKAGE_ENTRIES:
                    raise ValueError("Package exceeds entry limit")
                if not _portable_component(child.name) or child.name.casefold() in names:
                    raise ValueError("Ambiguous or non-portable package path")
                names.add(child.name.casefold())
                path = Path(child.path)
                # DirEntry.stat() does not reliably populate st_nlink on Windows.
                info = path.lstat()
                if _is_link(info):
                    raise ValueError("Package contains a link")
                if stat.S_ISDIR(info.st_mode):
                    pending.append(path)
                elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("Package contains a special file or hard link")
                entries[path.relative_to(root).as_posix()] = path
    return entries


def _skill_name(text: str, *, native_directory: str | None = None) -> str:
    # Loading a Skill would also resolve references in its instruction body.
    match = re.match(r"^---\n(.*?)\n---\n", text, re.DOTALL)
    try:
        metadata = yaml.load(match[1], Loader=_SkillMetadataLoader) if match else None
    except (yaml.YAMLError, TypeError, RecursionError):
        raise ValueError("Invalid SKILL.md frontmatter") from None
    description = metadata.get("description") if isinstance(metadata, dict) else None
    if not isinstance(description, str) or not description.strip():
        raise ValueError("Invalid SKILL.md frontmatter")
    name = _identifier(metadata.get("name"), "Skill name")
    if native_directory is not None and (
        name != native_directory or len(name) > 64 or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name)
        or len(description) > 1024
    ):
        raise ValueError("Invalid Agent Skill metadata")
    return name


def _skills(entries: dict[str, Path], manifest: dict, reader: _MetadataReader,
            dialect: Dialect, warnings: set[str]) -> list[dict]:
    prefix = _relative(manifest.get("skills", "skills")).as_posix()
    collection = entries.get(prefix)
    if not collection or not collection.is_dir():
        if "skills" in manifest or collection:
            if dialect == "legacy":
                raise ValueError("Missing skills directory")
            warnings.add("INVALID_SKILL")
        return []
    skills = {}
    for relative, path in sorted(entries.items()):
        if not relative.startswith(prefix + "/") or path.name.casefold() != "skill.md":
            continue
        if dialect == "native" and relative.count("/") != 2:
            continue  # Only skills/<name>/SKILL.md, not nested assets or examples.
        try:
            if path.name != "SKILL.md":
                raise ValueError("Skill filename must be SKILL.md on every target")
            directory = path.parent.name if dialect == "native" else None
            name = _skill_name(reader.read_text(path), native_directory=directory)
        except (ValueError, OSError):
            if dialect == "legacy":
                raise
            warnings.add("INVALID_SKILL")
            continue
        if name.casefold() in skills:
            raise ValueError("Duplicate Skill")
        skills[name.casefold()] = {"name": name, "path": relative.rsplit("/", 1)[0]}
    return sorted(skills.values(), key=lambda s: s["name"])


def _slots(value: object, *, entries: dict[str, Path] | None = None,
           owned: set[str] | None = None) -> list[dict]:
    if not isinstance(value, list) or len(value) > 32:
        raise ValueError("Expected a bounded list of slots")
    slots = []
    seen = set()
    for slot in value:
        if not isinstance(slot, dict) or not isinstance(slot.get("type"), str):
            raise ValueError("Invalid slot declaration")
        kind = slot["type"]
        if kind == "composer_toggle":
            field = "skill"
            target = _identifier(slot.get(field), "slot Skill")
            if len(target) > 128 or (owned is not None and target not in owned):
                raise ValueError("Invalid composer slot Skill")
        elif kind == "aux_pane":
            field = "tool"
            target = slot.get(field)
            if (not isinstance(target, str) or not STANDARD_TOOL_NAME.fullmatch(target)
                    or target.lower() in {"__proto__", "constructor", "prototype"}
                    or re.fullmatch(r"mcp__.+__.+", target)):
                raise ValueError("Expected a raw MCP tool name for aux_pane")
        elif entries is not None:
            continue  # Unknown package extensions are not projected.
        else:
            raise ValueError("Unknown projected slot")
        title = slot.get("title")
        if (slot.keys() - {"type", "title", field, "icon"} or (kind, target) in seen
                or not isinstance(title, str) or not title.strip() or len(title) > 256
                or re.search(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]", title)):
            raise ValueError("Invalid slot declaration")
        if "icon" in slot:
            path = _relative(slot["icon"]).as_posix()
            if entries is None or path not in entries or not entries[path].is_file():
                raise ValueError("Invalid slot icon")
        seen.add((kind, target))
        slots.append({"type": kind, field: target, "title": title})
    return slots


def projected_standard_package(value: object) -> dict:
    """Accept only the normalized, non-executable metadata a host can project."""
    if not isinstance(value, dict) or value.keys() != {"id", "version", "slots"}:
        raise ValueError("Invalid projected package")
    name = _identifier(value["id"], "package id")
    version = _identifier(value["version"], "package version")
    slots = _slots(value["slots"])
    if max(len(name), len(version)) > 128:
        raise ValueError("Invalid projected package")
    return {"id": name, "version": version, "slots": slots}


def _mcp_value(entries: dict[str, Path], value: object) -> None:
    """Validate literals and relocatable paths; do not consult the process environment."""
    if not isinstance(value, str) or re.search(r"[\x00-\x1f\ud800-\udfff]|%[^%]+%", value):
        raise ValueError("Invalid MCP argument/environment value")
    prefix, slash, suffix = value.partition("/")
    if prefix in {"${PLUGIN_ROOT}", "${PLUGIN_DATA}"}:
        if slash:
            path = _relative(suffix)
            if "$" in suffix or (prefix == "${PLUGIN_ROOT}" and path.as_posix() not in entries):
                raise ValueError("Invalid package path in MCP definition")
    elif ("$" in value or slash or "\\" in value or value.startswith("~")
          or PureWindowsPath(value).drive or value == ".."):
        raise ValueError("MCP paths must start with ${PLUGIN_ROOT} or ${PLUGIN_DATA}")


def _validate_server(entries: dict[str, Path], name: str, definition: object, *, native: bool) -> None:
    allowed = {"type", "command", "args", "env"}
    if native:
        allowed.add("cwd")
    if (not isinstance(definition, dict) or definition.keys() - allowed
            or definition.get("type", "stdio") != "stdio"):
        raise ValueError(f"Unsupported MCP definition: {name} (expected stdio)")
    command = definition.get("command")
    _mcp_value(entries, command)
    if command.startswith("${PLUGIN_ROOT}/"):
        if command.endswith("/") or not entries[_relative(command.split("/", 1)[1]).as_posix()].is_file():
            raise ValueError(f"Invalid packaged MCP command: {name}")
    else:
        _identifier(command, "MCP executable name")
    args = definition.get("args", [])
    env = definition.get("env", {})
    if not isinstance(args, list) or not isinstance(env, dict):
        raise ValueError(f"Invalid MCP args/env: {name}")
    keys = {key.upper() for key in env}
    if (len(keys) != len(env) or not all(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k) for k in env)
            or keys & {"__PROTO__", "CONSTRUCTOR", "PROTOTYPE", "PLUGIN_ROOT", "PLUGIN_DATA"}
            or any(re.search(r"TOKEN|PASSWORD|SECRET|CREDENTIAL|AUTH|API_?KEY|PRIVATE_?KEY", k) for k in keys)):
        raise ValueError(f"Invalid or credential-bearing MCP environment key: {name}")
    if "cwd" in definition:
        cwd = definition["cwd"]
        _mcp_value(entries, cwd)
        base, slash, tail = cwd.partition("/")
        if slash and base == "${PLUGIN_ROOT}" and not entries[_relative(tail).as_posix()].is_dir():
            raise ValueError("MCP working directory is not a directory")
    for value in (*args, *env.values()):
        if native and isinstance(value, str):
            # Native arguments may embed multiple tokens, e.g. --cache=${PLUGIN_DATA}/cache.
            # Keep the stricter, existence-checked rule for a standalone package path.
            literal, count = re.subn(r"\$\{PLUGIN_(?:ROOT|DATA)\}", "", value)
            if count and (count > 1 or not value.startswith("${PLUGIN_")):
                if (re.search(r"[$\\\x00-\x1f\ud800-\udfff]|%[^%]+%", literal)
                        or ".." in literal.split("/") or value.startswith(("/", "~")) or PureWindowsPath(value).drive):
                    raise ValueError("Invalid MCP template")
                continue
        _mcp_value(entries, value)


def _server_map(entries: dict[str, Path], manifest: dict, reader: _MetadataReader,
                dialect: Dialect, warnings: set[str]) -> dict:
    if dialect == "native":
        if "mcp.json" not in entries:
            return {}
        config = reader.read_json(entries["mcp.json"])
        if config.keys() != {"$schema", "mcpServers"} or config["$schema"] != MCP_SCHEMA:
            raise ValueError("Invalid Agent Plugins MCP config")
        servers = config["mcpServers"]
    elif "mcpServers" in manifest:
        servers = manifest["mcpServers"]
        if isinstance(servers, str):
            relative = _relative(servers)
            if relative.name.casefold() == ".app.json":
                warnings.add("PLATFORM_REQUIRED")
                return {}
            path = entries.get(relative.as_posix())
            if path is None:
                raise ValueError("Missing declared MCP config")
            servers = reader.read_json(path).get("mcpServers")
    else:
        configs = [entries[k] for k in (".mcp.json", "mcp_config.json") if k in entries]
        if len(configs) > 1:
            raise ValueError("Ambiguous default MCP config")
        servers = reader.read_json(configs[0]).get("mcpServers") if configs else {}
    if not isinstance(servers, dict):
        raise ValueError("Expected an mcpServers object")
    return servers


def _servers(entries: dict[str, Path], manifest: dict, reader: _MetadataReader,
             dialect: Dialect, warnings: set[str]) -> dict:
    try:
        servers = _server_map(entries, manifest, reader, dialect, warnings)
    except (ValueError, OSError):
        if dialect == "legacy":
            raise
        warnings.add("INVALID_MCP")
        return {}
    counts = Counter(name.casefold() for name in servers)
    result = {}
    for name, definition in servers.items():
        try:
            _identifier(name, "MCP server name")
            if counts[name.casefold()] > 1:
                raise ValueError("Duplicate MCP server")
            if dialect != "legacy":
                definition = adapt_server(definition, dialect, warnings)
                if definition is None:
                    continue
            _validate_server(entries, name, definition, native=dialect == "native")
        except (ValueError, OSError):
            if dialect == "legacy":
                raise
            warnings.add("INVALID_MCP")
            continue
        result[name] = definition
    return result


def _manifest(entries: dict[str, Path], reader: _MetadataReader) -> tuple[dict, Dialect]:
    # A root schema is authoritative even if a compatibility manifest is also present.
    claude = ".claude-plugin/plugin.json"
    codex = ".codex-plugin/plugin.json"
    if "plugin.json" in entries:
        manifest = reader.read_json(entries["plugin.json"])
        if "$schema" in manifest:
            return manifest, "native"
        if claude in entries:
            raise ValueError("Ambiguous legacy plugin manifest")
        return manifest, "legacy"
    if codex not in entries and claude not in entries:
        raise ValueError("Missing plugin manifest")
    manifest = reader.read_json(entries[codex if codex in entries else claude])
    schema = manifest.get("$schema")
    if isinstance(schema, str) and schema.startswith("https://agent-plugins.org/"):
        raise ValueError("Agent Plugins requires a root manifest")
    return manifest, "codex" if codex in entries else "claude"


def inspect_standard_plugin(directory: str | Path, *, cloud_activation: str | None = None,
                            for_cloud: bool = False) -> dict:
    """Return a portable plan; only a verified cloud projection supplies its activation UUID."""
    root = Path(directory)
    reader = _MetadataReader(cloud_activation)
    try:
        info = root.lstat()
        if _is_link(info) or not stat.S_ISDIR(info.st_mode):
            raise ValueError("Select a package directory, not a file or link")
        entries = _package_entries(root)
        manifest, dialect = _manifest(entries, reader)
    except OSError:
        raise ValueError("Cannot read package directory or manifest") from None
    warnings = component_warnings(manifest, set(entries), dialect)
    if dialect == "native":
        # Native local previews ignore non-schema fields. Cloud admission and launch
        # must instead pass requirements through the common validation below.
        required = manifest.get("requiredCapabilities", [])
        manifest = native_manifest(manifest, warnings)
        if for_cloud and required != []:
            manifest["requiredCapabilities"] = required
    name = _identifier(manifest.get("name"), "manifest name")
    if manifest.get("id", name) != name:
        raise ValueError("Ambiguous manifest id/name")
    version = manifest.get("version")
    if dialect == "legacy" or "version" in manifest:
        try:
            _identifier(version, "version")
            if dialect == "native" and len(version) > 128:
                raise ValueError("Invalid projected package identity")
        except ValueError:
            if dialect != "native" or not isinstance(version, str):
                raise
            # Native versions are arbitrary strings; only the host identity must be portable.
            data = b"agent-plugins:version\0" + version.encode("utf-8", "surrogatepass")
            version = "native-version-" + hashlib.sha256(data).hexdigest()
    skills = _skills(entries, manifest, reader, dialect, warnings)
    servers = _servers(entries, manifest, reader, dialect, warnings)
    plan = {
        "id": name, "version": version or "unversioned-" + reader.digest.hexdigest(),
        "skills": skills, "mcpServers": servers,
    }
    extensions = manifest.get("extensions")
    raccoon = extensions.get("com.raccoon") if isinstance(extensions, dict) else None
    if isinstance(extensions, dict) and "com.raccoon" in extensions and not isinstance(raccoon, dict):
        raise ValueError("Expected a com.raccoon extension object")
    if isinstance(raccoon, dict) and "slots" in raccoon:
        slots = _slots(raccoon["slots"], entries=entries, owned={s["name"] for s in plan["skills"]})
        if dialect == "native" and not servers:
            slots = [slot for slot in slots if slot["type"] != "aux_pane"]
        if dialect != "legacy" and len(slots) != len(raccoon["slots"]):
            warnings.add("UNSUPPORTED_COMPONENTS")
        if slots:
            if max(len(name), len(plan["version"])) > 128:
                raise ValueError("Invalid projected package identity")
            plan["slots"] = slots
    if "requiredCapabilities" in manifest:
        required = manifest["requiredCapabilities"]
        if not isinstance(required, list) or not all(isinstance(c, str) and c.strip() for c in required):
            raise ValueError("Expected a list of required capability names")
        plan["requiredCapabilities"] = required
    if warnings:
        plan["warnings"] = sorted(warnings)
    return plan
