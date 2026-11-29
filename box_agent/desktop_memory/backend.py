"""Desktop-owned memory backend with immutable per-turn host authorization."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import hashlib
import json
import secrets
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping
from uuid import UUID

from ..config import DesktopMemoryConfig, ExternalMemoryConfig
from ..memory import (
    MemsenseMemoryBackend, MemoryEditError, MemoryHistory, memsense_content_overhead, render_memsense_content,
)
from ..tools.base import check_tool_cancellation
from .evidence import _redact
from .preload import date_path, format_sections
from .transport import MemoryHostTransport, MemoryProxyError
from .visibility import CoreRead, DesktopInputGuard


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
    return TurnScope(MappingProxyType(dict(binding)), event)


def _managed_snapshot_sources(view: dict) -> set[str]:
    """Fingerprint the visible body so a stable or incomplete ref list cannot hide a deletion."""
    refs = view.get("continuation", {}).get("refs", [])
    if not isinstance(refs, list) or any(
        not isinstance(row, dict) or not _identifier(row.get("entry_ref")) for row in refs
    ):
        raise MemoryProxyError("MEMORY_PROXY_INVALID_RESPONSE")
    sources = {"entry:" + row["entry_ref"] for row in refs}
    content = view["content"].strip()
    # The paired Host formats each excerpt as "[ref @ version]\nbody". Only split an
    # unambiguous list. Opaque or partially indexed bodies use a single digest.
    headers = {f"[{row['entry_ref']} @ {row['version']}]": row["entry_ref"]
               for row in refs if _identifier(row.get("version"))}
    records = [part.partition("\n") for part in content.split("\n\n")]
    if (len(records) == len(refs) == len(headers)
            and {header for header, _, _ in records} == headers.keys()
            and all(separator for _, separator, _ in records)):
        for header, _, body in records:
            digest = hashlib.sha256(body.encode()).hexdigest()
            sources.add(f"entry-body:{headers[header]}:{digest}")
    else:
        sources.add("managed-body:" + hashlib.sha256(content.encode()).hexdigest())
    return sources
@dataclass
class _PageCursor:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    version: str | None = None
    # Only a restarted stream needs a token: an offset alone could belong
    # to a delayed caller that still holds a page from before the conflict.
    page_token: str | None = None

    def invalidate(self) -> None:
        self.version = None
        self.page_token = secrets.token_urlsafe(12)


class DesktopMemoryBackend(MemsenseMemoryBackend):
    """Reuse core-format helpers, never generic HTTP or a writable local manager."""

    backend_type = "desktop"

    def __init__(self, config: DesktopMemoryConfig) -> None:
        # Deliberately do not call ExternalMemoryBackend: it owns local corrections.
        self.desktop_config = config.model_copy(deep=True)
        self.config = ExternalMemoryConfig(context_max_chars=15400, max_retries=0)
        self.tenant_id = self.user_id = "desktop-host"
        self.corrections = None
        self.log_context: dict[str, str] = {}
        self.capabilities = frozenset({"recall", "read", "search", "save", "write", "edit"})
        self.transport = MemoryHostTransport(Path(config.bootstrap_file), config.identity_epoch, on_revoked=self._revoked)
        self.memory_history = MemoryHistory("desktop")
        self.model_input_guard = DesktopInputGuard(
            self._visibility, self._preload, history=self.memory_history, can_read=self._can_read_core,
        )
        self.current_scope: TurnScope | None = None
        self._sections: dict[str, Any] = {}
        self._page_cursors: dict[str, _PageCursor] = {}
        self._serial = 0
        self._core_file_locks = {path: asyncio.Lock() for path in self.core_tool_paths}
        self._records: dict[str, tuple[CoreRead, TurnScope, dict[str, Any]]] = {}
        self._control_tail: asyncio.Task | None = None
        self._control_tasks: set[asyncio.Task] = set()
        self._closed = False

    def clone_for_session(self) -> DesktopMemoryBackend:
        return type(self)(self.desktop_config)

    def _revoked(self, code: str, payload: dict[str, Any]) -> None:
        if code == "TURN_REVOKED":
            scope = self.current_scope
            if scope is None or payload.get("binding") != dict(scope.binding):
                return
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

    def _can_read_core(self) -> bool:
        try:
            self._binding(cloud=True)
        except MemoryProxyError:
            return False
        return True

    async def load_context(self, *, query: str, for_system_prompt: bool = False, **context: Any) -> str:
        self.model_input_guard.reset()
        self._records.clear()
        self.current_scope = None
        self._sections = {}
        self._page_cursors.clear()
        self.memory_history.set_scope(None)
        if not getattr(self, "context_attempt_durable", True):
            raise MemoryProxyError("MEMORY_ATTEMPT_NOT_DURABLE")
        self._serial += 1
        serial = self._serial
        session, turn = context.get("session_id"), context.get("turn_id")
        if not _identifier(session) or not _identifier(turn) or not isinstance(query, str):
            raise MemoryProxyError("INVALID_ARGUMENT")
        data = await self.transport.request("context", {"session_id": session, "turn_id": turn, "query": query,
                                                        "recall": {"recent_days": self.config.date_memory_load_days, "experience_limit": 0 if for_system_prompt else 3},
                                                        "require_existing": getattr(self, "context_requires_existing", False)})
        if serial != self._serial or self._closed:
            raise MemoryProxyError("TURN_REVOKED")
        scope = _scope(data, self.desktop_config.identity_epoch, session, turn)
        memsense_prompt = for_system_prompt and scope.binding["source"] == "cloud"
        content = format_sections(data.get("sections"), scope, memsense_prompt=memsense_prompt)
        snapshot_sources = None
        if memsense_prompt:
            snapshot_sources = {key for key, view in data["sections"].items()
                                if key in ("profile", "user_items", "dates", "automatic")
                                and view.get("status", "ok") == "ok" and view.get("content")}
            if "user_items" in snapshot_sources:
                snapshot_sources.update(_managed_snapshot_sources(data["sections"]["user_items"]))
        self.current_scope = scope
        self._sections = data["sections"]
        binding = scope.binding
        # 云端的用户维护条目可独立省略，该字段的错误不使其余分区的快照失效。
        if memsense_prompt and not self._sections:
            # 冷启动尚未取得任何分区；下一轮可重新尝试首次固定。
            return content
        if binding["automaticAtStart"] and binding["source"] != "unavailable" and not any(
            isinstance(view, dict) and view.get("status") == "error"
            for key, view in self._sections.items()
            if not memsense_prompt or key in ("profile", "automatic", "dates")
        ):
            # 轮次和请求标识每次都变。仅按宿主确认的身份、来源与授权版本隔离快照。
            self.memory_history.set_scope(tuple(binding.get(key) for key in (
                "accountKey", "officeIdentity", "identityEpoch", "subject", "source",
                "memoryGeneration", "automaticRevision", "onlineAtStart",
            )), prompt_type="memsense" if memsense_prompt else "default", snapshot_sources=snapshot_sources)
        return content

    def _preload(self, limit: int) -> str:
        # 工作线程计算预算时，事件循环可能同时清理本轮授权。
        scope, sections = self.current_scope, self._sections
        if scope is None or limit < 1:
            return ""
        return format_sections(sections, scope, max_chars=limit, trim_priority=True)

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

    async def read_memory(
        self, path: str, offset: int | None = None, limit: int | None = None,
        page_token: str | None = None,
    ) -> dict[str, Any]:
        """Bare core paths preserve the full-read/edit protocol. URI reads are read-only pages."""
        if not isinstance(path, str) or (page_token is not None and not _identifier(page_token)):
            raise MemoryProxyError("INVALID_ARGUMENT")
        if path in self.core_tool_paths and offset is None and limit is None and page_token is None:
            return await self.read_core_memory(path)
        name = path.removeprefix("memory://")
        if name not in self.core_tool_paths:
            day = name.removeprefix("date-memory/").removesuffix(".md")
            if date_path(day) != name:
                raise MemoryProxyError("INVALID_ARGUMENT")
        offset = 0 if offset is None else offset
        limit = 2000 if limit is None else limit
        if type(offset) is not int or not 0 <= offset <= 32 * 1024 * 1024 or type(limit) is not int or not 1 <= limit <= 4000:
            raise MemoryProxyError("INVALID_ARGUMENT")
        if page_token is not None and not offset:
            raise MemoryProxyError("INVALID_ARGUMENT")
        scope = self._binding()
        uri = "memory://" + name
        if scope.binding["source"] == "legacy_read_only":
            if page_token is not None:
                raise MemoryProxyError("INVALID_ARGUMENT")
            refs = self._sections.get("user_items", {}).get("continuation", {}).get("refs", [])
            if name != "memory.md" or not isinstance(refs, list) or len(refs) != 1 or not isinstance(refs[0], dict):
                raise MemoryProxyError("MEMORY_READ_ONLY")
            data = await self.managed_read(refs[0].get("entry_ref"), refs[0].get("version"), offset, limit)
            content = data.get("content")
            if not isinstance(content, str) or len(content) > limit or type(data.get("has_more")) is not bool:
                raise MemoryProxyError("MEMORY_PROXY_INVALID_RESPONSE")
            return {"path": uri, "content": content, "offset": offset,
                    "next_offset": offset + len(content), "eof": not data["has_more"]}
        self._binding(cloud=True)
        cursor = self._page_cursors.setdefault(uri, _PageCursor())
        async with cursor.lock:
            if self.current_scope is not scope:
                raise MemoryProxyError("TURN_REVOKED")
            if offset and page_token != cursor.page_token:
                raise MemoryProxyError("MEMORY_REVISION_CONFLICT")
            return await self._read_cloud_page(scope, name, uri, offset, limit, cursor)

    async def _read_cloud_page(
        self, scope: TurnScope, name: str, uri: str, offset: int, limit: int, cursor: _PageCursor,
    ) -> dict[str, Any]:
        version = cursor.version
        if version is None and cursor.page_token is None:
            if name in self.core_tool_paths:
                key = "profile" if name == "user.md" else "user_items"
                version = self._sections.get(key, {}).get("revision")
            else:
                version = next((day.get("revision") for day in self._sections.get("dates", {}).get("days", [])
                                if date_path(day["date"]) == name), None)
        if offset and not version:
            raise MemoryProxyError("MEMORY_REVISION_CONFLICT")
        payload = {"binding": dict(scope.binding), "path": uri, "offset": offset, "limit": limit}
        if version:
            payload["version"] = version
        try:
            data = await self.transport.request("managed/read", payload)
        except MemoryProxyError as error:
            if self.current_scope is scope and error.code == "MEMORY_REVISION_CONFLICT":
                cursor.invalidate()
            raise
        if self.current_scope is not scope:
            raise MemoryProxyError("TURN_REVOKED")
        content, end = data.get("content"), data.get("next_offset")
        if (data.get("path") != uri or not _identifier(data.get("version")) or not isinstance(content, str)
                or type(data.get("offset")) is not int or data["offset"] != offset or type(end) is not int
                or end != offset + len(content) or len(content) > limit or type(data.get("exists")) is not bool
                or type(data.get("eof")) is not bool or not data["eof"] and not content):
            raise MemoryProxyError("MEMORY_PROXY_INVALID_RESPONSE")
        pinned = cursor.version
        if pinned is not None and pinned != data["version"]:
            cursor.invalidate()
            raise MemoryProxyError("MEMORY_REVISION_CONFLICT")
        cursor.version = data["version"]
        page = {key: data[key] for key in ("path", "content", "exists", "offset", "next_offset", "eof")}
        if cursor.page_token is not None and not page["eof"]:
            page["page_token"] = cursor.page_token
        return page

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

    async def search_memory(self, query: str, *, limit: int = 6) -> list[Any]:
        scope = self._binding()
        if not isinstance(query, str) or not query.strip() or type(limit) is not int or not 1 <= limit <= 20:
            raise MemoryProxyError("INVALID_ARGUMENT")
        data = await self.transport.request("search", {"binding": dict(scope.binding), "query": query, "limit": limit})
        if self.current_scope is not scope or not isinstance(data.get("results"), list):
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
        self.model_input_guard.reset()
        self._records.clear()
        self.current_scope = None
        self._sections = {}
        self._page_cursors.clear()
        self.memory_history.set_scope(None)
        self._serial += 1

    async def aclose(self) -> None:
        self.end_turn()
        self._closed = True
        tasks = tuple(self._control_tasks)
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=3)
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        self.transport.close()
