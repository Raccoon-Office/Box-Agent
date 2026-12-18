"""Named desktop memory tools; identity and write qualification stay private."""

from __future__ import annotations

import asyncio
from typing import Any

from ..memory import MemoryEditError
from ..tools.base import Tool, ToolResult
from ..tools.memory_tool import ExternalMemoryTool
from .backend import DATE_READ_PATH_PATTERN, model_json
from .transport import MemoryProxyError


class DesktopMemoryTool(ExternalMemoryTool):
    def __init__(self, backend, operation: str) -> None:
        self._backend, self.operation = backend, operation

    @property
    def name(self) -> str:
        return "memory_" + self.operation

    @property
    def max_result_size_chars(self) -> float | None:
        # Full core reads have already passed final-input capacity admission.
        return float("inf") if self.operation == "read" else None

    @property
    def description(self) -> str:
        return {
            "read": ("完整读取 user.md 或 memory.md，也可用 date-memory/YYYY-MM-DD.md 按 UTC 日期读取当天摘要。"
                     "日期摘要只读。仅在目标日期返回 exists=false 时回答无摘要；空搜索结果或读取失败无法确认。"
                     "核心文件全文真正进入模型请求后才可修改，预载不代替读取。"),
            "write": "完整写入 user.md 或 memory.md；须先完整 memory_read 并取得资格，保护条目不得重写。每次写后必须重新读取。",
            "edit": ("追加、替换或删除 user.md 或 memory.md 的完整条目。修改前须先完整 memory_read 同一路径，"
                     "每次修改后重新读取。要求忘记时按 memory-guide 操作，确认条目已删除后再告知用户。保护项不得改删。"),
            "search": ("先用 general 搜索历史记忆。核对片段是否同时支持所问对象和具体答案。"
                       "若无结果、对象不符、信息冲突或需要逐字原文而证据不足，再用 original 和更具体的查询找原始问答。"
                       "不要只采用第一条；仍无可靠证据就说明无法确认。"),
            "managed_read": "按 entry_ref 和同一文件 version 分段读取用户维护条目，版本改变须重新搜索，不解锁自动核心修改。",
            "experience_search": "检索并校验可复用经验，返回适用的 Observation；独立于普通历史搜索，仅在线云端可用。",
        }[self.operation]

    @property
    def parameters(self) -> dict[str, Any]:
        purpose = "user.md 保存用户画像和稳定偏好，memory.md 保存长期指令、项目背景和已确认的决定。"
        path = {"type": "string", "enum": ["user.md", "memory.md"], "description": purpose}
        if self.operation == "read":
            properties = {"path": {
                "type": "string",
                "pattern": rf"^(?:user\.md|memory\.md|{DATE_READ_PATH_PATTERN})$",
                "description": purpose + "也可按 UTC 日期读取 date-memory/YYYY-MM-DD.md。",
            }}
            required = ["path"]
        elif self.operation == "write":
            properties = {"path": path, "content": {"type": "string", "description": "全部 <mem>...</mem> 条目，不带属性"}}
            required = list(properties)
        elif self.operation == "edit":
            properties = {
                "path": path,
                "old_text": {
                    "type": "string",
                    "description": "空字符串表示追加。替换或删除时用完整的 <mem>...</mem> 包裹原正文，唯一匹配连续条目。",
                },
                "new_text": {
                    "type": "string",
                    "description": "新增或替换的内容使用完整的 <mem>...</mem> 条目，标签不带属性，正文非空。空字符串表示删除。",
                },
            }
            required = list(properties)
        elif self.operation == "managed_read":
            properties = {"entry_ref": {"type": "string"}, "version": {"type": "string"},
                          "offset": {"type": "integer", "minimum": 0, "default": 0},
                          "limit": {"type": "integer", "minimum": 1, "maximum": 4000, "default": 2000}}
            required = ["entry_ref", "version"]
        else:
            properties = {"query": {"type": "string"},
                          "limit": {"type": "integer", "minimum": 1, "maximum": 20, "default": 6}}
            if self.operation == "search":
                properties["mode"] = {"type": "string", "enum": ["general", "original"], "default": "general",
                                      "description": "默认通用检索；证据不足时用 original 查原始问答。"}
            required = ["query"]
        return {"type": "object", "properties": properties, "required": required, "additionalProperties": False}

    async def execute(self, **arguments: Any) -> ToolResult:
        try:
            pending = self._backend.context_task
            if pending is not None and not pending.done():
                # Explicit tools can use a nearly-ready Host binding, but an
                # unavailable optional journal must never hold a model tool round.
                await asyncio.wait((pending,), timeout=3)
            method = {"read": "read_memory", "write": "write_core_memory", "edit": "edit_core_memory",
                      "search": "search_memory", "managed_read": "managed_read",
                      "experience_search": "experience_search"}[self.operation]
            data = await getattr(self._backend, method)(**arguments)
            content = model_json(data)
            return ToolResult(
                success=True,
                content=content,
                model_context=content,
                raw_output=data if isinstance(data, dict) else {"results": data},
                raw_output_notice_in_model=self.operation != "read",
            )
        except MemoryEditError as exc:
            return ToolResult(success=False, error=str(exc))
        except MemoryProxyError as exc:
            if self.operation == "search" and exc.code == "GENERAL_SEARCH_REQUIRED":
                return ToolResult(success=False, error="请先在本轮调用 memory_search 的 general 模式；证据不足时再查原始问答。")
            if self.operation in {"write", "edit"} and exc.code == "CORE_READ_REQUIRED":
                return ToolResult(
                    success=False,
                    error=("CORE_READ_REQUIRED: 请先对同一 path 调用 memory_read，"
                           "完整读取并核对当前条目后再修改。每次写入成功后都需要重新读取。"),
                    raw_output={"code": exc.code, "outcome": exc.outcome},
                )
            if self.operation in {"write", "edit"} and exc.code == "MEMORY_REVISION_CONFLICT":
                return ToolResult(
                    success=False,
                    error="MEMORY_REVISION_CONFLICT: 文件版本已变化，请先重新调用 memory_read 读取最新全文后再修改。",
                    raw_output={"code": exc.code, "outcome": exc.outcome},
                )
            return self._empty_result(exc.code)
        except Exception as exc:
            return self._empty_result(type(exc).__name__)


def create_desktop_memory_tools(backend, *, capabilities: frozenset[str] | None = None) -> list[Tool]:
    operations = ("read", "write", "edit", "search", "managed_read", "experience_search")
    return [DesktopMemoryTool(backend, op) for op in operations if capabilities is None or op in capabilities]
