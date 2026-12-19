"""Assistant-only, ordered input per session. Never poll or acknowledge gateway streams."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import astuple, dataclass
from uuid import uuid4

from . import acp, relay
from .contracts import Json, Scope, digest, encode
from .database import DISPATCH_SECONDS, Database

_log = logging.getLogger(__name__)

# Both keys use the same cluster hash tag. Never wake a session before XADD.
ENQUEUE = """
local stamp = redis.call('TIME')
local fields = {'packet', ARGV[2], 'route', ARGV[3]}
if ARGV[4] == 'confirm' then
    table.insert(fields, 'ack')
    table.insert(fields, '1')
end
if ARGV[5] then
    local n = #ARGV[2] + #ARGV[3]
    local buckets = {'s:'..ARGV[1], 't:'..ARGV[5], 'all'}
    for i, k in ipairs(buckets) do
        if tonumber(redis.call('HGET', KEYS[3], k) or 0) >= tonumber(ARGV[5+i]) or
           tonumber(redis.call('HGET', KEYS[3], k..':b') or 0) + n > tonumber(ARGV[8+i]) then
            return false
        end
    end
    local first = redis.call('XRANGE', KEYS[1], '-', '+', 'COUNT', 1)
    if #first > 0 and stamp[1]*1000 + stamp[2]/1000 - tonumber(string.match(first[1][1], '^%d+')) >
        tonumber(ARGV[12]) then return false end
    table.insert(fields, 'quota')
    table.insert(fields, ARGV[5])
    for _, k in ipairs(buckets) do
        redis.call('HINCRBY', KEYS[3], k, 1)
        redis.call('HINCRBY', KEYS[3], k..':b', n)
    end
end
local id = redis.call('XADD', KEYS[1], '*', unpack(fields))
redis.call('PERSIST', KEYS[1])
redis.call('ZADD', KEYS[2], 'NX', stamp[1] + stamp[2] / 1000000, ARGV[1])
return id
"""
_RESERVE = """
local ids = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', '+inf', 'WITHSCORES', 'LIMIT', 0, 1)
if #ids == 0 then return false end
local stamp = redis.call('TIME')
local now = stamp[1] + stamp[2] / 1000000
if tonumber(ids[2]) > now then return false end
redis.call('ZADD', KEYS[1], now + 15, ids[1])
return ids[1]
"""
_ACK = """
for i=4,#KEYS do redis.call('SET', KEYS[i], '1', 'EX', 86400) end
for i=2,#ARGV,3 do
    local deleted = redis.call('XDEL', KEYS[1], ARGV[i])
    if deleted == 1 and ARGV[i+1] ~= '' then
        for _, k in ipairs({'s:'..ARGV[1], 't:'..ARGV[i+1], 'all'}) do
            if redis.call('HINCRBY', KEYS[3], k, -1) <= 0 then
                redis.call('HDEL', KEYS[3], k, k..':b')
            else
                redis.call('HINCRBY', KEYS[3], k..':b', -tonumber(ARGV[i+2]))
            end
        end
    end
end
if redis.call('XLEN', KEYS[1]) == 0 then
    redis.call('ZREM', KEYS[2], ARGV[1])
    redis.call('EXPIRE', KEYS[1], 3600)
else
    local stamp = redis.call('TIME')
    redis.call('ZADD', KEYS[2], stamp[1] + stamp[2] / 1000000, ARGV[1])
end
"""
_PUBLISH = """
local cursors = {}
for i=2,#ARGV,4 do
    local sid = ARGV[i]
    local last = cursors[sid] or tonumber(redis.call('HGET', KEYS[2], sid) or '0')
    local seq = tonumber(ARGV[i+1])
    if seq > last or ARGV[1] == 'retry' then
        redis.call('XADD', KEYS[1], '*', 'packet', ARGV[i+2], 'route', ARGV[i+3])
        if seq > last then
            redis.call('HSET', KEYS[2], sid, ARGV[i+1])
            cursors[sid] = seq
        end
    end
end
return 1
"""
_CONFIRM = """
local last = tonumber(redis.call('HGET', KEYS[1], ARGV[1]) or '0')
local seq = tonumber(ARGV[2])
if seq > last + 1 then return 0 end
if seq == last + 1 then redis.call('HSET', KEYS[1], ARGV[1], ARGV[2]) end
return 1
"""
_CONFIRMED_PREFIX = """
local last = redis.call('HGET', KEYS[1], ARGV[1]) or '0'
if not tonumber(last) or tonumber(last) < tonumber(ARGV[2]) then
    redis.call('HSET', KEYS[1], ARGV[1], ARGV[2])
    return ARGV[2]
end
return last
"""

# Preserve the original five-field request. A short-lived marker lets newer
# receivers reject expired work before taking a PG connection. Legacy callers
# still check the same wall-time budget at the receiver of the grant.
_AUTHORITY = """
if redis.call('LLEN', KEYS[1]) >= 256 then return 0 end
redis.call('PSETEX', KEYS[2], 60000, 1)
redis.call('RPUSH', KEYS[1], ARGV[1])
redis.call('EXPIRE', KEYS[1], 3)
return 1
"""


@dataclass(frozen=True)
class IngressLimits:
    """2c admission limits for ordinary prompts. Tenant budgets are per shard."""
    session_count: int
    tenant_count: int
    shard_count: int
    session_bytes: int
    tenant_bytes: int
    shard_bytes: int
    session_wait_ms: int

    def __post_init__(self) -> None:
        if any(type(n) is not int or not 0 < n < 2 ** 53 for n in astuple(self)):
            raise ValueError("invalid relay capacity")


class IngressBusy(Exception):
    """The ingress stream has not accepted this request. Retry with the same event ID."""


def _unavailable(error: Exception, command: str) -> bool:
    """Only explicit ACL or command rejection is a capability failure."""
    from redis.exceptions import NoPermissionError, ResponseError

    return isinstance(error, NoPermissionError) or (
        isinstance(error, ResponseError)
        and str(error).lower().startswith(f"unknown command '{command}'")
    )


class EventSource:
    def __init__(self, redis, db: Database, *, prefix: str = "box", shards: int = 16,
                 output_ack: bool = False, retry_seconds: float = 30):
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", prefix) or not 1 <= shards <= 1024:
            raise ValueError("invalid redis namespace")
        self.redis = redis
        self.db = db
        self.prefix = prefix
        self.shards = shards
        self.next_shard = 0
        self.output_ack = output_ack
        self.retry_seconds = retry_seconds
        self.output_stats: Counter[str] = Counter()
        self.on_admit: Callable[[str, str, bool, bool], str] | None = None
        self._empty = set(range(shards))
        self._group_empty = True
        self._origin = uuid4().hex
        self._channel = self.root(0) + ":wake"
        self._broadcast_after = 0.0
        self._publish_hints = True
        self._reserve_sha = redis.register_script(_RESERVE).sha
        self._publish_sha = redis.register_script(_PUBLISH).sha

    async def listen(self, notify: Callable[[str, str], bool], stop: asyncio.Event) -> int:
        """Best effort only. A message contains no payload or lease credentials."""
        from redis.exceptions import ResponseError

        try:
            await self._listen(notify, stop)
        except ResponseError as exc:
            if not _unavailable(exc, "subscribe"):
                raise
            _log.warning("Redis SUBSCRIBE unavailable, using durable polling")
            await stop.wait()
        return 0

    async def _listen(self, notify: Callable[[str, str], bool], stop: asyncio.Event) -> None:
        async with self.redis.pubsub(ignore_subscribe_messages=True) as sub:
            await sub.subscribe(self._channel)
            while not stop.is_set():
                item = await sub.get_message(timeout=.25)
                if not item or not isinstance(item.get("data"), str):
                    continue
                origin, _, hint = item["data"].partition(":")
                if origin == self._origin or not re.fullmatch("[0-9a-f]{32}", origin):
                    continue
                if hint == "ready":
                    notify("", "")
                elif re.fullmatch("[0-9a-f]{32}:[0-9a-f]{64}", hint):
                    owner, sid = hint.split(":")
                    notify(sid, owner)

    def root(self, shard: int) -> str:
        return f"{self.prefix}:{{assistant-{shard}}}"

    def shard(self, key: str) -> int:
        return int(key[:8], 16) % self.shards

    async def enqueue_packet(self, route: Json, packet: Json, *, limits: IngressLimits | None = None,
                             confirm: bool = False) -> str:
        """Reference 2c handoff. This is a private partition, never the shared ACP stdin."""
        scope = Scope.parse(route["scope"])
        sid = scope.key
        root = self.root(self.shard(sid))
        extra = ()
        if limits and packet.get("method") == "session/prompt":
            meta = packet.get("params", {}).get("_meta") or {}
            if not any(name in meta for name in ("userDecision", "user_decision")):
                extra = (digest(scope.tenant_id), *astuple(limits))
        position = await self.redis.eval(ENQUEUE, 3, f"{root}:in:{sid}", root + ":ready", root + ":quotas",
                                         sid, encode(packet), encode(route), "confirm" if confirm else "", *extra)
        if not position:
            raise IngressBusy("assistant_ingress_busy")
        return position

    def _receipt_key(self, scope: Scope, eid: str) -> str:
        return self.root(self.shard(scope.key)) + ":received:" + digest(scope.key, eid)

    async def input_confirmed(self, scope: Scope, event_id: str) -> bool:
        """Absence is ambiguous. Retain the original 2c outbox entry and replay it."""
        return bool(await self.redis.exists(self._receipt_key(scope, event_id)))

    async def _reserve(self, ready: str) -> str | None:
        from redis.exceptions import NoScriptError, ResponseError

        if self._reserve_sha:
            try:
                return await self.redis.evalsha(self._reserve_sha, 1, ready)
            except NoScriptError:
                pass  # EVAL repopulates the cache without needing SCRIPT LOAD permission.
            except ResponseError as exc:
                if not _unavailable(exc, "evalsha"):
                    raise
                self._reserve_sha = None
                _log.warning("Redis EVALSHA unavailable, using EVAL")
        return await self.redis.eval(_RESERVE, 1, ready)

    async def _probe(self, first: int) -> None:
        """Group empty ready sets, but always let _reserve decide ownership and time."""
        from redis.asyncio import RedisCluster
        from redis.exceptions import ClusterCrossSlotError

        shards = range(first, min(first + 32, self.shards))
        # ZREM deletes the last member's key. An outstanding reservation still
        # has a key, so keep probing that shard separately from the empty ones.
        empty = self._empty.intersection(shards)
        if len(empty) < 2 or not self._group_empty or isinstance(self.redis, RedisCluster):
            empty.clear()
        check = [index for index in shards if index not in empty]
        async with self.redis.pipeline(transaction=False) as pipe:
            for index in check:
                pipe.zrangebyscore(self.root(index) + ":ready", "-inf", "+inf", start=0, num=1)
            if empty:
                pipe.exists(*(self.root(index) + ":ready" for index in empty))
            heads = await pipe.execute(raise_on_error=False)
            if empty:
                present = heads.pop()
                if isinstance(present, Exception) and (
                    isinstance(present, ClusterCrossSlotError) or str(present).startswith("CROSSSLOT")
                    or _unavailable(present, "exists")
                ):
                    self._group_empty = False
                    _log.warning("Redis multi-key EXISTS unavailable, using per-shard probes")
                if present != 0:  # New work or an inconclusive hint, including ACL rejection.
                    for index in empty:
                        pipe.zrangebyscore(self.root(index) + ":ready", "-inf", "+inf", start=0, num=1)
                    check.extend(empty)
                    heads.extend(await pipe.execute(raise_on_error=False))
        # Only a definite empty result permits skipping a reservation.
        self._empty.difference_update(check)
        self._empty.update(index for index, head in zip(check, heads) if head == [])

    async def receive(self, count: int = 64) -> int:
        from redis.client import NEVER_DECODE

        # Finish any partially consumed probe page, then cover one fresh
        # sweep. A stale empty hint must not defer a newly visible session
        # until the next backoff timer. Visit at most 31 extra shards.
        offset = self.next_shard % 32
        probe = self.on_admit is not None and self.shards > 1
        remaining = min(32 - offset, self.shards - self.next_shard) if offset and probe else 0
        for _ in range(remaining + self.shards):
            shard = self.next_shard
            if probe and shard % 32 == 0:
                await self._probe(shard)
            self.next_shard = (shard + 1) % self.shards
            if probe and shard in self._empty:
                continue
            root = self.root(shard)
            ready = root + ":ready"
            sid = await self._reserve(ready)
            if not sid:
                continue
            stream = f"{root}:in:{sid}"
            # Decode one entry at a time. A malformed UTF-8 field must not
            # make redis-py discard the whole page, including later controls.
            entries = await self.redis.execute_command("XRANGE", stream, "-", "+", "COUNT", count,
                                                       **{NEVER_DECODE: True})
            valid = []
            receipts = []
            ack = []
            for raw_position, raw in entries:
                position = raw_position.decode("ascii")
                size = sum(len(raw.get(k, b"")) for k in (b"packet", b"route")) if b"quota" in raw else 0
                ack.extend((position, raw.get(b"quota", b""), size))
                try:
                    fields = {k.decode(): v.decode() for k, v in raw.items()}
                    route = json.loads(fields["route"])
                    if not isinstance(route, dict) or "event" in fields or len(fields["packet"]) > 8 * 1024 * 1024:
                        raise ValueError("invalid relay envelope")
                    event = acp.decode(route, fields["packet"])
                    scope = Scope.parse(event["scope"])
                    if scope.key != sid or self.shard(sid) != shard:
                        raise ValueError("misrouted event")
                    ms, seq = position.split("-")
                    valid.append((f"{int(ms):020d}-{int(seq):020d}", event))
                    if fields.get("ack") == "1":
                        receipts.append(self._receipt_key(scope, event["eventId"]))
                except (KeyError, TypeError, ValueError, RecursionError, OverflowError):
                    # Only include a source reference. Do not copy private payloads to diagnostics.
                    await self.redis.xadd(root + ":rejected", {"source": stream, "position": position})
            hint = ""
            if valid:
                scope = Scope.parse(valid[0][1]["scope"])
                control = any(e["type"] != "user.message" or "decision" in e["payload"] for _, e in valid)
                owner, wake = await asyncio.to_thread(relay.admit, self.db, scope, valid)
                if self.on_admit:
                    try:
                        hint = self.on_admit(sid, owner, wake, control)
                    except Exception as exc:
                        _log.warning("cloud admission hint failed (%s)", type(exc).__name__)
            # Commit to PG first. A crash or timeout between these two steps
            # is repaired by the existing event ID uniqueness constraint.
            async with self.redis.pipeline(transaction=False) as pipe:
                pipe.eval(_ACK, 3 + len(receipts), stream, ready, root + ":quotas", *receipts, sid, *ack)
                if hint and self._publish_hints and (hint != "ready" or time.monotonic() >= self._broadcast_after):
                    if hint == "ready":
                        self._broadcast_after = time.monotonic() + .05
                    pipe.publish(self._channel, self._origin + ":" + hint)
                # A missing optional notification must not invalidate a successful ACK.
                results = await pipe.execute(raise_on_error=False)
                if len(results) > 1 and isinstance(results[1], Exception) and _unavailable(results[1], "publish"):
                    self._publish_hints = False
                    _log.warning("Redis PUBLISH unavailable, using durable polling")
                if isinstance(results[0], Exception):
                    raise results[0]
            return len(entries)
        return 0

    async def publish(self, count: int = 64) -> int:
        owner, events = await asyncio.to_thread(self.db.claim_outputs, count)
        if not events:
            return 0
        try:
            sending = asyncio.create_task(self._publish(events, retry=False))
            try:
                # Two Redis calls (EVALSHA then EVAL) can each exceed a
                # three-second claim. Only slow sends pay for a renewal.
                for attempt in range(10):
                    done, _ = await asyncio.wait([sending], timeout=1.5)
                    if done:
                        break
                    if not attempt:
                        self.output_stats["slow_publications"] += 1
                    if attempt == 9:
                        raise TimeoutError("output publication exceeded its retry budget")
                    if not await asyncio.to_thread(self.db.extend_outputs, owner, events):
                        raise TimeoutError("output publication lease lost")
                accepted = await sending
            except BaseException:
                sending.cancel()
                await asyncio.gather(sending, return_exceptions=True)
                raise
            # A rejected shard keeps its short lease as retry backoff. Do not
            # return successful peers to the front of the same failing page.
            if not accepted:
                return 0
            sent = await asyncio.to_thread(self.db.mark_sent, accepted, self.retry_seconds if self.output_ack else None,
                                           owner=owner)
            self.output_stats["unsettled_publications"] += len(accepted) - sent
            return sent
        except (Exception, asyncio.CancelledError):
            # Redis may already have written part of the page. Let the next
            # normal publisher use the same cursors to suppress duplicates.
            try:
                await asyncio.to_thread(self.db.release_outputs, owner, events)
            except Exception as exc:
                _log.warning("output release deferred to lease expiry (%s)", type(exc).__name__)
            raise

    async def _publish(self, events: list[Json], *, retry: bool) -> list[Json]:
        from redis.exceptions import NoScriptError, ResponseError

        pages: dict[str, list] = {}
        roots = []
        for event in events:
            sid = Scope.parse(event["scope"]).key
            root = self.root(self.shard(sid))
            roots.append(root)
            route = {k: event[k] for k in ("scope", "eventId", "sequence", "runId", "ownerEpoch",
                                           "deadlineAtMs", "operationId", "seq", "triggerEventId") if k in event}
            pages.setdefault(root, []).extend((sid, event["sequence"], encode(event["packet"]),
                                                encode(dict(route, agentKind="assistant"))))

        async def send(shards: list[str], sha: str | None) -> dict[str, object]:
            async with self.redis.pipeline(transaction=False) as pipeline:
                command = pipeline.evalsha if sha else pipeline.eval
                for root in shards:
                    command(sha or _PUBLISH, 2, root + ":out", root + ":cursor",
                            "retry" if retry else "initial", *pages[root])
                replies = await pipeline.execute(raise_on_error=False)
            if len(replies) != len(shards):
                raise RuntimeError("incomplete Redis publication response")
            return dict(zip(shards, replies))

        sha = self._publish_sha
        replies = await send(list(pages), sha)
        if sha:
            # Never retry an ambiguous result here, especially a forced replay.
            misses = []
            for root, reply in replies.items():
                if isinstance(reply, NoScriptError):
                    misses.append(root)
                elif isinstance(reply, ResponseError) and _unavailable(reply, "evalsha"):
                    self._publish_sha = None
                    misses.append(root)
            if misses:
                try:
                    replies.update(await send(misses, None))
                except Exception:
                    # A failed cache refill leaves those pages unresolved.
                    # Preserve definite successes from the first pipeline.
                    if not any(type(value) is int and value == 1 for value in replies.values()):
                        raise
        failed = {root for root, reply in replies.items() if type(reply) is not int or reply != 1}
        if not failed:
            return events
        self.output_stats["replay_shard_failures" if retry else "publish_shard_failures"] += len(failed)
        _log.warning("Redis rejected %d/%d output shards (retry=%s)", len(failed), len(pages), retry)
        return [event for event, root in zip(events, roots) if root not in failed]

    async def confirm_output(self, route: Json) -> bool:
        """2c reference. ACK each durable receipt in order. False requires filling a gap."""
        sid = Scope.parse(route["scope"]).key
        seq = route["sequence"]
        if (route.get("agentKind") != "assistant" or type(seq) is not int or not 0 < seq < 2 ** 53
                or route.get("eventId") != digest(sid, seq)):
            raise ValueError("invalid output confirmation")
        return bool(await self.redis.eval(_CONFIRM, 1, self.root(self.shard(sid)) + ":confirmed", sid, seq))

    async def reconcile(self) -> int:
        keys = await asyncio.to_thread(self.db.due_outputs, 64, self.retry_seconds)
        if not keys:
            return 0
        async with self.redis.pipeline(transaction=False) as pipe:
            for sid, low in keys.items():
                pipe.eval(_CONFIRMED_PREFIX, 1, self.root(self.shard(sid)) + ":confirmed", sid, low)
            replies = await pipe.execute(raise_on_error=False)
        if len(replies) != len(keys):
            raise RuntimeError("incomplete Redis confirmation response")
        received = {sid: int(seq) for sid, seq in zip(keys, replies)
                    if isinstance(seq, str) and re.fullmatch("[0-9]{1,16}", seq)}
        if len(received) < len(keys):
            self.output_stats["confirmation_read_failures"] += len(keys) - len(received)
            _log.warning("missing %d Redis confirmation cursors", len(keys) - len(received))
        events = await asyncio.to_thread(self.db.reconcile_outputs, received, 8)
        return len(await self._publish(events, retry=True)) if events else 0

    async def check_authority(self, scope: Scope, run_id: str, epoch: int, operation: str) -> bool:
        """2c reference. Fresh check inside admission, after locking the operation and permissions."""
        nonce = uuid4().hex
        queue = self.root(0) + ":authority"
        request = encode([nonce, scope.wire(), run_id, epoch, operation])
        started = time.monotonic()
        if not await self.redis.eval(_AUTHORITY, 2, queue, queue + ":age:" + nonce, request):
            return False
        reply = await self.redis.blpop(queue + ":" + nonce, timeout=2)
        if not reply:
            return False
        binding, remaining = json.loads(reply[1])
        return (binding == digest(request) and remaining == DISPATCH_SECONDS
                and time.monotonic() - started < DISPATCH_SECONDS)

    async def answer_authority(self) -> int:
        """Only the cloud worker talks to PG. A lost response must never mean approval."""
        queue = self.root(0) + ":authority"
        item = await self.redis.blpop(queue, timeout=1)
        if item is None:
            return 0
        request = item[1]
        nonce, scope, rid, epoch, operation = json.loads(request)
        if (not re.fullmatch("[a-f0-9]{32}", nonce) or type(epoch) is not int or epoch < 1
                or not all(isinstance(s, str) and s for s in (rid, operation))):
            raise ValueError("invalid authority request")
        marker = queue + ":age:" + nonce
        ttl = await self.redis.pttl(marker)
        remaining = 0.0
        if ttl == -2 or ttl > 60000 - DISPATCH_SECONDS * 1000:
            remaining = await asyncio.to_thread(self.db.dispatch_remaining, Scope.parse(scope), rid, epoch, operation)
        key = queue + ":" + nonce
        async with self.redis.pipeline() as pipe:
            pipe.delete(marker)
            pipe.rpush(key, encode([digest(request), remaining]))
            pipe.expire(key, 3)
            await pipe.execute()
        return 1
