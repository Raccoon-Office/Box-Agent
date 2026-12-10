"""Integration tests for explicit ACP session modes."""

from __future__ import annotations

from tests.acp_helpers import acp_params
from acp.schema import SessionNotification

from pathlib import Path
from types import SimpleNamespace

import pytest

from box_agent.acp import BoxACPAgent
from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.schema import LLMResponse


class _DummyConn:
    def __init__(self):
        self.updates = []

    async def session_update(self, session_id, update, **meta):
        payload = SessionNotification(session_id=session_id, update=update, field_meta=meta or None)
        self.updates.append(payload)


class _TrackingLLM:
    """LLM stub that records whether ACP uses extra non-stream LLM calls."""

    def __init__(self, mode_label: str = "general"):
        self.generate_calls = 0
        self.main_calls = 0
        self._mode_label = mode_label

    async def generate(self, messages, tools=None):
        self.generate_calls += 1
        return LLMResponse(content="ok", finish_reason="stop")

    async def generate_stream(self, messages, tools=None, **_):
        self.main_calls += 1
        from box_agent.schema import StreamEvent
        yield StreamEvent(type="text", delta="ok")
        yield StreamEvent(type="finish", finish_reason="stop")


def _make_agent(tmp_path, llm: _TrackingLLM) -> tuple[BoxACPAgent, _DummyConn]:
    config = Config(
        llm=LLMConfig(api_key="test-key"),
        agent=AgentConfig(max_steps=2, workspace_dir=str(tmp_path)),
        tools=ToolsConfig(),
    )
    conn = _DummyConn()
    agent = BoxACPAgent(conn, config, llm, [], "base system")
    return agent, conn


@pytest.mark.asyncio
async def test_explicit_mode_uses_requested_prompt(tmp_path):
    llm = _TrackingLLM(mode_label="ppt_outline")
    agent, _ = _make_agent(tmp_path, llm)

    session = await agent.new_session(
        **acp_params(SimpleNamespace(cwd=str(tmp_path), field_meta={"session_mode": "data_analysis"}))
    )
    state = agent._sessions[session.sessionId]
    assert state.session_mode == "data_analysis"

    prompt = SimpleNamespace(
        sessionId=session.sessionId, prompt=[{"text": "show me a chart"}]
    )
    await agent.prompt(**acp_params(prompt))

    assert llm.generate_calls == 0, "session mode must not add one-shot LLM calls"
    assert state.session_mode == "data_analysis"


@pytest.mark.asyncio
async def test_missing_mode_stays_general_without_extra_llm_call(tmp_path):
    llm = _TrackingLLM(mode_label="ppt_outline")
    agent, _ = _make_agent(tmp_path, llm)

    session = await agent.new_session(**acp_params(SimpleNamespace(cwd=str(tmp_path))))
    state = agent._sessions[session.sessionId]
    assert state.session_mode is None

    await agent.prompt(
        **acp_params(SimpleNamespace(
            sessionId=session.sessionId,
            prompt=[{"text": "帮我做个 AI 主题的 PPT 大纲"}],
        ))
    )

    assert llm.generate_calls == 0
    assert state.session_mode is None
    # System message remains general (base prompt was "base system").
    assert state.agent.messages[0].role == "system"


@pytest.mark.asyncio
async def test_missing_mode_never_auto_promotes_to_data_analysis(tmp_path):
    llm = _TrackingLLM(mode_label="data_analysis")
    agent, _ = _make_agent(tmp_path, llm)

    session = await agent.new_session(**acp_params(SimpleNamespace(cwd=str(tmp_path))))

    for msg in ["分析第一个表格", "再看看第二份数据"]:
        await agent.prompt(
            **acp_params(SimpleNamespace(sessionId=session.sessionId, prompt=[{"text": msg}]))
        )

    assert llm.generate_calls == 0
    assert agent._sessions[session.sessionId].session_mode is None


def test_data_analysis_prompt_includes_plot_contract_and_general_prompt_does_not(tmp_path):
    llm = _TrackingLLM(mode_label="general")
    agent, _ = _make_agent(tmp_path, llm)
    agent._system_prompt = Path("box_agent/config/system_prompt.md").read_text(encoding="utf-8")

    general_prompt = agent._build_session_prompt(
        "general", workspace=tmp_path, enable_general_directory_policy=True
    )
    analysis_prompt = agent._build_session_prompt("data_analysis", workspace=tmp_path)

    assert "用户需要单一下载包时才打包 ZIP" in general_prompt
    assert "Interactive Chart Data Output" not in general_prompt
    assert "<!--PLOT_DATA:" not in general_prompt

    assert "用户需要单一下载包时才打包 ZIP" in analysis_prompt
    assert "Interactive Chart Data Output" in analysis_prompt
    assert "<!--PLOT_DATA:" in analysis_prompt
    assert "sandbox:/mnt/data/<filename>" in analysis_prompt


def test_code_agent_shares_the_general_prompt_and_routes_to_the_engineering_skill(tmp_path):
    llm = _TrackingLLM(mode_label="general")
    agent, _ = _make_agent(tmp_path, llm)
    agent._system_prompt = Path("box_agent/config/system_prompt.md").read_text(encoding="utf-8")

    general_prompt = agent._build_session_prompt("general", workspace=tmp_path)
    code_prompt = agent._build_session_prompt(
        "code_agent",
        workspace=tmp_path,
    )

    # One template for both modes: the code-specific method is a Skill.
    pointer = '先 `get_skill("code-engineering")` 加载工程规范'
    assert pointer in general_prompt
    assert pointer in code_prompt
    assert "Software Engineering Mode (code_agent)" not in code_prompt
    shared_template = general_prompt.split("## Web Access Routing")[0].rstrip()
    assert len(shared_template) > 2000 and shared_template in code_prompt
    assert "Project Workspace Mode" in code_prompt
    assert "Project Startup Context" in code_prompt
    assert "不创建或使用 `output/` 目录" in code_prompt
    assert "cwd 已是 `{workspace}/output/`" not in code_prompt
    assert "不要在最终文本手写或猜测 `local-file://`" in code_prompt
    assert "工作目录内相对位置即可" in code_prompt


def test_code_agent_prompt_reads_workspace_agents_md(tmp_path):
    (tmp_path / "AGENTS.md").write_text(
        "# Project Rules\n\n- Run focused tests before reporting done.\n",
        encoding="utf-8",
    )
    llm = _TrackingLLM(mode_label="general")
    agent, _ = _make_agent(tmp_path, llm)
    agent._system_prompt = Path("box_agent/config/system_prompt.md").read_text(encoding="utf-8")

    general_prompt = agent._build_session_prompt("general", workspace=tmp_path)
    code_prompt = agent._build_session_prompt(
        "code_agent",
        workspace=tmp_path,
    )

    assert "Project Startup Context" not in general_prompt
    assert "Project Instructions" in code_prompt
    assert "AGENTS.md" in code_prompt
    assert "Run focused tests before reporting done." in code_prompt
    assert "project instructions apply only when they do not conflict" in code_prompt


def test_code_agent_prompt_skips_git_processes_and_keeps_project_instructions(monkeypatch, tmp_path):
    (tmp_path / "AGENTS.md").write_text("Preserve unrelated changes.\n", encoding="utf-8")

    llm = _TrackingLLM(mode_label="general")
    agent, _ = _make_agent(tmp_path, llm)
    agent._system_prompt = Path("box_agent/config/system_prompt.md").read_text(encoding="utf-8")

    def unexpected_subprocess(*_args, **_kwargs):
        raise AssertionError("Session prompt creation must not start Git processes")

    monkeypatch.setattr("box_agent.project_context.subprocess.run", unexpected_subprocess)

    code_prompt = agent._build_session_prompt(
        "code_agent",
        workspace=tmp_path,
    )

    assert "Git state was not checked at session start." in code_prompt
    assert "Preserve unrelated changes." in code_prompt
    assert "Status: clean" not in code_prompt
