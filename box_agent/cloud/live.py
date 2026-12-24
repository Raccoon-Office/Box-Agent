"""Volatile ACP updates. Only complete replies and actionable packets use the SQL outbox."""
from __future__ import annotations

import asyncio
import hashlib
import time
from contextvars import ContextVar
from typing import TYPE_CHECKING

from ..acp.message_display import MessageDisplay
from .acp import project
from .contracts import Batch, Json, Lease
from .database import LostLease

if TYPE_CHECKING:
    from .database import Database
    from .transport import LiveTransport

current: ContextVar[LiveTurn | None] = ContextVar("cloud_live_turn", default=None)


class LiveSender:
    def __init__(self, transport: LiveTransport, db: Database):
        self.transport = transport
        self.db = db
        self.active: dict[Lease, LiveTurn] = {}


class LiveTurn:
    def __init__(self, sender: LiveSender, batch: Batch):
        self.sender, self.batch = sender, batch
        self.expires = batch.expires
        self.floor = batch.output_floor
        self.display = MessageDisplay()
        self.started = time.monotonic()
        self.meta: Json = {}
        self.prior = "ready"
        self.sent_text = False
        self.length = 0
        self.checksum = hashlib.sha256()
        self.conflict = False
        self.sid = batch.lease.key

    async def open(self) -> None:
        if self.batch.attempt > 1:
            self.prior = await asyncio.to_thread(self.sender.db.stream_state, self.batch)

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
        lease = self.batch.lease
        if time.time() >= self.expires:
            raise LostLease("expired live output")
        if kind == "text" and not self.sent_text:
            # Persist once before the first potentially visible byte. If the
            # socket fails ambiguously, recovery must never repeat the prefix.
            await asyncio.to_thread(self.sender.db.mark_stream_started, self.batch)
            self.sent_text = True
        floor = self.floor
        await self.sender.transport.send_live(self.sid, lease.binding, packet, floor, self.expires)
        if self.floor == floor:
            self.floor = 0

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
