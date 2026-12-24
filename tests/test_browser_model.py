import json

import httpx
import pytest

from box_agent.browser_host.model import TEST_GATEWAY, catalog, generate, validate_selection
from box_agent.schema import Message

pytestmark = pytest.mark.asyncio


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    auth = tmp_path / "auth.json"
    auth.with_name("config.yaml").write_text(f"api_base: {TEST_GATEWAY}")
    auth.write_text('{"token":"fixture","office_identity":"team"}')
    seen = []

    def params(disable):
        return {"raccoon_thinking": {
            "supported": True, "can_disable": disable, "secret": "private",
            "default_level": "off" if disable else "level_1",
            "display_levels": [{"value": f"level_{n}", "label": str(n)} for n in [1, 3, 5]],
        }}

    chat = {"type": "chat", "default_model": "alias", "models": [
        {"name": "alias", "model_name": "one", "params": params(True), "tags": ["auto"]},
        {"name": "two", "description": "Raccoon-Work", "params": params(False)},
        {"name": "hidden", "visible": False},
        {"name": "plain"},
    ]}

    async def capture(self, request):
        seen.append(request)
        assert request.url.host == "code-test.xiaohuanxiong.com"
        if request.method == "GET":
            return httpx.Response(200, json={"code": 0, "data": {"categories": [chat]}})
        chunk = {
            "id": "chatcmpl-1", "created": 0, "model": "one", "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {"content": "done"}, "finish_reason": "stop"}],
        }
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"},
            text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n",
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", capture)
    return auth, seen


async def test_picker_and_sdk_use_the_same_ids_and_allowed_levels(gateway):
    auth, seen = gateway
    choices = await catalog(auth, "plain")
    assert choices["defaultModel"] == "one"
    assert [m["name"] for m in choices["models"]] == ["one", "two", "plain"]
    assert "private" not in str(choices)
    assert str(seen[0].url) == TEST_GATEWAY + "/model_catalog"
    assert seen[0].headers["X-Org-Code"] == "team"
    for name, level in (("two", "level_5"), ("one", "off"), ("one", "level_3")):
        settings = await validate_selection(auth, "plain", {
            "model": name, "raccoonThinkingLevel": level,
            "api_base": "https://invalid.example", "api_key": "override",
        })
        assert settings["thinkingEnabled"] == (level != "off")
        events = [e async for e in generate(
            [Message(role="user", content="hello")], [], "plain", "turn", auth, selection=settings,
        )]
        assert events
        assert seen[-1].headers["authorization"] == "Bearer fixture"
        assert str(seen[-1].url) == TEST_GATEWAY + "/chat/completions"
        body = json.loads(seen[-1].content)
        assert body["model"] == name
        assert body["raccoon_thinking_level"] == level
    assert len(seen) == 4


@pytest.mark.parametrize("choice", [
    {"model": "hidden"}, {"model": "alias"}, {"model": "Raccoon-Work"},
    {"model": "two", "raccoonThinkingLevel": "off"},
    {"model": "one", "raccoonThinkingLevel": "level_2"},
    {"model": "one", "reasoningEffort": "high"},
    {"model": "plain", "thinkingEnabled": True},
    {"model": "two", "thinkingEnabled": False},
])
async def test_reject_unavailable_choices(gateway, choice):
    auth, seen = gateway
    with pytest.raises(ValueError):
        await validate_selection(auth, "plain", choice)
    assert len(seen) == 1


async def test_login_or_org_change_invalidates_cached_catalog(gateway):
    auth, seen = gateway
    await catalog(auth, "plain")
    auth.with_name("config.yaml").write_text(f"api_base: {TEST_GATEWAY}")
    auth.write_text('{"token":"other","office_identity":"team"}')
    await catalog(auth, "plain")
    auth.with_name("config.yaml").write_text(f"api_base: {TEST_GATEWAY}")
    auth.write_text('{"token":"other","office_identity":"personal"}')
    await catalog(auth, "plain")
    assert len(seen) == 3
    assert seen[1].headers["authorization"] == "Bearer other"
    assert "X-Org-Code" not in seen[2].headers


async def test_catalog_redirect_never_follows_or_fabricates_choices(gateway, monkeypatch):
    auth, seen = gateway

    async def redirect(self, request):
        seen.append(request)
        return httpx.Response(307, headers={"Location": "https://invalid.example"})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", redirect)
    with pytest.raises(ValueError):
        await catalog(auth, "plain")
    assert len(seen) == 1
