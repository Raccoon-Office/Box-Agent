"""Convert inspected installation staging copies to the Agent Plugins 1.0.0 layout."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import tempfile

from .standard_formats import (
    CLAUDE, CODEX, IMPORT_EXTENSION, MCP_SCHEMA, NATIVE, PLUGIN_SCHEMA, PackageFormat, _METADATA,
    matches_identity, portable_id, select_manifest,
)
from .standard_package import (
    _MetadataReader, _identifier, _package_entries, _skill_name, inspect_standard_plugin,
)


_OLD_ENTRIES = (CLAUDE.manifest_path, CODEX.manifest_path, ".mcp.json", "mcp_config.json")


def verify_alias(root: Path, plan: dict, expected_id: str) -> dict:
    """Recover a legacy ID only after verification of the installation's directory digest."""
    manifest = _MetadataReader(None).read_json(root / "plugin.json")
    if manifest.get("name") != plan["id"] or not matches_identity(manifest, expected_id):
        raise ValueError("OWNERSHIP_CHANGED")
    return {**plan, "id": expected_id}


def needs_normalization(root: Path, plan: dict | None = None) -> bool:
    """Identify legacy layouts before upgrading the private copy of a verified installation."""
    if not (root / "plugin.json").is_file() or any((root / name).exists() for name in _OLD_ENTRIES):
        return True
    reader = _MetadataReader(None)
    manifest = reader.read_json(root / "plugin.json")
    extensions = manifest.get("extensions", {})
    if (manifest.get("$schema") != PLUGIN_SCHEMA or manifest.keys() - _METADATA - {"$schema", "extensions"}
            or not isinstance(extensions, dict) or not all(isinstance(v, dict) for v in extensions.values())):
        return True
    if not (root / "mcp.json").exists():
        return False
    try:
        mcp = reader.read_json(root / "mcp.json")
    except ValueError:
        return True
    servers = mcp.get("mcpServers")
    if (mcp.get("$schema") != MCP_SCHEMA or mcp.keys() != {"$schema", "mcpServers"}
            or not isinstance(servers, dict)):
        return True
    # The native reader can skip malformed or unsupported entries instead of rejecting
    # the package. Only keep a map verbatim if all its servers survived inspection.
    checked = plan if plan is not None else inspect_standard_plugin(root)
    return servers.keys() != checked["mcpServers"].keys()


def _manifest(raw: dict, plan: dict, dialect: PackageFormat) -> dict:
    original = plan["id"]
    name = portable_id(original)
    result = {"$schema": PLUGIN_SCHEMA, "name": name, "version": raw.get("version", plan["version"])}
    for key in ("description", "homepage", "repository", "license"):
        if isinstance(raw.get(key), str):
            result[key] = raw[key]
    author = raw.get("author")
    if isinstance(author, str):
        result["author"] = {"name": author}
    elif isinstance(author, dict):
        result["author"] = {k: v for k, v in author.items() if k in {"name", "email", "url"} and isinstance(v, str)}
    if isinstance(raw.get("keywords"), list):
        result["keywords"] = [v for v in raw["keywords"] if isinstance(v, str)]

    extensions = raw.get("extensions")
    extras = {k: v for k, v in extensions.items() if isinstance(v, dict)} if isinstance(extensions, dict) else {}
    if name != original:
        extras[IMPORT_EXTENSION] = {**extras.get(IMPORT_EXTENSION, {}), "originalName": original}
    product = dict(extras.pop("com.raccoon", {}))
    if dialect is not NATIVE:
        # Normalization must not activate UI contributions skipped during inspection.
        product.pop("ui", None)
    if dialect in (CLAUDE, CODEX):
        # A foreign manifest never authorized a native conversation header.
        product.pop("conversationHeader", None)
    interface = raw.get("interface")
    interface = interface if isinstance(interface, dict) else {}
    title = interface.get("displayName", raw.get("displayName"))
    if isinstance(title, str):
        product.setdefault("displayName", title)
    if isinstance(interface.get("shortDescription"), str):
        product.setdefault("description", interface["shortDescription"])
    if "requiredCapabilities" in plan:
        product["requiredCapabilities"] = plan["requiredCapabilities"]
    if product:
        extras["com.raccoon"] = product
    if extras:
        result["extensions"] = extras
    return result


def _relocate_skills(root: Path, plan: dict, entries: dict[str, Path]) -> list[dict]:
    skills = []
    approved = {s["path"] + "/SKILL.md" for s in plan["skills"]}
    # Custom skills roots can shadow an otherwise valid skills/<name> directory.
    # Do not let the native reader discover an entry that was never approved.
    for relative, path in entries.items():
        if (relative.startswith("skills/") and relative.endswith("/SKILL.md") and relative.count("/") == 2
                and relative not in approved and path.is_file()):
            path.unlink()
    for skill in plan["skills"]:
        name = _identifier(skill["name"], "skill")
        source = entries[skill["path"]]
        target = root / "skills" / name
        # Renaming a Skill changes invocation, references and grants. Reject, don't silently drop it.
        _skill_name((source / "SKILL.md").read_text(encoding="utf-8"), native_directory=name)
        if source != target:
            if target.exists() and not target.samefile(source):
                raise ValueError("CAPABILITY_UNAVAILABLE")
            target.parent.mkdir(mode=0o700, exist_ok=True)
            if target.exists():
                source.rename(target)  # Case-only change on a case-insensitive filesystem.
            elif plan["mcpServers"] or plan.get("slots"):
                # Server argv, scripts and icons may still refer to the original assets.
                # Stage outside the source even for a legacy skills/SKILL.md.
                with tempfile.TemporaryDirectory(dir=root) as temp:
                    copy = Path(temp) / "skill"
                    shutil.copytree(source, copy)
                    (source / "SKILL.md").unlink()
                    if not any(source.iterdir()) and source != target.parent:
                        source.rmdir()
                    copy.rename(target)
            elif source == target.parent:
                with tempfile.TemporaryDirectory(dir=root) as temp:
                    moved = source.rename(Path(temp) / "skill")
                    target.parent.mkdir(mode=0o700)
                    moved.rename(target)
            else:
                source.rename(target)
        skills.append({"name": name, "path": f"skills/{name}"})
    return skills


def _write(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _convert(root: Path, plan: dict) -> dict:
    entries = _package_entries(root)
    reader = _MetadataReader(None)
    raw, dialect = select_manifest(entries.keys(), lambda key: reader.read_json(entries[key]))
    manifest = _manifest(raw, plan, dialect)
    for key in _OLD_ENTRIES:
        if key in entries:
            entries[key].unlink()
            if "/" in key and not any(entries[key].parent.iterdir()):
                entries[key].parent.rmdir()
    skills = _relocate_skills(root, plan, entries)
    servers = {name: {"type": "stdio", **definition} for name, definition in plan["mcpServers"].items()}
    if servers:
        portable = {}
        for name, server in servers.items():
            command = server["command"]
            if command.startswith("${PLUGIN_ROOT}/"):
                command = "./" + command.split("/", 1)[1]
            portable[name] = {**server, "command": command}
        _write(root / "mcp.json", {"$schema": MCP_SCHEMA, "mcpServers": portable})
    else:
        (root / "mcp.json").unlink(missing_ok=True)
    _write(root / "plugin.json", manifest)

    expected = {**plan, "skills": skills, "mcpServers": servers}
    actual = inspect_standard_plugin(root)
    if actual["id"] != plan["id"]:
        actual = verify_alias(root, actual, plan["id"])
    if {**actual, "warnings": None} != {**expected, "warnings": None}:
        raise ValueError("CAPABILITY_UNAVAILABLE")
    return expected


def normalize_package(root: Path, plan: dict) -> dict:
    """Rewrite only a caller-owned private staging copy. Reinspect before publication."""
    try:
        if root.resolve(strict=True) != root or not root.is_dir():
            raise ValueError("INVALID_PACKAGE")
        if not needs_normalization(root, plan):
            return plan
        return _convert(root, plan)
    except (OSError, ValueError, RuntimeError, KeyError):
        raise ValueError("CAPABILITY_UNAVAILABLE") from None
