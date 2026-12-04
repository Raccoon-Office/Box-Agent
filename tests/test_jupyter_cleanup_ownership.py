"""Failed kernel cleanup stays owned without making a busy kernel reusable."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from box_agent.run_control import RunControl
from box_agent.tools.base import bind_tool_cancellation
from box_agent.tools.jupyter_tool import JupyterSandboxTool


@pytest.fixture(autouse=True)
def isolated_kernels(monkeypatch):
    monkeypatch.setattr(JupyterSandboxTool, "_sessions", {})
    monkeypatch.setattr(JupyterSandboxTool, "_retired_sessions", {})


@pytest.mark.asyncio
async def test_successful_discard_releases_the_kernel_owner():
    tool = JupyterSandboxTool(process_owner_id="old-runtime")
    session = SimpleNamespace(stop=AsyncMock())
    tool._sessions[tool._session_key("kernel")] = session

    await tool._discard_session("kernel")

    session.stop.assert_awaited_once()
    assert not tool._sessions
    assert not tool._retired_sessions
    assert not tool.has_live_kernel


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [OSError, asyncio.CancelledError])
async def test_failed_discard_keeps_owner_for_retry_and_does_not_touch_new_runtime(failure):
    control = RunControl()
    control.request_cancel()
    old = JupyterSandboxTool(process_owner_id="old-runtime")
    replacement = JupyterSandboxTool(process_owner_id="new-runtime")
    peer = JupyterSandboxTool(process_owner_id="peer-runtime")
    session = SimpleNamespace(stop=AsyncMock(side_effect=[failure("close failed"), None]))
    new_session, peer_session = SimpleNamespace(stop=AsyncMock()), SimpleNamespace(stop=AsyncMock())
    key = old._session_key("kernel")
    old._sessions.update({key: session, replacement._session_key("kernel"): new_session,
                          peer._session_key("kernel"): peer_session})

    with bind_tool_cancellation(lambda: control.cancelled, control):
        if failure is asyncio.CancelledError:
            with pytest.raises(asyncio.CancelledError):
                await old._discard_session("kernel")
        else:
            await old._discard_session("kernel")

    assert key not in old._sessions
    assert old._retired_sessions[id(session)] == (key, session)
    assert old.has_live_kernel
    assert control.cleanup_failed and not control.cleanup_confirmed
    await old.shutdown_owned_sessions()
    assert session.stop.await_count == 2
    assert id(session) not in old._retired_sessions
    assert not old.has_live_kernel
    new_session.stop.assert_not_awaited()
    peer_session.stop.assert_not_awaited()
    assert old._sessions[replacement._session_key("kernel")] is new_session
    assert old._sessions[peer._session_key("kernel")] is peer_session


@pytest.mark.asyncio
async def test_repeated_failed_discards_of_the_same_model_id_keep_every_kernel():
    tool = JupyterSandboxTool(process_owner_id="runtime")
    key = tool._session_key("same-model-id")
    sessions = [SimpleNamespace(stop=AsyncMock(side_effect=[OSError("failed"), None])) for _ in range(2)]
    for session in sessions:
        tool._sessions[key] = session
        await tool._discard_session("same-model-id")
        assert key not in tool._sessions

    assert len(tool._retired_sessions) == 2
    await tool.shutdown_owned_sessions()
    assert not tool._retired_sessions
    assert all(session.stop.await_count == 2 for session in sessions)


@pytest.mark.asyncio
async def test_failed_shutdown_retry_keeps_retired_kernel_until_a_later_success():
    tool = JupyterSandboxTool(process_owner_id="runtime")
    session = SimpleNamespace(stop=AsyncMock(side_effect=[OSError("first"), OSError("retry"), None]))
    tool._sessions[tool._session_key("kernel")] = session
    await tool._discard_session("kernel")

    with pytest.raises(OSError, match="retry"):
        await tool.shutdown_owned_sessions()
    assert id(session) in tool._retired_sessions
    assert tool.has_live_kernel
    await tool.shutdown_owned_sessions()
    assert not tool._retired_sessions
    assert session.stop.await_count == 3


@pytest.mark.asyncio
async def test_late_discard_completion_does_not_remove_a_new_kernel_with_same_key():
    entered, release = asyncio.Event(), asyncio.Event()

    async def stop():
        entered.set()
        await release.wait()

    tool = JupyterSandboxTool(process_owner_id="runtime")
    key = tool._session_key("kernel")
    previous, replacement = SimpleNamespace(stop=stop), SimpleNamespace(stop=AsyncMock())
    tool._sessions[key] = previous
    closing = asyncio.create_task(tool._discard_session("kernel"))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        assert key not in tool._sessions
        tool._sessions[key] = replacement
        release.set()
        await asyncio.wait_for(closing, 1)
        assert tool._sessions[key] is replacement
        assert id(previous) not in tool._retired_sessions
        replacement.stop.assert_not_awaited()
    finally:
        release.set()
        await asyncio.gather(closing, return_exceptions=True)


@pytest.mark.asyncio
async def test_global_shutdown_also_retries_retired_child_kernel():
    child = JupyterSandboxTool(process_owner_id="parent").fork_for_child("child")
    session = SimpleNamespace(stop=AsyncMock(side_effect=[OSError("failed"), None]))
    child._sessions[child._session_key("kernel")] = session
    await child._discard_session("kernel")

    await JupyterSandboxTool.shutdown_all()

    assert session.stop.await_count == 2
    assert not child._sessions
    assert not child._retired_sessions
