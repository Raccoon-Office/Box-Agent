"""Claim/renew/drain independently of the model loop and stream transport."""
from __future__ import annotations

import asyncio
import logging
import time
from uuid import uuid4

from .contracts import Lease
from .coordinator import AgentApplication, RunCoordinator
from .database import LostLease
from .transport import EventSource

_log = logging.getLogger(__name__)


class Worker:
    def __init__(self, application: AgentApplication, *, lease_seconds: float = 30,
                 concurrency: int = 8, batch_size: int = 16, drain_seconds: float = 30):
        self.application = application
        self.runtime = application.runtime
        self.db = self.runtime.db
        self.coordinator = RunCoordinator(self.db, application, batch_size)
        self.name = uuid4().hex
        self.lease_seconds = lease_seconds
        self.concurrency = concurrency
        self.drain_seconds = drain_seconds
        self.stats = self.runtime.stats
        self.stopping = asyncio.Event()

    async def _renew(self, lease: Lease) -> None:
        while True:
            await asyncio.sleep(self.lease_seconds / 3)
            await asyncio.to_thread(self.db.renew, lease, self.lease_seconds)

    async def _run(self, lease: Lease) -> None:
        await self.coordinator.run(lease)

    async def _owned(self, lease: Lease) -> None:
        work = asyncio.create_task(self._run(lease))
        renew = asyncio.create_task(self._renew(lease))
        self.stats["active"] += 1
        started = time.monotonic()
        delay = 0.0
        try:
            done, _ = await asyncio.wait([work, renew], return_when=asyncio.FIRST_COMPLETED)
            if renew in done:
                renew.result()
            work.result()
        except LostLease:
            self.stats["lost_lease"] += 1
        except Exception as exc:
            self.stats["run_failures"] += 1
            delay = 1.0
            _log.warning("assistant run deferred (%s)", type(exc).__name__)
        finally:
            for task in (work, renew):
                task.cancel()
            await asyncio.gather(work, renew, return_exceptions=True)
            self.stats["active"] -= 1
            self.stats["busy_ms"] += int((time.monotonic() - started) * 1000)
            try:
                await asyncio.to_thread(self.db.release, lease, delay)
            except LostLease:
                pass
            except Exception as exc:
                _log.warning("lease release deferred (%s)", type(exc).__name__)

    async def once(self) -> bool:
        lease = await asyncio.to_thread(self.db.claim, self.name, self.lease_seconds)
        if not lease:
            return False
        await self._owned(lease)
        return True

    async def _loop(self, name: str, action, pause: float) -> None:
        while not self.stopping.is_set():
            try:
                n = await action()
                if n:
                    self.stats[name] += int(n)
                    continue
                self.runtime.cache.evict()
            except Exception as exc:
                self.stats[name + "_failures"] += 1
                _log.warning("%s temporarily unavailable (%s)", name, type(exc).__name__)
                await asyncio.sleep(0.5)
            await asyncio.sleep(pause)

    async def _schedule(self) -> None:
        running: set[asyncio.Task] = set()

        async def dispatch() -> bool:
            if len(running) >= self.concurrency:
                await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
                return False
            lease = await asyncio.to_thread(self.db.claim, self.name, self.lease_seconds)
            if not lease:
                return False
            task = asyncio.create_task(self._owned(lease))
            running.add(task)
            task.add_done_callback(running.discard)
            return True

        try:
            await self._loop("claims", dispatch, 0.05)
            await asyncio.gather(*running)
        finally:
            for task in running:
                task.cancel()
            await asyncio.gather(*running, return_exceptions=True)

    async def serve(self, transport: EventSource) -> None:
        tasks = [asyncio.create_task(self._loop("received", transport.receive, 0.04)),
                 asyncio.create_task(self._loop("published", transport.publish, 0.04))]
        tasks.append(asyncio.create_task(self._schedule()))
        try:
            await self.stopping.wait()
        finally:
            self.stopping.set()
            _, running = await asyncio.wait(tasks, timeout=self.drain_seconds)
            for task in running:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self.runtime.cache.evict(all_logs=True)
