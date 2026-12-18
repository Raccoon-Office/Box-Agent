"""Durable parent/child bindings. Only 2c can select an execution host."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import TYPE_CHECKING
from uuid import uuid4

from acp import RequestError
from acp.schema import RequestPermissionResponse

from ..acp_content import ask_device_grant, permission_choice
from ..device_delegation import (
    READY, TERMINAL, TOOL_NAMES, DeviceDelegations, DeviceNames, definitive_device_failure,
    permission_decision, turn_identity, valid_session_title, valid_start_receipt,
)
from .backend import BackendClient, BackendError, READS
from .contracts import Batch, Json, Lease, checked, digest, encode
from .device_input import current_request, release_undelivered_answer, reply_args

if TYPE_CHECKING:
    from .database import Database, Tx

_DEVICE_WRITES = {"session.start", "session.send", "session.cancel", "permission.apply_decision", "input.respond"}
_DEVICE_READS = (set(TOOL_NAMES) - _DEVICE_WRITES - {"artifact.upload", "list"}) | {"device.list", "session.search"}
_TERMINAL = TERMINAL | {"completed"}
_NOTICE = READY | {"completed", "waiting"}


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
    if replied or kind == "approval":
        for event in batch.events:
            if event["type"].startswith("session."):
                data = event["payload"]
                tx.execute("UPDATE agent_delegations SET consumed=version WHERE sid=? AND operation=? "
                           "AND version=?", sid, data["operationId"], data["seq"])


class DelegationStore:
    def __init__(self, db: Database):
        self.db = db

    def reserve(self, batch: Batch, operation: str, method: str, params: Json,
                prepare=None, packet: Json | None = None) -> tuple[str, bool, Json | None]:
        with self.db.owned(batch.lease) as tx:
            sid = batch.lease.key
            request = encode(params)
            if method in ("permission.apply_decision", "input.respond"):
                for row in tx.execute("SELECT request FROM agent_operations WHERE sid=? "
                                      "AND method='session.cancel' AND result IS NULL", sid):
                    if turn_identity(json.loads(row["request"])) == turn_identity(params):
                        raise BackendError("cancellation_pending")
            if method in ("session.start", "session.send"):
                # A reconciliation page is not the complete set of outstanding writes.
                # A regenerated display title must never turn an uncertain delivery into a second task.
                match = "request=?"
                if method == "session.start":
                    match = ("(request::jsonb - 'title') = (?::jsonb - 'title')" if self.db.pg else
                             "json_remove(request,'$.title')=json_remove(?,'$.title')")
                pending = tx.one("SELECT operation FROM agent_operations WHERE sid=? AND result IS NULL "
                                 f"AND method=? AND {match}", sid, method, request)
                if pending:
                    return pending["operation"], False, None
            if method == "session.cancel":
                previous = tx.one("SELECT operation,result FROM agent_operations WHERE sid=? AND method=? AND request=?",
                                  sid, method, request)
                if previous:
                    return previous["operation"], False, json.loads(previous["result"]) if previous["result"] else None
                # Transfer the intent to the durable cancellation in this transaction.
                tx.execute("UPDATE agent_operations SET cancel_requested=0 WHERE sid=? AND operation=?",
                           sid, params["operationId"])
            inserted = tx.execute(
                "INSERT INTO agent_operations(sid,operation,rid,method,request,check_at) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT DO NOTHING", sid, operation, batch.run_id, method, request, tx.now() + 2,
            )
            if inserted.rowcount:
                if prepare is not None:
                    prepare(tx, packet)
                return operation, True, None
            row = tx.one("SELECT method,request,result FROM agent_operations WHERE sid=? AND operation=?",
                         sid, operation)
            if row["method"] != method or row["request"] != request:
                raise BackendError("operation_conflict")
            return operation, False, json.loads(row["result"]) if row["result"] else None

    def resolve(self, batch: Batch, operation: str, method: str, params: Json, result: Json,
                *, device_name: str | None = None) -> None:
        sid = batch.lease.key
        with self.db.owned(batch.lease) as tx:
            if result.get("delivery") == "unknown" or (
                isinstance(result.get("error"), dict) and result["error"].get("delivery") == "unknown"
            ):
                raise BackendError("outcome_unknown", uncertain=True)
            if method in ("session.start", "session.send") and not result.get("error"):
                if (result.get("operationId", operation) != operation
                        or not valid_start_receipt(result, params["deviceId"], params.get("sessionId"))):
                    raise BackendError("unconfirmed_delegation", uncertain=True)
                result = {k: v for k, v in result.items() if k != "instruction"}
                child = checked("delegation", dict(
                    schemaVersion=1, scope=batch.lease.scope.wire(), operationId=operation,
                    sessionId=result["sessionId"], turnId=result["turnId"], deviceId=result["deviceId"],
                    status="accepted", progress={**result, "deviceName": device_name or result.get("deviceName")},
                ))
                tx.execute(
                    "INSERT INTO agent_delegations(sid,operation,rid,body,updated) "
                    "SELECT sid,operation,rid,?,? FROM agent_operations WHERE sid=? AND operation=? "
                    "ON CONFLICT DO NOTHING", encode(child), tx.now(), sid, operation,
                )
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
                accepted = result.get("accepted") is True or result.get("status") in ("accepted", "cancelled")
                if not accepted or any(
                    k in result and result[k] != params[k] for k in ("deviceId", "sessionId", "turnId")
                ):
                    raise BackendError("unconfirmed_cancel", uncertain=True)
                tx.execute("UPDATE agent_delegations SET stopped=1 WHERE sid=? AND operation=?",
                           sid, params["operationId"])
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

    def schedule_check(self, lease: Lease, operation: str) -> None:
        with self.db.owned(lease) as tx:
            row = tx.one("SELECT checks FROM agent_operations WHERE sid=? AND operation=?", lease.key, operation)
            attempts = row["checks"]
            delay = (2, 10, 60, 300)
            due = tx.now() + delay[attempts] if attempts < len(delay) else None
            tx.execute("UPDATE agent_operations SET check_at=?,checks=checks+1 WHERE sid=? AND operation=?",
                       due, lease.key, operation)

    def pending(self, lease: Lease, *, due_only: bool = False) -> list[Json]:
        with self.db.owned(lease) as tx:
            due = "AND check_at<=?" if due_only else ""
            args = [lease.key, tx.now()] if due_only else [lease.key]
            rows = tx.execute("SELECT operation,rid,method,request,result FROM agent_operations "
                              f"WHERE sid=? AND (result IS NULL OR cancel_requested=1) {due} "
                              "ORDER BY checks,check_at LIMIT 32", *args)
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

    def sessions(self, lease: Lease, limit: int = 24) -> list[Json]:
        """Limit distinct sessions, never individual operations. Late progress cannot reorder turns."""
        device, session, _ = self._identity_columns()
        with self.db.owned(lease) as tx:
            rows = tx.execute(
                "WITH turns AS (SELECT sid,operation,body,stopped,updated, "
                "ROW_NUMBER() OVER (PARTITION BY " + device + "," + session + " ORDER BY updated DESC,operation DESC) AS n, "
                "FIRST_VALUE(operation) OVER (PARTITION BY " + device + "," + session + " ORDER BY updated,operation) AS origin, "
                "MAX(CASE WHEN consumed<version AND stopped=0 THEN 1 ELSE 0 END) OVER "
                "(PARTITION BY " + device + "," + session + ") AS pending FROM agent_delegations WHERE sid=?) "
                "SELECT t.body,t.stopped,t.pending,first_op.request AS original,last_op.request AS latest "
                "FROM turns t JOIN agent_operations first_op ON first_op.sid=t.sid AND first_op.operation=t.origin "
                "JOIN agent_operations last_op ON last_op.sid=t.sid AND last_op.operation=t.operation "
                "WHERE t.n=1 ORDER BY t.pending DESC,t.updated DESC LIMIT ?",
                lease.key, limit,
            )
            sessions = []
            for row in rows:
                original, latest = json.loads(row["original"]), json.loads(row["latest"])
                # Old requests and the first send to an imported session may have no title.
                subject = original.get("title") or " ".join(original["instruction"].split())[:32]
                sessions.append(dict(json.loads(row["body"]), stopped=bool(row["stopped"]),
                                     unreported=bool(row["pending"]), subject=subject,
                                     latestInstruction=latest["instruction"]))
            return sessions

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

    def request_stop(self, lease: Lease, operation: str) -> bool:
        with self.db.owned(lease) as tx:
            row = tx.execute("UPDATE agent_operations SET cancel_requested=CASE WHEN result IS NULL THEN 1 "
                             "ELSE cancel_requested END WHERE sid=? AND operation=? "
                             "AND method IN ('session.start','session.send') AND (result IS NULL OR EXISTS "
                             "(SELECT 1 FROM agent_delegations WHERE sid=? AND operation=?))",
                             lease.key, operation, lease.key, operation)
            return row.rowcount > 0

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
                child["status"] = kind.split(".")[-1] if kind != "session.updated" else data.get("status", "running")
                child["progress"] = {**data, "deviceName": child["progress"].get("deviceName")}
                child["progress"].pop("instruction", None)
                # Progress supersedes an obsolete question and needs no assistant report.
                cursor = row["consumed"] if child["status"] in _NOTICE else seq
                tx.execute("UPDATE agent_delegations SET body=?,version=?,consumed=? WHERE sid=? AND operation=?",
                           encode(child), seq, cursor, sid, op)
            notice = child["status"] in _NOTICE
            if read and notice:
                # A successful query is not durable proof of consumption. Advance
                # the receipt cursor only with the terminal parent transaction.
                tx.execute("UPDATE agent_delegations SET reader=?,read_seq=? WHERE sid=? AND operation=?",
                           batch.run_id, seq, sid, op)
            # A prior attempt may have read the same snapshot and crashed before
            # committing the model reply. Its pending read cannot suppress recovery.
            already_read = batch.attempt == 1 and row["reader"] == batch.run_id and row["read_seq"] == seq
            return notice and not read and not already_read and not row["stopped"] and seq > row["consumed"]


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
        self.names = DeviceNames()
        self.devices: DeviceDelegations | None = None
        self.memory = None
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
        devices = DeviceDelegations(scope.session_id, self._device_request, lambda: self.turn, log,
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
            binding = await asyncio.to_thread(self.store.find_turn, self.batch.lease, params)
            if not binding:
                raise BackendError("unknown_target")
            params["operationId"] = binding["operationId"]
        try:
            return await self.call(method, params, wire=payload)
        except BackendError as exc:
            if method not in _DEVICE_WRITES:
                raise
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
                result = await self.connection.recover(operation)
            except RequestError as error:
                result = self._rejection(error, method, params)
        else:
            receipt = await self.backend.call(self.batch, "operation.get", {"operationId": operation})
            if receipt.get("state") != "recorded" or not isinstance(receipt.get("result"), dict):
                raise BackendError("outcome_unknown", uncertain=True)
            result = receipt["result"]
        await asyncio.to_thread(self.store.resolve, self.batch, operation, method, params, result)
        return result

    @staticmethod
    def _rejection(error: RequestError, method: str, params: Json) -> Json:
        detail = error.data if isinstance(error.data, dict) else {}
        if not definitive_device_failure(error, params["deviceId"], cancel=method == "session.cancel"):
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

    async def call(self, method: str, params: Json, *, key: str | None = None, wire: Json | None = None) -> Json:
        batch = self.batch
        if method == "model.authorize":
            raise BackendError("internal_operation")
        if method in ("session.start", "session.send"):
            if (not params.get("deviceId") or "target" in params or "workspaceId" in params
                    or not self.artifacts.issuperset(params.get("artifacts", []))):
                raise BackendError("unknown_resource_reference")
        if method.startswith("memory.") and not self.memory_allowed:
            raise BackendError("memory_disabled")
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
            if method.startswith("memory.") and not self.memory_allowed:
                raise BackendError("memory_disabled")
            if method == "session.read":
                if (result.get("sessionId", params["sessionId"]) != params["sessionId"]
                        or result.get("deviceId", params.get("deviceId")) != params.get("deviceId")):
                    raise BackendError("wrong_session")
                self.observe_artifacts(result)
            if method == "session.get_turn":
                if turn_identity(result) != turn_identity(params):
                    raise BackendError("wrong_turn")
                self.observe_artifacts(result)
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
                    result = await self.backend.call(batch, method, params, operation)
            except RequestError as error:
                result = self._rejection(error, method, params)
            except BackendError as exc:
                if exc.uncertain:
                    raise
                result = {"error": exc.code}
            record = self.devices.operations.get(operation) if self.devices else None
            await asyncio.to_thread(self.store.resolve, batch, operation, method, params, result,
                                    device_name=record.get("deviceName") if record else None)
        if result.get("error"):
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
        if not await asyncio.to_thread(self.store.request_stop, lease, operation):
            raise BackendError("unknown_target")
        child = await asyncio.to_thread(self.store.child, lease, operation)
        if not child:
            return {"state": "cancellation_pending", "operationId": operation}
        return await self.call("session.cancel", {k: child[k] for k in ("deviceId", "sessionId", "turnId", "operationId")})
