"""Local marketplace selection and read-only diagnostics for standard plugins."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys

from .installed import _read, _regular, _stamp
from .standard_formats import CLAUDE, CODEX, NATIVE, matches_identity
from .standard_package import (
    _identifier, _invalid_constant, _is_link, _portable_component, _unique_mapping, header_declaration,
)


_MARKETS = (".agents/plugins/marketplace.json", ".claude-plugin/marketplace.json")
_WINDOWS_SUFFIXES = (".exe", ".com", ".cmd", ".bat", ".ps1")


def _physical(path: Path, directory: bool, device: int) -> os.stat_result:
    info = path.lstat()
    valid = stat.S_ISDIR(info.st_mode) and not _is_link(info) if directory else _regular(info)
    if not valid or info.st_dev != device or path.resolve(strict=True) != path:
        raise ValueError("INVALID_PACKAGE")
    return info


def _trace(root: Path, parts: list[str], *, directory: bool = False) -> list[tuple[Path, os.stat_result]]:
    """Check each ancestor before looking below it, including Windows reparse points."""
    device = root.lstat().st_dev
    chain = []
    path = root
    for index, part in enumerate(parts):
        path /= part
        try:
            info = _physical(path, directory or index < len(parts) - 1, device)
        except FileNotFoundError:
            return []
        chain.append((path, info))
    return chain


def _metadata(path: Path, before: os.stat_result) -> dict:
    if before.st_size > 256 * 1024:
        raise ValueError("INVALID_PACKAGE")
    raw = _read(path, _stamp(before))
    value = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique_mapping, parse_constant=_invalid_constant)
    if not isinstance(value, dict):
        raise ValueError("INVALID_PACKAGE")
    return value


def _local_parts(value: object) -> list[str]:
    if isinstance(value, dict) and value.get("source") == "local":
        value = value.get("path")
    if not isinstance(value, str) or value.startswith("/"):
        return []
    parts = [part for part in value.split("/") if part not in {"", "."}]
    if not all(len(p) <= 200 and _portable_component(p) for p in parts):
        return []
    if len(parts) > 16:
        raise ValueError("INVALID_PACKAGE")
    return parts


def _check_standalone(source: Path) -> None:
    skill = _trace(source, ["SKILL.md"])
    if _trace(source, ["plugin.json"]):
        return
    # The inspector, not the marketplace, chooses the supported dialect.
    with os.scandir(source) as entries:
        for count, entry in enumerate(entries, start=2):
            if count > 2048:
                raise ValueError("INVALID_PACKAGE")
            name = entry.name
            if (name.startswith(".") and name.endswith("-plugin") and _portable_component(name)
                    and _trace(source, [name, "plugin.json"])):
                return
    raise ValueError("SKILL_DIRECTORY" if skill else "INVALID_PACKAGE")


def _candidates(source: Path) -> list[dict[str, str]]:
    if not source.is_absolute() or source == source.parent:
        raise ValueError("INVALID_PACKAGE")
    base = _physical(source, True, source.parent.stat().st_dev)
    records = [(source, base)]
    choices: dict[str, tuple[str, Path, int]] = {}
    # A physical ancestor of any other candidate cannot be copied as a package.
    ancestors = set()
    locations = set()
    remaining = 256
    for catalog in _MARKETS:
        chain = _trace(source, catalog.split("/"))
        if not chain:
            continue
        records.extend(chain)
        plugins = _metadata(*chain[-1]).get("plugins")
        if not isinstance(plugins, list) or len(plugins) > remaining:
            raise ValueError("INVALID_PACKAGE")
        remaining -= len(plugins)
        for plugin in plugins:
            if not isinstance(plugin, dict) or not (parts := _local_parts(plugin.get("source"))):
                continue
            name = _identifier(plugin.get("name"), "marketplace name")
            if len(name) > 128:
                raise ValueError("INVALID_PACKAGE")
            dirs = _trace(source, parts, directory=True)
            if not dirs:
                continue
            records.extend(dirs)
            path, info = dirs[-1]
            key = name.casefold()
            if key in choices:
                if choices[key][1] != path:
                    raise ValueError("INVALID_PACKAGE")
                continue
            if info.st_ino in locations:
                raise ValueError("INVALID_PACKAGE")
            choices[key] = name, path, info.st_ino
            locations.add(info.st_ino)
            ancestors.update(parent.st_ino for _, parent in dirs[:-1])

    if len(records) == 1:
        _check_standalone(source)
        choices[source.name] = source.name, source, base.st_ino

    # The native chooser and installer run in separate processes. Pin the complete
    # set of paths, including siblings that could move into the selected package.
    snapshot = hashlib.sha256()
    for path, before in records:
        stamp = _stamp(before)
        if _stamp(_physical(path, stat.S_ISDIR(before.st_mode), base.st_dev)) != stamp:
            raise ValueError("INVALID_PACKAGE")
        snapshot.update(json.dumps([str(path), stamp]).encode())
    revision = snapshot.hexdigest()
    options = [
        {"name": name, "path": str(path), "revision": revision}
        for name, path, inode in choices.values() if inode not in ancestors
    ]
    if not options:
        raise ValueError("NO_LOCAL_PACKAGES")
    return options


def local_package_choices(source: Path) -> list[dict[str, str]]:
    """Return local choices with opaque revisions to recheck after each prompt."""
    try:
        return _candidates(source)
    except (ValueError, OSError, RuntimeError) as exc:
        if isinstance(exc, ValueError) and str(exc) in {"SKILL_DIRECTORY", "NO_LOCAL_PACKAGES"}:
            raise
        raise ValueError("INVALID_PACKAGE") from None


def _executable(path: Path, *, packaged: bool = False) -> bool:
    if sys.platform == "win32" and path.suffix.lower() not in _WINDOWS_SUFFIXES:
        return False
    try:
        if packaged and path.resolve(strict=True) != path:
            return False
        info = path.stat()
        return stat.S_ISREG(info.st_mode) and info.st_size > 0 and os.access(path, os.X_OK)
    except (OSError, RuntimeError):
        return False


def _available(command: str, root: Path, search_path: str) -> bool:
    if command.startswith("${PLUGIN_ROOT}/"):
        parts = command.split("/")[1:]
        if not all(_portable_component(part) for part in parts):
            raise ValueError("INVALID_PACKAGE")
        return _executable(root.joinpath(*parts), packaged=True)
    try:
        _identifier(command, "command")
    except ValueError:
        raise ValueError("INVALID_PACKAGE") from None
    suffixes = ("", *_WINDOWS_SUFFIXES) if sys.platform == "win32" else ("",)
    return any(
        _executable(directory / (command + suffix))
        for directory in dict.fromkeys(map(Path, search_path.split(os.pathsep))) if directory.is_absolute()
        for suffix in suffixes
    )


def compatibility(plan: dict, root: Path, search_path: str | None, reserved: list[str]) -> dict:
    """Report dependencies without executing package commands or searching the working directory."""
    from box_agent.tools.mcp_sources import _PLUGIN_RESERVED_NAMES

    protected = {n.casefold() for n in (*reserved, *_PLUGIN_RESERVED_NAMES)}
    servers, missing, restricted = [], [], []
    for name, server in plan["mcpServers"].items():
        if any(key.upper() == "PATH" for key in server.get("env", {})):
            raise ValueError("INVALID_PACKAGE")
        command = server["command"]
        if name.casefold() in protected:
            restricted.append(name)
        elif search_path is None or _available(command, root, search_path):
            servers.append(name)
        else:
            missing.append({"server": name, "command": command.split("/", 1)[0]})
    return {
        "id": plan["id"], "version": plan["version"],
        "skills": [skill["name"] for skill in plan["skills"]],
        "servers": servers, "missing": missing, "warnings": plan.get("warnings", []),
        **({"reserved": restricted} if restricted else {}),
        "unchecked": search_path is None and bool(servers),
        "blocked": bool(plan.get("requiredCapabilities")) or not (plan["skills"] or servers),
    }


def _copy_text(limit: int, *values: object) -> str | None:
    for value in values:
        if (isinstance(value, str) and value.strip() and len(value) <= limit
                and not re.search(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff\u202a-\u202e\u2066-\u2069]", value)):
            return value.strip()
    return None


def _object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def presentation(root: Path, plan: dict) -> dict:
    """Optional copy from the winning manifest only. Lab validates the header before rendering."""
    try:
        _physical(root, True, root.lstat().st_dev)
        for dialect in (NATIVE, CODEX, CLAUDE):
            if chain := _trace(root, dialect.manifest_path.split("/")):
                manifest = _metadata(*chain[-1])
                break
        else:
            return {}
    except (ValueError, OSError, RuntimeError):
        return {}
    if not matches_identity(manifest, plan.get("id")):
        return {}
    extension = _object(_object(manifest.get("extensions")).get("com.raccoon"))
    interface = _object(manifest.get("interface"))
    header = header_declaration(extension) if dialect is NATIVE else {}
    composer = next((s["title"] for s in plan.get("slots", []) if s["type"] == "composer_toggle"), None)
    title = _copy_text(128, extension.get("displayName"), interface.get("displayName"),
                       manifest.get("displayName"), header.get("title"), composer)
    description = _copy_text(512, extension.get("description"), interface.get("shortDescription"),
                             manifest.get("description"))
    result = {}
    if title:
        result["displayName"] = title
    if description:
        result["description"] = description
    if header and len(json.dumps(header)) <= 32768:
        result["header"] = header
    return result
