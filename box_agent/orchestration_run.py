"""One serial model conversation for the root or one independently owned worker."""
from __future__ import annotations

import logging
from contextlib import contextmanager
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
from .tools.delegations import DELEGATION_TOOL_NAMES, delegation_tools
from .tools.engine.execution import invocation_observer
from .tools.jobs import BackgroundJob, BackgroundJobRegistry
from .tools.permissions import scoped_device_approval_turn
from .tools.sub_agent_capabilities import can_delegate_tool

if TYPE_CHECKING:
    from .orchestration_session import OrchestrationSession

_log = logging.getLogger(__name__)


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
    pending: set[str] = field(default_factory=set)
    ack_body: str | None = None
    registry: BackgroundJobRegistry | None = None
    background: dict[str, tuple[str, BackgroundJob]] = field(default_factory=dict)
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
            self.progress("Executing " + name)

    def _bind_tools(self, context) -> None:
        self.registry = context.job_registry

    def settle_background(self, *, final: bool = False) -> None:
        # Keep the job reference across registry pruning and wait for final settlement.
        for job_id, (name, job) in list(self.background.items()):
            if job.is_active and not final:
                continue
            del self.background[job_id]
            if job.is_active or job.status == "lost":
                self.row.record_incomplete(name)
                continue
            self.row.record_result(name, executed=job.executed, success=job.status == "completed")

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
        if self.role == Role.ORCHESTRATOR:
            names = sorted(self._business_tools(Role.WORKER))
            prompt += "\nWorker available tools: " + (", ".join(names) or "none")
        if self.row:
            prompt += "\nShared workspace: " + str(self.session.workspace)
        messages = [Message(role="system", content=prompt), *history, value]
        self._record(messages)
        return messages

    def _business_tools(self, role: Role) -> dict[str, Tool]:
        from .tools.file.validate_table_tool import ValidateTableTool
        from .tools.publish_artifact_tool import PublishArtifactTool

        tools = {}
        for name, tool in self.session.catalog.items():
            if name in DELEGATION_TOOL_NAMES or name != tool.name:
                continue
            delivery = role == Role.WORKER and (
                (name == "validate_table" and isinstance(tool, ValidateTableTool))
                or (name == "publish_artifact" and isinstance(tool, PublishArtifactTool))
            )
            if delivery or can_delegate_tool(name, tool):
                tools[name] = tool
        return tools

    def tools(self) -> dict[str, Tool]:
        tools = delegation_tools(self)
        if self.row:
            tools.update(self._business_tools(self.role))
        return tools

    @contextmanager
    def _cleanup(self, operation: str):
        try:
            yield
        except Exception:
            self.control.mark_cleanup_failed()
            _log.exception("Failed to %s for %s", operation, self.owner)
        except BaseException:
            self.control.mark_cleanup_failed()
            raise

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
            auto_ack = self.role == Role.ORCHESTRATOR and session.auto_ack_dispatches
            accepted: list[str] | None = None
            bodies: list[str] = []

            def dispatch_ack(step: int) -> str | None:
                # Capture each committed tool step before the next step can compact history.
                message = next((m for m in reversed(messages) if m.role == "assistant" and not m.runtime_kind), None)
                if message:
                    body = message.content
                    if isinstance(body, list):
                        body = "\n".join(b["text"] for b in body if b.get("type") == "text")
                    if body.strip():
                        bodies.append(body)
                if not accepted or self.control.cancelled:
                    return None
                # Only the receipt is new history. The original assistant message
                # already holds any answer accompanying the committed tool batch.
                assistant = messages[-len(accepted) - 1]
                if assistant.role != "assistant" or len(assistant.tool_calls or ()) != len(accepted):
                    return None
                self.ack_body = "\n\n".join(bodies)
                return "; ".join(accepted)

            events = run_agent_loop(
                stop_after_step=dispatch_ack if auto_ack else None,
                _tool_run_context_sink=self._bind_tools if self.row else None,
                llm=llm, messages=messages, tools=tools, workspace_dir=str(session.workspace),
                hooks=session.hooks, plugins=session.plugins,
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
            terminal = False
            with scoped_device_approval_turn(run_id):
                try:
                    async for event in events:
                        if isinstance(event, StepStart):
                            accepted = [] if auto_ack else None
                            self.step = event.step
                            self.progress(f"Model step {self.step}")
                        if self.log and isinstance(event, (StepStart, StepEnd, DoneEvent)):
                            await run_session_write(self.log, self._record, messages, event)
                        if isinstance(event, StepEnd):
                            self.settle_background()
                        if isinstance(event, ToolCallStart):
                            if self.row and event.tool_name not in DELEGATION_TOOL_NAMES:
                                # Preserve request order even when parallel calls finish out of order.
                                self.row.tool_counts(event.tool_name)
                            if event.user_visible:
                                self.pending.add(event.tool_call_id)
                                self.progress("Requested " + event.tool_name)
                        elif isinstance(event, ToolCallResult):
                            name = event.tool_name
                            raw = event.raw_output or {}
                            job_id = event.success and raw.get("job_id")
                            if self.row and job_id and name not in DELEGATION_TOOL_NAMES:
                                job = self.registry.get(job_id) if self.registry and isinstance(job_id, str) else None
                                if job:
                                    self.background[job_id] = name, job
                                else:
                                    self.row.record_incomplete(name)
                                self.progress("Background job started: " + name)
                            elif self.row:
                                self.row.record_result(name, executed=event.executed, success=event.success)
                            if accepted is not None:
                                if (event.executed and event.success and not event.hook_text_modified
                                        and name in ("dispatch_worker", "resume_worker")
                                        and raw.get("dispatch_id") and raw.get("worker_id") and raw.get("title")):
                                    accepted.append(f"[{raw['dispatch_id']} · {raw['worker_id']}] {raw['title']}")
                                else:
                                    accepted = None
                            if event.tool_call_id not in self.pending:
                                continue
                            self.pending.remove(event.tool_call_id)
                            if job_id:
                                continue
                            if event.executed:
                                self.progress(("Returned " if event.success else "Failed ") + name)
                                if self.row and event.success and name in ("validate_table", "publish_artifact"):
                                    await session.receipt(self, name, event)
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
                            terminal = True
                            success = event.stop_reason == StopReason.END_TURN
                            text = event.final_content
                            if self.ack_body and success:
                                text = self.ack_body + "\n\n" + text
                            result = ToolResult(success=success, content=text,
                                                error=None if success else result.error or event.stop_reason.value)
                except BaseException:
                    # Iterating past Done also disposes the run's plugins.
                    if terminal:
                        self.control.mark_cleanup_failed()
                    raise
                finally:
                    with self._cleanup("close event stream"):
                        await events.aclose()
            if not self.log:
                session.histories[self.owner] = messages[1:]
            return result
        finally:
            invocation_observer.reset(token)
            if broker:
                with self._cleanup("retire approvals"):
                    session.retire_approvals(self.row.dispatch_id)
                with self._cleanup("close permission broker"):
                    await broker.aclose()
            if self.row and self.log:
                with self._cleanup("close worker log"):
                    await run_session_write(self.log, self.log.close)
            if sandbox:
                with self._cleanup("shut down sandbox"):
                    await sandbox.shutdown_owned_sessions()

