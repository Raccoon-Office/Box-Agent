"""One authenticated ACP connection per user, with ordered session output."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Protocol
from uuid import uuid4

from . import acp, exchange
from .contracts import Json, Scope, encode
from .database import Database, LostLease

_log = logging.getLogger(__name__)
BIND_SECONDS = 30
SEND_SECONDS = 10
MAX_BYTES = 8 * 1024 * 1024


class LiveTransport(Protocol):
    async def send_live(self, sid: str, binding: str | None, packet: Json, floor: int, expires: float) -> None: ...


def parse_hello(data: Json) -> Scope:
    if not isinstance(data, dict) or set(data) - {"scope", "bindingId", "payerKey"}:
        raise ValueError("unexpected handshake")
    for field in ("bindingId", "payerKey"):
        value = data[field]
        if not isinstance(value, str) or not value.strip() or len(value.encode()) > 256 or "\0" in value:
            raise ValueError("invalid identity")
    scope = Scope.parse(data["scope"])
    if scope.wire() != data["scope"]:
        raise ValueError("unexpected scope fields")
    return scope


class Connection:
    def __init__(self, hub: Transport, hello: Json, send: Callable[[str], Awaitable[None]]):
        self.hub, self.hello, self.send = hub, hello, send
        self.scope = parse_hello(hello)
        self.sid = self.scope.key
        self.token = uuid4().hex  # Never reuse a caller-supplied ID for write authority.
        self.deadline = 0.0
        self.lock = asyncio.Lock()
        self.changed = asyncio.Event()
        self.committed: str | None = None
        self.progress = asyncio.Condition()
        self.confirmed = 0
        self.required = 0
        self.requests: set[str | int] = set()
        self.turns: dict[str | int, str] = {}

    def valid(self) -> bool:
        return self.hub.links.get(self.sid) is self and time.monotonic() < self.deadline

    async def write(self, frame: Json, expires: float | None = None) -> None:
        async def send() -> None:
            async with self.lock:
                budget = self.deadline - time.monotonic()
                if expires is not None:
                    budget = min(budget, expires - time.time())
                if not self.valid() or budget <= 0:
                    raise LostLease("stale connection")
                await asyncio.wait_for(self.send(encode(frame)), budget)
                if "method" not in frame and frame.get("id") is not None:
                    self.requests.discard(frame["id"])
                    self.turns.pop(frame["id"], None)

        await asyncio.wait_for(send(), SEND_SECONDS)

    async def renew(self) -> None:
        while True:
            await asyncio.sleep(BIND_SECONDS / 3)
            end = time.monotonic() + BIND_SECONDS
            if not await asyncio.to_thread(self.hub.db.refresh_binding, self.scope.user_id, self.token, BIND_SECONDS):
                raise LostLease("binding superseded")
            self.deadline = end

    async def live(self, packet: Json, floor: int, expires: float) -> None:
        if floor > self.confirmed:
            self.required = max(floor, self.required)
            self.changed.set()
            async with self.progress:
                await self.progress.wait_for(lambda: self.confirmed >= floor or not self.valid())
        await self.write(packet, expires)

    async def advance(self, seq: int) -> None:
        async with self.progress:
            self.confirmed = max(self.confirmed, seq)
            self.progress.notify_all()

    def notify(self, output: str | None = None) -> None:
        self.committed = None if self.changed.is_set() else output
        self.changed.set()

    async def publish(self) -> None:
        while True:
            await self.changed.wait()
            self.changed.clear()
            required = self.required
            item = json.loads(self.committed) if self.committed else None
            self.committed = None
            # A hint can race an in-flight page.
            if (item and item["scope"] == self.scope.wire()
                    and item["sequence"] == self.confirmed + 1 and item["sequence"] >= required):
                page = [item]
            else:
                page = await asyncio.to_thread(self.hub.db.pending_outputs, self.sid, self.token)
            # A reconnect starts without a local cursor. Never infer progress
            # beyond the floor already committed when this read started.
            await self.advance(min(required, page[0]["sequence"] - 1) if page else required)
            for item in page:
                seq, eid = item["sequence"], item["eventId"]
                await self.write(item["packet"])
                if not await asyncio.to_thread(self.hub.db.confirm_output, self.sid, self.token, seq, eid):
                    raise LostLease("output confirmation rejected")
                await self.advance(seq)
            if len(page) == 64:
                self.notify()

    async def read(self, recv: Callable[[], Awaitable[str]]) -> None:
        while True:
            data = await recv()
            if not isinstance(data, str) or len(data) > MAX_BYTES or not self.valid():
                raise ValueError("invalid socket input")
            packet = json.loads(data)
            if not isinstance(packet, dict) or packet.get("jsonrpc") != "2.0":
                raise ValueError("expected ACP packet")
            rpc = packet.get("id") if "method" in packet else None
            if type(rpc) in (str, int) and rpc in self.requests:
                # The peer may already have received our reply while send() is
                # draining. Never reply to a duplicate on the original call's ID.
                async with self.lock:
                    if rpc in self.requests:
                        continue
            if packet.get("method") == "initialize":
                await self.write(acp.initialize(packet))
                continue
            event = acp.receive(self.scope, self.hello["payerKey"], packet, self.turns)
            if event is None:
                continue
            # A running worker can publish the terminal before admission returns.
            if rpc is not None:
                self.requests.add(rpc)
                if event["type"] == "user.message":
                    self.turns[rpc] = event["acp"]["turnId"]
            deliveries = []
            try:
                owner, ready = await asyncio.to_thread(
                    exchange.admit, self.hub.db, self.scope, [("", event)], binding=self.token, deliveries=deliveries)
            except exchange.DuplicateTurn:
                await self.write(acp.error(packet, -32602, "Turn already accepted"))
                continue
            if not self.valid():
                raise LostLease("connection lost during admission")
            control = event["type"] != "user.message" or "decision" in event["payload"]
            for epoch, channel, body in deliveries:
                self.hub.dispatch(self.sid, owner, self.token, epoch, channel, body)
            self.hub.on_admit(self.sid, owner, ready, control)


class BindingConflict(Exception):
    pass


class Transport:
    """Own only local connections. The database never selects a worker."""

    def __init__(self, db: Database):
        self.db = db
        self.links: dict[str, Connection] = {}
        self.dispatch: Callable[..., None] = lambda *_: None
        self.queued: Callable[[str], bool] = lambda _: False
        self.on_admit: Callable[[str, str, bool, bool], None] = lambda *_: None
        self.on_detach: Callable[[str, str], asyncio.Future | None] = lambda *_: None

    def binding(self, sid: str) -> str | None:
        link = self.links.get(sid)
        return link.token if link and link.valid() else None

    def notify_output(self, sid: str, binding: str | None = None, output: str | None = None) -> None:
        if link := self.links.get(sid):
            link.notify(output if binding == link.token else None)

    async def send_live(self, sid: str, binding: str | None, packet: Json, floor: int, expires: float) -> None:
        link = self.links.get(sid)
        if (not link or binding != link.token or not link.valid() or time.time() >= expires
                or packet.get("params", {}).get("sessionId") != link.scope.session_id):
            raise LostLease("stale live update")
        await asyncio.wait_for(link.live(packet, floor, expires), SEND_SECONDS)

    async def connect(self, hello: Json, recv: Callable[[], Awaitable[str]],
                      send: Callable[[str], Awaitable[None]], ready: asyncio.Event | None = None) -> None:
        link = Connection(self, hello, send)
        uid, sid = link.scope.user_id, link.sid
        link.deadline = time.monotonic() + BIND_SECONDS
        claim = asyncio.create_task(asyncio.to_thread(self.db.bind, uid, link.token, BIND_SECONDS, sid=sid))
        try:
            if not await asyncio.shield(claim):
                raise BindingConflict()
        except asyncio.CancelledError:
            # A cancelled HTTP bootstrap cannot cancel a database thread.
            try:
                await claim
            finally:
                await asyncio.to_thread(self.db.unbind, uid, link.token)
            raise
        tasks = []
        try:
            pending = await asyncio.to_thread(self.db.open_socket, link.scope, link.token)
            if time.monotonic() >= link.deadline:
                raise LostLease("connection expired during binding")
            self.links[sid] = link
            if ready:
                ready.set()
            if pending:
                link.notify()
                self.on_admit(sid, "", True, False)
            tasks = [asyncio.create_task(func) for func in (link.renew(), link.read(recv), link.publish())]
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            link.deadline = 0
            retry = self.on_detach(sid, link.token)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await link.advance(0)
            try:
                await asyncio.to_thread(self.db.close_socket, link.scope, link.token)
            finally:
                if self.links.get(sid) is link:
                    del self.links[sid]
                if retry is not None:
                    await retry

    async def recover(self) -> None:
        """Repair missed hints without acquiring work for another instance."""
        after = ""
        collect_at = time.monotonic() + 60
        while True:
            await asyncio.sleep(2 if not after else .1)
            try:
                if time.monotonic() >= collect_at:
                    collect_at = time.monotonic() + 60
                    await asyncio.to_thread(self.db.collect_bindings)
                # A queued run still needs reliable output repair. Query only
                # its unsent packets, never its work eligibility a second time.
                pending = frozenset(sid for sid in self.links if self.queued(sid))
                scopes = await asyncio.to_thread(self.db.recovery_scopes, after=after,
                                                 local_sids=tuple(self.links), queued=pending)
                after = scopes[-1].key if len(scopes) == 64 else ""
                for scope in scopes:
                    if self.binding(scope.key):
                        self.notify_output(scope.key)
                        if scope.key not in pending:
                            self.on_admit(scope.key, "", True, False)
            except Exception as exc:
                after = ""
                _log.warning("local recovery deferred (%s)", type(exc).__name__)

    async def request_routes(self, wake: Callable[[Scope], Awaitable[None]]) -> None:
        """Ask 2C to route offline work. No slow callback can block local recovery."""
        async def request(scope: Scope) -> None:
            try:
                await asyncio.wait_for(wake(scope), 4)
            except Exception as exc:
                _log.warning("assistant wake deferred (%s)", type(exc).__name__)

        after = ""
        while True:
            await asyncio.sleep(10 if not after else .5)
            try:
                scopes = await asyncio.to_thread(self.db.recovery_scopes, 16, after=after, unbound_only=True)
            except Exception as exc:
                after = ""
                _log.warning("route lookup deferred (%s)", type(exc).__name__)
                continue
            after = scopes[-1].key if len(scopes) == 16 else ""
            await asyncio.gather(*(request(scope) for scope in scopes))
