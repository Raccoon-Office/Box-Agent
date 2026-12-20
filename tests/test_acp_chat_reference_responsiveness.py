"""Scratch persists across ACP turns and restarts without becoming a chat reference."""

import asyncio
from contextlib import closing
from types import SimpleNamespace

import pytest

from box_agent.acp import BoxACPAgent
from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.schema import StreamEvent
from box_agent.session_log import SessionLog, default_session_root
from box_agent.tools import skill_scratch
from tests.acp_helpers import acp_params
from tests.test_acp import DummyConn, DoneLLM


@pytest.mark.asyncio
async def test_scratch_survives_turn_close_and_resume_with_goal(tmp_path, monkeypatch):
    class PreviewLLM(DoneLLM):
        async def generate_stream(self, messages, tools=None, **kwargs):
            if any("Show the scratch preview" in str(msg.content) for msg in messages if msg.role == "user"):
                yield StreamEvent(type="text", delta=f"![Preview]({preview.as_uri()})")
                yield StreamEvent(type="finish", finish_reason="stop")
            else:
                async for event in super().generate_stream(messages, tools, **kwargs):
                    yield event

    agent = BoxACPAgent(DummyConn(), Config(
        llm=LLMConfig(api_key="test-key"),
        agent=AgentConfig(
            workspace_dir=str(tmp_path), max_steps=1, goal_autopilot_enabled=False,
            enable_memory=False, enable_memory_extraction=False, memory_maintainer_enabled=False,
        ),
        tools=ToolsConfig(enable_sub_agent=False),
    ), PreviewLLM(), [], "system")
    session_id = "scratch-preview-concurrent-goal"
    session = await agent.new_session(**acp_params(SimpleNamespace(
        cwd=str(tmp_path), field_meta={"session_mode": "general", "session_id": session_id},
    )))
    other = await agent.new_session(**acp_params(SimpleNamespace(
        cwd=str(tmp_path), field_meta={"session_mode": "general", "session_id": "independent-session"},
    )))
    scratch = await agent._sessions[session.sessionId].skill_scratch_dir.ensure()
    preview = scratch / "preview.png"
    preview.write_bytes(b"preview")
    disposable = scratch / "disposable.txt"
    disposable.touch()

    assert not (tmp_path / ".box-agent-scratch").exists()
    def reject_cleanup(*args):
        pytest.fail("A prompt or session close must not delete scratch")
    monkeypatch.setattr(skill_scratch, "_clean_prepared_scratch", reject_cleanup)
    turn = asyncio.create_task(agent.prompt(**acp_params(SimpleNamespace(
        sessionId=session.sessionId, prompt=[{"text": "Show the scratch preview"}],
    ))))
    goal = None
    objective = "Keep this goal through a log reopen"
    try:
        goal = asyncio.create_task(agent.ext_method("goal", {
            "sessionId": session.sessionId, "action": "set", "objective": objective,
        }))
        response = await asyncio.wait_for(agent.prompt(**acp_params(SimpleNamespace(
            sessionId=other.sessionId, prompt=[{"text": "hello"}],
        ))), 5)
        assert response.stopReason == "end_turn"
        assert (await asyncio.wait_for(turn, 5)).stopReason == "end_turn"
        assert (await asyncio.wait_for(goal, 5))["ok"]
    finally:
        await asyncio.gather(turn, *((goal,) if goal is not None else ()), return_exceptions=True)
        await agent.aclose()

    assert preview.read_bytes() == b"preview"
    assert disposable.exists()
    with closing(SessionLog.open(default_session_root(), session_id=session.sessionId, cwd=tmp_path)) as reopened:
        assert not list(reopened.events_of_type("chat/reference"))
        goals = list(reopened.events_of_type("goal/change"))
        assert len(goals) == 1
        assert goals[0]["data"]["goal"]["objective"] == objective

    restarted = BoxACPAgent(DummyConn(), Config(
        llm=LLMConfig(api_key="test-key"),
        agent=AgentConfig(workspace_dir=str(tmp_path), max_steps=1),
        tools=ToolsConfig(enable_sub_agent=False),
    ), DoneLLM(), [], "system")
    try:
        await restarted.resume_session(str(tmp_path), session.sessionId)
        restored = restarted._sessions[session.sessionId].skill_scratch_dir
        assert await restored.ensure() == scratch
        assert (restored.path / "preview.png").read_bytes() == b"preview"
        assert not (tmp_path / ".box-agent-scratch").exists()
    finally:
        await restarted.aclose()
