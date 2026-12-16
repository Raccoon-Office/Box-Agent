"""Recycle explicit rm/rmdir operands after Bash permissions have passed."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shlex
import stat

from .shell_inspection import inspect_shell_command


@dataclass(frozen=True)
class Removal:
    name: str
    directory_only: bool
    recursive: bool
    force: bool


def recycle_plan(command: str) -> list[Removal]:
    """Accept only complete literal deletion commands, optionally joined by &&."""
    remaining = command.strip()
    if not remaining.startswith("rm") or "\n" in remaining or "\r" in remaining:
        return []
    inspection = inspect_shell_command(remaining)
    if inspection.substitutions or inspection.redirections or inspection.ambiguous_regions:
        return []
    plan = []
    for invocation in inspection.invocations:
        if plan:
            if not remaining.startswith("&&"):
                return []
            remaining = remaining[2:].lstrip()
        segment = invocation.raw_segment
        if (invocation.executable not in {"rm", "rmdir"} or invocation.prefix or invocation.indirect
                or not remaining.startswith(segment)):
            return []
        remaining = remaining[len(segment):].lstrip()
        # The Windows inspector and Bash can disagree on quoting and escapes.
        # Never reinterpret a different set of paths than the one approved.
        try:
            if shlex.split(segment) != list(invocation.words):
                return []
            raw_words = shlex.split(segment, posix=False)
        except ValueError:
            return []
        if len(raw_words) != len(invocation.words):
            return []
        directory_only = invocation.executable == "rmdir"
        force = recursive = options_done = False
        before = len(plan)
        for word, raw in zip(invocation.arguments, raw_words[1:]):
            if not options_done and word == "--":
                options_done = True
            elif not options_done and word.startswith("-"):
                if directory_only:
                    return []
                if word in {"--recursive", "--force"}:
                    recursive |= word == "--recursive"
                    force |= word == "--force"
                elif re.fullmatch(r"-[fRr]+", word):
                    recursive |= "r" in word.lower()
                    force |= "f" in word
                else:
                    return []
            elif not word or "$" in word or "`" in word:
                return []
            elif any(char in word for char in "*?[]{}~") and raw not in {f"'{word}'", f'"{word}"'}:
                return []
            else:
                plan.append(Removal(word, directory_only, recursive, force))
        if len(plan) == before:
            return []
    return [] if remaining else plan


def recycle_one(item: Removal, workspace: Path) -> bool:
    """Preserve rm and rmdir type constraints. Never retry with permanent deletion."""
    name = Path(item.name)
    if os.name == "nt":
        if bool(name.root) != bool(name.drive) or name.drive.startswith("\\"):
            raise ValueError("Expected a local file or folder")
        if any(part.endswith((" ", ".")) or ":" in part for part in name.parts if part != name.anchor):
            raise ValueError("Ambiguous Windows path")
    path = workspace / name
    if not name.name or ".." in name.parts or os.path.basename(item.name.rstrip("/\\")) == ".":
        raise ValueError("Unsafe directory operand")
    try:
        info = path.lstat()
    except FileNotFoundError:
        if item.force:
            return False
        raise
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("Cannot safely recycle a link or reparse point")
    if stat.S_ISDIR(info.st_mode):
        if not (item.recursive or item.directory_only):
            raise IsADirectoryError(path)
        if workspace.resolve().is_relative_to(path.resolve()) or path.is_mount():
            raise ValueError("Cannot recycle the workspace, its parents or a mount point")
        if item.directory_only and any(path.iterdir()):
            raise OSError("Directory not empty")
    elif item.directory_only or item.name.endswith((os.sep, "/")):
        raise NotADirectoryError(path)

    if os.name == "nt":
        # Require IFileOperation. Do not fall back to legacy SHFileOperation.
        import send2trash.win.modern
    import send2trash
    send2trash.send2trash(str(path))
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    raise OSError("The source still exists after recycling")
