"""Exercise MCP lifecycle ownership with the real SDK and in-memory transport."""

import asyncio
import json
import socket
from contextlib import asynccontextmanager
from types import SimpleNamespace

import anyio
import httpx
import pytest
from mcp import types
from mcp.server.lowlevel import Server
from mcp.shared.message import SessionMessage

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


@pytest.mark.parametrize("enabled", [False, True])
async def test_image_generation_policy_filters_only_known_image_tools(sdk_connection, monkeypatch, enabled):
    conn, state = sdk_connection
    monkeypatch.setenv("BOX_AGENT_IMAGE_GENERATION_ENABLED", "1" if enabled else "0")
    names = ["echo", "generate_image_to_video", "generate_image", "seko_generate_image"]

    @state.server.list_tools()
    async def tools():
        return [types.Tool(name=name, inputSchema={"type": "object"}) for name in names]

    assert await asyncio.wait_for(conn.connect(), timeout=5)
    try:
        assert [tool.remote_name for tool in conn.tools] == (names if enabled else names[:2])
        assert (await asyncio.wait_for(conn.tools[0].execute(), timeout=5)).success
        assert state.calls == [("echo", {})]
    finally:
        await conn.disconnect()


async def test_completed_mcp_request_releases_its_sdk_task(sdk_connection):
    conn, state = sdk_connection
    calls = []

    @state.server.call_tool()
    async def handle(name, arguments):
        calls.extend(conn.session._pending_requests.values())
        return [types.TextContent(type="text", text="ok")]

    assert await conn.connect()
    try:
        assert (await conn.tools[0].execute()).success
        call, = calls
        assert call.waiter is None
        assert not conn.session._pending_requests
    finally:
        await conn.disconnect()


async def test_initial_tools_list_5xx_does_not_wait_for_session_delete(monkeypatch):
    release = asyncio.Event()
    methods = []

    async def peer(req):
        if req.method == "DELETE":
            await release.wait()
            return httpx.Response(204)
        if req.method != "POST":
            return httpx.Response(405)
        msg = json.loads(req.content)
        methods.append(msg["method"])
        if msg["method"] == "initialize":
            result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                      "serverInfo": {"name": "fixture", "version": "1"}}
            return httpx.Response(200, headers={"Mcp-Session-Id": "fixture"},
                                  json={"jsonrpc": "2.0", "id": msg["id"], "result": result})
        if msg["method"] == "tools/list":
            return httpx.Response(503)
        return httpx.Response(202)

    def client(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(peer), **kwargs)

    monkeypatch.setattr(mcp_loader, "_mcp_http_client_options", lambda _: {"httpx_client_factory": client})
    # This covers the tools/list 5xx path. A short connect_timeout let a loaded
    # worker time out around initialize instead, which is a different path, so
    # keep the connect budget out of the way. The DELETE never completes before
    # `release`, so the wait below is only a hang guard.
    conn = mcp_loader.MCPServerConnection("fixture", "streamable_http", url="https://fixture.invalid/mcp",
                                          connect_timeout=30)
    opening = asyncio.create_task(conn.connect())
    try:
        done, _ = await asyncio.wait({opening}, timeout=10)
        assert opening in done, "startup failure waited for a stalled DELETE"
        assert not opening.result() and "tools/list" in methods
        assert conn.session is None and not conn.tools
    finally:
        release.set()
        await asyncio.wait_for(opening, 2)
        await conn.disconnect()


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


def _session_peer(stall_method: str | None = None):
    """Streamable HTTP peer that issues a session ID and records DELETEs."""
    peer = SimpleNamespace(release=asyncio.Event(), stalled=asyncio.Event(), deleted=asyncio.Event(),
                           delete_stall=True, delete_headers=[], delete_cookies=[], delete_status=204)

    async def handle(req):
        if req.method == "DELETE":
            peer.delete_headers.append(req.headers.get("mcp-session-id"))
            peer.delete_cookies.append(req.headers.get("cookie"))
            peer.deleted.set()
            if peer.delete_stall:
                await peer.release.wait()
            return httpx.Response(peer.delete_status)
        if req.method != "POST":
            return httpx.Response(405)
        msg = json.loads(req.content)
        if msg["method"] == stall_method:
            peer.stalled.set()
            await peer.release.wait()
        if msg["method"] == "initialize":
            result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                      "serverInfo": {"name": "fixture", "version": "1"}}
            return httpx.Response(200, headers={"Mcp-Session-Id": "fixture", "Set-Cookie": "affinity=node-7; Path=/mcp"},
                                  json={"jsonrpc": "2.0", "id": msg["id"], "result": result})
        if msg["method"] == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], "result": {"tools": []}})
        return httpx.Response(202)

    def client(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(handle), **kwargs)

    peer.options = lambda _: {"httpx_client_factory": client}
    return peer


@pytest.mark.parametrize("stall_method", ["notifications/initialized", "tools/list"])
async def test_startup_timeout_after_session_id_does_not_wait_for_session_delete(monkeypatch, stall_method):
    # The server has issued a session ID and startup then stalls, so the
    # connect deadline necessarily fires after initialize: no timing luck.
    peer = _session_peer(stall_method)
    monkeypatch.setattr(mcp_loader, "_mcp_http_client_options", peer.options)
    conn = mcp_loader.MCPServerConnection("fixture", "streamable_http", url="https://fixture.invalid/mcp",
                                          connect_timeout=0.2)
    opening = asyncio.create_task(conn.connect())
    try:
        await asyncio.wait_for(peer.stalled.wait(), 5)
        done, _ = await asyncio.wait({opening}, timeout=5)
        assert opening in done, "startup timeout waited for a stalled session DELETE"
        assert not opening.result()
        assert "timed out" in conn.last_error and "list-tools" in conn.last_error
        assert conn.session is None and not conn.tools
        # The session is still terminated, in the background.
        await asyncio.wait_for(peer.deleted.wait(), 5)
        assert peer.delete_headers == ["fixture"]
    finally:
        peer.release.set()
        await asyncio.wait_for(opening, 5)
        await asyncio.wait_for(asyncio.gather(*mcp_loader._mcp_session_delete_jobs), 5)
        await conn.disconnect()


async def test_background_session_delete_is_bounded(monkeypatch):
    peer = _session_peer("tools/list")
    monkeypatch.setattr(mcp_loader, "_mcp_http_client_options", peer.options)
    monkeypatch.setattr(mcp_loader, "_MCP_SESSION_DELETE_TIMEOUT", 0.05)
    conn = mcp_loader.MCPServerConnection("fixture", "streamable_http", url="https://fixture.invalid/mcp",
                                          connect_timeout=0.2)
    try:
        assert not await asyncio.wait_for(conn.connect(), 5)
        await asyncio.wait_for(peer.deleted.wait(), 5)
        jobs = set(mcp_loader._mcp_session_delete_jobs)
        assert jobs
        # The DELETE never answers; the job gives up at its own deadline.
        await asyncio.wait_for(asyncio.gather(*jobs), 5)
        assert not jobs & mcp_loader._mcp_session_delete_jobs
    finally:
        peer.release.set()
        await conn.disconnect()


async def test_disconnect_after_successful_startup_still_awaits_session_delete(monkeypatch):
    peer = _session_peer()
    peer.delete_stall = False
    monkeypatch.setattr(mcp_loader, "_mcp_http_client_options", peer.options)
    conn = mcp_loader.MCPServerConnection("fixture", "streamable_http", url="https://fixture.invalid/mcp",
                                          connect_timeout=5)
    assert await conn.connect()
    assert not peer.deleted.is_set()
    await conn.disconnect()
    assert peer.delete_headers == ["fixture"]
    assert not mcp_loader._mcp_session_delete_jobs


@pytest.mark.parametrize("deadline_kind", ["compat", "native"])
async def test_blocked_cancel_notification_preserves_execution_timeout(deadline_kind):
    timer = mcp_loader._timeout_compat if deadline_kind == "compat" else getattr(asyncio, "timeout", None)
    if timer is None:
        pytest.skip("asyncio.timeout requires Python 3.11")
    send, receive = anyio.create_memory_object_stream(0)
    responses, reader = anyio.create_memory_object_stream(0)
    async with send, receive, responses, reader:
        session = mcp_loader.ClientSession(reader, send)

        async def call():
            async with timer(0.05):
                await session.call_tool("echo", {})

        task = asyncio.create_task(call())
        try:
            await asyncio.wait_for(receive.receive(), 2)
            # The notification's own deadline must not become a caller cancellation.
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(task), 2)
            assert send.statistics().tasks_waiting_send == 0
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("message", [None, "caller"])
async def test_caller_cancellation_during_mcp_notification_cleanup_is_preserved(monkeypatch, message):
    send, receive = anyio.create_memory_object_stream(0)
    responses, reader = anyio.create_memory_object_stream(0)
    async with send, receive, responses, reader:
        session = mcp_loader.ClientSession(reader, send)
        notifying = asyncio.Event()
        send_notification = session.send_notification

        async def observe_notification(*args, **kwargs):
            notifying.set()
            await send_notification(*args, **kwargs)

        monkeypatch.setattr(session, "send_notification", observe_notification)

        async def call():
            async with mcp_loader._timeout_compat(0.05):
                await session.call_tool("echo", {})

        task = asyncio.create_task(call())
        try:
            await asyncio.wait_for(receive.receive(), 2)
            await asyncio.wait_for(notifying.wait(), 2)
            task.cancel(message)
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(task), 2)
            assert send.statistics().tasks_waiting_send == 0
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_sdk_write_refusal_is_known_even_with_the_read_stream_open():
    send, peer_read = anyio.create_memory_object_stream()
    peer_send, receive = anyio.create_memory_object_stream()
    async with peer_send, mcp_loader.ClientSession(receive, send) as session:
        await peer_read.aclose()
        with pytest.raises(mcp_loader.RequestNotSent):
            await asyncio.wait_for(session.send_ping(), 1)


@pytest.mark.parametrize("taken", [False, True], ids=["refused-by-peer-close", "taken-at-eof"])
async def test_queued_send_at_eof_uses_the_writer_handoff(taken):
    send, peer_read = anyio.create_memory_object_stream()
    peer_send, receive = anyio.create_memory_object_stream()
    async with peer_read, peer_send, mcp_loader.ClientSession(receive, send) as session:
        first = asyncio.create_task(session.send_ping())
        await asyncio.wait_for(peer_read.receive(), 1)
        queued = asyncio.create_task(session.send_ping())

        async def wait_for_backpressure():
            while not send.statistics().tasks_waiting_send:
                await asyncio.sleep(0)

        await asyncio.wait_for(wait_for_backpressure(), 1)
        await peer_send.aclose()
        await asyncio.wait_for(asyncio.shield(session._close_signal), 1)
        if taken:
            await asyncio.wait_for(peer_read.receive(), 1)
        await peer_read.aclose()
        accepted, waiting = await asyncio.wait_for(asyncio.gather(first, queued, return_exceptions=True), 2)
        assert type(accepted) is anyio.ClosedResourceError
        assert type(waiting) is (anyio.ClosedResourceError if taken else mcp_loader.RequestNotSent)


@pytest.mark.parametrize("error_data", [None, {"source": "remote"}])
async def test_concurrent_requests_keep_their_own_reply_or_http_refusal_at_eof(monkeypatch, error_data):
    hooks = []

    async def open_transport(*args, on_response, **kwargs):
        hooks.append(on_response)
        return None, None, lambda: "fixture-session"

    monkeypatch.setattr(mcp_loader, "_open_streamable_http", open_transport)
    connection = mcp_loader.MCPServerConnection("wire", "streamable_http", url="https://fixture.test/mcp")
    await connection._connect_streamable_http()
    send, peer_read = anyio.create_memory_object_stream(3)
    peer_send, receive = anyio.create_memory_object_stream(3)
    async with peer_read, peer_send, mcp_loader.ClientSession(receive, send) as session:
        tasks = []
        ids = []
        for _ in range(3):
            tasks.append(asyncio.create_task(session.send_ping()))
            ids.append((await asyncio.wait_for(peer_read.receive(), 1)).message.root.id)
        connection.session = session
        # A response POST to a peer-initiated ping can share an ID with our outstanding request.
        for frame in ({"id": ids[1], "result": {}}, {"id": ids[1], "error": {"code": -32600, "message": "bad"}},
                      {"id": ids[0], "method": "ping"}):
            request = httpx.Request("POST", connection.url, json={"jsonrpc": "2.0", **frame},
                                    headers={"mcp-session-id": "fixture-session"})
            await hooks[0](httpx.Response(404, request=request))
        for request_id, code, message in [(ids[0], 32600, "Session terminated"),
                                          (ids[1], types.CONNECTION_CLOSED, "Connection closed")]:
            error = types.JSONRPCError(jsonrpc="2.0", id=request_id,
                                       error=types.ErrorData(code=code, message=message, data=error_data))
            await peer_send.send(SessionMessage(types.JSONRPCMessage(error)))
        await peer_send.aclose()
        refused, replied, missing = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 1)
        assert isinstance(refused, mcp_loader.SessionRejected)
        assert type(replied) is mcp_loader.McpError and replied.error.data == error_data
        assert not mcp_loader._report_terminal_session_error("fixture", session, replied)
        assert isinstance(missing, anyio.ClosedResourceError) and not isinstance(missing, mcp_loader.RequestNotSent)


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
        "_mcp_auth_file": "", "_mcp_auth_token": "",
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
    assert await conn.connect()
    try:
        with monkeypatch.context() as stalled_close:
            stalled_close.setattr(mcp_loader, "_MCP_CONNECTION_CLOSE_TIMEOUT", 0.02)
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


@pytest.mark.parametrize("edge", ["before_loss", "during_teardown", "after_loss", "manual_during_teardown",
                                   "manual_and_online_during_teardown", "manual_disable_during_teardown"])
async def test_network_restore_recovers_only_the_lost_remote_once(sdk_connection, monkeypatch, edge):
    conn, state = sdk_connection
    conn.connection_type, conn.url = "streamable_http", "https://remote.example/mcp"
    monkeypatch.setattr(mcp_loader.MCPServerConnection, "_connect_streamable_http",
                        mcp_loader.MCPServerConnection._connect_stdio)
    definition = ResolvedMcpServer(conn.name, {"type": conn.connection_type, "url": conn.url},
                                   "user", "test", None, None, "fixture.json", "configured")
    for key, value in {
        "_mcp_connections": [conn], "_mcp_server_definitions": {conn.name: definition}, "_mcp_status": {},
        "_mcp_reconnect_locks": {}, "_mcp_connection_epochs": {}, "_mcp_interrupted_remotes": {},
        "_mcp_recovery_jobs": set(), "_mcp_network_online": None, "_mcp_network_epoch": 0, "_mcp_config_path": None,
    }.items():
        monkeypatch.setattr(mcp_loader, key, value)
    catalog = MCPToolCatalog()
    monkeypatch.setattr(mcp_loader, "get_mcp_tool_catalog", lambda: catalog)
    lost = state.transport_failure = asyncio.Event()
    restored = asyncio.Event()
    assert await conn.connect()
    mcp_loader._replace_server_catalog(conn)
    mcp_loader._record_status(conn.name, "connected")
    owner = state.owners[0]
    closing, release = asyncio.Event(), asyncio.Event()
    close = conn._close_owned_connection

    async def slow_close():
        # A real transport may still be unwinding its cancelled SDK scopes.
        with anyio.CancelScope(shield=True):
            closing.set()
            await release.wait()
        await close()

    during_teardown = edge.endswith("during_teardown")
    manual_retry = None
    if during_teardown:
        monkeypatch.setattr(conn, "_close_owned_connection", slow_close)
    try:
        await mcp_loader.update_mcp_network_state(False, restored.set)
        if edge == "before_loss":
            assert await mcp_loader.update_mcp_network_state(True, restored.set) == 0
            assert len(state.owners) == 1
        state.transport_failure = None
        lost.set()
        if during_teardown:
            await asyncio.wait_for(closing.wait(), 2)
            assert conn._close_requested.is_set() and not owner.done()
            if edge.startswith("manual"):
                assert mcp_loader._mcp_status[conn.name].state == "connected"
                manual_retry = asyncio.create_task(mcp_loader.prepare_mcp_app_connection(
                    conn.name, frozenset, restored.set, retry_connection=True,
                ))
                await asyncio.sleep(0)
                assert not manual_retry.done()
            if edge == "manual_disable_during_teardown":
                from dataclasses import replace

                mcp_loader._mcp_server_definitions[conn.name] = replace(
                    definition, config={**definition.config, "disabled": True},
                )
                release.set()
                with pytest.raises(mcp_apps.McpAppError, match="APP_CONNECTOR_DISABLED"):
                    await asyncio.wait_for(manual_retry, 2)
                assert len(state.owners) == 1 and not state.calls
                return
            if edge != "manual_during_teardown":
                assert await mcp_loader.update_mcp_network_state(True, restored.set) == 0
            release.set()
            if manual_retry is not None:
                assert await asyncio.wait_for(manual_retry, 2)
        await asyncio.wait_for(asyncio.shield(owner), 2)
        if edge == "after_loss":
            assert mcp_loader._mcp_status[conn.name].state == "failed"
            await asyncio.gather(
                mcp_loader.update_mcp_network_state(True, restored.set),
                mcp_loader.update_mcp_network_state(True, restored.set),
                mcp_loader.prepare_mcp_app_connection(conn.name, frozenset, restored.set, retry_connection=True),
            )
        await asyncio.wait_for(restored.wait(), 2)
        assert await mcp_loader.update_mcp_network_state(True, restored.set) == 0
        assert len(state.owners) == 2
        assert mcp_loader._mcp_status[conn.name].state == "connected"
        assert not state.calls
        assert not mcp_loader._mcp_interrupted_remotes
    finally:
        release.set()
        if manual_retry is not None:
            await asyncio.gather(manual_retry, return_exceptions=True)
        for connection in mcp_loader._mcp_connections:
            await connection.disconnect()


@pytest.mark.parametrize("online", ["manual", "before-loss", "during-teardown", "offline-again"])
async def test_recovery_uses_the_auth_status_from_the_finished_owner(sdk_connection, monkeypatch, online):
    conn, state = sdk_connection
    conn.connection_type, conn.url = "streamable_http", "https://remote.example/mcp"
    monkeypatch.setattr(mcp_loader.MCPServerConnection, "_connect_streamable_http",
                        mcp_loader.MCPServerConnection._connect_stdio)
    definition = ResolvedMcpServer(conn.name, {"url": conn.url}, "user", "x", None, None, "fixture", "source")
    for attr, value in {
        "_mcp_connections": [conn], "_mcp_status": {}, "_mcp_connection_epochs": {},
        "_mcp_server_definitions": {conn.name: definition}, "_mcp_config_path": None, "_mcp_reconnect_locks": {},
        "_mcp_interrupted_remotes": {}, "_mcp_recovery_jobs": set(), "_mcp_network_online": False, "_mcp_network_epoch": 0,
    }.items():
        monkeypatch.setattr(mcp_loader, attr, value)
    catalog = MCPToolCatalog()
    monkeypatch.setattr(mcp_loader, "get_mcp_tool_catalog", lambda: catalog)
    assert await conn.connect()
    mcp_loader._replace_server_catalog(conn)
    mcp_loader._record_status(conn.name, "connected")
    entered, release = asyncio.Event(), asyncio.Event()
    close = conn._close_owned_connection

    async def concurrent_auth_failure():
        entered.set()
        await release.wait()
        await close()
        request = httpx.Request("POST", conn.url)
        httpx.Response(403, request=request).raise_for_status()

    monkeypatch.setattr(conn, "_close_owned_connection", concurrent_auth_failure)
    notices = []
    def notify():
        notices.append(mcp_loader._mcp_status[conn.name].auth_status)

    network = None
    if online == "before-loss":
        assert await mcp_loader.update_mcp_network_state(True, notify) == 0
    conn._invalidate_session("HTTP session rejected")
    manual = asyncio.create_task(mcp_loader.prepare_mcp_app_connection(conn.name, frozenset, None, retry_connection=True))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert not manual.done()
        if online in {"during-teardown", "offline-again"}:
            network = asyncio.create_task(mcp_loader.update_mcp_network_state(True, notify))
            await asyncio.sleep(0)
            assert not network.done()
            if online == "offline-again":
                assert await mcp_loader.update_mcp_network_state(False, notify) == 0
        release.set()
        with pytest.raises(mcp_apps.McpAppError, match="APP_AUTH_REQUIRED"):
            await asyncio.wait_for(manual, 2)
        await asyncio.gather(*mcp_loader._mcp_recovery_jobs)
        if network is not None:
            assert await network == 0
        assert notices == ([] if online == "manual" else [403])
        assert mcp_loader._mcp_status[conn.name].auth_status == 403
        assert not mcp_loader._mcp_interrupted_remotes and len(state.owners) == 1
    finally:
        release.set()
        await asyncio.gather(manual, return_exceptions=True)
        if network is not None:
            await asyncio.gather(network, return_exceptions=True)
        for connection in mcp_loader._mcp_connections:
            await connection.disconnect()


@pytest.mark.parametrize("mode", ["dns", "tcp", "connect-timeout", "unreachable", "auth", "offline", "disable", "manual"])
async def test_online_recovery_waits_for_connectivity_and_respects_later_changes(monkeypatch, mode):
    name, uri = "network-fixture", "ui://network-fixture/card"
    definition = ResolvedMcpServer(name, {"type": "streamable_http", "url": "https://fixture.invalid/mcp"},
                                   "user", "fixture", None, None, "fixture", "same")
    for attr, value in {
        "_mcp_connections": [], "_mcp_server_definitions": {name: definition}, "_mcp_status": {},
        "_mcp_reconnect_locks": {}, "_mcp_connection_epochs": {}, "_mcp_interrupted_remotes": {},
        "_mcp_recovery_jobs": set(), "_mcp_network_online": False, "_mcp_network_epoch": 0, "_mcp_config_path": None,
        "_mcp_retiring_connections": {}, "_MCP_NETWORK_RECOVERY_DELAYS": (0, .02, .02),
    }.items():
        monkeypatch.setattr(mcp_loader, attr, value, raising=False)
    catalog = MCPToolCatalog()
    monkeypatch.setattr(mcp_loader, "get_mcp_tool_catalog", lambda: catalog)
    monkeypatch.setattr(mcp_apps, "_host_enabled", True)
    handshakes, calls, notices = [], [], []
    expired, ready = False, False
    failed = asyncio.Event()

    async def handle(request):
        if request.method != "POST":
            return httpx.Response(405)
        msg = json.loads(request.content)
        method = msg["method"]
        if expired and request.headers.get("mcp-session-id") == "session-1":
            return httpx.Response(404)
        if method == "initialize":
            handshakes.append(method)
            if expired and not ready and (mode == "unreachable" or len(handshakes) < 4):
                if mode == "auth":
                    return httpx.Response(403)
                if mode == "dns":
                    raise socket.gaierror(socket.EAI_NONAME, "DNS not ready")
                failure = httpx.ConnectTimeout if mode == "connect-timeout" else httpx.ConnectError
                raise failure("Connection not ready", request=request)
            result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}, "resources": {}},
                      "serverInfo": {"name": name, "version": "1"}}
        elif method == "tools/list":
            result = {"tools": [{"name": "generate", "inputSchema": {"type": "object"},
                                 "_meta": {"ui": {"resourceUri": uri}}}]}
        elif method == "tools/call":
            calls.append(method)
            result = {"content": [{"type": "text", "text": "saved result"}]}
        elif method == "resources/read":
            result = {"contents": [{"uri": uri, "mimeType": mcp_apps.UI_MIME_TYPE, "text": "<p>Saved card</p>",
                                   "_meta": {"ui": {}}}]}
        else:
            return httpx.Response(202)
        return httpx.Response(200, headers={"mcp-session-id": f"session-{len(handshakes)}"},
                              json={"jsonrpc": "2.0", "id": msg["id"], "result": result})

    def client(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(mcp_loader, "_mcp_http_client_options", lambda _: {"httpx_client_factory": client})
    async def page():
        binding = mcp_loader.current_mcp_app_binding(name, frozenset)
        return await mcp_loader.read_mcp_app_resource(name, uri, server_identity=binding.server_identity,
                    generation=binding.generation, allowed_connector_ids=frozenset, saved_ui_uri=uri)

    def notify():
        state = mcp_loader._mcp_status[name].state
        notices.append(state)
        if state == "failed":
            failed.set()

    assert (await mcp_loader.reconnect_mcp_server(name))["success"]
    original, = mcp_loader._mcp_connections
    recovery = None
    try:
        assert (await original.tools[0].execute()).success
        expired = True
        with pytest.raises(mcp_apps.McpAppError, match="APP_SERVER_UNAVAILABLE"):
            await page()
        recovery = asyncio.create_task(mcp_loader.update_mcp_network_state(True, notify))
        await asyncio.wait_for(failed.wait(), 2)
        if mode == "offline":
            assert await mcp_loader.update_mcp_network_state(False, notify) == 0
        elif mode == "disable":
            assert (await mcp_loader.disconnect_mcp_server(name))["success"]
        elif mode == "manual":
            ready = True
            assert await mcp_loader.prepare_mcp_app_connection(name, frozenset, None, retry_connection=True)
        restored = mode in {"dns", "tcp", "connect-timeout"}
        assert await asyncio.wait_for(recovery, 3) == int(restored)
        assert len(handshakes) == (4 if restored or mode == "unreachable" else 3 if mode == "manual" else 2)
        if restored or mode == "manual":
            assert (await page())["contents"][0]["text"] == "<p>Saved card</p>"
        if restored:
            assert notices == ["failed", "failed", "connected"]
        assert calls == ["tools/call"]
    finally:
        if recovery is not None:
            recovery.cancel()
            await asyncio.gather(recovery, return_exceptions=True)
        for connection in mcp_loader._mcp_connections:
            await connection.disconnect()


async def test_latest_online_edge_survives_a_previous_handshake(monkeypatch):
    name = "flapping-remote"
    definition = ResolvedMcpServer(name, {"url": "https://remote.example/mcp"}, "user",
                                   "fixture", None, None, "fixture.json", "same-config")
    for attr, value in {
        "_mcp_server_definitions": {name: definition}, "_mcp_config_path": None, "_mcp_connections": [],
        "_mcp_reconnect_locks": {}, "_mcp_status": {}, "_mcp_network_online": None, "_mcp_network_epoch": 0,
        "_mcp_recovery_jobs": set(), "_mcp_interrupted_remotes": {name: definition.fingerprint},
    }.items():
        monkeypatch.setattr(mcp_loader, attr, value)
    mcp_loader._record_status(name, "failed")
    started, release = asyncio.Event(), asyncio.Event()
    attempts = []

    async def handshake(server):
        attempts.append(server)
        mcp_loader._record_status(server, "connecting")
        if len(attempts) == 1:
            started.set()
            await release.wait()
            mcp_loader._record_status(server, "failed")
            return {"success": False}
        mcp_loader._record_status(server, "connected")
        return {"success": True}

    monkeypatch.setattr(mcp_loader, "_reconnect_mcp_server_locked", handshake)
    changes = []
    async def edge(online, *, initial=False):
        return await mcp_loader.update_mcp_network_state(online, lambda: changes.append(name), initial=initial)

    assert await edge(True, initial=True) == 0
    assert not attempts
    await edge(False)
    old = asyncio.create_task(edge(True))
    try:
        await asyncio.wait_for(started.wait(), 2)
        await edge(False)
        # The replacement preload is already online and missed the event.
        latest = asyncio.create_task(edge(True, initial=True))
        await asyncio.sleep(0)
        assert len(attempts) == 1
        assert await edge(True) == 0
    finally:
        release.set()
        await old
    assert await latest == 1
    assert attempts == [name, name]
    assert changes == [name, name]


@pytest.mark.parametrize("loss", ["sse-eof", "sse-read-error", "expired-resource", "expired-tool", "stateless-404"])
@pytest.mark.parametrize("manual", [True, False], ids=["manual", "online"])
async def test_sdk_recovery_distinguishes_session_loss_from_missing_resources(monkeypatch, loss, manual):
    name, uri = "transport-fixture", "ui://transport-fixture/card.html"
    is_sse = loss.startswith("sse")
    transport = "sse" if is_sse else "streamable_http"
    definition = ResolvedMcpServer(name, {"type": transport, "url": "https://remote.example/mcp"},
                                   "user", "fixture", None, None, "fixture.json", "configured")
    for attr, value in {
        "_mcp_config_path": None, "_mcp_server_definitions": {name: definition}, "_mcp_connections": [],
        "_mcp_reconnect_locks": {}, "_mcp_connection_epochs": {}, "_mcp_status": {}, "_mcp_recovery_jobs": set(),
        "_mcp_interrupted_remotes": {}, "_mcp_network_online": False, "_mcp_network_epoch": 0,
    }.items():
        monkeypatch.setattr(mcp_loader, attr, value)
    catalog = MCPToolCatalog()
    monkeypatch.setattr(mcp_loader, "get_mcp_tool_catalog", lambda: catalog)
    monkeypatch.setattr(mcp_apps, "_host_enabled", True)
    events = asyncio.Queue()
    handshakes, business_calls = [], []
    expired = False
    hold_remaining = 0
    posted, release_requests = asyncio.Event(), asyncio.Event()

    class Events(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"event: endpoint\ndata: /messages\n\n"
            while True:
                event = await events.get()
                if event is None:
                    return
                if isinstance(event, Exception):
                    raise event
                yield f"event: message\ndata: {json.dumps(event)}\n\n".encode()

    async def handle(request):
        nonlocal hold_remaining
        if request.method == "GET" and is_sse:
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Events())
        if request.method != "POST":
            return httpx.Response(405)
        msg = json.loads(request.content)
        method = msg["method"]
        headers = {}
        if method == "tools/call":
            business_calls.append(msg["params"]["name"])
        if hold_remaining and method in {"resources/read", "tools/call"}:
            hold_remaining -= 1
            if not hold_remaining:
                posted.set()
            if is_sse:
                return httpx.Response(202)  # The replies would arrive on the SSE stream.
            await release_requests.wait()
        if expired and (request.headers.get("mcp-session-id") == "session-1" or loss == "stateless-404"):
            return httpx.Response(404)
        if method == "initialize":
            handshakes.append(method)
            if loss != "stateless-404":
                headers = {"mcp-session-id": f"session-{len(handshakes)}"}
            result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}, "resources": {}},
                      "serverInfo": {"name": name, "version": "1"}}
        elif method.startswith("notifications/"):
            return httpx.Response(202)
        elif method == "tools/list":
            result = {"tools": [{"name": "generate", "inputSchema": {"type": "object"},
                                 "_meta": {"ui": {"resourceUri": uri}}}]}
        elif method == "tools/call":
            result = {"content": [{"type": "text", "text": "generated"}]}
        else:
            assert method == "resources/read"
            result = {"contents": [{"uri": uri, "mimeType": mcp_apps.UI_MIME_TYPE, "text": "<p>Card</p>",
                                    "_meta": {"ui": {}}}]}
        response = {"jsonrpc": "2.0", "id": msg["id"], "result": result}
        if method == "resources/read" and msg["params"]["uri"] != uri:
            message = "Connection closed" if msg["params"]["uri"].endswith("/downstream") else "Session terminated"
            response = {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32000, "message": message}}
        if is_sse:
            await events.put(response)
            return httpx.Response(202)
        return httpx.Response(200, headers=headers, json=response)

    def client(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(mcp_loader, "_mcp_http_client_options", lambda _: {"httpx_client_factory": client})

    async def page(resource_uri=uri):
        binding = mcp_loader.current_mcp_app_binding(name, frozenset)
        response = await mcp_loader.read_mcp_app_resource(
            name, resource_uri, server_identity=binding.server_identity, generation=binding.generation,
            allowed_connector_ids=frozenset, saved_ui_uri=resource_uri,
        )
        return response["contents"][0]["text"]

    assert (await mcp_loader.reconnect_mcp_server(name))["success"]
    original, = mcp_loader._mcp_connections
    pending = []
    try:
        assert (await original.tools[0].execute()).success
        for suffix in ("/downstream", "/expired-backend"):
            with pytest.raises(mcp_loader.McpError):
                await page(uri + suffix)
            assert mcp_loader._mcp_status[name].state == "connected"
            assert len(handshakes) == 1
        assert await page() == "<p>Card</p>"
        if loss != "stateless-404":
            hold_remaining = 5
            pending = [asyncio.create_task(page()) for _ in range(3)]
            pending.append(asyncio.create_task(original.tools[0].execute()))
            cancelled = asyncio.create_task(page())
            pending.append(cancelled)
            await asyncio.wait_for(posted.wait(), 2)
            async def cancel_on_loss():
                await original._close_requested.wait()
                return cancelled.cancel()
            cancellation = asyncio.create_task(cancel_on_loss())
        if is_sse:
            await events.put(None if loss == "sse-eof" else httpx.ReadError("fixture stream ended"))
            await asyncio.wait_for(asyncio.shield(original._connection_task), 2)
        else:
            expired = True
            if loss == "stateless-404":
                with pytest.raises(mcp_loader.McpError):
                    await page()
                assert mcp_loader._mcp_status[name].state == "connected"
                await mcp_loader.prepare_mcp_app_connection(name, frozenset, None, retry_connection=manual)
                assert len(handshakes) == 1
                return
            elif loss == "expired-resource":
                with pytest.raises(mcp_apps.McpAppError, match="APP_SERVER_UNAVAILABLE"):
                    await page()
            else:
                # The peer rejected this tools/call's own POST with an expired session.
                with mcp_apps.capture_raw_app_result(lambda _: None):
                    with pytest.raises(mcp_apps.McpAppError, match="APP_SERVER_UNAVAILABLE"):
                        await original.tools[0].execute()
        assert mcp_loader._mcp_status[name].state == "failed"
        results = await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), 2)
        assert all(isinstance(error, mcp_apps.McpAppError) and error.code == "APP_SERVER_UNAVAILABLE"
                   for error in results[:3])
        assert not results[3].success
        assert await cancellation
        assert isinstance(results[4], asyncio.CancelledError)
        if manual:
            await mcp_loader.prepare_mcp_app_connection(name, frozenset, None, retry_connection=True)
        else:
            assert await mcp_loader.update_mcp_network_state(True, lambda: None) == 1
        assert await page() == "<p>Card</p>"
        assert len(handshakes) == 2
        assert business_calls == ["generate"] * (3 if loss == "expired-tool" else 2)
    finally:
        release_requests.set()
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        for conn in mcp_loader._mcp_connections:
            await conn.disconnect()


@pytest.mark.parametrize("case", ["initial_failure", "disabled", "reauthorized_config", "auth", "removed"])
async def test_network_restore_skips_ineligible_sources(monkeypatch, case):
    name = "remote"
    definition = ResolvedMcpServer(name, {"url": "https://example.test/mcp", "disabled": case == "disabled"},
                                   "user", "test", None, None, "fixture.json", "current")
    monkeypatch.setattr(mcp_loader, "_mcp_server_definitions", {} if case == "removed" else {name: definition})
    monkeypatch.setattr(mcp_loader, "_mcp_connections", [])
    monkeypatch.setattr(mcp_loader, "_mcp_config_path", None)
    monkeypatch.setattr(mcp_loader, "_mcp_status", {})
    monkeypatch.setattr(mcp_loader, "_mcp_reconnect_locks", {})
    monkeypatch.setattr(mcp_loader, "_mcp_network_online", False)
    monkeypatch.setattr(mcp_loader, "_mcp_network_epoch", 0)
    interrupted = {} if case == "initial_failure" else {name: "old" if case == "reauthorized_config" else "current"}
    monkeypatch.setattr(mcp_loader, "_mcp_interrupted_remotes", interrupted)
    mcp_loader._record_status(name, "failed", auth_status=401 if case == "auth" else None)
    attempts = []

    async def unexpected_attempt(target):
        attempts.append(target)
        return {"success": False}

    monkeypatch.setattr(mcp_loader, "_reconnect_mcp_server_locked", unexpected_attempt)
    assert await mcp_loader.update_mcp_network_state(True, lambda: None) == 0
    assert not attempts


@pytest.mark.parametrize(("transport", "url"), [
    ("stdio", None), ("stdio_http", None), ("streamable_http", "http://127.0.0.2/mcp"),
    ("sse", "http://[::1]/sse"), ("http", "http://service.localhost/mcp"),
    ("http", "http://127.1/mcp"), ("http", "http://2130706433/mcp"),
    ("http", "http://0x7f000001/mcp"), ("http", "http://0/mcp"),
])
def test_network_restore_excludes_local_transports(transport, url):
    assert not mcp_loader.MCPServerConnection("local", transport, url=url).is_remote_http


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


@pytest.fixture
def recovery_transport(sdk_connection, monkeypatch):
    conn, state = sdk_connection
    conn.connection_type, conn.url = "streamable_http", "https://remote.example/mcp"
    monkeypatch.setattr(mcp_loader.MCPServerConnection, "_connect_streamable_http",
                        mcp_loader.MCPServerConnection._connect_stdio)
    definition = ResolvedMcpServer(conn.name, {"url": conn.url}, "user", "test", None, None, "fixture", "v1")
    for attr, value in {
        "_mcp_connections": [], "_mcp_server_definitions": {conn.name: definition}, "_mcp_status": {},
        "_mcp_reconnect_locks": {}, "_mcp_connection_epochs": {}, "_mcp_interrupted_remotes": {},
        "_mcp_recovery_jobs": set(), "_mcp_network_online": False, "_mcp_network_epoch": 0, "_mcp_config_path": None,
        "_mcp_source_overrides": {}, "_mcp_credential_targets": {}, "_mcp_initial_connections": {},
        "_mcp_initial_connections_ready": None, "_mcp_sources": (), "_cua_service": None,
        "_mcp_retiring_connections": {},
    }.items():
        monkeypatch.setattr(mcp_loader, attr, value)
    catalog = MCPToolCatalog()
    monkeypatch.setattr(mcp_loader, "get_mcp_tool_catalog", lambda: catalog)
    return conn, state, definition, catalog


async def test_network_recovery_reports_failure_when_old_transport_cleanup_times_out(recovery_transport, monkeypatch):
    conn, state, _, _ = recovery_transport
    mcp_loader._mcp_connections.append(conn)
    assert await conn.connect()
    mcp_loader._replace_server_catalog(conn)
    mcp_loader._record_status(conn.name, "connected")
    owner = conn._connection_task
    state.closing, state.release_close = asyncio.Event(), asyncio.Event()
    notices = []

    def notify():
        notices.append(mcp_loader._mcp_status[conn.name].state)

    try:
        with monkeypatch.context() as stalled_close:
            stalled_close.setattr(mcp_loader, "_MCP_CONNECTION_CLOSE_TIMEOUT", .05)
            conn._invalidate_session("MCP HTTP stream closed")
            await asyncio.wait_for(state.closing.wait(), 2)
            assert await mcp_loader.update_mcp_network_state(True, notify) == 0
            assert notices == ["failed"]
            assert not owner.done()
        state.release_close.set()
        await asyncio.wait_for(asyncio.shield(owner), 2)
        assert await mcp_loader.update_mcp_network_state(True, notify) == 0
        assert notices == ["failed"]
        assert len(state.owners) == 1 and not state.calls
    finally:
        state.release_close.set()
        await mcp_loader.cleanup_mcp_connections()


@pytest.mark.parametrize("operation", ["network-reconnect", "disable", "remove"])
async def test_shutdown_joins_the_old_transport(recovery_transport, monkeypatch, operation):
    conn, state, definition, catalog = recovery_transport
    mcp_loader._mcp_connections.append(conn)
    assert await conn.connect()
    mcp_loader._replace_server_catalog(conn)
    owner = conn._connection_task
    state.closing, state.release_close = asyncio.Event(), asyncio.Event()
    closing_for_retry, closing_for_shutdown = asyncio.Event(), asyncio.Event()
    disconnect = conn.disconnect

    async def join_owner():
        if asyncio.current_task() is shutdown:
            closing_for_shutdown.set()
        else:
            closing_for_retry.set()
        await disconnect()

    monkeypatch.setattr(conn, "disconnect", join_owner)
    if operation == "network-reconnect":
        conn._invalidate_session("test transport lost")
        await asyncio.wait_for(state.closing.wait(), 2)
        retry = asyncio.create_task(mcp_loader.update_mcp_network_state(True, lambda: None))
    else:
        from dataclasses import replace

        disk = {} if operation == "remove" else {
            conn.name: replace(definition, config={**definition.config, "disabled": True}),
        }
        monkeypatch.setattr(mcp_loader, "_mcp_config_path", "fixture.json")
        monkeypatch.setattr(mcp_loader, "_read_registered_servers", lambda _: disk)
        retry = asyncio.create_task(mcp_loader.reconnect_mcp_server(conn.name, retry_if=lambda _: True))
    shutdown = None
    try:
        if operation == "network-reconnect":
            async def recovery_started():
                while not mcp_loader._mcp_recovery_jobs:
                    await asyncio.sleep(0)

            await asyncio.wait_for(recovery_started(), 2)
            assert not retry.done()
        else:
            await asyncio.wait_for(closing_for_retry.wait(), 2)
            await asyncio.wait_for(state.closing.wait(), 2)
            assert conn not in mcp_loader._mcp_connections and not catalog.snapshot()
            assert not mcp_loader.get_all_mcp_tools()
            retry.cancel()
            with pytest.raises(asyncio.CancelledError):
                await retry
        shutdown = asyncio.create_task(mcp_loader.cleanup_mcp_connections())
        await asyncio.wait_for(closing_for_shutdown.wait(), 2)
        assert not shutdown.done() and not owner.done()
        assert not mcp_loader.get_all_mcp_tools()
    finally:
        state.release_close.set()
        await asyncio.gather(retry, owner, return_exceptions=True)
        if shutdown is not None:
            await shutdown
    assert owner.done() and not mcp_loader._mcp_retiring_connections
    assert not mcp_loader._mcp_connections and not mcp_loader._mcp_recovery_jobs
    assert not mcp_loader._mcp_status and not mcp_loader._mcp_server_definitions


async def test_shutdown_joins_the_unpublished_handshake_after_a_card_times_out(recovery_transport, monkeypatch):
    conn, state, _, catalog = recovery_transport
    monkeypatch.setattr(mcp_loader, "_build_connection", lambda _: conn)
    mcp_loader._record_status(conn.name, "failed")
    state.stall = asyncio.Event()
    card = asyncio.create_task(mcp_loader.prepare_mcp_app_connection(conn.name, frozenset, None, retry_connection=True))
    try:
        await asyncio.wait_for(state.stall.wait(), 2)
        owner = conn._connection_task
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(card, 0)
        assert not owner.done() and not mcp_loader._mcp_connections
        await asyncio.wait_for(mcp_loader.cleanup_mcp_connections(), 2)
        assert owner.done() and state.transports == 0
        assert not mcp_loader._mcp_recovery_jobs and not catalog.snapshot()
    finally:
        card.cancel()
        await asyncio.gather(card, return_exceptions=True)
        if conn._connection_task is not None and not conn._connection_task.done():
            conn._connection_task.cancel()
            await conn.disconnect()


async def test_card_can_retry_after_cancelled_handshake_finishes_closing(recovery_transport, monkeypatch):
    conn, state, _, _ = recovery_transport
    monkeypatch.setattr(mcp_loader, "_build_connection", lambda _: conn)
    state.stall, state.closing, state.release_close = asyncio.Event(), asyncio.Event(), asyncio.Event()
    try:
        # Only the deliberately blocked startup needs the short close budget.
        # Normal reconnect/shutdown must use the production cleanup deadline.
        with monkeypatch.context() as startup:
            startup.setattr(mcp_loader, "_MCP_CONNECTION_CLOSE_TIMEOUT", .05)
            attempt = asyncio.create_task(mcp_loader.reconnect_mcp_server(conn.name))
            await asyncio.wait_for(state.stall.wait(), 2)
            owner = conn._connection_task
            attempt.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(attempt, 2)
            assert not owner.done()
        state.release_close.set()
        await asyncio.wait_for(asyncio.shield(owner), 2)
        state.stall = None
        assert await mcp_loader.prepare_mcp_app_connection(conn.name, frozenset, None, retry_connection=True)
        assert state.transports == 1
    finally:
        state.release_close.set()
        await mcp_loader.cleanup_mcp_connections()

    assert state.transports == 0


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
        "_mcp_auth_file": "", "_mcp_auth_token": "",
        "_mcp_server_definitions": {conn.name: definition},
    }.items():
        monkeypatch.setattr(mcp_loader, name, value)
    monkeypatch.setattr(mcp_loader, "get_mcp_tool_catalog", lambda: catalog)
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
        config.write_text(json.dumps({"mcpServers": {conn.name: definition.config}}), encoding="utf-8")
        monkeypatch.setenv("BOX_AGENT_USER_MCP_CONFIG_PATH", str(config))
        assert await mcp_loader.load_mcp_tools_async(str(config)) == []
    else:
        assert (await mcp_loader.reconnect_mcp_server(conn.name))["success"] is False
    assert mcp_loader._mcp_connections == []
    assert mcp_loader._mcp_status[conn.name].state == "failed"
    assert not catalog.snapshot()
    await conn.disconnect()


async def test_background_session_delete_keeps_session_cookies_and_reports_rejection(monkeypatch, capsys):
    """The background DELETE carries cookies from initialize, like the original client."""
    peer = _session_peer("tools/list")
    peer.delete_stall = False
    peer.delete_status = 401
    monkeypatch.setattr(mcp_loader, "_mcp_http_client_options", peer.options)
    conn = mcp_loader.MCPServerConnection("fixture", "streamable_http", url="https://fixture.invalid/mcp",
                                          connect_timeout=0.2)
    try:
        assert not await asyncio.wait_for(conn.connect(), 5)
        await asyncio.wait_for(peer.deleted.wait(), 5)
        await asyncio.wait_for(asyncio.gather(*mcp_loader._mcp_session_delete_jobs), 5)
        assert peer.delete_cookies == ["affinity=node-7"]
        line = next(l for l in capsys.readouterr().err.splitlines() if "session-delete:" in l)
        assert line == "[mcp] session-delete:unexpected-status status=401"
    finally:
        peer.release.set()
        await conn.disconnect()


async def test_schedule_tools_are_turn_local_and_blocked_before_transport(sdk_connection):
    from collections import OrderedDict

    from box_agent.tools.engine.preparation import prepare_tools
    from box_agent.tools.mcp_tool_search import MCPToolExposureManager, ToolSearchTool
    from box_agent.tools.schedule_policy import scheduled_turn

    _, state = sdk_connection
    names = ["create_schedule", "update_schedule", "set_schedule_enabled", "run_schedule",
             "delete_schedule", "list_schedules", "list_schedule_runs", "clone_schedule"]

    @state.server.list_tools()
    async def tools():
        return [types.Tool(name=name, inputSchema={"type": "object"}) for name in names]

    def connection(owner, name):
        return mcp_loader._build_connection(ResolvedMcpServer(
            name=name, config={"command": "unused", "alwaysLoad": True}, owner=owner,
            config_id=name, connector_id=None, connector_name=None, source_path="", fingerprint="test",
        ))

    conn = connection("system", "schedule")
    other = connection("system", "calendar")
    user = connection("user", "schedule")
    try:
        for server in (conn, other, user):
            assert await asyncio.wait_for(server.connect(), 5)
        catalog = MCPToolCatalog()
        catalog.replace_server("schedule", conn.tools)
        active = OrderedDict()
        exposure = MCPToolExposureManager(catalog, active)
        search = ToolSearchTool(catalog, active)
        cached = exposure.prepare_tools([])
        assert len(cached.tools) == len(names)
        assert (await search.execute(tool_names=["run_schedule", "clone_schedule"])).success
        with scheduled_turn(True):
            assert not exposure.prepare_tools([]).tools
            assert not prepare_tools(conn.tools).targets
            matches = await search.execute(tool_names=["run_schedule", "clone_schedule"])
            assert not json.loads(matches.content).get("activated")
            for tool in cached.tools:
                assert exposure.validate_call(tool.name, tool.mcp_generation, tool)
                result = await asyncio.wait_for(tool.invoke({}), 3)
                assert not result.success and "SCHEDULE_TOOL_UNAVAILABLE" in result.error
            assert not state.calls
            for server in (other, user):
                assert len(prepare_tools(server.tools).targets) == len(names)
                assert (await asyncio.wait_for(server.tools[0].invoke({}), 3)).success
        assert len(exposure.prepare_tools([]).tools) == len(names)
        exposure.enable_stable_prefix(search)
        prepare_tools([search], tool_exposure=exposure)
        assert "run_schedule" in str(exposure.pending_bootstrap_descriptions())
        with scheduled_turn(True):
            assert "run_schedule" not in str(exposure.pending_bootstrap_descriptions())
            assert not exposure.is_discoverable(conn.tools[0])
        exposure.ack_bootstrap_descriptions(exposure.pending_bootstrap_descriptions())
        previous = prepare_tools([search], tool_exposure=exposure)
        assert len(previous.route_refs) == len(names)
        with scheduled_turn(True):
            assert not prepare_tools([search], tool_exposure=exposure).route_refs
            assert all(previous.validate_routed_call(name) for name in previous.route_refs.values())
        assert prepare_tools([search], tool_exposure=exposure).route_refs == previous.route_refs
        assert (await asyncio.wait_for(conn.tools[0].invoke({}), 3)).success
        added = next(tool for tool in conn.tools if tool.remote_name == "clone_schedule")
        assert (await asyncio.wait_for(added.invoke({}), 3)).success
        assert state.calls == [("create_schedule", {})] * 3 + [("clone_schedule", {})]
    finally:
        for server in (conn, other, user):
            await server.disconnect()
