"""Public standalone MCP launchers over real stdio with a fake native Driver."""
import json
from pathlib import Path
import sys
import textwrap

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
import pytest

try:
    import tomllib
except ImportError:
    import tomli as tomllib


ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP = textwrap.dedent("""
    import importlib
    import json
    from pathlib import Path
    import runpy
    import sys
    from box_agent.mcp_servers import cua_adapter as adapter
    from tests.test_cua_adapter_port import FakeDriver

    entry, trace, script = sys.argv[1:]
    def record(event):
        with Path(trace).open('a', encoding='utf-8') as output:
            output.write(json.dumps(event) + '\\n')
    class Driver(FakeDriver):
        def call(self, name, args):
            record({'call': name})
            return super().call(name, args)
        def close(self):
            record({'closed': True})
            super().close()
    def factory(command, timeout):
        record({'command': command, 'timeout': timeout})
        return Driver()
    adapter.McpClient = factory
    adapter.native_focused_window_id = lambda pid: None
    adapter.focus_file_panel = lambda *a, **k: {'effect': 'not_sent'}
    adapter.deliver_panel_key = lambda *a, **k: None
    adapter.verify_file_panel_front = lambda *a, **k: None

    if entry == 'module':
        runpy.run_module('box_agent.mcp_servers.cua_server', run_name='__main__')
    elif entry == 'console':
        module, function = script.split(':')
        getattr(importlib.import_module(module), function)()
    else:
        from box_agent.acp import runtime_entry
        sys.argv = ['box-agent-acp', '--cua-mcp']
        runtime_entry.main()
""")


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["module", "console", "frozen-dispatch"])
@pytest.mark.parametrize("enabled", [True, False], ids=["authorized", "host-disabled"])
async def test_public_cua_launchers_keep_stdio_contract_and_exact_host_connection(tmp_path, entry, enabled):
    with (ROOT / "pyproject.toml").open("rb") as source:
        script = tomllib.load(source)["project"]["scripts"].get("box-agent-cua-mcp", "")
    if entry == "console":
        assert script == "box_agent.mcp_servers.cua_server:main"
    trace = tmp_path / "driver.jsonl"
    evidence = tmp_path / "evidence"
    params = StdioServerParameters(command=sys.executable,
        args=["-c", BOOTSTRAP, entry, str(trace), script], cwd=str(ROOT), env={
            "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1",
            "BOX_AGENT_CUA_EVIDENCE_DIR": str(evidence),
            "BOX_AGENT_CUA_RUNTIME_CONFIG": json.dumps({"enabled": enabled, "mode": "external",
                "driver_path": "/host/driver", "endpoint": "/host/private.sock"}),
            # A host binding must take precedence over the standalone default.
            "BOX_AGENT_CUA_DRIVER": "/wrong/default-driver",
        })

    async def connect():
        async with stdio_client(params) as (read, write), ClientSession(read, write) as client:
            await client.initialize()
            names = [tool.name for tool in (await client.list_tools()).tools]
            assert names == ["list_apps", "get_app", "list_windows", "get_state", "click", "drag",
                             "scroll", "set_value", "type_text", "paste", "press_key"]
            assert not trace.exists(), "Driver must stay lazy until a tool is called"
            bound = await client.call_tool("get_app", {"app": "TextEdit"})
            assert not bound.isError and '0 button "OK"' in bound.content[0].text
            state = await client.call_tool("get_state", {"app": "TextEdit", "screenshot": True})
            assert not state.isError and [item.type for item in state.content] == ["text", "image"]
            assert state.structuredContent["adapter_context"]["pid"] == 42
            action = await client.call_tool("click", {"app": "TextEdit", "target": 0})
            assert not action.isError

    with anyio.fail_after(15):
        if enabled:
            await connect()
        else:
            with pytest.raises(Exception):
                await connect()
    if not enabled:
        assert not trace.exists() and not evidence.exists()
        return
    events = [json.loads(line) for line in trace.read_text().splitlines()]
    created = [event for event in events if "command" in event]
    assert len(created) == 1 and created[0]["command"] == [
        "/host/driver", "mcp", "--socket", "/host/private.sock", "--embedded"]
    assert sum(event.get("call") == "click" for event in events) == 1
    assert events[-1] == {"closed": True}, "MCP disconnect must release its Driver client"
    assert len(list(evidence.glob("cua-driver-*.jsonl"))) == 1
