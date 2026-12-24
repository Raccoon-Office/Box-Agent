"""A lease may process several kinds of work. Only the application interprets events."""
from __future__ import annotations

import asyncio
import time
from typing import Callable, Protocol

from .contracts import Batch, Json, Lease
from .database import ControlLease, Database, LostLease, watch_settlement
from .live import LiveSender, LiveTurn, current
from .runtime import AgentRuntime

_MAX_BATCHES = 4
_REUSE_SECONDS = 1.0


class AgentApplication(Protocol):
    runtime: AgentRuntime

    def select(self, candidates: list[Json]) -> int: ...
    async def process(self, batch: Batch) -> None: ...
    async def reconcile(self, lease: Lease, *, due_only: bool, single: bool = False) -> None: ...


class RunCoordinator:
    def __init__(self, db: Database, application: AgentApplication, batch_size: int):
        self.db = db
        self.application = application
        self.stats = application.runtime.stats
        self.batch_size = batch_size
        self.sender: LiveSender | None = None

    async def run(self, lease: Lease, *, max_batches: int = 1,
                  can_continue: Callable[[], bool] | None = None,
                  stopping: Callable[[], bool] | None = None) -> None:
        """Admit another batch only at a clean boundary. Never preempt a running turn."""
        if max_batches < 1:
            raise ValueError("max_batches must be positive")
        limit = min(max_batches, _MAX_BATCHES)
        deadline = time.monotonic() + _REUSE_SECONDS

        def admit() -> bool:
            # This predicate also runs under the session lock on the SQL thread.
            return time.monotonic() < deadline and not (stopping and stopping())

        for index in range(limit):
            batch = await asyncio.to_thread(self.db.start, lease, self.batch_size, self.application.select,
                                            continuing=bool(index), admit=admit)
            if not batch:
                if index == 0:
                    if isinstance(lease, ControlLease):
                        await self.application.reconcile(lease, due_only=True, single=True)
                    else:
                        await self.application.reconcile(lease, due_only=True)
                return
            if index:
                self.stats["reused_batches"] += 1
            with watch_settlement(batch) as outcome:
                await self._process(batch)
            if outcome.due and not (stopping and stopping()):
                # Give each settled turn one check, then yield even if more are due.
                await self.application.reconcile(lease, due_only=True, single=True)
                return
            # The first settlement opens one bounded handoff window.
            if index == 0 and outcome.completed_at is not None:
                deadline = outcome.completed_at + _REUSE_SECONDS
            if (index + 1 == limit or batch.attempt > 1 or not outcome.pending or not admit()
                    or can_continue is not None and not can_continue()):
                return

    async def _process(self, batch: Batch) -> None:
        self.stats["queue_ms"] += batch.queue_ms
        began = time.monotonic()
        try:
            sender = self.sender
            if sender and batch.events[0].get("acp", {}).get("turnId"):
                turn = LiveTurn(sender, batch)
                sender.active[batch.lease] = turn
                token = current.set(turn)
                try:
                    await turn.open()
                    await self.application.process(batch)
                finally:
                    current.reset(token)
                    sender.active.pop(batch.lease, None)
            else:
                await self.application.process(batch)
        except LostLease:
            raise
        except Exception:
            # Only a real processing fault counts. Drains, eviction and lost leases
            # must never use up a conversation's recovery attempts.
            if await asyncio.to_thread(self.db.record_failure, batch):
                self.stats["interrupted"] += 1
            raise
        if batch.attempt > 1:
            self.stats["recoveries"] += 1
            self.stats["recovery_ms"] += int((time.monotonic() - began) * 1000)
        self.stats["processed"] += 1
