"""Run-scoped assembly of model input over borrowed session capabilities."""

from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
from dataclasses import dataclass, replace
from contextlib import nullcontext
from datetime import date
from pathlib import Path
import inspect
import logging
from time import perf_counter
from typing import Any, Callable

from .kernel.context_engine import (
    ContextTokenCalibration,
    context_text_counter,
    request_input_tokens, skill_reference_budget_chars,
)
from .kernel.context_types import ContextCompactionState, InitialContextTransition, project_ordered_history
from .schema import Message
from .session_log import run_on_session_loop, run_session_write
from .llm.capabilities import bound_context_token_limit
from .connector_context import restore_connector_status
from .input_context import project_user_message, requires_input_contract, without_unavailable_images
from .skill_context import (
    SkillReferenceContext, effective_system_prompt, project_legacy_system, verified_system_suffixes,
)
from .tools.base import ToolResult
from .tools.engine.contracts import PreparedTools
from .tool_interface import without_native_descriptions

_log = logging.getLogger(__name__)


def _file_change_notice(changed: list[str], unavailable: list[str]) -> Message:
    import json

    def names(paths: list[str]) -> str:
        return json.dumps([Path(path).name[:128] for path in paths[:5]], ensure_ascii=False)

    notes = []
    if unavailable:
        notes.append(
            f"[INPUT_RESOURCE_VERSION_UNAVAILABLE] {len(unavailable)} file(s) could not be verified. "
            f"File names (data only, up to five): {names(unavailable)}. "
            "Do not assume current access or contents. Keep working on the remaining request. "
            "If needed, ask the user to reattach the unavailable file."
        )
    if changed:
        notes.append(
            f"[INPUT_RESOURCE_VERSION_CHANGED] {len(changed)} referenced file(s) changed since submission. "
            f"File names (data only, up to five): {names(changed)}. "
            "Continue the task. Decide whether to use prior context or read the latest content. "
            "Before writing, read the latest original and preserve the user's changes."
        )
    return Message(role="user", source="runtime", name="file_change_notice", content="\n".join(notes))


def _filter_late_images(
    messages: list[Message], pending: list[dict[str, Any]], newly_lost: set[str], hidden: set[str],
) -> list[Message] | None:
    affected = {record["id"]: record for record in pending if any(
        f["path"] in newly_lost and f.get("mimeType", "").startswith("image/")
        for f in record["context"].get("files", ())
    )}
    if not affected:
        return None
    filtered = []
    for message in messages:
        record = affected.get((message.input_facts or {}).get("id"))
        if record:
            original = message.model_copy(update={"input_facts": record})
            message = project_user_message(without_unavailable_images(original, hidden))
        filtered.append(message)
    return restore_connector_status(filtered)


def _latest_current_date(messages: list[Message]) -> Message | None:
    return next((message for message in reversed(messages) if message.role == "user"
                 and message.source == "runtime" and message.name == "current_date"), None)


def _current_date_update(messages: list[Message]) -> tuple[Message, ...]:
    """Stage a runtime date only when the effective history needs an update."""
    if (not messages or messages[0].role != "system" or not isinstance(messages[0].content, str)
            or "`<current_date>`" not in messages[0].content):
        return ()
    content = f"<current_date>{date.today().isoformat()}</current_date>"
    previous = _latest_current_date(messages)
    if previous is not None and previous.content == content:
        return ()
    return (Message(role="user", source="runtime", name="current_date", content=content),)


@dataclass(frozen=True, slots=True)
class PreparedContext:
    """One request projection; durable history and tool admission stay external."""

    messages: list[Message]
    context_messages: list[Message]
    references: tuple[dict[str, Any], ...] = ()
    input_tokens: int = 0
    request_only_input_tokens: int = 0
    blocked_reason: str | None = None
    on_committed: Callable[[], None] | None = None
    budget_blocked: bool = False
    on_response: Callable[[], None] | None = None
    reader_required: bool = False
    image_context: dict[str, Any] | None = None
    image_notices: tuple[str, ...] = ()
    required_reference_tokens: int = 0
    input_context: dict[str, Any] | None = None
    materialized_skill_messages: tuple[Message, ...] = ()
    # Complete request cost used by the guard; None preserves older contexts.
    total_input_tokens: int | None = None
    history_updates: tuple[Message, ...] = ()
    on_dispatch: Callable[[], Callable[[], None] | None] | None = None
    history_edits: tuple[tuple[int, Message], ...] = ()


class ModelInputGuard(ABC):
    """Optional capability checks on final input, without editing durable history."""

    @abstractmethod
    def bind_context(self, context: DefaultContextEngine) -> None:
        """Borrow the exact run's schemas, history and input budget."""

    @abstractmethod
    def prepare_context(self, projection: PreparedContext) -> PreparedContext:
        """Compose delivery callbacks or reject a projection before dispatch."""

    def project_messages(self, messages: list[Message], *, tools: PreparedTools, token_limit: int,
                         tail: tuple[Message, ...] = (), reserve_tokens: int = 0,
                         memory_update: Message | None = None) -> list[Message]:
        """Bound owned optional input before references and shared budget checks."""
        return messages


class DefaultContextEngine:
    """Own request coverage and budgets, borrowing the final resolved services.

    The factory takes no services. Composition binds this run only after
    plugin replacement and Skill/tool source validation have completed.
    """

    def __init__(self, *, system_prompt_projector: Callable[
        [str, str | tuple[str, ...]], str,
    ] = effective_system_prompt, image_context=None, llm=None, thinking_enabled=False,
        initial_context_transition: InitialContextTransition | None = None,
        token_calibration: ContextTokenCalibration | None = None,
        compaction_state: ContextCompactionState | None = None,
        memory_owner: Any = None,
        input_permission_engine: Any = None,
        input_allow_full_access: bool = False,
        input_attachment_grants: Any = None,
    ) -> None:
        self._system_prompt_projector = system_prompt_projector
        self.image_context = image_context
        self.llm = llm
        self.thinking_enabled = thinking_enabled
        self.initial_context_transition = initial_context_transition
        self.token_calibration = token_calibration if token_calibration is not None else ContextTokenCalibration()
        self.compaction_state = compaction_state if compaction_state is not None else ContextCompactionState()
        self._memory_lookup = None
        self._memory_owner = memory_owner
        self._input_permission_engine = input_permission_engine
        self._input_allow_full_access = input_allow_full_access
        self._input_attachment_grants = input_attachment_grants
        self._memory_history = None
        self._system_without_memory: Message | None = None
        self._local_memory_refresh = None
        self._input_guard: ModelInputGuard | None = None
        self._request_image_count_limit: int | None = None
        self.references: SkillReferenceContext | None = None
        self._skill_reader = None
        self.prepared_tools: PreparedTools | None = None
        self._history: list[Message] = []
        self._extra_messages: tuple[Message, ...] = ()
        self._token_limit = 113400
        self._output_tokens = 0
        self._request_reference_tokens = 0
        self._transient_tokens = 0
        self._transient_reserve_tokens = 0
        self._pending_followup_blocks: list[dict[str, Any]] = []
        self._input_adoptions: set[str] = set()
        self._input_settled: set[str] = set()
        self._withheld_images: dict[str, set[str]] = {}
        self._session_store = None

    def configure_run(self, *, skill_engine: Any = None, session_store: Any = None) -> None:
        self._session_store = session_store
        self._input_adoptions = set()
        self._input_settled = set()
        self._withheld_images.clear()
        for event in getattr(session_store, "events", ()):
            if event["type"] == "input/adopted":
                data = event["data"]
                self._input_adoptions.add(data["id"])
                if "withheldImagePaths" in data:
                    self._withheld_images[data["id"]] = set(data["withheldImagePaths"])
            elif event["type"] == "assistant/message" and not event["data"].get("surfaceDerived"):
                self._input_settled.update(self._input_adoptions)
        if self.image_context is None:
            from .image_context import ImageContext
            self.image_context = ImageContext(session_store)
        elif self.image_context.session_log is not session_store:
            raise ValueError("Image context and final SessionStore must belong to the same session")
        self.references = (SkillReferenceContext(skill_engine, session_store=session_store)
                           if skill_engine is not None else None)
        self.prepared_tools = None
        self._skill_reader = None
        self._history = []

    def bind_model(self, llm: Any, *, thinking_enabled: bool = False) -> None:
        self.llm = llm
        self.thinking_enabled = thinking_enabled
        self._request_image_count_limit = None

    def limit_request_images(self, limit: int) -> None:
        """Use the provider's reported limit for the rest of this run."""
        self._request_image_count_limit = limit

    def commit_response(self, message: Message) -> None:
        if self.image_context is not None:
            self.image_context.mark_response(message)

    def _file_changes(
        self, pending: list[dict[str, Any]], *, images_only: bool = False,
    ) -> tuple[list[str], list[str]]:
        from .input_resources import verify_input_versions

        changed, unavailable = [], []
        for record in pending:
            files = record["context"].get("files", [])
            if images_only:
                files = [f for f in files if f.get("mimeType", "").startswith("image/")]
            if files:
                changed.extend(verify_input_versions(
                    files, record["workspace"], self._input_permission_engine,
                    allow_full_access=self._input_allow_full_access,
                    attachment_grants=self._input_attachment_grants, unavailable=unavailable,
                ))
        return changed, unavailable

    def _visible_input(self, message: Message, unavailable: set[str]) -> Message:
        record = message.input_facts
        if record and record["id"] in self._input_settled:
            unavailable = self._withheld_images.get(record["id"], set())
        return without_unavailable_images(message, unavailable)

    def _adopt_inputs(self, pending: list[dict[str, Any]], hidden: set[str]) -> None:
        # Keep the original message for history. Replay must not introduce
        # pixels or captions withheld from the request that got a response.
        for record in pending:
            key = record["id"]
            files = record["context"].get("files", [])
            withheld = {f["path"] for f in files if f["path"] in hidden
                        and f.get("mimeType", "").startswith("image/")}
            updated = withheld != self._withheld_images.get(key, set())
            if self._session_store is not None and (key not in self._input_adoptions or updated):
                self._session_store.append("input/adopted", {
                    "id": key, "fingerprint": record["fingerprint"], "files": files,
                    **({"withheldImagePaths": sorted(withheld)} if updated else {}),
                })
            if updated:
                self._withheld_images[key] = withheld
        if self._session_store is not None:
            self._session_store.flush()
        self._input_adoptions.update(record["id"] for record in pending)

    def prepare_summary(self, messages: list[Message], llm: Any) -> list[Message]:
        return self._prepare_summary(messages, llm, preview=False)

    def preview_summary(self, messages: list[Message], llm: Any) -> list[Message]:
        return self._prepare_summary(messages, llm, preview=True)

    def _prepare_summary(self, messages: list[Message], llm: Any, *, preview: bool) -> list[Message]:
        pending = [m.input_facts for m in messages if m.input_facts
                   and m.input_facts["id"] not in self._input_settled
                   and "local_reply" not in m.input_facts.get("policy", {})]
        _, unavailable = self._file_changes(pending, images_only=True)
        hidden = set(unavailable)
        projected = [project_user_message(self._visible_input(message, hidden)) for message in messages]
        messages = restore_connector_status(messages if all(a is b for a, b in zip(projected, messages)) else projected)
        if self.image_context is None or not self.image_context.images:
            return messages
        prepare = self.image_context.preview if preview else self.image_context.prepare
        projection = prepare(messages, llm=llm, purpose="summary")
        if not preview and self.image_context.session_log is not None:
            self.image_context.session_log.append("request/context", {"imageContext": projection.manifest})
            self.image_context.session_log.flush()
        if projection.blocked_reason:
            raise ValueError(projection.blocked_reason)
        return projection.messages

    def bind_memory(self, memory_lookup: Any) -> None:
        """Bind optional memory after run capabilities have been resolved."""
        from .memory import MemoryManager, active_local_memory_history, session_local_memory_history

        self._memory_lookup = memory_lookup
        self._memory_history = getattr(memory_lookup, "memory_history", None)
        self._local_memory_refresh = None
        if isinstance(memory_lookup, MemoryManager):
            self._memory_history = active_local_memory_history(memory_lookup)
            if self._memory_history is None:
                # 直接运行 Agent 也复用同一会话当天的快照。
                self._memory_history = session_local_memory_history(self._memory_owner, memory_lookup)
                self._local_memory_refresh = memory_lookup
        guard = getattr(memory_lookup, "model_input_guard", None)
        self._input_guard = guard if isinstance(guard, ModelInputGuard) else None
        if self._input_guard is not None:
            self._input_guard.bind_context(self)

    def bind_history(self, messages: list[Message]) -> None:
        """Observe exact tool history before Kernel may compact it; never edit it."""
        self._history = messages
        if self.references is not None:
            self.references.bind_history(messages)

    async def abind_history(self, messages: list[Message]) -> None:
        """Bind text now; preparation observes its sources before compaction."""
        if getattr(self.bind_history, "__func__", None) is not DefaultContextEngine.bind_history:
            runtime = self.references.runtime if self.references is not None else None
            validate = getattr(runtime, "avalidate_references", None)
            validation = (await validate(self.references.source_names(messages)) if callable(validate) else None)
            with runtime.reference_scope(validation) if validation is not None else nullcontext():
                self.bind_history(messages)
            return
        self._history = messages
        if self.references is not None:
            self.references._messages = messages

    def _drop_stale_memory(self, messages: list[Message]) -> list[Message]:
        """Leave snapshots the current memory scope no longer owns out of model input.

        Projection stays one to one so log positions and compaction plans line
        up with durable history; this filter runs only on request messages.
        """
        from .memory import is_memory_history_message

        # 关闭记忆或切换账号后，保留日志原样，但不把旧身份的快照发给模型。
        memory = self._memory_history
        system_memory = memory is not None and memory.uses_system_prompt
        return [message for message in messages
                if not is_memory_history_message(message)
                or (memory is not None and not system_memory and memory.accepts(message))]

    def project_history(self, messages: list[Message]) -> list[Message]:
        """Effective rules for budgeting/compaction, without reference delivery."""
        return self._project_visible(messages)

    def _project_visible(self, visible: list[Message]) -> list[Message]:
        from .memory import project_memory_system

        memory = self._memory_history
        system_memory = memory is not None and memory.uses_system_prompt
        suffix = verified_system_suffixes(self.references.runtime) if self.references is not None else ()
        projected = restore_connector_status(
            project_legacy_system([project_user_message(message) for message in visible], suffix, self._system_prompt_projector),
        )
        if not system_memory:
            return projected
        base = project_memory_system(projected, "")
        self._system_without_memory = base[0] if base and base[0].role == "system" else None
        return project_memory_system(base, memory.system_block, prompt_type=memory.prompt_type)

    def without_system_memory(self, messages: list[Message]) -> list[Message]:
        """恢复投影前的系统消息，避免用记忆正文识别无分隔符的模板。"""
        if self._system_without_memory is not None and messages and messages[0].role == "system":
            return [self._system_without_memory, *messages[1:]]
        from .memory import project_memory_system

        return project_memory_system(messages, "")

    @property
    def tool_reader(self):
        return self._read_reference if self.references is not None else None

    def bind_skill_reader(self, tools: Any) -> None:
        """Bind session policy independently of the temporarily offered tools."""
        from .tools.skill_tool import GetSkillTool

        self._skill_reader = next((tool for tool in tools.values() if isinstance(tool, GetSkillTool)), None)

    def _effective_skill_reader(self):
        if self._skill_reader is None and self.prepared_tools is not None:
            # Direct engine users may hide this tool on later requests in the same run.
            self.bind_skill_reader(self.prepared_tools.targets)
        return self._skill_reader

    def _skill_readers(self) -> tuple[Any, ...]:
        from .tools.skill_tool import GetSkillTool

        bound = self._effective_skill_reader()
        offered = self.prepared_tools.targets.values() if self.prepared_tools is not None else ()
        # Distinct policies can compare equal, and aliases can share one instance.
        readers = {id(tool): tool for tool in (bound, *offered) if isinstance(tool, GetSkillTool)}
        return tuple(readers.values())

    def _can_replay_skill(self, record: Any) -> bool:
        allows = getattr(self.references.runtime, "allows_replay", None)
        if not callable(allows):
            return False
        readers = self._skill_readers()
        return all(allows(reader, record.name) for reader in readers) if readers else allows(None, record.name)

    def _can_retain_skill(self, record: Any) -> bool:
        """Legacy ports may keep verified deliveries, subject to every available reader."""
        runtime = self.references.runtime
        if callable(getattr(runtime, "allows_replay", None)):
            return self._can_replay_skill(record)
        readers = self._skill_readers()
        if not readers:
            return True

        from .skill_runtime import _reader_allows_skill

        caller = getattr(record, "source", None) == "caller"
        validation = getattr(runtime, "_reference_validation", None)
        return all(_reader_allows_skill(reader, record.name, caller=caller, validation=validation)
                   for reader in readers)

    def _call_reference(self, method, *args, **kwargs):
        # Older host overrides may accept only the original keyword arguments.
        if type(self.references) is not SkillReferenceContext:
            parameters = inspect.signature(method).parameters
            if not any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
                kwargs = {k: v for k, v in kwargs.items()
                          if k in parameters and parameters[k].kind is not inspect.Parameter.POSITIONAL_ONLY}
        return method(*args, **kwargs)

    async def asummary_skill_names(self, messages: list[Message]) -> tuple[str, ...]:
        if self.references is None:
            return ()
        runtime = self.references.runtime
        if type(self.references) is SkillReferenceContext:
            direct_tier1 = set(runtime.selected_names).union(
                runtime.restoring_names, getattr(runtime, "turn_deliveries", ()),
            )
            if runtime.selected_names or not any(
                record.name not in direct_tier1 and (record.delivered_complete or record.delivered_ranges)
                for record in runtime.read_facts
            ):
                return ()
        validate = getattr(runtime, "avalidate_references", None)
        validation = await validate(self.references.source_names(messages)) if callable(validate) else None
        with runtime.reference_scope(validation) if validation is not None else nullcontext():
            return self.summary_skill_names(messages)

    def summary_skill_names(self, messages: list[Message]) -> tuple[str, ...]:
        if self.references is None:
            return ()
        return self._call_reference(self.references.summary_skill_names, messages, can_replay=self._can_retain_skill)

    def compact_history(
        self, original: list[Message], compacted: list[Message], *, token_limit: int | None = None,
        max_skill_bodies: int | None = None, defer_skill_budget: bool = False,
        active_skills: frozenset[str] | None = None,
    ) -> list[Message]:
        """Apply resource retention only after the existing compaction decision."""
        from .memory import is_memory_history_message

        compacted = [message for message in compacted if not is_memory_history_message(message)]
        if self.references is not None:
            definitions = self.prepared_tools.definitions if self.prepared_tools is not None else ()
            limit = self._token_limit if token_limit is None else min(self._token_limit, token_limit)

            def budget(messages: list[Message]) -> int:
                return skill_reference_budget_chars(
                    messages, definitions, limit, llm=self.llm, calibration=self.token_calibration,
                ) // 4

            kwargs = {} if defer_skill_budget else {"budget_tokens": budget}
            compacted = self._call_reference(
                self.references.compact_history,
                original, compacted, count_text_tokens=context_text_counter(self.llm),
                max_skill_bodies=max_skill_bodies, target=limit, active_skills=active_skills,
                can_replay=self._can_retain_skill, **kwargs,
            )
        latest_date = _latest_current_date(original)
        retained_date = _latest_current_date(compacted)
        if latest_date is not None and (retained_date is None or retained_date.content != latest_date.content):
            compacted = [*compacted, latest_date.model_copy(update={"compaction_node": "appended"})]
        if self._memory_history is not None:
            if self._memory_history.uses_system_prompt:
                compacted = self.without_system_memory(compacted)
            else:
                compacted = self._memory_history.restore(original, compacted)
        return compacted

    async def acompact_history(
        self, original: list[Message], compacted: list[Message], *, token_limit: int | None = None,
        max_skill_bodies: int | None = None, defer_skill_budget: bool = False,
        active_skills: frozenset[str] | None = None,
    ) -> list[Message]:
        """Keep source reads bounded and off the event loop on the compaction path."""
        runtime = self.references.runtime if self.references is not None else None
        validate = getattr(runtime, "avalidate_references", None)
        names = self.references.source_names(original) if self.references is not None else ()
        validation = None
        if names and callable(validate):
            kwargs = {"allow_stale": False} if "allow_stale" in inspect.signature(validate).parameters else {}
            validation = await validate(names, **kwargs)
        with runtime.reference_scope(validation) if validation is not None else nullcontext():
            parameters = inspect.signature(self.compact_history).parameters
            kwargs = {}
            if "token_limit" in parameters:
                kwargs["token_limit"] = token_limit
            if "max_skill_bodies" in parameters:
                kwargs["max_skill_bodies"] = max_skill_bodies
            if "active_skills" in parameters:
                kwargs["active_skills"] = active_skills
            if "defer_skill_budget" in parameters:
                kwargs["defer_skill_budget"] = defer_skill_budget
            return self.compact_history(original, compacted, **kwargs)

    def compaction_source(self, messages: list[Message]) -> list[Message]:
        """Prepare summary input while preserving historical tool results."""
        from .memory import is_memory_history_message

        # 记忆由原后端重新供给，不能混进无法撤回的对话摘要。
        messages = [message for message in messages if not is_memory_history_message(message)]
        if self._memory_history is not None and self._memory_history.uses_system_prompt:
            messages = self.without_system_memory(messages)
        return self.references.compaction_source(messages) if self.references is not None else messages


    def reserve_followup(self, blocks: list[dict[str, Any]]) -> None:
        """Reserve already accepted request-only material during a serial batch."""
        self._pending_followup_blocks.extend(blocks)

    def _can_page(self, names: tuple[str, ...]) -> bool:
        from .tools.skill_tool import GetSkillTool

        assert self.prepared_tools is not None
        for name, target in self.prepared_tools.targets.items():
            if not isinstance(target, GetSkillTool) or self.prepared_tools.validate_call(name) is not None:
                continue
            validation = getattr(self.references.runtime, "_reference_validation", None) if self.references else None
            if all(target.check_access(skill_name, catalog=validation.catalog if validation else None,
                                       refresh=validation is None) is None for skill_name in names):
                return True
        return False

    def _read_reference(self, name: str, **arguments: Any) -> ToolResult:
        assert self.references is not None
        self.references.bind_history([*self._history, *self._extra_messages])
        # Tool arguments and earlier committed replies may have been added
        # since preparation. Keep the exact offered schema/admission snapshot.
        calls = next((message.tool_calls for message in reversed(self._history)
                      if message.role == "assistant" and message.tool_calls), ())
        committed = {message.tool_call_id for message in self._history if message.role == "tool"}
        envelopes = [Message(role="tool", name=call.function.name, tool_call_id=call.id, content="")
                     for call in calls if call.id not in committed]
        definitions = self.prepared_tools.definitions if self.prepared_tools is not None else ()
        pending = ([Message(role="user", source="runtime", content=list(self._pending_followup_blocks))]
                   if self._pending_followup_blocks else [])
        context_messages = self._drop_stale_memory(
            self.project_history([*self._history, *envelopes, *self._extra_messages, *pending]))
        # Budget the same optional input projection as the next model request.
        if self._input_guard is not None and self.prepared_tools is not None:
            context_messages = self._input_guard.project_messages(
                context_messages, tools=self.prepared_tools, token_limit=self._token_limit,
                reserve_tokens=self._transient_reserve_tokens,
            )
        available = skill_reference_budget_chars(
            context_messages, definitions,
            self._token_limit - self._transient_reserve_tokens, self._output_tokens, llm=self.llm,
            calibration=self.token_calibration,
        )
        return self.references.read(name, **arguments, budget_chars=max(
            0, available - self._request_reference_tokens * 4,
        ))

    def _source_names(self, messages: list[Message], arguments: dict[str, Any]) -> tuple[str, ...]:
        extra = arguments.get("extra_messages", ())
        transient = arguments.get("transient_message")
        return self.references.source_names([*messages, *extra, *((transient,) if transient is not None else ())])

    async def aprepare_request(self, messages: list[Message], **arguments: Any) -> PreparedContext:
        if self._local_memory_refresh is not None:
            from .memory import arefresh_local_memory

            manager, self._local_memory_refresh = self._local_memory_refresh, None
            await arefresh_local_memory(manager, self._memory_history, self._session_store)
        # The turn checkpoint can release a pending Host request. Give it a
        # chance to authorize the snapshot before selection, outside the writer.
        wait_for_memory = getattr(self._memory_lookup, "wait_for_prompt_memory", None)
        if callable(wait_for_memory):
            await wait_for_memory()
        runtime = self.references.runtime if self.references is not None else None
        validate = getattr(runtime, "avalidate_references", None)
        if not callable(validate):
            return await run_session_write(self._session_store, self.prepare_request, messages, **arguments)
        started = perf_counter()
        names = self._source_names(messages, arguments)
        validation = None
        try:
            validation = await validate(names)
            with runtime.reference_scope(validation):
                return await run_session_write(self._session_store, self.prepare_request, messages, **arguments)
        finally:
            _log.info("context/prepare duration_ms=%.3f unique_skills=%d validation_timeouts=%d",
                      (perf_counter() - started) * 1000, len(names), int(getattr(validation, "timed_out", False)))

    async def apreview_request(self, messages: list[Message], **arguments: Any) -> PreparedContext:
        return await self.aprepare_request(messages, defer_image_changes=True, **arguments)

    def prepare_request(
        self, messages: list[Message], *, prepared_tools: PreparedTools,
        token_limit: int, output_tokens: int = 0,
        extra_messages: tuple[Message, ...] = (),
        transient_message: Message | None = None, transient_tokens: int = 0,
        defer_image_changes: bool = False,
    ) -> PreparedContext:
        if self._local_memory_refresh is not None:
            self._refresh_local_memory()
        from .memory import SessionMemoryHistory

        history = self._memory_history
        session_preload = isinstance(history, SessionMemoryHistory)
        if session_preload:
            history.select_for_request()
        arguments = dict(prepared_tools=prepared_tools, token_limit=token_limit, output_tokens=output_tokens,
                         extra_messages=extra_messages, transient_message=transient_message,
                         transient_tokens=transient_tokens, defer_image_changes=defer_image_changes)
        runtime = self.references.runtime if self.references is not None else None
        validate = getattr(runtime, "validate_references", None)
        validation = getattr(runtime, "_reference_validation", None)
        if validation is None and callable(validate):
            validation = validate(self._source_names(messages, arguments))
        with runtime.reference_scope(validation) if validation is not None else nullcontext():
            projection = self._prepare_request(messages, **arguments)
            if not session_preload:
                return projection
            if projection.budget_blocked and history.system_block and not history.frozen:
                history.omit_for_request()
                projection = self._prepare_request(messages, **arguments)
            if projection.blocked_reason or not history.uses_system_prompt:
                return projection
            scope, block = history.selected_snapshot
            if not (projection.messages and projection.messages[0].role == "system"
                    and isinstance(projection.messages[0].content, str) and block in projection.messages[0].content):
                block = ""
            if history.frozen and not block:
                return projection
            empty_system = self._system_without_memory

            def dispatch_preload() -> Callable[[], None] | None:
                deliver, persist = history.claim_snapshot(scope, block)
                if not deliver and empty_system is not None:
                    from .memory import project_memory_system

                    plain, = project_memory_system([empty_system], "", prompt_type="session")
                    for prepared in (projection.messages, projection.context_messages):
                        if prepared and prepared[0].role == "system":
                            prepared[0] = plain
                return persist

            return replace(projection, on_dispatch=dispatch_preload)

    def _refresh_local_memory(self) -> None:
        from .memory import refresh_local_memory

        manager, self._local_memory_refresh = self._local_memory_refresh, None
        refresh_local_memory(manager, self._memory_history, self._session_store)

    def _prepare_request(
        self, messages: list[Message], *, prepared_tools: PreparedTools,
        token_limit: int, output_tokens: int = 0,
        extra_messages: tuple[Message, ...] = (),
        transient_message: Message | None = None, transient_tokens: int = 0,
        defer_image_changes: bool = False,
    ) -> PreparedContext:
        """Project ordinary reference material using the offered tools unchanged."""
        token_limit = bound_context_token_limit(self.llm, token_limit)
        restore = getattr(self.references.runtime, "restore_deferred_records", None) if self.references else None
        if callable(restore):
            restore()
        self.bind_history(messages)
        self._pending_followup_blocks = []
        self.prepared_tools = prepared_tools
        if self.references is not None:
            self._effective_skill_reader()
        history_updates = _current_date_update(messages)
        memory = self._memory_history
        memory_updates = memory.updates(messages) if memory is not None and memory.system_day is None else ()
        history = [*messages, *history_updates] if history_updates else messages
        history = without_native_descriptions(history, prepared_tools.native_route_names)
        input_records = [m.input_facts for m in messages
                         if m.input_facts and requires_input_contract(m.input_facts)
                         and "local_reply" not in m.input_facts.get("policy", {})]
        pending = [record for record in input_records if record["id"] not in self._input_settled]

        changes = self._file_changes(pending)
        unavailable = set(changes[1])
        if unavailable or self._withheld_images:
            history = [self._visible_input(m, unavailable) for m in history]
        visible_pending = [m.input_facts for m in history if m.input_facts
                           and m.input_facts.get("images") and m.input_facts["id"] not in self._input_settled
                           and "local_reply" not in m.input_facts.get("policy", {})]
        request_tail = (transient_message,) if transient_message is not None else ()
        from .correction import prepare_correction_context
        available = skill_reference_budget_chars(
            self._drop_stale_memory(project_ordered_history(
                [*history, *memory_updates, *extra_messages, *request_tail], self.project_history)),
            prepared_tools.definitions, max(0, token_limit - max(0, transient_tokens)), output_tokens, llm=self.llm,
            calibration=self.token_calibration,
        )
        correction_context = prepare_correction_context(
            self._memory_lookup, prepared_tools.targets,
            self.references.runtime if self.references is not None else None,
            [message for message in messages
             if not isinstance((message.input_facts or {}).get("policy", {}).get("local_reply"), str)],
            budget_chars=min(1800, max(0, available)),
        )
        if correction_context is not None:
            extra_messages = (*extra_messages, correction_context)
        self._extra_messages = (*extra_messages, *request_tail)
        self._token_limit, self._output_tokens = token_limit, output_tokens
        transient_input_tokens = (request_input_tokens([transient_message], {}, llm=self.llm, calibration=self.token_calibration)
                                  if transient_message is not None else 0)
        self._transient_tokens = (max(transient_tokens, transient_input_tokens)
                                  if transient_message is not None else 0)
        self._transient_reserve_tokens = (max(
            0, self._transient_tokens - transient_input_tokens,
        ) if transient_message is not None else 0)
        context_messages = self._drop_stale_memory(
            project_ordered_history([*history, *memory_updates, *extra_messages], self.project_history))
        if self._input_guard is not None:
            context_messages = self._input_guard.project_messages(
                context_messages, tools=prepared_tools, token_limit=token_limit,
                tail=request_tail,
                reserve_tokens=self._transient_reserve_tokens,
                **({"memory_update": memory_updates[0]} if memory_updates else {}),
            )
        if memory_updates:
            update = memory_updates[0]
            # 使用实际进入请求的版本，特别是预算裁剪后的桌面快照。
            accepted = next((message for message in reversed(context_messages) if message.source == "runtime"
                             and message.role == "user" and message.name == update.name), None)
            if accepted is not None:
                history_updates += (accepted,)
                history = [*history, accepted]
        references: tuple[dict[str, Any], ...] = ()
        materialized_skill_messages: tuple[Message, ...] = ()
        self._request_reference_tokens = 0
        blocked_reason = None
        budget_blocked = False
        reader_required = False
        required_reference_tokens = 0
        on_committed = None
        on_response = None
        full_request = [*context_messages, *request_tail] if request_tail else context_messages
        base_input_tokens = (request_input_tokens(
            full_request, prepared_tools.definitions, llm=self.llm, calibration=self.token_calibration,
        )
                             + self._transient_reserve_tokens)
        if self.references is not None:
            # Leave room for further tool results. Use the same two estimates as
            # final request accounting, including calibration and transient input.
            headroom = min(token_limit // 3, max(8_000, int(token_limit * 0.15)))

            def replay_fits(candidate: list[Message], charged_tokens: int) -> bool:
                estimated = request_input_tokens(
                    [*candidate, *request_tail], prepared_tools.definitions, llm=self.llm,
                    calibration=self.token_calibration,
                ) + self._transient_reserve_tokens
                charged = base_input_tokens + self.token_calibration.provider_tokens(self.llm, charged_tokens)
                return max(estimated, charged) < token_limit - headroom

            projection = self._call_reference(
                self.references.prepare_request,
                context_messages,
                can_page=self._can_page,
                can_replay=self._can_replay_skill, replay_fits=replay_fits,
                defer_delivery=True,
                count_text_tokens=context_text_counter(self.llm),
                project_system=False,
                budget_chars=skill_reference_budget_chars(
                    full_request, prepared_tools.definitions,
                    token_limit - self._transient_reserve_tokens, output_tokens, llm=self.llm,
                    calibration=self.token_calibration,
                ),
            )
            context_messages, references = projection.messages, projection.references
            materialized_skill_messages = projection.materialized_messages
            if materialized_skill_messages:
                # Ephemeral request extras must follow the persisted tail so
                # the next request retains the same historical prefix.
                count = len(materialized_skill_messages)
                tail = context_messages[-count:]
                rest = context_messages[:-count]
                insertion = min(len(history), len(rest))
                context_messages = [*rest[:insertion], *tail, *rest[insertion:]]
            blocked_reason = projection.blocked_reason
            budget_blocked = projection.budget_blocked
            reader_required = projection.reader_required
            required_reference_tokens = self.token_calibration.provider_tokens(self.llm, projection.required_reference_tokens)
            on_committed = projection.on_committed
            on_response = projection.on_response
            self._request_reference_tokens = projection.input_tokens
            # Materialized Skill messages are durable history, but their
            # delivery facts must not be acknowledged until the kernel has
            # committed the request/context record.  This keeps ACP usage
            # attribution correct while leaving cancelled or blocked requests
            # unacknowledged.
            acknowledge = getattr(
                self.references.runtime,
                "acknowledge_pending_materialized",
                None,
            )
            if callable(acknowledge):
                previous_on_committed = on_committed

                def commit_materialized() -> None:
                    if previous_on_committed is not None:
                        previous_on_committed()
                    acknowledge()

                on_committed = commit_materialized
        reference_tokens = self.token_calibration.provider_tokens(self.llm, self._request_reference_tokens)
        actual_input_tokens = base_input_tokens + reference_tokens
        if getattr(self.references.runtime if self.references else None, "append_only_context", False):
            actual_input_tokens = request_input_tokens(
                [*context_messages, *request_tail],
                prepared_tools.definitions, llm=self.llm, calibration=self.token_calibration,
            ) + self._transient_reserve_tokens
        total_input_tokens = max(base_input_tokens + reference_tokens, actual_input_tokens)
        if not blocked_reason and total_input_tokens > token_limit:
            blocked_reason = "Model input exceeds the safe context budget. Compact context before retrying."
            budget_blocked = True
            on_committed = None
            on_response = None
        provider_messages = [*context_messages, *request_tail] if request_tail else context_messages
        before_images = provider_messages
        image_projection = None
        history_edits = ()
        if self.image_context is not None:
            prepare_images = self.image_context.preview if defer_image_changes else self.image_context.prepare
            image_options = dict(llm=self.llm, tools=list(prepared_tools.definitions),
                                 thinking_enabled=self.thinking_enabled, max_image_count=self._request_image_count_limit)
            image_projection = prepare_images(provider_messages, **image_options)
            provider_messages = image_projection.messages
            if image_projection.removals:
                replace_removed = self.image_context.replace_removed_images
                history_edits = tuple(
                    (index, updated) for index, message in enumerate(messages)
                    if (updated := replace_removed(message, image_projection.removals)) is not message
                )
                context_messages = [replace_removed(m, image_projection.removals) for m in context_messages]
            total_input_tokens = max(total_input_tokens, request_input_tokens(
                provider_messages, prepared_tools.definitions, llm=self.llm, calibration=self.token_calibration,
            ) + self._transient_reserve_tokens)
            if image_projection.blocked_reason:
                blocked_reason = image_projection.blocked_reason
                budget_blocked = defer_image_changes
            elif not blocked_reason and total_input_tokens > token_limit:
                blocked_reason = "Model input exceeds the safe context budget. Compact context before retrying."
                budget_blocked = True
            if image_projection.on_committed is not None:
                commit_images = image_projection.on_committed
                commit_references = on_committed

                def commit_projection() -> None:
                    if commit_references is not None:
                        commit_references()
                    commit_images()

                on_committed = commit_projection
            if blocked_reason:
                on_committed = on_response = None
        input_manifest = None
        if input_records:
            from .image_context import RETENTION_LIMIT_REASONS
            budget_removals = {ref["imageId"] for ref in getattr(self.image_context, "images", ())
                               if ref.get("evictionReason") in RETENTION_LIMIT_REASONS}
            if image_projection is not None:
                budget_removals.update(ref["imageId"] for ref in image_projection.manifest.get("evicted", ())
                                       if ref["reason"] in RETENTION_LIMIT_REASONS)
            input_manifest = {"phase": "candidate", "inputs": [
                {"id": record["id"], "fingerprint": record["fingerprint"],
                 "files": record["context"].get("files", [])} for record in input_records
            ]}

            selected_images = {item["imageId"] for item in
                               (image_projection.manifest.get("selected", []) if image_projection else [])}
            if any(ref.get("eligible", True) and ref["imageId"] not in selected_images
                   and ref["imageId"] not in budget_removals
                   for record in visible_pending for ref in record["images"]):
                blocked_reason = "INPUT_IMAGE_NOT_ADOPTED:required_image_unavailable_or_over_budget"
            if blocked_reason:
                on_committed = on_response = None
            else:
                commit_previous = on_committed

                # A change is advisory. Keep it out of history, and never displace
                # user input or turn an otherwise valid request into a budget error.
                if any(record["context"].get("files") for record in pending):
                    provider_messages = list(provider_messages)

                notice_budget = token_limit - total_input_tokens

                def add_notice(target: list[Message], paths: tuple[list[str], list[str]]) -> int:
                    if not any(paths):
                        return 0
                    notice = _file_change_notice(*paths)
                    cost = request_input_tokens([notice], {}, llm=self.llm, calibration=self.token_calibration)
                    if cost > notice_budget:
                        return 0
                    target.insert(len(target) - len(request_tail), notice)
                    return cost

                total_input_tokens += add_notice(provider_messages, changes)

                def commit_inputs() -> None:
                    latest = self._file_changes(pending)
                    hidden = unavailable.union(latest[1])
                    if commit_previous is not None:
                        commit_previous()
                    # A grant can disappear after preview. Rebuild from references,
                    # never infer the source of a rendered image from its bytes.
                    newly_lost = hidden - unavailable
                    if newly_lost:
                        filtered = _filter_late_images(before_images, pending, newly_lost, hidden)
                        if filtered is not None:
                            if image_projection is not None:
                                revised = self.image_context.prepare(filtered, **image_options)
                                filtered = revised.messages
                                image_projection.manifest.update(revised.manifest)
                                if self._session_store is not None:
                                    self._session_store.append("request/context", {"imageContext": revised.manifest})
                            provider_messages[:] = filtered
                    if latest != changes:
                        # A different file may have changed (or reverted) since projection.
                        target = provider_messages
                        target[:] = [m for m in target if not (
                            m.source == "runtime" and m.name == "file_change_notice"
                        )]
                        add_notice(target, latest)
                    self._adopt_inputs(pending, hidden)

                response_previous = on_response

                def settle_inputs() -> None:
                    if response_previous is not None:
                        response_previous()
                    self._input_settled.update(record["id"] for record in pending)

                on_committed = commit_inputs
                on_response = settle_inputs
        projection = PreparedContext(
            provider_messages, context_messages, references,
            self._request_reference_tokens,
            reference_tokens + self._transient_tokens
            + (self.token_calibration.provider_tokens(self.llm, image_projection.input_tokens) if image_projection else 0),
            blocked_reason, on_committed, budget_blocked, on_response,
            reader_required,
            image_projection.manifest if image_projection else None,
            image_projection.notices if image_projection else (),
            required_reference_tokens, input_manifest, materialized_skill_messages,
            total_input_tokens=total_input_tokens,
            history_updates=history_updates,
            history_edits=history_edits,
        )
        if self._input_guard is not None:
            projection = run_on_session_loop(self._input_guard.prepare_context, projection)
            # The guard may replace the list. Capture only that list in the
            # commit callback, never the projection that owns the callback.
            provider_messages = projection.messages
            # Late image revocation must rebuild from the guarded references.
            # Reusing the earlier system prefix could restore revoked memory.
            before_images = [*projection.context_messages, *request_tail]
        return projection
