"""Endpoint-specific reasoning compatibility is applied at the provider wire."""

import json
from contextlib import asynccontextmanager

import httpx
import pytest
from openai import AsyncOpenAI, UnprocessableEntityError
from pydantic import ValidationError

from box_agent.config import Config
from box_agent.llm import LLMClient, SessionBoundLLM
from box_agent.retry import RetryConfig
from box_agent.schema import LLMProvider, Message


MODEL = "SenseNova-Flash-Lite-test"


@asynccontextmanager
async def wire_client(*, policy=None, reject=False, model=MODEL, respond=None):
    requests = []

    def handle(request):
        payload = json.loads(request.content)
        requests.append(payload)
        if respond is not None:
            return respond(payload)
        if reject:
            return httpx.Response(422, json={"error": {
                "message": "reasoning_effort is invalid; the model service could not complete this request",
                "type": "invalid_request_error",
            }})
        choice = {"index": 0, "finish_reason": "stop"}
        body = {"id": "test-response", "created": 1, "model": model, "choices": [choice]}
        if payload.get("stream"):
            choice["delta"] = {"content": "OK"}
            body["object"] = "chat.completion.chunk"
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  text="data: " + json.dumps(body) + "\n\ndata: [DONE]\n\n")
        choice["message"] = {"role": "assistant", "content": '{"continue": false}'}
        body["object"] = "chat.completion"
        return httpx.Response(200, json=body)

    client = LLMClient(api_key="test", provider=LLMProvider.OPENAI,
                       api_base="https://inference.example/v1", model=model,
                       retry_config=RetryConfig(max_retries=2, initial_delay=0, max_delay=0),
                       reasoning_effort_when_disabled=policy)
    original = client._client.client
    client._client.client = AsyncOpenAI(api_key="test", base_url=client.api_base,
        max_retries=0, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    try:
        yield client, requests
    finally:
        await client._client.client.close()
        await original.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("policy,enabled,expected", [
    (None, False, "none"), ("none", False, "none"), ("low", False, "low"), ("low", True, "high"),
])
async def test_endpoint_policy_changes_only_disabled_reasoning_wire(stream, policy, enabled, expected):
    async with wire_client(policy=policy) as (client, requests):
        bound = client.for_model(MODEL + "-child")
        if stream:
            events = [event async for event in bound.generate_stream(
                [Message(role="user", content="hello")], thinking_enabled=enabled)]
            assert events[-1].type == "finish"
        else:
            await bound.generate([Message(role="user", content="hello")], thinking_enabled=enabled)
        assert len(requests) == 1
        assert requests[0]["reasoning_effort"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("with_tools", [False, True])
@pytest.mark.parametrize("model", [
    "gpt-6-luna", "gpt-6-luna/azure_L/qwb", "gpt-6-sol",
    "openai/gpt-6-sol-2026-09-01",
])
async def test_gpt6_chat_function_tools_require_explicit_none(
    stream, enabled, with_tools, model,
):
    tool = {"type": "function", "function": {
        "name": "echo", "description": "Return the supplied value.",
        "parameters": {"type": "object", "properties": {"value": {"type": "string"}}},
    }}
    async with wire_client(model=model, policy="low") as (client, requests):
        messages = [Message(role="user", content="hello")]
        kwargs = {"tools": [tool] if with_tools else None, "thinking_enabled": enabled}
        if stream:
            events = [event async for event in client.generate_stream(messages, **kwargs)]
            assert events[-1].type == "finish"
        else:
            response = await client.generate(messages, **kwargs)
            assert response.content
        assert len(requests) == 1
        payload = requests[0]
        if with_tools:
            assert payload["reasoning_effort"] == "none"
            assert payload["tools"] == [tool]
        elif enabled:
            assert payload["reasoning_effort"] == "max"
        else:
            assert "reasoning_effort" not in payload


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("model,enabled_effort,disabled_effort", [
    ("gpt-5.6", "max", None),
    ("gpt-5.6-sol", "max", None),
    ("gpt-5.6-terra", "max", None),
    ("gpt-5.6-luna", "max", None),
    ("gpt-6-astra", "max", None),
    ("gpt-6.1-sol", "max", None),
    ("gpt-6.1-terra", "max", None),
    ("openai/gpt-6.1-sol-2026-10-01", "max", None),
    ("vendor/gpt-5.6-luna/azure_L/qwb", "max", None),
    ("kimi-k3.1-pro", "max", None),
    (" SN-Kimi-K3.1-Pro-Highspeed ", "max", None),
    ("glm-5.2", "max", None),
    ("sn-glm-5-2", "max", None),
    ("glm-5.3-flash", "max", "low"),
    ("deepseek-v4-pro", "max", None),
    ("deepseek-v4-flash", "max", None),
    ("deepseek-v4.1-flash", "max", None),
    ("sn-deepseek-v4-1-flash-261017", "max", None),
    ("deepseek-flash", "max", None),
    ("sensenova-6.8-flash-lite", "max", "none"),
    ("SN-SenseNova-6-8-Flash-Lite", "max", "none"),
    ("gpt-5.5", "high", None),
    ("gpt-5.6-unknown", "high", None),
    ("gpt-6.1-solstice", "high", None),
    ("glm-5.20", "high", None),
    ("deepseek-v3.2", None, None),
    ("deepseek-v40-pro", None, None),
    ("kimi-k2.5", "high", None),
    ("gemini-3.1-pro", "high", None),
    ("SenseNova-Flash-Lite-test", "high", "none"),
    ("SenseNova-Flash-Lite-20260727-v39-fp8-step4k-dpov2-mtp", "high", "low"),
    ("qwen3.8-max", None, None),
    ("doubao-seed-evolving", None, None),
])
async def test_model_effort_is_compatible_with_enabled_and_disabled_thinking(
    stream, enabled, model, enabled_effort, disabled_effort,
):
    async with wire_client(model=model) as (client, requests):
        messages = [Message(role="user", content="hello")]
        if stream:
            events = [event async for event in client.generate_stream(
                messages, thinking_enabled=enabled)]
            assert events[-1].type == "finish"
        else:
            await client.generate(messages, thinking_enabled=enabled)
        assert len(requests) == 1
        payload = requests[0]
        expected = enabled_effort if enabled else disabled_effort
        if expected is None:
            assert "reasoning_effort" not in payload
        else:
            assert payload["reasoning_effort"] == expected
        if "deepseek" in model:
            assert payload["extra_body"] == {
                "thinking": {"type": "enabled" if enabled else "disabled"},
            }


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("model", ["sn-deepseek-v4-1-flash-1214", "doubao-seed"])
@pytest.mark.parametrize("trusted", [True, False])
async def test_private_proxy_thinking_wire_body(monkeypatch, stream, enabled, model, trusted):
    monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", "true")
    monkeypatch.setenv("RACCOON_PRIVATE_OFFICE_URL",
                       "https://inference.example/v1" if trusted else "https://other.example/v1")
    async with wire_client(model=model) as (client, requests):
        messages = [Message(role="user", content="hello")]
        if stream:
            async for _ in client.generate_stream(messages, thinking_enabled=enabled):
                pass
        else:
            await client.generate(messages, thinking_enabled=enabled)

        payload, = requests
        switch = {"type": "enabled" if enabled else "disabled"}
        if trusted:
            assert payload["thinking"] == switch
            assert "extra_body" not in payload
        else:
            assert payload["extra_body"] == {"thinking": switch}
            assert "thinking" not in payload
        assert payload.get("reasoning_effort") == ("max" if enabled and "deepseek" in model else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_deterministic_422_is_not_retried_even_with_transient_words(stream):
    async with wire_client(policy="low", reject=True) as (client, requests):
        with pytest.raises(UnprocessableEntityError):
            if stream:
                async for _ in client.generate_stream([Message(role="user", content="hello")]):
                    pass
            else:
                await client.generate([Message(role="user", content="hello")])
        assert len(requests) == 1


def test_yaml_endpoint_policy_is_validated_and_lite_endpoint_does_not_inherit(tmp_path):
    path = tmp_path / "config.yaml"
    settings = {"api_key": "test", "api_base": "https://inference.example/v1", "provider": "openai",
                "model": MODEL, "reasoning_effort_when_disabled": "low", "lite_llm": {
                    "api_key": "other", "api_base": "https://other.example/v1", "model": MODEL}}
    import yaml
    path.write_text(yaml.safe_dump(settings))
    config = Config.from_yaml(path)
    assert config.llm.reasoning_effort_when_disabled == "low"
    assert config.lite_llm.reasoning_effort_when_disabled is None
    settings["reasoning_effort_when_disabled"] = "medium"
    path.write_text(yaml.safe_dump(settings))
    with pytest.raises(ValidationError, match="reasoning_effort_when_disabled"):
        Config.from_yaml(path)


def test_runtime_factory_forwards_only_explicit_endpoint_policy():
    from box_agent.agent_runtime import build_llm_client
    received = []
    def factory(**kwargs):
        received.append(kwargs)
        return object()
    for policy in (None, "low"):
        build_llm_client(api_key="test", provider=LLMProvider.OPENAI,
            api_base="https://example.invalid", model=MODEL, retry_config=None,
            max_output_tokens=128, auth_file="", timeout=10, client_factory=factory,
            reasoning_effort_when_disabled=policy)
    assert "reasoning_effort_when_disabled" not in received[0]
    assert received[1]["reasoning_effort_when_disabled"] == "low"


@pytest.mark.asyncio
async def test_profile_switch_uses_its_own_policy_without_leaking_fallback(tmp_path, monkeypatch):
    from box_agent.llm.model_profiles import client_for_model_profile, load_model_profile_revision, ModelProfileUnavailable
    profiles = {}
    for name, policy in (("limited", "low"), ("ordinary", None)):
        profiles[name] = {"profileId": name, "profileRevision": name, "provider": "openai",
            "apiBase": f"https://{name}.example/v1", "apiKey": "test", "defaultModel": MODEL,
            **({"reasoningEffortWhenDisabled": policy} if policy else {})}
    path = tmp_path / "profiles.json"
    path.write_text(json.dumps({"version": 1, "profiles": profiles}))
    monkeypatch.setenv("BOX_AGENT_MODEL_PROFILES_FILE", str(path))
    async with wire_client(policy="low") as (fallback, _):
        for name, expected in (("limited", "low"), ("ordinary", None)):
            client = client_for_model_profile({"profileId": name, "profileRevision": name, "model": MODEL},
                                              fallback_client=fallback)
            try:
                assert client.reasoning_effort_when_disabled == expected
                assert client._client.reasoning_effort_when_disabled == expected
            finally:
                await client._client.client.close()
    profiles["limited"]["reasoningEffortWhenDisabled"] = "invalid"
    path.write_text(json.dumps({"version": 1, "profiles": profiles}))
    with pytest.raises(ModelProfileUnavailable, match="reasoningEffortWhenDisabled"):
        load_model_profile_revision("limited")


@pytest.mark.asyncio
async def test_utility_image_and_web_share_provider_policy(tmp_path):
    from PIL import Image
    from box_agent.tools.image_inspection_tool import ImageInspectionTool
    from box_agent.mcp_servers.web_extract import WebExtractTool
    image = tmp_path / "image.png"
    Image.new("RGB", (10, 10), "white").save(image)
    async with wire_client(policy="low") as (client, requests):
        result = await ImageInspectionTool(llm=client, workspace_dir=str(tmp_path)).invoke(
            {"image_paths": [str(image)], "instruction": "Inspect the image"})
        assert result.success, result.error
        assert any(block.get("type") == "image_url" for block in requests[0]["messages"][-1]["content"])
        summary, error = await WebExtractTool(llm=client)._summarize(
            "Evidence text", "https://example.invalid", requested_model="", requested_max_output_tokens=None)
        assert summary and error is None
        assert len(requests) == 2
        assert [r["reasoning_effort"] for r in requests] == ["low", "low"]


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["deepseek-v4", "qwen-test", "gpt-4.1", "gemini-2.5-pro", "glm-5.3"])
async def test_disabled_override_preserves_other_provider_dialects(model):
    async with wire_client(policy=None, model=model) as (before, before_requests):
        await before.generate([Message(role="user", content="hello")])
    async with wire_client(policy="low", model=model) as (after, after_requests):
        await after.generate([Message(role="user", content="hello")])
    assert before_requests == after_requests


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", [None, "low"])
async def test_direct_agent_child_thinking_reaches_sdk_wire_across_turns(tmp_path, monkeypatch, policy):
    from pathlib import Path
    from box_agent.agent import Agent
    from box_agent.tools.file.read_tool import ReadTool
    from box_agent.tools.sub_agent_tool import SubAgentTool

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    source = tmp_path / "input.txt"
    source.write_text("Revenue is 42.")
    child_requests = []
    expecting_child = False

    def respond(payload):
        nonlocal expecting_child
        choice = {"index": 0, "finish_reason": "stop"}
        message = {"role": "assistant"}
        is_parent = any(t["function"]["name"] == "sub_agent" for t in payload.get("tools", []))
        if expecting_child:
            child_requests.append(payload)
            message["content"] = "child finished"
            expecting_child = False
        elif is_parent and payload["messages"][-1]["role"] == "user":
            arguments = {"task": f"Summarize {source}"}
            message["tool_calls"] = [{"index": 0, "id": f"child-{len(child_requests)}",
                "type": "function", "function": {"name": "sub_agent", "arguments": json.dumps(arguments)}}]
            choice["finish_reason"] = "tool_calls"
            expecting_child = True
        else:
            message["content"] = "parent finished" if is_parent else '{"continue": false}'
        body = {"id": "wire-agent", "created": 1, "model": MODEL, "choices": [choice]}
        if payload.get("stream"):
            choice["delta"] = message
            body["object"] = "chat.completion.chunk"
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                text="data: " + json.dumps(body) + "\n\ndata: [DONE]\n\n")
        choice["message"] = message
        body["object"] = "chat.completion"
        return httpx.Response(200, json=body)

    async with wire_client(policy=policy, respond=respond) as (client, _):
        read = ReadTool(workspace_dir=str(tmp_path))
        child = SubAgentTool(llm=client, parent_tools={"read_file": read}, workspace_dir=str(tmp_path))
        agent = Agent(llm_client=client, system_prompt="Be concise", tools=[read, child], tool_interface_version=1,
            workspace_dir=str(tmp_path), max_steps=3)
        for enabled in (True, False):
            agent.thinking_enabled = enabled
            agent.add_user_message("Delegate this summary")
            events = [event async for event in agent.run_events()]
            assert events[-1].final_content == "parent finished"
    assert [r["reasoning_effort"] for r in child_requests] == ["high", policy or "none"]
    assert [bool(r.get("stream")) for r in child_requests] == [True, True]
    assert all(str(source) in r["messages"][-1]["content"] for r in child_requests)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["openai", "anthropic"])
async def test_cli_doctor_preserves_explicit_endpoint_policy(tmp_path, monkeypatch, provider):
    from box_agent import cli
    path = tmp_path / "config.yaml"
    path.write_text(f"api_key: test\nprovider: {provider}\nmodel: SenseNova-Flash-test\n"
                    "api_base: https://inference.example/v1\nreasoning_effort_when_disabled: low\n")
    captured = []

    class ProbeClient:
        def __init__(self, **kwargs):
            captured.append(kwargs)

    async def probe(client):
        from box_agent.schema import LLMResponse
        return LLMResponse(content="OK", finish_reason="stop")

    monkeypatch.setattr(cli, "LLMClient", ProbeClient)
    monkeypatch.setattr(cli, "_probe_llm_api", probe)
    result = await cli._doctor_api_status(Config.from_yaml(path))
    assert result["status"] == "ok", result
    assert captured[0]["reasoning_effort_when_disabled"] == "low"
    assert captured[0]["provider"].value == provider


@pytest.mark.parametrize("set_key", ["reasoning_effort_when_disabled", "llm.reasoning_effort_when_disabled"])
@pytest.mark.parametrize("get_key", ["reasoning_effort_when_disabled", "llm.reasoning_effort_when_disabled"])
def test_cli_config_reports_endpoint_policy_and_validates_updates(tmp_path, monkeypatch, capsys, set_key, get_key):
    from box_agent import cli
    path = tmp_path / "config.yaml"
    path.write_text("api_key: test\nprovider: openai\nmodel: SenseNova-Flash-test\n")
    monkeypatch.setattr(cli.Config, "find_config_file", lambda _name: path)
    assert cli.cmd_config(set_pair=(set_key, "low")) == 0
    capsys.readouterr()
    assert Config.from_yaml(path).llm.reasoning_effort_when_disabled == "low"
    assert cli.cmd_config(get_key=get_key) == 0
    assert capsys.readouterr().out.strip() == "low"
    previous = path.read_text()
    assert cli.cmd_config(set_pair=(set_key, "medium")) == 1
    assert path.read_text() == previous


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("sensenova_dialect", [False, True])
@pytest.mark.parametrize("policy", [None, "none", "low"])
@pytest.mark.parametrize("effort", [None, "fast", "medium", "high", "xhigh", "max"])
@pytest.mark.parametrize("enabled", [False, True])
async def test_glm52_session_effort_preserves_disabled_endpoint_policy(
    monkeypatch, stream, sensenova_dialect, policy, effort, enabled,
):
    monkeypatch.setenv(
        "BOX_AGENT_SENSENOVA_MODEL_PREFIXES", "sn-glm-" if sensenova_dialect else "",
    )
    async with wire_client(model="sn-glm-5-2", policy=policy) as (client, requests):
        bound = SessionBoundLLM(client, reasoning_effort=effort)
        messages = [Message(role="user", content="hello")]
        if stream:
            events = [event async for event in bound.generate_stream(
                messages, thinking_enabled=enabled)]
            assert events[-1].type == "finish"
        else:
            await bound.generate(messages, thinking_enabled=enabled)
        assert len(requests) == 1
        payload = requests[0]
        if enabled and effort != "fast":
            assert payload["reasoning_effort"] == (
                "high" if effort in ("medium", "high") else "max"
            )
        elif sensenova_dialect:
            assert payload["reasoning_effort"] == (policy or "none")
        else:
            assert "reasoning_effort" not in payload
