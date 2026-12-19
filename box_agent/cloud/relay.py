"""Transactional admission for ACP packets already routed by 2c."""
from __future__ import annotations

import json
from typing import TYPE_CHECKING

from ..acp.message_display import MessageDisplay
from ..events import ContentEvent, DoneEvent, StopReason
from . import input_receipts
from .acp import error, project, response, shared_reply
from .contracts import Batch, Json, Scope, digest, encode
from .interactions import claim_answer, record_cards, release_unread_answer
from .plans import timer_key
from .recovery import can_resume

if TYPE_CHECKING:
    from .database import Database, Tx


def _enqueue(tx: Tx, scope: Scope, rid: str, frames: list[Json], *, log_size: int | None = None) -> None:
    """Allocate one contiguous range under the session lock, including the final log size if pending."""
    sid = scope.key
    if not frames:
        if log_size is not None:
            tx.execute("UPDATE agent_sessions SET log_size=? WHERE sid=?", log_size, sid)
        return
    if log_size is None:
        end = tx.one("UPDATE agent_sessions SET outputs=outputs+? WHERE sid=? RETURNING outputs",
                     len(frames), sid)["outputs"]
    else:
        end = tx.one("UPDATE agent_sessions SET outputs=outputs+?,log_size=? WHERE sid=? RETURNING outputs",
                     len(frames), log_size, sid)["outputs"]
    # A following live chunk must not pass a reliable tool result or input echo.
    from .live import current

    turn = current.get()
    if turn and turn.batch.run_id == rid and turn.sid == sid:
        turn.floor = end
    seq = end - len(frames)
    for start in range(0, len(frames), 128):
        group = frames[start:start + 128]
        args = []
        for frame in group:
            seq += 1
            eid = digest(sid, seq)
            envelope = dict(scope=scope.wire(), sequence=seq, eventId=eid, **frame)
            args.extend((sid, seq, eid, encode(envelope), rid))
        values = ",".join("(?,?,?,?,?)" for _ in group)
        tx.execute(f"INSERT INTO agent_outbox(sid,seq,eid,body,rid) VALUES {values}", *args)


def queue_packet(tx: Tx, scope: Scope, packet: Json, rid: str = "", *,
                 epoch: int | None = None, deadline: int | None = None, boundary: str | None = None) -> None:
    """Non-model RPC responses share the session's durable output sequence."""
    frame: Json = {"packet": packet}
    if boundary:
        frame["boundary"] = boundary
    if epoch is not None:
        frame.update(runId=rid, ownerEpoch=epoch, deadlineAtMs=deadline)
    _enqueue(tx, scope, rid, [frame])


def _project_outputs(tx: Tx, batch: Batch, outputs: list[tuple[str, Json]]) -> list[Json]:
    projected = []
    for kind, data in outputs:
        boundary = "start" if data.get("messageStart") else None
        if kind == "input" and data.get("status", "injected") == "injected":
            boundary = "input"
        if kind == "input" and "control" in data:
            frames = input_receipts.settle(tx, batch, data["control"], data["status"])
        else:
            frames = project(batch, kind, data)
        for i, packet in enumerate(frames):
            if packet.get("method") == "_session/device_state_update" and not tx.one(
                    "SELECT sid FROM agent_device_subscriptions WHERE sid=?", batch.lease.key):
                continue
            frame: Json = {"packet": packet}
            # Only the final background frame needs a link to the business event.
            # A gap-filling device callback may have advanced past its incoming seq.
            event = batch.events[0]
            if (i == len(frames) - 1 and event["acp"].get("background")
                    and kind in ("completed", "waiting", "interrupted")):
                if event["type"] == "timer.triggered":
                    frame["triggerEventId"] = event["eventId"]
                elif event["type"].startswith("session."):
                    source = event["payload"]
                    frame.update(operationId=source["operationId"], seq=source["seq"])
            if boundary:
                frame["boundary"] = boundary
            projected.append(frame)
    return projected


def queue_outputs(tx: Tx, batch: Batch, outputs: list[tuple[str, Json]]) -> list[Json]:
    """Project streaming output under the same writer lock as the Run."""
    frames = _project_outputs(tx, batch, outputs)
    _enqueue(tx, batch.lease.scope, batch.run_id, frames)
    return [frame["packet"] for frame in frames]


def queue_text(tx: Tx, batch: Batch, data: Json) -> list[Json]:
    """PostgreSQL foreground delta. Check the writer and enqueue in one statement."""
    from .database import LostLease

    lease = batch.lease
    frame, = _project_outputs(tx, batch, [("text", data)])
    # Lock the session before testing the clock. A locking read of the Run
    # also rechecks its state if a finish committed while this statement waited.
    # The SID is lowercase hex. The hashed UTF-8 array is contracts.digest(sid, seq).
    # Keep the projected payload as JSON text, including any escaped NULs.
    row = tx.one("""
        WITH locked AS MATERIALIZED (
            SELECT sid,expires FROM agent_sessions WHERE sid=? AND owner=? AND epoch=? FOR UPDATE
        ), active AS MATERIALIZED (
            SELECT l.sid,l.expires,r.rid FROM locked l JOIN agent_runs r ON r.sid=l.sid
            WHERE r.rid=? AND r.state='active' FOR SHARE OF r
        ), allocated AS (
            UPDATE agent_sessions s SET outputs=s.outputs+1 FROM active a
            WHERE s.sid=a.sid AND a.expires>EXTRACT(EPOCH FROM clock_timestamp())
            RETURNING s.sid,s.outputs AS seq,a.rid
        ), packet AS (
            SELECT *,encode(sha256(convert_to('["'||sid||'",'||seq||']','UTF8')),'hex') AS eid FROM allocated
        )
        INSERT INTO agent_outbox(sid,seq,eid,body,rid)
        SELECT sid,seq,eid,?::text || ',"eventId":"' || eid || '","sequence":' || seq || '}',rid
        FROM packet RETURNING seq
    """, lease.key, lease.worker, lease.epoch, batch.run_id, encode(dict(scope=lease.scope.wire(), **frame))[:-1])
    if row is None:
        raise LostLease("writer expired or run no longer active")
    return [frame["packet"]]


def _has_text(tx: Tx, batch: Batch, *, current_message: bool) -> bool:
    """Legacy SQL streams can only veto a retry, never supply a prefix."""
    rows = tx.execute("SELECT body FROM agent_outbox WHERE sid=? AND rid=? ORDER BY seq DESC",
                      batch.lease.key, batch.run_id)
    for row in rows:
        entry = json.loads(row["body"])
        update = entry["packet"].get("params", {}).get("update", {})
        kind = update.get("sessionUpdate")
        if current_message and (entry.get("boundary") == "input" or kind in ("tool_call", "tool_call_update")):
            break
        if (kind == "agent_message_chunk" and not update.get("_meta", {}).get("inputStatus")
                and update.get("content", {}).get("text")):
            return True
    return False


def has_prior_text(db: Database, batch: Batch) -> bool:
    with db.owned(batch.lease) as tx:
        return _has_text(tx, batch, current_message=False)


def finish_acp(tx: Tx, batch: Batch, kind: str, payload: Json, silent: bool, *,
               log_size: int | None = None) -> None:
    """Settle input, card and output state while the session writer still holds the transaction."""
    from .database import LostLease

    sid, rid = batch.lease.key, batch.run_id
    if not tx.one("SELECT 1 FROM agent_runs WHERE sid=? AND rid=? AND state='active'", sid, rid):
        raise LostLease("run no longer active")
    frames = []
    foreground = batch.events[0]["acp"].get("turnId")
    full_reply = not foreground
    if foreground:
        if payload.get("text") and kind in ("completed", "waiting"):
            streamed = payload.get("streamed") if payload.get("live") else _has_text(
                tx, batch, current_message=not payload.get("restored"))
            missing = "" if streamed else payload["text"]
            if missing:
                full_reply = missing == payload["text"]
                frames.extend(_project_outputs(tx, batch, [("text", {"delta": missing})]))
        frames.extend({"packet": packet} for packet in input_receipts.finish(tx, batch))
    if not silent:
        if kind == "waiting":
            payload = dict(payload, cards=record_cards(tx, batch, payload.get("cards", [])))
        if kind in ("cancelled", "error"):
            release_unread_answer(tx, batch)
        terminal = _project_outputs(tx, batch, [(kind, payload)])
        complete = (kind == "completed" and payload.get("stopReason", "end_turn") == "end_turn"
                    and bool((payload.get("text") or "").strip()))
        display = payload.get("display")
        if terminal and full_reply and payload.get("text"):
            # Single-packet answers (including autonomous reports and providers
            # without deltas) get the same identity pair as live ACP output.
            tracker = MessageDisplay()
            meta = tracker.observe(ContentEvent(payload["text"]))
            tracker.observe(DoneEvent(StopReason.END_TURN, payload["text"]))
            display = tracker.receipt(completed=complete, duration_ms=(display or {}).get("durationMs", 0))
            for frame in frames if foreground else terminal:
                update = frame["packet"].get("params", {}).get("update", {})
                if update.get("sessionUpdate") == "agent_message_chunk" and (
                        not update.get("_meta", {}).get("inputStatus")):
                    update.setdefault("_meta", {})["messageDisplay"] = meta
                    break
        if terminal and foreground:
            if complete and payload.get("live") and payload.get("streamed"):
                # The durable business message is internal, never a second ACP delta.
                terminal[-len(batch.events)]["message"] = payload["text"]
            if display:
                for frame in terminal:
                    if "result" in frame["packet"]:
                        frame["packet"]["result"]["_meta"]["messageDisplay"] = display
        elif terminal and display:
            terminal[-1]["packet"]["params"]["_meta"]["messageDisplay"] = display
        frames.extend(terminal)
    _enqueue(tx, batch.lease.scope, rid, frames, log_size=log_size)


def _control(db: Database, tx: Tx, scope: Scope, event: Json) -> bool:
    """Resolve the *original* ACP turn under the same lock as Run start and finish."""
    request, data = event["acp"], event["payload"]
    kind = request["method"]
    if kind == "session/cancel" and "operationId" in data:
        # A delegated task may outlive the reply. Authenticate its original
        # primary turn, never a later prompt or an unrelated sibling.
        target = tx.one(
            "SELECT i.body,o.rid FROM agent_operations o JOIN agent_inbox i ON i.sid=o.sid AND i.run=o.rid "
            "WHERE o.sid=? AND o.operation=? AND o.method IN ('session.start','session.send') "
            "AND i.kind='user.message' ORDER BY i.position LIMIT 1", scope.key, data["operationId"],
        )
        if not target or json.loads(target["body"]).get("acp", {}).get("turnId") != data["turnId"]:
            return False
        event.update(type="run.cancel", payload={"runId": target["rid"], "operationId": data["operationId"]},
                     acp={"background": True})
        return True
    rows = tx.execute("SELECT eid,body,run,state FROM agent_inbox WHERE sid=? AND kind='user.message' "
                      "AND (state IN ('active','pending') OR (state='suspended' AND run IN "
                      "(SELECT rid FROM agent_runs WHERE sid=? AND state='blocked'))) ORDER BY position",
                      scope.key, scope.key)
    target = primary = None
    for row in rows:
        message = json.loads(row["body"])
        if row["state"] != "pending" and primary is None:
            primary = message.get("acp", {}).get("turnId")
        if message.get("acp", {}).get("turnId") == data["turnId"]:
            target = row
            break
    if kind == "session/cancel":
        if target is None:
            return False
        if target["state"] == "pending":
            message["acp"]["cancelRequested"] = True
            tx.execute("UPDATE agent_inbox SET body=? WHERE sid=? AND eid=?",
                       encode(message), scope.key, target["eid"])
            return False
        if primary != data["turnId"]:
            queue_packet(tx, scope, shared_reply(scope.session_id, data["turnId"], primary), target["run"])
            return False
        if target["state"] == "suspended":
            # Reuse the original Run and recovery checks. Never steal the lease
            # from the worker that just suspended it or restart another prompt.
            size = tx.one("SELECT log_size FROM agent_sessions WHERE sid=?", scope.key)["log_size"]
            if can_resume(tx, scope.key, target["run"], size):
                db.activate_run(tx, scope.key, target["run"], size)
        event.update(type="run.cancel", payload={"runId": target["run"]})
    elif target is None or target["state"] != "active":
        queue_packet(tx, scope, error(request, -32602, "No matching active prompt"))
        return False
    else:
        data["runId"] = target["run"]
        if kind == "_cancel_inject":
            if not input_receipts.can_withdraw(tx, scope.key, data):
                queue_packet(tx, scope, response(request, {"ok": False}))
                return False
            event["type"] = "acp.withdraw"
        else:
            receipt = input_receipts.admission(tx, scope.key, data)
            queue_packet(tx, scope, response(request, receipt))
            if not receipt.get("ok") or receipt.get("deduplicated"):
                return False
            event["type"] = "user.supplement"
    if event["type"] != "acp.withdraw":
        del event["acp"]
    return True


def _match_response(tx: Tx, sid: str, event: Json) -> bool:
    """Match outside the Run queue, even when another instance owns the Run."""
    packet = event["payload"]
    result = packet.get("result")
    if isinstance(result, dict) and result.get("status") == "accepted" and "instruction" in result:
        # Older device bridges echo the request. Keep the receipt, not a second copy of the task.
        packet = {**packet, "result": {k: v for k, v in result.items() if k != "instruction"}}
    row = tx.one("UPDATE agent_acp_calls SET reply=? WHERE sid=? AND rpc=? AND reply IS NULL "
                 "RETURNING operation,binding,deadline", encode(packet), sid, packet["id"])
    if not row:
        return False
    if row["binding"]:
        if row["deadline"] <= int(tx.now() * 1000) or "error" in packet:
            return False
        # Delegated approvals do not retain a worker or block later user turns.
        event.update(type="acp.decision", payload={**json.loads(row["binding"]), "reply": packet["result"]})
        return True
    # A write may have timed out or lost its owner before the receipt arrived.
    updated = tx.execute("UPDATE agent_operations SET check_at=? WHERE sid=? AND operation=? AND result IS NULL",
                         tx.now(), sid, row["operation"])
    if updated.rowcount:
        tx.execute("UPDATE agent_sessions SET ready=? WHERE sid=? AND (ready IS NULL OR ready>?)",
                   tx.now(), sid, tx.now())
    return False


_LIVE_LEGACY = ("FROM agent_inbox WHERE sid=? AND state IN ('pending','active','suspended') "
                "AND kind='user.message' AND turn_id IS NULL")


def _bind_legacy_turns(tx: Tx, sid: str) -> None:
    """Bind only in-flight pre-upgrade prompts, never scan or decode finished history."""
    after = ""
    while rows := tx.execute(f"SELECT eid,body {_LIVE_LEGACY} AND eid>? ORDER BY eid LIMIT 8",
                             sid, after).fetchall():
        for row in rows:
            after = row["eid"]
            turn = json.loads(row["body"]).get("acp", {}).get("turnId")
            if turn:
                tx.execute("UPDATE agent_inbox SET turn_id=? WHERE sid=? AND eid=? AND NOT EXISTS "
                           "(SELECT 1 FROM agent_inbox WHERE sid=? AND turn_id=?)",
                           turn, sid, after, sid, turn)


def _insert_prompt(tx: Tx, scope: Scope, position: str, event: Json, received: int) -> bool:
    """One logical ACP prompt per session and turn, even across transport retries."""
    sid, eid, request = scope.key, event["eventId"], event["acp"]
    turn = request["turnId"]
    decision = "decision" in event["payload"]
    # Reserve the turn before mutating a question. A rejected answer must
    # still remember its RPC identity without storing the invalid payload.
    body = encode({"acp": request} if decision else event)
    inserted = tx.execute(
        "INSERT INTO agent_inbox(sid,eid,position,body,kind,received,state,turn_id) "
        "SELECT ?,?,?,?,'user.message',?,?,? WHERE NOT EXISTS "
        "(SELECT 1 FROM agent_inbox WHERE sid=? AND turn_id=?) ON CONFLICT DO NOTHING",
        sid, eid, position, body, received, "done" if decision else "pending", turn, sid, turn,
    )
    if inserted.rowcount:
        return True
    # Never answer an already-bound RPC twice or attach a new call to its result.
    old = tx.one("SELECT body FROM agent_inbox WHERE sid=? AND turn_id=?", sid, turn)
    if old and json.loads(old["body"])["acp"]["id"] != request["id"]:
        # ':' is forbidden in an ACP turn ID. Repeated conflicting calls
        # therefore have a separate, stable rejection receipt.
        rejection = turn + ":" + digest(request["id"])
        recorded = tx.execute(
            "INSERT INTO agent_inbox(sid,eid,position,body,kind,received,state,turn_id) "
            "SELECT ?,?,?,'{}','acp.reply',?,'done',? WHERE NOT EXISTS "
            "(SELECT 1 FROM agent_inbox WHERE sid=? AND turn_id=?) ON CONFLICT DO NOTHING",
            sid, eid, position, received, rejection, sid, rejection,
        )
        if recorded.rowcount:
            queue_packet(tx, scope, error(request, -32602, "Turn already accepted"))
    return False


def admit(db: Database, scope: Scope, entries: list[tuple[str, Json]]) -> tuple[str, bool]:
    """Deduplication, immediate replies and any control admission commit together."""
    sid = scope.key
    with db.tx() as tx:
        now = tx.now()
        # A first plain prompt always creates work. Initialize its ready time
        # in the insert, keeping duplicates and control-only sessions asleep.
        first = entries[0][1] if entries else None
        ready = now if first and first["type"] == "user.message" and "decision" not in first["payload"] else None
        created = tx.one(
            "INSERT INTO agent_sessions (sid,scope,created,ready) VALUES (?,?,?,?) "
            "ON CONFLICT DO NOTHING RETURNING owner,expires",
            sid, encode(scope.wire()), int(now * 1000), ready,
        )
        if not created and any(event["type"] == "user.message" for _, event in entries):
            session = tx.one(f"SELECT owner,expires,EXISTS(SELECT 1 {_LIVE_LEGACY}) AS legacy "
                             "FROM agent_sessions WHERE sid=?" + tx.lock, sid, sid)
            if session["legacy"]:
                _bind_legacy_turns(tx, sid)
        else:
            session = created or tx.one("SELECT owner,expires FROM agent_sessions WHERE sid=?" + tx.lock, sid)
        wake = False
        for position, event in entries:
            if event["scope"] != scope.wire():
                raise ValueError("mismatched relay scope")
            eid, kind, data = event["eventId"], event["type"], event["payload"]
            if kind == "acp.response":
                if not _match_response(tx, sid, event):
                    continue
                kind, data = event["type"], event["payload"]
            if kind == "timer.triggered":
                eid = timer_key(data)
            if kind == "user.message":
                if not _insert_prompt(tx, scope, position, event, int(now * 1000)):
                    continue
                if "decision" not in data:
                    wake = True
                    continue
                if not claim_answer(tx, sid, event):
                    queue_packet(tx, scope, error(event["acp"], -32602, "Invalid, expired or answered user request"))
                    continue
                tx.execute("UPDATE agent_inbox SET state='pending',body=? WHERE sid=? AND eid=?",
                           encode(event), sid, eid)
                wake = True
                continue
            if kind in ("acp.device", "timer.triggered", "memory.revoked", "acp.decision"):
                # No claim or control resolution remains after deduplication.
                inserted = tx.execute(
                    "INSERT INTO agent_inbox (sid,eid,position,body,kind,operation,received,state) "
                    "VALUES (?,?,?,?,?,?,?,'pending') ON CONFLICT DO NOTHING",
                    sid, eid, position, encode(event), kind, data.get("operationId"), int(now * 1000),
                )
                wake = wake or bool(inserted.rowcount)
                continue
            received = tx.execute(
                "INSERT INTO agent_inbox (sid,eid,position,body,kind,operation,received,state) "
                "VALUES (?,?,?,?,?,?,?,'done') ON CONFLICT DO NOTHING",
                sid, eid, position, "{}", kind, data.get("operationId"), int(now * 1000),
            )
            if not received.rowcount:
                continue
            if kind == "acp.reply":
                if data.get("states"):
                    tx.execute("INSERT INTO agent_device_subscriptions(sid) VALUES(?) ON CONFLICT DO NOTHING", sid)
                elif "states" in data:
                    tx.execute("DELETE FROM agent_device_subscriptions WHERE sid=?", sid)
                queue_packet(tx, scope, data["packet"])
                continue
            if kind == "acp.control" and not _control(db, tx, scope, event):
                continue
            run = event["payload"]["runId"] if event["type"] == "user.supplement" else None
            tx.execute("UPDATE agent_inbox SET state='pending',kind=?,body=?,run=? WHERE sid=? AND eid=?",
                       event["type"], encode(event), run, sid, eid)
            wake = True
        if wake and (not created or ready is None):
            tx.execute("UPDATE agent_sessions SET ready=? WHERE sid=? AND (ready IS NULL OR ready>?)",
                       now, sid, now)
    # Only return a routing hint after commit. A stale hint cannot grant ownership.
    owner = session["owner"] if session["expires"] > now else None
    return owner or "", wake
