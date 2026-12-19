"""Completed tool history is a request view. Session Log remains authoritative."""

from types import SimpleNamespace

import pytest

from box_agent.context_input import DefaultContextEngine
from box_agent.kernel.context_engine import capture_request_usage
from box_agent.kernel.tool_messages import validate_tool_history
from box_agent.schema import FunctionCall, Message, TokenUsage, ToolCall
from box_agent.session_log import SessionLog
from box_agent.tools.engine.contracts import PreparedTools


def batch(i, name="read_file"):
    call = ToolCall(id=f"call-{i}", type="function", function=FunctionCall(
        name=name, arguments={"path": f"part{i}.txt"}))
    return [
        Message(role="assistant", content="", thinking="reason" * 1000, tool_calls=[call]),
        Message(role="tool", name=name, tool_call_id=call.id, content="head" + "abcdefgh " * 6000 + "tail"),
    ]


def model(name):
    return SimpleNamespace(provider="openai", model=name, api_base="https://example.invalid")


def project(log, messages, name="glm"):
    engine = DefaultContextEngine(llm=model(name))
    engine.configure_run(session_store=log)
    tools = PreparedTools((), {"read_file": object()}, {}, {})
    return engine.prepare_request(messages, prepared_tools=tools, token_limit=784000).messages


def test_completed_tool_history(tmp_path, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_COMPACT_COMPLETED_TOOLS", "1")
    log = SessionLog.create(tmp_path, session_id="ten", cwd=tmp_path)
    history = [Message(role="system", content="system")]
    previous = []
    for i in range(10):
        history.append(Message(role="user", content=f"round {i}: do not send; net=191.63"))
        pair = batch(i)
        pair[0].usage = TokenUsage(prompt_tokens=5000, input_tokens=5000, total_tokens=5000)
        pair[0].usage._request_snapshot = capture_request_usage(
            history, len(history), [], model("deepseek"), local_input_tokens=5000,
        )
        history.extend(pair)
        view = project(log, history)
        validate_tool_history(view)
        assert view[-2:] == history[-2:]
        assert all(message in view for message in history if message.is_user_request)
        for message in previous:
            if message.runtime_kind == "compaction_notice":
                assert message in view
        previous = view
        history.append(Message(role="assistant", content=f"verified {i}"))
        log.append("turn/start", {"turn": i + 1})
        log.append_unlogged_messages(history[1:], turn=i + 1, step=1,
                                     tool_result_metadata={f"call-{i}": {"success": True}})
        log.append("turn/end", {"turn": i + 1, "reason": {"kind": "completed"}})
        log.flush()
    assert sum(len(m.content) for m in view if m.role == "tool") < 300000
    assert all(len(m.content) > 50000 for m in history if m.role == "tool")
    assert project(log, history, "deepseek") == history
    assert sum(m.runtime_kind == "compaction_notice" for m in view) == 8
    assert all(f"verified {i}" in [m.content for m in view] for i in range(9))
    with monkeypatch.context() as defaults:
        defaults.delenv("BOX_AGENT_COMPACT_COMPLETED_TOOLS")
        assert project(log, history) == history
    next_input = Message(role="user", content="continue")
    expected = project(log, [*history, next_input])
    log.close()
    reopened = SessionLog.open(tmp_path, session_id="ten", cwd=tmp_path)
    try:
        restored = [history[0], *reopened.replay().messages, next_input]
        # Replay only restores the last private usage snapshot. Compare all
        # serialized fields, message origins and actual model-facing content.
        def payload(messages):
            return [(m.model_dump(), m.source, m.model_content()) for m in messages]

        assert payload(project(reopened, restored)) == payload(expected)
        assert payload(project(reopened, restored, "deepseek")) == payload([*history, next_input])
    finally:
        reopened.close()


@pytest.mark.parametrize("reason", ["completed", "aborted", "error"])
def test_preview_preserves_failures_external_actions_and_exact_history(tmp_path, reason, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_COMPACT_COMPLETED_TOOLS", "1")
    log = SessionLog.create(tmp_path, session_id="actions", cwd=tmp_path)
    history = [Message(role="system", content="system"), Message(role="user", content="no retries")]
    results = {}
    for i, name in enumerate(["bash"] * 4 + ["write_file", "send", "read_file", "bash", "write_file"]):
        call, response = batch(i, name)
        call.usage = TokenUsage(prompt_tokens=5000, input_tokens=5000, total_tokens=5000)
        call.usage._request_snapshot = capture_request_usage(
            history, len(history), [], model("deepseek"), local_input_tokens=5000,
        )
        results[response.tool_call_id] = {"success": True}
        if i == 4:
            results[response.tool_call_id] = {"success": False, "error": "unknown write W-32"}
        if i == 6:
            results[response.tool_call_id] = {"success": False, "error": "access denied"}
        if i == 7:
            results[response.tool_call_id] = {"success": True, "server_name": "remote"}
        history.extend([call, response])
    history.append(Message(role="assistant", content="sent N-414; W-32 unknown; legacy failed"))
    log.append("turn/start", {"turn": 1})
    log.append_unlogged_messages(history[1:], turn=1, step=1, tool_result_metadata=results)
    log.append("turn/end", {"turn": 1, "reason": {"kind": reason}})
    log.flush()
    history.append(Message(role="user", content="continue"))
    try:
        view = project(log, history)
        validate_tool_history(view)
        if reason != "completed":
            assert view == history
            return
        assert view[2].thinking == history[2].thinking
        assert "Historical preview" in view[3].content
        assert "head" in view[3].content and "tail" in view[3].content
        assert str(log.path) in view[3].content
        assert view[10:18] == history[10:18]
        assert "write_file succeeded" in view[-3].content
        assert "part8.txt" in view[-3].content
        assert view[-2:] == history[-2:]
        assert project(log, [*history, *batch(33)])[:len(view)] == view
        assert "Historical preview" not in history[3].content
    finally:
        log.close()
