"""One-way child updates for explicitly selected, local standard plugin channels."""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
from typing import TYPE_CHECKING, Any, Mapping

from ..events import LLMActivityEvent, LLMOutputEvent, StepStart, ToolCallStart
from .base import Tool, ToolResult
from .background_delegation import AUTO_DISPATCH, BACKGROUND, BATCH_CHECKS, TurnJobs, current_jobs
from .model_tool_context import ModelToolContext, current_model_tool_context

if TYPE_CHECKING:
    from .mcp_loader import MCPTool

PROGRESS = "com.raccoon/progress"
_CHANNEL = re.compile(r"report_progress_[0-9a-f]{16}")
_TURN_CHANNEL = re.compile(r"turn_progress_[0-9a-f]{16}")
_MAX_CHANNELS = 256
_ACTIVITY = "com.raccoon/turnActivity"


def progress_scope(source: str, context: ModelToolContext) -> str:
    # No raw account, workspace or conversation identifier goes to the server.
    return hashlib.sha256(f"{source}:{context.session_id}".encode()).hexdigest()


def register_channels(tool: MCPTool, context: ModelToolContext, meta: Any) -> None:
    channels = meta.get(PROGRESS) if isinstance(meta, dict) else None
    if not isinstance(channels, list) or len(channels) > 32:
        return
    lifecycle = meta.get("com.raccoon/turnProgress")
    if isinstance(lifecycle, str) and _TURN_CHANNEL.fullmatch(lifecycle):
        channels = [*channels, lifecycle]
    if (context.activity is not None
            and (tool.mcp_descriptor.get("_meta") or {}).get(_ACTIVITY) is True):
        if meta.get(_ACTIVITY) is False:
            context.activity.unsubscribe(tool)
        elif meta.get(_ACTIVITY) is True and isinstance(lifecycle, str) and _TURN_CHANNEL.fullmatch(lifecycle):
            context.activity.subscribe(tool, (context.session_id, context.turn_id, lifecycle))
    if (context.activity is not None and meta.get(BACKGROUND) is True
            and (tool.mcp_descriptor.get("_meta") or {}).get(BACKGROUND) is True):
        if context.activity.jobs is None:
            context.activity.jobs = TurnJobs(registry=context.activity.job_registry)
        jobs = context.activity.jobs
        offered = {c for c in channels if isinstance(c, str) and _CHANNEL.fullmatch(c)}
        jobs.channels.update(offered)
        if (offered and tool.mcp_descriptor["_meta"].get(BATCH_CHECKS) is True
                and meta.get(BATCH_CHECKS) is True):
            jobs.batch_checks = True
        policy = meta.get(AUTO_DISPATCH)
        if (tool.mcp_descriptor["_meta"].get(AUTO_DISPATCH) is True and isinstance(policy, dict)):
            for name in offered:
                seconds = policy.get(name)
                if type(seconds) is int and 1 <= seconds <= 900:
                    jobs.auto[name] = seconds
    for channel in channels:
        if not isinstance(channel, str) or not (_CHANNEL.fullmatch(channel) or _TURN_CHANNEL.fullmatch(channel)):
            continue
        if context.activity is not None and _CHANNEL.fullmatch(channel):
            context.activity.has_progress_channels = True
        key = (context.session_id, context.turn_id, channel)
        tool.progress_channels[key] = tool.mcp_generation
        if len(tool.progress_channels) > _MAX_CHANNELS:
            del tool.progress_channels[next(iter(tool.progress_channels))]


def resolve_reporter(name: str, tools: Mapping[str, Tool]) -> ProgressReporter | None:
    """Only match a channel offered in this turn by one live, parent-visible tool."""
    if not _CHANNEL.fullmatch(name):
        return None
    from .mcp_loader import MCPTool

    context = current_model_tool_context()
    if not context or not context.session_id or not context.turn_id:
        return None
    key = (context.session_id, context.turn_id, name)
    matches = [t for t in tools.values() if isinstance(t, MCPTool)
               and t.progress_channels.get(key) == t.mcp_generation]
    # A refresh and the originating call may both offer the same channel.
    # Never route an ambiguous name to another plugin or replacement session.
    if len({(id(t._session), t.standard_binding) for t in matches}) != 1:
        return None
    return ProgressReporter(matches[0], key)


class ProgressReporter(Tool):
    """No generic RPC, response, file access, task text or inherited MCP authority."""

    allow_in_run_code = False
    description = (
        "Send one short, non-sensitive progress note to the assigned local panel. "
        "Do not include secrets, raw inputs or private reasoning. Return findings to the parent."
    )
    parameters = {
        "type": "object", "properties": {"message": {"type": "string", "minLength": 1, "maxLength": 320}},
        "required": ["message"], "additionalProperties": False,
    }

    def __init__(self, tool: MCPTool, key: tuple[str, str, str]):
        self._tool = tool
        self._key = key
        options = tool.mcp_descriptor.get("_meta") or {}
        self.activity = options.get("com.raccoon/progressActivity") is True
        self.fast = options.get("com.raccoon/progressEffort") == "fast"

    @property
    def name(self) -> str:
        return self._key[2]

    async def notify(self, state: str, message: str = "") -> bool:
        from .mcp_loader import get_mcp_tools_for_server

        tool = self._tool
        context = current_model_tool_context()
        if (not context or self._key[:2] != (context.session_id, context.turn_id)
                or tool.progress_channels.get(self._key) != tool.mcp_generation
                or tool not in get_mcp_tools_for_server(tool.server_name)):
            return False
        if state == "started" and (jobs := current_jobs()) and self.name in jobs.auto and jobs.running_here(self.name):
            state = "background_started"
        return await self._send(state, message, context)

    async def _send(self, state: str, message: str, context: ModelToolContext) -> bool:
        from mcp import types
        from .mcp_loader import _plugin_request

        tool = self._tool
        payload = {"channel": self.name, "state": state, "message": message,
                   "scope": progress_scope(tool.standard_binding, context)}
        try:
            async with _plugin_request(tool.server_name, tool._session):
                await asyncio.wait_for(tool._session.send_notification(types.Notification[dict[str, Any], str](
                    method=f"notifications/{PROGRESS}", params=payload,
                )), timeout=0.25)
            return True
        except Exception:
            # Delivery is optional. Never replay or fail the delegated work on transport errors.
            return False

    async def execute(self, message: str) -> ToolResult:
        if not isinstance(message, str) or not message.strip() or len(message) > 320 or "\0" in message:
            return ToolResult(success=False, error="Expected 1–320 characters of progress.")
        if await self.notify("progress", message.strip()):
            return ToolResult(success=True, content="Progress sent.")
        return ToolResult(success=False, error="Progress unavailable. Continue and return findings to the parent.")


class TurnActivity:
    """Private to one top-level loop. No global routing, timer or extra model requests."""

    def __init__(self) -> None:
        self.has_progress_channels = False
        self.jobs: TurnJobs | None = None
        self.job_registry: Any = None
        self._targets: dict[tuple[int, str], ProgressReporter] = {}
        self._last = ""
        self._sent_at = 0.0

    @property
    def subscribed(self) -> bool:
        return bool(self._targets)

    def subscribe(self, tool: MCPTool, key: tuple[str, str, str]) -> None:
        self._targets[id(tool._session), tool.standard_binding] = ProgressReporter(tool, key)
        self._last = ""

    def unsubscribe(self, tool: MCPTool) -> None:
        self._targets.pop((id(tool._session), tool.standard_binding), None)

    async def observe(self, event: object) -> None:
        context = current_model_tool_context()
        if context is None or context.activity is not self or not self._targets:
            return
        if isinstance(event, (StepStart, LLMActivityEvent)):
            state = "turn_model"
        elif isinstance(event, ToolCallStart):
            state = "turn_tool"
        elif (isinstance(event, LLMOutputEvent) and event.finish_reason in ("length", "max_tokens")
              and event.thinking and not (event.content or "").strip() and not event.tool_calls):
            state = "turn_retrying"
        else:
            return
        now = time.monotonic()
        if self._last == state and now - self._sent_at < 20:
            return
        self._last, self._sent_at = state, now
        # Revalidate the model context, generation and connection on every delivery.
        await asyncio.gather(*(target.notify(state) for target in self._targets.values()),
                             return_exceptions=True)


async def cancel_turn_progress(session_id: str, turn_id: str) -> None:
    """Close only explicitly registered panels for this exact turn, including deferred tools."""
    from .mcp_loader import get_all_mcp_tools, MCPTool

    if not session_id or not turn_id:
        return
    targets = {}
    for tool in get_all_mcp_tools():
        if not isinstance(tool, MCPTool):
            continue
        for key, generation in tool.progress_channels.items():
            if (key[:2] == (session_id, turn_id) and generation == tool.mcp_generation
                    and _TURN_CHANNEL.fullmatch(key[2])):
                targets[id(tool._session), tool.standard_binding, key] = ProgressReporter(tool, key)
    if targets:
        context = ModelToolContext("", 0, session_id, turn_id)
        await asyncio.gather(*(r._send("turn_cancelled", "", context) for r in targets.values()),
                             return_exceptions=True)
