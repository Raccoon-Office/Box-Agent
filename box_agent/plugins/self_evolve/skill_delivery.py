"""Run-scoped adapters for native Skill verification and tool-message delivery."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

from box_agent.context_input import DefaultContextEngine
from box_agent.schema import Message
from box_agent.skill_dependencies import SkillDependencyError
from box_agent.tools.engine.engine import DefaultToolEngine
from box_agent.tools.skill_recovery import SkillRecoveryGate
from box_agent.tools.skill_tool import GetSkillTool

from .history import recorded_section

if TYPE_CHECKING:
    from box_agent.events import ToolCallResult
    from box_agent.kernel.hook_types import HookContext, ResultText, ResultTextResolution
    from box_agent.kernel.ports import KernelServices
    from box_agent.skill_context import ReferenceProjection, SkillReferenceContext
    from box_agent.tools.engine.call_contracts import ToolCallRecord, ToolExecutionOptions, ToolRunContext

    from .operation_context import OperationContext


class SkillPages:
    """Give native Skill operations source-only pages and retain ordinary conversation text."""

    def __init__(self, references: SkillReferenceContext, sections: dict) -> None:
        self.references, self.sections = references, sections

    def __getattr__(self, name):
        return getattr(self.references, name)

    def split(self, messages: list[Message], *, for_request: bool = False) -> tuple[list[Message], list[str]]:
        pages, tails = [], []
        revisions = {}
        for message in messages:
            if message.role == 'tool':
                text = recorded_section(message, self.sections)
                if text:
                    message = message.model_copy(update={'content': message.content[:-len(text)]})
                    if for_request:
                        section = self.sections[message.tool_call_id]
                        name = section['skill']
                        if name not in revisions:
                            try:
                                revisions[name] = self.references.runtime.resolve_reference(name).revision
                            except SkillDependencyError:
                                revisions[name] = None
                        if not section['revision'] or section['revision'] != revisions[name]:
                            text = ''
                tails.append(text)
            pages.append(message)
        return pages, tails

    @staticmethod
    def join(messages: list[Message], tails: list[str]) -> list[Message]:
        # Native projection and restoration preserve tool-message order, even when adding runtime messages.
        sections = iter(tails)
        joined = []
        for message in messages:
            if message.role == 'tool' and (text := next(sections)):
                message = message.model_copy(update={'content': message.content + text})
            joined.append(message)
        return joined

    def bind_recovery(self, gate: SkillRecoveryGate) -> None:
        # The native gate checks live history directly, independently of prepare_request.
        missing = gate.missing

        def missing_pages():
            context = gate.context
            messages = context.resume_scope if isinstance(context.resume_scope, list) else context.messages
            pages, _ = self.split(messages)
            gate.context = replace(context, resume_scope=pages)
            try:
                return missing()
            finally:
                gate.context = context

        gate.missing = missing_pages

    @property
    def _messages(self):
        return self.references._messages

    @_messages.setter
    def _messages(self, messages):
        self.references._messages = self.split(messages)[0]

    def source_names(self, messages: list[Message]) -> tuple[str, ...]:
        return self.references.source_names(self.split(messages)[0])

    def bind_history(self, messages: list[Message]) -> None:
        self.references.bind_history(self.split(messages)[0])

    def prepare_request(self, messages: list[Message], **kwargs) -> ReferenceProjection:
        pages, tails = self.split(messages, for_request=True)
        projection = self.references.prepare_request(pages, **kwargs)
        return replace(projection, messages=self.join(projection.messages, tails))

    def compaction_source(self, messages: list[Message]) -> list[Message]:
        pages, tails = self.split(messages, for_request=True)
        return self.join(self.references.compaction_source(pages), tails)

    def compact_history(self, original: list[Message], compacted: list[Message], **kwargs) -> list[Message]:
        pages, surviving = self.split(compacted)
        remaining_tokens = kwargs.get("budget_tokens")
        if callable(remaining_tokens) and any(surviving):
            # Retained experience also consumes space in the rebuilt conversation.
            kwargs["budget_tokens"] = lambda rebuilt: remaining_tokens(self.join(rebuilt, surviving))
        restored = self.references.compact_history(self.split(original)[0], pages, **kwargs)
        return self.join(restored, surviving)


class SkillResultHooks:
    """Consult recall after native result hooks and project only the committed model message."""

    def __init__(self, context: ToolRunContext, operations: OperationContext) -> None:
        self.context, self.operations = context, operations
        self.calls = {}
        self.projected = {}
        self.observe = context.hook_dispatch.observe
        self.before_tool = context.hook_dispatch.before_tool

    def record_call(self, call: ToolCallRecord, step: int) -> None:
        self.context.record_call(call, step)
        if isinstance(call.target, GetSkillTool):
            self.calls[call.call_id] = call

    async def after_tool(self, hook: HookContext, text: ResultText) -> ResultTextResolution:
        resolution = await self.context.hook_dispatch.after_tool(hook, text)
        call = self.calls.pop(hook.tool_call_id, None)
        if call is not None and call.executed and call.execution_result.success and not resolution.modified:
            result = call.execution_result
            projected = await self.operations.project_tool_result(call, result)
            if projected is not None:
                self.projected[call.call_id] = result.model_context, projected
        return resolution

    def commit_result(self, message: Message, event: ToolCallResult, step: int) -> None:
        projected = self.projected.pop(message.tool_call_id, None)
        if projected is not None and event.success and message.content == projected[0]:
            message = message.model_copy(update={'content': projected[1]})
        self.context.commit_result(message, event, step)


class SkillDeliveryEngine:
    def __init__(self, services: KernelServices, operations: OperationContext) -> None:
        self.engine = services.tool_engine
        if self.engine is None:
            self.engine = DefaultToolEngine(tools=services.tool_catalog, tool_exposure=services.tool_exposure,
                                            tool_result_store=services.tool_result_store)
        self.operations = operations
        self.prepare_tools = self.engine.prepare_tools
        self.budget_guidance = self.engine.budget_guidance
        self.execute_calls = self.engine.execute_calls
        self.aclose = self.engine.aclose

    def configure_run(self, context: ToolRunContext, options: ToolExecutionOptions) -> None:
        owner = getattr(context.skill_reader, '__self__', None)
        if isinstance(owner, DefaultContextEngine):
            pages = SkillPages(owner.references, self.operations.tool_sections)
            owner.references = pages
            for gate in context.completion_gates.values():
                if isinstance(gate, SkillRecoveryGate):
                    pages.bind_recovery(gate)
        hooks = SkillResultHooks(context, self.operations)
        self.engine.configure_run(replace(context, record_call=hooks.record_call, hook_dispatch=hooks,
                                          commit_result=hooks.commit_result), options)
