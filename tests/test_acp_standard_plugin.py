"""Standard plugin availability at the ACP session boundary."""
import asyncio
import json
import os
import sys

import psutil
import pytest
import yaml
from acp import PROTOCOL_VERSION

from box_agent.acp import BoxACPAgent
from box_agent.config import AgentConfig, Config, LLMConfig, MCPConfig, ToolsConfig
from box_agent.plugins import installed
from box_agent.schema import StreamEvent
from box_agent.tools import mcp_loader
from tests import test_standard_plugin_mcp_reconcile as plugins
from tests.acp_host.probe import AcpHostProbe, _send, collect_session_updates, message_text_from_updates
from tests.desktop_runtime_fixture import call
from tests.test_acp_mcp_app_followup_startup import wire
from tests.test_acp_mcp_apps import Connection
from tests.test_browser_target_stdio import read_response, wait_for_file


profile = plugins.profile  # Use the same isolated projection and cleanup at the ACP boundary.


@pytest.mark.parametrize("remove", [False, True])
@pytest.mark.parametrize("scope", ["scoped", "all", "mixed"])
async def test_local_plugin_edit_during_final_answer_does_not_request_another_reply(
    profile, monkeypatch, remove, scope,
):
    primary, _ = profile
    home = primary.parent
    monkeypatch.setenv("BOX_AGENT_STANDARD_PLUGIN_ROOT", str(home / "plugins"))
    source = plugins.ECHO.parent
    digest = installed.preview_install(home, source)["digest"]
    row = installed.install(home, source, digest, activate=True) if remove else None
    plugins.write_servers(primary, {"peer": plugins.SERVER})
    tools = await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 10)
    invocation = call("mcp__peer__echo", {"text": "once"}, 0)
    requests = []
    changes = []
    updates = []

    class Model:
        async def generate_stream(self, messages, tools=None, **kwargs):
            requests.append([m.content for m in messages if m.role == "tool"])
            updates.extend(m.content for m in messages
                           if m.source == "runtime" and "[MCP runtime update]" in str(m.content))
            if len(requests) == 1:
                yield StreamEvent(type="finish", finish_reason="tool_calls", tool_calls=[invocation])
                return
            yield StreamEvent(type="text", delta="done")
            if len(requests) == 2:
                # This turn already used MCP. An injected status here would reopen the reply.
                if row is not None:
                    installed.set_enabled(home, "standard-echo", False, row["digest"], activation=row["activation"])
                    installed.uninstall(home, "standard-echo", row["digest"])
                else:
                    installed.install(home, source, digest, activate=True)
                if scope == "mixed":
                    plugins.write_servers(primary, {"peer": plugins.SERVER, "ordinary": plugins.SERVER})
                params = {"source": "standard-plugin", "serverNames": ["standard-echo"]} if scope == "scoped" else {}
                changes.append(await host.ext_method("mcp/reconcile", params))
            yield StreamEvent(type="finish", finish_reason="stop")

    config = Config(
        llm=LLMConfig(api_key="fixture"),
        agent=AgentConfig(workspace_dir=str(home), enable_memory=False, tool_interface_version=1, max_steps=4),
        tools=ToolsConfig(enable_sub_agent=False, mcp=MCPConfig(deferred_loading_enabled=False)),
    )
    callbacks = Connection()
    host = BoxACPAgent(callbacks, config, Model(), tools, "system")
    try:
        async with wire(host, callbacks) as client:
            await client.initialize(protocol_version=PROTOCOL_VERSION)
            session = await client.new_session(str(home))
            reply = await asyncio.wait_for(client.prompt(session.session_id, [{"type": "text", "text": "Echo"}]), 10)
            assert reply.stop_reason == "end_turn" and reply.field_meta["ok"], reply
            assert len(changes) == 1 and changes[0]["success"] and changes[0]["results"], changes
            assert all("_localPluginEdit" not in item for item in changes[0]["results"])
            assert bool(mcp_loader.get_mcp_tools_for_server("standard-echo")) == (not remove)
            if scope == "mixed":
                assert len(updates) == 1 and "Server 'ordinary' is connected" in updates[0], updates
                assert requests == [[], ["once"], ["once"]]
            else:
                assert requests == [[], ["once"]]
                assert not updates
    finally:
        await host.aclose()


@pytest.mark.parametrize("method", ["reconnect", "disconnect"])
async def test_busy_plugin_does_not_inject_a_state_change(profile, method):
    primary, projected = profile
    root = primary.parent
    script = root / "slow.py"
    script.write_text(plugins.SLOW_SERVER, encoding="utf-8")
    plugins.write_servers(projected, {"slow": {
        "command": sys.executable, "args": [str(script), str(plugins.ECHO), str(root)],
    }})
    tools = await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 10)
    invocation = call("mcp__slow__echo", {"text": "completed"}, 0)
    # The slow echo fixture returns a display-only card.
    display = call("mcp_app_followup", {
        "action": "stop", "tool_call_id": invocation.id, "disposition": "display_only", "reason": "Echo complete.",
    }, 1)
    observed = []

    class EchoModel:
        async def generate_stream(self, messages, tools=None, **kwargs):
            observed.extend(messages)
            completed = {m.tool_call_id for m in messages if m.role == "tool"}
            for step in (invocation, display):
                if step.id not in completed:
                    yield StreamEvent(type="finish", finish_reason="tool_calls", tool_calls=[step])
                    return
            yield StreamEvent(type="text", delta="done")
            yield StreamEvent(type="finish", finish_reason="stop")

    config = Config(
        llm=LLMConfig(api_key="fixture"),
        agent=AgentConfig(workspace_dir=str(root), enable_memory=False, tool_interface_version=1, max_steps=4),
        tools=ToolsConfig(enable_sub_agent=False, mcp=MCPConfig(deferred_loading_enabled=False)),
    )
    callbacks = Connection()
    host = BoxACPAgent(callbacks, config, EchoModel(), tools, "system")
    try:
        async with wire(host, callbacks) as client:
            await client.initialize(protocol_version=PROTOCOL_VERSION)
            session = await client.new_session(str(root))
            turn = asyncio.create_task(client.prompt(session.session_id, [{"type": "text", "text": "Echo"}]))
            try:
                await asyncio.wait_for(plugins.wait_for_dispatch(root, turn), 5)
                result = await asyncio.wait_for(client.ext_method(f"mcp/{method}", {"name": "slow"}), 2)
                assert not result["success"] and result["busy"], result
            finally:
                (root / "release").touch()
                reply = await asyncio.wait_for(turn, 5)
            assert reply.stop_reason == "end_turn" and reply.field_meta["ok"], reply
            assert any(m.tool_call_id == invocation.id and m.content == "completed" for m in observed)
            updates = [m.content for m in observed if m.source == "runtime" and "[MCP runtime update]" in str(m.content)]
            assert not updates
            status = await client.ext_method("mcp/status", {})
            assert any(s["name"] == "slow" and s["state"] == "connected" for s in status["servers"])
    finally:
        await host.aclose()


# Read until EOF so even a killed ACP parent leaves no orphan. Never send a response.
SILENT_MCP = """
import json, os, sys
from pathlib import Path

marker = Path(sys.argv[1])
for line in sys.stdin:
    if json.loads(line)['method'] == 'initialize':
        pending = marker.with_suffix('.tmp')
        pending.write_text(str(os.getpid()))
        pending.replace(marker)
"""


async def start_with_real_discovery(profile, monkeypatch, setup="", *, skills=False):
    primary, projected = profile
    root = primary.parent
    example = Config.get_package_dir() / "config/isolated-profile-example.yaml"
    config = yaml.safe_load(example.read_text(encoding="utf-8"))
    config["tools"]["enable_mcp"] = True
    config["tools"]["enable_skills"] = skills
    (root / "config").mkdir()
    (root / "config/config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")

    # Replace only the model: the desktop fixture's install_fixture also stubs tool startup.
    command = setup + (
        "from tests.desktop_runtime_fixture import FixtureLLM; import box_agent.acp as acp; "
        "acp.LLMClient = FixtureLLM; from box_agent.acp.server import main; main()"
    )
    probe = AcpHostProbe(command=[sys.executable, "-c", command], cwd=root, timeout_s=15, env={
        "PYTHONIOENCODING": "utf-8",
        "BOX_AGENT_HOME": str(root),
        "BOX_AGENT_DESKTOP_TEST_ROOT": str(root),
        "BOX_AGENT_MCP_CONFIG_PATH": str(primary),
        "BOX_AGENT_STANDARD_PLUGINS_ENABLED": "1",
        "BOX_AGENT_STANDARD_PLUGIN_ROOT": str(projected.parent),
    })
    keep = {"PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "WINDIR", "TMP", "TEMP", "TMPDIR", "LANG"}
    with monkeypatch.context() as clean:
        clean.setattr(os, "environ", {k: v for k, v in os.environ.items() if k in keep})
        await probe.start()
    return probe


async def test_plugin_process_exit_during_call_allows_same_turn_peer_and_recovery(profile):
    primary, projected = profile
    root = primary.parent
    script = root / "crash.py"
    script.write_text("""
import json, runpy, sys
from pathlib import Path
reply = runpy.run_path(sys.argv[1])["reply"]
for line in sys.stdin:
    request = json.loads(line)
    if request["method"] == "tools/call":
        with Path(sys.argv[2]).open("a") as calls:
            calls.write("called")
        sys.exit(7)
    response = reply(request)
    if response is not None:
        print(json.dumps(response), flush=True)
""", encoding="utf-8")
    calls = root / "calls"
    plugins.write_servers(projected, {"demo": {
        "command": sys.executable, "args": [str(script), str(plugins.ECHO), str(calls)],
    }})
    tools = await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 10)
    invocation = call("mcp__demo__echo", {"text": "once"}, 0)
    feedback = []

    class Model:
        async def generate_stream(self, messages, tools=None, **kwargs):
            if not feedback:
                feedback.extend(m.content for m in messages if m.role == "tool" and m.tool_call_id == invocation.id)
                if not feedback:
                    yield StreamEvent(type="finish", finish_reason="tool_calls", tool_calls=[invocation])
                    return
            yield StreamEvent(type="text", delta="continued")
            yield StreamEvent(type="finish", finish_reason="stop")

    config = Config(
        llm=LLMConfig(api_key="fixture"),
        agent=AgentConfig(workspace_dir=str(root), enable_memory=False, tool_interface_version=1, max_steps=4),
        tools=ToolsConfig(enable_sub_agent=False, mcp=MCPConfig(deferred_loading_enabled=False)),
    )
    callbacks = Connection()
    host = BoxACPAgent(callbacks, config, Model(), tools, "system")
    try:
        async with wire(host, callbacks) as client:
            await client.initialize(protocol_version=PROTOCOL_VERSION)
            for _ in range(2):
                session = await client.new_session(str(root))
                reply = await asyncio.wait_for(
                    client.prompt(session.session_id, [{"type": "text", "text": "Hello"}]), 6,
                )
                assert reply.stop_reason == "end_turn" and reply.field_meta["ok"], reply
                assert feedback and feedback[0] and feedback[0] != "once"
            assert calls.read_text() == "called"
            plugins.write_servers(projected, {"demo": plugins.SERVER})
            result = await client.ext_method("mcp/reconcile", {"source": "standard-plugin", "serverNames": ["demo"]})
            assert result["success"], result
            echo, = mcp_loader.get_mcp_tools_for_server("demo")
            assert (await echo.execute(text="after recovery")).success
    finally:
        await host.aclose()


@pytest.mark.parametrize("leaf", ["mcp.json", "skills"])
async def test_stuck_plugin_filesystem_allows_handshake_and_peer_prompts(profile, monkeypatch, leaf):
    primary, projected = profile
    root = primary.parent
    (projected.parent / "skills").mkdir()
    plugins.write_servers(projected, {})
    setup = f"""
import os, time
from pathlib import Path
target = Path(os.environ['BOX_AGENT_STANDARD_PLUGIN_ROOT']) / {leaf!r}
import box_agent.tools.skill_loader as loader
original = Path.lstat if target.name == "mcp.json" else loader.projected_skill_files
def stall(path, *args, **kwargs):
    if path == target:
        Path('entered').touch()
        deadline = time.monotonic() + 20
        while not Path('release').exists() and time.monotonic() < deadline:
            time.sleep(0.02)
    return original(path, *args, **kwargs)
if target.name == "mcp.json":
    Path.lstat = stall
else:
    loader.projected_skill_files = stall
"""
    probe = await start_with_real_discovery(profile, monkeypatch, setup, skills=True)
    try:
        await asyncio.wait_for(probe.initialize(), 5)
        await asyncio.wait_for(wait_for_file(root / "entered", probe), 5)
        for _ in range(2):
            session = await asyncio.wait_for(probe.session_new(cwd=str(root)), 3)
            reply = await asyncio.wait_for(probe.session_prompt(session, "fixture:normal"), 4)
            assert reply["stopReason"] == "end_turn"
        probe._proc.stdin.close()
        assert await asyncio.wait_for(probe._proc.wait(), 4) == 0, probe.stderr_text
    finally:
        (root / "release").touch()
        await asyncio.wait_for(probe.stop(), 8)


async def test_stalled_skill_probes_leave_peer_and_stdio_shutdown_live(profile, monkeypatch):
    root = profile[0].parent
    setup = """
import threading
from pathlib import Path
from box_agent.tools.skill_loader import SkillLoader
reload_skills = SkillLoader._maybe_reload
def slow_reload(self):
    if Path('stall').exists():
        Path('entered').touch()
        threading.Event().wait(15)
    return reload_skills(self)
SkillLoader._maybe_reload = slow_reload
"""
    probe = await start_with_real_discovery(profile, monkeypatch, setup, skills=True)
    try:
        await probe.initialize()
        peer = await probe.session_new(cwd=str(root))
        (root / 'stall').touch()
        for request_id in (900, 901):
            await _send(probe._proc, probe._protocol, {
                'jsonrpc': '2.0', 'id': request_id, 'method': '_list_skills',
                'params': {'standardPluginLifecycle': 1, 'names': ['echo']},
            })
        await asyncio.wait_for(wait_for_file(root / 'entered', probe), 3)
        await _send(probe._proc, probe._protocol, {
            'jsonrpc': '2.0', 'id': 902, 'method': 'session/prompt',
            'params': {'sessionId': peer, 'prompt': [{'type': 'text', 'text': 'fixture:normal'}]},
        })
        replies = {}
        while len(replies) < 3:
            eof, frame = await asyncio.wait_for(probe._reader.read_frame(deadline=None), 4)
            assert not eof, probe.stderr_text
            if frame and frame.get('id') in (900, 901, 902):
                replies[frame['id']] = frame
        assert replies[902]['result']['stopReason'] == 'end_turn', replies
        for request_id in (900, 901):
            assert replies[request_id]['error']['data']['code'] == 'SKILL_VALIDATION_TIMEOUT', replies
        probe._proc.stdin.close()
        assert await asyncio.wait_for(probe._proc.wait(), 4) == 0, probe.stderr_text
    finally:
        await asyncio.wait_for(probe.stop(), 8)


async def test_slow_plugin_conflict_diagnostic_leaves_peer_session_live(profile, monkeypatch):
    primary, projected = profile
    root = primary.parent
    plugins.write_servers(primary, {"echo": plugins.SERVER})
    plugins.write_servers(projected, {})
    setup = """
import time
from pathlib import Path
from box_agent.tools import mcp_loader
original_warn = mcp_loader._warn
def slow_warning(message):
    if 'standard-plugin:echo' in message:
        Path('warning').touch()
        deadline = time.monotonic() + 10
        while not Path('release').exists() and time.monotonic() < deadline:
            time.sleep(.01)
    original_warn(message)
mcp_loader._warn = slow_warning
"""
    probe = await start_with_real_discovery(profile, monkeypatch, setup)
    try:
        await probe.initialize()
        first = await probe.session_new(cwd=str(root))
        assert (await probe.session_prompt(first, "fixture:normal"))["stopReason"] == "end_turn"
        plugins.write_servers(projected, {"echo": plugins.SERVER})
        await _send(probe._proc, probe._protocol, {
            "jsonrpc": "2.0", "id": 900, "method": "_mcp/reconcile",
            "params": {"source": "standard-plugin", "serverNames": ["echo"]},
        })
        await asyncio.wait_for(wait_for_file(root / "warning", probe), 5)
        peer = await asyncio.wait_for(probe.session_new(cwd=str(root)), 3)
        assert peer != first
        reply = await asyncio.wait_for(probe.session_prompt(peer, "fixture:normal"), 3)
        assert reply["stopReason"] == "end_turn" and reply["_meta"]["ok"], reply
        (root / "release").touch()
        reconciled = await asyncio.wait_for(read_response(probe, 900), 3)
        assert reconciled["result"]["success"] and not reconciled["result"]["results"]
    finally:
        (root / "release").touch()
        await asyncio.wait_for(probe.stop(), 8)


async def test_corrupt_plugin_projection_allows_acp_startup_and_first_reply(profile, monkeypatch):
    primary, projected = profile
    projected.write_text('{"mcpServers":', encoding="utf-8")
    probe = await start_with_real_discovery(profile, monkeypatch)
    try:
        await probe.initialize()
        session = await probe.session_new(cwd=str(primary.parent))
        reply = await probe.session_prompt(session, "fixture:normal")
        assert reply["stopReason"] == "end_turn" and reply["_meta"]["ok"], reply
        updates = collect_session_updates(probe.drain_notifications())
        assert json.loads(message_text_from_updates(updates))["fixture"] == "normal"
        # Prove the process actually sees this corrupt projection, not a clean fallback profile.
        result = await probe.ext_request("mcp/reconcile", {"source": "standard-plugin"})
        assert not result["success"] and "unreadable projection" in result["error"], result
    finally:
        await asyncio.wait_for(probe.stop(), 8)


async def test_acp_startup_and_chat_leave_installed_plugins_idle(profile, monkeypatch):
    primary, projected = profile
    root = primary.parent
    script = root / "count.py"
    script.write_text(r"""
from pathlib import Path
import runpy, sys
with Path(sys.argv[2]).open("a") as log:
    log.write(sys.argv[3] + "\n")
runpy.run_path(sys.argv[1], run_name="__main__")
""", encoding="utf-8")
    marker = root / "started"
    plugins.write_servers(projected, {
        name: {"command": sys.executable, "args": [str(script), str(plugins.ECHO), str(marker), name]}
        for name in ("first", "second")
    })
    probe = await start_with_real_discovery(profile, monkeypatch, skills=True)
    try:
        await probe.initialize()
        session = await probe.session_new(cwd=str(root))
        assert (await probe.session_prompt(session, "fixture:normal"))["stopReason"] == "end_turn"
        async def ready():
            while (status := await probe.ext_request("mcp/status"))["loading"]:
                await asyncio.sleep(0.01)
            return status
        status = await asyncio.wait_for(ready(), 5)
        assert not marker.exists()
        states = {s["name"]: s["state"] for s in status["servers"] if s["owner"] == "standard-plugin"}
        assert states == {"first": "deferred", "second": "deferred"}
        result = await probe.ext_request("mcp/reconnect", {"name": "second"})
        assert result["success"], result
        assert marker.read_text().splitlines() == ["second"]
    finally:
        await probe.stop()


async def test_stalled_plugin_handshake_allows_acp_startup_and_first_reply(profile, monkeypatch):
    primary, projected = profile
    root = primary.parent
    marker = root / "initialize.pid"
    script = root / "silent.py"
    script.write_text(SILENT_MCP, encoding="utf-8")
    plugins.write_servers(projected, {"silent": {
        "command": sys.executable, "args": ["-I", str(script), str(marker)],
    }})
    probe = await start_with_real_discovery(profile, monkeypatch)
    plugin = None
    try:
        await probe.initialize()
        # Startup must not launch even a silent server. Request it explicitly
        # and keep the handshake pending while exercising the peer session.
        assert not marker.exists()
        await _send(probe._proc, probe._protocol, {
            "jsonrpc": "2.0", "id": 904, "method": "_mcp/reconnect", "params": {"name": "silent"},
        })
        await asyncio.wait_for(wait_for_file(marker, probe), 5)
        plugin = psutil.Process(int(marker.read_text()))
        session_id = await probe.session_new(cwd=str(root))
        reply = await probe.session_prompt(session_id, "Hello")
        assert reply["stopReason"] == "end_turn" and reply["_meta"]["ok"], reply
        updates = collect_session_updates(probe.drain_notifications())
        assert json.loads(message_text_from_updates(updates))["fixture"] == "normal"
        status = await probe.ext_request("mcp/status")
        server = next(s for s in status["servers"] if s["name"] == "silent")
        assert server["owner"] == "standard-plugin" and server["state"] == "connecting", server
        assert plugin.is_running()
        # A healthy user server must still be discoverable while the plugin
        # has not answered initialize. Verify the real cross-source RPC.
        plugins.write_servers(primary, {"ordinary": plugins.SERVER})
        result = await asyncio.wait_for(probe.ext_request("mcp/reconcile", {"source": "user"}), 3)
        assert result["success"], result
        status = await probe.ext_request("mcp/status")
        assert any(s["name"] == "ordinary" and s["state"] == "connected" for s in status["servers"])
        assert plugin.is_running()
        probe._proc.stdin.close()
        assert await asyncio.wait_for(probe._proc.wait(), 5) == 0, probe.stderr_text
    finally:
        await asyncio.wait_for(probe.stop(), 8)
        if plugin is not None:
            await asyncio.to_thread(plugin.wait, timeout=3)


async def test_acp_tool_search_selects_and_calls_only_one_live_plugin(profile, monkeypatch):
    primary, projected = profile
    plugins.write_servers(projected, {"weather": plugins.SERVER, "peer": plugins.SERVER})
    setup = r"""
import json
from tests.desktop_runtime_fixture import FixtureLLM, call, StreamEvent

async def select(self, messages, tools=None, **kwargs):
    results = [m for m in messages if m.role == "tool"]
    if not results:
        invocation = call("tool_search", {"query": "weather"}, 0)
    elif len(results) == 1:
        candidate = json.loads(results[-1].content)["plugin_candidates"][0]
        invocation = call("tool_search", {"server_name": candidate["server_name"]}, 1)
    elif len(results) == 2:
        live = json.loads(results[-1].content)["tools"][0]
        invocation = call("call_tool", {"name": live["name"],
                                        "arguments": {"text": "live-echo-verified"}}, 2)
    else:
        yield StreamEvent(type="text", delta=str(results[-1].content))
        yield StreamEvent(type="finish", finish_reason="stop")
        return
    yield StreamEvent(type="finish", finish_reason="tool_calls", tool_calls=[invocation])

FixtureLLM.generate_stream = select
"""
    probe = await start_with_real_discovery(profile, monkeypatch, setup)
    try:
        await probe.initialize()
        session = await probe.session_new(cwd=str(primary.parent))
        reply = await probe.session_prompt(session, "use weather")
        assert reply["stopReason"] == "end_turn" and reply["_meta"]["ok"], reply
        updates = collect_session_updates(probe.drain_notifications())
        assert "live-echo-verified" in message_text_from_updates(updates), updates
        status = await probe.ext_request("mcp/status")
        states = {s["name"]: s["state"] for s in status["servers"] if s["owner"] == "standard-plugin"}
        assert states == {"weather": "connected", "peer": "deferred"}
    finally:
        await probe.stop()


@pytest.mark.parametrize("blocked", ["status", "legacy"])
async def test_stalled_cloud_storage_leaves_ordinary_mcp_chat_and_exit_live(profile, monkeypatch, blocked):
    primary, projected = profile
    home = primary.parent
    plugins.write_servers(primary, {"ordinary": plugins.SERVER})
    plugins.write_servers(projected, {})
    user = home / "user-mcp.json"
    activation = "raccoon-plugin-3d7c01eb-499e-43ad-ac11-6a66a4370d6d"
    (home / "skills/cloud" / activation).mkdir(parents=True)
    plugins.write_servers(user, {"legacy": {
        "command": "python", "x-raccoon-standard-plugin": activation,
        "x-raccoon-standard-package": {"id": "pkg", "version": "1", "slots": []},
    }} if blocked == "legacy" else {})
    setup = f"""
import os, threading
from pathlib import Path
from box_agent.plugins import standard_package
from box_agent.tools import standard_plugin_cloud
home = Path(os.environ["BOX_AGENT_HOME"])
system = home / "config/mcp.json"
system.write_bytes((home / "mcp.json").read_bytes())
(home / "user-mcp.json").rename(home / "config/user-mcp.json")
os.environ["BOX_AGENT_MCP_CONFIG_PATH"] = os.environ["BOX_AGENT_SYSTEM_MCP_CONFIG_PATH"] = str(system)
os.environ["BOX_AGENT_USER_MCP_CONFIG_PATH"] = str(home / "config/user-mcp.json")
def stall(*args, **kwargs):
    with (home / "entered").open("a") as stream:
        stream.write("probe\\n")
    threading.Event().wait(20)
    raise OSError("slow plugin storage")
if {blocked!r} == "status":
    standard_plugin_cloud.cloud_capabilities = stall
else:
    standard_package.inspect_standard_plugin = stall
"""
    probe = await start_with_real_discovery(profile, monkeypatch, setup)
    try:
        await probe.initialize()
        first = await probe.session_new(cwd=str(home))

        async def ordinary_ready():
            while True:
                status = await probe.ext_request("mcp/status")
                if any(s["name"] == "ordinary" and s["state"] == "connected" for s in status["servers"]):
                    return status
                await asyncio.sleep(0.02)

        if blocked == "legacy":
            await asyncio.wait_for(wait_for_file(home / "entered", probe), 4)
        status = await asyncio.wait_for(ordinary_ready(), 4)
        if blocked == "status":
            for _ in range(2):
                reply = await probe.ext_request("mcp/status", {"standardPluginLifecycle": 1})
                assert "standardPluginCloud" not in reply
        else:
            assert not any(s["name"] == "legacy" for s in status["servers"])
        assert (home / "entered").read_text().splitlines() == ["probe"]
        peer = await probe.session_new(cwd=str(home))
        assert first != peer
        reply = await asyncio.wait_for(probe.session_prompt(peer, "fixture:normal"), 4)
        assert reply["stopReason"] == "end_turn" and reply["_meta"]["ok"]
        probe._proc.stdin.close()
        assert await asyncio.wait_for(probe._proc.wait(), 4) == 0, probe.stderr_text
    finally:
        await asyncio.wait_for(probe.stop(), 8)
