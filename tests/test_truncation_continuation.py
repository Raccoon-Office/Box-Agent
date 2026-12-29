"""Tests for suspected-truncation detection + in-turn continuation.

Covers:
- ``loop_guards.looks_like_truncated_output`` (pure, conservative detector)
- the in-turn continuation wiring in ``run_agent_loop``: it re-prompts once
  when a reply ends mid-sentence under a normal finish, is bounded by
  ``max_truncation_continuations``, respects the on/off switch, and skips
  short visible replies even when usage includes hidden reasoning tokens.
"""

import json

import pytest

from box_agent.core import run_agent_loop
from box_agent.events import DoneEvent, InjectedMessageEvent, StopReason
from box_agent.llm.llm_wrapper import LLMClient
from box_agent.loop_guards import (
    MIN_TOKENS_FOR_TRUNCATION_CHECK,
    looks_like_truncated_output,
    truncation_continuation_text,
)
from box_agent.schema import LLMProvider, LLMResponse, Message, StreamEvent, TokenUsage
from box_agent.session_trace import SessionTraceWriter, reset_session_trace_writer, set_session_trace_writer
from tests.test_openai_empty_messages import wire_client


# ── Pure detector ───────────────────────────────────────────────


@pytest.mark.parametrize(
    "text",
    [
        # The real incident: a half sentence ending on a bare CJK char.
        "面对阿根廷这种顶级强队时，手里的牌太",
        "塞拉米的问题不是“不会带队”，而是",
        "the model stopped writing in the middle of a",
        "the",
        "未闭合的 **加粗",
        "一句没有结尾的话",
        "Results:\nrate: not yet available",
        "Results:\ncount: +",
    ],
)
def test_looks_like_truncated_true(text):
    assert looks_like_truncated_output(text) is True


@pytest.mark.parametrize(
    "text",
    [
        "这是一句完整的话。",
        "Done!",
        "真的吗？",
        "省略一下…",
        "结尾是一个列表项的引导：",
        "**加粗收尾**",
        "行内代码 `code`",
        "引用闭合”",
        "（括号闭合）",
        "| 列 | 值 |",
        "```",
        "- 一个完整的列表项",
        "* another bullet",
        "1. numbered item",
        "ACTIVE_SKILL_CLI_OK",
        "success",
        "abc-123",
        "report.pdf",
        "/path/to/file",
        r"C:\temp\file.txt",
        "https://example.com/a?id=1",
        "```text\n001 alpha\n```\nQA211-D-END",
        "Result:\noutput/report.md",
        "Results:\nchange_rate: -18.6%",
        "Results:\nlatency_ms = 125.50",
        "Results:\ncount: 14",
        "Results:\nnet-change: +0.25\n",
        "",
        "   \n  ",
    ],
)
def test_looks_like_truncated_false(text):
    assert looks_like_truncated_output(text) is False


def test_truncation_continuation_text_mentions_tail_and_rules():
    txt = truncation_continuation_text("手里的牌太")
    assert "手里的牌太" in txt
    assert "不要重复" in txt
    assert "重新开头" in txt
    assert "系统提示" not in txt
    assert "实际收到" in txt


# ── Loop wiring ─────────────────────────────────────────────────


class MockLLM:
    """Deterministic streaming LLM yielding pre-configured responses."""

    def __init__(self, responses: list[LLMResponse]):
        self._responses = list(responses)
        self.calls = 0

    async def generate_stream(self, messages, tools=None, **_):
        resp = self._responses[self.calls]
        self.calls += 1
        if resp.content:
            yield StreamEvent(type="text", delta=resp.content)
        yield StreamEvent(
            type="finish",
            finish_reason=resp.finish_reason,
            usage=resp.usage,
            tool_calls=resp.tool_calls,
        )


def _msgs():
    return [
        Message(role="system", content="sys"),
        Message(role="user", content="给我讲讲这个"),
    ]


async def _collect(gen):
    return [ev async for ev in gen]


@pytest.mark.asyncio
@pytest.mark.parametrize("finish_reason", ["length", "max_tokens"])
async def test_length_continuation_preserves_partial_code_and_runtime_source(finish_reason):
    first = "```text\n001 alpha\n002 bet"
    suffix = "a\n```\nDONE"
    llm = MockLLM([
        LLMResponse(content=first, finish_reason=finish_reason, usage=TokenUsage(completion_tokens=512)),
        LLMResponse(content=suffix, finish_reason="stop"),
    ])
    messages = _msgs()
    events = await _collect(run_agent_loop(
        llm=llm, messages=messages, tools={}, max_steps=3,
    ))
    assert llm.calls == 2
    assert "".join(m.content or "" for m in messages if m.role == "assistant") == first + suffix
    injected = [e for e in events if isinstance(e, InjectedMessageEvent)]
    assert len(injected) == 1
    assert injected[0].kind == "text_continuation"
    assert injected[0].user_visible is False
    continuation = next(m for m in messages if m.source == "runtime")
    assert continuation.role == "user"
    assert "系统提示" not in continuation.content
    assert first.rstrip()[-40:] in continuation.content
    assert [e for e in events if isinstance(e, DoneEvent)][-1].stop_reason == StopReason.END_TURN


@pytest.mark.asyncio
async def test_length_continuation_stops_at_a_complete_multiline_end_marker():
    first = "```text\n001 alpha\n002 bet"
    suffix = "a\n```\nQA211-D-END"
    llm = MockLLM([
        LLMResponse(content=first, finish_reason="length", usage=TokenUsage(completion_tokens=512)),
        LLMResponse(content=suffix, finish_reason="stop", usage=TokenUsage(completion_tokens=170)),
    ])
    messages = _msgs()
    await _collect(run_agent_loop(llm=llm, messages=messages, tools={}, max_steps=4,
                                 truncation_continuation_enabled=True))
    assert llm.calls == 2
    assert "".join(m.content or "" for m in messages if m.role == "assistant") == first + suffix


def _truncated(content: str, completion_tokens: int = 200) -> LLMResponse:
    return LLMResponse(
        content=content,
        finish_reason="stop",
        usage=TokenUsage(completion_tokens=completion_tokens, total_tokens=completion_tokens),
    )


@pytest.mark.parametrize("finish_reason", ["stop", "end_turn", None])
async def test_complete_numeric_metric_line_finishes_without_appending_a_closing_sentence(finish_reason):
    text = "The calculations and source checks are complete.\ncount: 14\nchange_rate: -18.6%"
    response = _truncated(text)
    response.finish_reason = finish_reason
    llm = MockLLM([response, _truncated("This is the complete result.")])
    messages = _msgs()

    events = await _collect(run_agent_loop(
        llm=llm, messages=messages, tools={}, max_steps=3,
        truncation_continuation_enabled=True,
    ))

    assert llm.calls == 1
    assert not any(isinstance(event, InjectedMessageEvent) for event in events)
    assert "".join(m.content or "" for m in messages if m.role == "assistant") == text
    assert [event for event in events if isinstance(event, DoneEvent)][-1].stop_reason == StopReason.END_TURN


async def test_truncation_warning_filters_credentials_before_slicing_tail(caplog):
    value = "f" * 48
    text = f"The provider stopped in the middle of this response. api_key={value}"
    llm = MockLLM([_truncated(text)])
    messages = _msgs()
    await _collect(run_agent_loop(
        llm=llm, messages=messages, tools={}, truncation_continuation_enabled=False,
    ))

    warning, = [record.getMessage() for record in caplog.records
                if record.getMessage().startswith("suspected_truncation:")]
    assert "api_key=<redacted>" in warning and value[-40:] not in warning
    assert messages[-1].content == text


@pytest.mark.parametrize("finish", ["length", "stop"])
async def test_continuation_request_retains_real_tail_on_wire_and_masks_it_in_diagnostics(
    wire_client, tmp_path, monkeypatch, finish,
):
    provider, wire_requests, replies = wire_client
    secret = "x" * 56
    first = f"The provider stopped in the middle of this explanation. api_key={secret} next step"
    replies.extend([({"content": first}, finish), ({"content": "Finished."}, "stop")])
    client = LLMClient(api_key="test", provider=LLMProvider.OPENAI, model="test-model")
    await client.aclose()
    client._client = provider
    provider_log = tmp_path / "provider.jsonl"
    monkeypatch.setenv("BOX_AGENT_LLM_DEBUG", "1")
    monkeypatch.setenv("BOX_AGENT_LOG_FILE", str(provider_log))
    monkeypatch.setenv("BOX_AGENT_LOG_FULL_PAYLOAD", "1")
    writer = SessionTraceWriter(session_id="continuation", acp_session_id="", trace_dir=tmp_path, enabled=True)
    token = set_session_trace_writer(writer, turn_id="turn")
    try:
        await _collect(run_agent_loop(
            llm=client, messages=_msgs(), tools={}, max_steps=3,
            truncation_continuation_enabled=finish == "stop",
        ))
    finally:
        reset_session_trace_writer(token)

    assert len(wire_requests) == 2
    assert wire_requests[1]["messages"][-1]["content"] == truncation_continuation_text(first[-40:])
    trace = [json.loads(line) for line in writer.file_path.read_text().splitlines()]
    request = [record["data"] for record in trace if record["event"] == "llm.request"][1]
    debug = [json.loads(line) for line in provider_log.read_text().splitlines()]
    sdk_request = [record["payload"] for record in debug if record["event"] == "llm/request"][1]
    for payload in [request, sdk_request]:
        quote = payload["messages"][-1]["content"]
        assert "<redacted> next step" in quote and "不要重复" in quote
        assert secret[-20:] not in json.dumps(payload)


async def test_continues_once_on_suspected_truncation():
    """A mid-sentence stop is re-prompted; the completed reply ends the turn."""
    first = "球队在阵容深度、比赛经验和临场调整方面都有明显差距，因此面对阿根廷这种顶级强队时，手里的牌太"
    llm = MockLLM([_truncated(first), _truncated("薄，难以与阿根廷抗衡。")])
    messages = _msgs()
    events = await _collect(
        run_agent_loop(
            llm=llm,
            messages=messages,
            tools={},
            max_steps=5,
            truncation_continuation_enabled=True,
            max_truncation_continuations=1,
        )
    )

    assert llm.calls == 2  # original + one continuation
    injected = [e for e in events if isinstance(e, InjectedMessageEvent)]
    assert len(injected) == 1
    assert injected[0].user_visible is False

    done = [e for e in events if isinstance(e, DoneEvent)][-1]
    assert done.stop_reason == StopReason.END_TURN

    # Same prompt turn: two assistant segments with the continuation user
    # message wedged between them (in-turn → seamless single message).
    roles = [m.role for m in messages]
    assert roles.count("assistant") == 2
    assistant_idxs = [i for i, m in enumerate(messages) if m.role == "assistant"]
    between = messages[assistant_idxs[0] + 1 : assistant_idxs[1]]
    assert any(m.role == "user" for m in between)


async def test_continuation_is_bounded():
    """With a cap of 1, a persistently-truncating model is not chased forever."""
    first = "The first explanation describes the relevant details but stops in the middle of a"
    second = " thought, and the continuation also describes several details before stopping at a"
    llm = MockLLM([_truncated(first), _truncated(second), _truncated("third partial thought")])
    messages = _msgs()
    events = await _collect(
        run_agent_loop(
            llm=llm,
            messages=messages,
            tools={},
            max_steps=5,
            truncation_continuation_enabled=True,
            max_truncation_continuations=1,
        )
    )

    assert llm.calls == 2  # original + exactly one continuation, then stop
    injected = [e for e in events if isinstance(e, InjectedMessageEvent)]
    assert len(injected) == 1
    done = [e for e in events if isinstance(e, DoneEvent)][-1]
    assert done.stop_reason == StopReason.END_TURN


@pytest.mark.parametrize("options", [{}, {"truncation_continuation_enabled": False}])
async def test_normal_stop_skips_continuation_unless_enabled(options):
    text = "The explanation includes the relevant details but stops in the middle of a"
    llm = MockLLM([_truncated(text)])
    events = await _collect(
        run_agent_loop(
            llm=llm,
            messages=_msgs(),
            tools={},
            max_steps=5,
            **options,
        )
    )
    assert llm.calls == 1
    assert not [e for e in events if isinstance(e, InjectedMessageEvent)]
    done = [e for e in events if isinstance(e, DoneEvent)][-1]
    assert done.stop_reason == StopReason.END_TURN


async def test_long_reply_below_token_floor_not_continued():
    """The token floor still applies once the visible reply is long enough."""
    text = "The explanation includes the relevant details but stops in the middle of a"
    llm = MockLLM(
        [_truncated(text, completion_tokens=MIN_TOKENS_FOR_TRUNCATION_CHECK - 1)]
    )
    events = await _collect(
        run_agent_loop(
            llm=llm,
            messages=_msgs(),
            tools={},
            max_steps=5,
            truncation_continuation_enabled=True,
        )
    )
    assert llm.calls == 1
    assert not [e for e in events if isinstance(e, InjectedMessageEvent)]
    done = [e for e in events if isinstance(e, DoneEvent)][-1]
    assert done.stop_reason == StopReason.END_TURN


@pytest.mark.parametrize("text", ["巡检完成", "点検完了", "All checks passed"])
@pytest.mark.parametrize("finish_reason", ["stop", "end_turn", None])
@pytest.mark.parametrize("completion_tokens", [65, 4096])
@pytest.mark.parametrize("padding", ["", " " * 40, "\n" * 40, "\t \n" * 20])
async def test_short_plain_text_reply_finishes_exactly_despite_high_token_usage(
    text, finish_reason, completion_tokens, padding, caplog,
):
    """Hidden reasoning tokens do not justify extending a short visible answer."""
    text = padding + text + padding
    response = _truncated(text, completion_tokens=completion_tokens)
    response.finish_reason = finish_reason
    llm = MockLLM([response])
    messages = [
        Message(role="system", content="sys"),
        Message(role="user", content=f"Reply with exactly: {text}"),
    ]

    events = await _collect(run_agent_loop(
        llm=llm, messages=messages, tools={}, max_steps=3,
        truncation_continuation_enabled=True,
    ))

    assert llm.calls == 1
    assert not any(isinstance(event, InjectedMessageEvent) for event in events)
    assert "".join(m.content or "" for m in messages if m.role == "assistant") == text
    assert [event for event in events if isinstance(event, DoneEvent)][-1].stop_reason == StopReason.END_TURN
    assert not any(record.getMessage().startswith("suspected_truncation:") for record in caplog.records)


async def test_atomic_status_reply_is_not_continued_despite_high_token_usage():
    """Hidden reasoning tokens must not make a complete status token look cut off."""
    llm = MockLLM([_truncated("ACTIVE_SKILL_CLI_OK", completion_tokens=56)])
    events = await _collect(
        run_agent_loop(
            llm=llm,
            messages=_msgs(),
            tools={},
            max_steps=5,
            truncation_continuation_enabled=True,
        )
    )

    assert llm.calls == 1
    assert not [e for e in events if isinstance(e, InjectedMessageEvent)]
    done = [e for e in events if isinstance(e, DoneEvent)][-1]
    assert done.stop_reason == StopReason.END_TURN


async def test_complete_short_reply_does_not_issue_a_continuation_that_would_be_filtered():
    """A completed answer cannot fail because of an unnecessary extra request."""
    llm = MockLLM([
        _truncated("巡检完成", completion_tokens=65),
        LLMResponse(content="", finish_reason="content_filter"),
    ])
    messages = [
        Message(role="system", content="sys"),
        Message(role="user", content="只回复「巡检完成」。"),
    ]

    events = await _collect(run_agent_loop(
        llm=llm, messages=messages, tools={}, max_steps=3,
        truncation_continuation_enabled=True,
    ))

    assert llm.calls == 1
    assert not any(isinstance(event, InjectedMessageEvent) for event in events)
    assert "".join(m.content or "" for m in messages if m.role == "assistant") == "巡检完成"
    done = [event for event in events if isinstance(event, DoneEvent)][-1]
    assert done.stop_reason == StopReason.END_TURN
    assert done.final_content == "巡检完成"


async def test_short_reply_without_usage_not_continued():
    """Char-count fallback: no usage + short body → not chased as truncation."""
    llm = MockLLM([LLMResponse(content="手里的牌太", finish_reason="stop")])
    events = await _collect(
        run_agent_loop(
            llm=llm,
            messages=_msgs(),
            tools={},
            max_steps=5,
            truncation_continuation_enabled=True,
        )
    )
    assert llm.calls == 1
    assert not [e for e in events if isinstance(e, InjectedMessageEvent)]
    done = [e for e in events if isinstance(e, DoneEvent)][-1]
    assert done.stop_reason == StopReason.END_TURN


@pytest.mark.parametrize("usage", [None, TokenUsage(completion_tokens=0)])
async def test_long_reply_without_usage_is_continued(usage):
    """Char-count fallback: no usage + long mid-sentence body → continued once."""
    long_tail = "这是一段很长的分析" * 6 + "最后停在了半句话这里太"  # >40 chars, no period
    llm = MockLLM(
        [
            LLMResponse(content=long_tail, finish_reason="stop", usage=usage),
            LLMResponse(content="薄，到此补完。", finish_reason="stop"),
        ]
    )
    events = await _collect(
        run_agent_loop(
            llm=llm,
            messages=_msgs(),
            tools={},
            max_steps=5,
            truncation_continuation_enabled=True,
            max_truncation_continuations=1,
        )
    )
    assert llm.calls == 2
    injected = [e for e in events if isinstance(e, InjectedMessageEvent)]
    assert len(injected) == 1 and injected[0].user_visible is False


async def test_clean_ending_not_continued():
    """A normal, well-terminated reply ends the turn without a continuation."""
    text = "The explanation includes all relevant details, and this is the complete conclusion."
    llm = MockLLM([_truncated(text)])
    events = await _collect(
        run_agent_loop(
            llm=llm,
            messages=_msgs(),
            tools={},
            max_steps=5,
            truncation_continuation_enabled=True,
        )
    )
    assert llm.calls == 1
    assert not [e for e in events if isinstance(e, InjectedMessageEvent)]
    done = [e for e in events if isinstance(e, DoneEvent)][-1]
    assert done.stop_reason == StopReason.END_TURN
