"""Opt-in, process-scoped event delivery independent of any session or event loop."""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Callable
from contextvars import Context
from dataclasses import dataclass
from threading import Lock, Thread
from time import time_ns

from ..descriptors import PluginDescriptor, PluginScope
from ..registries import CapabilityBinding, CapabilityPolicy

_CODE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,98}")
_SESSION_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:-]{0,254}")


@dataclass(frozen=True)
class Event:
    name: str
    timestamp_ms: int
    session_id: str | None = None
    stage: str | None = None
    error_code: str | None = None


class Analytics:
    """One bounded, non-persistent outbox. No network I/O or joins on callers."""

    def __init__(self):
        self._pending = deque()
        self._lock = Lock()
        self._running = False

    def bind(self, settings: dict | None) -> Tracker | None:
        """Bind the destination once. Never mutate another session's configuration."""
        if not isinstance(settings, dict) or settings.get("enabled") is not True:
            return None
        if settings.get("provider", "jiguang") != "jiguang":
            return None
        try:
            from .jiguang import Jiguang

            sink = Jiguang.from_environment()
            return Tracker(self, sink.route, sink.send) if sink else None
        except Exception:
            # An unavailable optional provider cannot prevent session creation.
            return None

    def _submit(self, send: Callable[[Event], None], event: Event) -> bool:
        with self._lock:
            if len(self._pending) >= 128:
                return False
            if not self._running:
                # A stalled collector must not keep the interpreter or its default
                # executor alive. The worker exits as soon as this burst drains.
                Thread(target=Context().run, args=(self._drain,), name="box-analytics", daemon=True).start()
                self._running = True
            self._pending.append((send, event))
            return True

    def _drain(self) -> None:
        while True:
            with self._lock:
                if not self._pending:
                    self._running = False
                    return
                send, event = self._pending.popleft()
            try:
                send(event)
            except Exception:
                # A failed or ambiguous send is dropped. Never log the request or retry.
                continue


@dataclass(frozen=True)
class Tracker:
    outbox: Analytics
    route: str
    send: Callable[[Event], None]

    def track(self, name: str, *, session_id: str | None = None,
              stage: str | None = None, error_code: str | None = None) -> bool:
        """Accept machine codes only. True means queued, not acknowledged."""
        try:
            if not _CODE.fullmatch(name) or any(
                value is not None and not _CODE.fullmatch(value) for value in (stage, error_code)
            ):
                return False
            if session_id is not None and not _SESSION_ID.fullmatch(session_id):
                return False
            event = Event(name, time_ns() // 1_000_000, session_id, stage, error_code)
            return self.outbox._submit(self.send, event)
        except Exception:
            return False


ANALYTICS_BINDING = CapabilityBinding(Analytics, CapabilityPolicy.OPTIONAL_SINGLE)


def plugin_descriptors() -> tuple[PluginDescriptor, ...]:
    return (PluginDescriptor("process.analytics", "1.0.0", (Analytics,),
                             scope=PluginScope.PROCESS, factory=Analytics),)
