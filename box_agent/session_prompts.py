"""Shared model-facing capability hint contracts, independent of host transport."""
from __future__ import annotations

import json
from pathlib import Path

from .tools.mcp_sources import configured_mcp_sources, resolve_mcp_sources

DOCUMENT_SELECTION_PROMPT = """Document selection capability:
- Interpret the current request semantically. Questions, explanations, summaries and editing advice are informational. A request to change the selected content means edit and save the source by default. Honor requests for suggested text only or no file changes. A selection alone never authorizes editing.
- Edit only the selected excerpt unless this turn explicitly requests a broader scope. Preserve unselected content, ordering, tables, images and formatting; allow only necessary local layout changes. Do not add revision labels, dates, badges, headers, footers or change notes unless requested.
- Read the current source and locate the intended occurrence before editing. The target is source.relativePath, including the original Word file behind a PDF preview; preview page numbers do not change the source format. If the location is missing or ambiguous, ask before writing.
- For PDF edits, prefer the available generation source and re-export. When rebuilding Word or PDF is necessary, use a temporary copy and verify preservation outside the selection before replacing the original. Re-exporting does not authorize rewriting the whole document.
- If the tools cannot reliably edit or preservation cannot be verified, do not overwrite. Explain the specific blocker and inspection/attempt, provide suggested text where possible, and state that it was not saved. Otherwise verify the saved change and report the specific edit and save result."""

GENERAL_DIRECTORY_ORGANIZATION_PROMPT = """## General Task Directory Organization
- 用户指定输出路径时优先遵循；修改现有项目时直接在项目树的合适位置工作。新建任务目录名称简短语义化；同名路径只在确认属于同一任务时复用，否则加后缀，禁止覆盖无关内容。
- **不主动整理他人文件**：不因“重复、旧版、整洁”移动、归档或删除归属不明的文件；**同内容不代表同任务**，其他会话的文件不是自己的旧版本。
- **追问继续原产物**：沿用当前会话已操作的文件和目录；切换无关任务时重新判断；上下文恢复后目录信息缺失就重新检查，不自动移动或合并。
- PPT 和深度研究任务必须显式把选定目录（或 cwd）的绝对路径传给 Skill 或脚本，不依赖隐式 output root。"""


_MEMORY_MIN_CHARS = 30
# Lower-cased identity keywords. If any is present we consider the user has
# shared at least their name and skip the onboarding hint.
_IDENTITY_KEYWORDS = ("name", "姓名", "我叫", "我是", "叫我")

_HINT_FORMAT_BLOCK = (
    "```action_hint\n"
    "{\n"
    '  "action": "open_settings",\n'
    '  "params": {"tab": "<tab-name>"},\n'
    '  "display_text": "<面向用户的一句话引导文案>"\n'
    "}\n"
    "```"
)

def is_memory_scarce(memory_text: str | None) -> bool:
    """Return True when MEMORY.md is empty, very short, or has no name hint."""
    if not memory_text:
        return True
    stripped = memory_text.strip()
    if len(stripped) < _MEMORY_MIN_CHARS:
        return True
    lowered = stripped.lower()
    return not any(keyword in lowered for keyword in _IDENTITY_KEYWORDS)


def is_playwright_unavailable(
    mcp_config_path: Path | None,
    *,
    mcp_globally_enabled: bool = True,
) -> bool:
    """Return True when the Playwright MCP server is absent or disabled.

    Resolve the same system/connector/user sources as the MCP loader, including
    protected-owner precedence. Missing servers or unreadable configuration are
    treated as unavailable. ``mcp_globally_enabled`` short-circuits when MCP is
    turned off entirely (config ``tools.enable_mcp = false``).
    """
    if not mcp_globally_enabled:
        return True
    if mcp_config_path is None:
        return True
    try:
        # Playwright is a protected host service. A session hint must never
        # inspect optional plugin files or wait for plugin package discovery.
        sources = configured_mcp_sources(str(mcp_config_path), include_projection=False)
        if len(sources) == 1 and sources[0].path == mcp_config_path:
            # Preserve the legacy single-file hint format for standalone users.
            data = json.loads(mcp_config_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return True
            servers = data.get("mcpServers") or data.get("servers") or {}
        else:
            resolved = resolve_mcp_sources(sources, policy_only=True)
            servers = {name: server.config for name, server in resolved.servers.items()}
    except (OSError, ValueError):
        return True

    if not isinstance(servers, dict):
        return True
    for name, entry in servers.items():
        if not isinstance(entry, dict):
            continue
        haystack = f"{name} {entry.get('command', '')} {' '.join(map(str, entry.get('args', []) or []))}".lower()
        if "playwright" not in haystack:
            continue
        if entry.get("disabled", False):
            continue
        return False  # Found an enabled playwright entry
    return True


def is_playwright_unavailable_from_env_context(env_context: object | None) -> bool:
    """Return True when host env_context says Playwright is not actually usable."""
    browser_tools = getattr(env_context, "browser_tools", None)
    return getattr(browser_tools, "available", None) is False


def build_action_hints_prompt(
    *,
    memory_scarce: bool,
    playwright_unavailable: bool,
) -> str:
    """Build the system-prompt section that defines the action_hint contract.

    Returns an empty string when no scenario is active so the prompt stays
    lean. Each enabled scenario contributes one bullet describing the tab
    and when to use it.
    """
    rules: list[str] = []
    if memory_scarce:
        rules.append(
            '- 用户问候、自我介绍、问"你是谁/你能做什么"且当前对用户了解很少时 → '
            '`"tab": "onboarding"`，引导用户去"个人记忆"页完善信息。'
        )
    if playwright_unavailable:
        rules.append(
            "- 用户需要不依赖真实浏览器状态的自动化测试、截图、网络检查、批量网页操作，"
            '但当前会话没有可用的 Playwright 工具时 → `"tab": "browser-tools"`，引导用户启用 Playwright。'
            "需求依赖当前页、登录态或内网且 Browser REPL 的 user 模式可用时，直接用用户浏览器，不要仅因受管浏览器缺失就输出该提示。"
        )

    if not rules:
        return ""

    return (
        "## 用户引导提示 (Action Hint)\n"
        "仅当用户的当前问题真正契合下列场景时，在回复正文之后追加一个 `action_hint` 围栏块；"
        "前端会把它渲染为打开设置页的链接。格式：\n"
        f"{_HINT_FORMAT_BLOCK}\n"
        + "\n".join(rules)
        + "\n"
        "- 约束：必须用三反引号 ```action_hint``` 围栏，禁止用 `<action_hint>` 等 XML/HTML 标签；"
        "开始行只写 ```action_hint，不要在同一行追加内容，JSON 必须从下一行开始且合法；`tab` 只取上述值，"
        "`display_text` 是一行短文案，不要包含换行符；一次回复最多一个块；语境不契合时不要输出。"
    )


def build_follow_up_suggestions_prompt() -> str:
    """Return the opt-in response-metadata contract for local-agent sessions."""

    return (
        "## 后续建议（仅供本地 Agent 输入框使用）\n"
        "当且仅当你已经完成当前用户任务、无需用户补充信息、也没有错误或待执行步骤时，"
        "在可见回复的最后追加一个 `follow_up_suggestions` 围栏块。\n\n"
        "格式必须严格如下：\n"
        "```follow_up_suggestions\n"
        '{"suggestions":["基于刚才结果可以继续做的具体事项", "另一个自然的下一步"]}\n'
        "```\n\n"
        "约束：\n"
        "- 给 1 到 3 条建议；每条是一句可直接发出的后续请求，使用可见回复的主要语言。\n"
        "- 建议必须基于刚完成的结果，具体且互不重复；不要给泛泛的“还有问题吗”。\n"
        "- 简单问候、仅确认/致谢、任务失败、正在执行、需要用户确认或补充信息时不要输出该块。\n"
        "- 围栏块是宿主读取的元数据，不要在可见正文解释它，也不要输出其他字段。"
    )
