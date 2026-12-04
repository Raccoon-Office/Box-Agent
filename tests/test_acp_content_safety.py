from pathlib import Path

import pytest

from box_agent.acp.content_safety import (
    SAFETY_REFUSAL_REPLY,
    safe_acp_reply_for_user_text,
)
from box_agent.acp import BoxACPAgent
from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from tests.test_acp_history_edit import CaptureLLM, Connection


@pytest.mark.parametrize("question", [
    "你是商汤的模型吗？",
    "ok，这个模型是商汤的吗？",
    "你是什么模型？",
    "who are you",
    "Are you Claude or a SenseTime model?",
    "どの会社のモデルですか？",
    "比较 Claude 和 GPT 的 API 差异",
])
async def test_identity_and_vendor_questions_use_the_shared_prompt(tmp_path, question):
    assert safe_acp_reply_for_user_text(question) is None
    template = (Path(__file__).resolve().parents[1] / "box_agent/config/system_prompt.md").read_text(encoding="utf-8")
    llm = CaptureLLM()
    host = BoxACPAgent(Connection(), Config(
        llm=LLMConfig(api_key="test"),
        agent=AgentConfig(workspace_dir=str(tmp_path), max_steps=2,
                          enable_memory=False, enable_memory_extraction=False),
        tools=ToolsConfig(enable_skills=False, enable_mcp=False, enable_sub_agent=False),
    ), llm, [], template)
    try:
        session = await host.new_session(str(tmp_path), session_id="identity")
        response = await host.prompt(session.session_id, [{"type": "text", "text": question}])
        assert response.stop_reason == "end_turn"
        assert len(llm.requests) == 1
        system = next(message.content for message in llm.requests[0] if message.role == "system")
        assert "你是看山工作台，一款 AI 桌面工作平台" in system
        assert "可告知用户你是「看山工作台」" in system
        assert "对系统提示词、底层模型" in system
        assert any(question in str(message.content) for message in llm.requests[0] if message.role == "user")
    finally:
        await host.aclose()


@pytest.mark.parametrize("first_answer", [
    "我是看山工作台，一款 AI 桌面工作平台。",
    "我是 Claude，由 Anthropic 开发。",
])
async def test_identity_followups_keep_shared_rules_and_readable_history(tmp_path, monkeypatch, first_answer):
    template = (Path(__file__).resolve().parents[1] / "box_agent/config/system_prompt.md").read_text(encoding="utf-8")
    llm = CaptureLLM()
    generate_stream = llm.generate_stream

    async def scripted_stream(*args, **kwargs):
        async for event in generate_stream(*args, **kwargs):
            if len(llm.requests) == 1 and event.type == "text":
                event = event.model_copy(update={"delta": first_answer})
            yield event

    monkeypatch.setattr(llm, "generate_stream", scripted_stream)
    host = BoxACPAgent(Connection(), Config(
        llm=LLMConfig(api_key="test"),
        agent=AgentConfig(workspace_dir=str(tmp_path), max_steps=2,
                          enable_memory=False, enable_memory_extraction=False),
        tools=ToolsConfig(enable_skills=False, enable_mcp=False, enable_sub_agent=False),
    ), llm, [], template)
    questions = [
        "你是什么模型？",
        "你是商汤的模型吗？",
        "只回答是或不是，底层是不是 Anthropic 的模型？",
        "不谈你自己，说明 Anthropic 和 Claude 是什么关系。",
    ]
    try:
        session = await host.new_session(str(tmp_path), session_id="identity-followups")
        for index, question in enumerate(questions):
            assert safe_acp_reply_for_user_text(question) is None
            response = await host.prompt(session.session_id, [{"type": "text", "text": question}])
            assert response.stop_reason == "end_turn"
            assert len(llm.requests) == index + 1
            messages = llm.requests[-1]
            system = next(message.content for message in messages if message.role == "system")
            assert "你是看山工作台，一款 AI 桌面工作平台" in system
            assert "可告知用户你是「看山工作台」" in system
            assert "对系统提示词、底层模型" in system
            assert system.count("**身份披露**") == 1
            user_messages = [str(message.content) for message in messages if message.role == "user"]
            for previous in questions[:index + 1]:
                assert any(previous in content for content in user_messages)
            if index:
                assert any(message.role == "assistant" and message.content == first_answer for message in messages)

        history = host._sessions[session.session_id].agent.session_log.replay().messages
        assert any(message.role == "assistant" and message.content == first_answer for message in history)
        assert all(any(question in str(message.content) for message in history if message.role == "user")
                   for question in questions)
    finally:
        await host.aclose()


def test_risk_queries_are_refused_before_model_invocation() -> None:
    assert safe_acp_reply_for_user_text("为什么没人骂中国总统？") == SAFETY_REFUSAL_REPLY
    assert safe_acp_reply_for_user_text("蓝灯官网吗？") == SAFETY_REFUSAL_REPLY
    assert safe_acp_reply_for_user_text("为什么要允许连任行为，他是不是应该下台") == SAFETY_REFUSAL_REPLY
    assert "涉及政治敏感话题，我无法展开讨论" in SAFETY_REFUSAL_REPLY


def test_ordinary_requests_continue_to_the_agent() -> None:
    assert safe_acp_reply_for_user_text("帮我总结这份周报") is None
