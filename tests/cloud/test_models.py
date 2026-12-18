import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from box_agent.auth import current_request_org
from box_agent.cloud.__main__ import Settings
from box_agent.cloud.backend import BackendError
from box_agent.cloud.models import model_client, run_model
from box_agent.config import LLMConfig
from box_agent.schema import Message


GATEWAY = "https://code-test.xiaohuanxiong.com/api/web/llm/v2"


def config(base=GATEWAY):
    return LLMConfig(api_base=base, model="test-chat", provider="openai")


def bound_executor(grant):
    return SimpleNamespace(backend=SimpleNamespace(call=AsyncMock(return_value=grant)), batch=object())


@pytest.mark.asyncio
async def test_acp_authorization_references_all_original_turns_without_claiming_an_org():
    ex = bound_executor({"accessToken": "test-token", "orgCode": None})
    ex.batch = SimpleNamespace(events=[{"acp": {"turnId": turn, "payerKey": "never-forward"}}
                                       for turn in ("t1", "t2")])
    async with run_model(None, config(), ex):
        pass
    ex.backend.call.assert_awaited_once_with(ex.batch, "model.authorize",
                                             {"model": "test-chat", "turnIds": ["t1", "t2"]})


@pytest.mark.asyncio
async def test_hosted_sessions_have_independent_org_token_and_billing_headers(monkeypatch):
    monkeypatch.setenv("BOX_AGENT_RUNTIME_LOCATION", "cloud")
    calls = []

    async def reply(_, request):
        calls.append(request)
        return httpx.Response(200, request=request, json={
            "id": "test", "object": "chat.completion", "created": 0, "model": "test-chat",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
        })

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", reply)
    barrier = asyncio.Barrier(2)

    async def send(user, org):
        ex = bound_executor(dict(accessToken=user, orgCode=org, clientInfo={"name": user + "-client"}))
        async with run_model(None, config(), ex) as client:
            await asyncio.wait_for(barrier.wait(), 6)
            assert current_request_org() == (org or "")
            await client.generate([Message(role="user", content="hello")])
        assert current_request_org() is None
        ex.backend.call.assert_awaited_once_with(ex.batch, "model.authorize", {"model": "test-chat"})

    await asyncio.gather(send("first", "team-a"), send("second", None))
    assert len(calls) == 2
    expected = {"Bearer first": "team-a", "Bearer second": None}
    for request in calls:
        assert str(request.url) == GATEWAY + "/chat/completions"
        headers = request.headers
        user = headers["authorization"]
        assert headers.get("X-Org-Code") == expected[user]
        assert headers.get("X-Client-Name") == user.split()[1] + "-client"
        assert headers.get("X-Raccoon-Client-Type") == "web"
        assert b"Bearer" not in request.content


@pytest.mark.asyncio
@pytest.mark.parametrize("grant", [{}, {"accessToken": "user"}, {"accessToken": "", "orgCode": None},
                                  {"accessToken": "user", "orgCode": "wrong\nvalue"}])
async def test_bad_auth_does_not_fall_back_to_machine_identity(grant):
    with pytest.raises(BackendError):
        async with run_model(None, config(), bound_executor(grant)):
            pytest.fail("unauthorized model request")


@pytest.mark.asyncio
async def test_non_product_gateway_cannot_obtain_a_grant():
    invalid = config("https://xiaohuanxiong.com.example.org/api/web/llm/v2")
    ex = bound_executor({})
    with pytest.raises(BackendError):
        async with run_model(None, invalid, ex):
            pytest.fail("untrusted gateway")
    ex.backend.call.assert_not_awaited()
    with pytest.raises(ValueError):
        model_client(invalid, login="never-send")


def test_cloud_gateway_defaults_to_per_run_authorization(monkeypatch):
    for name, value in {"MODEL_URL": GATEWAY, "MODEL": "test", "DATABASE_URL": "postgres://db",
                        "REDIS_URL": "redis://redis", "BACKEND_URL": "https://two-c",
                        "SERVICE_TOKEN": "reserved", "CONCURRENCY": "50"}.items():
        monkeypatch.setenv("BOX_CLOUD_" + name, value)
    for name in ("MODEL_KEY", "MODEL_AUTH", "DB_POOL_SIZE", "PROVIDER"):
        monkeypatch.delenv("BOX_CLOUD_" + name, raising=False)
    settings = Settings.load()
    assert settings.model_auth == "2c" and not settings.llm.api_key
    assert settings.pool_size == 3 and settings.concurrency == 50
    monkeypatch.setenv("BOX_CLOUD_BACKEND_URL", "http://untrusted")
    with pytest.raises(ValueError, match="TLS"):
        Settings.load()
