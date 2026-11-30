"""Exercise MCP lifecycle ownership with the real SDK and in-memory transport."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import anyio
import pytest
from mcp import types
from mcp.server.lowlevel import Server

from box_agent.tools import mcp_apps, mcp_loader
from box_agent.tools.engine.execution import stream_tool_invocation
from box_agent.tools.mcp_sources import ResolvedMcpServer
from box_agent.tools.mcp_tool_catalog import MCPToolCatalog


@pytest.fixture(params=[False, True], ids=["plain-mcp", "mcp-apps"])
def sdk_connection(monkeypatch, request):
    monkeypatch.setattr(mcp_apps, "_host_enabled", request.param)
    session_class = mcp_loader.MCPAppsClientSession if request.param else mcp_loader.ClientSession
    server = Server("lifecycle-test")

    @server.list_tools()
    async def list_tools():
        return [types.Tool(name="echo", description="Echo", inputSchema={"type": "object"})]

    @server.call_tool()
    async def call_tool(name, arguments):
        state.calls.append((name, arguments))
        return [types.TextContent(type="text", text="ok")]

    state = SimpleNamespace(scopes=[], owners=[], exits=[], transports=0, stall=None,
                            closing=None, release_close=None, close_error=False, calls=[],
                            transport_failure=None, server=server)

    class ObservedSession(session_class):
        async def __aenter__(self):
            result = await super().__aenter__()
            state.scopes.append(self._task_group.cancel_scope)
            state.owners.append(asyncio.current_task())
            return result

        async def initialize(self):
            if state.stall is not None:
                state.stall.set()
                await asyncio.Event().wait()
            return await super().initialize()

        async def __aexit__(self, *args):
            state.exits.append(asyncio.current_task())
            return await super().__aexit__(*args)

    @asynccontextmanager
    async def transport():
        request_send, request_receive = anyio.create_memory_object_stream(10)
        response_send, response_receive = anyio.create_memory_object_stream(10)

        async def fail_transport():
            await state.transport_failure.wait()
            raise RuntimeError("remote transport returned HTTP 503")

        async with anyio.create_task_group() as group:
            async with request_send, request_receive, response_send, response_receive:
                state.transports += 1
                group.start_soon(server.run, request_receive, response_send,
                                 server.create_initialization_options())
                if state.transport_failure is not None:
                    group.start_soon(fail_transport)
                try:
                    yield response_receive, request_send
                finally:
                    if state.closing is not None:
                        state.closing.set()
                        await state.release_close.wait()
                    state.transports -= 1
                    group.cancel_scope.cancel()
        if state.close_error:
            raise RuntimeError("transport cleanup failed")

    async def open_transport(conn):
        return await conn.exit_stack.enter_async_context(transport())

    monkeypatch.setattr(mcp_loader,
                        "MCPAppsClientSession" if request.param else "ClientSession", ObservedSession)
    monkeypatch.setattr(mcp_loader.MCPServerConnection, "_connect_stdio", open_transport)
    conn = mcp_loader.MCPServerConnection("lifecycle-test", command="unused", connect_timeout=1)
    return conn, state


async def test_stop_cancels_only_the_running_mcp_call_on_the_shared_connection(sdk_connection):
    conn, state = sdk_connection
    cancel = asyncio.Event()
    started, peer_started, stopped, resume_peer = (asyncio.Event() for _ in range(4))

    @state.server.call_tool()
    async def handle(name, arguments):
        message = arguments["message"]
        if message == "stop":
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                stopped.set()
                raise
        if message == "peer":
            peer_started.set()
            await resume_peer.wait()
        return [types.TextContent(type="text", text=message)]

    assert await conn.connect()
    async def run(message):
        records = [record async for record in stream_tool_invocation(
            conn.tools[0], {"message": message}, is_cancelled=cancel.is_set if message == "stop" else None,
        )]
        return records[-1].result

    first = asyncio.create_task(run("stop"))
    peer = asyncio.create_task(run("peer"))
    try:
        await asyncio.wait_for(asyncio.gather(started.wait(), peer_started.wait()), 3)
        cancel.set()
        result = await asyncio.wait_for(first, 3)
        assert not result.success and "cancelled" in result.error
        await asyncio.wait_for(stopped.wait(), 3)
        assert not peer.done()
        assert (await asyncio.wait_for(run("fresh"), 3)).content == "fresh"
        resume_peer.set()
        assert (await asyncio.wait_for(peer, 3)).content == "peer"
    finally:
        resume_peer.set()
        for task in (first, peer):
            task.cancel()
        await asyncio.gather(first, peer, return_exceptions=True)
        await conn.disconnect()


async def test_blocked_mcp_cancel_notification_does_not_hold_the_call_open():
    send, receive = anyio.create_memory_object_stream(0)
    responses, reader = anyio.create_memory_object_stream(0)
    async with send, receive, responses, reader:
        session = mcp_loader.ClientSession(reader, send)
        task = asyncio.create_task(session.call_tool("echo", {}))
        try:
            frame = await asyncio.wait_for(receive.receive(), 2)
            assert frame.message.root.method == "tools/call"
            task.cancel()
            # Leave the outgoing transport unread while the notification is sent.
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(task), 2)
            assert send.statistics().tasks_waiting_send == 0
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_installed_config_loads_namespaced_tools_without_rewriting_config_or_wire_names(
    sdk_connection, monkeypatch, tmp_path,
):
    _, state = sdk_connection
    state.server.instructions = "  Echo the value before checking its status.\n"
    config = tmp_path / "mcp.json"
    config.write_text(json.dumps({"mcpServers": {
        name: {"command": "installed-command", "args": ["--existing"],
               "env": {"EXAMPLE_KEY": "test-credential"}}
        for name in ("first", "second")
    }}))
    before = config.read_bytes()
    catalog = MCPToolCatalog()
    for name, value in {
        "_mcp_connections": [], "_mcp_status": {}, "_mcp_config_path": None,
        "_mcp_reconnect_locks": {}, "_cua_service": None, "_mcp_loading": False,
        "_mcp_auth_file": "", "_mcp_auth_token": "", "_mcp_auth_fingerprint": "",
        "_mcp_server_definitions": {}, "_mcp_sources": (), "_mcp_source_overrides": {},
        "_mcp_runtime_credentials": {}, "_mcp_runtime_credential_versions": {},
    }.items():
        monkeypatch.setattr(mcp_loader, name, value)
    for source in ("USER", "SYSTEM", "CONNECTOR"):
        monkeypatch.delenv(f"BOX_AGENT_{source}_MCP_CONFIG_PATH", raising=False)
    monkeypatch.delenv("BOX_AGENT_RESERVED_MCP_SERVER_NAMES", raising=False)
    monkeypatch.setattr(mcp_loader, "get_mcp_tool_catalog", lambda: catalog)
    try:
        tools = await mcp_loader.load_mcp_tools_async(str(config))
        assert {tool.name for tool in tools} == {"mcp__first__echo", "mcp__second__echo"}
        assert all(tool.mcp_legacy_names == ("echo",) for tool in tools)
        assert all(tool.mcp_connector_id is None for tool in tools)
        assert all(
            entry.tool.mcp_server_instructions == "Echo the value before checking its status."
            for entry in catalog.snapshot()
        )
        for conn in mcp_loader._mcp_connections:
            assert conn.command == "installed-command" and conn.args == ["--existing"]
            assert conn.env["EXAMPLE_KEY"] == "test-credential"
        results = [await tool.invoke({}) for tool in tools]
        assert all(result.success for result in results)
        assert state.calls == [("echo", {}), ("echo", {})]
        assert config.read_bytes() == before
    finally:
        await mcp_loader.cleanup_mcp_connections()
    assert state.transports == 0


async def test_stdio_handshake_replaces_and_bounds_server_instructions(sdk_connection):
    conn, state = sdk_connection
    state.server.instructions = "  " + "用" * 3_000 + " "
    try:
        assert await conn.connect()
        assert conn.tools[0].mcp_server_instructions == "用" * 2_047 + "…"
        await conn.disconnect()

        state.server.instructions = "Use the new workflow."
        assert await conn.connect()
        assert conn.tools[0].mcp_server_instructions == state.server.instructions
        await conn.disconnect()

        state.server.instructions = " \n "
        assert await conn.connect()
        assert conn.tools[0].mcp_server_instructions == ""
    finally:
        await conn.disconnect()


async def test_repeated_cross_task_disconnect_closes_real_sdk_scopes(sdk_connection, monkeypatch):
    conn, state = sdk_connection
    from anyio._backends._asyncio import CancelScope

    callbacks = []
    original = CancelScope._deliver_cancellation

    def count(scope, origin):
        callbacks.append(scope)
        return original(scope, origin)

    monkeypatch.setattr(CancelScope, "_deliver_cancellation", count)
    for _ in range(5):
        assert (await asyncio.gather(conn.connect())) == [True]
        try:
            assert len(conn.tools) == 1
            result = await conn.session.call_tool("echo", {})
            assert result.content[0].text == "ok"
        finally:
            await asyncio.gather(conn.disconnect(), conn.disconnect())
        assert state.transports == 0
        assert not any(scope._active for scope in state.scopes)
        assert all(task.done() for task in state.owners)
        assert state.owners == state.exits
        assert conn.session is None
        assert conn.exit_stack is None
        # Give any mistakenly retained cancellation callback several turns.
        await asyncio.sleep(0)
        before = len(callbacks)
        for _ in range(10):
            await asyncio.sleep(0)
        assert len(callbacks) == before


async def test_cancelled_startup_waits_for_sdk_cleanup(sdk_connection):
    conn, state = sdk_connection
    state.stall = asyncio.Event()
    startup = asyncio.create_task(conn.connect())
    await asyncio.wait_for(state.stall.wait(), 2)
    startup.cancel()
    with pytest.raises(asyncio.CancelledError):
        await startup
    assert state.transports == 0
    assert state.owners == state.exits
    assert not any(scope._active for scope in state.scopes)
    state.stall = None
    assert await conn.connect()
    await conn.disconnect()


async def test_startup_timeout_closes_sdk_and_can_retry(sdk_connection):
    conn, state = sdk_connection
    conn.connect_timeout = 0.02
    state.stall = asyncio.Event()
    assert await conn.connect() is False
    assert "timed out" in conn.last_error
    assert state.transports == 0
    assert not any(scope._active for scope in state.scopes)
    state.stall = None
    conn.connect_timeout = 1
    assert await conn.connect()
    await conn.disconnect()


async def test_cancelled_disconnect_does_not_interrupt_sdk_cleanup(sdk_connection):
    conn, state = sdk_connection
    state.closing, state.release_close = asyncio.Event(), asyncio.Event()
    assert await conn.connect()
    close = asyncio.create_task(conn.disconnect())
    await asyncio.wait_for(state.closing.wait(), 2)
    close.cancel()
    with pytest.raises(asyncio.CancelledError):
        await close
    assert state.transports == 1
    state.release_close.set()
    await conn.disconnect()
    assert state.transports == 0
    assert state.owners == state.exits


async def test_close_timeout_retains_owner_until_cleanup_finishes(sdk_connection, monkeypatch):
    conn, state = sdk_connection
    state.closing, state.release_close = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr(mcp_loader, "_MCP_CONNECTION_CLOSE_TIMEOUT", 0.02)
    assert await conn.connect()
    try:
        with pytest.raises(TimeoutError, match="cleanup"):
            await conn.disconnect()
        with pytest.raises(TimeoutError, match="cleanup"):
            await conn.connect()
        assert len(state.owners) == 1
        assert state.transports == 1
    finally:
        state.release_close.set()
        await conn.disconnect()
    assert state.transports == 0


async def test_cleanup_failure_is_reported_once_and_connection_can_retry(sdk_connection, capsys):
    conn, state = sdk_connection
    assert await conn.connect()
    state.close_error = True
    with pytest.raises(RuntimeError, match="Failed to close"):
        await conn.disconnect()
    assert "transport cleanup failed" in capsys.readouterr().err
    assert state.transports == 0
    state.close_error = False
    await conn.disconnect()
    assert await conn.connect()
    await conn.disconnect()
    assert state.transports == 0


async def test_reconnect_after_transport_failure_replaces_closed_connection(
    sdk_connection, monkeypatch, capsys,
):
    conn, state = sdk_connection
    catalog = MCPToolCatalog()
    definition = ResolvedMcpServer(conn.name, {"command": "unused"}, "user",
                                   "test", None, None, "unused.json", "test")
    for name, value in {
        "_mcp_connections": [conn], "_mcp_status": {}, "_mcp_config_path": None,
        "_mcp_reconnect_locks": {}, "_mcp_connection_epochs": {}, "_cua_service": None,
        "_mcp_server_definitions": {conn.name: definition},
    }.items():
        monkeypatch.setattr(mcp_loader, name, value)
    monkeypatch.setattr(mcp_loader, "get_mcp_tool_catalog", lambda: catalog)
    state.transport_failure = asyncio.Event()
    assert await conn.connect()
    mcp_loader._replace_server_catalog(conn)
    owner = state.owners[0]
    try:
        state.transport_failure.set()
        await asyncio.wait_for(asyncio.shield(owner), 2)
        assert state.transports == 0
        assert not catalog.snapshot()
        assert mcp_loader._mcp_status[conn.name].state == "failed"
        assert "disconnect:failed" in capsys.readouterr().err

        state.transport_failure = None
        result = await mcp_loader.reconnect_mcp_server(conn.name)
        assert result["success"] is True
        assert result["toolCount"] == 1
        assert mcp_loader._mcp_status[conn.name].state == "connected"
        replacement, = mcp_loader._mcp_connections
        assert replacement is not conn
        assert len(state.owners) == 2
        assert state.transports == 1
        assert catalog.snapshot()
        response = await replacement.session.call_tool("echo", {})
        assert response.content[0].text == "ok"
    finally:
        state.transport_failure = None
        for connection in mcp_loader._mcp_connections:
            if connection.session is not None:
                await connection.disconnect()
    assert state.transports == 0
    assert not any(scope._active for scope in state.scopes)


@pytest.mark.parametrize("cancel_via", ["asyncio", "anyio"])
async def test_unexpected_owner_exit_cleans_up_and_marks_connection_failed(
    sdk_connection, monkeypatch, cancel_via,
):
    conn, state = sdk_connection
    monkeypatch.setattr(mcp_loader, "_mcp_connections", [conn])
    monkeypatch.setattr(mcp_loader, "_mcp_status", {})
    catalog = MCPToolCatalog()
    monkeypatch.setattr(mcp_loader, "get_mcp_tool_catalog", lambda: catalog)
    assert await conn.connect()
    mcp_loader._replace_server_catalog(conn)
    assert catalog.snapshot()
    # Simulate the SDK's background task group cancelling its owning task.
    owner = state.owners[0]
    if cancel_via == "anyio":
        state.scopes[0].cancel()
    else:
        owner.cancel()
    await asyncio.wait_for(asyncio.shield(owner), 2)
    assert state.transports == 0
    assert not any(scope._active for scope in state.scopes)
    assert mcp_loader._mcp_status[conn.name].state == "failed"
    assert not catalog.snapshot()
    assert mcp_loader.get_all_mcp_tools() == []
    await conn.disconnect()


@pytest.mark.parametrize("operation", ["disconnect", "reconnect", "cleanup"])
async def test_cleanup_failure_is_not_hidden_by_connection_registry(monkeypatch, operation):
    async def fail_close():
        raise TimeoutError("cleanup still running")

    closed = []

    async def other_close():
        closed.append("other")

    conn = SimpleNamespace(name="blocked", tools=[SimpleNamespace(name="old_tool")], disconnect=fail_close)
    other = SimpleNamespace(name="other", tools=[], disconnect=other_close)
    monkeypatch.setattr(mcp_loader, "_mcp_connections", [conn, other])
    monkeypatch.setattr(mcp_loader, "_mcp_status", {})
    monkeypatch.setattr(mcp_loader, "_mcp_config_path", None)
    monkeypatch.setattr(mcp_loader, "_mcp_reconnect_locks", {})
    monkeypatch.setattr(mcp_loader, "_cua_service", None)
    catalog = MCPToolCatalog()
    monkeypatch.setattr(mcp_loader, "get_mcp_tool_catalog", lambda: catalog)
    monkeypatch.setattr(mcp_loader, "_mcp_server_definitions", {
        "blocked": ResolvedMcpServer("blocked", {"command": "unused"}, "user",
                                     "test", None, None, "unused.json", "test"),
    })
    monkeypatch.setattr(mcp_loader, "_build_connection",
                        lambda *_: pytest.fail("must finish old cleanup before reconnecting"))

    if operation == "cleanup":
        with pytest.raises(RuntimeError, match="blocked"):
            await mcp_loader.cleanup_mcp_connections()
        assert closed == ["other"]
        assert mcp_loader._mcp_connections == [conn]
    else:
        method = (mcp_loader.disconnect_mcp_server if operation == "disconnect"
                  else mcp_loader.reconnect_mcp_server)
        result = await method("blocked")
        assert result["success"] is False
        assert result["error"] == "cleanup still running"
        assert conn in mcp_loader._mcp_connections
    assert mcp_loader._mcp_status["blocked"].state == "failed"
    assert mcp_loader.get_all_mcp_tools() == []


async def test_cancelled_global_cleanup_keeps_unfinished_connections_for_retry(monkeypatch):
    async def interrupted():
        raise asyncio.CancelledError()

    conn = SimpleNamespace(name="interrupted", disconnect=interrupted)
    pending = SimpleNamespace(name="pending")
    monkeypatch.setattr(mcp_loader, "_mcp_connections", [conn, pending])
    monkeypatch.setattr(mcp_loader, "_cua_service", None)
    catalog = MCPToolCatalog()
    monkeypatch.setattr(mcp_loader, "get_mcp_tool_catalog", lambda: catalog)
    with pytest.raises(asyncio.CancelledError):
        await mcp_loader.cleanup_mcp_connections()
    assert mcp_loader._mcp_connections == [conn, pending]


@pytest.mark.parametrize("operation", ["startup", "reconnect"])
async def test_connection_lost_before_publication_is_not_registered(
    sdk_connection, monkeypatch, tmp_path, operation,
):
    conn, state = sdk_connection
    catalog = MCPToolCatalog()
    definition = ResolvedMcpServer(conn.name, {"command": "unused"}, "user",
                                   "test", None, None, "unused.json", "test")
    for name, value in {
        "_mcp_connections": [], "_mcp_status": {}, "_mcp_config_path": None,
        "_mcp_reconnect_locks": {}, "_cua_service": None, "_mcp_loading": False,
        "_mcp_auth_file": "", "_mcp_auth_token": "", "_mcp_auth_fingerprint": "",
        "_mcp_server_definitions": {conn.name: definition},
    }.items():
        monkeypatch.setattr(mcp_loader, name, value)
    monkeypatch.setattr(mcp_loader, "get_mcp_tool_catalog", lambda: catalog)
    monkeypatch.setattr(mcp_loader, "_resolve_registered_sources", lambda _: {conn.name: definition})
    monkeypatch.setattr(mcp_loader, "_build_connection", lambda _: conn)
    connect = conn.connect

    async def connect_then_lose_transport():
        result = await connect()
        owner = state.owners[-1]
        owner.cancel()
        await owner
        return result

    monkeypatch.setattr(conn, "connect", connect_then_lose_transport)
    if operation == "startup":
        config = tmp_path / "mcp.json"
        config.write_text("{}", encoding="utf-8")
        assert await mcp_loader.load_mcp_tools_async(str(config)) == []
    else:
        assert (await mcp_loader.reconnect_mcp_server(conn.name))["success"] is False
    assert mcp_loader._mcp_connections == []
    assert mcp_loader._mcp_status[conn.name].state == "failed"
    assert not catalog.snapshot()
    await conn.disconnect()
