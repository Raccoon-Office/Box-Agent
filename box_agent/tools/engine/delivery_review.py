"""Return focused evidence on the next regular request, without executing authored code."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from html.parser import HTMLParser
import logging
from pathlib import Path
import re

from ...artifact_publication import STAGING_DIRECTORY
from ...schema import Message
from ..base import Tool, ToolResult
from ..browser_intent import _latest_user_text
from ..skill_tool import GetSkillTool
from .call_contracts import ToolCallRecord
from .convergence import DELIVERABLE_REPAIR_ROUND_LIMIT, file_signature
from .presentation_review import PresentationReview
from .calculation_review import raw_cutoff_hint, time_shift_line, zero_total_return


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
        '如有规定的阶段时间，加 --stage "当前阶段文字的CSS选择器"，按顺序为每段加 --phase 起始进度 "阶段名"。'
        "桌面和窄屏离线播放到末帧。按要求的时间切换阶段，状态文字与运动节点同步。检查 issues、jump 和 firstOutside。"
        "按实际移动元素的外框预留空间。各段用同一路径插值，片段首尾与终点共用坐标。"
        "发现越界或跳变时加 --sweep 快速定位。实播时另查 localJump，缓动函数在分段两侧取值须连续。"
        "快速扫描不能代替最后的完整实播。若两次修改仍无改善，回到可运行版本，改用单一轨迹简化运动，"
        "不要反复叠加局部补丁。用最终文件复测，未实测不得声称连续播放已通过。"
    )


class _PageElements(HTMLParser):
    """Match literal lookups in inline scripts to previously present HTML IDs."""

    def __init__(self, source: bytes):
        super().__init__()
        self.in_script = False
        self.ids: set[str] = set()
        self.references: dict[str, int] = {}
        self.feed(source.decode("utf-8", errors="replace"))
        self.close()

    def handle_starttag(self, tag, attrs):
        self.in_script = tag == "script"
        name = dict(attrs).get("id")
        if name and len(name) <= 64:
            self.ids.add(name)

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_script = False

    def handle_data(self, data):
        if not self.in_script:
            return
        start = self.getpos()[0]
        for line, text in enumerate(data.splitlines(), start):
            for name in re.findall(r"""[\w$]\(\s*['"]#?([a-zA-Z_][\w.:-]{0,63})['"]\s*\)""", text):
                self.references.setdefault(name, line)


@dataclass
class _Draft:
    path: Path
    signature: tuple[int, int] | None = None
    revisions: int = 0


class DeliveryReview:
    """Per-run review. Keep publication drafts separate from committed files."""

    def __init__(self) -> None:
        self.presentation = PresentationReview()
        self.pending: set[Path] = set()
        self.notified: set[Path] = set()
        self.motion_plan_sent = False
        self.bar_check_sent = False
        self.time_shift_notified = False
        self.cutoff_notified = False
        self.time_cells: list[str] = []
        self.drafts: dict[str, _Draft] = {}
        self.check_drafts = False
        self.page_ids: dict[Path, set[str]] = {}
        self.page_error: Path | None = None
        self.reported_ids: set[tuple[Path, str]] = set()

    def observe_page_error(self, output: str) -> None:
        """A script may print Chromium exceptions and still exit successfully."""
        if len(self.page_ids) == 1 and isinstance(output, str) and (
            "Cannot set properties of null" in output or "Cannot read properties of null" in output
        ):
            self.page_error = next(iter(self.page_ids))

    def _removed_elements(self, path: Path) -> str:
        with path.open("rb") as stream:
            data = stream.read((512 << 10) + 1)
        if len(data) > 512 << 10:
            return ""
        current = _PageElements(data)
        missing = []
        for name, line in current.references.items():
            if name in self.page_ids[path] and name not in current.ids and (path, name) not in self.reported_ids:
                missing.append(f"第{line}行仍引用已移除的 #{name}")
                self.reported_ids.add((path, name))
                if len(missing) == 3:
                    break
        if not missing:
            return ""
        return ("页面报告空节点异常。" + "，".join(missing)
                + "。先恢复必要元素的 id 或同步移除失效引用。只修复阻塞问题，在同一次调用中重新加载并实播，"
                "确认无页面异常且进度确实推进。")

    @property
    def needs_flush(self) -> bool:
        return bool(self.pending or self.time_cells or self.check_drafts or self.page_error)

    def motion_plan(self, messages: Sequence[Message]) -> str:
        if self.motion_plan_sent:
            return ""
        request = _latest_user_text(messages)[:16384].lower()
        if _bar_values(request):
            self.motion_plan_sent = True
            return (
                "若采用条形或柱形动效，标签、数字和图形共用一组数据。各条从零起按同一比例绘制，"
                "百分比的条长可统一用轨道长度乘以数值再除以100，不要把累计位置当作单条长度。"
                "色条、底轨与刻度共用绘图区，父容器和子元素避免重复偏移。只给出占比时直接展示百分比，不另设总量。"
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
            "按运动主体的外框在路径两端预留空间。用连续缓动，避免中途切换位置函数。"
            "先跑通完整路径与控件，合并同类修改。验收通过后停止无关微调，不为每帧另写脚本。"
            "本地实播优先用现有托管浏览器环境，无需预先安装或搜索其他浏览器。"
        )

    def _html_check(self, path: Path, skill_tool: Tool | None, request: str) -> str:
        with path.open("rb") as stream:
            data = stream.read((512 << 10) + 1)
        source = data.lower()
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
            if len(data) <= 512 << 10:
                self.page_ids[path] = _PageElements(data).ids
            self.notified.add(path)
            return _motion_check(script, request)
        self.bar_check_sent = True
        return (
            "若此动画使用从零起的等比例条形图，请在渲染前用托管 Python 测成形后的色条，排除背景轨道。"
            f'用 "$BOX_AGENT_PYTHON" "{script}" HTML路径 --bars "色条CSS选择器" --values {" ".join(values)}。'
            "按页面元素顺序核对参数，仅传各条对应的数值。竖柱加 --vertical。"
            "有完整百分比轴时加 --axis 指定恰好覆盖 0% 到 100% 刻度的容器，核对轴和条的起点。"
            "若有完整的百分比背景轨道，加 --tracks 选中所有底轨，核对起点和长度。"
            "单一时间轴默认取末段，优先用 seekHyperframes。自动播放的页面用 --at 指定稳定时刻的秒数。"
            "核对 issues 和最终视频条长。跳转取帧不能证明自动播放。未实测直接打开源码时，只说明已验证的预览方式。"
            "随附说明优先引用源码参数名。调整后同步核对注释、说明和最终导出画面。"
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
        if call.name == "publish_artifact":
            action = str(call.arguments.get("action", "")).casefold()
            if action == "begin":
                name, key = raw.get("staging_path"), raw.get("write_id")
                if isinstance(name, str) and isinstance(key, str) and name.lower().endswith((".htm", ".html")):
                    self.drafts[key] = _Draft(Path(name))
                return
            if action in {"commit", "abort"}:
                draft = self.drafts.pop(call.arguments.get("write_id"), None)
                if draft:
                    self.notified.discard(draft.path)
                    self.page_ids.pop(draft.path, None)
        if self.drafts and call.name in {"write_file", "edit_file", "execute_code", "bash"}:
            self.check_drafts = True
        if call.name == "execute_code":
            code = call.arguments.get("code")
            if isinstance(code, str) and len(code) <= 128 * 1024 and (
                not self.time_shift_notified and ("tz_convert" in code or "astimezone" in code)
                or not self.cutoff_notified and "<" in code and any(
                    word in code for word in ("Timestamp", "to_datetime", "fromisoformat", "strptime")
                )
            ):
                self.time_cells.append(code)
        if raw.get("temporary") or call.name not in {"write_file", "edit_file", "publish_artifact"}:
            return
        filename = raw.get("abs_path") or raw.get("path")
        if not isinstance(filename, str):
            return
        path = Path(workspace) / filename
        if call.name == "publish_artifact" and path.suffix.lower() == ".pptx":
            self.pending.add(path)
        elif (path.name == "outline.md" or path.suffix == ".py") and (
            call.name == "edit_file" or raw.get("transaction_state") == "committed"
        ):
            self.pending.add(path)

    def _draft_hints(self, root: Path, request: str, tools: Mapping[str, Tool]) -> list[str]:
        """Inspect only files named by active publication receipts. Never enumerate staging."""
        hints = []
        for draft in self.drafts.values():
            path = draft.path
            try:
                if not path.is_relative_to(root / STAGING_DIRECTORY) or path.resolve() != path:
                    continue
                signature = file_signature(path)
                if not signature or signature == draft.signature:
                    continue
                draft.signature = signature
                if path not in self.notified:
                    hint = self._html_check(path, tools.get("get_skill"), request)
                    if hint:
                        hints.append("此文件仍在暂存。先检查暂存稿，合并修复后提交，保留正式文件实播。" + hint)
                    continue
                draft.revisions += 1
                if draft.revisions == DELIVERABLE_REPAIR_ROUND_LIMIT:
                    hints.append(
                        "动画暂存稿已多次改写。先用 --sweep 定位剩余故障，检查画布边界、控件与阶段切换。"
                        "只修实测问题，不再反复微调装饰。通过后用 publish_artifact 的 commit 提交，"
                        "再对正式文件做一次完整实播。"
                    )
            except Exception as exc:
                logging.getLogger(__name__).debug("Draft review unavailable: %s", type(exc).__name__)
                continue
        return hints

    def flush(self, workspace: str, messages: Sequence[Message], tools: Mapping[str, Tool]) -> list[str]:
        """Off the event loop. Treat unavailable checks as inconclusive."""
        pending, self.pending = self.pending, set()
        hints = []
        root = Path(workspace).resolve()
        request = _latest_user_text(messages)[:16384]
        page, self.page_error = self.page_error, None
        if page is not None and page in self.page_ids:
            try:
                if page.is_relative_to(root) and page.resolve() == page and page.is_file():
                    if notice := self._removed_elements(page):
                        hints.append(notice)
            except Exception as exc:
                logging.getLogger(__name__).debug("Page review unavailable: %s", type(exc).__name__)
        cells, self.time_cells = self.time_cells, []
        for code in cells:
            if not self.cutoff_notified and (notice := raw_cutoff_hint(code, request)):
                self.cutoff_notified = True
                hints.append(notice)
            if not self.time_shift_notified and (line := time_shift_line(code)):
                self.time_shift_notified = True
                hints.append(
                    f"时区复核：第{line}行对同一时间既加减时差又转换时区，可能跨日或跨周。"
                    "带时区时间直接转换，转换前后的 UTC 时刻应相同。若另有业务平移，单独说明。"
                    "从原始时间独立计算分组键，核对边界记录，逐组对照导出的明细和说明，总数相同也可能分错组。"
                )
        if self.check_drafts:
            self.check_drafts = False
            if "bash" in tools:
                hints.extend(self._draft_hints(root, request, tools))
        if not re.search(r"空(?:单|订单|集合|列表|数组|输入|明细|记录|购物车)|\bempty (?:list|order|input|basket)\b", request, re.I):
            pending = {p for p in pending if p.suffix != ".py"}
        for candidate in sorted(pending, key=lambda p: (p.suffix == ".py", p))[:4]:
            try:
                path = candidate.resolve()
                if path in self.notified or not path.is_relative_to(root) or not path.is_file():
                    continue
                if path.suffix.lower() in {".htm", ".html"}:
                    if "bash" not in tools or path.stem.endswith((".fragment", ".src")):
                        continue
                    feedback = self._html_check(path, tools.get("get_skill"), request)
                elif path.suffix == ".py":
                    with path.open("rb") as stream:
                        line = zero_total_return(stream.read((128 << 10) + 1).decode("utf-8", errors="replace"))
                    if not line:
                        continue
                    self.notified.add(path)
                    feedback = (f"空输入复核：第{line}行按合计为零提前返回。非空输入也可能合计为零。"
                                "若特例只针对空集合，按是否有明细判断。逐条代入空集合、含零值的非空集合，"
                                "从用户规则分别算出期望值，核对附加费用等其余规则是否仍适用。")
                else:
                    self.presentation.source(request)
                    if path.name == "outline.md" and not (
                            self.presentation.amounts or self.presentation.durations or self.presentation.periods
                            or self.presentation.dates
                    ):
                        continue
                    feedback = self.presentation.check(path, request=request)
                    if feedback:
                        self.notified.add(path)
                if feedback:
                    hints.append(feedback)
            except Exception as exc:
                logging.getLogger(__name__).debug("Delivery review unavailable: %s", type(exc).__name__)
                if candidate.suffix.lower() == ".pptx":
                    hints.append("未能自动核对演示文稿的正文与备注。如果已完成其他核对，请沿用实际结果。")
        return hints
