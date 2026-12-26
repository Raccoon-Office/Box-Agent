"""Request-only progress checks for a single run. Never change the list or tool policy."""

from dataclasses import dataclass

from ..events import ToolCallResult
from ..loop_guards import FINAL_SUMMARY_EXCLUDED_TOOLS

_EXCLUDED = FINAL_SUMMARY_EXCLUDED_TOOLS | {"tool_search", "report_execution_result", "goal_read", "goal_write"}
_FILE_WRITES = {"write_file", "append_file", "edit_file", "apply_patch"}
_MAX_CHECKS = 3
_CHECK_AFTER = 2
_RECHECK_AFTER = 5


def open_todo_items(snapshot: dict | None) -> tuple[tuple[str, str], ...] | None:
    """Keep only IDs and states, without persisting task text or trusting a partial list."""
    if not isinstance(snapshot, dict) or snapshot.get("type") != "todo_snapshot":
        return None
    items = snapshot.get("items")
    summary = snapshot.get("summary")
    if not isinstance(items, list) or snapshot.get("omitted_items") or (
        isinstance(summary, dict) and summary.get("total", len(items)) != len(items)
    ):
        return None
    return tuple(
        (row["id"], row["status"]) for row in items
        if isinstance(row, dict) and row.get("status") in ("pending", "in_progress")
        and isinstance(row.get("id"), str) and row["id"].isdecimal()
    )


@dataclass
class TodoProgress:
    """Observe ordered results so a later handoff in the same batch supersedes earlier work."""

    open_items: tuple[tuple[str, str], ...] = ()
    operations: int = 0
    wrote_file: bool = False
    checks: int = 0
    reminded: bool = False

    def observe(self, result: ToolCallResult) -> None:
        if not result.success or not result.user_visible or self.checks >= _MAX_CHECKS:
            return
        name = result.tool_name
        if name in {"todo_write", "todo_read"} and not result.server_name:
            current = result.todo_open_items
            if current is None:
                # An older engine may only have a preview. Forget stale progress.
                current = open_todo_items(result.raw_output) or ()
            if current != self.open_items:
                self.open_items = current
                self.operations = 0
                self.wrote_file = False
                self.reminded = False
        elif self.open_items and name not in _EXCLUDED and not name.startswith("memory_"):
            if not result.server_name:
                raw = result.raw_output if isinstance(result.raw_output, dict) else {}
                changes = raw.get("file_changes")
                # New files outside the workspace have no relative change receipt.
                created = (name == "write_file" and raw.get("transaction_state") == "committed"
                           and raw.get("created") and not raw.get("replayed"))
                if created or (isinstance(changes, list) and changes):
                    self.wrote_file = True
                elif name in _FILE_WRITES or (name == "publish_artifact" and raw.get("type") != "artifact"):
                    # Staging, cancellation, replay and no-op writes can all succeed.
                    return
            self.operations += 1

    def reminder(self) -> str | None:
        if not self.open_items or self.checks >= _MAX_CHECKS:
            return None
        # A file may be ready for the next verification step after a single write.
        threshold = _RECHECK_AFTER if self.reminded else _CHECK_AFTER
        if self.wrote_file and not self.reminded and any(s == "pending" for _, s in self.open_items):
            threshold = 1
        if self.operations < threshold:
            return None
        active = next((key for key, s in self.open_items if s == "in_progress"), None)
        state = f"清单仍显示 ID {active} 进行中" if active else "清单中没有进行中项"
        return (
            f"待办进度核对：已有 {self.operations} 次操作成功，{state}。"
            "请逐项核对刚才已完成的工作和接下来要做的事。若进度有变化，下一次工具调用请先用 "
            "todo_write(action='update')，同批标记已核实的 completed 和接下来实际要做的 in_progress，"
            "再执行对应操作。若清单单列了文件生成与回读验证，请在回读前切到验证项。"
            "仍在同一步时直接继续，不要虚报完成或重做工作。"
        )

    def mark_sent(self) -> None:
        self.checks += 1
        self.operations = 0
        self.reminded = True
