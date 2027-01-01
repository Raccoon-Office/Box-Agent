"""Exercise the background worker through the OpenAI SDK without network access."""

import asyncio
import json
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
from openai import AsyncOpenAI

from box_agent.llm import OpenAIClient, SessionBoundLLM
from box_agent.plugins.self_evolve.config import SelfEvolveConfig
from box_agent.plugins.self_evolve.extractor import UtilityModel
from box_agent.plugins.self_evolve.models import LearningSource
from box_agent.retry import RetryConfig
from box_agent.schema import LLMResponse
from box_agent.session_log import SessionLog
from tests.test_self_evolve_local_queue import close_qa, runtime_at


@pytest.mark.parametrize("hosted", [True, False])
@pytest.mark.parametrize("request_session_id", [None, "sdk-upstream", ""])
async def test_recovered_learning_uses_source_session_on_wire(tmp_path, hosted, request_session_id):
    url = "https://xiaohuanxiong.com/v1" if hosted else "https://external.invalid/v1"
    sent = []

    def respond(request):
        sent.append(request.headers)
        payload = json.loads(json.loads(request.content)["messages"][1]["content"])
        if "failed_round" in payload:
            result = {"facts": [{"content": "fixture"}]}
        else:
            result = {"observations": [], "reason": "fixture"}
        return httpx.Response(200, json={
            "id": "chatcmpl-test", "object": "chat.completion", "created": 0, "model": "offline",
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": json.dumps(result)}}],
        })

    client = OpenAIClient(api_key="test", api_base=url, model="offline", retry_config=RetryConfig(enabled=False))
    await client.client.close()
    client.client = AsyncOpenAI(api_key="test", base_url=url, http_client=httpx.AsyncClient(
        transport=httpx.MockTransport(respond)))
    llm = SessionBoundLLM(client)
    llm.set_request_context(session_id="source", turn_id="original-turn")
    log = SessionLog.create(tmp_path / "logs", session_id="source", cwd=tmp_path)
    original = runtime_at(tmp_path)
    resumed = runtime_at(tmp_path)
    try:
        await original.start(llm, log)
        await original.drain()
        await original.aclose()
        await original.drain()
        close_qa(log, 1, "missing-tool", original.scope, model=llm, request_session_id=request_session_id)
        log.close()
        llm.set_request_context(session_id="other", turn_id="other-turn")
        await resumed.start(llm)
        await resumed.drain()
        job, = resumed.store.jobs()
        assert job["state"] == "completed", job.get("error")
        await resumed.reextract_facts(job["qa_id"], identity="manual-correction")
        assert len(sent) == 3
        if hosted:
            assert [h["X-RACCOON-Call-Kind"] for h in sent] == [
                "experience_extract", "experience_consolidate", "experience_extract",
            ]
            expected = "source" if request_session_id is None else request_session_id or None
            assert [h.get("X-RACCOON-Session-ID") for h in sent] == [expected] * 3
            turns = {UUID(h["X-RACCOON-Turn-ID"]) for h in sent}
            assert len(turns) == 3
            assert all(turn.version == 5 for turn in turns)
        else:
            assert not any(k.startswith(("x-raccoon-", "x-client-")) for h in sent for k in h)
    finally:
        await resumed.aclose()
        await resumed.drain()
        await client.client.close()


async def test_learning_turns_are_stable_per_operation_and_do_not_mutate_the_session():
    sent = []

    async def generate(messages, tools, **kwargs):
        sent.append((kwargs["session_id"], kwargs["turn_id"]))
        return LLMResponse(content="{}", finish_reason="stop")

    llm = SessionBoundLLM(SimpleNamespace(model="offline", generate=generate))
    llm.set_request_context(session_id="foreground", turn_id="foreground-turn")
    model = UtilityModel(llm, SelfEvolveConfig())
    source = LearningSource("source", "qa")

    async def extract(i):
        await model.ask("test", {}, call_kind="experience_extract", source=source, operation_id=str(i))

    await asyncio.gather(*(extract(i) for i in range(100)))
    assert len(set(sent)) == 100
    assert {sid for sid, _ in sent} == {"source"}
    await extract(0)
    assert sent[-1] in sent[:-1]
    await llm.generate([])
    assert sent[-1] == ("foreground", "foreground-turn")


@pytest.mark.parametrize("broken_logger", [False, True])
async def test_missing_session_only_warns_and_does_not_retry_or_skip(monkeypatch, caplog, broken_logger):
    sent = []

    async def generate(messages, *, call_kind, **kwargs):
        sent.append(kwargs)
        return LLMResponse(content="{}", finish_reason="stop")

    if broken_logger:
        def broken(*args, **kwargs):
            raise OSError("log unavailable")

        monkeypatch.setattr("box_agent.plugins.self_evolve.extractor._log.warning", broken)
    model = UtilityModel(SimpleNamespace(model="offline", generate=generate), SelfEvolveConfig())
    for job in ({"qa_id": "qa"}, {"qa_id": "qa", "session_id": "  "}):
        await model.ask("test", {}, call_kind="experience_extract",
                        source=LearningSource.from_job(job), operation_id="window")
    assert len(sent) == 2
    assert all("session_id" not in kwargs for kwargs in sent)
    assert sent[0]["turn_id"] == sent[1]["turn_id"]
    if not broken_logger:
        warnings = [r for r in caplog.records if "llm_request_missing_session_id" in r.getMessage()]
        assert len(warnings) == 1
        assert warnings[0].call_kind == "experience_extract"
        assert warnings[0].action == "continue"
