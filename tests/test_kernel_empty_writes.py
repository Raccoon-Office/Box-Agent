"""Plain turns avoid empty session writes. Real work still crosses the commit barrier."""
from types import SimpleNamespace

import pytest

from box_agent import session_log
from box_agent.agent import Agent
from box_agent.context_input import DefaultContextEngine, PreparedContext
from box_agent.desktop_memory.visibility import CoreVisibilityGuard
from box_agent.kernel.context_types import RequestCommit
from box_agent.kernel.tool_messages import ToolMessageCommitter
from box_agent.schema import Message
from box_agent.skill_runtime import SkillRuntime
from box_agent.tools.engine.preparation import prepare_tools
from tests.test_skill_entry_boundaries import CapturingProvider


@pytest.mark.asyncio
async def test_plain_turn_skips_empty_writes_but_still_checkpoints_before_request(tmp_path, monkeypatch):
    log = session_log.SessionLog.create(tmp_path / "logs", session_id="s", cwd=tmp_path)
    provider = CapturingProvider()
    agent = Agent(llm_client=provider, system_prompt="BASE", tools=[], session_log=log,
                  workspace_dir=str(tmp_path), deferred_mcp_loading_enabled=False, max_steps=1)
    operations = []
    run = session_log.run_session_io

    async def observe(operation, /, *args, **kwargs):
        operations.append(getattr(operation, "__name__", type(operation).__name__))
        return await run(operation, *args, **kwargs)

    monkeypatch.setattr(session_log, "run_session_io", observe)
    try:
        agent.add_user_message("hello")
        _ = [event async for event in agent.run_events()]
        assert len(provider.requests) == 1
        assert operations.index("checkpoint_messages") < operations.index("record_request_context")
        assert {"apply_fresh_budget", "commit_compaction", "RequestCommit", "commit_materialized"}.isdisjoint(operations)
    finally:
        log.close()


def test_local_replies_and_injections_do_not_hide_a_pending_tool_batch():
    tool = Message(role="tool", name="sample", tool_call_id="id", content="data")
    user = Message(role="user", content="follow-up")
    local = Message(role="assistant", runtime_kind="local_reply", content="wait")
    assistant = Message(role="assistant", content="done")
    assert ToolMessageCommitter([tool, local, user], None, None).may_have_fresh_results()
    assert ToolMessageCommitter([tool, *([user] * 12)], None, None).may_have_fresh_results()
    assert not ToolMessageCommitter([tool, assistant, user], None, None).may_have_fresh_results()


def test_late_materialization_still_runs_the_original_callback_with_an_empty_memory_guard():
    runtime = SkillRuntime(None)
    engine = DefaultContextEngine()
    engine.configure_run(skill_engine=runtime)
    engine.bind_memory(SimpleNamespace(model_input_guard=CoreVisibilityGuard(lambda *args: None)))
    request = engine.prepare_request([Message(role="user", content="test")],
                                     prepared_tools=prepare_tools([]), token_limit=20000)
    callback = request.on_committed
    assert isinstance(callback, RequestCommit) and not callback.pending()
    runtime.defer_materialized_acknowledgement([Message(role="user", content="later")])
    assert callback.pending()
    callback()
    assert not runtime.has_pending_materialized()


def test_empty_visibility_preserves_custom_callbacks_and_direct_calls():
    calls = []
    guard = CoreVisibilityGuard(lambda *args: None)
    request = guard.prepare_context(PreparedContext([], [], on_committed=lambda: calls.append("custom")))
    request.on_committed()
    request.on_response()
    assert calls == ["custom"]
