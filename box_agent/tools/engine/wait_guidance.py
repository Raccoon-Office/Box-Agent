"""Advisory feedback for one run. Never changes tool budgets or stop conditions."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import re
from typing import Any, Literal

from ..base import ToolResult
from ..jobs import BackgroundJobRegistry


_SHELL_WAIT = re.compile(
    r"^(?:sleep|start-sleep(?:\s+-(?:seconds|milliseconds))?)\s+"
    r"(?:\d+(?:\.\d+)?|\.\d+)[smhd]?[ \t]*(?:$|&&|;|\n)", re.IGNORECASE,
)
_PYTHON_WAIT = re.compile(
    r"(?:(?:import (?:time|asyncio)|from time import sleep)[ \t]*[;\n]\s*)?"
    r"(?:time\.sleep|sleep|await asyncio\.sleep)\(\s*(?:\d+(?:\.\d+)?|\.\d+)\s*\)\s*;?"
)
# Limit the heuristic to simple queries. A build, test, or write can make
# progress even when it prints the same message every time.
_SHELL_QUERY = re.compile(
    r"(?:ps|pgrep|jobs|ls|stat|du|wc|tail|head|cat|tasklist|get-process|get-content|get-item|get-childitem)"
    r"(?:[ \t][^;&|<>$\x60\n]*)?", re.IGNORECASE,
)


def _observation(name: str, args: Mapping[str, Any], result: ToolResult) -> int | Literal["sleep"] | None:
    if not result.success or result.persistence_content:
        return None
    text = result.content
    if name == "job_output":
        raw = result.raw_output or {}
        job_info = raw.get("job") if isinstance(raw, dict) else None
        status = job_info.get("status") if isinstance(job_info, dict) else None
        if status != "running" or not text.startswith("(no new output)"):
            return None  # Even an identical new line is evidence of activity.
        return hash((name, args.get("job_id")))
    if name == "bash" and not args.get("run_in_background"):
        command = str(args.get("command", "")).strip()
        wait = _SHELL_WAIT.match(command)
        if wait:
            command = command[wait.end():].strip()
            if not command and text.strip().lower() in {"", "(no output)"}:
                return "sleep"
        if _SHELL_QUERY.fullmatch(command):
            return hash((name, command, text))
    elif name == "execute_code" and text.strip().lower() in {"", "(no output)"}:
        if _PYTHON_WAIT.fullmatch(str(args.get("code", "")).strip()):
            return "sleep"
    elif name in {"read_file", "glob", "grep"}:
        if all(isinstance(value, (str, int, float, type(None))) for value in args.values()):
            return hash((name, frozenset(args.items()), text))
    return None


@dataclass
class WaitGuidance:
    """Remember only the last observation, and notify once per unchanged streak."""

    previous_query: int | None = None
    queries: int = 0
    sleeps: int = 0
    notified: bool = False

    def observe(self, name: str, args: Mapping[str, Any], result: ToolResult) -> None:
        current = _observation(name, args, result)
        if current == "sleep":
            # A sleep between two identical polls isn't progress either.
            self.sleeps += 1
            return
        self.sleeps = 0
        if current is None or current != self.previous_query:
            self.queries = 0
            self.notified = False
        self.previous_query = current
        if current is not None:
            self.queries += 1

    def take(self, registry: BackgroundJobRegistry | None = None) -> str | None:
        if self.notified or (self.sleeps < 2 and self.queries < 3):
            return None
        self.notified = True
        reason = "连续执行了纯等待" if self.sleeps >= 2 else "重复查询同一目标，结果没有变化"
        if registry is not None and any(job.service for job in registry.active_jobs()):
            return (
                f"{reason}。请先做能独立推进的工作。普通后台任务完成后会自动通知。"
                "服务就绪时不会发通知，本轮结束会关闭临时服务。若在等服务启动，用 job_output 查看日志，"
                "必要时短暂等待一次（wait=true, timeout_ms=1000）。预览时读取端口并实际访问页面。"
            )
        if registry is None or not registry.has_blocking_turn_jobs():
            return (
                f"{reason}。请先做能独立推进的工作，无需反复轮询或 sleep。"
                "普通后台任务完成后会自动通知。需要查看进度时可用 job_output。"
            )
        return (
            f"{reason}。后台任务完成后会自动通知，无需反复轮询或 sleep。"
            "请先做能独立推进的工作；如果只剩等待后台任务完成，直接停止调用工具，本轮会保持打开并自动唤醒。"
            "确实需要阻塞查看时，再单独调用一次 job_output(wait=true)。"
        )
