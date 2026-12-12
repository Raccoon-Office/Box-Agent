"""Return focused evidence on the next regular request, without executing authored code."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging
from pathlib import Path
import re

from ...schema import Message
from ..base import Tool, ToolResult
from ..browser_intent import _latest_user_text
from ..skill_tool import GetSkillTool
from .call_contracts import ToolCallRecord
from .presentation_review import PresentationReview


_RANGE = re.compile(r"(?:进度条|时间轴|时间范围|取值范围|slider|timeline|range)"
                    r"[^。；\n\d]{0,20}(\d{1,6}(?:\.\d+)?)\s*(?:到|至|[-~–—]|to)\s*"
                    r"(\d{1,6}(?:\.\d+)?)(?![\d.])", re.I)


def _bar_values(request: str) -> list[str]:
    if not (re.search(r"动效|动画|视频|短片|mp4|animation|video", request, re.I)
            and re.search(r"条形|条状图|柱状|柱形|bar (?:chart|graph)", request, re.I)):
        return []
    values = re.findall(r"(?<![+−.\d-])(\d{1,3}(?:\.\d{1,5})?)\s*[%％]", request)
    return values if 2 <= len(values) <= 16 else []


def _motion_check(script: Path, request: str) -> str:
    ranges = set(_RANGE.findall(request))
    bounds = ""
    if len(ranges) == 1:
        low, high = ranges.pop()
        bounds = f" --range {low} {high}"
    return (
        "若本页需要连续移动，先用托管 Python 实播刚写完的本地 HTML，勿只看截图。"
        f'用 "$BOX_AGENT_PYTHON" "{script}" HTML路径 --target 移动元素的CSS选择器 '
        f"--slider 进度条的CSS选择器 --play 播放按钮的可访问名称{bounds}，替换参数并加引号。"
        "用 --range 传入用户规定的原生控件上下限，单位按原要求。"
        "桌面和窄屏离线播放到末帧。检查 issues、jump 和 firstOutside。"
        "按实际移动元素的外框预留空间。各段用同一路径插值，片段首尾与终点共用坐标。"
        "若发现跳变，同一命令加 --sweep 可快速扫描拖动位置，按 spikes 的时间核对所有分段交界。"
        "快速扫描不能代替最后的完整实播。若两次修改仍无改善，回到可运行版本，改用单一轨迹简化运动，"
        "不要反复叠加局部补丁。用最终文件复测，未实测不得声称连续播放已通过。"
    )


class DeliveryReview:
    """Per-run review of committed files. Never promote a candidate to an artifact."""

    def __init__(self) -> None:
        self.presentation = PresentationReview()
        self.pending: set[Path] = set()
        self.notified: set[Path] = set()
        self.motion_plan_sent = False
        self.bar_check_sent = False

    def motion_plan(self, messages: Sequence[Message]) -> str:
        if self.motion_plan_sent:
            return ""
        request = _latest_user_text(messages)[:16384].lower()
        if _bar_values(request):
            self.motion_plan_sent = True
            return (
                "若采用条形或柱形动效，标签、数字和图形共用一组数据。各条从零起按同一比例绘制，"
                "百分比的条长可统一用轨道长度乘以数值再除以100，不要把累计位置当作单条长度。"
                "色条和刻度放在同一绘图区，起点对齐零刻度。没有刻度需求可省略坐标轴，保留数值标签。"
                "导出前测量最终画面中各条长度，逐项对照占比，检查排序和倍数。"
            )
        if ("html" not in request or not re.search("动画|animation", request)
                or not re.search("进度条|时间轴|timeline|slider|range", request)):
            return ""
        self.motion_plan_sent = True
        return (
            "交互动画制作时先确定控件范围与单位，播放、暂停和拖动用同一时间源。"
            "单个物体沿线移动时优先复用一条 SVG 路径，阶段状态单独更新。例如，"
            "用连续进度 u（0 到 1）和可见轨道 path 取点。"
            "const p = path.getPointAtLength(u * path.getTotalLength()); "
            "item.setAttribute('transform', 'translate(' + p.x + ' ' + p.y + ')'); "
            "不要按阶段重新设置坐标或在终点强制换位置。"
            "在画布内预留运动主体的宽高。先写最小完整版本。"
            "本地实播优先用现有托管浏览器环境，无需预先安装或搜索其他浏览器。"
        )

    def _html_check(self, path: Path, skill_tool: Tool | None, request: str) -> str:
        with path.open("rb") as stream:
            source = stream.read(512 << 10).lower()
        if not any(marker in source for marker in (b"requestanimationframe", b"animation:", b"gsap.")):
            return ""
        interactive = re.search(rb"<input\b[^>]*\btype\s*=\s*['\"]?range\b", source)
        values = [] if interactive or self.bar_check_sent else _bar_values(request)
        if not (interactive or values):
            return ""
        if not isinstance(skill_tool, GetSkillTool) or skill_tool.check_access("browser-use") is not None:
            return ""
        script = skill_tool.skill_loader.get_trusted_skill_resource("browser-use", "scripts/check_motion.py")
        if not script:
            return ""
        if interactive:
            self.notified.add(path)
            return _motion_check(script, request)
        self.bar_check_sent = True
        return (
            "若此动画使用从零起的等比例条形图，请在渲染前用托管 Python 测成形后的色条，排除背景轨道。"
            f'用 "$BOX_AGENT_PYTHON" "{script}" HTML路径 --bars "色条CSS选择器" --values {" ".join(values)}。'
            "按页面元素顺序核对参数，仅传各条对应的数值。竖柱加 --vertical。"
            "有完整百分比轴时加 --axis 指定恰好覆盖 0% 到 100% 刻度的容器，核对轴和条的起点。"
            "单一 __timelines 时间轴默认取末段，"
            "自动播放的页面用 --at 指定稳定时刻的秒数。核对 issues 和最终视频条长，文字正确也要核对图形。"
        )

    def observe(
        self, call: ToolCallRecord, result: ToolResult, visible_content: str,
        workspace: str, generated: set[str],
    ) -> None:
        """Use already displayed input text, never files discovered by scanning a workspace."""
        if call.name == "read_file":
            name = call.arguments.get("path")
            if not isinstance(name, str) or not name.lower().endswith((".md", ".txt")):
                return
            path = Path(workspace) / name
            if (path.is_relative_to(workspace) and ".." not in path.parts and path.name != "outline.md"
                    and str(path) not in generated and isinstance(visible_content, str)):
                self.presentation.source(visible_content[:32768])
            return
        raw = result.raw_output or {}
        if raw.get("temporary") or call.name not in {"write_file", "edit_file", "publish_artifact"}:
            return
        filename = raw.get("abs_path") or raw.get("path")
        if not isinstance(filename, str):
            return
        path = Path(workspace) / filename
        if call.name == "publish_artifact" and path.suffix.lower() == ".pptx":
            self.pending.add(path)
        elif path.name == "outline.md" and (call.name == "edit_file" or raw.get("transaction_state") == "committed"):
            self.pending.add(path)

    def flush(self, workspace: str, messages: Sequence[Message], tools: Mapping[str, Tool]) -> list[str]:
        """Off the event loop. Treat unavailable checks as inconclusive."""
        pending, self.pending = self.pending, set()
        hints = []
        root = Path(workspace).resolve()
        request = _latest_user_text(messages)[:16384]
        for candidate in sorted(pending)[:4]:
            try:
                path = candidate.resolve()
                if path in self.notified or not path.is_relative_to(root) or not path.is_file():
                    continue
                if path.suffix.lower() in {".htm", ".html"}:
                    if "bash" not in tools or path.stem.endswith((".fragment", ".src")):
                        continue
                    feedback = self._html_check(path, tools.get("get_skill"), request)
                else:
                    self.presentation.source(request)
                    if path.name == "outline.md" and not (
                            self.presentation.amounts or self.presentation.durations or self.presentation.periods
                    ):
                        continue
                    feedback = self.presentation.check(path)
                    if feedback:
                        self.notified.add(path)
                if feedback:
                    hints.append(feedback)
            except Exception as exc:
                logging.getLogger(__name__).debug("Delivery review unavailable: %s", type(exc).__name__)
                if candidate.suffix.lower() == ".pptx":
                    hints.append("未能自动核对演示文稿的正文与备注。如果已完成其他核对，请沿用实际结果。")
        return hints
