"""Read-only locations published by the native host for its current principal."""
from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import Literal

from box_agent.user_paths import PROFILE_ENV, configured_box_agent_home


def standard_plugins_enabled() -> bool:
    """Only the process host can opt in, never an ACP request or a package."""
    return os.environ.get("BOX_AGENT_STANDARD_PLUGINS_ENABLED") == "1"


def standard_plugin_resource(name: Literal["skills", "mcp.json"]) -> Path | None:
    """Return only an explicit physical profile/standard-plugins/<principal> resource.

    A missing leaf is a supported empty projection. Never create the root, pick
    a principal from disk, or follow a link (including a Windows junction).
    """
    raw = os.environ.get("BOX_AGENT_STANDARD_PLUGIN_ROOT")
    if not raw or not standard_plugins_enabled():
        return None
    try:
        home = configured_box_agent_home()
        root = Path(raw)
        if (home is None or Path(os.environ[PROFILE_ENV].strip()) != home
                or root.parent != home / "standard-plugins"
                or not re.fullmatch("[0-9a-f]{64}", root.name)):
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
