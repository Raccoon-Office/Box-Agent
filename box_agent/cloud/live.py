"""Volatile ACP updates. Only complete replies and actionable packets use the SQL outbox."""
from __future__ import annotations

import asyncio
import hashlib
import time
from contextvars import ContextVar
from typing import TYPE_CHECKING

from ..acp.message_display import MessageDisplay
from .acp import project
from .contracts import Batch, Json, Lease, digest, encode
from .database import LostLease

if TYPE_CHECKING:
    from .transport import EventSource


# The PG writer installs one fence per run. Only the first body changes
# ready -> started. Store no chunk position, digest, display ID or text.
_SEND = """
local now = redis.call('TIME')
if tonumber(ARGV[1]) <= tonumber(now[1])*1000 + math.floor(tonumber(now[2])/1000) then return -1 end
local old = redis.call('GET', KEYS[2]) or ''
local epoch, rid, state = string.match(old, '^(%d+):([^:]+):(.*)$')
local prefix = ARGV[2]..':'..ARGV[3]..':'
if ARGV[4] == 'open' then
    if old ~= '' and (not epoch or tonumber(epoch) > tonumber(ARGV[2])) then return -1 end
    if rid ~= ARGV[3] then
        state = ARGV[5] == '1' and 'ready' or 'unknown'
    elseif state ~= 'ready' and state ~= 'started' and state ~= 'unknown' then
        -- A pre-upgrade cursor with a positive ordinal might have sent
        -- text even if a later tool erased its final-message suffix.
        state = state == '0:' and 'ready' or 'started'
    end
    redis.call('SET', KEYS[2], prefix..state, 'EX', 86400)
    return state
end
if epoch ~= ARGV[2] or rid ~= ARGV[3] then return -1 end
if ARGV[5] ~= '0' and tonumber(redis.call('HGET', KEYS[3], ARGV[6]) or '0') < tonumber(ARGV[5]) then
    return 0
end
if ARGV[4] == 'first' then
    if state ~= 'ready' and state ~= 'unknown' then return -1 end
    -- Mark before XADD: a failed or ambiguous write must never invite a replay.
    redis.call('SET', KEYS[2], prefix..'started', 'EX', 86400)
elseif ARGV[4] == 'text' and state ~= 'started' then
    return -1
end
redis.call('XADD', KEYS[1], '*', 'packet', ARGV[7], 'route', ARGV[8])
return 1
"""

current: ContextVar[LiveTurn | None] = ContextVar("cloud_live_turn", default=None)


class LiveSender:
    """One bounded, pipelined sender per runner. Each producer waits for its own XADD."""

    def __init__(self, source: EventSource, concurrency: int):
        self.source = source
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=min(128, 2 * concurrency))
        self.active: dict[Lease, LiveTurn] = {}
        self.sha = source.redis.register_script(_SEND).sha

    async def execute(self, keys: tuple[str, ...], args: tuple):
        future = asyncio.get_running_loop().create_future()
        await self.queue.put((keys, args, future))
        # Cancellation drops queued work. A command already on the socket is
        # fenced by the Redis epoch, run identity and deadline.
        return await future

    async def serve(self) -> None:
        from redis.asyncio import ConnectionPool, Redis
        from redis.asyncio.retry import Retry
        from redis.backoff import NoBackoff

        # Redis clients may retry a whole pipeline after losing its reply.
        # XADD * is not idempotent. Isolate this sender from the reliable
        # transport so its retry policy and pooled connections stay untouched.
        parent = self.source.redis.connection_pool
        options = dict(parent.connection_kwargs, retry=Retry(NoBackoff(), 0),
                       retry_on_error=[], retry_on_timeout=False)
        pool = ConnectionPool(connection_class=parent.connection_class, max_connections=1, **options)
        try:
            await self._drain(Redis(connection_pool=pool))
        finally:
            await pool.disconnect()

    async def _drain(self, client) -> None:
        from redis.exceptions import NoScriptError, ResponseError

        from .transport import _unavailable

        while True:
            group = [await self.queue.get()]
            while len(group) < 32 and not self.queue.empty():
                group.append(self.queue.get_nowait())
            pending = [item for item in group if not item[2].cancelled()]
            try:
                sha = self.sha
                while pending:
                    async with client.pipeline(transaction=False) as pipe:
                        command = pipe.evalsha if sha else pipe.eval
                        for keys, args, _ in pending:
                            command(sha or _SEND, len(keys), *keys, *args)
                        replies = await pipe.execute(raise_on_error=False)
                    if len(replies) != len(pending):
                        raise OSError("incomplete live output response")
                    retry = []
                    for item, reply in zip(pending, replies):
                        done = item[2]
                        if done.done():
                            continue
                        if sha and isinstance(reply, NoScriptError):
                            retry.append(item)
                        elif sha and isinstance(reply, ResponseError) and _unavailable(reply, "evalsha"):
                            self.sha = None
                            retry.append(item)
                        elif isinstance(reply, Exception):
                            done.set_exception(reply)
                        else:
                            done.set_result(reply)
                    pending, sha = retry, None
            except Exception as exc:
                for _, _, done in pending:
                    if not done.done():
                        done.set_exception(exc)
            finally:
                for _, _, done in group:
                    if not done.done():
                        done.cancel()
                    self.queue.task_done()


class LiveTurn:
    def __init__(self, sender: LiveSender, batch: Batch):
        self.sender, self.batch = sender, batch
        self.expires = batch.expires
        self.floor = batch.output_floor
        self.pos = 0
        self.display = MessageDisplay()
        self.started = time.monotonic()
        self.meta: Json = {}
        self.prior = "ready"
        self.sent_text = False
        self.length = 0
        self.checksum = hashlib.sha256()
        self.conflict = False
        source = sender.source
        self.sid = batch.lease.key
        root = source.root(source.shard(self.sid))
        self.keys = root + ":out", root + ":live:" + self.sid, root + ":cursor"

    async def _call(self, *args):
        return await self.sender.execute(self.keys, (
            int(self.expires * 1000), self.batch.lease.epoch, self.batch.run_id, *args))

    async def open(self) -> None:
        state = await self._call("open", self.batch.attempt)
        if state not in ("ready", "started", "unknown"):
            raise LostLease("live output superseded")
        self.prior = state

    def _published(self, floor: int) -> bool:
        # Only needed after a missing/lagging Redis cursor. Never hold SQL
        # locks while waiting on the publisher or Redis.
        with self.sender.source.db.owned(self.batch.lease) as tx:
            return not tx.one("SELECT 1 FROM agent_outbox WHERE sid=? AND sent=0 AND seq<=? LIMIT 1",
                              self.sid, floor)

    async def send(self, kind: str, data: Json) -> None:
        if self.prior == "started":
            raise LostLease("prior writer already streamed a reply")
        if kind == "text":
            text = data["delta"]
            if len(text) > 16384:
                for i in range(0, len(text), 16384):
                    await self.send(kind, dict(data, delta=text[i:i + 16384]))
                return
            meta = data["display"]
            if self.meta.get("messageId") != meta["messageId"]:
                self.boundary()
            self.meta = meta
            if not text:
                return
            self.length += len(text)
            self.checksum.update(text.encode())
        else:
            self.boundary()
        packet, = project(self.batch, kind, data)
        if kind == "text":
            packet["params"]["update"].setdefault("_meta", {})["messageDisplay"] = self.meta
        self.pos += 1
        lease = self.batch.lease
        route = encode(dict(scope=lease.scope.wire(), agentKind="assistant",
                            eventId=digest("live", self.sid, self.batch.run_id, lease.epoch, self.pos)))
        wire = encode(packet)
        deadline = time.monotonic() + 10
        recheck = 0.0
        while True:
            floor = self.floor
            action = "first" if kind == "text" and not self.sent_text else kind
            result = await self._call(action, floor, self.sid, wire, route)
            if result == 1:
                if kind == "text":
                    self.sent_text = True
                if self.floor == floor:
                    self.floor = 0
                return
            if result != 0:
                raise LostLease("live output rejected")
            if time.monotonic() >= deadline:
                raise TimeoutError("previous reliable output not yet published")
            if floor and time.monotonic() >= recheck:
                published = await asyncio.to_thread(self._published, floor)
                if published and self.floor == floor:
                    self.floor = 0
                    continue
                recheck = time.monotonic() + .25
            await asyncio.sleep(.02)

    def boundary(self) -> None:
        self.length = 0
        self.checksum = hashlib.sha256()
        self.meta = {}

    async def settle(self, kind: str, payload: Json) -> tuple[str, Json]:
        text = payload.get("text") or ""
        complete = kind == "completed" and payload.get("stopReason", "end_turn") == "end_turn"
        if complete and self.display.final_content:
            text = self.display.final_content
        if complete and self.meta:
            # The old ACP consumer only appends. A snapshot can extend an
            # observed prefix, never overwrite it or silently replace it.
            prefix = text[:self.length]
            if len(prefix) != self.length or hashlib.sha256(prefix.encode()).digest() != self.checksum.digest():
                self.conflict = True
            elif self.display.final_ids and self.meta["messageId"] not in self.display.final_ids:
                self.conflict = True
            else:
                if len(text) > self.length:
                    await self.send("text", {"delta": text[self.length:], "display": self.meta})
                self.display.final_ids = [self.meta["messageId"]] if text.strip() else []
        if complete and (self.conflict or self.prior == "started"):
            return "error", {"state": "inconsistent_output"}
        if not complete and payload.get("restored"):
            text = ""
        receipt = self.display.receipt(completed=complete and bool(self.length),
                                       duration_ms=int((time.monotonic() - self.started) * 1000))
        return kind, dict(payload, text=text, live=True, streamed=bool(self.length), display=receipt)
