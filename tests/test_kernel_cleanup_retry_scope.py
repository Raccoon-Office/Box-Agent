"""Retired parent/child kernels must remain reachable by original-run cleanup."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from box_agent.run_control import RunControl
from box_agent.tools.base import bind_tool_cancellation
from box_agent.tools.jupyter_tool import JupyterSandboxTool


async def test_kernel_retry_clears_only_the_original_resource_failure(monkeypatch):
    monkeypatch.setattr(JupyterSandboxTool, "_sessions", {})
    monkeypatch.setattr(JupyterSandboxTool, "_retired_sessions", {})
    old, peer = RunControl(), RunControl()
    tool = JupyterSandboxTool(process_owner_id="old")
    session = SimpleNamespace(stop=AsyncMock(side_effect=[OSError("first close failed"), None]))
    tool._sessions[tool._session_key("kernel")] = session
    old.mark_cleanup_failed("other-resource")
    with bind_tool_cancellation(lambda: old.cancelled, old):
        await tool._discard_session("kernel")
    assert old.cleanup_failed
    with bind_tool_cancellation(lambda: peer.cancelled, peer):
        await tool.shutdown_owned_sessions()
    old.clear_cleanup_failure("other-resource")
    assert old.cleanup_confirmed
    assert peer.cleanup_confirmed


async def test_parent_retirement_retries_child_kernel_without_touching_peer(monkeypatch):
    monkeypatch.setattr(JupyterSandboxTool, "_sessions", {})
    monkeypatch.setattr(JupyterSandboxTool, "_retired_sessions", {})
    parent = JupyterSandboxTool(process_owner_id="old")
    child = parent.fork_for_child("child")
    peer = JupyterSandboxTool(process_owner_id="old-peer")
    failed = SimpleNamespace(stop=AsyncMock(side_effect=[OSError("first close failed"), None]))
    live_peer = SimpleNamespace(stop=AsyncMock())
    child._sessions[child._session_key("kernel")] = failed
    peer._sessions[peer._session_key("kernel")] = live_peer
    await child._discard_session("kernel")
    assert parent.has_live_kernel
    await parent.shutdown_owned_sessions()
    assert failed.stop.await_count == 2
    assert not parent.has_live_kernel
    live_peer.stop.assert_not_awaited()
    assert peer.has_live_kernel


async def test_dead_kernel_replacement_retains_and_closes_its_old_tree(monkeypatch, tmp_path):
    monkeypatch.setattr(JupyterSandboxTool, "_sessions", {})
    monkeypatch.setattr(JupyterSandboxTool, "_retired_sessions", {})
    tool = JupyterSandboxTool(workspace_dir=str(tmp_path), process_owner_id="old")
    old = SimpleNamespace(stop=AsyncMock(), is_alive=lambda: False)
    tool._sessions[tool._session_key("kernel")] = old
    environment = SimpleNamespace(ensure_ready=AsyncMock(), _explicit_python=True)
    monkeypatch.setattr(tool, "_get_sandbox_env", lambda: environment)
    monkeypatch.setattr(tool, "_start_session", AsyncMock())
    result = await tool.execute("print(42)", session_id="kernel")
    assert "KERNEL_DIED" in result.error
    old.stop.assert_awaited_once()
    assert id(old) not in tool._retired_sessions
    tool._start_session.assert_awaited_once()
