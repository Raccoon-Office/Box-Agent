"""Session-log projection of direct membership and individual dispatches."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass, field
import json
import time
from typing import Any
from uuid import uuid4

from ..session_log import SessionLog, run_session_write
from ..tool_result_storage import DEFAULT_MAX_RESULT_SIZE_CHARS
from .delegations import DELEGATION_TOOL_NAMES

DEFAULT_DETAIL_PAGE_CHARS = DEFAULT_MAX_RESULT_SIZE_CHARS


def now() -> float:
    return time.time()


@dataclass
class Dispatch:
    worker_id: str
    dispatch_id: str
    owner: str
    parent_id: str
    request_id: str
    title: str
    alias: str
    model: str
    child_log: str
    call_key: str
    signature: str
    created: float = field(default_factory=now)
    updated: float = field(default_factory=now)
    started: bool = False
    status: str = "running"
    activity: str = "Queued"
    text: str = ""
    receipts: list[dict[str, Any]] = field(default_factory=list)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    ended: float | None = None
    delivered: bool = False
    execution: dict[str, Any] | None = field(default_factory=lambda: dict(
        total_calls=0, ok_calls=0, failed_calls=0, rejected_calls=0, tools=[],
    ))

    def tool_counts(self, name: str) -> dict[str, Any]:
        assert self.execution is not None
        tools = self.execution["tools"]
        for counts in tools:
            if counts["name"] == name:
                return counts
        counts = dict(name=name, ok=0, failed=0, rejected=0)
        tools.append(counts)
        return counts

    def record_result(self, name: str, *, executed: bool, success: bool) -> None:
        if name in DELEGATION_TOOL_NAMES:
            return
        assert self.execution is not None
        outcome = "rejected"
        if executed:
            self.execution["total_calls"] += 1
            outcome = "ok" if success else "failed"
        self.execution[outcome + "_calls"] += 1
        self.tool_counts(name)[outcome] += 1

    def record_incomplete(self, name: str) -> None:
        assert self.execution is not None
        self.execution["incomplete_calls"] = self.execution.get("incomplete_calls", 0) + 1
        counts = self.tool_counts(name)
        counts["incomplete"] = counts.get("incomplete", 0) + 1

    def record_stopped_on_exit(self, name: str) -> None:
        if name in DELEGATION_TOOL_NAMES:
            return
        assert self.execution is not None
        self.execution["total_calls"] += 1
        self.execution["stopped_on_exit_calls"] = self.execution.get("stopped_on_exit_calls", 0) + 1
        counts = self.tool_counts(name)
        counts["stopped_on_exit"] = counts.get("stopped_on_exit", 0) + 1

    def include_subtask(self, child: Dispatch) -> None:
        assert self.execution is not None
        ledger = child.execution
        summary: dict[str, Any] = dict(dispatch_id=child.dispatch_id, status=child.status)
        self.execution.setdefault("subtasks", []).append(summary)
        if ledger is None:
            summary["execution"] = None
            return
        self.execution["total_calls"] += ledger["total_calls"]
        for key in ("ok_calls", "failed_calls", "rejected_calls", "incomplete_calls", "stopped_on_exit_calls"):
            if key in ledger:
                summary[key] = ledger[key]
                self.execution[key] = self.execution.get(key, 0) + ledger[key]
        for tool in ledger["tools"]:
            counts = self.tool_counts(tool["name"])
            for key in ("ok", "failed", "rejected", "incomplete", "stopped_on_exit"):
                if key in tool:
                    counts[key] = counts.get(key, 0) + tool[key]

    def short(self) -> dict[str, str]:
        return dict(worker_id=self.worker_id, dispatch_id=self.dispatch_id,
                    title=self.title, status=self.status)

    def detail(self, page: int = 1, *, page_chars: int = DEFAULT_DETAIL_PAGE_CHARS) -> dict[str, Any]:
        if type(page_chars) is not int or page_chars < 1:
            raise ValueError("page_chars must be a positive integer")
        start = (page - 1) * page_chars
        if page < 1 or (page > 1 and start >= len(self.text)):
            return dict(error="INVALID_ARGUMENTS", hint="Use an existing page, starting at 1.")
        at = self.ended or now()
        detail = dict(**self.short(), activity=self.activity,
                      elapsed_s=max(0, int(at - self.created)), idle_s=max(0, int(at - self.updated)),
                      text=self.text[start:start + page_chars] if self.ended else None,
                      next_page=page + 1 if len(self.text) > start + page_chars else None,
                      receipts=self.receipts.copy(), execution=deepcopy(self.execution),
                      artifacts=[a["rel_path"] for a in self.artifacts if a.get("rel_path")])
        if (self.ended and self.status == "completed" and isinstance(self.execution, dict)
                and self.execution.get("total_calls", 0) == 0):
            detail["note"] = "No business tool was executed in this dispatch."
        return detail


class DelegationStore:
    """Single writer on the session loop. Live progress is never a persistence barrier."""

    def __init__(self, log: SessionLog | None) -> None:
        self.log = log
        self.records: dict[str, Dispatch] = {}
        self.cursors: dict[str, tuple[str, str | None, int, int]] = {}
        self.revision = 0
        if log:
            for event in log.events_of_type("orchestration/dispatch"):
                row = Dispatch(**{"execution": None, **event["data"]})
                self.records[row.dispatch_id] = row
            for event in log.events_of_type("orchestration/delivered"):
                for key in event["data"]["dispatches"]:
                    self.records[key].delivered = True

    async def append(self, kind: str, data: dict[str, Any]) -> None:
        if self.log is None:
            return
        def write():
            self.log.append("orchestration/" + kind, data)
            self.log.flush()
        await run_session_write(self.log, write)

    async def save(self, row: Dispatch) -> None:
        self.revision += 1
        await self.append("dispatch", asdict(row))

    def members(self, owner: str) -> dict[str, Dispatch]:
        latest = {}
        for row in self.records.values():
            if row.owner == owner and (row.started or not row.ended):
                latest[row.worker_id] = row
        return latest

    def recent(self, owner: str, seen: dict[str, str]) -> str:
        rows = sorted((r for r in self.members(owner).values() if r.ended and r.status != "unknown"),
                      key=lambda r: (r.ended, int(r.dispatch_id[1:])), reverse=True)
        selected = []
        result = "[]"
        for row in rows[:5]:
            selected.append(dict(worker_id=row.worker_id, dispatch_id=row.dispatch_id, title=row.title))
            attempt = json.dumps(selected, ensure_ascii=False, separators=(",", ":"))
            if len(attempt.encode("utf-8")) > 2048:
                break
            result = attempt
            seen[row.worker_id] = row.dispatch_id
        return result

    def listing(self, owner: str, seen: dict[str, str], worker_id: str | None = None,
                cursor: str | None = None) -> dict[str, Any]:
        latest = self.members(owner)
        if worker_id:
            rows = [r for r in self.records.values() if r.owner == owner and r.worker_id == worker_id]
            if not rows:
                return dict(error="NOT_VISIBLE", hint="List direct members first.")
        else:
            rows = sorted(latest.values(), key=lambda r: int(r.dispatch_id[1:]))
        rows.reverse()
        start = 0
        if cursor:
            entry = self.cursors.get(cursor)
            if not entry or entry[:3] != (owner, worker_id, self.revision):
                return dict(error="STALE", hint="Refresh the first page with the same member filter.")
            start = entry[3]
        page = rows[start:start+5]
        for row in page:
            if latest.get(row.worker_id) is row:
                seen[row.worker_id] = row.dispatch_id
        following = None
        if start + 5 < len(rows):
            following = uuid4().hex
            if len(self.cursors) >= 128:
                self.cursors.pop(next(iter(self.cursors)))
            self.cursors[following] = owner, worker_id, self.revision, start + 5
        return dict(items=[r.short() for r in page], next_cursor=following)

