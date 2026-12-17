"""Advisory feedback for one run. Never changes tool budgets or stop conditions."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import re
from typing import Any, Literal

from ..base import ToolResult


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
    if name == "bash_output":
        if getattr(result, "status", None) != "running" or getattr(result, "stdout", None) != "":
            return None  # Even an identical new line is evidence of activity.
        return hash((name, args.get("bash_id"), args.get("filter_str")))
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

    def take(self) -> str | None:
        if self.notified or (self.sleeps < 2 and self.queries < 3):
            return None
        self.notified = True
        reason = "连续执行了纯等待" if self.sleeps >= 2 else "重复查询同一目标，结果没有变化"
        return (
            f"{reason}。请重新评估等待策略，结合进程状态、日志和实际耗时判断是否需要继续等。"
            "先做能独立推进的工作。仍需等待且支持后台查询时，单独调用 bash_output，"
            "设置 wait_seconds 等新输出或结束。避免固定 sleep 或重复启动同一任务。"
        )
