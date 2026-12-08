"""Host-neutral task identity carried across sessions, turns, and artifacts."""

from __future__ import annotations

import re
from dataclasses import dataclass

try:
    from uuid import uuid7
except ImportError:  # Python 3.10 through 3.13
    from uuid6 import uuid7


def new_turn_id() -> str:
    """Allocate an RFC 9562 time-ordered ID for a new host turn."""
    return str(uuid7())


_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def normalize_task_id(value: object) -> str | None:
    """Return one safe host-owned task id or ``None`` for invalid input."""
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    return normalized if _TASK_ID_RE.fullmatch(normalized) else None


@dataclass(frozen=True, slots=True)
class TaskContext:
    """Stable logical task identity plus the current host turn."""

    session_id: str
    task_id: str
    turn_id: str


__all__ = ["TaskContext", "new_turn_id", "normalize_task_id"]
