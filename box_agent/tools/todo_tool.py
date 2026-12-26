"""Todo Tool - Task tracking for multi-step agent workflows.

Lets the agent decompose complex tasks into trackable items,
update progress, and stay oriented across long execution chains.

Design:
- Two tool classes share a single ``TodoStore`` (in-memory list).
- Store is injected at construction time — the wiring lives in setup.py.
- Optional ``persist_path`` makes the store survive restarts.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from ..session_log import run_session_write
from .base import Tool, ToolInvocationContext, ToolResult

if TYPE_CHECKING:
    from ..session_log import SessionLog


_VALID_STATUSES = ("pending", "in_progress", "completed", "blocked", "cancelled")
_VALID_PRIORITIES = ("high", "medium", "low")
_VALID_SOURCES = ("user", "required", "optional")
_MAX_TODO_MODEL_CONTEXT_CHARS = 12_000


def _todo_snapshot(items: list[dict]) -> dict[str, Any]:
    """Return a host-friendly todo snapshot payload."""
    normalized = [dict(item) for item in items]
    summary = {"total": len(normalized)}
    for status in _VALID_STATUSES:
        summary[status] = sum(item["status"] == status for item in normalized)
    return {
        "type": "todo_snapshot",
        "items": normalized,
        "summary": summary,
    }


# ── Shared store ────────────────────────────────────────────


def _todo_key(value: str, aliases: dict[str, str]) -> str:
    value = value.strip()
    if value.startswith("#") and value[1:].isdigit():
        return value[1:]
    return aliases.get(value, value)


def _validate_todo_records(items: Any) -> None:
    """Validate todo record shapes without enforcing workflow state."""
    if not isinstance(items, list):
        raise ValueError("Todo data must be a list.")

    seen_ids: set[str] = set()
    aliases: set[str] = set()
    for index, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"Todo #{index} must be an object.")

        todo_id = item.get("id")
        if (
            not isinstance(todo_id, str)
            or not todo_id.isdigit()
            or int(todo_id) < 1
            or str(int(todo_id)) != todo_id
        ):
            raise ValueError(f"Todo #{index} has an invalid id: {todo_id!r}.")
        if todo_id in seen_ids:
            raise ValueError(f"Duplicate todo id: {todo_id}.")
        seen_ids.add(todo_id)
        if "alias" in item:
            alias = item["alias"]
            if not isinstance(alias, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]{0,63}", alias):
                raise ValueError(f"Todo #{todo_id} requires a short symbolic alias.")
            if alias in aliases:
                raise ValueError(f"Duplicate todo alias: {alias}.")
            aliases.add(alias)

        task = item.get("task")
        if not isinstance(task, str) or not task.strip():
            raise ValueError(f"Todo #{todo_id} has no task.")
        status = item.get("status")
        if status not in _VALID_STATUSES:
            raise ValueError(f"Invalid status for todo #{todo_id}: {status}.")
        if status in ("blocked", "cancelled") and not (
            isinstance(item.get("reason"), str) and item["reason"].strip()
        ):
            raise ValueError(f"Todo #{todo_id} requires a reason for {status}.")
        priority = item.get("priority", "medium")
        if priority not in _VALID_PRIORITIES:
            raise ValueError(f"Invalid priority for todo #{todo_id}: {priority}.")
        created_at = item.get("created_at")
        if not isinstance(created_at, str) or not created_at.strip():
            raise ValueError(f"Todo #{todo_id} has no created_at timestamp.")


def _restored_items(items: list[dict]) -> dict[str, dict]:
    """Read historical snapshots without choosing a task or rewriting history."""
    _validate_todo_records(items)
    restored = {item["id"]: dict(item) for item in items}
    # Older snapshots have no source. Unknown metadata must not discard the list.
    for row in restored.values():
        if row.get("source") not in _VALID_SOURCES:
            row.pop("source", None)
    # Older snapshots could have multiple active rows. Retain their original
    # order and the first active row, leaving any additional ones pending.
    active = [row for row in restored.values() if row["status"] == "in_progress"]
    for row in active[1:]:
        row["status"] = "pending"
    return restored


def _context_item(item: dict) -> dict[str, Any]:
    """Return a bounded todo representation for model-only context."""
    task = str(item.get("task") or "")
    if len(task) > 500:
        task = task[:497] + "..."
    return {
        "id": item.get("id"),
        **({"alias": item["alias"]} if "alias" in item else {}),
        "task": task,
        **({"source": item["source"]} if "source" in item else {}),
        "status": item.get("status"),
        "priority": item.get("priority", "medium"),
        **({"reason": item["reason"][:500]} if item.get("reason") else {}),
    }


def _todo_snapshot_preview(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Keep todo identity/state, with active work first and bounded task text."""
    def item_preview(item: dict) -> dict[str, Any]:
        item = _context_item(item)
        item["task"] = item["task"].encode("utf-8", errors="replace").decode("utf-8")
        return item

    preview = {"type": "todo_snapshot", "summary": snapshot["summary"], "items": [], "preview": True}
    if "action" in snapshot:
        preview["action"] = snapshot["action"]
    for status in ("in_progress", "pending", "blocked", "completed", "cancelled"):
        for item in snapshot["items"]:
            if item["status"] != status:
                continue
            preview["items"].append(item_preview(item))
            if len(preview["items"]) > 64 or len(json.dumps(preview, ensure_ascii=False).encode("utf-8")) > 48 * 1024:
                preview["items"].pop()
                preview["omitted_items"] = len(snapshot["items"]) - len(preview["items"])
                return preview
    preview["omitted_items"] = len(snapshot["items"]) - len(preview["items"])
    return preview


class _MultipleInProgress(ValueError):
    """The proposed batch would leave more than one active task."""


class TodoStore:
    """Store the model's task states, with at most one active task."""

    def __init__(self, persist_path: Path | None = None):
        self._items: dict[str, dict] = {}
        self._persist_path = persist_path
        self._change_sink: Callable[[list[dict]], None] | None = None
        if persist_path and persist_path.exists():
            self._load()

    # -- internal helpers --------------------------------------------------

    def _save(self, items: list[dict]) -> None:
        if self._persist_path is None:
            return
        self._persist_path.parent.mkdir(parents=True, exist_ok=True)
        self._persist_path.write_text(
            json.dumps(items, indent=2, ensure_ascii=False), encoding="utf-8"
        )

    def _load(self) -> None:
        if self._persist_path is None:
            return
        try:
            self._items = _restored_items(json.loads(self._persist_path.read_text(encoding="utf-8")))
        except (OSError, UnicodeError, TypeError, ValueError) as exc:
            raise ValueError(f"Invalid persisted todo state in {self._persist_path}: {exc}") from exc

    def _commit(self, items: list[dict]) -> None:
        _validate_todo_records(items)
        active = [f"#{row['id']}" for row in items if row["status"] == "in_progress"]
        if len(active) > 1:
            raise _MultipleInProgress(
                f"Tasks {active[0]} and {active[1]} would both be in_progress."
                if len(active) == 2 else f"Tasks {', '.join(active)} would be in_progress."
            )
        # Publish the validated snapshot only after the persistence callback returns.
        self._save(items)
        if self._change_sink is not None:
            self._change_sink([dict(item) for item in items])
        self._items = {str(item["id"]): dict(item) for item in items}

    def restore(self, items: list[dict]) -> None:
        try:
            self._items = _restored_items(items)
        except (TypeError, ValueError):
            # After a rewind the previous list may belong to the discarded future.
            self._items = {}

    def set_change_sink(
        self,
        sink: Callable[[list[dict]], None] | None,
    ) -> None:
        self._change_sink = sink

    # -- public API --------------------------------------------------------

    def _aliases(self) -> dict[str, str]:
        return {row["alias"]: key for key, row in self._items.items() if "alias" in row}

    def apply_batch(self, action: str, todos: list[dict]) -> list[dict]:
        """Merge a model-directed batch on copies, then check the entire final state."""
        if action not in ("create", "update") or not isinstance(todos, list) or not todos:
            raise ValueError("Supply create or update and a non-empty todos array.")
        candidate = {key: dict(row) for key, row in self._items.items()}
        next_id = max(map(int, candidate), default=0) + 1
        aliases = self._aliases()
        touched: set[str] = set()
        now = datetime.now().isoformat()
        for patch in todos:
            if not isinstance(patch, dict) or not all(isinstance(v, str) for v in patch.values()):
                raise ValueError("Each todo must be an object with string fields.")
            if action == "create":
                if "task" not in patch or "status" not in patch:
                    raise ValueError("Create requires task and status. Omit id.")
                key = str(next_id)
                next_id += 1
                row = candidate[key] = {"id": key, "created_at": now}
                if "source" in patch:
                    if patch["source"] not in _VALID_SOURCES:
                        raise ValueError("Invalid todo source. Use user, required or optional.")
                    row["source"] = patch["source"]
                # Keep canonical numeric IDs stable for hosts and session recovery.
                # A supplied number must agree with the allocated ID.
                if "id" in patch and patch["id"].strip() != key:
                    alias = patch["id"].strip()
                    if not alias or alias.startswith("#") or alias.isdigit():
                        raise ValueError("Omit id on create. Numeric IDs are assigned automatically.")
                    row["alias"] = alias
            else:
                key = _todo_key(patch.get("id", ""), aliases)
                if key not in candidate:
                    raise ValueError(
                        'Each update needs its own existing id. Copy the id from todo_read, '
                        'e.g. {"id":"1","status":"completed"}.'
                    )
                if key in touched:
                    raise ValueError(f"Duplicate todo id: {key}.")
                if not ({"task", "status", "reason"} & patch.keys()):
                    raise ValueError(f"No fields to update for #{key}.")
                row = candidate[key]
                if "source" in patch and patch["source"] != row.get("source"):
                    raise ValueError(f"Todo #{key} keeps its original source. Omit source on update.")
                if row["status"] in ("completed", "cancelled") and any(
                    row.get(field) != patch[field].strip() for field in patch if field != "id"
                ):
                    raise ValueError(f"Todo #{key} is closed. Add a follow-up only for an unmet request or defect.")
            touched.add(key)
            if "task" in patch:
                row["task"] = patch["task"].strip()
            if "status" in patch:
                if row.get("status") != patch["status"]:
                    row.pop("reason", None)
                row["status"] = patch["status"]
            if "reason" in patch:
                if row["status"] not in ("blocked", "cancelled"):
                    raise ValueError("Only blocked or cancelled tasks accept a reason.")
                row["reason"] = patch["reason"].strip()
        items = list(candidate.values())
        # Historical lists may have repeated labels. IDs still distinguish
        # those rows, so a status-only update must not require renaming them.
        changed_labels = {
            candidate[key]["task"] for key in touched
            if key not in self._items or self._items[key]["task"] != candidate[key]["task"]
        }
        labels = [item["task"] for item in items if item["task"] in changed_labels]
        if len(labels) != len(set(labels)):
            raise ValueError("Duplicate task description. Use todo_read to check existing tasks.")
        if candidate != self._items:
            self._commit(items)
        return self.list()

    def get(self, todo_id: str) -> dict | None:
        item = self._items.get(_todo_key(todo_id, self._aliases()))
        return dict(item) if item is not None else None

    def list(self, status: str | None = None) -> list[dict]:
        items = [dict(item) for item in self._items.values()]
        if status:
            items = [i for i in items if i["status"] == status]
        return items


# ── Tools ───────────────────────────────────────────────────

class TodoWriteTool(Tool):
    """Append tasks or update existing tasks by ID in one validated batch."""

    uses_invocation_context = True

    def __init__(self, store: TodoStore):
        self._store = store
        self._session_log: SessionLog | None = None

    def configure_session_persistence(
        self,
        session_log: SessionLog,
        items: list[dict],
    ) -> None:
        self._session_log = session_log
        self._store.restore(items)

        def persist(current: list[dict]) -> None:
            session_log.append("todo/write", {"todos": current})
            session_log.flush()

        self._store.set_change_sink(persist)

    @property
    def name(self) -> str:
        return "todo_write"

    @property
    def description(self) -> str:
        return (
            "Create and update a user-visible task list for multi-step work.\n\n"
            "Use 'create' to append tasks and 'update' to modify existing tasks by ID. "
            "Mark a task in_progress before starting it and completed once verified. "
            "Keep at most one task in_progress. You can complete the current task and start the next in one update. "
            "Provide a reason for blocked or cancelled tasks. "
            "Only call this tool when the list changes."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "additionalProperties": False,
            "required": ["action", "todos"],
            "properties": {
                "action": {"type": "string", "enum": ["create", "update"]},
                "criteria": {
                    "type": "array", "maxItems": 50, "items": {"type": "string", "maxLength": 240},
                    "description": "First plan: short verbatim user excerpts, one per deliverable requirement. "
                                   "Zero-based criterion_index, independent of todo IDs. Later only append omissions.",
                },
                "todos": {
                    "type": "array", "minItems": 1,
                    "items": {
                        "type": "object", "additionalProperties": False,
                        "properties": {
                            "id": {"type": "string", "description": "Omit on create. Required on update."},
                            "task": {"type": "string", "description": "Required for create."},
                            "source": {
                                "type": "string", "enum": list(_VALID_SOURCES),
                                "description": "On create: user request, required step or fix, or optional enhancement.",
                            },
                            "status": {
                                "type": "string", "enum": list(_VALID_STATUSES),
                                "description": "Required for create.",
                            },
                            "reason": {"type": "string", "description": "Required for blocked or cancelled."},
                        },
                    },
                },
            },
        }

    async def _invoke_validated(self, arguments: dict, *, context: ToolInvocationContext | None) -> ToolResult:
        result = await self.execute(arguments["action"], arguments["todos"])
        if result.success and context is not None and context.execution_review and arguments.get("criteria"):
            note = context.execution_review.record_criteria(arguments["criteria"])
            result.model_context = (note + "\n" + result.model_context)[:_MAX_TODO_MODEL_CONTEXT_CHARS]
        return result

    async def execute(self, action: str, todos: list[dict]) -> ToolResult:
        try:
            items = await run_session_write(self._session_log, self._store.apply_batch, action, todos)
        except _MultipleInProgress as exc:
            retry = "Update them together." if action == "update" else "Retry create with the other tasks pending."
            message = f"{exc} Keep at most one. No changes applied. {retry}"
            return ToolResult(success=False, error=f"MULTIPLE_IN_PROGRESS: {message}", model_context=message)
        except ValueError as exc:
            return ToolResult(success=False, error=f"{exc} No changes applied. Check todo_read.")
        snapshot = {**_todo_snapshot(items), "action": action}
        summary = snapshot["summary"]
        actionable = [item for item in items if item["status"] in ("pending", "in_progress")]
        if actionable and all(item.get("source") == "optional" for item in actionable):
            hint = ("Optional work is not a delivery requirement. Cancel unnecessary enhancements with a reason. "
                    "Check any blocked requirements separately.")
        elif summary["in_progress"]:
            hint = "Verify actual work before completing it and select the next task."
        elif summary["pending"]:
            hint = "No task is in_progress. Mark the next task in_progress when you start it."
        elif summary["blocked"]:
            hint = "Only blocked work remains. Review alternatives or report what is needed."
        else:
            hint = ("No open tasks. Compare existing evidence with the request. Add work only for an unmet "
                    "requirement or a concrete defect. Otherwise deliver the verified result.")
        preview = _todo_snapshot_preview(snapshot)
        context = f"Todo {action} succeeded. {summary}\n{hint}\n"
        omitted_hint = "Use todo_read for omitted tasks."
        for item in preview["items"]:
            line = json.dumps(item, ensure_ascii=False) + "\n"
            if len(context) + len(line) + len(omitted_hint) > _MAX_TODO_MODEL_CONTEXT_CHARS:
                context += omitted_hint
                break
            context += line
        else:
            if preview["omitted_items"]:
                context += omitted_hint
        return ToolResult(
            success=True,
            content=f"Todo {action} succeeded. {summary}",
            raw_output=snapshot,
            raw_output_preview=preview,
            model_context=context,
        )


class TodoReadTool(Tool):
    """Read the current todo list."""

    parallel_safe = True

    def __init__(self, store: TodoStore):
        self._store = store

    @property
    def name(self) -> str:
        return "todo_read"

    @property
    def description(self) -> str:
        return (
            "Read the current task list and statuses. "
            "Use when you need to recover task details or IDs."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "todo_id": {
                    "type": "string",
                    "description": "Optional: get a single item by ID.",
                },
                "status": {
                    "type": "string",
                    "enum": list(_VALID_STATUSES),
                    "description": "Optional: filter by status.",
                },
            },
        }

    def compaction_state(self) -> tuple[str, str]:
        items = self._store.list()
        content = self._format_items(items) if items else "No todo items."
        return "Todo", content

    async def execute(self, todo_id: str | None = None, status: str | None = None) -> ToolResult:
        all_items = self._store.list()
        snapshot = _todo_snapshot(all_items)

        # Single item lookup
        if todo_id:
            item = self._store.get(todo_id)
            if item is None:
                return ToolResult(success=False, error=f"Todo #{todo_id} not found.")
            return ToolResult(
                success=True,
                content=self._format_items([item]),
                raw_output=snapshot,
                raw_output_preview=_todo_snapshot_preview(snapshot),
            )

        # List (optionally filtered)
        items = [item for item in all_items if status is None or item["status"] == status]
        if not items:
            label = f" ({status})" if status else ""
            return ToolResult(
                success=True,
                content=f"No todo items{label}.",
                raw_output=snapshot,
                raw_output_preview=_todo_snapshot_preview(snapshot),
            )
        return ToolResult(
            success=True,
            content=self._format_items(items),
            raw_output=snapshot,
            raw_output_preview=_todo_snapshot_preview(snapshot),
        )

    @staticmethod
    def _format_items(items: list[dict]) -> str:
        status_icon = {"pending": "○", "in_progress": "◑", "completed": "●",
                       "blocked": "⊘ blocked", "cancelled": "× cancelled"}
        lines = []
        for item in items:
            icon = status_icon.get(item["status"], "?")
            pri = f" [{item['priority']}]" if item.get("priority", "medium") != "medium" else ""
            reason = f" ({item['reason']})" if item.get("reason") else ""
            source = f" [{item['source']}]" if item.get("source") else ""
            lines.append(f"  {icon} #{item['id']} {item['task']}{source}{pri}{reason}")

        # Summary line
        total = len(items)
        done = sum(1 for i in items if i["status"] == "completed")
        active = sum(1 for i in items if i["status"] == "in_progress")
        pending = sum(1 for i in items if i["status"] == "pending")
        summary = f"Total: {total} | ● {done} done · ◑ {active} active · ○ {pending} pending"
        for status in ("blocked", "cancelled"):
            count = sum(i["status"] == status for i in items)
            if count:
                summary += f" · {count} {status}"

        return "\n".join(lines) + "\n" + summary
