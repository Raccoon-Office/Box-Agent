"""One foreground ACP turn. Only trusted provider code supplies process and session settings."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass, field
from io import StringIO
from pathlib import Path

from acp import PROTOCOL_VERSION, RequestError, connect_to_agent, schema, text_block
from acp.transports import default_environment

from .base import ToolResult, check_tool_cancellation
from .bash_tool import BashTool
from .process_cleanup import await_cleanup, start_cleanup

_FRAME_LIMIT = 4 * 1024 * 1024
_REPLY_LIMIT = 100_000
_START_TIMEOUT = 60
_TURN_TIMEOUT = 900


@dataclass(frozen=True)
class AcpAdapter:
    label: str
    command: tuple[str, ...]
    required_mode: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    session_meta: dict = field(default_factory=dict)
    login_hint: str = ""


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
    ask: Callable[..., Awaitable[schema.RequestPermissionResponse | None]] | None = None
    progress: Callable[[str], Awaitable[None]] | None = None
    session_id: str | None = None
    message_id: str | None = None
    reply: StringIO = field(default_factory=StringIO)
    truncated: bool = False
    denied: bool = False
    prompt_sent: bool = False
    stop_reason: str | None = None
    can_close: bool = False
    mode: str | None = None

    async def session_update(self, session_id, update, **kwargs):
        if not self.prompt_sent or session_id != self.session_id:
            return
        if self.progress and isinstance(update, schema.ToolCallStart):
            # Signal activity without copying command lines, output or private thoughts.
            await self.progress(update.kind or "other")
            return
        if not isinstance(update, schema.AgentMessageChunk) or not isinstance(update.content, schema.TextContentBlock):
            return
        # An adapter can send progress as an earlier assistant message.
        if update.message_id != self.message_id:
            self.message_id = update.message_id
            self.reply = StringIO()
            self.truncated = False
        remaining = _REPLY_LIMIT - self.reply.tell()
        self.reply.write(update.content.text[:remaining])
        self.truncated |= len(update.content.text) > remaining

    async def request_permission(self, session_id, tool_call, options, **kwargs):
        if self.prompt_sent and session_id == self.session_id:
            response = await self.ask(tool_call, options) if self.ask else None
            if response is not None:
                outcome = response.outcome
                # A declined action is distinct from the assistant's turn result.
                self.denied |= isinstance(outcome, schema.DeniedOutcome) or any(
                    o.option_id == outcome.option_id and o.kind in {"reject_once", "reject_always"}
                    for o in options
                )
                return response
            self.denied = True
        return schema.RequestPermissionResponse(outcome=schema.DeniedOutcome(outcome="cancelled"))

    async def run(self, conn, workspace: Path, task: str, adapter: AcpAdapter) -> str | None:
        label = adapter.label
        init = await asyncio.wait_for(conn.initialize(protocol_version=PROTOCOL_VERSION), _START_TIMEOUT)
        if init.protocol_version != PROTOCOL_VERSION:
            return f"{label} ACP 协议版本不兼容，请检查适配器版本。"
        caps = init.agent_capabilities and init.agent_capabilities.session_capabilities
        self.can_close = caps is not None and caps.close is not None
        session = await asyncio.wait_for(
            conn.new_session(cwd=str(workspace), mcp_servers=[], **adapter.session_meta), _START_TIMEOUT,
        )
        self.session_id = session.session_id
        self.mode = session.modes.current_mode_id if session.modes else None
        if not self.session_id.strip() or (adapter.required_mode and self.mode != adapter.required_mode):
            return f"{label} 未确认会话或指定的权限模式，未发送任务。"
        check_tool_cancellation()
        self.prompt_sent = True
        response = await asyncio.wait_for(
            conn.prompt(session_id=self.session_id, prompt=[text_block(task)]), _TURN_TIMEOUT,
        )
        self.stop_reason = response.stop_reason
        if self.stop_reason != "end_turn":
            return f"{label} 未正常完成（{self.stop_reason}）。"
        if self.denied and self.ask is None:
            return f"{label} 请求了额外权限，已拒绝，请核对实际完成的部分。"
        if not self.reply.getvalue().strip():
            return f"{label} 已结束，但没有返回文本。"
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


async def _launch(adapter: AcpAdapter, workspace: Path):
    # No host model keys, MCP settings, shell startup options or arbitrary adapter overrides.
    env = default_environment()
    env.update(adapter.env)
    # A project's node_modules/.bin must not supply the npm launcher's node.
    project = workspace.resolve()
    env["PATH"] = os.pathsep.join(
        p for p in env.get("PATH", "").split(os.pathsep)
        if os.path.isabs(p) and not Path(p).resolve().is_relative_to(project)
    )
    options = dict(
        cwd=workspace, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, limit=_FRAME_LIMIT,
    )
    if os.name == "nt":
        from .bash_windows_job import create_owned_windows_subprocess

        return await create_owned_windows_subprocess(*adapter.command, creationflags=subprocess.CREATE_NO_WINDOW, **options)
    launch = asyncio.create_task(asyncio.create_subprocess_exec(*adapter.command, start_new_session=True, **options))
    try:
        return await asyncio.shield(launch)
    except asyncio.CancelledError:
        # Cancellation can arrive after fork but before asyncio hands us the PID.
        async def reap_launch():
            await BashTool._kill_process_tree(await launch)

        cleanup = start_cleanup(reap_launch(), name="acp-assistant-launch-stop", owner=("acp-assistant-launch", id(launch)))
        await await_cleanup(cleanup, timeout=6)
        raise


async def run_assistant(adapter: AcpAdapter, workspace: Path, task: str, *, ask=None, progress=None) -> ToolResult:
    """The chosen agent owns execution. Its interactive questions go back to the caller."""
    turn = _Turn(ask=ask, progress=progress)
    label = adapter.label
    check_tool_cancellation()
    try:
        process = await _launch(adapter, workspace)
    except (OSError, ValueError):
        return ToolResult(success=False, error=f"无法启动 {label}，请检查适配器、执行权限和工作目录。")
    conn = None
    error = None
    try:
        conn = connect_to_agent(turn, _Stdio(process))
        error = await turn.run(conn, workspace, task, adapter)
    except asyncio.TimeoutError:
        error = f"等待 {label} 超时。"
    except RequestError as exc:
        if exc.code == -32000 and adapter.login_hint:
            error = adapter.login_hint
        else:
            code = exc.code if type(exc.code) is int else "未知错误"
            error = f"{label} ACP 请求失败（{code}），请检查版本和登录状态。"
    except (OSError, ValueError, RuntimeError):
        error = f"{label} ACP 连接中断或响应无效，请检查适配器和登录状态。"
    finally:
        shutdown = turn.shutdown(conn, process) if conn is not None else BashTool._kill_process_tree(process)
        cleanup = start_cleanup(shutdown, name="acp-assistant-cleanup",
                                owner=("acp-assistant", process.pid))
        try:
            await await_cleanup(cleanup, timeout=10)
        except Exception:
            # A cleanup failure must not erase the reply or imply a safe retry.
            error = "\n".join(filter(None, (error, f"{label} 进程清理未确认，请检查项目状态，勿重复执行。")))
    return ToolResult(
        success=error is None, error=error,
        content=turn.reply.getvalue() + (f"\n[{label} 回复过长，已截断]" if turn.truncated else ""),
        raw_output={"stopReason": turn.stop_reason, "permissionDenied": turn.denied, "truncated": turn.truncated,
                    "mode": turn.mode},
    )
