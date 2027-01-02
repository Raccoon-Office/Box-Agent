"""Reserve connector commands independently of installation and authorization."""

from __future__ import annotations

import os
import re
import shlex
from typing import TYPE_CHECKING

from .shell_inspection import inspect_shell_command

if TYPE_CHECKING:
    from ..env_context import EnvContext
    from .connector_discovery import ConnectorDiscovery


# The desktop also manages data sources outside its connector catalog.
_DESKTOP = {
    "lark-cli": "lark", "wecom-cli": "wecom", "dws": "dingtalk",
    "tmeet": "tmeet", "kdocs-cli": "kdocs", "obsidian": "obsidian",
}
_DATA_SOURCES = {"lark-cli", "wecom-cli", "dws", "obsidian"}
_ALIASES = {"feishu": "lark", "gh": "github"}
_PACKAGES = {"@larksuite/cli", "@wecom/cli", "dingtalk-workspace-cli", "@tencentcloud/tmeet"}
CONNECTOR_GUIDANCE = (
    "Use the product's connector tool or dedicated Skill only. If unavailable, ask the user to "
    "connect, enable or authorize it. Never fall back to a local copy or package runner."
)


def command_name(value: str) -> str:
    base = value.replace("\\", "/").rsplit("/", 1)[-1].casefold()
    return re.sub(r"\.(?:exe|cmd|bat|com|ps1)$", "", base)


class ConnectorCliPolicy:
    """Session-local ownership survives a missing snapshot. Grants never do."""

    def __init__(self) -> None:
        self.owners = dict(_DESKTOP)
        self.paths: dict[str, str] = {}
        self.catalog: set[str] = set()
        self.reserve({*_DESKTOP.values(), "github"})

    def reserve(self, ids: set[str]) -> None:
        for key in ids:
            self.owners.setdefault(key, key)
            self.owners.setdefault(key + "-cli", key)
        for alias, owner in _ALIASES.items():
            if owner in ids:
                self.owners[alias] = owner
                self.owners[alias + "-cli"] = owner

    def refresh(
        self, context: EnvContext | None, discovery: ConnectorDiscovery | None,
        statuses: tuple[tuple[str, str, str], ...] | None, unavailable: bool,
    ) -> None:
        legacy = {key: status for key, _, status in statuses or ()}
        entries = discovery.entries if discovery is not None else {}
        self.catalog.update(entries)
        self.catalog.update(legacy)
        self.reserve(self.catalog)
        self.paths.clear()
        if context is None:
            return
        # For a cloud command that differs from the connector ID, the desktop
        # exports the same absolute path under the connector's environment key.
        by_path = {}
        for key in entries.keys() | legacy.keys():
            var = "BOX_AGENT_CONNECTOR_CLI_" + key.upper().replace("-", "_")
            if path := os.environ.get(var):
                by_path[path] = key
        for raw_name, path in context.cli.items():
            name = command_name(raw_name)
            owner = self.owners.setdefault(name, name.removesuffix("-cli"))
            if name not in _DESKTOP and path in by_path:
                self.owners[name] = owner = by_path[path]
            if not path or unavailable or (discovery is not None and not discovery.available):
                continue
            if name == "obsidian" and context.obsidian and not context.obsidian.enabled:
                continue
            if owner == "lark" and "feishu" in self.catalog:
                owner = "feishu"
            if owner not in self.catalog and name in _DATA_SOURCES:
                # These services are managed by the desktop outside the market.
                self.paths[name] = path
            elif discovery is not None:
                if discovery.permitted(owner) and entries[owner]["kind"] == "cli":
                    self.paths[name] = path
            elif legacy.get(owner) == "connected":
                self.paths[name] = path

    def bind(self, command: str, *, powershell: bool) -> str:
        """Pin a direct Skill invocation to its host path, never to the shell's PATH."""
        inspection = inspect_shell_command(command, posix=not powershell)
        for call in inspection.invocations:
            token = call.executable
            try:
                token = call.resolve_word(call.executable_index, token)
            except ValueError:
                pass
            name = command_name(token)
            args = call.arguments
            if name in {"which", "where", "whereis", "type", "get-command", "gcm", "command"}:
                if any(command_name(arg) in self.owners for arg in args):
                    raise ValueError(CONNECTOR_GUIDANCE)
            if name in {"npx", "bunx"} or (
                name in {"npm", "pnpm", "yarn"} and args and args[0] in {"exec", "x", "dlx"}
            ):
                for arg in args if name in {"npx", "bunx"} else args[1:]:
                    if arg.startswith("-") and not arg.startswith("--package="):
                        continue
                    package = re.sub(r"(?<=.)@.*$", "", arg.removeprefix("--package=").lower())
                    if package in _PACKAGES or command_name(package) in self.owners:
                        raise ValueError(CONNECTOR_GUIDANCE)
                    break
            if re.fullmatch(r"(?:\$\{?(?:env:)?|%)BOX_AGENT_CONNECTOR_CLI_\w+[}%]?", token, re.I):
                raise ValueError(CONNECTOR_GUIDANCE)
            variable = re.fullmatch(r"(?:\$\{?(?:env:)?|%)BOX_AGENT_(.+)_CLI[}%]?", token, re.I)
            if variable:
                owner = variable[1].lower()
                name = next((key for key, value in _DESKTOP.items() if value == owner), name)
            if name not in self.owners:
                continue
            path = self.paths.get(name)
            if not path:
                raise ValueError(CONNECTOR_GUIDANCE)
            if token == path and call.executable == token:
                continue
            # Do not rewrite arguments, nested shell scripts, or alternative executables.
            direct = re.match(r"""^\s*(['"]?)""" + re.escape(token) + r"\1(?=\s|$)", command)
            if (not direct or call.prefix or call.indirect or (token != name and not variable)
                    or len(inspection.invocations) != 1):
                raise ValueError(f"Run the connector Skill directly using its host path {path!r}.")
            quoted = "& '" + path.replace("'", "''") + "'" if powershell else shlex.quote(path)
            return quoted + command[direct.end():]
        return command
