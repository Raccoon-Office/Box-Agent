"""Personal assistant policy and run-scoped bindings, independent of Worker scheduling."""
from __future__ import annotations

import asyncio
from typing import Any

from acp import RequestError

from ..acp_content import decision_message, prompt_input
from ..api.input import UserInput
from ..session_context import HostBindings
from .backend import BackendClient, BackendError
from .context import AssistantContextBuilder, ContextClient
from .contracts import Batch, Json, Lease, encode
from .delegation import DelegationStore, SessionExecutor
from .device_events import accept_device_event, request_approval
from .inbox import assistant_prefix
from .profile import PROMPT, assistant_tools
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
        if executor.names.context:
            # Names are hints for the model. Never project stale online or authorization flags.
            context.facts["knownDevices"] = sorted(executor.names.context.values())[:24]
        stack.push_async_callback(executor.devices.aclose)
        if executor.memory:
            stack.callback(executor.memory.revoke)
        prompt = PROMPT + "\n## Current Workspace\nRemote resources only. Use their opaque references."
        host = HostBindings(llm_client=ContextClient(llm, context, executor.devices), summary_llm=llm,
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
            return
        executor = SessionExecutor(self.api, batch)
        store, lease = executor.store, batch.lease

        async def finish(status: str = "completed", payload: Json | None = None, silent: bool = False) -> None:
            receipts = executor.devices.consumed if executor.devices is not None else {}
            await asyncio.to_thread(self.db.finish, batch, status, payload or {}, silent=silent,
                                    device_receipts=receipts)

        if kind == "delivery.updated":
            await asyncio.to_thread(self.db.delivery, lease, data)
            await finish(silent=True)
            return
        if kind == "acp.recorded":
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

        if kind.startswith("session.") or kind == "acp.device" or batch.attempt > 1:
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
        if batch.attempt > 1:
            await asyncio.to_thread(self.db.emit, batch, "interrupted", {"attempt": batch.attempt})
        else:
            await asyncio.to_thread(self.db.emit, batch, "status", {
                "state": "started", "inputIds": batch.request()["inputIds"],
            })
        try:
            status, payload = await self.runtime.run(executor)
        except BackendError as exc:
            await finish("error", {"state": exc.code})
            return
        if status == "completed":
            await self.runtime.contexts.extract(executor)
        await finish(status, payload)

    async def reconcile(self, lease: Lease, *, due_only: bool) -> None:
        store = DelegationStore(self.db)
        pending = await asyncio.to_thread(store.pending, lease, due_only=due_only)
        for op in pending:
            executor = SessionExecutor(self.api, Batch(lease, op["runId"], [], 1))
            try:
                if not op["bound"]:
                    await executor.reconcile(op["operationId"], op["method"], op["params"])
                if op["operationId"] in await asyncio.to_thread(store.cancellations, lease):
                    await executor.cancel_target(op["operationId"])
            except BackendError:
                await asyncio.to_thread(store.schedule_check, lease, op["operationId"])
                self.stats["unconfirmed"] += 1
