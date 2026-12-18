"""A lease may process several kinds of work. Only the application interprets events."""
from __future__ import annotations

import asyncio
import time
from typing import Protocol

from .contracts import Batch, Json, Lease
from .database import Database, LostLease
from .runtime import AgentRuntime


class AgentApplication(Protocol):
    runtime: AgentRuntime

    def select(self, candidates: list[Json]) -> int: ...
    async def process(self, batch: Batch) -> None: ...
    async def reconcile(self, lease: Lease, *, due_only: bool) -> None: ...


class RunCoordinator:
    def __init__(self, db: Database, application: AgentApplication, batch_size: int):
        self.db = db
        self.application = application
        self.stats = application.runtime.stats
        self.batch_size = batch_size

    async def run(self, lease: Lease) -> None:
        batch = await asyncio.to_thread(self.db.start, lease, self.batch_size, self.application.select)
        if not batch:
            await self.application.reconcile(lease, due_only=True)
            return
        self.stats["queue_ms"] += batch.queue_ms
        began = time.monotonic()
        try:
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
