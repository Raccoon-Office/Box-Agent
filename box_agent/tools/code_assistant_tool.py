"""Delegate one read-only task using a provider and credentials chosen outside the model."""

from __future__ import annotations

import asyncio
import os
import unicodedata
from pathlib import Path

from .acp_assistant import AcpAdapter, run_assistant
from .base import Tool, ToolInvocationContext, ToolResult, check_tool_cancellation
from .permissions import local_permission_request


def _installed(name: str, workspace: Path) -> str | None:
    # Never search the current project, relative PATH entries or a shell alias.
    extensions = (".exe", ".cmd") if os.name == "nt" else ("",)
    roots = [Path.home() / ".local" / "bin", *(Path(p) for p in os.get_exec_path())]
    if os.name == "nt" and os.getenv("APPDATA"):
        roots.append(Path(os.environ["APPDATA"]) / "npm")
    elif os.name != "nt":
        roots.extend((Path("/opt/homebrew/bin"), Path("/usr/local/bin")))
    for root in roots:
        if not root.is_absolute():
            continue
        for extension in extensions:
            path = root / (name + extension)
            if path.is_file() and os.access(path, os.X_OK) and not path.resolve().is_relative_to(workspace):
                return str(path)
    return None


def _codex(workspace: Path, configured: str | None) -> AcpAdapter | str:
    workspace = workspace.resolve()
    env = {"INITIAL_AGENT_MODE": "read-only", "NO_BROWSER": "1"}
    if home := os.environ.get("CODEX_HOME"):
        env["CODEX_HOME"] = os.path.abspath(home)
    if configured:
        command = (configured,)
    else:
        script = os.environ.get("BOX_AGENT_CODEX_ACP_JS", "")
        node = os.environ.get("BOX_AGENT_NODE") or _installed("node", workspace)
        if (not os.path.isabs(script) or not Path(script).is_file()
                or not node or not os.path.isabs(node) or not Path(node).is_file()):
            return "未找到 Codex 适配器或 Node.js，请检查客户端和基础组件。"
        executable = _installed("codex", workspace)
        if not executable:
            return "未找到本机 Codex CLI，请安装 @openai/codex 并运行 codex login 后再试。"
        env["CODEX_PATH"] = executable
        command = (node, script)
    return AcpAdapter("Codex", command, "read-only", env, {"codex": {"ephemeral": True}},
                      "Codex 尚未登录，请先在本机运行 codex login。")


_PROVIDERS = {"codex": _codex}


class CodeAssistantTool(Tool):
    name = "delegate_to_code_agent"
    may_require_user_input = True
    uses_invocation_context = True
    description = (
        "仅在用户明确要求使用外部代码助手时，将独立任务交给指定助手只读分析，等待并返回最后一条回复。"
        "每次都需用户确认，会消耗助手账号额度，相关代码可能发送至外部。不要传密钥或完整对话。"
        "每次都是新会话。需要修改时请它给出补丁，再按用户要求用本地工具核对、修改和测试。"
        "本轮已经有助手结果或用户拒绝后，不要重复委托。最终答复保留用户明确要求返回的原文和数值。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "assistant": {"type": "string", "enum": list(_PROVIDERS)},
            "task": {"type": "string", "description": "任务、范围和验收条件。", "minLength": 1, "maxLength": 32000},
        },
        "required": ["assistant", "task"],
        "additionalProperties": False,
    }

    def __init__(self, workspace_dir: Path, codex_acp_path: str | None = None):
        self.workspace = workspace_dir.absolute()
        self._codex_acp_path = codex_acp_path

    async def _invoke_validated(self, arguments, *, context: ToolInvocationContext | None):
        return await self.execute(**arguments, _negotiator=context.permission_negotiator if context else None)

    async def execute(self, assistant: str, task: str, *, _negotiator=None) -> ToolResult:
        if not task.strip() or task.lstrip().startswith("/") or len(task) > 32000 or assistant not in _PROVIDERS:
            return ToolResult(success=False, error="请选择可用助手并提供普通文本任务，不支持斜杠命令。")
        # Windows newlines are safe after normalization. Never show one string
        # for approval and then send another, including a bare carriage return.
        task = task.replace("\r\n", "\n")
        if any(c not in "\n\t\u200c\u200d" and unicodedata.category(c) in {"Cc", "Cf", "Cs", "Zl", "Zp"}
               for c in task):
            return ToolResult(success=False, error="任务含有无法安全显示的控制字符，未发送任务。")
        if _negotiator is None:
            return ToolResult(success=False, error="当前无法确认外部委托，未发送任务。")
        try:
            adapter = await asyncio.to_thread(_PROVIDERS[assistant], self.workspace, self._codex_acp_path)
        except (OSError, RuntimeError, ValueError):
            return ToolResult(success=False, error="无法解析本机代码助手，请检查安装和工作目录。")
        if isinstance(adapter, str):
            return ToolResult(success=False, error=adapter)
        # This action is never covered by a session grant, even in full-access mode.
        reason = (f"允许 {adapter.label} 只读分析本次任务？它可以读取本机文件，任务和相关代码可能发往外部服务，"
                  f"并使用本机 {adapter.label} 账号的额度。")
        request = local_permission_request({
            "type": "permission_request", "scope": "safety", "requested_scope": "code_assistant",
            "operation": assistant, "path": str(self.workspace), "command": task, "reason": reason,
            "temporary_supported": True, "persistent_supported": False,
        })
        check_tool_cancellation()
        if not await _negotiator.negotiate(request):
            return ToolResult(success=False, error=f"未获本次 {adapter.label} 委托授权，未发送任务。请勿重试。")
        return await run_assistant(adapter, self.workspace, task)
