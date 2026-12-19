"""Run-local signalling between external waits and the owning Worker."""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
from typing import Callable

# +1 marks a slow wait, -1 ends it, 0 checks re-entry after interruption
# (including a retry while the previous model read drains). Runner loop only.
WaitSignal = Callable[[str, int], asyncio.Event | None]
remote_wait: ContextVar[WaitSignal | None] = ContextVar("cloud_remote_wait", default=None)
