"""Offline ACP peer for desktop MCP Apps acceptance.

Run with the repository Python: python tests/fixtures/mcp_apps_agent.py
--state-dir /tmp/mcp-apps-acceptance. It uses the real BoxACPAgent and MCP stdio
transport. No model endpoint, user configuration, or login token is loaded.
With --hold-active-turn, the card-producing turn and refresh tool wait until
<state-dir>/release exists, so the client can exercise in-flight requests.
With --standard-view, use the caller's isolated projection and A/B/C prompts.
"""
import argparse
import asyncio
from collections.abc import AsyncIterator
from copy import deepcopy
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from acp.agent.connection import AgentSideConnection
from box_agent.acp import BoxACPAgent, _close_acp_connection
from box_agent.acp.request_state import release_received_frames
from box_agent.acp.stdio_compat import StdioTransport, stdio_streams_largebuf
from box_agent.config import Config, AgentConfig, LLMConfig, ToolsConfig, MCPConfig
from box_agent.schema import FunctionCall, Message, StreamEvent, ToolCall
from box_agent.tools.mcp_loader import load_mcp_tools_async, cleanup_mcp_connections


class FixtureModel:
    model = "offline-mcp-apps-fixture"
    max_output_tokens = 2048

    def __init__(self, release=None):
        self.requests = []
        self.release = release

    async def generate_stream(self, messages, tools=None, **kwargs):
        self.requests.append(deepcopy(messages))
        if len(self.requests) == 1:
            call = ToolCall(id="discover-flights", type="function", function=FunctionCall(
                name="tool_search", arguments={"tool_names": ["mcp__flight-fixture__list_flights"]}))
        elif len(self.requests) == 2:
            result = next(m for m in messages if m.role == "tool" and m.tool_call_id == "discover-flights")
            target = next(row for row in json.loads(result.content)["activated"] if row["name"] == "mcp__flight-fixture__list_flights")
            call = ToolCall(id="flights-original", type="function", function=FunctionCall(
                name="call_tool", arguments={"tool_ref": target["tool_ref"],
                    "arguments_json": json.dumps({"date": "2026-11-20"})}))
        elif next((m.tool_call_id for m in reversed(messages) if m.role == "tool"), None) == "flights-original":
            # Only the turn that just produced the card waits, never a peer prompt.
            while self.release is not None and not self.release.exists():
                await asyncio.sleep(.05)
            call = ToolCall(id="flights-display-only", type="function", function=FunctionCall(
                name="mcp_app_followup", arguments={"action": "stop", "tool_call_id": "flights-original",
                    "disposition": "display_only", "reason": "The requested flight list is complete; no booking was requested."}))
        else:
            yield StreamEvent(type="text", delta="Flight options are ready.")
            yield StreamEvent(type="finish", finish_reason="stop")
            return
        yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[call])


class StandardViewModel:
    """One explicit show_text call per A/B/C prompt, via normal deferred discovery."""
    model = "offline-standard-view-fixture"
    max_output_tokens = 2048

    async def generate_stream(
        self, messages: list[Message], tools: list[Any] | None = None, **kwargs: Any,
    ) -> AsyncIterator[StreamEvent]:
        prompt = next(m.content for m in reversed(messages) if m.role == "user" and m.source == "user")
        assert isinstance(prompt, str)
        text = prompt.splitlines()[0]  # Ignore any appended host context.
        name = "mcp__standard-view__show_text"
        call_id = f"show-{text}"
        replies = {m.tool_call_id: m.content for m in messages if m.role == "tool"}
        args: dict[str, Any]
        if f"discover-{text}" not in replies:
            step, tool, args = f"discover-{text}", "tool_search", {"tool_names": [name]}
        elif call_id not in replies:
            discovery = replies[f"discover-{text}"]
            assert isinstance(discovery, str)
            activated = json.loads(discovery)["activated"]
            ref = next(row["tool_ref"] for row in activated if row["name"] == name)
            step, tool, args = call_id, "call_tool", {"tool_ref": ref, "arguments_json": json.dumps({"text": text})}
        elif f"stop-{text}" not in replies:
            step, tool, args = f"stop-{text}", "mcp_app_followup", {
                "action": "stop", "tool_call_id": call_id, "disposition": "display_only", "reason": "View ready."}
        else:
            yield StreamEvent(type="text", delta="View ready.")
            yield StreamEvent(type="finish", finish_reason="stop")
            return
        yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[
            ToolCall(id=step, type="function", function=FunctionCall(name=tool, arguments=args))])


async def run(
    state_dir: Path, *, hold_active_turn: bool = False, projected: bool = False, standard_view: bool = False,
) -> None:
    from box_agent.tools.base import Tool

    state_dir.mkdir(parents=True, exist_ok=True)
    workspace = state_dir / "workspace"
    workspace.mkdir(exist_ok=True)
    os.environ["BOX_AGENT_HOME"] = str(state_dir)
    os.environ["BOX_AGENT_SESSION_TRACE_ENABLED"] = "0"
    for key in ("BOX_AGENT_USER_MCP_CONFIG_PATH", "BOX_AGENT_SYSTEM_MCP_CONFIG_PATH", "BOX_AGENT_CONNECTOR_MCP_CONFIG_PATH"):
        os.environ.pop(key, None)
    release = state_dir / "release" if hold_active_turn else None
    server_env = {"MCP_APPS_FIXTURE_LOG": os.environ.get("MCP_APPS_FIXTURE_LOG", str(state_dir / "calls.jsonl"))}
    if release:
        server_env["MCP_APPS_FIXTURE_RELEASE_REFRESH"] = str(release)
    config_path = state_dir / "mcp.json"
    if standard_view:
        config_path = state_dir / "config/mcp.json"
        user_path = state_dir / "config/user-mcp.json"
        if user_path.is_file():
            os.environ["BOX_AGENT_SYSTEM_MCP_CONFIG_PATH"] = str(config_path)
            os.environ["BOX_AGENT_USER_MCP_CONFIG_PATH"] = str(user_path)
    elif not projected:  # Otherwise use only the caller's file-backed principal projection.
        config_path.write_text(json.dumps({"mcpServers": {"flight-fixture": {
            "command": sys.executable, "args": [str(Path(__file__).with_name("mcp_apps_server.py"))],
            "env": server_env,
        }}}), encoding="utf-8")
    config = Config(llm=LLMConfig(api_key="fixture-unused"),
        agent=AgentConfig(workspace_dir=str(workspace), max_steps=4, enable_memory=False),
        tools=ToolsConfig(enable_sub_agent=False, mcp=MCPConfig(deferred_loading_enabled=True)))
    gate, shutdown = asyncio.Event(), asyncio.Event()

    async def load() -> list[Tool]:
        await gate.wait()
        return await load_mcp_tools_async(str(config_path))

    task = asyncio.create_task(load(), name="fixture-mcp-discovery")
    reader, writer = await stdio_streams_largebuf(on_eof=shutdown.set)
    sys.stdout = sys.stderr  # All non-protocol diagnostics remain on stderr.
    adapter = None

    def create(conn):
        nonlocal adapter
        model = StandardViewModel() if standard_view else FixtureModel(release)
        prompt = "You are a test view assistant." if standard_view else "You are a test flight assistant."
        adapter = BoxACPAgent(conn, config, model, [], prompt, mcp_task=task)
        return adapter

    connection = AgentSideConnection(create, StdioTransport(reader, writer, on_disconnect=shutdown.set),
                                     use_unstable_protocol=True)
    release_received_frames(connection._conn)
    gate.set()
    try:
        await shutdown.wait()
    finally:
        if adapter is not None:
            await adapter.aclose()
        await _close_acp_connection(connection, writer)
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await cleanup_mcp_connections()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--hold-active-turn", action="store_true")
    parser.add_argument("--projected", action="store_true")
    parser.add_argument("--standard-view", action="store_true")
    args = parser.parse_args()
    options = dict(hold_active_turn=args.hold_active_turn, projected=args.projected, standard_view=args.standard_view)
    if args.state_dir is not None:
        asyncio.run(run(args.state_dir.resolve(), **options))
    else:
        with tempfile.TemporaryDirectory(prefix="mcp-apps-agent-") as directory:
            asyncio.run(run(Path(directory), **options))


if __name__ == "__main__":
    main()
