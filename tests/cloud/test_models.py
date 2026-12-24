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
    monkeypatch.setenv("BOX_CLOUD_MONGO_URI", "mongodb://logs")
    monkeypatch.setenv("BOX_CLOUD_MONGO_DATABASE", "agent_logs")
    for name, value in {"MODEL_URL": GATEWAY, "MODEL": "test", "DATABASE_URL": "postgres://db",
                        "BACKEND_URL": "https://two-c",
                        "SERVICE_TOKEN": "reserved", "CONCURRENCY": "50"}.items():
        monkeypatch.setenv("BOX_CLOUD_" + name, value)
    for name in ("MODEL_KEY", "MODEL_AUTH", "DB_POOL_SIZE", "PROVIDER", "LOG_BACKEND", "LOG_COMPACT_MODE",
                 "LOG_COMPACT_INTERVAL", "LOG_GC"):
        monkeypatch.delenv("BOX_CLOUD_" + name, raising=False)
    settings = Settings.load()
    assert settings.model_auth == "2c" and not settings.llm.api_key
    assert settings.pool_size == 3 and settings.concurrency == 50
    monkeypatch.delenv("BOX_CLOUD_CONCURRENCY")
    assert Settings.load().concurrency == 32
    assert settings.mongo_database == "agent_logs" and "mongodb://" not in repr(settings)
    assert settings.compact_mode == "preview" and not settings.compact_interval and not settings.collect_retired
    monkeypatch.setenv("BOX_CLOUD_LOG_GC", "on")
    with pytest.raises(ValueError, match="LOG_GC"):
        Settings.load()
    monkeypatch.setenv("BOX_CLOUD_LOG_COMPACT_MODE", "apply")
    monkeypatch.setenv("BOX_CLOUD_LOG_COMPACT_INTERVAL", "60")
    assert Settings.load().collect_retired
    monkeypatch.delenv("BOX_CLOUD_LOG_GC")
    monkeypatch.delenv("BOX_CLOUD_MONGO_URI")
    with pytest.raises(ValueError, match="MONGO_URI"):
        Settings.load()
    monkeypatch.setenv("BOX_CLOUD_LOG_BACKEND", "sql")
    assert not Settings.load().mongo_uri
    for invalid in ("ws://example.org", "wss://user:pw@example.org", "wss://example.org/?secret=1"):
        monkeypatch.setenv("BOX_CLOUD_GATEWAY_URL", invalid)
        with pytest.raises(ValueError, match="GATEWAY_URL"):
            Settings.load()
    monkeypatch.setenv("BOX_CLOUD_GATEWAY_URL", "wss://example.org/gateway")
    assert Settings.load().gateway_url == "wss://example.org/gateway"
    monkeypatch.setenv("BOX_CLOUD_BACKEND_URL", "http://untrusted")
    with pytest.raises(ValueError, match="TLS"):
        Settings.load()


@pytest.mark.parametrize("internal,provider", [
    (True, "openai"), (True, "anthropic"), (False, "openai"),
])
def test_only_dedicated_runner_freezes_imports_before_serving(monkeypatch, internal, provider):
    from box_agent.cloud import __main__ as main

    order = []
    settings = SimpleNamespace(llm=SimpleNamespace(provider=provider),
                               mongo_uri="test" if provider == "openai" else "")
    monkeypatch.setattr(main, "import_module", order.append)
    monkeypatch.setenv("BOX_AGENT_RUNTIME_LOCATION", "test")
    monkeypatch.setattr(main, "sys", SimpleNamespace(
        argv=["cloud", "--internal-runner"] if internal else ["cloud"], stderr=None))
    monkeypatch.setattr(main.Settings, "load", lambda: settings)
    monkeypatch.setattr(main, "gc", SimpleNamespace(
        collect=lambda: order.append("collect"), freeze=lambda: order.append("freeze")))

    async def serve(configuration, *, internal):
        assert configuration is settings
        order.append("serve")

    monkeypatch.setattr(main, "serve", serve)
    main.main()
    modules = (["pymongo", "box_agent.llm.openai_client", "openai.resources.chat.completions"]
               if provider == "openai" else ["box_agent.llm.anthropic_client"])
    assert order == (["psycopg_pool", *modules, "collect", "freeze", "serve"]
                     if internal else ["serve"])
