"""Bind native session tools to browser state and host execution handles."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Any

from box_agent.tools.base import Tool, ToolInvocationContext, ToolResult
from box_agent.tools.file.read_tool import ReadTool
from box_agent.tools.file_tools import WriteTool
from box_agent.tools.jupyter_tool import JupyterSandboxTool
from box_agent.tools.mcp_tool_catalog import get_mcp_tool_catalog
from box_agent.tools.runtime import SkillRuntime, SkillRuntimeContext
from box_agent.tools.setup import _workspace_tool_registrations
from box_agent.tools.skill_loader import Skill, SkillLoader

if __package__:
    from .browser_child import child_write_targets
    from .browser_permissions import _remote_path
else:
    from browser_child import child_write_targets
    from browser_permissions import _remote_path


def browser_skill_runtime(prepared: dict) -> SkillRuntimeContext:
    """Use executor discovery for prompt facts. Pyodide cannot probe host paths."""
    runtimes = {}
    for name in ("python", "node"):
        facts = prepared.get("runtimeFacts", {}).get(name, {})
        provider, status = facts.get("provider"), facts.get("status")
        if provider not in {"box_agent", "host"} or status not in {"available", "unavailable"}:
            provider, status = "missing", "missing"
        runtimes[name] = SkillRuntime(kind=name, status=status, provider=provider)
    return SkillRuntimeContext(runtimes=runtimes, sandbox_mode=True)


def browser_skill_loader(prepared: dict) -> SkillLoader | None:
    """Use the enabled Skill snapshot discovered for this workspace."""
    if prepared.get("skills") is None:
        return None
    loader = SkillLoader(sources=[])
    path_type = PureWindowsPath if prepared.get("platform") == "Windows" else Path
    for record in prepared["skills"]:
        path = record.get("skill_path")
        skill = Skill(**{**record, "skill_path": path_type(path) if path else None})
        loader.loaded_skills[skill.name] = skill
    loader._all_skills = loader.loaded_skills.copy()
    return loader


class HostTool(Tool):
    """Validate and authorize each operation in the Worker before sending it."""

    uses_invocation_context = True

    def __init__(self, session, spec: dict) -> None:
        self._approval = ContextVar("host_approval", default=None)
        self.session = session
        self.spec = spec
        self._pending_outputs: dict[str, tuple[str, ...]] = {}
        self.aliases = tuple(spec.get("aliases", ()))
        self.ends_turn_on_success = spec.get("endsTurnOnSuccess", False)
        if spec.get("isMcp"):
            self.server_name = spec.get("serverName", "")
            self.mcp_tool_id = spec.get("mcpToolId", self.name)
            for key in (
                "remote_name", "mcp_connector_id", "mcp_connector_name", "mcp_always_load", "mcp_search_description",
            ):
                if key in spec.get("mcp", {}):
                    setattr(self, key, spec["mcp"][key])

    @property
    def mcp_generation(self) -> int | None:
        return getattr(self, "_mcp_generation", None)

    def approve_permission_request(self, request: dict) -> None:
        if request.get("scope") == "safety":
            self._approval.set(request)

    @property
    def name(self) -> str:
        return self.spec["name"]

    @property
    def description(self) -> str:
        return self.spec["description"]

    @property
    def parameters(self) -> dict:
        return self.spec["parameters"]

    async def _invoke_validated(
        self, arguments: dict[str, Any], *, context: ToolInvocationContext | None,
    ) -> ToolResult:
        if not context or not context.parent_tool_call_id:
            return ToolResult(success=False, error="缺少工具调用标识，未执行。")
        call_id = context.parent_tool_call_id
        approval = self._approval.get()
        self._approval.set(None)
        try:
            constraints = {}
            scopes = getattr(context, "write_scope", None)
            if scopes is not None:
                constraints["writeTargets"] = await child_write_targets(
                    self.session, self.name, arguments, scopes, self._pending_outputs,
                )
            if isinstance(self, RemoteSandbox) and self.child_id:
                constraints["childKernel"] = self.child_id
            targets = await self.session.permissions.authorize(self.session, self.spec, arguments, approval)
            if isinstance(targets, ToolResult):
                return targets
            if self.session.control.cancelled:
                return ToolResult(success=False, error="任务已停止。")
            async for row in self.session.request(
                "tool", id=call_id, name=self.name, arguments=arguments, targets=targets, **constraints,
            ):
                if row.get("type") == "result":
                    if "kernelStatus" in row:
                        self._status = row["kernelStatus"]
                    result = ToolResult.model_validate(row["result"])
                    if result.success and self.name == "publish_artifact" and scopes is not None:
                        if arguments.get("action") == "begin":
                            write_id = (result.raw_output or {}).get("write_id")
                            if write_id:
                                self._pending_outputs[write_id] = tuple(constraints["writeTargets"])
                        elif arguments.get("action") in {"commit", "abort"}:
                            self._pending_outputs.pop(arguments.get("write_id"), None)
                    return result
        except (RuntimeError, ValueError) as exc:
            return ToolResult(success=False, error=str(exc))
        self.session.unconfirmed.add(call_id)
        return ToolResult(success=False, error="工具连接中断，执行结果未知。请先核实状态，避免重复写入。")


class RemoteRead(HostTool, ReadTool):
    """Keep native multi-page reads for delegated batch tasks."""


@dataclass(frozen=True)
class _WriteReceipt:
    next_index: int
    conflicted_chunks: tuple[int, ...]
    recovery: str

    def replay_instruction(self) -> str:
        return self.recovery


class RemoteWrite(HostTool):
    """Drive the native completion gate from host transaction receipts."""

    create_completion_gate = WriteTool.create_completion_gate
    restore_completion_gate = WriteTool.restore_completion_gate

    def __init__(self, session, spec: dict):
        super().__init__(session, spec)
        self._pending = {}

    def _target(self, path: str):
        return _remote_path(self.session.workspace) / path

    async def _invoke_validated(self, arguments, *, context):
        result = await super()._invoke_validated(arguments, context=context)
        raw = result.raw_output or {}
        if raw.get("path") and context and context.completion_gate:
            path = self._target(raw["path"])
            if raw.get("transaction_state") == "active":
                self._pending[path] = _WriteReceipt(
                    next_index=raw.get("next_chunk_index", 0),
                    conflicted_chunks=(raw["replay_chunk_index"],) if "replay_chunk_index" in raw else (),
                    recovery=result.error or "",
                )
            else:
                self._pending.pop(path, None)
            context.completion_gate.observe(result)
        return result

    def cleanup_pending_writes(self) -> list[str]:
        paths = list(map(str, self._pending))
        self._pending.clear()
        return paths


class RemoteSandbox(HostTool, JupyterSandboxTool):
    """Let SubAgentTool own child kernel lifetime without running Python in the Worker."""

    def __init__(self, session, spec: dict, child_id: str | None = None):
        JupyterSandboxTool.__init__(self, workspace_dir=session.workspace)
        HostTool.__init__(self, session, spec)
        self.child_id = child_id
        self._status = {"sessions": [], "total_sessions": 0, "current_session_id": None}

    def fork_for_child(self, child_id: str) -> RemoteSandbox:
        return RemoteSandbox(self.session, self.spec, child_id)

    def get_status(self) -> dict:
        return self._status

    async def shutdown_owned_sessions(self) -> None:
        if self.child_id and not self.session.control.cancelled:
            async for _ in self.session.request("kernel/release", childKernel=self.child_id):
                return


def add_browser_tools(session, tools: list[Tool], config, workspace, **kwargs) -> None:
    """Use the same registrations as ACP for Worker-owned tools, including SubAgentTool."""
    prepared = session.prepared
    catalog = get_mcp_tool_catalog()
    catalog.clear()
    servers = {}
    for spec in prepared["tools"]:
        proxy = {
            "read_file": RemoteRead, "write_file": RemoteWrite, "execute_code": RemoteSandbox,
        }.get(spec["name"], HostTool)
        tool = proxy(session, spec)
        tools.append(tool)
        if spec.get("isMcp") and config.tools.mcp.deferred_loading_enabled:
            servers.setdefault(tool.server_name, []).append(tool)
    for name, entries in servers.items():
        catalog.replace_server(name, entries)
    catalog.mark_ready()
    for name, create in _workspace_tool_registrations(
        config, tools=tools, workspace_dir=workspace, llm=kwargs.get("llm"),
        skill_loader=kwargs.get("skill_loader"), skill_access_filter=kwargs.get("skill_access_filter"),
        capability_state_provider=kwargs.get("capability_state_provider"),
        process_owner_id=kwargs.get("process_owner_id"), skill_entry=kwargs.get("skill_entry"),
        auto_resolve_decisions=kwargs.get("auto_resolve_decisions", False),
    ):
        if name in {"todo_write", "todo_read", "request_user_input", "request_user_decision",
                    "report_execution_result", "sub_agent"}:
            tool = create()
            if name == "sub_agent":
                tool._model_exposure_direct = not config.tools.on_demand_tool_exposure
            tools.append(tool)
