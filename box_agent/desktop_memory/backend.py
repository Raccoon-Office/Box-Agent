"""Desktop-owned memory backend with immutable per-turn host authorization."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date
import hashlib
import json
from pathlib import Path
import re
from types import MappingProxyType
from typing import Any, Mapping
from uuid import UUID

from ..config import DesktopMemoryConfig, ExternalMemoryConfig
from ..memory import MemsenseMemoryBackend, MemoryEditError, SessionMemoryHistory
from ..tools.base import check_tool_cancellation
from .evidence import _redact
from .preload import format_sections, prompt_permission
from .transport import MemoryHostTransport, MemoryProxyError
from .visibility import CoreRead, DesktopInputGuard


DATE_READ_PATH_PATTERN = r"(?:memory://)?date-memory/([0-9]{4}-[0-9]{2}-[0-9]{2})\.md"
_PROMPT_MEMORY_WAIT_SECONDS = 0.2


def model_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def _identifier(value: Any) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 256 and not any(ord(c) < 32 or ord(c) == 127 for c in value)


def _uuid(value: Any) -> bool:
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except (ValueError, AttributeError):
        return False


@dataclass(frozen=True, slots=True, repr=False)
class TurnScope:
    binding: Mapping[str, Any]
    qa_event_id: str | None
    original_search_via_mode: bool = False

    @property
    def learnable(self) -> bool:
        return (self.binding["source"] == "cloud" and self.binding["automaticAtStart"]
                and self.binding["onlineAtStart"] and not self.binding.get("parentTurnId")
                and self.qa_event_id is not None)


def _scope(data: dict[str, Any], epoch: str, session: str, turn: str) -> TurnScope:
    binding = data.get("binding")
    required = {"accountKey", "officeIdentity", "identityEpoch", "sessionId", "turnId", "source",
                "memoryGeneration", "automaticAtStart", "onlineAtStart", "automaticRevision"}
    if not isinstance(binding, dict) or not required <= binding.keys() or binding.keys() - required - {"subject", "parentTurnId"}:
        raise MemoryProxyError("MEMORY_PROXY_INVALID_RESPONSE")
    if (binding["identityEpoch"] != epoch or binding["sessionId"] != session or binding["turnId"] != turn
            or not isinstance(binding["source"], str) or binding["source"] not in {"legacy_read_only", "cloud", "unavailable"}
            or any(not _identifier(binding[key]) for key in ("accountKey", "officeIdentity", "sessionId", "turnId"))
            or any(type(binding[key]) is not bool for key in ("automaticAtStart", "onlineAtStart"))
            or any(type(binding[key]) is not int or not 0 <= binding[key] <= 9007199254740991
                   for key in ("memoryGeneration", "automaticRevision"))
            or any(not _identifier(binding[key]) for key in ("subject", "parentTurnId") if key in binding)
            or binding["source"] == "cloud" and (not binding.get("subject") or binding["memoryGeneration"] < 1)):
        raise MemoryProxyError("MEMORY_PROXY_INVALID_RESPONSE")
    event = data.get("qa_event_id")
    if event is not None and not _uuid(event):
        raise MemoryProxyError("MEMORY_PROXY_INVALID_RESPONSE")
    return TurnScope(MappingProxyType(dict(binding)), event, data.get("original_search_via_mode") is True)


class DesktopMemoryBackend(MemsenseMemoryBackend):
    """Reuse core-format helpers, never generic HTTP or a writable local manager."""

    backend_type = "desktop"

    def __init__(self, config: DesktopMemoryConfig) -> None:
        # Deliberately do not call ExternalMemoryBackend: it owns local corrections.
        self.desktop_config = config.model_copy(deep=True)
        self.config = ExternalMemoryConfig(context_max_chars=6000, max_retries=0)
        self.tenant_id = self.user_id = "desktop-host"
        self.corrections = None
        self.log_context: dict[str, str] = {}
        self.capabilities = frozenset({"recall", "read", "search", "save", "write", "edit"})
        self.transport = MemoryHostTransport(Path(config.bootstrap_file), config.identity_epoch, on_revoked=self._revoked)
        self.memory_history = SessionMemoryHistory("desktop")
        self.model_input_guard = DesktopInputGuard(
            self._visibility, self._preload, history=self.memory_history,
        )
        self.context_task: asyncio.Task | None = None
        self._prompt_waited = False
        self.current_scope: TurnScope | None = None
        self._general_search_scope: TurnScope | None = None
        self._sections: dict[str, Any] = {}
        self._serial = 0
        self._watch: asyncio.Task | None = None
        self._watch_session: str | None = None
        self._view: tuple[TurnScope, str] | None = None
        self._prompt: tuple[str, str] | None = None
        self._native_grant = False
        self._view_sequence = 0
        self._receipt = (0, None)
        self._allow_preview = False
        self._core_file_locks = {path: asyncio.Lock() for path in self.core_tool_paths}
        self._records: dict[str, tuple[CoreRead, TurnScope, dict[str, Any]]] = {}
        self._control_tail: asyncio.Task | None = None
        self._control_tasks: set[asyncio.Task] = set()
        self._closed = False

    def start_prompt_watch(self, session: str) -> None:
        if self._closed or (self._watch_session == session and self._watch and not self._watch.done()):
            return
        if self._watch:
            self._watch.cancel()
        self._watch_session, self._view = session, None

        def receive(data):
            if self._watch is not asyncio.current_task():
                return
            self._view = None
            if isinstance(data, dict) and "sequence" in data:
                sequence = data["sequence"]
                if (set(data) != {"sequence", "view"} or type(sequence) is not int
                        or not self._view_sequence < sequence <= 2**53 - 1):
                    raise ValueError("invalid preload sequence")
                self._view_sequence, data = sequence, data["view"]
            if data is not None:
                if not isinstance(data, dict) or set(data) != {"binding", "sections"} or not isinstance(data["sections"], dict):
                    raise ValueError("invalid native preload")
                turn = data["binding"]["turnId"]
                scope = _scope(data, self.desktop_config.identity_epoch, session, turn)
                if scope.binding["automaticAtStart"] and scope.binding["source"] != "unavailable":
                    self._view = (scope, format_sections(data["sections"], scope))
            self._apply_native_view()

        async def watch():
            try:
                await self.transport.watch_preload(session, receive)
            except Exception as exc:
                self.log_failure("preload_watch", type(exc).__name__)
            finally:
                if self._watch is asyncio.current_task():
                    self._receipt = (0, None)
                    receive(None)

        self._watch = asyncio.create_task(watch(), name="desktop-memory-preload-watch")

    @staticmethod
    def _scope_key(scope: TurnScope) -> tuple:
        return tuple(scope.binding.get(key) for key in (
            "accountKey", "officeIdentity", "subject", "source", "memoryGeneration", "automaticRevision",
        ))

    def _apply_native_view(self) -> None:
        sequence, owner = self._receipt
        in_order = sequence > self._view_sequence
        if self._allow_preview and self._prompt:
            if self._view is not None:
                scope, content = self._view
                if ((scope.binding["sessionId"], scope.binding["turnId"]) == self._prompt
                        and (self.current_scope is None or self._scope_key(scope) == self._scope_key(self.current_scope))):
                    self._native_grant = True
                    self._authorize_preload(scope)
                    if not in_order or owner == self.memory_history.name:
                        self.memory_history.offer(content)
                        return
            # The native prompt can arrive ahead of its control packet. Only an
            # existing pinned block can use this permission without a live view.
            if in_order and owner is not None and owner == self.memory_history.pinned_scope:
                self._native_grant = True
                if self.current_scope is not None:
                    self._authorize_preload(self.current_scope)
                else:
                    self.memory_history.name = owner
                return
        if self._native_grant:
            self.memory_history.set_scope(None, prompt_type="session")
            self.memory_history.offer("")

    def _authorize_preload(self, scope: TurnScope) -> None:
        self.memory_history.set_scope(tuple(scope.binding.get(key) for key in (
            "accountKey", "officeIdentity", "subject", "source", "memoryGeneration",
        )), prompt_type="session")

    def permit_fresh_prompt(self, serial: int) -> None:
        if self._serial == serial:
            self._allow_preview = True
            self._apply_native_view()

    def start_prompt(self, session: str, turn: str, receipt=None) -> None:
        self.end_turn()
        self._prompt = (session, turn)
        self.start_prompt_watch(session)
        self._receipt = prompt_permission(
            receipt, self.desktop_config.preload_verify_key, self.desktop_config.identity_epoch,
            session, turn,
        )
        self._apply_native_view()

    def clone_for_session(self) -> DesktopMemoryBackend:
        return type(self)(self.desktop_config)

    def _revoked(self, code: str, payload: dict[str, Any]) -> None:
        if code == "TURN_REVOKED":
            scope = self.current_scope
            if not (scope and payload.get("binding") == dict(scope.binding)) and (
                    self._prompt is None or self._prompt != (payload.get("session_id"), payload.get("turn_id"))):
                return
        self._view = None
        self.end_turn()

    def create_runtime(self):
        from .runtime import DesktopMemoryRuntime

        return DesktopMemoryRuntime(self)

    @property
    def correction_curator(self) -> None:
        return None

    def recall_corrections(self, *args: Any, **kwargs: Any) -> list:
        return []

    async def _post(self, *args: Any, **kwargs: Any) -> Any:
        raise MemoryProxyError("INVALID_OPERATION")

    def _binding(self, *, cloud: bool = False) -> TurnScope:
        scope = self.current_scope
        if self._closed or scope is None:
            raise MemoryProxyError("TURN_REVOKED")
        if not scope.binding["automaticAtStart"]:
            raise MemoryProxyError("MEMORY_DISABLED")
        if scope.binding["source"] == "unavailable":
            raise MemoryProxyError("MEMORY_NOT_READY")
        if cloud and scope.binding["source"] != "cloud":
            raise MemoryProxyError("MEMORY_READ_ONLY")
        if cloud and not scope.binding["onlineAtStart"]:
            raise MemoryProxyError("MEMORY_OFFLINE")
        return scope

    async def load_context(self, *, query: str, for_system_prompt: bool = False, **context: Any) -> str:
        try:
            _, content = await self.load_turn_context(query, context)
            return content
        except Exception as exc:
            self.log_failure("context", type(exc).__name__)
            return ""

    async def wait_for_prompt_memory(self) -> None:
        """Allow one bounded wait per turn for preload or pinned-text authorization."""
        pending = self.context_task
        if self._prompt_waited or pending is None or pending.done():
            return
        history = self.memory_history
        if self.desktop_config.preload_verify_key or self._native_grant or (
                history.frozen and not history.has_pinned_content):
            return
        self._prompt_waited = True
        # The same binding can still serve explicit tools and QA after timeout.
        await asyncio.wait((pending,), timeout=_PROMPT_MEMORY_WAIT_SECONDS)

    async def load_turn_context(self, query: str, context: dict[str, Any]) -> tuple[TurnScope, str]:
        session, turn = context.get("session_id"), context.get("turn_id")
        if "serial" not in context:
            self.end_turn()
        serial = context.get("serial", self._serial)
        if not _identifier(session) or not _identifier(turn) or not isinstance(query, str):
            raise MemoryProxyError("INVALID_ARGUMENT")
        data = await self.transport.request("context", {"session_id": session, "turn_id": turn, "query": query,
                                                        "include_preload": not self.memory_history.frozen,
                                                        "recall": {"recent_days": 0, "experience_limit": 0},
                                                        "require_existing": context.get("require_existing", False)})
        if self._closed:
            raise MemoryProxyError("TURN_REVOKED")
        scope = _scope(data, self.desktop_config.identity_epoch, session, turn)
        if serial != self._serial:
            # A finished turn may still hand off its QA using its original binding.
            # Never install that binding in a newer turn.
            return scope, ""
        binding = scope.binding
        self.current_scope = scope
        if not binding["automaticAtStart"] or binding["source"] == "unavailable":
            self._prompt = None
            self.memory_history.set_scope(None, prompt_type="session")
            self.memory_history.offer("")
            return scope, ""
        if data.get("preload_live") is True or self._native_grant:
            # The packet from the durable tool binding can only narrow a live
            # native permit. Only the control stream supplies private prompt text.
            self._apply_native_view()
            return scope, ""
        self._authorize_preload(scope)
        self._sections = data.get("sections", {})
        if self.memory_history.frozen:
            return scope, ""
        return scope, format_sections(self._sections, scope)

    def _preload(self, limit: int) -> str:
        # 工作线程计算预算时，事件循环可能同时清理本轮授权。
        scope, sections = self.current_scope, self._sections
        if scope is None or limit < 1:
            return ""
        return format_sections(sections, scope, max_chars=limit)

    def _visibility(self, read: CoreRead, active: bool, request_id: str) -> asyncio.Task | None:
        prior = self._records.get(read.read_id)
        if prior is None or self._closed:
            if active:
                raise MemoryProxyError("CORE_READ_REQUIRED")
            return None
        _, scope, _ = prior
        payload = {"binding": dict(scope.binding), "path": read.path, "read_id": read.read_id,
                   "content_sha256": read.content_sha256, "model_request_id": request_id}
        previous = self._control_tail

        async def send():
            if previous is not None:
                await asyncio.gather(asyncio.shield(previous), return_exceptions=True)
            result = await self.transport.request("visibility/commit" if active else "visibility/revoke", payload)
            if result.get("read_id") != read.read_id or result.get("state") != ("active" if active else "revoked"):
                raise MemoryProxyError("CORE_READ_REQUIRED")
            return result

        task = asyncio.create_task(send(), name="memory-visibility")
        self._control_tail = task
        self._control_tasks.add(task)

        def finished(done):
            self._control_tasks.discard(done)
            if not done.cancelled() and done.exception() is not None:  # Also raised by guard.require.
                self.log_failure("visibility_commit" if active else "visibility_revoke", "unconfirmed")

        task.add_done_callback(finished)
        return task

    @staticmethod
    def _record(data: dict[str, Any], path: str) -> dict[str, Any]:
        content = data.get("content")
        exists = data.get("exists")
        if (not isinstance(content, str) or len(content.encode("utf-8")) > 32 * 1024 * 1024
                or type(exists) is not bool or data.get("path") != "memory://" + path):
            raise MemoryProxyError("MEMORY_PROXY_INVALID_RESPONSE")
        revision = "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest() if exists else "absent"
        if data.get("revision") != revision or not exists and content:
            raise MemoryProxyError("MEMORY_PROXY_INVALID_RESPONSE")
        return {"content": content, "exists": exists, "revision": revision}

    async def read_memory(self, path: str) -> dict[str, Any]:
        match = re.fullmatch(DATE_READ_PATH_PATTERN, path) if isinstance(path, str) else None
        if match is None:
            return await self.read_core_memory(path)

        day = match[1]
        try:
            date.fromisoformat(day)
        except ValueError as exc:
            raise MemoryProxyError("INVALID_ARGUMENT") from exc
        scope = self._binding(cloud=True)
        data = await self.transport.request("date/read", {"binding": dict(scope.binding), "date": day})
        if self.current_scope is not scope:
            raise MemoryProxyError("TURN_REVOKED")
        content, exists, truncated = data.get("content"), data.get("exists"), data.get("truncated")
        if (data.get("date") != day or not isinstance(content, str) or len(content) > 4000
                or type(exists) is not bool or type(truncated) is not bool or not exists and (content or truncated)):
            raise MemoryProxyError("MEMORY_PROXY_INVALID_RESPONSE")
        return {"path": f"date-memory/{day}.md", "date": day, "content": content,
                "exists": exists, "truncated": truncated}

    async def read_core_memory(self, path: str) -> dict[str, Any]:
        self._validate_core_tool_path(path)
        scope = self._binding(cloud=True)
        async with self._core_file_locks[path]:
            self.model_input_guard.forget(path)
            for key, prior in tuple(self._records.items()):
                if prior[0].path == path:
                    self._records.pop(key)
            data = await self.transport.request("core/read", {"binding": dict(scope.binding), "path": path})
            if self.current_scope is not scope:
                raise MemoryProxyError("TURN_REVOKED")
            record = self._record(data, path)
            if not _uuid(data.get("read_id")) or data["read_id"] in self._records:
                raise MemoryProxyError("MEMORY_PROXY_INVALID_RESPONSE")
            model = {"path": path, **record, "read_id": data["read_id"], **self._core_rule_fields(path)}
            read = CoreRead(path, data["read_id"], hashlib.sha256(record["content"].encode()).hexdigest(), model_json(model))
            self._records[read.read_id] = (read, scope, record)
            try:
                self.model_input_guard.admit(read)
            except BaseException:
                self._records.pop(read.read_id, None)
                raise
            return model

    async def _update_core_memory(self, path: str, operation: str, *, content: str = "", old_text: str = "",
                                  new_text: str = "") -> dict[str, Any]:
        self._validate_core_tool_path(path)
        scope = self._binding(cloud=True)
        async with self._core_file_locks[path]:
            read = await self.model_input_guard.require(path)
            prior = self._records.get(read.read_id)
            if prior is None or prior[1] is not scope or self.current_scope is not scope:
                raise MemoryProxyError("CORE_READ_REQUIRED")
            record = prior[2]
            if operation == "edit" and not record["exists"]:
                raise MemoryEditError("文件不存在，请用 memory_write 创建。")
            updated = (self._rewrite_core_content(record["content"], content) if operation == "write" else
                       self._edit_core_content(record["content"], self._ENTRY_OPEN_RE.sub("<mem>", old_text), new_text))
            if len(updated.encode("utf-8")) > 32 * 1024 * 1024:
                raise MemoryProxyError("BUDGET_EXCEEDED")
            check_tool_cancellation()
            self.model_input_guard.consume(path)
            try:
                data = await self.transport.request("core/mutate", {
                    "binding": dict(scope.binding), "path": path, "read_id": read.read_id,
                    "base_revision": record["revision"], "content": updated,
                })
                expected_hash = hashlib.sha256(updated.encode("utf-8")).hexdigest()
                if (data.get("path") != "memory://" + path or data.get("exists") is not True
                        or data.get("content_sha256") != expected_hash or data.get("revision") != "sha256:" + expected_hash):
                    raise MemoryProxyError("MEMORY_PROXY_INVALID_RESPONSE", outcome="unknown")
                if self.current_scope is not scope:
                    raise MemoryProxyError("TURN_REVOKED", outcome="unknown")
                return {"path": path, "operation": operation, "exists": True, "revision": data["revision"]}
            finally:
                self._visibility(read, False, "")
                self._records.pop(read.read_id, None)

    async def search_memory(self, query: str, *, limit: int = 6, mode: str = "general") -> list[Any]:
        if mode not in ("general", "original"):
            raise MemoryProxyError("INVALID_ARGUMENT")
        scope = self._binding(cloud=mode == "original")
        if not isinstance(query, str) or not query.strip() or type(limit) is not int or not 1 <= limit <= 20:
            raise MemoryProxyError("INVALID_ARGUMENT")
        if mode == "original" and self._general_search_scope is not scope:
            raise MemoryProxyError("GENERAL_SEARCH_REQUIRED")
        payload = {"binding": dict(scope.binding), "query": query, "limit": limit}
        operation = "search"
        if mode == "original":
            if scope.original_search_via_mode:
                payload["mode"] = mode
            else:
                operation = "search/original"
        try:
            data = await self.transport.request(operation, payload)
        except MemoryProxyError:
            # A failed lookup yields no evidence. Cancellation must not unlock fallback.
            if mode == "general" and self.current_scope is scope:
                self._general_search_scope = scope
            raise
        if mode == "general" and self.current_scope is scope:
            self._general_search_scope = scope
        if self.current_scope is not scope or not isinstance(data.get("results"), list):
            raise MemoryProxyError("MEMORY_PROXY_INVALID_RESPONSE")
        if "mode" in payload and data.get("mode") != mode:
            raise MemoryProxyError("MEMORY_PROXY_INVALID_RESPONSE")
        return data["results"]

    async def managed_read(self, entry_ref: str, version: str, offset: int = 0, limit: int = 2000) -> dict[str, Any]:
        scope = self._binding()
        if (not _identifier(entry_ref) or not _identifier(version) or type(offset) is not int or offset < 0
                or type(limit) is not int or not 1 <= limit <= 4000):
            raise MemoryProxyError("INVALID_ARGUMENT")
        data = await self.transport.request("managed/read", {"binding": dict(scope.binding), "entry_ref": entry_ref,
                                                             "version": version, "offset": offset, "limit": limit})
        if self.current_scope is not scope:
            raise MemoryProxyError("TURN_REVOKED")
        return data

    async def experience_search(self, query: str, limit: int = 6) -> dict[str, Any]:
        scope = self._binding(cloud=True)
        if not isinstance(query, str) or not query.strip() or type(limit) is not int or not 1 <= limit <= 20:
            raise MemoryProxyError("INVALID_ARGUMENT")
        data = await self.transport.request("experience/search", {"binding": dict(scope.binding), "query": query, "limit": limit})
        if self.current_scope is not scope:
            raise MemoryProxyError("TURN_REVOKED")
        return data

    async def handoff(self, scope: TurnScope, user: str, assistant: str, timestamp: int,
                      *, evidence: dict[str, Any] | None = None,
                      input_facts: dict[str, Any] | None = None) -> dict[str, Any]:
        if not scope.learnable:
            raise MemoryProxyError("MEMORY_READ_ONLY")
        if ((not user.strip() and (not input_facts or not evidence or evidence.get("status") != "captured"))
                or not assistant.strip() or len((user + assistant).encode()) > 256 * 1024):
            raise MemoryProxyError("BUDGET_EXCEEDED")
        clean_user, clean_assistant = _redact(user), _redact(assistant)
        if "[REDACTED]" in (clean_user, clean_assistant) or _redact(input_facts) != input_facts:
            return {"event_id": scope.qa_event_id, "state": "skipped_redacted"}
        payload = {"binding": dict(scope.binding), "event_id": scope.qa_event_id,
                   "user": clean_user, "assistant": clean_assistant, "timestamp": timestamp}
        if evidence is not None:
            payload["evidence"] = evidence
        if input_facts is not None:
            payload["input_facts"] = input_facts
        data = await self.transport.request("qa/evidence" if evidence is not None else "qa", payload)
        if (data.get("event_id") != scope.qa_event_id or data.get("state") not in {"accepted", "durable_unknown"}
                or data.get("state") == "accepted" and not _identifier(data.get("source_id"))):
            raise MemoryProxyError("MEMORY_PROXY_INVALID_RESPONSE", outcome="unknown")
        return data

    async def close_turn(self, scope: TurnScope) -> None:
        try:
            await self.transport.request("turn/close", {"binding": dict(scope.binding)})
        except Exception:
            self.log_failure("turn_close", "unconfirmed")

    def end_turn(self) -> None:
        self._prompt = None
        self._native_grant = False
        self._receipt = (0, None)
        self._allow_preview = False
        self.context_task = None
        self._prompt_waited = False
        self.model_input_guard.reset()
        self._records.clear()
        self.current_scope = None
        self._general_search_scope = None
        self._sections = {}
        self.memory_history.set_scope(None, prompt_type="session")
        self._serial += 1

    async def aclose(self) -> None:
        self.end_turn()
        self._closed = True
        if self._watch:
            self._watch.cancel()
            await asyncio.gather(self._watch, return_exceptions=True)
        tasks = tuple(self._control_tasks)
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=3)
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        self.transport.close()
