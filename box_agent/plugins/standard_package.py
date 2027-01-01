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

from .standard_formats import (
    LEGACY, NATIVE, PackageFormat, matches_identity, native_version_metadata, select_manifest, validate_native_skill,
)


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
        self._record(text)
        return text

    def _record(self, text: str) -> None:
        data = text.encode("utf-8")
        self.digest.update(len(data).to_bytes(8, "big"))
        self.digest.update(data)

    def start_native_version(self, manifest: dict) -> None:
        # Only the manifest has been read. Replace its raw contribution, not the
        # byte budget or the host's independent whole-tree authorization digest.
        self.digest = hashlib.sha256()
        self._record(json.dumps(native_version_metadata(manifest), sort_keys=True))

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


def _ui_entries(product: dict) -> list | None:
    """A recognized local UI replaces the old declarations as a unit, never a union of grants."""
    ui = product.get("ui")
    if not isinstance(ui, dict) or type(ui.get("version")) is not int or ui["version"] != 1:
        return None
    rows = ui.get("entries")
    return rows if isinstance(rows, list) and len(rows) <= 32 else None


def header_declaration(product: dict) -> dict:
    """Fold localized copies into the existing header contract. The host validates the result."""
    rows = _ui_entries(product)
    if rows is None:
        legacy = product.get("conversationHeader")
        return legacy if isinstance(legacy, dict) else {}
    headers = [row for row in rows if isinstance(row, dict) and row.get("placement") == "header"]
    if len(headers) != 1:
        return {}
    header = {k: v for k, v in headers[0].items() if k != "placement"}
    if isinstance(header.get("title"), dict) or isinstance(header.get("content"), dict):
        if "locales" in header:
            return {}
        copies = {}
        for field in ("title", "content"):
            value = header.get(field)
            texts = value if isinstance(value, dict) else {"zh": value}
            if ("zh" not in texts or texts.keys() - {"zh", "zh-TW", "en", "ja"}
                    or not all(isinstance(text, str) for text in texts.values())):
                return {}
            copies[field] = texts
            header[field] = texts["zh"]
        header["locales"] = {
            locale: {key: text.get(locale, text["zh"]) for key, text in copies.items()}
            for locale in ("zh-TW", "en", "ja") if any(locale in text for text in copies.values())
        }
    return header


def conversation_header(root: Path, plugin_id: str) -> dict:
    """Read only the installed native manifest. Optional UI never gates package discovery."""
    path = root / "plugin.json"
    if (not root.is_absolute() or root.name != "root" or path.resolve(strict=True) != path
            or _is_link(path.lstat())):
        raise ValueError("Invalid plugin manifest")
    manifest = _MetadataReader(None).read_json(path)
    # The validated projection owns the version. A native package can omit it
    # or use a non-portable version that the installer maps to a different ID.
    if not matches_identity(manifest, plugin_id):
        raise ValueError("Plugin identity changed")
    extensions = manifest.get("extensions")
    product = extensions.get("com.raccoon") if isinstance(extensions, dict) else None
    header = header_declaration(product) if isinstance(product, dict) else None
    if not header:
        raise ValueError("Missing conversation header")
    return header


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
    if native_directory is not None:
        validate_native_skill(metadata, native_directory)
    return name


def _skills(entries: dict[str, Path], manifest: dict, reader: _MetadataReader,
            dialect: PackageFormat, warnings: set[str]) -> list[dict]:
    prefix = _relative(manifest.get("skills", "skills")).as_posix()
    collection = entries.get(prefix)
    if not collection or not collection.is_dir():
        if "skills" in manifest or collection:
            if dialect is LEGACY:
                raise ValueError("Missing skills directory")
            warnings.add("INVALID_SKILL")
        return []
    skills = {}
    for relative, path in sorted(entries.items()):
        if not relative.startswith(prefix + "/") or path.name.casefold() != "skill.md":
            continue
        if dialect is NATIVE and relative.count("/") != 2:
            continue  # Only skills/<name>/SKILL.md, not nested assets or examples.
        try:
            if path.name != "SKILL.md":
                raise ValueError("Skill filename must be SKILL.md on every target")
            directory = path.parent.name if dialect is NATIVE else None
            name = _skill_name(reader.read_text(path), native_directory=directory)
        except (ValueError, OSError):
            if dialect is LEGACY:
                raise
            warnings.add("INVALID_SKILL")
            continue
        if name.casefold() in skills:
            raise ValueError("Duplicate Skill")
        skills[name.casefold()] = {"name": name, "path": relative.rsplit("/", 1)[0]}
    return sorted(skills.values(), key=lambda s: s["name"])


def _slots(value: object, *, entries: dict[str, Path] | None = None) -> list[dict]:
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
            if len(target) > 128:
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


def needs_cloud_version_retry(inspected_version: str, projected_version: str) -> bool:
    """Retry inspection without upload markers only for mismatched unversioned identities."""
    return (inspected_version != projected_version and inspected_version.startswith("unversioned-")
            and projected_version.startswith("unversioned-"))


def _option_operand(value: str) -> str:
    """Inspect a whole option operand without rewriting the original argument."""
    key, separator, operand = value.partition("=")
    return operand if separator and re.fullmatch(r"-{0,2}\w[\w.+-]*", key) else value


def _mcp_value(entries: dict[str, Path], value: object, *, argument: bool = False) -> None:
    """Validate literals and relocatable paths; do not consult the process environment."""
    if not isinstance(value, str) or re.search(r"[\x00-\x1f\ud800-\udfff]|%[^%]+%", value):
        raise ValueError("Invalid MCP argument/environment value")
    prefix, slash, suffix = value.partition("/")
    if prefix in {"${PLUGIN_ROOT}", "${PLUGIN_DATA}"}:
        if slash:
            path = _relative(suffix)
            if "$" in suffix or (prefix == "${PLUGIN_ROOT}" and path.as_posix() not in entries):
                raise ValueError("Invalid package path in MCP definition")
        return
    # A slash in argv can be literal (e.g. @scope/package). Still reject explicit
    # filesystem paths and traversal, including in --option=value operands.
    if argument and slash:
        value = _option_operand(value)
    if ("$" in value or "\\" in value or value.startswith(("~", "/", "./")) or PureWindowsPath(value).drive
            or ".." in value.split("/") or (slash and (not argument or value.lower().startswith("file:")))):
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

    def validate_parameter(value: object, *, argument: bool) -> None:
        if native and isinstance(value, str):
            literal, count = re.subn(r"\$\{PLUGIN_(?:ROOT|DATA)\}", "", value)
            # Apply the portable path contract to a whole option value only.
            # Other templates are opaque; never split or rewrite the actual argv/env.
            if count == 1:
                operand = _option_operand(value)
                if operand.startswith(("${PLUGIN_ROOT}/", "${PLUGIN_DATA}/")):
                    value = operand
            if count and (count > 1 or not value.startswith("${PLUGIN_")):
                if (re.search(r"[$\\\x00-\x1f\ud800-\udfff]|%[^%]+%", literal)
                        or ".." in literal.split("/") or value.startswith(("/", "~")) or PureWindowsPath(value).drive):
                    raise ValueError("Invalid MCP template")
                return
        _mcp_value(entries, value, argument=argument)

    for arg in args:
        validate_parameter(arg, argument=True)
    for item in env.values():
        validate_parameter(item, argument=False)


def _servers(entries: dict[str, Path], manifest: dict, reader: _MetadataReader,
             dialect: PackageFormat, warnings: set[str]) -> dict:
    def read_config(source: str) -> dict:
        path = entries.get(_relative(source).as_posix())
        if path is None:
            raise ValueError("Missing declared MCP config")
        return reader.read_json(path)

    try:
        servers = dialect.server_map(manifest, entries.keys(), read_config, warnings)
    except (ValueError, OSError):
        if dialect is LEGACY:
            raise
        warnings.add("INVALID_MCP")
        return {}
    counts = Counter(name.casefold() for name in servers)
    result = {}
    for name, definition in servers.items():
        try:
            _identifier(name, "MCP server name")
            if len(name) > 128:
                raise ValueError("Invalid MCP server name")
            if counts[name.casefold()] > 1:
                raise ValueError("Duplicate MCP server")
            definition = dialect.adapt_server(definition, warnings)
            if definition is None:
                continue
            _validate_server(entries, name, definition, native=dialect is NATIVE)
        except (ValueError, OSError):
            if dialect is LEGACY:
                raise
            warnings.add("INVALID_MCP")
            continue
        result[name] = definition
    return result


def _ui_slots(rows: list, warnings: set[str]) -> list[dict]:
    """Project only the existing skill/tool bindings. Two controls share one permission."""
    slots = []
    headers = 0
    for row in rows:
        placement = row.get("placement") if isinstance(row, dict) else None
        if placement == "header":
            headers += 1
            if headers > 1:
                warnings.add("UNSUPPORTED_COMPONENTS")
            continue
        if placement == "panel":
            kind, field = "aux_pane", "tool"
        elif (placement in ("menu", "toolbar") or
              isinstance(placement, list) and 1 <= len(placement) <= 2
              and all(p in ("menu", "toolbar") for p in placement) and len(set(placement)) == len(placement)):
            kind, field = "composer_toggle", "skill"
        else:
            warnings.add("UNSUPPORTED_COMPONENTS")
            continue
        title = row.get("title")
        if isinstance(title, dict):
            title = title.get("zh")
        try:
            slots.extend(_slots([{"type": kind, field: row.get(field), "title": title}]))
        except ValueError:
            warnings.add("UNSUPPORTED_COMPONENTS")

    def binding(slot: dict) -> tuple:
        return slot["type"], slot.get("skill", slot.get("tool"))

    counts = Counter(map(binding, slots))
    if len(counts) != len(slots):
        warnings.add("UNSUPPORTED_COMPONENTS")
    return [slot for slot in slots if counts[binding(slot)] == 1]


def _apply_product_extension(plan: dict, entries: dict[str, Path], manifest: dict, dialect: PackageFormat,
                             warnings: set[str], *, for_cloud: bool) -> None:
    """Resolve product declarations against surviving resources, never discover more."""
    extensions = manifest.get("extensions")
    raccoon = extensions.get("com.raccoon", {}) if isinstance(extensions, dict) else {}
    if not isinstance(raccoon, dict):
        raise ValueError("Expected a com.raccoon extension object")

    # Previous hosts used a top-level admission veto. Keep it for old formats and
    # cloud admission/reinspection only; it is not a native discovery rule.
    requirements = [raccoon]
    if dialect is not NATIVE or (for_cloud and manifest.get("requiredCapabilities", []) != []):
        requirements.append(manifest)
    for declaration in requirements:
        if "requiredCapabilities" not in declaration:
            continue
        required = declaration["requiredCapabilities"]
        if not isinstance(required, list) or not all(isinstance(c, str) and c.strip() for c in required):
            raise ValueError("Expected a list of required capability names")
        plan.setdefault("requiredCapabilities", []).extend(required)

    local_ui = dialect is NATIVE and not for_cloud
    rows = _ui_entries(raccoon) if local_ui else None
    if rows is not None:
        slots = _ui_slots(rows, warnings)
        declared = len(slots)
    else:
        if local_ui and "ui" in raccoon:
            warnings.add("UNSUPPORTED_COMPONENTS")
        if "slots" not in raccoon:
            return
        slots = _slots(raccoon["slots"], entries=entries)
        declared = len(raccoon["slots"])
    owned = {s["name"] for s in plan["skills"]}
    if dialect is LEGACY:
        if any(s["type"] == "composer_toggle" and s["skill"] not in owned for s in slots):
            raise ValueError("Invalid composer slot Skill")
    else:
        slots = [s for s in slots if (s["type"] == "composer_toggle" and s["skill"] in owned)
                 or (s["type"] == "aux_pane" and plan["mcpServers"])]
        if len(slots) != declared:
            warnings.add("UNSUPPORTED_COMPONENTS")
    if slots:
        if max(len(plan["id"]), len(plan["version"])) > 128:
            raise ValueError("Invalid projected package identity")
        plan["slots"] = slots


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
        raw, dialect = select_manifest(entries.keys(), lambda key: reader.read_json(entries[key]))
    except OSError:
        raise ValueError("Cannot read package directory or manifest") from None
    warnings: set[str] = set()
    manifest = dialect.manifest(raw, entries.keys(), warnings)
    name = _identifier(manifest.get("name"), "manifest name")
    if manifest.get("id", name) != name:
        raise ValueError("Ambiguous manifest id/name")
    version = manifest.get("version")
    if dialect is NATIVE and "version" not in manifest:
        reader.start_native_version(raw)
    if dialect is LEGACY or "version" in manifest:
        try:
            _identifier(version, "version")
            if dialect is NATIVE and len(version) > 128:
                raise ValueError("Invalid projected package identity")
        except ValueError:
            if dialect is not NATIVE or not isinstance(version, str):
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
    _apply_product_extension(plan, entries, raw, dialect, warnings, for_cloud=for_cloud)
    if warnings:
        plan["warnings"] = sorted(warnings)
    return plan
