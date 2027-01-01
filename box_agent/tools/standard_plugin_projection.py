"""Read the Agent installation registry or a legacy host-selected projection."""
from __future__ import annotations

import asyncio
import os
import re
import stat
import tempfile
import threading
from collections.abc import AsyncIterator, Callable
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeout
from contextlib import asynccontextmanager
from pathlib import Path
from time import monotonic
from typing import Literal, TypeVar

from box_agent.user_paths import PROFILE_ENV, configured_box_agent_home


_T = TypeVar("_T")


class PluginFileReader:
    """Run optional file operations off the caller's thread with bounded concurrency.

    A stuck filesystem call can outlive its waiter. Daemon threads do not hold
    up process exit. Only the caller may publish data, never a late worker.
    """

    def __init__(self, *, limit: int, timeout: float):
        self._slots = threading.BoundedSemaphore(limit)
        self.timeout = timeout

    def read(self, operation: Callable[[], _T], *, wait_for_slot: bool = False) -> _T:
        deadline = monotonic() + self.timeout
        if not self._slots.acquire(timeout=self.timeout if wait_for_slot else 0):
            raise OSError("standard-plugin: filesystem busy")
        pending = self._start(operation)
        try:
            return pending.result(timeout=max(0, deadline - monotonic()))
        except FutureTimeout as error:
            raise OSError("standard-plugin: filesystem timeout") from error

    async def submit(self, operation: Callable[[], _T]) -> Future[_T]:
        """Bound admission without queuing abandoned writes in a shared executor."""
        deadline = monotonic() + self.timeout
        while not self._slots.acquire(blocking=False):
            if monotonic() >= deadline:
                raise OSError("standard-plugin: filesystem busy")
            await asyncio.sleep(0.02)
        return self._start(operation)

    def _start(self, operation: Callable[[], _T]) -> Future[_T]:
        pending: Future[_T] = Future()

        def run() -> None:
            if not pending.set_running_or_notify_cancel():
                self._slots.release()
                return
            try:
                result = operation()
            except BaseException as error:
                self._slots.release()
                pending.set_exception(error)
            else:
                self._slots.release()
                pending.set_result(result)

        try:
            threading.Thread(target=run, name="standard-plugin-io", daemon=True).start()
        except RuntimeError as error:
            self._slots.release()
            raise OSError("standard-plugin: filesystem unavailable") from error
        return pending


# Only private temporary copies reach this executor, never the program source.
_cleanup_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="plugin-cleanup")


@asynccontextmanager
async def plugin_launch_snapshot(
    workers: PluginFileReader, prefix: str, prepare: Callable[[str], dict],
) -> AsyncIterator[dict]:
    """Own the copy until stdio closes, including cancellation during an off-loop copy."""
    def build() -> tuple[tempfile.TemporaryDirectory, dict]:
        directory = tempfile.TemporaryDirectory(prefix=prefix)
        try:
            return directory, prepare(directory.name)
        except BaseException:
            directory.cleanup()
            raise

    pending = await workers.submit(build)
    try:
        directory, spec = await asyncio.wrap_future(pending)
    except asyncio.CancelledError:
        # Cancel unstarted copies. A running writer owns cleanup until it finishes,
        # even if the caller's event loop has already closed.
        def discard(done: Future) -> None:
            if not done.cancelled() and done.exception() is None:
                _cleanup_worker.submit(done.result()[0].cleanup)

        if not pending.cancel():
            pending.add_done_callback(discard)
        raise
    try:
        yield spec
    finally:
        await asyncio.shield(asyncio.get_running_loop().run_in_executor(_cleanup_worker, directory.cleanup))


def standard_plugins_enabled() -> bool:
    """Only the process host can opt in, never an ACP request or a package."""
    return os.environ.get("BOX_AGENT_STANDARD_PLUGINS_ENABLED") == "1"


def standard_plugin_root_candidate() -> Path | None:
    """Select a possible location without touching disk. Never use it to authorize a read."""
    raw = os.environ.get("BOX_AGENT_STANDARD_PLUGIN_ROOT")
    if not raw or not standard_plugins_enabled():
        return None
    root = Path(raw)
    home = Path(os.environ.get(PROFILE_ENV, "").strip())
    if not home.is_absolute():
        return None
    if root == home / "plugins":
        return root
    if root.parent == home / "standard-plugins" and re.fullmatch("[0-9a-f]{64}", root.name):
        return root
    return None


_catalog_reader = PluginFileReader(limit=2, timeout=5)


async def live_plugin_catalog() -> dict:
    """Read only enabled entries from the host-selected local registry."""
    home = configured_box_agent_home()
    if home is None or standard_plugin_root_candidate() != home / "plugins":
        raise ValueError("CAPABILITY_UNAVAILABLE")
    from box_agent.plugins.management import catalog

    result = await _catalog_reader.submit(lambda: catalog(home, enabled_only=True))
    return {"items": await asyncio.wait_for(asyncio.wrap_future(result), _catalog_reader.timeout)}


def standard_plugin_path(root: Path, name: Literal["skills", "mcp.json"]) -> Path:
    """Map the two resources without touching disk during ACP initialization."""
    if root.name == "plugins":
        return root / ("packages" if name == "skills" else "installed.json")
    return root / name


def standard_plugin_resource(name: Literal["skills", "mcp.json"]) -> Path | None:
    """Return only a resource in the selected physical profile.

    A missing leaf is a supported empty projection. Never create the root, pick
    a principal from disk, or follow a link (including a Windows junction).
    """
    root = standard_plugin_root_candidate()
    if root is None:
        return None
    try:
        managed = root.name == "plugins"
        if (root.parent if managed else root.parent.parent) != configured_box_agent_home():
            return None
        for directory in (*reversed(root.parents), root):
            try:
                info = directory.lstat()
            except FileNotFoundError:
                # Advertise the registry on first launch, before any install.
                if managed and directory == root:
                    return standard_plugin_path(root, name)
                return None
            if not stat.S_ISDIR(info.st_mode) or _is_link(info):
                return None
        path = standard_plugin_path(root, name)
        try:
            info = path.lstat()
        except FileNotFoundError:
            return path
        expected = stat.S_ISDIR if name == "skills" else stat.S_ISREG
        return path if expected(info.st_mode) and not _is_link(info) else None
    except (OSError, RuntimeError, ValueError):
        return None


def enabled_installations(
    root: Path, *, strict_mcp: bool = False, servers: set[str] | None = None,
) -> tuple[list[dict], frozenset[str]]:
    """Return enabled rows and unreadable package IDs from the same registry snapshot."""
    index = root / "installed.json"
    if standard_plugin_resource("mcp.json") != index:
        raise OSError("Standard plugin registry is unavailable")
    try:
        index.lstat()
    except FileNotFoundError:
        return [], frozenset()
    from box_agent.plugins.installed import list_installed

    try:
        result = []
        unavailable = set()
        for row in list_installed(root.parent):
            if row.get("source") != "extension":
                continue
            if row["state"] == "enabled":
                result.append(row)
            elif row["enabled"] or row.get("invalid_record"):
                # A damaged record may have lost every name. Keep its registry key.
                unavailable.add(row["id"])
                if strict_mcp and any(servers is None or name.casefold() in servers
                                      for name in row["plan"]["mcpServers"]):
                    raise OSError("Active plugin is unavailable")
        return result, frozenset(unavailable)
    except (ValueError, RecursionError) as error:
        raise OSError("Standard plugin registry is invalid") from error


def desktop_skill_paths(directory: Path) -> dict[Path, str]:
    """Reserve the exact skill locations owned by native desktop components."""
    from box_agent.plugins.desktop_components import SKILLS

    return {
        directory / component / "root" / "skills" / name / "SKILL.md": name
        for component, names in SKILLS.items() for name in names
    }


def enabled_desktop_skills(directory: Path) -> list[Path]:
    """Read built-in methods without activating or inspecting any extension."""
    from box_agent.plugins.installed import list_builtins

    try:
        rows = list_builtins(directory.parent.parent)
    except (OSError, ValueError, RuntimeError):
        return []
    allowed = desktop_skill_paths(directory)
    files = []
    for row in rows:
        if row["state"] != "enabled":
            continue
        for skill in row["plan"]["skills"]:
            path = directory / row["id"] / "root" / skill["path"] / "SKILL.md"
            if allowed.get(path) != skill["name"]:
                continue
            try:
                _check_skill_path(directory, path)
            except OSError:
                continue
            files.append(path)
    return files


def projected_skill_files(directory: Path) -> dict[Path, str | None]:
    """Map skill files to their registered names. Unmanaged files use their own frontmatter."""
    if directory != standard_plugin_resource("skills"):
        return {}
    if directory.name == "packages":
        # Only the declared skill entries are public. A package may also contain
        # templates, nested examples, disabled versions and private data files.
        rows, _ = enabled_installations(directory.parent)
        return {
            directory / row["id"] / "root" / skill["path"] / "SKILL.md": skill["name"]
            for row in rows
            for skill in row["plan"]["skills"]
        }
    pending = [directory]
    files = {}
    while pending:
        try:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    info = entry.stat(follow_symlinks=False)
                    if _is_link(info):
                        continue
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(Path(entry.path))
                    elif entry.name == "SKILL.md" and stat.S_ISREG(info.st_mode):
                        files[Path(entry.path)] = None
        except OSError:
            continue
    return files


def check_projected_skill_file(directory: Path, path: Path, *, discovering: bool = False) -> None:
    """Recheck the selected root and components immediately before reading a body."""
    if standard_plugin_resource("skills") != directory:
        raise OSError("Standard plugin skill source is unavailable")
    if directory.name == "packages" and not discovering and path not in projected_skill_files(directory):
        raise OSError("Standard plugin skill is no longer enabled")
    _check_skill_path(directory, path)


def _check_skill_path(directory: Path, path: Path) -> None:
    current = directory
    for part in path.relative_to(directory).parts:
        current /= part
        info = current.lstat()
        expected = stat.S_ISREG if current == path else stat.S_ISDIR
        if part == ".." or _is_link(info) or not expected(info.st_mode):
            raise OSError("Standard plugin skill path is unavailable")


def _is_link(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )
