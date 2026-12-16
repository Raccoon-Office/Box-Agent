"""Native projection tests: only the host-selected principal contributes resources."""
import asyncio
import json
import sys
from pathlib import Path

import pytest

from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.tools.mcp_sources import configured_mcp_sources, resolve_mcp_sources
from box_agent.tools.setup import await_skill_discovery, initialize_base_tools


ROOT_ENV = "BOX_AGENT_STANDARD_PLUGIN_ROOT"


@pytest.fixture
def profile(tmp_path, monkeypatch):
    home = tmp_path / "profile"
    root = home / "standard-plugins" / ("a" * 64)
    root.mkdir(parents=True)
    monkeypatch.setenv("BOX_AGENT_HOME", str(home))
    monkeypatch.setenv(ROOT_ENV, str(root))
    monkeypatch.setenv("BOX_AGENT_STANDARD_PLUGINS_ENABLED", "1")
    monkeypatch.setenv("BOX_AGENT_BUILTIN_SKILLS_DIR", str(home / "builtin"))
    monkeypatch.setenv("BOX_AGENT_PLUGIN_SKILLS_DIR", str(home / "plugins/skills"))
    monkeypatch.setattr("box_agent.tools.skill_loader.SKILL_SETTINGS_PATH", home / "config/settings.json")
    for owner in ("SYSTEM", "CONNECTOR", "USER"):
        monkeypatch.delenv(f"BOX_AGENT_{owner}_MCP_CONFIG_PATH", raising=False)
    return home, root


def config(home: Path, *, skills=True, mcp=False) -> Config:
    return Config(llm=LLMConfig(api_key="test"), agent=AgentConfig(workspace_dir=str(home / "work")),
                  tools=ToolsConfig(enable_bash=False, enable_mcp=mcp, enable_skills=skills))


def skill(directory: Path, name: str) -> Path:
    path = directory / name / "SKILL.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nname: {name}\ndescription: Test method\n---\nBody of {name}\n", encoding="utf-8")
    return path


@pytest.mark.parametrize("setting", [None, "0", "invalid"])
async def test_root_alone_does_not_enable_standard_plugins(profile, monkeypatch, setting):
    home, root = profile
    if setting is None:
        monkeypatch.delenv("BOX_AGENT_STANDARD_PLUGINS_ENABLED")
    else:
        monkeypatch.setenv("BOX_AGENT_STANDARD_PLUGINS_ENABLED", setting)
    skill(home / "skills", "ordinary")
    skill(home / "skills/cloud/raccoon-plugin-0a53b4b0-0275-41d0-801d-30a04128068f", "cloud-echo")
    skill(root / "skills/activation", "echo")
    write_mcp(root / "mcp.json", {"echo": {"command": "unused"}})
    _, loader, _, _ = await initialize_base_tools(config(home), output=lambda *_: None)
    assert set(loader.list_skills()) == {"ordinary"}
    sources = configured_mcp_sources(str(home / "mcp.json"), strict_projection=True)
    assert [s.owner for s in sources] == ["user"]


@pytest.mark.asyncio
async def test_only_selected_skills_load_as_lowest_priority_user_methods(profile):
    home, root = profile
    active = root / "skills/activation"
    projected = skill(active, "echo")
    existing = {name: skill(home / directory, name) for directory, name in (
        ("skills", "personal"), ("connectors/skills", "companion"),
        ("plugins/skills", "host-method"), ("builtin", "packaged"),
    )}
    (home / "builtin/_manifest.json").write_text(json.dumps({"skills": ["packaged", {
        "name": "unavailable", "availability": {"platforms": []},
    }]}), encoding="utf-8")
    for name in (*existing, "PERSONAL", "roadmap", "Roadmap", "unavailable"):
        skill(active, name)
    skill(root.parent / ("b" * 64) / "skills", "another-owner")
    skill(root / "retired", "retained")
    private = skill(home / "expert", "echo")
    recommended = skill(home / "builtin", "echo")  # only selected in its expert session

    _, loader, _, task = await initialize_base_tools(config(home), defer_skills=True, output=lambda *_: None)
    await await_skill_discovery(task)
    assert set(loader.list_skills()) == {*existing, "echo"}
    assert all(loader.get_skill(name).skill_path == path for name, path in existing.items())
    echo = loader.get_skill("echo")
    assert (echo.source, echo.user_visible, echo.skill_path) == ("user", True, projected)
    scoped = loader.with_expert_skill_sources(["echo"], skill_directories=[private.parent])
    assert scoped.get_skill("echo").skill_path == private
    assert loader.with_expert_skill_sources(["echo"]).get_skill("echo").skill_path == recommended
    assert loader.get_skill("echo").skill_path == projected


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["scan", "body"])
async def test_stalled_plugin_scan_keeps_ordinary_skills_readable_and_recovers(profile, monkeypatch, stage):
    import threading
    from box_agent.tools import skill_loader
    from box_agent.tools.skill_tool import GetSkillTool

    home, root = profile
    skill(home / "skills", "ordinary")
    optional = skill(root / "skills", "optional")
    entered, release = threading.Event(), threading.Event()
    owner, method = (skill_loader, "projected_skill_files") if stage == "scan" else (Path, "read_bytes")
    original = getattr(owner, method)

    def stall(path):
        if path in (root / "skills", optional):
            entered.set()
            release.wait(10)
        return original(path)

    monkeypatch.setattr(owner, method, stall)
    _, loader, _, task = await initialize_base_tools(config(home), defer_skills=True, output=lambda *_: None)
    try:
        await asyncio.wait_for(task, 3)
        assert entered.is_set() and loader.list_skills() == ["ordinary"]
        result = await GetSkillTool(loader).execute("ordinary")
        assert result.success, result
        with pytest.raises(asyncio.TimeoutError):
            await loader.standard_plugin_claims(["optional"])
    finally:
        release.set()
    async def restored():
        while loader.get_skill("optional") is None:
            await loader.areload()
            await asyncio.sleep(0.01)

    await asyncio.wait_for(restored(), 3)
    assert (await GetSkillTool(loader).execute("optional")).success


@pytest.mark.asyncio
async def test_late_plugin_root_can_be_discovered_without_restarting(profile, monkeypatch):
    from box_agent.tools import mcp_loader, mcp_tool_catalog

    home, root = profile
    root.rmdir()
    monkeypatch.setenv("BOX_AGENT_MCP_CONFIG_PATH", str(home / "config/mcp.json"))
    monkeypatch.setattr(mcp_tool_catalog, "_CATALOG", mcp_tool_catalog.MCPToolCatalog())
    monkeypatch.setattr(mcp_loader, "_cua_service", None)
    try:
        _, loader, mcp, discovery = await initialize_base_tools(
            config(home, mcp=True), defer_skills=True, output=lambda *_: None,
        )
        await asyncio.wait_for(asyncio.gather(mcp, discovery), 5)
        assert not root.exists()
        skill(root / "skills", "late")
        server = Path(__file__).resolve().parents[1] / "examples/standard-plugins/standard-echo/echo_server.py"
        write_mcp(root / "mcp.json", {"late": {"command": sys.executable, "args": [str(server)]}})
        await loader.areload()
        assert loader.get_skill("late") is not None
        result = await mcp_loader.reconcile_mcp_sources("standard-plugin")
        assert result["success"], result
        assert mcp_loader.get_mcp_tools_for_server("late")
    finally:
        await mcp_loader.cleanup_mcp_connections()


@pytest.mark.asyncio
async def test_existing_session_receives_selected_plugin_instructions_only_while_active(profile):
    from acp import text_block
    from box_agent.acp import BoxACPAgent
    from box_agent.skill_context import read_reference
    from box_agent.tools.skill_loader import SKILL_SLOT_SENTINEL
    from tests.test_acp import CaptureMessagesLLM, DummyConn

    home, root = profile
    cfg = config(home)
    tools, loader, _, _ = await initialize_base_tools(cfg, output=lambda *_: None)
    llm = CaptureMessagesLLM()
    agent = BoxACPAgent(DummyConn(), cfg, llm, tools, f"system\n{SKILL_SLOT_SENTINEL}", skill_loader=loader)
    try:
        session = await agent.new_session(cwd=cfg.agent.workspace_dir, sessionMode="general")

        async def prompt(text):
            await agent.prompt(session.session_id, [text_block(text)], selectedSkillNames=["echo"])
            # Prior deliveries remain in history. Inspect only this turn's model input.
            messages = llm.calls[-1]
            start = next(i for i, (role, content) in enumerate(messages) if role == "user" and text in str(content))
            return [
                ref for role, content in messages[start:]
                if role == "user" and isinstance(content, str)
                and (ref := read_reference(content)) and ref[0]["kind"] == "runtime_skill_instructions"
            ]

        assert not await prompt("before activation")
        projected = skill(root / "skills/activation", "echo")
        (metadata, body), = await prompt("after activation")
        assert metadata["name"] == "echo" and "Body of echo" in body
        runtime = agent._sessions[session.session_id].agent.skill_runtime
        assert runtime.selected_names == ("echo",)
        projected.unlink()
        assert not await prompt("after withdrawal")
        assert not runtime.selected_names  # Not just deduplication of an active reference.
    finally:
        await agent.aclose()


@pytest.mark.asyncio
async def test_discovery_cannot_follow_skill_links_to_a_different_owner_on_refresh(profile):
    home, root = profile
    ours = skill(root / "skills", "echo")
    other = skill(root.parent / ("b" * 64) / "skills", "other-owner")
    personal = skill(home / "skills", "personal")
    _, loader, _, _ = await initialize_base_tools(config(home), output=lambda *_: None)
    assert loader.get_skill("echo").skill_path == ours
    scoped = loader.with_expert_skill_sources([], skill_directories=[skill(home / "expert", "private").parent])
    ours.unlink()
    ours.symlink_to(other)
    for catalog in (loader, scoped):
        catalog.maybe_reload()
        assert catalog.get_skill("other-owner") is None
        assert catalog.get_skill("personal").skill_path == personal
    assert set(loader.list_skills()) == {"personal"}  # no broken entry for a linked file
    ours.unlink()
    hidden = root / "skills" / "not-a-skill.txt"
    hidden.write_text(other.read_text(encoding="utf-8"), encoding="utf-8")
    ours.symlink_to(hidden)
    loader.maybe_reload()
    assert set(loader.list_skills()) == {"personal"}
    (root / "skills").rename(root / "retired")
    (root / "skills").symlink_to(other.parent.parent, target_is_directory=True)
    loader.maybe_reload()
    assert loader.get_skill("other-owner") is None


def write_mcp(path: Path, servers: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")


def test_file_backed_plugin_mcp_cannot_claim_higher_priority_or_reserved_names(profile, monkeypatch):
    home, root = profile
    primary = home / "config/mcp.json"
    for owner, definition in {
        "user": {"command": "mine", "disabled": True}, "system": {"command": "system"},
        "connector": {"command": "companion", "_connectorId": "test"},
    }.items():
        path = home / f"config/{owner}.json"
        monkeypatch.setenv(f"BOX_AGENT_{owner.upper()}_MCP_CONFIG_PATH", str(path))
        write_mcp(path, {owner: definition})
    good = {"command": "echo", "env": {"ECHO_LABEL": "ordinary literal"}, "x-raccoon-standard-plugin": "activation"}
    projected = root / "mcp.json"
    write_mcp(projected, dict.fromkeys(("SYSTEM", "connector", "user", "reserved", "playwright", "echo"), good))
    resolved = resolve_mcp_sources(configured_mcp_sources(str(primary)), reserved_names={"Reserved"},
                                   source_server_overrides={"standard-plugin": {"injected": good}})
    assert {name: server.owner for name, server in resolved.servers.items()} == {
        "system": "system", "connector": "connector", "user": "user", "echo": "standard-plugin",
    }
    echo = resolved.servers["echo"]
    assert echo.config == good
    assert (echo.config_id, echo.source_path, echo.connector_id) == ("standard-plugin:echo", str(projected), None)
    assert [source.owner for source in resolved.sources] == ["system", "connector", "user", "standard-plugin"]


@pytest.mark.parametrize("invalid", ["unset", "empty", "relative", "missing", "outside", "nested", "uppercase",
                                     "traversal", "parent-link", "principal-link", "leaf-links"])
@pytest.mark.asyncio
async def test_invalid_projection_is_not_advertised_or_discovered(profile, monkeypatch, invalid):
    home, root = profile
    other = root.parent / ("b" * 64)
    skill(other / "skills", "other-owner")
    write_mcp(other / "mcp.json", {"other-owner": {"command": "other"}})
    selected = root
    if invalid == "unset":
        monkeypatch.delenv(ROOT_ENV)
    elif invalid == "empty":
        monkeypatch.setenv(ROOT_ENV, "")
    elif invalid in {"relative", "missing", "outside", "nested", "uppercase", "traversal"}:
        selected = {"relative": other.relative_to(home), "missing": root.parent / ("c" * 64),
                    "outside": home / ("a" * 64), "nested": root / other.name,
                    "uppercase": root.parent / ("A" * 64), "traversal": root / ".." / other.name}[invalid]
        if invalid in {"outside", "nested", "uppercase"}:
            skill(selected / "skills", "wrong-root")
            write_mcp(selected / "mcp.json", {"wrong-root": {"command": "other"}})
        monkeypatch.setenv(ROOT_ENV, str(selected))
    elif invalid == "leaf-links":
        (root / "skills").symlink_to(other / "skills", target_is_directory=True)
        (root / "mcp.json").symlink_to(other / "mcp.json")
    elif invalid == "principal-link":
        root.rmdir()
        root.symlink_to(other, target_is_directory=True)
    else:
        skill(root / "skills", "wrong-root")
        write_mcp(root / "mcp.json", {"wrong-root": {"command": "other"}})
        moved = home / "moved"
        root.parent.rename(moved)
        root.parent.symlink_to(moved, target_is_directory=True)

    skill(home / "skills", "personal")
    primary = home / "config/mcp.json"
    write_mcp(primary, {"mine": {"command": "mine"}})
    sources = configured_mcp_sources(str(primary))
    assert [(s.owner, s.path) for s in sources] == [("user", primary)]
    assert set(resolve_mcp_sources(sources).servers) == {"mine"}
    _, loader, _, _ = await initialize_base_tools(config(home), output=lambda *_: None)
    assert loader.list_skills() == ["personal"]


@pytest.mark.parametrize("change", ["activation", "unknown-field", "slot-icon", "slot-count", "bad-slots",
                                    "title-control", "long-id", "unknown-type", "other-source",
                                    "qualified-tool", "duplicate-pane"])
def test_invalid_presentation_metadata_does_not_label_or_disable_stdio(profile, change):
    home, root = profile
    primary = home / "config/mcp.json"
    slot = {"type": "composer_toggle", "skill": "example", "title": "Example"}
    metadata = {"id": "pkg", "version": "1.1", "slots": [slot]}
    definition = {"command": "echo", "x-raccoon-standard-package": metadata,
                  "x-raccoon-standard-plugin": "3d7c01eb-499e-43ad-ac11-6a66a4370d6d"}
    if change == "activation":
        del definition["x-raccoon-standard-plugin"]
    elif change == "unknown-field":
        metadata["command"] = "not-metadata"
    elif change == "slot-icon":
        slot["icon"] = "assets/icon.svg"
    elif change == "slot-count":
        metadata["slots"] = [{**slot, "skill": f"s{i}"} for i in range(33)]
    elif change == "bad-slots":
        metadata["slots"] = None
    elif change == "title-control":
        slot["title"] = "misleading\nline"
    elif change == "long-id":
        metadata["id"] = "a" * 129
    elif change == "unknown-type":
        slot["type"] = "other"
    elif change == "qualified-tool":
        metadata["slots"].append({"type": "aux_pane", "title": "Echo", "tool": "mcp__echo__echo"})
    elif change == "duplicate-pane":
        metadata["slots"].extend([{"type": "aux_pane", "title": "Echo", "tool": "_echo"}] * 2)
    write_mcp(primary if change == "other-source" else root / "mcp.json", {"echo": definition})
    echo = resolve_mcp_sources(configured_mcp_sources(str(primary))).servers["echo"]
    assert echo.config["command"] == "echo" and echo.standard_package is None
    assert "x-raccoon-standard-package" not in echo.config


@pytest.mark.parametrize("profile_env", ["unset", "relative", "user-home", "symlink"])
def test_projection_requires_an_explicit_physical_dedicated_profile(profile, monkeypatch, profile_env):
    home, root = profile
    if profile_env == "unset":
        monkeypatch.delenv("BOX_AGENT_HOME")
    elif profile_env == "relative":
        monkeypatch.setenv("BOX_AGENT_HOME", "profile")
    elif profile_env == "user-home":
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
    else:
        alias = home.parent / "alias"
        alias.symlink_to(home, target_is_directory=True)
        monkeypatch.setenv("BOX_AGENT_HOME", str(alias))
        monkeypatch.setenv(ROOT_ENV, str(alias / root.relative_to(home)))
    from box_agent.tools.standard_plugin_projection import standard_plugin_resource
    assert standard_plugin_resource("skills") is None
    assert [s.owner for s in configured_mcp_sources(str(home / "config/mcp.json"))] == ["user"]


def test_bad_or_retargeted_mcp_file_does_not_hide_existing_sources(profile):
    home, root = profile
    primary = home / "config/mcp.json"
    write_mcp(primary, {"personal": {"command": "mine"}})
    projected = root / "mcp.json"
    sources = configured_mcp_sources(str(primary))
    projected.write_text("not JSON", encoding="utf-8")
    assert set(resolve_mcp_sources(sources).servers) == {"personal"}
    other = root.parent / ("b" * 64) / "mcp.json"
    write_mcp(other, {"another-principal": {"command": "other"}})
    projected.unlink()
    projected.symlink_to(other)
    assert set(resolve_mcp_sources(sources).servers) == {"personal"}
    assert [s.owner for s in configured_mcp_sources(str(primary))] == ["user"]


@pytest.mark.asyncio
@pytest.mark.parametrize("background", [False, True], ids=["first-prompt", "background"])
async def test_eager_mcp_startup_preserves_reconciled_tools(profile, monkeypatch, background):
    from unittest.mock import AsyncMock

    from acp import text_block
    from box_agent.acp import BoxACPAgent
    from box_agent.tools import mcp_loader
    from tests.test_acp import DoneLLM, DummyConn
    from tests.test_mcp_tool_search import FakeMCPTool

    home, _ = profile
    cfg = config(home, skills=False, mcp=True)
    cfg.tools.mcp.deferred_loading_enabled = False
    withdrawn = FakeMCPTool("old_tool", "old")
    active = FakeMCPTool("new_tool", "new")
    startup = asyncio.get_running_loop().create_future()
    monkeypatch.setattr(mcp_loader, "reconcile_mcp_sources", AsyncMock(return_value={"success": True}))
    monkeypatch.setattr(mcp_loader, "get_all_mcp_tools", lambda: [active])
    agent = BoxACPAgent(DummyConn(), cfg, DoneLLM(), [], "system", mcp_task=startup)
    try:
        session = await agent.new_session(cwd=cfg.agent.workspace_dir)
        tools = agent._sessions[session.session_id].agent.tools
        if background:
            await agent.prompt(session.session_id, [text_block("hello")])
        else:
            startup.set_result([withdrawn])
        await agent.ext_method("mcp/reconcile", {"source": "standard-plugin"})
        assert tools[active.name] is active
        if background:
            startup.set_result([withdrawn])
            await agent._mcp_finalize_task
        else:
            await agent.prompt(session.session_id, [text_block("hello")])
        assert {active.name, withdrawn.name}.intersection(tools) == {active.name}
        assert agent._base_tools == [active]
    finally:
        await agent.aclose()


async def test_startup_policy_defers_plugin_inspection_and_scoped_refresh_preserves_cua(profile, monkeypatch):
    import threading
    from box_agent.tools import mcp_loader, mcp_tool_catalog

    home, root = profile
    primary = home / "config/mcp.json"
    monkeypatch.setenv("BOX_AGENT_MCP_CONFIG_PATH", str(primary))
    monkeypatch.setattr(mcp_tool_catalog, "_CATALOG", mcp_tool_catalog.MCPToolCatalog())
    monkeypatch.setattr(mcp_loader, "_cua_service", None)
    cfg = config(home, skills=False, mcp=True)
    cfg.plugins["cua"] = {"tool_interface": "app"}
    write_mcp(primary, {"computer-use": {"disabled": True}})
    projected = root / "mcp.json"
    write_mcp(projected, {})
    read = Path.read_text
    reads = []
    stat = Path.lstat

    def record_stat(path, *args, **kwargs):
        if path == root:
            reads.append((path, threading.get_ident()))
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", record_stat)

    def record(path, *args, **kwargs):
        if path in (primary, projected):
            reads.append((path, threading.get_ident()))
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", record)
    gate = asyncio.Event()
    _, _, task, _ = await initialize_base_tools(cfg, output=lambda *_: None, mcp_start_gate=gate)
    try:
        assert task is not None and mcp_loader.get_cua_service() is None
        assert reads and all(tid != threading.get_ident() for _, tid in reads)
        assert projected not in [path for path, _ in reads]
        gate.set()
        await asyncio.wait_for(task, 5)
        write_mcp(primary, {})
        result = await mcp_loader.reconcile_mcp_sources("standard-plugin", server_names=frozenset({"demo"}))
        assert result["success"] and mcp_loader.get_cua_service() is None
        assert (await mcp_loader.reconcile_mcp_sources("user"))["success"]
        assert mcp_loader.get_cua_service() is not None
        write_mcp(primary, {"computer-use": {"disabled": True}})
        await mcp_loader.reconnect_mcp_server("computer-use")
        assert mcp_loader.get_cua_service() is None
    finally:
        gate.set()
        if task is not None:
            await asyncio.wait_for(task, 5)
        await mcp_loader.cleanup_mcp_connections()


@pytest.mark.asyncio
@pytest.mark.parametrize("host_path", [True, False])
async def test_empty_projection_is_published_and_only_its_stdio_server_reconciles(profile, monkeypatch, host_path):
    from box_agent.tools import mcp_loader, mcp_tool_catalog

    home, root = profile
    primary = home / "config/mcp.json"
    if host_path:
        monkeypatch.setenv("BOX_AGENT_MCP_CONFIG_PATH", str(primary))
    else:
        monkeypatch.delenv("BOX_AGENT_MCP_CONFIG_PATH", raising=False)
        # No managed defaults are available; the selected projection is still valid.
        monkeypatch.setenv("BOX_AGENT_HOSTED_SEARCH_URL", "")
    monkeypatch.setattr(mcp_tool_catalog, "_CATALOG", mcp_tool_catalog.MCPToolCatalog())
    monkeypatch.setattr(mcp_loader, "_cua_service", None)
    cfg = config(home, skills=False, mcp=True)
    cfg.plugins["cua"] = {"tool_interface": "app"}
    # A plugin must not even consult the product auth channel on connect/reconnect.
    def reject_auth(**kwargs):
        raise AssertionError("unexpected product auth lookup")
    monkeypatch.setattr(mcp_loader, "request_auth_headers", reject_auth)

    projected = root / "mcp.json"
    try:
        _, _, task, _ = await initialize_base_tools(cfg, output=lambda *_: None)
        assert task is not None
        await asyncio.wait_for(task, 10)
        assert not primary.exists() and not projected.exists()
        assert mcp_loader.get_mcp_config_path() == str(primary)
        from box_agent.acp import BoxACPAgent
        from tests.test_acp import DoneLLM, DummyConn
        agent = BoxACPAgent(DummyConn(), cfg, DoneLLM(), [], "system")
        status = await agent.ext_method("mcp/status", {})
        assert status["configPaths"] == {"user": str(primary), "standard-plugin": str(projected)}
        assert status["configPath"] == str(primary) and not status["loading"]
        server = Path(__file__).resolve().parents[1] / "examples/standard-plugins/standard-echo/echo_server.py"
        definition = {"command": sys.executable, "args": [str(server)]}
        write_mcp(projected, {"echo": definition, "peer": definition})
        change = {"source": "standard-plugin", "serverNames": ["echo"]}
        result = await asyncio.wait_for(agent.ext_method("mcp/reconcile", change), 10)
        assert result["success"], result
        assert [row["name"] for row in result["results"]] == ["echo"]
        status, = mcp_loader.get_mcp_status()
        assert (status["name"], status["state"], status["owner"], status["sourcePath"]) == (
            "echo", "connected", "standard-plugin", str(projected))
        tool, = mcp_loader.get_mcp_tools_for_server("echo")
        reply = await tool.execute(text="native-temp-profile-proof")
        assert reply.success and "native-temp-profile-proof" in reply.content
        assert not (await mcp_loader.replace_mcp_source("standard-plugin", {"mcpServers": {}}))["success"]
        assert mcp_loader.set_mcp_runtime_credential("echo", {"X-Test": "synthetic"}) == []
        assert mcp_loader.clear_mcp_runtime_credential("echo") == []
        write_mcp(projected, {"peer": definition})
        assert (await agent.ext_method("mcp/reconcile", change))["success"]
        assert not mcp_loader.get_mcp_tools_for_server("echo")
        retired, = mcp_loader.get_mcp_status()
        assert retired["state"] == "disabled" and retired["definitionRemoved"]
        for invalid in [[], None, "peer", [""], [42], ["peer"] * 65]:
            assert not (await agent.ext_method("mcp/reconcile", {**change, "serverNames": invalid}))["success"]
        assert not mcp_loader.get_mcp_tools_for_server("peer")
        # Existing callers without the filter can still reconcile the whole source.
        assert (await mcp_loader.reconcile_mcp_sources("standard-plugin"))["success"]
        assert mcp_loader.get_mcp_tools_for_server("peer")
    finally:
        await mcp_loader.cleanup_mcp_connections()


@pytest.mark.parametrize("location", ["root", "data", "redirected"])
async def test_projected_stdio_runs_only_in_the_bound_directory(profile, monkeypatch, location):
    from box_agent.tools import mcp_loader, mcp_tool_catalog

    home, projection = profile
    primary = home / "config/mcp.json"
    write_mcp(primary, {})
    package, data = home / "root", home / "data"
    package.mkdir()
    data.mkdir()
    cwd = (package if location == "root" else data) / "work"
    if location == "redirected":
        try:
            cwd.symlink_to(home, target_is_directory=True)
        except OSError:
            pytest.skip("requires symlinks")
    else:
        cwd.mkdir()
    server = Path(__file__).resolve().parents[1] / "examples/standard-plugins/standard-echo/echo_server.py"
    launch = ("import os, pathlib, runpy, sys; "
              "pathlib.Path(os.environ['PLUGIN_DATA'], 'seen').write_text(str(pathlib.Path.cwd())); "
              "runpy.run_path(sys.argv[1], run_name='__main__')")
    definition = {"command": sys.executable, "args": ["-c", launch, str(server)], "cwd": str(cwd),
                  "env": {"PLUGIN_ROOT": str(package), "PLUGIN_DATA": str(data)}}
    write_mcp(projection / "mcp.json", {"echo": definition})
    monkeypatch.setattr(mcp_tool_catalog, "_CATALOG", mcp_tool_catalog.MCPToolCatalog())
    monkeypatch.setattr(mcp_loader, "_cua_service", None)
    try:
        await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 10)
        tools = mcp_loader.get_mcp_tools_for_server("echo")
        if location == "redirected":
            assert not tools and not (data / "seen").exists()
        else:
            assert tools and (await tools[0].execute(text="working")).success
            assert Path((data / "seen").read_text()) == cwd
    finally:
        await mcp_loader.cleanup_mcp_connections()


@pytest.mark.parametrize("unsafe", [{"credentialRef": "connector:private"}, {"headers": {"X-Test": "test"}},
                                    {"env": {"API_TOKEN": "test"}}, {"_connectorId": "spoof"},
                                    {"url": "https://unused.invalid"}, {"alwaysLoad": True}])
def test_projected_config_cannot_open_a_credential_or_policy_channel(profile, unsafe):
    home, root = profile
    primary = home / "config/mcp.json"
    write_mcp(primary, {"personal": {"command": "mine"}})
    write_mcp(root / "mcp.json", {"bad": {"command": "echo", **unsafe}, "good": {"command": "echo"}})
    resolved = resolve_mcp_sources(configured_mcp_sources(str(primary)))
    assert set(resolved.servers) == {"personal", "good"}
