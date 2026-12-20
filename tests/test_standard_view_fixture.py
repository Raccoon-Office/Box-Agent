"""Public contracts of the neutral, package-owned MCP App fixture."""
import asyncio
import json
import os
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
from mcp.shared.exceptions import McpError

from box_agent.acp.mcp_apps import SNAPSHOT_EVENT, McpAppsACP
from box_agent.plugins.standard_package import inspect_standard_plugin
from box_agent.session_log import SessionLog
from box_agent.tools import mcp_apps, mcp_loader
from box_agent.tools.base import ToolInvocationContext
from box_agent.tools.skill_loader import SkillLoader


PACKAGE = Path(__file__).resolve().parents[1] / "examples/standard-plugins/standard-view"
URI = "ui://standard-view/view.html"
PACKAGE_INFO = {"id": "standard-view", "version": "1.2.0", "slots": [
    {"type": "composer_toggle", "skill": "standard-view", "title": "Standard View"},
    {"type": "aux_pane", "tool": "show_text", "title": "Standard View Panel"},
]}


def test_standard_view_package_owns_one_skill_and_one_portable_server(tmp_path):
    plan = inspect_standard_plugin(PACKAGE)
    assert {key: plan[key] for key in PACKAGE_INFO} == PACKAGE_INFO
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
    monkeypatch.setenv("BOX_AGENT_STANDARD_PLUGINS_ENABLED", "1")
    for key in ("STANDARD_PLUGIN_ROOT", "SYSTEM_MCP_CONFIG_PATH", "USER_MCP_CONFIG_PATH", "CONNECTOR_MCP_CONFIG_PATH"):
        monkeypatch.delenv(f"BOX_AGENT_{key}", raising=False)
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


def publish_card(
    home: Path, target: str, monkeypatch: pytest.MonkeyPatch,
) -> tuple[Path, Path, dict[str, Any]]:
    """Publish Lab's actual file/owner and activation shapes; never contact a host."""
    primary = home / "config/mcp.json"
    activation = str(uuid4())
    package = PACKAGE_INFO
    path = primary
    root = PACKAGE
    if target in {"local", "other-tool", "composer-only"}:
        if target != "local":
            composer, pane = package["slots"]
            slots = [composer] if target == "composer-only" else [{**pane, "tool": "_other"}]
            package = {**package, "slots": slots}
        projection = home / "standard-plugins" / ("a" * 64)
        path = projection / "mcp.json"
        monkeypatch.setenv("BOX_AGENT_STANDARD_PLUGIN_ROOT", str(projection))
    elif target == "cloud":
        activation = "raccoon-plugin-" + activation
        root = shutil.copytree(PACKAGE, home / "skills/cloud" / activation)
        path = home / "config/user-mcp.json"
        monkeypatch.setenv("BOX_AGENT_USER_MCP_CONFIG_PATH", str(path))
        monkeypatch.setenv("BOX_AGENT_SYSTEM_MCP_CONFIG_PATH", str(primary))
        # The product gives a legacy cloud inspection 0.5 s. A loaded CI worker can
        # exceed that for a healthy package, which drops the card binding by
        # timing alone; tests that need a failed inspection inject it directly.
        from box_agent.tools import mcp_sources
        from box_agent.tools.standard_plugin_projection import PluginFileReader

        monkeypatch.setattr(mcp_sources, "_legacy_cloud_io", PluginFileReader(limit=2, timeout=30.0))
    definition = {"command": "python", "args": ["-I", "-S", str(root / "view_server.py")],
                  "x-raccoon-standard-plugin": activation, "x-raccoon-standard-package": package}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"mcpServers": {"standard-view": definition}}))
    return primary, path, package


@pytest.mark.parametrize("ending", [b"", b"\n", b"\r\n", b"\r"], ids=["none", "lf", "crlf", "cr"])
def test_unversioned_cloud_package_keeps_its_panel_after_upload(tmp_path, monkeypatch, stdio, ending):
    from box_agent.tools.mcp_sources import configured_mcp_sources, resolve_mcp_sources

    home = tmp_path / "profile"
    primary, path, package = publish_card(home, "cloud", monkeypatch)
    payload = json.loads(path.read_text())
    definition = payload["mcpServers"]["standard-view"]
    directory = definition["x-raccoon-standard-plugin"]
    root = home / "skills/cloud" / directory
    manifest = root / "plugin.json"
    codex = root / ".codex-plugin/plugin.json"
    codex.parent.mkdir()
    manifest.rename(codex)
    data = json.loads(codex.read_text())
    del data["version"]
    codex.write_text(json.dumps(data))
    skill = root / "skills/standard-view/SKILL.md"
    original = skill.read_bytes().rstrip(b"\r\n") + ending
    skill.write_bytes(original)
    package = {**package, "version": inspect_standard_plugin(root)["version"]}
    definition["x-raccoon-standard-package"] = package
    path.write_text(json.dumps(payload))

    def resolve():
        result = resolve_mcp_sources(configured_mcp_sources(str(primary)))
        return result.servers["standard-view"].standard_package

    assert resolve() == package
    activation = directory.removeprefix("raccoon-plugin-")
    marker = f"\n<!-- raccoon-standard-plugin:{activation} -->\n".encode()
    skill.write_bytes(original + marker)
    uploaded_version = inspect_standard_plugin(root)["version"]
    assert uploaded_version != package["version"]
    assert resolve() == package
    assert skill.read_bytes() == original + marker

    other_marker = f"\n<!-- raccoon-standard-plugin:{uuid4()} -->\n".encode()
    for suffix in (other_marker, marker * 2, b"changed" + marker, marker + b"extra", marker[:-1] + b"\r\n"):
        skill.write_bytes(original + suffix)
        assert resolve() is None, suffix

    # A projection already matching the on-disk content still uses its exact version.
    skill.write_bytes(original + marker)
    definition["x-raccoon-standard-package"] = {**package, "version": uploaded_version}
    path.write_text(json.dumps(payload))
    assert resolve() == definition["x-raccoon-standard-package"]


@pytest.mark.parametrize("field", ["command", "resolved_command", "args", "env"])
def test_unavailable_cloud_paths_do_not_become_user_servers(tmp_path, monkeypatch, stdio, field):
    from box_agent.tools.mcp_sources import configured_mcp_sources, resolve_mcp_sources

    home = tmp_path / "profile"
    primary, path, _ = publish_card(home, "cloud", monkeypatch)
    payload = json.loads(path.read_text())
    definition = payload["mcpServers"]["standard-view"]
    root = home / "skills/cloud" / definition["x-raccoon-standard-plugin"]
    if field == "resolved_command":
        definition["command"] = str(root / "view_server.py")
    elif field == "command":
        definition["command"] = "${PLUGIN_ROOT}/view_server.py"
    elif field == "args":
        definition["args"] = ["${PLUGIN_DATA}/cache"]
    else:
        definition["env"] = {"CACHE": "${PLUGIN_DATA}"}
    payload["mcpServers"]["unrelated"] = {"command": "python"}
    path.write_text(json.dumps(payload))
    result = resolve_mcp_sources(configured_mcp_sources(str(primary)))
    assert set(result.servers) == {"unrelated"}
    assert result.servers["unrelated"].owner == "user"
    assert result.servers["unrelated"].config == {"command": "python"}

    # Only Linux recognizes the paired cloud layout and tracks rejected declarations
    # so a live refresh does not mistake them for withdrawals.
    if sys.platform == "linux":
        assert result.conflicts == ("standard-plugin: unsupported cloud paths",)
        assert result.invalid_cloud_projections == {"standard-view"}
    else:
        assert result.conflicts == ("standard-plugin: invalid cloud projection",)
        assert not result.invalid_cloud_projections


async def test_cloud_inspection_timeout_preserves_the_live_card_binding(tmp_path, monkeypatch, stdio):
    from box_agent.tools import mcp_sources

    primary, _, package = publish_card(tmp_path / "profile", "cloud", monkeypatch)
    try:
        tools = await mcp_loader.load_mcp_tools_async(str(primary))
        assert tools and mcp_loader.get_mcp_status()[0]["standardPackage"] == package

        def unavailable(operation):
            raise OSError("standard-plugin: filesystem timeout")

        with monkeypatch.context() as patch:
            patch.setattr(mcp_sources._legacy_cloud_io, "read", unavailable)
            assert not (await mcp_loader.reconcile_mcp_sources("user"))["success"]
            assert mcp_loader.get_mcp_tools_for_server("standard-view") == tools
            assert mcp_loader.get_mcp_status()[0]["standardPackage"] == package
        assert (await mcp_loader.reconcile_mcp_sources("user"))["success"]
        assert mcp_loader.get_mcp_tools_for_server("standard-view") == tools
    finally:
        await mcp_loader.cleanup_mcp_connections()


@pytest.fixture(params=["local", "cloud", "ordinary", "other-tool", "composer-only"])
async def loaded_card(request, tmp_path, monkeypatch, stdio):
    target = request.param
    primary, path, package = publish_card(tmp_path / "profile", target, monkeypatch)
    monkeypatch.setattr(mcp_apps, "_host_enabled", True)
    try:
        tools = await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 10)
        row, = mcp_loader.get_mcp_status()
        assert row["state"] == "connected"
        assert row["owner"] == ("user" if target in {"ordinary", "cloud"} else "standard-plugin")
        if target == "ordinary":
            assert "standardPackage" not in row
        else:
            assert row["standardPackage"] == package
        yield tools, target
        path.unlink()
        assert (await mcp_loader.reconcile_mcp_sources(row["owner"]))["success"]
        assert "standardPackage" not in mcp_loader.get_mcp_status()[0]
    finally:
        await mcp_loader.cleanup_mcp_connections()


async def test_reopen_returns_the_original_card_without_another_show_call(loaded_card, tmp_path):
    tools, target = loaded_card
    show, = [t for t in tools if "model" in t.mcp_visibility]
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
            marker = apps.marker(state, call_id)
            if target == "ordinary":
                assert "standardPlugin" not in marker and "standardPlugin" not in snapshot
            else:
                assert marker["standardPlugin"] == snapshot["standardPlugin"] == {
                    "id": "standard-view", "version": "1.2.0", "server": "standard-view", "tool": "show_text",
                }
            for value in (marker, snapshot):
                assert value.get("auxPane") is (True if target in {"local", "cloud"} else None)
                assert value.get("preferredDisplayMode") == (None if target == "ordinary" else "panel")
            assert snapshot["resourceUri"] == URI
            assert snapshot["arguments"] == {"text": text}
            assert snapshot["result"]["structuredContent"] == {"text": text, "invocationCount": count}
        await create("third", "C", 3)
    finally:
        mcp_apps.reset_mcp_app_capture(capture)
        log.close()


@pytest.mark.parametrize("labelled", [True, False], ids=["empty-slots", "legacy-activation"])
async def test_no_slot_app_cannot_reuse_another_activation(tmp_path, monkeypatch, stdio, labelled):
    from acp import RequestError

    primary, path, package = publish_card(tmp_path / "profile", "local", monkeypatch)
    config = json.loads(path.read_text())
    definition = config["mcpServers"]["standard-view"]
    if labelled:
        definition["x-raccoon-standard-package"] = {**package, "slots": []}
    else:
        del definition["x-raccoon-standard-package"]
    path.write_text(json.dumps(config))
    log = SessionLog.create(tmp_path, session_id="cards", cwd=tmp_path)
    state = SimpleNamespace(agent=SimpleNamespace(session_log=log))
    apps = McpAppsACP({"cards": state})
    capture = mcp_apps.set_mcp_app_capture(apps.capture(state), log)
    params = {"sessionId": "cards", "toolCallId": "first", "allowReadOnly": True}
    try:
        tools = await mcp_loader.load_mcp_tools_async(str(primary))
        show, = [t for t in tools if "model" in t.mcp_visibility]
        log.append("tool/call", {"callId": "first", "name": show.name, "arguments": {"text": "A"}})
        result = await show.invoke({"text": "A"}, context=ToolInvocationContext(parent_tool_call_id="first"))
        assert result.success
        original = await apps.dispatch("mcp/apps/snapshot", params)
        assert not {"standardBinding", "standardSource", "auxPane"} & original.keys()
        saved = next(iter(log.events_of_type(SNAPSHOT_EVENT)))["data"]
        legacy = saved.copy()
        legacy.pop("standardSource", None)
        if labelled:
            # Older logs prove an exact binding, not the source of a previous activation.
            log.append(SNAPSHOT_EVENT, legacy, ignorable=True)
            assert await apps.dispatch("mcp/apps/snapshot", params) == original
            log.append(SNAPSHOT_EVENT, saved, ignorable=True)
        definition["x-raccoon-standard-plugin"] = str(uuid4())
        path.write_text(json.dumps(config))
        assert (await mcp_loader.reconcile_mcp_sources("standard-plugin"))["success"]
        for method, extra in [("resource", {"uri": URI}), ("call", {"interactionId": "again"})]:
            with pytest.raises(RequestError, match="APP_SERVER_CHANGED"):
                await apps.dispatch("mcp/apps/" + method, {**params, **extra})
        if labelled:
            assert original["standardPlugin"]["id"] == package["id"]
            assert await apps.dispatch("mcp/apps/snapshot", params) == {**original, "readOnly": True}
            log.append(SNAPSHOT_EVENT, legacy, ignorable=True)
        with pytest.raises(RequestError, match="APP_SERVER_CHANGED"):
            await apps.dispatch("mcp/apps/snapshot", params)
        # A pre-binding history entry cannot be upgraded to this activation by name alone.
        unbound = legacy.copy()
        unbound.pop("standardBinding", None)
        unbound.pop("standardPlugin", None)
        log.append(SNAPSHOT_EVENT, unbound, ignorable=True)
        with pytest.raises(RequestError, match="APP_SERVER_CHANGED"):
            await apps.dispatch("mcp/apps/snapshot", params)
    finally:
        mcp_apps.reset_mcp_app_capture(capture)
        log.close()
        await mcp_loader.cleanup_mcp_connections()


@pytest.mark.parametrize("target", ["local", "cloud"])
async def test_panel_reopens_the_selected_call_only_in_its_original_session_over_stdio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stdio: list[str], target: str,
) -> None:
    from acp import PROTOCOL_VERSION, RequestError, spawn_agent_process, text_block
    from acp.helpers import SessionUpdate
    from acp.schema import ToolCallProgress, ToolCallStart

    home = tmp_path / "profile"
    _, path, _ = publish_card(home, target, monkeypatch)
    markers: dict[tuple[str, str], dict[str, Any]] = {}

    class Client:
        async def session_update(self, session_id: str, update: SessionUpdate, **meta: Any) -> None:
            if marker := (update.field_meta or {}).get("mcpApp"):
                assert isinstance(update, (ToolCallStart, ToolCallProgress))
                markers[session_id, update.tool_call_id] = marker

    agent = Path(__file__).parent / "fixtures/mcp_apps_agent.py"
    keys = ("PATH", "SYSTEMROOT", "HOME", "USERPROFILE", "BOX_AGENT_HOME", "BOX_AGENT_STANDARD_PLUGIN_ROOT",
            "BOX_AGENT_STANDARD_PLUGINS_ENABLED")
    env = {key: os.environ[key] for key in keys if key in os.environ}
    if target == "cloud":
        env["BOX_AGENT_STANDARD_PLUGIN_ROOT"] = str(home / "standard-plugins" / ("a" * 64))
    async with spawn_agent_process(
        Client(), sys.executable, str(agent), "--state-dir", str(home), "--standard-view",
        env=env, transport_kwargs={"stderr": None},
    ) as (client, _):
        async def exercise() -> None:
            await client.initialize(protocol_version=PROTOCOL_VERSION)
            for _ in range(100):
                status = await client.ext_method("mcp/status", {})
                if any(s.get("standardPackage") == PACKAGE_INFO and s["state"] == "connected" for s in status["servers"]):
                    break
                await asyncio.sleep(.05)
            else:
                pytest.fail(f"Standard View unavailable: {status}")
            cwd = str(home / "workspace")
            owner = (await client.new_session(cwd)).session_id
            peer = (await client.new_session(cwd)).session_id
            for text in ("A", "B"):
                assert (await client.prompt(owner, [text_block(text)])).stop_reason == "end_turn"
            assert set(markers) == {(owner, "show-A"), (owner, "show-B")}
            live = markers.copy()
            markers.clear()
            await client.load_session(cwd, owner)
            assert markers == live

            async def reopen(text: str, count: int) -> None:
                call_id = f"show-{text}"
                card = {"sessionId": owner, "toolCallId": call_id}
                view = {**card, "viewId": "panel"}
                await client.ext_method("mcp/apps/view", {**view, "open": True})
                snapshot = await client.ext_method("mcp/apps/snapshot", card)
                marker = markers[owner, call_id]
                assert marker["standardPlugin"] == snapshot["standardPlugin"] == {
                    "id": "standard-view", "version": "1.2.0", "server": "standard-view", "tool": "show_text",
                }
                for value in (marker, snapshot):
                    assert not {"standardBinding", "standardSource"} & value.keys()
                assert marker["preferredDisplayMode"] == snapshot["preferredDisplayMode"] == "panel"
                assert marker["resourceUri"] == snapshot["resourceUri"] == URI
                assert snapshot["arguments"] == {"text": text}
                assert snapshot["result"]["structuredContent"] == {"text": text, "invocationCount": count}
                resource = await client.ext_method("mcp/apps/resource", {**card, "uri": URI})
                assert resource["contents"][0]["text"] == (PACKAGE / "view.html").read_text(encoding="utf-8")
                await client.ext_method("mcp/apps/view", {**view, "open": False})

            await reopen("A", 1)
            await reopen("B", 2)
            other_session = {"sessionId": peer, "toolCallId": "show-A"}
            with pytest.raises(RequestError, match="MCP_APP_SNAPSHOT_UNAVAILABLE"):
                await client.ext_method("mcp/apps/snapshot", other_session)
            with pytest.raises(RequestError, match="MCP_APP_SNAPSHOT_UNAVAILABLE"):
                await client.ext_method("mcp/apps/resource", {**other_session, "uri": URI})
            await reopen("A", 1)
            assert (await client.prompt(owner, [text_block("C")])).stop_reason == "end_turn"
            await reopen("C", 3)

            # A cloud alias has the same package marker, but is not a local projection.
            if target == "cloud":
                publish_card(home, target, monkeypatch)
                assert (await client.ext_method("mcp/reconcile", {"source": "user"}))["success"]
                row, = (await client.ext_method("mcp/status", {}))["servers"]
                assert row["owner"] == "user" and row["standardPackage"] == PACKAGE_INFO
                with pytest.raises(RequestError, match="APP_SERVER_CHANGED"):
                    await client.ext_method("mcp/apps/snapshot", {
                        "sessionId": owner, "toolCallId": "show-A", "allowReadOnly": True,
                    })
                assert (await client.prompt(peer, [text_block("A")])).stop_reason == "end_turn"
                current = await client.ext_method("mcp/apps/snapshot", {
                    "sessionId": peer, "toolCallId": "show-A", "allowReadOnly": True,
                })
                assert "readOnly" not in current and current["standardPlugin"] == live[owner, "show-A"]["standardPlugin"]

                # A local projection with identical public metadata cannot inherit a cloud call.
                path.write_text(json.dumps({"mcpServers": {}}))
                publish_card(home, "local", monkeypatch)
                assert (await client.ext_method("mcp/reconcile", {}))["success"]
                row, = (await client.ext_method("mcp/status", {}))["servers"]
                assert row["owner"] == "standard-plugin" and row["standardPackage"] == PACKAGE_INFO
                with pytest.raises(RequestError, match="APP_SERVER_CHANGED"):
                    await client.ext_method("mcp/apps/snapshot", {
                        "sessionId": owner, "toolCallId": "show-A", "allowReadOnly": True,
                    })

        await asyncio.wait_for(exercise(), 30)


async def test_only_show_text_advertises_a_panel_preference(server):
    tools = {tool.name: tool for tool in (await server.session.list_tools()).tools}
    assert tools["show_text"].meta["ui"] == {
        "resourceUri": URI, "visibility": ["model"], "preferredDisplayMode": "panel",
    }
    assert tools["wait_for_text"].meta["ui"] == {"visibility": ["app"]}


async def test_card_resource_is_registered_and_reads_only_the_packaged_html(server):
    page, = (await server.session.list_resources()).resources
    assert str(page.uri) == URI and page.mimeType == "text/html;profile=mcp-app"
    content, = (await server.session.read_resource(page.uri)).contents
    assert str(content.uri) == URI and content.mimeType == page.mimeType
    assert content.text == (PACKAGE / "view.html").read_text(encoding="utf-8")
    assert "availableDisplayModes: ['inline', 'fullscreen']" in content.text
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
        initialized = await receive()
        assert initialized["id"] == 1
        assert initialized["result"]["serverInfo"] == {"name": "standard-view", "version": "1.2.0"}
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
