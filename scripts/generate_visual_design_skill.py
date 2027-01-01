"""Publish the shared color guide as an on-demand Skill and optional detail."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "docs/design/color-guidelines-cn.md"
DESTINATION = ROOT / "box_agent/skills/visual-design"

HEADER = """---
name: visual-design
description: 跨媒介的视觉设计参考，涵盖信息层级、排版、布局、配色和装饰取舍。
metadata:
  user_visible: false
  allow_override: false
---

# 共享视觉设计原则

"""


def render_skill(source: str) -> dict[str, str]:
    """Keep repository navigation and maintenance instructions out of model input."""
    start = source.index("## 从内容到色板\n")
    details = source.index("## 颜色的分工\n", start)
    entry = HEADER + source[start:details].rstrip() + (
        "\n\n需要更多场景选色示例时，"
        "可查阅 [配色详解](references/color-guidelines.md)。\n"
    )
    # Other Skills may ship separately. Keep their display names without repository links.
    reference = re.sub(r"\[([^\]]+)\]\(\.\./\.\./box_agent/skills/[^)]+\)", r"\1", source[details:])
    return {"SKILL.md": entry, "references/color-guidelines.md": "# 配色详解\n\n" + reference}


if __name__ == "__main__":
    for name, content in render_skill(SOURCE.read_text(encoding="utf-8")).items():
        path = DESTINATION / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
