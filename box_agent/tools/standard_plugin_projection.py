"""Read-only locations published by the native host for its current principal."""
from __future__ import annotations

import asyncio
import os
import re
import stat
import threading
from collections.abc import Callable
from concurrent.futures import Future, TimeoutError as FutureTimeout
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
    if (not home.is_absolute() or root.parent != home / "standard-plugins"
            or not re.fullmatch("[0-9a-f]{64}", root.name)):
        return None
    return root


def standard_plugin_resource(name: Literal["skills", "mcp.json"]) -> Path | None:
    """Return only an explicit physical profile/standard-plugins/<principal> resource.

    A missing leaf is a supported empty projection. Never create the root, pick
    a principal from disk, or follow a link (including a Windows junction).
    """
    root = standard_plugin_root_candidate()
    if root is None:
        return None
    try:
        if root.parent.parent != configured_box_agent_home():
            return None
        for directory in (*reversed(root.parents), root):
            info = directory.lstat()
            if not stat.S_ISDIR(info.st_mode) or _is_link(info):
                return None
        path = root / name
        try:
            info = path.lstat()
        except FileNotFoundError:
            return path
        expected = stat.S_ISDIR if name == "skills" else stat.S_ISREG
        return path if expected(info.st_mode) and not _is_link(info) else None
    except (OSError, RuntimeError, ValueError):
        return None


def projected_skill_files(directory: Path) -> list[Path]:
    """Discover regular SKILL.md files without descending through links or junctions."""
    if directory != standard_plugin_resource("skills"):
        return []
    pending = [directory]
    files = []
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
                        files.append(Path(entry.path))
        except OSError:
            continue
    return files


def check_projected_skill_file(directory: Path, path: Path) -> None:
    """Recheck the selected root and components immediately before reading a body."""
    if standard_plugin_resource("skills") != directory:
        raise OSError("Standard plugin skill source is unavailable")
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
