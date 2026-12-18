"""Native adapters for plugins installed in the same catalog as local packages.

The host supplies platform observations and verified downloads. Only first
import reads legacy switches. Every subsequent operation uses installed.json.
"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager, suppress
from copy import deepcopy
import json
from pathlib import Path
import re
import shutil
import stat
import tempfile
from typing import Any
from uuid import uuid4

from box_agent.resource_paths import bundled_resource_dir
from box_agent.tools.mcp_bootstrap import _atomic_write_json as _write
from .installed import _snapshot, _tree, builtin_change, builtin_state
from .standard_formats import PLUGIN_SCHEMA
from .standard_package import _identifier, inspect_standard_plugin

SKILLS = {
    "browser": ("browser-use",),
    "video": ("hyperframes-video", "hyperframes-video-director"),
    "computer-use": ("computer-use", "office-gui-basics"),
}
_BUNDLES = {
    "video": ("hyperframes-video", "video-plugin.json", {"plugin": "video", "skill": "hyperframes-video"}),
    "computer-use": ("desktop-control", "desktop-control-plugin.json", {"plugin": "desktop-control"}),
}
_OPERATIONS = {"install", "update", "rollback", "enable", "disable", "uninstall", "sync", "status"}


def _directory(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("OWNERSHIP_CHANGED")
    return True


def _read(path: Path) -> dict[str, Any]:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return {}
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 4 * 1024 * 1024:
        raise ValueError("OWNERSHIP_CHANGED")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("OWNERSHIP_CHANGED")
    return value


@contextmanager
def _video_runtime(home: Path, stage: object):
    """Commit the verified renderer and its Skill together. Reuse shared or cached runtimes."""
    if stage is None:
        yield
        return
    match = re.fullmatch(
        r"(hyperframes-runtime|[a-zA-Z0-9_-][a-zA-Z0-9._+-]*-[a-f0-9]{16})\.tmp-[0-9]+-[0-9]+",
        stage,
    ) if isinstance(stage, str) else None
    if not match:
        raise ValueError("INVALID_ARGUMENT")
    name = match[1]
    parent = home if name == "hyperframes-runtime" else home / "hyperframes-runtime"
    if not _directory(parent):
        raise ValueError("MISSING_DEPENDENCY")
    source, target = parent / stage, parent / name
    backup = parent / f".previous-{uuid4()}"
    if not _directory(source) or not _read(source / ".provision-complete").get("target"):
        raise ValueError("MISSING_DEPENDENCY")
    previous = _directory(target)
    if previous:
        # A pre-index runtime can share its parent with newer versioned
        # resources. Never replace unrelated files or a whole cache tree.
        if any(target.iterdir()) and not _read(target / ".provision-complete").get("target"):
            raise ValueError("OWNERSHIP_CHANGED")
        target.rename(backup)
    try:
        source.rename(target)
        yield
    except BaseException:
        if not source.exists() and target.exists():
            target.rename(source)
        if previous:
            backup.rename(target)
        raise
    if previous:
        # Publication succeeded. Cleanup cannot roll back only the Skill.
        with suppress(OSError):
            shutil.rmtree(backup)


def _driver_record(path: Path, record: dict[str, Any]) -> None:
    """The OS adapter verifies signed driver executables. Persist only private references."""
    if not isinstance(record, dict) or record.get("schemaVersion") != 1 or not record.get("active"):
        raise ValueError("INVALID_ARGUMENT")
    for key in ("active", "previous", "prepared"):
        if key not in record:
            continue
        ref = record[key]
        if not isinstance(ref, dict) or ref.get("scope") not in ("shared", "profile"):
            raise ValueError("INVALID_ARGUMENT")
        directory = ref.get("directory")
        match = re.fullmatch(
            r"([0-9]+\.[0-9]+\.[0-9]+)-(darwin|linux|win32)-(arm64|x64)-[a-f0-9-]+",
            directory,
        ) if isinstance(directory, str) else None
        if not match or match[1] != ref.get("version"):
            raise ValueError("INVALID_ARGUMENT")
        for digest in ("archiveSha256", "executableSha256"):
            if digest in ref and not re.fullmatch("[0-9a-f]{64}", str(ref[digest])):
                raise ValueError("INVALID_ARGUMENT")
    _write(path, record)


def _profile(home: Path) -> Path:
    if not home.is_absolute() or home.parent == home:
        raise ValueError("INVALID_ARGUMENT")
    for path in (home, home / "plugins"):
        if not _directory(path):
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
            _directory(path)
    return home.resolve(strict=True)


def _root(home: Path, component: str) -> Path:
    return home / "plugins/packages" / component / "root"


def _marker(source: Path, component: str) -> dict:
    _, name, expected = _BUNDLES[component]
    if not _directory(source):
        raise ValueError("MISSING_DEPENDENCY")
    marker = _read(source / name)
    if any(marker.get(key) != value for key, value in expected.items()):
        raise ValueError("OWNERSHIP_CHANGED")
    return marker


def _plan(root: Path, component: str) -> dict:
    plan = inspect_standard_plugin(root)
    if (plan["id"] != component or plan["mcpServers"] or plan.get("warnings")
            or any(skill["name"] not in SKILLS[component] for skill in plan["skills"])):
        raise ValueError("INVALID_PACKAGE")
    return plan


def _prepare(root: Path, component: str, source: Path | None = None, *,
             version: str | None = None, bundled: bool = True) -> dict:
    """Import only the known guides. Native commands never enter a portable package."""
    root.mkdir(mode=0o700)
    skills = root / "skills"
    extension = {"component": component}
    if source:
        marker = _marker(source, component)
        if isinstance(marker.get("archiveVersion"), str) and marker["archiveVersion"]:
            version = extension["archiveVersion"] = marker["archiveVersion"]
        if component == "video":
            skills.mkdir(mode=0o700)
            target = skills / source.name
        else:
            target = skills
        _tree(source, _snapshot(source), target)
        # Previous video bundles nested the director inside the main Skill.
        if component == "video":
            director = SKILLS["video"][1]
            if _directory(target / director):
                (target / director).rename(skills / director)
        _, marker_name, known = _BUNDLES[component]
        if not (marker.keys() - known.keys() - {"archiveVersion"}):
            (target / marker_name).unlink()
        for name in SKILLS[component]:
            guide = skills / name / "SKILL.md"
            if component == "video" and name != source.name and not guide.parent.exists():
                continue  # Older releases only supplied the primary guide.
            if not guide.is_file():
                raise ValueError("MISSING_DEPENDENCY")
            content = guide.read_bytes()
            if not content.strip():
                raise ValueError("INVALID_PACKAGE")
            if not content.startswith(b"---"):
                # Early internal archives contained plain Markdown only.
                guide.write_bytes(f"---\nname: {name}\ndescription: {name}\n---\n".encode() + content)
    elif component != "video" and bundled:
        # Slim runtimes may provide only the native capability. Downloaded
        # companion Skills are published by a later update in that case.
        for name in SKILLS[component]:
            directory = bundled_resource_dir("skills") / name
            if not (directory / "SKILL.md").is_file():
                continue
            skills.mkdir(mode=0o700, exist_ok=True)
            _tree(directory, _snapshot(directory), skills / name)
    try:
        version = _identifier(version, "version")
        if len(version) > 128:
            raise ValueError
    except ValueError:
        version = "1.0.0"
    _write(root / "plugin.json", {
        "$schema": PLUGIN_SCHEMA, "name": component, "version": version,
        "extensions": {"com.raccoon": extension},
    })
    return _plan(root, component)


def _legacy(home: Path, component: str, driver_ready: bool) -> tuple[bool, bool, Path | None] | None:
    """Read the old location once, and only when there is no catalog entry."""
    if component == "browser":
        _directory(home / "config")
        config = _read(home / "config/mcp.system.json")
        if config.get("browserPluginRemoved") is True:
            return False, True, None
        servers = config.get("mcpServers", {})
        if not isinstance(servers, dict):
            raise ValueError("OWNERSHIP_CHANGED")
        old = servers.get("playwright")
        if not isinstance(old, dict):
            return None
        enabled = old.get("raccoonEnabledPreference")
        return enabled if isinstance(enabled, bool) else old.get("disabled") is not True, False, None

    _directory(home / "plugins/skills")
    source = home / "plugins/skills" / _BUNDLES[component][0]
    exists = _directory(source)
    if component == "computer-use":
        _directory(home / component)
        old = _read(home / component / "settings.json")
        if old.get("uninstalled") is True:
            return False, True, None
        if not (old or exists or driver_ready or (home / component / "installation.json").is_file()):
            return None
        return old.get("enabled") is True, False, source if exists else None
    if not exists:
        return None
    _directory(home / "config")
    disabled = _read(home / "config/skill-settings.json").get("disabledSkillNames", [])
    if not isinstance(disabled, list) or not all(isinstance(key, str) for key in disabled):
        raise ValueError("OWNERSHIP_CHANGED")
    return not any(name in disabled for name in SKILLS[component]), False, source


def _current(home: Path, component: str, driver_ready: bool = False, bundled: bool = True) -> dict | None:
    existing = builtin_state(home, component)
    if existing is not None:
        return existing
    old = _legacy(home, component, driver_ready)
    if not old:
        return None
    enabled, removed, source = old
    with tempfile.TemporaryDirectory(dir=home / "plugins", prefix=".builtin-") as temp:
        stage = None if removed else Path(temp) / "root"
        try:
            original = _snapshot(source) if source else None
            plan = _prepare(stage, component, source, bundled=bundled) if stage else None
            with builtin_change(home, component, stage=stage, plan=plan, enabled=enabled,
                                remove=removed, receipt="") as row:
                if source and original != _snapshot(source):
                    raise ValueError("OWNERSHIP_CHANGED")
        except (ValueError, FileNotFoundError):
            # Another startup process may have completed this first import.
            current = builtin_state(home, component)
            if current is not None:
                return current
            raise
        # Never delete a changed source. Once published the old path is no
        # longer a source of truth, even if a previous client recreates it.
        if source:
            with suppress(OSError):
                if original == _snapshot(source):
                    source.rename(Path(temp) / "legacy")
                    source.parent.rmdir()  # Only an empty legacy container.
        return row


def migrate_builtins(home: Path) -> list[dict]:
    home = _profile(home)
    conflicts = []
    for component in SKILLS:
        try:
            _current(home, component)
        except (OSError, ValueError) as exc:
            if str(exc) == "RESOURCES_PENDING":
                raise
            conflicts.append({"id": component, "reason": "MIGRATION_CONFLICT"})
    return conflicts


def _browser(home: Path, request: dict, row: dict, config: dict) -> None:
    servers = config.setdefault("mcpServers", {})
    if not isinstance(servers, dict) or not isinstance(servers.get("playwright", {}), dict):
        raise ValueError("OWNERSHIP_CHANGED")
    config.pop("browserPluginRemoved", None)
    if row.get("removed"):
        # The Electron runtime is also used by HTML export and video.
        servers.pop("playwright", None)
    else:
        old = servers.get("playwright", {})
        launch = request.get("launch")
        if launch is not None and (
            not isinstance(launch, dict) or set(launch) != {"command", "args", "env"}
            or not isinstance(launch["command"], str) or not isinstance(launch["args"], list)
            or not all(isinstance(arg, str) for arg in launch["args"])
            or not isinstance(launch["env"], dict)
            or not all(isinstance(value, str) for value in launch["env"].values())
        ):
            raise ValueError("INVALID_ARGUMENT")
        available = request.get("available") is True and launch is not None
        if request["operation"] == "install" and not available:
            raise ValueError("MISSING_DEPENDENCY")
        if not isinstance(old.get("env", {}), dict):
            raise ValueError("OWNERSHIP_CHANGED")
        old.pop("raccoonEnabledPreference", None)
        servers["playwright"] = {
            **old, **(launch or {}),
            "description": "Built-in browser - Browser automation using the client Electron Chromium runtime. "
                           "Independent of the user-browser extension connector and its paused state.",
            "alwaysLoad": True,
            "env": {**old.get("env", {}), **(launch or {}).get("env", {})},
            "disabled": not (row["enabled"] and available),
            "connect_timeout": old.get("connect_timeout", 15),
            "execute_timeout": 45 if old.get("execute_timeout") in (None, 60) else old["execute_timeout"],
        }
    _write(home / "config/mcp.system.json", config)


def _restore(path: Path, old: dict | None) -> None:
    if old is None:
        path.unlink(missing_ok=True)
    else:
        _write(path, old)


def _adapt(home: Path, component: str, request: dict, row: dict, undo: ExitStack) -> None:
    if component == "browser":
        _directory(home / "config")
        path = home / "config/mcp.system.json"
    elif component == "computer-use" and (row.get("removed") or "record" in request):
        _directory(home / "computer-use")
        path = home / "computer-use/installation.json"
    else:
        return
    old = _read(path)
    previous = old if path.exists() else None
    if component == "browser":
        _browser(home, request, row, deepcopy(old))
    elif row.get("removed"):
        path.unlink(missing_ok=True)
    else:
        _driver_record(path, request["record"])
    undo.callback(_restore, path, previous)


def _status(home: Path, component: str, row: dict | None) -> dict[str, Any]:
    row = row or {}
    installed = bool(row and not row.get("removed") and row.get("state") != "unavailable")
    result = {
        "success": True, "installed": installed, "enabled": installed and row["enabled"],
        "removed": row.get("removed", False), "skills": [],
    }
    for field in ("state", "reason", "version"):
        if field in row:
            result[field] = row[field]
    if installed:
        root = _root(home, component)
        plan = row["plan"]
        result["skills"] = [
            {"name": skill["name"], "path": str(root / skill["path"] / "SKILL.md")}
            for skill in plan["skills"]
            if _directory(root / "skills") and _directory(root / skill["path"])
            and (root / skill["path"] / "SKILL.md").is_file()
            and not (root / skill["path"] / "SKILL.md").is_symlink()
        ]
        if component == "computer-use":
            _directory(home / component)
            legacy = _read(home / component / "settings.json")
            if isinstance(legacy.get("directory"), str):
                result["directory"] = legacy["directory"]
        if component == "video" and _directory(root):
            extension = _read(root / "plugin.json").get("extensions", {}).get("com.raccoon", {})
            if "archiveVersion" in extension:
                result["archiveVersion"] = extension["archiveVersion"]
    if component == "browser":
        _directory(home / "config")
        entry = _read(home / "config/mcp.system.json").get("mcpServers", {}).get("playwright")
        result["mcpEnabled"] = bool(result["enabled"] and entry and entry.get("disabled") is not True)
    return result


def _stage(home: Path, component: str, name: object) -> Path:
    prefix = ".video-" if component == "video" else ".cua-skills-"
    if not isinstance(name, str) or not re.fullmatch(re.escape(prefix) + r"[a-zA-Z0-9]{6}", name):
        raise ValueError("INVALID_ARGUMENT")
    directory = home / "plugins" / name
    if not _directory(directory):
        raise ValueError("INVALID_ARGUMENT")
    return directory


def manage_component(home: Path, request: dict[str, Any]) -> dict[str, Any]:
    """Adapt verified native resources to the common publication transaction."""
    component, op = request.get("id"), request.get("operation")
    if not isinstance(component, str) or component not in SKILLS or not isinstance(op, str) or op not in _OPERATIONS:
        raise ValueError("INVALID_ARGUMENT")
    if op == "uninstall" and request.get("busy") is not False:
        raise ValueError("RESOURCES_PENDING")
    if "stage" in request and (component == "browser" or op not in ("install", "update", "rollback")):
        raise ValueError("INVALID_ARGUMENT")
    if "runtimeStage" in request and (component != "video" or op != "install" or "stage" not in request):
        raise ValueError("INVALID_ARGUMENT")
    if "record" in request and (component != "computer-use" or op not in ("install", "update")
                                or request.get("driverReady") is not True):
        raise ValueError("INVALID_ARGUMENT")
    if op == "rollback" and (component != "video" or not isinstance(request.get("receipt"), str)):
        raise ValueError("INVALID_ARGUMENT")
    home = _profile(home)
    staging = _stage(home, component, request["stage"]) if "stage" in request else None
    bundled = request.get("bundledSkills") is not False
    ready = request.get("driverReady") is True
    current = _current(home, component, ready and op in ("sync", "status", "enable", "disable"), bundled)
    removed = bool(current and current.get("removed"))
    unavailable = bool(current and current.get("state") == "unavailable")
    installed = bool(current and not removed and not unavailable)
    if op == "status" or (op == "sync" and component != "browser"):
        return _status(home, component, current)
    if op == "sync" and (removed or unavailable):
        # A downgraded client can re-create the old MCP adapter.
        _directory(home / "config")
        config = _read(home / "config/mcp.system.json")
        if "playwright" in config.get("mcpServers", {}):
            _browser(home, request, {"removed": True}, config)
        return _status(home, component, current)
    if removed and op not in ("install", "uninstall"):
        raise ValueError("MISSING_DEPENDENCY")
    if component == "video":
        if op in ("install", "update", "rollback") and "stage" not in request:
            raise ValueError("INVALID_ARGUMENT")
        if op == "update" and (not installed or not current["enabled"]):
            raise ValueError("RESOURCES_PENDING")
    elif component == "computer-use" and op in ("install", "update"):
        if "stage" not in request and (not ready or (op == "update" and "record" not in request)):
            raise ValueError("MISSING_DEPENDENCY")
    elif component == "browser" and op == "update":
        raise ValueError("INVALID_ARGUMENT")

    change: dict[str, Any] = {"remove": op == "uninstall"}
    if op in ("enable", "disable"):
        change["enabled"] = op == "enable"
    elif (op == "install" and component != "computer-use") or (op == "sync" and not installed):
        change["enabled"] = True

    with ExitStack() as work:
        if staging:
            previous = staging / "previous"
            if op == "rollback":
                if not _directory(previous) or not current or current.get("digest") != request["receipt"]:
                    raise ValueError("OWNERSHIP_CHANGED")
                change.update(stage=previous, plan=_plan(previous, component), receipt=request["receipt"])
            else:
                stage = staging / "root"
                source = staging / _BUNDLES[component][0]
                change.update(stage=stage, plan=_prepare(stage, component, source))
                if op == "update" and component == "video":
                    change.update(backup=previous, receipt=current["digest"])
        elif not installed and op != "uninstall" and not (unavailable and op == "disable"):
            if component == "video" or (component == "computer-use" and not ready):
                raise ValueError("MISSING_DEPENDENCY")
            folder = Path(work.enter_context(tempfile.TemporaryDirectory(dir=home / "plugins", prefix=".builtin-")))
            stage = folder / "root"
            plan = _prepare(stage, component, version=request.get("version"), bundled=bundled)
            change.update(stage=stage, plan=plan)
            if not removed:
                change["receipt"] = current["digest"] if current else ""
        with ExitStack() as undo:
            with builtin_change(home, component, **change) as row:
                with _video_runtime(home, request.get("runtimeStage")):
                    _adapt(home, component, request, row, undo)
            undo.pop_all()
    result = _status(home, component, row)
    if component == "video" and op == "update":
        result["receipt"] = row["digest"]
    return result
