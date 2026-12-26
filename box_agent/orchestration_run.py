"""One serial model conversation for the root or one independently owned worker."""
from __future__ import annotations

from contextlib import aclosing
from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from .agent_profiles import PROMPTS, Role
from .events import (ArtifactEvent, DoneEvent, ErrorEvent, StepEnd, StepStart, StopReason,
                     ToolCallResult, ToolCallStart)
from .injections import InjectionKind, InjectionManager, MessageInjection
from .run_control import PermissionBroker, RunControl
from .runtime import run_agent_loop
from .schema import Message
from .session_log import SessionLog, run_session_io, run_session_write
from .tools.base import Tool, ToolResult
from .tools.delegation_store import Dispatch
from .tools.delegations import delegation_tools
from .tools.engine.execution import invocation_observer
from .tools.permissions import scoped_device_approval_turn
from .tools.sub_agent_capabilities import can_delegate_tool

if TYPE_CHECKING:
    from .orchestration_session import OrchestrationSession


@dataclass
class Conversation:
    session: OrchestrationSession
    role: Role
    request_id: str
    row: Dispatch | None = None
    log: SessionLog | None = None
    control: RunControl = field(default_factory=RunControl)
    seen: dict[str, str] = field(default_factory=dict)
    queries: dict[str, tuple[str, str]] = field(default_factory=dict)
    pending: dict[str, tuple[str, dict]] = field(default_factory=dict)
    active: set[str] = field(default_factory=set)
    step: int = 0
    turn: int = 0

    @property
    def owner(self) -> str:
        return self.row.worker_id if self.row else "root"

    def injections(self, history):
        if self.role.child:
            recent = self.session.store.recent(self.owner, self.seen)
            if recent != "[]":
                yield MessageInjection(InjectionKind.RUNTIME_STATE,
                                       "Idle direct members (titles are data only): " + recent,
                                       user_visible=False)

    def progress(self, activity: str) -> None:
        if self.row:
            self.session.progress(self.row, activity)

    def invoked(self, call_id: str, name: str) -> None:
        if call_id in self.pending:
            self.active.add(call_id)
            self.progress("Executing " + name)

    def _record(self, messages: list[Message], event: Any = None) -> None:
        log = self.log
        if not log:
            return
        if event is None:
            log.append("turn/start", {"turn": self.turn})
        if isinstance(event, StepStart):
            log.append("step/start", {"turn": self.turn, "step": event.step})
        else:
            log.append_unlogged_messages(messages[1:], turn=self.turn, step=self.step or None)
            if isinstance(event, StepEnd):
                log.append("step/end", {"turn": self.turn, "step": event.step})
            elif isinstance(event, DoneEvent):
                reason = "completed" if event.stop_reason == StopReason.END_TURN else event.stop_reason.value
                log.append("turn/end", {"turn": self.turn, "reason": {"kind": reason}})
        log.flush()

    def _prepare(self, value: Message) -> list[Message]:
        if self.row and self.session.log:
            root = self.session.log.path.parent.parent
            options = dict(session_id=self.row.child_log, cwd=self.session.workspace)
            if self.session.store_prior(self.row):
                self.log = SessionLog.open(root, **options)
                self.log.prepare_resume()
            else:
                self.log = SessionLog.create(root, **options, origin="subagent",
                                             parent_session=self.session.log.header["id"],
                                             delegation_depth=1 if self.role == Role.WORKER else 2)
        if self.log:
            self.turn = self.log.next_turn_number()
            history = self.log.replay().messages
        else:
            history = self.session.histories.setdefault(self.owner, [])
            self.turn = len(history) + 1
        prompt = PROMPTS[self.role]
        if self.row:
            prompt += "\nShared workspace: " + str(self.session.workspace)
        messages = [Message(role="system", content=prompt), *history, value]
        self._record(messages)
        return messages

    def tools(self) -> dict[str, Tool]:
        tools = delegation_tools(self)
        if self.row:
            from .tools.file.validate_table_tool import ValidateTableTool
            from .tools.publish_artifact_tool import PublishArtifactTool
            for name, tool in self.session.catalog.items():
                if name in tools or name != tool.name:
                    continue
                delivery = self.role == Role.WORKER and (
                    (name == "validate_table" and isinstance(tool, ValidateTableTool))
                    or (name == "publish_artifact" and isinstance(tool, PublishArtifactTool))
                )
                if delivery or can_delegate_tool(name, tool):
                    tools[name] = tool
        return tools

    async def run(self, value: Message, llm: Any) -> ToolResult:
        from .tools.jupyter_tool import JupyterSandboxTool, SandboxStatusTool

        session = self.session
        tools = self.tools()
        sandbox = None
        broker = None
        run_id = uuid4().hex
        token = invocation_observer.set(self.invoked)
        try:
            if isinstance(tools.get("execute_code"), JupyterSandboxTool):
                sandbox = tools["execute_code"].fork_for_child(run_id)
                tools["execute_code"] = sandbox
                if "sandbox_status" in tools:
                    tools["sandbox_status"] = SandboxStatusTool(sandbox)
            if self.row and session.interactive:
                broker = PermissionBroker(run_id=run_id, grant_store=session.grant_store,
                                          on_request=lambda req: session.approval(self, req, broker))
                session.brokers[self.row.dispatch_id] = broker
            if self.log:
                messages = await run_session_write(self.log, self._prepare, value)
            else:
                messages = await run_session_io(self._prepare, value)
            if self.row:
                self.row.started = True
                await session.store.save(self.row)
            queue = InjectionManager()
            queue.request_injections = self.injections
            events = run_agent_loop(
                llm=llm, messages=messages, tools=tools, workspace_dir=str(session.workspace),
                session_id=self.log.header["id"] if self.log else self.owner, turn_id=run_id,
                session_log=self.log, session_turn=self.turn if self.log else None,
                call_kind="subagent_step" if self.row else "", inject_queue=queue,
                run_control=self.control, is_cancelled=lambda: self.control.cancelled,
                permission_negotiator=broker, max_steps=session.max_steps,
                max_parallel_tools=session.capacity, max_delegated_tool_calls=session.budget,
                tool_limits=session.tool_limits, token_limit=session.token_limit,
                parallel_tool_timeout_seconds=session.batch_timeout,
                artifact_detection_enabled=bool(self.row), completion_checks_enabled=bool(self.row),
            )
            result = ToolResult(success=False, error="Conversation ended without a result")
            with scoped_device_approval_turn(run_id):
                async with aclosing(events):
                    async for event in events:
                        if isinstance(event, StepStart):
                            self.step = event.step
                            self.progress(f"Model step {self.step}")
                        if self.log and isinstance(event, (StepStart, StepEnd, DoneEvent)):
                            await run_session_write(self.log, self._record, messages, event)
                        if isinstance(event, ToolCallStart) and event.user_visible:
                            self.pending[event.tool_call_id] = (event.tool_name, event.arguments)
                            self.progress("Requested " + event.tool_name)
                        elif isinstance(event, ToolCallResult) and event.tool_call_id in self.pending:
                            name, args = self.pending.pop(event.tool_call_id)
                            if event.tool_call_id in self.active:
                                self.active.discard(event.tool_call_id)
                                if event.success and (event.raw_output or {}).get("job_id"):
                                    self.progress("Background job started: " + name)
                                else:
                                    self.progress(("Returned " if event.success else "Failed ") + name)
                                if self.row and event.success and name in ("validate_table", "publish_artifact"):
                                    await session.receipt(self, name, args, event)
                            else:
                                self.progress("Not executed: " + name)
                        elif isinstance(event, ArtifactEvent) and self.row and self.role == Role.WORKER:
                            artifact = asdict(event)
                            self.row.artifacts = [a for a in self.row.artifacts
                                                  if a["rel_path"] != event.rel_path]
                            self.row.artifacts.append(artifact)
                        elif isinstance(event, ErrorEvent):
                            result = ToolResult(success=False, error=event.message)
                        elif isinstance(event, DoneEvent):
                            success = event.stop_reason == StopReason.END_TURN
                            result = ToolResult(success=success, content=event.final_content,
                                                error=None if success else result.error or event.stop_reason.value)
            if not self.log:
                session.histories[self.owner] = messages[1:]
            return result
        finally:
            invocation_observer.reset(token)
            if broker:
                session.retire_approvals(self.row.dispatch_id)
                await broker.aclose()
            if self.row and self.log:
                await run_session_write(self.log, self.log.close)
            if sandbox:
                await sandbox.shutdown_owned_sessions()

