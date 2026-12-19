"""Durable parent/child bindings. Only 2c can select an execution host."""
from __future__ import annotations

import asyncio
import json
import random
import re
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, AsyncIterator, Awaitable, Callable
from uuid import uuid4

from acp import RequestError
from acp.schema import RequestPermissionResponse

from ..acp_content import ask_device_grant, permission_choice
from ..desktop_memory.backend import DATE_READ_PATH_PATTERN
from ..device_artifacts import artifact_refs
from ..device_delegation import (
    READY, RESULT_FIELDS, TERMINAL, TOOL_NAMES, DeviceDelegations, DeviceNames, definitive_device_failure,
    permission_decision, turn_identity, valid_session_title, valid_start_receipt,
)
from .backend import BackendClient, BackendError, READS
from .contracts import Batch, Json, Lease, checked, digest, encode
from .device_input import current_request, release_undelivered_answer, reply_args
from .plans import ScheduleDrafts, context_params

if TYPE_CHECKING:
    from .database import Database, Tx

_TASK_CONTROLS = {"session.pause", "session.resume"}
_DEVICE_WRITES = {"session.start", "session.send", "session.cancel", "permission.apply_decision", "input.respond",
                  *_TASK_CONTROLS}
_DEVICE_READS = (set(TOOL_NAMES) - _DEVICE_WRITES - {"artifact.upload", "list"}) | {"device.list", "session.search"}
_INDEX_PARAMS = {"context.get": set(), "memory.snapshot": {"ifVersion"},
                 "session.search": {"query", "limit", "cursor"}}
_TERMINAL = TERMINAL | {"completed"}
_NOTICE = READY | {"completed", "waiting"}
_TARGET = ("deviceId", "sessionId", "turnId")


def _can_control(child: Json, method: str, params: Json) -> bool:
    if turn_identity(child) != turn_identity(params) or child.get("stopped"):
        return False
    if method == "session.pause":
        return child["status"] in ("accepted", "running")
    return (child["status"] == "paused" and bool(params.get("checkpointId"))
            and params["checkpointId"] == child["progress"].get("checkpointId"))


def _control_result(tx: Tx, sid: str, operation: str, method: str, params: Json, result: Json) -> Json:
    """Only an applied receipt can move the bound task. A late ACK cannot reopen a finished task."""
    prior = tx.one("SELECT result FROM agent_operations WHERE sid=? AND operation=? AND method=? AND request=?",
                   sid, operation, method, encode(params))
    if not prior:
        raise BackendError("unknown_control")
    if prior["result"] is not None:
        return json.loads(prior["result"])
    binding = {k: params[k] for k in (*_TARGET, "parentOperationId")}
    if result.get("operationId") != operation or any(result.get(k) != v for k, v in binding.items()):
        raise BackendError("unconfirmed_control", uncertain=True)
    if result.get("applied") is False:
        return {"error": "control_refused"}
    pause = method == "session.pause"
    status = "paused" if pause else "running"
    checkpoint = result.get("checkpointId")
    if (result.get("applied") is not True or result.get("status") != status
            or not isinstance(checkpoint, str) or not checkpoint.strip() or len(checkpoint) > 256
            or (pause and result.get("quiescent") is not True)
            or (not pause and (checkpoint != params["checkpointId"] or result.get("resumedFromCheckpoint") is not True))):
        raise BackendError("unconfirmed_control", uncertain=True)
    target = params["parentOperationId"]
    row = tx.one("SELECT body,stopped FROM agent_delegations WHERE sid=? AND operation=?", sid, target)
    if not row or row["stopped"] or not _can_control(child := json.loads(row["body"]), method, params):
        return {"error": "control_superseded"}
    child["status"] = status
    if pause:
        child["progress"]["checkpointId"] = checkpoint
    else:
        child["progress"].pop("checkpointId", None)
    tx.execute("UPDATE agent_delegations SET body=? WHERE sid=? AND operation=?", encode(child), sid, target)
    return {**binding, "status": status, "applied": True, "checkpointId": checkpoint}


def scalar_fields(data: Json, *keys: str) -> Json:
    """Only project named scalars from a service response into the assistant."""
    return {k: data[k] for k in keys if isinstance(data.get(k), (str, int, float))}


def memory_entries(rows: list, *, index: bool = False) -> list:
    """The snapshot index may contain titles. Search hits must identify a note."""
    entries = []
    for row in rows:
        if index and isinstance(row, str):
            entries.append(row)
        if not isinstance(row, dict) or "sessionId" in row or "session_id" in row:
            continue
        kind = row.get("memory_type", row.get("memoryType"))
        resource = row.get("resource_type", row.get("resourceType", row.get("type")))
        if (row.get("source") not in (None, "memory", "core", "managed")
                or kind not in (None, "automatic", "user_item")
                or resource not in (None, "memory_fact", "item_memory", "date_session_title")
                or not (index or kind or resource or row.get("entry_ref"))):
            continue
        entry = scalar_fields(row, "path", "title", "name", "description", "entry_ref", "version",
                              "display_title", "excerpt", "snippet", "truncated", "updatedAt")
        if entry:
            entries.append(entry)
    return entries


def _memory_request(method: str, params: Json) -> Json:
    if method == "memory.read":
        path = params.get("path")
        if not isinstance(path, str) or (path not in ("user.md", "memory.md")
                                        and not re.fullmatch(DATE_READ_PATH_PATTERN, path)):
            raise BackendError("invalid_memory_path")
        return {"path": path}
    if method == "memory.search":
        if params.get("mode", "general") != "general" or params.get("include_qa", False) is not False:
            raise BackendError("original_history_unavailable")
        # 2c's desktop mode=general uses hybrid retrieval, which can include QA.
        # Omitting mode selects user items and automatic memory only.
        return {"query": params["query"], "limit": params.get("limit", 6), "include_qa": False}
    return params


def _execution_sessions(result: Json, parent: str) -> Json:
    """Keep device task references only, including legacy string session IDs."""
    sessions = []
    if ("error" in result or result.get("source") not in (None, "device", "execution")
            or not isinstance(result.get("sessions"), list)):
        raise BackendError("invalid_session_index")
    for row in result["sessions"]:
        if isinstance(row, str):
            if row.strip() and row.strip() != parent:
                sessions.append(row)
        elif isinstance(row, dict) and row.get("source") in (None, "device", "execution"):
            session = row.get("sessionId")
            if isinstance(session, str) and session.strip() and session.strip() != parent:
                sessions.append(scalar_fields(row, "deviceId", "deviceName", "sessionId", "turnId", "title",
                                              "subject", "workspaceDir", "status", "updatedAt"))
    return {**scalar_fields(result, "nextCursor"), "sessions": sessions}


def finish_receipts(tx: Tx, batch: Batch, kind: str, payload: Json, silent: bool,
                    device_receipts: dict[str, int] | None) -> None:
    """Advance result cursors in the transaction that enqueues the parent reply."""
    sid, rid = batch.lease.key, batch.run_id
    replied = (not silent and kind == "completed" and payload.get("stopReason", "end_turn") == "end_turn"
               and bool((payload.get("text") or "").strip()))
    if replied and device_receipts:
        rows = tx.execute("SELECT operation,body,read_seq FROM agent_delegations "
                          "WHERE sid=? AND reader=? AND read_seq>consumed", sid, rid).fetchall()
        for row in rows:
            if DeviceDelegations.confirmed_seq(json.loads(row["body"]), device_receipts) >= row["read_seq"]:
                tx.execute("UPDATE agent_delegations SET consumed=read_seq WHERE sid=? AND operation=?",
                           sid, row["operation"])
    tx.execute("UPDATE agent_delegations SET reader=NULL,read_seq=NULL WHERE sid=? AND reader=?", sid, rid)
    sources = batch.events if replied or kind == "approval" else ()
    if not silent and kind == "waiting" and batch.events[0]["type"].startswith("session."):
        # Only a model question published by this run reports its triggering callback.
        # Bound device cards settle in record_cards. Reads of other tasks stay unreported.
        if any(tx.one("SELECT 1 FROM agent_questions WHERE sid=? AND request_id=? AND rid=?",
                      sid, card["receipt"]["requestId"], rid)
               for card in payload.get("cards", ()) if "binding" not in card):
            sources = batch.events[:1]
    for event in sources:
        if event["type"].startswith("session."):
            data = event["payload"]
            tx.execute("UPDATE agent_delegations SET consumed=version WHERE sid=? AND operation=? "
                       "AND version=?", sid, data["operationId"], data["seq"])


@dataclass
class ExtractionWindow:
    """One lease can overlap one post-reply candidate RPC with its next foreground turn."""

    lease: Lease
    task: asyncio.Task[None] | None = None
    active: tuple[str, str] | None = None
    queued: tuple[str, ...] = ()
    resume_idle: bool = False
    older: bool = False


_extractions: ContextVar[ExtractionWindow | None] = ContextVar("cloud_extractions", default=None)


def current_extraction(lease: Lease) -> ExtractionWindow | None:
    window = _extractions.get()
    return window if window is not None and window.lease == lease else None


@asynccontextmanager
async def extraction_window(lease: Lease, enabled: bool) -> AsyncIterator[ExtractionWindow | None]:
    window = ExtractionWindow(lease) if enabled else None
    token = _extractions.set(window)
    try:
        yield window
    finally:
        _extractions.reset(token)
        if window is not None and window.task is not None:
            # Never detach an issued write across revocation or ownership transfer.
            await window.task


class DelegationStore:
    def __init__(self, db: Database):
        self.db = db

    @staticmethod
    def _retire_extraction(tx: Tx, batch: Batch, params: Json) -> bool:
        # Only the exact candidate set may close the post-reply dispatch window.
        if params.keys() != {"inputIds", "candidatesOnly"} or params["candidatesOnly"] is not True:
            return False
        sid = batch.lease.key
        row = tx.one("DELETE FROM agent_extractions WHERE sid=? AND rid=? AND input_ids=? "
                     "RETURNING EXISTS (SELECT 1 FROM agent_inbox WHERE sid=? AND state='pending') AS backlog",
                     sid, batch.run_id, encode(params["inputIds"]), sid)
        return bool(row and row["backlog"])

    def reserve(self, batch: Batch, operation: str, method: str, params: Json,
                prepare=None, packet: Json | None = None) -> tuple[str, bool, Json | None]:
        with self.db.owned(batch.lease) as tx:
            sid = batch.lease.key
            request = encode(params)
            if method in _TASK_CONTROLS:
                if self.db._pending_stops(tx, sid, batch.run_id):
                    raise BackendError("run_cancelled")
                prior = tx.one("SELECT request,method,result FROM agent_operations WHERE sid=? AND operation=?",
                               sid, operation)
                if prior:
                    if prior["request"] != request or prior["method"] != method:
                        raise BackendError("operation_conflict")
                    return operation, False, json.loads(prior["result"]) if prior["result"] else None
                row = tx.one("SELECT body,stopped FROM agent_delegations WHERE sid=? AND operation=?",
                             sid, params["parentOperationId"])
                if not row or row["stopped"] or not _can_control(json.loads(row["body"]), method, params):
                    raise BackendError("task_state_changed")
                for row in tx.execute("SELECT request FROM agent_operations WHERE sid=? "
                                      "AND method IN ('session.pause','session.resume') AND result IS NULL", sid):
                    if turn_identity(json.loads(row["request"])) == turn_identity(params):
                        raise BackendError("control_pending", uncertain=True)
            if method in ("permission.apply_decision", "input.respond", *_TASK_CONTROLS):
                for row in tx.execute("SELECT request FROM agent_operations WHERE sid=? "
                                      "AND method='session.cancel' AND result IS NULL", sid):
                    if turn_identity(json.loads(row["request"])) == turn_identity(params):
                        raise BackendError("cancellation_pending")
            if method in ("session.start", "session.send"):
                if self.db._pending_stops(tx, sid, batch.run_id):
                    raise BackendError("run_cancelled")
                # A reconciliation page is not the complete set of outstanding writes.
                # A regenerated display title must never turn an uncertain delivery into a second task.
                # Negotiated features are local evidence, not part of the task identity.
                match = ("(request::jsonb - 'title' - '_deviceFeatures') = (?::jsonb - 'title' - '_deviceFeatures')"
                         if self.db.pg else "json_remove(request,'$.title','$._deviceFeatures')="
                         "json_remove(?,'$.title','$._deviceFeatures')")
                pending = tx.one("SELECT operation FROM agent_operations WHERE sid=? AND result IS NULL "
                                 f"AND method=? AND {match}", sid, method, request)
                if pending:
                    return pending["operation"], False, None
            if method == "session.cancel":
                # Transfer the intent to the durable cancellation in this transaction,
                # including when a second click finds the previous operation.
                tx.execute("UPDATE agent_operations SET cancel_requested=0 WHERE sid=? AND operation=?",
                           sid, params["operationId"])
                previous = tx.one("SELECT operation,result FROM agent_operations WHERE sid=? AND method=? AND request=?",
                                  sid, method, request)
                if previous:
                    return previous["operation"], False, json.loads(previous["result"]) if previous["result"] else None
            values = "VALUES(?,?,?,?,?,?)"
            args = (sid, operation, batch.run_id, method, request, tx.now() + 2)
            if method == "memory.extract":
                # Check consent and the main stop after acquiring the same session
                # lock as admission. Recheck even when this operation already exists.
                target = ("body::jsonb->'payload'->>'runId'" if self.db.pg else "json_extract(body,'$.payload.runId')")
                blocked = ("SELECT kind FROM agent_inbox WHERE sid=? AND state IN ('pending','active') "
                           f"AND (kind='memory.revoked' OR (kind='run.cancel' AND operation IS NULL AND {target}=?))")
                values = f"SELECT ?,?,?,?,?,? WHERE NOT EXISTS ({blocked})"
                args += (sid, batch.run_id)
            inserted = tx.execute(
                "INSERT INTO agent_operations(sid,operation,rid,method,request,check_at) "
                f"{values} ON CONFLICT DO NOTHING", *args,
            )
            if inserted.rowcount:
                if prepare is not None:
                    prepare(tx, packet)
                return operation, True, None
            if method == "memory.extract":
                veto = tx.one(blocked + " ORDER BY kind LIMIT 1", sid, batch.run_id)
                if veto:
                    raise BackendError("memory_revoked" if veto["kind"] == "memory.revoked" else "run_cancelled")
            row = tx.one("SELECT rid,method,request,result,checks,check_at FROM agent_operations "
                         "WHERE sid=? AND operation=?", sid, operation)
            if not row or row["method"] != method or row["request"] != request:
                raise BackendError("operation_conflict")
            if method == "memory.extract":
                if row["rid"] != batch.run_id:
                    raise BackendError("operation_conflict")
                if row["result"] is not None:
                    # A pre-upgrade worker could crash between resolve and hand-off.
                    self._retire_extraction(tx, batch, params)
                elif row["checks"] and row["check_at"] is not None and row["check_at"] > tx.now():
                    # The idle reconciler just checked this reservation. Respect its backoff.
                    raise BackendError("extraction_deferred", uncertain=True)
            return operation, False, json.loads(row["result"]) if row["result"] else None

    def resolve(self, batch: Batch, operation: str, method: str, params: Json, result: Json,
                *, device_name: str | None = None) -> Json:
        sid = batch.lease.key
        with self.db.owned(batch.lease) as tx:
            if result.get("delivery") == "unknown" or (
                isinstance(result.get("error"), dict) and result["error"].get("delivery") == "unknown"
            ):
                raise BackendError("outcome_unknown", uncertain=True)
            if method.startswith("memory."):
                # Initialization and extraction are service-side. Only keep the receipt,
                # including when recovering a write from operation.get after a timeout.
                result = ({"error": "operation_rejected"} if result.get("error") else
                          scalar_fields(result, "applied", "accepted", "status", "revision", "version", "path"))
            if method in ("session.start", "session.send") and not result.get("error"):
                if (str(result.get("sessionId", "")).strip() == batch.lease.scope.session_id
                        or result.get("operationId", operation) != operation
                        or not valid_start_receipt(result, params["deviceId"], params.get("sessionId"))):
                    raise BackendError("unconfirmed_delegation", uncertain=True)
                result = {k: v for k, v in result.items() if k != "instruction"}
                child = checked("delegation", dict(
                    schemaVersion=1, scope=batch.lease.scope.wire(), operationId=operation,
                    sessionId=result["sessionId"], turnId=result["turnId"], deviceId=result["deviceId"],
                    status="accepted", progress={**result, "deviceName": device_name or result.get("deviceName"),
                                                 "_inputRespond": "input.respond" in params.get("_deviceFeatures", [])},
                ))
                tx.execute(
                    "INSERT INTO agent_delegations(sid,operation,rid,body,updated) "
                    "SELECT sid,operation,rid,?,? FROM agent_operations WHERE sid=? AND operation=? "
                    "ON CONFLICT DO NOTHING", encode(child), tx.now(), sid, operation,
                )
            if method in _TASK_CONTROLS and not result.get("error"):
                result = _control_result(tx, sid, operation, method, params, result)
            if method == "permission.apply_decision" and not result.get("error") and result.get("applied") is not True:
                raise BackendError("unconfirmed_approval", uncertain=True)
            if method == "input.respond" and not result.get("error"):
                expected = {k: params[k] for k in ("deviceId", "sessionId", "turnId", "parentOperationId",
                                                    "continuationOfTurnId")}
                expected.update(operationId=operation, requestId=params["userDecision"]["requestId"],
                                toolCallId=params["userDecision"]["toolCallId"])
                if result.get("applied") is not True or any(
                        k in result and result[k] != value for k, value in expected.items()):
                    raise BackendError("unconfirmed_answer", uncertain=True)
            if method == "session.cancel" and not result.get("error"):
                accepted = result.get("accepted")
                positive = result.get("status") in ("accepted", "cancelled")
                if (result.get("operationId", operation) != operation
                        or ("accepted" in result and type(accepted) is not bool)
                        or (accepted is None and not positive) or (accepted is False and positive)
                        or any(result.get(k, params[k]) != params[k] for k in ("deviceId", "sessionId", "turnId"))):
                    raise BackendError("unconfirmed_cancel", uncertain=True)
                # Acceptance blocks further decisions, but is not a terminal
                # state. A result may beat cancellation on the remote device.
                if accepted is not False:
                    target = params["operationId"]
                    row = tx.one("SELECT body FROM agent_delegations WHERE sid=? AND operation=?", sid, target)
                    child = json.loads(row["body"])
                    if child["status"] not in _TERMINAL:
                        child["status"] = "cancellation_pending"
                        tx.execute("UPDATE agent_delegations SET body=?,consumed=version WHERE sid=? AND operation=?",
                                   encode(child), sid, target)
            if method != "memory.extract":
                updated = tx.execute("UPDATE agent_operations SET result=?,check_at=0,"
                                     "cancel_requested=CASE WHEN ?=1 THEN 0 ELSE cancel_requested END "
                                     "WHERE sid=? AND operation=? AND result IS NULL",
                                     encode(result), int(bool(result.get("error"))), sid, operation)
                if updated.rowcount and method == "input.respond" and isinstance(result.get("error"), dict):
                    error = result["error"]
                    detail = error.get("data")
                    if (isinstance(detail, dict) and detail.get("delivery") == "not_sent"
                            and detail.get("deviceId") == params["deviceId"]
                            and definitive_device_failure(error, params["deviceId"])):
                        # Reconciliation may receive this proof after the originating Run has finished.
                        release_undelivered_answer(tx, sid, operation)
                tx.execute("UPDATE agent_inbox SET state='pending' WHERE sid=? AND operation=? AND state='held'",
                           sid, operation)
                return result
            # Close the extraction grant and store the receipt together. Only a
            # session dispatch can release held device events.
            key = sid, operation, batch.run_id, encode(params)
            match = "sid=? AND operation=? AND rid=? AND method='memory.extract' AND request=?"
            saved = tx.execute(f"UPDATE agent_operations SET result=?,check_at=0 WHERE {match} AND result IS NULL",
                               encode(result), *key)
            if not saved.rowcount:
                prior = tx.one(f"SELECT result FROM agent_operations WHERE {match}", *key)
                if not prior or prior["result"] is None:
                    raise BackendError("operation_conflict")
                result = json.loads(prior["result"])
            backlog = self._retire_extraction(tx, batch, params)
        if backlog:
            # Publish after commit. start() still checks eligibility under the lease.
            self.db.note_extraction_backlog(batch)
        return result

    def schedule_check(self, lease: Lease, operation: str) -> None:
        with self.db.owned(lease) as tx:
            row = tx.one("SELECT checks FROM agent_operations WHERE sid=? AND operation=?", lease.key, operation)
            attempts = row["checks"]
            delay = (2, 10, 60, 300)
            due = tx.now() + (delay[attempts] if attempts < len(delay) else random.uniform(3000, 4200))
            tx.execute("UPDATE agent_operations SET check_at=?,checks=checks+1 WHERE sid=? AND operation=?",
                       due, lease.key, operation)

    def can_lookup_dispatch(self, batch: Batch, operation: str, method: str, params: Json) -> bool:
        """Allow only the reconciler to ask about this scope's original outstanding dispatch."""
        if (operation != batch.reconcile_operation or method not in ("session.start", "session.send")
                or "device.operation.get" not in params.get("_deviceFeatures", [])):
            return False
        with self.db.owned(batch.lease) as tx:
            return bool(tx.one("SELECT 1 FROM agent_operations WHERE sid=? AND operation=? AND rid=? "
                               "AND method=? AND request=? AND result IS NULL",
                               batch.lease.key, operation, batch.run_id, method, encode(params)))

    _PENDING = "FROM agent_operations WHERE sid=? AND (result IS NULL OR cancel_requested=1) "
    _PENDING_ORDER = "ORDER BY COALESCE(check_at,0),checks,operation LIMIT 32"

    def pending(self, lease: Lease, *, due_only: bool = False) -> list[Json]:
        with self.db.owned(lease) as tx:
            due = "AND (check_at IS NULL OR check_at<=?)" if due_only else ""
            args = [lease.key, tx.now()] if due_only else [lease.key]
            rows = tx.execute("SELECT operation,rid,method,request,result "
                              f"{self._PENDING}{due} {self._PENDING_ORDER}", *args)
            return [dict(operationId=r["operation"], runId=r["rid"], method=r["method"],
                         bound=r["result"] is not None, params=json.loads(r["request"])) for r in rows]

    def list(self, lease: Lease, *, limit: int = 24) -> list[Json]:
        with self.db.owned(lease) as tx:
            rows = tx.execute(
                "SELECT body,version,consumed,stopped FROM agent_delegations WHERE sid=? "
                "ORDER BY updated DESC LIMIT ?", lease.key, limit,
            )
            return [dict(json.loads(r["body"]), stopped=bool(r["stopped"]),
                         unreported=r["version"] > r["consumed"]) for r in rows]

    def _identity_columns(self) -> tuple[str, str, str]:
        def column(name: str) -> str:
            return f"(body::jsonb->>'{name}')" if self.db.pg else f"json_extract(body,'$.{name}')"

        return column("deviceId"), column("sessionId"), column("turnId")

    def _sessions_sql(self) -> str:
        """Limit distinct sessions, never individual operations. Late progress cannot reorder turns."""
        device, session, _ = self._identity_columns()
        return (
            "WITH turns AS (SELECT sid,operation,body,stopped,updated, "
            f"ROW_NUMBER() OVER (PARTITION BY {device},{session} ORDER BY updated DESC,operation DESC) AS n, "
            f"FIRST_VALUE(operation) OVER (PARTITION BY {device},{session} ORDER BY updated,operation) AS origin, "
            "MAX(CASE WHEN consumed<version AND stopped=0 THEN 1 ELSE 0 END) OVER "
            f"(PARTITION BY {device},{session}) AS pending FROM agent_delegations WHERE sid=?) "
            "SELECT t.body,t.stopped,t.pending,first_op.request AS original,last_op.request AS latest "
            "FROM turns t JOIN agent_operations first_op ON first_op.sid=t.sid AND first_op.operation=t.origin "
            "JOIN agent_operations last_op ON last_op.sid=t.sid AND last_op.operation=t.operation "
            "WHERE t.n=1 ORDER BY t.pending DESC,t.updated DESC LIMIT ?"
        )

    @staticmethod
    def _sessions(rows: list[Json]) -> list[Json]:
        sessions = []
        for row in rows:
            original, latest = json.loads(row["original"]), json.loads(row["latest"])
            # Old requests and the first send to an imported session may have no title.
            subject = original.get("title") or " ".join(original["instruction"].split())[:32]
            sessions.append(dict(json.loads(row["body"]), stopped=bool(row["stopped"]),
                                 unreported=bool(row["pending"]), subject=subject,
                                 latestInstruction=latest["instruction"]))
        return sessions

    def sessions(self, lease: Lease, limit: int = 24) -> list[Json]:
        with self.db.owned(lease) as tx:
            rows = tx.execute(self._sessions_sql(), lease.key, limit).fetchall()
        return self._sessions(rows)

    def context_facts(self, lease: Lease) -> tuple[list[Json], list[Json]]:
        """Read bounded local facts under one lease check, independently of external calls."""
        from .database import LostLease

        sid = lease.key
        pending = f"SELECT operation,method {self._PENDING}{self._PENDING_ORDER}"
        if self.db.pg:
            # Independent aggregates avoid a cross product and share the statement snapshot.
            with self.db.tx(single=True) as tx:
                row = tx.one(
                    f"SELECT (SELECT json_agg(d) FROM ({self._sessions_sql()}) d) AS children, "
                    f"(SELECT json_agg(p) FROM ({pending}) p) AS unresolved "
                    "FROM agent_sessions WHERE sid=? AND owner=? AND epoch=? "
                    "AND expires>EXTRACT(EPOCH FROM statement_timestamp())",
                    sid, 24, sid, sid, lease.worker, lease.epoch,
                )
            if not row:
                raise LostLease("expired or superseded session writer")
            children, unresolved = row["children"] or [], row["unresolved"] or []
        else:
            with self.db.owned(lease) as tx:
                children = tx.execute(self._sessions_sql(), sid, 24).fetchall()
                unresolved = tx.execute(pending, sid).fetchall()
        window = current_extraction(lease)
        # An in-flight candidate RPC is not a lost operation for the model to repair.
        active = window.active if window else None
        return (self._sessions(children),
                [{"operationId": op["operation"], "method": op["method"]} for op in unresolved
                 if not (active and op["method"] == "memory.extract" and op["operation"] == active[1])])

    def find_turn(self, lease: Lease, target: Json) -> Json | None:
        device, session, turn = self._identity_columns()
        with self.db.owned(lease) as tx:
            row = tx.one(f"SELECT body FROM agent_delegations WHERE sid=? AND {device}=? AND {session}=? "
                         f"AND {turn}=? ORDER BY updated DESC LIMIT 1", lease.key, *turn_identity(target))
            return json.loads(row["body"]) if row else None

    def child(self, lease: Lease, operation: str) -> Json | None:
        with self.db.owned(lease) as tx:
            row = tx.one("SELECT body,stopped FROM agent_delegations WHERE sid=? AND operation=?",
                         lease.key, operation)
            if row:
                return dict(json.loads(row["body"]), stopped=bool(row["stopped"]))
            return None

    def unresolved_dispatch(self, lease: Lease, operation: str) -> tuple[str, Json, Json | None] | None:
        """Consult this operation even if it was outside the last reconciliation page."""
        with self.db.owned(lease) as tx:
            row = tx.one("SELECT o.method,o.request,c.reply FROM agent_operations o JOIN agent_acp_calls c "
                         "ON o.sid=c.sid AND o.operation=c.operation WHERE o.sid=? AND o.operation=? "
                         "AND o.method IN ('session.start','session.send') AND o.result IS NULL",
                         lease.key, operation)
            if not row:
                return None
            params = json.loads(row["request"])
            if row["reply"]:
                reply = json.loads(row["reply"])
                if "result" in reply:
                    # The ACK can commit between reconciliation and event admission.
                    # Bind the validated ACK first, never infer a conflicting identity.
                    receipt = reply["result"]
                    if (not valid_start_receipt(receipt, params["deviceId"], params.get("sessionId"))
                            or receipt.get("operationId", operation) != operation
                            or receipt.get("error") or receipt.get("delivery") == "unknown"):
                        return None
                    return row["method"], params, receipt
                if definitive_device_failure(reply["error"], params["deviceId"]):
                    return None
            return row["method"], params, None

    def submitted_answer(self, batch: Batch) -> bool:
        with self.db.owned(batch.lease) as tx:
            return bool(tx.one("SELECT 1 FROM agent_operations WHERE sid=? AND rid=? AND method='input.respond'",
                               batch.lease.key, batch.run_id))

    def request_stop(self, lease: Lease, operation: str) -> bool:
        """Persist stops before a late binding and identify controls from the relay."""
        with self.db.owned(lease) as tx:
            row = tx.execute("UPDATE agent_operations SET cancel_requested=1, "
                             "check_at=CASE WHEN cancel_requested=0 THEN ? ELSE check_at END, "
                             "checks=CASE WHEN cancel_requested=0 THEN 0 ELSE checks END WHERE sid=? AND operation=? "
                             "AND method IN ('session.start','session.send') AND (result IS NULL OR EXISTS "
                             "(SELECT 1 FROM agent_delegations WHERE sid=? AND operation=?))",
                             tx.now() + 2, lease.key, operation, lease.key, operation)
            if not row.rowcount:
                raise BackendError("unknown_target")
            return bool(tx.one("SELECT 1 FROM agent_inbox WHERE sid=? AND kind='run.cancel' AND operation=?",
                               lease.key, operation))

    def retire_stop(self, lease: Lease, operation: str) -> None:
        with self.db.owned(lease) as tx:
            tx.execute("UPDATE agent_operations SET cancel_requested=0 WHERE sid=? AND operation=?",
                       lease.key, operation)

    def cancellations(self, lease: Lease) -> list[str]:
        with self.db.owned(lease) as tx:
            rows = tx.execute("SELECT o.operation FROM agent_operations o JOIN agent_delegations d "
                              "ON o.sid=d.sid AND o.operation=d.operation "
                              "WHERE o.sid=? AND o.cancel_requested=1", lease.key)
            return [r["operation"] for r in rows]

    def observe(self, batch: Batch, kind: str, data: Json, *, read: bool = False) -> bool:
        """Return whether this main run should see the result, including after a crash."""
        sid, op = batch.lease.key, data["operationId"]
        with self.db.owned(batch.lease) as tx:
            row = tx.one("SELECT * FROM agent_delegations WHERE sid=? AND operation=?", sid, op)
            if not row:
                return False
            child = json.loads(row["body"])
            if turn_identity(data) != turn_identity(child):
                return False
            stopped = bool(row["stopped"])
            seq = data["seq"]
            if seq < row["version"]:
                return False
            if (seq == row["version"] and kind == "session.updated" and not read
                    and child["status"] == data.get("status") == "waiting_input"
                    and "rawOutput" in (data.get("inputRequest") or {})
                    and "rawOutput" not in (child["progress"].get("inputRequest") or {})):
                # An earlier status query may have carried only the question text.
                child["progress"]["inputRequest"] = data["inputRequest"]
                tx.execute("UPDATE agent_delegations SET body=? WHERE sid=? AND operation=?", encode(child), sid, op)
            if seq > row["version"]:
                if child["status"] in _TERMINAL and row["version"]:
                    return False
                status = kind.split(".")[-1] if kind != "session.updated" else data.get("status", "running")
                cancelling = child["status"] == "cancellation_pending" or stopped
                stopped = cancelling and status == "cancelled"
                previous = child["progress"]
                paused = child["status"] == "paused" and status == "running"
                child["status"] = ("cancellation_pending" if cancelling and status not in _TERMINAL
                                   else "paused" if paused else status)
                child["progress"] = {**data, "deviceName": previous.get("deviceName"),
                                     "_inputRespond": previous.get("_inputRespond") is True}
                child["progress"].pop("checkpointId", None)
                if paused:
                    child["progress"]["checkpointId"] = previous["checkpointId"]
                child["progress"].pop("instruction", None)
                # Progress supersedes an obsolete question and needs no assistant report.
                cursor = row["consumed"] if child["status"] in _NOTICE and not stopped else seq
                tx.execute("UPDATE agent_delegations SET body=?,version=?,consumed=?,stopped=? "
                           "WHERE sid=? AND operation=?", encode(child), seq, cursor, int(stopped), sid, op)
            notice = child["status"] in _NOTICE
            if read and notice:
                # A successful query is not durable proof of consumption. Advance
                # the receipt cursor only with the terminal parent transaction.
                tx.execute("UPDATE agent_delegations SET reader=?,read_seq=? WHERE sid=? AND operation=?",
                           batch.run_id, seq, sid, op)
            # A prior attempt may have read the same snapshot and crashed before
            # committing the model reply. Its pending read cannot suppress recovery.
            already_read = batch.attempt == 1 and row["reader"] == batch.run_id and row["read_seq"] == seq
            return notice and not read and not already_read and not stopped and seq > row["consumed"]


@dataclass
class _GrantResume:
    ticket: asyncio.Event | None = None


_grant_resume: ContextVar[_GrantResume | None] = ContextVar("cloud_grant_resume", default=None)


def defer_grant_resume(ticket: asyncio.Event) -> bool:
    # The card runs in a child task. Hand the ticket back to this one
    # permission check without changing the broker's answer or its timeout.
    recovery = _grant_resume.get()
    if recovery is None:
        return False
    recovery.ticket = ticket
    return True


class _CloudDevices(DeviceDelegations):
    async def check_grant(self, operation: str, device_id: str, *, upload: bool = False) -> None:
        recovery = _GrantResume()
        token = _grant_resume.set(recovery)
        try:
            await super().check_grant(operation, device_id, upload=upload)
        except Exception:
            # Denials and genuine timeouts skip the directory recheck.
            # A cancelled invocation must still drain without waiting here.
            if recovery.ticket is not None:
                await recovery.ticket.wait()
            raise
        finally:
            _grant_resume.reset(token)

    async def _grant_device(self, device_id: str, deadline: float, *,
                            expected_name: str | None = None) -> Json:
        recovery = _grant_resume.get()
        if recovery is not None and recovery.ticket is not None:
            # The broker starts a fresh directory RPC budget immediately after
            # the card returns. Spend neither deadline on local admission.
            clock = asyncio.get_running_loop().time
            start = clock()
            await recovery.ticket.wait()
            deadline += clock() - start
            recovery.ticket = None
        return await super()._grant_device(device_id, deadline, expected_name=expected_name)


class SessionExecutor:
    def __init__(self, backend: BackendClient, batch: Batch):
        self.backend = backend
        self.connection = backend.acp(batch)
        rpc = batch.events[0].get("acp", {}) if batch.events else {}
        self.turn = rpc.get("turnId", batch.run_id)
        self.background = rpc.get("background", False)
        self.batch = batch
        self.store = DelegationStore(backend.db)
        self.memory_allowed = True
        self.memory_unavailable = False
        self.drafts = ScheduleDrafts()
        self.names = DeviceNames()
        self.devices: DeviceDelegations | None = None
        self.restored_device_receipts: dict[str, int] = {}
        self.memory = None
        self.before_memory: Callable[[], Awaitable[bool]] | None = None
        self._directory: dict[str, Json] = {}
        self._controls: set[tuple[str, str, str]] = set()
        self.artifacts: set[str] = set()
        for event in batch.events:
            self.observe_artifacts(event["payload"])

    def observe_artifacts(self, data: Json) -> None:
        refs = data.get("artifacts")
        if isinstance(refs, list):
            self.artifacts.update(r for r in refs if isinstance(r, str) and r)

    def bind_devices(self, log=None) -> DeviceDelegations:
        """Reuse device identities across runs. Current authorization stays with the shared broker."""
        if self.devices is not None:
            return self.devices
        scope = self.batch.lease.scope
        devices = _CloudDevices(scope.session_id, self._device_request, lambda: self.turn, log,
                                names=self.names)
        devices.on_snapshot = self._observe_read
        devices.require_discovery = True
        devices.workspace_id = scope.workspace_id
        devices.input_artifacts = self.artifacts
        devices.bind_grant_turn(self.turn, "", self._grant)
        # Older directory entries can identify a target, never establish an execution grant.
        for device_id, label in devices.previous_directory.items():
            self.names.context.setdefault(device_id, label)
        self.devices = devices
        return devices

    async def _grant(self, device_id: str, name: str, permission: str) -> bool:
        if self.background:
            return False
        return await ask_device_grant(self.connection, self.batch.lease.scope.session_id, "zh",
                                      device_id, name, permission)

    async def _device_request(self, name: str, payload: Json) -> Json:
        """Keep the shared broker's wire packet intact. Index only the local operation facts."""
        if name != "device/request":
            raise ValueError("unexpected extension")
        method = payload["operation"]
        params = dict(payload["args"])
        if "deviceId" in payload:
            params["deviceId"] = payload["deviceId"]
        if method == "list":
            method = "device.list"
        elif method == "session.cancel":
            if turn_identity(params) in self._controls:
                # A refused pause is never permission to cancel. A user's explicit
                # targeted stop takes the separate cancel_target path.
                raise RequestError(-32003, "OPERATION_NOT_AUTHORIZED",
                                   {"reason": "control_cannot_cancel", "deviceId": params["deviceId"],
                                    "delivery": "not_sent"})
            binding = await asyncio.to_thread(self.store.find_turn, self.batch.lease, params)
            if not binding:
                raise BackendError("unknown_target")
            params["operationId"] = binding["operationId"]
        try:
            return await self.call(method, params, wire=payload)
        except BackendError as exc:
            if method not in _DEVICE_WRITES:
                raise
            if exc.code in ("invalid_device_profile", "invalid_device_version", "device_attachments_unsupported"):
                return {"error": {"code": "INVALID_ARGUMENTS", "message": exc.code,
                                  "data": {"deviceId": params["deviceId"], "delivery": "not_sent"}}}
            return {"error": {"message": "DEVICE_DELIVERY_UNKNOWN" if exc.uncertain else exc.code,
                              "data": {"deviceId": params["deviceId"],
                                       "delivery": "unknown" if exc.uncertain else "not_sent"}}}

    async def _observe_read(self, result: Json) -> None:
        if result.get("status") not in READY or type(result.get("seq")) is not int or result["seq"] < 1:
            return
        binding = await asyncio.to_thread(self.store.find_turn, self.batch.lease, result)
        if binding:
            op = binding["operationId"]
            if result.get("operationId", op) != op:
                raise BackendError("wrong_turn")
            await asyncio.to_thread(self.store.observe, self.batch, "session.updated",
                                    {**result, "operationId": op}, read=True)

    async def reconcile(self, operation: str, method: str, params: Json) -> Json:
        if method in _DEVICE_WRITES:
            try:
                try:
                    result = await self.connection.recover(operation)
                except RequestError as error:
                    result = self._rejection(error, method, params)
                return await asyncio.to_thread(self.store.resolve, self.batch, operation, method, params, result)
            except BackendError as exc:
                if not exc.uncertain or not await asyncio.to_thread(
                        self.store.can_lookup_dispatch, self.batch, operation, method, params):
                    raise
            # Lost ACP reply and no trusted device event. Query the receiver's
            # operation ledger; never reissue the dispatch or request its content.
            receipt = await self.backend.call(self.batch, "operation.get", {"operationId": operation}, uuid4().hex)
            result = receipt.get("result")
            if (receipt.get("state") != "recorded" or receipt.get("operationId") != operation
                    or receipt.get("method") != method or receipt.get("runId") != self.batch.run_id
                    or not isinstance(result, dict) or result.get("delivery") == "unknown"
                    or result.get("operationId", operation) != operation
                    or result.get("accepted", True) is not True or result.get("error")
                    or not valid_start_receipt(result, params["deviceId"], params.get("sessionId"))):
                raise BackendError("outcome_unknown", uncertain=True)
            result = {k: result[k] for k in (*_TARGET, "status", "deviceName", "operationId") if k in result}
        else:
            receipt = await self.backend.call(self.batch, "operation.get", {"operationId": operation})
            if receipt.get("state") != "recorded" or not isinstance(receipt.get("result"), dict):
                raise BackendError("outcome_unknown", uncertain=True)
            result = receipt["result"]
        return await asyncio.to_thread(self.store.resolve, self.batch, operation, method, params, result)

    @staticmethod
    def _rejection(error: RequestError, method: str, params: Json) -> Json:
        detail = error.data if isinstance(error.data, dict) else {}
        if not definitive_device_failure(error, params["deviceId"], cancel=method in {"session.cancel", *_TASK_CONTROLS}):
            raise BackendError("outcome_unknown", uncertain=True) from error
        return {"error": {"code": error.code, "message": str(error), "data": detail}}

    def _device_packet(self, method: str, params: Json, operation: str) -> Json:
        """Host-originated search/cancel and internal callers use the same v1 extension."""
        if method == "session.start" and not valid_session_title(params.get("title")):
            raise BackendError("invalid_session_title")
        if method == "session.send" and "title" in params:
            raise BackendError("unexpected_session_title")
        args = {k: v for k, v in params.items() if k not in ("deviceId", "operationId")}
        if method == "session.cancel":
            args = {k: params[k] for k in ("sessionId", "turnId")}
        packet = dict(version=1, sessionId=self.batch.lease.scope.session_id, operationId=operation,
                      operation="list" if method == "device.list" else method, args=args)
        if "deviceId" in params:
            packet["deviceId"] = params["deviceId"]
        if method in ("session.start", "session.send"):
            packet["parentTurnId"] = self.turn
        return packet

    def _dispatch_packet(self, wire: Json, params: Json) -> tuple[Json, Json]:
        """Keep display metadata locally. Never silently drop an input or mutate a retry."""
        row = self._directory.get(params["deviceId"], {})
        capabilities = row.get("capabilities", [])
        if not isinstance(capabilities, list) or "_deviceFeatures" in params:
            raise BackendError("invalid_device_profile")
        if "deviceVersion" in row:
            version = row["deviceVersion"]
            if not isinstance(version, str) or not version.strip() or len(version) > 128:
                raise BackendError("invalid_device_version")
            if "session.start.title" not in capabilities:
                wire = {**wire, "args": {k: v for k, v in wire["args"].items() if k != "title"}}
        if params.get("artifacts") and "session.artifacts" not in capabilities:
            raise BackendError("device_attachments_unsupported")
        features = [key for key in ("input.respond", "device.operation.get") if key in capabilities]
        if features:
            params = {**params, "_deviceFeatures": features}
        return wire, params

    async def _extension_target(self, method: str, params: Json) -> tuple[Json, Json]:
        """Require a bound child and a live grant. Never prompt for broader rights on this path."""
        fields = {*_TARGET, "action", "artifactId"} if method == "artifact.get" else set(_TARGET)
        if set(params) != fields or not all(isinstance(v, str) and v.strip() for v in params.values()):
            raise BackendError("invalid_target")
        if method in _TASK_CONTROLS:
            self._controls.add(turn_identity(params))
        child = await asyncio.to_thread(self.store.find_turn, self.batch.lease, params)
        if not child:
            raise BackendError("unknown_target")
        bound = {**params, "parentOperationId": child["operationId"]}
        if method == "session.resume":
            bound["checkpointId"] = child["progress"].get("checkpointId")
        if method in _TASK_CONTROLS and not _can_control(child, method, bound):
            raise BackendError("task_not_controllable")

        async def deny(*args: str) -> bool:
            return False

        device = params["deviceId"]
        broker = DeviceDelegations(self.batch.lease.scope.session_id, self._device_request, lambda: self.turn)
        broker.bind_grant_turn(self.turn, "", deny)
        try:
            await broker.check_grant("session.get_turn", device)
        except (ValueError, RequestError) as exc:
            raise BackendError("device_not_authorized") from exc
        finally:
            await broker.aclose()
        if method not in self._directory.get(device, {}).get("capabilities", []):
            raise BackendError("device_capability_unavailable")
        return bound, child

    async def _artifact(self, params: Json, child: Json) -> Json:
        """Redeem one verified output, never a path, bearer URL, or caller-provided workspace."""
        if params["action"] not in ("preview", "download") or child["status"] not in ("succeeded", "completed"):
            raise BackendError("artifact_unavailable")
        try:
            refs = artifact_refs(child["progress"].get("result"), child["deviceId"])
        except ValueError as exc:
            raise BackendError("invalid_artifact_manifest") from exc
        item = next((ref for ref in refs if ref["artifactId"] == params["artifactId"]), None)
        if not item:
            raise BackendError("unknown_artifact")
        result = await self.backend.call(self.batch, "artifact.get", params, uuid4().hex)
        reference = result.get("reference")
        try:
            expiry = datetime.fromisoformat(result["expiresAt"].replace("Z", "+00:00"))
        except (AttributeError, KeyError, ValueError, TypeError) as exc:
            raise BackendError("invalid_artifact_receipt") from exc
        now = datetime.now(timezone.utc)
        if (result.get("error") or any(result.get(k) != v for k, v in params.items())
                or expiry.tzinfo is None or not now < expiry <= now + timedelta(minutes=15)
                or not isinstance(reference, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,512}", reference)):
            raise BackendError("invalid_artifact_receipt")
        return {"name": item["name"], "action": params["action"], "reference": reference,
                "expiresAt": result["expiresAt"]}

    async def call(self, method: str, params: Json, *, key: str | None = None, wire: Json | None = None) -> Json:
        batch = self.batch
        if method in ("model.authorize", "operation.get"):
            raise BackendError("internal_operation")
        if method in _INDEX_PARAMS and (wire is not None or params.keys() - _INDEX_PARAMS[method]):
            raise BackendError("invalid_index_request")
        if method == "context.get":
            params = context_params(batch.events[0])
        # The outer ACP sessionId routes the request. The target inside args must
        # never address that parent, even through a grouped wait or a continuation.
        if method in _DEVICE_READS or method in _DEVICE_WRITES or method == "artifact.get":
            parent = batch.lease.scope.session_id
            args = wire["args"] if wire else params
            targets = args.get("targets", []) if method == "session.wait" else [args]
            if any(isinstance(row, dict) and str(row.get("sessionId", "")).strip() == parent for row in targets):
                raise BackendError("wrong_session")
        if method in _TASK_CONTROLS or method == "artifact.get":
            if wire is not None:
                raise BackendError("invalid_target")
            params, child = await self._extension_target(method, params)
            if method == "artifact.get":
                return await self._artifact(params, child)
        if method in ("session.start", "session.send"):
            if (not params.get("deviceId") or "target" in params or "workspaceId" in params
                    or not self.artifacts.issuperset(params.get("artifacts", []))):
                raise BackendError("unknown_resource_reference")
        if method.startswith("memory."):
            if (method in ("memory.read", "memory.search", "memory.write") and self.before_memory
                    and await self.before_memory()):
                raise BackendError("run_cancelled")
            if not self.memory_allowed:
                raise BackendError("memory_disabled")
            params = _memory_request(method, params)
        if method in READS or method in _DEVICE_READS:
            if method in _DEVICE_READS:
                try:
                    result = await self.connection.ext_method(
                        "device/request", wire or self._device_packet(method, params, uuid4().hex))
                except RequestError as exc:
                    if wire is not None:
                        raise
                    raise BackendError(str(exc)) from exc
            else:
                result = await self.backend.call(batch, method, params)
            if method in ("memory.read", "memory.search") and self.before_memory and await self.before_memory():
                raise BackendError("run_cancelled")
            if method.startswith("memory.") and not self.memory_allowed:
                raise BackendError("memory_disabled")
            if method == "memory.search":
                if result.get("mode") or result.get("include_qa"):
                    raise BackendError("original_history_unavailable")
                rows = result.get("results", result.get("items"))
                return {"results": memory_entries(rows) if isinstance(rows, list) else []}
            if method == "memory.read":
                return scalar_fields(result, "path", "exists", "read_id", "revision", "content")
            if method == "device.list" and isinstance(result.get("devices"), list):
                # The shared broker filters its public capability groups. Capture
                # extension evidence from the same authenticated directory page.
                for row in result["devices"]:
                    if isinstance(row, dict) and isinstance(row.get("deviceId"), str):
                        self._directory[row["deviceId"]] = row
            if method in ("session.search", "session.list"):
                return _execution_sessions(result, parent)
            if method == "session.read":
                if (result.get("source") not in (None, "device")
                        or result.get("sessionId", params["sessionId"]) != params["sessionId"]
                        or result.get("deviceId", params.get("deviceId")) != params.get("deviceId")):
                    raise BackendError("wrong_session")
                page = scalar_fields(result, "deviceId", "deviceName", "sessionId", "nextCursor")
                if isinstance(result.get("messages"), list):
                    if result.get("sessionId") != params["sessionId"]:
                        raise BackendError("wrong_session")
                    page["messages"] = [
                        {k: row[k] for k in ("role", "content", "turnId", "inputSource", "inputKind",
                                             "deviceDelegation") if k in row}
                        for row in result["messages"] if isinstance(row, dict)
                        and row.get("sessionId", params["sessionId"]) == params["sessionId"]
                        and row.get("source") in (None, "device")
                    ]
                if isinstance(result.get("artifacts"), list):
                    page["artifacts"] = result["artifacts"]
                self.observe_artifacts(result)
                return page
            if method == "session.get_turn":
                if result.get("source") != "device" or turn_identity(result) != turn_identity(params):
                    raise BackendError("wrong_turn")
                self.observe_artifacts(result)
                return {k: result[k] for k in (*RESULT_FIELDS, "operationId", "artifacts") if k in result}
            return result
        operation_id = wire["operationId"] if wire else None
        operation = operation_id or digest(batch.lease.key, key or batch.run_id, method, params)
        if method == "session.cancel":
            op = params["operationId"]
            child = await asyncio.to_thread(self.store.child, batch.lease, op)
            if not child or turn_identity(child) != turn_identity(params):
                raise BackendError("unknown_target")
            operation = operation_id or digest(batch.lease.key, method, op)
        if method in _DEVICE_WRITES and wire is None:
            wire = self._device_packet(method, params, operation)
        if method in ("session.start", "session.send"):
            wire, params = self._dispatch_packet(wire, params)
        if method == "input.respond":
            child = await asyncio.to_thread(self.store.child, batch.lease, params["parentOperationId"])
            if (not child or turn_identity(child) != turn_identity(params)
                    or child["progress"].get("_inputRespond") is not True):
                raise BackendError("device_answer_unsupported")
        operation, first, result = await asyncio.to_thread(
            self.store.reserve, batch, operation, method, params, self.connection.prepare if wire else None, wire,
        )
        if operation_id and operation != operation_id and method in ("session.start", "session.send"):
            raise BackendError("prior_delivery_unknown", uncertain=True)
        if result is None and not first and method != "input.respond":
            result = await self.reconcile(operation, method, params)
        if result is None:
            try:
                if method == "input.respond" and not first:
                    result = await self.connection.await_existing(operation)
                elif wire is not None:
                    result = await self.connection.ext_method("device/request", wire)
                else:
                    window = current_extraction(batch.lease) if method == "memory.extract" and first else None
                    if window is not None:
                        window.active = (batch.run_id, operation)
                    try:
                        result = await self.backend.call(batch, method, params, operation)
                    finally:
                        if window is not None:
                            window.active = None
            except RequestError as error:
                result = self._rejection(error, method, params)
            except BackendError as exc:
                if exc.uncertain:
                    raise
                result = {"error": exc.code}
            record = self.devices.operations.get(operation) if self.devices else None
            result = await asyncio.to_thread(self.store.resolve, batch, operation, method, params, result,
                                             device_name=record.get("deviceName") if record else None)
        if result.get("error"):
            if method in _TASK_CONTROLS:
                raise BackendError("control_rejected")
            if wire and isinstance(result["error"], dict):
                detail = result["error"]
                raise RequestError(detail.get("code", -32603), detail.get("message", "operation_rejected"),
                                   detail.get("data"))
            raise BackendError("operation_rejected")
        if method in ("session.start", "session.send"):
            result = {k: v for k, v in result.items() if k != "instruction"}
        return {**result, "operationId": operation}

    async def respond_to_input(self, data: Json) -> Json:
        binding = data["deviceInput"]
        child = await asyncio.to_thread(self.store.child, self.batch.lease, binding["operationId"])
        request = current_request(child, binding)
        if not child or not request:
            raise BackendError("question_expired")
        args = reply_args(child, request, data["decision"])
        return await self.call("input.respond", args, key=self.batch.events[0]["eventId"])

    async def approve(self, data: Json) -> Json:
        child = await asyncio.to_thread(self.store.child, self.batch.lease, data["operationId"])
        if not child or child["stopped"] or child["status"] != "waiting_approval":
            raise BackendError("approval_expired")
        approval = child["progress"].get("approval")
        if (not approval or approval["approvalRequestId"] != data["requestId"]
                or datetime.fromisoformat(approval["expiresAt"].replace("Z", "+00:00")).timestamp()
                <= datetime.now().timestamp()):
            raise BackendError("approval_expired")
        try:
            decision = permission_choice(RequestPermissionResponse.model_validate(data.get("reply")), approval)
        except ValueError as exc:
            raise BackendError("invalid_approval") from exc
        packet = permission_decision(self.batch.lease.scope.session_id, child, data["requestId"], decision)
        return await self.call(packet["operation"], dict(packet["args"], deviceId=child["deviceId"]), wire=packet)

    async def cancel_target(self, operation: str) -> Json:
        lease = self.batch.lease
        external = await asyncio.to_thread(self.store.request_stop, lease, operation)
        child = await asyncio.to_thread(self.store.child, lease, operation)
        if not child:
            return {"state": "cancellation_pending", "operationId": operation}
        if child["status"] in _TERMINAL:
            await asyncio.to_thread(self.store.retire_stop, lease, operation)
            return {"accepted": False, "state": "not_active", "operationId": operation}
        if child["status"] == "cancellation_pending" or child["stopped"]:
            await asyncio.to_thread(self.store.retire_stop, lease, operation)
            return {"accepted": True, "state": "cancellation_pending", "operationId": operation}
        if external:
            # A control can arrive long after the original grant. Never reuse
            # another turn's cached grant, or ask for wider access in background.
            async def no_prompt(*args: str) -> bool:
                return False

            broker = DeviceDelegations(lease.scope.session_id, self._device_request, lambda: self.turn)
            broker.bind_grant_turn(self.turn, "", no_prompt)
            try:
                await broker.check_grant("session.cancel", child["deviceId"])
            except (BackendError, RequestError, ValueError) as exc:
                if (isinstance(exc, BackendError) and (exc.uncertain or exc.code == "backend_unavailable")
                        or isinstance(exc, RequestError) and exc.code in (-32008, -32004)
                        or str(exc) in ("DEVICE_PRESENCE_UNKNOWN", "DEVICE_AUTHORIZATION_UNAVAILABLE")):
                    await asyncio.to_thread(self.store.schedule_check, lease, operation)
                    return {"state": "cancellation_pending", "operationId": operation}
                await asyncio.to_thread(self.store.retire_stop, lease, operation)
                raise BackendError("cancel_not_authorized") from exc
            finally:
                await broker.aclose()
        return await self.call("session.cancel", {k: child[k] for k in ("deviceId", "sessionId", "turnId", "operationId")})
