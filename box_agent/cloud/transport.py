"""Assistant-only, ordered input per session. Never poll or acknowledge gateway streams."""
from __future__ import annotations

import asyncio
import json
import re

from . import acp, relay
from .contracts import Json, Scope, encode
from .database import Database

# Both keys use the same cluster hash tag. Never wake a session before XADD.
ENQUEUE = """
local id = redis.call('XADD', KEYS[1], '*', 'packet', ARGV[2], 'route', ARGV[3])
redis.call('PERSIST', KEYS[1])
local stamp = redis.call('TIME')
redis.call('ZADD', KEYS[2], 'NX', stamp[1] + stamp[2] / 1000000, ARGV[1])
return id
"""
_RESERVE = """
local stamp = redis.call('TIME')
local now = stamp[1] + stamp[2] / 1000000
local ids = redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', now, 'LIMIT', 0, 1)
if #ids == 0 then return false end
redis.call('ZADD', KEYS[1], now + 15, ids[1])
return ids[1]
"""
_ACK = """
if #ARGV > 1 then redis.call('XDEL', KEYS[1], unpack(ARGV, 2)) end
if redis.call('XLEN', KEYS[1]) == 0 then
    redis.call('ZREM', KEYS[2], ARGV[1])
    redis.call('EXPIRE', KEYS[1], 3600)
else
    local stamp = redis.call('TIME')
    redis.call('ZADD', KEYS[2], stamp[1] + stamp[2] / 1000000, ARGV[1])
end
"""
_PUBLISH = """
local last = tonumber(redis.call('HGET', KEYS[2], ARGV[1]) or '0')
local seq = tonumber(ARGV[2])
if seq <= last then return 0 end
redis.call('XADD', KEYS[1], '*', 'packet', ARGV[3], 'route', ARGV[4])
redis.call('HSET', KEYS[2], ARGV[1], ARGV[2])
return 1
"""


class EventSource:
    def __init__(self, redis, db: Database, *, prefix: str = "box", shards: int = 16):
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", prefix) or not 1 <= shards <= 1024:
            raise ValueError("invalid redis namespace")
        self.redis = redis
        self.db = db
        self.prefix = prefix
        self.shards = shards
        self.next_shard = 0

    def root(self, shard: int) -> str:
        return f"{self.prefix}:{{assistant-{shard}}}"

    def shard(self, key: str) -> int:
        return int(key[:8], 16) % self.shards

    async def enqueue_packet(self, route: Json, packet: Json) -> str:
        """Reference 2c handoff. This is a private partition, never the shared ACP stdin."""
        sid = Scope.parse(route["scope"]).key
        root = self.root(self.shard(sid))
        return await self.redis.eval(ENQUEUE, 2, f"{root}:in:{sid}", root + ":ready",
                                     sid, encode(packet), encode(route))

    async def receive(self, count: int = 64) -> int:
        for _ in range(self.shards):
            shard = self.next_shard
            self.next_shard = (shard + 1) % self.shards
            root = self.root(shard)
            ready = root + ":ready"
            sid = await self.redis.eval(_RESERVE, 1, ready)
            if not sid:
                continue
            stream = f"{root}:in:{sid}"
            entries = await self.redis.xrange(stream, count=count)
            valid = []
            for position, fields in entries:
                try:
                    route = json.loads(fields["route"])
                    if not isinstance(route, dict) or "event" in fields or len(fields["packet"]) > 8 * 1024 * 1024:
                        raise ValueError("invalid relay envelope")
                    event = acp.decode(route, fields["packet"])
                    scope = Scope.parse(event["scope"])
                    if scope.key != sid or self.shard(sid) != shard:
                        raise ValueError("misrouted event")
                    ms, seq = position.split("-")
                    valid.append((f"{int(ms):020d}-{int(seq):020d}", event))
                except (KeyError, TypeError, ValueError, RecursionError, OverflowError):
                    # Only include a source reference. Do not copy private payloads to diagnostics.
                    await self.redis.xadd(root + ":rejected", {"source": stream, "position": position})
            if valid:
                scope = Scope.parse(valid[0][1]["scope"])
                await asyncio.to_thread(relay.admit, self.db, scope, valid)
            await self.redis.eval(_ACK, 2, stream, ready, sid, *(p for p, _ in entries))
            return len(entries)
        return 0

    async def publish(self, count: int = 64) -> int:
        events = await asyncio.to_thread(self.db.unsent, count)
        if not events:
            return 0
        async with self.redis.pipeline(transaction=False) as pipeline:
            for event in events:
                sid = Scope.parse(event["scope"]).key
                root = self.root(self.shard(sid))
                route = {k: event[k] for k in ("scope", "eventId", "sequence", "runId", "ownerEpoch",
                                               "deadlineAtMs") if k in event}
                pipeline.eval(_PUBLISH, 2, root + ":out", root + ":cursor", sid,
                              event["sequence"], encode(event["packet"]), encode(dict(route, agentKind="assistant")))
            await pipeline.execute()
        await asyncio.to_thread(self.db.mark_sent, events)
        return len(events)
