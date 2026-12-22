"""Desktop-owned prompts, Agent-owned operations. Never expose write commands as model tools."""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any

from box_agent.user_paths import configured_box_agent_home

from .install_preview import compatibility, local_package_choices, presentation
from .installed import install, list_installed, preview_install, set_enabled, uninstall, upgrade_installed

_ERRORS = {
    "INVALID_PACKAGE", "SKILL_DIRECTORY", "NO_LOCAL_PACKAGES", "MISSING_DEPENDENCY",
    "INVALID_ARGUMENT", "RUNTIME_UNAVAILABLE", "CAPABILITY_UNAVAILABLE", "LIMIT_EXCEEDED",
    "NAME_CONFLICT", "DISABLE_FIRST", "OWNERSHIP_CHANGED", "RESOURCES_PENDING",
    "SERVER_FAILED", "UNAUTHORIZED", "PACKAGE_MISSING", "PACKAGE_CHANGED", "MIGRATION_CONFLICT",
}


def _root(home: Path, name: str) -> Path:
    return home / "plugins" / "packages" / name / "root"


def _ticket(row: dict) -> str:
    # Identical files can grant different server subsets after a reinstall.
    approved = [row.get("source", "extension"), row["digest"], row["plan"]]
    return hashlib.sha256(json.dumps(approved, sort_keys=True).encode()).hexdigest()


def _public(home: Path, row: dict) -> dict:
    """The desktop receives references, not program arguments, environment, or plugin data."""
    plan = row["plan"]
    root = _root(home, row["id"])
    result = {key: row[key] for key in (
        "id", "version", "state", "reason", "enabled", "activation",
    ) if key in row}
    result["source"] = row.get("source", "extension")
    result["digest"] = _ticket(row)
    result["skills"] = [{"name": s["name"], "path": str(root / s["path"] / "SKILL.md")}
                        for s in plan["skills"]]
    result["servers"] = list(plan["mcpServers"])
    result["slots"] = plan.get("slots", [])
    if row["state"] != "unavailable":
        try:
            result.update(presentation(root, plan))
        except (ValueError, OSError):
            pass  # Presentation metadata is optional and cannot block withdrawal.
    return result


def catalog(home: Path, *, enabled_only: bool = False) -> list[dict]:
    return [_public(home, row) for row in list_installed(home) if not enabled_only or row["enabled"]]


def _report(plan: dict, root: Path, request: dict) -> dict:
    search = request.get("searchPath")
    reserved = request.get("reserved", [])
    if (not isinstance(reserved, list) or not all(isinstance(name, str) for name in reserved)
            or (search is not None and not isinstance(search, str))):
        raise ValueError("INVALID_ARGUMENT")
    report = compatibility(plan, root, search, reserved)
    if report["unchecked"]:
        raise ValueError("RUNTIME_UNAVAILABLE")
    return report


def _select(home: Path, request: dict) -> dict:
    # The first desktop build sent the selected directory as "source".
    path = request.get("folder", request.get("source"))
    if not isinstance(path, str) or not Path(path).is_absolute():
        raise ValueError("INVALID_ARGUMENT")
    source = Path(path)
    if source.resolve(strict=True) != source or source.is_relative_to(home) or home.is_relative_to(source):
        raise ValueError("INVALID_PACKAGE")
    # Never accept the desktop profile, including its historical private installation copies.
    user_data = request.get("userData")
    if user_data and (source.is_relative_to(user_data) or Path(user_data).is_relative_to(source)):
        raise ValueError("INVALID_PACKAGE")
    choices = local_package_choices(source)
    if not choices:
        raise ValueError("NO_LOCAL_PACKAGES")
    if "selection" not in request and (len(choices) != 1 or choices[0]["path"] != str(source)):
        return {"choices": choices}
    selected = request.get("selection", choices[0])
    if selected not in choices:
        raise ValueError("OWNERSHIP_CHANGED")
    directory = Path(selected["path"])
    activate = request.get("activate", False)
    if type(activate) is not bool:
        raise ValueError("INVALID_ARGUMENT")
    inspected = preview_install(home, directory)
    plan = inspected["plan"]
    report = _report(plan, directory, request)
    previous = next((r for r in list_installed(home) if r["id"].casefold() == plan["id"].casefold()), None)
    if previous:
        if previous.get("source") == "builtin" or previous["id"] != plan["id"]:
            raise ValueError("NAME_CONFLICT")
        if previous["enabled"] and not activate:
            raise ValueError("DISABLE_FIRST")
        old = previous["plan"]
        report["previous"] = {
            "version": old["version"], "limited": previous.get("limited", False),
            "skills": [s["name"] for s in old["skills"]], "servers": list(old["mcpServers"]),
            "slots": old.get("slots", []),
        }
        report["slots"] = plan.get("slots", [])
    # Re-run selection, dependency checks and inspection after the user has reviewed the preview.
    # Bind even a reduced install to the exact subset and old installation that was shown.
    approved = [selected, inspected["digest"], previous and _ticket(previous), report]
    if activate:
        approved.extend([activate, previous and previous["activation"]])
    ticket = hashlib.sha256(json.dumps(approved, sort_keys=True).encode()).hexdigest()
    if request["action"] == "preview":
        preview = {"selection": selected, "report": report, "ticket": ticket}
        if activate and previous and previous["enabled"]:
            preview["replacing"] = _public(home, previous)
        return preview
    if request.get("ticket") != ticket:
        raise ValueError("OWNERSHIP_CHANGED")
    if activate and request.get("confirmed") is not True:
        raise ValueError("UNAUTHORIZED")
    choice = request.get("choice")
    if report["blocked"]:
        raise ValueError("CAPABILITY_UNAVAILABLE")
    if choice not in ("install", "available") or (
        choice == "available" and not (report["missing"] or report.get("reserved"))
    ):
        raise ValueError("INVALID_ARGUMENT")
    if report.get("reserved") and choice != "available":
        raise ValueError("NAME_CONFLICT")
    if activate and report["missing"] and choice != "available":
        raise ValueError("MISSING_DEPENDENCY")
    return _public(home, install(
        home, directory, inspected["digest"],
        servers=report["servers"] if choice == "available" else None,
        activate=activate, previous_activation=previous and previous["activation"],
        replace_digest=previous["digest"] if previous else None,
        expected_plan=previous["plan"] if previous else None,
    ))


def _native(home: Path, request: dict[str, Any]) -> dict:
    """Bind the common lifecycle request to trusted OS resources, never to a supplied package."""
    from .desktop_components import manage_component

    action = request["action"]
    if "folder" in request or "selection" in request or "operation" in request:
        raise ValueError("INVALID_ARGUMENT")
    if action == "setEnabled":
        if type(request.get("enabled")) is not bool:
            raise ValueError("INVALID_ARGUMENT")
        operation = "enable" if request["enabled"] else "disable"
    elif action in ("install", "uninstall", "status", "sync", "update", "rollback"):
        operation = action
    else:
        raise ValueError("INVALID_ARGUMENT")
    result = manage_component(home, {**request, "operation": operation})
    if result["installed"]:
        result.setdefault("state", "enabled" if result["enabled"] else "installed")
    return {"id": request["id"], "source": "builtin", **result}


def manage(home: Path, request: dict[str, Any]) -> dict:
    """Serve one profile-wide catalog. Source is assigned by the installer, never the manifest."""
    action = request.get("action")
    if action == "list":
        from .desktop_components import migrate_builtins
        upgrade_installed(home)
        conflicts = [
            {"version": "unknown", "enabled": False, "state": "unavailable", "source": "builtin", **item}
            for item in migrate_builtins(home)
        ]
        if request.get("userData"):
            from .legacy_installations import migrate_legacy
            legacy = Path(request["userData"]) / "standard-plugins"
            if not legacy.is_absolute() or legacy.resolve() != legacy:
                raise ValueError("INVALID_ARGUMENT")
            conflicts.extend(
                {**item, "source": "extension"}
                for item in migrate_legacy(home, legacy, local_scope=request.get("localScope"))
            )
        rows = catalog(home)
        names = {r["id"].casefold() for r in rows}
        return {"items": rows, "conflicts": [
            r for r in conflicts if r["id"].casefold() not in names
        ]}
    if request.get("source") == "builtin":
        return _native(home, request)
    if (action not in ("preview", "install") or "folder" in request) and request.get("source") not in (
        None, "extension"
    ):
        raise ValueError("INVALID_ARGUMENT")
    if action == "status":
        row = next((r for r in list_installed(home) if r["id"] == request.get("id")), None)
        if not row:
            return {"success": True, "installed": False, "enabled": False}
        return {"success": True, "installed": True, **_public(home, row)}
    if action in ("preview", "install"):
        return _select(home, request)
    if action not in ("check", "setEnabled", "uninstall"):
        raise ValueError("INVALID_ARGUMENT")
    row = next((r for r in list_installed(home) if r["id"] == request.get("id")), None)
    if (row is None or row.get("source") == "builtin" or _ticket(row) != request.get("digest")
            or row.get("activation") != request.get("activation")):
        raise ValueError("OWNERSHIP_CHANGED")
    if action == "uninstall":
        if request.get("confirmed") is not True:
            raise ValueError("UNAUTHORIZED")
        uninstall(home, row["id"], row["digest"], expected_plan=row["plan"])
        return {"success": True}
    if action == "check" or request.get("enabled") is True:
        if row["state"] == "unavailable":
            raise ValueError(row.get("reason", "PACKAGE_MISSING"))
        report = _report(row["plan"], _root(home, row["id"]), request)
        if action == "check":
            return report
        if request.get("confirmed") is not True:
            raise ValueError("UNAUTHORIZED")
        if report.get("reserved"):
            raise ValueError("NAME_CONFLICT")
        if report["missing"]:
            raise ValueError("MISSING_DEPENDENCY")
        if report["blocked"]:
            raise ValueError("CAPABILITY_UNAVAILABLE")
    if type(request.get("enabled")) is not bool:
        raise ValueError("INVALID_ARGUMENT")
    return _public(home, set_enabled(
        home, row["id"], request["enabled"], row["digest"], activation=row.get("activation"),
        expected_plan=row["plan"],
    ))


def main() -> None:
    """One bounded request on stdin. No raw exceptions or file contents over the transport."""
    try:
        data = sys.stdin.buffer.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            raise ValueError("LIMIT_EXCEEDED")
        request = json.loads(data.decode("utf-8"))
        home = configured_box_agent_home()
        if not home or not isinstance(request, dict):
            raise ValueError("INVALID_ARGUMENT")
        response = {"ok": True, "result": manage(home, request)}
    except (ValueError, OSError, TypeError, KeyError, RuntimeError) as error:
        reason = str(error)
        response = {"ok": False, "error": reason if reason in _ERRORS else "OPERATION_FAILED"}
    sys.stdout.buffer.write((json.dumps(response, ensure_ascii=True) + "\n").encode())
