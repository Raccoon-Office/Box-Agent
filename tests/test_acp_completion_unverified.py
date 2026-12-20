"""``_meta.completionUnverified`` belongs to the request that produced it."""
import asyncio

import pytest


@pytest.mark.asyncio
async def test_prompt_cancelled_in_preparation_does_not_repeat_previous_unverified_checks(tmp_path, monkeypatch):
    from acp import text_block
    from box_agent.acp import BoxACPAgent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from examples.device_parent_demo import DeterministicLLM

    class Connection:
        async def session_update(self, *args, **kwargs):
            pass

    class Model(DeterministicLLM):
        async def generate_stream(self, *args, **kwargs):
            pytest.fail("a prompt stopped during preparation must never begin model execution")
            yield

    config = Config(tools=ToolsConfig(), llm=LLMConfig(api_key="test"),
                    agent=AgentConfig(workspace_dir=str(tmp_path)))
    adapter = BoxACPAgent(Connection(), config, Model(), [], "test")
    await adapter.initialize(1, deviceDelegationReceiver={"version": 1})
    try:
        session = await adapter.new_session(str(tmp_path), [])
        # The previous turn on this session ended with an advisory, unmet check.
        adapter._sessions[session.session_id].completion_unverified = (
            "Completion not verified: TABLE_VALIDATION_MISSING: previous turn"
        )
        state = adapter._sessions[session.session_id]

        async def prepare():
            # A stop requested while the request is still being prepared.
            state.prompt_stop_requested = True

        monkeypatch.setattr(adapter, "_ensure_skills_loaded", prepare)
        prompt = asyncio.create_task(adapter.prompt(
            session.session_id, [text_block("next request")], turnId="second", taskId="task-second",
        ))
        response = await asyncio.wait_for(prompt, 5)
        assert response.stop_reason == "cancelled"
        assert "completionUnverified" not in response.field_meta
    finally:
        await adapter.aclose()
