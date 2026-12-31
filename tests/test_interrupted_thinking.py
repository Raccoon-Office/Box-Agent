"""Interrupted reasoning stays in the Session Log, but is not a model reply."""

import pytest

from box_agent.events import DoneEvent, StopReason
from box_agent.kernel.context_engine import request_input_tokens
from box_agent.kernel.stream_controller import StreamInterruptionRecovery
from box_agent.llm.anthropic_client import AnthropicClient
from box_agent.llm.openai_client import OpenAIClient
from box_agent.retry import StreamInterrupted
from box_agent.runtime import run_agent_loop
from box_agent.schema import Message, StreamEvent, TokenUsage
from box_agent.session_log import SessionLog


def wire(messages):
    client = OpenAIClient.__new__(OpenAIClient)
    client.api_base = "https://inference.example/v1"
    client.model = "test-model"
    return client._convert_messages(messages)[1]


def reopen(tmp_path, messages, reason=None):
    log = SessionLog.create(tmp_path, session_id="recovery", cwd=tmp_path)
    try:
        log.append("turn/start", {"turn": 1})
        log.append_unlogged_messages(messages, turn=1, step=1)
        if reason:
            log.append("turn/end", {"turn": 1, "reason": {"kind": reason}})
    finally:
        log.close()
    log = SessionLog.open(tmp_path, session_id="recovery", cwd=tmp_path)
    try:
        original = log.path.read_bytes()
        restored = log.replay().messages
        assert log.append_unlogged_messages(restored, turn=2, step=1) == []
        assert log.path.read_bytes() == original
        return restored
    finally:
        log.close()


@pytest.mark.asyncio
async def test_interrupt_retries_without_thinking_and_keeps_both_fragments_on_disk(tmp_path):
    requests = []

    class DroppingStream:
        async def generate_stream(self, messages, **kwargs):
            requests.append(wire(messages))
            yield StreamEvent(type="thinking", delta="unfinished")
            raise StreamInterrupted(last_exception=RuntimeError("disconnected"),
                                    partial_text="", partial_thinking="unfinished")

    history = [Message(role="user", content="Start")]
    events = [event async for event in run_agent_loop(
        llm=DroppingStream(), messages=history, tools={}, max_steps=3, workspace_dir=str(tmp_path),
    )]
    assert any(isinstance(event, DoneEvent) and event.stop_reason == StopReason.INTERRUPTED for event in events)
    assert len(requests) == 2
    assert [item["role"] for item in requests[1]] == ["user", "user"]
    assert "connection failure" in requests[1][-1]["content"]
    restored = reopen(tmp_path, history)
    assert [msg.thinking for msg in restored if msg.role == "assistant"] == ["unfinished"] * 2
    assert wire(restored) == requests[1]


@pytest.mark.asyncio
async def test_output_limit_preserves_usage_but_excludes_fragment_from_next_input_estimate(tmp_path):
    class LimitedStream:
        async def generate_stream(self, messages, **kwargs):
            yield StreamEvent(type="thinking", delta="unfinished")
            yield StreamEvent(type="finish", finish_reason="length", usage=TokenUsage(
                prompt_tokens=100, completion_tokens=384, total_tokens=484,
            ))

    history = [Message(role="user", content="Start")]
    events = [event async for event in run_agent_loop(
        llm=LimitedStream(), messages=history, tools={}, max_steps=3, workspace_dir=str(tmp_path),
        max_truncated_tool_call_retries=0,
    )]
    assert any(isinstance(event, DoneEvent) and event.stop_reason == StopReason.MAX_TOKENS for event in events)
    restored = reopen(tmp_path, history)
    assert restored[-1].usage.total_tokens == 484
    restored.append(Message(role="user", content="Continue"))
    expected = [restored[0], restored[-1]]
    assert wire(restored) == wire(expected)
    assert request_input_tokens(restored, {}) == request_input_tokens(expected, {})


@pytest.mark.parametrize("reason", ["interrupted", "max_tokens", "completed", "aborted"])
def test_legacy_terminal_reason_applies_only_to_last_reply(tmp_path, reason):
    history = [
        Message(role="assistant", content="", thinking="completed"),
        Message(role="user", content="Start"),
        Message(role="assistant", content=" \n", thinking="partial"),
    ]
    restored = reopen(tmp_path, history, reason)
    expected = history[:-1] if reason in {"interrupted", "max_tokens"} else history
    assert wire(restored) == wire(expected)


@pytest.mark.parametrize("source", ["runtime", "user"])
def test_legacy_recovery_requires_a_runtime_notice_and_preserves_tool_pairs(tmp_path, source):
    notice = StreamInterruptionRecovery().request(step=0, max_steps=3)
    history = [
        Message(role="user", content="Start"),
        Message(role="assistant", content="", thinking="calling", tool_calls=[{
            "id": "call", "type": "function", "function": {"name": "lookup", "arguments": {}},
        }]),
        Message(role="tool", content="42", tool_call_id="call"),
        Message(role="assistant", content="", thinking="partial " * 3000),
        Message(role="user", source=source, content=notice),
        Message(role="user", source="runtime", name="turn_aborted", content="Stopped"),
        Message(role="user", content="Continue"),
    ]
    restored = reopen(tmp_path, history)
    assert restored[3].thinking == history[3].thinking
    expected = history[:3] + history[4:] if source == "runtime" else history
    assert wire(restored) == wire(expected)
    anthropic = AnthropicClient.__new__(AnthropicClient)
    assert anthropic._convert_messages(restored) == anthropic._convert_messages(expected)
    assert request_input_tokens(restored, {}) == request_input_tokens(expected, {})


@pytest.mark.parametrize("content", ["Partial answer", [{"type": "extension", "data": "keep"}]])
def test_recovery_keeps_partial_content(tmp_path, content):
    history = [
        Message(role="assistant", content=content, thinking="partial"),
        Message(role="user", source="runtime", content=StreamInterruptionRecovery().request(step=0, max_steps=3)),
    ]
    assert wire(reopen(tmp_path, history)) == wire(history)


def test_later_interruption_cannot_discard_a_completed_thinking_reply(tmp_path):
    history = [Message(role="assistant", content="", thinking="completed")]
    log = SessionLog.create(tmp_path, session_id="steps", cwd=tmp_path)
    try:
        log.append("turn/start", {"turn": 1})
        log.append_unlogged_messages(history, turn=1, step=1)
        log.append("step/start", {"turn": 1, "step": 2})
        log.append("turn/end", {"turn": 1, "reason": {"kind": "interrupted"}})
        assert wire(log.replay().messages) == wire(history)
    finally:
        log.close()
