"""Helpers for single-process domain tests without a WebSocket client."""

import asyncio
import json

from box_agent.cloud import wakeup
from box_agent.cloud.contracts import Json, Lease, Scope, encode
from box_agent.cloud.database import Database, LostLease
from box_agent.cloud.plans import timer_key
from box_agent.cloud.worker import Worker


class LocalDatabase(Database):
    def accept(self, scope: Scope, entries: list[tuple[str, Json]]) -> None:
        """Seed normalized domain events, bypassing the network ACP decoder."""
        sid = scope.key
        if not entries:
            return
        items = []
        for position, event in entries:
            if event["scope"] != scope.wire():
                raise ValueError("inbox scope mismatch")
            eid, data = event["eventId"], event["payload"]
            if event["type"] == "timer.triggered":
                eid = timer_key(data)
            items.append((sid, eid, position, encode(event), event["type"], data.get("operationId")))
        with self.tx() as tx:
            now = tx.now()
            tx.execute("INSERT INTO agent_sessions (sid,scope,created) VALUES (?,?,?) ON CONFLICT DO NOTHING",
                       sid, encode(scope.wire()), int(now * 1000))
            tx.one("SELECT sid FROM agent_sessions WHERE sid=?" + tx.lock, sid)
            for item in items:
                inserted = tx.execute(
                    "INSERT INTO agent_inbox (sid,eid,position,body,kind,operation,received) VALUES (?,?,?,?,?,?,?) "
                    "ON CONFLICT DO NOTHING", *item, int(now * 1000),
                )
                if inserted.rowcount:
                    tx.execute("UPDATE agent_sessions SET ready=? WHERE sid=? AND (ready IS NULL OR ready>?)",
                               now, sid, now)

        # Stand in for the post-commit IPC notification for normalized fixtures.
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        wakeup.signal(sid)

    def claim(self, worker: str, seconds: float) -> Lease | None:
        """Drive one eligible scope from deterministic fixtures."""
        with self.tx() as tx:
            rows = tx.execute("SELECT sid FROM agent_sessions WHERE ready<=? AND expires<=? "
                              "ORDER BY ready,sid", tx.now(), tx.now()).fetchall()
        lease = None
        for row in rows:
            lease = self.reserve(worker, seconds, sid=row["sid"])
            if lease:
                break
        if lease is None:
            return None
        try:
            self.bind_log(lease, seconds)
            return lease
        except Exception:
            # Never hand a partially acquired lease to a worker. The next
            # claimant uses a higher epoch, even after an ambiguous timeout.
            # An ambiguous Mongo claim/import can still be in flight. Let the
            # original PG grant expire instead of exposing the slot early.
            if self.mongo is None:
                try:
                    self._release(lease, delay=1)
                except LostLease:
                    pass
            raise

    def unsent(self, limit: int) -> list[Json]:
        with self.tx(single=True) as tx:
            order = "sid,seq" if self.pg else "rowid"
            rows = tx.execute(f"SELECT body FROM agent_outbox WHERE sent=0 ORDER BY {order} LIMIT ?", limit)
            return [json.loads(row["body"]) for row in rows]

    def mark_sent(self, events: list[Json]) -> None:
        with self.tx() as tx:
            for event in events:
                tx.execute("UPDATE agent_outbox SET sent=1 WHERE eid=?", event["eventId"])


class LocalWorker(Worker):
    async def once(self) -> bool:
        lease = await asyncio.to_thread(self.db.claim, self.name, self.lease_seconds)
        if not lease:
            return False
        await self._owned(lease)
        return True
