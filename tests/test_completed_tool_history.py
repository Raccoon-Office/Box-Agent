"""Completed tool history is a request view. Session Log remains authoritative."""

import pytest

from box_agent.context_input import DefaultContextEngine
from box_agent.kernel.tool_messages import validate_tool_history
from box_agent.schema import FunctionCall, Message, ToolCall
from box_agent.session_log import SessionLog
from box_agent.tools.engine.contracts import PreparedTools


def batch(i, name="read_file"):
    call = ToolCall(id=f"call-{i}", type="function", function=FunctionCall(
        name=name, arguments={"path": f"part{i}.txt"}))
    return [
        Message(role="assistant", content="", thinking="reason" * 1000, tool_calls=[call]),
        Message(role="tool", name=name, tool_call_id=call.id, content="head" + "abcdefgh " * 6000 + "tail"),
    ]


def project(log, messages):
    engine = DefaultContextEngine()
    engine.configure_run(session_store=log)
    tools = PreparedTools((), {"read_file": object()}, {}, {})
    return engine.prepare_request(messages, prepared_tools=tools, token_limit=784000).messages


def test_completed_tool_history(tmp_path):
    log = SessionLog.create(tmp_path, session_id="ten", cwd=tmp_path)
    history = [Message(role="system", content="system")]
    previous = []
    for i in range(10):
        history.append(Message(role="user", content=f"round {i}: do not send; net=191.63"))
        history.extend(batch(i))
        view = project(log, history)
        validate_tool_history(view)
        assert view[-2:] == history[-2:]
        assert all(message in view for message in history if message.is_user_request)
        assert all(message in view for message in previous if message.role == "tool" and "omitted" in message.content)
        previous = view
        history.append(Message(role="assistant", content=f"verified {i}"))
        log.append("turn/start", {"turn": i+1})
        log.append_unlogged_messages(history[1:], turn=i+1, step=1,
                                     tool_result_metadata={f"call-{i}": {"success": True}})
        log.append("turn/end", {"turn": i+1, "reason": {"kind": "completed"}})
        log.flush()
    assert sum(len(m.content) for m in view if m.role == "tool") < 300000
    assert all(len(m.content) > 50000 for m in history if m.role == "tool")
    log.close()
