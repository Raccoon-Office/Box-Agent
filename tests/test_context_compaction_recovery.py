"""Summary recovery and pre-output provider overflow stay within bounded retries."""

import asyncio
import json
from contextlib import closing
from dataclasses import replace

import pytest

from box_agent.agent import Agent
from box_agent.events import ContentEvent, DoneEvent, ErrorEvent, StepStart, StopReason, SummarizationEvent
from box_agent.kernel import context_engine
from box_agent.kernel.context_types import ContextCompactionState, RequestInputMeasurement
from box_agent.schema import FunctionCall, Message, StreamEvent, TokenUsage, ToolCall
from box_agent.session_log import SessionLog
from box_agent.tools.base import Tool, ToolResult
from box_agent.tools.engine.contracts import ToolDefinitionView
from box_agent.tools.file.read_tool import ReadTool


class _ContextOverflow(Exception):
    status_code = 400
    code = "context_length_exceeded"


class _AuthenticationError(Exception):
    status_code = 401


class _PermissionError(Exception):
    status_code = 403


class _Summary:
    def __init__(self, outcomes=()):
        self.outcomes = list(outcomes)
        self.requests = []
        self.request_options = []

    async def generate_stream(self, messages, **kwargs):
        self.requests.append(messages)
        self.request_options.append(kwargs)
        outcome = self.outcomes.pop(0) if self.outcomes else ("<summary>Retained evidence.</summary>", "stop")
        if isinstance(outcome, Exception):
            raise outcome
        content, finish, *tool_calls = outcome
        yield StreamEvent(type="text", delta=content)
        yield StreamEvent(type="finish", finish_reason=finish, tool_calls=tool_calls or None)


def _history(rounds=9, size=600):
    history = [Message(role="system", content="system")]
    for index in range(rounds):
        call = ToolCall(id=f"read-{index}", type="function",
                        function=FunctionCall(name="read", arguments={"page": index}))
        history.extend([
            Message(role="user", content=f"Original request {index}"),
            Message(role="assistant", content="", tool_calls=[call]),
            Message(role="tool", tool_call_id=call.id, name="read", content="证据" * size),
        ])
    history.append(Message(role="user", content="Current task"))
    return history


@pytest.mark.asyncio
async def test_first_summary_keeps_measured_history_and_charges_only_calibrated_changes():
    provider = _Summary()
    history = _history()
    last_response = history[-3]
    prior_input = history[:-3]
    usage = TokenUsage(prompt_tokens=2_000, completion_tokens=80)
    last_response.usage = usage
    usage._request_snapshot = context_engine.capture_request_usage(prior_input, len(prior_input), [], provider)
    rewritten = Message(role="system", content="Updated instructions")
    history[0] = rewritten
    calibration = context_engine.ContextTokenCalibration()
    calibration.record(provider, 50, 100)
    instruction = Message(role="user", source="runtime", content=context_engine._summary_request(8_192))
    changes = [rewritten, *history[-2:], instruction]
    local_delta = context_engine._fallback_context_estimate(changes, None, llm=provider)
    local_delta -= context_engine._fallback_context_estimate(prior_input[:1], None, llm=provider)
    limit = usage.context_tokens + calibration.provider_tokens(provider, local_delta)

    outcome = await context_engine._maybe_summarize(
        provider, history, 20_000, 0, False, force=True, calibration=calibration,
        summary_input_token_limit=limit,
    )
    assert outcome.mode == "summary" and outcome.summary_retries == 0
    assert len(provider.requests) == 1 and provider.requests[0][:-1] == history
    with pytest.raises(context_engine._SummaryInputBudgetExceeded):
        await context_engine._create_summary(provider, history, 1, input_token_limit=limit - 1,
                                             calibration=calibration)


@pytest.mark.asyncio
@pytest.mark.parametrize("shortfall", [0, 1])
async def test_summary_uses_main_completion_count_and_prices_only_its_own_changes(shortfall):
    provider = _Summary()
    history = _history(size=600)
    prior = history[:-3]
    overlay = Message(role="user", source="runtime", content="main-only context")
    usage = TokenUsage(prompt_tokens=3_000, completion_tokens=730)
    usage._request_snapshot = replace(
        context_engine.capture_request_usage([*prior, overlay], len(prior), [], provider), local_input_tokens=None,
    )
    history[-3].usage = usage
    calibration = context_engine.ContextTokenCalibration()
    calibration.record(provider, 50, 100)
    # Keep this prefix intact in the main request, then rewrite it only for
    # the summary. Reopening its old snapshot after the rewrite would lose usage.
    receipt = Message(role="tool", name="read", tool_call_id="read-0", content="read receipt")

    def project(source):
        return [*source[:3], receipt, *source[4:]]

    main = [*history, overlay]
    instruction = Message(role="user", source="runtime", content=context_engine._summary_request(8192))
    summary = [*project(history), instruction]

    def local(messages):
        return context_engine._fallback_context_estimate(messages, {}, llm=provider)

    assert context_engine.request_input_tokens(main, {}, llm=provider, calibration=calibration) == (
        3730 + calibration.provider_tokens(provider, local(history[-2:]))
    )
    limit = 3730 + calibration.provider_tokens(provider, local(history[-2:]) + local(summary) - local(main))
    outcome = await context_engine._maybe_summarize(
        provider, history, 20_000, 0, False, force=True, calibration=calibration,
        main_request_history=tuple(main), compaction_source_projector=project, summary_input_token_limit=limit - shortfall,
    )
    assert outcome.summary_calls == len(provider.requests) == 1
    assert outcome.head_truncated == bool(shortfall)
    assert (provider.requests[0] == summary) == (shortfall == 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("policy_change", ["vision", "body_limit"])
async def test_same_counting_identity_prices_the_summary_clients_own_image_projection(policy_change):
    main, summary = _Summary(), _Summary()
    main.token_count_identity = summary.token_count_identity = ("openai", "https://example.test/v1", "model")
    main.capabilities = {"image_input": True}
    summary.capabilities = {"image_input": policy_change != "vision"}
    if policy_change == "body_limit":
        summary.max_request_body_bytes = 1024
    history = _history()
    image = Message(role="user", content=[{"type": "input_image", "data": "AA=="}])
    prior = history[:-3]
    usage = TokenUsage(prompt_tokens=4000, completion_tokens=35)
    usage._request_snapshot = context_engine.capture_request_usage([*prior, image], len(prior), [], main)
    history[-3].usage = usage
    calibration = context_engine.ContextTokenCalibration()
    calibration.record(main, 50, 100)
    instruction = Message(role="user", source="runtime", content=context_engine._summary_request(8192))
    delta = (context_engine._fallback_context_estimate([*history[-2:], instruction], None)
             - context_engine._fallback_context_estimate([image], None))
    limit = usage.context_tokens + calibration.provider_tokens(summary, delta)
    seen = []

    def project(messages, llm):
        seen.append(llm)
        return messages

    outcome = await context_engine._maybe_summarize(
        main, history, 20_000, 0, False, force=True, summary_llm=summary,
        calibration=calibration, summary_input_token_limit=limit, summary_projector=project,
        summary_request_history=(*history, image),
    )
    assert seen == [summary]
    assert outcome.mode == "summary" and outcome.summary_retries == 0
    assert len(summary.requests) == 1 and summary.requests[0] == [*history, instruction]


@pytest.mark.asyncio
@pytest.mark.parametrize("use_projector", [False, True])
@pytest.mark.parametrize("api_bias", [-900, 900])
async def test_summary_keeps_api_count_through_trimming_and_format_retry(use_projector, api_bias):
    provider = _Summary([("bad format", "stop"), ("<summary>Done</summary>", "stop")])
    provider.max_output_tokens = 2_048
    history = _history(rounds=10, size=250)
    # Attach usage to the oldest tool call. Even after that call is trimmed,
    # its measurement still anchors the remaining summary input.
    history[0] = Message(role="system", content="system rules " * 350)
    prior = history[:2]
    ratio = 1.5
    calibration = context_engine.ContextTokenCalibration()
    calibration.record(provider, 3, 2)

    def local(messages):
        return context_engine._fallback_context_estimate(messages, None, llm=provider)

    measured = local(history[:3])
    usage = TokenUsage(prompt_tokens=round(measured * ratio) + api_bias - 10, completion_tokens=10)
    history[2].usage = usage
    usage._request_snapshot = context_engine.capture_request_usage(prior, len(prior), [], provider)

    def project(messages, llm):
        count = sum(m.role == "tool" for m in messages)
        return [*messages, Message(role="user", source="runtime", content="overlay " * count)]

    marker = Message(role="user", source="runtime", content=context_engine._SUMMARY_TRUNCATION_MARKER)
    instruction = context_engine._summary_request(2_048)
    kept = [history[0], marker, history[1], *history[4:]]

    def request(body):
        messages = [*kept, Message(role="user", source="runtime", content=body)]
        return project(messages, provider) if use_projector else messages

    first = request(instruction)
    retry = request(instruction + context_engine._SUMMARY_FORMAT_RETRY)
    # Both requests fit after exactly one group is cut, even at the boundary
    # imposed by the longer retry instruction.
    limit = usage.context_tokens + calibration.provider_tokens(provider, local(retry) - measured)
    result = await context_engine._maybe_summarize(
        provider, history, 50_000, 0, False, force=True, calibration=calibration,
        summary_projector=project if use_projector else None, summary_input_token_limit=limit,
    )
    assert provider.requests == [first, retry]
    assert result.summary_path == "shared" and result.summary_calls == 2
    assert result.estimated_after == context_engine._calibrated_context_estimate(
        result.messages, None, llm=provider, calibration=calibration,
    )


@pytest.mark.asyncio
async def test_summary_retry_reuses_the_input_count_reported_for_the_previous_summary():
    class Provider(_Summary):
        async def generate_stream(self, messages, **kwargs):
            self.requests.append(messages)
            if len(self.requests) == 1:
                yield StreamEvent(type="text", delta="bad format")
                yield StreamEvent(type="finish", finish_reason="stop", usage=TokenUsage(
                    prompt_tokens=limit + 1, completion_tokens=5_000,
                ))
            else:
                yield StreamEvent(type="text", delta="<summary>Done</summary>")
                yield StreamEvent(type="finish", finish_reason="stop")

    provider = Provider()
    history = _history(rounds=8, size=300)
    instruction = Message(role="user", source="runtime", content=context_engine._summary_request(8_192))
    limit = context_engine._fallback_context_estimate([*history, instruction], None, llm=provider) + 700
    outcome = await context_engine._maybe_summarize(
        provider, history, 50_000, 0, False, force=True, summary_input_token_limit=limit,
    )
    first, second = provider.requests
    assert first[:-1] == history
    assert [m.tool_call_id for m in second if m.role == "tool"] == [f"read-{i}" for i in range(1, 8)]
    assert outcome.summary_calls == 2 and outcome.summary_path == "shared"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["input", "window"])
@pytest.mark.parametrize("projected", [False, True])
async def test_next_summary_request_fits_reported_limit_after_multiple_group_cuts(kind, projected):
    history = _history(rounds=8, size=700)
    provider = _Summary()
    provider.max_output_tokens = 16_000
    # Include a client without a declared window or an initial input budget.
    provider.context_window = 100_000 if projected else None
    overhead = 2_000  # Known only from the rejected request's actual input.

    def project(messages, llm):
        groups = sum(m.role == "tool" for m in messages)
        return [*messages, Message(role="system", content="overlay " * (groups * 35))]

    def input_tokens(request):
        return overhead + context_engine._fallback_context_estimate(request, None, llm=provider)

    instruction = Message(role="user", source="runtime", content=context_engine._summary_request(16_000))
    marker = Message(role="user", source="runtime", content=context_engine._SUMMARY_TRUNCATION_MARKER)
    first = [*history, instruction]
    # Preserve user turns and remove exactly three tool-call/result pairs.
    after_three = [history[0], marker, *(m for m in history[1:10] if m.role == "user"), *history[10:], instruction]
    if projected:
        first, after_three = project(first, provider), project(after_three, provider)
    limit = input_tokens(after_three) + context_engine.REQUEST_INPUT_HEADROOM_TOKENS + 20
    actual = input_tokens(first)
    if kind == "window":
        limit += context_engine.SMALL_TASK_MAX_OUTPUT_TOKENS
        error = (f"`inputs` tokens + `max_new_tokens` must be <= {limit}. "
                 f"Given: {actual} `inputs` tokens and 16000 `max_new_tokens`")
    else:
        error = f"`inputs` must have less than {limit} tokens. Given: {actual}"
    provider.outcomes.append(_ContextOverflow(error))

    result = await context_engine._maybe_summarize(
        provider, history, 50_000, 0, False, force=True,
        summary_projector=project if projected else None,
    )

    assert result.mode == "summary" and result.summary_path == "shared"
    assert result.summary_retries == 1 and result.summary_calls == 2
    rejected, accepted = provider.requests
    assert rejected == first
    assert [m.tool_call_id for m in accepted if m.role == "tool"] == [f"read-{i}" for i in range(3, 8)]
    reserved = provider.request_options[1]["max_output_tokens"]
    cost = input_tokens(accepted) + context_engine.REQUEST_INPUT_HEADROOM_TOKENS
    if kind == "window":
        assert context_engine.SMALL_TASK_MAX_OUTPUT_TOKENS <= reserved < 16_000
        assert cost + reserved <= limit
    else:
        assert reserved == 16_000 and cost <= limit


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["input", "window"])
@pytest.mark.parametrize("fits", [True, False])
async def test_final_independent_summary_uses_reported_limit(kind, fits):
    provider = _Summary()
    provider.max_output_tokens = 16_000
    history = _history(rounds=6, size=350)
    history[0] = Message(role="system", content="system rules " * 1600)
    instruction = context_engine._summary_request(provider.max_output_tokens)

    def input_tokens(messages):
        return context_engine._fallback_context_estimate(messages, None, llm=provider)

    # Even after all old tool exchanges have been cut, the independent request
    # is within one safety margin of the limit. Only the shared request still
    # carries the long system prompt.
    independent = [
        Message(role="system", content=context_engine._INDEPENDENT_SUMMARY_SYSTEM),
        Message(role="user", source="runtime", content=context_engine._SUMMARY_TRUNCATION_MARKER),
        *(message for message in history if message.role == "user"),
        Message(role="user", source="runtime", content=instruction + context_engine._SUMMARY_FORMAT_RETRY),
    ]
    limit = input_tokens(independent) + (100 if fits else -100)
    actual = input_tokens([*history, Message(role="user", source="runtime", content=instruction)])
    if kind == "window":
        limit += context_engine.SMALL_TASK_MAX_OUTPUT_TOKENS
        error = (f"`inputs` tokens + `max_new_tokens` must be <= {limit}. "
                 f"Given: {actual} `inputs` tokens and 16000 `max_new_tokens`")
    else:
        error = f"`inputs` must have less than {limit} tokens. Given: {actual}"
    provider.outcomes.append(_ContextOverflow(error))

    result = await context_engine._maybe_summarize(provider, history, 50_000, 0, False, force=True)

    assert result.summary_calls == len(provider.requests) == (2 if fits else 1)
    if fits:
        assert result.mode == "summary" and result.summary_path == "independent"
        sent = provider.requests[-1]
        assert sent[:-1] == independent[:-1]
        assert provider.request_options[-1]["tools"] is None
        reserved = provider.request_options[-1]["max_output_tokens"]
        if kind == "window":
            assert context_engine.SMALL_TASK_MAX_OUTPUT_TOKENS <= reserved < 16_000
            assert input_tokens(sent) + reserved <= limit
        else:
            assert reserved == 16_000 and input_tokens(sent) < limit
    else:
        assert result.mode == "fallback" and result.summary_path == "deterministic"


@pytest.mark.asyncio
async def test_unusable_reported_input_limit_skips_independent_send_and_expires_after_compaction():
    provider = _Summary([_ContextOverflow("maximum input length is 1024 tokens")])
    history = _history()
    first = await context_engine._maybe_summarize(provider, history, 20_000, 0, False, force=True)
    assert first.mode == "fallback" and first.summary_calls == len(provider.requests) == 1

    second = await context_engine._maybe_summarize(provider, history, 20_000, 0, False, force=True)
    assert second.mode == "summary" and second.summary_retries == 0
    assert provider.requests[1][:-1] == history


@pytest.mark.asyncio
async def test_summary_charges_assistant_reply_when_api_only_counted_the_prompt():
    provider = _Summary()
    history = _history(size=100)
    history[-3].usage = TokenUsage(prompt_tokens=2_000)
    instruction = Message(role="user", source="runtime", content=context_engine._summary_request(8_192))
    delta = context_engine._fallback_context_estimate([*history[-3:], instruction], None, llm=provider)
    with pytest.raises(context_engine._SummaryInputBudgetExceeded):
        await context_engine._create_summary(provider, history, 1, input_token_limit=2_000 + delta - 1)
    assert await context_engine._create_summary(provider, history, 1, input_token_limit=2_000 + delta)
    assert provider.requests == [[*history, instruction]]


@pytest.mark.asyncio
async def test_summary_reuses_separately_supplied_counts_for_the_latest_response():
    provider = _Summary()
    history = _history()
    instruction = Message(role="user", source="runtime", content=context_engine._summary_request(8_192))
    # The API total includes the last assistant tool call, while the tool
    # result, current user message and summary instruction came afterwards.
    extra = context_engine._fallback_context_estimate([*history[-2:], instruction], None, llm=provider)
    assert context_engine._estimate_context_from_latest_response(
        history, None, llm=provider, api_total_tokens=2_100, api_prompt_tokens=2_000,
    ) == (2_100 + context_engine._fallback_context_estimate(history[-2:], None, llm=provider), "usage")
    result = await context_engine._maybe_summarize(
        provider, history, 50_000, 2_100, False, api_prompt_tokens=2_000, force=True,
        summary_input_token_limit=2_100 + extra,
    )
    assert not result.head_truncated and provider.requests == [[*history, instruction]]


@pytest.mark.asyncio
async def test_rejected_request_input_supersedes_older_response_usage_for_summary():
    provider = _Summary()
    history = _history(size=100)
    history[-3].usage = TokenUsage(prompt_tokens=100_000, completion_tokens=80)
    local = context_engine._fallback_context_estimate(history, None, llm=provider)
    actual = local * 2
    calibration = context_engine.ContextTokenCalibration()
    calibration.record(provider, actual, local)
    instruction = Message(role="user", source="runtime", content=context_engine._summary_request(8_192))
    limit = actual + 2 * context_engine._fallback_context_estimate([instruction], None, llm=provider)
    outcome = await context_engine._maybe_summarize(
        provider, history, 50_000, 0, False, force=True, calibration=calibration,
        summary_input_token_limit=limit, rejected_request_input=RequestInputMeasurement(actual, local),
    )
    assert outcome.summary_calls == 1 and not outcome.head_truncated
    assert provider.requests == [[*history, instruction]]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["different_route", "unverified_replay"])
async def test_summary_uses_local_estimate_when_api_usage_is_from_an_unknown_or_different_route(case):
    provider = _Summary()
    history = _history()
    usage = TokenUsage(prompt_tokens=100, completion_tokens=20)
    history[-3].usage = usage
    if case == "different_route":
        other = _Summary()
        other.model = "other-model"
        usage._request_snapshot = context_engine.capture_request_usage(history[:-3], len(history) - 3, [], other)
    else:
        usage._request_route_unverified = True
    with pytest.raises(context_engine._SummaryInputBudgetExceeded):
        await context_engine._create_summary(provider, history, 1, input_token_limit=5_000)
    assert not provider.requests


@pytest.mark.asyncio
async def test_summary_local_preflight_trims_whole_rounds_and_notes_unseen_history():
    provider = _Summary()
    history = _history()
    outcome = await context_engine._maybe_summarize(
        provider, history, 20_000, 0, False, force=True, summary_input_token_limit=9_500,
    )
    assert outcome.mode == "summary"
    assert outcome.summary_calls == len(provider.requests) == 1
    assert 1 <= outcome.summary_retries <= 3 and outcome.head_truncated
    request = provider.requests[0]
    assert request[0] is history[0] and request[-2] is history[-1]
    assert request[1].content == context_engine._SUMMARY_TRUNCATION_MARKER
    list(context_engine.tool_message_groups(request))
    assert all(message in request for message in history if message.role == "user")
    assert history[2] not in request and history[3] not in request
    assert "Original request 0" in outcome.messages[1].earlier_user_messages
    summary = next(message for message in outcome.messages if context_engine._is_summary_marker(message))
    assert context_engine._SUMMARY_TRUNCATION_NOTE in summary.content


@pytest.mark.asyncio
@pytest.mark.parametrize("groups_to_trim", [1, 7])
@pytest.mark.parametrize("use_projector", [False, True])
async def test_summary_sends_first_fitting_suffix_of_tool_groups(groups_to_trim, use_projector):
    provider = _Summary()
    provider.max_output_tokens = 2_048
    history = _history(rounds=12, size=100)
    for seq, message in enumerate(history):
        message._surface_seq = seq
    calibration = context_engine.ContextTokenCalibration()
    calibration.record(provider, 3, 2)

    def project(messages, llm):
        # The cost of the overlay changes as tool groups are removed.
        remaining = sum(message.role == "tool" for message in messages)
        return [*messages, Message(role="user", source="runtime", content="overlay" * remaining)]

    marker = Message(role="user", source="runtime", content=context_engine._SUMMARY_TRUNCATION_MARKER)
    instruction = Message(role="user", source="runtime", content=context_engine._summary_request(2_048))
    omitted = [(2 + 3 * i, 3 + 3 * i) for i in range(groups_to_trim)]
    removed = {seq for pair in omitted for seq in pair}
    expected = [history[0], marker, *(m for m in history[1:] if m._surface_seq not in removed), instruction]
    if use_projector:
        expected = project(expected, provider)
    local_input = context_engine._fallback_context_estimate(expected, None, llm=provider)
    provider.context_window = (calibration.provider_tokens(provider, local_input)
                               + context_engine.REQUEST_INPUT_HEADROOM_TOKENS + provider.max_output_tokens)

    result = await context_engine._maybe_summarize(
        provider, history, 50_000, 0, False, force=True, calibration=calibration,
        summary_projector=project if use_projector else None,
    )
    assert provider.requests == [expected]
    assert result.summary_calls == result.summary_retries == 1
    assert result.summary_path == "shared" and result.head_truncated
    assert result.summary_omitted == omitted


@pytest.mark.asyncio
@pytest.mark.parametrize("all_fail", [False, True])
async def test_summary_provider_overflow_is_retried_at_most_three_times(all_fail):
    provider = _Summary([_ContextOverflow("Prompt is too long")] * (5 if all_fail else 3))
    history = _history(rounds=16, size=40)
    outcome = await context_engine._maybe_summarize(provider, history, 20_000, 0, False, force=True)
    assert outcome.summary_retries == (4 if all_fail else 3)
    assert outcome.head_truncated
    assert outcome.summary_calls == len(provider.requests) == (5 if all_fail else 4)
    assert outcome.mode == ("fallback" if all_fail else "summary")
    assert outcome.summary_path == ("deterministic" if all_fail else "shared")
    shared = provider.requests[:4]
    assert [[m.tool_call_id for m in request if m.role == "tool"] for request in shared] == [
        [f"read-{i}" for i in range(first_kept, 16)] for first_kept in range(len(shared))
    ]
    assert all(request[0] is history[0] and request[-2] is history[-1] for request in shared)
    if all_fail:
        assert outcome.messages[-1].runtime_kind == "compaction_notice"
    else:
        assert outcome.messages[1].earlier_user_messages[0] == "Original request 0"


@pytest.mark.asyncio
@pytest.mark.parametrize(("content", "finish"), [
    ("<summary>First detail.\nSecond detail.</summary>", "length"),
    ("Preamble.\n<summary>First detail.\nSecond detail.</summary>\nUnfinished postscript", "max_tokens"),
])
async def test_output_limit_keeps_one_complete_summary_without_retry(content, finish):
    provider = _Summary([(content, finish)])
    result = await context_engine._maybe_summarize(provider, _history(size=10), 20_000, 0, False, force=True)
    assert result.mode == "summary"
    assert result.summary_calls == len(provider.requests) == 1
    assert result.summary_retries == 0
    summary = next(message for message in result.messages if context_engine._is_summary_marker(message))
    assert summary.content.startswith(
        context_engine._SUMMARY_MESSAGE_PREFIX
        + "First detail.\nSecond detail."
        + context_engine._SUMMARY_MESSAGE_SUFFIX
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("finish", ["length", "max_tokens"])
@pytest.mark.parametrize("recover", [True, False])
async def test_incomplete_summary_retries_once_with_bounded_tool_previews(finish, recover):
    partial = ("<summary>incomplete" if finish == "length" else "incomplete</summary>", finish)
    handoff = "Goal and evidence. Verify results."
    provider = _Summary([partial, (f"<summary>{handoff}</summary>", "stop") if recover else partial])
    provider.max_output_tokens = 8_192
    history = _history(rounds=4, size=10)
    body = "start " + "evidence " * 750 + " end"
    history[3].content = body
    image = {"type": "image", "text": "metadata", "source": {"type": "url", "url": "https://example.org/image"}}
    history[6].content = [{"type": "text", "text": body}, image, {"type": "text", "text": "last block"}]
    history[-2].content = body
    original = [m.model_copy(deep=True) for m in history]
    tools = (ToolDefinitionView.from_tool(ReadTool()),)
    result = await context_engine._maybe_summarize(
        provider, history, 50_000, 0, False, force=True, summary_tools=tools,
    )
    assert result.summary_calls == len(provider.requests) == 2
    assert result.summary_retries == 1 and not result.head_truncated
    assert result.summary_path == ("independent" if recover else "deterministic")
    assert result.mode == ("summary" if recover else "fallback")
    first, retry = provider.requests
    assert first[:-1] == original == history
    assert provider.request_options[0]["tools"] == list(tools)
    assert provider.request_options[1]["tools"] is None
    assert retry[0].content == context_engine._INDEPENDENT_SUMMARY_SYSTEM
    assert retry[-2] is history[-1]
    assert "at most 1000 tokens" in retry[-1].content
    assert "cut off at 8192" in retry[-1].content
    assert "incomplete" not in retry[-1].content
    assert [m.tool_call_id for m in retry[:-1]] == [m.tool_call_id for m in history]
    assert retry[9] is history[9]
    for preview in [retry[3].content, retry[6].content[0]["text"]]:
        assert len(preview) <= 2_000 and preview.startswith("start ")
        assert "content omitted" in preview
    assert retry[3].content.endswith(" end")
    assert retry[6].content[1:] == [image, {"type": "text", "text": "last block"}]
    assert sum(len(b["text"]) for b in retry[6].content if b["type"] == "text") == 2_000
    assert all("incomplete" not in str(m.content) for m in result.messages)
    if recover:
        assert result.plan.head.summary_body == handoff
        assert any(m.tool_call_id == "read-3" and m.content == body for m in result.messages)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [
    ("<summary>  </summary>", "length"),
    ("<summary>first</summary><summary>second</summary>", "max_tokens"),
    ("<summary>first</summary><summary>partial", "length"),
    ("wrong envelope", "stop"),
])
async def test_bad_summary_output_retries_by_failure_type_then_uses_independent_request(outcome):
    provider = _Summary([outcome] * 5)
    provider.max_output_tokens = 2_048
    result = await context_engine._maybe_summarize(provider, _history(size=10), 20_000, 0, False, force=True)
    assert result.mode == "fallback" and result.summary_path == "deterministic"
    assert result.summary_retries == 4 and result.summary_calls == len(provider.requests) == 5
    first, *retries, independent = provider.requests
    assert first[-1].content == context_engine._summary_request(2_048)
    for retry in retries:
        assert retry[:-1] == first[:-1]
        assert retry[-1].content.endswith(context_engine._SUMMARY_FORMAT_RETRY)
    assert independent[-1].content.endswith(context_engine._SUMMARY_FORMAT_RETRY)
    assert all(options["max_output_tokens"] == 2_048 for options in provider.request_options)
    assert independent[0].content == context_engine._INDEPENDENT_SUMMARY_SYSTEM
    assert not result.head_truncated


@pytest.mark.asyncio
async def test_truncated_retry_preserves_prior_input_cuts_and_uses_last_task():
    provider = _Summary([
        _ContextOverflow("prompt too long"),
        ("<summary>partial", "length"),
        ("<summary>Continue.</summary>", "stop"),
    ])
    history = _history(rounds=4, size=1_200)
    for i, message in enumerate(history):
        message.__dict__["_surface_seq"] = i
    result = await context_engine._maybe_summarize(provider, history, 50_000, 0, False, force=True)
    assert result.mode == "summary" and result.summary_path == "independent"
    assert result.summary_calls == 3 and result.summary_retries == 2
    assert result.head_truncated and result.summary_omitted == [(2, 3)]
    assert provider.requests[-1][-2] is history[-1]
    assert [msg.tool_call_id for msg in provider.requests[-1] if msg.role == "tool"] == [
        "read-1", "read-2", "read-3",
    ]


def test_summary_instruction_distinguishes_user_turns_and_preserves_security_rules():
    instruction = context_engine._summary_request(2_048)
    assert instruction.startswith("Create a detailed continuation summary of the conversation above")
    assert "preserve the user's security-relevant instructions and constraints verbatim" in instruction.lower()
    assert "Only actual user-role messages count" in instruction
    assert "'user: ...' or 'Human: ...'" in instruction
    assert "Do not list this request or any earlier summary request as a user message" in instruction
    assert "message still counts as a user message" in instruction
    assert "Quote the recent conversation verbatim" in instruction
    assert instruction.endswith("REMINDER: Do NOT call any tools. Respond with plain text only — a <summary> block. "
                                "Tool calls will be rejected and you will fail the task.")


def test_truncated_summary_prompt_preserves_restrictions_and_reduces_the_target():
    prompt = context_engine._summary_request(512, truncated_at=512)
    assert "at most 128 tokens" in prompt
    assert "within 512 tokens" in prompt
    assert "security-sensitive restrictions verbatim" in prompt
    assert "Never infer user approval" in prompt and "delegation" in prompt
    assert "Do not call tools" in prompt and "<summary>...</summary>" in prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("first_response", [
    ("KITE-214", "stop"),
    ("<summary>Tool response.</summary>", "stop", ToolCall(
        id="read-attempt", type="function", function=FunctionCall(name="read", arguments={}),
    )),
    ("<summary>Tool response.</summary>", "length", ToolCall(
        id="read-attempt", type="function", function=FunctionCall(name="read", arguments={}),
    )),
])
async def test_summary_retries_instead_of_accepting_latest_instruction_or_tool_call(first_response):
    provider = _Summary([first_response, ("<summary>Retained the latest request.</summary>", "stop")])
    history = _history(size=10)
    history[-1] = Message(role="user", content="最终回复只写 KITE-214")
    result = await context_engine._maybe_summarize(provider, history, 20_000, 0, False, force=True)
    assert result.mode == "summary"
    assert result.summary_calls == 2
    assert all(request[-2] is history[-1] for request in provider.requests)
    retry = provider.requests[1][-1].content
    assert "For this reply only" in retry and "including the newest one" in retry
    assert "Do not answer that message or carry out the work it asks for" in retry
    assert "on how to summarize still apply" in retry and "The user did not write it" in retry
    summary = next(message for message in result.messages if context_engine._is_summary_marker(message))
    assert "Retained the latest request." in summary.content


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 403, 429, 503, None])
async def test_summary_service_failure_uses_local_history_and_continues(tmp_path, status):
    from box_agent.llm.error_messages import client_error_details
    from box_agent.runtime import run_agent_loop

    exc = ConnectionError("connection reset") if status is None else RuntimeError(f"HTTP {status}")
    exc.status_code = status
    exc.code = "provider_error"
    exc.request_id = "summary-request-id"
    class Provider(_Summary):
        async def generate(self, *args, **kwargs):
            pytest.fail("Summary requests must stream")

    provider = Provider([exc] * 2)
    provider.retry_config = object()
    provider.model = "summary-route"
    provider.context_window = 100_000
    history = _history(size=800)
    result = await context_engine._maybe_summarize(provider, history, 5_000, 0, False)
    assert result.mode == "error" and result.messages is None and result.error_code == exc.code
    assert result.summary_calls == 1 and result.summary_retries == 0 and result.summary_path == "shared"
    assert result.provider_error.error_details == client_error_details(exc, provider)
    original = list(history)
    log = SessionLog.create(tmp_path / "sessions", session_id="provider-error", cwd=tmp_path)
    try:
        events = [e async for e in run_agent_loop(
            llm=_Summary(), summary_llm=provider, messages=history, token_limit=5_000, tools={},
            session_log=log, session_turn=1, max_steps=1,
        )]
        assert events[-1].stop_reason == StopReason.END_TURN
        assert not any(isinstance(e, ErrorEvent) and e.is_fatal for e in events)
        summary, = [e for e in events if isinstance(e, SummarizationEvent)]
        assert summary.mode == "fallback" and summary.summary_calls == 1
        assert len(provider.requests) == 2
        start, end = [e for e in log.events if e["type"].startswith("compaction/")]
        assert log.replay(through_seq=start["seq"]).messages == original[1:]
        assert end["data"]["mode"] == "fallback"
        assert any(m.content == "Current task" for m in history)
        assert log.replay().messages == history[1:]
    finally:
        log.close()


@pytest.mark.asyncio
async def test_summary_caps_calls_and_keeps_the_resolved_model_for_every_layer():
    class ReadTool(Tool):
        name = "read_report"
        description = "Read the report."
        parameters = {"type": "object"}

        async def execute(self):
            pytest.fail("Compaction never executes tools")

    capped = _Summary([
        *[_ContextOverflow("Prompt is too long")] * 3,
        ("KITE-214", "stop"),
    ])
    capped.model = "fixed-summary-model"
    capped.max_output_tokens = 20_000

    class ResolvedSummary(_Summary):
        model = capped.model
        max_output_tokens = 20_000
        clones = 0

        def for_model(self, model, *, max_output_tokens):
            assert model == self.model and max_output_tokens == self.max_output_tokens
            self.clones += 1
            return capped

    main = _Summary()
    resolved = ResolvedSummary()
    tools = (ToolDefinitionView.from_tool(ReadTool()),)
    history = _history(rounds=16, size=40)
    result = await context_engine._maybe_summarize(
        main, history, 20_000, 0, False, force=True, summary_llm=resolved, summary_tools=tools,
    )
    assert resolved.clones == 1 and main.requests == resolved.requests == []
    assert result.mode == "summary" and result.summary_path == "independent"
    assert result.summary_calls == len(capped.requests) == 5
    assert result.summary_retries == 4 and result.head_truncated
    assert all(request[0] is history[0] for request in capped.requests[:-1])
    assert all(options["tools"] == list(tools) for options in capped.request_options[:-1])
    assert resolved.max_output_tokens == 20_000
    assert all(options["max_output_tokens"] == resolved.max_output_tokens for options in capped.request_options)
    assert all("within 20000 tokens, including the closing </summary> tag" in request[-1].content
               for request in capped.requests)
    independent = capped.requests[-1]
    assert [message.content for message in independent if message.role == "system"] == [
        "You are a helpful AI assistant tasked with summarizing conversations.",
    ]
    assert independent[1:-1] == capped.requests[-2][1:-1]
    assert capped.request_options[-1]["tools"] is None


class _ReactiveProvider:
    model = "reactive-model"
    provider = "openai"
    max_output_tokens = 1_000

    def __init__(self, rejected, *, partial=False, tool_call=None):
        self.rejected = rejected
        self.partial = partial
        self.tool_call = tool_call
        self.summary_provider = _Summary()
        self.main_requests = []

    async def generate_stream(self, messages, *, call_kind="", **kwargs):
        if call_kind == "context_summary":
            async for chunk in self.summary_provider.generate_stream(messages):
                yield chunk
            return
        self.main_requests.append(messages)
        if self.tool_call is not None and len(self.main_requests) == 1:
            yield StreamEvent(type="finish", finish_reason="tool_calls", tool_calls=[self.tool_call])
            return
        if self.rejected:
            self.rejected -= 1
            if self.partial:
                yield StreamEvent(type="text", delta="Partial model output")
            raise _ContextOverflow(
                "This model's maximum context length is 12000 tokens. However, your messages resulted in 13000 tokens."
            )
        yield StreamEvent(type="text", delta="Completed answer.")
        yield StreamEvent(type="finish", finish_reason="stop",
                          usage=TokenUsage(prompt_tokens=1500, completion_tokens=10, total_tokens=1510))


def _agent(tmp_path, provider, *, tools=(), token_limit=12_000, **kwargs):
    return Agent(llm_client=provider, system_prompt="System prompt.", tools=list(tools),
                 workspace_dir=str(tmp_path), token_limit=token_limit,
                 deferred_mcp_loading_enabled=False, **kwargs)


@pytest.mark.asyncio
async def test_main_overflow_and_summary_outage_continue_in_the_same_step(tmp_path):
    provider = _ReactiveProvider(1)
    provider.summary_provider = _Summary([ConnectionError("summary unavailable")])
    agent = _agent(tmp_path, provider, max_steps=1)
    agent.messages.extend(_history(rounds=9, size=100)[1:])
    events = [event async for event in agent.run_events()]
    assert events[-1].stop_reason == StopReason.END_TURN
    assert len(provider.main_requests) == 2
    assert len(provider.summary_provider.requests) == 1
    assert [e.mode for e in events if isinstance(e, SummarizationEvent)] == ["fallback"]
    assert sum(isinstance(e, StepStart) for e in events) == 1
    assert any(m.content == "Current task" for m in provider.main_requests[-1])


@pytest.mark.asyncio
@pytest.mark.parametrize("rejected, partial, calls", [(2, False, 3), (3, False, 3), (1, True, 1)])
async def test_reactive_reprojects_in_same_step_and_never_retries_output(tmp_path, rejected, partial, calls):
    log = SessionLog.create(tmp_path / "sessions", session_id="reactive", cwd=tmp_path)
    provider = _ReactiveProvider(rejected, partial=partial)
    agent = _agent(tmp_path, provider, max_steps=1, session_log=log)
    try:
        # Leave enough removable history for two progressively smaller targets.
        agent.messages.extend(_history(rounds=9, size=100)[1:])
        events = [event async for event in agent.run_events()]
        assert len(provider.main_requests) == calls
        assert sum(isinstance(event, StepStart) for event in events) == 1
        stop = next(event for event in events if isinstance(event, DoneEvent))
        traced = [json.loads(line) for line in log.path.read_text(encoding="utf-8").splitlines()]
        accepted = [entry for entry in traced if entry.get("type") == "assistant/message"
                    and "modelRound" in entry["data"]]
        compactions = [entry for entry in traced if entry.get("type") == "compaction/end"]
        if not partial:
            assert len(compactions) == 2
            assert all("summaryRetries" in entry["data"] and "headTruncated" in entry["data"]
                       for entry in compactions)
            # Catalog size determines whether the independent retry fits.
            # In either case the submitted history must fit the learned budget.
            summaries = [event for event in events if isinstance(event, SummarizationEvent)]
            assert [entry["data"]["summaryPath"] for entry in compactions] == [e.summary_path for e in summaries]
            # The second cut may retain fixed input above the proactive target.
            assert summaries[0].estimated_after <= 8_800
            assert all(e.token_limit == 8_800 for e in summaries)
            assert all(e.estimated_after + provider.max_output_tokens
                       + context_engine.REQUEST_INPUT_HEADROOM_TOKENS <= 12_000 for e in summaries)
            assert summaries[0].summary_path == "shared"
            assert summaries[1].summary_path in {"independent", "deterministic"}
            first, *independent = provider.summary_provider.requests
            assert first[0].content == provider.main_requests[0][0].content
            assert len(independent) <= 1
            if independent:
                assert independent[0][0].content == context_engine._INDEPENDENT_SUMMARY_SYSTEM
            else:
                assert summaries[1].mode == "fallback" and summaries[1].summary_calls == 0
            assert all(any(m.content == "Current task" or "Current task" in (m.earlier_user_messages or ())
                           for m in request) for request in provider.main_requests)
            assert len(provider.main_requests[1]) < len(provider.main_requests[0])
        else:
            assert not compactions
            assert any(isinstance(event, ContentEvent) and event.content == "Partial model output" for event in events)
        if rejected < 3 and not partial:
            assert stop.stop_reason == StopReason.END_TURN
            assert len(accepted) == 1
            assert accepted[0]["data"]["message"]["content"] == "Completed answer."
        else:
            assert stop.stop_reason == StopReason.ERROR
            error = next(event for event in events if isinstance(event, ErrorEvent) and event.is_fatal)
            assert error.error_code == "CONTEXT_INPUT_BUDGET_EXCEEDED"
            assert error.error_details["reactiveCompactionAttempts"] == (0 if partial else 2)
            assert len(accepted) == int(partial)
    finally:
        log.close()


@pytest.mark.asyncio
async def test_reactive_retries_do_not_execute_the_previous_tool_again(tmp_path):
    class CountedTool(Tool):
        name = "counted"
        description = "Count invocations."
        parameters = {"type": "object", "properties": {}}
        calls = 0

        async def execute(self, **kwargs):
            self.calls += 1
            return ToolResult(success=True, content="Recorded result.")

    call = ToolCall(id="once", type="function", function=FunctionCall(name="counted", arguments={}))
    provider = _ReactiveProvider(1, tool_call=call)
    tool = CountedTool()
    agent = _agent(tmp_path, provider, tools=[tool], max_steps=2)
    # Leave enough old history to remove while retaining the latest tool result.
    agent.messages.extend(_history(rounds=7, size=250)[1:])
    events = [event async for event in agent.run_events()]
    assert tool.calls == 1
    assert len(provider.main_requests) == 3
    assert [event.step for event in events if isinstance(event, StepStart)] == [1, 2]
    assert [message.tool_call_id for message in agent.messages if message.role == "tool"].count("once") == 1


@pytest.mark.asyncio
async def test_cancelling_a_reactive_summary_keeps_the_uncompacted_surface(tmp_path):
    cancelled = asyncio.Event()

    class CancellingSummary(_Summary):
        async def generate_stream(self, messages, **kwargs):
            async for event in super().generate_stream(messages, **kwargs):
                if event.type == "finish":
                    cancelled.set()
                yield event

    provider = _ReactiveProvider(1)
    provider.summary_provider = CancellingSummary()
    log = SessionLog.create(tmp_path / "sessions", session_id="cancel-reactive", cwd=tmp_path)
    agent = _agent(tmp_path, provider, max_steps=1, session_log=log)
    agent.cancel_event = cancelled
    original = _history(size=40)[1:]
    agent.messages.extend(original)
    try:
        events = [event async for event in agent.run_events()]
        assert len(provider.main_requests) == 1
        assert any(isinstance(event, DoneEvent) and event.stop_reason == StopReason.CANCELLED for event in events)
        assert not any(isinstance(event, SummarizationEvent) for event in events)
        # The request already delivered its catalog before the reactive summary started.
        catalog, = [m for m in provider.main_requests[0] if m.name == "tool_descriptions"]
        assert catalog.role == "user" and catalog.source == "runtime"
        assert catalog.model_content().startswith("<system-reminder>\n<available_deferred_tools>\n")
        assert log.replay().messages == [*original, catalog]
    finally:
        log.close()


def test_same_step_compactions_do_not_count_as_rapid_refills():
    state = ContextCompactionState(step=1)
    for _ in range(3):
        state.record()
    assert state.rapid_refills == 0
    state.step += 2
    assert state.refilled_rapidly and state.rapid_refills < 2
    state.record()
    assert state.rapid_refills == 1
    assert not state.refilled_rapidly


@pytest.mark.asyncio
async def test_fallback_keeps_the_latest_complete_group_and_omits_large_older_output():
    history = _history(rounds=3, size=20)
    history[-5].content = "large result" * 20_000
    result = await context_engine._maybe_summarize(
        _Summary([("bad format", "stop")] * 5), history, 30_000, 0, False, force=True,
    )
    assert result.mode == "fallback"
    assert result.messages[1].compaction_node == "fallback_head"
    assert result.messages[2:-1] == history[-4:]
    assert result.messages[-1].runtime_kind == "compaction_notice"
    assert not any(context_engine._is_summary_marker(m) for m in result.messages)


@pytest.mark.asyncio
@pytest.mark.parametrize("summary_fails", [False, True])
async def test_fourth_compaction_skips_summary_only_for_rapid_refills(tmp_path, summary_fails):
    provider = _ReactiveProvider(0)
    if summary_fails:
        provider.summary_provider.outcomes = [("malformed", "stop")] * 12
    agent = _agent(tmp_path, provider, token_limit=20_000, max_steps=1)
    outcomes = []
    for turn in range(4):
        if summary_fails and turn:
            # Give each failed compaction more than three steps to refill.
            for step in range(3):
                agent.add_user_message(f"Small request {turn}-{step}")
                _ = [event async for event in agent.run_events()]
        agent.messages.extend([
            Message(role="assistant", content="材料" * 24_000),
            Message(role="user", content=f"Continue turn {turn}"),
        ])
        outcomes.append([event async for event in agent.run_events()])

    assert len(provider.summary_provider.requests) == sum(
        e.summary_calls for events in outcomes for e in events if isinstance(e, SummarizationEvent)
    )
    if summary_fails:
        assert [e.mode for events in outcomes for e in events if isinstance(e, SummarizationEvent)] == [
            "fallback", "fallback", "fallback", "summary",
        ]
        assert len(provider.summary_provider.requests) == 13
        assert not any(isinstance(event, ErrorEvent) and event.is_fatal for event in outcomes[-1])
    else:
        summary, = [e for e in outcomes[-1] if isinstance(e, SummarizationEvent)]
        assert summary.mode == "fallback" and summary.summary_calls == 0
        assert outcomes[-1][-1].stop_reason == StopReason.END_TURN
        assert len(provider.main_requests) == 4


@pytest.mark.parametrize("ratio", [1.0, 1.4])
@pytest.mark.parametrize(("overflow", "reserves_output"), [
    # An input-only ceiling never charges the output budget.
    ("maximum input length is 12000 tokens", False),
    ("Range of input length should be [1, 12000]", False),
    # A total window charges input together with the output reserve.
    ("This model's maximum context length is 12000 tokens. However, your messages resulted in 13000 tokens.", True),
])
async def test_each_successful_request_gets_a_new_reactive_budget_in_provider_units(ratio, overflow, reserves_output):
    from box_agent.context_input import DefaultContextEngine
    from box_agent.runtime import run_agent_loop

    class Echo(Tool):
        name = "echo"
        description = "Echo a receipt."
        parameters = {"type": "object", "properties": {}}

        async def execute(self, **kwargs):
            return ToolResult(success=True, content="receipt")

    class Provider(_Summary):
        main_calls = 0
        max_output_tokens = 1_000

        async def generate_stream(self, messages, *, call_kind="", **kwargs):
            if call_kind == "context_summary":
                async for chunk in super().generate_stream(messages, **kwargs):
                    yield chunk
                return
            self.main_calls += 1
            if self.main_calls % 2:
                raise _ContextOverflow(overflow)
            if self.main_calls < 6:
                call = ToolCall(id=f"echo-{self.main_calls}", type="function",
                                function=FunctionCall(name="echo", arguments={"value": self.main_calls}))
                yield StreamEvent(type="finish", finish_reason="tool_calls", tool_calls=[call])
            else:
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="finish", finish_reason="stop")

    class Context(DefaultContextEngine):
        def prepare_request(self, messages, **kwargs):
            limits.append(kwargs["token_limit"])
            return super().prepare_request(messages, **kwargs)

    llm = Provider()
    limits = []
    context = Context(llm=llm)
    context.token_calibration.record(llm, int(ratio * 100), 100)
    events = [event async for event in run_agent_loop(
        llm=llm, messages=_history(rounds=7, size=40), tools={"echo": Echo()},
        max_steps=3, token_limit=20_000, context_engine=context,
    )]
    assert events[-1].stop_reason == StopReason.END_TURN, events[-1].final_content
    assert llm.main_calls == 6
    # Only the total-window fixture reports an actual input count. Repeating
    # 13,000 against shrinking requests prices even the first summary over
    # budget. The last proactive fallback is skipped because the complete
    # tool follow-up still fits the safe send limit.
    compactions = [event for event in events if isinstance(event, SummarizationEvent)]
    expected_modes = ["fallback"] * 3 if reserves_output else ["summary"] * 3
    assert [event.mode for event in compactions] == expected_modes
    assert len(llm.requests) == expected_modes.count("summary")
    # Tool follow-ups use the proactive target. After compaction the full
    # projection may spend headroom, subject to a bounded output override.
    cap = 12_000 - context_engine.REQUEST_INPUT_HEADROOM_TOKENS
    if reserves_output:
        assert limits == [20_000, cap - 1, 8_800, cap - 1, 8_800, cap - 1, cap - 1], limits
        assert all(event.token_limit == 8_800 for event in compactions)
    else:
        assert limits == [20_000] + [cap] * 5


async def test_third_summary_request_still_contains_the_fact_from_the_first_summary():
    fact = "KITE-3519"
    history = _history(size=15)
    for cycle in range(3):
        provider = _Summary([*([_ContextOverflow("prompt too long")] if cycle else []),
                             (f"<summary>Preserve {fact}</summary>", "stop")])
        result = await context_engine._maybe_summarize(provider, history, 20_000, 0, False, force=True)
        assert result.mode == "summary"
        for request in provider.requests:
            assert any(fact in str(message.content) for message in request) == bool(cycle)
        history = [*result.messages, *_history(rounds=7, size=10)[1:]]


async def _fallback(history, *, log=None, limit=65_536, llm=None):
    provider = llm or _Summary()
    provider.outcomes = [("malformed", "stop")] * 5
    return await context_engine._maybe_summarize(
        provider, history, limit, 0, False, force=True, session_log=log,
    )


async def test_fallback_embeds_legacy_summary_and_repeated_notices_keep_structured_omissions(tmp_path):
    system = Message(role="system", content="system")
    log = SessionLog.create(tmp_path, session_id="notice", cwd=tmp_path)
    try:
        summary = Message(role="user", source="runtime", content=context_engine._SUMMARY_MESSAGE_PREFIX + "KITE-92")
        dropped = Message(role="user", content="obsolete")
        work = _history(rounds=1, size=10)[2:4]
        history = [system, dropped, summary, *work]
        log.append_unlogged_messages(history[1:], turn=1, step=1)
        log.flush()
        seq = log.surface_message_sequence(history[1:], dropped)
        first = await _fallback(history, log=log)
        assert first.mode == "fallback" and first.messages[2:-1] == work
        assert first.plan.cut_seq == work[0]._surface_seq
        assert first.plan.head.content.endswith(summary.content)
        assert first.plan.head.omitted_ranges == [(seq, seq)]
        notice = first.messages[-1]
        assert notice.runtime_kind == "compaction_notice" and notice.source == "runtime"
        assert f"seq ranges: {seq}." in notice.content and str(log.path) in notice.content
        assert "Only if continuing the current task requires" in notice.content
        assert notice.model_content().startswith("[Host runtime reference source=runtime kind=compaction_notice]")
        # Even a notice rendered in another language must carry the same omissions forward.
        notice.content = "Omitted session log seq ranges: 999999."
        first.plan.head.content = "Localized fallback head"
        log.commit_compaction(first.plan, turn=1, step=2)
        log.flush()
        request = Message(role="user", content="newest task")
        tail = Message(role="assistant", content="work after the latest request")
        second_history = [system, *log.replay().messages, request, tail]
        log.append_unlogged_messages(second_history[1:], turn=2, step=1)
        log.flush()
        second = await _fallback(second_history, log=log)
        assert second.messages[2:-1] == [request, tail]
        assert second.plan.cut_seq == request._surface_seq
        assert second.messages[-1].content.count("could not generate a summary") == 1
        assert any(lo <= seq <= hi for lo, hi in second.plan.head.omitted_ranges)
        assert second.messages[-1].omitted_ranges == second.plan.head.omitted_ranges
        assert "999999" not in second.messages[-1].content
        assert not context_engine._is_real_user_message(second.messages[-1])
    finally:
        log.close()


async def test_fallback_cannot_retain_rounds_before_previous_compaction_appends(tmp_path):
    system = Message(role="system", content="system")
    primary = Message(role="user", content="Continue")
    original = Message(role="user", content="Read diagram", input_facts={
        "context": {"files": [{"name": "diagram.png", "path": "/ws/diagram.png", "mimeType": "image/png"}]},
    })
    old_round = _history(rounds=1, size=10)[2:4]
    state = Message(role="user", source="runtime", compaction_node="appended", content="previous state")
    with closing(SessionLog.create(tmp_path, session_id="fallback-cut", cwd=tmp_path)) as log:
        log.append_unlogged_messages([original, *old_round, state, primary], turn=1, step=1)
        history = [system, *log.replay().messages]
        result = await _fallback(history, log=log, llm=_FallbackCounter())
        assert result.plan.cut_seq == primary._surface_seq
        assert result.plan.head.content.endswith(
            "Read diagram\nAttachments: image diagram.png → /ws/diagram.png (re-open with inspect_images if needed)"
        )
        assert result.plan.head.omitted_ranges == [(old_round[0]._surface_seq, state._surface_seq)]
        assert result.messages[2:-1] == [primary]
        log.commit_compaction(result.plan, turn=1, step=2)
        log.flush()
        assert log.replay().messages[1]._surface_seq == primary._surface_seq


async def test_fallback_reuses_structured_summary_and_user_after_both_cross_the_cut(tmp_path):
    system = Message(role="system", content="system")
    user = Message(role="user", content="Latest original")
    state = Message(role="user", source="runtime", compaction_node="appended", content="previous state")
    with closing(SessionLog.create(tmp_path, session_id="mixed-anchor", cwd=tmp_path)) as log:
        hint = context_engine._session_log_hint(log, None)
        summary = context_engine._summary_with_users("BODY", ["hidden", "visible"], [], True, hint)
        # The renderer must use the stored body and visibility, even if an old
        # client changed how it presented that information.
        summary.content = "stale translated rendering"
        log.append_unlogged_messages([summary, user, state], turn=1, step=1)
        history = [system, *log.replay().messages]
        first = await _fallback(history, log=log, llm=_FallbackCounter())
        assert first.plan.head.fallback_user_count == 1
        assert first.plan.head.earlier_user_messages == ["hidden", "visible", user.content]
        assert first.plan.head.content.endswith(user.content)
        assert "BODY" in first.plan.head.content and "2. visible" in first.plan.head.content
        assert "hidden" not in first.plan.head.content and "stale" not in first.plan.head.content
        log.commit_compaction(first.plan, turn=1, step=2)
        log.flush()
        second = await _fallback([system, *log.replay().messages], log=log, llm=_FallbackCounter())
        assert second.plan.head.content == first.plan.head.content
        assert second.plan.head.omitted_ranges == first.plan.head.omitted_ranges


@pytest.mark.parametrize("over", [0, 1])
async def test_fallback_takes_a_contiguous_suffix_at_exactly_12000_local_tokens(over):
    class Counter(_Summary):
        estimate_text_tokens = staticmethod(len)

    llm = Counter()
    anchor = Message(role="user", content="task")
    old = Message(role="assistant", content="skip")
    call = _history(rounds=1, size=0)[2:4]
    call[1].content = "x" * (12_000 - context_engine._fallback_context_estimate(call, None, llm=llm) + over)
    history = [Message(role="system", content="system"), anchor, old, *call]
    outcome = await _fallback(history, llm=llm)
    assert outcome.plan.head.earlier_user_messages == [anchor.content]
    assert outcome.messages[2:-1] == ([] if over else call)
    assert outcome.plan.cut_index == (len(history) if over else 3)
    assert "session.jsonl" not in outcome.messages[-1].content and "query_jsonl" not in outcome.messages[-1].content


async def test_fallback_drops_interactions_then_older_archived_users_and_preserves_latest():
    latest = "KEEP\n" + "汉" * 3_000
    history = [Message(role="system", content="system"), Message(role="user", content="old-" * 1200),
               Message(role="user", content=latest), *(Message(role="assistant", content=f"step {i}") for i in range(7))]
    compacted = await context_engine._maybe_summarize(_Summary(), history, 50_000, 0, False, force=True)
    full = await _fallback(compacted.messages, limit=1)
    assert full.blocked
    assert full.degradation["droppedRounds"] == 5 and full.degradation["droppedEarlierUsers"] == 1
    assert "old-old-" not in full.messages[1].content
    assert "Retained evidence." in full.messages[1].content and latest in full.messages[1].content
    assert full.messages[-1].runtime_kind == "compaction_notice"


async def test_fallback_embeds_a_leading_anchor_to_make_a_nonempty_replace_without_a_notice():
    history = _history(rounds=1, size=10)
    outcome = await _fallback(history)
    assert outcome.mode == "fallback"
    assert outcome.plan.cut_index == 2 and outcome.plan.head.earlier_user_messages == [history[1].content]
    assert outcome.messages[2:] == history[2:] and not outcome.plan.appends


async def test_fallback_reports_omission_without_directing_an_unbounded_log_search(tmp_path):
    from contextlib import closing

    history = _history(rounds=4, size=10)
    with closing(SessionLog.create(tmp_path, session_id="unmapped", cwd=tmp_path)) as log:
        outcome = await _fallback(history, log=log)
        notice = outcome.messages[-1]
        assert notice.runtime_kind == "compaction_notice" and "omitted from context" in notice.content
        assert str(log.path) not in notice.content and "query_jsonl" not in notice.content


class _FallbackCounter(_Summary):
    context_window = 65_536
    estimate_text_tokens = staticmethod(len)


@pytest.mark.parametrize("previous_is_summary", [True, False], ids=["summary", "user"])
async def test_fallback_keeps_a_large_previous_anchor_outside_the_interaction_allowance(tmp_path, previous_is_summary):
    llm = _FallbackCounter()
    if previous_is_summary:
        previous = context_engine._summary_with_users("S" * 6_000, ["U" * 9_000], [], True, "")
    else:
        previous = Message(role="user", content="P" * 13_000)
    system = Message(role="system", content="system")
    primary = Message(role="user", content="继续")
    work_history = _history(rounds=3, size=0)
    old, middle, recent = (work_history[start:start + 2] for start in (2, 5, 8))
    for group, size in zip((old, middle, recent), (2_000, 5_000, 6_000)):
        group[-1].content = "X" * size
    history = [system, previous, *old, *middle, *recent, primary]
    assert context_engine._fallback_context_estimate([previous], None, llm=llm) > 12_000
    assert context_engine._fallback_context_estimate([*middle, *recent], None, llm=llm) <= 12_000
    with closing(SessionLog.create(tmp_path, session_id="previous-anchor", cwd=tmp_path)) as log:
        log.append_unlogged_messages(history[1:], turn=1, step=1)
        log.flush()
        first, last = (log.surface_message_sequence(history[1:], message) for message in old)
        result = await _fallback(history, llm=llm, log=log)
        assert result.mode == "fallback" and result.degradation is None
        assert result.messages[2:-1] == [*middle, *recent, primary]
        assert previous.content in result.plan.head.content
        assert result.plan.cut_seq == middle[0]._surface_seq
        notice = result.messages[-1]
        assert notice.runtime_kind == "compaction_notice"
        assert f"seq ranges: {first}-{last}." in notice.content and str(log.path) in notice.content


def _expected_fallback_head(embedded_text):
    content = "Earlier conversation context was omitted."
    if embedded_text is not None:
        content += "\n\n" + embedded_text
    return Message(role="user", source="runtime", content=content)


async def test_fallback_drops_previous_summary_users_in_order_before_dropping_its_body(tmp_path):
    llm = _FallbackCounter()
    system = Message(role="system", content="system")
    primary = Message(role="user", content="继续")
    older = Message(role="assistant", content="A" * 4_000)
    newer = Message(role="assistant", content="B" * 6_000)
    texts = ["early original " * 200, "latest original " * 250]
    body = "summary fact " * 450
    with closing(SessionLog.create(tmp_path, session_id="previous-summary", cwd=tmp_path)) as log:
        hint = context_engine._session_log_hint(log, None)
        entries = context_engine._earlier_user_entries(texts[:-1], len, 10_000)
        previous = context_engine._summary_with_users(body, texts, entries, True, hint)
        latest_only = context_engine._summary_with_users(body, texts, [], True, hint)
        body_only = context_engine._summary_with_users(body, [], [], False, hint)
        history = [system, previous, older, newer, primary]
        log.append_unlogged_messages(history[1:], turn=1, step=1)
        log.flush()
        anchor_seq, old_seq, new_seq, _ = log.surface_sequences(history[1:])
        cases = [
            ([previous, newer], (old_seq, old_seq), 1, 0),
            ([previous], (old_seq, new_seq), 2, 0),
            ([latest_only], (anchor_seq, new_seq), 2, 1),
            ([body_only], (anchor_seq, new_seq), 2, 2),
            ([], (anchor_seq, new_seq), 2, 2),
        ]
        for retained, omitted, dropped_rounds, dropped_users in cases:
            notice = context_engine._omission_notice([omitted], log.path)
            expected_head = _expected_fallback_head(retained[0].content if retained else None)
            expected = [system, expected_head, *retained[1:], primary, notice]
            limit = context_engine._fallback_context_estimate(expected, None, llm=llm)
            result = await _fallback(history, llm=llm, log=log, limit=limit)
            assert result.mode == "fallback"
            assert [message.content for message in result.messages] == [message.content for message in expected]
            assert result.messages[-2] is primary
            assert result.degradation == {
                "droppedRounds": dropped_rounds, "droppedEarlierUsers": dropped_users,
                "droppedSkillBodies": 0, "droppedRuntimeState": [],
            }
            if retained:
                assert result.messages[1].earlier_user_messages == texts


async def test_persistent_summary_outage_retains_constraints_without_assistant_echo():
    llm = _FallbackCounter()
    history = [Message(role="system", content="system")]
    for index in range(6):
        history.append(Message(role="user", content=f"goal-{index} " + "x" * 14_000 + f" limit-{index}"))
        result = await _fallback(history, llm=llm, limit=19_000)
        assert result.mode == "fallback"
        assert result.estimated_after <= 19_000
        visible = "\n".join(m.content for m in result.messages)
        for prior in range(index + 1):
            assert f"goal-{prior} " in visible and f" limit-{prior}" in visible
        history = [*result.messages, Message(role="assistant", content="ACK")]


async def test_fallback_drops_previous_real_user_as_a_whole_after_interactions():
    llm = _FallbackCounter()
    system = Message(role="system", content="system")
    previous = Message(role="user", content="P" * 13_000)
    work = Message(role="assistant", content="W" * 6_000)
    primary = Message(role="user", content="继续")
    history = [system, previous, work, primary]
    notice = context_engine._omission_notice([], None)
    for kept, dropped_users in (([previous], 0), ([], 1)):
        expected_head = _expected_fallback_head(kept[0].content if kept else None)
        expected = [system, expected_head, primary, notice]
        limit = context_engine._fallback_context_estimate(expected, None, llm=llm)
        result = await _fallback(history, llm=llm, limit=limit)
        assert result.mode == "fallback"
        assert [m.content for m in result.messages] == [m.content for m in expected]
        assert result.messages[-2] is primary
        assert result.degradation == {
            "droppedRounds": 1, "droppedEarlierUsers": dropped_users,
            "droppedSkillBodies": 0, "droppedRuntimeState": [],
        }


async def test_fallback_commits_one_prefix_replace_and_only_appends_a_notice_on_omission(tmp_path):
    from box_agent.runtime import run_agent_loop

    class Provider(_Summary):
        context_window = 80_000
        max_output_tokens = 1_000

        async def generate_stream(self, messages, *, call_kind="", **kwargs):
            if call_kind == "context_summary":
                yield StreamEvent(type="text", delta="bad format")
            else:
                yield StreamEvent(type="text", delta="resumed")
            yield StreamEvent(type="finish", finish_reason="stop")

    for omit in (False, True):
        sid = f"fallback-{omit}"
        log = SessionLog.create(tmp_path, session_id=sid, cwd=tmp_path)
        history = _history(rounds=2 if omit else 1, size=10)
        history[-3].usage = TokenUsage(total_tokens=15_000)
        events = [e async for e in run_agent_loop(
            llm=Provider(), tools={}, messages=history, token_limit=10_000, session_log=log, session_turn=1, max_steps=1,
        )]
        assert events[-1].stop_reason == StopReason.END_TURN
        log.close()
        with closing(SessionLog.open(tmp_path, session_id=sid, cwd=tmp_path)) as reopened:
            events = reopened.events
            start = next(i for i, event in enumerate(events) if event["type"] == "compaction/start")
            stop = next(i for i, event in enumerate(events) if event["type"] == "compaction/end")
            changes = events[start + 1:stop]
            assert [event["type"] for event in changes] == ["user/message"] * (1 + int(omit))
            assert changes[0]["data"]["compaction_node"] == "fallback_head"
            assert changes[0]["surfaceOp"]["op"] == "replace"
            if omit:
                assert changes[-1]["data"]["runtime_kind"] == "compaction_notice"
                assert changes[-1]["surfaceOp"] == "append"
            assert events[stop]["data"]["mode"] == "fallback"
            assert events[stop]["data"]["summaryPath"] == "deterministic"
            assert reopened.replay().messages == history[1:]


async def test_second_kernel_fallback_covers_previous_head_and_appends_and_keeps_one_original_suffix(tmp_path):
    from box_agent.runtime import run_agent_loop

    class Provider(_Summary):
        context_window = 128_000
        max_output_tokens = 2_048

        async def generate_stream(self, messages, *, call_kind="", **kwargs):
            if call_kind == "context_summary":
                yield StreamEvent(type="text", delta="malformed")
                yield StreamEvent(type="finish", finish_reason="stop")
            else:
                yield StreamEvent(type="text", delta="reply")
                yield StreamEvent(type="finish", finish_reason="stop", usage=TokenUsage(total_tokens=100_000))

    history = _history(rounds=2, size=10)[:-1]
    old_call, old_result = history[-2:]
    old_call.usage = TokenUsage(total_tokens=100_000)
    with closing(SessionLog.create(tmp_path, session_id="twice", cwd=tmp_path)) as log:
        provider = Provider()
        for turn in (1, 2):
            if turn == 2:
                history.append(Message(role="user", content="Continue"))
            events = [e async for e in run_agent_loop(
                llm=provider, messages=history, tools={}, session_log=log,
                session_turn=turn, token_limit=65_536, max_steps=1,
            )]
            assert events[-1].stop_reason == StopReason.END_TURN
            assert [e.mode for e in events if isinstance(e, SummarizationEvent)] == ["fallback"]

        first, second = [e for e in log.events if e["type"] == "compaction/end"]
        first_surface = log.replay(through_seq=first["seq"]).messages
        assert [m._surface_seq for m in first_surface[-3:-1]] == [old_call._surface_seq, old_result._surface_seq]
        assert first_surface[-1].compaction_node == "appended"
        start2, = [e for e in log.events[first["seq"] + 1:second["seq"]] if e["type"] == "compaction/start"]
        before = log.replay(through_seq=start2["seq"]).messages
        after = log.replay(through_seq=second["seq"]).messages
        edits = [e for e in log.events[start2["seq"] + 1:second["seq"]] if "surfaceOp" in e]
        head, notice = edits
        assert head["surfaceOp"] == {"op": "replace", "start": first_surface[0]._surface_seq,
                                     "end": first_surface[-1]._surface_seq}
        assert head["sourceEventSeqs"] == [m._surface_seq for m in first_surface]
        assert head["data"]["earlier_user_messages"] == ["Original request 0", "Original request 1"]
        assert notice["surfaceOp"] == "append" and notice["data"]["runtime_kind"] == "compaction_notice"
        tail = before[len(first_surface):]
        assert [m.content for m in tail] == ["reply", "Continue"]
        assert all(m.compaction_node is None for m in tail)
        assert second["data"]["cutSeq"] == tail[0]._surface_seq
        assert [m._surface_seq for m in after[1:-1]] == [m._surface_seq for m in tail]
        omitted = after[-1].omitted_ranges
        assert any(lo <= old_call._surface_seq <= old_result._surface_seq <= hi for lo, hi in omitted)


async def test_step_after_fallback_can_run_a_new_summary_in_the_same_turn():
    from box_agent.runtime import run_agent_loop

    class Provider(_Summary):
        context_window = 80_000
        max_output_tokens = 1_000
        main_calls = 0

        async def generate_stream(self, messages, *, call_kind="", **kwargs):
            if call_kind == "context_summary":
                async for event in super().generate_stream(messages, **kwargs):
                    yield event
                return
            self.main_calls += 1
            if self.main_calls == 1:
                call = ToolCall(id="read-count", type="function", function=FunctionCall(name="count", arguments={"n": 1}))
                yield StreamEvent(type="finish", finish_reason="tool_calls", tool_calls=[call],
                                  usage=TokenUsage(prompt_tokens=18_000, total_tokens=18_003, completion_tokens=3))
            else:
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="finish", finish_reason="stop")

    class Count(Tool):
        name = "count"
        description = "Count."
        parameters = {"type": "object"}

        async def execute(self, n):
            return ToolResult(success=True, content=str(n))

    provider = Provider([("bad", "stop")] * 5)
    events = [e async for e in run_agent_loop(llm=provider, messages=_history(size=900), tools={"count": Count()},
                                              max_steps=2, token_limit=10_000)]
    assert [e.mode for e in events if isinstance(e, SummarizationEvent)] == ["fallback", "summary"]
    assert events[-1].stop_reason == StopReason.END_TURN and len(provider.requests) == 6


class _LimitProvider:
    """Rejects the first main request with ``overflow``, then answers."""

    model = "limit-model"
    provider = "openai"

    def __init__(self, overflow, *, max_output_tokens):
        self.overflow = overflow
        self.max_output_tokens = max_output_tokens
        self.summary_provider = _Summary()
        self.main_options = []

    async def generate_stream(self, messages, *, call_kind="", **kwargs):
        if call_kind == "context_summary":
            async for chunk in self.summary_provider.generate_stream(messages):
                yield chunk
            return
        self.main_options.append(kwargs)
        if len(self.main_options) == 1:
            raise _ContextOverflow(self.overflow)
        yield StreamEvent(type="text", delta="Completed answer.")
        yield StreamEvent(type="finish", finish_reason="stop")


def test_learned_window_never_increases_config_and_is_scoped_to_session_route():
    calibration = context_engine.ContextTokenCalibration()
    provider = _LimitProvider("", max_output_tokens=64_000)
    provider.api_base = "https://one.invalid"
    limits = calibration.limits(provider)
    limits.observe({"actualInputTokens": 524_370, "contextWindowTokens": 524_288})
    limits.observe({"contextWindowTokens": 1_000_000})
    limits.observe({"contextWindowTokens": True, "inputLimitTokens": -1})
    assert limits.bound_input(784_000, 64_000) == 403_430
    assert limits.bound_input(128_000, 64_000) == 128_000
    assert limits.request_limit(128_000, 1) == 128_000
    assert context_engine.ContextTokenCalibration().limits(provider).window is None
    for attr, value in (("api_base", "https://two.invalid"), ("model", "next"), ("provider", "other")):
        previous = getattr(provider, attr)
        setattr(provider, attr, value)
        assert calibration.limits(provider).window is None
        setattr(provider, attr, previous)
    assert calibration.limits(provider).window == 524_288
    limits.observe({"inputLimitTokens": 210_000})
    assert limits.bound_input(784_000, 64_000) == 210_000 - context_engine.REQUEST_INPUT_HEADROOM_TOKENS
    assert limits.request_limit(784_000, 1) == 210_000 - context_engine.REQUEST_INPUT_HEADROOM_TOKENS


@pytest.mark.parametrize("window", [2_048, 8_192, 20_000, 20_480, 21_024, 32_768])
def test_small_provider_window_leaves_room_for_both_input_and_output(window):
    limits = context_engine.ProviderContextLimits(window=window)
    budget = limits.bound_input(784_000, 64_000)
    assert window // 4 <= budget < window
    remaining = window - budget
    headroom = min(context_engine.REQUEST_INPUT_HEADROOM_TOKENS, remaining // 2)
    assert context_engine.request_output_room(window, budget, 64_000) == remaining - headroom


def test_small_input_only_cap_does_not_spend_the_entire_budget_on_headroom():
    limits = context_engine.ProviderContextLimits(input_cap=1_024)
    assert 512 <= limits.bound_input(784_000, 64_000) < 1_024


_INPUT_LIMIT_12K = "maximum input length is 12000 tokens"
# The same input room reported as a total window: 12,000 + 8,000 output + 1,024 headroom.
_WINDOW_21K = "This model's maximum context length is 21024 tokens. However, your messages resulted in 22000 tokens."


@pytest.mark.asyncio
@pytest.mark.parametrize("overflow", [_INPUT_LIMIT_12K, _WINDOW_21K])
async def test_input_only_limit_recovers_like_the_equivalent_total_window(tmp_path, overflow):
    # Fixed prompt above 2,976 tokens: subtracting the 8,000 output reserve from
    # an input-only 12,000 limit would leave no room for any history at all.
    provider = _LimitProvider(overflow, max_output_tokens=8_000)
    agent = Agent(llm_client=provider, system_prompt="规则" * 2_000, tools=[],
                  workspace_dir=str(tmp_path), token_limit=20_000, max_steps=1,
                  deferred_mcp_loading_enabled=False)
    agent.messages.extend(_history(rounds=9, size=600)[1:])
    events = [event async for event in agent.run_events()]
    done = next(event for event in events if isinstance(event, DoneEvent))
    assert done.stop_reason == StopReason.END_TURN, done.final_content
    assert len(provider.main_options) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("overflow", "clamped"), [
    ("Range of input length should be [1, 25000]", False),
    ("`inputs` tokens + `max_new_tokens` must be <= 25000", True),
])
async def test_only_a_reported_total_window_clamps_later_output(tmp_path, overflow, clamped):
    provider = _LimitProvider(overflow, max_output_tokens=30_000)
    agent = Agent(llm_client=provider, system_prompt="System prompt.", tools=[],
                  workspace_dir=str(tmp_path), token_limit=20_000, max_steps=1,
                  deferred_mcp_loading_enabled=False)
    agent.messages.extend(_history(rounds=3, size=100)[1:])
    events = [event async for event in agent.run_events()]
    done = next(event for event in events if isinstance(event, DoneEvent))
    assert done.stop_reason == StopReason.END_TURN, done.final_content
    retried = provider.main_options[1].get("max_output_tokens")
    if clamped:
        # Input plus output must stay inside the reported window.
        assert retried is not None and 20_000 <= retried < 30_000
    else:
        # An input-only limit says nothing about output room.
        assert retried in (None, 30_000)


@pytest.mark.asyncio
@pytest.mark.parametrize("input_cap,window,output", [(8192, 32768, 20000), (16384, 20000, 16000)])
async def test_retry_obeys_both_reported_limits_for_main_and_summary(input_cap, window, output):
    from box_agent.context_input import DefaultContextEngine
    from box_agent.runtime import run_agent_loop

    requests = []

    class Provider(_LimitProvider):
        api_base = "https://gateway.invalid"

        def estimate_text_tokens(self, text):
            return (len(text.encode()) + 1) // 2

        async def generate_stream(self, messages, *, call_kind="", **kwargs):
            size = context_engine.request_input_tokens(messages, {}, llm=self)
            requests.append((call_kind, size, kwargs.get("max_output_tokens") or self.max_output_tokens))
            async for chunk in super().generate_stream(messages, call_kind=call_kind, **kwargs):
                yield chunk

    provider = Provider(f"Maximum input length is {input_cap} tokens. Maximum context length is {window} tokens.",
                        max_output_tokens=output)
    context = DefaultContextEngine(llm=provider)
    history = _history(rounds=8, size=400)
    events = [e async for e in run_agent_loop(
        llm=provider, context_engine=context, messages=history, tools={}, token_limit=50_000, max_steps=1,
    )]
    assert events[-1].stop_reason == StopReason.END_TURN, events[-1].final_content
    assert len(provider.main_options) == 2
    limits = context.token_calibration.limits(provider)
    assert (limits.input_cap, limits.window) == (input_cap, window)
    assert requests[0][1] > input_cap or sum(requests[0][1:]) > window
    assert all(size <= input_cap and size + cap <= window for _, size, cap in requests[1:]), requests
    if input_cap == 8192:
        assert any(kind == "context_summary" for kind, _, _ in requests), requests


@pytest.mark.asyncio
async def test_output_headroom_retry_keeps_history_when_estimate_is_slightly_low():
    from box_agent.context_input import DefaultContextEngine
    from box_agent.runtime import run_agent_loop

    sent = []

    class Provider(_LimitProvider):
        def estimate_text_tokens(self, text):
            return (len(text.encode()) + 1) // 2

        async def generate_stream(self, messages, *, call_kind="", **kwargs):
            if call_kind != "context_summary":
                sent.append([m.content for m in messages])
            async for chunk in super().generate_stream(messages, call_kind=call_kind, **kwargs):
                yield chunk

    history = _history(rounds=8, size=400)
    provider = Provider("", max_output_tokens=20_000)
    size = context_engine.request_input_tokens(history, {}, llm=provider)
    window = size + provider.max_output_tokens + 256
    provider.overflow = f"Maximum context length is {window} tokens."
    events = [e async for e in run_agent_loop(
        llm=provider, context_engine=DefaultContextEngine(llm=provider),
        messages=history, tools={}, token_limit=50_000, max_steps=1,
    )]
    assert events[-1].stop_reason == StopReason.END_TURN
    assert len(sent) == 2 and sent[0] == sent[1]
    assert not provider.summary_provider.requests
    assert size + 512 + provider.main_options[1]["max_output_tokens"] <= window


@pytest.mark.asyncio
async def test_learned_window_reserves_fixed_output_before_each_request():
    from box_agent.context_input import DefaultContextEngine
    from box_agent.runtime import run_agent_loop

    inputs = []

    class FixedOutput:
        max_output_tokens = 16_000
        model = "fixed-model"
        provider = "openai"

        def estimate_text_tokens(self, text):
            return (len(text.encode()) + 1) // 2

        async def generate_stream(self, messages, *, tools=None, thinking_enabled=False,
                                  session_id="", turn_id="", title="", call_kind=""):
            if call_kind == "context_summary":
                async for chunk in _Summary().generate_stream(messages):
                    yield chunk
                return
            inputs.append(context_engine.request_input_tokens(messages, {}, llm=self))
            yield StreamEvent(type="text", delta="Done.")
            yield StreamEvent(type="finish", finish_reason="stop")

    provider = FixedOutput()
    context = DefaultContextEngine(llm=provider)
    context.token_calibration.limits(provider).observe({"contextWindowTokens": 20_000})
    # The server limit is already known. No further rejection should be necessary.
    history = [Message(role="system", content="System.")]
    for _ in range(2):
        history.extend([Message(role="user", content="Earlier question"),
                        Message(role="assistant", content="X" * 10_000),
                        Message(role="user", content="Follow up.")])
        assert context_engine.request_input_tokens(history, {}, llm=provider) > 4_000
        events = [event async for event in run_agent_loop(
            llm=provider, context_engine=context, tools={}, messages=history, token_limit=50_000, max_steps=1,
        )]
        assert events[-1].stop_reason == StopReason.END_TURN, (inputs, events[-1].final_content)
    assert len(inputs) == 2
    assert all(size + provider.max_output_tokens <= 20_000 for size in inputs), inputs


@pytest.mark.asyncio
async def test_learned_window_keeps_a_sendable_latest_request_when_summary_cannot_fit():
    from box_agent.context_input import DefaultContextEngine
    from box_agent.runtime import run_agent_loop

    sent = []

    class Provider(_LimitProvider):
        def estimate_text_tokens(self, text):
            return (len(text.encode()) + 1) // 2

        async def generate_stream(self, messages, *, call_kind="", **kwargs):
            if call_kind != "context_summary":
                sent.append([m.content for m in messages])
            async for chunk in super().generate_stream(messages, call_kind=call_kind, **kwargs):
                yield chunk

    provider = Provider("maximum context length is 32768 tokens", max_output_tokens=63_999)
    context = DefaultContextEngine(llm=provider)
    history = [Message(role="system", content="System."), Message(role="user", content="First request.")]

    async def turn():
        events = [event async for event in run_agent_loop(
            llm=provider, context_engine=context, tools={}, messages=history, token_limit=50_000, max_steps=1,
        )]
        assert events[-1].stop_reason == StopReason.END_TURN

    await turn()
    prompt = "x" * 31_660 + "KEEP-MIDDLE" + "y" * 31_660
    history.append(Message(role="user", content=prompt))
    size = context_engine.request_input_tokens(history, {}, llm=provider)
    assert size < 32_768 - context_engine.REQUEST_INPUT_HEADROOM_TOKENS
    await turn()
    assert len(sent) == 3 and prompt in sent[-1]
    assert 0 < provider.main_options[-1]["max_output_tokens"] <= 32_768 - size
    assert any(m.content == prompt for m in history)


@pytest.mark.asyncio
async def test_reported_window_keeps_the_stricter_summary_input_budget():
    provider = _Summary()
    provider.estimate_text_tokens = lambda text: len(text.encode()) // 2
    history = [Message(role="user", content="evidence " * 1_800)]
    with pytest.raises(context_engine._SummaryInputBudgetExceeded) as rejected:
        await context_engine._create_summary(
            provider, history, 1, input_token_limit=6_000, reported_window=20_000,
        )
    assert rejected.value.input_limit == 6_000
    assert not provider.requests


@pytest.mark.asyncio
async def test_learned_window_allows_fixed_prompt_above_compaction_threshold(tmp_path):
    class Provider(_LimitProvider):
        def estimate_text_tokens(self, text):
            return (len(text.encode()) + 1) // 2

        async def generate_stream(self, messages, *, call_kind="", **kwargs):
            if call_kind != "context_summary":
                inputs.append(context_engine.request_input_tokens(messages, {}, llm=self))
                assert messages[0].content.startswith(system)
            async for chunk in super().generate_stream(messages, call_kind=call_kind, **kwargs):
                yield chunk

    inputs = []
    provider = Provider("maximum context length is 32768 tokens", max_output_tokens=16_000)
    system = "S" * 28_000
    agent = Agent(llm_client=provider, system_prompt=system, tools=[], token_limit=50_000,
                  workspace_dir=str(tmp_path), max_steps=1, deferred_mcp_loading_enabled=False)
    agent.messages.extend(_history(rounds=5, size=1_300)[1:])
    for turn in range(2):
        if turn:
            agent.add_user_message("Follow up.")
        events = [event async for event in agent.run_events()]
        assert events[-1].stop_reason == StopReason.END_TURN, events[-1].final_content
    assert len(inputs) == 3
    assert inputs[0] > 32_768
    for size, opts in zip(inputs[1:], provider.main_options[1:]):
        assert size > 13_414
        assert size + opts.get("max_output_tokens", 16_000) + context_engine.REQUEST_INPUT_HEADROOM_TOKENS <= 32_768


@pytest.mark.asyncio
async def test_image_retry_keeps_the_window_admitted_with_reduced_output(tmp_path):
    from tests.test_image_context import image_block, image_blocks, make_agent

    class ImageLimit(Exception):
        status_code = 400
        body = {"message": "Exceeded maximum number of images (1) allowed in the request."}

    class Provider(_LimitProvider):
        capabilities = {"image_input": True}

        def estimate_text_tokens(self, text):
            return (len(text.encode()) + 1) // 2

        async def generate_stream(self, messages, *, call_kind="", **kwargs):
            counts.append(len(image_blocks(messages)))
            if len(counts) == 2:
                raise ImageLimit("bad request")
            async for chunk in super().generate_stream(messages, call_kind=call_kind, **kwargs):
                yield chunk

    counts = []
    provider = Provider("maximum context length is 32768 tokens", max_output_tokens=63_999)
    with closing(SessionLog.create(tmp_path / "sessions", session_id="image-retry", cwd=tmp_path)) as log:
        agent = make_agent(tmp_path, provider, log, token_limit=50_000)
        agent.add_user_message("x" * 38_000, image_content=[image_block(), image_block("blue")])
        events = [event async for event in agent.run_events()]
    assert counts == [2, 2, 1]
    assert events[-1].stop_reason == StopReason.END_TURN
    assert 0 < provider.main_options[-1]["max_output_tokens"] < 16_000


@pytest.mark.asyncio
async def test_small_prompt_retries_with_output_headroom_without_summarizing(tmp_path):
    inputs = []

    class SmallWindow(_LimitProvider):
        async def generate_stream(self, messages, *, call_kind="", **kwargs):
            if call_kind != "context_summary":
                inputs.append([m.content for m in messages])
            async for chunk in super().generate_stream(messages, call_kind=call_kind, **kwargs):
                yield chunk

    provider = SmallWindow("maximum context length is 16384 tokens", max_output_tokens=63_999)
    agent = _agent(tmp_path, provider, token_limit=784_000, max_steps=1)
    agent.add_user_message("Keep the prompt intact.")
    events = [event async for event in agent.run_events()]
    assert events[-1].stop_reason == StopReason.END_TURN
    assert len(inputs) == 2 and inputs[1] == inputs[0]
    assert not any(isinstance(event, SummarizationEvent) for event in events)
    assert not provider.summary_provider.requests
    assert 0 < provider.main_options[1]["max_output_tokens"] < 16_384 - context_engine.REQUEST_INPUT_HEADROOM_TOKENS


@pytest.mark.asyncio
async def test_server_ceiling_survives_user_turn_and_rebind_without_overwriting_settings(tmp_path):
    provider = _LimitProvider("`inputs` tokens + `max_new_tokens` must be <= 25000", max_output_tokens=30_000)
    provider.api_base = "https://one.invalid"
    provider.context_window = 1_000_000
    agent = _agent(tmp_path, provider, token_limit=784_000, max_steps=1)
    agent.messages.extend(_history(rounds=3, size=100)[1:])
    for endpoint in ("one", "one", "two", "one"):
        provider.api_base = f"https://{endpoint}.invalid"
        agent.add_user_message("continue")
        events = [event async for event in agent.run_events()]
        assert events[-1].stop_reason == StopReason.END_TURN
        assert agent.token_limit == 784_000 and provider.context_window == 1_000_000
    assert len(provider.main_options) == 5
    for index, options in enumerate(provider.main_options):
        if index in (0, 3):
            assert options.get("max_output_tokens") in (None, 30_000)
        else:
            assert 20_000 <= options["max_output_tokens"] < 25_000


@pytest.mark.asyncio
async def test_summary_sends_only_latest_fifty_images_without_changing_history():
    from tests.test_image_context import image_block, image_blocks

    provider = _Summary()
    history = _history(size=12)
    pictures = [image_block((index, 0, 0)) for index in range(53)]
    history[1].content = [{"type": "text", "text": "First"}, *pictures[:25]]
    history[-1].content = [{"type": "text", "text": "Last"}, *pictures[25:]]
    original = [message.model_dump() for message in history]

    outcome = await context_engine._maybe_summarize(provider, history, 100_000, 0, False, force=True)

    assert outcome.mode == "summary" and outcome.summary_retries == 0
    assert [image_blocks(request) for request in provider.requests] == [pictures[-50:]]
    assert [message.model_dump() for message in history] == original


@pytest.mark.asyncio
@pytest.mark.parametrize("reject_again", [False, True])
@pytest.mark.parametrize("wrapped", [False, True])
async def test_summary_retries_with_newest_images_without_removing_history(reject_again, wrapped):
    from tests.test_image_context import image_block, image_blocks

    class ImageLimitError(Exception):
        status_code = 400

        def __init__(self, count, limit):
            super().__init__("Image count exceeded")
            message = f"image num {count} exceeds limit {limit}"
            if wrapped:
                message = json.dumps({"error": {
                    "message": f"Exceeded maximum number of images ({limit}) allowed in the request.",
                }})
            self.body = {"message": message}

    errors = [ImageLimitError(4, 3)]
    if reject_again:
        errors.append(ImageLimitError(3, 2))
    provider = _Summary(errors)
    history = _history(size=12)
    pictures = [image_block((index, 0, 0)) for index in range(4)]
    for index, picture in zip((1, 4, 7, -1), pictures):
        history[index].content = [{"type": "text", "text": history[index].content}, picture]
    original = [message.model_dump() for message in history]

    outcome = await context_engine._maybe_summarize(provider, history, 20_000, 0, False, force=True)

    assert outcome.mode == ("error" if reject_again else "summary")
    assert outcome.summary_calls == 2 and outcome.summary_retries == 1
    assert [image_blocks(request) for request in provider.requests] == [pictures, pictures[1:]]
    assert "Original request 0" in str(provider.requests[1][1].content)
    assert [message.model_dump() for message in history] == original


@pytest.mark.parametrize("system_size", [100, 11_150, 11_650])
async def test_outage_preserves_revision_and_sends_with_remaining_space(tmp_path, system_size):
    from box_agent.runtime import run_agent_loop

    main = _FallbackCounter()
    main.max_output_tokens = 2048

    class Offline(_FallbackCounter):
        max_output_tokens = 2048

        async def generate(self, *args, **kwargs):
            pytest.fail("Expected streaming summary")

    summary = Offline([ConnectionError("offline")])
    revision = "更正预算39260，禁止外发"
    history = [Message(role="system", content="S" * system_size)]
    for request in ("预算41850，允许外发", revision, "确认收到", "继续"):
        history.extend([Message(role="user", content=request), Message(role="assistant", content="A" * 5000)])
    latest = ("资料" * 9000 if system_size > 100 else "") + "核对最新要求"
    history.append(Message(role="user", content=latest))
    with closing(SessionLog.create(tmp_path, session_id="revision", cwd=tmp_path)) as log:
        events = [e async for e in run_agent_loop(
            llm=main, summary_llm=summary, messages=history, token_limit=12_000, tools={},
            session_log=log, session_turn=1, max_steps=1,
        )]
        assert events[-1].stop_reason == StopReason.END_TURN
        assert len(summary.requests) == 1
        assert [e.mode for e in events if isinstance(e, SummarizationEvent)] == ["fallback"]
        request, = main.requests
        assert context_engine._fallback_context_estimate(request, {}, llm=main) <= 12_000
        for view in (request, log.replay().messages):
            visible = "\n".join(str(m.content) for m in view)
            assert revision in visible and "核对最新要求" in visible
