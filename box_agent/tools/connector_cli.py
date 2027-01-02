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


_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
COMMAND_NAME = r"^[A-Za-z0-9_][A-Za-z0-9_.+-]{0,79}$"
_PACKAGE = re.compile(r"(?:@[a-zA-Z0-9_.-]{1,80}/)?[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,99}")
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
        self.owners: dict[str, str] = {}
        self.paths: dict[str, str] = {}
        self.packages: set[str] = set()
        self.variables: dict[str, str] = {}
        self.catalog: set[str] = set()

    def reserve(self, ids: set[str]) -> None:
        for key in ids:
            self.owners.setdefault(key, key)
            self.owners.setdefault(key + "-cli", key)

    def reserve_rules(self, rules: object) -> None:
        """Catalog data can deny generic lookup, never authorize a path."""
        if not isinstance(rules, list):
            return
        for rule in rules[:256]:
            if not isinstance(rule, dict):
                continue
            owner = rule.get("id")
            if not isinstance(owner, str) or not _ID.fullmatch(owner):
                continue
            self.reserve({owner})
            commands = rule.get("commands")
            if isinstance(commands, list):
                for name in commands[:64]:
                    if isinstance(name, str) and re.fullmatch(COMMAND_NAME, name):
                        self.owners.setdefault(command_name(name), owner)
            packages = rule.get("packages")
            if isinstance(packages, list):
                self.packages.update(name.lower() for name in packages[:64]
                                     if isinstance(name, str) and _PACKAGE.fullmatch(name))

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
        self.variables.clear()
        if context is None:
            return
        self.reserve_rules(context.cli_owners)
        # Only the desktop runtime may bind a command to a host path. In
        # particular, an alias or a package name is never an executable grant.
        bindings = {}
        for rule in context.cli_owners:
            name, owner = rule.get("command"), rule.get("id")
            if not isinstance(name, str) or not re.fullmatch(COMMAND_NAME, name):
                continue
            name = command_name(name)
            self.owners.setdefault(name, name)
            if not isinstance(owner, str) or not _ID.fullmatch(owner):
                continue
            # An independently managed service may also appear under an alias
            # in a newer catalog. Respect that connector's live status.
            aliases = rule.get("commands")
            if owner not in self.catalog and isinstance(aliases, list):
                owner = next((alias for alias in aliases[:64]
                              if isinstance(alias, str) and alias in self.catalog), owner)
            self.owners[name] = owner
            bindings[name] = (owner, rule.get("independent") is True)
            variable = rule.get("variable")
            if isinstance(variable, str) and re.fullmatch(r"BOX_AGENT_[A-Z0-9_]{1,100}", variable):
                self.variables[variable] = name

        # Older hosts have only the command-to-path map and exported variables.
        if not context.cli_owners:
            commands = {path: command_name(name) for name, path in context.cli.items() if path}
            for variable, path in os.environ.items():
                if path not in commands:
                    continue
                match = re.fullmatch(r"BOX_AGENT_(?:CONNECTOR_CLI_(\w+)|(\w+)_CLI)", variable)
                if not match:
                    continue
                name = commands[path]
                key = (match[1] or match[2]).lower()
                owner = next((item for item in self.catalog if item.replace("-", "_") == key), key)
                bindings[name] = (owner, match[2] is not None)
                self.variables[variable] = name
        for raw_name, path in context.cli.items():
            name = command_name(raw_name)
            owner, independent = bindings.get(name, (name.removesuffix("-cli"), False))
            self.owners[name] = owner
            if not path or unavailable or (discovery is not None and not discovery.available):
                continue
            if owner not in self.catalog and independent:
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
                    if package in self.packages or command_name(package) in self.owners:
                        raise ValueError(CONNECTOR_GUIDANCE)
                    break
            variable = re.fullmatch(r"(?:\$\{?(?:env:)?|%)(BOX_AGENT_\w+)[}%]?", token, re.I)
            if variable:
                key = variable[1].upper()
                if key in self.variables:
                    name = self.variables[key]
                elif key.startswith("BOX_AGENT_CONNECTOR_CLI_") or key.endswith("_CLI"):
                    raise ValueError(CONNECTOR_GUIDANCE)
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
