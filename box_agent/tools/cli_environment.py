"""Look up named product commands without invoking a shell or running the product."""

from __future__ import annotations

import os
import re
from collections.abc import Iterator
from pathlib import Path


COMMAND_NAME = r"^[A-Za-z0-9_][A-Za-z0-9_.+-]{0,79}$"


def _locations(env: dict[str, str]) -> Iterator[Path]:
    for entry in env.get("PATH", "").split(os.pathsep):
        if entry and Path(entry).is_absolute():
            yield Path(entry)
    home = Path.home()
    yield home / ".local/bin"
    if os.name == "nt":
        if env.get("APPDATA"):
            yield Path(env["APPDATA"]) / "npm"
        if env.get("LOCALAPPDATA"):
            yield Path(env["LOCALAPPDATA"]) / "Microsoft/WinGet/Links"
        return
    yield Path("/opt/homebrew/bin")
    yield Path("/usr/local/bin")
    yield home / ".volta/bin"
    yield home / ".bun/bin"
    yield home / ".cargo/bin"
    # Desktop launches often omit nvm's interactive shell initialization.
    versions = home / ".nvm/versions/node"
    try:
        installed = [d for d in versions.iterdir() if re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", d.name)]
    except OSError:
        return
    for version in sorted(installed, key=lambda d: tuple(map(int, d.name[1:].split("."))), reverse=True):
        yield version / "bin"


def cli_candidates(commands: list[str], runtime_env: dict[str, str], workspace: str | None) -> list[dict]:
    root = Path(workspace).resolve() if workspace else Path.cwd().resolve()
    directories = []
    for directory in dict.fromkeys(_locations({**os.environ, **runtime_env})):
        try:
            if (directory.is_absolute() and not directory.is_relative_to(root)
                    and not directory.resolve().is_relative_to(root)):
                directories.append(directory)
        except (OSError, RuntimeError):
            continue
    suffixes = (".exe", ".cmd", ".bat", ".com") if os.name == "nt" else ("",)

    def lookup(name: str) -> dict:
        extensions = ("",) if name.lower().endswith(suffixes) else suffixes
        for directory in directories:
            for suffix in extensions:
                path = directory / (name + suffix)
                try:
                    if path.is_file() and os.access(path, os.X_OK) and not path.resolve().is_relative_to(root):
                        return {"name": name, "status": "found", "path": str(path)}
                except (OSError, RuntimeError):
                    continue
        return {"name": name, "status": "missing"}

    return [lookup(name) for name in dict.fromkeys(commands)]
