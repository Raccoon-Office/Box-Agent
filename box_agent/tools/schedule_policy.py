"""Turn-local restrictions for the Backend's system schedule MCP server."""

import json
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING
from uuid import UUID

from .base import ToolResult

if TYPE_CHECKING:
    from box_agent.injections import InjectionManager

_scheduled_turn = ContextVar("scheduled_turn", default=False)
_pending_writes: ContextVar[set[str] | None] = ContextVar("schedule_pending_writes", default=None)


def _execution_instruction(skills: Sequence[str], has_files: bool, has_connectors: bool) -> str:
    # Follow buildScheduleTaskPrompt. ACP already supplies the task text and
    # resource links separately for both uploads and local source bindings.
    sections = [
        "你正在执行一个已经创建并触发的定时任务。\n"
        "请直接完成本轮用户指令并产出本次任务结果。\n"
        "不要创建、修改、启停、删除或重新触发定时任务。不要追问执行时间、频率或推送时间。"
    ]
    if skills:
        sections.append("\n".join([
            "本次定时任务指定了以下 Skills，开始正式处理前必须先调用 get_skill 加载它们：",
            *(f"- {name}" for name in skills),
            "如果某个 Skill 不存在或不可用，请在最终结果里明确说明，并继续完成本次任务中仍可完成的部分。",
        ]))
    if has_files:
        sections.append(
            "本次任务附带的文件通过资源链接提供，请使用随任务提供的文件路径，不要仅凭文件名推断路径。\n"
            "资源链接不包含文件正文，也不表示文件已下载。请先确认文件是否可访问；"
            "不可访问时在最终结果中明确说明，不要编造文件内容。"
        )
    if has_files or has_connectors:
        sections.append(
            "本次任务已关联数据源，这不表示文件已同步或远端文档正文已获取。\n"
            "如需分析，请通过可用工具读取实际内容；不可访问时在最终结果中明确说明，并继续完成仍可完成的部分。"
        )
    return "\n\n".join(sections)


@contextmanager
def scheduled_turn(
    active: bool, injections: "InjectionManager | None" = None, *,
    skills: Sequence[str] = (), has_files: bool = False, has_connectors: bool = False,
) -> Iterator[None]:
    # Child tasks inherit the restriction. Never change the shared MCP registry.
    token = _scheduled_turn.set(active or _scheduled_turn.get())
    # One shared set for parallel calls and reconnects within this ACP prompt.
    writes = _pending_writes.set(set())
    previous = injections.turn_instruction if injections is not None else None
    try:
        if active and injections is not None:
            injections.turn_instruction = _execution_instruction(skills, has_files, has_connectors)
        yield
    finally:
        if active and injections is not None:
            injections.turn_instruction = previous
        _pending_writes.reset(writes)
        _scheduled_turn.reset(token)


def _system_schedule(tool: object) -> bool:
    return getattr(tool, "system_mcp", False) and getattr(tool, "server_name", None) == "schedule"


def schedule_tool_blocked(tool: object) -> bool:
    return _scheduled_turn.get() and _system_schedule(tool)


@dataclass
class ScheduleWrite:
    pending: set[str]
    key: str
    lookup: str

    def reserve(self) -> bool:
        # No await between checking and claiming a write on the event loop.
        if self.key in self.pending:
            return False
        self.pending.add(self.key)
        return True

    def settled(self) -> None:
        self.pending.discard(self.key)

    def unknown(self, *, duplicate: bool = False) -> ToolResult:
        detail = "An identical write is pending or unconfirmed. Repeat not sent." if duplicate else (
            "The server may have committed this write."
        )
        result = ToolResult(success=False, error=(
            f"SCHEDULE_WRITE_OUTCOME_UNKNOWN: {detail} Check {self.lookup} before reporting the outcome. "
            "Do not resubmit or change arguments to retry. If still uncertain, ask the user."
        ))
        result._invocation_rejected = duplicate
        return result


def _fire_time(value: str) -> str:
    if not value:
        return ""
    try:
        instant = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if instant.tzinfo is None:
            # Backend interprets future local fire_at timestamps as Shanghai
            # time, independent of the Agent host and the cron timezone.
            instant = instant.replace(tzinfo=timezone(timedelta(hours=8)))
        return instant.astimezone(timezone.utc).isoformat()
    except (ValueError, OverflowError):
        return value  # Leave validation to the server.


_CRON_FIELDS = (
    (0, 59, {}), (0, 59, {}), (0, 23, {}), (1, 31, {}),
    (1, 12, dict(zip("jan feb mar apr may jun jul aug sep oct nov dec".split(), range(1, 13)))),
    (0, 6, dict(zip("sun mon tue wed thu fri sat".split(), range(7)))),
)


def _cron_field_key(field: str, low: int, high: int, names: dict[str, int]) -> tuple[list[int], bool]:
    values = set()
    wildcard = False
    for part in field.lower().split(","):
        if not part:
            continue  # Backend's Cron parser ignores empty comma-separated entries.
        span, slash, stride = part.partition("/")
        step = int(stride) if slash else 1
        if span in ("*", "?"):
            start, end = low, high
            wildcard |= step == 1
        else:
            first, dash, last = span.partition("-")
            start = int(names.get(first, first))
            end = high if slash else start
            if dash:
                end = int(names.get(last, last))
        if not low <= start <= end <= high or step < 1:
            raise ValueError
        values.update(range(start, end + 1, step))
    return sorted(values), wildcard


def _cron_key(fields: list[str]) -> tuple:
    # Compare bounded field values only. Never compute fire times or rewrite
    # the MCP request. Unrecognized syntax stays opaque for Backend validation.
    if len(fields) == 5:
        fields = ["0", *fields]
    try:
        parts = [_cron_field_key(field, *bounds) for field, bounds in zip(fields, _CRON_FIELDS, strict=True)]
    except ValueError:
        return tuple(fields)
    # Backend combines day-of-month and weekday differently if either is a wildcard.
    return [values for values, _ in parts], parts[3][1] or parts[5][1]


def _trigger_key(arguments: dict) -> tuple:
    legacy = arguments.get("cron")
    fields = str(legacy or arguments.get("cron_expr") or "").split()
    fire_at = _fire_time(str(arguments.get("fire_at") or ""))
    kind = arguments.get("trigger_type") or ("once" if fire_at else "cron")
    zone = arguments.get("timezone") or ("UTC" if legacy else "Asia/Shanghai")
    if fields and fields[0].startswith(("TZ=", "CRON_TZ=")):
        zone = fields.pop(0).partition("=")[2]
    return kind, _cron_key(fields) if fields else (), zone if fields else None, fire_at


def _resource_key(key: str, value):
    # Compare resource identity without changing the arguments sent to MCP.
    if isinstance(value, list):
        return [_resource_key(key, item) for item in value]
    if isinstance(value, dict):
        if key == "source_bindings" and value.get("type") == "local_file":
            return {"type": "local_file", "relative_paths": value.get("relative_paths")}
        if key == "uploaded_files":
            return {"name": value.get("name"), "path": value.get("path")}
        if key == "model_selection":
            return {"kind": value.get("kind"), "id": value.get("id")}
        # Optional model parameters use Go's omitempty (e.g. maxTokens).
        return {k: v for k, v in value.items() if v}
    return value


def _create_key(arguments: dict) -> str:
    # File and skill order can affect execution, whereas connectors are a set.
    resources = {
        key: _resource_key(key, arguments[key])
        for key in ("workspace_dir", "skill_names", "connector_ids", "source_bindings",
                    "uploaded_files", "model_binding", "model_selection")
        if arguments.get(key)
    }
    connectors = resources.get("connector_ids")
    if isinstance(connectors, list) and all(isinstance(item, str) for item in connectors):
        resources["connector_ids"] = sorted(connectors)
    # execution_agent is either omitted or remote_agent. Ignore transport metadata.
    fields = [arguments.get("name"), arguments.get("prompt"), _trigger_key(arguments), resources]
    return json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def schedule_write(tool: object, arguments: dict) -> ScheduleWrite | None:
    pending = _pending_writes.get()
    if pending is None or not _system_schedule(tool):
        return None
    name = getattr(tool, "remote_name", None)
    if name == "run_schedule":
        try:
            task_id = UUID(str(arguments.get("id")))
        except ValueError:
            return None  # Invalid IDs are rejected by the server.
        return ScheduleWrite(pending, str(task_id), "list_schedule_runs for this task ID")
    if name == "create_schedule":
        return ScheduleWrite(pending, _create_key(arguments), "list_schedules and task details")
    return None
