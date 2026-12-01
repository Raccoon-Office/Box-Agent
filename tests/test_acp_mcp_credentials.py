"""Credential recovery must not become a prerequisite for ordinary ACP prompts."""

import asyncio
import json
import socket
from pathlib import Path

import pytest
from acp.agent.connection import AgentSideConnection
from acp.connection import Connection

from box_agent.acp.stdio_compat import StdioTransport
from box_agent.tools import mcp_loader, mcp_tool_catalog
from tests.test_acp_history_edit import CaptureLLM, adapter
from tests.test_mcp_sources import isolated_connector_runtime
from tests.test_mcp_tool_search import FakeMCPTool


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", ["user", "connector"])
@pytest.mark.parametrize("outcome", ["success", "failure", "exception"])
async def test_login_change_and_pending_credential_reconnect_leave_both_sessions_responsive(
    tmp_path, monkeypatch, isolated_connector_runtime, owner, outcome,
):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    monkeypatch.setattr(mcp_loader, "_cua_service", None)
    catalog = mcp_tool_catalog.MCPToolCatalog()
    monkeypatch.setattr(mcp_tool_catalog, "_CATALOG", catalog)
    # Startup writes these process-wide inputs; restore them after this test.
    for name in ("_mcp_auth_file", "_mcp_auth_token"):
        monkeypatch.setattr(mcp_loader, name, "")
    monkeypatch.setattr(mcp_loader, "_mcp_sources", ())
    login_file = tmp_path / "auth.json"
    login_file.write_text(json.dumps({"access_token": "old-product-login"}))
    config = {"url": "https://target.test/mcp"}
    credential_ref = "target-credential" if owner == "connector" else "user-mcp:target"
    if owner == "connector":
        config.update({"credentialRef": credential_ref, "_connectorId": "target"})
        source = tmp_path / "connectors.json"
        source.write_text(json.dumps({"mcpServers": {"target": config}}))
        monkeypatch.setenv("BOX_AGENT_CONNECTOR_MCP_CONFIG_PATH", str(source))
    user_servers = {"unrelated": {"url": "https://unrelated.test/mcp"}}
    if owner == "user":
        user_servers["target"] = config
    Path(mcp_loader._mcp_config_path).write_text(json.dumps({"mcpServers": user_servers}))

    async def rejected_connect(conn):
        conn.last_error = "Authorization required"
        conn.last_auth_status = 401
        return False

    monkeypatch.setattr(mcp_loader.MCPServerConnection, "connect", rejected_connect)
    await mcp_loader.load_mcp_tools_async(mcp_loader._mcp_config_path, auth_file=str(login_file))
    login_file.write_text(json.dumps({"access_token": "new-product-login"}))
    calls = []
    started, release = asyncio.Event(), asyncio.Event()

    async def slow_connect(conn):
        calls.append((conn.name, dict(conn.headers)))
        started.set()
        await release.wait()
        if outcome == "exception":
            raise RuntimeError("Target handshake failed")
        if outcome == "failure":
            conn.last_error = "Target rejected new credential"
            conn.last_auth_status = 403
            return False
        conn.tools = [FakeMCPTool("target_echo", "target")]
        return True

    monkeypatch.setattr(mcp_loader.MCPServerConnection, "connect", slow_connect)
    llm = CaptureLLM()
    host = adapter(tmp_path, llm)
    updates = []

    async def on_message(method, params, notification):
        if method == "session/update":
            updates.append(params)

    local, remote = socket.socketpair()
    client_reader, client_writer = await asyncio.open_connection(sock=local)
    agent_reader, agent_writer = await asyncio.open_connection(sock=remote)
    server = AgentSideConnection(host, StdioTransport(agent_reader, agent_writer))
    host._conn = server
    client = Connection(on_message, StdioTransport(client_reader, client_writer))
    reconnect = None

    async def prompt(session_id, text):
        result = await asyncio.wait_for(client.send_request("session/prompt", {
            "sessionId": session_id, "prompt": [{"type": "text", "text": text}],
        }), 5)
        assert result["stopReason"] == "end_turn"

    try:
        await client.send_request("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        sessions = []
        for name in ("a", "b"):
            response = await client.send_request("session/new", {
                "cwd": str(tmp_path), "mcpServers": [], "_meta": {"session_id": name},
            })
            sessions.append(response["sessionId"])

        # A product-login refresh must not reconnect either failed MCP on send.
        await prompt(sessions[0], "hello after product login refresh")
        assert calls == []

        params = {"credentialRef": credential_ref, "headers": {"Authorization": "Bearer new-mcp-token"}}
        if owner == "user":
            params["target"] = {"owner": "user", "name": "target", "config": config}
        bound = await client.send_request("_mcp/credential/set", params)
        assert bound["success"] and bound["affectedServers"] == ["target"]
        reconnect = asyncio.create_task(client.send_request("_mcp/reconnect", {"name": "target"}))
        await asyncio.wait_for(started.wait(), 3)
        assert calls == [("target", {"Authorization": "Bearer new-mcp-token"})]

        # This RPC waits for its own result; neither prompt waits for it.
        await asyncio.gather(*(prompt(session, "hello during reconnect") for session in sessions))
        assert not reconnect.done()
        assert len(llm.requests) == 3
        for session in sessions:
            assert any(item["sessionId"] == session and
                       item["update"]["sessionUpdate"] == "agent_message_chunk" for item in updates)
        statuses = await client.send_request("_mcp/status", {})
        assert next(s for s in statuses["servers"] if s["name"] == "target")["state"] == "connecting"

        release.set()
        result = await asyncio.wait_for(reconnect, 3)
        assert result["success"] is (outcome == "success")
        assert mcp_loader._mcp_status["target"].state == ("connected" if outcome == "success" else "failed")
        assert mcp_loader._mcp_status["unrelated"].state == "failed"
        assert [entry.model_name for entry in catalog.snapshot()] == (["target_echo"] if outcome == "success" else [])
        await prompt(sessions[1], "hello after reconnect result")
        assert len(calls) == 1
    finally:
        release.set()
        if reconnect is not None:
            await asyncio.gather(reconnect, return_exceptions=True)
        await host.aclose()
        await client.close()
        await server.close()
        client_writer.close()
        agent_writer.close()
        await asyncio.gather(client_writer.wait_closed(), agent_writer.wait_closed())
        await mcp_loader.cleanup_mcp_connections()
