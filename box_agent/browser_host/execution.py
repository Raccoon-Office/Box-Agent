"""Local execution resources. Durable conversation state belongs to Chrome."""

from __future__ import annotations

import sys
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from ..config import Config
from ..runtime import invoke_tool_with_permissions
from ..tools.base import Tool, ToolInvocationContext, ToolResult
from ..tools.bash_tool import BASH_LIFETIME_TURN, BackgroundShellManager, BashTool
from ..tools.jupyter_tool import JupyterSandboxTool, SandboxEnvironment
from ..tools.permissions import (
    FILESYSTEM_READ, FILESYSTEM_WRITE, CapabilityPolicy, PermissionDecision, PermissionEngine,
)
from ..tools.runtime import SkillRuntimeContext, build_skill_runtime_context
from ..tools.setup import add_workspace_tools
from ..tools.skill_scratch import SessionSkillScratch, close_skill_scratch_dir
from .workspace import PRIVATE_ENV, configure_shell

OPTIONS = ("model", "raccoonThinkingLevel", "reasoningEffort", "thinkingEnabled")


_targets: ContextVar[tuple[Path, ...]] = ContextVar("operation_targets", default=())


class OperationPaths(PermissionEngine):
    """Constrain native tools to concrete paths supplied with this execution."""

    def __init__(self, root: Path, protected: tuple[Path, ...]):
        super().__init__(CapabilityPolicy(session_workspace_root=str(root)), root)
        self.protected = protected

    def _matches_target(self, resolved: Path) -> bool:
        return resolved.is_relative_to(self._workspace_dir) or any(
            resolved.is_relative_to(path) for path in _targets.get()
        )

    def _path_allowed_by_scope(self, resolved, scope, operation, tool_name=None):
        return self._matches_target(resolved)

    def check(self, capability: str, resource: dict, tool_name: str | None = None) -> PermissionDecision:
        if capability in (FILESYSTEM_READ, FILESYSTEM_WRITE):
            target = Path(resource["path"]).resolve()
            if any(target.is_relative_to(base) for base in self.protected):
                return PermissionDecision(allowed=False, reason="网页资源及登录配置不能作为工具输入或输出。")
            if not self._matches_target(target):
                return PermissionDecision(allowed=False, reason="路径不属于本次操作目标。")
        return super().check(capability, resource, tool_name)


async def run_tool(
    tool: Tool, data: dict, targets: list[Path], cancelled: Callable[[], bool],
) -> AsyncIterator[dict]:
    token = _targets.set(tuple(targets))
    try:
        result, _ = await invoke_tool_with_permissions(
            tool, data["arguments"], is_cancelled=cancelled,
            invocation_context=ToolInvocationContext(parent_tool_call_id=data["id"]),
        )
        if result.permission_request:
            result = ToolResult(success=False, error="该工具要求额外确认，本次操作未执行。")
    finally:
        _targets.reset(token)
    yield {"type": "result", "result": result.model_dump(mode="json", exclude={"permission_request"})}


@dataclass
class Session:
    owner: str = field(default_factory=lambda: uuid4().hex)
    scratch: SessionSkillScratch | None = None
    resources: dict[str, Tool] = field(default_factory=dict)
    turns: deque[str] = field(default_factory=lambda: deque(maxlen=256))

    async def close(self) -> None:
        async with AsyncExitStack() as stack:
            if self.scratch:
                stack.push_async_callback(close_skill_scratch_dir, self.scratch)
            stack.push_async_callback(BackgroundShellManager.terminate_owner, self.owner)
            sandbox = self.resources.get("execute_code")
            if isinstance(sandbox, JupyterSandboxTool):
                stack.push_async_callback(sandbox.shutdown_owned_sessions)


class PreparedTurn:
    def __init__(self, root: Path, session: Session, data: dict, selection: dict):
        self.root = root
        self.session = session
        self.session_id = data["sessionId"]
        self.turn_id = data["turnId"]
        self.options = {k: data.get(k) for k in OPTIONS}
        self.selection = selection
        self.tools: dict[str, Tool] = {}
        self.client = None
        self.scratch = None

    def matches(self, data: dict) -> bool:
        return (data.get("sessionId") == self.session_id and data.get("turnId") == self.turn_id
                and all(type(data.get(k)) is type(value) and data.get(k) == value
                        for k, value in self.options.items()))

    def register(
        self, config: Config, caps, bash: Path | None, protected: tuple[Path, ...],
    ) -> SkillRuntimeContext:
        registered = list(caps.base_tools)
        python = Path(sys.executable)
        runtime = build_skill_runtime_context(
            sandbox_mode=True, shell_python_path=python, sandbox_env=SandboxEnvironment(python_path=python),
        )
        self.scratch = add_workspace_tools(
            registered, config, self.root, non_interactive=True, output=lambda _: None,
            permission_engine=OperationPaths(self.root, protected), sandbox_mode=True,
            # Bash risk classification and user interaction run in the Worker.
            bypass_dangerous_command_approval=True,
            process_owner_id=self.session.owner, skill_loader=caps.skill_loader,
            skill_runtime_context=runtime, llm=self.client, skill_entry="acp",
        )
        # No desktop-owned schedule/config windows or configured Obsidian CLI.
        for tool in registered:
            if tool.name in ("create_scheduled_task", "mcp_config") or tool.name.startswith("obsidian_"):
                continue
            if isinstance(tool, BashTool):
                configure_shell(tool, bash)
            if isinstance(tool, JupyterSandboxTool):
                tool.update_runtime_env(dict.fromkeys(PRIVATE_ENV, ""))
            if tool.name in ("todo_read", "todo_write", "execute_code", "sandbox_status"):
                tool = self.session.resources.setdefault(tool.name, tool)
            self.tools[tool.name] = tool
        caps.bind(self.tools)
        if self.session.scratch is None:
            # A persistent kernel keeps its initial scratch environment across turns.
            self.session.scratch, self.scratch = self.scratch, None
        return runtime

    async def close(self) -> None:
        async with AsyncExitStack() as stack:
            if self.client:
                stack.push_async_callback(self.client.aclose)
            if self.scratch:
                stack.push_async_callback(close_skill_scratch_dir, self.scratch)
            stack.push_async_callback(
                BackgroundShellManager.terminate_owner, self.session.owner, lifetime=BASH_LIFETIME_TURN,
            )
