"""CLI --permission-mode parity with ACP _meta.permission_mode."""

import pytest

import box_agent.cli as cli
from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.tools.setup import add_workspace_tools
from tests.test_acp import DoneLLM


def test_parse_args_accepts_full_access_permission_mode(monkeypatch):
    monkeypatch.setattr("sys.argv", ["box-agent", "--task", "x", "--permission-mode", "full_access"])
    assert cli.parse_args().permission_mode == "full_access"
    monkeypatch.setattr("sys.argv", ["box-agent", "--task", "x"])
    assert cli.parse_args().permission_mode == "default"


def test_parse_args_rejects_unknown_permission_mode(monkeypatch):
    monkeypatch.setattr("sys.argv", ["box-agent", "--permission-mode", "root"])
    with pytest.raises(SystemExit) as exc_info:
        cli.parse_args()
    assert exc_info.value.code == 2


async def _open_cli_session(tmp_path, permission_mode, allow_full_access=None):
    from box_agent.agent_session import AgentSession
    from box_agent.session_context import HostBindings, SessionOptions

    config = Config(
        llm=LLMConfig(api_key="test"),
        agent=AgentConfig(workspace_dir=str(tmp_path), enable_memory=False, enable_memory_extraction=False),
        tools=ToolsConfig(enable_mcp=False, enable_skills=False, enable_sub_agent=False, enable_bash=True),
    )
    options = SessionOptions(
        profile="cli", workspace_dir=tmp_path, non_interactive=True,
        permission_mode=permission_mode, allow_full_access=allow_full_access,
    )
    return await AgentSession.open(
        config=config, options=options,
        host=HostBindings(llm_client=DoneLLM(), base_tools=[], workspace_tools_factory=add_workspace_tools),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "full"), [("full_access", True), ("default", False), (None, False)])
async def test_cli_full_access_skips_dangerous_command_approval(tmp_path, mode, full):
    session = await _open_cli_session(tmp_path, mode, allow_full_access=True if full else None)
    try:
        bash = session.agent.tools["bash"]
        assert bash.bypass_dangerous_command_approval is full
    finally:
        await session.aclose()


@pytest.mark.asyncio
async def test_cli_full_access_task_can_delete_workspace_files(tmp_path):
    for name in ("a.log", "b.log"):
        (tmp_path / name).write_text("x")
    (tmp_path / "keep.txt").write_text("keep")

    blocked = await _open_cli_session(tmp_path, "default")
    try:
        result = await blocked.agent.tools["bash"].execute(command="rm -- a.log b.log")
        assert not result.success and "Dangerous command requires approval" in (result.error or "")
        assert (tmp_path / "a.log").exists()
    finally:
        await blocked.aclose()

    allowed = await _open_cli_session(tmp_path, "full_access", allow_full_access=True)
    try:
        result = await allowed.agent.tools["bash"].execute(command="rm -- a.log b.log")
        assert result.success, result.error
        assert not (tmp_path / "a.log").exists() and not (tmp_path / "b.log").exists()
        assert (tmp_path / "keep.txt").exists()
    finally:
        await allowed.aclose()


@pytest.mark.asyncio
async def test_custom_workspace_factory_without_bypass_keyword_still_opens(tmp_path):
    """Python SDK factories that predate the keyword must not break under full_access."""
    from box_agent.agent_session import AgentSession
    from box_agent.session_context import HostBindings, SessionOptions

    received = []

    # Same shape as the legacy factory in test_session_adapter_assembly.py: no
    # bypass_dangerous_command_approval keyword and no **kwargs.
    def strict_factory(
        tools, config, workspace_dir, *, sandbox_mode=None, allow_full_access=False,
        non_interactive=False, output=None, llm=None, permission_engine=None,
        skill_runtime_context=None, skill_loader=None, skill_access_filter=None,
        env_context=None, capability_state_provider=None,
    ):
        received.append(allow_full_access)

    config = Config(llm=LLMConfig(api_key="test"),
                    agent=AgentConfig(workspace_dir=str(tmp_path), enable_memory=False, enable_memory_extraction=False),
                    tools=ToolsConfig(enable_mcp=False, enable_skills=False, enable_file_tools=False,
                                      enable_bash=False, enable_sub_agent=False))
    session = await AgentSession.open(
        config=config,
        options=SessionOptions(profile="python", workspace_dir=tmp_path, permission_mode="full_access"),
        host=HostBindings(llm_client=DoneLLM(), base_tools=[], workspace_tools_factory=strict_factory),
    )
    await session.aclose()
    assert received
