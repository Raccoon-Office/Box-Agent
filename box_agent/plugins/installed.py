"""One local catalog for bundled and external plugins per Agent profile.

Management code is synchronous: the caller runs it off the event loop. The
catalog is the only activation record. Readers neither repair nor activate
packages; an interrupted replacement can only leave a disabled package.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import tempfile
import time
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO, NamedTuple
from uuid import UUID, uuid4

from .standard_package import (
    _identifier, _is_link, _portable_component, _unique_mapping, inspect_standard_plugin, projected_standard_package,
)

BUILTIN_IDS = frozenset({"browser", "video", "computer-use"})
_MAX_INDEX = 1 << 20
_DIGEST = re.compile(r"[0-9a-f]{64}")


def _name(value: object) -> str:
    try:
        name = _identifier(value, "plugin")
    except ValueError:
        raise ValueError("INVALID_ARGUMENT") from None
    if len(name) > 128:
        raise ValueError("INVALID_ARGUMENT")
    return name


def _directory(path: Path, *, create: bool = False) -> Path:
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if _is_link(info) or not stat.S_ISDIR(info.st_mode) or path.resolve(strict=True) != path:
        raise ValueError("OWNERSHIP_CHANGED")
    return path


def _package(home: Path, name: str, *, create: bool = False) -> Path:
    packages = _directory(home / "plugins" / "packages", create=create)
    return _directory(packages / _name(name), create=create)


def _regular(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not _is_link(info)


class _Stamp(NamedTuple):
    device: int
    inode: int
    ctime: int
    mtime: int
    size: int
    mode: int
    links: int


def _stamp(info: os.stat_result) -> _Stamp:
    return _Stamp(info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns,
                  info.st_size, info.st_mode, info.st_nlink)


def _open_binary(path: Path) -> BinaryIO:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    return os.fdopen(os.open(path, flags), "rb")


def _read(path: Path, stamp: _Stamp) -> bytes:
    with _open_binary(path) as stream:
        info = os.fstat(stream.fileno())
        # Windows lstat can report creation time as ctime while fstat reports
        # change time. Compare both reads against the same handle's ctime.
        if os.name == "nt" and stamp.ctime == getattr(info, "st_birthtime_ns", None):
            stamp = stamp._replace(ctime=info.st_ctime_ns)
        if not _regular(info) or _stamp(info) != stamp:
            raise ValueError("OWNERSHIP_CHANGED")
        return _read_stable(stream, stamp)


def _read_stable(stream: BinaryIO, stamp: _Stamp) -> bytes:
    content = stream.read(stamp.size + 1)
    if len(content) != stamp.size or _stamp(os.fstat(stream.fileno())) != stamp:
        raise ValueError("OWNERSHIP_CHANGED")
    return content


def _snapshot(root: Path) -> tuple:
    """Portable packageTree ordering and bounds, including non-metadata files."""
    entries = []
    total = 0

    def visit(directory: Path, relative: str, depth: int) -> None:
        nonlocal total
        if depth > 16:
            raise ValueError("LIMIT_EXCEEDED")
        before = directory.lstat()
        if _is_link(before):
            raise ValueError("INVALID_PACKAGE")
        entries.append((relative, _stamp(before)))
        if stat.S_ISDIR(before.st_mode):
            names = set()
            children = []
            with os.scandir(directory) as iterator:
                for entry in iterator:
                    if len(entries) + len(children) >= 2048:
                        raise ValueError("LIMIT_EXCEEDED")
                    name = entry.name
                    folded = unicodedata.normalize("NFC", name).casefold()
                    if folded in names or not _portable_component(name) or len(name) > 200:
                        raise ValueError("INVALID_PACKAGE")
                    names.add(folded)
                    children.append(name)
            for name in sorted(children, key=lambda s: s.encode("utf-16-be")):
                if len(entries) >= 2048:
                    raise ValueError("LIMIT_EXCEEDED")
                visit(directory / name, f"{relative}/{name}" if relative else name, depth + 1)
            if _stamp(before) != _stamp(directory.lstat()):
                raise ValueError("OWNERSHIP_CHANGED")
        elif _regular(before):
            total += before.st_size
            if before.st_size > 8 << 20 or total > 32 << 20:
                raise ValueError("LIMIT_EXCEEDED")
        else:
            raise ValueError("INVALID_PACKAGE")

    visit(_directory(root), "", 0)
    return tuple(entries)


def _tree(root: Path, snapshot: tuple, destination: Path | None = None) -> str:
    """Keep the desktop packageTree digest so legacy receipts stay verifiable."""
    digest = hashlib.sha256()
    for relative, stamp in snapshot:
        path = root / relative
        if path.resolve(strict=True) != path or _stamp(path.lstat()) != stamp:
            raise ValueError("OWNERSHIP_CHANGED")
        is_dir = stat.S_ISDIR(stamp.mode)
        executable = bool(stamp.mode & 0o111)
        header = ["dir", relative] if is_dir else ["file", relative, executable, stamp.size]
        digest.update(json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode())
        if is_dir:
            if destination is not None:
                (destination / relative).mkdir(mode=0o700)
            continue
        content = _read(path, stamp)
        digest.update(content)
        if destination is not None:
            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
            with os.fdopen(os.open(destination / relative, flags, 0o700 if executable else 0o600), "wb") as out:
                out.write(content)
    return digest.hexdigest()


def _inspect(root: Path) -> dict:
    try:
        plan = inspect_standard_plugin(root)
        _name(plan["id"])
        _name(plan["version"])
        for skill in plan["skills"]:
            _name(skill["name"])
        if len(plan["skills"]) > 64 or len(plan["mcpServers"]) > 64:
            raise ValueError
        if not plan["mcpServers"] and any(slot["type"] == "aux_pane" for slot in plan.get("slots", [])):
            raise ValueError
        for server in plan["mcpServers"].values():
            if any(key.upper() == "PATH" for key in server.get("env", {})):
                raise ValueError
            if "cwd" in server and server["cwd"].partition("/")[0] not in ("${PLUGIN_ROOT}", "${PLUGIN_DATA}"):
                raise ValueError
    except (ValueError, OSError, RecursionError, TypeError, KeyError):
        raise ValueError("INVALID_PACKAGE") from None
    paths = [s["path"].casefold() for s in plan["skills"]]
    if len(set(paths)) != len(paths) or any(p.startswith(q + "/") for p in paths for q in paths):
        raise ValueError("CAPABILITY_UNAVAILABLE")
    return plan


@contextmanager
def _stage(home: Path, source: Path, *, upgrade: str | None = None):
    if (not source.is_absolute() or source == source.parent
            or (source.is_relative_to(home) and
                (not upgrade or source != _package(home, upgrade) / "root"))
            or home.is_relative_to(source) or source.resolve() != source):
        raise ValueError("INVALID_PACKAGE")
    # Do not inspect a user-writable tree and later copy different bytes.
    _directory(home, create=True)
    plugins = _directory(home / "plugins", create=True)
    with tempfile.TemporaryDirectory(dir=plugins, prefix=".install-") as temp:
        root = Path(temp) / "root"
        try:
            digest = _tree(source, _snapshot(source), root)
            plan = _inspect(root)
        except OSError:
            raise ValueError("INVALID_PACKAGE") from None
        if plan["id"].casefold() in BUILTIN_IDS:
            raise ValueError("NAME_CONFLICT")
        yield root, plan, digest


def preview_install(home: Path, source: Path) -> dict:
    from .portable import normalize_package

    with _stage(home, source) as (root, plan, digest):
        # Reject a lossy conversion before showing the approval prompt. Consent
        # and legacy receipts still identify the original source bytes.
        normalize_package(root, plan)
        return {"plan": plan, "digest": digest}


@contextmanager
def catalog_lock(home: Path, *, name: str = ".installed.lock", wait: float = 0):
    """Serialize writers across processes. Only retry lock acquisition, never a write."""
    _directory(home, create=True)
    plugins = _directory(home / "plugins", create=True)
    if not re.fullmatch(r"\.[a-zA-Z0-9_-]+\.lock", name):
        raise ValueError("INVALID_ARGUMENT")
    path = plugins / name
    if os.path.lexists(path) and not _regular(path.lstat()):
        raise ValueError("OWNERSHIP_CHANGED")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags, 0o600), "r+b") as stream:
        if not _regular(os.fstat(stream.fileno())):
            raise ValueError("OWNERSHIP_CHANGED")
        deadline = time.monotonic() + wait
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except (BlockingIOError, PermissionError):
                if time.monotonic() >= deadline:
                    raise ValueError("RESOURCES_PENDING") from None
                time.sleep(0.01)
        yield


def _load(home: Path) -> dict:
    try:
        base = _directory(home / "plugins")
        path = base / "installed.json"
        info = path.lstat()
        if not _regular(info) or info.st_size > _MAX_INDEX:
            raise ValueError
        with _open_binary(path) as stream:
            opened = os.fstat(stream.fileno())
            # Windows path and handle timestamps can differ for the same file.
            if not _regular(opened) or not os.path.samestat(info, opened) or opened.st_size > _MAX_INDEX:
                raise ValueError
            content = _read_stable(stream, _stamp(opened))
        catalog = json.loads(content, object_pairs_hook=_unique_mapping)
        if not isinstance(catalog, dict) or catalog.get("version") != 1:
            raise ValueError
        rows = catalog.get("packages")
        if not isinstance(rows, dict) or len(rows.keys() - BUILTIN_IDS) > 64:
            raise ValueError
        if len({_name(key).casefold() for key in rows}) != len(rows):
            raise ValueError
        return rows
    except FileNotFoundError:
        return {}
    except (ValueError, RecursionError, RuntimeError):
        raise ValueError("OWNERSHIP_CHANGED") from None


def _save(home: Path, rows: dict) -> None:
    from box_agent.tools.mcp_bootstrap import _atomic_write_json

    payload = {"version": 1, "packages": rows}
    size = len(json.dumps(payload, ensure_ascii=False, indent=2).encode()) + 1
    if len(rows.keys() - BUILTIN_IDS) > 64 or size > _MAX_INDEX:
        raise ValueError("LIMIT_EXCEEDED")
    _atomic_write_json(_directory(home / "plugins") / "installed.json", payload)


def _restrict(plan: dict, servers: list[str] | None) -> dict:
    if servers is None:
        return plan
    if (not isinstance(servers, list) or not all(isinstance(k, str) and k in plan["mcpServers"] for k in servers)
            or len(servers) != len(set(servers))):
        raise ValueError("INVALID_ARGUMENT")
    restricted = {**plan, "mcpServers": {k: v for k, v in plan["mcpServers"].items() if k in servers}}
    if "slots" in plan:
        restricted["slots"] = [s for s in plan["slots"] if s["type"] != "aux_pane"]
    return restricted


def _verify(root: Path, record: dict) -> None:
    """Verify only when importing an old installation into a new package."""
    digest, plan = _tree(root, _snapshot(root)), _inspect(root)
    if digest != record["digest"]:
        raise ValueError("OWNERSHIP_CHANGED")
    expected = record["plan"]
    if plan["id"] != expected["id"]:
        from .portable import verify_alias
        plan = verify_alias(root, plan, expected["id"])
    if record["limited"]:
        plan = _restrict(plan, list(expected["mcpServers"]))
    if {**plan, "warnings": None} != {**expected, "warnings": None}:
        raise ValueError("OWNERSHIP_CHANGED")


def _program_root(package: Path, record: dict) -> Path:
    root = _directory(package / "root")
    # Older extension copies may still be awaiting conversion from a hidden manifest.
    if record.get("source") == "builtin" or record.get("format") == 1:
        if not _regular((root / "plugin.json").lstat()):
            raise ValueError("PACKAGE_CHANGED")
    return root


def _row(home: Path, name: str, record: dict) -> dict:
    source = record.get("source", "extension")
    if source not in ("extension", "builtin") or (source == "builtin" and name not in BUILTIN_IDS):
        raise ValueError("OWNERSHIP_CHANGED")
    if source == "builtin" and record.get("removed") is True:
        return {"id": name, "source": source, "enabled": False, "removed": True}
    plan = record["plan"]
    if (plan["id"] != name or not isinstance(plan["mcpServers"], dict)
            or not isinstance(plan["skills"], list) or type(record["limited"]) is not bool
            or not _DIGEST.fullmatch(record["digest"])):
        raise ValueError("OWNERSHIP_CHANGED")
    projected_standard_package({"id": name, "version": plan["version"], "slots": plan.get("slots", [])})
    for skill in plan["skills"]:
        _name(skill["name"])
        if not all(_portable_component(part) for part in skill["path"].split("/")):
            raise ValueError("OWNERSHIP_CHANGED")
    activation = record["activation"]
    result = {**record, "id": name, "source": source, "version": plan["version"], "enabled": activation is not None,
              "state": "enabled" if activation else "installed"}
    try:
        if source == "extension" and name.casefold() in BUILTIN_IDS:
            result.update(state="unavailable", reason="NAME_CONFLICT")
            return result
        if record.get("missing"):
            raise FileNotFoundError
        package = _package(home, name)
        _program_root(package, record)
        _directory(package / "data")
        if activation is not None:
            if not isinstance(activation, str) or UUID(activation).version != 4 or str(UUID(activation)) != activation:
                raise ValueError
    except FileNotFoundError:
        result.update(state="unavailable", reason="PACKAGE_MISSING")
    except (ValueError, OSError, RuntimeError):
        result.update(state="unavailable", reason="PACKAGE_CHANGED")
    return result


def _copy_program(root: Path, destination: Path) -> None:
    """Copy regular files and directories without inspecting the installation receipt."""
    destination.mkdir(mode=0o700)
    for path in root.iterdir():
        info = path.lstat()
        target = destination / path.name
        if _is_link(info):
            raise ValueError("INVALID_PACKAGE")
        if stat.S_ISDIR(info.st_mode):
            _copy_program(path, target)
        elif _regular(info):
            with _open_binary(path) as source, target.open("xb") as output:
                shutil.copyfileobj(source, output)
            target.chmod(0o700 if info.st_mode & 0o111 else 0o600)
        else:
            raise ValueError("INVALID_PACKAGE")


def snapshot_extension(home: Path, name: str, activation: str, destination: Path) -> dict:
    """Copy the active program for one connection, never its persistent data."""
    record = _load(home).get(_name(name))
    if (not isinstance(record, dict) or not activation or record.get("activation") != activation
            or record.get("source", "extension") != "extension"):
        raise ValueError("OWNERSHIP_CHANGED")
    row = _row(home, name, record)
    if row["state"] != "enabled":
        raise ValueError("OWNERSHIP_CHANGED")
    root = _program_root(_package(home, name), record)
    # No catalog lock: uninstall or replacement can finish during the copy.
    # The catalog owns the grant. Edits to the installed program do not revoke it.
    _copy_program(root, destination)
    if _load(home).get(name) != record:
        raise ValueError("OWNERSHIP_CHANGED")
    return row["plan"]


def list_installed(home: Path, *, builtins_only: bool = False) -> list[dict]:
    result = []
    for name, record in _load(home).items():
        if builtins_only and (not isinstance(record, dict) or record.get("source") != "builtin"):
            continue
        try:
            row = _row(home, name, record)
            if not row.get("removed"):
                result.append(row)
        except (TypeError, KeyError, AttributeError, ValueError):
            # Damaged metadata must not turn another package off.
            result.append({"id": name, "source": "extension", "version": "unknown", "state": "unavailable",
                           "reason": "PACKAGE_CHANGED", "enabled": False, "activation": None,
                           "plan": {"id": name, "version": "unknown", "skills": [], "mcpServers": {}},
                           "digest": "", "limited": False, "invalid_record": True})
    return result


def list_builtins(home: Path) -> list[dict]:
    return list_installed(home, builtins_only=True)


def _checked(rows: dict, name: str, digest: str, expected_plan: dict | None) -> dict:
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise ValueError("INVALID_ARGUMENT")
    record = rows.get(_name(name))
    if (not isinstance(record, dict) or record.get("digest") != digest
            or (expected_plan is not None and record.get("plan") != expected_plan)):
        raise ValueError("OWNERSHIP_CHANGED")
    return record


def _prepare_directory(home: Path, name: str, *, installed: bool) -> Path:
    package = _package(home, name, create=True)
    if not installed and os.path.lexists(package / "root"):
        raise ValueError("OWNERSHIP_CHANGED")
    _directory(package / "data", create=True)
    return package


def record_missing(home: Path, plan: dict, digest: str) -> dict:
    """A recoverable legacy listing. Never grant resources from an old ledger."""
    name = _name(plan.get("id"))
    if name.casefold() in BUILTIN_IDS:
        raise ValueError("NAME_CONFLICT")
    version = _name(plan.get("version"))
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise ValueError("INVALID_ARGUMENT")
    with catalog_lock(home):
        rows = _load(home)
        if any(name.casefold() == key.casefold() for key in rows):
            raise ValueError("NAME_CONFLICT")
        _prepare_directory(home, name, installed=False)
        rows[name] = {
            "plan": {"id": name, "version": version, "skills": [], "mcpServers": {}},
            "source": "extension", "digest": digest, "activation": None, "limited": False, "missing": True,
        }
        _save(home, rows)
        return _row(home, name, rows[name])


def _conflicts(rows: dict, plan: dict) -> None:
    def names(entry):
        return ({s["name"].casefold() for s in entry["skills"]},
                {name.casefold() for name in entry["mcpServers"]})

    skills, servers = names(plan)
    for name, record in rows.items():
        if name == plan["id"] or not isinstance(record, dict) or not record.get("activation"):
            continue
        try:
            active_skills, active_servers = names(record["plan"])
        except (KeyError, AttributeError, TypeError):
            continue  # A malformed listing cannot publish resources.
        if skills & active_skills or servers & active_servers:
            raise ValueError("NAME_CONFLICT")


def _cleanup_identity(snapshot: tuple) -> str:
    # The directory itself changes metadata on rename. Only compare descendants.
    # Builtin cleanup never hashes program contents or gates launch on a receipt.
    return hashlib.sha256(json.dumps(snapshot[1:]).encode()).hexdigest()


def _reclaim(directory: Path, record: dict) -> None:
    """Only unlink retired package files that are still exactly the ones recorded."""
    try:
        snapshot = _snapshot(directory)
        if record.get("source") == "builtin":
            if _cleanup_identity(snapshot) != record.get("cleanup"):
                return
        elif _tree(directory, snapshot) != record["digest"]:
            return
        for relative, stamp in reversed(snapshot):
            path = directory / relative
            if path.resolve(strict=True) != path:
                return
            current = _stamp(path.lstat())
            if stat.S_ISDIR(stamp.mode):
                if current[:2] != stamp[:2]:
                    return
                path.rmdir()
            elif current == stamp:
                path.unlink()
            else:
                return
    except (ValueError, OSError, RuntimeError):
        # Local edits, busy files and foreign children survive withdrawal.
        return


def _prepare_enable(home: Path, name: str, record: dict) -> None:
    if record.get("missing"):
        raise ValueError("PACKAGE_MISSING")
    try:
        package = _package(home, name)
        _program_root(package, record)
        if record["plan"]["id"] != name:
            raise ValueError("OWNERSHIP_CHANGED")
        data = _directory(package / "data", create=True)
    except FileNotFoundError:
        raise ValueError("PACKAGE_MISSING") from None
    except (OSError, ValueError, RuntimeError):
        raise ValueError("PACKAGE_CHANGED") from None
    for server in record["plan"]["mcpServers"].values():
        base, *parts = server.get("cwd", "").split("/")
        if base == "${PLUGIN_DATA}":
            current = data
            for part in parts:
                if not _portable_component(part):
                    raise ValueError("INVALID_PACKAGE")
                current = _directory(current / part, create=True)


@contextmanager
def _publish(home: Path, rows: dict, name: str, record: dict | None,
             stage: Path | None, remove: bool, backup: Path | None):
    """Move only root, never data. Roll back the package and index on adapter failure."""
    old = rows.get(name)
    updated = rows.copy()
    if record is None:
        del updated[name]
    else:
        updated[name] = record
    retired = None
    moved = False
    changed_index = False
    try:
        if stage is not None:
            package = _prepare_directory(home, name, installed=bool(old and not old.get("removed")))
            root = package / "root"
            # The updater owns its temporary backup and may delete it afterwards.
            # Leave any edited installation in place instead of losing those files.
            if backup and (not old or _cleanup_identity(_snapshot(root)) != old.get("cleanup")):
                raise ValueError("OWNERSHIP_CHANGED")
            # A crash before publishing the root leaves a disabled, repairable
            # listing. No live grant may span a directory replacement.
            _save(home, {**rows, name: {**record, "activation": None}})
            changed_index = True
        elif remove and old and not old.get("removed"):
            try:
                root = _directory(_package(home, name) / "root")
            except (FileNotFoundError, ValueError):
                root = None  # Missing or foreign files must not trap a stale grant.
        else:
            root = None
        if root and os.path.lexists(root):
            retired = _directory(root).rename(backup or root.with_name(".retired-" + uuid4().hex))
        if stage is not None:
            stage.rename(root)
            moved = True
            if record["activation"] and record["source"] == "extension":
                _prepare_enable(home, name, record)
        if (stage is not None and record["activation"]) or (stage is None and updated != rows):
            _save(home, updated)
            changed_index = True
        row = _row(home, name, record) if record is not None else None
        if row and row.get("enabled") and row["state"] != "enabled":
            raise ValueError(row["reason"])
        yield row
    except BaseException:
        if moved:
            root.rename(stage)
        if retired:
            retired.rename(root)
        if changed_index:
            _save(home, rows)
        raise
    if retired and not backup:
        _reclaim(retired, old)


@contextmanager
def _change(home: Path, name: str, *, source: str, stage: Path | None = None,
            publication: dict | None = None, enabled: bool | None = None, remove: bool = False,
            expected_digest: str | None = None, expected_plan: dict | None = None,
            activation: str | None = None, backup: Path | None = None, upgrade: bool = False):
    """One writer, publication and withdrawal path for local and bundled packages."""
    _name(name)
    builtin = source == "builtin"
    if enabled is not None and type(enabled) is not bool:
        raise ValueError("INVALID_ARGUMENT")
    with catalog_lock(home, wait=0.75 if builtin else 0):
        rows = _load(home)
        old = rows.get(name)
        if old is None and any(key.casefold() == name.casefold() for key in rows):
            raise ValueError("NAME_CONFLICT")
        if name in rows and not isinstance(old, dict):
            raise ValueError("OWNERSHIP_CHANGED")
        if old is not None and old.get("source", "extension") != source:
            raise ValueError("NAME_CONFLICT")
        if builtin and expected_digest == "":
            if old is not None:
                raise ValueError("OWNERSHIP_CHANGED")
        elif expected_digest is not None:
            old = _checked(rows, name, expected_digest, expected_plan)
        elif not builtin and old is not None:
            raise ValueError("NAME_CONFLICT")
        if not builtin:
            if name.casefold() in BUILTIN_IDS and (enabled or stage):
                raise ValueError("NAME_CONFLICT")
            if old and (remove or (stage and not upgrade and not enabled)) and old["activation"]:
                raise ValueError("DISABLE_FIRST")
            if old and not remove and old["activation"] != activation:
                raise ValueError("OWNERSHIP_CHANGED")
        current = old if old and not old.get("removed") else None
        if remove:
            record = {"source": source, "removed": True} if builtin else None
        else:
            if not current and not publication:
                raise ValueError("MISSING_DEPENDENCY")
            record = {**(publication or current), "source": source}
            previous = current and current["activation"]
            desired = bool(previous) if enabled is None else enabled
            if stage and not upgrade:
                previous = None
            record["activation"] = (previous or str(uuid4())) if desired else None
            if stage or desired:
                _conflicts(rows, record["plan"])
            if desired and not stage:
                _prepare_enable(home, name, record)
        with _publish(home, rows, name, record, stage, remove, backup) as result:
            yield result


def builtin_state(home: Path, plugin_id: str) -> dict | None:
    if plugin_id not in BUILTIN_IDS:
        raise ValueError("INVALID_ARGUMENT")
    rows = _load(home)
    for name, record in rows.items():
        if name.casefold() == plugin_id:
            if name != plugin_id or not isinstance(record, dict) or record.get("source") != "builtin":
                raise ValueError("NAME_CONFLICT")
            return _row(home, name, record)
    return None


@contextmanager
def builtin_change(home: Path, plugin_id: str, *, stage: Path | None = None,
                   plan: dict | None = None, enabled: bool | None = None,
                   remove: bool = False, backup: Path | None = None, receipt: str | None = None):
    """A native adapter supplies a prepared root; package metadata cannot opt into this API."""
    if (plugin_id not in BUILTIN_IDS or (stage is None) != (plan is None)
            or (remove and (stage or enabled)) or (backup and not stage)):
        raise ValueError("INVALID_ARGUMENT")
    publication = None
    if stage:
        parent = home / "plugins"
        if (not stage.is_relative_to(parent) or stage.is_relative_to(parent / "packages")
                or stage == parent or (backup and (backup.parent != stage.parent or os.path.lexists(backup)))):
            raise ValueError("INVALID_ARGUMENT")
        if (not isinstance(plan, dict) or plan.get("id") != plugin_id
                or plan.get("mcpServers") != {} or not isinstance(plan.get("skills"), list)):
            raise ValueError("INVALID_ARGUMENT")
        _name(plan.get("version"))
        publication = {"plan": plan, "digest": secrets.token_hex(32), "limited": False,
                       "cleanup": _cleanup_identity(_snapshot(stage))}
    with _change(home, plugin_id, source="builtin", publication=publication, stage=stage, enabled=enabled,
                 remove=remove, backup=backup, expected_digest=receipt) as row:
        yield row


def _extension(stage: Path, plan: dict, digest: str, servers: list[str] | None) -> dict:
    from .portable import normalize_package

    normalized = normalize_package(stage, plan)
    if normalized is not plan:  # The converter returns the input object for already portable packages.
        digest = _tree(stage, _snapshot(stage))
    plan = _restrict(normalized, servers)
    if plan.get("requiredCapabilities") or not (plan["skills"] or plan["mcpServers"]):
        raise ValueError("CAPABILITY_UNAVAILABLE")
    return {"plan": plan, "digest": digest, "limited": servers is not None, "format": 1}


def install(home: Path, source: Path, digest: str, *, servers: list[str] | None = None,
            replace_digest: str | None = None, expected_plan: dict | None = None,
            activate: bool = False, previous_activation: str | None = None) -> dict:
    """Publish the selected package with a fresh grant only on explicit activation."""
    with _stage(home, source) as (stage, inspected, actual):
        if actual != digest:
            raise ValueError("OWNERSHIP_CHANGED")
        publication = _extension(stage, inspected, digest, servers)
        with _change(home, inspected["id"], source="extension", stage=stage, publication=publication,
                     enabled=activate, activation=previous_activation, expected_digest=replace_digest,
                     expected_plan=expected_plan) as row:
            return row


def set_enabled(home: Path, plugin_id: str, enabled: bool, digest: str, *,
                activation: str | None = None, expected_plan: dict | None = None) -> dict:
    if type(enabled) is not bool or not isinstance(digest, str):
        raise ValueError("INVALID_ARGUMENT")
    with _change(home, plugin_id, source="extension", enabled=enabled, activation=activation,
                 expected_digest=digest, expected_plan=expected_plan) as row:
        return row


def uninstall(home: Path, plugin_id: str, digest: str, *, expected_plan: dict | None = None) -> None:
    """An absent or replaced tree must never prevent withdrawal of its grant."""
    if not isinstance(digest, str):
        raise ValueError("INVALID_ARGUMENT")
    with _change(home, plugin_id, source="extension", remove=True,
                 expected_digest=digest, expected_plan=expected_plan):
        pass


def upgrade_installed(home: Path) -> list[str]:
    """Convert only previously approved files. A failed conversion leaves the old copy usable."""
    upgraded = []
    for name, old in _load(home).items():
        if (not isinstance(old, dict) or old.get("format") or old.get("missing")
                or old.get("source", "extension") != "extension" or name.casefold() in BUILTIN_IDS):
            continue
        try:
            source = _package(home, name) / "root"
            with _stage(home, source, upgrade=name) as (stage, inspected, digest):
                if inspected["id"] != name or digest != old["digest"]:
                    continue
                _verify(stage, old)
                servers = list(old["plan"]["mcpServers"]) if old["limited"] else None
                publication = _extension(stage, inspected, digest, servers)
                with _change(home, name, source="extension", stage=stage, publication=publication,
                             expected_digest=digest, expected_plan=old["plan"],
                             activation=old["activation"], upgrade=True):
                    pass
            upgraded.append(name)
        except (ValueError, OSError, RuntimeError, KeyError, TypeError):
            continue  # Never block unrelated packages on one legacy installation.
    return upgraded
