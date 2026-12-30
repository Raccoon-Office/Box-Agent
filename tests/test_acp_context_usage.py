"""Main-session ACP window occupancy is independent of cumulative turn billing."""

import asyncio

import pytest

from box_agent.acp import BoxACPAgent
from box_agent.config import DEFAULT_CONTEXT_WINDOW, AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.schema import Message, StreamEvent, TokenUsage
from tests.acp_helpers import acp_params, initialize_display_host
from tests.test_acp import CapabilityUsageLLM, DoneLLM, DummyConn, EchoTool, FakeMCPTool
from tests.test_acp_history_edit import request
from tests.test_acp_session_query import page


def make_host(tmp_path, llm, tools=(), **config):
    return BoxACPAgent(DummyConn(), Config(
        llm=LLMConfig(api_key="test", max_output_tokens=4000, **config),
        agent=AgentConfig(workspace_dir=str(tmp_path), max_steps=3,
                          enable_memory=False, enable_memory_extraction=False),
        tools=ToolsConfig(enable_sub_agent=False),
    ), llm, list(tools), "system")


def updates(host):
    return [event.model_dump(by_alias=True, exclude_none=True) for event in host._conn.updates
            if event.update.session_update == "usage_update"]


@pytest.mark.asyncio
async def test_latest_accepted_request_not_turn_total(tmp_path):
    host = make_host(tmp_path, CapabilityUsageLLM(), [EchoTool(), FakeMCPTool()], context_window=128000)
    try:
        session = await host.new_session(cwd=str(tmp_path))
        sid = session.session_id
        initial, = updates(host)
        assert initial["update"]["used"] > 0
        result = await host.prompt(**acp_params(request(session, "use tools", "t1")))
        assert result.stop_reason == "end_turn"
        events = updates(host)[1:]
        assert all(e["sessionId"] == sid and e["update"]["size"] == 128000 for e in events)
        assert all(e["update"]["_meta"]["turnId"] == "t1" for e in events)
        assert events[-1]["update"]["used"] == 3  # latest accepted reply, not the two-step sum
        await page(host, tmp_path, sid)
        assert updates(host)[1:] == events
        await host.resume_session(str(tmp_path), sid)
        restored = updates(host)[-1]["update"]
        assert restored["size"] == 128000 and restored["used"] > 0 and "_meta" not in restored
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_unknown_window_and_explicit_default(tmp_path, monkeypatch):
    monkeypatch.delenv("BOX_AGENT_HOME", raising=False)
    path = tmp_path / "config.yaml"
    path.write_text("api_key: test\n")
    assert "context_window" not in Config.from_yaml(path).llm.model_fields_set
    path.write_text(f"api_key: test\ncontext_window: {DEFAULT_CONTEXT_WINDOW}\n")
    assert "context_window" in Config.from_yaml(path).llm.model_fields_set
    host = make_host(tmp_path, DoneLLM())
    try:
        session = await host.new_session(cwd=str(tmp_path))
        await host.prompt(**acp_params(request(session, "hello", "t1")))
        assert updates(host) == []
        host._config.llm.context_window = DEFAULT_CONTEXT_WINDOW
        other = await host.new_session(cwd=str(tmp_path))
        await host.prompt(**acp_params(request(other, "hello", "t2")))
        initial, *intermediate, final = updates(host)
        assert final["sessionId"] == other.session_id
        assert final["update"]["size"] == DEFAULT_CONTEXT_WINDOW
        assert final["update"]["used"] > initial["update"]["used"]
        assert all(e["update"]["used"] < final["update"]["used"] for e in intermediate)
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_failed_usage_notification_does_not_retry_request(tmp_path):
    llm = DoneLLM()
    host = make_host(tmp_path, llm, context_window=128000)
    original = host._conn.session_update
    failed = []

    async def send(session_id, update, **meta):
        if update.session_update == "usage_update":
            failed.append(update)
            raise RuntimeError("optional update failed")
        await original(session_id, update, **meta)

    host._conn.session_update = send
    try:
        session = await host.new_session(cwd=str(tmp_path))
        result = await host.prompt(**acp_params(request(session, "hello", "t1")))
        assert failed and result.stop_reason == "end_turn" and llm.calls == 1
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_model_switch_reports_compacted_main_context_only(tmp_path):
    calls = []

    class Model:
        model = "main"

        def for_model(self, model, **kwargs):
            client = Model()
            client.model = model
            return client

        async def generate_stream(self, messages, tools=None, **kwargs):
            summary = kwargs.get("call_kind") == "context_summary"
            calls.append(summary)
            text = "<summary>Keep decision.</summary>" if summary else "done"
            yield StreamEvent(type="text", delta=text)
            yield StreamEvent(type="finish", finish_reason="stop",
                              usage=TokenUsage(prompt_tokens=99999, total_tokens=99999) if summary else None)

    host = make_host(tmp_path, Model(), context_window=300000, model="main")
    try:
        session = await host.new_session(cwd=str(tmp_path))
        agent = host._sessions[session.session_id].agent
        agent.add_user_message("Decide what to do next.")
        agent.messages.append(Message(role="assistant", content="Old detail. " * 9000))
        before = await agent.estimate_loaded_context()
        params = acp_params(request(session, "continue", "t1"))
        await host.prompt(**params, llmBinding={"source": "builtin", "model": "small",
                                              "contextWindow": 48000, "maxTokens": 1000})
        assert True in calls and calls[-1] is False
        initial, *after_switch = [e["update"] for e in updates(host)]
        assert initial["size"] == 300000
        assert after_switch and all(e["size"] == 48000 and 0 < e["used"] < before for e in after_switch)
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_utility_and_main_sessions_do_not_share_window_updates(tmp_path):
    host = make_host(tmp_path, DoneLLM(), context_window=128000)
    try:
        main = await host.new_session(cwd=str(tmp_path))
        utility = await host.new_session(cwd=str(tmp_path), utility=True)
        await host.prompt(**acp_params(request(utility, "background", "helper")))
        await host.prompt(**acp_params(request(main, "foreground", "main")))
        assert {item["sessionId"] for item in updates(host)} == {main.session_id}
        assert updates(host)[-1]["update"]["_meta"]["turnId"] == "main"
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_blocked_usage_does_not_hold_model_or_cancellation(tmp_path, monkeypatch, cancel):
    sending, release, started = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class StreamingModel:
        async def generate_stream(self, messages, tools=None, **kwargs):
            started.set()
            yield StreamEvent(type="text", delta="Working on the request.")
            await sending.wait()
            if cancel:
                await release.wait()
            yield StreamEvent(type="finish", finish_reason="stop", usage=TokenUsage(total_tokens=32100))

    host = make_host(tmp_path, StreamingModel(), context_window=128000)
    session = await host.new_session(cwd=str(tmp_path))
    original = host._conn.session_update

    async def send(session_id, update, **meta):
        if update.session_update == "usage_update" and not sending.is_set():
            sending.set()
            await release.wait()
        await original(session_id, update, **meta)

    host._conn.session_update = send
    # The producer must settle even when the consumer cannot time out yet.
    monkeypatch.setattr(host, "_SESSION_PROGRESS_TIMEOUT_SECONDS", 20)
    task = asyncio.create_task(host.prompt(**acp_params(request(session, "hello", "t1"))))
    try:
        await asyncio.wait_for(sending.wait(), 5)
        await asyncio.wait_for(started.wait(), 2)
        handle = host._sessions[session.session_id]._run_handle
        if cancel:
            await host.cancel(session.session_id)
        result = await asyncio.wait_for(handle.result(consume_events=False), 3)
        assert result.status == ("cancelled" if cancel else "completed")
        assert not task.done()
        release.set()
        response = await asyncio.wait_for(task, 5)
        assert response.stop_reason == ("cancelled" if cancel else "end_turn")
        if not cancel:
            assert updates(host)[-1]["update"]["used"] == 32100
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await host.aclose()


@pytest.mark.asyncio
async def test_usage_cooldown_is_independent_and_latest_snapshot_wins(tmp_path, monkeypatch):
    from tests.test_desktop_run_delivery import BurstKernel, make_adapter
    from box_agent.events import DoneEvent, ProgressEvent, StopReason

    attempts = []
    first_progress, second_progress = asyncio.Event(), asyncio.Event()

    class Kernel(BurstKernel):
        async def run(self):
            record = self.args["_services"].context_engine.context_usage_sink
            record(100)
            yield ProgressEvent(step=1, content="first")
            await first_progress.wait()
            record(200)
            yield ProgressEvent(step=2, content="second")
            await second_progress.wait()
            await asyncio.sleep(0.15)
            record(300)
            record(400)
            yield DoneEvent(stop_reason=StopReason.END_TURN, final_content="done")

    class Connection(DummyConn):
        async def session_update(self, session_id, update, **meta):
            if update.session_update == "usage_update":
                attempts.append(update.used)
                if len(attempts) == 1:
                    await asyncio.Event().wait()
            raw = getattr(update, "raw_output", None)
            if isinstance(raw, dict) and raw.get("type") == "agent_progress":
                (first_progress if raw["step"] == 1 else second_progress).set()
            await super().session_update(session_id, update, **meta)

    host, prompt = await make_adapter(tmp_path, monkeypatch, Kernel, Connection())
    host._sessions[prompt.sessionId].session_llm.context_window = 128000
    monkeypatch.setattr(host, "_SESSION_PROGRESS_TIMEOUT_SECONDS", 0.02)
    monkeypatch.setattr(host, "_SESSION_PROGRESS_RETRY_SECONDS", 0.1)
    try:
        response = await asyncio.wait_for(host.prompt(**acp_params(prompt)), 5)
        assert response.stop_reason == "end_turn"
        assert attempts == [100, 400]
        assert updates(host)[-1]["update"]["used"] == 400
        assert any((getattr(e.update, "raw_output", None) or {}).get("type") == "turn_usage"
                   for e in host._conn.updates)
    finally:
        await host.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(("fields", "expected"), [
    ({"completion_tokens": 500}, "estimated_input"),
    ({"output_tokens": 500, "total_tokens": -1}, "estimated_input"),
    ({"prompt_tokens": "8000", "total_tokens": 0}, "estimated_output"),
    ({"prompt_tokens": 8000}, "estimated_output"),
    ({"input_tokens": 8000, "prompt_tokens_details": {"cached_tokens": 6000}}, "estimated_output"),
    ({"total_tokens": 8500}, 8500),
    ({"prompt_tokens": 8000, "completion_tokens": 500}, 8500),
    ({"prompt_tokens": 8000, "completion_tokens": 500, "total_tokens": 9000}, 9000),
    ({"prompt_tokens": 8000, "total_tokens": 8000}, 8000),
    ({"completion_tokens": 500, "total_tokens": 500}, 500),
])
async def test_partial_usage_only_estimates_missing_display_component(tmp_path, fields, expected):
    from box_agent.llm.openai_client import _token_usage_from_openai
    from box_agent.llm.token_meter import record_usage
    from box_agent.run_observer import TokenUsageAccumulator

    usage = _token_usage_from_openai(fields)
    reported = usage.reported_usage()
    measured = usage.context_tokens

    class Model:
        async def generate_stream(self, messages, tools=None, **kwargs):
            yield StreamEvent(type="text", delta="A detailed response. " * 20)
            record_usage(usage)
            yield StreamEvent(type="finish", finish_reason="stop", usage=usage)

    host = make_host(tmp_path, Model(), context_window=128000)
    await initialize_display_host(host)
    try:
        session = await host.new_session(cwd=str(tmp_path))
        response = await host.prompt(**acp_params(request(session, "Explain the result.", "t1")))
        assert response.stop_reason == "end_turn"
        reply = host._sessions[session.session_id].agent.messages[-1]
        snapshot = reply.usage._request_snapshot
        used = updates(host)[-1]["update"]["used"]
        if expected == "estimated_input":
            assert used == snapshot.local_input_tokens + 500
        elif expected == "estimated_output":
            from box_agent.kernel.context_engine import _local_message_tokens, context_text_counter

            local_output = _local_message_tokens(reply, context_text_counter(host._sessions[session.session_id].agent.llm))
            assert used == 8000 + local_output
        else:
            assert used == expected
        assert reply.usage.context_tokens == measured
        assert reply.usage.reported_usage() == usage.reported_usage() == reported
        payloads = [getattr(e.update, "raw_output", None) for e in host._conn.updates]
        totals = [p["tokenUsage"] for p in payloads if isinstance(p, dict) and p.get("type") == "turn_usage"]
        # Preserve the existing observer fallback when the wire total is zero.
        original = TokenUsageAccumulator()
        original.add(reported)
        assert totals[-1] == original.as_payload()
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_output_only_usage_never_becomes_display_baseline(tmp_path):
    from box_agent.llm.openai_client import _token_usage_from_openai

    class Model:
        token_count_identity = ("openai", "https://example.invalid", "test")

        async def generate_stream(self, messages, tools=None, **kwargs):
            yield StreamEvent(type="text", delta="Done.")
            yield StreamEvent(type="finish", finish_reason="stop",
                              usage=_token_usage_from_openai({"output_tokens": 5}))

    host = make_host(tmp_path, Model(), context_window=128000)
    try:
        session = await host.new_session(cwd=str(tmp_path))
        await host.prompt(**acp_params(request(session, "Explain this. " * 1500, "t1")))
        await host.resume_session(str(tmp_path), session.session_id)
        assert updates(host)[-1]["update"]["used"] > 1500
        await host.prompt(**acp_params(request(session, "Continue.", "t2")))
        reply = host._sessions[session.session_id].agent.messages[-1]
        assert updates(host)[-1]["update"]["used"] == reply.usage._request_snapshot.local_input_tokens + 5
    finally:
        await host.aclose()


def test_anthropic_partial_display_includes_cache_without_changing_meter():
    from box_agent.kernel.context_engine import display_response_tokens
    from box_agent.llm.token_meter import TokenAccumulator

    usage = TokenUsage(input_tokens=1200, cache_read_input_tokens=600, cache_creation_input_tokens=200,
                       prompt_tokens=2000, total_tokens=2000)
    reply = Message(role="assistant", content="Done.", usage=usage)
    local_reply = display_response_tokens(reply.model_copy(update={"usage": None}), 0, None)
    assert display_response_tokens(reply, 9000, None) == 2000 + local_reply
    assert usage.context_tokens == 2000
    meter = TokenAccumulator()
    meter.add(usage)
    assert (meter.prompt_tokens, meter.completion_tokens, meter.total_tokens) == (2000, 0, 2000)
