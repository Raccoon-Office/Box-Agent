"""One WS owner and a bounded set of local runners sharing its concurrency budget."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
import threading
import time
from collections import Counter, OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .database import LostLease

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
        # Reserve headroom for the process that owns all sockets.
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


_MAX_LINE = 16 * 1024**2
_REPORT_OUTPUT_CHARS = 64 * 1024


def _line(payload) -> bytes:
    return (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode()


class RunnerPool:
    """The parent sends targeted work and forwards live output to its own sockets."""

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
        self.transport = None
        self._issued: Counter[int] = Counter()
        self._pending: dict[str, str] = {}
        self._backlogged: set[int] = set()
        self._repair: set[int] = set()
        self._affinity: OrderedDict[str, int] = OrderedDict()
        self._max_pending = max(1024, 64 * sum(slot.concurrency for slot in slots))

    def _command(self, index: int, *args) -> bool:
        process = self._children.get(index)
        if not process or not process.stdin or process.stdin.is_closing():
            return False
        try:
            # Reserve a separate allowance for ACKs and revocations. A large
            # payload already exists in the inbox and can use a targeted hint.
            frame = _line(args)
            if args[0] == "deliver" and len(frame) > 32768:
                frame = _line(("control", args[1]))
            limit = 262144 if args[0] in ("result", "detach", "repair") else 65536
            if process.stdin.transport.get_write_buffer_size() + len(frame) > limit:
                return False
            process.stdin.write(frame)
            return True
        except (OSError, RuntimeError):
            return False

    def queued(self, sid: str) -> bool:
        return sid in self._pending

    def dispatch(self, sid: str, owner: str, binding: str, epoch: int, channel: str, body: dict) -> None:
        for index, name in self._names.items():
            if name == owner:
                # A full pipe must not lose a stop. Coalesce missed deliveries
                # into one snapshot request on the next capacity report.
                if index not in self._repair and not self._command(
                        index, "deliver", sid, owner, binding, epoch, channel, body):
                    self._repair.add(index)
                return

    def offer(self, sid: str, owner: str = "", *, binding: str) -> bool:
        if not binding or not sid:
            return False
        if owner:
            # Control and device replies must reach a full or draining runner.
            for index, name in self._names.items():
                if name == owner and time.monotonic() - self._reports[index][0] < 5:
                    return self._command(index, "control", sid)
            return False
        if self._draining or (sid not in self._pending and len(self._pending) >= self._max_pending):
            return False
        self._pending[sid] = binding
        self._dispatch()
        return True

    async def _retry(self, index: int, *args) -> None:
        # Bound the drain and never deliver to a replacement child.
        process = self._children.get(index)
        if process and process.stdin and not process.stdin.is_closing():
            try:
                await asyncio.wait_for(process.stdin.drain(), 1)
                if self._children.get(index) is process and self._command(index, *args):
                    return
            except (OSError, asyncio.TimeoutError):
                pass
        _log.warning("runner command unavailable after drain: %s", args[0])

    def detach(self, sid: str, binding: str) -> asyncio.Future | None:
        if self._pending.get(sid) == binding:
            del self._pending[sid]
            self._dispatch()
        retries = [self._retry(index, "detach", sid, binding) for index in self._children
                   if not self._command(index, "detach", sid, binding)]
        return asyncio.gather(*retries) if retries else None

    def _dispatch(self) -> None:
        while self._pending and not self._draining:
            sid = next(iter(self._pending))
            binding = self._pending[sid]
            if self.transport and self.transport.binding(sid) != binding:
                del self._pending[sid]
                continue
            # A tenant can be full on one runner while another has room.
            # Keep rotation for explicit quotas, including deferred retries.
            preferred = None if self.slots[0].tenant else self._affinity.get(sid)
            order = [(self._next + offset) % len(self.slots) for offset in range(len(self.slots))]
            if preferred is not None:
                order.remove(preferred)
                order.insert(0, preferred)
            for index in order:
                if self._free.get(index, 0) <= 0 or time.monotonic() - self._reports[index][0] >= 5:
                    continue
                if self._command(index, "run", sid, binding):
                    # An older heartbeat may already be in transit. Charge
                    # each offer until a report includes its receipt.
                    self._affinity[sid] = index
                    self._affinity.move_to_end(sid)
                    if len(self._affinity) > 32 * len(self.slots):
                        self._affinity.popitem(last=False)
                    self._issued[index] += 1
                    self._free[index] -= 1
                    self._next = (index + 1) % len(self.slots)
                    del self._pending[sid]
                    break
            else:
                break

        # A child sees its own local tickets only. Share pressure changes so
        # lease reuse cannot bypass users waiting on the parent's FIFO.
        waiting = bool(self._pending)
        for index in self._reports:
            if waiting != (index in self._backlogged) and self._command(index, "backlog", waiting):
                if waiting:
                    self._backlogged.add(index)
                else:
                    self._backlogged.discard(index)

    async def _deliver(self, index: int, request: dict) -> None:
        result = "failed"
        try:
            await asyncio.wait_for(self.transport.send_live(
                request["sid"], request["binding"], request["packet"], request["floor"], request["expires"]), 10)
            result = "sent"
        except LostLease:
            result = "expired"
        except Exception as exc:
            _log.debug("live send interrupted (%s)", type(exc).__name__)
        if not self._command(index, "result", request["live"], result):
            await self._retry(index, "result", request["live"], result)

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
        env = dict(os.environ, BOX_CLOUD_CONCURRENCY=str(slot.concurrency),
                   BOX_CLOUD_GRANT_SLOTS=str(slot.grants), BOX_CLOUD_TENANT_CONCURRENCY=str(slot.tenant))
        if index:
            # Every worker records log candidates. Keep maintenance single-lane.
            env.update(BOX_CLOUD_LOG_COMPACT_INTERVAL="0", BOX_CLOUD_LOG_GC="off")
        delay = .25
        while not stopping.is_set():
            deliveries: set[asyncio.Task] = set()
            try:
                process = await asyncio.create_subprocess_exec(
                    sys.executable, "-B", "-m", "box_agent.cloud", "--internal-runner",
                    env=env, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, limit=_MAX_LINE)
                self._children[index] = process
                assert process.stdin and process.stdout
                if self._draining:
                    process.stdin.write(_line(["stop"]))
                timeout = 60  # Imports, storage initialization and schema checks.
                started = time.monotonic()
                while line := await asyncio.wait_for(process.stdout.readline(), timeout):
                    payload = json.loads(line)
                    if isinstance(payload, dict) and "live" in payload:
                        # Do not let a slow client stall reports, controls or other users.
                        if len(deliveries) >= slot.concurrency + slot.grants:
                            self._command(index, "result", payload["live"], "failed")
                        else:
                            delivery = asyncio.create_task(self._deliver(index, payload))
                            deliveries.add(delivery)
                            delivery.add_done_callback(deliveries.discard)
                        continue
                    if not isinstance(payload, dict) or not isinstance(payload.get("name"), str):
                        raise ValueError("invalid worker identity")
                    counters = payload.get("stats")
                    if not isinstance(counters, dict) or any(type(n) is not int for n in counters.values()):
                        raise ValueError("invalid worker report")
                    if type(payload.get("free")) is not int:
                        raise ValueError("invalid worker capacity")
                    received = payload.get("received")
                    if type(received) is not int or not 0 <= received <= self._issued[index]:
                        raise ValueError("invalid worker receipt")
                    self._free[index] = payload["free"] - (self._issued[index] - received)
                    self._names[index] = payload["name"]
                    if index in self._repair and self._command(index, "repair"):
                        self._repair.discard(index)
                    for sid, (binding, output) in payload.get("publish", {}).items():
                        self.transport.notify_output(sid, binding, output)
                    self._reports[index] = time.monotonic(), counters
                    for sid, binding in payload.get("requeue", {}).items():
                        if self.transport.binding(sid) == binding:
                            self.offer(sid, binding=binding)
                    self._dispatch()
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
                self._repair.discard(index)
                for sid in list(self._affinity):
                    if self._affinity[sid] == index:
                        del self._affinity[sid]
                self._backlogged.discard(index)
                self._issued.pop(index, None)
                for delivery in deliveries:
                    delivery.cancel()
                await asyncio.gather(*deliveries, return_exceptions=True)
                self._names.pop(index, None)
                _, last = self._reports.pop(index, (0, {}))
                self._backlogged.discard(index)
                # A restarted runner retains cumulative work, never the old live sessions.
                gauges = {"active", "waiting_grants", "resuming"}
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
                    process.stdin.write(_line(["stop"]))
            await asyncio.gather(*tasks)
        finally:
            stop.cancel()
            for task in tasks:
                task.cancel()
            await asyncio.gather(stop, *tasks, return_exceptions=True)


class RunnerChannel:
    """Runner side of a private duplex pipe. Only the parent owns a network connection."""

    def __init__(self, worker: Worker):
        self.worker = worker
        self._published: dict[str, tuple[str | None, str | None]] = {}
        self._output_chars = 0
        self._requeue: dict[str, str] = {}
        self.backlogged = False
        self.received = 0
        self._next = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._sender = ThreadPoolExecutor(max_workers=1, thread_name_prefix="cloud-pipe")

    def requeue(self, sid: str, binding: str) -> None:
        self._requeue[sid] = binding
        self.worker.changed.set()

    def notify_output(self, sid: str, binding: str | None = None, output: str | None = None) -> None:
        # Keep the capacity report small. Coalesced notifications need an ordered page.
        if (binding and output and sid not in self._published
                and self._output_chars + len(output) <= _REPORT_OUTPUT_CHARS):
            self._published[sid] = binding, output
            self._output_chars += len(output)
        else:
            self._published[sid] = None, None
        self.worker.changed.set()

    def close(self) -> None:
        self._sender.shutdown(wait=False, cancel_futures=True)

    def _command(self, command: str, *args) -> None:
        if command == "stop":
            self.worker.stopping.set()
        elif command == "backlog":
            self.backlogged, = args
        elif command == "run":
            sid, binding = args
            self.received += 1
            self.worker.offer(sid, binding=binding)
            self.worker.changed.set()
        elif command == "detach":
            self.worker.detach(*args)
        elif command == "deliver":
            self.worker.dispatch(*args)
        elif command == "repair":
            for lease in tuple(self.worker._running.values()):
                self.worker.offer(lease.key, control=True)
        elif command == "control":
            self.worker.offer(*args, control=True)
        elif command == "result":
            request, result = args
            future = self._pending.get(request)
            if future and not future.done():
                future.set_result(result)

    def listen(self) -> None:
        loop = asyncio.get_running_loop()

        def watch() -> None:
            pending = b""
            try:
                while data := os.read(0, 65536):
                    *commands, pending = (pending + data).split(b"\n")
                    if len(pending) > 65536:
                        return
                    for command in commands:
                        loop.call_soon_threadsafe(self._command, *json.loads(command))
            finally:
                # The parent retains stdin throughout drain. EOF means it died.
                os._exit(1)

        threading.Thread(target=watch, name="cloud-parent", daemon=True).start()

    @staticmethod
    def _write(payload: dict) -> None:
        data = _line(payload)
        if len(data) > _MAX_LINE:
            raise ValueError("runner output too large")
        sys.__stdout__.buffer.write(data)
        sys.__stdout__.buffer.flush()

    async def send_live(self, sid: str, binding: str | None, packet: dict, floor: int, expires: float) -> None:
        loop = asyncio.get_running_loop()
        self._next += 1
        request = self._next
        future = self._pending[request] = loop.create_future()
        try:
            payload = dict(live=request, sid=sid, binding=binding, packet=packet, floor=floor, expires=expires)
            await loop.run_in_executor(self._sender, self._write, payload)
            status = await asyncio.wait_for(future, 12)
            if status == "expired":
                raise LostLease(sid)
            if status != "sent":
                raise ConnectionError("live WebSocket send failed")
        finally:
            del self._pending[request]

    async def report(self) -> None:
        """Coalesce capacity, receipt counts and wakeups outside the DB thread pool."""
        worker = self.worker
        loop = asyncio.get_running_loop()
        while True:
            worker.changed.clear()
            payload = dict(name=worker.name, stats=dict(worker.stats), free=worker.free,
                           received=self.received, publish=self._published, requeue=self._requeue)
            self._requeue = {}
            self._published = {}
            self._output_chars = 0
            await loop.run_in_executor(self._sender, self._write, payload)
            await asyncio.sleep(.005)
            try:
                await asyncio.wait_for(worker.changed.wait(), .245)
            except asyncio.TimeoutError:
                pass
