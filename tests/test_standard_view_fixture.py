"""Public contracts of the neutral, package-owned MCP App fixture."""
import asyncio
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest
from mcp.shared.exceptions import McpError

from box_agent.acp.mcp_apps import McpAppsACP
from box_agent.plugins.standard_package import inspect_standard_plugin
from box_agent.session_log import SessionLog
from box_agent.tools import mcp_apps, mcp_loader
from box_agent.tools.base import ToolInvocationContext
from box_agent.tools.skill_loader import SkillLoader


PACKAGE = Path(__file__).resolve().parents[1] / "examples/standard-plugins/standard-view"
URI = "ui://standard-view/view.html"


def test_standard_view_package_owns_one_skill_and_one_portable_server(tmp_path):
    plan = inspect_standard_plugin(PACKAGE)
    assert (plan["id"], plan["version"]) == ("standard-view", "1.0.0")
    assert plan["skills"] == [{"name": "standard-view", "path": "skills/standard-view"}]
    loader = SkillLoader(sources=[(PACKAGE / plan["skills"][0]["path"], "plugin")],
                         skill_settings_path=tmp_path / "settings.json")
    assert [(s.name, s.broken) for s in loader.discover_skills()] == [("standard-view", False)]
    assert set(plan["mcpServers"]) == {"standard-view"}
    assert plan["mcpServers"]["standard-view"]["command"] == "python"


@pytest.fixture
def stdio(monkeypatch, tmp_path):
    definition = inspect_standard_plugin(PACKAGE)["mcpServers"]["standard-view"]
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path / "profile"))
    monkeypatch.setenv("PATH", os.path.dirname(sys.executable) + os.pathsep + os.environ["PATH"])
    return [definition["command"], *(a.replace("${PLUGIN_ROOT}", str(PACKAGE)) for a in definition["args"])]


@pytest.fixture
async def server(monkeypatch, stdio):
    monkeypatch.setattr(mcp_apps, "_host_enabled", True)
    connection = mcp_loader.MCPServerConnection(
        "standard-view", command=stdio[0], args=stdio[1:], connect_timeout=5, execute_timeout=5,
    )
    monkeypatch.setattr(mcp_loader, "_mcp_connections", [connection])
    try:
        assert await connection.connect(), connection.last_error
        yield connection
    finally:
        await connection.disconnect()


async def test_reopen_returns_the_original_card_without_another_show_call(server, tmp_path):
    show, = [t for t in server.tools if "model" in t.mcp_visibility]
    assert show.name == "mcp__standard-view__show_text"
    log = SessionLog.create(tmp_path, session_id="cards", cwd=tmp_path)
    state = SimpleNamespace(agent=SimpleNamespace(session_log=log))
    apps = McpAppsACP({"cards": state})
    capture = mcp_apps.set_mcp_app_capture(apps.capture(state), log)

    async def create(call_id, text, count):
        log.append("tool/call", {"callId": call_id, "name": show.name, "arguments": {"text": text}})
        result = await show.invoke({"text": text}, context=ToolInvocationContext(parent_tool_call_id=call_id))
        assert result.success and json.loads(result.content) == {"text": text, "invocationCount": count}

    async def reopen(call_id):
        return await apps.dispatch("mcp/apps/snapshot", {"sessionId": "cards", "toolCallId": call_id})

    try:
        a = "A <b>literal</b> 第一"
        await create("first", a, 1)
        await create("second", "B", 2)
        for call_id, text, count in [("first", a, 1), ("second", "B", 2), ("first", a, 1)]:
            snapshot = await reopen(call_id)
            assert snapshot["resourceUri"] == URI
            assert snapshot["arguments"] == {"text": text}
            assert snapshot["result"]["structuredContent"] == {"text": text, "invocationCount": count}
        await create("third", "C", 3)
    finally:
        mcp_apps.reset_mcp_app_capture(capture)
        log.close()


async def test_card_resource_is_registered_and_reads_only_the_packaged_html(server):
    page, = (await server.session.list_resources()).resources
    assert str(page.uri) == URI and page.mimeType == "text/html;profile=mcp-app"
    content, = (await server.session.read_resource(page.uri)).contents
    assert str(content.uri) == URI and content.mimeType == page.mimeType
    assert content.text == (PACKAGE / "view.html").read_text(encoding="utf-8")
    with pytest.raises(McpError, match="Resource not found"):
        await server.session.read_resource("ui://standard-view/not-registered.html")


async def test_app_only_wait_echoes_its_card_text_and_rejects_out_of_range_delays(server):
    wait, = [t for t in server.tools if t.mcp_visibility == {"app"}]
    assert wait.remote_name == "wait_for_text"
    result = await server.session.call_tool(wait.remote_name, {"text": "from card A", "seconds": 0})
    assert not result.isError and result.content[0].text == "from card A"
    bad = await server.session.call_tool(wait.remote_name, {"text": "A", "seconds": 11})
    assert bad.isError


async def test_stdio_cancel_stops_only_the_named_wait_while_the_server_remains_responsive(stdio):
    # Use explicit wire IDs so this observes the *server's* cancellation receipt,
    # not the client task cancelling its own local future.
    proc = await asyncio.create_subprocess_exec(*stdio, stdin=asyncio.subprocess.PIPE,
                                                stdout=asyncio.subprocess.PIPE)

    async def send(method, params, **fields):
        message = {"jsonrpc": "2.0", "method": method, "params": params, **fields}
        proc.stdin.write((json.dumps(message) + "\n").encode())
        await proc.stdin.drain()

    async def receive():
        return json.loads(await asyncio.wait_for(proc.stdout.readline(), timeout=3))

    try:
        await send("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                  "clientInfo": {"name": "test", "version": "1"}}, id=1)
        assert (await receive())["id"] == 1
        await send("notifications/initialized", {})
        for rid in ("one", "two"):
            await send("tools/call", {"name": "wait_for_text", "arguments": {"text": rid, "seconds": 10}}, id=rid)
        await send("ping", {}, id=2)
        assert (await receive())["id"] == 2
        for rid in ("two", "one"):
            await send("notifications/cancelled", {"requestId": rid})
            reply = await receive()
            assert reply["id"] == rid and reply["error"]["message"] == "Request cancelled"
        await send("ping", {}, id=3)
        assert (await receive())["result"] == {}
    finally:
        proc.stdin.close()
        if proc.returncode is None:
            proc.kill()
        await proc.wait()
