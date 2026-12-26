"""Explicit, host-approved worker bindings. No task-text routing."""
from __future__ import annotations

from typing import Any
from ..agent_profiles import Role


class WorkerModels:
    def __init__(self, primary: Any, clients: dict[str, Any] | None = None,
                 defaults: dict[str, str] | None = None) -> None:
        self.clients = {**(clients or {}), "primary": primary}
        self.defaults = defaults or {}

    def choose(self, role: Role, alias: str | None = None) -> str:
        for key in (alias, self.defaults.get(role.value), self.defaults.get("default"), "primary"):
            if key and key in self.clients:
                return key
        return "primary"

    def identity(self, alias: str) -> str:
        client = self.clients[alias]
        return str(getattr(client, "model", "") or alias)

    def available(self, alias: str, identity: str) -> bool:
        return alias in self.clients and identity == self.identity(alias)

