"""Thin browser ports for the shared Box-Agent kernel."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing
from typing import Any

from box_agent.events import (
    ContentEvent, DoneEvent, ErrorEvent, StopReason, ToolCallResult, ToolCallStart,
)
from box_agent.hooks import HookManager
from box_agent.kernel.loop import AgentLoopKernel
from box_agent.kernel.ports import KernelServices
from box_agent.kernel.tool_messages import session_log_messages
from box_agent.run_control import RunControl
from box_agent.schema import Message, StreamEvent
from box_agent.tools.base import Tool, ToolInvocationContext, ToolResult
from box_agent.tools.execution_result_tool import EXECUTION_RESULT_TOOL_NAME, ReportExecutionResultTool
from box_agent.tools.request_user_decision_tool import RequestUserDecisionTool


if __package__:
    from .browser_permissions import BrowserPermissions
else:
    from browser_permissions import BrowserPermissions


class HostTool(Tool):
    """Keep kernel argument validation and delegate the operation to the local host."""

    uses_invocation_context = True

    def __init__(self, session: BrowserSession, spec: dict) -> None:
        self.session = session
        self.spec = spec
        self.aliases = tuple(spec.get("aliases", ()))
        self.ends_turn_on_success = spec.get("endsTurnOnSuccess", False)

    def ends_turn_after_success(self, result: ToolResult) -> bool:
        if self.name == "request_user_decision":
            return RequestUserDecisionTool().ends_turn_after_success(result)
        return super().ends_turn_after_success(result)

    @property
    def name(self) -> str:
        return self.spec["name"]

    @property
    def description(self) -> str:
        return self.spec["description"]

    @property
    def parameters(self) -> dict:
        return self.spec["parameters"]

    async def _invoke_validated(
        self, arguments: dict[str, Any], *, context: ToolInvocationContext | None,
    ) -> ToolResult:
        if not context or not context.parent_tool_call_id:
            return ToolResult(success=False, error="缺少工具调用标识，未执行。")
        call_id = context.parent_tool_call_id
        if self.name == "sub_agent":
            if __package__:
                from .browser_child import run_child
            else:
                from browser_child import run_child
            return await run_child(self.session, arguments, context)
        try:
            targets = await self.session.permissions.authorize(self.session, self.spec, arguments)
            if self.session.control.cancelled:
                return ToolResult(success=False, error="任务已停止。")
            async for row in self.session.request(
                "tool", id=call_id, name=self.name, arguments=arguments, targets=targets,
            ):
                if row.get("type") == "result":
                    result = ToolResult.model_validate(row["result"])
                    if result.success and self.ends_turn_after_success(result):
                        # Browser conversations accept the answer on the next user turn.
                        # Keep the actual question and options in the restored context.
                        question = (result.raw_output or {}).get("question")
                        if self.name == "request_user_input" and question:
                            result.content = question
                        self.session.question = result.content
                        result.model_context = result.content
                    return result
        except (RuntimeError, ValueError) as exc:
            return ToolResult(success=False, error=str(exc))
        self.session.unconfirmed.add(call_id)
        return ToolResult(success=False, error="工具连接中断，执行结果未知。请先核实状态，避免重复写入。")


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
        self.messages = [Message(role="system", content="")]
        self.restore(info["messages"])

    def restore(self, messages: list[dict]) -> None:
        history = [Message.model_validate(row) for row in messages]
        if any(message.role not in ("user", "assistant", "tool") for message in history):
            raise ValueError("会话包含不支持的消息类型。")
        self.messages[1:] = history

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
        # A provider request can have runtime-only overlays. Persist the kernel's
        # conversation, including tool call IDs and the origin of user messages.
        history = []
        for message in session_log_messages(self.messages):
            row = message.model_dump(mode="json", exclude_none=True, exclude={"thinking"})
            if message.role == "user":
                row["source"] = message.source
            history.append(row)
        snapshot = {
            "turnId": self.turn_id, "status": status, "messages": history, "tools": self.results, **fields,
        }
        try:
            reply = json.loads(await self.persist(json.dumps(snapshot, ensure_ascii=False)))
            if "error" in reply:
                raise SaveError(reply["error"])
            if "messages" in reply:
                self.restore(reply["messages"])
        except SaveError:
            raise
        except Exception as exc:
            raise SaveError("HISTORY_UNAVAILABLE") from exc

    async def generate_stream(
        self, messages: list[Message], tools: list | None = None, **kwargs: Any,
    ) -> AsyncIterator[StreamEvent]:
        wire = [message.model_dump(mode="json") for message in messages]
        async for row in self.request("model", messages=wire, toolNames=[t.name for t in tools or ()]):
            if row.get("type") == "thinking_summary":
                self.emit("thinking", delta=row.get("delta", ""))
            else:
                yield StreamEvent.model_validate(row)

    async def prepare(self) -> None:
        self.tools = {}
        self.question = ""
        async for prepared in self.request("prepare"):
            self.messages[0] = Message(role="system", content=self.permissions.system_prompt(prepared))
            for spec in prepared["tools"]:
                name = spec["name"]
                # The execution review and completion gates live inside the parent kernel.
                self.tools[name] = (
                    ReportExecutionResultTool() if name == EXECUTION_RESULT_TOOL_NAME
                    else HostTool(self, spec)
                )
            return
        if not self.control.cancelled:
            raise RuntimeError("本机工具准备失败，请检查服务。")

    def stop(self) -> None:
        self.control.request_cancel()
        self.permissions.cancel()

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
        self.messages.append(Message(role="user", content=text))
        partial = []
        try:
            await self.save("start")
            self.emit("saved", sessionId=self.session_id)
            try:
                event = await self.run(partial)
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
        except SaveError as exc:
            self.save_error = str(exc)
            self.emit("error", code=self.save_error, reload=True, message="浏览器未确认保存，请重新打开会话并核对结果。")

    async def run(self, partial: list[str]) -> DoneEvent:
        if not self.control.cancelled:
            try:
                await self.prepare()
            except RuntimeError as exc:
                return DoneEvent(StopReason.ERROR, str(exc))
        if self.control.cancelled:
            return DoneEvent(StopReason.CANCELLED, "")
        services = KernelServices(
            llm=self, summary_llm=None, permission_gateway=None, memory_lookup=None,
            memory_extraction=None, memory_promotion=None, session_store=None,
            hook_bus=HookManager(), tool_catalog=self.tools, tool_exposure=None,
            tool_result_store=None,
        )
        kernel = AgentLoopKernel(
            _services=services, messages=self.messages, turn_id=self.turn_id,
            session_id=self.session_id, run_control=self.control,
            thinking_enabled=self.settings.get("thinkingEnabled") is True,
        )
        failure = None
        async with aclosing(kernel.run()) as events:
            async for event in events:
                if isinstance(event, ContentEvent):
                    partial.append(event.content)
                    self.emit("text", delta=event.content)
                elif isinstance(event, ToolCallStart):
                    self.results.append({"id": event.tool_call_id, "name": event.tool_name, "status": "unknown"})
                    await self.save("progress", content="".join(partial))
                    self.emit("tool", id=event.tool_call_id, name=event.tool_name, status="start")
                elif isinstance(event, ToolCallResult):
                    result = next(item for item in reversed(self.results) if item["id"] == event.tool_call_id)
                    uncertain = self.control.cancelled or event.tool_call_id in self.unconfirmed
                    if event.success or not uncertain:
                        result.update(status="ok" if event.success else "error", output=event.error or event.content)
                    await self.save("progress", content="".join(partial))
                    self.emit("tool", id=event.tool_call_id, name=event.tool_name,
                              status="ok" if event.success else "error", output=event.error or event.content)
                elif isinstance(event, ErrorEvent) and event.is_fatal:
                    failure = event.message
                elif isinstance(event, DoneEvent):
                    if event.stop_reason == StopReason.WAITING_FOR_USER and self.question:
                        return DoneEvent(event.stop_reason, self.question)
                    return DoneEvent(event.stop_reason, failure or event.final_content)
        raise RuntimeError("未收到内核结束事件。")
