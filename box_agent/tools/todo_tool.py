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

from ..context_resources import ResourceDescriptor
from ..session_log import run_session_write
from .base import Tool, ToolResult

if TYPE_CHECKING:
    from ..session_log import SessionLog


_VALID_STATUSES = ("pending", "in_progress", "completed", "blocked", "cancelled")
_VALID_PRIORITIES = ("high", "medium", "low")
_MAX_TODO_MODEL_CONTEXT_CHARS = 12_000
_MAX_TRACKED_OUTPUTS = 32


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
    # Preserve known labels from older logs as metadata only.
    for row in restored.values():
        if row.get("source") not in ("user", "required", "optional"):
            row.pop("source", None)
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


class _TodoCreateFormatError(ValueError):
    """The caller can correct the create request without looking up existing IDs."""


class TodoStore:
    """Store the model's task states."""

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
                    raise _TodoCreateFormatError("Create requires task and status. Omit id.")
                key = str(next_id)
                next_id += 1
                row = candidate[key] = {"id": key, "created_at": now}
                # Keep canonical numeric IDs stable for hosts and session recovery.
                # A supplied number must agree with the allocated ID.
                if "id" in patch and patch["id"].strip() != key:
                    alias = patch["id"].strip()
                    if not alias or alias.startswith("#") or alias.isdigit():
                        raise _TodoCreateFormatError("Omit id on create. Numeric IDs are assigned automatically.")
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
            "For create, supply task and status and omit id on every item. IDs are assigned automatically. "
            "Mark a task in_progress before starting it and completed once verified. "
            "Tasks running concurrently can all be in_progress. Update related tasks together. "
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
                "todos": {
                    "type": "array", "minItems": 1,
                    "items": {
                        "type": "object", "additionalProperties": False,
                        "properties": {
                            "id": {"type": "string", "description": "Omit on create. Required on update."},
                            "task": {"type": "string", "description": "Required for create."},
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

    def normalize_arguments(self, arguments: dict[str, Any]) -> dict[str, Any]:
        # Accept previous planning metadata without letting it set requirements.
        normalized = dict(arguments)
        normalized.pop("criteria", None)
        if isinstance(items := normalized.get("todos"), list):
            normalized["todos"] = [
                {k: v for k, v in item.items() if k != "source"} if isinstance(item, dict) else item
                for item in items
            ]
        return normalized

    async def execute(self, action: str, todos: list[dict]) -> ToolResult:
        try:
            items = await run_session_write(self._session_log, self._store.apply_batch, action, todos)
        except _TodoCreateFormatError as exc:
            return ToolResult(
                success=False,
                error=(
                    f"{exc} No changes applied. Retry with your own tasks in this format: "
                    '{"action":"create","todos":[{"task":"Check inputs","status":"pending"}]}'
                ),
            )
        except ValueError as exc:
            return ToolResult(success=False, error=f"{exc} No changes applied. Check todo_read.")
        snapshot = {**_todo_snapshot(items), "action": action}
        summary = snapshot["summary"]
        preview = _todo_snapshot_preview(snapshot)
        context = f"Todo {action} succeeded. {summary}\n"
        if action == "create" and sum(t["status"].strip() in ("pending", "in_progress") for t in todos) > 1:
            context += (
                "When the next action starts another todo, mark it in_progress before that action. "
                "In the same update, mark only verified work completed. Keep parallel work open.\n"
            )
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


class TodoReview:
    """Advisory checks on this run's todos. Only the model can change their status."""

    def __init__(self, writer: Tool | None):
        self._store = writer._store if isinstance(writer, TodoWriteTool) else None
        # Store commits replace the whole mapping. Retain the prior snapshot without
        # copying every historical row at the start of each conversation turn.
        self._initial = self._store._items if self._store else {}
        self._final_sent = False
        self._checked_plan = self._initial
        self._written: dict[str, str] = {}
        self._checked_step: int | None = None
        self._checked_paths: set[str] = set()
        self._progress_sent = False

    def observe(self, name: str, result: ToolResult, step: int, *, workspace_dir: Path | None = None) -> None:
        """Pair a real workspace change with a later inspection of the same bytes."""
        if self._final_sent or self._store is None or self._store._items is self._initial:
            return
        raw = result.raw_output or {}
        if name == "read_file":
            page = ResourceDescriptor.from_raw_output(raw)
            if not page or not page.has_content or page.start_line != 1 or page.end_line != page.total_lines:
                return
            path, version = page.resource_id, page.content_version
        elif name == "validate_table":
            # A completed scan can still contain invalid rows or be a dry run.
            if raw.get("valid") is not True or raw.get("dry_run"):
                return
            path, version = raw.get("path"), raw.get("source_sha256")
        elif name == "apply_patch":
            # Patch receipts use paths relative to the tool's resolved workspace.
            changes = raw.get("file_changes")
            if workspace_dir is not None and raw.get("file_changes_version") == 2 and isinstance(changes, list):
                for change in changes:
                    match change:
                        case {"path": str(relative), "after_sha256": str(digest)}:
                            self._record_write(str(workspace_dir / relative), digest)
            return
        else:
            match raw:
                case {"type": "artifact", "path": str(path), "file_changes_version": 2,
                      "file_changes": [{"after_sha256": str(version)}]}:
                    self._record_write(path, version)
                case {"type": "intermediate_asset", "path": str(path)}:
                    self._record_write(path, None)
            return

        if not isinstance(path, str) or not version or self._written.get(path) != version:
            return
        # A handoff may start verification before the read. Check the plan as
        # of the read, and discard the hint if a later call already updated it.
        del self._written[path]
        plan_changed = self._checked_plan is not self._store._items
        if self._checked_step != step or plan_changed:
            self._checked_paths.clear()
            self._checked_step = step
        if plan_changed:
            self._checked_plan = self._store._items
            self._progress_sent = False
        self._checked_paths.add(path)

    def _record_write(self, path: str, version: str | None) -> None:
        self._checked_paths.discard(path)
        self._written.pop(path, None)
        if version:
            if len(self._written) >= _MAX_TRACKED_OUTPUTS:
                self._written.pop(next(iter(self._written)))
            self._written[path] = version

    def reminder(self, *, progress_step: int | None = None) -> str | None:
        if self._final_sent or self._store is None or self._store._items is self._initial:
            return None
        if progress_step is not None and (
            self._progress_sent or not self._checked_paths or self._checked_step != progress_step
            or self._checked_plan is not self._store._items
        ):
            return None
        opened = [
            row for row in self._store._items.values()
            if row["status"] in ("pending", "in_progress") and row != self._initial.get(row["id"])
        ]
        if not opened:
            return None
        if progress_step is not None and (len(opened) < 2 or not any(row["status"] == "pending" for row in opened)):
            return None
        listed = ", ".join("#" + row["id"] for row in opened[:12])
        if len(opened) > 12 or len(listed) > 256:
            listed = f"{len(opened)} items (use todo_read to check IDs)"
        if progress_step is not None:
            self._progress_sent = True
            return (
                f"You inspected a file changed this turn. Compare open todos {listed} with the user's "
                "steps, the results and your next action. Use todo_write before moving on if a task "
                "has been verified or another is starting. If still on the same task, continue without updating."
            )
        self._final_sent = True
        return (
            f"Execution result already received. Review open todos from this turn: {listed}. "
            "The report alone is not proof. Use todo_write by ID only for changes verified against actual results. "
            "Leave unfinished or uncertain work open and explain limitations. "
            "Do not repeat delivery or resubmit the same report. Avoid repeating text already shown."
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
            lines.append(f"  {icon} #{item['id']} {item['task']}{pri}{reason}")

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
