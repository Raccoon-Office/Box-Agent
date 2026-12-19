"""Reverse RPC cancellation is opt-in and names the exact host operation."""

import asyncio
from types import SimpleNamespace

import pytest

from box_agent.acp import BoxACPAgent
from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from tests.acp_helpers import acp_params
from tests.test_acp import DummyConn, DummyLLM


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["runtime", "search", "install", "connector"])
@pytest.mark.parametrize("capable", [False, True])
async def test_cancelled_host_request_notifies_exact_operation_only_when_supported(tmp_path, monkeypatch, kind, capable):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))

    class HostConn(DummyConn):
        def __init__(self):
            super().__init__()
            self.started = asyncio.Event()
            self.calls = []
            self.notifications = []
            self.operation_running = False

        async def ext_method(self, method, payload):
            self.calls.append((method, payload))
            # Model the separate host: cancelling this response waiter does not stop its work.
            self.operation_running = True
            self.started.set()
            await asyncio.Event().wait()

        async def ext_notification(self, method, payload):
            self.notifications.append((method, payload))
            if payload.get("operationId") == self.calls[-1][1].get("operationId"):
                self.operation_running = False

    conn = HostConn()
    host = BoxACPAgent(conn, Config(llm=LLMConfig(api_key="test-key"),
        agent=AgentConfig(workspace_dir=str(tmp_path)), tools=ToolsConfig(enable_sub_agent=False)), DummyLLM(), [], "system")
    capabilities = {"runtime_environment": 1, "skillhub_search": 1, "skillhub_install": 1}
    if kind == "connector":
        capabilities.update(connector_discovery=1, connector_recommendation=1, connector_search=1)
    if capable:
        capabilities["host_operation_cancellation"] = 1
    session = await host.new_session(**acp_params(SimpleNamespace(cwd=str(tmp_path), field_meta={"host_capabilities": capabilities})))
    tools = host._sessions[session.sessionId].agent.tools
    if kind == "connector":
        request = tools["search_connectors"].discovery.market_search(["flomo"])
    elif kind == "runtime":
        request = tools["local_environment"]._requester({"capability": "python", "action": "ensure"})
    elif kind == "search":
        request = tools["search_skillhub"]._searcher({"query": "fixture", "gapType": "missing_tool_or_runtime"})
    else:
        request = tools["install_skillhub_skill"]._installer({"skillId": "fixture"})
    task = asyncio.create_task(request)
    await asyncio.wait_for(conn.started.wait(), 2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 2)
    payload = conn.calls[0][1]
    if capable:
        assert isinstance(payload.get("operationId"), str) and payload["operationId"]
        assert conn.notifications == [("session/host_operation_cancel", {
            "sessionId": session.sessionId, "operationId": payload["operationId"],
        })]
        assert conn.operation_running is False
    else:
        assert "operationId" not in payload
        assert conn.notifications == []
        assert conn.operation_running is True


@pytest.mark.asyncio
async def test_host_request_timeout_notifies_once_without_replaying_the_operation():
    from unittest.mock import AsyncMock

    conn = SimpleNamespace(ext_method=AsyncMock(side_effect=lambda *_: None))

    async def stalled(*_):
        await asyncio.Event().wait()

    conn.ext_method = AsyncMock(side_effect=stalled)
    conn.ext_notification = AsyncMock()
    host = object.__new__(BoxACPAgent)
    host._conn = conn
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(host._request_host_tool("session/skillhub_install", {
            "sessionId": "fixture-session", "skillId": "fixture",
        }, cancellable=True), 0.01)
    conn.ext_method.assert_awaited_once()
    conn.ext_notification.assert_awaited_once()
    assert conn.ext_notification.call_args.args == ("session/host_operation_cancel", {
        "sessionId": "fixture-session", "operationId": conn.ext_method.call_args.args[1]["operationId"],
    })


@pytest.mark.asyncio
async def test_failed_optional_host_cancellation_preserves_cancelled_error():
    from unittest.mock import AsyncMock

    host = object.__new__(BoxACPAgent)
    host._conn = SimpleNamespace(ext_method=AsyncMock(side_effect=asyncio.CancelledError),
        ext_notification=AsyncMock(side_effect=RuntimeError("disconnected")))
    with pytest.raises(asyncio.CancelledError):
        await host._request_host_tool("session/runtime_environment", {"sessionId": "fixture"}, cancellable=True)
