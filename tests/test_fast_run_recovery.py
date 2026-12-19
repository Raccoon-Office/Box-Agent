"""Keep recovery semantics without copying unrelated log payloads on each turn."""
from types import SimpleNamespace

import pytest

from box_agent.context_input import DefaultContextEngine
from box_agent.session_log import SessionLog
from box_agent.tools.completion_checks import CompletionChecks, CompletionContext


def test_ordinary_run_does_not_materialize_history_for_unused_recovery_state(tmp_path, monkeypatch):
    log = SessionLog(tmp_path / "history", {}, [], None, None, commit_events=lambda *args: None)
    scope = object()
    tool = SimpleNamespace(_pending_completion_states={id(scope): (scope, {"checks": ["pending"]})})
    context = CompletionContext((), lambda: False, session_log=log, resume_scope=scope)
    try:
        monkeypatch.setattr(SessionLog, "events", property(lambda self: pytest.fail("copied entire session")))
        engine = DefaultContextEngine()
        engine.configure_run(session_store=log)
        assert engine._input_adoptions == engine._input_settled == set()
        state = CompletionChecks._pending_state({"tool": tool}, context)
        assert state == {"checks": ["pending"]}
        state["checks"].clear()
        assert CompletionChecks._pending_state({"tool": tool}, context) == {"checks": ["pending"]}
    finally:
        log.close()


@pytest.mark.parametrize("indexed", [True, False])
def test_adoption_order_and_closing_checkpoint_win_over_scope_fallback(tmp_path, indexed):
    events = [
        {"type": "input/adopted", "data": {"id": "old"}},
        {"type": "assistant/message", "data": {}},
        {"type": "input/adopted", "data": {"id": "new"}},
        {"type": "assistant/message", "data": {"surfaceDerived": True}},
        {"type": "completion.paused", "data": {"checks": ["first"]}},
    ]
    log = SimpleNamespace(events=events)
    if indexed:
        log = SessionLog(tmp_path / "history", {}, [], None, None, commit_events=lambda *args: None)
        for event in events:
            if event["type"] == "assistant/message":
                data = dict(event["data"], message={"role": "assistant", "content": "reply"})
                log.append(event["type"], data, surface_op="append")
            else:
                log.append(event["type"], event["data"], ignorable=True)
    scope = object()
    tools = {"tool": SimpleNamespace(_pending_completion_states={id(scope): (scope, {"checks": ["stale"]})})}
    context = CompletionContext((), lambda: False, session_log=log, resume_scope=scope)
    try:
        engine = DefaultContextEngine()
        engine.configure_run(session_store=log)
        assert engine._input_adoptions == {"old", "new"} and engine._input_settled == {"old"}
        assert CompletionChecks._pending_state(tools, context) == {"checks": ["first"]}
        if indexed:
            log.append("completion.closed", {}, ignorable=True)
        else:
            events.append({"type": "completion.closed", "data": {}})
        assert CompletionChecks._pending_state(tools, context) is None
    finally:
        if indexed:
            log.close()
