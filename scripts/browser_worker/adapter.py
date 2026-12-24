"""Thin browser ports for the shared Box-Agent kernel."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, aclosing
from typing import Any

from box_agent.events import (
    ContentEvent, DoneEvent, ErrorEvent, StopReason, ToolCallResult, ToolCallStart,
)
from box_agent.agent_service import AgentService
from box_agent.api import RunRequest, UserInput
from box_agent.input_preparation import prepare_user_input
from box_agent.run_control import RunControl
from box_agent.schema import Message
from box_agent.tools.base import Tool
from box_agent.tools.skill_preload import web_search_total_limit_for_active_skills
from box_agent.turn_runtime import sync_skill_cache_fingerprint_context

if __package__:
    from .browser_permissions import BrowserPermissions
    from .browser_session import WorkerSession, open_browser_session
else:
    from browser_permissions import BrowserPermissions
    from browser_session import WorkerSession, open_browser_session


class SaveError(Exception):
    """A failed or ambiguous write requires a fresh Session Log projection."""


class BrowserSession:
    """Run the kernel over one workspace-scoped browser conversation."""

    def __init__(
        self, config: str, stream: Callable, send: Callable, persist: Callable[[str], Awaitable[str]],
        permissions: BrowserPermissions | None = None,
    ) -> None:
        info = json.loads(config)
        self.permissions = permissions or BrowserPermissions()
        self.workspace = info["workspace"]
        self.session_id = info["sessionId"]
        self.persist = persist
        self.save_error = ""
        self.tools: dict[str, Tool] = {}
        self.settings: dict = {}
        self.question = ""
        self.stream = stream
        self.send = send
        self.turn_id = ""
        self.control = RunControl()
        self.results: list[dict] = []
        self.unconfirmed: set[str] = set()
        self.active: WorkerSession | None = None
        self._resources = AsyncExitStack()
        self._binding = None
        self.prepared: dict = {}
        self.history: list[dict] = []
        self.restore(info["messages"])

    def restore(self, messages: list[dict]) -> None:
        history = [Message.model_validate(row) for row in messages]
        if any(message.role not in ("user", "assistant", "tool") for message in history):
            raise ValueError("会话包含不支持的消息类型。")
        self.history = messages

    def emit(self, kind: str, **fields: Any) -> None:
        self.send(json.dumps({"type": kind, "turnId": self.turn_id, **fields}))

    async def request(self, endpoint: str, **payload: Any) -> AsyncIterator[dict]:
        body = json.dumps({
            "sessionId": self.session_id, "turnId": self.turn_id,
            "workspace": self.workspace, **self.settings, **payload,
        }, ensure_ascii=False)
        async for line in self.stream(endpoint, body):
            row = json.loads(line)
            if "error" in row:
                raise RuntimeError(row["error"])
            yield row

    async def resolve_paths(self, operands: list[str]) -> list[dict]:
        body = json.dumps({"workspace": self.workspace, "paths": operands}, ensure_ascii=False)
        async for line in self.stream("paths", body):
            data = json.loads(line)
            rows = data.get("paths")
            if isinstance(rows, list) and len(rows) == len(operands) and all(
                isinstance(row, dict) and isinstance(row.get("path"), str)
                and isinstance(row.get("isDirectory"), bool) for row in rows
            ):
                return rows
            break
        raise RuntimeError("无法确认本机工具的目标路径，未执行。")

    async def save(self, status: str, **fields: str) -> None:
        # The Worker snapshots the native log and assets with this UI projection.
        # Preserve the previous rows verbatim even if the model surface compacts.
        log = self.active.agent.session_log
        log.flush()
        history = self.history.copy()
        for seq, message, _ in log.history_messages():
            if seq < self.turn_start:
                continue
            row = message.model_dump(mode="json", exclude_none=True, exclude={"thinking"})
            if message.role == "user":
                row["source"] = message.source
            history.append(row)
            if status == "start":
                # The IndexedDB turn header owns exactly the submitted input.
                # Runtime messages materialized with it follow on the next save.
                break
        snapshot = {
            "turnId": self.turn_id, "status": status, "messages": history, "tools": self.results, **fields,
        }
        try:
            reply = json.loads(await self.persist(json.dumps(snapshot, ensure_ascii=False)))
            if "error" in reply:
                raise SaveError(reply["error"])
            if status in {"done", "error", "cancelled"}:
                self.restore(reply.get("messages", history))
        except SaveError:
            raise
        except Exception as exc:
            raise SaveError("HISTORY_UNAVAILABLE") from exc

    def stop(self) -> None:
        self.control.request_cancel()
        if self.active:
            self.active.request_cancel()
        self.permissions.cancel()

    async def aclose(self) -> None:
        self.active = None
        self._binding = None
        await self._resources.aclose()

    async def bind(self) -> WorkerSession:
        # Preserve the live tool references, token calibration and plugins for
        # this conversation. A changed catalog or mode requires fresh bindings.
        binding = (self.prepared, self.settings, self.permissions.mode)
        if (self.active is None or binding != self._binding
                or self.active.grant_store is not self.permissions.grants):
            await self.aclose()
            self.active = await self._resources.enter_async_context(open_browser_session(self))
            self._binding = binding
        else:
            self.permissions.engine = self.active.permission_engine
            self.active.cancelled = self.control.cancelled
            self.active.session_llm.set_request_context(turn_id=self.turn_id)
            self.active.summary_llm.set_request_context(turn_id=self.turn_id)
        return self.active

    async def prompt(self, turn_id: str, text: str, settings: str) -> None:
        self.turn_id = turn_id
        values = json.loads(settings)
        self.permissions.begin(self, values.get("permissionMode", "default"))
        self.settings = {
            key: values[key] for key in (
                "model", "raccoonThinkingLevel", "reasoningEffort", "thinkingEnabled",
            ) if key in values
        }
        self.model = self.settings.get("model", "")
        if self.save_error:
            self.emit("error", code=self.save_error, message="请重新打开会话，再继续对话。", reload=True)
            return
        self.control = RunControl()
        self.results = []
        self.unconfirmed.clear()
        self.tools = {}
        self.question = ""
        self.prepared = {"tools": []}
        failure = "本机工具准备失败，请检查服务。"
        try:
            async for facts in self.request("prepare"):
                self.prepared = facts
                failure = ""
                break
        except RuntimeError as exc:
            failure = str(exc)
        try:
            session = await self.bind()
            self.turn_start = session.agent.session_log.event_count
            value = UserInput.text(text, input_id=turn_id)
            facts, images = prepare_user_input(
                value, session.agent.workspace_dir, session.permission_engine,
                attachment_grants=session.grant_store, allow_full_access=self.permissions.mode != "default",
            )
            facts["policy"]["turn_hints"] = True
            await session.add_user_input(value, input_facts=facts, image_content=images)
            if not failure:
                self.tools = session.agent.tools
            await self.drive_turn(text, failure)
        except SaveError as exc:
            self.save_error = str(exc)
            self.emit("error", code=self.save_error, reload=True, message="浏览器未确认保存，请重新打开会话并核对结果。")
        finally:
            if self.save_error or failure:
                await self.aclose()

    async def drive_turn(self, text: str, failure: str) -> None:
        await self.save("start")
        self.emit("saved", sessionId=self.session_id)
        partial = []
        if self.control.cancelled:
            event = DoneEvent(StopReason.CANCELLED, "")
        elif failure:
            event = DoneEvent(StopReason.ERROR, failure)
        else:
            try:
                event = await self.run(text, partial)
            except SaveError:
                raise
            except Exception:
                event = DoneEvent(StopReason.ERROR, "本地 Python 运行时执行失败。")
        if event.stop_reason == StopReason.ERROR:
            await self.save("error", error=event.final_content, content="".join(partial))
            self.emit("error", message=event.final_content)
        else:
            cancelled = event.stop_reason == StopReason.CANCELLED
            content = "".join(partial) if cancelled else event.final_content
            await self.save("cancelled" if cancelled else "done", content=content)
            self.emit("done", content=content, cancelled=cancelled)

    async def run(self, text: str, partial: list[str]) -> DoneEvent:
        session = self.active
        if session.skill_selector:
            session.agent.update_skill_catalog(session.skill_selector, text)
        matched = session.skill_selector.matched_skill_names if session.skill_selector else ()
        sync_skill_cache_fingerprint_context(
            session.agent.cache_fingerprint_context, matched_skill_names=matched,
            preloaded_skill_names=session.preloaded_skill_names,
        )
        options = session.run_handle.build_run_options(
            session_id=self.session_id, turn_id=self.turn_id, memory_turn_id=self.turn_id,
            current_turn_text=text, logger=None, permission_negotiator=self.permissions,
            user_stop_requested=lambda: self.control.cancelled,
            web_search_total_limit=web_search_total_limit_for_active_skills(
                matched,
                tuple(sorted(session.explicitly_allowed_skill_names)),
                tool_limits=session.config.tool_limits, execution_profile=session.execution_profile,
            ),
        )
        failure = None
        handle = await AgentService().start(
            RunRequest(run_id=self.turn_id, session_id=self.session_id),
            session=session, options=options, control=self.control,
        )
        terminal = None
        async with aclosing(handle.events()) as events:
            async for envelope in events:
                event = envelope.payload
                if isinstance(event, ContentEvent):
                    partial.append(event.content)
                    self.emit("text", delta=event.content)
                elif isinstance(event, ToolCallStart):
                    self.results.append({"id": event.tool_call_id, "name": event.tool_name, "status": "unknown"})
                    await self.save("progress", content="".join(partial))
                    session.checkpoint.set()
                    self.emit("tool", id=event.tool_call_id, name=event.tool_name, status="start")
                elif isinstance(event, ToolCallResult):
                    payload = event.raw_output or {}
                    if event.success and payload.get("type") == "user_input_request":
                        self.question = payload["question"]
                    elif event.success and payload.get("type") == "user_decision_request":
                        self.question = event.content
                    result = next(item for item in reversed(self.results) if item["id"] == event.tool_call_id)
                    uncertain = self.control.cancelled or event.tool_call_id in self.unconfirmed
                    if event.success or not uncertain:
                        result.update(status="ok" if event.success else "error", output=event.error or event.content)
                    await self.save("progress", content="".join(partial))
                    session.checkpoint.set()
                    self.emit("tool", id=event.tool_call_id, name=event.tool_name,
                              status="ok" if event.success else "error", output=event.error or event.content)
                elif isinstance(event, ErrorEvent) and event.is_fatal:
                    failure = event.message
                elif isinstance(event, DoneEvent):
                    if event.stop_reason == StopReason.WAITING_FOR_USER and self.question:
                        terminal = DoneEvent(event.stop_reason, self.question)
                    else:
                        terminal = DoneEvent(event.stop_reason, failure or event.final_content)
        if terminal:
            return terminal
        raise RuntimeError("未收到内核结束事件。")
