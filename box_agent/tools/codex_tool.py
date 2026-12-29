"""One foreground Codex ACP turn in the parent code workspace."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from contextlib import suppress
from dataclasses import dataclass, field
from io import StringIO
from pathlib import Path

from acp import PROTOCOL_VERSION, RequestError, connect_to_agent, schema, text_block
from acp.transports import default_environment

from .base import Tool, ToolResult, check_tool_cancellation
from .bash_tool import BashTool
from .process_cleanup import await_cleanup, start_cleanup
from .safety import builtin_skill_write_error

_FRAME_LIMIT = 4 * 1024 * 1024
_REPLY_LIMIT = 100_000
_START_TIMEOUT = 60
_TURN_TIMEOUT = 900


class _Stdio:
    """Bound frames before decoding. The SDK's default reader joins unlimited chunks."""

    def __init__(self, process: asyncio.subprocess.Process):
        self.reader = process.stdout
        self.writer = process.stdin

    async def send(self, message: dict) -> None:
        self.writer.write(json.dumps(message, ensure_ascii=False).encode() + b"\n")
        await self.writer.drain()

    async def receive(self) -> dict | None:
        try:
            while line := await self.reader.readline():
                message = json.loads(line)
                if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                    return None
                # Ignore extra notifications (account, quota) unknown to ACP v1.
                if "id" not in message and message.get("method") != "session/update":
                    continue
                # The SDK flattens _meta into callback kwargs. It must not
                # override session_id or the validated update.
                params = message.get("params")
                if isinstance(params, dict):
                    params.pop("_meta", None)
                return message
        except (ValueError, RecursionError, OSError):
            pass
        # A broken stream affects just this private, single-turn connection.
        return None

    async def close(self) -> None:
        self.writer.close()


@dataclass
class _Turn:
    session_id: str | None = None
    message_id: str | None = None
    reply: StringIO = field(default_factory=StringIO)
    truncated: bool = False
    denied: bool = False
    prompt_sent: bool = False
    stop_reason: str | None = None
    can_close: bool = False

    async def session_update(self, session_id, update, **kwargs):
        if not self.prompt_sent or session_id != self.session_id:
            return
        if not isinstance(update, schema.AgentMessageChunk) or not isinstance(update.content, schema.TextContentBlock):
            return
        # Codex can send progress as an earlier assistant message.
        if update.message_id != self.message_id:
            self.message_id = update.message_id
            self.reply = StringIO()
            self.truncated = False
        remaining = _REPLY_LIMIT - self.reply.tell()
        self.reply.write(update.content.text[:remaining])
        self.truncated |= len(update.content.text) > remaining

    async def request_permission(self, session_id, **kwargs):
        if session_id == self.session_id:
            self.denied = True
        return schema.RequestPermissionResponse(outcome=schema.DeniedOutcome(outcome="cancelled"))

    async def run(self, conn, workspace: Path, task: str, mode: str) -> str | None:
        init = await asyncio.wait_for(conn.initialize(protocol_version=PROTOCOL_VERSION), _START_TIMEOUT)
        if init.protocol_version != PROTOCOL_VERSION:
            return "Codex ACP 协议版本不兼容，请检查适配器版本。"
        caps = init.agent_capabilities and init.agent_capabilities.session_capabilities
        self.can_close = caps is not None and caps.close is not None
        session = await asyncio.wait_for(
            conn.new_session(cwd=str(workspace), mcp_servers=[], codex={"ephemeral": True}), _START_TIMEOUT,
        )
        self.session_id = session.session_id
        if not self.session_id.strip() or not session.modes or session.modes.current_mode_id != mode:
            return "Codex 未确认会话或指定的权限模式，未发送任务。"
        check_tool_cancellation()
        self.prompt_sent = True
        response = await asyncio.wait_for(
            conn.prompt(session_id=self.session_id, prompt=[text_block(task)]), _TURN_TIMEOUT,
        )
        self.stop_reason = response.stop_reason
        if self.stop_reason != "end_turn":
            return f"Codex 未正常完成（{self.stop_reason}）。"
        if self.denied:
            return "Codex 请求了额外权限，已拒绝，请核对实际完成的部分。"
        if not self.reply.getvalue().strip():
            return "Codex 已结束，但没有返回文本。"
        return None

    async def shutdown(self, conn, process):
        try:
            if self.prompt_sent and self.stop_reason is None:
                with suppress(Exception):
                    await asyncio.wait_for(conn.cancel(session_id=self.session_id), 1)
            if self.session_id and self.can_close:
                with suppress(Exception):
                    await asyncio.wait_for(conn.close_session(session_id=self.session_id), 1)
            with suppress(Exception):
                await asyncio.wait_for(conn.close(), 1)
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(process.wait(), 1)
        finally:
            # Also reap any descendants left after the adapter itself exited.
            await BashTool._kill_process_tree(process)


async def _launch(executable: str, workspace: Path, mode: str):
    # No host model keys, MCP settings, shell startup options or arbitrary adapter overrides.
    env = default_environment()
    env.update(INITIAL_AGENT_MODE=mode, NO_BROWSER="1")
    if home := os.environ.get("CODEX_HOME"):
        env["CODEX_HOME"] = os.path.abspath(home)
    # In particular, never resolve the npm launcher's node from ".".
    env["PATH"] = os.pathsep.join(p for p in env.get("PATH", "").split(os.pathsep) if os.path.isabs(p))
    options = dict(
        cwd=workspace, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, limit=_FRAME_LIMIT,
    )
    if os.name == "nt":
        from .bash_windows_job import create_owned_windows_subprocess

        return await create_owned_windows_subprocess(executable, creationflags=subprocess.CREATE_NO_WINDOW, **options)
    launch = asyncio.create_task(asyncio.create_subprocess_exec(executable, start_new_session=True, **options))
    try:
        return await asyncio.shield(launch)
    except asyncio.CancelledError:
        # Cancellation can arrive after fork but before asyncio hands us the PID.
        async def reap_launch():
            await BashTool._kill_process_tree(await launch)

        cleanup = start_cleanup(reap_launch(), name="codex-launch-stop", owner=("codex-launch", id(launch)))
        await await_cleanup(cleanup, timeout=6)
        raise


class CodexTool(Tool):
    name = "delegate_to_codex"
    description = (
        "仅在用户明确要求使用 Codex 时，将独立代码任务通过 ACP 交给本机 Codex，等待并返回最后一条回复。"
        "使用当前项目和本机 Codex 账号，任务与相关代码可能发往外部服务。不要传密钥或完整对话。"
        "每次都是新会话。只在用户允许修改时选 workspace-write。请核对实际文件和测试结果。"
    )
    parameters = {
        "type": "object",
        "properties": {
            "task": {"type": "string", "description": "说明任务、范围和验收条件。", "minLength": 1, "maxLength": 32000},
            "mode": {"type": "string", "enum": ["read-only", "workspace-write"], "default": "read-only"},
        },
        "required": ["task"],
        "additionalProperties": False,
    }

    def __init__(self, workspace_dir: Path, executable: str, builtin_skills_dir: Path | None = None):
        self.workspace = workspace_dir.absolute()
        self.executable = executable
        self._builtin_skills_dir = builtin_skills_dir
        self._attachment_versions = None

    async def execute(self, task: str, mode: str = "read-only") -> ToolResult:
        if not task.strip() or task.lstrip().startswith("/") or mode not in ("read-only", "workspace-write"):
            return ToolResult(success=False, error="请提供普通文本任务和有效模式，不支持 Codex 斜杠命令。")
        if mode == "workspace-write":
            if self._attachment_versions and self._attachment_versions.selected:
                return ToolResult(success=False, error="当前有受版本保护的附件，请使用 Box-Agent 文件工具修改。")
            protected = await asyncio.to_thread(
                builtin_skill_write_error, self.workspace, self._builtin_skills_dir, include_ancestors=True,
            )
            if protected:
                return ToolResult(success=False, error=protected)

        turn = _Turn()
        check_tool_cancellation()
        try:
            process = await _launch(self.executable, self.workspace, mode)
        except (OSError, ValueError):
            return ToolResult(success=False, error="无法启动 Codex，请检查 tools.codex_acp_path、执行权限和工作目录。")
        conn = connect_to_agent(turn, _Stdio(process))
        try:
            error = await turn.run(conn, self.workspace, task, mode)
        except asyncio.TimeoutError:
            error = "等待 Codex 超时。"
        except RequestError as exc:
            if exc.code == -32000:
                error = "Codex 尚未登录，请先在本机运行 codex login。"
            else:
                code = exc.code if type(exc.code) is int else "未知错误"
                error = f"Codex ACP 请求失败（{code}）。"
        except (OSError, ValueError):
            error = "Codex ACP 连接中断或响应无效，请检查适配器和登录状态。"
        finally:
            cleanup = start_cleanup(turn.shutdown(conn, process), name="codex-acp-cleanup", owner=("codex", process.pid))
            await await_cleanup(cleanup, timeout=10)
        if error and turn.prompt_sent and mode == "workspace-write":
            error += "文件可能已修改，请先检查工作区，不要直接重试。"
        return ToolResult(
            success=error is None, error=error,
            content=turn.reply.getvalue() + ("\n[Codex 回复过长，已截断]" if turn.truncated else ""),
            raw_output={"stopReason": turn.stop_reason, "permissionDenied": turn.denied, "truncated": turn.truncated},
        )
