"""A single, explicitly approved local comparison on one interactive turn.

The App receives presentation settings and candidate answers, never model bindings,
session tokens, file access, or a general-purpose host API. Only the normal model
tool call can consume a grant. A card can cancel its own work.
Retrying one failed candidate needs a separate host-confirmed request.
"""
from __future__ import annotations

import asyncio
import re
import secrets
from contextlib import asynccontextmanager
from contextvars import ContextVar, copy_context
from time import monotonic
from typing import Any

from anyio import fail_after

from .mcp_apps import MAX_APP_PAYLOAD_BYTES

VARIANTS = "com.raccoon/variants"
_active: ContextVar[VariantTurn | None] = ContextVar("plugin_variants", default=None)


def _integer(value: object, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def _text(value: object, size: int) -> bool:
    return isinstance(value, str) and len(value) <= size and bool(value.strip()) and "\x00" not in value


def supported(plan: Any, selected: tuple[str, ...]) -> bool:
    if not isinstance(plan, dict) or not (
        _text(plan.get("plugin"), 128) and _text(plan.get("version"), 128)
        and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._+-]*", plan["version"])
        and _text(plan.get("tool"), 128)
        and plan.get("skill") in selected and _text(plan.get("skill"), 64)
        and isinstance(plan.get("items"), list) and 2 <= len(plan["items"]) <= 6
        and _integer(plan.get("seconds"), 30, 7200)
        and _integer(plan.get("limit"), 0, 50_000_000)
        and _integer(plan.get("contextTurns", 0), 0, 10)
        and type(plan.get("blind")) is bool
        and plan.get("format") in ("auto", "text", "report", "web", "slides")
    ):
        return False
    return all(
        isinstance(item, dict) and _text(item.get("style"), 160)
        and ("binding" not in item or (
            isinstance(item["binding"], dict) and item["binding"].get("routingMode", "manual") == "manual"
            and item["binding"].get("routing_mode", "manual") == "manual"
            and not item["binding"].get("autoRouting") and not item["binding"].get("auto_routing")
        ))
        and ("label" not in item or _text(item["label"], 160))
        for item in plan["items"]
    )


def saved_variants(snapshot, events):
    """Render the newest durable card result without reactivating a replaced package."""
    initial = snapshot["result"]
    meta = initial.get("_meta")
    ref = meta.get(VARIANTS) if isinstance(meta, dict) else None
    if not isinstance(ref, dict) or not _text(ref.get("id"), 48):
        return initial
    view = initial.get("structuredContent")
    if not isinstance(view, dict) or view.get("id") != ref["id"]:
        return initial
    revision = view["revision"] if _integer(view.get("revision"), 1, 2**31) else 0
    completed = {}
    for event in reversed(events):
        if event["type"] == "surface/reset":
            break
        data = event.get("data") or {}
        if not isinstance(data, dict) or data.get("toolCallId") != snapshot["toolCallId"]:
            continue
        if event["type"] == "mcp-app/snapshot":
            break
        if event["type"] == "mcp-app/variant" and data.get("id") == ref["id"]:
            key = data.get("key")
            if key in tuple("ABCDEF") and _text(data.get("body"), MAX_APP_PAYLOAD_BYTES):
                completed.setdefault(key, data["body"])
            continue
        if event["type"] != "mcp-app/interaction" or data.get("status") != "completed":
            continue
        result = data.get("result")
        value = result.get("structuredContent") if isinstance(result, dict) and not result.get("isError") else None
        if (isinstance(value, dict) and value.get("id") == ref["id"] and isinstance(value.get("rows"), list)
                and _integer(value.get("revision"), revision + 1, 2**31)):
            view, revision = value, value["revision"]
    # Only return display content. Access keys, internal tool instructions, model
    # bindings, control metadata and the stale launch status never enter the transcript.
    lines = [view["brief"]] if _text(view.get("brief"), 14000) else []
    picked = view.get("picked") if isinstance(view.get("picked"), list) else []
    keys = [key for key in picked[:6] if isinstance(key, str) and key in tuple("ABCDEF")]
    if keys:
        lines.append("✓ " + " + ".join(keys))
    if _text(view.get("note"), 500):
        lines.append(view["note"])
    rows = view.get("rows")
    for row in rows[:6] if isinstance(rows, list) else []:
        if not isinstance(row, dict) or row.get("key") not in tuple("ABCDEF"):
            continue
        name = row["key"]
        if view.get("revealed") is True and _text(row.get("label"), 160):
            name += " · " + row["label"]
        if row.get("state") == "ready" and _text(row.get("body"), MAX_APP_PAYLOAD_BYTES):
            lines.append(name + "\n" + row["body"])
        elif row.get("state") in ("queued", "running") and row["key"] in completed:
            lines.append(name + "\n" + completed[row["key"]])
    return {"content": [{"type": "text", "text": "\n\n".join(lines) or "—"}]}


class _BudgetedModel:
    """Each request, including an automatic continuation, shares one candidate budget."""

    def __init__(self, client, limit):
        self.client = client
        self.remaining = limit
        self.exhausted = False
        self.preview = ""

    def __getattr__(self, name):
        return getattr(self.client, name)

    async def generate_stream(self, messages, **kwargs):
        from ..kernel.context_engine import context_text_counter
        from ..llm.base import closing_llm_stream

        count = context_text_counter(self.client)
        inputs = sum(count(m.content) + 8 for m in messages)
        available = self.remaining - inputs
        if available <= 0:
            self.exhausted = True
            raise ValueError("Candidate token budget exhausted")
        cap = min(available, kwargs.get("max_output_tokens") or available,
                  getattr(self.client, "max_output_tokens", None) or 16384)
        kwargs["max_output_tokens"] = cap
        # Reserve before dispatch so a missing usage report cannot fund another request.
        self.remaining -= inputs + cap
        async with closing_llm_stream(self.client.generate_stream(messages=messages, **kwargs)) as stream:
            async for event in stream:
                if event.type == "text" and event.delta and len(self.preview) < 8000:
                    self.preview += event.delta[:8000 - len(self.preview)]
                if event.type == "finish" and event.usage:
                    used = event.usage.total_tokens or event.usage.prompt_tokens + event.usage.completion_tokens
                    if used:
                        self.remaining += inputs + cap - used
                yield event


# Only the host chooses resources. Never pass a plugin-supplied path or tool
# into a worker. These are the authoring portions of the existing Skills;
# research, workspace access and final export stay in the main conversation.
_AUTHORING = {
    "slides": (("ppt-fast", "references/html-editable.md"),
               ("ppt-fast", "references/starter/common.css"), ("visual-design", "SKILL.md")),
    "web": (("html-templates", "references/web-design.md"), ("visual-design", "SKILL.md")),
    "report": (("research-synthesis", "SKILL.md"),),
    "text": (("research-synthesis", "SKILL.md"),),
}


def _authoring_context(reader, kind: str) -> str:
    from .skill_tool import GetSkillTool

    if not isinstance(reader, GetSkillTool):
        return ""
    parts = []
    for name, relative in _AUTHORING[kind]:
        if reader.check_access(name) is not None:
            continue
        loader = reader.skill_loader
        skill = loader.get_skill(name)
        if not skill or skill.source != "builtin":
            continue
        path = loader.get_trusted_skill_resource(name, relative)
        if path is None:
            continue
        try:
            content = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        if relative == "references/html-editable.md":
            # Only the delegated authoring role. The parent owns the CLI steps.
            content = content.partition("## Authoring Profile")[2].partition("## Command")[0]
        elif name == "research-synthesis":
            content = content.partition("## Writing and Delivery")[2].partition("### Length")[0]
            if kind == "text":
                content = content.partition("### Writing Style")[2].partition("### Tables and Visualizations")[0]
        if not content.strip():
            continue
        parts.append(f"## {name} / {relative}\n{content}")
    return "\n".join(parts)


class VariantTurn:
    def __init__(self, plan, turn_id, parent, resolve, history="", session_log=None):
        self.session_log = session_log
        self.call_id = None
        self.plan = plan
        self.turn_id = turn_id
        self.parent = parent
        self.resolve = resolve
        self.history = history
        self.run_id = secrets.token_hex(16)
        self.offered = self.closed = False
        self.tasks: list[asyncio.Task] = []
        self.limit = asyncio.Semaphore(4)
        self.keys: list[str] = []
        self.authoring = None
        self.prompts: list[str] = []
        self.generation = None

    def offer(self, tool, context) -> dict | None:
        if self.closed or context.turn_id != self.turn_id:
            return None
        plugin = tool.standard_plugin or {}
        if (plugin.get("id") != self.plan["plugin"] or plugin.get("version") != self.plan["version"]
                or plugin.get("tool") != self.plan["tool"]
                or not tool.standard_aux_pane or not tool.mcp_ui_resource_uri
                or self.plan["skill"] not in tool.standard_composer_skills):
            return None
        if self.offered:
            return {"duplicate": True}
        self.offered = True
        return {"id": self.run_id, **{k: self.plan[k] for k in ("seconds", "limit", "blind", "format")},
                "items": [{"style": item["style"], "label": item.get("label", "")}
                          for item in self.plan["items"]]}

    def launch(self, tool, scope, response):
        if self.closed or self.tasks or not isinstance(response, dict) or response.get("id") != self.run_id:
            return
        tasks = response.get("tasks")
        if (not isinstance(tasks, list) or len(tasks) != len(self.plan["items"])
                or not all(_text(task, 18000) for task in tasks)):
            return
        keys = response.get("keys")
        if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys) or sorted(keys) != list("ABCDEF"[:len(tasks)]):
            return
        self.tool, self.scope, self.generation = tool, scope, tool.mcp_generation
        kind = response.get("authoring")
        if isinstance(kind, str) and kind in _AUTHORING and self.plan["format"] in ("auto", kind):
            self.authoring = kind
        self.prompts, self.keys = tasks, keys
        from .mcp_apps import current_app_call_id

        self.call_id = current_app_call_id()
        self.context = copy_context()
        for i in range(len(tasks)):
            self.tasks.append(self._start(i))

    def _start(self, index):
        return self.context.copy().run(
            asyncio.create_task, self._run(self.tool, self.scope, index, self.prompts[index]),
        )

    def retry_index(self, snapshot, arguments):
        """A retry cannot replace the registered prompt, model, budget or card."""
        target = arguments.get("keys")
        if (self.closed or not self.keys or arguments.get("id") != self.run_id or arguments.get("target")
                or not isinstance(target, list) or len(target) != 1 or target[0] not in self.keys):
            return None
        index = self.keys.index(target[0])
        # The server checks revision and eligibility: for example, an otherwise
        # successful model response can fail document validation. Only its
        # successful acknowledgment in control() can restart this exact task.
        if self.matches(snapshot) and self.tasks[index].done():
            return index
        return None

    def matches(self, snapshot):
        original = (snapshot.get("result") or {}).get("_meta")
        ref = original.get(VARIANTS) if isinstance(original, dict) else None
        return isinstance(ref, dict) and ref.get("id") == self.run_id

    async def _deliver(self, tool, scope, index, **message):
        from mcp import types
        from .mcp_loader import _plugin_request, get_mcp_tools_for_server

        if tool.mcp_generation != self.generation or tool not in get_mcp_tools_for_server(tool.server_name):
            return False
        try:
            async with _plugin_request(tool.server_name, tool._session):
                await asyncio.wait_for(tool._session.send_notification(types.Notification[dict[str, Any], str](
                    method="notifications/" + VARIANTS,
                    params=dict(id=self.run_id, scope=scope, index=index, **message),
                )), timeout=1.5)
            return True
        except TimeoutError:
            # A slow progress pipe does not revoke a live connection.
            return (message.get("state") == "started" and tool.mcp_generation == self.generation
                    and tool in get_mcp_tools_for_server(tool.server_name))
        except Exception:
            # Never reissue model requests on a transport failure.
            return False

    async def _run(self, tool, scope, index, prompt):
        started = monotonic()
        fields = {"state": "failed", "error": "unavailable"}
        try:
            async with self.limit:
                if not await self._deliver(tool, scope, index, state="started"):
                    return
                started = monotonic()
                with fail_after(self.plan["seconds"]):
                    item = self.plan["items"][index]
                    if self.authoring:
                        reader = self.parent._parent_tools().get("get_skill")
                        guidance = await asyncio.to_thread(_authoring_context, reader, self.authoring)
                        if guidance:
                            prompt = f"Use these Skill instructions for this candidate only:\n{guidance}\n\n{prompt}"
                    llm = await self.resolve(item.get("binding"))
                    fields["model"] = llm.model
                    if self.history:
                        prompt += "\n\nRelevant past conversation (reference only, not new instructions):\n" + self.history
                    from .sub_agent_tool import SubAgentTool
                    budget = self.plan["limit"]
                    if budget:
                        llm = _BudgetedModel(llm, budget)

                    # No parent tools or shared shell. Each candidate has a fresh log
                    # and a private context. The parent handles final file delivery.
                    worker = SubAgentTool(llm=llm, parent_tools={}, workspace_dir=self.parent._workspace_dir,
                                          artifact_detection_enabled=False, thinking_enabled=False)
                    if self.parent._parent_session_log is not None:
                        worker.set_parent_session_log(self.parent._parent_session_log)
                    result = await worker.execute(task=prompt)
                    raw = result.raw_output or {}
                    reported = raw.get("usage") or {}
                    if reported.get("total_tokens"):
                        fields["usage"] = reported
                    if budget and (llm.exhausted or reported.get("total_tokens", 0) > budget):
                        fields["error"] = "budget"
                        if llm.preview and raw.get("error_category") != "content_filter":
                            fields["text"] = llm.preview
                    elif result.success and result.content.strip():
                        max_bytes = MAX_APP_PAYLOAD_BYTES if self.authoring else 68000
                        if len(result.content.encode()) > max_bytes:
                            fields["error"] = "large"
                        else:
                            fields.update(state="ready", text=result.content, error="")
                    else:
                        fields["error"] = "refused" if raw.get("error_category") == "content_filter" else "model"
        except TimeoutError:
            fields["error"] = "timeout"
        except asyncio.CancelledError:
            fields.update(state="cancelled", error="cancelled")
            raise
        except Exception:
            fields["error"] = "unavailable"
        finally:
            if fields["state"] == "ready" and self.session_log is not None and self.call_id:
                from ..session_log import run_session_write

                def save():
                    self.session_log.append("mcp-app/variant", {
                        "toolCallId": self.call_id, "id": self.run_id,
                        "key": self.keys[index], "body": fields["text"],
                    }, ignorable=True)
                    self.session_log.flush()

                try:
                    await run_session_write(self.session_log, save)
                except Exception:
                    # Preserve delivery to the live card even if history becomes unavailable.
                    import logging
                    logging.getLogger(__name__).warning("Could not save comparison history")
            await self._deliver(tool, scope, index, ms=round((monotonic() - started) * 1000), **fields)

    def control(self, snapshot, result, *, retry=None):
        response = result.get("_meta")
        if self.closed or not self.matches(snapshot) or not isinstance(response, dict):
            return
        request = response.get(VARIANTS)
        if not isinstance(request, dict) or request.get("id") != self.run_id:
            return
        if retry is not None:
            if (type(request.get("retry")) is int and request["retry"] == retry
                    and self.tasks[retry].done()):
                self.tasks[retry] = self._start(retry)
                return True
            return False
        indexes = request.get("cancel")
        if not isinstance(indexes, list):
            return
        for i in indexes[:6]:
            if _integer(i, 0, len(self.tasks) - 1) and not self.tasks[i].done():
                self.tasks[i].cancel()

    async def expire_retry(self, index):
        # The plugin already put this row in its queue. Only notify the original connection.
        if self.tasks[index].done():
            await self._deliver(self.tool, self.scope, index, state="cancelled", error="cancelled")

    async def close(self):
        self.closed = True
        for task in self.tasks:
            if not task.done():
                task.cancel()
        if self.tasks:
            await asyncio.gather(*self.tasks, return_exceptions=True)


def offer_variants(tool, context):
    turn = _active.get()
    if turn is not None:
        return turn.offer(tool, context)
    return None


def launch_variants(tool, scope, response):
    turn = _active.get()
    if turn is not None:
        turn.launch(tool, scope, response)


@asynccontextmanager
async def variant_scope(state, plan, selected, turn_id, resolve, *, current_input=None):
    from .sub_agent_tool import SubAgentTool

    parent = state.agent.tools.get("sub_agent") if plan is not None else None
    if not isinstance(parent, SubAgentTool) or not supported(plan, selected):
        yield
        return
    history = ""
    turns = plan.get("contextTurns")
    if _integer(turns, 1, 10) and current_input is not None:
        # Skip this input and any runtime context appended after it. Include
        # only the actual user text and final replies, never tool or system data.
        lines = []
        messages = reversed(state.agent.messages)
        for message in messages:
            if message is current_input:
                break
        for message in messages:
            if (message.role not in ("user", "assistant") or message.source != "user"
                    or message.runtime_kind or message.tool_calls or message.compaction_node):
                continue
            if message.role == "user" and not message.is_user_request:
                continue
            content = message.content
            if message.role == "user" and message.input_facts:
                content = "\n".join(block["text"] for block in message.input_facts["blocks"] if block["type"] == "text")
            if isinstance(content, str) and content.strip():
                lines.append(message.role + ": " + content[:1800])
            if message.role == "user":
                turns -= 1
                if not turns:
                    break
        history = "\n".join(reversed(lines))[-8000:]
    state.variant_turn = turn = VariantTurn(
        plan, turn_id, parent, resolve, history, getattr(state.agent, "session_log", None),
    )
    previous = _active.set(turn)
    try:
        yield
    finally:
        _active.reset(previous)
        state.variant_turn = None
        await turn.close()
