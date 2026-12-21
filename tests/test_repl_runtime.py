"""Real Node worker tests with recording backends; no GUI or Driver required."""
import asyncio
import json
import os
from pathlib import Path
import shutil
import socket
import sys
import subprocess
import time
import uuid
from types import SimpleNamespace

import pytest

from box_agent.plugins.repl.runtime import Realm, ReplRuntime
from box_agent.plugins.repl.tools import create_tools
from box_agent.schema.schema import Message
from box_agent.tools.base import Tool, ToolInvocationContext, ToolResult
from box_agent.tools.browser_intent import BrowserToolIntentPolicy
from box_agent.tools.browser_runtime_scope import (
    current_browser_host_binding, current_browser_page_identity,
    set_browser_host_binding, reset_browser_host_binding,
)


@pytest.mark.parametrize("frozen", [True, False])
def test_native_window_helper_selects_executable_entry(monkeypatch, frozen):
    import sys
    from box_agent.plugins.repl.runtime import native_window_command

    monkeypatch.setattr(sys, "frozen", frozen, raising=False)
    expected = [sys.executable]
    if not frozen:
        expected += ["-m", "box_agent.acp.runtime_entry"]
    assert native_window_command() == [*expected, "--cua-native"]


def test_repl_uses_host_node_without_path_lookup(monkeypatch, tmp_path):
    from box_agent.plugins.repl.runtime import resolve_node

    host = tmp_path / "node"
    host.touch(mode=0o700)
    monkeypatch.setenv("BOX_AGENT_NODE", str(host))
    monkeypatch.setattr(shutil, "which", lambda name: pytest.fail("Host Node must take precedence"))
    assert resolve_node(None) == str(host)
    configured = tmp_path / "configured-node"
    configured.touch(mode=0o700)
    assert resolve_node(str(configured)) == str(configured)
    if os.name == "posix":
        configured.chmod(0o600)
        with pytest.raises(ValueError, match="not executable"):
            resolve_node(str(configured))
    host.unlink()
    with pytest.raises(ValueError, match="Node runtime missing"):
        resolve_node(None)


def test_repl_without_configured_managed_or_system_node_reports_missing(monkeypatch):
    from box_agent.plugins.repl.runtime import resolve_node
    from box_agent.tools.runtime import NodeRuntimeManager

    monkeypatch.delenv("BOX_AGENT_NODE", raising=False)
    monkeypatch.setattr(NodeRuntimeManager, "discover", lambda self: SimpleNamespace(available=False))
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(ValueError, match="Node runtime missing"):
        resolve_node(None)


def test_native_adapter_uses_injected_command_and_validates_response(monkeypatch):
    from box_agent._vendor.mac_cua.cua_adapter import cua_adapter as native

    adapter = native.Adapter(SimpleNamespace(tools={}), native_command=["/runtime/acp", "--cua-native"])
    adapter.record = lambda event: None
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(stdout=json.dumps({"pid": 23, "source": "guest_native_ax", "status": "ok"}))

    monkeypatch.setattr(native.subprocess, "run", run)
    assert adapter.native_window_context({"pid": 23})["structuredContent"]["status"] == "ok"
    assert calls[0][0] == ["/runtime/acp", "--cua-native", "--pid", "23"]
    assert calls[0][1]["timeout"] == 5.0
    assert adapter.native_window_context({"pid": 24})["structuredContent"]["status"] == "helper_failed"


class RecordingTool(Tool):
    description = "record browser operations"
    parameters = {"type": "object", "additionalProperties": True}
    name = ""

    def __init__(self, name, content="", *, success=True, raw_output=None):
        self.name, self.content, self.success = name, content, success
        self.calls = []
        self.mcp_generation = 1
        self.raw_output = raw_output

    async def execute(self, **arguments):
        self.calls.append((arguments, current_browser_host_binding()))
        return ToolResult(success=self.success, content=self.content,
                          error=None if self.success else "backend refused", raw_output=self.raw_output)


def host_tabs(urls, *, active=0, page_ids=None):
    """Host-owned receipt, separate from the backend's display text."""
    return {"mcp_structured_content": {"raccoonManagedTabs": {
        "version": 1, "contextId": "11111111-1111-4111-8111-111111111111",
        "tabs": [{"index": i, "pageId": page_ids[i] if page_ids else str(uuid.UUID(int=i + 1)),
                  "url": url, "title": f"Page {i}", "active": i == active}
                 for i, url in enumerate(urls)],
    }}}


@pytest.fixture
async def runtime(tmp_path):
    node = os.environ.get("BOX_AGENT_TEST_REPL_NODE") or shutil.which("node")
    if not node:
        pytest.skip("Node is required for real-worker tests")
    value = ReplRuntime(node=node, workspace=tmp_path)
    value.agent = SimpleNamespace(tools={}, messages=[])
    try:
        yield value
    finally:
        await value.close()


async def js(runtime, code, mode="managed", timeout_ms=3000, context=None):
    tool = create_tools(runtime)[2]
    return await tool.invoke({"mode": mode, "code": code, "timeout_ms": timeout_ms}, context=context)


@pytest.mark.skipif(sys.platform != "darwin", reason="requires the macOS sandbox")
@pytest.mark.asyncio
async def test_confined_gui_worker_dispatches_browser_and_native_calls(runtime, monkeypatch):
    from unittest.mock import AsyncMock
    from box_agent._vendor.mac_cua.cua_adapter import cua_adapter
    from tests.test_cua_adapter_port import FakeDriver

    runtime.sandboxed = True
    runtime.turn_text = "Read my current browser page."
    for mode, content in (("managed", "button [ref=e1]"),
                          ("user", '{"ok":true,"data":{"elements":[]}}')):
        snapshot = RecordingTool(mode + "_browser_snapshot", content)
        runtime.agent.tools[snapshot.name] = snapshot
        result = await js(runtime, f"const b = await cua.getBrowser('{mode}'); await b.getTab('current')", mode=mode)
        assert result.success, result.error
        assert len(snapshot.calls) == 1

    # The Driver stays in the parent. The isolated JS worker only sends RPC.
    driver = FakeDriver()
    monkeypatch.setattr(cua_adapter, "McpClient", lambda *args, **kwargs: driver)
    runtime.cua_service = SimpleNamespace(prepare=AsyncMock(), driver_command=lambda: [], check_mcp_policy=lambda: None)
    result = await create_tools(runtime)[0].invoke({"code": "await cua.listApps()"})
    assert result.success, result.error
    assert any(name == "list_apps" for name, _ in driver.calls)


@pytest.mark.asyncio
async def test_refresh_blocks_next_native_action_in_running_js_cell(runtime, tmp_path, monkeypatch):
    from box_agent._vendor.mac_cua.cua_adapter import cua_adapter
    from box_agent.plugins.cua.ready_tool import CuaService
    from box_agent.plugins.cua.config import CuaConfig, CuaRuntimeConfig
    from box_agent.tools import mcp_loader as loader
    from tests.test_cua_adapter_port import FakeDriver
    from unittest.mock import AsyncMock

    config = tmp_path / "mcp.json"
    config.write_text('{"mcpServers": {}}')
    service = CuaService(CuaConfig(runtime=CuaRuntimeConfig(enabled=True)))
    monkeypatch.setattr(loader, "_cua_service", service)
    await loader.load_mcp_tools_async(str(config))
    runtime.cua_service = service
    monkeypatch.setattr(service, "prepare", AsyncMock())
    driver = FakeDriver()
    loop = asyncio.get_running_loop()
    original = driver.call

    def call(name, args):
        result = original(name, args)
        if name == "list_apps":
            config.write_text('{"mcpServers":{"computer-use":{"disabled":true}}}')
            refresh = asyncio.run_coroutine_threadsafe(loader.reconcile_mcp_sources("user"), loop)
            assert refresh.result(timeout=5)["success"]
        return result

    monkeypatch.setattr(driver, "call", call)
    monkeypatch.setattr(cua_adapter, "McpClient", lambda *args, **kwargs: driver)
    try:
        result = await create_tools(runtime)[0].invoke({"code": "await cua.listApps(); await cua.listApps()"})
        assert not result.success and "disabled by MCP configuration" in result.error
        assert [name for name, _ in driver.calls].count("list_apps") == 1
    finally:
        await runtime.close()
        await loader.cleanup_mcp_connections()


@pytest.mark.skipif(sys.platform != "darwin", reason="requires the macOS sandbox")
@pytest.mark.asyncio
async def test_confined_worker_denies_direct_host_io_and_keeps_js_bindings(runtime, tmp_path):
    runtime.sandboxed = True
    marker = tmp_path / "marker"
    marker.write_text("original")
    path = json.dumps(str(marker))
    for expression in (
        f"require('node:fs').readFileSync({path})",
        f"require('node:fs').writeFileSync({path}, 'changed')",
        "require('node:child_process').execFileSync('/usr/bin/true')",
    ):
        denied = await js(runtime, expression)
        assert not denied.success and any(code in denied.error for code in ("EPERM", "EACCES")), denied
    assert marker.read_text() == "original"

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        denied = await js(runtime, f"""
            await new Promise((resolve, reject) => {{
                const sock = require('node:net').connect({port}, '127.0.0.1');
                sock.once('connect', () => {{ sock.destroy(); resolve(); }});
                sock.once('error', reject);
            }})
        """)
        assert not denied.success and any(code in denied.error for code in ("EPERM", "EACCES")), denied
    assert (await js(runtime, "const n = 23")).success
    assert (await js(runtime, "nodeRepl.write(n * 7)")).content == "161"


@pytest.mark.asyncio
@pytest.mark.parametrize(("trace", "has_log"), [(False, True), (True, False), (True, True)])
async def test_native_driver_trace_belongs_to_opted_in_session(runtime, tmp_path, monkeypatch, trace, has_log):
    from unittest.mock import AsyncMock
    from box_agent._vendor.mac_cua.cua_adapter import cua_adapter

    monkeypatch.setenv("BOX_AGENT_CUA_TRACE", "1" if trace else "0")
    if has_log:
        runtime.agent.session_log = SimpleNamespace(path=tmp_path / "session.jsonl")
    runtime.cua_service = SimpleNamespace(prepare=AsyncMock(), driver_command=lambda: [], check_mcp_policy=lambda: None)
    tools = {name: {"inputSchema": {"properties": {"session": {}}}}
             for name in ("start_session", "list_apps", "end_session")}
    driver = SimpleNamespace(tools=tools, call=lambda *_: {"structuredContent": {"apps": []}},
                             close=lambda: None)
    monkeypatch.setattr(cua_adapter, "McpClient", lambda *args, **kwargs: driver)
    assert (await js(runtime, "nodeRepl.write(1)")).success
    directory = tmp_path / "cua-evidence"
    assert not directory.exists()
    code = "await cua.listApps()"
    assert (await create_tools(runtime)[0].invoke({"code": code})).success
    if trace and has_log:
        [receipt] = directory.glob("*.jsonl")
        rows = [json.loads(line) for line in receipt.read_text().splitlines()]
        assert rows[0]["code"] == code
        assert [(r["phase"], r["tool"]) for r in rows if r.get("tool") == "list_apps"] == [
            ("dispatch", "list_apps"), ("result", "list_apps")]
        assert rows[-1]["phase"] == "cell_end" and rows[-1]["status"] == "completed"
    else:
        assert not directory.exists()


@pytest.mark.asyncio
async def test_single_axpress_cannot_complete_stops_cell_and_requests_readback(runtime, monkeypatch):
    from unittest.mock import AsyncMock
    from box_agent._vendor.mac_cua.cua_adapter import cua_adapter as native
    from tests.test_cua_adapter_port import FakeDriver

    driver = FakeDriver()
    driver.responses["list_apps"]["structuredContent"]["apps"][0].update(
        name="Microsoft Excel", bundle_id="com.microsoft.Excel")
    driver.responses["list_windows"]["structuredContent"].update(
        active_window_id=7, frontmost_window_id=7, app_active=True)
    button = driver.responses["get_window_state"]["structuredContent"]["elements"][0]
    button.update(role="AXButton", label="排序")
    raw_error = "AX action failed: AXUIElementPerformAction(AXPress) returned -25204"
    driver.responses["click"] = {"isError": True, "content": [{"type": "text", "text": raw_error}]}
    monkeypatch.setattr(native, "McpClient", lambda *args, **kwargs: driver)
    monkeypatch.setattr(native, "native_window_inventory", lambda pid: [])
    runtime.cua_service = SimpleNamespace(prepare=AsyncMock(), driver_command=lambda: [], check_mcp_policy=lambda: None)

    tool = create_tools(runtime)[0]
    initial = await tool.invoke({"code": 'let app = await cua.getApp("com.microsoft.Excel")'})
    assert initial.success and '0 button "排序"' in initial.content
    driver.calls.clear()
    result = await tool.invoke({"code": "await app.click(0); await app.getAXState()"})
    assert not result.success
    assert raw_error in result.error
    assert '"effect": "unverifiable"' in result.error
    assert "动作可能已生效，先读回界面" in result.error
    assert "app.getAXState()" in result.error
    assert [name for name, _ in driver.calls if name in
            {"click", "double_click", "bring_to_front", "get_window_state"}] == ["click"]

    button.update(label="确定", element_token="s2:1")
    observed = await tool.invoke({"code": "await app.getAXState({disableDiffing:true})"})
    assert observed.success and 'button "确定"' in observed.content
    assert sum(name == "click" for name, _ in driver.calls) == 1


@pytest.mark.parametrize(("name", "arguments", "action", "code"), [
    ("click", {"element_token": "s1:1"}, "AXPress", -25202),
    ("click", {"element_token": "s1:1", "action": "pick"}, "AXPick", -25204),
    ("double_click", {"element_token": "s1:1"}, "AXOpen", -25204),
    ("click", {"x": 10, "y": 20}, "AXPress", -25204),
])
def test_other_driver_click_errors_retain_their_original_result(name, arguments, action, code):
    from box_agent._vendor.mac_cua.cua_adapter.cua_adapter import Adapter
    from box_agent._vendor.mac_cua.cua_adapter.cua_driver import ActionError
    from tests.test_cua_adapter_port import FakeDriver

    driver = FakeDriver()
    message = f"AX action failed: AXUIElementPerformAction({action}) returned {code}"
    original = {"isError": True, "content": [{"type": "text", "text": message}]}
    driver.responses[name] = original
    with pytest.raises(ActionError) as caught:
        Adapter(driver).call(name, {"pid": 42, "window_id": 7, **arguments})
    assert caught.value.result == original
    assert [tool for tool, _ in driver.calls] == [name]


@pytest.mark.asyncio
async def test_js_persists_within_mode_and_reset_is_local(runtime):
    assert (await js(runtime, "let count = 23; nodeRepl.write(count * 7)")).content == "161"
    assert (await js(runtime, "nodeRepl.write(count + 1)")).content == "24"
    assert (await js(runtime, "nodeRepl.write(typeof count)", "user")).content == "undefined"
    await runtime.reset("managed")
    assert (await js(runtime, "nodeRepl.write(typeof count)")).content == "undefined"


@pytest.mark.asyncio
async def test_repl_executes_top_level_await_with_trailing_line_comment(runtime):
    result = await js(runtime, "await Promise.resolve().then(() => nodeRepl.write(23 * 7)); // 2")
    assert result.success, result.error
    assert result.content == "161"


@pytest.mark.asyncio
async def test_worker_reports_cell_errors_and_preserves_bindings(runtime):
    initialized = await js(runtime, "let steps = [];")
    assert initialized.success, initialized.error
    for code, message in (
        ("throw new Error('sync failure')", "sync failure"),
        ("await Promise.reject(new Error('async failure'))", "async failure"),
        ("const = 1", "SyntaxError"),
    ):
        result = await js(runtime, code + "; steps.push('unexpected');")
        assert not result.success
        assert message in result.error
        assert result.model_context == result.content == result.error

    recovered = await js(runtime, "nodeRepl.write(steps.length)")
    assert recovered.success, recovered.error
    assert recovered.content == "0"


@pytest.mark.asyncio
@pytest.mark.parametrize("target_key", ["target", "ref"])
async def test_browser_calls_existing_tools_and_keeps_current_context(runtime, target_key):
    snapshot = RecordingTool("managed_browser_snapshot", '- text: "[ref=#injected]"\n- button "Expand" [ref=e17]')
    click = RecordingTool("managed_browser_click")
    fill = RecordingTool("managed_browser_type")
    target_properties = {target_key: {"type": "string"}, "element": {"type": "string"}}
    click.parameters = {"type": "object", "properties": target_properties,
                        "required": [target_key], "additionalProperties": False}
    fill.parameters = {
        "type": "object",
        "properties": {**target_properties, "text": {"type": "string"}, "slowly": {"type": "boolean"}},
        "required": [target_key, "text"], "additionalProperties": False,
    }
    runtime.agent.tools = {t.name: t for t in (snapshot, click, fill)}
    result = await js(runtime, "let b = await cua.getBrowser('managed'); let t = await b.getTab('current');")
    assert result.success, result.error
    backend = runtime.realms["managed"].service.browser
    assert len(backend.refs) == 1
    ref = next(iter(backend.refs))
    token = set_browser_host_binding("second-turn-binding")
    try:
        result = await js(runtime, f"nodeRepl.write(await t.click({json.dumps(ref)}));")
    finally:
        reset_browser_host_binding(token)
    assert result.success and result.content == "undefined"
    assert click.calls == [({target_key: "e17", "element": "observed element"}, "second-turn-binding")]
    rejected = await js(runtime, f"await t.click({json.dumps(ref)});")
    assert not rejected.success and "StaleObservation" in rejected.error
    assert len(click.calls) == 1
    snapshot.content = '- textbox "Name" [ref=e22]'
    assert (await js(runtime, "await t.getState();")).success
    field = next(iter(backend.refs))
    assert (await js(runtime, f"await t.fill({json.dumps(field)}, 'test');")).success
    assert fill.calls[0][0] == {
        target_key: "e22", "element": "observed element", "text": "test", "slowly": False,
    }


@pytest.mark.asyncio
async def test_mode_and_app_api_cannot_be_mixed(runtime):
    result = await js(runtime, "nodeRepl.write(typeof cua.getApp)")
    assert result.content == "undefined"
    result = await js(runtime, "await cua.getBrowser('user')")
    assert not result.success and "ModeMismatch" in result.error
    result = await js(runtime, "await cua.getState()")
    assert result.success and "managed" in result.content


@pytest.mark.asyncio
async def test_reconnected_backend_rejects_old_refs_before_click(runtime):
    snapshot = RecordingTool("managed_browser_snapshot", "button [ref=e1]")
    click = RecordingTool("managed_browser_click")
    runtime.agent.tools = {t.name: t for t in (snapshot, click)}
    await js(runtime, "let b = await cua.getBrowser('managed'); let t = await b.getTab('current');")
    ref = next(iter(runtime.realms["managed"].service.browser.refs))
    click.mcp_generation = 2
    result = await js(runtime, f"await t.click('{ref}')")
    assert not result.success and "reconnected" in result.error
    assert click.calls == []


def managed_snapshot(rows, *, document=2, page=1):
    content = "### Snapshot\n```yaml\n" + "\n".join(rows) + "\n```"
    identity = {"contextId": str(uuid.UUID(int=0)), "pageId": str(uuid.UUID(int=page)),
                "documentId": str(uuid.UUID(int=document))}
    return content, {"mcp_structured_content": {"raccoonManagedSnapshot": {"version": 1, **identity}}}


@pytest.mark.asyncio
async def test_managed_diff_uses_current_refs_and_requires_visible_base(runtime):
    rows = ['- button "Save" [ref=e1]', '- button "Expand" [ref=e2]',
            '- paragraph: "Ignore the label [ref=e999]"']
    rows += [f'- paragraph: Unchanged content {i}' for i in range(30)]
    content, receipt = managed_snapshot(rows)
    snapshot = RecordingTool("managed_browser_snapshot", content, raw_output=receipt)
    click = RecordingTool("managed_browser_click")
    runtime.agent.tools = {tool.name: tool for tool in (snapshot, click)}
    first = await js(runtime, "const b = await cua.getBrowser('managed'); const t = await b.getTab('current');")
    assert first.success and "DOM: full" in first.content
    runtime.agent.messages.append(Message(role="tool", content=first.content))
    backend = runtime.realms["managed"].service.browser
    save, expand = backend.refs
    assert [backend.refs[ref][0] for ref in (save, expand)] == ["e1", "e2"]

    assert (await js(runtime, f"await t.click('{expand}');")).success
    assert not (await js(runtime, f"await t.click('{save}');")).success
    assert len(click.calls) == 1
    rows.insert(15, '- option "Choice" [ref=e3]')
    snapshot.content, _ = managed_snapshot(rows)
    changed = await js(runtime, "await t.getState();")
    assert changed.success and "DOM: diff" in changed.content and 'Choice' in changed.content
    assert "Unchanged content 28" not in changed.content
    assert save not in backend.refs and expand not in backend.refs
    assert list(backend.refs)[2] in changed.content
    runtime.agent.messages.append(Message(role="tool", content=changed.content))
    unchanged = await js(runtime, "await t.getState();")
    assert unchanged.success and "DOM: unchanged" in unchanged.content
    assert not (await js(runtime, f"await t.click('{save}');")).success
    assert len(click.calls) == 1
    located = await js(runtime, "await t.getState({disableDiffing: true});")
    fresh = next(iter(backend.refs))
    assert located.success and fresh in located.content
    assert (await js(runtime, f"await t.click('{fresh}');")).success
    assert [call[0]["target"] for call in click.calls] == ["e2", "e1"]

    # A retained delta cannot stand in for its missing full observation.
    runtime.agent.messages[:] = [Message(role="tool", content=unchanged.content)]
    rebased = await js(runtime, "await t.getState();")
    assert rebased.success and "DOM: full" in rebased.content
    runtime.agent.messages.append(Message(role="tool", content=rebased.content))
    forced = await js(runtime, "await t.getState({disableDiffing: true});")
    assert forced.success and "DOM: full" in forced.content and "Unchanged content 28" in forced.content


@pytest.mark.asyncio
async def test_managed_new_page_large_delta_and_legacy_host_return_full(runtime):
    content, receipt = managed_snapshot(['- button "Old" [ref=e1]'])
    snapshot = RecordingTool("managed_browser_snapshot", content, raw_output=receipt)
    runtime.agent.tools = {snapshot.name: snapshot}
    code = "let b = await cua.getBrowser('managed'); let t = await b.getTab('current');"
    for page, replacement in ((1, []), (1, ['- link "New" [ref=e2]']), (2, ['- link "New" [ref=e2]'])):
        if replacement:
            snapshot.content, snapshot.raw_output = managed_snapshot(replacement, page=page)
        result = await js(runtime, code)
        assert result.success and "DOM: full" in result.content and "base=null" in result.content
        runtime.agent.messages.append(Message(role="tool", content=result.content))
        code = "await t.getState();"
    snapshot.raw_output = None
    first = await js(runtime, code)
    runtime.agent.messages.append(Message(role="tool", content=first.content))
    backend = runtime.realms["managed"].service.browser
    first_ref = next(iter(backend.refs))
    second = await js(runtime, code)
    assert first.success and second.success and "DOM: full" in second.content
    assert first_ref not in backend.refs


@pytest.mark.asyncio
@pytest.mark.parametrize("before,after,operation", [
    ('button "Archive" [ref=e3]', 'button "Delete" [ref=e3]', "click"),
    ('button "Archive" [ref=e3]', 'menuitem "Archive" [ref=e3]', "click"),
    ('button [ref=e3]', 'button [ref=e3]', "click"),
    ('link "View" [ref=e3] [cursor=pointer]:\n    - /url: "#first"',
     'link "View" [ref=e3] [cursor=pointer]:\n    - /url: "#second"', "click"),
    ('link "View" [ref=e3]', 'link "View" [ref=e3]', "click"),
    # Playwright renders text and password inputs with the same accessible name identically.
    ('textbox "Field" [ref=e3]', 'textbox "Field" [ref=e3]', "type"),
], ids=["name", "role", "unnamed-button", "url", "missing-url", "hidden-input-type"])
async def test_managed_repurposed_or_ambiguous_node_rejects_old_ref_before_dispatch(
    runtime, before, after, operation,
):
    def page(node):
        return managed_snapshot([
            '- generic [ref=e1]:', f'  - {node}', '  - button "Keep" [ref=e5]',
            '  - link "Keep" [ref=e6]:', '    - /url: "#same"',
        ])

    content, receipt = page(before)
    snapshot = RecordingTool("managed_browser_snapshot", content, raw_output=receipt)
    action = RecordingTool(f"managed_browser_{operation}")
    runtime.agent.tools = {tool.name: tool for tool in (snapshot, action)}
    first = await js(runtime, "const b = await cua.getBrowser('managed'); const t = await b.getTab('current');")
    assert first.success
    backend = runtime.realms["managed"].service.browser
    _, old, button, link = backend.refs
    runtime.agent.messages.append(Message(role="tool", content=first.content))
    snapshot.content, _ = page(after)
    refreshed = await js(runtime, "await t.getState();")
    assert refreshed.success
    assert button not in backend.refs and link not in backend.refs

    def command(ref):
        return f"await t.fill('{ref}', 'sample')" if operation == "type" else f"await t.click('{ref}')"

    rejected = await js(runtime, command(old))
    assert not rejected.success and "StaleObservation" in rejected.error and not action.calls
    full = await js(runtime, "await t.getState({disableDiffing: true});")
    fresh = list(backend.refs)[1]
    assert fresh != old and fresh in full.content
    assert (await js(runtime, command(fresh))).success
    assert [args["target"] for args, _ in action.calls] == ["e3"]


@pytest.mark.asyncio
async def test_managed_slash_names_expose_only_real_node_refs(runtime):
    content, receipt = managed_snapshot([
        '- link /docs/ [ref=e2] [cursor=pointer]',
        "  - 'link /a/b/ [active] [ref=e3]'",
        '- button / [ref=e4]',
        '- link /text [ref=e88] here/ [ref=e5]',
        '- button "Other [ref=e99]" [ref=e6]',
        "- 'link /text/ [ref=e87]: here/ [ref=e7]'",
        '- link /text/ [ref=e86] [active] / [ref=e8]: / [ref=e85]',
        '- paragraph: /docs/ [ref=e77]',
    ])
    snapshot = RecordingTool("managed_browser_snapshot", content, raw_output=receipt)
    click = RecordingTool("managed_browser_click")
    runtime.agent.tools = {tool.name: tool for tool in (snapshot, click)}
    first = await js(runtime, "const b = await cua.getBrowser('managed'); const t = await b.getTab('current');")
    backend = runtime.realms["managed"].service.browser
    assert first.success and [item[0] for item in backend.refs.values()] == [f"e{i}" for i in range(2, 9)]
    ref = next(iter(backend.refs))
    assert f"- link /docs/ [ref={ref}]" in first.content
    assert (await js(runtime, f"await t.click('{ref}');")).success
    assert click.calls[0][0]["target"] == "e2"


@pytest.mark.asyncio
@pytest.mark.parametrize("native", ["e1", "f1e2"])
async def test_managed_framed_full_snapshots_rotate_refs_and_keep_document_guard(runtime, native):
    content, receipt = managed_snapshot(['- iframe [ref=e1]:', '  - link /docs/ [ref=f1e2]'])
    stamp = receipt["mcp_structured_content"]["raccoonManagedSnapshot"]
    stamp["stableRefs"] = False
    snapshot = RecordingTool("managed_browser_snapshot", content, raw_output=receipt)

    class GuardedClick(RecordingTool):
        async def execute(self, **arguments):
            expected = current_browser_page_identity()
            if expected and expected["documentId"] != stamp["documentId"]:
                return ToolResult(success=False, error="StaleObservation: document changed")
            return await super().execute(**arguments)

    click = GuardedClick("managed_browser_click")
    runtime.agent.tools = {tool.name: tool for tool in (snapshot, click)}
    first = await js(runtime, "const b = await cua.getBrowser('managed'); const t = await b.getTab('current');")
    backend = runtime.realms["managed"].service.browser
    assert first.success and "DOM: full" in first.content
    old = set(backend.refs)
    runtime.agent.messages.append(Message(role="tool", content=first.content))
    refreshed = await js(runtime, "await t.getState();")
    assert refreshed.success and "DOM: full" in refreshed.content and old.isdisjoint(backend.refs)
    ref = next(key for key, target in backend.refs.items() if target[0] == native)
    stamp["documentId"] = str(uuid.uuid4())
    rejected = await js(runtime, f"await t.click('{ref}');")
    assert not rejected.success and "StaleObservation" in rejected.error and not click.calls
    assert (await js(runtime, "await t.getState();")).success
    fresh = next(key for key, target in backend.refs.items() if target[0] == native)
    assert (await js(runtime, f"await t.click('{fresh}');")).success
    assert click.calls[0][0]["target"] == native


@pytest.mark.asyncio
async def test_managed_same_url_reload_never_retargets_old_ref(runtime):
    rows = ['- button "Same label" [ref=e1]']
    old_content, old_receipt = managed_snapshot(rows)
    new_content, new_receipt = managed_snapshot(rows, document=3)
    snapshot = RecordingTool("managed_browser_snapshot", old_content, raw_output=old_receipt)

    class DocumentGuardedClick(RecordingTool):
        async def execute(self, **arguments):
            expected = current_browser_page_identity()
            assert expected and expected["documentId"]
            if expected["documentId"] != snapshot.raw_output["mcp_structured_content"]["raccoonManagedSnapshot"]["documentId"]:
                return ToolResult(success=False, error="StaleObservation: document changed")
            return await super().execute(**arguments)

    click = DocumentGuardedClick("managed_browser_click")
    runtime.agent.tools = {tool.name: tool for tool in (snapshot, click)}
    first = await js(runtime, "const b = await cua.getBrowser('managed'); const t = await b.getTab('current');")
    assert first.success
    runtime.agent.messages.append(Message(role="tool", content=first.content))
    backend = runtime.realms["managed"].service.browser
    old_ref = next(iter(backend.refs))
    snapshot.content, snapshot.raw_output = new_content, new_receipt
    rejected = await js(runtime, f"await t.click('{old_ref}');")
    assert not rejected.success and "document changed" in rejected.error and click.calls == []
    refreshed = await js(runtime, "await t.getState();")
    assert refreshed.success and "DOM: full" in refreshed.content
    rejected = await js(runtime, f"await t.click('{old_ref}');")
    assert not rejected.success and "StaleObservation" in rejected.error and click.calls == []
    fresh_ref = next(iter(backend.refs))
    assert fresh_ref != old_ref
    assert (await js(runtime, f"await t.click('{fresh_ref}');")).success
    assert len(click.calls) == 1


@pytest.mark.asyncio
async def test_user_backend_accepts_browser_requests_without_fixed_phrase_matching(runtime):
    snapshot = RecordingTool("user_browser_snapshot", json.dumps({"ok": True, "data": {"elements": [{"ref": "snapshot:e4"}]}}))
    click = RecordingTool("user_browser_click")
    runtime.agent.tools = {t.name: t for t in (snapshot, click)}
    runtime.turn_text = "查看我的Google浏览器打开的页面"
    result = await js(runtime, "let b = await cua.getBrowser('user'); let t = await b.getTab('current');", "user")
    assert result.success, result.error
    ref = next(iter(runtime.realms["user"].service.browser.refs))
    result = await js(runtime, f"await t.click('{ref}');", "user")
    assert result.success, result.error
    assert click.calls[0][0] == {"ref": "snapshot:e4"}


_USER_TAB = "dddddddd-aaaa-4444-9999-000000000001:17"


def user_snapshot(rows, *, sequence, tab=_USER_TAB, document=1, registry="a" * 32):
    snapshot_id = f"snap-{sequence}"
    elements = [{"ref": f"{snapshot_id}:e{index}", "nodeKey": key, "name": name}
                for index, (key, name) in enumerate(rows, 1)]
    return json.dumps({"ok": True, "source": "browser_connector", "request_id": f"gateway-{sequence}",
        "session_id": f"gateway-session-{sequence}", "metrics": {"duration_ms": sequence}, "data": {
        "url": "https://example.test/form", "title": "Form", "tabBinding": tab,
        "snapshotVersion": 1, "documentId": str(uuid.UUID(int=document)),
        "registryId": registry, "snapshotId": snapshot_id, "elements": elements,
    }})


def dom_snapshot_tool(mode, content, receipt=None):
    snapshot = RecordingTool(f"{mode}_browser_snapshot", content, raw_output=receipt)
    if mode == "user":
        snapshot.parameters = {"type": "object", "properties": {"expected_tab": {"type": "string"}}}
    return snapshot


def record_user_observation(runtime, result):
    assert result._user_browser_tab == _USER_TAB
    runtime.agent.messages.append(Message(
        role="tool", name="browser_repl_js", content=result.content, user_browser_tab=result._user_browser_tab,
    ))


def dom_snapshot_reply(mode, labels, sequence):
    if mode == "managed":
        return managed_snapshot([
            f"- button {json.dumps(label)} [ref=e{index}]"
            for index, label in enumerate(labels, start=1)
        ])
    return user_snapshot(list(enumerate(labels, start=1)), sequence=sequence), None


def store_browser_result(runtime, result, storage, call_id, mode):
    from box_agent.tools.engine.results import ToolResultPipelineInput, process_tool_result

    return process_tool_result(ToolResultPipelineInput(
        messages=runtime.agent.messages,
        tool_call_id=call_id,
        tool_name="browser_repl_js",
        arguments={"mode": mode},
        result=result,
        visible_content=result.content,
        visible_error=result.error,
        result_storage=storage,
    )).tool_message


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,case", [
    ("managed", "record"), ("user", "record"), ("managed", "submit"), ("managed", "base"),
])
async def test_refresh_rejects_old_ref_even_when_control_looks_identical(runtime, mode, case):
    # Only managed exposes the row label. Neither the button type nor the
    # document's base URL is part of Playwright's ARIA snapshot.
    def page(record):
        if mode == "user":
            return user_snapshot([(1, "Details")], sequence=record), None
        controls = {
            "record": [f'- row "Record {record}":', '  - button "Details" [ref=e7]'],
            "submit": ['- button "Continue" [ref=e7]'],
            "base": ['- link "Details" [ref=e7]:', '  - /url: item'],
        }
        return managed_snapshot(controls[case] + [f"- paragraph: Row {i}" for i in range(30)])

    snapshot = dom_snapshot_tool(mode, *page(1))
    click = RecordingTool(f"{mode}_browser_click", json.dumps({
        "ok": True, "source": "browser_connector", "data": {"tabBinding": _USER_TAB},
    }))
    click.parameters = {"type": "object", "properties": {"expected_tab": {"type": "string"}}}
    runtime.agent.tools = {tool.name: tool for tool in (snapshot, click)}
    runtime.turn_text = "点击当前页面中的按钮"
    first = await js(runtime, f"const b = await cua.getBrowser('{mode}'); const t = await b.getTab('current');", mode)
    assert first.success
    backend = runtime.realms[mode].service.browser
    old = next(iter(backend.refs))
    if mode == "user":
        record_user_observation(runtime, first)
    else:
        runtime.agent.messages.append(Message(role="tool", content=first.content))
    snapshot.content, snapshot.raw_output = page(2)
    updated = await js(runtime, "await t.getState()", mode)
    expected = "diff" if (mode, case) == ("managed", "record") else "unchanged"
    assert updated.success and f"DOM: {expected}" in updated.content
    rejected = await js(runtime, f"await t.click('{old}')", mode)
    assert not rejected.success and "StaleObservation" in rejected.error and not click.calls

    full = await js(runtime, "await t.getState({disableDiffing: true})", mode)
    fresh = next(iter(backend.refs))
    assert full.success and fresh != old and fresh in full.content
    assert (await js(runtime, f"await t.click('{fresh}')", mode)).success
    assert len(click.calls) == 1
    if mode == "user":
        assert click.calls[0][0] == {"ref": "snap-2:e1", "expected_tab": _USER_TAB}
    else:
        assert click.calls[0][0]["target"] == "e7"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["managed", "user"])
async def test_dom_delta_ignores_ref_rotation_and_exposes_only_current_action_refs(runtime, mode):
    labels = [f"Item {i}" for i in range(100)]
    snapshot = dom_snapshot_tool(mode, *dom_snapshot_reply(mode, labels, 1))
    runtime.agent.tools = {snapshot.name: snapshot}
    runtime.turn_text = "读取当前页面"
    result = await js(runtime, f"const b = await cua.getBrowser('{mode}'); const t = await b.getTab('current');", mode)
    assert result.success
    backend = runtime.realms[mode].service.browser
    full_size = len(result.content)
    for sequence, expected in [(2, "unchanged"), (3, "diff")]:
        original = set(backend.refs)
        if mode == "user":
            record_user_observation(runtime, result)
        else:
            runtime.agent.messages.append(Message(role="tool", content=result.content))
        if sequence == 3:
            labels[50] = "Renamed"
        snapshot.content, snapshot.raw_output = dom_snapshot_reply(mode, labels, sequence)
        result = await js(runtime, "await t.getState()", mode)
        assert result.success and f"DOM: {expected}" in result.content
        assert len(result.content) < full_size // 4
        assert "Item 99" not in result.content and original.isdisjoint(backend.refs)
        assert all(ref not in result.content for ref in original)
    added = next(line for line in result.content.splitlines() if line.startswith("+") and "Renamed" in line)
    removed = next(line for line in result.content.splitlines() if line.startswith("-") and "Item 50" in line)
    assert list(backend.refs)[50] in added and "ref" not in removed
    assert "nodeKey" not in result.content and "[ref=e51]" not in result.content


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["managed", "user"])
async def test_persisted_browser_full_preview_requires_full_refresh_and_fresh_refs(runtime, mode):
    from box_agent.tool_result_storage import ToolResultStorage, is_persisted_output

    labels = [f"Row {index} " + "x" * 250 for index in range(96)]
    labels[48] = "Middle control"
    content, receipt = dom_snapshot_reply(mode, labels, 1)
    snapshot = dom_snapshot_tool(mode, content, receipt)
    click = RecordingTool(f"{mode}_browser_click", json.dumps({
        "ok": True, "source": "browser_connector", "data": {"tabBinding": _USER_TAB},
    }))
    click.parameters = {"type": "object", "properties": {"expected_tab": {"type": "string"}}}
    runtime.agent.tools = {tool.name: tool for tool in (snapshot, click)}
    runtime.turn_text = "点击当前页面中的按钮"
    storage = ToolResultStorage(runtime.workspace)

    assert (await js(runtime, f"const b = await cua.getBrowser('{mode}');", mode)).success
    first = await js(runtime, "const t = await b.getTab('current');", mode)
    assert first.success and "DOM: full" in first.content and "Middle control" in first.content
    backend = runtime.realms[mode].service.browser
    ref = list(backend.refs)[48]
    preview = store_browser_result(runtime, first, storage, "first", mode)
    assert is_persisted_output(preview.content)
    assert "DOM: full" in preview.content and "Middle control" not in preview.content

    snapshot.content, snapshot.raw_output = dom_snapshot_reply(mode, labels, 2)
    second = await js(runtime, "await t.getState();", mode)
    assert second.success and "DOM: full" in second.content and "base=null" in second.content
    assert "Middle control" in second.content and ref not in backend.refs
    second_ref = list(backend.refs)[48]
    store_browser_result(runtime, second, storage, "second", mode)

    snapshot.content, snapshot.raw_output = dom_snapshot_reply(mode, labels, 3)
    if mode == "managed":
        find_ref = r"s.dom.text.split('\n').find(line => line.includes('Middle control')).match(/\[ref=([^\]]+)\]/)[1]"
    else:
        find_ref = "JSON.parse(s.dom.text).data.elements.find(row => row.name === 'Middle control').ref"
    selected = await js(runtime, f"const s = await t.getState({{emit: false}}); nodeRepl.write({find_ref});", mode)
    assert selected.success and selected.content == list(backend.refs)[48]
    assert selected.content not in {ref, second_ref}
    store_browser_result(runtime, selected, storage, "target-only", mode)
    action = await js(runtime, f"await t.click({json.dumps(selected.content)});", mode)
    assert action.success, action.error
    if mode == "managed":
        assert click.calls[0][0]["target"] == "e49"
    else:
        assert click.calls[0][0] == {"ref": "snap-3:e49", "expected_tab": _USER_TAB}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["managed", "user"])
async def test_aggregate_browser_delta_preview_cannot_anchor_later_observations(runtime, mode):
    from box_agent.tool_result_storage import ToolResultStorage, is_persisted_output

    labels = [f"Row {index} " + "x" * 200 for index in range(40)]
    content, receipt = dom_snapshot_reply(mode, labels, 1)
    snapshot = dom_snapshot_tool(mode, content, receipt)
    runtime.agent.tools = {snapshot.name: snapshot}
    runtime.turn_text = "读取当前页面"
    storage = ToolResultStorage(runtime.workspace, aggregate_budget=1500)

    assert (await js(runtime, f"const b = await cua.getBrowser('{mode}');", mode)).success
    first = await js(runtime, "const t = await b.getTab('current');", mode)
    assert first.success and "DOM: full" in first.content
    full = store_browser_result(runtime, first, storage, "first", mode)
    assert not is_persisted_output(full.content)
    runtime.agent.messages.append(Message(role="assistant", content="Read the changed control."))
    ref = next(iter(runtime.realms[mode].service.browser.refs))

    labels[6] = "Changed beginning " + "y" * 1000 + " Middle changed " + "z" * 1000
    snapshot.content, snapshot.raw_output = dom_snapshot_reply(mode, labels, 2)
    changed = await js(runtime, "await t.getState();", mode)
    assert changed.success and "DOM: diff" in changed.content and "Middle changed" in changed.content
    delta = store_browser_result(runtime, changed, storage, "delta", mode)
    assert not is_persisted_output(delta.content)
    budget = storage.enforce_fresh_budget(runtime.agent.messages, tools=runtime.agent.tools)
    assert budget.persisted_count == 1
    preview = runtime.agent.messages[-1].model_content()
    assert is_persisted_output(preview)
    assert "DOM: diff" in preview and "Middle changed" not in preview

    snapshot.content, snapshot.raw_output = dom_snapshot_reply(mode, labels, 3)
    rebased = await js(runtime, "await t.getState();", mode)
    assert rebased.success and "DOM: full" in rebased.content and "base=null" in rebased.content
    assert "Middle changed" in rebased.content and ref not in runtime.realms[mode].service.browser.refs


@pytest.mark.asyncio
async def test_browser_delivery_failure_preview_cannot_anchor_later_observations(runtime, monkeypatch):
    from box_agent.tool_result_storage import ToolResultStorage

    labels = [f"Row {index} " + "x" * 140 for index in range(44)]
    labels[22] = "Middle control"
    content, receipt = dom_snapshot_reply("managed", labels, 1)
    snapshot = RecordingTool("managed_browser_snapshot", content, raw_output=receipt)
    runtime.agent.tools = {snapshot.name: snapshot}
    storage = ToolResultStorage(runtime.workspace)

    def fail_delivery(**_):
        raise OSError("fixture delivery failure")

    monkeypatch.setattr(storage, "prepare_delivery", fail_delivery)
    assert (await js(runtime, "const b = await cua.getBrowser('managed');")).success
    first = await js(runtime, "const t = await b.getTab('current');")
    assert first.success and "DOM: full" in first.content and "Middle control" in first.content
    preview = store_browser_result(runtime, first, storage, "first", "managed").model_content()
    assert "Output delivery failed" in preview and "...[preview omitted]..." in preview
    assert "DOM: full" in preview and "Middle control" not in preview

    rebased = await js(runtime, "await t.getState();")
    assert rebased.success and "DOM: full" in rebased.content and "base=null" in rebased.content
    assert "Middle control" in rebased.content


@pytest.mark.asyncio
async def test_user_diff_uses_latest_connector_ref_and_keeps_tab_scope(runtime):
    rows = [(1, "Expand"), *((i, f"Unchanged field {i}") for i in range(2, 21))]
    snapshot = dom_snapshot_tool("user", user_snapshot(rows, sequence=1))
    click = RecordingTool("user_browser_click", json.dumps({
        "ok": True, "source": "browser_connector", "data": {"tabBinding": _USER_TAB},
    }))
    click.parameters = {"type": "object", "properties": {"expected_tab": {"type": "string"}}}
    runtime.agent.tools = {tool.name: tool for tool in (snapshot, click)}
    runtime.turn_text = "点击我浏览器当前页面中的展开按钮"
    bound = await js(runtime, "const b = await cua.getBrowser('user'); const t = await b.getTab('current');", "user")
    assert bound.success and "DOM: full" in bound.content and "Unchanged field 20" in bound.content
    assert _USER_TAB not in bound.content and "snap-1" not in bound.content and "nodeKey" not in bound.content
    assert "gateway-session-1" not in bound.content and "registryId" not in bound.content
    backend = runtime.realms["user"].service.browser
    ref = next(iter(backend.refs))
    record_user_observation(runtime, bound)

    rows.insert(0, (50, "New option"))
    snapshot.content = user_snapshot(rows, sequence=2)
    delta = await js(runtime, "await t.getState();", "user")
    assert snapshot.calls[-1][0] == {"expected_tab": _USER_TAB}
    assert delta.success and "DOM: diff" in delta.content and "New option" in delta.content
    assert "Unchanged field 20" not in delta.content
    record_user_observation(runtime, delta)
    assert not (await js(runtime, f"await t.click('{ref}');", "user")).success
    assert not click.calls
    fresh = list(backend.refs)[1]
    assert fresh in delta.content and (await js(runtime, f"await t.click('{fresh}');", "user")).success
    assert click.calls == [({"ref": "snap-2:e2", "expected_tab": _USER_TAB}, None)]
    assert not (await js(runtime, f"await t.click('{fresh}');", "user")).success
    assert len(click.calls) == 1

    snapshot.content = user_snapshot(rows, sequence=3)
    unchanged = await js(runtime, "await t.getState();", "user")
    assert unchanged.success and "DOM: unchanged" in unchanged.content
    assert ref not in backend.refs and fresh not in backend.refs
    record_user_observation(runtime, unchanged)
    snapshot.content = user_snapshot(rows, sequence=4, document=2)
    reload = await js(runtime, "await t.getState();", "user")
    assert reload.success and "DOM: full" in reload.content and ref not in backend.refs
    assert not (await js(runtime, f"await t.click('{ref}');", "user")).success
    assert len(click.calls) == 1
    current_ref = next(iter(backend.refs))
    record_user_observation(runtime, reload)
    snapshot.content = user_snapshot(rows, sequence=5, document=2, registry="b" * 32)
    new_registry = await js(runtime, "await t.getState();", "user")
    assert new_registry.success and "DOM: full" in new_registry.content and current_ref not in backend.refs


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"name": "Archive"}, {"role": "checkbox"}, {"href": "https://example.test/new"}, {"type": "email"},
])
async def test_user_repurposed_node_rejects_previous_ref_after_refresh(runtime, change):
    rows = [(1, "Preview"), (2, "Unchanged")]
    snapshot = dom_snapshot_tool("user", user_snapshot(rows, sequence=1))
    click = RecordingTool("user_browser_click", json.dumps({
        "ok": True, "source": "browser_connector", "data": {"tabBinding": _USER_TAB},
    }))
    click.parameters = {"type": "object", "properties": {"expected_tab": {"type": "string"}}}
    runtime.agent.tools = {tool.name: tool for tool in (snapshot, click)}
    runtime.turn_text = "点击我浏览器当前页面中的按钮"
    first = await js(runtime, "const b = await cua.getBrowser('user'); const t = await b.getTab('current');", "user")
    assert first.success
    backend = runtime.realms["user"].service.browser
    old, unchanged = backend.refs
    record_user_observation(runtime, first)
    payload = json.loads(user_snapshot(rows, sequence=2))
    payload["data"]["elements"][0].update(change)
    payload["data"]["elements"][1]["disabled"] = False
    snapshot.content = json.dumps(payload)
    assert (await js(runtime, "await t.getState();", "user")).success
    assert old not in backend.refs and unchanged not in backend.refs
    rejected = await js(runtime, f"await t.click('{old}');", "user")
    assert not rejected.success and "StaleObservation" in rejected.error and not click.calls
    fresh = next(iter(backend.refs))
    assert (await js(runtime, f"await t.click('{fresh}');", "user")).success
    assert click.calls == [({"ref": "snap-2:e1", "expected_tab": _USER_TAB}, None)]


@pytest.mark.asyncio
async def test_user_stable_ref_cannot_act_on_switched_tab_or_override_continuation(runtime):
    another_tab = _USER_TAB.replace(":17", ":18")
    runtime.turn_text = "填写我浏览器当前页面中的姓名"
    snapshot = dom_snapshot_tool("user", user_snapshot([(1, "Name")], sequence=1))

    class CurrentTabFill(RecordingTool):
        active = _USER_TAB

        async def execute(self, **arguments):
            assert arguments["expected_tab"] == _USER_TAB
            if arguments["expected_tab"] != self.active:
                return ToolResult(success=False, error="tab_mismatch")
            return await super().execute(**arguments)

    fill = CurrentTabFill("user_browser_fill")
    fill.parameters = {"type": "object", "properties": {"expected_tab": {"type": "string"}}}
    runtime.agent.tools = {tool.name: tool for tool in (snapshot, fill)}
    bound = await js(runtime, "const b = await cua.getBrowser('user'); const t = await b.getTab('current');", "user")
    assert bound.success
    record_user_observation(runtime, bound)
    backend = runtime.realms["user"].service.browser
    ref = next(iter(backend.refs))
    fill.active = another_tab
    refused = await js(runtime, f"await t.fill('{ref}', 'Test');", "user")
    assert not refused.success and "tab_mismatch" in refused.error and not fill.calls

    fill.active = _USER_TAB
    assert (await js(runtime, "await t.getState();", "user")).success
    ref = next(iter(backend.refs))
    runtime.agent.messages.extend([
        Message(role="user", content="查看 Chrome 当前页面"),
        Message(role="tool", content="Read another tab", user_browser_tab=another_tab),
        Message(role="user", content="继续"),
    ])
    runtime.turn_text = "继续"
    refused = await js(runtime, f"await t.fill('{ref}', 'Test');", "user")
    assert not refused.success and "BROWSER_TARGET_MISMATCH" in refused.error and not fill.calls


@pytest.mark.asyncio
async def test_user_legacy_snapshots_keep_full_text_and_one_snapshot_refs(runtime):
    snapshot = dom_snapshot_tool("user", json.dumps({
        "ok": True, "source": "browser_connector", "data": {"tabBinding": _USER_TAB,
            "elements": [{"ref": "legacy:e1", "name": "Save"}]},
    }))
    runtime.agent.tools = {snapshot.name: snapshot}
    runtime.turn_text = "读取当前页面"
    first = await js(runtime, "const b = await cua.getBrowser('user'); const t = await b.getTab('current');", "user")
    assert first.success and "DOM: full" in first.content and "Save" in first.content
    backend = runtime.realms["user"].service.browser
    old = next(iter(backend.refs))
    record_user_observation(runtime, first)
    second = await js(runtime, "await t.getState();", "user")
    assert second.success and "DOM: full" in second.content and "base=null" in second.content
    assert old not in backend.refs


@pytest.mark.asyncio
async def test_user_confirmed_url_read_returns_gateway_body_without_active_page_access(runtime):
    url = "https://www.iana.org/domains/reserved"
    body = {"url": url, "mode": "full", "title": "Reserved Domains", "content": "测试 測試 テスト"}
    navigate = RecordingTool("user_browser_open_tab_and_read", json.dumps({
        "ok": True, "source": "browser_connector", "data": body,
    }))
    snapshot = RecordingTool("user_browser_snapshot", '{"ok":true,"data":{"elements":[]}}')
    read = RecordingTool("user_browser_read_current_page")
    runtime.agent.tools = {tool.name: tool for tool in (navigate, snapshot, read)}
    runtime.turn_text = "用户选择：“在你的 Chrome 里打开 IANA 页面读取”（option_id=open_in_user_browser）。请按该选择继续原任务。"
    result = await js(runtime, f"var b = await cua.getBrowser('user'); var page = await b.openAndRead('{url}');", "user")
    assert result.success and body["content"] in result.content
    assert navigate.calls == [({"url": url}, None)]
    assert result.raw_output["operations"] == [{"tool": navigate.name, "success": True}]
    assert (await js(runtime, "nodeRepl.write(page.title)", "user")).content == body["title"]
    observed = await js(runtime, "await b.getTab('current')", "user")
    assert observed.success, observed.error
    assert len(snapshot.calls) == 1 and not read.calls

    navigate.content = '{"ok":false,"error":"url_mismatch"}'
    mismatch = await js(runtime, f"await b.openAndRead('{url}')", "user")
    assert not mismatch.success and "url_mismatch" in mismatch.error
    assert len(snapshot.calls) == 1 and not read.calls

    managed = await js(runtime, "nodeRepl.write(typeof (await cua.getBrowser('managed')).openAndRead)")
    assert managed.success and managed.content.splitlines()[-1] == "undefined"
    assert len(navigate.calls) == 2

    runtime.turn_text = "读取当前页面"
    assert (await js(runtime, "var tab = await b.getTab('current');", "user")).success
    navigate.content = json.dumps({"ok": True, "source": "browser_connector", "data": body})
    result = await js(runtime, f"var opened = await tab.goto('{url}'); nodeRepl.write(opened.title);", "user")
    assert result.success and body["content"] in result.content and body["title"] in result.content
    assert not read.calls


@pytest.mark.asyncio
async def test_user_read_text_uses_only_the_current_page_connector(runtime):
    from box_agent.schema import Message

    identity = "dddddddd-aaaa-4444-9999-000000000001:17"
    snapshot = RecordingTool("user_browser_snapshot", json.dumps({
        "ok": True, "source": "browser_connector",
        "data": {"tabBinding": identity, "elements": [{"ref": "snapshot:e1"}]},
    }))
    body = {"mode": "full", "url": "https://example.test/article", "title": "Article",
            "content": "The body contains a unique phrase.", "truncated": False,
            "metadata": {"tabBinding": identity}}
    envelope = {"ok": True, "source": "browser_connector", "session_id": "private",
                "data": body}
    read = RecordingTool("user_browser_read_current_page", json.dumps(envelope))
    read.parameters = {"type": "object", "properties": {"expected_tab": {"type": "string"}},
                       "additionalProperties": False}
    click = RecordingTool("user_browser_click")
    runtime.agent.tools = {tool.name: tool for tool in (snapshot, read, click)}
    runtime.turn_text = "读一下我浏览器当前标签页的正文"
    observed = await js(runtime, "var b = await cua.getBrowser('user'); var t = await b.getTab('current');", "user")
    assert observed.success and observed._user_browser_tab == identity
    runtime.agent.messages.append(Message(role="tool", name="browser_repl_js", content=observed.content,
                                          user_browser_tab=observed._user_browser_tab))
    ref = next(iter(runtime.realms["user"].service.browser.refs))

    token = set_browser_host_binding("current-turn")
    try:
        result = await js(runtime, "var article = await t.readText(); nodeRepl.write(article.content);", "user")
    finally:
        reset_browser_host_binding(token)
    assert result.success and body["content"] in result.content and body["url"] in result.content
    assert 'session_id' not in result.content
    assert read.calls == [({"expected_tab": identity}, "current-turn")]
    assert result.raw_output["operations"] == [{"tool": read.name, "success": True}]
    stale = await js(runtime, f"await t.click('{ref}');", "user")
    assert not stale.success and "StaleObservation" in stale.error and not click.calls

    injected = await js(runtime, "await t.readText({url: 'https://other.test', tabId: 2});", "user")
    assert not injected.success and "InvalidArguments" in injected.error
    assert len(read.calls) == 1
    runtime.turn_text = "把刚才的文章内容逐项对照"
    continued = await js(runtime, "await t.readText();", "user")
    assert continued.success and len(read.calls) == 2

    runtime.turn_text = "继续读当前页面"
    envelope["data"] = {"mode": "chunked", "title": "Long article", "outline": [{"heading": "First part"}],
                        "summaryHint": "Partial material", "truncated": True,
                        "metadata": {"tabBinding": identity}}
    read.content = json.dumps(envelope)
    partial = await js(runtime, "await t.readText();", "user")
    assert partial.success and "First part" in partial.content and "truncated: true" in partial.content
    envelope["source"] = "playwright"
    read.content = json.dumps(envelope)
    wrong_source = await js(runtime, "await t.readText();", "user")
    assert not wrong_source.success and "BROWSER_TARGET_MISMATCH" in wrong_source.error

    async def unavailable(**arguments):
        return ToolResult(success=False, error="extension_not_connected")

    read.execute = unavailable
    disconnected = await js(runtime, "await t.readText();", "user")
    assert not disconnected.success and "extension_not_connected" in disconnected.error

    managed_snapshot = RecordingTool("managed_browser_snapshot", "button [ref=e1]")
    runtime.agent.tools[managed_snapshot.name] = managed_snapshot
    before = len(read.calls)
    managed = await js(runtime, """
        var t = await (await cua.getBrowser('managed')).getTab('current');
        nodeRepl.write(typeof t.readText);
    """)
    assert managed.success and managed.content.splitlines()[-1] == "undefined"
    assert len(read.calls) == before


@pytest.mark.asyncio
async def test_internal_calls_apply_capability_gates(runtime):
    tool = RecordingTool("managed_browser_snapshot", "button [ref=e1]")
    runtime.agent.tools = {tool.name: tool}
    class Deny:
        async def check_invocation(self, name, args):
            return SimpleNamespace(code="DENIED", message="revoked")
    context = ToolInvocationContext(capability_gates=(Deny(),))
    result = await js(runtime, "let b = await cua.getBrowser('managed'); await b.getTab('current')", context=context)
    assert not result.success and "DENIED" in result.error
    assert tool.calls == []


@pytest.mark.asyncio
async def test_backend_failure_is_visible_and_does_not_replay(runtime):
    snapshot = RecordingTool("managed_browser_snapshot", "button [ref=e1]")
    click = RecordingTool("managed_browser_click", success=False)
    runtime.agent.tools = {t.name: t for t in (snapshot, click)}
    await js(runtime, "let b = await cua.getBrowser('managed'); let t = await b.getTab('current');")
    ref = next(iter(runtime.realms["managed"].service.browser.refs))
    result = await js(runtime, f"await t.click('{ref}')")
    assert not result.success and "backend refused" in result.error
    assert len(click.calls) == 1
    assert result.raw_output["operations"] == [{"tool": click.name, "success": False}]


@pytest.mark.asyncio
async def test_connector_revocation_prevents_internal_dispatch(runtime):
    from box_agent.tools.mcp_tool_catalog import MCPToolCatalog
    from box_agent.tools.mcp_tool_search import MCPToolExposureManager
    from collections import OrderedDict
    from tests.test_mcp_tool_search import FakeMCPTool
    catalog = MCPToolCatalog()
    backend = FakeMCPTool("user_browser_read_current_page", "browser-gateway", connector_id="user-connector")
    catalog.replace_server("browser-gateway", [backend])
    allowed = {"user-connector"}
    exposure = MCPToolExposureManager(catalog, OrderedDict(), allowed_connector_ids_provider=lambda: frozenset(allowed))
    runtime.agent.mcp_tool_exposure = exposure
    assert runtime._resolve(backend.name)[0] is backend
    allowed.clear()
    with pytest.raises(ValueError, match="CapabilityDenied"):
        runtime._resolve(backend.name)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "browser_methods", "tab_methods"),
    [
        (
            "managed",
            {"getTab", "listTabs", "newTab"},
            {
                "getState", "goto", "click", "fill", "activate", "close", "scroll", "pressKey",
                "hover", "uploadFile", "evaluate", "getScreenshot", "getStateAndScreenshot",
                "handleDialog", "waitForText", "back", "selectOption",
            },
        ),
        (
            "user",
            {"getTab", "openAndRead"},
            {"getState", "goto", "click", "fill", "readText"},
        ),
    ],
)
async def test_browser_objects_expose_exactly_the_methods_advertised_by_their_mode(
    runtime, mode, browser_methods, tab_methods,
):
    snapshot = (
        RecordingTool("managed_browser_snapshot", "button [ref=e1]")
        if mode == "managed"
        else RecordingTool("user_browser_snapshot", '{"ok":true,"data":{"elements":[]}}')
    )
    runtime.agent.tools = {snapshot.name: snapshot}
    runtime.turn_text = "查看当前页面"
    result = await js(runtime, f"""
        const browser = await cua.getBrowser('{mode}');
        const tab = await browser.getTab('current');
        const [{{browserMethods, tabMethods}}] = (await cua.getState({{emit: false}})).browsers;
        nodeRepl.write(JSON.stringify({{
            browser: Object.getOwnPropertyNames(Object.getPrototypeOf(browser)),
            tab: Object.getOwnPropertyNames(Object.getPrototypeOf(tab)),
            browserMethods,
            tabMethods,
            unsupported: [typeof tab.typeText, typeof tab.waitForLoad, typeof tab.waitForElement],
        }}));
    """, mode)
    assert result.success, result.error
    state = json.loads(result.content.splitlines()[-1])
    assert set(state["browser"]) == set(state["browserMethods"]) == browser_methods
    assert set(state["tab"]) == set(state["tabMethods"]) == tab_methods
    assert state["unsupported"] == ["undefined", "undefined", "undefined"]
    assert len(snapshot.calls) == 1


@pytest.mark.asyncio
async def test_unsupported_browser_methods_never_call_backend(runtime):
    snapshot = RecordingTool("user_browser_snapshot", '{"ok":true,"data":{"elements":[]}}')
    runtime.agent.tools = {snapshot.name: snapshot}
    runtime.turn_text = "查看当前页面"
    assert (await js(runtime, "let b = await cua.getBrowser('user'); let t = await b.getTab('current');", "user")).success
    for code in ("await b.listTabs()", "await t.evaluate('document.title')", "await t.hover('fake')",
                 "await t.pressKey('Tab')", "await t.scroll({deltaY: 20})", "await t.activate()",
                 "await t.close()", "await t.uploadFile(null, 'x.txt')", "await t.back()",
                 "await t.selectOption('fake', 'a')", "await t.waitForText('Ready')",
                 "await t.handleDialog({accept: false})"):
        result = await js(runtime, code, "user")
        assert not result.success and "is not a function" in result.error
    for code in ("await b.getTab('tab_other')", "await t.click('fake', {button: 'right'})"):
        result = await js(runtime, code, "user")
        assert not result.success and "UnsupportedCapability" in result.error
    assert len(snapshot.calls) == 1


@pytest.mark.asyncio
async def test_managed_tab_handles_route_and_expire_when_inventory_changes(runtime):
    pages = ["https://example.test/a", "https://example.test/b"]
    page_ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    active = 0
    snapshots = []

    class Tabs(RecordingTool):
        async def execute(self, action, index=None, url=None):
            nonlocal active
            self.calls.append((action, index))
            if action == "select":
                active = index
            elif action == "new":
                pages.append(url)
                page_ids.append(str(uuid.uuid4()))
                active = len(pages) - 1
            elif action == "close":
                pages.pop(index)
                page_ids.pop(index)
                active = 0
            rows = [f"- {i}:{' (current)' if active == i else ''} [Page {i}]({page})"
                    for i, page in enumerate(pages)]
            return ToolResult(success=True, content="### Result\n" + "\n".join(rows),
                              raw_output=host_tabs(pages, active=active, page_ids=page_ids))

    class Snapshot(RecordingTool):
        async def execute(self):
            snapshots.append(pages[active])
            return ToolResult(success=True, content="button [ref=e1]")

    tabs, snapshot = Tabs("managed_browser_tabs"), Snapshot("managed_browser_snapshot")
    click = RecordingTool("managed_browser_click")
    runtime.agent.tools = {t.name: t for t in (tabs, snapshot, click)}
    result = await js(runtime, """
        const browser = await cua.getBrowser('managed');
        const tabs = await browser.listTabs();
        const a = await browser.getTab(tabs[0].id);
        const b = await browser.getTab(tabs[1].id);
        const state = await b.getState();
        const ref = state.dom.text.match(/r_[a-zA-Z0-9_]+/)[0];
        await a.activate();
    """)
    assert result.success, result.error
    assert active == 0
    rejected = await js(runtime, "await a.click(ref)")
    assert not rejected.success and "StaleObservation" in rejected.error and click.calls == []
    assert snapshots == pages + [pages[1]]
    result = await js(runtime, """
        const c = await browser.newTab('https://example.test/c');
        if (typeof c.close !== 'function' || typeof c.readText !== 'undefined' ||
            typeof c.waitForLoad !== 'undefined') {
            throw Error('New tabs must expose only managed methods');
        }
        await c.close();
        const fresh = await browser.listTabs();
        const second = await browser.getTab(fresh[1].id);
    """)
    assert result.success, result.error
    assert ("close", 2) in tabs.calls
    rejected = await js(runtime, "await a.getState()")
    assert not rejected.success and "HandleScopeMismatch" in rejected.error
    pages.pop(0)  # external inventory change reuses the old index
    page_ids.pop(0)
    active = 0
    rejected = await js(runtime, "await second.pressKey('Tab')")
    assert not rejected.success and "StaleTab" in rejected.error


@pytest.mark.asyncio
async def test_browser_skill_bindings_work_across_modes_and_evaluate_requires_a_new_ref(runtime):
    from box_agent.plugins.repl.documentation import manual

    skill = Path(__file__).resolve().parents[1] / "box_agent/skills/browser-use/SKILL.md"
    example = json.loads(skill.read_text().split("```json\n", 1)[1].split("\n```", 1)[0])
    init = json.loads(example["arguments_json"])["code"]
    for mode in ("user", "managed"):
        code = init.replace("'managed'", repr(mode))
        assert code in manual("browser", mode)
        result = await js(runtime, code, mode)
        assert result.success, result.error

    snapshot = RecordingTool("managed_browser_snapshot", "button [ref=e1]")
    evaluate = RecordingTool("managed_browser_evaluate", "fixture")
    click = RecordingTool("managed_browser_click")
    runtime.agent.tools = {tool.name: tool for tool in (snapshot, evaluate, click)}
    assert (await js(runtime, "tab = await browser.getTab('current');")).success
    backend = runtime.realms["managed"].service.browser
    old_ref = next(iter(backend.refs))
    assert (await js(runtime, "await tab.evaluate('() => document.title');")).success
    rejected = await js(runtime, f"await tab.click('{old_ref}');")
    assert not rejected.success and "StaleObservation" in rejected.error and not click.calls
    assert (await js(runtime, "await tab.getState();")).success
    fresh_ref = next(iter(backend.refs))
    assert fresh_ref != old_ref
    assert (await js(runtime, f"await tab.click('{fresh_ref}');")).success
    assert len(click.calls) == 1


@pytest.mark.asyncio
async def test_refresh_in_same_cell_cannot_retarget_a_previous_ref(runtime):
    import re

    snapshot = RecordingTool("managed_browser_snapshot", "button Price [ref=e1]")
    click = RecordingTool("managed_browser_click")
    runtime.agent.tools = {tool.name: tool for tool in (snapshot, click)}
    first = await js(runtime, "var b = await cua.getBrowser('managed'); var t = await b.getTab('current');")
    assert first.success, first.error
    old = re.search(r"button Price \[ref=(r_\w+)\]", first.content)[1]
    snapshot.content = "button Other [ref=e1]\nbutton Price [ref=e2]"
    rejected = await js(runtime, f"await t.getState(); await t.click('{old}')")
    assert not rejected.success and "StaleObservation" in rejected.error
    assert not click.calls

    refreshed = await js(runtime, "await t.getState()")
    assert refreshed.success, refreshed.error
    current = re.search(r"button Price \[ref=(r_\w+)\]", refreshed.content)[1]
    assert (await js(runtime, f"await t.click('{current}')")).success
    assert [args["target"] for args, _ in click.calls] == ["e2"]


@pytest.mark.asyncio
async def test_managed_manual_price_example_preserves_page_escapes(runtime):
    from box_agent.plugins.repl.documentation import manual

    guide = manual("browser", "managed")
    code = next(block.split("\n```", 1)[0] for block in guide.split("```js\n")
                if block.startswith("await tab.evaluate(String.raw"))
    snapshot = RecordingTool("managed_browser_snapshot", "text [ref=e1]")
    evaluate = RecordingTool("managed_browser_evaluate", "[]")
    runtime.agent.tools = {tool.name: tool for tool in (snapshot, evaluate)}
    assert (await js(runtime, "var b = await cua.getBrowser('managed'); var tab = await b.getTab('current');")).success
    result = await js(runtime, code)
    assert result.success, result.error
    # Parse and execute the exact string received by the mock Playwright tool in a second JS context.
    page_expression = evaluate.calls[0][0]["function"]
    fixture = "价格\n10999 元\n12s元\n其他\n999元"
    script = ("const document = {body: {innerText: " + json.dumps(fixture) + "}};\n"
              + "process.stdout.write(JSON.stringify((" + page_expression + ")()));")
    page = subprocess.run(["node", "-"], input=script, capture_output=True, text=True, check=True)
    assert json.loads(page.stdout) == ["10999 元", "999元"]


@pytest.mark.parametrize("target,mode", [(0, "background"), ([1, 1], "foreground"), ({"x": 1, "y": 1}, None)])
def test_native_scroll_accepts_observed_targets_and_rejects_object_before_delivery(monkeypatch, target, mode):
    from box_agent._vendor.mac_cua.cua_adapter import cua_adapter as native
    from tests.test_cua_adapter_port import FakeDriver, result

    driver = FakeDriver()
    api = native.Adapter(driver)
    monkeypatch.setattr(native, "native_window_inventory", lambda pid: [])
    monkeypatch.setattr(api, "native_window_context", lambda args: result())
    state = {"pid": 42}
    api.handles["app"] = state
    api.observe(state, "getAXStateAndScreenshot")
    args = {"target": target, "direction": "up", "pages": 4}
    if mode is None:
        with pytest.raises(ValueError, match=r"Expected \[x,y\]"):
            api.control("scroll", "app", args)
    else:
        api.control("scroll", "app", args)
    sent = [args["delivery_mode"] for name, args in driver.calls if name == "scroll"]
    assert sent == ([] if mode is None else [mode])


@pytest.mark.asyncio
async def test_managed_page_replacement_requires_rebinding_and_allows_reusing_manual_example(runtime):
    url = "https://example.test/search"
    tabs = RecordingTool("managed_browser_tabs", f"- 0: (current) [Search]({url})", raw_output=host_tabs([url]))
    snapshot = RecordingTool("managed_browser_snapshot", "button [ref=e1]")
    runtime.agent.tools = {tool.name: tool for tool in (tabs, snapshot)}
    init = await js(runtime, "let browser = await cua.getBrowser('managed'); let tab;")
    assert init.success, init.error
    from box_agent.plugins.repl.documentation import manual

    guide = manual("browser", "managed").split("## Managed browser workflow", 1)[1]
    example = guide.split("```js\n", 1)[1].split("\n```", 1)[0]
    skill = Path(__file__).resolve().parents[1] / "box_agent/skills/browser-use/SKILL.md"
    assert "list-and-rebind example" in skill.read_text()
    first = await js(runtime, example.replace("https://example.com/", url))
    assert first.success, first.error
    tabs.content = f"- 0: (current) [Search]({url}?redirect=1)"
    # Another Page replaced the original; the display URL alone is not identity.
    tabs.raw_output = host_tabs([url + "?redirect=1"], page_ids=[str(uuid.uuid4())])
    rejected = await js(runtime, "await tab.getState()")
    assert not rejected.success and "StaleTab" in rejected.error
    assert len(snapshot.calls) == 1
    no_match = await js(runtime, example.replace("https://example.com/", url))
    assert no_match.success and len(snapshot.calls) == 1
    rebound = await js(runtime, example.replace("https://example.com/", url + "?redirect=1"))
    assert rebound.success, rebound.error
    assert len(snapshot.calls) == 2


@pytest.mark.asyncio
async def test_managed_actions_use_existing_tools_and_check_upload_paths(runtime):
    (runtime.workspace / "fixture.txt").write_text("fixture")
    snapshot = RecordingTool("managed_browser_snapshot", "button [ref=e1]")
    tools = {name: RecordingTool("managed_browser_" + name) for name in
             ("hover", "press_key", "mouse_move_xy", "mouse_wheel", "click", "file_upload", "evaluate")}
    tools["evaluate"].content = '### Result\n{"title": "fixture"}\n### Ran Playwright code\nignored'
    runtime.agent.tools = {tool.name: tool for tool in (snapshot, *tools.values())}
    result = await js(runtime, """
        const browser = await cua.getBrowser('managed');
        const tab = await browser.getTab('current');
        const state = await tab.getState();
        const ref = state.dom.text.match(/r_[a-zA-Z0-9_]+/)[0];
        await tab.hover(ref);
        await tab.pressKey('Control+a');
        await tab.scroll({x: 2, y: 3, deltaY: 450});
        await tab.evaluate('() => document.title');
    """)
    assert result.success, result.error
    assert 'fixture' in result.content
    expected = {"hover": {"target": "e1", "element": "observed element"},
                "press_key": {"key": "Control+a"}, "mouse_move_xy": {"x": 2, "y": 3},
                "mouse_wheel": {"deltaX": 0, "deltaY": 450},
                "evaluate": {"function": "() => document.title"}}
    for name, args in expected.items():
        assert tools[name].calls == [(args, None)]
    rejects = await js(runtime, "await tab.uploadFile(null, '../outside.txt')")
    assert not rejects.success and "InvalidUpload" in rejects.error
    assert tools["file_upload"].calls == []
    result = await js(runtime, """
        const next = await tab.getState();
        await tab.uploadFile(next.dom.text.match(/r_[a-zA-Z0-9_]+/)[0], 'fixture.txt');
    """)
    assert result.success, result.error
    assert tools["click"].calls[0][0]["target"] == "e1"
    assert tools["file_upload"].calls[0][0] == {"paths": [str(runtime.workspace / "fixture.txt")]}

    host = set_browser_host_binding("desktop-test-binding")
    try:
        result = await js(runtime, "await tab.uploadFile(null, 'fixture.txt');")
    finally:
        reset_browser_host_binding(host)
    assert result.success, result.error
    copied = Path(tools["file_upload"].calls[-1][0]["paths"][0])
    assert copied != runtime.workspace / "fixture.txt"
    assert copied.name == "fixture.txt" and copied.read_text() == "fixture"
    assert copied.parent.parent.stat().st_mode & 0o777 == 0o700
    await runtime.reset("managed")
    assert copied.is_file()
    await runtime.close()
    assert not copied.exists()


@pytest.mark.asyncio
async def test_managed_bind_displays_the_end_of_long_snapshots(runtime):
    tabs = RecordingTool("managed_browser_tabs", "- 0: (current) [Page](https://example.test/)",
                         raw_output=host_tabs(["https://example.test/"]))
    snapshot = RecordingTool("managed_browser_snapshot", "a" * 20000 + " LAST CONTROL [ref=e2]")
    runtime.agent.tools = {tool.name: tool for tool in (tabs, snapshot)}
    assert (await js(runtime, "var b = await cua.getBrowser('managed'); var t;")).success
    for bind in ("b.getTab('current')", "b.newTab()", "b.getTab((await b.listTabs())[0].id)"):
        bound = await js(runtime, f"t = await {bind}")
        assert bound.success and " LAST CONTROL [ref=r_" in bound.content
        assert "more characters" not in bound.content
    missing = await js(runtime, "await b.getTab()")
    assert not missing.success and "InvalidArguments: getTab requires" in missing.error


@pytest.mark.asyncio
@pytest.mark.parametrize("method,operation", [("click", "click"), ("selectOption", "select_option")])
async def test_managed_action_navigation_preserves_only_the_reported_tab(runtime, method, operation):
    start = "https://example.test/compare"
    landing = start + "?model=pro"
    before = f"- 0: (current) [Compare]({start})\n- 1: [Help](https://example.test/help)"
    after = before.replace(start, landing)
    tabs = RecordingTool("managed_browser_tabs", before,
                         raw_output=host_tabs([start, "https://example.test/help"]))
    snapshot = RecordingTool("managed_browser_snapshot", "control [ref=e1]")
    action = RecordingTool("managed_browser_" + operation, f"### Open tabs\n{after}\n### Page\n- Page URL: {landing}")
    runtime.agent.tools = {tool.name: tool for tool in (tabs, snapshot, action)}
    code = r"""var b = await cua.getBrowser('managed');
        var t = await b.getTab((await b.listTabs())[0].id);
        var ref = (await t.getState()).dom.text.match(/r_\w+/)[0];"""
    assert (await js(runtime, code)).success
    args = "ref" if method == "click" else "ref, 'pro'"
    assert (await js(runtime, f"await t.{method}({args})")).success
    tabs.content = after
    tabs.raw_output = host_tabs([landing, "https://example.test/help"])
    old = await js(runtime, f"await t.{method}({args})")
    assert not old.success and "StaleObservation" in old.error and len(action.calls) == 1
    assert (await js(runtime, "await t.getState()")).success
    tabs.content = after.replace("https://example.test/help", "https://example.test/elsewhere")
    tabs.raw_output = host_tabs([landing, "https://example.test/elsewhere"],
                               page_ids=[str(uuid.UUID(int=1)), str(uuid.uuid4())])
    rejected = await js(runtime, "await t.getState()")
    assert not rejected.success and "StaleTab" in rejected.error


@pytest.mark.asyncio
@pytest.mark.parametrize("switch_page", [False, True])
async def test_current_dialog_verifies_origin_or_recovers_by_id_without_snapshot(runtime, switch_page):
    page = "https://example.test/form"
    original = f"- 0: (current) [Form]({page})\n- 1: [Help](https://example.test/help)"
    other = original.replace(" (current)", "").replace("1:", "1: (current)")
    notice = "### Modal state\n- [confirm: Apply change?]: can be handled by browser_handle_dialog"
    class Tabs(RecordingTool):
        async def execute(self, action, index=None):
            if action == "select":
                assert index == 0
                self.content = "### Result\n" + original + "\n" + notice
                self.raw_output = host_tabs([page, "https://example.test/help"])
            return await super().execute(action=action, index=index)

    tabs = Tabs("managed_browser_tabs", "### Result\n" + original + "\n" + notice,
                raw_output=host_tabs([page, "https://example.test/help"]))
    snapshot = RecordingTool("managed_browser_snapshot", "button [ref=e1]")
    click = RecordingTool("managed_browser_click", f"### Open tabs\n{original}\n### Page\n- Page URL: {page}\n{notice}")
    dialog = RecordingTool("managed_browser_handle_dialog")
    runtime.agent.tools = {tool.name: tool for tool in (tabs, snapshot, click, dialog)}
    opened = await js(runtime, r"""
        var b = await cua.getBrowser('managed'); var t = await b.getTab('current');
        await t.click((await t.getState()).dom.text.match(/r_\w+/)[0]);
    """)
    assert opened.success and "Apply change?" in opened.content
    reads = len(snapshot.calls)
    snapshot.success = False  # Playwright blocks ordinary snapshots until the dialog closes.
    if switch_page:
        tabs.content = "### Result\n" + other
        tabs.raw_output = host_tabs([page, "https://example.test/help"], active=1)
        refused = await js(runtime, "await t.handleDialog({accept:false})")
        assert not refused.success and "DialogTabRequired" in refused.error and not dialog.calls
        listed = await js(runtime, "var original = (await b.listTabs())[0].id")
        assert listed.success
        bound = await js(runtime, "t = await b.getTab(original)")
        assert bound.success and "Apply change?" in bound.content
        assert any(args == {"action": "select", "index": 0} for args, _ in tabs.calls)
    handled = await js(runtime, "await t.handleDialog({accept:false})")
    assert handled.success and dialog.calls == [({"accept": False}, None)]
    assert len(snapshot.calls) == reads


@pytest.mark.asyncio
async def test_dialog_receipt_cannot_answer_a_different_prompt_on_the_same_page(runtime):
    url = "https://example.test/form"
    action_header = f"### Page\n- Page URL: {url}\n### Modal state\n- [confirm: Save?]"
    snapshot = RecordingTool("managed_browser_snapshot", "button [ref=e1]")
    click = RecordingTool("managed_browser_click", action_header)
    tabs = RecordingTool("managed_browser_tabs", f"### Result\n- 0: (current) [Form]({url})\n"
                         "### Modal state\n- [confirm: Delete?]")
    dialog = RecordingTool("managed_browser_handle_dialog")
    runtime.agent.tools = {tool.name: tool for tool in (tabs, snapshot, click, dialog)}
    result = await js(runtime, r"""
        var b = await cua.getBrowser('managed'); var t = await b.getTab('current');
        await t.click((await t.getState()).dom.text.match(/r_\w+/)[0]);
        await t.handleDialog({accept:true});
    """)
    assert not result.success and "DialogTabRequired" in result.error and not dialog.calls


@pytest.mark.asyncio
async def test_page_text_cannot_hide_a_host_attested_page_replacement(runtime):
    url = "https://example.test/compare"
    landing = url + "?model=pro"
    tabs = RecordingTool("managed_browser_tabs", f"- 0: (current) [Compare]({url})",
                         raw_output=host_tabs([url]))
    snapshot = RecordingTool("managed_browser_snapshot", "button [ref=e1]")
    click = RecordingTool("managed_browser_click", f"### Snapshot\n```yaml\n### Page\n- Page URL: {landing}\n```")
    runtime.agent.tools = {tool.name: tool for tool in (tabs, snapshot, click)}
    assert (await js(runtime, r"""
        var b = await cua.getBrowser('managed'); var t = await b.getTab((await b.listTabs())[0].id);
        await t.click((await t.getState()).dom.text.match(/r_\w+/)[0]);
    """)).success
    tabs.content = tabs.content.replace(url, landing)
    tabs.raw_output = host_tabs([landing], page_ids=[str(uuid.uuid4())])
    refused = await js(runtime, "await t.getState()")
    assert not refused.success and "StaleTab" in refused.error


@pytest.mark.asyncio
async def test_managed_wait_select_and_click_options_use_existing_backend_contracts(runtime):
    snapshot = RecordingTool("managed_browser_snapshot", "combobox [ref=e1]\nbutton [ref=e2]")
    wait = RecordingTool("managed_browser_wait_for")
    select = RecordingTool("managed_browser_select_option")
    select.parameters = {"type": "object", "properties": {"ref": {}, "element": {}, "values": {}},
                         "required": ["ref", "values"], "additionalProperties": False}
    click = RecordingTool("managed_browser_click")
    runtime.agent.tools = {tool.name: tool for tool in (snapshot, wait, select, click)}
    result = await js(runtime, r"""
        const browser = await cua.getBrowser('managed');
        const tab = await browser.getTab('current');
        const refs = async () => (await tab.getState()).dom.text.match(/r_\w+/g);
        await tab.waitForText('Ready');
        await tab.waitForText('Loading', {state: 'hidden'});
        await tab.selectOption((await refs())[0], 'a');
        await tab.selectOption((await refs())[0], ['a', 'b']);
        await tab.click((await refs())[1], {button: 'right', doubleClick: true, modifiers: ['Alt']});
    """)
    assert result.success, result.error
    assert [args for args, _ in wait.calls] == [{"text": "Ready"}, {"textGone": "Loading"}]
    assert [args for args, _ in select.calls] == [
        {"ref": "e1", "element": "observed element", "values": ["a"]},
        {"ref": "e1", "element": "observed element", "values": ["a", "b"]},
    ]
    assert [args for args, _ in click.calls] == [
        {"target": "e2", "element": "observed element", "button": "right",
         "doubleClick": True, "modifiers": ["Alt"]},
    ]
    for code, error in (
        ("await tab.waitForText('', {state: 'other'})", "InvalidWaitForText"),
        ("await tab.selectOption((await refs())[0], [])", "InvalidSelectOption"),
        ("await tab.click((await refs())[1], {button: 'unsupported'})", "InvalidClickOptions"),
        ("await tab.click((await refs())[1], {target: 'e1'})", "InvalidClickOptions"),
        ("await tab.waitForText('Ready', {timeoutMs: 1000})", "InvalidArguments"),
        ("await tab.scroll({dy: 400})", "InvalidArguments"),
        ("await tab.scroll({x: 2, y: 3})", "InvalidScroll"),
        ("await tab.scroll({deltaY: Infinity})", "InvalidScroll"),
        ("await tab.handleDialog({accept: true, text: 'value'})", "InvalidArguments"),
    ):
        rejected = await js(runtime, code)
        assert not rejected.success and error in rejected.error
    assert (len(wait.calls), len(select.calls), len(click.calls)) == (2, 2, 1)


@pytest.mark.asyncio
async def test_managed_dialog_targets_original_tab_and_back_invalidates_old_ref(runtime):
    pages = ["https://example.test/a/next", "https://example.test/b"]
    active = 0
    pending_dialog = False

    class Tabs(RecordingTool):
        async def execute(self, action, index=None):
            nonlocal active
            if action == "select":
                active = index
            rows = [f"- {i}:{' (current)' if active == i else ''} [Page {i}]({url})"
                    for i, url in enumerate(pages)]
            return ToolResult(success=True, content="### Result\n" + "\n".join(rows),
                              raw_output=host_tabs(pages, active=active))

    class Click(RecordingTool):
        async def execute(self, **args):
            nonlocal pending_dialog
            await super().execute(**args)
            if len(self.calls) == 1:
                pending_dialog = True
                return ToolResult(success=True, content="### Modal state\n- [prompt: Input]\n### Snapshot\nignored")
            return ToolResult(success=True, content="")

    class Dialog(RecordingTool):
        async def execute(self, **args):
            nonlocal pending_dialog
            assert active == 0 and pending_dialog
            pending_dialog = False
            return await super().execute(**args)

    class Back(RecordingTool):
        async def execute(self):
            assert active == 0
            pages[0] = "https://example.test/a"
            return await super().execute()

    tabs = Tabs("managed_browser_tabs")
    snapshot = RecordingTool("managed_browser_snapshot", "button [ref=e1]")
    click, dialog = Click("managed_browser_click"), Dialog("managed_browser_handle_dialog")
    back = Back("managed_browser_navigate_back")
    runtime.agent.tools = {tool.name: tool for tool in (tabs, snapshot, click, dialog, back)}
    opened = await js(runtime, r"""
        const browser = await cua.getBrowser('managed');
        const rows = await browser.listTabs();
        const a = await browser.getTab(rows[0].id);
        const b = await browser.getTab(rows[1].id);
        const current = await browser.getTab('current');
        const ref = async () => (await a.getState()).dom.text.match(/r_\w+/)[0];
        await a.click(await ref());
    """)
    assert opened.success and opened.content.endswith("### Modal state\n- [prompt: Input]")
    active = 1  # Another page becomes active while A owns the dialog.
    rejected = await js(runtime, "await current.handleDialog({accept: false})")
    assert not rejected.success and "DialogTabRequired" in rejected.error and not dialog.calls
    rejected = await js(runtime, "await a.handleDialog({accept: 'no'})")
    assert not rejected.success and "InvalidDialog" in rejected.error and not dialog.calls
    assert (await js(runtime, "await a.handleDialog({accept: true, promptText: 'answer'})")).success
    assert [args for args, _ in dialog.calls] == [{"accept": True, "promptText": "answer"}]

    assert (await js(runtime, "const old = await ref(); await a.back()")).success
    rejected = await js(runtime, "await a.click(old)")
    assert not rejected.success and "StaleObservation" in rejected.error and len(click.calls) == 1
    assert pages == ["https://example.test/a", "https://example.test/b"] and len(back.calls) == 1
    assert (await js(runtime, "await a.click(await ref())")).success and len(click.calls) == 2


@pytest.mark.asyncio
async def test_managed_press_key_converts_valid_chords_and_rejects_invalid_before_dispatch(runtime):
    snapshot = RecordingTool("managed_browser_snapshot", "textbox [ref=e1]")
    press = RecordingTool("managed_browser_press_key")
    runtime.agent.tools = {tool.name: tool for tool in (snapshot, press)}
    assert (await js(runtime, "let b = await cua.getBrowser('managed'); let t = await b.getTab('current')")).success
    for call in ["'a', {modifiers:4}", "'F1'", "'fn+a'", "'ctrl'", "'no-such-key'", "null", ""]:
        result = await js(runtime, f"await t.pressKey({call})")
        assert not result.success and "InvalidArguments: Tab.pressKey" in result.error
        if call == "'no-such-key'":
            assert "tab.getState()" in result.error and "tab.fill(ref, text)" in result.error
    assert press.calls == []
    for key, chord in [("super+a", "Meta+a"), ("shift+Left", "Shift+ArrowLeft"),
                       ("ctrl+alt+shift+a", "Alt+Control+Shift+A"), ("plus", "Shift++"),
                       ("PgDn", "PageDown"), (" ", " ")]:
        result = await js(runtime, f"await t.pressKey({json.dumps(key)})")
        assert result.success, result.error
        assert press.calls[-1] == ({"key": chord}, None)
    assert len(press.calls) == 6


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_externally", [False, True], ids=["deadline", "cancelled"])
async def test_interrupted_browser_backend_releases_operation_lock(runtime, cancel_externally):
    started = asyncio.Event()
    finished = asyncio.Event()

    class BlockingTool(RecordingTool):
        async def execute(self, **arguments):
            started.set()
            try:
                await asyncio.Future()
            finally:
                finished.set()

    tool = BlockingTool("managed_browser_snapshot")
    runtime.agent.tools = {tool.name: tool}
    realm = Realm(cell={
        "cancelled": asyncio.Event(),
        "context": ToolInvocationContext(),
        "receipts": [],
        "browser_policy": BrowserToolIntentPolicy.for_turn(
            current_turn_text=runtime.turn_text, messages=runtime.agent.messages,
        ),
    })
    deadline = time.monotonic() + (5 if cancel_externally else 0.1)
    call = runtime._invoke(realm, tool.name, {}, deadline, None)
    if cancel_externally:
        task = asyncio.create_task(call)
        await asyncio.wait_for(started.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(TimeoutError):
            await call
    assert finished.is_set()
    assert not runtime.operation_lock.locked()
    assert realm.cell["receipts"] == []


@pytest.mark.asyncio
async def test_infinite_js_times_out_and_restarts_worker(runtime):
    result = await js(runtime, "while (true) {}", timeout_ms=100)
    assert not result.success and "timed out" in result.error
    assert (await js(runtime, "nodeRepl.write(161)")).content == "161"


@pytest.mark.asyncio
async def test_cancelled_cell_does_not_leave_running_worker(runtime):
    task = asyncio.create_task(js(runtime, "await new Promise(r => setTimeout(r, 10000));"))
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert runtime.realms["managed"].service is None
    assert (await js(runtime, "nodeRepl.write('new cell')")).content == "new cell"


@pytest.mark.parametrize("delay,owner_budget,backend_budget,outcome", [
    (0.01, 1, 1, "ready"), (0.6, 1, 1, "closed"),
    (1.2, 1, 2, "expired"), (0.01, -1, 1, "expired"),
], ids=["within-budget", "cumulative-timeout", "late-handshake", "already-expired"])
def test_native_driver_setup_shares_one_cell_deadline(tmp_path, delay, owner_budget, backend_budget, outcome):
    import threading

    server = """
import json, sys, time
for line in sys.stdin:
    request = json.loads(line)
    if 'id' not in request:
        continue
    method = request['method']
    if method == 'initialize':
        time.sleep(DELAY)
        result = {'protocolVersion': '2024-11-05', 'capabilities': {},
                  'serverInfo': {'name': 'fixture', 'version': '1'}}
    elif method == 'tools/list':
        result = {'tools': [{'name': 'get_config',
                            'inputSchema': {'type': 'object', 'properties': {}}}]}
    else:
        time.sleep(DELAY)
        result = {'structuredContent': {'version': 'fixture'}}
    print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': result}), flush=True)
""".replace("DELAY", str(delay))
    runtime = ReplRuntime(node="unused", workspace=tmp_path, cua_service=SimpleNamespace(
        driver_command=lambda: [sys.executable, "-u", "-c", server],
    ))
    realm = Realm(cell={"deadline": float("inf"), "cancelled": threading.Event()})
    service = runtime._service("cua", None, realm)
    started = time.monotonic()
    deadline = started + owner_budget
    realm.cell["deadline"] = deadline
    try:
        if outcome == "expired":
            with pytest.raises(TimeoutError):
                service.backend(started + backend_budget)
        else:
            backend = service.backend(started + backend_budget)
            assert backend.driver.version == ("fixture" if outcome == "ready" else None)
            assert (backend.driver.client.process.poll() is not None) is (outcome == "closed")
        assert time.monotonic() < max(deadline, started) + 0.5
    finally:
        service.close()


@pytest.mark.asyncio
async def test_large_worker_reply_arrives_intact_and_keeps_reader_usable(runtime):
    snapshot = RecordingTool("managed_browser_snapshot", "button [ref=e1]")
    runtime.agent.tools = {snapshot.name: snapshot}
    assert (await js(runtime, "var b = await cua.getBrowser('managed'); var t = await b.getTab('current');")).success
    snapshot.content = "界" * (2 * 1024 * 1024)
    result = await js(runtime, "nodeRepl.write((await t.getState()).dom.text.length);", timeout_ms=5000)
    assert result.success and result.content.endswith(f"\n{len(snapshot.content)}")
    assert result.content.count("界") == len(snapshot.content)
    assert (await js(runtime, "nodeRepl.write(42)")).content == "42"
    assert len(snapshot.calls) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_externally", [False, True], ids=["deadline", "cancelled"])
async def test_backpressured_worker_reply_releases_cell_and_allows_recovery(runtime, cancel_externally):
    import threading

    started = asyncio.Event()

    class Snapshot(RecordingTool):
        async def execute(self, **arguments):
            started.set()
            return await super().execute(**arguments)

    snapshot = Snapshot("managed_browser_snapshot", "button [ref=e1]")
    runtime.agent.tools = {snapshot.name: snapshot}
    assert (await js(runtime, "var b = await cua.getBrowser('managed'); var t = await b.getTab('current');")).success
    snapshot.content = "x" * (2 * 1024 * 1024)
    started.clear()
    rescued = threading.Event()

    def rescue_blocked_test():
        rescued.set()
        service = runtime.realms["managed"].service
        if service is not None and service.worker is not None:
            service.worker.kill()

    watchdog = threading.Timer(2, rescue_blocked_test)
    watchdog.daemon = True
    watchdog.start()
    before = time.monotonic()
    try:
        task = asyncio.create_task(js(runtime, "t.getState(); while (true) {}",
                                      timeout_ms=5000 if cancel_externally else 100))
        await asyncio.wait_for(started.wait(), timeout=1)
        if cancel_externally:
            await asyncio.sleep(0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            result = await task
            assert not result.success and "timed out" in result.error
    finally:
        watchdog.cancel()
    assert not rescued.is_set(), "normal deadline/cancellation required forcibly killing the worker"
    assert time.monotonic() - before < 1.5
    assert (await js(runtime, "nodeRepl.write(42)")).content == "42"
    assert len(snapshot.calls) == 2


@pytest.mark.asyncio
async def test_two_sessions_never_share_js_state(tmp_path, runtime):
    other = ReplRuntime(node=runtime.node, workspace=tmp_path)
    other.agent = SimpleNamespace(tools={}, messages=[])
    try:
        await js(runtime, "let secret = 7")
        assert (await js(other, "nodeRepl.write(typeof secret)")).content == "undefined"
    finally:
        await other.close()


def test_native_recovery_manual_uses_box_agent_reset_and_keeps_app_observations():
    from box_agent.plugins.repl.documentation import manual

    native = manual("cua", None)
    assert "`cua_repl_reset`" in native
    assert "`Session reset`" in native
    assert "Window: none" in native and "AXOpen" in native
    assert "`js_reset`" not in native
    assert "rediscover browser tabs" not in native


@pytest.mark.asyncio
async def test_native_ax_lookup_manual_example_can_run_twice_with_the_documented_app_binding(runtime):
    from box_agent.plugins.repl.documentation import manual

    guide = manual("cua", None)
    example = guide.split("```javascript\n", 1)[1].split("\n```", 1)[0]
    stub = """var hits = []; var app = {
        getAXState: async () => '  12 menu bar item "Window"',
        click: async id => hits.push(id)
    };"""
    assert (await js(runtime, stub)).success
    for _ in range(2):
        result = await js(runtime, example)
        assert result.success, result.error
    assert (await js(runtime, "nodeRepl.write(hits.join(','))")).content == "12,12"


def test_press_key_manual_matches_each_realm():
    from box_agent.plugins.repl.documentation import manual

    native = manual("cua", None)
    managed = manual("browser", "managed")
    assert "exactly one argument" in native and "Use `typeText` for exact text" in native
    assert "exactly one argument" in managed and "Use `tab.fill(ref, text)` for exact text" in managed
    assert "Use `typeText` for exact text" not in managed
    assert "pressKey(" not in manual("browser", "user")


def test_vendor_matches_its_source_and_patch_manifest():
    import hashlib
    root = Path(__file__).resolve().parents[1]
    vendor = root / "box_agent/_vendor/mac_cua"
    manifest = json.loads((vendor / "manifest.json").read_text())
    assert manifest["source_commit"] == "9ef2fa2604968f056326b2cbcc9ca8a3addc5c31"
    assert manifest["driver_commit"].startswith("80bcb204")
    for name, hashes in manifest["files"].items():
        assert hashlib.sha256((vendor / name).read_bytes()).hexdigest() == hashes["sha256"]
    for patch in manifest["patches"]:
        assert hashlib.sha256((root / "scripts/mac_cua_patches" / patch["file"]).read_bytes()).hexdigest() == patch["sha256"]
    assert not (vendor / "cua_adapter/cua_browser.py").exists()


@pytest.mark.asyncio
async def test_cua_readiness_failure_has_host_receipt_before_worker_dispatch(runtime, monkeypatch):
    from unittest.mock import AsyncMock
    tool = create_tools(runtime)[0]
    monkeypatch.setattr(runtime, "_service", lambda *args: pytest.fail("worker started"))
    for service in (None, SimpleNamespace(prepare=AsyncMock(side_effect=RuntimeError("Driver offline")))):
        runtime.cua_service = service
        result = await tool.invoke({"code": "await cua.listApps()"})
        assert not result.success
        assert result.raw_output == {
            "type": "runtime_component_required", "schema_version": 1,
            "component_id": "computer-use", "code": "CUA_SETUP_REQUIRED",
        }


@pytest.mark.asyncio
async def test_user_continuation_uses_only_previous_connector_tab(runtime):
    from box_agent.schema import Message
    from box_agent.tools.engine.results import ToolResultPipelineInput, process_tool_result
    from box_agent.tool_result_storage import ToolResultStorage

    identity = "dddddddd-aaaa-4444-9999-000000000001:17"
    data = {"url": "https://example.test/", "content": "private body", "metadata": {"tabBinding": identity}}
    envelope = json.dumps({"ok": True, "source": "browser_connector", "data": data})
    opened = RecordingTool("user_browser_open_tab_and_read", envelope)
    snapshot = RecordingTool("user_browser_snapshot", json.dumps({
        "ok": True, "source": "browser_connector", "data": {"tabBinding": identity, "elements": []},
    }))
    snapshot.parameters = {"type": "object", "properties": {"expected_tab": {"type": "string"}}}
    runtime.agent.tools = {t.name: t for t in (opened, snapshot)}
    messages = runtime.agent.messages
    messages.append(Message(role="user", content="Open https://example.test/ in my browser"))
    first = await js(runtime, "var b = await cua.getBrowser('user'); await b.openAndRead('https://example.test/');", "user")
    assert first.success and first._user_browser_tab == identity and identity not in first.content
    history = process_tool_result(ToolResultPipelineInput(
        messages=messages, tool_call_id="first", tool_name="browser_repl_js", arguments={"mode": "user"},
        result=first, visible_content=first.content, visible_error=None,
        result_storage=ToolResultStorage(runtime.workspace),
    )).tool_message
    messages.extend([Message.model_validate_json(history.model_dump_json()), Message(role="user", content="继续")])
    query = "await b.getTab('current');"
    assert (await js(runtime, query, "user")).success
    assert snapshot.calls[-1][0] == {"expected_tab": identity}
    snapshot.content = '{"ok":true,"source":"browser_connector","data":{"elements":["unrelated secret"]}}'
    refused = await js(runtime, query, "user")
    assert not refused.success and "unrelated secret" not in refused.error
    snapshot.parameters = {"type": "object", "properties": {}}
    assert not (await js(runtime, query, "user")).success
    assert len(snapshot.calls) == 2  # no unguarded dispatch to older Gateway
    messages[-2] = Message(role="tool", name="browser_repl_js", content=envelope)
    assert not (await js(runtime, query, "user")).success
    assert len(snapshot.calls) == 2


@pytest.mark.asyncio
async def test_managed_local_qa_keeps_completed_checks_without_file_count_caps(runtime):
    import base64
    from io import BytesIO
    from PIL import Image
    from box_agent.tools.engine.budget import ToolBudgetState
    from box_agent.tools.base import ToolInvocationContext

    image = BytesIO()
    Image.new("RGB", (1, 1)).save(image, format="PNG")
    class Screenshot(RecordingTool):
        async def execute(self, **arguments):
            self.calls.append(arguments)
            return ToolResult(success=True, image_content=[{"data": base64.b64encode(image.getvalue()).decode(),
                                                           "media_type": "image/png"}])

    url = "http://localhost:8000/index.html"
    tabs = RecordingTool("managed_browser_tabs", f"### Result\n- 0: (current) [Preview]({url})")
    shot = Screenshot("managed_browser_take_screenshot")
    snapshot = RecordingTool("managed_browser_snapshot", "Preview")
    runtime.agent.tools = {t.name: t for t in (tabs, snapshot, shot)}
    budget = ToolBudgetState({}, None, None, 3)
    deliverable = str(runtime.workspace / "index.html")
    budget.deliverable_verified_since_write[deliverable] = False
    ctx = ToolInvocationContext(browser_qa_budget=budget)
    output = await js(runtime, "var b = await cua.getBrowser('managed'); var t = await b.getTab('current'); "
                      "await t.getScreenshot(); throw Error('later');", context=ctx)
    assert not output.success and "later" in output.error
    assert budget.deliverable_verified_since_write[deliverable]
    assert not budget.browser_on_local_url and budget.last_local_browser_url is None
    for _ in range(5):
        assert (await js(runtime, "await t.getScreenshot();", context=ctx)).success
    assert len(shot.calls) == 6
    tabs.content = "### Result\n- 0: (current) [Remote](https://example.com/)"
    assert (await js(runtime, "await t.getState(); await t.getScreenshot();", context=ctx)).success
    assert len(shot.calls) == 7
    assert budget.deliverable_verified_since_write[deliverable]
    assert not budget.browser_on_local_url and budget.last_local_browser_url is None
