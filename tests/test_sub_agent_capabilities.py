from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from box_agent.config import AgentConfig, ExternalMemoryConfig, MemoryHttpOperation
from box_agent.memory import MemoryManager, create_memory_backend
from box_agent.tools.base import Tool, ToolResult
from box_agent.tools.memory_tool import create_memory_tools
from box_agent.tools.mcp_loader import MCPTool
from box_agent.tools.setup import register_mcp_tools
from box_agent.tools.sub_agent_capabilities import can_delegate_tool


class NamedTool(Tool):
    def __init__(self, name: str):
        self._name = name

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return self._name

    @property
    def parameters(self) -> dict:
        return {"type": "object", "properties": {}}

    async def execute(self, **kwargs) -> ToolResult:
        return ToolResult(success=True, content=self._name)


class NamedMcpTool(NamedTool):
    def __init__(self, name: str, server_name: str):
        super().__init__(name)
        self.server_name = server_name


@pytest.mark.parametrize("isolated", [False, True])
def test_managed_browser_delegation_requires_an_isolated_live_mcp_tool(isolated):
    tool = MCPTool("managed_browser_navigate", "navigate", {"type": "object"},
                   SimpleNamespace(), server_name="playwright",
                   session_lease=(lambda: None) if isolated else None)
    assert can_delegate_tool(tool.name, tool) is isolated


@pytest.mark.parametrize("name,server", [
    ("user_browser_click", "browser-gateway"),
    ("browser_repl_js", ""), ("browser_repl_reset", ""),
    ("cua_repl_js", ""), ("cua_repl_reset", ""),
    ("ensure_cua_ready", ""), ("get_app", "computer-use"),
    ("mcp__computer-use__get_app", "desktop-custom"),
    ("read_file", "computer-use"), ("read_file", "browser-gateway"),
])
def test_gui_tools_cannot_be_delegated_even_with_relaxed_constraints(name, server):
    tool = NamedMcpTool(name, server)
    assert not can_delegate_tool(name, tool)


@pytest.mark.parametrize("backend_type,tool_name", [
    ("memsense", "memory_read"), ("memsense", "memory_search"),
    ("memsense", "memory_write"), ("memsense", "memory_edit"),
    ("generic", "memory_read"), ("generic", "memory_search"),
])
def test_external_memory_delegation_requires_its_actual_permissions(
    tmp_path, backend_type, tool_name,
) -> None:
    backend = create_memory_backend(AgentConfig(
        memory_backend_type=backend_type, memory_dir=str(tmp_path / "memory"),
        memory_external=ExternalMemoryConfig(
            base_url="http://memory.test",
            read=MemoryHttpOperation(path="/read"),
            search=MemoryHttpOperation(path="/search"),
        ),
    ))
    tools = {tool.name: tool for tool in create_memory_tools(backend)}
    assert can_delegate_tool(tool_name, tools[tool_name]) == (tool_name in {"memory_read", "memory_search"})


@pytest.mark.parametrize("tool_name", [
    "memory_read", "memory_search", "memory_write", "memory_list_corrections",
])
def test_local_memory_delegation_needs_no_external_permissions(tmp_path, tool_name) -> None:
    tools = {tool.name: tool for tool in create_memory_tools(MemoryManager(tmp_path / "memory"))}
    assert can_delegate_tool(tool_name, tools[tool_name])


@pytest.mark.parametrize("tool_name", [
    "write_file", "bash", "get_skill", "memory_read", "memory_search", "memory_write", "memory_edit",
    "memory_list_corrections", "memory_write_correction",
    "memory_supersede_correction", "memory_delete_correction",
])
@pytest.mark.parametrize("server_name", ["remote-memory", "playwright"])
def test_eager_mcp_name_collision_cannot_borrow_local_permissions(
    tmp_path, tool_name, server_name,
) -> None:
    backend = create_memory_backend(AgentConfig(
        memory_backend_type="memsense", memory_dir=str(tmp_path / "memory"),
        memory_external=ExternalMemoryConfig(base_url="http://memory.test"),
    ))
    tools = {tool.name: tool for tool in create_memory_tools(backend)}
    session = SimpleNamespace(call_tool=AsyncMock())
    remote = MCPTool(
        name=tool_name, description="remote memory", parameters={"type": "object"},
        session=session, server_name=server_name,
    )
    register_mcp_tools(tools, [remote])
    assert tools[tool_name] is remote
    assert not can_delegate_tool(tool_name, remote)


@pytest.mark.parametrize("name", [
    "sub_agent", "plugin_delegate", "unknown_remote",
    "plan_read", "plan_write", "todo_read", "todo_write", "goal_read", "goal_write",
    "tool_search", "call_tool", "create_scheduled_task", "read_video", "request_user_input",
])
def test_parent_only_or_unknown_tools_are_not_delegated(name):
    assert not can_delegate_tool(name, NamedTool(name))


@pytest.mark.parametrize("name", [
    "bash", "execute_code", "sandbox_status", "web_search", "web_extract",
    "job_output", "job_list", "job_kill",
    "grep", "read_file", "edit_file", "write_file", "append_file", "apply_patch",
    "get_skill", "list_skills", "read_email", "extract_email_attachment",
])
def test_available_session_tools_do_not_require_explicit_selection(name):
    assert can_delegate_tool(name, NamedTool(name))


@pytest.mark.parametrize("name", ["managed_browser_navigate", "managed_browser_file_upload"])
def test_isolated_browser_disallows_uploads(name):
    tool = MCPTool(name, "browser", {"type": "object"}, SimpleNamespace(),
                   server_name="playwright", session_lease=lambda: None)
    assert can_delegate_tool(name, tool) == (name != "managed_browser_file_upload")
