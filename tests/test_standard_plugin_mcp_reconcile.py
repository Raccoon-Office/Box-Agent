"""Runtime projection failures and in-flight operations against real stdio servers."""
import asyncio
import json
import sys
import threading
from pathlib import Path

import pytest

from box_agent.tools import mcp_apps, mcp_loader, mcp_tool_catalog


ECHO = Path(__file__).resolve().parents[1] / "examples/standard-plugins/standard-echo/echo_server.py"
SERVER = {"command": sys.executable, "args": [str(ECHO)]}


def write_servers(path: Path, servers: dict) -> None:
    path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")


@pytest.fixture
async def profile(tmp_path, monkeypatch):
    root = tmp_path / "standard-plugins" / ("a" * 64)
    root.mkdir(parents=True)
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    monkeypatch.setenv("BOX_AGENT_STANDARD_PLUGIN_ROOT", str(root))
    for owner in ("SYSTEM", "CONNECTOR", "USER"):
        monkeypatch.delenv(f"BOX_AGENT_{owner}_MCP_CONFIG_PATH", raising=False)
    monkeypatch.setattr(mcp_tool_catalog, "_CATALOG", mcp_tool_catalog.MCPToolCatalog())
    monkeypatch.setattr(mcp_loader, "_cua_service", None)
    monkeypatch.setattr(mcp_loader, "_mcp_config_path", None)
    monkeypatch.setattr(mcp_apps, "_host_enabled", True)
    primary = tmp_path / "mcp.json"
    write_servers(primary, {})
    try:
        yield primary, root / "mcp.json"
    finally:
        await mcp_loader.cleanup_mcp_connections()


@pytest.mark.parametrize("failure", ["truncated", "empty", "invalid-stdio", "wrong-key", "denied", "stat-denied"])
async def test_unreadable_projection_is_not_a_withdrawal(profile, monkeypatch, failure):
    primary, projected = profile
    write_servers(projected, {"echo": SERVER})
    await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 10)
    tool, = mcp_loader.get_mcp_tools_for_server("echo")
    if failure.endswith("denied"):
        method = "lstat" if failure == "stat-denied" else "open"
        original = getattr(Path, method)

        def deny_access(path, *args, **kwargs):
            if path == projected:
                raise PermissionError("access denied")
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, method, deny_access)
    elif failure == "invalid-stdio":
        write_servers(projected, {"echo": {"command": []}})
    elif failure == "wrong-key":
        projected.write_text('{"mcpServer": {}}', encoding="utf-8")
    else:
        projected.write_text('{"mcpServers":' if failure == "truncated" else "", encoding="utf-8")

    for source in ("standard-plugin", None):
        result = await mcp_loader.reconcile_mcp_sources(source)
        assert not result["success"] and result["error"], result
        assert mcp_loader.get_mcp_tools_for_server("echo") == [tool]
        assert (await tool.execute(text="still live")).success
    for retry_if in (None, lambda _: True):
        result = await mcp_loader.reconnect_mcp_server("echo", retry_if=retry_if)
        assert not result["success"] and result["error"], result
        assert mcp_loader.get_mcp_tools_for_server("echo") == [tool]


async def test_bad_projection_does_not_block_startup_or_other_sources(profile):
    primary, projected = profile
    projected.write_text("{", encoding="utf-8")
    write_servers(primary, {"first": SERVER})
    await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 10)
    first, = mcp_loader.get_mcp_tools_for_server("first")
    write_servers(primary, {"first": SERVER, "second": SERVER})
    result = await mcp_loader.reconcile_mcp_sources("user")
    assert result["success"], result
    assert mcp_loader.get_mcp_tools_for_server("first") == [first]
    second, = mcp_loader.get_mcp_tools_for_server("second")
    assert (await second.execute(text="hello")).success


async def test_live_projection_warns_about_conflicts_off_loop(profile, monkeypatch):
    primary, projected = profile
    write_servers(primary, {"echo": SERVER})
    await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 10)
    write_servers(projected, {"echo": SERVER})
    loop_thread = threading.get_ident()
    warnings = []

    def record_warning(message):
        if "standard-plugin:echo" in message:
            warnings.append(threading.get_ident())

    monkeypatch.setattr(mcp_loader, "_warn", record_warning)
    result = await asyncio.wait_for(mcp_loader.reconcile_mcp_sources("standard-plugin"), 2)
    assert result["success"] and not result["results"]
    assert warnings and loop_thread not in warnings


@pytest.mark.parametrize("missing", [True, False])
async def test_absent_or_valid_empty_projection_withdraws_service(profile, missing):
    primary, projected = profile
    write_servers(projected, {"echo": SERVER})
    await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 10)
    if missing:
        projected.unlink()
    else:
        write_servers(projected, {})
    result = await mcp_loader.reconcile_mcp_sources("standard-plugin")
    assert result["success"] and result["results"][0]["action"] == "removed"
    assert not mcp_loader.get_mcp_tools_for_server("echo")


def pause_first_projection_read(projected, monkeypatch):
    dispatched = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    original = Path.read_text

    def slow_read(path, *args, **kwargs):
        data = original(path, *args, **kwargs)
        if path == projected and not dispatched.is_set():
            loop.call_soon_threadsafe(dispatched.set)
            if not release.wait(8):
                raise TimeoutError("Projection read blocked the event loop")
        return data

    monkeypatch.setattr(Path, "read_text", slow_read)
    return dispatched, release


@pytest.mark.parametrize(("enable", "withdraw"), [
    ("targeted", "targeted"), ("targeted", "standard-plugin"), ("targeted", None), (None, "targeted"),
])
async def test_empty_withdrawal_supersedes_first_enable(profile, monkeypatch, enable, withdraw):
    primary, projected = profile
    write_servers(projected, {})
    await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 10)
    started = primary.parent / "started"
    launch = ("import pathlib, runpy, sys; pathlib.Path(sys.argv[1]).touch(); "
              "runpy.run_path(sys.argv[2], run_name='__main__')")
    write_servers(projected, {"echo": {**SERVER, "args": ["-c", launch, str(started), str(ECHO)]}})
    dispatched, release = pause_first_projection_read(projected, monkeypatch)

    def reconcile(scope):
        if scope == "targeted":
            return mcp_loader.reconcile_mcp_sources("standard-plugin", server_names=frozenset({"echo"}))
        return mcp_loader.reconcile_mcp_sources(scope)

    pending = asyncio.create_task(reconcile(enable))
    try:
        await asyncio.wait_for(dispatched.wait(), 2)
        write_servers(projected, {})
        result = await asyncio.wait_for(reconcile(withdraw), 2)
        assert result["success"] and not pending.done(), result
    finally:
        release.set()
        stale = await asyncio.wait_for(pending, 3)
    assert not started.exists(), stale
    assert not mcp_loader.get_mcp_tools_for_server("echo")
    assert not stale["success"] and stale["busy"]


async def test_failed_read_and_peer_update_do_not_supersede_first_enable(profile, monkeypatch):
    primary, projected = profile
    write_servers(projected, {})
    await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 10)
    write_servers(projected, {"echo": SERVER})
    dispatched, release = pause_first_projection_read(projected, monkeypatch)
    pending = asyncio.create_task(mcp_loader.reconcile_mcp_sources("standard-plugin"))
    try:
        await asyncio.wait_for(dispatched.wait(), 2)
        projected.write_text("{", encoding="utf-8")
        failed = await asyncio.wait_for(mcp_loader.reconcile_mcp_sources("standard-plugin"), 2)
        assert not failed["success"] and failed["error"]
        write_servers(projected, {"echo": SERVER, "peer": SERVER})
        peer = await asyncio.wait_for(mcp_loader.reconcile_mcp_sources(
            "standard-plugin", server_names=frozenset({"peer"}),
        ), 2)
        assert peer["success"] and mcp_loader.get_mcp_tools_for_server("peer")
    finally:
        release.set()
        result = await asyncio.wait_for(pending, 3)
    assert result["success"] and mcp_loader.get_mcp_tools_for_server("echo")


async def test_recovery_cannot_adopt_a_plugin_after_its_withdrawal(profile, monkeypatch):
    primary, projected = profile
    write_servers(projected, {})
    await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 10)
    write_servers(projected, {"echo": SERVER})
    dispatched, release = pause_first_projection_read(projected, monkeypatch)
    pending = asyncio.create_task(mcp_loader.reconnect_mcp_server("echo", retry_if=lambda _: True))
    try:
        await asyncio.wait_for(dispatched.wait(), 2)
        write_servers(projected, {})
        result = await asyncio.wait_for(mcp_loader.reconcile_mcp_sources(
            "standard-plugin", server_names=frozenset({"echo"}),
        ), 2)
        assert result["success"], result
    finally:
        release.set()
        stale = await asyncio.wait_for(pending, 3)
    assert not stale["success"] and not mcp_loader.get_mcp_tools_for_server("echo")


async def test_stale_full_refresh_cannot_remove_new_owner(profile, monkeypatch):
    primary, projected = profile
    write_servers(primary, {"echo": SERVER})
    write_servers(projected, {})
    await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 10)
    write_servers(primary, {})
    dispatched, release = pause_first_projection_read(projected, monkeypatch)
    pending = asyncio.create_task(mcp_loader.reconcile_mcp_sources())
    try:
        await asyncio.wait_for(dispatched.wait(), 2)
        write_servers(projected, {"echo": SERVER})
        result = await asyncio.wait_for(mcp_loader.reconcile_mcp_sources(
            "standard-plugin", server_names=frozenset({"echo"}),
        ), 3)
        assert result["success"], result
        replacement, = mcp_loader.get_mcp_tools_for_server("echo")
    finally:
        release.set()
        stale = await asyncio.wait_for(pending, 3)
    assert mcp_loader.get_mcp_tools_for_server("echo") == [replacement], stale
    assert stale.get("busy")


@pytest.mark.parametrize("scenario", ["empty", "direct", "peer-error"])
async def test_empty_withdrawal_supersedes_queued_enable(profile, monkeypatch, scenario):
    primary, projected = profile
    write_servers(projected, {})
    await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 10)
    queued = asyncio.Event()

    class Gate(asyncio.Lock):
        async def acquire(self):
            if self.locked():
                queued.set()
            return await super().acquire()

    failed = asyncio.Event()

    class BrokenPeer(asyncio.Lock):
        async def acquire(self):
            await queued.wait()
            failed.set()
            raise RuntimeError("peer failure")

    lock = Gate()
    monkeypatch.setitem(mcp_loader._mcp_reconnect_locks, "echo", lock)
    if scenario == "peer-error":
        monkeypatch.setitem(mcp_loader._mcp_reconnect_locks, "peer", BrokenPeer())
    async with lock:
        write_servers(projected, {"echo": SERVER, **({"peer": SERVER} if scenario == "peer-error" else {})})
        pending = asyncio.create_task(mcp_loader.reconcile_mcp_sources("standard-plugin"))
        await asyncio.wait_for(queued.wait(), 2)
        if scenario == "peer-error":
            await asyncio.wait_for(failed.wait(), 2)
        write_servers(projected, {})
        if scenario == "direct":
            result = await mcp_loader.disconnect_mcp_server("echo")
        else:
            result = await asyncio.wait_for(mcp_loader.reconcile_mcp_sources(
                "standard-plugin", server_names=frozenset({"echo"}),
            ), 2)
        assert result["success"], result
    if scenario == "peer-error":
        with pytest.raises(RuntimeError, match="peer failure"):
            await asyncio.wait_for(pending, 3)
        # Drain any earlier waiter before checking the registry.
        async with lock:
            pass
    else:
        stale = await asyncio.wait_for(pending, 3)
        assert not stale["success"] and stale["busy"] and not stale["results"]
    assert not mcp_loader.get_mcp_tools_for_server("echo")


async def test_slow_projection_read_does_not_block_peer_or_revert_a_newer_switch(profile, monkeypatch):
    primary, projected = profile
    write_servers(primary, {"peer": SERVER})
    write_servers(projected, {"echo": SERVER})
    await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 10)
    peer, = mcp_loader.get_mcp_tools_for_server("peer")
    dispatched, release = pause_first_projection_read(projected, monkeypatch)
    write_servers(projected, {})
    pending = asyncio.create_task(mcp_loader.reconcile_mcp_sources("standard-plugin"))
    try:
        await asyncio.wait_for(dispatched.wait(), 2)
        assert not pending.done()
        assert (await asyncio.wait_for(peer.execute(text="independent"), 2)).success
        write_servers(projected, {"echo": {**SERVER, "env": {"VERSION": "2"}}})
        result = await asyncio.wait_for(mcp_loader.reconcile_mcp_sources("standard-plugin"), 2)
        assert result["success"], result
        replacement, = mcp_loader.get_mcp_tools_for_server("echo")
    finally:
        release.set()
        stale = await asyncio.wait_for(pending, 3)
    assert not stale["success"] and stale["busy"]
    assert mcp_loader.get_mcp_tools_for_server("echo") == [replacement]


async def test_targeted_switch_does_not_wait_on_global_source_lock(profile, monkeypatch):
    primary, projected = profile
    write_servers(projected, {"echo": SERVER})
    await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 10)
    write_servers(projected, {})
    lock = asyncio.Lock()
    monkeypatch.setattr(mcp_loader, "_mcp_source_reconcile_lock", lock)
    async with lock:
        result = await asyncio.wait_for(mcp_loader.reconcile_mcp_sources(
            "standard-plugin", server_names=frozenset({"echo"}),
        ), 2)
    assert result["success"] and not mcp_loader.get_mcp_tools_for_server("echo")


# Extend the trusted echo fixture with a UI resource and a gate after dispatch.
SLOW_SERVER = """
import json, runpy, sys, time
from pathlib import Path

echo = runpy.run_path(sys.argv[1])
root = Path(sys.argv[2])
echo['TOOL']['_meta'] = {'ui': {'resourceUri': 'ui://echo/index.html'}}
for line in sys.stdin:
    request = json.loads(line)
    method = request['method']
    if method in ('tools/call', 'resources/read'):
        (root / 'started').touch()
        while not (root / 'release').exists():
            time.sleep(.01)
    response = echo['reply'](request)
    if response is None:
        continue
    if method == 'initialize':
        response['result']['capabilities']['resources'] = {}
    elif method == 'tools/call' and request['params']['arguments']['text'] == 'fail':
        response = {'jsonrpc': '2.0', 'id': request['id'], 'error': {'code': -32603, 'message': 'failed'}}
    elif method == 'resources/read':
        response = {'jsonrpc': '2.0', 'id': request['id'], 'result': {'contents': [{
            'uri': request['params']['uri'], 'mimeType': 'text/html;profile=mcp-app',
            'text': 'completed', '_meta': {'ui': {}}}]}}
    print(json.dumps(response), flush=True)
"""


async def wait_for_dispatch(root, call):
    while not (root / "started").exists():
        if call.done():
            pytest.fail(f"Call returned before stdio dispatch: {call.result()}")
        await asyncio.sleep(.01)


@pytest.mark.parametrize("operation", ["tool", "app", "resource", "failure"])
@pytest.mark.parametrize("change", ["remove", "modify"])
async def test_plugin_switch_leaves_accepted_request_and_peer_live(profile, operation, change):
    primary, projected = profile
    root = primary.parent
    script = root / "slow.py"
    script.write_text(SLOW_SERVER, encoding="utf-8")
    slow = {"command": sys.executable, "args": [str(script), str(ECHO), str(root)]}
    write_servers(projected, {"slow": slow, "peer": SERVER})
    await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 10)
    tool, = mcp_loader.get_mcp_tools_for_server("slow")
    bound = {"server_identity": tool.mcp_server_identity, "generation": tool.mcp_generation,
             "allowed_connector_ids": frozenset()}
    if operation in {"tool", "failure"}:
        request = tool.execute(text="fail" if operation == "failure" else "completed")
    elif operation == "app":
        request = mcp_loader.call_mcp_app_tool("slow", "echo", {"text": "completed"}, **bound)
    else:
        request = mcp_loader.read_mcp_app_resource("slow", tool.mcp_ui_resource_uri, **bound)

    async def switch(name):
        return await asyncio.wait_for(mcp_loader.reconcile_mcp_sources(
            "standard-plugin", server_names=frozenset({name}),
        ), 3)

    call = asyncio.create_task(request)
    try:
        await asyncio.wait_for(wait_for_dispatch(root, call), 5)
        write_servers(projected, {"slow": SERVER} if change == "modify" else {})
        busy = await switch("slow")
        direct = mcp_loader.disconnect_mcp_server if change == "remove" else mcp_loader.reconnect_mcp_server
        assert (await asyncio.wait_for(direct("slow"), 2)).get("busy")
        peer, = mcp_loader.get_mcp_tools_for_server("peer")
        assert (await asyncio.wait_for(peer.execute(text="independent"), 2)).success
        assert (await switch("peer"))["success"]
        assert not mcp_loader.get_mcp_tools_for_server("peer")
    finally:
        (root / "release").touch()
        reply = await asyncio.wait_for(call, 5)
    if operation == "failure":
        assert not reply.success and "failed" in reply.error, reply
    elif operation == "tool":
        assert reply.success and "completed" in reply.content, reply
    else:
        assert reply["contents" if operation == "resource" else "content"][0]["text"] == "completed"
    assert not busy["success"] and busy["busy"] and busy["results"] == [], busy
    assert mcp_loader.get_mcp_tools_for_server("slow") == [tool]
    assert (await switch("slow"))["success"]
    tools = mcp_loader.get_mcp_tools_for_server("slow")
    assert tools != [tool] and bool(tools) == (change == "modify")
