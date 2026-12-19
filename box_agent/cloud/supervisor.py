"""Divide an instance's capacity at startup. PostgreSQL remains the only work queue."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .worker import Worker

_log = logging.getLogger(__name__)


def process_budget(root: Path = Path("/sys/fs/cgroup")) -> int:
    """Bound process count by affinity, CFS quota and container memory."""
    available = os.cpu_count() or 1
    try:
        available = min(available, len(os.sched_getaffinity(0)))
    except (AttributeError, OSError):
        pass
    try:
        if (root / "cpu.max").is_file():
            quota, period = (root / "cpu.max").read_text().split()
        else:
            cpu = root / "cpu"
            quota = (cpu / "cpu.cfs_quota_us").read_text()
            period = (cpu / "cpu.cfs_period_us").read_text()
        if quota != "max" and int(quota) > 0 and int(period) > 0:
            available = min(available, int(quota) // int(period))
    except (OSError, ValueError):
        pass
    try:
        limit = root / "memory.max"
        if not limit.is_file():
            limit = root / "memory" / "memory.limit_in_bytes"
        # Local baselines were ~102 MiB for relay and ~126 MiB per runner.
        # Allow headroom per process, including the extra relay when split.
        available = min(available, int(limit.read_text()) // (256 * 1024**2) - 1)
    except (OSError, ValueError):
        pass
    return max(1, available)


@dataclass(frozen=True)
class Capacity:
    concurrency: int
    grants: int
    tenant: int


def layout(total: int, grants: int, tenant: int, budget: int) -> list[Capacity]:
    # Gains flattened between two and four processes for flush-heavy runs.
    count = max(1, min(4, budget, total // 2, tenant or total))

    def share(n: int, index: int) -> int:
        base, extra = divmod(n, count)
        return base + int(index < extra)

    return [Capacity(share(total, i), share(grants, i), share(tenant, i)) for i in range(count)]


class RunnerPool:
    """Send bounded, disposable wakeups. Only a runner can obtain a durable lease."""

    def __init__(self, slots: list[Capacity]):
        self.slots = slots
        self._children: dict[int, asyncio.subprocess.Process] = {}
        self._draining = False
        self._reports: dict[int, tuple[float, dict[str, int]]] = {}
        self._retired: Counter[str] = Counter()
        self._restarts = 0
        self._timeouts = 0
        self._names: dict[int, str] = {}
        self._free: dict[int, int] = {}
        self._next = 0
        self.published = asyncio.Event()

    def offer(self, sid: str = "", owner: str = "") -> bool:
        """Wake the existing owner even when full, or choose one available runner."""
        if self._draining or (sid and (len(sid) != 64 or not sid.isascii())):
            return False
        now = time.monotonic()
        for offset in range(len(self.slots)):
            index = (self._next + offset) % len(self.slots)
            if owner:
                if self._names.get(index) != owner:
                    continue
            elif self._free.get(index, 0) <= 0:
                continue
            child = self._children.get(index)
            if not child or not child.stdin or child.stdin.is_closing():
                continue
            if now - self._reports[index][0] >= 5 or child.stdin.transport.get_write_buffer_size() >= 16384:
                continue
            try:
                child.stdin.write((("C" if owner else "T") + sid).encode("ascii") if sid else b"G")
            except (OSError, RuntimeError):
                continue
            if not owner:
                self._free[index] -= 1
                self._next = (index + 1) % len(self.slots)
            return True
        return False

    @property
    def ready_count(self) -> int:
        now = time.monotonic()
        return sum(now - at < 5 for at, _ in self._reports.values())

    def metrics(self) -> dict[str, int]:
        current = self._retired.copy()
        for _, stats in self._reports.values():
            current.update(stats)
        return dict(current, worker_processes=len(self.slots), workers_ready=self.ready_count,
                    worker_concurrency=sum(s.concurrency for s in self.slots), worker_restarts=self._restarts,
                    worker_timeouts=self._timeouts)

    async def _watch(self, index: int, slot: Capacity, stopping: asyncio.Event) -> None:
        env = dict(os.environ, BOX_CLOUD_ROLE="runner", BOX_CLOUD_CONCURRENCY=str(slot.concurrency),
                   BOX_CLOUD_GRANT_SLOTS=str(slot.grants), BOX_CLOUD_TENANT_CONCURRENCY=str(slot.tenant))
        if index:
            # Every worker records log candidates. Keep maintenance single-lane.
            env.update(BOX_CLOUD_LOG_COMPACT_INTERVAL="0", BOX_CLOUD_LOG_GC="off")
        delay = .25
        while not stopping.is_set():
            try:
                process = await asyncio.create_subprocess_exec(
                    sys.executable, "-B", "-m", "box_agent.cloud", "--internal-runner",
                    env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
                self._children[index] = process
                assert process.stdin and process.stdout
                if self._draining:
                    process.stdin.write(b"S")
                timeout = 60  # Imports, storage initialization and schema checks.
                started = time.monotonic()
                while line := await asyncio.wait_for(process.stdout.readline(), timeout):
                    payload = json.loads(line)
                    if not isinstance(payload, dict) or not isinstance(payload.get("name"), str):
                        raise ValueError("invalid worker identity")
                    counters = payload.get("stats")
                    if not isinstance(counters, dict) or any(type(n) is not int for n in counters.values()):
                        raise ValueError("invalid worker report")
                    if type(payload.get("free")) is not int:
                        raise ValueError("invalid worker capacity")
                    self._free[index] = payload["free"]
                    self._names[index] = payload["name"]
                    if payload.get("publish"):
                        self.published.set()
                    self._reports[index] = time.monotonic(), counters
                    timeout = 15
                    if time.monotonic() - started > 30:
                        delay = .25
                await asyncio.wait_for(process.wait(), 2)
            except asyncio.TimeoutError:
                self._timeouts += 1
                _log.warning("cloud worker %d stopped reporting", index)
            except (OSError, ValueError) as exc:
                _log.warning("cloud worker %d unavailable (%s)", index, type(exc).__name__)
            finally:
                self._free.pop(index, None)
                self._names.pop(index, None)
                _, last = self._reports.pop(index, (0, {}))
                # A restarted runner retains cumulative work, never the old live sessions.
                gauges = {"active", "waiting_grants", "waiting_model", "waiting_tool", "resuming"}
                self._retired.update({k: v for k, v in last.items() if k not in gauges})
                process = self._children.pop(index, None)
                if process:
                    if process.returncode is None:
                        try:
                            process.kill()
                        except ProcessLookupError:
                            pass
                    await process.wait()
            if not stopping.is_set():
                self._restarts += 1
                _log.warning("restarting cloud worker %d", index)
                try:
                    await asyncio.wait_for(stopping.wait(), delay)
                except asyncio.TimeoutError:
                    delay = min(10, delay * 2)

    async def serve(self, stopping: asyncio.Event) -> None:
        tasks = [asyncio.create_task(self._watch(i, slot, stopping)) for i, slot in enumerate(self.slots)]
        stop = asyncio.create_task(stopping.wait())
        try:
            done, _ = await asyncio.wait([stop, *tasks], return_when=asyncio.FIRST_COMPLETED)
            if not stopping.is_set():
                for task in done:
                    task.result()
                raise RuntimeError("cloud worker monitor stopped")
            self._draining = True
            for process in self._children.values():
                if process.stdin and not process.stdin.is_closing():
                    process.stdin.write(b"S")
            await asyncio.gather(*tasks)
        finally:
            stop.cancel()
            for task in tasks:
                task.cancel()
            await asyncio.gather(stop, *tasks, return_exceptions=True)


def watch_parent(stopping: asyncio.Event, offer: Callable[[str, bool], None]) -> None:
    """The parent holds stdin open through drain. EOF means it disappeared."""
    loop = asyncio.get_running_loop()

    def watch() -> None:
        try:
            while kind := os.read(0, 1):
                if kind == b"S":
                    loop.call_soon_threadsafe(stopping.set)
                elif kind == b"G":
                    loop.call_soon_threadsafe(offer, "", False)
                elif kind in (b"T", b"C"):
                    sid = b""
                    while len(sid) < 64:
                        chunk = os.read(0, 64 - len(sid))
                        if not chunk:
                            return
                        sid += chunk
                    loop.call_soon_threadsafe(offer, sid.decode("ascii"), kind == b"C")
                else:
                    return
        finally:
            os._exit(1)

    threading.Thread(target=watch, daemon=True).start()


async def report(worker: Worker) -> None:
    """Coalesce capacity changes and publication hints into the existing heartbeat."""
    loop = asyncio.get_running_loop()
    # Report from the event loop, but never queue the pipe write behind DB calls.
    sender = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cloud-heartbeat")
    try:
        while True:
            worker.changed.clear()
            payload = json.dumps(dict(name=worker.name, stats=worker.stats, free=worker.free,
                                      publish=worker.published.is_set()))
            worker.published.clear()
            await loop.run_in_executor(sender, partial(print, payload, file=sys.__stdout__, flush=True))
            await asyncio.sleep(.005)
            try:
                await asyncio.wait_for(worker.changed.wait(), .245)
            except asyncio.TimeoutError:
                pass
    finally:
        sender.shutdown(wait=False, cancel_futures=True)
