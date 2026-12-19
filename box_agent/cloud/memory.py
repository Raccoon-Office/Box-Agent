"""Run-scoped service transport for the shared core-memory tools and visibility guard."""
from __future__ import annotations

import hashlib
import logging
from typing import Any

from ..desktop_memory.backend import model_json
from ..desktop_memory.tools import DesktopMemoryTool
from ..desktop_memory.transport import MemoryProxyError
from ..desktop_memory.visibility import CoreRead, CoreVisibilityGuard
from ..memory import MemsenseMemoryBackend, MemoryEditError
from .contracts import Json
from .delegation import SessionExecutor


class AssistantMemorySearch(DesktopMemoryTool):
    """The assistant has access to memory, never to the original chat transcript."""

    @property
    def description(self) -> str:
        return "搜索已授权的记忆条目。证据不足时请向用户澄清。"

    @property
    def parameters(self) -> Json:
        schema = super().parameters
        schema["properties"]["mode"] = {"type": "string", "enum": ["general"], "default": "general"}
        return schema


class ServiceMemory:
    context_task = None
    capabilities = frozenset({"read", "write", "edit", "search"})

    def __init__(self, executor: SessionExecutor):
        self.executor = executor
        self.records: dict[str, Json] = {}
        self.requests: dict[str, str] = {}
        self.model_input_guard = CoreVisibilityGuard(self._visible)

    @staticmethod
    def log_failure(operation: str, reason: str) -> None:
        logging.getLogger(__name__).warning("memory operation=%s reason=%s", operation, reason)

    def _visible(self, read: CoreRead, active: bool, request_id: str) -> None:
        if active:
            self.requests[read.path] = request_id
        else:
            self.requests.pop(read.path, None)

    def revoke(self) -> None:
        self.model_input_guard.reset()
        self.records.clear()
        self.requests.clear()

    async def read_memory(self, path: str) -> Json:
        self.model_input_guard.forget(path)
        data = await self.executor.call("memory.read", {"path": path})
        if data.get("path") != path or not self.executor.memory_allowed:
            raise MemoryProxyError("CORE_READ_REQUIRED")
        if path not in ("user.md", "memory.md"):
            return data
        if not all(isinstance(data.get(k), str) and data[k] for k in ("read_id", "revision")) or not isinstance(
            data.get("content"), str
        ):
            raise MemoryProxyError("CORE_READ_REQUIRED")
        read = CoreRead(path, data["read_id"], hashlib.sha256(data["content"].encode()).hexdigest(), model_json(data))
        self.model_input_guard.admit(read)
        self.records[path] = data
        return data

    async def _mutate(self, path: str, **args: str) -> Json:
        read = await self.model_input_guard.require(path)
        record = self.records[path]
        if read.read_id != record["read_id"] or not self.executor.memory_allowed:
            raise MemoryProxyError("CORE_READ_REQUIRED")
        if "content" in args:
            value = MemsenseMemoryBackend._rewrite_core_content(record["content"], args["content"])
        else:
            if record.get("exists") is False:
                raise MemoryEditError("文件不存在，请用 memory_write 创建。")
            value = MemsenseMemoryBackend._edit_core_content(record["content"], **args)
        self.model_input_guard.consume(path)
        self.records.pop(path)
        return await self.executor.call("memory.write", {
            "path": path, "content": value, "read_id": read.read_id, "base_revision": record["revision"],
            "content_sha256": read.content_sha256, "model_request_id": self.requests.pop(path),
        })

    async def write_core_memory(self, path: str, content: str) -> Json:
        return await self._mutate(path, content=content)

    async def edit_core_memory(self, path: str, old_text: str, new_text: str) -> Json:
        return await self._mutate(path, old_text=old_text, new_text=new_text)

    async def search_memory(self, query: str, limit: int = 6, mode: str = "general") -> Any:
        return await self.executor.call("memory.search", {"query": query, "mode": mode, "limit": limit})
