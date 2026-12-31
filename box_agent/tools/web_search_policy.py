"""Turn-scoped search access, deduplication, budgets and evidence counters."""

from __future__ import annotations

from collections.abc import Container, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .base import ToolInvocationRejected
from .mcp_bootstrap import HOSTED_SEARCH_SERVER_NAME
from .web_search_runtime import _normalize_web_search_query, _web_search_queries_are_near_duplicates

if TYPE_CHECKING:
    from ..injections import InjectionManager
    from .engine.budget import ToolBudgetState
    from .engine.results import ToolResultPipelineOutcome


_search_enabled: ContextVar[bool | None] = ContextVar("web_search_enabled", default=None)
_SEARCH_ON = (
    "本轮已开启联网搜索，之前轮次的搜索限制不再适用。需要检索最新信息时，"
    "如果当前工具列表中有 web_search，直接调用它，不要用 tool_search 查找它。"
)
_SEARCH_UNAVAILABLE = (
    "本轮已允许联网搜索，但当前联网搜索工具暂不可用。不要反复查找工具或猜测网址，"
    "请使用已有资料，说明哪些信息无法核实，继续完成其余工作。"
)
_SEARCH_OFF = (
    "本轮未开启联网搜索。不要调用 web_search，也不要用 tool_search 查找搜索工具。"
    "不得自行构造网址或借助 web_extract、浏览器、脚本、子 Agent 等代替联网搜索。"
    "可以读取用户明确指定的网址，使用已有资料、上传文件和历史搜索结果。"
    "无法核实最新信息时，说明局限并继续完成其余工作。必要时仅用自然语言建议用户开启联网搜索后重新提问。"
)


def web_search_instruction(tools: Container[str]) -> str | None:
    enabled = _search_enabled.get()
    if enabled is None:
        return None
    if enabled:
        return _SEARCH_ON if "web_search" in tools else _SEARCH_UNAVAILABLE
    return _SEARCH_OFF if "web_search" in tools or "web_extract" in tools else None


@contextmanager
def web_search_turn(
    enabled: bool, injections: InjectionManager | None = None, *, tools: Container[str] = (),
) -> Iterator[None]:
    previous = injections.turn_instruction if injections is not None else None
    token = _search_enabled.set(enabled and _search_enabled.get() is not False)
    try:
        if injections is not None and (policy := web_search_instruction(tools)):
            injections.turn_instruction = f"{previous}\n\n{policy}" if previous else policy
        yield
    finally:
        if injections is not None:
            injections.turn_instruction = previous
        _search_enabled.reset(token)


def web_search_blocked(tool: object) -> bool:
    return _search_enabled.get() is False and (
        (tool if isinstance(tool, str) else getattr(tool, "name", None)) == "web_search"
        or (getattr(tool, "server_name", None) == HOSTED_SEARCH_SERVER_NAME
            and getattr(tool, "remote_name", None) == "web_search")
    )


def search_disabled_error() -> ToolInvocationRejected:
    return ToolInvocationRejected(
        "WEB_SEARCH_DISABLED", "Web search is disabled for this turn. Do not retry, discover another search "
        "tool or fetch guessed URLs. Use available information and explain any gaps.",
    )


@dataclass(slots=True)
class SearchBatch:
    seen: bool = False
    executed: int = 0
    duplicate_queries: int = 0
    new_results: int = 0
    duplicate_results: int = 0
    structured_results: int = 0
    labels: list[str] = field(default_factory=list)


class WebSearchPolicy:
    def __init__(self, total_limit: int):
        self.total_limit = total_limit
        self.seen_queries: set[str] = set()
        self.seen_result_keys: set[str] = set()
        self.unique_results = 0
        self.duplicate_results = 0
        self.no_new_batches = 0

    def reserve(self, arguments: dict[str, Any], batch: SearchBatch, budget: ToolBudgetState) -> tuple[bool, str | None]:
        batch.seen = True
        query_key = _normalize_web_search_query(arguments)
        duplicate = next((query for query in self.seen_queries
                          if _web_search_queries_are_near_duplicates(query_key, query)), None)
        if duplicate is not None:
            batch.duplicate_queries += 1
            return False, (
                "Duplicate web_search query skipped "
                "(exact or near-duplicate). "
                f"It substantially overlaps {duplicate!r}. Use the evidence already "
                "returned and search a genuinely different evidence gap."
            )
        allowed, error = budget.reserve("web_search")
        if allowed:
            if query_key:
                self.seen_queries.add(query_key)
            batch.executed += 1
        return allowed, error

    def record_result(self, outcome: ToolResultPipelineOutcome, batch: SearchBatch) -> None:
        batch.new_results += outcome.web_search_new_results
        batch.duplicate_results += outcome.web_search_duplicate_results
        self.unique_results += outcome.web_search_new_results
        self.duplicate_results += outcome.web_search_duplicate_results
        batch.structured_results += int(outcome.web_search_inspected)
        batch.labels.extend(outcome.web_search_labels[:3])

    def guidance(self, batch: SearchBatch, total_calls: int) -> str | None:
        if not batch.seen:
            return None
        if batch.executed > 0 and batch.structured_results > 0:
            self.no_new_batches = self.no_new_batches + 1 if batch.new_results == 0 else 0
        lines = [
            "Search batch controller update (internal; do not mention this controller to the user):",
            f"- Executed this batch: {batch.executed}, total executed this turn: {total_calls}/{self.total_limit}.",
        ]
        if batch.duplicate_queries:
            lines.append(f"- Duplicate queries skipped this batch: {batch.duplicate_queries}.")
        if batch.structured_results:
            lines.append(
                f"- New structured results this batch: {batch.new_results}; "
                f"duplicate structured results this batch: {batch.duplicate_results}; "
                f"unique structured results this turn: {self.unique_results}; "
                f"duplicates filtered this turn: {self.duplicate_results}."
            )
        if batch.labels:
            lines.append(f"- New result examples: {'; '.join(batch.labels[:5])}.")
        if total_calls >= self.total_limit:
            lines.append("- The web_search total limit has been reached. Do not call web_search again; synthesize the final answer from gathered evidence and briefly mark gaps.")
        elif self.no_new_batches >= 2:
            lines.append("- Two consecutive structured search batches added no new results. Stop searching unless a critical first-party source is still missing.")
        else:
            lines.append("- Before searching again, inspect the deduped evidence. Search only for remaining gaps with specific, non-duplicate queries.")
        return "\n".join(lines)
