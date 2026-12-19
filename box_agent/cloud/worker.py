"""Claim/renew/drain independently of the model loop and stream transport."""
from __future__ import annotations

import asyncio
import logging
import os
import time
import traceback
from collections import Counter
from uuid import uuid4

from . import log_binding, wakeup
from .contracts import Lease
from .coordinator import AgentApplication, RunCoordinator
from .live import LiveSender
from .database import Database, LostLease
from .rpc import grant_wait
from .supervisor import RunnerPool
from .transport import EventSource
from .wait_capacity import remote_wait

_log = logging.getLogger(__name__)


def _fault(exc: Exception) -> str:
    """Report the failure site without including input, URLs or exception messages."""
    for _ in range(8):
        if not isinstance(exc.__cause__, Exception):
            break
        exc = exc.__cause__
    site = traceback.extract_tb(exc.__traceback__, limit=-1)
    location = f" {os.path.basename(site[0].filename)}:{site[0].lineno}" if site else ""
    return type(exc).__name__ + location


class Worker:
    def __init__(self, application: AgentApplication | None, *, lease_seconds: float = 30,
                 role: str = "all", relay_db: Database | None = None,
                 grant_slots: int = 1, tenant_concurrency: int = 0,
                 concurrency: int = 8, batch_size: int = 16, drain_seconds: float = 30):
        self.application = application
        self.role = role
        self.runtime = application.runtime if application else None
        self.db = self.runtime.db if self.runtime else relay_db
        if self.db is None or (role in ("runner", "all")) != bool(application):
            raise ValueError("invalid cloud worker dependencies")
        self.coordinator = RunCoordinator(self.db, application, batch_size) if application else None
        self.name = uuid4().hex
        self.lease_seconds = lease_seconds
        self.concurrency = concurrency
        self.drain_seconds = drain_seconds
        self.stats = self.runtime.stats if self.runtime else Counter()
        self.stopping = asyncio.Event()
        self._stop_io = asyncio.Event()
        self.grant_slots = grant_slots
        self.tenant_concurrency = tenant_concurrency
        self._remote: dict[Lease, str] = {}
        self._ready_at: dict[Lease, float] = {}
        self._waiting: set[Lease] = set()
        self._resuming: dict[Lease, asyncio.Event] = {}
        self._reserving = False
        self._capacity = asyncio.Event()
        self.changed = asyncio.Event()
        self.published = asyncio.Event()
        self.internal = False
        self._busy = 0
        self._running: dict[asyncio.Task, Lease] = {}
        self._hints: dict[str, None] = {}
        self._refill = True

    def _limit(self) -> int:
        # Limit new reservations only. At the ceiling a second blocked run
        # must still be able to give the first ready run its foreground slot.
        remote = len(self._remote)
        grants = len(self._waiting) - remote
        return self.concurrency + min(self.concurrency, remote) + min(self.grant_slots, grants)

    def _tenant_usage(self, releasing: Lease | None = None) -> Counter[str]:
        # A remote request still spends the tenant's quota. Only the existing
        # human approval policy relinquishes both quotas.
        return Counter(lease.scope.tenant_id for lease in self._running.values()
                       if lease != releasing and (lease not in self._waiting or lease in self._remote))

    def _wait_state(self) -> None:
        self.stats["waiting_grants"] = len(self._waiting) - len(self._remote)
        self.stats["resuming"] = len(self._resuming)
        self._refill = True
        self._capacity.set()
        self.changed.set()

    def _leave_wait(self, lease: Lease) -> None:
        self._waiting.discard(lease)
        kind = self._remote.pop(lease, None)
        if kind:
            self.stats["waiting_" + kind] -= 1
        self._resuming.pop(lease, None)
        self._ready_at.pop(lease, None)

    def _resume_ready(self) -> None:
        if not self._resuming:
            return
        tenants = self._tenant_usage() if self.tenant_concurrency else Counter()
        # PG can reserve only one slot. Other slots are still usable while
        # waiting for the result. Remote calls already hold their tenant quota.
        used = len(self._running) - len(self._waiting) + int(self._reserving)
        for lease, ticket in tuple(self._resuming.items()):
            if used >= self.concurrency:
                break
            tenant = lease.scope.tenant_id
            if lease not in self._remote:
                if self.tenant_concurrency and (self._reserving or tenants[tenant] >= self.tenant_concurrency):
                    continue
                tenants[tenant] += 1
            self.stats["resume_ms"] += int((time.monotonic() - self._ready_at[lease]) * 1000)
            self.stats["resumed"] += 1
            self._leave_wait(lease)
            ticket.set()
            used += 1
        self.stats["waiting_grants"] = len(self._waiting) - len(self._remote)
        self.stats["resuming"] = len(self._resuming)

    async def _renew(self, lease: Lease) -> None:
        while True:
            await asyncio.sleep(self.lease_seconds / 3)
            deadline = await asyncio.to_thread(self.db.renew, lease, self.lease_seconds)
            sender = self.coordinator.sender
            if sender and lease in sender.active:
                sender.active[lease].expires = time.time() + (deadline - time.monotonic())

    def _saturated(self, releasing: Lease | None = None) -> tuple[str, ...]:
        if not self.tenant_concurrency:
            return ()
        active = self._tenant_usage(releasing)
        return tuple(tenant for tenant, count in active.items() if count >= self.tenant_concurrency)

    async def _run(self, lease: Lease, *, continuous: bool = False) -> None:
        assert self.coordinator is not None

        def can_continue() -> bool:
            # A parked peer uses an in-flight slot, not this turn's foreground
            # slot. A ready peer still has priority over another prompt.
            used = len(self._running) - len(self._waiting) + int(self._reserving)
            if (self.stopping.is_set() or self._resuming or lease in self._waiting
                    or used > self.concurrency or len(self._running) > self._limit()):
                return False
            return not self.tenant_concurrency or self._tenant_usage()[lease.scope.tenant_id] <= self.tenant_concurrency

        # Contexts can outlive the run (e.g. a shielded device reply).
        # A closed owner must never lend or reacquire a slot.
        live = continuous
        pending: Counter[str] = Counter()

        def notify(kind: str, change: int) -> asyncio.Event | None:
            if not live:
                return None
            if change > 0:
                if not pending and lease not in self._waiting:
                    self._waiting.add(lease)
                    if kind != "grant":
                        self._remote[lease] = kind
                        self.stats["waiting_" + kind] += 1
                        self.stats[kind + "_yields"] += 1
                pending[kind] += 1
            elif change < 0:
                if not pending[kind]:
                    return self._resuming.get(lease)
                pending[kind] -= 1
                if not pending[kind]:
                    del pending[kind]
            elif kind != "model" or self._remote.get(lease) != "model" or lease in self._resuming:
                return self._resuming.get(lease)
            # A timed-out read can still be draining when its retry starts.
            # Re-enter now, but keep the old pending count until cleanup ends.
            if change <= 0 and lease in self._waiting and lease not in self._resuming:
                self._resuming[lease] = asyncio.Event()
                self._ready_at[lease] = time.monotonic()
            self._resume_ready()
            self._wait_state()
            return self._resuming.get(lease)

        def permission(owner: Lease, change: int) -> asyncio.Event | None:
            return notify("grant", change) if owner == lease else None

        token = grant_wait.set(permission)
        io_token = remote_wait.set(notify if continuous else None)
        try:
            await self.coordinator.run(lease, max_batches=4 if continuous else 1,
                                        can_continue=can_continue, stopping=self.stopping.is_set,
                                        saturated_after_release=lambda: self._saturated(lease))
        finally:
            live = False
            remote_wait.reset(io_token)
            grant_wait.reset(token)
            if lease in self._resuming:
                self.stats["resume_abandoned"] += 1
                self._resuming.pop(lease)
                self._ready_at.pop(lease)
                self.stats["resuming"] = len(self._resuming)
            # A cancelled waiter has no runnable foreground. Keep it excluded
            # until complete() removes the owner after its fenced release.

    async def _owned(self, lease: Lease, *, reserved: bool = False) -> None:
        if reserved:
            # A slow Mongo claim or cold recovery must not stall other sessions.
            before_bind = time.monotonic()
            try:
                await asyncio.to_thread(self.db.bind_log, lease, self.lease_seconds)
                self.stats["bind_ms"] += int((time.monotonic() - before_bind) * 1000)
            except Exception as exc:
                self.stats["bind_failures"] += 1
                _log.warning("log acquisition deferred (%s)", _fault(exc))
                try:
                    await asyncio.to_thread(self.db.release, lease, 1)
                except Exception:
                    self.stats["release_failures"] += 1
                return
        # Shutdown may race with reservation or a slow log acquisition.
        if self.stopping.is_set():
            await self._release(lease, 0)
            return
        work = asyncio.create_task(self._run(lease, continuous=reserved))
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
            _log.warning("assistant run deferred (%s)", _fault(exc))
        finally:
            for task in (work, renew):
                task.cancel()
            await asyncio.gather(work, renew, return_exceptions=True)
            self.stats["active"] -= 1
            self.stats["busy_ms"] += int((time.monotonic() - started) * 1000)
            await self._release(lease, delay)

    async def _release(self, lease: Lease, delay: float) -> None:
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

    async def _loop(self, name: str, action, pause: float, *, io: bool = False) -> None:
        stop = self._stop_io if io else self.stopping
        delay = pause
        active_until = 0.0
        while not stop.is_set():
            try:
                if name == "published":
                    self.published.clear()
                n = await action()
                self.stats[name + "_polls"] += 1
                if n:
                    self.stats[name] += int(n)
                    delay = pause
                    if name == "received":
                        # Short gaps between turns are still interactive traffic.
                        active_until = time.monotonic() + 2
                    if name != "published" or n >= 64:
                        continue
                if name == "claims" and self.runtime:
                    self.runtime.cache.evict()
            except Exception as exc:
                self.stats[name + "_failures"] += 1
                _log.warning("%s temporarily unavailable (%s)", name, type(exc).__name__)
                await asyncio.sleep(0.5)
            if name == "published":
                try:
                    await asyncio.wait_for(self.published.wait(), delay)
                    delay = pause
                    await asyncio.sleep(.004)  # coalesce outputs from concurrent sessions
                except asyncio.TimeoutError:
                    delay = min(.2, delay * 2)
            else:
                await asyncio.sleep(delay)
                if name == "received" and time.monotonic() > active_until:
                    delay = min(.12, delay * 2)

    @property
    def free(self) -> int:
        return max(0, self._limit() - self._busy - len(self._hints))

    def publish(self) -> None:
        self.published.set()
        self.changed.set()

    def offer(self, sid: str, control: bool = False) -> bool:
        """Hints are disposable. No capacity or ownership is granted over IPC."""
        if control:
            wakeup.signal(sid)
            return True
        if self.stopping.is_set():
            return False
        if sid and sid not in self._hints:
            if not self.free:
                self._refill = True
                self._capacity.set()
                return False
            self._hints[sid] = None
        if not sid:
            self._refill = True
        self._capacity.set()
        return True

    async def _schedule(self) -> None:
        running = self._running
        local_streak = 0
        oldest_first = False

        def complete(task: asyncio.Task) -> None:
            nonlocal oldest_first
            # Drain the oldest eligible work across all slots released together.
            # A global miss restores direct hints for idle capacity.
            oldest_first = True
            lease = running.pop(task, None)
            if lease in self._waiting:
                self._leave_wait(lease)
                self._wait_state()
            self._resume_ready()
            self._busy = len(running) + int(self._reserving)
            self._refill = True
            self._capacity.set()
            self.changed.set()

        async def dispatch() -> bool:
            nonlocal local_streak, oldest_first
            # An idle process sleeps through normal traffic assigned elsewhere.
            # Release, deadline recovery and periodic oldest-first turns keep
            # dropped hints and older sessions runnable under continuous load.
            while not self.stopping.is_set():
                self._capacity.clear()
                if len(running) < self._limit():
                    if self._refill or self._hints:
                        break
                    try:
                        interval = .15 if self.role == "runner" and not self.internal else .8
                        await asyncio.wait_for(self._capacity.wait(), interval)
                    except asyncio.TimeoutError:
                        self._refill = True
                else:
                    await self._capacity.wait()
            if self.stopping.is_set():
                return False
            full = self._saturated()
            sid = None
            if self._hints and not oldest_first and local_streak < 8:
                sid = next(iter(self._hints))
                self._hints.pop(sid)
                local_streak += 1
            else:
                self._refill = False
                oldest_first = False
                local_streak = 0
            self._reserving = True
            self._busy = len(running) + 1
            try:
                lease = await asyncio.to_thread(self.db.reserve, self.name, self.lease_seconds,
                                                saturated=full, sid=sid)
                if not lease:
                    return False
                self._hints.pop(lease.key, None)
                if sid is None:
                    oldest_first = True
                    self._refill = True  # drain existing backlog while there is room
                task = asyncio.create_task(self._owned(lease, reserved=True))
                running[task] = lease
                task.add_done_callback(complete)
                return True
            finally:
                self._reserving = False
                self._resume_ready()
                self._busy = len(running)
                self.changed.set()

        try:
            await self._loop("claims", dispatch, 0)
            await asyncio.gather(*running)
        finally:
            for task in running:
                task.cancel()
            await asyncio.gather(*running, return_exceptions=True)

    async def serve(self, transport: EventSource | None, *, runners: RunnerPool | None = None) -> None:
        tasks = []
        if self.role != "runner" and transport is None:
            raise ValueError("missing cloud relay")
        if runners:
            self.published = runners.published
        live_sender = None
        if isinstance(transport, EventSource):
            transport.output_stats = self.stats
            if self.coordinator:
                self.coordinator.sender = LiveSender(transport, self.concurrency)
                live_sender = asyncio.create_task(self.coordinator.sender.serve())
                tasks.append(live_sender)

        def notify(sid: str, owner: str) -> bool:
            if runners:
                return runners.offer(sid, owner)
            if self.runtime and (not owner or owner == self.name):
                return self.offer(sid, bool(owner))
            return False

        def admitted(sid: str, owner: str, ready: bool, control: bool) -> str:
            if control or not ready:
                self.publish()
            if owner:
                if control and not notify(sid, owner):
                    return owner + ":" + sid
            elif ready and not notify(sid, ""):
                return "ready"
            return ""

        if transport and self.role in ("all", "relay", "receiver"):
            if isinstance(transport, EventSource):
                transport.on_admit = admitted
                if runners or self.runtime:
                    tasks.append(asyncio.create_task(self._loop(
                        "notices", lambda: transport.listen(notify, self._stop_io), 1, io=True)))
            tasks.append(asyncio.create_task(self._loop("received", transport.receive, .04, io=True)))
            tasks.append(asyncio.create_task(self._loop("authority_checks", transport.answer_authority, .01, io=True)))
        if transport and self.role in ("all", "relay", "publisher"):
            tasks.append(asyncio.create_task(self._loop("published", transport.publish, .04, io=True)))
            if transport.output_ack:
                tasks.append(asyncio.create_task(self._loop("replayed", transport.reconcile, .5, io=True)))
        scheduler = None
        if runners:
            scheduler = asyncio.create_task(runners.serve(self.stopping))
        elif self.runtime:
            scheduler = asyncio.create_task(self._schedule())
        if scheduler:
            tasks.append(scheduler)
        if self.runtime and self.db.mongo is not None and self.db.compact_interval:
            async def maintain() -> None:
                outcome = await asyncio.to_thread(log_binding.maintain_one, self.db, self.name, self.lease_seconds)
                if outcome:
                    self.stats["log_" + outcome] += 1

            tasks.append(asyncio.create_task(self._loop("maintenance", maintain, 1.0)))
        unsubscribe = wakeup.on_publish(self.publish)
        stop = asyncio.create_task(self.stopping.wait())
        try:
            done, _ = await asyncio.wait([stop, *tasks], return_when=asyncio.FIRST_COMPLETED)
            if not self.stopping.is_set():
                for task in done:
                    task.result()
                raise RuntimeError("cloud worker loop stopped")
        finally:
            self.stopping.set()
            self._capacity.set()
            stop.cancel()
            await asyncio.gather(stop, return_exceptions=True)
            deadline = time.monotonic() + self.drain_seconds
            # In-flight device requests still need publication, admission checks
            # and replies while the scheduler drains its current leases.
            if scheduler:
                await asyncio.wait([scheduler], timeout=self.drain_seconds)
            self._stop_io.set()
            if live_sender:
                live_sender.cancel()
                self.coordinator.sender = None
            unsubscribe()
            self.published.set()
            _, running = await asyncio.wait(tasks, timeout=max(0, deadline - time.monotonic()))
            for task in running:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if self.runtime:
                self.runtime.cache.evict(all_logs=True)
            if transport and self.role in ("all", "relay", "publisher") and time.monotonic() < deadline:
                try:
                    count = await asyncio.wait_for(transport.publish(), deadline - time.monotonic())
                    self.stats["published"] += count
                except Exception:
                    self.stats["published_failures"] += 1  # A successor owns the durable backlog.
