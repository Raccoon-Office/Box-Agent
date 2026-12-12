"""Return focused evidence on the next regular request, without executing authored code."""

from __future__ import annotations

import logging
from pathlib import Path
import re

from ..skill_tool import GetSkillTool
from .presentation_review import PresentationReview


def _motion_check(path: Path, skill_tool: GetSkillTool | None) -> str:
    with path.open("rb") as stream:
        source = stream.read(512 << 10).lower()
    if not (re.search(rb"<input\b[^>]*\btype\s*=\s*['\"]?range\b", source)
            and (b"requestanimationframe" in source or b"animation:" in source or b"gsap." in source)):
        return ""
    if not isinstance(skill_tool, GetSkillTool) or skill_tool.check_access("browser-use") is not None:
        return ""
    script = skill_tool.skill_loader.get_trusted_skill_resource("browser-use", "scripts/check_motion.py")
    if not script:
        return ""
    return (
        "若本页需要连续移动，先用托管 Python 实播刚写完的本地 HTML，勿只看截图。"
        f'用 "$BOX_AGENT_PYTHON" "{script}" HTML路径 --target 移动元素的CSS选择器 '
        "--slider 进度条的CSS选择器 --play 播放按钮的可访问名称，替换参数并加引号。"
        "会在桌面和窄屏离线播放到末帧。检查 issues 和 jump，尤其最后一个插值点与终点。"
        "只改确有问题的部分，修改后用最终文件复测。未实测不得声称连续播放已通过。"
    )


class DeliveryReview:
    """Per-run review of committed files. Never promote a candidate to an artifact."""

    def __init__(self) -> None:
        self.presentation = PresentationReview()
        self.pending: set[Path] = set()
        self.notified: set[Path] = set()

    def observe(self, call, result, visible_content: str, workspace: str, generated: set[str]) -> None:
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

    def flush(self, workspace: str, messages, tools) -> list[str]:
        """Off the event loop. Treat unavailable checks as inconclusive."""
        pending, self.pending = self.pending, set()
        hints = []
        root = Path(workspace).resolve()
        for candidate in sorted(pending)[:4]:
            try:
                path = candidate.resolve()
                if path in self.notified or not path.is_relative_to(root) or not path.is_file():
                    continue
                if path.suffix.lower() in {".htm", ".html"}:
                    if "bash" not in tools or path.stem.endswith((".fragment", ".src")):
                        continue
                    feedback = _motion_check(path, tools.get("get_skill"))
                else:
                    for msg in messages:
                        if msg.role == "user" and msg.source == "user" and isinstance(msg.content, str):
                            self.presentation.source(msg.content[:16384])
                    if path.name == "outline.md" and not self.presentation.amounts and not self.presentation.durations:
                        continue
                    feedback = self.presentation.check(path)
                if feedback:
                    self.notified.add(path)
                    hints.append(feedback)
            except Exception as exc:
                logging.getLogger(__name__).debug("Delivery review unavailable: %s", type(exc).__name__)
                if candidate.suffix.lower() == ".pptx":
                    hints.append("未能自动核对演示文稿的正文与备注。如果已完成其他核对，请沿用实际结果。")
        return hints
