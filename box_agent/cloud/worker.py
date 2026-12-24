"""Run sessions admitted by this instance, fenced by their connection and lease."""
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
from .supervisor import RunnerChannel, RunnerPool

_log = logging.getLogger(__name__)
DEFAULT_CONCURRENCY = 32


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
                 gateway_db: Database | None = None,
                 grant_slots: int = 1, tenant_concurrency: int = 0,
                 concurrency: int = DEFAULT_CONCURRENCY, batch_size: int = 16, drain_seconds: float = 30):
        self.application = application
        self.runtime = application.runtime if application else None
        self.db = self.runtime.db if self.runtime else gateway_db
        if self.db is None:
            raise ValueError("invalid cloud worker dependencies")
        self.coordinator = RunCoordinator(self.db, application, batch_size) if application else None
        self.name = uuid4().hex
        self.lease_seconds = lease_seconds
        self.concurrency = concurrency
        self.drain_seconds = drain_seconds
        self.stats = self.runtime.stats if self.runtime else Counter()
        self.stopping = asyncio.Event()
        self.grant_slots = grant_slots
        self.tenant_concurrency = tenant_concurrency
        self._ready_at: dict[Lease, float] = {}
        self._waiting: set[Lease] = set()
        self._resuming: dict[Lease, asyncio.Event] = {}
        self._reserving = False
        self._capacity = asyncio.Event()
        self.changed = asyncio.Event()
        self._running: dict[asyncio.Task, Lease] = {}
        self._hints: dict[str, str | None] = {}
        self._channel: RunnerChannel | None = None
        self._deferred: dict[str, tuple[str | None, tuple[str, ...]]] = {}
        self._reservation: tuple[str, str | None] | None = None
        self._revoked: dict[Lease, asyncio.Event] = {}

    def _limit(self) -> int:
        # Model and tool I/O keep their slot. Only a human permission prompt
        # allows another session in, once per lease and within the grant budget.
        return self.concurrency + min(self.grant_slots, len(self._waiting))

    def _tenant_usage(self, releasing: Lease | None = None) -> Counter[str]:
        return Counter(lease.scope.tenant_id for lease in self._running.values()
                       if lease != releasing and lease not in self._waiting)

    def _leave_wait(self, lease: Lease) -> None:
        self._waiting.discard(lease)
        self._resuming.pop(lease, None)
        self._ready_at.pop(lease, None)

    def _resume_grants(self) -> None:
        """Give answered approvals their slots back before admitting new sessions."""
        # A reservation counts immediately. Its tenant is unknown until PG
        # returns, so don't grant a second slot against the same tenant limit.
        if self._resuming and not (self.tenant_concurrency and self._reserving):
            used = len(self._running) - len(self._waiting) + int(self._reserving)
            tenants = self._tenant_usage() if self.tenant_concurrency else Counter()
            for lease, ticket in tuple(self._resuming.items()):
                if used >= self.concurrency:
                    break
                tenant = lease.scope.tenant_id
                if self.tenant_concurrency and tenants[tenant] >= self.tenant_concurrency:
                    continue
                if self._revoked[lease].is_set():
                    continue
                self.stats["resume_ms"] += int((time.monotonic() - self._ready_at[lease]) * 1000)
                self.stats["resumed"] += 1
                self._leave_wait(lease)
                ticket.set()
                used += 1
                tenants[tenant] += 1
        self.stats["waiting_grants"] = len(self._waiting)
        self.stats["resuming"] = len(self._resuming)

    async def _renew(self, lease: Lease) -> None:
        while True:
            try:
                await asyncio.wait_for(self._revoked[lease].wait(), self.lease_seconds / 3)
                raise LostLease(lease.key)
            except asyncio.TimeoutError:
                pass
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
            if self.stopping.is_set() or self._resuming or lease in self._waiting:
                return False
            if self._channel and self._channel.backlogged:
                return False
            if any(sid != lease.key for sid in self._hints):
                return False
            return not self.tenant_concurrency or self._tenant_usage()[lease.scope.tenant_id] <= self.tenant_concurrency

        # A shielded permission callback can outlive the run.
        live = continuous
        pending = 0

        def permission(owner: Lease, change: int) -> asyncio.Event | None:
            nonlocal pending
            if not live or owner != lease or self._revoked[lease].is_set():
                return None
            if change > 0:
                if not pending:
                    self._waiting.add(lease)
                pending += 1
            elif change < 0 and pending:
                pending -= 1
                # The first answer can do work while sibling prompts are
                # outstanding. All concurrent answers share this same ticket.
                if lease in self._waiting and lease not in self._resuming:
                    self._resuming[lease] = asyncio.Event()
                    self._ready_at[lease] = time.monotonic()
            else:
                return self._resuming.get(lease)
            self._resume_grants()
            self._capacity.set()
            self.changed.set()
            return self._resuming.get(lease)

        token = grant_wait.set(permission)
        try:
            await self.coordinator.run(lease, max_batches=4 if continuous else 1,
                                        can_continue=can_continue, stopping=self.stopping.is_set)
        finally:
            live = False
            grant_wait.reset(token)
            if lease in self._resuming:
                self.stats["resume_abandoned"] += 1
                self._resuming.pop(lease)
                self._ready_at.pop(lease)
                self.stats["resuming"] = len(self._resuming)
            # A cancelled approval stays excluded until the fenced release.

    async def _owned(self, lease: Lease, *, reserved: bool = False) -> None:
        if not reserved:
            self._revoked[lease] = asyncio.Event()
        try:
            await self._execute(lease, reserved=reserved)
        finally:
            self._revoked.pop(lease)

    async def _execute(self, lease: Lease, *, reserved: bool) -> None:
        if reserved:
            if self.stopping.is_set() or self._revoked[lease].is_set():
                await asyncio.to_thread(self.db.abandon_reservation, lease)
                return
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
        if self.stopping.is_set() or self._revoked[lease].is_set():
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
            if lease.binding:
                wakeup.publish(lease.key, lease.binding)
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
            ready = await asyncio.to_thread(self.db.release, lease, delay)
            if ready and not delay and lease in self._revoked and not self._revoked[lease].is_set():
                if self._channel and lease.binding:
                    self._channel.requeue(lease.key, lease.binding)
                else:
                    self.offer(lease.key, binding=lease.binding)
        except LostLease:
            pass
        except Exception as exc:
            _log.warning("lease release deferred (%s)", type(exc).__name__)

    @property
    def free(self) -> int:
        if self.stopping.is_set():
            return 0
        # Recovery and admission can both offer the same sid. Keep its hint
        # for a possible follow-up, but charge only independently runnable sids.
        remaining = self._limit() - len(self._running) - int(self._reserving)
        if remaining <= 0 or not self._hints:
            return max(0, remaining)
        queued = self._hints.keys() - {lease.key for lease in self._running.values()}
        if self._reservation:
            queued.discard(self._reservation[0])
        return max(0, remaining - len(queued))

    def queued(self, sid: str) -> bool:
        # Deferred tenant work can acquire control-only eligibility while
        # its tenant stays saturated. It still needs deadline discovery.
        return sid in self._hints

    def dispatch(self, sid: str, owner: str, binding: str, epoch: int, channel: str, body: dict) -> None:
        if owner == self.name:
            wakeup.deliver(sid, binding, epoch, channel, body)

    def offer(self, sid: str, control: bool = False, *, binding: str | None = None) -> bool:
        """Keep one local ticket per session. Control messages never wait for capacity."""
        if not sid:
            return False
        if control:
            wakeup.signal(sid)
            return True
        if self.stopping.is_set():
            return False
        self._deferred.pop(sid, None)
        if sid not in self._hints and len(self._hints) + len(self._deferred) >= max(1024, 64 * self.concurrency):
            self.stats["queue_full"] += 1
            if not self._deferred:
                return False
            # A tenant at its limit must not fill every slot with blocked work.
            # The connection's repair pass can offer the displaced ticket again.
            self._deferred.popitem()
        self._hints[sid] = binding
        self._capacity.set()
        self.changed.set()
        return True

    def detach(self, sid: str, binding: str) -> None:
        """A delayed close for the old connection must spare its replacement."""
        if self._hints.get(sid) == binding:
            del self._hints[sid]
        if sid in self._deferred and self._deferred[sid][0] == binding:
            del self._deferred[sid]
        if self._reservation == (sid, binding):
            self._reservation = None
        for lease, revoked in self._revoked.items():
            if (lease.key, lease.binding) == (sid, binding):
                revoked.set()
        self._capacity.set()
        self.changed.set()

    async def _schedule(self) -> None:
        running = self._running

        def complete(task: asyncio.Task) -> None:
            lease = running.pop(task)
            self._revoked.pop(lease, None)
            if lease in self._waiting:
                self._leave_wait(lease)
            self._resume_grants()
            self._capacity.set()
            self.changed.set()

        try:
            while not self.stopping.is_set():
                self._capacity.clear()
                full = self._saturated()
                for sid, (binding, blocked) in tuple(self._deferred.items()):
                    if not set(blocked).issubset(full):
                        self._hints[sid] = binding
                        del self._deferred[sid]
                busy = {lease.key for lease in running.values()}
                sid = next((key for key in self._hints if key not in busy), None)
                if sid is None or len(running) >= self._limit():
                    try:
                        await asyncio.wait_for(self._capacity.wait(), 30)
                    except asyncio.TimeoutError:
                        self.runtime.cache.evict()
                    continue
                binding = self._hints.pop(sid)
                self._reserving = True
                self._reservation = (sid, binding)
                try:
                    lease = await asyncio.to_thread(self.db.reserve, self.name, self.lease_seconds,
                                                    sid=sid, binding=binding, saturated=full)
                    self.stats["claim_attempts"] += 1
                    if self._reservation is None:
                        if lease:
                            await asyncio.to_thread(self.db.abandon_reservation, lease)
                    elif lease:
                        self.stats["claims"] += 1
                        # Register before scheduling, so an immediate disconnect
                        # can revoke a lease even before its task starts.
                        self._revoked[lease] = asyncio.Event()
                        task = asyncio.create_task(self._owned(lease, reserved=True))
                        running[task] = lease
                        task.add_done_callback(complete)
                    elif full and sid not in self._hints:
                        self._deferred[sid] = (binding, full)
                except Exception as exc:
                    self.stats["claim_failures"] += 1
                    _log.warning("reservation deferred (%s)", _fault(exc))
                    if self._reservation and sid not in self._hints:
                        self.offer(sid, binding=binding)
                    await asyncio.sleep(.25)
                finally:
                    self._reservation = None
                    self._reserving = False
                    self._resume_grants()
                    self.changed.set()
            await asyncio.gather(*running)
        finally:
            for task in running:
                task.cancel()
            await asyncio.gather(*running, return_exceptions=True)

    async def _maintain(self) -> None:
        while not self.stopping.is_set():
            try:
                outcome = await asyncio.to_thread(log_binding.maintain_one, self.db, self.name, self.lease_seconds)
                if outcome:
                    self.stats["log_" + outcome] += 1
            except Exception as exc:
                self.stats["maintenance_failures"] += 1
                _log.warning("maintenance deferred (%s)", _fault(exc))
            try:
                await asyncio.wait_for(self.stopping.wait(), 1)
            except asyncio.TimeoutError:
                pass

    async def serve_runner(self) -> None:
        """A private subprocess receives only its own parent's commands."""
        channel = RunnerChannel(self)
        self._channel = channel
        channel.listen()
        await self.serve(channel)

    async def serve(self, transport, *, runners: RunnerPool | None = None) -> None:
        if bool(self.runtime) == bool(runners):
            raise ValueError("expected one local execution strategy")

        def admitted(sid: str, owner: str, ready: bool, control: bool) -> None:
            binding = transport.binding(sid)
            if not binding:
                return
            if control or not ready:
                transport.notify_output(sid)
            if ready and not owner:
                (runners or self).offer(sid, binding=binding)

        tasks = []
        if transport:
            if self.coordinator:
                self.coordinator.sender = LiveSender(transport, self.db)
            if not isinstance(transport, RunnerChannel):
                transport.dispatch = (runners or self).dispatch
                transport.queued = (runners or self).queued
                transport.on_admit = admitted
                transport.on_detach = (runners or self).detach
        if runners:
            runners.transport = transport
            tasks.append(asyncio.create_task(runners.serve(self.stopping)))
        else:
            tasks.append(asyncio.create_task(self._schedule()))
            if self.db.mongo is not None and self.db.compact_interval:
                tasks.append(asyncio.create_task(self._maintain()))
        heartbeat = None
        if isinstance(transport, RunnerChannel):
            heartbeat = asyncio.create_task(transport.report())
        unsubscribe = wakeup.on_publish(transport.notify_output) if transport else None
        stop = asyncio.create_task(self.stopping.wait())
        watched = [stop, *tasks]
        if heartbeat:
            watched.append(heartbeat)
        try:
            done, _ = await asyncio.wait(watched, return_when=asyncio.FIRST_COMPLETED)
            if not self.stopping.is_set():
                for task in done:
                    task.result()
                raise RuntimeError("cloud worker loop stopped")
        finally:
            self.stopping.set()
            self._capacity.set()
            stop.cancel()
            _, pending = await asyncio.wait(tasks, timeout=self.drain_seconds)
            for task in pending:
                task.cancel()
            await asyncio.gather(stop, *tasks, return_exceptions=True)
            if unsubscribe:
                unsubscribe()
            if heartbeat:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)
                transport.close()
            if self.coordinator:
                self.coordinator.sender = None
            if self.runtime:
                self.runtime.cache.evict(all_logs=True)
