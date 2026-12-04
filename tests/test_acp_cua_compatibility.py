"""Old desktop-host configuration through real ACP frames and fixed native tools."""
import asyncio
import json
import socket
import sys
from types import SimpleNamespace

import pytest

from box_agent.acp import BoxACPAgent
from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.plugins.cua import driver as driver_module
from box_agent.schema import StreamEvent
from box_agent.tools import mcp_loader, setup as tool_setup
from tests.test_cua_adapter_port import FakeDriver, no_native_input_in_fake_driver_tests
from tests.test_cua_cli_entry import DesktopSteps


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["legacy-host", "missing-node", "mcp-off", "legacy-mcp-off", "cua-off",
                                  "permissions", "offline", "repl-permissions"])
async def test_old_acp_host_keeps_authorized_native_entry_without_enabling_js(tmp_path, monkeypatch, case):
    from acp.agent.connection import AgentSideConnection
    from acp.connection import Connection
    from box_agent.acp.stdio_compat import StdioTransport
    from box_agent.plugins.cua.tools import NativeCuaTool

    mcp_file = tmp_path / "mcp.json"
    mcp_file.write_text(json.dumps({"mcpServers": {
        "computer-use": {"command": "cua-driver", "args": ["mcp"], "disabled": True},
    } if case == "legacy-mcp-off" else {}}))
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    monkeypatch.setenv("BOX_AGENT_MCP_CONFIG_PATH", str(mcp_file))
    monkeypatch.setenv("RACCOON_CUA_RESOURCE_DIR", str(tmp_path / "driver"))
    monkeypatch.setenv("BOX_AGENT_CUA_RUNTIME_CONFIG", json.dumps({
        "enabled": True, "mode": "external", "driver_path": "/host/old-driver", "endpoint": "/host/driver.sock",
    }))
    for key in ("BOX_AGENT_USER_MCP_CONFIG_PATH", "BOX_AGENT_SYSTEM_MCP_CONFIG_PATH",
                "BOX_AGENT_CONNECTOR_MCP_CONFIG_PATH", "BOX_AGENT_REQUIRE_CONFIGURED_BROWSER_REPL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(mcp_loader, "_cua_service", None)
    monkeypatch.setattr(mcp_loader, "_retired_cua_servers", set())
    monkeypatch.setattr("box_agent.plugins.repl.sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr("box_agent.plugins.cua.tools.sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr("box_agent.plugins.cua.config.sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(driver_module, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr("box_agent.plugins.repl.worker_sandbox.sandbox_available", lambda: True)
    config = Config(llm=LLMConfig(api_key="fixture-only", retry={"enabled": False}),
        agent=AgentConfig(workspace_dir=str(tmp_path), max_steps=8, tool_interface_version=2,
                          enable_memory=False, enable_memory_extraction=False,
                          memory_maintainer_enabled=False, memory_promotion_proposal_enabled=False),
        tools=ToolsConfig(enable_mcp=case != "mcp-off", mcp_config_path=str(mcp_file),
                          enable_skills=False, enable_bash=False, enable_file_tools=False,
                          enable_todo=False, enable_plan=False, enable_sub_agent=False))
    if case == "cua-off":
        config.plugins["cua"] = {"runtime": {"enabled": False}}
    if case in {"missing-node", "repl-permissions"}:
        config.plugins["repl"] = {"trusted_local_code": True,
            "node_path": str(tmp_path / "missing-node") if case == "missing-node" else sys.executable}
    commands, transports = [], []
    recovered = False

    async def command(*args):
        commands.append(args)
        if args[1] == "status":
            return (1, "not running") if case == "offline" and not recovered else (0, "running")
        assert args[1:3] == ("call", "check_permissions")
        assert json.loads(args[3]) == {"prompt": False}
        return 0, json.dumps({"accessibility": True,
                              "screen_recording": case not in {"permissions", "repl-permissions"} or recovered})

    def transport(command, **kwargs):
        assert command == ["/host/old-driver", "mcp", "--socket", "/host/driver.sock", "--embedded"]
        value = FakeDriver()
        transports.append(value)
        return value

    monkeypatch.setattr(driver_module, "command", command)
    monkeypatch.setattr("box_agent._vendor.mac_cua.cua_adapter.cua_adapter.McpClient", transport)
    llm = DesktopSteps()
    tools, skill_loader, mcp_task, skill_task = await tool_setup.initialize_base_tools(config, llm=llm)
    if mcp_task:
        await mcp_task
    host = BoxACPAgent(None, config, llm, tools, "Use only offered tools.", skill_loader=skill_loader)
    local, remote = socket.socketpair()
    reader, writer = await asyncio.open_connection(sock=local)
    server_reader, server_writer = await asyncio.open_connection(sock=remote)
    server = AgentSideConnection(host, StdioTransport(server_reader, server_writer))
    host._conn = server

    updates = []

    async def update(method, params, notification):
        updates.append((method, params))
        return None

    client = Connection(update, StdioTransport(reader, writer))
    try:
        await client.send_request("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        response = await client.send_request("session/new", {"cwd": str(tmp_path), "mcpServers": []})
        session_id = response["sessionId"]
        active = host._sessions[session_id].agent.tools
        expected_native = case not in {"mcp-off", "legacy-mcp-off", "cua-off", "repl-permissions"}
        assert sum(isinstance(tool, NativeCuaTool) for tool in active.values()) == (11 if expected_native else 0)
        assert ("cua_repl_js" in active) is (case == "repl-permissions")
        result = await asyncio.wait_for(client.send_request("session/prompt", {
            "sessionId": session_id, "prompt": [{"type": "text", "text": "查看 TextEdit，观察后点击 OK"}],
        }), 15)
        assert result["stopReason"] == "end_turn"
        if case in {"legacy-host", "missing-node"}:
            assert any(name == "click" for driver in transports for name, _ in driver.calls)
            assert '0 button "OK"' in llm.results["bind"].content
        elif case == "repl-permissions":
            assert "Accessibility and Screen Recording" in llm.results["repl"].content
            assert not transports
            # Missing desktop permissions affect this operation, not the ACP connection.
            async def healthy_reply(*args, **kwargs):
                yield StreamEvent(type="text", delta="second-session-ok")
                yield StreamEvent(type="finish", finish_reason="stop")

            monkeypatch.setattr(llm, "generate_stream", healthy_reply)
            retry = await client.send_request("session/new", {"cwd": str(tmp_path), "mcpServers": []})
            retried = await asyncio.wait_for(client.send_request("session/prompt", {
                "sessionId": retry["sessionId"], "prompt": [{"type": "text", "text": "继续普通对话"}],
            }), 15)
            assert retried["stopReason"] == "end_turn"
            assert any("second-session-ok" in json.dumps(params) for _, params in updates)
        else:
            assert not any(driver.calls for driver in transports)
        if case in {"offline", "permissions"}:
            detail = "Accessibility and Screen Recording" if case == "permissions" else "Host CUA daemon is unavailable"
            assert detail in llm.results["bind"].content
            recovered = True
            retry = await client.send_request("session/new", {"cwd": str(tmp_path), "mcpServers": []})
            retried = await asyncio.wait_for(client.send_request("session/prompt", {
                "sessionId": retry["sessionId"],
                "prompt": [{"type": "text", "text": "修复连接后重新查看 TextEdit 并点击 OK"}],
            }), 15)
            assert retried["stopReason"] == "end_turn"
            assert any(name == "click" for driver in transports for name, _ in driver.calls)
        assert not any("start" in row for row in commands)
    finally:
        await host.aclose()
        await client.close()
        await server.close()
        writer.close()
        server_writer.close()
        await asyncio.gather(writer.wait_closed(), server_writer.wait_closed())
        await mcp_loader.cleanup_mcp_connections()
    assert all(driver.closed for driver in transports)
