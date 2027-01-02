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
