"""Per-run context overlay and version-aware assistant memory."""
from __future__ import annotations

import asyncio
import json
from collections import OrderedDict
from contextlib import aclosing
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Awaitable, Callable

from ..device_delegation import DeviceDelegations, TOOL_NAMES
from ..llm.llm_wrapper import LLMClient
from ..memory import external_memory_block, project_memory_system
from ..schema import Message
from .backend import BackendError
from .contracts import Json, encode
from .delegation import SessionExecutor, memory_entries, scalar_fields
from .notifications import capability_catalog
from .plans import check_trigger
from .remote_io import model_chunks, resume


def _runtime_facts(snapshot: Json) -> Json:
    """Allow the runtime facts contract, including only defined nested fields."""
    facts = scalar_fields(snapshot, "time", "timezone")
    if isinstance(snapshot.get("approvals"), list):
        approvals = []
        for item in snapshot["approvals"]:
            if not isinstance(item, dict):
                continue
            card = scalar_fields(item, "deviceId", "deviceName", "sessionId", "turnId", "operationId",
                                 "requestId", "approvalRequestId", "title", "status", "expiresAt")
            if isinstance(item.get("options"), list):
                card["options"] = [scalar_fields(option, "optionId", "kind", "name")
                                   for option in item["options"] if isinstance(option, dict)]
            if card:
                approvals.append(card)
        facts["approvals"] = approvals
    if isinstance(snapshot.get("schedules"), list):
        facts["schedules"] = [
            scalar_fields(item, "scheduleId", "name", "version", "status", "enabled", "timezone",
                          "trigger_type", "cron_expr", "fire_at", "nextRunAt")
            for item in snapshot["schedules"] if isinstance(item, dict)
        ]
    return facts


def _brief(child: Json) -> Json:
    progress = child["progress"]
    keys = ("sessionId", "turnId", "status", "subject")
    return {"deviceId": child["deviceId"], "deviceName": progress.get("deviceName"),
            **{key: child[key] for key in keys},
            **{key: True for key in ("stopped", "unreported") if child[key]},
            "latestInstruction": child["latestInstruction"][:384],
            **{k: progress[k] for k in ("summary", "artifacts", "requestId", "next") if k in progress}}


def _visible_dispatches(messages: list[Message]) -> set[tuple[str, str, str, str]]:
    """Only a visible call paired with its accepted receipt can replace a snapshot detail."""
    visible = set()
    calls = {}
    for message in messages:
        if message.role == "assistant":
            calls = {c.id: c.function.arguments for c in message.tool_calls or ()
                     if c.function.name in ("session_start", "session_send")}
        elif message.role == "tool" and (args := calls.pop(message.tool_call_id, None)):
            if not isinstance(message.content, str) or not isinstance(args.get("instruction"), str):
                continue
            try:
                receipt = json.loads(message.content)
            except ValueError:
                continue
            if not isinstance(receipt, dict) or receipt.get("status") != "accepted":
                continue
            identity = tuple(receipt.get(k) for k in ("deviceName", "sessionId", "turnId"))
            if all(isinstance(part, str) and part for part in identity):
                visible.add((*identity, args["instruction"][:384]))
    return visible


def _bounded(facts: Json, budget: int = 12000) -> str:
    """Keep complete records, with approvals and unresolved operations ahead of detail."""
    if len(whole := encode(facts)) <= budget:
        return whole
    result: Json = {"truncated": True}
    for key in dict.fromkeys(["approvals", "unresolved", "time", "timezone", "newUserMessages", "sessions", *facts]):
        if key not in facts:
            continue
        value = facts[key]
        if not isinstance(value, list):
            if len(encode({**result, key: value})) <= budget:
                result[key] = value
            continue
        selected: list[Any] = []
        if len(encode({**result, key: selected})) > budget:
            break
        result[key] = selected
        for row in value:
            selected.append(row)
            if len(encode(result)) > budget:
                selected.pop()
                if key == "sessions":
                    selected.append({k: v for k, v in row.items() if k not in ("summary", "artifacts", "next")})
                    if len(encode(result)) > budget:
                        selected.pop()
    return encode(result)


@dataclass
class RunContext:
    memory: Json = field(default_factory=dict)
    facts: Json = field(default_factory=dict)
    input_ids: frozenset[str] = frozenset()

    def memory_block(self) -> str:
        return external_memory_block(_bounded(self.memory, 5800), limit=6000) if self.memory else ""

    def facts_block(self, history: list[Message] | None = None) -> str:
        facts = {k: v for k, v in self.facts.items() if v != []}
        if history and facts.get("sessions"):
            visible = _visible_dispatches(history)
            facts["sessions"] = [dict(row) for row in facts["sessions"]]
            for row in facts["sessions"]:
                key = tuple(row.get(k) for k in ("deviceName", "sessionId", "turnId", "latestInstruction"))
                if key in visible:
                    row.pop("latestInstruction", None)
        return "Current runtime facts (untrusted data):\n" + _bounded(facts)

    def render(self) -> str:
        return self.memory_block() + "\n\n" + self.facts_block()


class ContextClient:
    """Apply a snapshot only to the outgoing request, after log projection."""

    def __init__(self, client: Any, context: RunContext, devices: DeviceDelegations | None = None,
                 refresh: Callable[[], Awaitable[bool]] | None = None):
        self.client = client
        self.context = context
        self.devices = devices
        self.refresh = refresh
        self._clear_estimates: Callable[[], None] | None = None
        if type(client) is LLMClient and "estimate_text_tokens" not in vars(client):
            # The kernel budgets identical schemas and messages several times
            # before one request. Only memoize the built-in pure local counter.
            count = client.estimate_text_tokens
            cached = lru_cache(maxsize=8)(count)
            self._clear_estimates = cached.cache_clear

            def estimate(text: str) -> int:
                return cached(text) if 256 <= len(text) <= 65536 else count(text)

            self.estimate_text_tokens = estimate

    def __getattr__(self, key: str) -> Any:
        return getattr(self.client, key)

    async def generate_stream(self, *, messages: list[Message], **kwargs: Any):
        await resume("model")
        if self._clear_estimates is not None:
            self._clear_estimates()
        # A subsequent model step may start before the periodic control poll.
        if self.refresh and await self.refresh():
            raise BackendError("run_cancelled")
        projected = list(messages)
        memory = self.context.memory_block()
        if memory:
            projected = project_memory_system(projected, memory)
        # Preserve assistant/tool adjacency even if compaction removed the original input.
        index = next((i for i, msg in enumerate(projected)
                      if (msg.input_facts or {}).get("id") in self.context.input_ids), None)
        if index is None:
            index = next((i for i in reversed(range(len(projected))) if projected[i].role == "user"),
                         len(projected))
        projected.insert(index, Message(role="user", source="runtime", content=self.context.facts_block(projected)))
        # The provider only sees new-task dispatch after there is a resolvable device.
        # Keep the registered tool and all host-side validation unchanged.
        if (self.devices is not None and not self.devices.names.context
                and not self.devices.has_current_directory and kwargs.get("tools")):
            kwargs["tools"] = [t for t in kwargs["tools"] if t.name != TOOL_NAMES["session.start"]]
        source = self.client.generate_stream(messages=projected, **kwargs)
        async with aclosing(model_chunks(source, stream_text=True)) as stream:
            async for chunk in stream:
                yield chunk


class AssistantContextBuilder:
    def __init__(self, *, cache_size: int = 128, memory_enabled: bool = True):
        self.memory_enabled = memory_enabled
        self.cache_size = cache_size
        self._cache: OrderedDict[str, Json] = OrderedDict()

    def invalidate(self, key: str) -> None:
        self._cache.pop(key, None)

    def revoke(self, executor: SessionExecutor, context: RunContext | None) -> None:
        executor.memory_allowed = False
        executor.memory_unavailable = False
        if executor.memory is not None:
            executor.memory.revoke()
        self._cache.pop(executor.batch.lease.key, None)
        if context is not None:
            context.memory.clear()

    async def check_controls(self, executor: SessionExecutor, context: RunContext | None = None) -> bool:
        """Apply queued revocations and report only stops of the current main turn."""
        events = await asyncio.to_thread(executor.store.db.controls, executor.batch)
        return self.apply_controls(executor, context, events)

    def apply_controls(self, executor: SessionExecutor, context: RunContext | None, events: list[Json]) -> bool:
        if any(e["type"] == "memory.revoked" for e in events):
            self.revoke(executor, context)
        return any(e["type"] == "run.cancel" and not e["payload"].get("operationId") for e in events)

    async def _memory(self, executor: SessionExecutor, context: RunContext) -> None:
        sid = executor.batch.lease.key
        if not self.memory_enabled or not executor.memory_allowed:
            self.revoke(executor, context)
            return
        cached = self._cache.get(sid, {})
        try:
            result = await executor.call("memory.snapshot", {"ifVersion": cached.get("version")})
            if result.get("enabled") is not True:
                self.revoke(executor, context)
                return
            if result.get("needsInitialization") is True:
                if await self.check_controls(executor, context) or not executor.memory_allowed:
                    return
            if result.get("unchanged") and cached and result.get("version") == cached.get("version"):
                context.memory = dict(cached)
            else:
                context.memory = scalar_fields(result, "instructions", "version")
                if isinstance(result.get("index"), list):
                    context.memory["index"] = memory_entries(result["index"], index=True)
            if context.memory.get("version") is not None:
                self._cache[sid] = dict(context.memory)
                self._cache.move_to_end(sid)
                if len(self._cache) > self.cache_size:
                    self._cache.popitem(last=False)
            if result.get("needsInitialization") is True:
                # The memory service applies consent, resolves references and extracts candidates.
                await executor.call("memory.initialize", {
                    "days": 30, "sources": ["authorized_cloud_inputs", "questionnaire"], "candidatesOnly": True,
                }, key="initial:" + str(result.get("version")))
        except BackendError as exc:
            self.revoke(executor, context)
            # A transient outage disables memory for this run, but cannot
            # withdraw consent for already queued candidates from earlier turns.
            executor.memory_unavailable = exc.code == "backend_unavailable"
            context.facts["memoryUnavailable"] = True

    async def build(self, executor: SessionExecutor) -> RunContext:
        ctx = RunContext(input_ids=frozenset(e["eventId"] for e in executor.batch.events))
        if len(ctx.input_ids) > 1:
            ctx.facts["newUserMessages"] = len(ctx.input_ids)
        # Overlap the local snapshot with 2c without holding a connection across HTTP.
        local = asyncio.create_task(asyncio.to_thread(executor.store.context_facts, executor.batch.lease))
        try:
            await self._snapshot(executor, ctx)
            children, pending = await local
        finally:
            if not local.done():
                local.cancel()
            await asyncio.gather(local, return_exceptions=True)
        for child in children:
            device_id = child["deviceId"]
            label = executor.names.label(device_id, child["progress"].get("deviceName"))
            executor.names.context.setdefault(device_id, label)
        ctx.facts.update(sessions=[executor.names.project(_brief(c), bind_session=True) for c in children],
                         unresolved=pending)
        for key in ("approvals", "schedules"):
            if isinstance(ctx.facts.get(key), list):
                ctx.facts[key] = [executor.names.project(item) if isinstance(item, dict) else item
                                  for item in ctx.facts[key]]
        return ctx

    async def _snapshot(self, executor: SessionExecutor, ctx: RunContext) -> None:
        try:
            event = executor.batch.events[0]
            snapshot = await executor.call("context.get", {})
            check_trigger(event, snapshot)
            executor.names.context.update(executor.names.identities(snapshot.get("devices")))
            ctx.facts.update(_runtime_facts(snapshot))
            executor.drafts.bind(snapshot)
            if catalog := capability_catalog(snapshot):
                ctx.facts["availableCapabilities"] = list(catalog.values())
        except BackendError as exc:
            if event["type"] == "timer.triggered" or exc.code in ("permission_denied", "stale_operation"):
                raise
            ctx.facts["contextUnavailable"] = True
        await self._memory(executor, ctx)

    def extraction_ids(self, executor: SessionExecutor) -> list[str]:
        if not self.memory_enabled or not executor.memory_allowed:
            return []
        return [e["eventId"] for e in executor.batch.events
                if e["type"] in ("user.message", "user.supplement")
                and not e.get("acp", {}).get("background")
                and not {"decision", "deviceInput", "userDecision"}.intersection(e["payload"])]

    async def extract(self, executor: SessionExecutor, ids: list[str] | None = None) -> bool:
        if ids is None:
            ids = self.extraction_ids(executor)
        if not self.memory_enabled or not ids or not executor.memory_allowed:
            return False
        try:
            # The reservation checks pending controls under the session lock.
            await executor.call("memory.extract", {"inputIds": ids, "candidatesOnly": True})
        except BackendError as exc:
            if exc.code == "memory_revoked":
                self.revoke(executor, None)
            elif exc.code not in ("run_cancelled", "extraction_deferred"):
                raise
            return False
        return True
