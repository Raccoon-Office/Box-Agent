"""Native browser capability assembly with a private synthetic test profile."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from box_agent.browser_host import backend, capabilities
from box_agent.tools.skill_catalog_tool import ListSkillsTool
from box_agent.tools.skill_tool import GetSkillTool
from scripts.browser_worker.browser_tools import browser_skill_loader
from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.tools.file_tools import SearchFilesTool


@pytest.fixture
def profile(tmp_path, monkeypatch):
    home = tmp_path / "profile"
    (home / "config").mkdir(parents=True)
    root = tmp_path / "work"
    root.mkdir()
    monkeypatch.setenv("BOX_AGENT_HOME", str(home))
    for name in (
        "BOX_AGENT_BUILTIN_SKILLS_DIR", "BOX_AGENT_STANDARD_PLUGIN_ROOT",
        "BOX_AGENT_USER_MCP_CONFIG_PATH", "BOX_AGENT_CONNECTOR_MCP_CONFIG_PATH",
        "BOX_AGENT_SYSTEM_MCP_CONFIG_PATH", "BOX_AGENT_MCP_CONFIG_PATH",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(backend, "desktop_path", lambda: tmp_path / "Redirected Desktop")
    return home, root, Config(llm=LLMConfig(), agent=AgentConfig(), tools=ToolsConfig())


def test_native_prompt_leaves_workspace_and_execution_decisions_to_browser(profile):
    home, root, config = profile
    tools = {"search_files": SearchFilesTool(workspace_dir=str(root))}
    facts = backend.describe(tools, config, None)
    assert "systemPrompt" not in facts and facts["skills"] is None
    assert facts["desktop"] == str(home.parent / "Redirected Desktop")
    assert "api_key" not in json.dumps(facts)
    assert facts["tools"][0]["name"] == "search_files"


async def test_profile_skills_and_bundled_catalog_are_usable_without_mutating_profile(profile):
    home, root, config = profile
    user = home / "skills" / "browser-probe"
    user.mkdir(parents=True)
    (user / "SKILL.md").write_text(
        "---\nname: browser-probe\ndescription: Private sample guide.\n---\nA unique sample method.",
        encoding="utf-8",
    )
    catalog = await capabilities.prepare_capabilities(root, config)
    facts = json.loads(json.dumps(backend.describe({}, config, catalog.skill_loader)))
    loader = browser_skill_loader(facts)
    tools = {"get_skill": GetSkillTool(loader), "list_skills": ListSkillsTool(loader)}
    assert "browser-probe" in catalog.skill_loader.list_skills()
    assert "code-engineering" in catalog.skill_loader.list_skills()
    listing = await tools["list_skills"].execute(query="browser-probe")
    assert listing.success and "browser-probe" in listing.content
    guidance = await tools["get_skill"].execute(skill_name="browser-probe")
    assert guidance.success and "A unique sample method" in guidance.content
    system = loader.get_skills_metadata_prompt()
    assert "Available Skills" in system
    assert "A unique sample method" not in system
    assert not (home / "connectors").exists()
    assert not (home / "config/mcp.json").exists()
    await catalog.close()


async def test_no_example_or_out_of_profile_mcp_fallback(profile, monkeypatch):
    home, root, config = profile
    config.tools.enable_skills = False
    loader = AsyncMock()
    monkeypatch.setattr(capabilities.mcp_loader, "load_mcp_tools_async", loader)
    (home / "config/mcp-example.json").write_text("{}")
    unavailable = await capabilities.prepare_capabilities(root, config)
    assert unavailable.skill_loader is None
    (home / "config/mcp.json").write_text("{}")
    monkeypatch.setenv("BOX_AGENT_USER_MCP_CONFIG_PATH", str(root / "outside.json"))
    await capabilities.prepare_capabilities(root, config)
    monkeypatch.delenv("BOX_AGENT_USER_MCP_CONFIG_PATH")
    monkeypatch.setenv("BOX_AGENT_STANDARD_PLUGIN_ROOT", str(root))
    await capabilities.prepare_capabilities(root, config)
    monkeypatch.delenv("BOX_AGENT_STANDARD_PLUGIN_ROOT")
    config.tools.enable_mcp = False
    await capabilities.prepare_capabilities(root, config)
    loader.assert_not_awaited()


def test_mcp_cannot_replace_visible_local_tools(profile):
    _, root, config = profile
    search = SearchFilesTool(workspace_dir=str(root))
    tools = {"search_files": search}
    catalog = capabilities.BrowserCapabilities(mcp_tools=[
        SimpleNamespace(name="remote", mcp_tool_id="server:remote"),
        SimpleNamespace(name="hidden", mcp_tool_id="server:hidden", mcp_visibility={"app"}),
        SimpleNamespace(name="search_files", mcp_tool_id="server:search_files"),
    ])
    catalog.bind(tools)
    assert set(tools) == {"remote", "search_files"}
    assert tools["search_files"] is search


async def test_explicit_profile_mcp_uses_native_stdio_and_skips_disabled_servers(profile):
    home, root, config = profile
    config.tools.enable_skills = False
    server = root / "probe.py"
    server.write_text(
        'from mcp.server.fastmcp import FastMCP\n'
        'server = FastMCP("test")\n'
        '@server.tool()\n'
        'def echo(text: str) -> str:\n'
        '    return "native receipt " + text\n'
        'server.run(transport="stdio")\n',
        encoding="utf-8",
    )
    spec = {"command": sys.executable, "args": ["-I", str(server)]}
    (home / "config/mcp.json").write_text(json.dumps({"mcpServers": {
        "browser-test": spec, "disabled-test": {**spec, "disabled": True},
    }}))
    catalog = await capabilities.prepare_capabilities(root, config)
    try:
        tools = {}
        catalog.bind(tools)
        assert len(tools) == 1
        tool = next(iter(tools.values()))
        assert tool.server_name == "browser-test"
        receipt = await tool.invoke({"text": "hello"})
        assert receipt.success and "native receipt hello" in receipt.content
    finally:
        await catalog.close()


def test_worker_registers_mcp_proxies_in_native_catalog_without_retaining_previous_session(profile):
    from box_agent.tools.mcp_tool_catalog import get_mcp_tool_catalog
    from scripts.browser_worker.browser_tools import add_browser_tools

    _, workspace, config = profile
    session = SimpleNamespace(prepared={"tools": [{
        "name": "probe_echo", "description": "Echo a test string", "parameters": {"type": "object"},
        "isMcp": True, "serverName": "probe", "mcpToolId": "mcp:probe/probe_echo",
        "mcp": {"remote_name": "echo", "mcp_connector_id": "probe-id"},
    }]})
    tools = []
    catalog = get_mcp_tool_catalog()
    try:
        add_browser_tools(session, tools, config, workspace)
        entry = catalog.get("mcp:probe/probe_echo")
        assert entry.tool in tools and entry.generation == entry.tool.mcp_generation
        assert entry.connector_id == "probe-id" and entry.remote_name == "echo"
        session.prepared = {"tools": []}
        add_browser_tools(session, [], config, workspace)
        assert not catalog.snapshot()
    finally:
        catalog.clear()
