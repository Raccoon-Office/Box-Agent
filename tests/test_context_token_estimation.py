"""Provider usage and local counter contracts for context budgeting."""

import json
import math
from contextlib import closing
from copy import copy
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest

from box_agent.kernel.context_engine import (
    ContextTokenCalibration,
    _estimate_context_from_latest_response,
    _fallback_context_estimate,
    capture_request_usage,
    reported_input_tokens,
)
from box_agent.llm import AnthropicClient, OpenAIClient
from box_agent.llm.token_estimator import estimate_text_tokens
from box_agent.schema import Message, TokenUsage


@pytest.mark.parametrize(("text", "expected"), [
    ("The quick brown fox jumps over the lazy dog. Context compaction summarizes earlier turns.", 27),
    ("帮我逆向一下 claude code 的上下文压缩和上下文组装是怎么做的，需要具体一些，有一些示例", 41),
    ("function QY(e,n){let r=e-13000,g=n.testPctOverride;if(g>0&&g<=100)return "
     "Math.min(Math.floor(e*(g/100)),r);return r}", 72),
    ('{"type":"tool_result","tool_use_id":"toolu_01ABC","content":[1,2,3],"ok":true}', 47),
    ("1234567890 2026-11-24 167000 980000 0x108a34000", 23),
    ("😀" * 20, 37),
    ("漢" * 100, 107),
    ("あ" * 100, 77),
    ("한" * 100, 131),
    ("=" * 100, 16),
    ("", 0),
])
def test_local_estimator_matches_character_class_samples(text, expected):
    assert estimate_text_tokens(text) == expected


def _llm(model):
    return SimpleNamespace(model=model, provider="openai", api_base="https://example.test/v1")


def _tool(name, description):
    return SimpleNamespace(name=name, to_openai_schema=lambda: {"name": name, "description": description})


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_snapshot", [False, True])
async def test_acp_usage_survives_reopen_and_summary_client_binding(tmp_path, legacy_snapshot):
    from box_agent.acp import _ActionHintNormalizingLLM, _FollowUpSuggestionsExtractingLLM
    from box_agent.cache_fingerprint import sha256_fingerprint
    from box_agent.llm.llm_wrapper import LLMClient, SessionBoundLLM
    from box_agent.schema import LLMProvider
    from box_agent.session_log import SessionLog

    endpoint, model = "https://example.test/v1", "service/model"
    options = dict(provider=LLMProvider.OPENAI, api_base=endpoint, model=model)
    main = LLMClient(api_key="first", **options)
    summary = LLMClient(api_key="second", **{**options, "api_base": endpoint + "/"})
    try:
        wrapped = _FollowUpSuggestionsExtractingLLM(_ActionHintNormalizingLLM(SessionBoundLLM(main)))
        bound = SessionBoundLLM(summary.for_model(model, max_output_tokens=8192))
        assert wrapped.token_count_identity == bound.token_count_identity == ("openai", endpoint, model)
        user = Message(role="user", content="Landmark inventory " * 1000)
        usage = TokenUsage(prompt_tokens=1040, completion_tokens=10)
        snapshot = capture_request_usage([user], 1, [], wrapped)
        if legacy_snapshot:
            # On-disk format written before wrappers exposed a counting identity.
            snapshot = replace(snapshot, route=sha256_fingerprint((
                "_FollowUpSuggestionsExtractingLLM", "openai", model, endpoint,
            )))
        usage._request_snapshot = snapshot
        with closing(SessionLog.create(tmp_path, session_id="route", cwd=tmp_path)) as log:
            log.append_unlogged_messages([user, Message(role="assistant", content="ok", usage=usage)],
                                         turn=1, step=1)
        with closing(SessionLog.open(tmp_path, session_id="route", cwd=tmp_path)) as log:
            history = log.replay().messages
        calibration = ContextTokenCalibration()
        calibration.record(wrapped, 1040, 4160)
        # A transparent adapter may expose a display name unrelated to routing.
        wrapped.model = "display alias"
        assert calibration.ratio(wrapped) == calibration.ratio(bound) == 0.25
        assert _estimate_context_from_latest_response(history, {}, llm=bound) == (1050, "usage")
        for other in (SimpleNamespace(**{**options, "api_base": endpoint + "/other"}),
                      SimpleNamespace(**{**options, "provider": "anthropic"})):
            assert _estimate_context_from_latest_response(history, {}, llm=other)[1] == "fallback"
            assert calibration.ratio(other) == 1.0
        bound.bind(summary.for_model("different-model"))
        assert _estimate_context_from_latest_response(history, {}, llm=bound)[1] == "fallback"
        assert calibration.ratio(bound) == 1.0
    finally:
        await main.aclose()
        await summary.aclose()


def test_incomplete_routes_share_no_measurements_across_client_instances():
    first = SimpleNamespace(model="partial")
    calibration = ContextTokenCalibration()
    calibration.record(first, 50, 100)
    history = [Message(role="user", content="Inventory")]
    usage = TokenUsage(prompt_tokens=50, completion_tokens=10)
    usage._request_snapshot = capture_request_usage(history, len(history), [], first)
    history.append(Message(role="assistant", content="ok", usage=usage))
    assert _estimate_context_from_latest_response(history, {}, llm=first) == (60, "usage")
    class Opaque:
        __slots__ = ()

    for other in (copy(first), SimpleNamespace(model="partial"), Opaque()):
        assert calibration.ratio(other) == 1.0
        assert _estimate_context_from_latest_response(history, {}, llm=other)[1] == "fallback"


def test_rebinding_an_opaque_client_cannot_reuse_the_previous_delegates_usage():
    from box_agent.acp import _ActionHintNormalizingLLM
    from box_agent.llm.llm_wrapper import SessionBoundLLM

    bound = SessionBoundLLM(SimpleNamespace(model="partial"))
    main = _ActionHintNormalizingLLM(bound)
    history = [Message(role="user", content="Inventory")]
    usage = TokenUsage(prompt_tokens=100, completion_tokens=10)
    usage._request_snapshot = capture_request_usage(history, len(history), [], main)
    history.append(Message(role="assistant", content="ok", usage=usage))
    calibration = ContextTokenCalibration()
    calibration.record(main, 50, 100)
    bound.bind(SimpleNamespace(model="partial"))
    assert calibration.ratio(main) == 1.0
    assert _estimate_context_from_latest_response(history, {}, llm=main)[1] == "fallback"


def test_same_route_usage_charges_only_changed_and_new_input():
    route = _llm("primary")
    unchanged = _tool("read", "Read a page")
    original_tool = _tool("search", "Search")
    changed_tool = _tool("search", "Search with scope")
    original = [Message(role="system", content="Read safely."),
                Message(role="user", content="较长的旧消息。" * 1_000)]
    changed = Message(role="system", content="Read safely and verify sources.")
    recent = Message(role="user", content="Show the results.")
    tools = {tool.name: tool for tool in [unchanged, changed_tool]}
    usage = TokenUsage(prompt_tokens=100, completion_tokens=10, total_tokens=110)
    usage._request_snapshot = capture_request_usage(original, len(original), [unchanged, original_tool], route)
    reply = Message(role="assistant", content="Working on it.", usage=usage)
    messages = [changed, original[1], reply, recent]

    estimate, source = _estimate_context_from_latest_response(messages, tools, llm=route)
    assert source == "usage"
    before = _fallback_context_estimate(original, {t.name: t for t in (unchanged, original_tool)})
    after = _fallback_context_estimate([changed, original[1], recent], tools)
    assert estimate == 110 + after - before
    assert estimate < _fallback_context_estimate(messages, tools)

    estimate, source = _estimate_context_from_latest_response(messages, tools, llm=_llm("secondary"))
    assert (estimate, source) == (_fallback_context_estimate(messages, tools), "fallback")


@pytest.mark.parametrize("change", ["rewrite", "remove", "schema_replace", "schema_remove", "schema_add"])
def test_legacy_usage_only_prices_additions_when_all_measured_material_is_intact(change):
    route = _llm("primary")
    tools = {"read": _tool("read", "read original")}
    old = Message(role="tool", name="read", content="large original " * 200)
    usage = TokenUsage(prompt_tokens=800, completion_tokens=83)
    usage._request_snapshot = replace(capture_request_usage([old], 1, list(tools.values()), route),
                                      local_input_tokens=None)
    reply = Message(role="assistant", content="ok", usage=usage)
    result = Message(role="tool", name="read", content="new tool result")
    messages = [old, reply, result]
    if change == "rewrite":
        messages[0] = old.model_copy(update={"content": "modified old result"})
    elif change == "remove":
        messages = [reply, result]
    elif change == "schema_replace":
        tools["read"] = _tool("read", "different schema")
    elif change == "schema_remove":
        tools.clear()
    else:
        tools["write"] = _tool("write", "new schema")

    calibration = ContextTokenCalibration()
    calibration.record(route, 50, 100)
    estimate, source = _estimate_context_from_latest_response(messages, tools, llm=route, calibration=calibration)
    if change == "schema_add":
        delta = _fallback_context_estimate([result], {"write": tools["write"]}, llm=route)
        assert (estimate, source) == (883 + math.ceil(delta * 0.5), "usage")
    else:
        local = _fallback_context_estimate(messages, tools, llm=route)
        assert (estimate, source) == (math.ceil(local * 0.5), "fallback")


def test_measured_request_deducts_removed_history_and_tool_schema_once():
    route = _llm("primary")
    removed = Message(role="user", content="obsolete " * 30)
    retained = Message(role="user", content="current task")
    tool = _tool("read", "schema description " * 20)
    usage = TokenUsage(prompt_tokens=1_000, completion_tokens=10, total_tokens=1_010)
    usage._request_snapshot = capture_request_usage([removed, retained], 2, [tool], route)
    response = Message(role="assistant", content="ok", usage=usage)
    before = _fallback_context_estimate([removed, retained], {tool.name: tool}, llm=route)
    after = _fallback_context_estimate([retained], {}, llm=route)
    assert _estimate_context_from_latest_response([retained, response], {}, llm=route) == (
        1_010 + after - before, "usage",
    )

    # The next API measurement already reflects both removals.
    fresh = TokenUsage(prompt_tokens=241, completion_tokens=9, total_tokens=250)
    fresh._request_snapshot = capture_request_usage([retained, response], 2, [], route)
    history = [retained, response, Message(role="assistant", content="next answer", usage=fresh)]
    assert _estimate_context_from_latest_response(history, {}, llm=route) == (250, "usage")


def test_snapshotless_usage_keeps_anchor_and_removes_request_only_input():
    history = [Message(role="system", content="读历史记录。" * 1_000)]
    response = Message(role="assistant", content="Done.", request_only_input_tokens=150,
                       usage=TokenUsage(total_tokens=250))
    recent = Message(role="user", content="Continue.")
    assert _estimate_context_from_latest_response([*history, response, recent], None) == (
        100 + _fallback_context_estimate([recent], None), "usage",
    )


def test_total_only_usage_still_includes_assistant_tokens_after_replay(tmp_path):
    from box_agent.session_log import SessionLog

    route = _llm("primary")
    request = Message(role="user", content="Initial request.")
    usage = TokenUsage(total_tokens=100)
    usage._request_snapshot = capture_request_usage([request], 1, [], route)
    messages = [request, Message(role="assistant", content="Here is the result.", usage=usage)]
    assert _estimate_context_from_latest_response(messages, None, llm=route) == (100, "usage")

    log = SessionLog.create(tmp_path, session_id="total-only", cwd=tmp_path)
    log.append_unlogged_messages(messages, turn=1, step=1)
    try:
        assert _estimate_context_from_latest_response(log.replay().messages, None, llm=route) == (100, "usage")
    finally:
        log.close()


@pytest.mark.parametrize(("actual", "ratio"), [(10, 0.1), (150, 1.5), (260, 2.6)])
def test_calibration_scales_local_estimates_without_rescaling_measured_usage(actual, ratio):
    route = _llm("primary")
    other = _llm("secondary")
    calibration = ContextTokenCalibration()
    calibration.record(route, actual, 100)
    calibration.record(route, 0, 100)
    assert calibration.ratio(route) == ratio
    assert calibration.ratio(other) == ContextTokenCalibration().ratio(route) == 1.0

    initial = Message(role="user", content="Initial request.")
    usage = TokenUsage(prompt_tokens=actual, completion_tokens=10, total_tokens=actual + 10)
    usage._request_snapshot = capture_request_usage([initial], 1, [], route)
    response = Message(role="assistant", content="Here is the result.", usage=usage)
    delta = Message(role="user", content="漢" * 100)
    local_delta = _fallback_context_estimate([delta], None)

    estimate, source = _estimate_context_from_latest_response(
        [initial, response, delta], None, llm=route, calibration=calibration,
    )
    assert source == "usage"
    assert estimate == actual + 10 + math.ceil(local_delta * ratio)
    assert _estimate_context_from_latest_response([initial], None, llm=route, calibration=calibration) == (
        math.ceil(_fallback_context_estimate([initial], None) * ratio), "fallback",
    )


@pytest.mark.asyncio
async def test_main_request_records_usage_against_what_was_sent():
    from box_agent.context_input import DefaultContextEngine
    from box_agent.runtime import run_agent_loop
    from box_agent.schema import StreamEvent

    class Provider:
        model = "test-model"

        async def generate_stream(self, messages, tools, **_):
            local_input = _fallback_context_estimate(messages, {tool.name: tool for tool in tools}, llm=self)
            yield StreamEvent(type="text", delta="done")
            yield StreamEvent(type="finish", finish_reason="stop", usage=TokenUsage(
                prompt_tokens=local_input * 3, completion_tokens=1, total_tokens=local_input * 3 + 1,
            ))

    llm = Provider()
    calibration = ContextTokenCalibration()
    messages = [Message(role="system", content="system"), Message(role="user", content="request")]
    context = DefaultContextEngine(llm=llm, token_calibration=calibration)
    _ = [event async for event in run_agent_loop(llm=llm, messages=messages, tools={}, max_steps=1,
                                                 context_engine=context, token_limit=10_000)]
    assert messages[-1].usage._request_snapshot is not None
    assert calibration.ratio(llm) == 3.0
    before, source = _estimate_context_from_latest_response(messages, {}, llm=llm, calibration=calibration)
    assert source == "usage" and before == messages[-1].usage.total_tokens
    edited = messages[-1].model_copy(update={"content": "amended answer " * 20})
    local_delta = _fallback_context_estimate([edited], {}) - _fallback_context_estimate(messages[-1:], {})
    assert _estimate_context_from_latest_response([*messages[:-1], edited], {}, llm=llm, calibration=calibration) == (
        before + 3 * local_delta, "usage",
    )


@pytest.mark.asyncio
async def test_anthropic_context_usage_includes_cache_read_and_creation_on_wire():
    def handler(_request):
        return httpx.Response(200, json={
            "id": "test", "type": "message", "role": "assistant", "model": "test-model",
            "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
            "usage": {"input_tokens": 100, "output_tokens": 10,
                      "cache_creation_input_tokens": 20, "cache_read_input_tokens": 30},
        })

    client = AnthropicClient(api_key="test", api_base="https://example.test", model="test-model")
    await client.client.close()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client.client = client.client.with_options(http_client=http_client)
        response = await client.generate([Message(role="user", content="hello")])

    assert response.usage.context_tokens == 160
    assert reported_input_tokens(response.usage) == 150


@pytest.mark.asyncio
@pytest.mark.parametrize("usage_fields", [
    None,
    {"total_tokens": 1_230},
    {"prompt_tokens": 1_200, "completion_tokens": 30, "total_tokens": 1_230,
     "prompt_tokens_details": {"cached_tokens": 896}},
])
async def test_openai_stream_usage_anchors_cached_and_total_only_responses(usage_fields):
    def handler(request):
        assert json.loads(request.content)["stream_options"] == {"include_usage": True}
        base = {"id": "test", "object": "chat.completion.chunk", "created": 0, "model": "test-model"}
        chunks = [{**base, "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}]}]
        if usage_fields is not None:
            chunks.append({**base, "choices": [], "usage": usage_fields})
        body = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=body + "data: [DONE]\n\n")

    client = OpenAIClient(api_key="test", api_base="https://example.test/v1", model="test-model")
    await client.client.close()
    initial = Message(role="user", content="hello")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        client.client = client.client.with_options(http_client=http_client)
        events = [event async for event in client.generate_stream([initial])]

    usage = events[-1].usage
    reply = Message(role="assistant", content="ok", usage=usage)
    if usage_fields is None:
        assert usage is None
        assert _estimate_context_from_latest_response([initial, reply], None, llm=client)[1] == "fallback"
    else:
        usage._request_snapshot = capture_request_usage([initial], 1, [], client)
        assert _estimate_context_from_latest_response([initial, reply], None, llm=client) == (1_230, "usage")
        assert reported_input_tokens(usage) == usage_fields.get("prompt_tokens", 0)


@pytest.mark.asyncio
async def test_rebuilt_history_without_usage_is_charged_in_provider_tokens():
    from box_agent.kernel.context_engine import _maybe_summarize, request_input_tokens
    from tests.test_context_compaction_recovery import _Summary

    llm = _Summary()
    history = [
        Message(role="system", content="system"), Message(role="user", content="request"),
        Message(role="assistant", content="証拠" * 900), Message(role="assistant", content="done"),
    ]
    full = await _maybe_summarize(llm, history, 20_000, 0, False, force=True)
    local = _fallback_context_estimate(full.messages, None, llm=llm)
    calibration = ContextTokenCalibration()
    calibration.record(llm, 140, 100)
    assert request_input_tokens(full.messages, {}, llm=llm, calibration=calibration) == math.ceil(local * 1.4)
    result = await _maybe_summarize(
        llm, history, 20_000, 0, False, force=True, calibration=calibration,
        request_headroom_tokens=20_000 - local,
    )
    assert result.degradation["droppedRounds"] == 1
    assert result.estimated_after == math.ceil(_fallback_context_estimate(result.messages, None, llm=llm) * 1.4)
    assert result.estimated_after <= local
