"""Python adapter. The cloud scheduler never touches kernel internals."""
from __future__ import annotations

import asyncio
import tempfile
import time
from collections import Counter, OrderedDict
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from typing import Any, AsyncIterator, Protocol

from acp import RequestError

from ..agent_run import InactiveRunError
from ..agent_service import AgentService
from ..agent_session import AgentSession
from ..api.input import UserInput
from ..api.run import ControlCommand, RunRequest, RunStatus
from ..config import AgentConfig, Config, LLMConfig, ToolsConfig
from ..events import (
    ContentEvent, InjectedMessageEvent, StepStart,
    TokenUsageEvent, ToolCallResult, ToolCallStart,
)
from ..session_context import HostBindings, SessionOptions
from ..session_log import SessionLog
from . import wakeup
from .backend import BackendError
from .context import RunContext
from .contracts import Batch, Json, checked
from .database import Database, SessionStore
from .delegation import SessionExecutor
from .interactions import waiting_cards
from .live import current
from .models import run_model
from .exchange import has_prior_text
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
            current = batch.lease == store.lease or batch.lease.epoch == store.lease.epoch + 1
            if current and not log.failed and store.matches(batch.lease, log.event_count):
                store.lease = batch.lease
                return store, log
            log.close()
        store = SessionStore(self.db, batch.lease)
        return store, await asyncio.to_thread(store.open)

    def release(self, store: SessionStore, log: SessionLog) -> None:
        self.items[store.lease.key] = (time.monotonic(), store, log)
        self.evict()


def _turn_reply(log: SessionLog, start: int, end: Json, device_receipts: dict[str, int] | None,
                max_steps: int | None) -> str:
    from ..loop_guards import format_runtime_context_update, near_limit_wrapup_text, truncation_continuation_text

    # Only the original committed model outputs count. Compaction can replace
    # them on the model surface, and tool preambles are not final answers.
    parts: list[str] = []
    continuation = False
    step = None
    receipts: dict[str, int] = {}
    while start < end["seq"]:
        page = log.event_page(start, limit=min(64, end["seq"] - start))
        start += len(page)
        for event in page:
            data = event["data"]
            if data.get("surfaceDerived"):
                continue
            if event["type"] == "user/message":
                # The log stores the rendered injection, not its live kind.
                # Match the kernel's exact continuation anchored to the last output.
                if not parts or data.get("source") != "runtime" or data.get("input_facts"):
                    continuation = False
                    continue
                prompt = data.get("content")
                if continuation and max_steps and step and prompt == format_runtime_context_update(
                        near_limit_wrapup_text(step, max_steps)):
                    # A wrap-up nudge preserves MessageDisplay's pending continuation.
                    continue
                continuation = prompt == truncation_continuation_text(parts[-1].rstrip()[-40:])
            elif event["type"] == "assistant/message" and data.get("turn") == end["data"]["turn"]:
                for key, seq in data.get("runtimeInputReceipts", {}).get("device", {}).items():
                    receipts[key] = max(receipts.get(key, 0), seq)
                message = data["message"]
                text = None if message.get("tool_calls") else message.get("content")
                if not continuation or not text:
                    parts.clear()
                if text:
                    parts.append(text)
                step = data.get("step")
                continuation = False
    if parts and device_receipts is not None:
        for key, seq in receipts.items():
            device_receipts[key] = max(device_receipts.get(key, 0), seq)
    return "".join(parts)


def completed_turn(log: SessionLog, batch: Batch, *,
                   device_receipts: dict[str, int] | None = None,
                   expected: dict[str, str] | None = None, max_steps: int | None = None) -> tuple[str, Json] | None:
    if batch.attempt == 1:
        return None
    inputs = {event["eventId"] for event in batch.events}
    rows = [e for e in log.events_of_type("user/message") if not e["data"].get("surfaceDerived")
            and (e["data"].get("input_facts") or {}).get("id") in inputs]
    if not rows:
        return None
    # An injectionId can collide with a later route eventId. Retries may
    # have committed just a prefix, always in batch order, from base_seq on.
    conflict = ("error", {"state": "input_identity_conflict"})
    if len(rows) > len(batch.events) or rows[0]["seq"] < batch.base_seq:
        return conflict
    for row, event in zip(rows, batch.events):
        facts = row["data"]["input_facts"]
        eid = event["eventId"]
        source = "user" if event.get("type", "user.message").startswith("user.") else "runtime"
        if (facts["id"] != eid or facts.get("kind") is not None or row["data"].get("source") != source
                or expected and eid in expected and facts.get("fingerprint") != expected[eid]):
            return conflict
    # A worker can close an in-flight loop after a transient DB error or drain.
    # Its local "aborted" marker is not a user cancellation. Explicit cancels
    # remain pending until Database.finish commits the cancelled run.
    settled = {"completed", "waiting_for_user", "max_tokens", "max_steps"}
    end = next((e for e in log.events_of_type("turn/end") if e["seq"] > rows[-1]["seq"]
                and e["data"].get("reason", {}).get("kind") in settled), None)
    if not end:
        return None
    if len(rows) != len(batch.events):
        return conflict
    reason = end["data"]["reason"]["kind"]
    if reason == "waiting_for_user":
        return "waiting", {"text": "", "cards": waiting_cards(log, batch, end["data"]["turn"]), "restored": True}
    if reason in ("max_tokens", "max_steps"):
        # Report exhaustion without regenerating or promoting a partial draft.
        return "completed", {"text": "", "stopReason": reason, "restored": True}
    final = _turn_reply(log, rows[-1]["seq"] + 1, end, device_receipts, max_steps)
    return "completed", {"text": final, "restored": True}


class AgentRuntime:
    def __init__(self, db: Database, llm: Any, config: Config, profile: RuntimeProfile,
                 *, cache_size: int = 32, idle_seconds: float = 120):
        self.db = db
        self.llm = llm
        self.config = config
        self.profile = profile
        self.contexts = profile.contexts
        self.cache = LogCache(db, cache_size, idle_seconds)
        self.stats: Counter[str] = Counter()
        self._opening: dict[SessionExecutor, asyncio.Task[tuple[SessionStore, SessionLog]]] = {}

    async def _borrow_log(self, batch: Batch) -> tuple[SessionStore, SessionLog]:
        opening = time.monotonic()
        result = await self.cache.borrow(batch)
        self.stats["log_open_ms"] += int((time.monotonic() - opening) * 1000)
        return result

    async def _discard_opening(self, executor: SessionExecutor) -> None:
        task = self._opening.pop(executor, None)
        if task is None:
            return
        # Cancelling to_thread would lose the handle while the read was still
        # running. Drain it under this lease, preserving the original failure.
        cancelled = False
        while not task.done():
            try:
                await asyncio.wait([task])
            except asyncio.CancelledError:
                cancelled = True
        if not task.cancelled() and task.exception() is None:
            _, log = task.result()
            await asyncio.to_thread(log.close)
        if cancelled:
            raise asyncio.CancelledError

    @asynccontextmanager
    async def open_session(self, executor: SessionExecutor, context: RunContext) -> AsyncIterator[AgentSession]:
        batch = executor.batch
        ready = self._opening.pop(executor, None)
        store, log = ready.result() if ready is not None else await self._borrow_log(batch)
        clean = False
        try:
            async with AsyncExitStack() as stack:
                granting = time.monotonic()
                llm = await stack.enter_async_context(run_model(self.llm, self.config.llm, executor))
                self.stats["model_grant_ms"] += int((time.monotonic() - granting) * 1000)
                scratch = stack.enter_context(tempfile.TemporaryDirectory(prefix="box-assistant-"))
                host = self.profile.bind(executor, log, llm, context, stack)
                # The prepared utility profile disables all implicit desktop and MCP tools.
                reserve = len(context.render().encode())
                options = SessionOptions(
                    profile=self.profile.name, workspace_dir=scratch, utility=True,
                    token_limit=max(1024, self.config.llm.context_token_limit - reserve),
                    resume_session_log=not log._newly_created,
                )
                event = batch.events[0]
                if (self.db.mongo is not None and options.resume_session_log and batch.attempt == 1
                        and event["type"] == "user.message" and not executor.background
                        and not event["payload"].get("artifacts")
                        and set(event["payload"]) <= {"text", "prompt", "artifacts"}):
                    await stack.enter_async_context(log.batch_resume_with_input())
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
        kind, payload = await self._execute(executor, context)
        turn = current.get()
        if kind == "completed" and payload.get("stopReason", "end_turn") != "end_turn" and (
                executor.batch.events[0].get("acp", {}).get("background")):
            # An autonomous report has no partial stream. Suspend instead of
            # delivering a truncated answer as a successful notification.
            return "error", {"state": "incomplete_report"}
        return await turn.settle(kind, payload) if turn else (kind, payload)

    async def _execute(self, executor: SessionExecutor, context: RunContext | None) -> tuple[str, Json]:
        started = time.monotonic()
        batch = executor.batch
        batch.request()
        if batch.attempt > 1:
            # A committed turn only needs its output projected. It must not require a
            # new model grant or rebuild a context that may now be unavailable.
            store, committed = await self.cache.borrow(batch)
            try:
                # Device labels come from a mutable directory, unavailable
                # before a model grant. Their route ID and log range are stable.
                expected = {e["eventId"]: self.profile.input(e, executor).fingerprint()
                            for e in batch.events if not e["type"].startswith("session.")}
                previous = await asyncio.to_thread(completed_turn, committed, batch, expected=expected,
                                                   max_steps=self.config.agent.max_steps,
                                                   device_receipts=executor.restored_device_receipts)
                turn = current.get()
                # A pre-migration run may lack a first-write marker.
                # Treat any committed input on such a run conservatively.
                interrupted = turn is not None and (
                    turn.prior == "started" or turn.prior == "unknown" and any(
                        committed.has_committed_input(e["eventId"]) for e in batch.events))
            finally:
                self.cache.release(store, committed)
            if batch.events[0].get("acp", {}).get("turnId"):
                recovered = await asyncio.to_thread(self.db.recover_inputs, batch)
                if recovered:
                    wakeup.publish(batch.lease.key)
                for supplement in recovered:
                    executor.observe_artifacts(supplement["payload"])
                # Keep durable cards, cancellation and budget stops. A
                # recorded model answer alone is not proof of delivery.
                if previous and (previous[0] != "completed" or previous[1].get("stopReason")):
                    return previous
                if interrupted or await asyncio.to_thread(has_prior_text, self.db, batch):
                    if await self.contexts.check_controls(executor, context):
                        return "cancelled", {"text": "", "stopReason": "cancelled"}
                    return "error", {"state": "stream_interrupted"}
            if previous:
                return previous
        async with AsyncExitStack() as listeners:
            if context is None:
                events = await executor.backend.startup_controls(batch, before="context.get")
                if self.contexts.apply_controls(executor, context, events):
                    return "cancelled", {"text": "", "stopReason": "cancelled"}
                opening = None
                if (batch.attempt == 1 and self.db.mongo is not None and batch.events[0]["type"] == "user.message"
                        and batch.lease.key not in self.cache.items):
                    # Only read the fenced log. Grants, binding and writes still
                    # require a successful snapshot and a fresh control check.
                    opening = asyncio.create_task(self._borrow_log(batch))
                    self._opening[executor] = opening
                    listeners.push_async_callback(self._discard_opening, executor)
                building = time.monotonic()
                context = await self.contexts.build(executor)
                self.stats["context_ms"] += int((time.monotonic() - building) * 1000)
                if opening is not None and not opening.done():
                    await asyncio.wait([opening])
            events = await executor.backend.startup_controls(batch, before="model.authorize")
            if self.contexts.apply_controls(executor, context, events):
                return "cancelled", {"text": "", "stopReason": "cancelled"}
            session = await listeners.enter_async_context(self.open_session(executor, context))
            log = session.agent.session_log
            committed_ids = {e["eventId"] for e in batch.events if log.has_committed_input(e["eventId"])}
            if batch.attempt == 1 and committed_ids:
                return "error", {"state": "input_identity_conflict"}
            for event in batch.events:
                if event["eventId"] not in committed_ids:
                    value = self.profile.input(event, executor)
                    source = "user" if event["type"].startswith("user.") else "runtime"
                    await session.add_user_input(value, input_source=source)
            # A stop may have committed without an IPC hint while the session opened.
            changed = listeners.enter_context(wakeup.listen(batch.lease.key, batch.lease))
            initial = await asyncio.to_thread(self.db.controls, batch)
            if self.contexts.apply_controls(executor, context, initial):
                return "cancelled", {"text": "", "stopReason": "cancelled"}
            request = RunRequest(run_id=batch.run_id, session_id=batch.lease.key)
            options = session.build_run_options(
                session_id=request.session_id, turn_id=request.run_id, current_turn_text=request.user_text,
                memory_manager=executor.memory,
            )
            handle = await AgentService().start(request, session=session, options=options)
            pending_inputs: dict[str, Json] = {}
            stops: asyncio.Queue[Json] = asyncio.Queue()
            controls = asyncio.create_task(self._control(
                executor, handle, context, pending_inputs, stops, changed=changed, initial=initial))
            cancel_device = asyncio.create_task(self._cancel_devices(executor, stops))
            stream = asyncio.create_task(self._stream(batch, handle, executor, pending_inputs, started))
            tasks = (stream, controls, cancel_device)
            try:
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
                await stream
                result = await handle.result(consume_events=False)
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            if not batch.events[0].get("acp"):
                for event in await asyncio.to_thread(self.db.controls, batch):
                    if event["type"] == "user.supplement" and log.has_committed_input(event["eventId"]):
                        await asyncio.to_thread(self.db.ack_control, batch, event)
            kind = {RunStatus.COMPLETED: "completed", RunStatus.CANCELLED: "cancelled",
                    RunStatus.WAITING_FOR_USER: "waiting", RunStatus.FAILED: "error"}[result.status]
            if result.stop_reason == "interrupted":
                kind = "error"
            if kind == "error" and await self.contexts.check_controls(executor, context):
                return "cancelled", {"text": "", "stopReason": "cancelled"}
            if kind == "waiting":
                return kind, {"text": "", "cards": await asyncio.to_thread(waiting_cards, log, batch)}
            return kind, {"text": result.final_content, "stopReason": result.stop_reason}

    async def _cancel_devices(self, executor: SessionExecutor, stops: asyncio.Queue[Json]) -> None:
        # Keep the durable control pending until dispatch is settled or recorded.
        # A slow device must not delay revocation or cancellation of the main run.
        while True:
            event = await stops.get()
            try:
                receipt = await executor.cancel_target(event["payload"]["operationId"])
            except BackendError as exc:
                receipt = {"state": "unconfirmed" if exc.uncertain else exc.code}
            except RequestError:
                receipt = {"state": "rejected"}
            if await asyncio.to_thread(self.db.emit, executor.batch, "status", receipt):
                wakeup.publish(executor.batch.lease.key)
            await asyncio.to_thread(self.db.ack_control, executor.batch, event)

    async def _control(self, executor: SessionExecutor, handle: Any, context: RunContext,
                       pending_inputs: dict[str, Json], stops: asyncio.Queue[Json], *,
                       changed: wakeup.Mailbox | None = None, initial: list[Json] | None = None) -> None:
        batch = executor.batch
        sent = set()
        subscription = nullcontext(changed) if changed is not None else wakeup.listen(batch.lease.key, batch.lease)
        with subscription as changed:
            events = initial
            while True:
                if events is None:
                    # Startup or a missed IPC delivery. Never poll while idle.
                    events = await asyncio.to_thread(self.db.controls, batch)
                # Apply revocations before any control that might end the poller.
                for event in sorted(events, key=lambda e: e["type"] != "memory.revoked"):
                    eid, kind = event["eventId"], event["type"]
                    if (kind != "memory.revoked" and event["payload"].get("runId") != batch.run_id
                            and not (kind == "run.cancel" and event["payload"].get("operationId"))):
                        continue
                    if eid in sent:
                        continue
                    if kind == "acp.withdraw":
                        removed = handle.inject_queue.cancel(event["payload"]["injectionId"])
                        if removed:
                            pending_inputs.pop(event["payload"]["injectionId"], None)
                        await asyncio.to_thread(self.db.withdraw, batch, event, removed)
                        wakeup.publish(batch.lease.key)
                        sent.add(eid)
                        continue
                    control = {k: v for k, v in event.items() if k != "acp"}
                    checked("run_control", {**control, "runId": batch.run_id})
                    if kind == "run.cancel" and event["payload"].get("operationId"):
                        stops.put_nowait(event)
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
                                discarded = {"control": event, "status": "discarded"}
                                if await asyncio.to_thread(self.db.emit, batch, "input", discarded):
                                    wakeup.publish(batch.lease.key)
                            else:
                                await asyncio.to_thread(self.db.ack_control, batch, event)
                        except InactiveRunError:
                            # The final transaction will send the discarded receipt.
                            return
                        else:
                            pending_inputs[value.input_id] = event
                    sent.add(eid)
                await wakeup.wait(changed)
                events = changed.drain()

    async def _stream(self, batch: Batch, handle: Any, executor: SessionExecutor,
                      pending_inputs: dict[str, Json], run_started: float | None = None) -> None:
        # Keep the SDK channel as the sole reader. Flush in order before settlement.
        turn = current.get()
        display_meta: Json | None = None
        chunks: list[str] = []
        background = batch.events[0].get("acp", {}).get("background")
        message_start = True
        first_token = True
        buffered_bytes = 0
        last = 0.0
        started = time.monotonic()

        async def flush(extra: tuple[str, Json] | None = None) -> None:
            nonlocal last, message_start, buffered_bytes
            outputs = [("text", {"delta": "".join(chunks)})] if chunks else []
            if chunks and message_start and batch.events[0].get("acp", {}).get("turnId"):
                outputs[0][1]["messageStart"] = True
                message_start = False
            if turn and outputs:
                await turn.send("text", dict(outputs[0][1], display=display_meta))
                outputs.clear()
            if extra:
                kind, data = extra
                if turn and kind in ("tool.start", "tool.end") and not ("receipt" in data or "deviceState" in data):
                    await turn.send(kind, data)
                else:
                    if turn:
                        turn.boundary()
                    outputs.append(extra)
            if outputs and await asyncio.to_thread(self.db.emit_many, batch, outputs):
                wakeup.publish(batch.lease.key)
            if chunks:
                if not last:
                    elapsed = int((time.monotonic() - (run_started or started)) * 1000)
                    self.stats["first_outbox_ms"] += batch.queue_ms + elapsed
                    self.stats["first_outbox_count"] += 1
                last = time.monotonic()
                chunks.clear()
                buffered_bytes = 0

        events = aiter(handle.events())
        ready_count = getattr(handle, "ready_event_count", None)
        remaining = 0
        draining = False
        while True:
            # A single reader owns this prefix. Keep callbacks and capacity
            # release in events() order, yielding between bounded batches.
            if not remaining and ready_count is not None:
                remaining = ready_count(max_events=64, max_bytes=64 * 1024)
                if remaining and draining:
                    await asyncio.sleep(0)
                draining = bool(remaining)
            if chunks and time.monotonic() - last >= .08:
                await flush()
            try:
                if remaining or not chunks:
                    if remaining:
                        remaining -= 1
                    envelope = await anext(events)
                else:
                    # A stalled generation must not hold the last deltas. Keep
                    # the pending read alive while flushing, including at timeout.
                    pending = asyncio.ensure_future(anext(events))
                    try:
                        done, _ = await asyncio.wait([pending], timeout=max(0, last + .08 - time.monotonic()))
                        if not done:
                            await flush()
                        envelope = await pending
                    except BaseException:
                        pending.cancel()
                        await asyncio.gather(pending, return_exceptions=True)
                        raise
            except StopAsyncIteration:
                break
            event = envelope.payload
            if turn:
                meta = turn.display.observe(event)
                if isinstance(event, ContentEvent) and event.content:
                    if meta is None:
                        continue
                    if chunks and display_meta != meta:
                        await flush()
                    display_meta = meta
            if isinstance(event, StepStart):
                await flush()
                message_start = True
            elif isinstance(event, ContentEvent):
                # Background drafts are never projected to ACP. Their single
                # deliverable message is emitted only at terminal settlement.
                if background or not event.content:
                    continue
                if first_token:
                    first_token = False
                    self.stats["first_token_ms"] += int((time.monotonic() - started) * 1000)
                    self.stats["streams"] += 1
                text = event.content
                chunks.append(text)
                buffered_bytes += len(text.encode("utf-8"))
                if len(chunks) >= 64 or buffered_bytes >= 16384 or time.monotonic() - last >= 0.08:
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
                if not event.user_visible:
                    continue
                await flush(tool_update(event, executor))
            elif isinstance(event, TokenUsageEvent):
                # Usage has no ACP projection. Preserve this flush boundary for text.
                await flush(None if "acp" in batch.events[0] else ("usage", {"totalTokens": event.total_tokens}))
        await flush()
