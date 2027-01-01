"""Agent-managed installations are the sole source of enabled local package resources."""
import asyncio
import json
import shutil
import threading
from pathlib import Path

import pytest

from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.plugins import installed
from box_agent.tools import mcp_loader, mcp_tool_catalog
from box_agent.tools.mcp_sources import configured_mcp_sources, installed_stdio, resolve_mcp_sources
from box_agent.tools.setup import initialize_base_tools


ECHO = Path(__file__).resolve().parents[1] / "examples/standard-plugins/standard-echo"


@pytest.fixture
def home(tmp_path, monkeypatch):
    base = tmp_path / "profile"
    base.mkdir()
    monkeypatch.setenv("BOX_AGENT_HOME", str(base))
    monkeypatch.setenv("BOX_AGENT_STANDARD_PLUGINS_ENABLED", "1")
    monkeypatch.setenv("BOX_AGENT_STANDARD_PLUGIN_ROOT", str(base / "plugins"))
    monkeypatch.setenv("BOX_AGENT_BUILTIN_SKILLS_DIR", str(base / "builtin"))
    monkeypatch.setenv("BOX_AGENT_PLUGIN_SKILLS_DIR", str(base / "plugins/packages"))
    monkeypatch.setattr("box_agent.tools.skill_loader.SKILL_SETTINGS_PATH", base / "config/skill-settings.json")
    for owner in ("SYSTEM", "CONNECTOR", "USER"):
        monkeypatch.delenv(f"BOX_AGENT_{owner}_MCP_CONFIG_PATH", raising=False)
    return base


def sources(home):
    return configured_mcp_sources(str(home / "mcp.json"), strict_projection=True)


def test_managed_source_before_install_and_without_opt_in(home, monkeypatch):
    assert sources(home)[-1].path == home / "plugins/installed.json"
    assert not resolve_mcp_sources(sources(home), strict_projection=True).servers
    assert not (home / "plugins").exists()
    monkeypatch.delenv("BOX_AGENT_STANDARD_PLUGINS_ENABLED")
    assert [source.owner for source in sources(home)] == ["user"]


def install(home, directory=ECHO, **options):
    preview = installed.preview_install(home, directory)
    return installed.install(home, directory, preview["digest"], **options)


def enable(home, row):
    return installed.set_enabled(home, row["id"], True, row["digest"])


def disable(home, row):
    return installed.set_enabled(home, row["id"], False, row["digest"], activation=row["activation"])


def write_skill(directory, name):
    path = directory / name / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(f"---\nname: {name}\ndescription: Test method\n---\nBody\n", encoding="utf-8")


def config(home, *, mcp=False):
    return Config(llm=LLMConfig(api_key="test"), agent=AgentConfig(workspace_dir=str(home / "work")),
                  tools=ToolsConfig(enable_bash=False, enable_mcp=mcp, enable_skills=True))


async def test_managed_skill_keeps_registered_name_and_loads_edited_body(home):
    row = install(home, ECHO.parent / "standard-view", activate=True)
    name = next(s["skill"] for s in row["plan"]["slots"] if s["type"] == "composer_toggle")
    path = home / "plugins/packages" / row["id"] / "root/skills" / name / "SKILL.md"
    path.write_text("---\nname: edited-name\ndescription: Edited\n---\nEdited body", encoding="utf-8")
    _, loader, _, _ = await initialize_base_tools(config(home), output=lambda *_: None)
    assert loader.list_skills() == [name]
    assert loader.get_skill(name).content == "Edited body"

    path.write_text("---\nname: second-name\ndescription: Reload\n---\nUpdated body", encoding="utf-8")
    await loader.areload()
    assert loader.list_skills() == [name]
    assert loader.get_skill(name).content == "Updated body"
    disable(home, row)
    await loader.areload()
    assert loader.get_skill(name) is None


async def test_same_acp_instance_tracks_activation_and_withdrawal(home, monkeypatch):
    from box_agent.acp import BoxACPAgent
    from tests.test_acp import DoneLLM, DummyConn

    monkeypatch.setenv("BOX_AGENT_MCP_CONFIG_PATH", str(home / "mcp.json"))
    monkeypatch.setattr(mcp_tool_catalog, "_CATALOG", mcp_tool_catalog.MCPToolCatalog())
    monkeypatch.setattr(mcp_loader, "_cua_service", None)
    name = "standard-echo"
    cfg = config(home, mcp=True)
    cfg.plugins["cua"] = {"tool_interface": "app"}
    cfg_path = home / "plugins/installed.json"
    root = home / "plugins/packages" / name / "root"
    expected_skill = root / "skills/standard-echo/SKILL.md"
    ready = asyncio.Event()
    change = {"source": "standard-plugin", "serverNames": [name]}
    try:
        tools, loader, mcp, discovery = await initialize_base_tools(
            cfg, output=lambda *_: None, defer_skills=True, mcp_start_gate=ready,
        )
        ready.set()
        await asyncio.wait_for(asyncio.gather(mcp, discovery), 10)
        agent = BoxACPAgent(DummyConn(), cfg, DoneLLM(), tools, "system", skill_loader=loader)

        async def claims():
            result = await agent.ext_method("list_skills", {"standardPluginLifecycle": 1, "names": [name]})
            return result["skills"]

        async def refresh():
            result = await asyncio.wait_for(agent.ext_method("mcp/reconcile", change), 10)
            assert result["success"] and result["configPaths"]["standard-plugin"] == str(cfg_path)
            return mcp_loader.get_mcp_tools_for_server(name)

        assert (await agent.ext_method("mcp/status", {}))["configPaths"]["standard-plugin"] == str(cfg_path)
        row = install(home)
        assert not await claims()
        assert not await refresh()
        # No copied skill tree: both the server and Skill body come from the installed package.
        row = enable(home, row)
        assert await claims() == [{"name": name, "source": "user", "path": str(expected_skill)}]
        first, = await refresh()
        assert first.standard_plugin == {"id": name, "version": "1.0.0", "server": name, "tool": "echo"}
        response = await asyncio.wait_for(first.execute(text="managed-test"), 5)
        assert response.success and "managed-test" in response.content
        assert not (home / "plugins/mcp.json").exists()
        assert not (home / "plugins/skills" / name).exists()

        def busy(*args):
            raise PermissionError

        with monkeypatch.context() as patch:
            patch.setattr(installed, "_program_root", busy)
            failed = await agent.ext_method("mcp/reconcile", change)
            assert failed["success"] is False
            assert list(mcp_loader.get_mcp_tools_for_server(name)) == [first]
            other = await agent.ext_method("mcp/reconcile", {**change, "serverNames": ["unrelated"]})
            assert other["success"]
        assert await refresh()
        row = disable(home, row)
        assert not await claims()
        assert not await refresh()
        assert expected_skill.is_file()
        with pytest.raises(OSError):
            loader.read_skill_bytes(expected_skill)
        row = enable(home, row)
        second, = await refresh()
        assert second.standard_binding != first.standard_binding
        assert (await claims())[0]["path"] == str(expected_skill)
        assert (await asyncio.wait_for(second.execute(text="again"), 5)).success
        disable(home, row)
        installed.uninstall(home, name, row["digest"])
        assert not await claims()
        assert not await refresh()
    finally:
        await mcp_loader.cleanup_mcp_connections()


@pytest.mark.parametrize("already_read", [False, True])
async def test_ordinary_turn_cannot_read_a_withdrawn_plugin(home, already_read):
    from box_agent.tools.skill_tool import GetSkillTool

    row = enable(home, install(home, servers=[]))
    _, loader, _, _ = await initialize_base_tools(config(home), output=lambda *_: None)
    reader = GetSkillTool(loader)
    assert loader.get_skill("standard-echo") is not None
    if already_read:
        assert (await reader.execute("standard-echo")).success
    disable(home, row)
    await loader.prepare_turn(())
    denied = await reader.execute("standard-echo")
    assert not denied.success and not denied.content
    enable(home, row)
    assert (await reader.execute("standard-echo")).success


async def test_only_enabled_declared_resources_are_loaded(home, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_PLUGIN_SKILLS_DIR", str(home / "plugins/skills"))
    row = install(home, servers=[])
    enable(home, row)
    other = install(home, ECHO.parent / "standard-view")
    # Built-in plugin methods retain their own source, user data and abandoned packages are ignored.
    write_skill(home / "plugins/skills", "desktop-method")
    write_skill(home / "plugins/packages/standard-echo/data", "private")
    write_skill(home / "plugins/packages/orphan/root/skills", "unregistered")
    write_skill(home / "standard-plugins" / ("a" * 64) / "skills", "old-account")
    (home / "plugins/mcp.json").write_text('{"mcpServers":{"injected":{"command":"ignored"}}}', encoding="utf-8")
    _, loader, _, _ = await initialize_base_tools(config(home), output=lambda *_: None)
    assert set(loader.list_skills()) == {"standard-echo", "desktop-method"}
    assert not resolve_mcp_sources(sources(home)).servers
    enable(home, other)
    await loader.areload()
    assert "standard-view" in loader.list_skills()
    servers = resolve_mcp_sources(sources(home)).servers
    assert set(servers) == {"standard-view"}
    view = servers["standard-view"]
    assert view.standard_package["slots"] == other["plan"]["slots"]
    directory = home / "plugins/packages/standard-view"
    assert view.config["cwd"] == str(directory / "root")
    assert view.config["env"]["PLUGIN_DATA"] == str(directory / "data")
    assert view.config["env"]["PLUGIN_ROOT"] == str(directory / "root")
    assert view.config["args"][-1] == str(directory / "root/view_server.py")

    (directory / "root/plugin.json").unlink()
    await loader.areload()
    assert set(loader.list_skills()) == {"standard-echo", "desktop-method"}
    assert not resolve_mcp_sources(sources(home)).servers


async def test_broken_installation_retains_its_live_server_without_blocking_peers(home, monkeypatch):
    monkeypatch.setattr(mcp_tool_catalog, "_CATALOG", mcp_tool_catalog.MCPToolCatalog())
    monkeypatch.setattr(mcp_loader, "_cua_service", None)
    primary = home / "mcp.json"
    primary.write_text("{}", encoding="utf-8")
    package = shutil.copytree(ECHO, home.parent / "echo")
    config_path = package / ".mcp.json"
    config_path.write_text(config_path.read_text().replace("standard-echo", "echo-alias"), encoding="utf-8")
    row = enable(home, install(home, package))
    index = home / "plugins/installed.json"

    async def refresh(name):
        return await mcp_loader.reconcile_mcp_sources("standard-plugin", server_names=frozenset({name}))

    try:
        await asyncio.wait_for(mcp_loader.load_mcp_tools_async(str(primary)), 10)
        first, = mcp_loader.get_mcp_tools_for_server("echo-alias")
        peer = enable(home, install(home, ECHO.parent / "standard-view"))
        registry = json.loads(index.read_text(encoding="utf-8"))
        original = registry["packages"][row["id"]]
        registry["packages"][row["id"]] = {**original, "plan": {**original["plan"], "id": peer["id"]}}
        index.write_text(json.dumps(registry), encoding="utf-8")

        failed = await refresh("echo-alias")
        assert not failed["success"] and "unreadable installation" in failed["error"]
        assert not (await mcp_loader.reconnect_mcp_server("echo-alias"))["success"]
        assert (await refresh("standard-view"))["success"]
        assert mcp_loader.get_mcp_tools_for_server("standard-view")
        disable(home, peer)
        assert not (await mcp_loader.reconcile_mcp_sources())["success"]
        assert not mcp_loader.get_mcp_tools_for_server("standard-view")
        assert list(mcp_loader.get_mcp_tools_for_server("echo-alias")) == [first]
        assert (await asyncio.wait_for(first.execute(text="still-live"), 5)).success

        registry = json.loads(index.read_text(encoding="utf-8"))
        registry["packages"][row["id"]] = original
        index.write_text(json.dumps(registry), encoding="utf-8")
        disable(home, row)
        assert (await refresh("echo-alias"))["success"]
        assert not mcp_loader.get_mcp_tools_for_server("echo-alias")
    finally:
        await mcp_loader.cleanup_mcp_connections()


def test_broken_registry_is_not_an_authorized_withdrawal(home):
    enable(home, install(home))
    snapshot = sources(home)
    assert resolve_mcp_sources(snapshot).servers
    index = home / "plugins/installed.json"
    index.write_text("{", encoding="utf-8")
    with pytest.raises(ValueError, match="unreadable projection"):
        resolve_mcp_sources(snapshot, strict_projection=True)
    damaged = resolve_mcp_sources(snapshot)
    assert not damaged.servers and damaged.conflicts


async def test_native_paths_are_bound_once_and_scoped_to_requested_server(home, monkeypatch):
    # A literal placeholder in the profile name must not trigger recursive expansion.
    home = home / "profile ${PLUGIN_DATA}"
    home.mkdir()
    monkeypatch.setenv("BOX_AGENT_HOME", str(home))
    monkeypatch.setenv("BOX_AGENT_STANDARD_PLUGIN_ROOT", str(home / "plugins"))
    source = home.parent.parent / "native"
    source.mkdir()
    schema = "https://agent-plugins.org/schemas/1.0.0/"
    (source / "plugin.json").write_text(json.dumps({
        "$schema": schema + "plugin.schema.json", "name": "native", "version": "1",
    }), encoding="utf-8")
    definition = {"type": "stdio", "command": "python", "cwd": "${PLUGIN_DATA}/work",
                  "args": ["--file=${PLUGIN_ROOT}/plugin.json", "--cache=${PLUGIN_DATA}/work"],
                  "env": {"PAIR": "${PLUGIN_ROOT}|${PLUGIN_DATA}"}}
    (source / "mcp.json").write_text(json.dumps({
        "$schema": schema + "mcp.schema.json", "mcpServers": {"first": definition, "second": definition},
    }), encoding="utf-8")
    enable(home, install(home, source))
    result = resolve_mcp_sources(sources(home), projection_names=frozenset({"FIRST"}))
    assert set(result.servers) == {"first"}
    first = result.servers["first"].config
    directory = home / "plugins/packages/native"
    root = directory / "root"
    data = directory / "data"
    assert first["cwd"] == str(data / "work")
    assert (data / "work").is_dir()
    assert first["args"] == [f"--file={root}/plugin.json", f"--cache={data}/work"]
    assert first["env"]["PAIR"] == f"{root}|{data}"
    async with installed_stdio(result.servers["first"]) as launch:
        program = Path(launch["env"]["PLUGIN_ROOT"])
        assert program != root and (program / "plugin.json").read_bytes() == (root / "plugin.json").read_bytes()
        assert launch["env"]["PLUGIN_DATA"] == str(data) and launch["cwd"] == first["cwd"]
        assert launch["args"] == [f"--file={program}/plugin.json", f"--cache={data}/work"]
        assert launch["env"]["PAIR"] == f"{program}|{data}"
    assert not program.exists() and root.is_dir() and data.is_dir()


@pytest.mark.parametrize("cancel", [False, True])
async def test_incomplete_program_copy_never_launches_or_blocks_withdrawal(home, monkeypatch, cancel):
    row = install(home, activate=True)
    definition = resolve_mcp_sources(sources(home)).servers["standard-echo"]
    loop = asyncio.get_running_loop()
    copied, release = asyncio.Event(), threading.Event()
    copy_program = installed._copy_program
    programs = []

    def stall(root, destination):
        copy_program(root, destination)
        if root.name == "root":
            programs.append(destination)
            loop.call_soon_threadsafe(copied.set)
            assert release.wait(5)

    async def launch():
        async with installed_stdio(definition):
            pytest.fail("a cancelled or revoked launch reached stdio")

    monkeypatch.setattr(installed, "_copy_program", stall)
    pending = asyncio.create_task(launch())
    try:
        await asyncio.wait_for(copied.wait(), 3)
        if cancel:
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(pending, 1)
        else:
            disable(home, row)
            installed.uninstall(home, row["id"], row["digest"])
        assert programs[0].is_dir()
    finally:
        release.set()
    if not cancel:
        with pytest.raises(ValueError, match="OWNERSHIP_CHANGED"):
            await asyncio.wait_for(pending, 2)
    for _ in range(100):
        if not programs[0].parent.exists():
            break
        await asyncio.sleep(.02)
    assert not programs[0].parent.exists()


@pytest.mark.parametrize("target", ["plugins", "plugins/installed.json", "plugins/packages"])
async def test_symlink_replacement_cannot_publish_resources(home, target):
    write_skill(home / "skills", "ordinary")
    enable(home, install(home))
    original = home / target
    moved = original.rename(home.parent / "moved")
    try:
        original.symlink_to(moved, target_is_directory=moved.is_dir())
    except OSError:
        pytest.skip("requires symlinks")
    assert not resolve_mcp_sources(configured_mcp_sources(str(home / "mcp.json"))).servers
    _, loader, _, _ = await initialize_base_tools(config(home), output=lambda *_: None)
    assert loader.list_skills() == ["ordinary"]


@pytest.mark.parametrize("live", [True, False])
async def test_native_skill_source_cannot_alias_disabled_packages(home, live, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_PLUGIN_SKILLS_DIR", str(home / "plugins/skills"))
    install(home)
    write_skill(home / "skills", "ordinary")
    if live:
        _, loader, _, _ = await initialize_base_tools(config(home), output=lambda *_: None)
    try:
        (home / "plugins/skills").symlink_to(home / "plugins/packages", target_is_directory=True)
    except OSError:
        pytest.skip("requires symlinks")
    if live:
        await loader.areload()
    else:
        _, loader, _, _ = await initialize_base_tools(config(home), output=lambda *_: None)
    assert loader.list_skills() == ["ordinary"]


async def test_live_catalog_is_read_only_and_withdrawal_preserves_other_sessions(home, monkeypatch):
    from acp import RequestError, text_block
    from box_agent.acp import BoxACPAgent
    from tests.test_acp import DoneLLM, DummyConn

    selected = enable(home, install(home, ECHO.parent / "standard-view"))
    peer = enable(home, install(home))
    cfg = config(home)
    tools, loader, _, _ = await initialize_base_tools(cfg, output=lambda *_: None)
    agent = BoxACPAgent(DummyConn(), cfg, DoneLLM(), tools, "system", skill_loader=loader)

    async def catalog():
        response = await agent.ext_method("plugins/catalog", {})
        return {item["id"]: item for item in response["items"]}

    try:
        first = await agent.new_session(cwd=cfg.agent.workspace_dir, sessionMode="general")
        other = await agent.new_session(cwd=cfg.agent.workspace_dir, sessionMode="general")
        await agent.prompt(first.session_id, [text_block("view")], selectedSkillNames=["standard-view"])
        await agent.prompt(other.session_id, [text_block("echo")], selectedSkillNames=["standard-echo"])
        first_runtime = agent._sessions[first.session_id].agent.skill_runtime
        other_runtime = agent._sessions[other.session_id].agent.skill_runtime
        assert first_runtime.selected_names == ("standard-view",)
        assert other_runtime.selected_names == ("standard-echo",)

        before = await catalog()
        view = before["standard-view"]
        assert view["state"] == "enabled" and view["enabled"]
        assert view["activation"] == selected["activation"]
        assert view["servers"] == ["standard-view"]
        assert view["slots"] == selected["plan"]["slots"]
        assert view["skills"] == [{"name": "standard-view", "path": str(
            home / "plugins/packages/standard-view/root/skills/standard-view/SKILL.md"
        )}]
        assert not {"mcpServers", "plan", "command", "env"} & view.keys()
        with monkeypatch.context() as env:
            env.delenv("BOX_AGENT_STANDARD_PLUGINS_ENABLED")
            with pytest.raises(RequestError, match="Plugin catalog unavailable"):
                await catalog()
        assert await catalog() == before
        # Even an observed catalog ticket and a forged confirmation cannot authorize an ACP write.
        mutation = {"action": "setEnabled", "enabled": False, "id": view["id"], "confirmed": True,
                    "activation": view["activation"], "digest": view["digest"]}
        with pytest.raises(RequestError, match="Invalid plugin catalog query"):
            await agent.ext_method("plugins/catalog", mutation)
        for method in ("plugins/manage", "plugins/install", "plugins/setEnabled", "plugins/uninstall"):
            result = await agent.ext_method(method, mutation)
            assert result == {"error": f"unknown_method: {method}"}
        assert await catalog() == before

        disable(home, selected)
        after = await catalog()
        assert after == {"standard-echo": before["standard-echo"]}
        await agent.prompt(first.session_id, [text_block("view disabled")], selectedSkillNames=["standard-view"])
        await agent.prompt(other.session_id, [text_block("echo again")], selectedSkillNames=["standard-echo"])
        assert not first_runtime.selected_names
        assert other_runtime.selected_names == ("standard-echo",)
        installed.uninstall(home, "standard-view", selected["digest"])
        assert await catalog() == after
        assert after["standard-echo"]["activation"] == peer["activation"]
    finally:
        await agent.aclose()


def install_builtin(home, component, names):
    stage = home / "plugins" / f".stage-{component}"
    for name in names:
        write_skill(stage / "skills", name)
    (stage / "plugin.json").write_text(json.dumps({"name": component, "version": "1.0.0"}))
    plan = {"id": component, "version": "1.0.0", "mcpServers": {},
            "skills": [{"name": name, "path": f"skills/{name}"} for name in names]}
    with installed.builtin_change(home, component, stage=stage, plan=plan, enabled=True):
        pass
    return home / "plugins/packages" / component / "root"


@pytest.mark.parametrize(("component", "names"), [
    ("video", ("hyperframes-video", "hyperframes-video-director")),
    ("computer-use", ("computer-use", "office-gui-basics")),
    ("browser", ("browser-use",)),
])
async def test_builtin_methods_use_only_registry_without_login(home, monkeypatch, component, names):
    from box_agent.tools.skill_tool import GetSkillTool

    monkeypatch.delenv("BOX_AGENT_STANDARD_PLUGINS_ENABLED")
    monkeypatch.delenv("BOX_AGENT_STANDARD_PLUGIN_ROOT")
    monkeypatch.setenv("BOX_AGENT_PREFER_BUNDLED_GUI_SKILLS", "1")
    monkeypatch.setenv("BOX_AGENT_VIDEO_RUNTIME_READY", "1")
    root = install_builtin(home, component, names)
    settings = home / "config/skill-settings.json"
    settings.parent.mkdir(exist_ok=True)
    settings.write_text(json.dumps({"disabledSkillNames": [*names, "ordinary"]}))
    write_skill(home / "skills", "ordinary")
    write_skill(home / "skills", "unrelated")
    write_skill(home / "plugins/skills", "stale")
    write_skill(root.parent / "data", "private")
    write_skill(root / "examples", "undeclared")
    for name in names:
        for directory in ("builtin", "skills", "plugins/skills", "expert"):
            write_skill(home / directory, name)

    _, loader, _, _ = await initialize_base_tools(config(home), output=lambda *_: None)
    assert set(loader.list_skills()) == {"unrelated", *names}
    for name in names:
        skill = loader.get_skill(name)
        assert skill.source == "plugin"
        assert skill.skill_path == root / "skills" / name / "SKILL.md"
        assert (await GetSkillTool(loader).execute(name)).success
    assert await loader.standard_plugin_claims(list(names)) == [
        {"name": name, "source": "reserved", "disabled": True} for name in names
    ]
    settings.write_text(json.dumps({"disabledSkillNames": ["ordinary"]}))
    with installed.builtin_change(home, component, enabled=False):
        pass
    await loader.areload()
    assert loader.list_skills() == ["unrelated"]
    with pytest.raises(OSError):
        loader.read_skill_bytes(skill.skill_path)
    expert = loader.with_expert_skill_sources(list(names), skill_directories=[home / "expert"])
    assert expert.list_skills() == ["unrelated"]
    with installed.builtin_change(home, component, enabled=True):
        pass
    await loader.areload()
    assert set(loader.list_skills()) == {"unrelated", *names}
    with installed.builtin_change(home, component, remove=True):
        pass
    await loader.areload()
    assert loader.list_skills() == ["unrelated"]


async def test_desktop_skills_load_before_extension_gate_and_refresh_independently(home, monkeypatch):
    name = "computer-use"
    root = install_builtin(home, name, [name])
    enable(home, install(home))
    gate = asyncio.Event()
    _, loader, _, discovery = await initialize_base_tools(
        config(home), defer_skills=True, mcp_start_gate=gate, output=lambda *_: None,
    )
    try:
        await asyncio.wait_for(discovery, 5)
        assert loader.list_skills() == [name]
        assert loader.get_skill(name).skill_path == root / "skills" / name / "SKILL.md"
    finally:
        gate.set()
    assert (await loader.standard_plugin_claims(["standard-echo"]))[0]["source"] == "user"
    assert set(loader.list_skills()) == {name, "standard-echo"}
    with installed.builtin_change(home, name, enabled=False):
        pass
    await loader.areload()
    assert loader.list_skills() == ["standard-echo"]
    monkeypatch.delenv("BOX_AGENT_STANDARD_PLUGINS_ENABLED")
    with installed.builtin_change(home, name, enabled=True):
        pass
    _, signed_out, _, _ = await initialize_base_tools(config(home), output=lambda *_: None)
    assert signed_out.list_skills() == [name]
    assert not resolve_mcp_sources(sources(home)).servers


async def test_legacy_video_migration_keeps_related_guide_and_usage_in_one_active_package(home, monkeypatch):
    from box_agent.plugins.desktop_components import manage_component, migrate_builtins
    from box_agent.tools.file.read_tool import ReadTool
    from box_agent.tools.skill_loader import SkillSelector

    monkeypatch.setenv("BOX_AGENT_VIDEO_RUNTIME_READY", "1")
    entry, director = "hyperframes-video", "hyperframes-video-director"
    legacy = home / "plugins/skills" / entry
    write_skill(legacy, director)
    (legacy / "video-plugin.json").write_text(json.dumps({"plugin": "video", "skill": entry}))
    (legacy / "SKILL.md").write_text(
        f"---\nname: {entry}\ndescription: Test video\nrelated_skills: [{director}]\n"
        f"metadata: {{workflow_entry: {director}}}\n---\nUse the director.\n"
    )
    script = legacy / director / "scripts/render.py"
    script.parent.mkdir()
    script.write_text('"""Plugin usage: render VIDEO\n"""\nprint(42)\n')
    assert migrate_builtins(home) == []
    root = home / "plugins/packages/video/root/skills"
    script = root / director / "scripts/render.py"
    _, loader, _, _ = await initialize_base_tools(config(home), output=lambda *_: None)
    assert loader.get_skill(entry).skill_path == root / entry / "SKILL.md"
    assert loader.get_skill(director).skill_path == root / director / "SKILL.md"
    catalog = SkillSelector(loader).render_catalog("Test video")
    assert '"workflow_entry"' in catalog and director in catalog
    read = ReadTool(str(home))
    assert (await read.execute(str(script))).raw_output["has_more"]
    private = home / "plugins/packages/video/data/scripts/render.py"
    private.parent.mkdir(parents=True)
    private.write_bytes(script.read_bytes())
    assert not (await read.execute(str(private))).raw_output["has_more"]

    manage_component(home, {"id": "video", "operation": "disable"})
    await loader.areload()
    assert not loader.list_skills()
    assert not (await read.execute(str(script))).raw_output["has_more"]


async def test_managed_builtin_cannot_follow_a_redirected_guide_or_publish_a_different_name(home):
    name = "computer-use"
    root = install_builtin(home, name, [name])
    guide = root / "skills" / name / "SKILL.md"
    write_skill(home / "skills", "ordinary")
    _, loader, _, _ = await initialize_base_tools(config(home), output=lambda *_: None)
    assert loader.get_skill(name).source == "plugin"
    original = guide.rename(home / "redirected")
    try:
        guide.symlink_to(original)
    except OSError:
        pytest.skip("requires symlinks")
    await loader.areload()
    assert loader.list_skills() == ["ordinary"]
    guide.unlink()
    guide.write_text(original.read_text().replace(name, "undeclared"))
    await loader.areload()
    assert loader.list_skills() == ["ordinary"]


async def test_ordinary_skill_aliases_cannot_rescan_managed_or_retired_directories(home, monkeypatch):
    name = "computer-use"
    root = install_builtin(home, name, [name])
    write_skill(root.parent / "data", "private")
    write_skill(home / "plugins/skills", "legacy")
    monkeypatch.setenv("BOX_AGENT_BUILTIN_SKILLS_DIR", str(home / "plugins/skills"))
    try:
        (home / "skills").symlink_to(home / "plugins/packages", target_is_directory=True)
    except OSError:
        pytest.skip("requires symlinks")
    _, loader, _, _ = await initialize_base_tools(config(home), output=lambda *_: None)
    assert loader.list_skills() == [name]
    enable(home, install(home))
    await loader.areload()
    assert set(loader.list_skills()) == {name, "standard-echo"}
