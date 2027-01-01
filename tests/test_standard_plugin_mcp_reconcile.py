"""Runtime projection failures and in-flight operations against real stdio servers."""
import asyncio
from collections import OrderedDict
import json
import os
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from acp import RequestError

from box_agent.acp.mcp_apps import McpAppsACP, SNAPSHOT_EVENT
from box_agent.plugins import installed
from box_agent.tools import mcp_apps, mcp_loader, mcp_tool_catalog
from box_agent.tools.mcp_tool_search import ToolSearchTool


ECHO = Path(__file__).resolve().parents[1] / "examples/standard-plugins/standard-echo/echo_server.py"
SERVER = {"command": sys.executable, "args": [str(ECHO)]}


def write_servers(path: Path, servers: dict) -> None:
    path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")


@pytest.fixture
async def profile(tmp_path, monkeypatch):
    root = tmp_path / "standard-plugins" / ("a" * 64)
    root.mkdir(parents=True)
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    monkeypatch.setenv("BOX_AGENT_STANDARD_PLUGINS_ENABLED", "1")
    monkeypatch.setenv("BOX_AGENT_STANDARD_PLUGIN_ROOT", str(root))
    # Cloud activations must name a bare command (``Path(sys.executable).name``),
    # which resolves through PATH. Do not depend on how pytest was launched:
    # ``.venv/bin/python -m pytest`` leaves the venv off PATH, and macOS has no
    # system ``python``.
    monkeypatch.setenv("PATH", os.path.dirname(sys.executable) + os.pathsep + os.environ.get("PATH", ""))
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


@pytest.mark.parametrize("failure", [
    "truncated", "empty", "invalid-stdio", "wrong-key", "denied", "stat-denied", "cloud-marker",
])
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
    elif failure == "cloud-marker":
        write_servers(projected, {"echo": {**SERVER, "x-raccoon-standard-cloud": None}, "peer": SERVER})
    elif failure == "wrong-key":
        projected.write_text('{"mcpServer": {}}', encoding="utf-8")
    else:
        projected.write_text('{"mcpServers":' if failure == "truncated" else "", encoding="utf-8")

    for source in ("standard-plugin", None):
        result = await mcp_loader.reconcile_mcp_sources(source)
        assert not result["success"] and result["error"], result
        assert mcp_loader.get_mcp_tools_for_server("echo") == [tool]
        assert not mcp_loader.get_mcp_tools_for_server("peer")
        assert (await tool.execute(text="still live")).success
    for retry_if in (None, lambda _: True):
        result = await mcp_loader.reconnect_mcp_server("echo", retry_if=retry_if)
        assert not result["success"] and result["error"], result
        assert mcp_loader.get_mcp_tools_for_server("echo") == [tool]


@pytest.mark.parametrize("bad", [{"command": []}, None, {"x-raccoon-standard-cloud": None}])
async def test_scoped_withdrawal_ignores_broken_sibling_but_preserves_its_connection(profile, bad):
    primary, projected = profile
    write_servers(projected, {"echo": SERVER, "peer": SERVER})
    await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 10)
    peer, = mcp_loader.get_mcp_tools_for_server("peer")
    assert mcp_loader.get_mcp_tools_for_server("echo")
    write_servers(projected, {"peer": bad})

    async def reconcile(name):
        return await mcp_loader.reconcile_mcp_sources("standard-plugin", server_names=frozenset({name}))

    assert (await reconcile("echo"))["success"]
    assert not mcp_loader.get_mcp_tools_for_server("echo")
    assert not (await reconcile("peer"))["success"]
    assert not (await mcp_loader.reconcile_mcp_sources("standard-plugin"))["success"]
    assert mcp_loader.get_mcp_tools_for_server("peer") == [peer]
    assert (await peer.execute(text="still live")).success

    write_servers(projected, {"echo": SERVER, "peer": bad})
    assert (await reconcile("echo"))["success"]
    echo, = mcp_loader.get_mcp_tools_for_server("echo")
    assert (await echo.execute(text="restored")).success
    projected.write_text("{", encoding="utf-8")
    assert not (await reconcile("echo"))["success"]
    assert mcp_loader.get_mcp_tools_for_server("echo") == [echo]


async def test_slow_projection_does_not_hide_other_sources_or_publish_late(profile, monkeypatch):
    from box_agent.tools import mcp_sources

    primary, projected = profile
    write_servers(primary, {"ordinary": SERVER})
    write_servers(projected, {"echo": SERVER, "broken": None})
    monkeypatch.setattr(mcp_sources.plugin_mcp_io, "timeout", 0.2)
    read = Path.read_text
    release, finished = threading.Event(), threading.Event()

    def slow(path, *args, **kwargs):
        data = read(path, *args, **kwargs)
        if path == projected:
            release.wait(10)
            finished.set()
        return data

    monkeypatch.setattr(Path, "read_text", slow)
    try:
        await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 4)
        ordinary, = mcp_loader.get_mcp_tools_for_server("ordinary")
        assert (await ordinary.execute(text="hello")).success
        assert not mcp_loader.get_mcp_tools_for_server("echo")
    finally:
        release.set()
    assert await asyncio.to_thread(finished.wait, 2)
    assert not mcp_loader.get_mcp_tools_for_server("echo")
    result = await mcp_loader.reconcile_mcp_sources("standard-plugin", server_names=frozenset({"echo"}))
    assert result["success"], result
    echo, = mcp_loader.get_mcp_tools_for_server("echo")
    assert (await echo.execute(text="recovered")).success
    release.clear()
    finished.clear()
    write_servers(projected, {})
    try:
        result = await mcp_loader.reconcile_mcp_sources("standard-plugin", server_names=frozenset({"echo"}))
        assert not result["success"] and "unreadable projection" in result["error"]
        assert (await echo.execute(text="not withdrawn")).success
    finally:
        release.set()
    assert await asyncio.to_thread(finished.wait, 2)
    assert mcp_loader.get_mcp_tools_for_server("echo") == [echo]


async def test_invalid_sibling_does_not_hide_healthy_server_at_startup(profile):
    primary, projected = profile
    write_servers(projected, {"broken": None, "echo": SERVER})
    await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 5)
    echo, = mcp_loader.get_mcp_tools_for_server("echo")
    assert (await echo.execute(text="healthy")).success


@pytest.mark.parametrize("cold", [True, False])
async def test_stalled_plugin_does_not_hide_other_mcp_tools(profile, monkeypatch, cold):
    primary, projected = profile
    write_servers(primary, {"ordinary": SERVER})
    entered, release = asyncio.Event(), asyncio.Event()
    connect = mcp_loader.MCPServerConnection.connect

    async def slow_connect(self):
        if self.name == "optional":
            entered.set()
            await release.wait()
        return await connect(self)

    monkeypatch.setattr(mcp_loader.MCPServerConnection, "connect", slow_connect)
    if not cold:
        await mcp_loader.load_mcp_tools_async(str(primary))
    write_servers(projected, {"optional": SERVER})
    loading = asyncio.create_task(
        mcp_loader.load_mcp_tools_async(str(primary)) if cold else mcp_loader.reconcile_mcp_sources("standard-plugin")
    )
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await asyncio.wait_for(mcp_loader.wait_for_mcp_server("ordinary"), 3)
        assert await mcp_tool_catalog.get_mcp_tool_catalog().wait_until_ready(timeout=0.5)
        ordinary, = mcp_loader.get_mcp_tools_for_server("ordinary")
        assert (await ordinary.execute(text="available")).success
        assert not loading.done()
    finally:
        release.set()
        await asyncio.wait_for(loading, 5)
    optional, = mcp_loader.get_mcp_tools_for_server("optional")
    assert (await optional.execute(text="ready")).success


async def test_cancelled_plugin_startup_keeps_unfinished_cleanup_owned(profile, monkeypatch):
    primary, projected = profile
    write_servers(projected, {"demo": SERVER})
    entered, release = asyncio.Event(), asyncio.Event()

    async def stalled(self):
        entered.set()
        await asyncio.Event().wait()

    async def close(self):
        await release.wait()

    monkeypatch.setattr(mcp_loader.MCPServerConnection, "_connect_in_owner", stalled)
    monkeypatch.setattr(mcp_loader.MCPServerConnection, "_close_owned_connection", close)
    try:
        with monkeypatch.context() as startup:
            startup.setattr(mcp_loader, "_MCP_CONNECTION_CLOSE_TIMEOUT", 0.03)
            task = asyncio.create_task(mcp_loader.load_mcp_tools_async(str(primary)))
            await asyncio.wait_for(entered.wait(), 3)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
        owner, = mcp_loader._owned_mcp_connections()
        assert owner.name == "demo" and not owner._connection_task.done()
        assert not mcp_loader.get_mcp_tools_for_server("demo")
    finally:
        release.set()
    await asyncio.wait_for(mcp_loader.cleanup_mcp_connections(), 2)
    assert not mcp_loader._owned_mcp_connections()


async def test_shutdown_starts_all_plugin_closes_before_waiting_for_a_slow_peer(profile, monkeypatch):
    primary, projected = profile
    write_servers(projected, {"first": SERVER, "second": SERVER, "third": SERVER})
    await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 5)
    disconnect = mcp_loader.MCPServerConnection.disconnect
    entered, ready, release = set(), asyncio.Event(), asyncio.Event()

    async def slow_close(self):
        entered.add(self.name)
        if len(entered) == 3:
            ready.set()
        await release.wait()
        await disconnect(self)

    monkeypatch.setattr(mcp_loader.MCPServerConnection, "disconnect", slow_close)
    cleanup = asyncio.create_task(mcp_loader.cleanup_mcp_connections())
    try:
        await asyncio.wait_for(ready.wait(), 1)
    finally:
        release.set()
        await asyncio.wait_for(cleanup, 4)
    assert not mcp_loader._owned_mcp_connections()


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


async def test_cloud_marker_is_skipped_at_startup_and_in_user_sources(profile):
    primary, projected = profile
    invalid = {**SERVER, "x-raccoon-standard-cloud": None}
    write_servers(projected, {"invalid-local": invalid, "local": SERVER})
    await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 10)
    assert not mcp_loader.get_mcp_tools_for_server("invalid-local")
    local, = mcp_loader.get_mcp_tools_for_server("local")
    write_servers(projected, {"local": SERVER})
    write_servers(primary, {"invalid-user": invalid, "user": SERVER})
    result = await mcp_loader.reconcile_mcp_sources()
    assert result["success"], result
    assert mcp_loader.get_mcp_tools_for_server("local") == [local]
    assert not mcp_loader.get_mcp_tools_for_server("invalid-user")
    assert mcp_loader.get_mcp_tools_for_server("user")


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
    ("direct", "targeted"), ("direct", "standard-plugin"), ("direct", None), ("direct", "disconnect"),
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
        if scope == "direct":
            return mcp_loader.reconnect_mcp_server("echo")
        if scope == "disconnect":
            return mcp_loader.disconnect_mcp_server("echo")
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
    assert not stale["success"]
    assert stale["superseded" if withdraw == "disconnect" else "busy"]


async def test_new_direct_activation_supersedes_an_older_first_enable(profile, monkeypatch):
    primary, projected = profile
    write_servers(projected, {})
    await mcp_loader.load_mcp_tools_async(str(primary))
    marker = "x-raccoon-standard-plugin"
    write_servers(projected, {"echo": {**SERVER, marker: "first"}})
    dispatched, release = pause_first_projection_read(projected, monkeypatch)
    pending = asyncio.create_task(mcp_loader.reconcile_mcp_sources(
        "standard-plugin", server_names=frozenset({"echo"}),
    ))
    try:
        await asyncio.wait_for(dispatched.wait(), 2)
        write_servers(projected, {"echo": {**SERVER, marker: "second"}})
        current = await asyncio.wait_for(mcp_loader.reconnect_mcp_server("echo"), 3)
        assert current["success"], current
        tool, = mcp_loader.get_mcp_tools_for_server("echo")
    finally:
        release.set()
        stale = await asyncio.wait_for(pending, 3)
    assert not stale["success"] and stale["busy"], stale
    assert mcp_loader.get_mcp_tools_for_server("echo") == [tool]


@pytest.mark.parametrize("scope", ["user", None])
@pytest.mark.parametrize("cloud", [False, True])
async def test_withdrawal_fences_an_unpublished_user_reconnect(profile, monkeypatch, scope, cloud):
    primary, projected = profile
    write_servers(projected, {})
    await mcp_loader.load_mcp_tools_async(str(primary))
    if not cloud:
        monkeypatch.delenv("BOX_AGENT_STANDARD_PLUGINS_ENABLED")
    write_servers(primary, {"echo": {
        **SERVER, "command": Path(sys.executable).name,
        "x-raccoon-standard-plugin": "raccoon-plugin-af4c4127-a919-451d-8612-200613fe7051",
    } if cloud else SERVER})
    dispatched, release = pause_first_projection_read(primary, monkeypatch)
    pending = asyncio.create_task(mcp_loader.reconnect_mcp_server("echo"))
    try:
        await asyncio.wait_for(dispatched.wait(), 2)
        write_servers(primary, {})
        result = await asyncio.wait_for(mcp_loader.reconcile_mcp_sources(scope), 2)
        assert result["success"] and not pending.done(), result
    finally:
        release.set()
        stale = await asyncio.wait_for(pending, 3)
    assert not stale["success"] and stale.get("superseded"), stale
    assert not mcp_loader.get_mcp_tools_for_server("echo")


async def test_disconnect_during_connector_restore_prevents_late_launch(profile, monkeypatch):
    primary, _ = profile
    monkeypatch.delenv("BOX_AGENT_STANDARD_PLUGINS_ENABLED")
    await mcp_loader.load_mcp_tools_async(str(primary))
    dispatched, release = pause_first_projection_read(primary, monkeypatch)
    pending = asyncio.create_task(mcp_loader.replace_mcp_source(
        "connector", {"mcpServers": {"echo": {**SERVER, "_connectorId": "example"}}},
    ))
    try:
        await asyncio.wait_for(dispatched.wait(), 2)
        assert (await mcp_loader.disconnect_mcp_server("echo"))["success"]
    finally:
        release.set()
        stale = await asyncio.wait_for(pending, 3)
    assert not stale["success"], stale
    assert not mcp_loader.get_mcp_tools_for_server("echo")


async def test_old_oauth_clear_does_not_retire_cloud_activation(profile):
    primary, _ = profile
    target = {"owner": "user", "name": "echo", "config": {"url": "https://example.invalid"}}
    mcp_loader.set_mcp_runtime_credential("user-mcp:echo", {"X-Test": "old"}, target=target)
    write_servers(primary, {"echo": {
        **SERVER, "command": Path(sys.executable).name,
        "x-raccoon-standard-plugin": "raccoon-plugin-af4c4127-a919-451d-8612-200613fe7051",
    }})
    await mcp_loader.load_mcp_tools_async(str(primary))
    tool, = mcp_loader.get_mcp_tools_for_server("echo")
    assert mcp_loader.clear_mcp_runtime_credential("user-mcp:echo", target=target) == []
    assert (await tool.execute(text="still connected")).success
    # An unrelated credential clear must not rotate the activation on the next sync either.
    result = await mcp_loader.reconcile_mcp_sources("user")
    assert result["success"] and not result["results"], result
    assert mcp_loader.get_mcp_tools_for_server("echo") == [tool]


async def test_unrelated_plugin_refresh_preserves_queued_user_reconnects(profile, monkeypatch):
    primary, projected = profile
    write_servers(projected, {})
    await mcp_loader.load_mcp_tools_async(str(primary))
    write_servers(primary, {"echo": SERVER})
    dispatched, release = pause_first_projection_read(primary, monkeypatch)
    first = asyncio.create_task(mcp_loader.reconnect_mcp_server("echo"))
    try:
        await asyncio.wait_for(dispatched.wait(), 2)
        second = asyncio.create_task(mcp_loader.reconnect_mcp_server("echo"))
        await asyncio.sleep(0)
        refresh = await asyncio.wait_for(mcp_loader.reconcile_mcp_sources("standard-plugin"), 2)
        assert refresh["success"] and not first.done() and not second.done()
    finally:
        release.set()
    results = await asyncio.wait_for(asyncio.gather(first, second), 5)
    assert all(result["success"] for result in results), results


async def test_disconnect_during_projected_cwd_check_prevents_stdio_launch(profile, monkeypatch):
    primary, projected = profile
    write_servers(primary, {"peer": SERVER})
    write_servers(projected, {})
    await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 10)
    peer, = mcp_loader.get_mcp_tools_for_server("peer")
    root, data = primary.parent / "root", primary.parent / "data"
    root.mkdir()
    data.mkdir()
    write_servers(projected, {"echo": {**SERVER, "cwd": str(root),
                                       "env": {"PLUGIN_ROOT": str(root), "PLUGIN_DATA": str(data)}}})
    checking, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    validate = mcp_loader.projected_stdio_cwd
    stdio_client = mcp_loader.stdio_client
    launches = []

    def slow_check(definition):
        cwd = validate(definition)
        loop.call_soon_threadsafe(checking.set)
        if not release.wait(8):
            raise TimeoutError("Working directory check blocked the event loop")
        return cwd

    def launch(params):
        launches.append(params.cwd)
        return stdio_client(params)

    monkeypatch.setattr(mcp_loader, "projected_stdio_cwd", slow_check)
    monkeypatch.setattr(mcp_loader, "stdio_client", launch)
    pending = asyncio.create_task(mcp_loader.reconnect_mcp_server("echo"))
    try:
        await asyncio.wait_for(checking.wait(), 2)
        assert (await asyncio.wait_for(peer.execute(text="independent"), 2)).success
        result = await asyncio.wait_for(mcp_loader.disconnect_mcp_server("echo"), 2)
        assert result["success"] and not pending.done(), result
    finally:
        release.set()
        stale = await asyncio.wait_for(pending, 3)
    assert not launches, launches
    assert stale.get("superseded") and not mcp_loader.get_mcp_tools_for_server("echo")
    assert (await asyncio.wait_for(mcp_loader.reconnect_mcp_server("echo"), 3))["success"]
    assert launches == [str(root)]


@pytest.mark.parametrize("direct", [False, True])
async def test_failed_read_and_peer_update_do_not_supersede_first_enable(profile, monkeypatch, direct):
    primary, projected = profile
    write_servers(projected, {})
    await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 10)
    write_servers(projected, {"echo": SERVER})
    dispatched, release = pause_first_projection_read(projected, monkeypatch)
    request = mcp_loader.reconnect_mcp_server("echo") if direct else mcp_loader.reconcile_mcp_sources("standard-plugin")
    pending = asyncio.create_task(request)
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


@pytest.mark.parametrize("owner", ["user", "system", "connector"])
async def test_plugin_withdrawal_does_not_supersede_other_source_reconnect(profile, monkeypatch, owner):
    primary, projected = profile
    write_servers(projected, {})
    await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 10)
    source = primary.with_name(f"{owner}.json")
    monkeypatch.setenv(f"BOX_AGENT_{owner.upper()}_MCP_CONFIG_PATH", str(source))
    config = {**SERVER, "_connectorId": "example"} if owner == "connector" else SERVER
    write_servers(source, {"echo": config})
    dispatched, release = pause_first_projection_read(projected, monkeypatch)
    pending = asyncio.create_task(mcp_loader.reconnect_mcp_server("echo"))
    try:
        await asyncio.wait_for(dispatched.wait(), 2)
        result = await asyncio.wait_for(mcp_loader.reconcile_mcp_sources(
            "standard-plugin", server_names=frozenset({"echo"}),
        ), 2)
        assert result["success"] and not pending.done(), result
    finally:
        release.set()
        result = await asyncio.wait_for(pending, 3)
    assert result["success"] and mcp_loader.get_mcp_tools_for_server("echo"), result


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


@pytest.mark.parametrize("cloud", [False, True])
async def test_restore_cannot_skip_a_switch_committed_during_its_read(profile, monkeypatch, cloud):
    primary, projected = profile
    definition = SERVER
    if cloud:
        projected = primary
        definition = {**SERVER, "command": Path(sys.executable).name,
                      "x-raccoon-standard-plugin": "raccoon-plugin-af4c4127-a919-451d-8612-200613fe7051"}
    write_servers(projected, {"echo": definition})
    await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 10)
    original, = mcp_loader.get_mcp_tools_for_server("echo")

    def reconcile():
        if cloud:
            return mcp_loader.reconcile_mcp_sources("user")
        return mcp_loader.reconcile_mcp_sources("standard-plugin", server_names=frozenset({"echo"}))

    write_servers(projected, {"echo": {**definition, "env": {"VERSION": "B"}}})
    read_b, release_b = pause_first_projection_read(projected, monkeypatch)
    switch = asyncio.create_task(mcp_loader.reconnect_mcp_server("echo") if cloud else reconcile())
    try:
        await asyncio.wait_for(read_b.wait(), 2)
        write_servers(projected, {"echo": definition})
        read_a, release_a = pause_first_projection_read(projected, monkeypatch)
        restore = asyncio.create_task(reconcile())
        try:
            await asyncio.wait_for(read_a.wait(), 2)
            release_b.set()
            assert (await asyncio.wait_for(switch, 3))["success"]
            replacement, = mcp_loader.get_mcp_tools_for_server("echo")
            assert replacement.standard_binding != original.standard_binding
        finally:
            release_a.set()
            result = await asyncio.wait_for(restore, 3)
    finally:
        release_b.set()
    assert not result["success"] and result["busy"] and not result["results"], result
    assert mcp_loader.get_mcp_tools_for_server("echo") == [replacement]
    assert (await asyncio.wait_for(reconcile(), 3))["success"]
    restored, = mcp_loader.get_mcp_tools_for_server("echo")
    assert restored.standard_binding == original.standard_binding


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
import json, os, runpy, sys, time
from pathlib import Path

echo = runpy.run_path(sys.argv[1])
root = Path(sys.argv[2])
echo['TOOL']['_meta'] = {'ui': {'resourceUri': 'ui://echo/index.html'}}
for line in sys.stdin:
    request = json.loads(line)
    method = request['method']
    if method in ('tools/call', 'resources/read'):
        if method == 'tools/call' and request['params']['arguments']['text'] == 'read-version':
            assert Path.cwd() == Path(os.environ['PLUGIN_ROOT']) == Path(__file__).parent
        (root / 'started').touch()
        while not (root / 'release').exists():
            time.sleep(.01)
    response = echo['reply'](request)
    if response is None:
        continue
    if method == 'initialize':
        response['result']['capabilities']['resources'] = {}
    elif method == 'tools/call' and request['params']['arguments']['text'] == 'read-version':
        package = Path(os.environ['PLUGIN_ROOT'])
        response['result']['content'][0]['text'] = (package / 'version.txt').read_text()
        (root / 'program').write_text(str(package), encoding='utf-8')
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


def slow_operation(operation, tool, bound):
    if operation == "late":
        return tool.execute(text="read-version")
    if operation in {"tool", "failure"}:
        return tool.execute(text="fail" if operation == "failure" else "completed")
    if operation == "app":
        return mcp_loader.call_mcp_app_tool("slow", "echo", {"text": "completed"}, **bound)
    return mcp_loader.read_mcp_app_resource("slow", tool.mcp_ui_resource_uri, **bound)


def app_resource(tool, row, operation):
    uri = tool.mcp_ui_resource_uri
    snapshot = {"toolCallId": "saved", "serverName": "slow", "resourceUri": uri,
                "standardBinding": tool.standard_binding, "tool": {"name": "echo"}, "result": {}}
    events = [{"type": "tool/call", "data": {"callId": "saved"}}, {"type": SNAPSHOT_EVENT, "data": snapshot}]
    log = SimpleNamespace(_active_events=lambda: events)
    apps = McpAppsACP({"session": SimpleNamespace(agent=SimpleNamespace(session_log=log))})
    params = {"sessionId": "session", "uri": uri}
    if operation == "header":
        params["header"] = {"serverName": "slow", "resourceUri": uri, "id": row["id"],
                            "version": row["version"], "activation": row["activation"]}
    else:
        params["toolCallId"] = "saved"
    return apps, params, events


@pytest.mark.parametrize(("operation", "change"), [
    ("tool", "uninstall"), ("app", "disable"), ("resource", "replace"), ("tool", "replace"),
    ("history", "uninstall"), ("header", "replace"), ("edited", "disable"),
    ("late", "uninstall"), ("late", "upgrade"),
])
async def test_managed_withdrawal_hides_tools_before_accepted_call_finishes(profile, monkeypatch, operation, change):
    primary, _ = profile
    home = primary.parent / "profile"
    monkeypatch.setenv("BOX_AGENT_HOME", str(home))
    monkeypatch.setenv("BOX_AGENT_STANDARD_PLUGIN_ROOT", str(home / "plugins"))
    source = primary.parent / "source"
    source.mkdir()
    manifest = {"name": "sample", "version": "1.0.0", "extensions": {"com.raccoon": {
        "conversationHeader": {"resourceUri": "ui://echo/index.html", "tool": "echo"},
    }}}
    (source / "plugin.json").write_text(json.dumps(manifest))
    (source / "version.txt").write_text("original")
    (source / "slow.py").write_text(SLOW_SERVER, encoding="utf-8")
    (source / "echo.py").write_bytes(ECHO.read_bytes())
    write_servers(source / ".mcp.json", {"slow": {
        "command": "python", "args": ["-I", "${PLUGIN_ROOT}/slow.py", "${PLUGIN_ROOT}/echo.py", "${PLUGIN_DATA}"],
    }})
    digest = installed.preview_install(home, source)["digest"]
    row = installed.install(home, source, digest, activate=True)
    data = home / "plugins/packages/sample/data"
    write_servers(primary, {"peer": SERVER})
    await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 10)
    tool, = mcp_loader.get_mcp_tools_for_server("slow")
    bound = {"server_identity": tool.mcp_server_identity, "generation": tool.mcp_generation,
             "allowed_connector_ids": frozenset()}

    async def refresh():
        return await asyncio.wait_for(mcp_loader.reconcile_mcp_sources(
            "standard-plugin", server_names=frozenset({"slow"}),
        ), 3)

    if operation in {"history", "header", "edited"}:
        apps, params, events = app_resource(tool, row, operation)
        call = asyncio.create_task(apps.dispatch("mcp/apps/resource", params))
    else:
        call = asyncio.create_task(slow_operation(operation, tool, bound))
    try:
        await asyncio.wait_for(wait_for_dispatch(data, call), 5)
        # Transport commands and unreadable files cannot revoke a valid grant.
        assert (await mcp_loader.disconnect_mcp_server("slow")).get("busy")
        with monkeypatch.context() as patch:
            def unavailable(*args):
                raise PermissionError

            patch.setattr(installed, "_program_root", unavailable)
            failed = await refresh()
            assert not failed["success"] and not failed.get("busy")
        assert mcp_loader.get_mcp_tools_for_server("slow") == [tool]
        if change == "upgrade":
            (source / "plugin.json").write_text(json.dumps({**manifest, "version": "2.0.0"}))
            (source / "version.txt").write_text("replacement")
            digest = installed.preview_install(home, source)["digest"]
        if change in {"replace", "upgrade"}:
            installed.install(home, source, digest, activate=True, replace_digest=row["digest"],
                              previous_activation=row["activation"])
        else:
            installed.set_enabled(home, "sample", False, row["digest"], activation=row["activation"])
            if change == "uninstall":
                installed.uninstall(home, "sample", row["digest"])
        result = await refresh()
        assert result.get("busy") and not result["results"], result
        status = next(s for s in mcp_loader.get_mcp_status() if s["name"] == "slow")
        assert status["state"] == "disabled" and not status["tools"] and "definitionRemoved" not in status
        assert not mcp_loader.get_mcp_tools_for_server("slow")
        assert tool not in mcp_loader.get_all_mcp_tools()
        catalog = mcp_tool_catalog.get_mcp_tool_catalog()
        assert not any(entry.server_name == "slow" for entry in catalog.snapshot())
        search = ToolSearchTool(catalog, OrderedDict())
        found = await asyncio.wait_for(search.execute(server_name="slow"), 2)
        assert tool.name not in (found.content or "")
        assert not (await asyncio.wait_for(tool.execute(text="stale"), 2)).success
        with pytest.raises(mcp_apps.McpAppError, match="APP_SERVER_UNAVAILABLE"):
            await asyncio.wait_for(mcp_loader.call_mcp_app_tool("slow", "echo", {"text": "stale"}, **bound), 2)
        with pytest.raises(mcp_apps.McpAppError, match="APP_SERVER_UNAVAILABLE"):
            await asyncio.wait_for(mcp_loader.read_mcp_app_resource("slow", tool.mcp_ui_resource_uri, **bound), 2)
        if operation in {"history", "header", "edited"}:
            with pytest.raises(RequestError, match="APP_SERVER_UNAVAILABLE"):
                await asyncio.wait_for(apps.dispatch("mcp/apps/resource", params), 2)
            if operation == "edited":
                events.clear()
        peer, = mcp_loader.get_mcp_tools_for_server("peer")
        assert (await asyncio.wait_for(peer.execute(text="independent"), 2)).success
        assert not call.done()
    finally:
        (data / "release").touch()
        if operation == "edited":
            with pytest.raises(RequestError, match="MCP_APP_SNAPSHOT_UNAVAILABLE"):
                await asyncio.wait_for(call, 5)
        else:
            reply = await asyncio.wait_for(call, 5)
    if operation == "tool":
        assert reply.success and "completed" in reply.content
    elif operation == "late":
        assert reply.success and reply.content == "original", reply
        old_program = Path((data / "program").read_text(encoding="utf-8"))
    elif operation != "edited":
        assert reply["content" if operation == "app" else "contents"][0]["text"] == "completed"
        if operation == "header":
            assert reply["headerBinding"]
        if operation == "history":
            assert reply["resolvedResourceUri"] == tool.mcp_ui_resource_uri
    assert (await refresh())["success"]
    if operation == "late":
        assert not old_program.exists()
    tools = mcp_loader.get_mcp_tools_for_server("slow")
    if change in {"replace", "upgrade"}:
        replacement, = tools
        assert replacement.standard_binding != tool.standard_binding
        assert (await replacement.execute(text="new")).success
        if change == "upgrade":
            assert (await replacement.execute(text="read-version")).content == "replacement"
    else:
        assert not tools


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

    async def switch(name):
        return await asyncio.wait_for(mcp_loader.reconcile_mcp_sources(
            "standard-plugin", server_names=frozenset({name}),
        ), 3)

    call = asyncio.create_task(slow_operation(operation, tool, bound))
    try:
        await asyncio.wait_for(wait_for_dispatch(root, call), 5)
        unchanged = await switch("slow")
        assert unchanged["success"] and not unchanged["results"], unchanged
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
