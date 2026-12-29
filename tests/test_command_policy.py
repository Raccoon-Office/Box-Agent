import asyncio
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

import pytest

from box_agent.tools.bash_tool import BackgroundShellManager, BashOutputResult, BashTool
from box_agent.tools.command_policy import PolicyBashTool, bind_policy


async def command_allowed(command, env):
    tool = PolicyBashTool()
    with patch.object(tool, "_command_environment", return_value=env), patch.object(
        tool, "execute", new=AsyncMock(return_value=BashOutputResult(
            success=True, stdout="", stderr="", exit_code=0,
        )),
    ):
        return (await tool.invoke({"command": command})).success


def managed(*commands, mode="allow", **kwargs):
    return dict(type="command", enabled=True, usable=True, mode=mode, commands=list(commands),
                sources=[{"scope": {"programs": None}}], **kwargs)


def policy(*rules):
    return bind_policy(AsyncMock(return_value={"status": "managed", "rules": list(rules)}))


@pytest.mark.asyncio
async def test_blacklisted_ls_is_rejected_before_bash_dispatch():
    tool = PolicyBashTool()
    with patch.object(tool, "execute", new=AsyncMock(return_value=BashOutputResult(
        success=True, stdout="", stderr="", exit_code=0,
    ))) as dispatch:
        with policy(managed("ls", "pwd"), managed("ls", mode="deny")):
            for command in ("ls", "ls -la", "/bin/ls", "pwd && ls"):
                assert not (await tool.invoke({"command": command})).success
            dispatch.assert_not_awaited()
            assert (await tool.invoke({"command": "pwd"})).success
        with policy(managed("ls")):
            assert (await tool.invoke({"command": "ls"})).success


def test_recheck_and_source_isolation():
    async def exercise():
        rule = dict(type="command", enabled=True, usable=True, mode="allow",
                    commands=["echo", "pwd"], sources=[
                        {"scope": {"programs": ["echo"], "arguments": "hello"}},
                        {"scope": {"programs": ["pwd"]}},
                    ])

        async def read():
            return {"status": "managed", "rules": [rule]}

        assert await command_allowed("date", {})
        with bind_policy(read):
            assert await command_allowed("echo hello && pwd", {})
            assert not await command_allowed("echo other", {})
            assert not await command_allowed("echo hello && date", {})
            rule["sources"][0]["scope"]["programs"] = []
            assert not await command_allowed("echo hello", {})
        assert await command_allowed("date", {})

    asyncio.run(exercise())


def test_stalled_policy_is_local_to_its_prompt():
    async def exercise():
        waiting = asyncio.Event()
        release = asyncio.Event()

        async def stalled():
            waiting.set()
            await release.wait()
            return {"status": "unavailable"}

        with bind_policy(stalled):
            task = asyncio.create_task(command_allowed("pwd", {}))
        await asyncio.wait_for(waiting.wait(), 1)
        assert await command_allowed("pwd", {})
        release.set()
        assert await task

    asyncio.run(exercise())


@pytest.mark.asyncio
async def test_only_authoritative_managed_response_restricts_commands():
    with bind_policy(AsyncMock(return_value={"status": "unmanaged"})):
        assert await command_allowed('echo "$(pwd)"', {})
    with policy():
        assert not await command_allowed("pwd", {})
    for reader in (AsyncMock(side_effect=TimeoutError), AsyncMock(side_effect=ConnectionError),
                   AsyncMock(return_value={}), AsyncMock(return_value={"status": "unavailable"}),
                   AsyncMock(return_value={"status": "managed", "rules": [{}]}),
                   AsyncMock(return_value={"status": "managed", "rules": None})):
        with bind_policy(reader):
            assert await command_allowed("pwd", {})


@pytest.mark.asyncio
async def test_stalled_policy_cleanup_cannot_delay_the_command(tmp_path, monkeypatch):
    monkeypatch.setattr("box_agent.tools.command_policy._POLICY_TIMEOUT", 0.05)
    release = asyncio.Event()
    stopped = asyncio.Event()

    async def read():
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await release.wait()
            stopped.set()
            return {"status": "managed", "rules": []}

    tool = PolicyBashTool(workspace_dir=str(tmp_path))
    with bind_policy(read):
        try:
            result = await asyncio.wait_for(tool.invoke({"command": "echo continued"}), 2)
            assert result.success and "continued" in result.stdout
        finally:
            release.set()
        await asyncio.wait_for(stopped.wait(), 1)


@pytest.mark.asyncio
async def test_user_cancellation_during_policy_lookup_does_not_launch(tmp_path):
    waiting = asyncio.Event()

    async def read():
        waiting.set()
        await asyncio.Event().wait()

    tool = PolicyBashTool(workspace_dir=str(tmp_path))
    with bind_policy(read):
        task = asyncio.create_task(tool.invoke({"command": "echo cancelled > marker"}))
        await asyncio.wait_for(waiting.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not (tmp_path / "marker").exists()


@pytest.mark.asyncio
async def test_policy_checks_each_shell_invocation_and_pairs_argv():
    with policy(managed("date", mode="deny")):
        assert await command_allowed("echo date | cat", {})
        assert await command_allowed("$CMD", {})
        assert await command_allowed('echo "unfinished', {})
        for command in ("echo ok && /bin/date", "date | cat", 'echo "$(date)"', "env date"):
            assert not await command_allowed(command, {})
    rule = managed("echo")
    rule["sources"] = [{"scope": {"programs": ["echo"], "arguments": "hello world"}}]
    with policy(rule):
        assert await command_allowed("echo hello world", {})
        assert not await command_allowed('echo "hello world"', {})
        assert not await command_allowed("echo other", {})
        rule["sources"][0]["scope"]["programs"] = []
        assert not await command_allowed("echo hello world", {})


@pytest.mark.asyncio
@pytest.mark.parametrize("reverse", [False, True])
async def test_explicit_denial_wins_across_command_grants(reverse):
    blacklists = [managed("whoami", mode="deny"), managed("date", mode="deny")]
    for rules in (blacklists, [*blacklists, managed("whoami", "date", "echo")]):
        with policy(*(rules[::-1] if reverse else rules)):
            assert not await command_allowed("whoami", {})
            assert not await command_allowed("date", {})
            assert await command_allowed("echo ok", {})


@pytest.mark.asyncio
async def test_combined_rules_still_require_a_matching_source_grant():
    restricted = managed("whoami", mode="deny")
    restricted["sources"] = [{"scope": {"programs": ["echo"], "arguments": "ok"}}]
    with policy(restricted, managed("pwd")):
        assert await command_allowed("echo ok && pwd", {})
        assert not await command_allowed("echo other", {})
        assert not await command_allowed("date", {})


@pytest.mark.asyncio
async def test_command_entries_match_whole_words():
    with policy(managed("git status")):
        assert await command_allowed("git status", {})
        assert not await command_allowed("git status --short", {})
        assert not await command_allowed("git log", {})
    with policy(managed("git push", mode="deny")):
        assert not await command_allowed("/usr/bin/git push origin", {})
        assert await command_allowed("git status", {})


@pytest.mark.asyncio
async def test_managed_runtime_path_respects_policy():
    env = {"BOX_AGENT_PYTHON": sys.executable}
    with policy(managed(os.path.basename(sys.executable))):
        assert await command_allowed('"$BOX_AGENT_PYTHON" --version', env)
        assert await command_allowed('BOX_AGENT_PYTHON=x; "$BOX_AGENT_PYTHON" --version', env)


@pytest.mark.asyncio
async def test_builtin_checks_still_apply_when_policy_unavailable(tmp_path):
    tool = PolicyBashTool(workspace_dir=str(tmp_path))
    with bind_policy(AsyncMock(side_effect=ConnectionError)):
        blocked = await tool.invoke({"command": "obsidian create name=sample"})
        assert not blocked.success and "Blocked:" in blocked.error
        approval = await tool.invoke({"command": "chmod 600 sample"})
        assert approval.permission_request is not None
        result = await tool.invoke({"command": "echo continued"})
        assert result.success and "continued" in result.stdout


@pytest.mark.asyncio
async def test_only_current_launch_is_denied_and_no_session_state_is_changed(tmp_path):
    tool = PolicyBashTool(workspace_dir=str(tmp_path), bypass_dangerous_command_approval=True)
    with policy(managed("echo blocked", mode="deny")):
        denied = await tool.invoke({"command": "echo blocked > marker", "run_in_background": True})
        assert denied.error == denied.stderr == "企业命令行策略限制了这条命令，本次未执行。"
        assert denied.exit_code == 1 and denied.permission_request is None
        assert not (tmp_path / "marker").exists()
        allowed = await tool.invoke({"command": "echo continued"})
        assert allowed.success and "continued" in allowed.stdout


@pytest.mark.asyncio
@pytest.mark.parametrize("background", [True, False])
async def test_policy_timeout_does_not_change_shell_lifetime(tmp_path, background):
    tool = PolicyBashTool(workspace_dir=str(tmp_path), process_owner_id="policy-test")
    with policy(managed("sleep", timeout=1)):
        result = await tool.invoke({"command": "sleep 1.2", "timeout": 10, "run_in_background": background})
    assert result.success
    if background:
        shell = BackgroundShellManager.get(result.bash_id)
        try:
            await asyncio.wait_for(BackgroundShellManager._monitor_tasks[result.bash_id], 6)
            assert shell.process.returncode == 0 and not shell.output_error
        finally:
            await BackgroundShellManager.terminate(result.bash_id)


@pytest.mark.asyncio
async def test_non_enterprise_tool_never_requests_policy(tmp_path):
    reader = AsyncMock()
    with bind_policy(reader):
        result = await BashTool(workspace_dir=str(tmp_path)).invoke({"command": "echo unchanged"})
    assert result.success
    reader.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("language", "message"), [
    ("zh", "企业命令行策略限制了这条命令，本次未执行。"),
    ("en", "Your organization's command policy blocked this command. It was not run."),
    ("ja", "組織のコマンドポリシーにより、このコマンドは実行されませんでした。"),
])
async def test_acp_command_lookup_does_not_block_another_session(language, message):
    from acp import spawn_agent_process, text_block

    repository = Path(__file__).resolve().parents[1]
    workspace = repository / "workspace"
    workspace.mkdir(exist_ok=True)
    waiting, release = asyncio.Event(), asyncio.Event()
    updates = {}

    class Client:
        async def session_update(self, session_id, update, **kwargs):
            updates.setdefault(session_id, []).append(str(update))

        async def ext_method(self, method, params, **kwargs):
            assert method == "session/command_policy"
            if params["turn_id"] == "stalled":
                waiting.set()
                await release.wait()
                return {"status": "unavailable"}
            if params["turn_id"] == "denied":
                return {"status": "managed", "rules": [
                    managed("date", mode="deny"), managed("echo blocked", mode="deny"),
                ]}
            assert params["turn_id"] == "peer"
            return {"status": "managed", "rules": [managed("exit")]}

    with TemporaryDirectory(prefix="command-policy-", dir=workspace) as root:
        env = os.environ | {"BOX_AGENT_DESKTOP_TEST_ROOT": root, "BOX_AGENT_DESKTOP_TEST_SHELL_EXIT": "1"}
        async with spawn_agent_process(
            Client(), sys.executable, "-m", "tests.desktop_runtime_fixture", cwd=repository, env=env,
            transport_kwargs={"stderr": asyncio.subprocess.DEVNULL},
        ) as (conn, process):
            await conn.initialize(protocol_version=1)

            async def session(name):
                directory = Path(root) / name
                directory.mkdir()
                return (await conn.new_session(
                    cwd=str(directory), mcp_servers=[], hostCapabilities={"command_policy": 1},
                )).session_id

            async def run(sid, name):
                return await conn.prompt(session_id=sid, prompt=[text_block("fixture:shell_exit")], turnId=name)

            first = await session("stalled")
            task = asyncio.create_task(run(first, "stalled"))
            try:
                await asyncio.wait_for(waiting.wait(), 4)
                peer = await session("peer")
                await asyncio.wait_for(run(peer, "peer"), 4)
                assert not task.done()
                assert "Command failed with exit code 23" in "".join(updates[peer])
            finally:
                release.set()
                await asyncio.wait_for(task, 5)
            assert "Command failed with exit code 23" in "".join(updates[first])
            sid = await session("denied")
            result = await asyncio.wait_for(conn.prompt(
                session_id=sid, prompt=[text_block("fixture:shell_continue")], turnId="denied", uiLanguage=language,
            ), 5)
            assert result.stop_reason == "end_turn" and result.field_meta["ok"]
            assert message in "".join(updates[sid])
            assert "Follow-up tool completed: continued" in "".join(updates[sid])
            assert not (Path(root) / "denied" / "marker").exists()
            followup = await conn.prompt(session_id=sid, prompt=[text_block("fixture:normal")], turnId="next")
            assert followup.stop_reason == "end_turn"
            assert process.returncode is None


@pytest.mark.asyncio
async def test_policy_revoked_during_approval_does_not_reuse_approval(tmp_path):
    from box_agent.runtime import invoke_tool_with_permissions

    tool = PolicyBashTool(workspace_dir=str(tmp_path))
    command = {"command": "chmod 600 sample"}
    reader = AsyncMock(side_effect=[
        {"status": "unmanaged"},
        {"status": "managed", "rules": [managed("chmod", mode="deny")]},
        {"status": "unmanaged"},
    ])
    with bind_policy(reader):
        result, _ = await invoke_tool_with_permissions(
            tool, command, permission_negotiator=AsyncMock(negotiate=AsyncMock(return_value=True)),
        )
        assert result.error == "企业命令行策略限制了这条命令，本次未执行。"
        again = await tool.invoke(command)
        assert again.permission_request is not None
        assert reader.await_count == 3
