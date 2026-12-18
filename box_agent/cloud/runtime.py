"""Python adapter. The cloud scheduler never touches kernel internals."""
from __future__ import annotations

import asyncio
import tempfile
import time
from collections import Counter, OrderedDict
from contextlib import AsyncExitStack, asynccontextmanager
from typing import Any, AsyncIterator, Protocol

from acp import RequestError

from ..agent_run import InactiveRunError
from ..agent_service import AgentService
from ..agent_session import AgentSession
from ..api.input import UserInput
from ..api.run import ControlCommand, RunRequest, RunStatus
from ..config import AgentConfig, Config, LLMConfig, ToolsConfig
from ..events import ContentEvent, InjectedMessageEvent, StepStart, TokenUsageEvent, ToolCallResult, ToolCallStart
from ..session_context import HostBindings, SessionOptions
from ..session_log import SessionLog
from .backend import BackendError
from .context import RunContext
from .contracts import Batch, Json, checked
from .database import Database, SessionStore
from .delegation import SessionExecutor
from .interactions import waiting_cards
from .models import run_model
from .tool_updates import tool_update

class RuntimeProfile(Protocol):
    name: str
    contexts: Any

    def bind(self, executor: SessionExecutor, log: SessionLog, llm: Any, context: RunContext,
             stack: AsyncExitStack) -> HostBindings: ...
    def input(self, event: Json, executor: SessionExecutor) -> UserInput: ...


def cloud_config(llm: LLMConfig) -> Config:
    return Config(
        llm=llm,
        agent=AgentConfig(enable_memory=False, memory_promotion_proposal_enabled=False,
                          workspace_dir=".", tool_interface_version=1),
        tools=ToolsConfig(enable_mcp=False, enable_bash=False, enable_file_tools=False,
                          enable_sub_agent=False, enable_todo=False, enable_plan=False),
    )


class LogCache:
    """Retain bounded idle logs only. Tool bindings and credentials never cross runs."""

    def __init__(self, db: Database, size: int, ttl: float):
        self.db = db
        self.size = size
        self.ttl = ttl
        self.items: OrderedDict[str, tuple[float, SessionStore, SessionLog]] = OrderedDict()

    def evict(self, *, all_logs: bool = False) -> None:
        while self.items:
            when, _, log = next(iter(self.items.values()))
            if not all_logs and len(self.items) <= self.size and when + self.ttl > time.monotonic():
                break
            self.items.popitem(last=False)
            log.close()

    async def borrow(self, batch: Batch) -> tuple[SessionStore, SessionLog]:
        self.evict()
        entry = self.items.pop(batch.lease.key, None)
        if entry:
            _, store, log = entry
            # Epoch advances for every claim. A gap means another owner may have written.
            if (batch.lease == store.lease or batch.lease.epoch == store.lease.epoch + 1) and not log.failed:
                store.lease = batch.lease
                return store, log
            log.close()
        store = SessionStore(self.db, batch.lease)
        return store, await asyncio.to_thread(store.open)

    def release(self, store: SessionStore, log: SessionLog) -> None:
        self.items[store.lease.key] = (time.monotonic(), store, log)
        self.evict()


def completed_turn(log: SessionLog, batch: Batch) -> tuple[str, Json] | None:
    if batch.attempt == 1:
        return None
    inputs = {event["eventId"] for event in batch.events}
    rows = [e for e in log.events_of_type("user/message")
            if (e["data"].get("input_facts") or {}).get("id") in inputs]
    if not rows:
        return None
    # A worker can close an in-flight loop after a transient DB error or drain.
    # Its local "aborted" marker is not a user cancellation. Explicit cancels
    # remain pending until Database.finish commits the cancelled run.
    end = next((e for e in log.events_of_type("turn/end") if e["seq"] > rows[-1]["seq"]
                and e["data"].get("reason", {}).get("kind") in ("completed", "waiting_for_user")), None)
    if not end:
        return None
    if end["data"]["reason"]["kind"] == "waiting_for_user":
        return "waiting", {"text": "", "cards": waiting_cards(log, batch, end["data"]["turn"]), "restored": True}
    messages = log.replay(through_seq=end["seq"]).messages
    final = next((m.content for m in reversed(messages) if m.role == "assistant"), "")
    return "completed", {"text": final, "restored": True}


class AgentRuntime:
    def __init__(self, db: Database, llm: Any, config: Config, profile: RuntimeProfile,
                 *, cache_size: int = 32, idle_seconds: float = 120, control_interval: float = 0.15):
        self.db = db
        self.llm = llm
        self.config = config
        self.profile = profile
        self.contexts = profile.contexts
        self.cache = LogCache(db, cache_size, idle_seconds)
        self.control_interval = control_interval
        self.stats: Counter[str] = Counter()

    @asynccontextmanager
    async def open_session(self, executor: SessionExecutor, context: RunContext) -> AsyncIterator[AgentSession]:
        batch = executor.batch
        store, log = await self.cache.borrow(batch)
        clean = False
        try:
            async with AsyncExitStack() as stack:
                llm = await stack.enter_async_context(run_model(self.llm, self.config.llm, executor))
                scratch = stack.enter_context(tempfile.TemporaryDirectory(prefix="box-assistant-"))
                host = self.profile.bind(executor, log, llm, context, stack)
                # The prepared utility profile disables all implicit desktop and MCP tools.
                reserve = len(context.render().encode())
                options = SessionOptions(
                    profile=self.profile.name, workspace_dir=scratch, utility=True,
                    token_limit=max(1024, self.config.llm.context_token_limit - reserve),
                    resume_session_log=not log._newly_created,
                )
                session = await AgentSession.open(config=self.config.model_copy(deep=True), options=options,
                                                  host=host, session_id=batch.lease.key)
                try:
                    if set(session.agent.tools) != {t.name for t in host.tools or []}:
                        raise RuntimeError("unexpected session tools")
                    if executor.devices:
                        executor.devices.bind_receipts(session.inject_queue)
                    yield session
                finally:
                    await session.aclose()
            clean = True
        finally:
            if clean and not log.failed:
                log._newly_created = False
                self.cache.release(store, log)
            else:
                await asyncio.to_thread(log.close)

    async def run(self, executor: SessionExecutor, context: RunContext | None = None) -> tuple[str, Json]:
        batch = executor.batch
        batch.request()
        if batch.attempt > 1:
            # A committed turn only needs its output projected. It must not require a
            # new model grant or rebuild a context that may now be unavailable.
            store, committed = await self.cache.borrow(batch)
            try:
                previous = await asyncio.to_thread(completed_turn, committed, batch)
            finally:
                self.cache.release(store, committed)
            if batch.events[0].get("acp", {}).get("turnId"):
                for supplement in await asyncio.to_thread(self.db.recover_inputs, batch):
                    executor.observe_artifacts(supplement["payload"])
            if previous:
                return previous
        if context is None:
            context = await self.contexts.build(executor)
        async with self.open_session(executor, context) as session:
            log = session.agent.session_log
            for event in batch.events:
                if not log.has_committed_input(event["eventId"]):
                    value = self.profile.input(event, executor)
                    source = "user" if event["type"].startswith("user.") else "runtime"
                    await session.add_user_input(value, input_source=source)
            for event in await asyncio.to_thread(self.db.controls, batch):
                if event["type"] == "run.cancel" and not event["payload"].get("operationId"):
                    return "cancelled", {"text": "", "stopReason": "cancelled"}
                if event["type"] == "memory.revoked":
                    self.contexts.revoke(executor, context)
            request = RunRequest(run_id=batch.run_id, session_id=batch.lease.key)
            options = session.build_run_options(
                session_id=request.session_id, turn_id=request.run_id, current_turn_text=request.user_text,
                memory_manager=executor.memory,
            )
            handle = await AgentService().start(request, session=session, options=options)
            pending_inputs: dict[str, Json] = {}
            controls = asyncio.create_task(self._control(executor, handle, context, pending_inputs))
            stream = asyncio.create_task(self._stream(batch, handle, executor, pending_inputs))
            try:
                done, _ = await asyncio.wait({stream, controls}, return_when=asyncio.FIRST_COMPLETED)
                if controls in done:
                    controls.result()
                await stream
                result = await handle.result(consume_events=False)
            finally:
                for task in (stream, controls):
                    if not task.done():
                        task.cancel()
                await asyncio.gather(stream, controls, return_exceptions=True)
            if not batch.events[0].get("acp"):
                for event in await asyncio.to_thread(self.db.controls, batch):
                    if event["type"] == "user.supplement" and log.has_committed_input(event["eventId"]):
                        await asyncio.to_thread(self.db.ack_control, batch, event)
            kind = {RunStatus.COMPLETED: "completed", RunStatus.CANCELLED: "cancelled",
                    RunStatus.WAITING_FOR_USER: "waiting", RunStatus.FAILED: "error"}[result.status]
            if kind == "waiting":
                return kind, {"text": "", "cards": await asyncio.to_thread(waiting_cards, log, batch)}
            return kind, {"text": result.final_content, "stopReason": result.stop_reason}

    async def _control(self, executor: SessionExecutor, handle: Any, context: RunContext,
                       pending_inputs: dict[str, Json]) -> None:
        batch = executor.batch
        sent = set()
        while True:
            for event in await asyncio.to_thread(self.db.controls, batch):
                eid, kind = event["eventId"], event["type"]
                if eid in sent:
                    continue
                if kind == "acp.withdraw":
                    removed = handle.inject_queue.cancel(event["payload"]["injectionId"])
                    if removed:
                        pending_inputs.pop(event["payload"]["injectionId"], None)
                    await asyncio.to_thread(self.db.withdraw, batch, event, removed)
                    sent.add(eid)
                    continue
                control = {k: v for k, v in event.items() if k != "acp"}
                checked("run_control", {**control, "runId": batch.run_id})
                if kind == "run.cancel" and event["payload"].get("operationId"):
                    try:
                        receipt = await executor.cancel_target(event["payload"]["operationId"])
                    except BackendError as exc:
                        receipt = {"state": "unconfirmed" if exc.uncertain else exc.code}
                    except RequestError:
                        receipt = {"state": "rejected"}
                    await asyncio.to_thread(self.db.emit, batch, "status", receipt)
                    await asyncio.to_thread(self.db.ack_control, batch, event)
                elif kind == "run.cancel":
                    try:
                        await handle.cancel()
                    except InactiveRunError:
                        return
                elif kind == "memory.revoked":
                    self.contexts.revoke(executor, context)
                elif kind == "user.supplement":
                    try:
                        value = self.profile.input(event, executor)
                        await handle.send(ControlCommand.inject_message(value, injection_id=value.input_id))
                    except (ValueError, TypeError):
                        # Rejection belongs to this input. Never retry the entire model run.
                        if "injectionId" in event["payload"]:
                            await asyncio.to_thread(self.db.emit, batch, "input",
                                                    {"control": event, "status": "discarded"})
                        else:
                            await asyncio.to_thread(self.db.ack_control, batch, event)
                    except InactiveRunError:
                        # The final transaction will send the discarded receipt.
                        return
                    else:
                        pending_inputs[value.input_id] = event
                sent.add(eid)
            await asyncio.sleep(self.control_interval)

    async def _stream(self, batch: Batch, handle: Any, executor: SessionExecutor,
                      pending_inputs: dict[str, Json]) -> None:
        # Coalesce deltas to avoid an outbox transaction per token.
        chunks: list[str] = []
        message_start = True
        last = 0.0
        started = time.monotonic()

        async def flush(extra: tuple[str, Json] | None = None) -> None:
            nonlocal last, message_start
            outputs = [("text", {"delta": "".join(chunks)})] if chunks else []
            if chunks and message_start and batch.events[0].get("acp", {}).get("turnId"):
                outputs[0][1]["messageStart"] = True
                message_start = False
            if extra:
                outputs.append(extra)
            if outputs:
                await asyncio.to_thread(self.db.emit_many, batch, outputs)
            if chunks:
                last = time.monotonic()
                chunks.clear()

        async for envelope in handle.events():
            event = envelope.payload
            if isinstance(event, StepStart):
                await flush()
                message_start = True
            elif isinstance(event, ContentEvent):
                if last == 0.0:
                    self.stats["first_token_ms"] += int((time.monotonic() - started) * 1000)
                    self.stats["streams"] += 1
                chunks.append(event.content)
                if len(chunks) >= 64 or time.monotonic() - last >= 0.08:
                    await flush()
            elif isinstance(event, InjectedMessageEvent) and event.user_visible and event.injection_id:
                control = pending_inputs.pop(event.injection_id, None)
                if control and event.status == "injected":
                    executor.observe_artifacts(control["payload"])
                if control and "injectionId" in control["payload"]:
                    await flush(("input", {"control": control, "status": event.status}))
                elif not batch.events[0].get("acp"):
                    await flush(("input", {"text": event.content, "injectionId": event.injection_id}))
            elif isinstance(event, (ToolCallStart, ToolCallResult)):
                await flush(tool_update(event, executor))
            elif isinstance(event, TokenUsageEvent):
                await flush(("usage", {"totalTokens": event.total_tokens}))
        await flush()
