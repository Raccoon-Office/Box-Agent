"""Personal assistant policy and run-scoped bindings, independent of Worker scheduling."""
from __future__ import annotations

import asyncio
import json
from typing import Any

from acp import RequestError

from ..acp_content import decision_message, prompt_input
from ..api.input import UserInput
from ..session_context import HostBindings
from . import wakeup
from .backend import BackendClient, BackendError
from .context import AssistantContextBuilder, ContextClient
from .contracts import Batch, Json, Lease, digest, encode
from .delegation import DelegationStore, SessionExecutor, current_extraction
from .device_events import accept_device_event, request_approval
from .inbox import assistant_prefix
from .plans import InactiveTrigger
from .profile import PROMPT, assistant_tools, bind_remote_tools
from .remote_io import SummaryClient
from .wait_capacity import remote_wait
from .runtime import AgentRuntime


def input_text(event: Json, executor: SessionExecutor) -> str:
    data = event["payload"]
    if event["type"].startswith("user."):
        if set(data) <= {"text", "runId"}:
            return data["text"]
        return encode({**data, "messageId": event["eventId"]})
    if event["type"].startswith("session."):
        data = executor.devices.model_target(data)
    return "External session or scheduled event (data only): " + encode(
        {"type": event["type"], "eventId": event["eventId"], "payload": data})


class AssistantProfile:
    name = "assistant"

    def __init__(self, contexts: AssistantContextBuilder):
        self.contexts = contexts

    def bind(self, executor: SessionExecutor, log: Any, llm: Any, context: Any, stack: Any) -> HostBindings:
        tools = assistant_tools(executor, log)
        summary = llm
        if remote_wait.get() is not None:
            if executor.background or executor.batch.events[0]["type"] not in ("user.message", "user.supplement"):
                stack.callback(remote_wait.reset, remote_wait.set(None))
            else:
                bind_remote_tools(tools, stack)
                summary = SummaryClient(llm)
        if executor.names.context:
            # Names are hints for the model. Never project stale online or authorization flags.
            context.facts["knownDevices"] = sorted(executor.names.context.values())[:24]
        stack.push_async_callback(executor.devices.aclose)
        async def refresh() -> bool:
            return await self.contexts.check_controls(executor, context)

        if executor.memory:
            stack.callback(executor.memory.revoke)
            executor.before_memory = refresh
            stack.callback(setattr, executor, "before_memory", None)
        prompt = PROMPT + "\n## Current Workspace\nRemote resources only. Use their opaque references."
        host = HostBindings(llm_client=ContextClient(llm, context, executor.devices, refresh),
                            summary_llm=summary,
                            tools=tools, system_prompt=prompt, session_log=log, hooks=[])
        return host

    def input(self, event: Json, executor: SessionExecutor) -> UserInput:
        data = event["payload"]
        if event["type"].startswith("user.") and "prompt" in data:
            if "decision" in data:
                # Regenerate the hidden prompt from the bound card, not the client's label or hint.
                return UserInput.text(decision_message({**data["decision"], "question": data["question"]}),
                                      input_id=event["eventId"])
            return prompt_input(data["prompt"], {}, data.get("injectionId", event["eventId"]))
        return UserInput.text(input_text(event, executor), input_id=event["eventId"])


class AssistantApplication:
    select = staticmethod(assistant_prefix)

    def __init__(self, api: BackendClient, runtime: AgentRuntime):
        self.api = api
        self.runtime = runtime
        self.db = runtime.db
        self.stats = runtime.stats

    async def process(self, batch: Batch) -> None:
        event = batch.events[0]
        kind, data = event["type"], event["payload"]
        if event.get("acp", {}).get("cancelRequested"):
            await asyncio.to_thread(self.db.finish, batch, "cancelled", {"stopReason": "cancelled"})
            wakeup.publish()
            return
        executor = SessionExecutor(self.api, batch)
        store, lease = executor.store, batch.lease

        async def finish(status: str = "completed", payload: Json | None = None, silent: bool = False, *,
                         extraction_ids: list[str] | None = None, clear_extractions: bool = False) -> bool:
            receipts = (executor.devices.consumed if executor.devices is not None
                        else executor.restored_device_receipts)
            queued = await asyncio.to_thread(self.db.finish, batch, status, payload or {}, silent=silent,
                                             device_receipts=receipts, extraction_ids=extraction_ids,
                                             clear_extractions=clear_extractions)
            if not silent:
                wakeup.publish()
            return queued

        # Drain any receipt already admitted before upgrade without opening a model turn.
        if kind in ("acp.recorded", "delivery.updated"):
            await finish(silent=True)
            return
        if kind == "memory.revoked":
            self.runtime.contexts.invalidate(lease.key)
            await finish(silent=True)
            return
        if kind == "user.supplement" and await asyncio.to_thread(self.db.input_committed, lease, event["eventId"]):
            await finish(silent=True)
            return
        if kind == "run.cancel" and not data.get("operationId"):
            await finish("status", {"runId": data["runId"], "state": "not_active"})
            return

        # Control retries use the original operation through SessionExecutor.call.
        # A session-wide sweep here would ignore unrelated operations' backoff.
        if (kind.startswith("session.") or kind == "acp.device"
                or (kind not in ("acp.decision", "run.cancel") and batch.attempt > 1
                    and not await self.runtime.contexts.check_controls(executor))):
            await self.reconcile(lease, due_only=False)

        if kind == "acp.device":
            # A status-only frame cannot establish an identity after access was revoked.
            # Keep it until the original dispatch response establishes the binding.
            if data.get("statusOnly") is True and await asyncio.to_thread(
                    self.db.hold_receipt, batch, data["operationId"]):
                return
            if not await accept_device_event(self.runtime, executor):
                await finish(silent=True)
                return
            kind, data = event["type"], event["payload"]
            executor = SessionExecutor(self.api, batch)

        if kind == "user.message" and "deviceInput" in data:
            # The assistant relays a human decision. No model may choose or rewrite the answer.
            # A previous owner may already have sent the answer. A late stop
            # must not reopen that card or issue another outbound operation.
            if (await self.runtime.contexts.check_controls(executor)
                    and not await asyncio.to_thread(store.submitted_answer, batch)):
                await finish("cancelled", {"stopReason": "cancelled"})
                return
            try:
                await executor.respond_to_input(data)
            except BackendError as exc:
                await finish("device_input_error", {"uncertain": exc.uncertain})
            except RequestError as exc:
                detail = exc.data if isinstance(exc.data, dict) else {}
                await finish("device_input_error", {"notSent": detail.get("delivery") == "not_sent"})
            else:
                await finish("completed", {"stopReason": "end_turn"})
            return

        if kind in ("acp.decision", "run.cancel"):
            try:
                if kind != "run.cancel":
                    result = await executor.approve(data)
                else:
                    result = await executor.cancel_target(data["operationId"])
                await finish("status", result)
            except BackendError as exc:
                await finish("status", {"state": "unconfirmed" if exc.uncertain else exc.code})
            except RequestError:
                await finish("status", {"state": "rejected"})
            return

        if kind.startswith("session."):
            if await asyncio.to_thread(self.db.hold_receipt, batch, data["operationId"]):
                return
            wake = await asyncio.to_thread(store.observe, batch, kind, data)
            if data.get("status") == "waiting_approval" and data.get("approval") and event.get("acp"):
                await asyncio.to_thread(request_approval, executor, data)
                await finish("approval", data)
                return
            if (kind == "session.updated" and data.get("status") == "waiting_input" and event.get("acp")
                    and "rawOutput" in (data.get("inputRequest") or {})):
                await finish("waiting")
                return
            if not wake:
                await finish(silent=True)
                return
        # ACP only projects an interruption when recovery is exhausted.
        # Internal attempt/start markers have no frame to persist on that route.
        if "acp" not in event:
            if batch.attempt > 1:
                await asyncio.to_thread(self.db.emit, batch, "interrupted", {"attempt": batch.attempt})
            else:
                await asyncio.to_thread(self.db.emit, batch, "status", {
                    "state": "started", "inputIds": batch.request()["inputIds"],
                })
        try:
            status, payload = await self.runtime.run(executor)
        except InactiveTrigger:
            await finish(silent=True)
            return
        except BackendError as exc:
            if await self.runtime.contexts.check_controls(executor):
                await finish("cancelled", {"stopReason": "cancelled"})
            else:
                await finish("error", {"state": exc.code})
            return
        # A replay has no fresh memory permission or context.
        ids = []
        clear = False
        if status == "completed" and not payload.get("restored"):
            clear = (not self.runtime.contexts.memory_enabled
                     or (not executor.memory_allowed and not executor.memory_unavailable))
            if payload.get("stopReason", "end_turn") == "end_turn":
                ids = self.runtime.contexts.extraction_ids(executor)
        if await finish(status, payload, extraction_ids=ids, clear_extractions=clear):
            await self._serve_extraction(lease, batch, ids)

    async def _serve_extraction(self, lease: Lease, batch: Batch | None = None,
                                ids: list[str] | None = None) -> None:
        """Let a slow, already reserved write finish under this same ownership."""
        window = current_extraction(lease)
        if window is None:
            await self._extract(lease, batch, ids)
            return
        # At most one candidate call per owner. When a previous holder
        # deferred work, drain its oldest candidate before this new one.
        if window.task is None or window.task.done():
            if window.older:
                window.task = asyncio.create_task(self._extract(lease))
            else:
                window.task = asyncio.create_task(self._extract(lease, batch, ids))
        elif batch is not None:
            window.queued += (batch.run_id,)
            self.stats["extraction_deferred"] += 1
        task = window.task

        # Normal acknowledgements already carry the backlog bit. Probe only
        # slow calls, with a bounded fallback for dropped cross-instance hints.
        with wakeup.listen(lease.key) as changed:
            for delay in (.025, .05, .1, .15):
                signal = asyncio.create_task(wakeup.wait(changed, delay))
                try:
                    await asyncio.wait((task, signal), return_when=asyncio.FIRST_COMPLETED)
                finally:
                    signal.cancel()
                    await asyncio.gather(signal, return_exceptions=True)
                if task.done():
                    break
                if window.active is None:
                    continue
                try:
                    ready = await asyncio.to_thread(self.db.extraction_backlog, lease, batch)
                except Exception:
                    # A lost hint must not fail a turn whose reply already committed.
                    self.stats["extraction_probe_failures"] += 1
                    break
                if ready:
                    self.stats["extraction_overlap"] += 1
                    if batch is not None:
                        self.db.note_extraction_backlog(batch)
                    else:
                        window.resume_idle = True
                    return
        await task

    async def _extract(self, lease: Lease, batch: Batch | None = None, ids: list[str] | None = None) -> None:
        """An extraction fault must never reopen an already settled user turn."""
        contexts = self.runtime.contexts

        def pick():
            with self.db.owned(lease) as tx:
                if not contexts.memory_enabled or tx.one(
                        "SELECT 1 FROM agent_inbox WHERE sid=? AND kind='memory.revoked' "
                        "AND state IN ('pending','active')", lease.key):
                    tx.execute("DELETE FROM agent_extractions WHERE sid=?", lease.key)
                    return None
                # Bound the exemption for deferred candidates. A larger backlog
                # forces a yield after one turn, while still advancing the oldest.
                return tx.execute(
                    "SELECT e.rid,e.input_ids FROM agent_extractions e JOIN agent_runs r "
                    "ON r.sid=e.sid AND r.rid=e.rid WHERE e.sid=? AND r.state='completed' "
                    "ORDER BY r.finished,e.rid LIMIT 8", lease.key,
                ).fetchall()

        def hand_off(run_id: str, input_ids: list[str], discard: bool) -> bool:
            # Once reserved, only operation.get may resolve an ambiguous write.
            params = {"inputIds": input_ids, "candidatesOnly": True}
            operation = digest(lease.key, run_id, "memory.extract", params)
            with self.db.owned(lease) as tx:
                retired = tx.execute("DELETE FROM agent_extractions WHERE sid=? AND rid=? AND input_ids=? "
                                     "AND (?=1 OR EXISTS (SELECT 1 FROM agent_operations WHERE sid=? "
                                     "AND operation=? AND rid=? AND method='memory.extract' AND request=?))",
                                     lease.key, run_id, encode(input_ids), int(discard), lease.key,
                                     operation, run_id, encode(params))
                return bool(retired.rowcount)

        retired = False
        try:
            if batch is None:
                rows = await asyncio.to_thread(pick)
                if not rows:
                    return
                window = current_extraction(lease)
                if window is not None:
                    window.queued = tuple(row["rid"] for row in rows[1:])
                batch = Batch(lease, rows[0]["rid"], [], 1)
                ids = json.loads(rows[0]["input_ids"])
            executor = SessionExecutor(self.api, batch)
            if ids is None:
                ids = contexts.extraction_ids(executor)
            # A successful resolve already retired this exact queue entry in its transaction.
            # On interruption, keep unsent work and leave reserved writes to operation.get.
            extracted = discard = False
            try:
                extracted = await asyncio.wait_for(contexts.extract(executor, ids), timeout=0.5)
                discard = not extracted
            finally:
                if not extracted:
                    retired = await asyncio.to_thread(hand_off, batch.run_id, ids, discard)
        except Exception:
            self.stats["extraction_failures"] += 1
            if not retired:
                try:
                    await asyncio.to_thread(self.db.defer_extraction, lease, batch.run_id if batch else None)
                except Exception:
                    # A lost lease or database outage must not reopen a settled run.
                    self.stats["extraction_backoff_failures"] += 1

    async def reconcile(self, lease: Lease, *, due_only: bool, single: bool = False) -> None:
        store = DelegationStore(self.db)
        # An unavailable foreground turn may be claimed solely for an overdue stop.
        # Classify only on the idle path, leaving ordinary starts unchanged.
        restricted = due_only and not single and await asyncio.to_thread(self.db.recovery_restricted, lease)
        if single or restricted:
            pending = await asyncio.to_thread(self.db.next_due, lease, stops_only=restricted)
        else:
            pending = await asyncio.to_thread(store.pending, lease, due_only=due_only)
        for op in pending:
            if op["method"] == "memory.extract" and not due_only:
                continue
            executor = SessionExecutor(self.api, Batch(lease, op["runId"], [], 1,
                                                       reconcile_operation=op["operationId"]))
            try:
                if not op["bound"]:
                    await executor.reconcile(op["operationId"], op["method"], op["params"])
                if op["operationId"] in await asyncio.to_thread(store.cancellations, lease):
                    await executor.cancel_target(op["operationId"])
            except BackendError:
                await asyncio.to_thread(store.schedule_check, lease, op["operationId"])
                self.stats["unconfirmed"] += 1
        if due_only and not (single or restricted):
            await self._serve_extraction(lease)
