"""Incremental Browser REPL adoption preserves existing browser capabilities."""
from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest

from box_agent.plugins.repl.runtime import Realm
from box_agent.plugins.repl.browser import BrowserBackend
from box_agent.schema import FunctionCall, Message, StreamEvent, ToolCall
from box_agent.tools.base import ToolInvocationContext, ToolResult
from box_agent.tools.browser_intent import BrowserToolIntentPolicy
from box_agent.tools.browser_runtime_scope import (
    current_browser_host_binding,
    current_browser_session_key,
    reset_browser_host_binding,
    reset_browser_session_key,
    set_browser_host_binding,
    set_browser_session_key,
)
from box_agent.tools.sub_agent_tool import SubAgentTool
from tests.test_mcp_tool_search import FakeMCPTool
from tests.test_repl_model_exposure import setup


def acknowledge(manager, result, call_id="search"):
    manager.record_search_result(call_id, result.content)
    manager.acknowledge_search_results([
        Message(role="tool", name="tool_search", tool_call_id=call_id, content=result.content),
    ])


@pytest.mark.asyncio
@pytest.mark.parametrize("stable", [True, False])
async def test_browser_repl_keeps_legacy_capabilities_discoverable(tmp_path, stable):
    catalog, manager, search, _, _, agent, engine, binding = setup(tmp_path, stable=stable)
    managed = [FakeMCPTool(name, "playwright") for name in [
        "managed_browser_take_screenshot", "managed_browser_run_code",
        "managed_browser_network_requests", "managed_browser_drag",
    ]]
    user = [FakeMCPTool(name, "browser-gateway") for name in [
        "user_browser_read_section", "user_browser_submit",
    ]]
    catalog.replace_server("playwright", managed)
    catalog.replace_server("browser-gateway", user)
    binding.install_agent(agent)
    engine.prepare_tools()
    result = await search.execute(tool_names=[tool.name for tool in [*managed, *user]])
    assert {entry["name"] for entry in json.loads(result.content)["activated"]} == {
        tool.name for tool in [*managed, *user]
    }


@pytest.mark.asyncio
async def test_browser_repl_preserves_previously_authorized_browser_refs(tmp_path):
    _, manager, search, gui, _, agent, engine, binding = setup(tmp_path)
    engine.prepare_tools()
    result = await search.execute(tool_names=[gui[0].name])
    ref = json.loads(result.content)["activated"][0]["tool_ref"]
    acknowledge(manager, result)
    prepared = engine.prepare_tools()
    call = ToolCall(id="old-browser", type="function", function=FunctionCall(
        name="call_tool", arguments={"tool_ref": ref, "arguments_json": "{}"},
    ))
    binding.install_agent(agent)
    assert prepared.resolve_call(call)[2] is None
    assert engine.prepare_tools().resolve_call(call)[2] is None
    assert prepared.validate_call("ensure_cua_ready") is not None


def test_user_browser_chunked_read_preserves_legacy_section_session():
    def invoke(name, args, deadline, expected):
        assert name == "user_browser_open_tab_and_read"
        return ToolResult(success=True, content=json.dumps({
            "ok": True, "source": "browser_connector", "session_id": "gateway-read",
            "data": {"mode": "chunked", "outline": [{"section_id": "s1", "chars": 8000}]},
        })), ("browser-gateway", 1)

    backend = BrowserBackend("user", invoke)
    page = backend.control("browser.openAndRead", None, {"url": "https://example.test/long"},
                           deadline=time.monotonic() + 5)
    assert page["session_id"] == "gateway-read"
    assert page["outline"][0]["section_id"] == "s1"


def test_managed_tab_binding_rejects_duplicate_urls_without_dispatching_input():
    calls = []

    def invoke(name, args, deadline, expected):
        calls.append(name)
        if name == "managed_browser_tabs":
            return ToolResult(success=True, content=(
                "### Result\n- 0: (current) [Record A](https://example.test/form)\n"
                "- 1: [Record B](https://example.test/form)"
            )), ("playwright", 1)
        return ToolResult(success=True, content="textbox [ref=e1]"), ("playwright", 1)

    backend = BrowserBackend("managed", invoke)
    deadline = time.monotonic() + 5
    rows = backend.control("browser.listTabs", None, {}, deadline=deadline)
    with pytest.raises(ValueError, match="AmbiguousTab"):
        backend.control("browser.getTab", None, {"targetId": rows[0]["id"]}, deadline=deadline)
    assert calls == ["managed_browser_tabs", "managed_browser_tabs"]


class BrowseOnce:
    def __init__(self, url):
        self.url = url

    async def generate_stream(self, messages, tools=None, **kwargs):
        if any(message.role == "tool" for message in messages):
            yield StreamEvent(type="text", delta="Read the assigned page")
            yield StreamEvent(type="finish", finish_reason="stop")
        else:
            yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                ToolCall(id="navigate", type="function", function=FunctionCall(
                    name="managed_browser_navigate", arguments={"url": self.url},
                )),
            ])


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_first", [False, True])
async def test_parent_repl_preserves_parallel_child_browsers_and_cleanup(tmp_path, monkeypatch, cancel_first):
    from box_agent.tools import mcp_loader

    catalog, manager, search, _, runtime, agent, engine, binding = setup(tmp_path)
    urls = ["https://example.test/a", "https://example.test/b", "https://example.test/parent"]
    started = {url: asyncio.Event() for url in urls}
    release = {url: asyncio.Event() for url in urls}
    observations = {}
    closed = []

    class Navigate(mcp_loader.MCPTool):
        async def execute(self, url):
            observations[url] = (current_browser_session_key(), current_browser_host_binding())
            started[url].set()
            await release[url].wait()
            return ToolResult(success=True, content="Fixture page")

    navigate = Navigate(
        "managed_browser_navigate", "navigate",
        {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]},
        session=None, server_name="playwright", session_lease=lambda: None,
    )
    catalog.replace_server("playwright", [navigate])
    binding.install_agent(agent)
    engine.prepare_tools()
    found = await search.execute(tool_names=[navigate.name])
    assert [item["name"] for item in json.loads(found.content)["activated"]] == [navigate.name]
    acknowledge(manager, found)
    engine.prepare_tools()

    async def close_browser(key):
        closed.append(key)
        return True

    monkeypatch.setattr(mcp_loader, "close_browser_session", close_browser)
    children = []
    for url in urls[:2]:
        child = SubAgentTool(llm=BrowseOnce(url), parent_tools={}, workspace_dir=str(tmp_path))
        child.set_tool_provider(lambda: manager.inherited_tools(agent.tools))
        child.set_tool_exposure_provider(lambda: manager)
        children.append(child)
    session = set_browser_session_key("parent-session")
    host = set_browser_host_binding("synthetic-host-turn")
    tasks = []
    try:
        tasks = [asyncio.create_task(child.execute(
            task="Read the assigned fixture page",
        )) for child in children]
        await asyncio.wait_for(asyncio.gather(*(started[url].wait() for url in urls[:2])), 5)
        keys = [observations[url][0] for url in urls[:2]]
        assert len(set(keys)) == 2 and all(key.startswith("parent-session:subagent-") for key in keys)
        assert all(observations[url][1] == "synthetic-host-turn" for url in urls[:2])
        if cancel_first:
            tasks[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await tasks[0]
            assert closed == [keys[0]]
            assert not tasks[1].done()
        else:
            release[urls[0]].set()
            assert (await tasks[0]).success
        release[urls[1]].set()
        assert (await tasks[1]).success
        assert sorted(closed) == sorted(keys)

        # A child never owns or rebinds the parent's JS worker or browser key.
        assert runtime.agent is agent
        assert current_browser_session_key() == "parent-session"
        release[urls[2]].set()
        realm = Realm(cell={
            "cancelled": threading.Event(), "context": ToolInvocationContext(), "receipts": [],
            "browser_policy": BrowserToolIntentPolicy.for_turn(
                current_turn_text=runtime.turn_text, messages=agent.messages,
            ),
        })
        result, _ = await runtime._invoke(realm, navigate.name, {"url": urls[2]}, time.monotonic() + 5, None)
        assert result.success and observations[urls[2]] == ("parent-session", "synthetic-host-turn")
        assert "parent-session" not in closed
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        reset_browser_host_binding(host)
        reset_browser_session_key(session)
        binding.close()
