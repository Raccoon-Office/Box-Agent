"""The producer never blocks foreground work or invents new plans after uncertainty."""

import asyncio
import hashlib
import json
from types import SimpleNamespace

import pytest

from box_agent.desktop_memory.experience import ExperienceRuntime
from box_agent.desktop_memory.transport import MemoryProxyError
from box_agent.schema import LLMResponse


@pytest.mark.parametrize("pipeline", [None, "desktop-experience-v1"])
async def test_unsupported_host_pipeline_never_runs_a_model_or_replays_writes(pipeline, caplog):
    transport, model, tasks = Transport(), Model(), set()
    original = transport.request

    async def request(operation, payload):
        result = await original(operation, payload)
        if payload["action"] == "claim" and result.get("job"):
            result["job"]["pipeline_version"] = pipeline
        return result

    transport.request = request
    runtime = ExperienceRuntime(transport)
    runtime.schedule("delivery", model, 100000, tasks)
    await finish(tasks)
    assert not model.calls
    assert [c["action"] for c in transport.calls] == ["claim"]
    assert "reason=unsupported_pipeline" in caplog.text
    runtime.close()


async def test_typed_experience_prompt_preserves_private_evidence_and_name_array_contract():
    transport, model, tasks = Transport(), Model(), set()
    runtime = ExperienceRuntime(transport)
    runtime.schedule("delivery", model, 100000, tasks)
    await finish(tasks)
    prompt = model.calls[0]["messages"][0].content
    assert all(value in prompt for value in ("user_preference", "round_experience", "operation_experience", '"scenario"', '"rationale"', '"entities":[]'))
    assert '"entity_ids":' not in prompt
    assert "not evidence of use" in prompt
    assert "preserve its memory_type, scenario, content and rationale exactly" in prompt
    assert all(call["pipeline_version"] == "desktop-experience-v2" for call in transport.calls)
    runtime.close()


class Transport:
    def __init__(self, *, frozen=False):
        self.calls = []
        self.claimed = False
        self.prompt = 'Fixed native data\nBEGIN EVIDENCE VIEW\n{"content":"synthetic preference"}\nEND EVIDENCE VIEW'
        self.frozen = frozen
        self.unknown = False
        self.proposal = None

    async def request(self, operation, payload):
        assert operation == 'experience/job'
        self.calls.append(payload)
        action = payload['action']
        if action == 'claim':
            if self.claimed:
                return {'job': None}
            self.claimed = True
            return {'job': {'event_id': 'event', 'lease_token': 'lease', 'pipeline_version': 'desktop-experience-v2', 'frozen': self.frozen}}
        assert payload['event_id'] == 'event' and payload['lease_token'] == 'lease'
        if action == 'model':
            return {'job': {'event_id': 'event', 'lease_token': 'lease', 'pipeline_version': 'desktop-experience-v2', 'model_prompt': self.prompt,
                            'model_input_sha256': hashlib.sha256(self.prompt.encode()).hexdigest()}}
        if action == 'propose':
            self.proposal = payload['proposal']
            return {'job': {'state': 'PROPOSED'}}
        if action == 'advance':
            return {'state': 'SAVING_FACTS', 'outcome': 'unknown'} if self.unknown else {'state': 'COMMITTED'}
        if action == 'fail':
            return {'state': 'FAILED'}
        return {'job': {'state': 'PROPOSED'}}


class Model:
    def __init__(self, content='{"facts":[],"observations":[]}'):
        self.content = content
        self.calls = []
        self.gate = None
        self.entered = asyncio.Event()
        self.finish_reason = 'stop'

    async def generate(self, **kwargs):
        assert kwargs['tools'] is None and kwargs['thinking_enabled'] is False
        assert not any(message.trace_redact_content for message in kwargs['messages'])
        self.calls.append(kwargs)
        self.entered.set()
        if self.gate:
            await self.gate.wait()
        return LLMResponse(content=self.content, finish_reason=self.finish_reason)


async def finish(tasks):
    await asyncio.gather(*tuple(tasks), return_exceptions=True)
    await asyncio.sleep(0)


async def test_more_without_jobs_backs_off_and_close_cancels_continuation(monkeypatch):
    transport, model, tasks, delays = Transport(), Model(), set(), []
    real_sleep = asyncio.sleep

    async def more(operation, payload):
        transport.calls.append(payload)
        return {"job": None, "more": True}

    async def pause(delay):
        delays.append(delay)

    transport.request = more
    runtime = ExperienceRuntime(transport)
    monkeypatch.setattr("box_agent.desktop_memory.experience.asyncio.sleep", pause)
    runtime.schedule("delivery", model, 100000, tasks)
    first = runtime.task
    await first
    await real_sleep(0)
    assert runtime.task is first and not runtime.again
    assert len(transport.calls) == 3 and delays == [0.1, 0.2, 0.4]
    timer = runtime._continuation
    assert timer is not None
    assert not model.calls
    runtime.close()
    assert timer.cancelled() and runtime._continuation is None


async def test_continuation_claims_fourth_page_without_a_new_turn(monkeypatch):
    transport, model, tasks = Transport(frozen=True), Model(), set()
    original = transport.request
    committed = asyncio.Event()
    pages = 0

    async def paginated(operation, payload):
        nonlocal pages
        if payload["action"] == "claim":
            pages += 1
            if pages <= 3:
                transport.calls.append(payload)
                return {"job": None, "more": True}
        result = await original(operation, payload)
        if payload["action"] == "advance":
            committed.set()
        return result

    transport.request = paginated
    monkeypatch.setattr("box_agent.desktop_memory.experience._PAGE_RETRY_DELAY", 0.001)
    runtime = ExperienceRuntime(transport)
    try:
        runtime.schedule("delivery", model, 100000, tasks)
        await asyncio.wait_for(committed.wait(), 2)
        assert pages >= 4
        assert not model.calls
        await finish(tasks)
        assert runtime._continuation is None
    finally:
        runtime.close()


async def test_continuation_processes_fourth_ready_job_without_a_new_turn(monkeypatch):
    tasks, completed = set(), []
    done = asyncio.Event()

    class QueuedTransport:
        async def request(self, operation, payload):
            if payload["action"] == "claim":
                if len(completed) == 4:
                    return {"job": None}
                return {"job": {"event_id": str(len(completed)), "lease_token": "lease",
                                "pipeline_version": "desktop-experience-v2", "frozen": True}}
            if payload["action"] == "advance":
                completed.append(payload["event_id"])
                if len(completed) == 4:
                    done.set()
                return {"state": "COMMITTED"}
            return {}

    monkeypatch.setattr("box_agent.desktop_memory.experience._PAGE_RETRY_DELAY", 0.001)
    runtime = ExperienceRuntime(QueuedTransport())
    try:
        runtime.schedule("delivery", Model(), 100000, tasks)
        await asyncio.wait_for(done.wait(), 2)
        await finish(tasks)
        assert completed == ["0", "1", "2", "3"]
        assert runtime._continuation is None
    finally:
        runtime.close()


async def test_new_turn_replaces_pending_continuation_without_duplicate_scans(monkeypatch):
    transport, model, tasks = Transport(), Model(), set()
    pages = 0

    async def claim(operation, payload):
        nonlocal pages
        pages += 1
        return {"job": None, "more": pages <= 3}

    transport.request = claim
    monkeypatch.setattr("box_agent.desktop_memory.experience._PAGE_RETRY_DELAY", 0.05)
    runtime = ExperienceRuntime(transport)
    try:
        runtime.schedule("first", model, 100000, tasks)
        await runtime.task
        await asyncio.sleep(0)
        timer = runtime._continuation
        assert timer is not None
        runtime.schedule("second", model, 100000, tasks)
        assert timer.cancelled()
        await runtime.task
        await asyncio.sleep(0.06)
        assert pages == 4
        assert runtime._continuation is None
    finally:
        runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("code,outcome,status", [
    ("MEMORY_PROXY_UNAVAILABLE", "not_sent", None),
    ("MEMORY_PROXY_UNAVAILABLE", "unknown", None),
    ("MEMORY_PROXY_INVALID_RESPONSE", "unknown", 503),
    ("RESULT_UNKNOWN", "unknown", 409),
])
async def test_transient_claim_failure_resumes_without_a_new_turn(monkeypatch, code, outcome, status):
    calls, tasks = [], set()
    committed = asyncio.Event()

    class RecoveringTransport:
        async def request(self, operation, payload):
            action = payload["action"]
            calls.append(action)
            if action == "claim":
                if calls.count("claim") == 1:
                    raise MemoryProxyError(code, outcome=outcome, status=status)
                if committed.is_set():
                    return {"job": None}
                return {"job": {"event_id": "event", "lease_token": "lease",
                                "pipeline_version": "desktop-experience-v2", "frozen": True}}
            if action == "advance":
                committed.set()
                return {"state": "COMMITTED"}
            return {}

    monkeypatch.setattr("box_agent.desktop_memory.experience._PAGE_RETRY_DELAY", 0.001)
    monkeypatch.setattr("box_agent.desktop_memory.experience._LEASE_RECOVERY_DELAY", 0.02)
    runtime = ExperienceRuntime(RecoveringTransport())
    model = Model()
    try:
        runtime.schedule("delivery", model, 100000, tasks)
        await asyncio.wait_for(committed.wait(), 1)
        await finish(tasks)
        assert calls[:4] == ["claim", "claim", "renew", "advance"]
        assert not model.calls
    finally:
        runtime.close()


@pytest.mark.asyncio
async def test_new_turn_does_not_cancel_unknown_claim_lease_recovery(monkeypatch):
    calls, tasks = [], set()
    committed = asyncio.Event()

    class TransportWithLease:
        async def request(self, operation, payload):
            action = payload["action"]
            calls.append(action)
            if action == "claim":
                if calls.count("claim") == 1:
                    raise MemoryProxyError("MEMORY_PROXY_UNAVAILABLE", outcome="unknown")
                if calls.count("claim") == 2 or committed.is_set():
                    return {"job": None}
                return {"job": {"event_id": "event", "lease_token": "lease",
                                "pipeline_version": "desktop-experience-v2", "frozen": True}}
            if action == "advance":
                committed.set()
                return {"state": "COMMITTED"}
            return {}

    monkeypatch.setattr("box_agent.desktop_memory.experience._PAGE_RETRY_DELAY", 0.001)
    monkeypatch.setattr("box_agent.desktop_memory.experience._LEASE_RECOVERY_DELAY", 0.05)
    runtime = ExperienceRuntime(TransportWithLease())
    model = Model()
    try:
        runtime.schedule("first", model, 100000, tasks)
        await runtime.task
        await asyncio.sleep(0)
        runtime.schedule("second", model, 100000, tasks)
        await asyncio.wait_for(committed.wait(), 1)
        assert calls.count("claim") >= 3
        assert not model.calls
    finally:
        runtime.close()


@pytest.mark.parametrize("state", ["UNRECOGNIZED_PRIVATE_STATE", "SAVING_FACTS"])
async def test_unknown_stage_stops_and_known_stages_back_off(monkeypatch, caplog, state):
    transport, model, tasks, delays = Transport(frozen=True), Model(), set(), []
    original = transport.request
    advances = 0

    async def advance(operation, payload):
        nonlocal advances
        if payload["action"] == "advance":
            transport.calls.append(payload)
            advances += 1
            return {"state": state if advances == 1 else "COMMITTED"}
        return await original(operation, payload)

    async def pause(delay):
        delays.append(delay)

    transport.request = advance
    monkeypatch.setattr("box_agent.desktop_memory.experience.asyncio.sleep", pause)
    runtime = ExperienceRuntime(transport)
    runtime.schedule("delivery", model, 100000, tasks)
    await runtime.task
    assert advances == (1 if state.startswith("UNRECOGNIZED") else 2)
    assert delays == ([] if advances == 1 else [0.1])
    if advances == 1:
        assert "reason=unexpected_state" in caplog.text and state not in caplog.text
    assert not model.calls
    runtime.close()


@pytest.mark.asyncio
async def test_producer_consumes_the_exact_native_prompt_without_tools_or_main_history():
    transport, model, tasks = Transport(), Model(), set()
    runtime = ExperienceRuntime(transport)
    runtime.schedule('delivery-session', model, 100000, tasks)
    await finish(tasks)
    assert len(model.calls) == 1
    assert model.calls[0]['messages'][1].content == transport.prompt
    assert transport.proposal == {'facts': [], 'observations': []}
    assert [item['action'] for item in transport.calls] == ['claim', 'model', 'propose', 'renew', 'advance', 'claim']
    runtime.close()


async def test_background_experience_keeps_inherited_trace_and_exact_model_payloads(tmp_path, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_LOG_FULL_PAYLOAD", "1")
    from box_agent.llm.llm_wrapper import LLMClient
    from box_agent.schema import LLMProvider
    from box_agent.session_trace import (
        SessionTraceWriter, emit_session_trace, reset_session_trace_writer, set_session_trace_writer,
    )

    class Provider(Model):
        retry_callback = None

        async def generate(self, messages, tools=None, **kwargs):
            return await super().generate(messages=messages, tools=tools, **kwargs)

    transport, provider, tasks = Transport(), Provider(), set()
    provider.gate = asyncio.Event()
    client = LLMClient(api_key="test-only", provider=LLMProvider.OPENAI, model="fixture-model")
    client._client = provider
    runtime = ExperienceRuntime(transport)
    inherited = SessionTraceWriter(session_id="origin-session", acp_session_id="origin-acp",
                                   trace_dir=tmp_path, enabled=True)
    unrelated = SessionTraceWriter(session_id="other-session", acp_session_id="other-acp",
                                  trace_dir=tmp_path, enabled=True)
    token = set_session_trace_writer(inherited, turn_id="foreground-turn")
    try:
        runtime.schedule("delivery-session", client, 100000, tasks)
    finally:
        reset_session_trace_writer(token)
    token = set_session_trace_writer(unrelated, turn_id="other-turn")
    try:
        await asyncio.wait_for(provider.entered.wait(), 1)
        emit_session_trace("caller.after_schedule", data={"content": "unrelated caller"})
        provider.gate.set()
        await finish(tasks)
    finally:
        reset_session_trace_writer(token)
        runtime.close()

    records = [json.loads(line) for line in inherited.file_path.read_text().splitlines()]
    request = next(row for row in records if row["event"] == "llm.request")
    response = next(row for row in records if row["event"] == "llm.response")
    assert "caller.after_schedule" not in {row["event"] for row in records}
    assert request["session_id"] == response["session_id"] == "origin-session"
    assert request["acp_session_id"] == response["acp_session_id"] == "origin-acp"
    assert request["turn_id"] == response["turn_id"] == "event"
    assert request["llm_call_id"] == response["llm_call_id"]
    assert request["data"]["request_session_id"] == "delivery-session"
    assert request["data"]["call_kind"] == "memory_experience"
    expected = []
    for message in provider.calls[0]["messages"]:
        recorded = message.model_dump(exclude_none=True, exclude={"host_connector_status"})
        if message.role == "user":
            recorded["source"] = message.source
        expected.append(recorded)
    assert request["data"]["messages"] == expected
    assert request["data"]["messages"][1]["content"] == transport.prompt
    assert response["data"]["content"] == provider.content
    assert transport.proposal == json.loads(provider.content)
    assert all(row["data"].get("payload_redacted") is None for row in records)
    assert [json.loads(line)["event"] for line in unrelated.file_path.read_text().splitlines()] == ["caller.after_schedule"]
    assert [item["action"] for item in transport.calls] == ["claim", "model", "propose", "renew", "advance", "claim"]


@pytest.mark.asyncio
async def test_scheduling_is_nonblocking_and_cancellation_keeps_the_started_model_attempt_for_host_recovery():
    transport, model, tasks = Transport(), Model(), set()
    model.gate = asyncio.Event()
    runtime = ExperienceRuntime(transport)
    assert runtime.schedule('delivery', model, 100000, tasks) is None
    await asyncio.wait_for(model.entered.wait(), 1)
    assert not runtime.task.done()
    runtime.close()
    await finish(tasks)
    assert not any(call['action'] in {'propose', 'fail', 'advance'} for call in transport.calls)


@pytest.mark.asyncio
async def test_all_session_producers_share_one_model_slot():
    first, second, tasks = Model(), Model(), set()
    first.gate = asyncio.Event()
    a, b = ExperienceRuntime(Transport()), ExperienceRuntime(Transport())
    a.schedule('first', first, 100000, tasks)
    await first.entered.wait()
    b.schedule('second', second, 100000, tasks)
    await asyncio.sleep(0)
    assert not second.entered.is_set()
    first.gate.set()
    await finish(tasks)
    assert second.entered.is_set()
    a.close(); b.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('output', ['{"facts":[],"facts":[],"observations":[]}', '{"facts":NaN,"observations":[]}', '```json\n{}\n```', 'x' * (64 * 1024 + 1)])
async def test_invalid_or_oversized_output_uses_host_attempt_policy_without_persisting_a_proposal(output):
    transport, model, tasks = Transport(), Model(output), set()
    runtime = ExperienceRuntime(transport)
    runtime.schedule('delivery', model, 100000, tasks)
    await finish(tasks)
    assert transport.proposal is None
    failure = next(call for call in transport.calls if call['action'] == 'fail')
    assert failure['reason'] == 'invalid_model_output'
    assert len(model.calls) == 1
    runtime.close()


@pytest.mark.asyncio
async def test_unknown_stage_recovery_skips_model_generation_and_never_starts_a_new_stage():
    transport, model, tasks = Transport(frozen=True), Model(), set()
    transport.unknown = True
    runtime = ExperienceRuntime(transport)
    runtime.schedule('delivery', model, 100000, tasks)
    await finish(tasks)
    assert not model.calls
    assert [call['action'] for call in transport.calls] == ['claim', 'renew', 'advance']
    runtime.close()


@pytest.mark.asyncio
async def test_a_small_real_input_budget_rejects_before_any_model_request():
    transport, model, tasks = Transport(), Model(), set()
    runtime = ExperienceRuntime(transport)
    runtime.schedule('delivery', model, 1, tasks)
    await finish(tasks)
    assert not model.calls
    assert next(call for call in transport.calls if call['action'] == 'fail')['reason'] == 'model_context_too_large'
    runtime.close()


@pytest.mark.asyncio
async def test_uncertain_proposal_receipt_does_not_rerun_the_model_or_replace_the_candidate():
    transport, model, tasks = Transport(), Model(), set()
    actual = transport.request
    async def interrupted(operation, payload):
        if payload['action'] == 'propose':
            transport.calls.append(payload)
            raise MemoryProxyError('RESULT_UNKNOWN', outcome='unknown')
        if payload['action'] == 'fail':
            transport.calls.append(payload)
            raise MemoryProxyError('RECONCILIATION_REQUIRED', outcome='unknown')
        return await actual(operation, payload)
    transport.request = interrupted
    runtime = ExperienceRuntime(transport)
    runtime.schedule('delivery', model, 100000, tasks)
    await finish(tasks)
    assert len(model.calls) == 1
    assert not any(call['action'] == 'fail' for call in transport.calls)
    assert not any(call['action'] == 'advance' for call in transport.calls)
    runtime.close()
