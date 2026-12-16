"""Per-session Playwright BrowserContext multiplexing in the MCP loader.

Covers: the mcp.json gate deciding whether ``playwright`` can be multiplexed,
the owned HTTP server process, ``MCPTool`` routing through a session lease,
and an end-to-end run against a fake Streamable-HTTP MCP server that reports
which server-side session handled each call.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import textwrap
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from box_agent.tools import mcp_loader
from box_agent.tools.browser_runtime_scope import (
    BrowserRuntimeCoordinator,
    reset_browser_host_binding,
    reset_browser_page_identity,
    release_browser_runtime,
    reset_browser_runtime_owner,
    reset_browser_session_key,
    set_browser_runtime_owner,
    set_browser_session_key,
    set_browser_host_binding,
    set_browser_page_identity,
)
from box_agent.tools.mcp_loader import (
    ManagedHttpServerProcess,
    MCPServerConnection,
    MCPTool,
    PlaywrightIsolationConfig,
    _effective_connection_type,
    playwright_multiplex_blocker,
)
from box_agent.tools.playwright_session_pool import BrowserSessionLimitError


def _pw(args: list[str]) -> dict:
    return {"command": "npx", "args": ["@playwright/mcp@latest", *args]}


async def test_alternate_window_process_preserves_launch_contract_and_cleans_up(monkeypatch):
    from unittest.mock import AsyncMock

    processes = []

    class Process:
        def __init__(self, **kwargs):
            self.running = True
            self.config = kwargs
            self.url = "http://127.0.0.1:1234/mcp"
            self.start = AsyncMock()
            self.stop = AsyncMock()
            processes.append(self)

    class Session:
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            pass
        async def initialize(self):
            pass
        async def list_tools(self):
            pass
        def __init__(self, *args):
            pass
        async def call_tool(self, *args, **kwargs):
            return SimpleNamespace(isError=False)

    monkeypatch.setattr(mcp_loader, "ManagedHttpServerProcess", Process)
    monkeypatch.setattr(mcp_loader, "ClientSession", Session)
    monkeypatch.setattr(mcp_loader, "_open_streamable_http", AsyncMock(return_value=(None, None)))
    conn = MCPServerConnection(
        "playwright", connection_type="stdio_http", command="electron",
        args=["bootstrap.js", "mcp.js", "--headless", "--isolated", "--executable-path", "chromium", "--timeout-navigation", "30000"],
        env={"ELECTRON_RUN_AS_NODE": "1", "PLAYWRIGHT_MCP_HEADLESS": "1"},
    )
    pool = conn._build_session_pool()
    try:
        assert (await pool.set_browser_mode("headed"))["browser_started"]
        process = processes[0]
        assert process.config["args"] == [a for a in conn.args if a != "--headless"]
        assert process.config["env"]["PLAYWRIGHT_MCP_HEADLESS"] == ""
        assert process.config["env"]["ELECTRON_RUN_AS_NODE"] == "1"
        assert "--headless" in conn.args
        assert conn.env["PLAYWRIGHT_MCP_HEADLESS"] == "1"
    finally:
        await pool.close_all(final=True)
    processes[0].stop.assert_awaited_once()


# ---------------------------------------------------------------------------
# mcp.json gate
# ---------------------------------------------------------------------------


def test_multiplex_allowed_for_isolated_stdio_playwright():
    assert playwright_multiplex_blocker("playwright", _pw(["--headless", "--isolated"])) is None


@pytest.mark.parametrize(
    ("name", "config", "fragment"),
    [
        ("browser-gateway", _pw(["--isolated"]), "not the playwright"),
        ("playwright", _pw(["--headless"]), "--isolated missing"),
        ("playwright", _pw(["--isolated", "--shared-browser-context"]), "--shared-browser-context"),
        ("playwright", _pw(["--isolated", "--user-data-dir", "/tmp/p"]), "--user-data-dir"),
        ("playwright", _pw(["--isolated", "--port", "8931"]), "--port"),
        ("playwright", _pw(["--isolated", "--port=8931"]), "--port"),
        ("playwright", _pw(["--isolated", "--user-data-dir=/tmp/profile"]), "--user-data-dir"),
        ("playwright", _pw(["--isolated", "--cdp-endpoint=http://localhost:9222"]), "--cdp-endpoint"),
        ("playwright", _pw(["--isolated", "--extension"]), "--extension"),
        ("playwright", _pw(["--isolated", "--config", "browser.json"]), "--config"),
        ("playwright", {"url": "http://localhost:8931/mcp"}, "URL-based"),
        ("playwright", {"args": ["--isolated"]}, "no command"),
    ],
)
def test_multiplex_blockers(name, config, fragment):
    reason = playwright_multiplex_blocker(name, config)
    assert reason is not None and fragment in reason


def test_multiplex_respects_config_switch():
    disabled = PlaywrightIsolationConfig(enabled=False)
    reason = playwright_multiplex_blocker("playwright", _pw(["--isolated"]), disabled)
    assert reason is not None and "playwright_per_session_context" in reason


@pytest.mark.parametrize("setting", ["SHARED_BROWSER_CONTEXT", "CDP_ENDPOINT", "CONFIG"])
def test_multiplex_rejects_environment_browser_overrides(setting):
    config = _pw(["--isolated"])
    key = f"PLAYWRIGHT_MCP_{setting}"
    config["env"] = {key: "configured"}
    assert key in playwright_multiplex_blocker("playwright", config)


async def test_multiplex_shutdown_stops_process_even_if_pool_close_is_cancelled():
    from unittest.mock import AsyncMock

    conn = MCPServerConnection("playwright", connection_type="stdio_http", command="node")
    conn.session_pool = SimpleNamespace(close_all=AsyncMock(side_effect=asyncio.CancelledError))
    process = SimpleNamespace(stop=AsyncMock())
    conn.server_process = process
    with pytest.raises(asyncio.CancelledError):
        await conn._shutdown_multiplexed_server()
    process.stop.assert_awaited_once()


def test_effective_connection_type_switches_playwright_to_stdio_http(monkeypatch):
    monkeypatch.setattr(
        mcp_loader, "_playwright_isolation_config", PlaywrightIsolationConfig(enabled=True)
    )
    assert _effective_connection_type("playwright", _pw(["--isolated"])) == "stdio_http"
    # Fallback keeps today's shared stdio behaviour.
    assert _effective_connection_type("playwright", _pw(["--headless"])) == "stdio"
    # Other servers are untouched.
    assert _effective_connection_type("browser-gateway", _pw(["--isolated"])) == "stdio"


def test_shipped_mcp_example_enables_playwright_multiplex():
    example = (
        Path(__file__).resolve().parents[1] / "box_agent" / "config" / "mcp-example.json"
    )
    playwright = json.loads(example.read_text(encoding="utf-8"))["mcpServers"]["playwright"]
    assert "--isolated" in playwright["args"]
    assert playwright_multiplex_blocker("playwright", playwright) is None


# ---------------------------------------------------------------------------
# MCPTool routing through a session lease
# ---------------------------------------------------------------------------


class _RecordingSession:
    def __init__(self, tag: str):
        self.tag = tag
        self.calls: list[tuple[str, dict]] = []

    async def call_tool(self, name, arguments):
        self.calls.append((name, dict(arguments)))
        return SimpleNamespace(content=[SimpleNamespace(text=self.tag)], isError=False)


def _make_tool(lease, remote_name="browser_navigate", timeout=1.0):
    return MCPTool(
        name=f"managed_{remote_name}",
        remote_name=remote_name,
        description="browser",
        parameters={"type": "object"},
        session=None,
        server_name="playwright",
        execute_timeout=timeout,
        session_lease=lease,
    )


def test_mcp_tool_requires_session_or_lease():
    with pytest.raises(ValueError):
        MCPTool(name="x", description="", parameters={}, session=None, server_name="s")


@pytest.mark.parametrize("leased", [False, True])
@pytest.mark.parametrize("binding", [None, "trusted-turn"])
async def test_browser_binding_is_host_owned_transport_metadata(leased, binding):
    session = _RecordingSession("ok")

    @asynccontextmanager
    async def lease():
        yield session

    tool = _make_tool(lease) if leased else MCPTool(
        name="managed_browser_navigate", remote_name="browser_navigate",
        description="", parameters={}, session=session, server_name="playwright",
    )
    arguments = {"url": "https://example.com", "_meta": {
        "box_agent_browser_binding": "model-forged", "json": True,
    }}
    token = set_browser_host_binding(binding)
    try:
        result = await tool.execute(**arguments)
    finally:
        reset_browser_host_binding(token)
    assert result.success
    expected_meta = {"json": True}
    if binding:
        expected_meta["box_agent_browser_binding"] = binding
    assert session.calls == [("browser_navigate", {
        "url": "https://example.com", "_meta": expected_meta,
    })]
    assert arguments["_meta"]["box_agent_browser_binding"] == "model-forged"
    assert "trusted-turn" not in result.content


@pytest.mark.parametrize("name, marked, always_closed, bound, expected_calls, succeeds", [
    ("browser_navigate", True, False, False, 2, True),
    ("browser_navigate", True, True, False, 2, False),
    ("browser_navigate", False, False, False, 1, False),
    ("browser_navigate", True, False, True, 1, False),
    ("browser_click", True, False, False, 1, False),
])
async def test_only_undispatched_navigation_may_start_on_a_new_desktop_page(
    name, marked, always_closed, bound, expected_calls, succeeds,
):
    class ClosedPage(_RecordingSession):
        async def call_tool(self, name, arguments):
            result = await super().call_tool(name, arguments)
            if len(self.calls) == 1 or always_closed:
                result.isError = True
                if marked:
                    result.structuredContent = {"raccoonNavigationNotStarted": True}
            return result

    session = ClosedPage("ELECTRON_BROWSER_CLOSED")

    @asynccontextmanager
    async def lease():
        yield session

    identity = {"pageId": "original"} if bound else None
    page_token = set_browser_page_identity(identity)
    token = set_browser_host_binding("turn")
    try:
        result = await _make_tool(lease, name).execute(url="https://example.test")
    finally:
        reset_browser_host_binding(token)
        reset_browser_page_identity(page_token)
    expected_meta = {"box_agent_browser_binding": "turn"}
    if bound:
        expected_meta["box_agent_expected_page"] = identity
    assert result.success is succeeds
    assert session.calls == [(name, {
        "url": "https://example.test", "_meta": expected_meta,
    })] * expected_calls


async def test_probe_timeout_reports_no_dispatch_and_keeps_the_same_page():
    from tests.test_playwright_session_pool import FakeFactory

    factory = FakeFactory()
    pool = mcp_loader.PlaywrightSessionPool(factory, idle_timeout=0)
    try:
        async with pool.lease() as session:
            pass

        async def slow_ping():
            raise TimeoutError()

        session.send_ping = slow_ping
        result = await _make_tool(pool.lease, timeout=60).execute(url="https://example.test")
        assert not result.success
        assert "5s" in result.error and "not dispatched" in result.error
        assert session.calls == [("browser_tabs", {"action": "list"})]
        async with pool.lease("peer") as peer:
            assert peer is not session
        del session.send_ping
        async with pool.lease() as reused:
            assert reused is session
    finally:
        await pool.close_all(final=True)


@pytest.fixture
async def browser_http_pool(monkeypatch):
    import httpx

    calls = []
    failures = set()

    async def peer(request):
        if request.method != "POST":
            return httpx.Response(405)
        msg = json.loads(request.content)
        method = msg["method"]
        name = msg["params"]["name"] if method == "tools/call" else method
        if name == "browser_tabs" and msg["params"]["arguments"]["action"] == "close":
            name = "browser_tabs/close"
        calls.append(name)
        if name in failures:
            return httpx.Response(503, text="private gateway body")
        if method == "initialize":
            result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                      "serverInfo": {"name": "fixture", "version": "1"}}
        elif method == "tools/list":
            result = {"tools": [{"name": tool, "inputSchema": {"type": "object"}}
                                for tool in ("browser_tabs", "browser_navigate", "browser_close")]}
        elif method == "tools/call":
            result = {"content": [], "isError": msg["params"]["arguments"].get("action") == "close"}
        elif method == "ping":
            result = {}
        else:
            return httpx.Response(202)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], "result": result})

    def client(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(peer), **kwargs)

    monkeypatch.setattr(mcp_loader, "_mcp_http_client_options", lambda _: {"httpx_client_factory": client})
    conn = MCPServerConnection("playwright", connection_type="stdio_http", command="fixture")
    conn.server_process = SimpleNamespace(running=True, url="http://fixture.invalid/mcp")
    pool = conn._build_session_pool()
    try:
        yield pool, calls, failures
    finally:
        failures.clear()
        await pool.close_all(final=True)


@pytest.mark.parametrize("failure", ["ping", "browser_navigate"])
async def test_http_5xx_distinguishes_probe_from_dispatched_browser_action(browser_http_pool, failure):
    pool, calls, failures = browser_http_pool
    async with pool.lease() as session:
        pass  # Warm up the session so the next lease probes it.
    calls.clear()
    failures.add(failure)
    tool = _make_tool(pool.lease)
    result = await tool.execute(url="https://example.test")
    assert not result.success and "HTTP 503" in result.error
    assert "private gateway body" not in result.error
    if failure == "ping":
        assert calls == ["ping"]
        assert "not dispatched" in result.error and "outcome unknown" not in result.error
    else:
        assert calls == ["ping", "browser_navigate"]
        assert "outcome unknown" in result.error and "not dispatched" not in result.error
    failures.clear()
    assert await pool.resolve() is session
    assert (await tool.execute(url="https://example.test/next")).success
    assert calls[-2:] == ["ping", "browser_navigate"]


@pytest.mark.parametrize("failure", ["ping", "browser_tabs"])
async def test_same_browser_mode_check_preserves_existing_tabs_on_failure(browser_http_pool, failure):
    pool, calls, failures = browser_http_pool
    async with pool.lease() as session:
        pass
    mode = pool.browser_status()["mode"]
    calls.clear()
    failures.add(failure)
    with pytest.raises(Exception, match="HTTP 503"):
        await pool.set_browser_mode(mode)
    assert calls == (["ping"] if failure == "ping" else ["ping", "browser_tabs"])
    failures.clear()
    assert await pool.resolve() is session
    assert (await pool.set_browser_mode(mode))["state_reset"] is False
    assert "browser_tabs/close" not in calls


async def test_browser_setup_timeout_releases_capacity_before_cleanup():
    from tests.test_playwright_session_pool import FakeFactory

    factory = FakeFactory()
    starting, expire, cleaning, release = (asyncio.Event() for _ in range(4))

    async def first_start(stack):
        session = await factory(stack)
        if len(factory.created) == 1:
            async def slow_delete():
                cleaning.set()
                await release.wait()

            stack.push_async_callback(slow_delete)
            starting.set()
            await expire.wait()
            raise TimeoutError()
        return session

    pool = mcp_loader.PlaywrightSessionPool(first_start, max_clients=1, idle_timeout=0)
    first = asyncio.create_task(_make_tool(pool.lease, timeout=5).execute(url="https://example.test"))
    await asyncio.wait_for(starting.wait(), 1)
    peer = asyncio.create_task(pool.resolve("peer"))
    try:
        await asyncio.sleep(0)
        assert not peer.done()
        expire.set()
        await asyncio.wait_for(cleaning.wait(), 1)
        done, _ = await asyncio.wait({first, peer}, timeout=1)
        assert first in done and peer in done
        result = first.result()
        assert not result.success and "timed out" in result.error and "not dispatched" in result.error
        assert not factory.created[0].calls
        assert peer.result() is factory.created[1]
        release.set()
        assert await pool.resolve("peer") is peer.result()
    finally:
        release.set()
        await asyncio.gather(first, peer, return_exceptions=True)
        await pool.close_all(final=True)
    assert all(session.closed for session in factory.created)


async def test_pooled_tool_discovery_fails_before_action_and_leaves_peer_usable(browser_http_pool):
    pool, calls, failures = browser_http_pool
    async with pool.lease("peer") as peer:
        pass
    calls.clear()
    failures.add("tools/list")
    tool = _make_tool(pool.lease)
    result = await tool.execute(url="https://example.test")
    assert not result.success
    assert calls == ["initialize", "notifications/initialized", "tools/list"]
    assert "HTTP 503" in result.error and "not dispatched" in result.error
    assert "private gateway body" not in result.error
    assert pool.active_keys() == ["peer"]
    assert (await _make_tool(lambda: pool.lease("peer")).execute(url="https://example.test/peer")).success
    assert await pool.resolve("peer") is peer
    failures.clear()
    calls.clear()
    assert (await tool.execute(url="https://example.test/recovered")).success
    assert calls == ["initialize", "notifications/initialized", "tools/list", "browser_tabs", "browser_navigate"]


async def test_explicit_close_preserves_failed_tab_close_outcome(browser_http_pool):
    pool, calls, failures = browser_http_pool
    async with pool.lease() as session:
        pass
    calls.clear()
    failures.add("browser_tabs/close")
    result = await _make_tool(pool.lease, "browser_close").execute()
    assert not result.success and "HTTP 503" in result.error and "outcome unknown" in result.error
    assert "tab close" in result.error and "not dispatched" not in result.error
    assert "private gateway body" not in result.error
    assert calls == ["ping", "browser_tabs/close"]
    assert await pool.resolve() is session
    assert (await _make_tool(pool.lease).execute(url="https://example.test/next")).success
    assert calls == ["ping", "browser_tabs/close", "ping", "browser_navigate"]


async def test_explicit_tab_close_timeout_does_not_dispatch_browser_close(monkeypatch):
    from functools import partial
    from tests.test_playwright_session_pool import FakeFactory

    pool = mcp_loader.PlaywrightSessionPool(FakeFactory(), idle_timeout=0)
    try:
        async with pool.lease() as session:
            pass
        session.calls.clear()
        original = session.call_tool

        async def stall_close(name, arguments):
            result = await original(name, arguments)
            if name == "browser_tabs" and arguments["action"] == "close":
                await asyncio.Event().wait()
            return result

        with monkeypatch.context() as patch:
            patch.setattr(session, "call_tool", stall_close)
            patch.setattr(mcp_loader, "close_all_tabs", partial(mcp_loader.close_all_tabs, timeout=0.05))
            result = await _make_tool(pool.lease, "browser_close").execute()
        assert not result.success and "timed out" in result.error and "outcome unknown" in result.error
        assert session.calls == [("browser_tabs", {"action": "close"})]
        assert await pool.resolve() is session
    finally:
        await pool.close_all(final=True)


async def test_browser_binding_is_not_sent_to_other_mcp_servers():
    session = _RecordingSession("ok")
    tool = MCPTool(
        name="echo", description="", parameters={}, session=session, server_name="other",
    )
    token = set_browser_host_binding("private")
    try:
        assert (await tool.execute(text="hello")).success
    finally:
        reset_browser_host_binding(token)
    assert session.calls == [("echo", {"text": "hello"})]


async def test_browser_close_cannot_close_tabs_before_host_binding_validation():
    class ExpiredBindingSession(_RecordingSession):
        tabs_closed = 0

        async def call_tool(self, name, arguments):
            self.calls.append((name, dict(arguments)))
            if arguments.get("_meta", {}).get("box_agent_browser_binding") == "expired":
                return SimpleNamespace(content=[SimpleNamespace(text="binding expired")], isError=True)
            self.tabs_closed += 1
            return SimpleNamespace(content=[], isError=False)

    session = ExpiredBindingSession("ctx")

    @asynccontextmanager
    async def lease():
        yield session

    token = set_browser_host_binding("expired")
    try:
        result = await _make_tool(lease, "browser_close").execute()
    finally:
        reset_browser_host_binding(token)
    assert not result.success
    assert session.tabs_closed == 0
    assert [name for name, _ in session.calls] == ["browser_tabs", "browser_close"]


async def test_leased_playwright_tool_skips_cross_turn_lease_and_routes_per_key():
    sessions = {"A": _RecordingSession("ctx-A"), "B": _RecordingSession("ctx-B")}

    @asynccontextmanager
    async def lease():
        from box_agent.tools.browser_runtime_scope import current_browser_session_key

        yield sessions[current_browser_session_key()]

    tool = _make_tool(lease)

    # Another turn holds the legacy shared-browser lease. A leased tool must
    # not care: each session owns its own BrowserContext now.
    await BrowserRuntimeCoordinator.acquire("someone-else:turn-1")
    try:
        token = set_browser_session_key("A")
        owner = set_browser_runtime_owner("session-a:turn-1")
        try:
            result_a = await asyncio.wait_for(tool.execute(url="https://a"), timeout=0.5)
        finally:
            reset_browser_runtime_owner(owner)
            reset_browser_session_key(token)

        token = set_browser_session_key("B")
        try:
            result_b = await asyncio.wait_for(tool.execute(url="https://b"), timeout=0.5)
        finally:
            reset_browser_session_key(token)
    finally:
        await release_browser_runtime("someone-else:turn-1")

    assert result_a.success and result_a.content == "ctx-A"
    assert result_b.success and result_b.content == "ctx-B"
    assert sessions["A"].calls == [("browser_navigate", {"url": "https://a"})]
    assert sessions["B"].calls == [("browser_navigate", {"url": "https://b"})]


async def test_leased_browser_close_closes_own_tabs_first():
    class TabSession(_RecordingSession):
        def __init__(self):
            super().__init__("closed")
            self.tabs = 2

        async def call_tool(self, name, arguments):
            self.calls.append((name, dict(arguments)))
            if name == "browser_tabs":
                if self.tabs == 0:
                    return SimpleNamespace(content=[], isError=True)
                self.tabs -= 1
                return SimpleNamespace(content=[], isError=False)
            return SimpleNamespace(content=[SimpleNamespace(text="bye")], isError=False)

    session = TabSession()

    @asynccontextmanager
    async def lease():
        yield session

    result = await _make_tool(lease, remote_name="browser_close").execute()

    assert result.success is True
    assert session.tabs == 0
    assert [name for name, _ in session.calls] == [
        "browser_tabs", "browser_tabs", "browser_tabs", "browser_close",
    ]


async def test_leased_tool_reports_session_limit_as_tool_error():
    @asynccontextmanager
    async def lease():
        raise BrowserSessionLimitError(2)
        yield  # pragma: no cover

    result = await _make_tool(lease).execute(url="https://a")

    assert result.success is False
    assert result.error.startswith("BROWSER_SESSION_LIMIT")
    assert "2 agent sessions" in result.error


# ---------------------------------------------------------------------------
# Owned HTTP server process
# ---------------------------------------------------------------------------

_LISTEN_SCRIPT = textwrap.dedent(
    """
    import socket, sys, time
    args = sys.argv[1:]
    port = int(args[args.index("--port") + 1])
    host = args[args.index("--host") + 1]
    assert args[args.index("--allowed-hosts") + 1] == f"{host}:{port}", args
    srv = socket.socket(); srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((host, port)); srv.listen()
    sys.stderr.write(f"Listening on http://{host}:{port}\\n"); sys.stderr.flush()
    while True:
        conn, _ = srv.accept(); conn.close()
    """
)


async def test_managed_process_starts_waits_for_port_and_stops():
    proc = ManagedHttpServerProcess(
        name="playwright", command=sys.executable, args=["-c", _LISTEN_SCRIPT], env=None
    )
    await proc.start(ready_timeout=15.0)
    try:
        assert proc.running
        assert proc.url == f"http://127.0.0.1:{proc.port}/mcp"
        assert proc.launch_args()[-6:] == [
            "--port", str(proc.port), "--host", "127.0.0.1",
            "--allowed-hosts", f"127.0.0.1:{proc.port}",
        ]
        assert await proc._port_open()
    finally:
        await proc.stop()
    assert proc.running is False
    assert await proc._port_open() is False


async def test_managed_process_reports_early_exit():
    proc = ManagedHttpServerProcess(
        name="playwright",
        command=sys.executable,
        args=["-c", "import sys; sys.stderr.write('boom\\n'); sys.exit(3)"],
        env=None,
    )
    with pytest.raises(RuntimeError, match="exited with code 3"):
        await proc.start(ready_timeout=15.0)
    await proc.stop()


async def test_managed_process_times_out_when_port_never_opens():
    proc = ManagedHttpServerProcess(
        name="playwright",
        command=sys.executable,
        args=["-c", "import time; time.sleep(30)"],
        env=None,
    )
    with pytest.raises(TimeoutError):
        await proc.start(ready_timeout=0.5)
    assert proc.running is False


async def test_managed_windows_process_uses_sdk_executable_resolution(monkeypatch):
    from unittest.mock import AsyncMock
    from mcp.os.win32 import utilities

    monkeypatch.setattr(mcp_loader, "sys", SimpleNamespace(platform="win32", stderr=sys.stderr))
    monkeypatch.setattr(utilities, "get_windows_executable_command", lambda command: "C:/node/npx.cmd")
    monkeypatch.setattr(mcp_loader, "_track_server", lambda process: None)
    process = SimpleNamespace(pid=42, returncode=None, stderr=SimpleNamespace(readline=AsyncMock(return_value=b"")))
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    proc = ManagedHttpServerProcess("playwright", "npx", ["--isolated"], None, port=8931)
    monkeypatch.setattr(proc, "_port_open", AsyncMock(return_value=True))
    await proc.start(ready_timeout=1)
    await proc._stderr_task
    assert spawn.call_args.args[0] == "C:/node/npx.cmd"


# ---------------------------------------------------------------------------
# Orphan protection: records + stale-server reaping
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def run_state_dir(tmp_path, monkeypatch):
    """Keep server records out of the developer's real ~/.box-agent/run."""
    monkeypatch.setenv("BOX_AGENT_RUN_STATE_DIR", str(tmp_path / "run"))
    return tmp_path / "run"


async def test_managed_process_records_itself_while_running(run_state_dir):
    proc = ManagedHttpServerProcess(
        name="playwright", command=sys.executable, args=["-c", _LISTEN_SCRIPT], env=None
    )
    await proc.start(ready_timeout=15.0)
    try:
        records = mcp_loader._read_server_records()
        assert [(r["owner_pid"], r["port"], r["name"]) for r in records] == [
            (os.getpid(), proc.port, "playwright")
        ]
    finally:
        await proc.stop()
    assert mcp_loader._read_server_records() == []


class _KillEndpointServer:
    """Minimal HTTP server answering GET /killkillkill like @playwright/mcp."""

    def __init__(self) -> None:
        self.hits = 0
        self.server: asyncio.AbstractServer | None = None
        self.port = 0

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request = await reader.readline()
        while (await reader.readline()) not in (b"\r\n", b""):
            pass
        if b"/killkillkill" in request:
            self.hits += 1
            body = b"Killing process"
        else:
            body = b"nope"
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Length: "
            + str(len(body)).encode()
            + b"\r\nConnection: close\r\n\r\n"
            + body
        )
        await writer.drain()
        writer.close()

    async def __aenter__(self) -> "_KillEndpointServer":
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc) -> None:
        assert self.server is not None
        self.server.close()
        await self.server.wait_closed()


async def test_reap_skips_servers_whose_owner_is_alive(run_state_dir):
    async with _KillEndpointServer() as fake:
        mcp_loader._write_server_records(
            [{"name": "playwright", "owner_pid": os.getpid(), "pid": 1, "port": fake.port}]
        )
        reaped = await mcp_loader.reap_stale_managed_servers()
    assert reaped == []
    assert fake.hits == 0
    assert len(mcp_loader._read_server_records()) == 1


async def test_reap_kills_servers_whose_owner_is_gone(run_state_dir, monkeypatch):
    monkeypatch.setattr(mcp_loader, "_pid_alive", lambda pid: False)
    async with _KillEndpointServer() as fake:
        mcp_loader._write_server_records(
            [
                {"name": "playwright", "owner_pid": 999_999, "pid": 1, "port": fake.port},
                # nothing listening → record is simply dropped
                {"name": "playwright", "owner_pid": 999_998, "pid": 2, "port": 1},
            ]
        )
        reaped = await mcp_loader.reap_stale_managed_servers()
    assert [r["port"] for r in reaped] == [fake.port]
    assert fake.hits == 1
    assert mcp_loader._read_server_records() == []


def test_pid_alive_distinguishes_current_process_from_dead_pid():
    assert mcp_loader._pid_alive(os.getpid()) is True
    proc = subprocess.run([sys.executable, "-c", "pass"])
    assert proc.returncode == 0
    # A pid that has exited is reported dead (no immediate reuse in practice).
    assert mcp_loader._pid_alive(2**22 + 12345) is False


# ---------------------------------------------------------------------------
# End-to-end against a fake Streamable HTTP MCP server
# ---------------------------------------------------------------------------

_FAKE_PLAYWRIGHT_SERVER = textwrap.dedent(
    """
    import sys
    from mcp.server.fastmcp import Context, FastMCP

    args = sys.argv[1:]
    port = int(args[args.index("--port") + 1])
    host = args[args.index("--host") + 1]
    mcp = FastMCP("fake-playwright", host=host, port=port, log_level="WARNING")
    # Retain observed sessions for this finite test server: after LRU eviction,
    # Python may otherwise reuse a collected session's id for the next one.
    observed_sessions = {}

    @mcp.tool()
    async def browser_navigate(url: str, ctx: Context) -> str:
        \"\"\"Navigate; echoes which server-side session handled the call.\"\"\"
        observed_sessions[id(ctx.session)] = ctx.session
        return f"ctx={id(ctx.session)} url={url}"

    @mcp.tool()
    async def browser_tabs(action: str, index: int | None = None) -> str:
        \"\"\"Tabs; close always fails because this fake has no tabs.\"\"\"
        if action == "close":
            raise RuntimeError("Tab undefined not found")
        return "### Open tabs\\n(none)"

    mcp.run(transport="streamable-http")
    """
)


def _ctx_of(text: str) -> str:
    return text.split(" ")[0]


async def test_stdio_http_connection_gives_each_session_its_own_server_session(monkeypatch):
    monkeypatch.setattr(
        mcp_loader,
        "_playwright_isolation_config",
        PlaywrightIsolationConfig(enabled=True, max_clients=2, idle_timeout=0),
    )
    conn = MCPServerConnection(
        name="playwright",
        connection_type="stdio_http",
        command=sys.executable,
        args=["-c", _FAKE_PLAYWRIGHT_SERVER],
        connect_timeout=30,
        execute_timeout=10,
    )
    assert await conn.connect() is True
    try:
        assert conn.server_process is not None and conn.server_process.running
        assert conn.session_pool is not None
        # Discovery client is gone; nothing is connected until a session calls.
        assert conn.session is None
        assert conn.session_pool.active_keys() == []

        navigate = next(t for t in conn.tools if t.remote_name == "browser_navigate")
        assert navigate.name == "managed_browser_navigate"

        async def call_as(key: str, url: str) -> str:
            token = set_browser_session_key(key)
            try:
                result = await navigate.execute(url=url)
            finally:
                reset_browser_session_key(token)
            assert result.success, result.error
            return result.content

        a1, b1, a2 = await asyncio.gather(
            call_as("A", "https://a/1"), call_as("B", "https://b/1"), call_as("A", "https://a/2")
        )
        assert _ctx_of(a1) == _ctx_of(a2), "same agent session must reuse its client"
        assert _ctx_of(a1) != _ctx_of(b1), "different agent sessions must not share a client"
        assert sorted(conn.session_pool.active_keys()) == ["A", "B"]

        # Third session at max_clients=2: LRU idle client (A or B) is evicted.
        c1 = await call_as("C", "https://c/1")
        assert _ctx_of(c1) not in {_ctx_of(a1), _ctx_of(b1)}
        assert len(conn.session_pool.active_keys()) == 2
        assert "C" in conn.session_pool.active_keys()

        snapshot = conn.session_pool.snapshot()
        assert snapshot["mode"] == "per_session_context"
        assert snapshot["activeClients"] == 2

        # Closing a session drops its client without touching the others.
        assert await conn.session_pool.close("C") is True
        assert "C" not in conn.session_pool.active_keys()
        assert len(conn.session_pool.active_keys()) == 1
    finally:
        await conn.disconnect()

    assert conn.server_process is None
    assert conn.session_pool is None


async def test_derived_sub_agent_keys_get_distinct_server_sessions(monkeypatch):
    """Sibling `{parent}:{sub_agent_id}` keys map to distinct MCP clients."""
    monkeypatch.setattr(
        mcp_loader,
        "_playwright_isolation_config",
        PlaywrightIsolationConfig(enabled=True, max_clients=4, idle_timeout=0),
    )
    conn = MCPServerConnection(
        name="playwright",
        connection_type="stdio_http",
        command=sys.executable,
        args=["-c", _FAKE_PLAYWRIGHT_SERVER],
        connect_timeout=30,
        execute_timeout=10,
    )
    assert await conn.connect() is True
    try:
        navigate = next(t for t in conn.tools if t.remote_name == "browser_navigate")

        async def call_as(key: str, url: str) -> str:
            token = set_browser_session_key(key)
            try:
                result = await navigate.execute(url=url)
            finally:
                reset_browser_session_key(token)
            assert result.success, result.error
            return result.content

        parent = "sess-0"
        apple = f"{parent}:subagent-aaa"
        xiaomi = f"{parent}:subagent-bbb"
        a1, b1 = await asyncio.gather(
            call_as(apple, "https://www.apple.com.cn/iphone/"),
            call_as(xiaomi, "https://www.mi.com/"),
        )
        assert _ctx_of(a1) != _ctx_of(b1), "parallel sub-agents must not share a client"
        assert sorted(conn.session_pool.active_keys()) == [apple, xiaomi]
    finally:
        await conn.disconnect()

    assert conn.server_process is None
    assert conn.session_pool is None


async def test_exit_after_ping_reply_recovers_before_the_first_navigation(monkeypatch):
    conn = MCPServerConnection(
        name="playwright", connection_type="stdio_http", command=sys.executable,
        args=["-c", _FAKE_PLAYWRIGHT_SERVER], connect_timeout=30, execute_timeout=10,
    )
    assert await conn.connect()
    token = set_browser_session_key("during-ping")
    try:
        navigate = next(t for t in conn.tools if t.remote_name == "browser_navigate")
        assert (await navigate.execute(url="https://before/")).success
        session = await conn.session_pool.resolve()
        ping = session.send_ping
        child = conn.server_process.process

        async def exit_after_reply():
            reply = await ping()
            child.kill()
            await child.wait()
            return reply

        monkeypatch.setattr(session, "send_ping", exit_after_reply)
        result = await navigate.execute(url="https://after/")
        assert result.success and "url=https://after/" in result.content, result.error
        assert conn.server_process.process is not child
    finally:
        reset_browser_session_key(token)
        await conn.disconnect()


async def test_parallel_calls_restart_a_dead_owned_process_once_without_sharing_sessions(monkeypatch):
    conn = MCPServerConnection(
        name="playwright", connection_type="stdio_http", command=sys.executable,
        args=["-c", _FAKE_PLAYWRIGHT_SERVER], connect_timeout=30, execute_timeout=10,
    )
    assert await conn.connect()
    try:
        navigate = next(t for t in conn.tools if t.remote_name == "browser_navigate")

        async def navigate_as(key):
            token = set_browser_session_key(key)
            try:
                result = await navigate.execute(url=f"https://{key}/")
                assert result.success, result.error
                return _ctx_of(result.content)
            finally:
                reset_browser_session_key(token)

        await navigate_as("a")
        await navigate_as("b")
        previous = conn.server_process
        previous.process.kill()
        await previous.process.wait()
        started = []
        start = ManagedHttpServerProcess.start

        async def record_start(process, timeout):
            started.append(process)
            await start(process, timeout)

        monkeypatch.setattr(ManagedHttpServerProcess, "start", record_start)
        a, b = await asyncio.wait_for(asyncio.gather(navigate_as("a"), navigate_as("b")), 15)
        assert a != b
        assert started == [conn.server_process] and started[0].running
        assert await navigate_as("a") == a
    finally:
        await conn.disconnect()
    assert not started[0].running


async def test_http_session_deleted_on_server_recovers_through_real_sdk_without_replay():
    from contextlib import AsyncExitStack

    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    from box_agent.tools.playwright_session_pool import PlaywrightSessionPool

    server = ManagedHttpServerProcess(
        name="playwright", command=sys.executable,
        args=["-c", _FAKE_PLAYWRIGHT_SERVER], env=None,
    )
    session_ids = []

    async def factory(stack: AsyncExitStack):
        read, write, get_id = await stack.enter_async_context(streamablehttp_client(server.url))
        session = await stack.enter_async_context(ClientSession(read, write))
        await session.initialize()
        session_ids.append(get_id())
        return session

    pool = PlaywrightSessionPool(factory, idle_timeout=0)
    navigate = MCPTool(
        name="browser_navigate", description="navigate", parameters={},
        session=None, server_name="playwright", session_lease=pool.lease,
    )

    async def call_as(key, url):
        token = set_browser_session_key(key)
        try:
            return await navigate.execute(url=url)
        finally:
            reset_browser_session_key(token)

    try:
        await server.start(30)
        assert (await call_as("A", "https://a/")).success
        before_b = await call_as("B", "https://b/")
        assert before_b.success
        async with httpx.AsyncClient() as client:
            response = await client.delete(server.url, headers={"mcp-session-id": session_ids[0]})
            response.raise_for_status()
        recovered = await call_as("A", "https://a/first-after-expiry")
        assert recovered.success and "url=https://a/first-after-expiry" in recovered.content
        assert sorted(pool.active_keys()) == ["A", "B"]
        assert len(session_ids) == 3
        after_b = await call_as("B", "https://b/still-alive")
        assert after_b.success and _ctx_of(after_b.content) == _ctx_of(before_b.content)
        assert (await call_as("A", "https://a/recovered")).success
        assert len(session_ids) == 3 and session_ids[2] != session_ids[0]
    finally:
        await pool.close_all(final=True)
        await server.stop()


async def test_stdio_http_connect_failure_leaves_no_orphan_process():
    conn = MCPServerConnection(
        name="playwright",
        connection_type="stdio_http",
        command=sys.executable,
        # Listens on the port but never speaks MCP → initialize() times out.
        args=["-c", _LISTEN_SCRIPT],
        connect_timeout=3,
    )
    assert await conn.connect() is False
    assert conn.server_process is None
    assert conn.session_pool is None
    assert conn.tools == []
