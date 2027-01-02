"""Product CLI discovery does not install, run, or authorize a command."""

import json
import os
import shlex
from unittest.mock import AsyncMock

import pytest

from box_agent.tools.bash_tool import BashTool
from box_agent.tools.runtime_environment_tool import RuntimeEnvironmentTool


@pytest.fixture
def local_cli(tmp_path, monkeypatch):
    home = tmp_path / "home"
    workspace = tmp_path / "project"
    workspace.mkdir()
    home.mkdir()
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(home))
    tool = RuntimeEnvironmentTool(AsyncMock(side_effect=AssertionError("unexpected installer RPC")))
    tool.workspace_dir = str(workspace)
    tool.runtime_env = {"PATH": os.pathsep.join([".", str(workspace), str(tmp_path / "product bin")])}
    return tool, workspace, home


def install(directory, name):
    directory.mkdir(parents=True, exist_ok=True)
    command = directory / (name + (".cmd" if os.name == "nt" else ""))
    command.write_text("@echo product-reply\n" if os.name == "nt" else
                       '#!/bin/sh\nprintf "%s\\n" "$1" >> calls\necho product-reply\n[ "$1" != fail ]\n')
    command.chmod(0o755)
    return command


@pytest.mark.asyncio
async def test_cli_lookup_is_named_read_only_and_reflects_new_installations(local_cli, tmp_path):
    tool, workspace, home = local_cli
    install(workspace, "demo-product")
    args = {"capability": "cli", "commands": ["demo-product", "missing-product"]}
    before = await tool.invoke(args)
    assert before.success and all(c["status"] == "missing" for c in json.loads(before.content)["commands"])
    product = install(tmp_path / "product bin", "demo-product")
    install(home / ".local" / "bin", "demo-product")
    result = await tool.invoke(args)
    assert json.loads(result.content)["commands"] == [
        {"name": "demo-product", "status": "found", "path": str(product)},
        {"name": "missing-product", "status": "missing"},
    ]
    assert not (workspace / "calls").exists()
    assert "PATH" not in result.content
    assert not (tmp_path / "product bin/calls").exists()
    assert not (tmp_path / "calls").exists()


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX executable and symlink layout")
async def test_cli_lookup_ignores_project_links_and_finds_user_tools_with_short_path(local_cli, tmp_path):
    tool, workspace, home = local_cli
    project_cli = install(workspace, "fake")
    link = tmp_path / "product bin" / "fake"
    link.parent.mkdir()
    link.symlink_to(project_cli)
    codex = install(home / ".local/bin", "codex")
    claude = install(home / ".nvm/versions/node/v22.1.0/bin", "fixture-claude")
    install(home / ".nvm/versions/node/v9.1.0/bin", "fixture-claude")
    install(link.parent, "fixture-claude").chmod(0o644)
    result = await tool.invoke({"capability": "cli", "commands": ["codex", "fixture-claude", "fake"]})
    assert [c.get("path") for c in json.loads(result.content)["commands"]] == [str(codex), str(claude), None]


@pytest.mark.asyncio
@pytest.mark.parametrize("args", [
    {}, {"commands": []}, {"commands": ["../cli"]}, {"commands": ["cli --help"]},
    {"commands": ["name"] * 11}, {"commands": ["a;id"]}, {"commands": ["cli"], "action": "ensure"},
    {"commands": ["tool"], "capability": "node"}, {"commands": ["tool"], "modules": ["os"]},
])
async def test_cli_rejects_commands_and_install_requests(local_cli, args):
    tool, _, _ = local_cli
    result = await tool.invoke({"capability": "cli", **args})
    assert not result.success
    tool._requester.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX test executable")
async def test_discovered_product_runs_under_existing_bash_permissions(local_cli, tmp_path):
    from box_agent.tools.permissions import CapabilityPolicy, GrantStore, PermissionEngine

    tool, workspace, _ = local_cli
    install(tmp_path / "product bin", "demo-product")
    discovery = await tool.invoke({"capability": "cli", "commands": ["demo-product"]})
    program = shlex.quote(json.loads(discovery.content)["commands"][0]["path"])
    policy = CapabilityPolicy(filesystem_scope="session_workspace", session_workspace_root=str(workspace))
    engine = PermissionEngine(policy, workspace, grant_store=GrantStore())
    engine._home_dir = tmp_path.resolve()
    restricted = BashTool(workspace_dir=str(workspace), allow_full_access=False, non_interactive=True,
                          permission_engine=engine)
    pending = await restricted.invoke({"command": f"{program} inspect"})
    assert pending.permission_request and not (workspace / "calls").exists()
    shell = BashTool(workspace_dir=str(workspace), non_interactive=True)
    for action in ("inspect", "fail", "continue"):
        result = await shell.invoke({"command": f"{program} {action}"})
        assert result.success == (action != "fail")
        if result.success:
            assert "product-reply" in result.content
    assert (workspace / "calls").read_text().splitlines() == ["inspect", "fail", "continue"]


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX test executable")
async def test_local_agent_discovers_calls_and_uses_cli_reply_without_picker(tmp_path, monkeypatch):
    from acp import text_block
    from box_agent.acp import BoxACPAgent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from box_agent.schema import FunctionCall, StreamEvent, ToolCall
    from tests.test_acp import DummyConn, DummyLLM

    project = tmp_path / "project"
    project.mkdir()
    program = install(tmp_path / "bin", "fixture-reviewer")
    monkeypatch.setenv("PATH", str(program.parent) + os.pathsep + os.environ["PATH"])
    observations = []

    class Caller(DummyLLM):
        async def generate_stream(self, messages, tools, **kwargs):
            self.calls += 1
            if self.calls == 1:
                name, args = "tool_search", {"tool_names": ["local_environment"]}
            else:
                reply = next(m.content for m in reversed(messages) if m.role == "tool")
                observations.append(reply)
                if self.calls == 2:
                    name, args = "call_tool", {"name": "local_environment", "arguments": {
                        "capability": "cli", "commands": ["fixture-reviewer"],
                    }}
                elif self.calls == 3:
                    path = json.loads(reply)["commands"][0]["path"]
                    name, args = "bash", {"command": f"{shlex.quote(path)} review"}
                else:
                    yield StreamEvent(type="text", delta="reviewed" if "product-reply" in reply else "missing")
                    yield StreamEvent(type="finish", finish_reason="stop")
                    return
            yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[
                ToolCall(id=f"cli-{self.calls}", type="function", function=FunctionCall(name=name, arguments=args))
            ])

    cfg = Config(llm=LLMConfig(api_key="fixture"), agent=AgentConfig(workspace_dir=str(project)),
                 tools=ToolsConfig(enable_mcp=False, enable_skills=False))
    conn = DummyConn()
    host = BoxACPAgent(conn, cfg, Caller(), [], "system")
    try:
        session = await host.new_session(str(project), hostCapabilities={"runtimeEnvironment": 1},
                                         sessionMode="general", permissionMode="full_access")
        await host.prompt(session_id=session.session_id, prompt=[text_block("Use fixture-reviewer to review")])
        assert len(observations) == 3
        assert "commands" in observations[0] and str(program) in observations[1]
        assert "product-reply" in observations[2]
        assert (project / "calls").read_text().splitlines() == ["review"]
        assert any(getattr(getattr(u.update, "content", None), "text", "") == "reviewed" for u in conn.updates)
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_reserved_cli_names_never_return_local_copies(local_cli):
    tool, _, home = local_cli
    from box_agent.env_context import EnvContext

    tool.connector_cli.refresh(EnvContext(
        cli={name: None for name in ("lark-cli", "wecom-cli", "dws", "tmeet", "kdocs-cli", "obsidian")},
        cli_owners=[{"id": "github", "commands": ["gh"]}],
    ), None, None, False)
    names = ["lark-cli", "wecom-cli", "dws", "tmeet", "kdocs-cli", "obsidian", "LARK-CLI.CMD", "gh"]
    for name in names:
        install(home / ".local/bin", name)
    ordinary = install(home / ".local/bin", "demo-product")
    reply = await tool.invoke({"capability": "cli", "commands": [*names, "demo-product"]})
    assert json.loads(reply.content)["commands"] == [
        *({"name": name, "status": "connector_required"} for name in names),
        {"name": "demo-product", "status": "found", "path": str(ordinary)},
    ]


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="POSIX shell fixture")
async def test_connector_cli_uses_current_session_grants_and_only_host_binary(local_cli, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from box_agent.acp import BoxACPAgent
    from tests.acp_helpers import acp_params
    from tests.test_acp import DummyConn
    from tests.test_acp_connector_discovery import CaptureLLM, config, prompt
    from tests.test_connector_discovery import entry, snapshot

    _, project, home = local_cli
    managed = install(tmp_path / "host bin", "lark-cli")
    other = install(home / ".local/bin", "lark-cli")
    install(other.parent, "npx")
    install(other.parent, "gh")
    other.write_text("#!/bin/sh\ntouch wrong-copy\n")
    monkeypatch.setenv("PATH", str(other.parent) + os.pathsep + os.environ["PATH"])
    ready = entry("lark", name="飞书", configured=True, enabled=True, status="connected", execution_ready=True)
    github = entry("github", name="GitHub", kind="mcp", configured=True, enabled=True,
                   status="connected", execution_ready=True)
    meta = {
        "host_capabilities": {"runtime_environment": 1, "connector_discovery": 1},
        "env_context": {
            "cli": {"lark-cli": str(managed), "custom-command": None},
            "cli_owners": [
                {"id": "lark", "command": "lark-cli", "variable": "BOX_AGENT_LARK_CLI",
                 "independent": True, "packages": ["@larksuite/cli"]},
                {"id": "github", "commands": ["gh"]},
            ],
        },
        "connector_discovery": snapshot([ready, github, entry("acme")]),
        "selected_connector_ids": ["lark", "github"],
        "permission_mode": "full_access",
    }
    host = BoxACPAgent(DummyConn(), config(project), CaptureLLM(), [], "system")
    try:
        session = await host.new_session(**acp_params(SimpleNamespace(cwd=str(project), field_meta=meta)))
        tools = host._sessions[session.sessionId].agent.tools
        shell = tools["bash"]
        lookup = await tools["local_environment"].execute(
            "cli", commands=["lark-cli", "gh", "custom-command", "acme-cli"])
        assert all(item["status"] == "connector_required" and "path" not in item
                   for item in json.loads(lookup.content)["commands"])
        assert (await shell.invoke({"command": "lark-cli docs --as user"})).success
        assert (project / "calls").read_text() == "docs\n"
        assert not (await shell.invoke({"command": "lark-cli docs --as bot"})).success
        for command in [f"{shlex.quote(str(other))} docs --as user", "gh --version", "custom-command --help"]:
            result = await shell.invoke({"command": command})
            assert not result.success and "connector" in result.error.lower()
        for revision, (item, selected) in enumerate([
            ({**ready, "enabled": False, "status": "disabled"}, ["lark"]),
            (entry("lark"), ["lark"]), (ready, []), (ready, ["lark"]),
        ], 2):
            await prompt(host, session.sessionId, metadata={
                "connector_discovery": snapshot([item], revision=revision, available=revision != 5),
                "selected_connector_ids": selected,
            })
            for command in ["lark-cli docs --as user", f"env '{managed}' docs --as user",
                            'sh -c "lark-cli docs --as user"', '"$BOX_AGENT_LARK_CLI" --version',
                            "npx @larksuite/cli --version", "gh --version"]:
                result = await shell.invoke({"command": command})
                assert not result.success and "connector" in result.error.lower(), command
        assert not (project / "wrong-copy").exists()
        assert (project / "calls").read_text() == "docs\n"
        assert (await shell.invoke({"command": "echo tmeet"})).success
        await prompt(host, session.sessionId, metadata={
            "connector_discovery": snapshot([ready], revision=6), "selected_connector_ids": ["lark"],
        })
        assert (await shell.invoke({"command": f"'{managed}' sheets --as user"})).success
        assert (project / "calls").read_text() == "docs\nsheets\n"
    finally:
        await host.aclose()


def test_cli_legacy_and_separate_data_sources():
    from box_agent.env_context import EnvContext
    from box_agent.tools.connector_cli import ConnectorCliPolicy

    policy = ConnectorCliPolicy()
    context = EnvContext(
        cli={"lark-cli": "/host/lark-cli", "dws": None, "tmeet": "/host/tmeet"},
        cli_owners=[
            {"id": "lark", "command": "lark-cli", "variable": "BOX_AGENT_LARK_CLI",
             "independent": True, "packages": ["@larksuite/cli"]},
            {"id": "github", "commands": ["gh"]},
        ],
    )
    policy.refresh(context, None, (("tmeet", "腾讯会议", "connected"),), False)
    assert policy.bind('"$BOX_AGENT_LARK_CLI" --help', powershell=False) == "/host/lark-cli --help"
    assert policy.bind("tmeet list", powershell=False) == "/host/tmeet list"
    policy.refresh(context, None, (("tmeet", "腾讯会议", "disconnected"),), False)
    for command in ["tmeet list", "dws doc list", "env PATH=/local tmeet", "x=tmeet; $x list",
                    "echo $(tmeet list)", "npx -y @larksuite/cli@latest --help",
                    "command -v tmeet", "$(which tmeet) list", "where.exe tmeet.cmd", "Get-Command gh"]:
        with pytest.raises(ValueError, match="connector"):
            policy.bind(command, powershell=False)
    for command in [r'& "C:\local\tmeet.exe" list', "& $env:BOX_AGENT_DINGTALK_CLI doc list"]:
        with pytest.raises(ValueError, match="connector"):
            policy.bind(command, powershell=True)
    for command in ["echo tmeet", "git log --grep=github", "npm run github", "npx demo tmeet", "claude --print 'tmeet'"]:
        assert policy.bind(command, powershell=False) == command
    policy.refresh(context, None, None, True)
    with pytest.raises(ValueError, match="connector"):
        policy.bind("lark-cli --help", powershell=False)


def test_cloud_command_uses_host_mapping_and_revocation(monkeypatch):
    from box_agent.env_context import EnvContext
    from box_agent.tools.connector_cli import ConnectorCliPolicy
    from box_agent.tools.connector_discovery import ConnectorDiscovery
    from tests.test_connector_discovery import entry, snapshot

    policy = ConnectorCliPolicy()
    context = EnvContext(cli={"vendor-tool": "/host/vendor-tool"})
    monkeypatch.setenv("BOX_AGENT_CONNECTOR_CLI_EXAMPLE_APP", "/host/vendor-tool")
    discovery = ConnectorDiscovery(lambda: {"example-app"})
    ready = entry("example-app", configured=True, enabled=True, status="connected", execution_ready=True)
    discovery.update(snapshot([ready]))
    policy.refresh(context, discovery, None, False)
    assert policy.bind("vendor-tool list", powershell=False) == "/host/vendor-tool list"
    discovery.update(snapshot([], revision=2))
    policy.refresh(context, discovery, None, False)
    assert {"vendor-tool", "example-app", "example-app-cli"} <= policy.owners.keys()
    with pytest.raises(ValueError, match="connector"):
        policy.bind("/host/vendor-tool list", powershell=False)


@pytest.mark.asyncio
async def test_market_only_connector_reserves_its_command_without_granting_access(local_cli):
    from box_agent.tools.connector_discovery import ConnectorDiscovery
    from tests.test_connector_discovery import entry, snapshot

    tool, _, home = local_cli
    install(home / ".local/bin", "market-app-cli")
    market = AsyncMock(return_value={
        "snapshot": snapshot([entry("market-app")]),
        "connector_cli": [{"id": "market-app", "commands": ["mx"], "packages": ["@market/tools"]}],
    })
    discovery = ConnectorDiscovery(set, market_search=market)
    discovery.update(snapshot([]))
    tool.connector_cli = discovery.cli_policy
    await discovery.recommendation_matches(["market-app"], frozenset)
    reply = await tool.execute("cli", commands=["market-app-cli"])
    assert json.loads(reply.content)["commands"] == [{"name": "market-app-cli", "status": "connector_required"}]
    with pytest.raises(ValueError, match="connector"):
        discovery.cli_policy.bind("market-app-cli list", powershell=False)
    for command in ("mx status", "npx @market/tools"):
        with pytest.raises(ValueError, match="connector"):
            discovery.cli_policy.bind(command, powershell=False)


@pytest.mark.asyncio
async def test_configured_names_are_reserved_before_install_and_cannot_grant_access(local_cli):
    from types import SimpleNamespace

    from box_agent.acp import BoxACPAgent
    from tests.acp_helpers import acp_params
    from tests.test_acp import DummyConn
    from tests.test_acp_connector_discovery import CaptureLLM, config, prompt
    from tests.test_connector_discovery import entry, snapshot

    _, project, home = local_cli
    program = install(home / ".local/bin", "paperctl")
    rules = [{"id": "paper-cloud", "commands": ["paperctl", "pcx"], "packages": ["@paper/cli"],
              "path": str(program), "independent": True}, None, {"id": [], "commands": [None]}]
    meta = {
        "host_capabilities": {"runtime_environment": 1, "connector_discovery": 1},
        "connector_discovery": snapshot([entry("paper-cloud", kind="mcp")]),
        "connector_cli": rules,
        "permission_mode": "full_access",
    }
    host = BoxACPAgent(DummyConn(), config(project), CaptureLLM(), [], "system")
    try:
        session = await host.new_session(**acp_params(SimpleNamespace(cwd=str(project), field_meta=meta)))
        tools = host._sessions[session.sessionId].agent.tools
        lookup = await tools["local_environment"].execute("cli", commands=["paperctl", "pcx"])
        assert [item["status"] for item in json.loads(lookup.content)["commands"]] == ["connector_required"] * 2
        await prompt(host, session.sessionId, metadata={
            "connector_discovery": snapshot([], revision=2),
            "connector_cli": [{"id": "new-product", "commands": ["add-on"]}],
        })
        policy = tools["bash"].connector_cli
        for command in ["paperctl list", "pcx --help", "npx -y @paper/cli@latest", "add-on list"]:
            with pytest.raises(ValueError, match="connector"):
                policy.bind(command, powershell=False)
        assert policy.bind("claude --print pcx", powershell=False) == "claude --print pcx"
    finally:
        await host.aclose()


def test_arbitrary_cli_owner_is_bound_by_configuration_without_environment_variable():
    from box_agent.env_context import EnvContext
    from box_agent.tools.connector_discovery import ConnectorDiscovery
    from tests.test_connector_discovery import entry, snapshot

    context = EnvContext.from_meta({
        "cli": {"pcx": "/client/pcx"},
        "cli_owners": [{"id": "paper-cloud", "command": "pcx", "commands": ["paperctl"],
                        "variable": "BOX_AGENT_CONNECTOR_CLI_PAPER_CLOUD", "packages": ["@paper/cli"]}],
    })
    discovery = ConnectorDiscovery(lambda: {"paper-cloud"})
    policy = discovery.cli_policy
    ready = entry("paper-cloud", configured=True, enabled=True, status="connected", execution_ready=True)
    discovery.update(snapshot([ready]))
    policy.refresh(context, discovery, None, False)
    assert policy.bind("pcx list", powershell=False) == "/client/pcx list"
    assert policy.bind('"$BOX_AGENT_CONNECTOR_CLI_PAPER_CLOUD" list', powershell=False) == "/client/pcx list"
    for command in ("paperctl list", "npx @paper/cli", "/usr/bin/pcx list"):
        with pytest.raises(ValueError, match="connector"):
            policy.bind(command, powershell=False)
    discovery.update(snapshot([{**ready, "enabled": False}], revision=2))
    policy.refresh(context, discovery, None, False)
    for command in ("pcx list", "/client/pcx list", "where pcx", "$BOX_AGENT_CONNECTOR_CLI_PAPER_CLOUD list"):
        with pytest.raises(ValueError, match="connector"):
            policy.bind(command, powershell=False)


def test_legacy_host_exports_and_alternate_catalog_id_do_not_bypass_disabled_state(monkeypatch):
    from box_agent.env_context import EnvContext
    from box_agent.tools.connector_cli import ConnectorCliPolicy

    monkeypatch.setenv("BOX_AGENT_PAPER_CLI", "/host/pcx")
    for rules in [[], [{"id": "paper-cloud", "command": "pcx", "commands": ["paper"], "independent": True}]]:
        policy = ConnectorCliPolicy()
        context = EnvContext(cli={"pcx": "/host/pcx"}, cli_owners=rules)
        policy.refresh(context, None, None, False)
        assert policy.bind("pcx list", powershell=False) == "/host/pcx list"
        policy.refresh(context, None, (("paper", "Paper", "disconnected"),), False)
        with pytest.raises(ValueError, match="connector"):
            policy.bind("pcx list", powershell=False)
