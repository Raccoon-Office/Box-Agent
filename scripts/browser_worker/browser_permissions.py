"""Browser-owned tool policy. The executor resolves paths but never grants access."""

from __future__ import annotations

import asyncio
import json
import ntpath
import os
import posixpath
from pathlib import Path, PurePosixPath, PureWindowsPath
from uuid import uuid4

from box_agent.config import Config
from box_agent.session_assembly import build_session_permission_policy
from box_agent.tools.base import ToolResult
from box_agent.tools.bash_tool import _dangerous_command_permission_request, _path_requires_write_permission
from box_agent.payload_privacy import redact_diagnostic_value
from box_agent.tools.chat_references import python_read_paths
from box_agent.tools.file.patch_parser import parse_patch
from box_agent.tools.permissions import (
    FILESYSTEM_READ, FILESYSTEM_WRITE, GrantStore, PermissionEngine, extract_absolute_paths,
    extract_relative_shell_paths, local_permission_request,
)
from box_agent.tools.safety import detect_dangerous_command, detect_scope_escape

MODES = {
    "default": (
        "标准模式。工作区及已批准范围外的目标可由工具请求授权。"
        "需要时直接调用相应工具并指定最小目标路径，由浏览器弹出审批，不要先拒绝或要求用户搬移文件。"
        "高风险命令逐次审批。"
    ),
    "unrestricted_filesystem": "扩展文件权限。可直接访问普通目录，高风险命令仍需逐次审批。",
    "full_access": "完全访问模式。已放开普通目录与高风险命令审批，仍须遵守工具的安全限制。",
}


def _remote_path(value: str) -> PurePosixPath | PureWindowsPath:
    if value.startswith("/") and not value.startswith("//"):
        return PurePosixPath(posixpath.normpath(value))
    path = PureWindowsPath(ntpath.normpath(value))
    if not path.is_absolute():
        raise ValueError("执行端未返回绝对路径。")
    return path


def _grant_key(value: str) -> Path:
    # GrantStore resolves paths in its local filesystem. Encode the executor's
    # components individually to retain its drive and case semantics in Pyodide.
    path = _remote_path(value)
    parts = path.parts if isinstance(path, PurePosixPath) else tuple(part.lower() for part in path.parts)
    return Path(Path.cwd().anchor, "browser-grants", *(part.encode().hex() for part in parts))


def _command_paths(command: str, workspace: str, env: dict) -> list[str]:
    paths = extract_absolute_paths(command, environment=env)
    # The shared relative scanner resolves shell directory changes against a
    # local cwd. Map its relative operands back onto the execution workspace.
    root = Path.cwd() / "browser-shell" / "workspace"
    for value in extract_relative_shell_paths(command, root, environment=env):
        if value in paths:
            continue
        if Path(value).is_relative_to(root):
            value = str(Path(value).relative_to(root))
        elif Path(value).is_relative_to(root.parent):
            value = os.path.relpath(value, root)
        if value not in paths:
            paths.append(value)
    if not paths and detect_scope_escape(command, workspace, environment=env):
        raise ValueError("无法确认命令的路径，请使用明确的绝对路径。")
    return paths


def _operands(name: str, args: dict, workspace: str, env: dict) -> list[str]:
    paths = [args.get(key) for key in ("path", "output_path", "destination_path", "python_path")]
    paths.extend(args.get("image_paths") or [])
    if name == "apply_patch":
        paths.extend(parse_patch(args["patch"]))
    elif name == "bash":
        paths.extend(args.get("temporary_files") or [])
        paths.extend(_command_paths(args["command"], workspace, env))
    elif name == "execute_code":
        paths.extend(str(path) for path in python_read_paths(args["code"], Path(".")))
    return list(dict.fromkeys(value for value in paths if value))


class _RemoteEngine(PermissionEngine):
    """Supply the native escalation classifier with the executor's actual path syntax."""

    def _compute_escalation(self, resolved, current_scope, *, requested_path):
        namespace = Path(Path.cwd().anchor, "browser-grants")
        if not requested_path.is_relative_to(namespace) or requested_path == namespace:
            return super()._compute_escalation(resolved, current_scope, requested_path=requested_path)
        parts = requested_path.relative_to(namespace).parts
        decoded = [bytes.fromhex(part).decode() for part in parts]
        path_type = PurePosixPath if decoded[0] == "/" else PureWindowsPath
        return super()._compute_escalation(resolved, current_scope, requested_path=path_type(*decoded))


class BrowserPermissions:
    """Keep ephemeral grants per workspace/session inside a single Web Worker."""

    timeout = 120

    def __init__(self) -> None:
        self.mode = "default"
        self.stores: dict[tuple[str, str], GrantStore] = {}
        self.lock = asyncio.Lock()
        self.pending = None

    def change_mode(self, mode: str) -> None:
        if mode not in MODES:
            raise ValueError("无效权限模式。")
        if mode != self.mode:
            self.stores.clear()
            self.mode = mode

    def begin(self, session, mode: str) -> None:
        self.change_mode(mode)
        self.session = session
        self.workspace = session.workspace
        key = session.workspace, session.session_id
        self.grants = self.stores.setdefault(key, GrantStore())
        self.grants.clear_prompt_grants()
        self.engine = None

    def bind_config(self, config: Config) -> None:
        workspace = _grant_key(self.workspace)
        overrides = None if self.mode == "default" else {
            "allowed_directories": [str(Path(Path.cwd().anchor, "browser-grants"))],
        }
        self.policy = build_session_permission_policy(config, workspace, self.mode, overrides)
        self.engine = _RemoteEngine(self.policy, workspace, self.grants)
        home = self.session.prepared.get("home")
        if home:
            self.engine._home_dir = _grant_key(home)

    def system_prompt(self, prepared: dict) -> str:
        self.env = {"HOME": prepared.get("home", "")}
        notes = [
            "## 本机执行环境", MODES[self.mode], f"- 当前工作目录 `{self.workspace}`",
            "尊重用户拒绝，不得换工具绕过授权。未收到执行结果时先核实状态，不要重复写入。",
        ]
        if prepared.get("home"):
            notes.append(f"- 用户主目录 `{prepared['home']}`")
        if prepared.get("desktop") and any(t["name"] == "search_files" for t in prepared["tools"]):
            notes.extend([
                f"- 用户桌面目录 `{prepared['desktop']}`",
                '用户要求查看目录中的文件时，使用 search_files，指定该目录的绝对路径和 target="files"、pattern="*"。'
                '此搜索会递归列出文件。用户只问当前层时，区分直属文件和子目录内的文件，注意分页，勿声称已列出空目录。',
            ])
        if any(t.get("isMcp") for t in prepared["tools"]):
            notes.append("每次调用 MCP 工具均需用户批准。")
        return "\n".join(notes)

    def decide(self, payload: str) -> None:
        data = json.loads(payload)
        if not self.pending:
            return
        request_id, future = self.pending
        if data.get("requestId") == request_id and not future.done() and isinstance(data.get("allow"), bool):
            future.set_result(data)

    def cancel(self) -> None:
        if self.pending and not self.pending[1].done():
            self.pending[1].set_result({"allow": False})

    async def ask(self, session, **request) -> str:
        if session.control.cancelled:
            raise ValueError("任务已停止。")
        request_id = uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self.pending = request_id, future
        session.emit("permission", requestId=request_id, **request)
        try:
            try:
                answer = await asyncio.wait_for(future, self.timeout)
            except asyncio.TimeoutError:
                answer = {"allow": False, "expired": True}
            grant = answer.get("grantScope", "prompt")
            allowed = answer["allow"] and not session.control.cancelled and (
                grant == "prompt" and request.get("temporary_supported", True)
                or grant == "session" and request.get("persistent_supported", False)
            )
            session.emit(
                "permissionResolved", requestId=request_id, allow=allowed,
                **({"expired": True} if answer.get("expired") else {"grantScope": grant if allowed else "prompt"}),
            )
            return grant if allowed else ""
        finally:
            self.pending = None

    async def negotiate(self, request: dict) -> bool:
        """Render only requests issued by the shared permission chain in this Worker."""
        async with self.lock:
            target = _grant_key(request["path"]) if request.get("scope") == "filesystem" else None
            if target is not None:
                if self.grants.prompt_path_denied(target):
                    return False
                if self.grants.has_filesystem_dir_grant(target):
                    return True
            grant = await self.ask(self.session, **{k: v for k, v in request.items() if k != "type"})
            if not grant:
                if target is not None:
                    self.grants.deny_prompt_path(target)
                return False
            if target is None:
                return self.grants.apply_permission_grant(request, grant)
            # GrantStore cannot stat remote directories in the Worker filesystem.
            directory = _grant_key(request["grant_directory"])
            if directory not in (target, target.parent):
                return False
            self.grants.add_filesystem_dir_grant(directory, grant)
            return True

    async def authorize(self, session, spec: dict, args: dict, approval: dict | None) -> list[str] | ToolResult:
        name = spec["name"]
        targets = []
        safety = None
        if spec.get("isMcp"):
            safety = local_permission_request({
                "type": "permission_request", "scope": "safety", "requested_scope": "mcp",
                "temporary_supported": True, "persistent_supported": False,
                "command": f"{name} {json.dumps(redact_diagnostic_value(args), ensure_ascii=False)}",
                "reason": "允许将这次调用参数发送给 MCP 服务？",
            })
        else:
            if self.engine is None:
                self.bind_config(Config(llm={}, agent={}, tools={}))
            operands = _operands(name, args, session.workspace, self.env)
            rows = await session.resolve_paths(operands) if operands else []
            for operand, row in zip(operands, rows):
                path = row["path"]
                targets.append(path)
                write = (
                    name in {"write_file", "append_file", "edit_file", "apply_patch", "publish_artifact"}
                    or name == "extract_email_attachment" and operand == args.get("output_path")
                    or name == "bash" and _path_requires_write_permission(args["command"], operand)
                )
                decision = self.engine.check(
                    FILESYSTEM_WRITE if write else FILESYSTEM_READ, {"path": str(_grant_key(path))}, name,
                )
                if decision.allowed:
                    continue
                if not decision.permission_request:
                    return ToolResult(success=False, error=f"Access denied for this prompt: {path}")
                directory = path if row["isDirectory"] else str(_remote_path(path).parent)
                request = local_permission_request({
                    **decision.permission_request, "path": path, "grant_directory": directory,
                })
                return ToolResult(success=False, error=request["reason"], permission_request=request)
            if name == "bash" and self.mode != "full_access":
                risk = detect_dangerous_command(args["command"], environment=self.env)
                if risk:
                    safety = _dangerous_command_permission_request(args["command"], risk)
        if safety and approval != safety:
            return ToolResult(success=False, error=safety["reason"], permission_request=safety)
        return targets
