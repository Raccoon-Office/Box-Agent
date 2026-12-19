"""Import local desktop packages once, without importing account data or grants."""
from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from . import installed
from .standard_package import _unique_mapping


_SCOPE = re.compile("[0-9a-f]{32}")
_SLOT = re.compile("p-[a-zA-Z0-9]{6}")
_MAX_BYTES = (1 << 20) + 64 * 128  # Desktop withdrawal ledger limit.


def _read_json(path: Path):
    info = path.lstat()
    if not installed._regular(info) or info.st_size > _MAX_BYTES:
        raise ValueError("INVALID_PACKAGE")
    return json.loads(installed._read(path, installed._stamp(info)), object_pairs_hook=_unique_mapping)


def _local_rows(scope: Path, local_scope: str | None) -> list[dict] | None:
    # Desktop hashes [owner, target] per ledger. A receipt from one entry can
    # identify its never-enabled siblings. A bare activation also exists on cloud.
    try:
        rows = _read_json(installed._directory(scope) / "ledger.json")
    except FileNotFoundError:
        return []
    except OSError:
        # A temporarily unreadable ledger is not an empty migration.
        return None
    except (ValueError, RuntimeError):
        return []
    if not isinstance(rows, list) or len(rows) > 64 or not all(isinstance(r, dict) for r in rows):
        return []
    local = scope.name == local_scope
    for row in rows:
        receipt = row.get("receipt", {})
        if ("installationId" in row or not isinstance(receipt, dict)
                or receipt.keys() & {"cloud", "principal", "files", "serversRevision", "publication"}):
            return []
        digest = receipt.get("digest")
        if row.get("limited") is True or (isinstance(digest, str) and installed._DIGEST.fullmatch(digest)):
            local = True
    return rows if local or not rows else None


def _import(home: Path, scope: Path, row: dict) -> None:
    slot = row.get("slot")
    if (not isinstance(slot, str) or not _SLOT.fullmatch(slot)
            or row.get("phase") not in ("installed", "active", "withdrawn", "changing")
            or "dataMove" in row):
        raise ValueError("INVALID_PACKAGE")
    plan = row["plan"]
    if "slotsWithAuxPane" in row:
        if "slots" in plan:
            raise ValueError("INVALID_PACKAGE")
        plan = {**plan, "slots": row["slotsWithAuxPane"]}
    digest = row["digest"]
    try:
        root = installed._directory(scope / slot) / "root"
        installed._directory(root)
    except FileNotFoundError:
        installed.record_missing(home, plan, digest)
        return
    # Re-inspect declarations including any previous "install available parts"
    # selection. install() copies the exact verified bytes with a fresh data/
    # and no activation. Never look inside the old account's data/ directory.
    limited = row.get("limited") is True
    installed._verify(root, {"plan": plan, "digest": digest, "limited": limited})
    installed.install(home, root, digest, servers=list(plan["mcpServers"]) if limited else None)


def _checkpoint(path: Path) -> dict | None:
    try:
        state = _read_json(path)
        if (not isinstance(state, dict)
                or not all(isinstance(state[k], list) for k in ("pending", "seen"))
                or not all(isinstance(s, str) and _SCOPE.fullmatch(s) for s in state["pending"])
                or not all(installed._name(s) for s in state["seen"])
                or not isinstance(state["conflicts"], dict)):
            raise ValueError
        for key, version in state["conflicts"].items():
            installed._name(key)
            installed._name(version)
        return state
    except FileNotFoundError:
        return {}
    except (KeyError, OSError, ValueError, RuntimeError):
        # Treating a broken checkpoint as a fresh install would resurrect removals.
        logging.getLogger(__name__).warning("Skipping plugin migration: unreadable checkpoint")
        return None


def migrate_legacy(home: Path, legacy: Path, *, local_scope: str | None = None) -> list[dict]:
    """Return only unresolved import conflicts. A new installation always wins.

    local_scope is the desktop's old local directory name, never a catalog key.
    Retry only unresolved ledgers. Completed sources stay retired even after
    an explicit uninstall.
    """
    from box_agent.tools.mcp_bootstrap import _atomic_write_json

    try:
        installed._directory(legacy)
    except (OSError, ValueError, RuntimeError):
        return []
    marker = home / "plugins" / "legacy-import.json"
    with installed.catalog_lock(home, name=".migration.lock"):
        state = _checkpoint(marker)
        if state is None:
            return []
        pending = set(state.get("pending", []))
        if not state:
            try:
                scopes = sorted(p for p in legacy.iterdir() if _SCOPE.fullmatch(p.name))
            except OSError:
                logging.getLogger(__name__).warning("Skipping plugin migration: unreadable legacy folder")
                return []
        else:
            # A previously busy ledger can become readable without a login change.
            scopes = [legacy / name for name in sorted(pending)]
            pending.clear()

        seen = set(state.get("seen", []))
        conflicts = dict(state.get("conflicts", {}))
        current = {name.casefold() for name in installed._load(home)} if scopes or conflicts else set()
        conflicts = {name: v for name, v in conflicts.items() if name.casefold() not in current}
        candidates = {}
        for scope in scopes:
            rows = _local_rows(scope, local_scope)
            if rows is None:
                pending.add(scope.name)
                continue
            for row in rows:
                plan = row.get("plan")
                if not isinstance(plan, dict):
                    continue
                try:
                    key = installed._name(plan.get("id")).casefold()
                    installed._name(plan.get("version"))
                except ValueError:
                    continue
                if key not in current and key not in seen:
                    candidates.setdefault(key, []).append((scope, row))

        for key, matches in candidates.items():
            scope, row = matches[0]
            try:
                if len(matches) != 1:
                    raise ValueError("NAME_CONFLICT")
                _import(home, scope, row)
            except (ValueError, OSError, RuntimeError, KeyError, TypeError) as exc:
                if str(exc) == "RESOURCES_PENDING":
                    raise
                conflicts[row["plan"]["id"]] = row["plan"]["version"]
        # Once every scope is resolved, the marker needs no history of deleted IDs.
        completed = sorted(seen | candidates.keys() | current) if pending else []
        result = {"pending": sorted(pending), "seen": completed, "conflicts": conflicts}
        if result != state:
            _atomic_write_json(marker, result)
        return [{"id": name, "version": version, "state": "unavailable",
                 "enabled": False, "reason": "MIGRATION_CONFLICT"}
                for name, version in conflicts.items()]
