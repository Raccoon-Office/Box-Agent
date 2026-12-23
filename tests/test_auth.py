"""Tests for hosted request authentication helpers."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import stat
import time
from collections.abc import AsyncIterator
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from anthropic import APIStatusError as AnthropicStatusError
from openai import APIStatusError as OpenAIStatusError

from box_agent.auth import (
    AUTH_TOKEN_ENV_VARS,
    HostedAuthRefreshError,
    HostedAuthRequiredError,
    bearer_auth_headers,
    bind_hosted_auth,
    ensure_hosted_auth_ready,
    read_auth_token_file,
    read_hosted_auth_snapshot,
    refresh_hosted_auth_token_if_needed,
    resolve_auth_token,
    should_attach_auth_header,
)
from box_agent.config import Config, LLMConfig, derive_context_token_limit
from box_agent.llm import AnthropicClient, OpenAIClient
from box_agent.retry import RetryConfig
from box_agent.schema import Message
from box_agent.tools import mcp_loader


def _jwt_with_exp(exp: int) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"none"}').decode().rstrip("=")
    payload = (
        base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode())
        .decode()
        .rstrip("=")
    )
    return f"{header}.{payload}.signature"


def test_resolve_auth_token_prefers_explicit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOX_AGENT_AUTH_TOKEN", "env-token")
    assert resolve_auth_token(" explicit-token ") == "explicit-token"


def test_resolve_auth_token_reads_supported_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BOX_AGENT_AUTH_TOKEN", raising=False)
    monkeypatch.setenv("OFFICEV3_AUTH_TOKEN", "office-token")
    assert resolve_auth_token() == "office-token"


@pytest.mark.parametrize(("max_output_tokens", "expected"), [
    (8_000, 137_600), (20_000, 128_000), (64_000, 128_000), (80_000, 128_000),
])
def test_context_compaction_limit_reserves_at_most_twenty_thousand_output_tokens(
    max_output_tokens: int, expected: int,
) -> None:
    config = LLMConfig(context_window=180_000, max_output_tokens=max_output_tokens)

    assert config.context_token_limit == expected


def test_default_context_window_and_yaml_override(tmp_path: Path) -> None:
    assert LLMConfig().context_window == 256_000
    path = tmp_path / "config.yaml"
    base = 'api_base: "https://xiaohuanxiong.com/api/web/llm/v2"\n'
    path.write_text(base, encoding="utf-8")
    llm = Config.from_yaml(path).llm
    assert llm.context_window == 256_000
    assert llm.context_token_limit == 188_800

    path.write_text(base + "context_window: 180000\n", encoding="utf-8")
    assert Config.from_yaml(path).llm.context_window == 180_000


def test_context_compaction_limit_uses_selected_model_capabilities() -> None:
    assert derive_context_token_limit(128_000, 16_000) == 89_600
    assert derive_context_token_limit(32_000, 64_000) == 9_600


@pytest.mark.parametrize(("context_window", "max_output_tokens", "expected"), [
    (180_000, 64_000, 128_000),
    (256_000, 64_000, 188_800),
    (1_000_000, 100_000, 784_000),
])
def test_context_compaction_limit_leaves_headroom_for_large_model_windows(
    context_window: int, max_output_tokens: int, expected: int,
) -> None:
    assert derive_context_token_limit(context_window, max_output_tokens) == expected


@pytest.mark.parametrize(
    ("context_window", "max_output_tokens"),
    [(0, 1), (128_000, 0), (16_000, 16_000), (20_000, 80_000), (20_001, 80_000)],
)
def test_context_compaction_limit_rejects_invalid_capabilities(
    context_window: int,
    max_output_tokens: int,
) -> None:
    with pytest.raises(ValueError):
        derive_context_token_limit(context_window, max_output_tokens)


def test_resolve_auth_token_reads_auth_json_before_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BOX_AGENT_AUTH_TOKEN", "env-token")
    auth_file = tmp_path / "auth.json"
    auth_file.write_text('{"access_token": "file-token"}\n', encoding="utf-8")

    assert read_auth_token_file(auth_file) == "file-token"
    assert resolve_auth_token(auth_file=auth_file) == "file-token"


def test_read_auth_token_file_prefers_token_over_access_token(tmp_path: Path) -> None:
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(
        '{"access_token": "login-token", "token": "override-token"}\n',
        encoding="utf-8",
    )

    assert read_auth_token_file(auth_file) == "override-token"


@pytest.mark.asyncio
async def test_refresh_hosted_auth_token_skips_fresh_token(tmp_path: Path) -> None:
    now = int(time.time())
    access_token = _jwt_with_exp(now + 3600)
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(
        json.dumps({"access_token": access_token, "refresh_token": "refresh-one"}),
        encoding="utf-8",
    )
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        resolved = await refresh_hosted_auth_token_if_needed(
            "https://xiaohuanxiong.com/api/web/llm/v2",
            auth_file,
            now=now,
            http_client=client,
        )

    assert resolved == access_token
    assert requests == []


@pytest.mark.asyncio
async def test_refresh_hosted_auth_token_rotates_and_atomically_persists(
    tmp_path: Path,
) -> None:
    now = int(time.time())
    old_access_token = _jwt_with_exp(now + 120)
    next_access_token = _jwt_with_exp(now + 3600)
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(
        json.dumps(
            {
                "access_token": old_access_token,
                "refresh_token": "refresh-one",
                "office_identity": "employee",
            }
        ),
        encoding="utf-8",
    )
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "data": {
                    "access_token": next_access_token,
                    "refresh_token": "refresh-two",
                }
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        resolved = await refresh_hosted_auth_token_if_needed(
            "https://xiaohuanxiong.com/api/web/llm/v2",
            auth_file,
            now=now,
            http_client=client,
        )

    assert resolved == next_access_token
    assert len(requests) == 1
    assert str(requests[0].url) == "https://xiaohuanxiong.com/api/web/auth/v1/refresh"
    assert json.loads(requests[0].content) == {"refresh_token": "refresh-one"}
    assert json.loads(auth_file.read_text(encoding="utf-8")) == {
        "access_token": next_access_token,
        "refresh_token": "refresh-two",
        "office_identity": "employee",
    }
    mode = auth_file.stat().st_mode
    if os.name == "nt":
        # Windows chmod controls the read-only attribute, not POSIX ACL bits.
        assert mode & (stat.S_IREAD | stat.S_IWRITE) == stat.S_IREAD | stat.S_IWRITE
    else:
        assert stat.S_IMODE(mode) == 0o600
    assert not list(tmp_path.glob(".auth.json.*.tmp"))


@pytest.mark.asyncio
async def test_refresh_hosted_auth_token_deduplicates_concurrent_requests(
    tmp_path: Path,
) -> None:
    now = int(time.time())
    next_access_token = _jwt_with_exp(now + 3600)
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(
        json.dumps(
            {
                "access_token": _jwt_with_exp(now - 1),
                "refresh_token": "refresh-one",
            }
        ),
        encoding="utf-8",
    )
    request_count = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal request_count
        request_count += 1
        return httpx.Response(
            200,
            json={"data": {"access_token": next_access_token}},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        results = await asyncio.gather(
            refresh_hosted_auth_token_if_needed(
                "https://code-test.xiaohuanxiong.com/api/web/llm/v2",
                auth_file,
                now=now,
                http_client=client,
            ),
            refresh_hosted_auth_token_if_needed(
                "https://code-test.xiaohuanxiong.com/api/web/llm/v2",
                auth_file,
                now=now,
                http_client=client,
            ),
        )

    assert results == [next_access_token, next_access_token]
    assert request_count == 1


@pytest.mark.asyncio
async def test_refresh_of_switched_account_does_not_carry_forward_earlier_approval(
    tmp_path: Path,
) -> None:
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(json.dumps({
        "access_token": "first-access", "refresh_token": "first-refresh", "office_identity": "same-team",
    }), encoding="utf-8")
    approved_auth = bind_hosted_auth(auth_file)
    auth_file.write_text(json.dumps({
        "access_token": "second-access", "refresh_token": "second-refresh", "office_identity": "same-team",
    }), encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content) == {"refresh_token": "second-refresh"}
        return httpx.Response(200, json={"data": {"access_token": "second-access-renewed"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await refresh_hosted_auth_token_if_needed(
            "https://xiaohuanxiong.com", auth_file, force=True, http_client=client,
        ) == "second-access-renewed"

    with pytest.raises(HostedAuthRequiredError, match="登录账号或组织已变更"):
        approved_auth.require_unchanged(read_hosted_auth_snapshot(auth_file))


@pytest.mark.asyncio
@pytest.mark.parametrize("release_binding", [False, True], ids=["no-binding", "binding-released"])
async def test_ordinary_refresh_preserves_account_switched_during_request(
    tmp_path: Path, release_binding: bool,
) -> None:
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(json.dumps({
        "access_token": "first-access", "refresh_token": "first-refresh", "office_identity": "same-team",
    }), encoding="utf-8")
    switched_state = {
        "access_token": "second-access", "refresh_token": "second-refresh", "office_identity": "same-team",
    }
    binding = bind_hosted_auth(auth_file) if release_binding else None

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal binding
        assert json.loads(request.content) == {"refresh_token": "first-refresh"}
        assert (binding is not None) == release_binding
        auth_file.write_text(json.dumps(switched_state), encoding="utf-8")
        binding = None
        return httpx.Response(200, json={"data": {
            "access_token": "first-access-renewed", "refresh_token": "first-refresh-renewed",
        }})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(HostedAuthRequiredError, match="登录账号或组织已变更"):
            await refresh_hosted_auth_token_if_needed(
                "https://xiaohuanxiong.com", auth_file, force=True, http_client=client,
            )

    assert json.loads(auth_file.read_text(encoding="utf-8")) == switched_state
    assert not list(tmp_path.glob(".auth.json.*.tmp"))


@pytest.mark.asyncio
async def test_refresh_hosted_auth_token_skips_non_xiaohuanxiong_provider(
    tmp_path: Path,
) -> None:
    now = int(time.time())
    access_token = _jwt_with_exp(now - 1)
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(
        json.dumps({"access_token": access_token, "refresh_token": "refresh-one"}),
        encoding="utf-8",
    )

    resolved = await refresh_hosted_auth_token_if_needed(
        "https://llm.example.com/v1",
        auth_file,
        now=now,
    )

    assert resolved == access_token


@pytest.mark.asyncio
async def test_refresh_hosted_auth_token_reports_expired_refresh_login(
    tmp_path: Path,
) -> None:
    now = int(time.time())
    old_access_token = _jwt_with_exp(now - 1)
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(
        json.dumps(
            {"access_token": old_access_token, "refresh_token": "refresh-one"}
        ),
        encoding="utf-8",
    )

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(HostedAuthRefreshError, match="登录态已过期"):
            await refresh_hosted_auth_token_if_needed(
                "https://xiaohuanxiong.com/api/web/llm/v2",
                auth_file,
                now=now,
                http_client=client,
            )

    assert read_auth_token_file(auth_file) == old_access_token


@pytest.mark.asyncio
async def test_ensure_hosted_auth_ready_fails_fast_without_login(
    tmp_path: Path,
) -> None:
    auth_file = tmp_path / "auth.json"
    assert not auth_file.exists()

    with pytest.raises(
        HostedAuthRefreshError,
        match="^未登录，请通过客户端登录后再试$",
    ) as exc_info:
        await ensure_hosted_auth_ready(
            "https://xiaohuanxiong.com/api/web/llm/v2",
            auth_file,
        )

    assert str(exc_info.value) == "未登录，请通过客户端登录后再试"


@pytest.mark.asyncio
async def test_auth_headers_fail_fast_without_hosted_login(tmp_path: Path) -> None:
    auth_file = tmp_path / "missing-auth.json"
    client = OpenAIClient(
        api_key="box-agent-auth-json",
        api_base="https://code-test.xiaohuanxiong.com/api/web/llm/v2",
        model="test-model",
        auth_file=str(auth_file),
    )
    try:
        with pytest.raises(
            HostedAuthRefreshError,
            match="^未登录，请通过客户端登录后再试$",
        ) as exc_info:
            await client._auth_headers()
        assert str(exc_info.value) == "未登录，请通过客户端登录后再试"
    finally:
        await client.client.close()


@pytest.mark.asyncio
async def test_ensure_hosted_auth_ready_reports_expired_refresh_login(
    tmp_path: Path,
) -> None:
    now = int(time.time())
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(
        json.dumps(
            {
                "access_token": _jwt_with_exp(now - 1),
                "refresh_token": "refresh-one",
            }
        ),
        encoding="utf-8",
    )
    refresh_requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        refresh_requests.append(request)
        return httpx.Response(401)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http_client:
        with pytest.raises(
            HostedAuthRefreshError,
            match="^登录态已过期，请重新登录$",
        ) as exc_info:
            await ensure_hosted_auth_ready(
                "https://xiaohuanxiong.com/api/web/llm/v2",
                auth_file,
                now=now,
                http_client=http_client,
            )
        assert str(exc_info.value) == "登录态已过期，请重新登录"

    assert len(refresh_requests) == 1
    assert str(refresh_requests[0].url).endswith("/api/web/auth/v1/refresh")


@pytest.mark.asyncio
async def test_auth_headers_propagates_expired_refresh_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(
        json.dumps(
            {
                "access_token": _jwt_with_exp(int(time.time()) - 1),
                "refresh_token": "refresh-one",
            }
        ),
        encoding="utf-8",
    )

    async def boom(*_args, **_kwargs):
        raise HostedAuthRefreshError("登录态已过期，请重新登录")

    monkeypatch.setattr("box_agent.llm.base.ensure_hosted_auth_ready", boom)

    client = OpenAIClient(
        api_key="box-agent-no-auth",
        api_base="https://xiaohuanxiong.com/api/web/llm/v2",
        model="test-model",
        auth_file=str(auth_file),
    )
    try:
        with pytest.raises(
            HostedAuthRefreshError,
            match="^登录态已过期，请重新登录$",
        ) as exc_info:
            await client._auth_headers()
        assert str(exc_info.value) == "登录态已过期，请重新登录"
    finally:
        await client.client.close()


@pytest.mark.asyncio
async def test_ensure_hosted_auth_ready_skips_non_hosted_and_real_api_key(
    tmp_path: Path,
) -> None:
    auth_file = tmp_path / "auth.json"
    # Missing auth.json must not fail-fast off the xiaohuanxiong family.
    resolved = await ensure_hosted_auth_ready(
        "https://llm.example.com/v1",
        auth_file,
    )
    assert resolved == ""

    client = OpenAIClient(
        api_key="provider-key",
        api_base="https://xiaohuanxiong.com/api/web/llm/v2",
        model="test-model",
        auth_file=str(auth_file),
    )
    try:
        headers = await client._auth_headers()
        assert "Authorization" not in headers
    finally:
        await client.client.close()

    # Explicit in-memory token also skips the missing-file fail-fast.
    token = await ensure_hosted_auth_ready(
        "https://xiaohuanxiong.com/api/web/llm/v2",
        auth_file,
        explicit_token=" memory-token ",
    )
    assert token == "memory-token"


def test_bearer_auth_headers_preserves_existing_authorization() -> None:
    headers = bearer_auth_headers(
        "login-token",
        {"authorization": "Bearer custom-provider-token", "X-Test": "1"},
    )
    assert headers == {"authorization": "Bearer custom-provider-token", "X-Test": "1"}


def test_auth_header_only_attaches_to_hosted_gateway_hosts() -> None:
    assert should_attach_auth_header("https://api.xiaohuanxiong.com/v1")
    assert should_attach_auth_header("https://llm.internal.xiaohuanxiong.com/v1")
    assert should_attach_auth_header("http://10.158.136.99:9090/api/web/llm/v2")
    assert not should_attach_auth_header("https://llm.example.com/v1")

    assert bearer_auth_headers(
        "login-token",
        url="https://api.xiaohuanxiong.com/v1",
    ) == {"Authorization": "Bearer login-token"}
    assert bearer_auth_headers(
        "login-token",
        url="http://10.158.136.99:9090/api/web/llm/v2",
    ) == {"Authorization": "Bearer login-token"}
    assert bearer_auth_headers("login-token", url="https://llm.example.com/v1") == {}


def test_config_defaults_auth_file_next_to_config(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        'api_key: "provider-key"\n'
        'api_base: "https://llm.example.com/v1"\n'
        'model: "test-model"\n'
        'provider: "openai"\n',
        encoding="utf-8",
    )

    config = Config.from_yaml(config_path)
    assert config.llm.auth_file == str(tmp_path / "auth.json")


def test_config_accepts_custom_auth_file(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    auth_file = tmp_path / "runtime-auth.json"
    config_path.write_text(
        'api_key: "provider-key"\n'
        'api_base: "https://llm.example.com/v1"\n'
        'model: "test-model"\n'
        'provider: "openai"\n'
        f'auth_file: {json.dumps(str(auth_file))}\n',
        encoding="utf-8",
    )

    config = Config.from_yaml(config_path)
    assert config.llm.auth_file == str(auth_file)


def test_config_accepts_image_generation_block(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        'api_key: "provider-key"\n'
        'api_base: "https://llm.example.com/v1"\n'
        'model: "test-model"\n'
        'provider: "openai"\n'
        "image_generation:\n"
        '  endpoint: "https://image.example.com/v1/images/generations"\n'
        '  api_key: "image-token"\n'
        '  model: "chatgpt-image-latest"\n'
        "  timeout: 45\n",
        encoding="utf-8",
    )

    config = Config.from_yaml(config_path)
    assert config.image_generation.endpoint == "https://image.example.com/v1/images/generations"
    assert config.image_generation.api_key == "image-token"
    assert config.image_generation.model == "chatgpt-image-latest"
    assert config.image_generation.timeout == 45.0
    assert config.image_generation.auth_file == str(tmp_path / "auth.json")


def test_hosted_gateway_allows_missing_api_key_and_model(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        'api_base: "https://code-test.xiaohuanxiong.com/api/web/llm/v2"\n'
        'provider: "openai"\n',
        encoding="utf-8",
    )

    config = Config.from_yaml(config_path)
    assert config.llm.api_key == "box-agent-auth-json"
    assert config.llm.model == ""
    assert config.llm.max_output_tokens == 80000


def test_user_configured_endpoint_defaults_main_max_output_tokens_to_common_ceiling(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        'api_key: "user-key"\n'
        'api_base: "https://token.sensenova.cn/v1"\n'
        'model: "deepseek-v4-flash"\n'
        'provider: "openai"\n',
        encoding="utf-8",
    )

    config = Config.from_yaml(config_path)
    assert config.llm.max_output_tokens == 63999


def test_explicit_main_max_output_tokens_overrides_domain_default(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        'api_base: "https://code-test.xiaohuanxiong.com/api/web/llm/v2"\n'
        'provider: "openai"\n'
        "max_output_tokens: 12345\n",
        encoding="utf-8",
    )

    config = Config.from_yaml(config_path)
    assert config.llm.max_output_tokens == 12345


def test_hosted_gateway_drops_unconfigured_default_model(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        'api_key: "YOUR_API_KEY_HERE"\n'
        'api_base: "https://code-test.xiaohuanxiong.com/api/web/llm/v2"\n'
        'model: "claude-sonnet-4-20250514"\n'
        'provider: "openai"\n',
        encoding="utf-8",
    )

    config = Config.from_yaml(config_path)
    assert config.llm.api_key == "box-agent-auth-json"
    assert config.llm.model == ""


@pytest.mark.asyncio
async def test_openai_client_uses_configured_api_key_without_auth_json(tmp_path: Path) -> None:
    captured: list[dict[str, str] | None] = []

    class FakeCompletions:
        async def create(self, **params):
            captured.append(params.get("extra_headers"))
            return object()

    class FakeChat:
        completions = FakeCompletions()

    client = OpenAIClient(
        api_key="provider-key",
        api_base="https://llm.xiaohuanxiong.com/v1",
        model="test-model",
        auth_file=str(tmp_path / "auth.json"),
    )
    client.client.chat = FakeChat()

    (tmp_path / "auth.json").write_text('{"access_token": "token-one"}\n', encoding="utf-8")
    await client._make_api_request([{"role": "user", "content": "hi"}])

    (tmp_path / "auth.json").write_text('{"access_token": "token-two"}\n', encoding="utf-8")
    await client._make_api_request([{"role": "user", "content": "hi"}])

    assert captured == [{"x-client-name": "raccoon", "x-client-platform": "unknown"}] * 2


@pytest.mark.asyncio
async def test_openai_client_omits_empty_model(tmp_path: Path) -> None:
    captured: list[dict[str, object]] = []

    class FakeCompletions:
        async def create(self, **params):
            captured.append(params)
            return object()

    class FakeChat:
        completions = FakeCompletions()

    client = OpenAIClient(
        api_key="box-agent-auth-json",
        api_base="https://llm.xiaohuanxiong.com/v1",
        model="",
        auth_file=str(tmp_path / "auth.json"),
    )
    client.client.chat = FakeChat()

    (tmp_path / "auth.json").write_text('{"access_token": "token-one"}\n', encoding="utf-8")
    await client._make_api_request([{"role": "user", "content": "hi"}])

    assert "model" not in captured[0]
    assert captured[0]["extra_headers"] == {
        "Authorization": "Bearer token-one",
        "x-client-name": "raccoon",
        "x-client-platform": "unknown",
    }


@pytest.mark.asyncio
async def test_openai_client_reads_auth_json_for_officev3_placeholder(tmp_path: Path) -> None:
    captured: list[dict[str, str]] = []

    class FakeCompletions:
        async def create(self, **params):
            captured.append(params["extra_headers"])
            return object()

    class FakeChat:
        completions = FakeCompletions()

    client = OpenAIClient(
        api_key="box-agent-no-auth",
        api_base="https://pre.xiaohuanxiong.com/api/web/llm/v2",
        model="test-model",
        auth_file=str(tmp_path / "auth.json"),
    )
    client.client.chat = FakeChat()

    (tmp_path / "auth.json").write_text('{"access_token": "token-one"}\n', encoding="utf-8")
    await client._make_api_request([{"role": "user", "content": "hi"}])

    assert captured == [{
        "Authorization": "Bearer token-one",
        "x-client-name": "raccoon",
        "x-client-platform": "unknown",
    }]


@pytest.mark.asyncio
async def test_anthropic_client_uses_configured_api_key_without_auth_json(tmp_path: Path) -> None:
    captured: list[dict[str, str] | None] = []

    class FakeMessages:
        async def create(self, **params):
            captured.append(params.get("extra_headers"))
            return object()

    client = AnthropicClient(
        api_key="provider-key",
        api_base="https://llm.xiaohuanxiong.com",
        model="test-model",
        auth_file=str(tmp_path / "auth.json"),
    )
    client.client.messages = FakeMessages()

    (tmp_path / "auth.json").write_text('{"access_token": "token-one"}\n', encoding="utf-8")
    await client._make_api_request(None, [{"role": "user", "content": "hi"}])

    (tmp_path / "auth.json").write_text('{"access_token": "token-two"}\n', encoding="utf-8")
    await client._make_api_request(None, [{"role": "user", "content": "hi"}])

    assert captured == [{"x-client-name": "raccoon", "x-client-platform": "unknown"}] * 2


@pytest.fixture
async def isolated_mcp_loader(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[None]:
    # Connection cleanup leaves the last config and auth inputs available for reconnects.
    monkeypatch.setattr(mcp_loader, "_mcp_config_path", None)
    monkeypatch.setattr(mcp_loader, "_mcp_auth_file", "")
    monkeypatch.setattr(mcp_loader, "_mcp_auth_token", "")
    try:
        yield
    finally:
        await mcp_loader.cleanup_mcp_connections()
        assert mcp_loader.get_mcp_status() == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("isolated_mcp_loader")
async def test_mcp_loader_adds_dynamic_auth_for_hosted_url_servers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    captured: list[tuple[dict[str, str], object]] = []

    async def fake_connect(self) -> bool:
        captured.append((self.headers, self.auth))
        return False

    monkeypatch.setattr(mcp_loader.MCPServerConnection, "connect", fake_connect)

    config_path = tmp_path / "mcp.json"
    with config_path.open("w", encoding="utf-8") as f:
        json.dump(
            {
                "mcpServers": {
                    "remote": {
                        "transport": "sse",
                        "url": "https://mcp.xiaohuanxiong.com/sse",
                    }
                }
            },
            f,
        )

    auth_file = tmp_path / "auth.json"
    auth_file.write_text('{"access_token": "login-token"}\n', encoding="utf-8")
    await mcp_loader.load_mcp_tools_async(str(config_path), auth_file=str(auth_file))

    assert captured[0][0] == {}
    assert isinstance(captured[0][1], mcp_loader.DynamicBearerAuth)


def test_dynamic_mcp_auth_reads_auth_json_for_each_request(tmp_path: Path) -> None:
    auth_file = tmp_path / "auth.json"
    auth = mcp_loader.DynamicBearerAuth(auth_file=str(auth_file))

    auth_file.write_text('{"access_token": "token-one"}\n', encoding="utf-8")
    request_one = httpx.Request("POST", "https://mcp.xiaohuanxiong.com/mcp")
    next(auth.sync_auth_flow(request_one))

    auth_file.write_text('{"access_token": "token-two"}\n', encoding="utf-8")
    request_two = httpx.Request("POST", "https://mcp.xiaohuanxiong.com/mcp")
    next(auth.sync_auth_flow(request_two))

    assert request_one.headers["Authorization"] == "Bearer token-one"
    assert request_two.headers["Authorization"] == "Bearer token-two"


@pytest.mark.asyncio
@pytest.mark.usefixtures("isolated_mcp_loader")
async def test_mcp_loader_skips_auth_header_for_non_xiaohuanxiong_servers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    captured: list[dict[str, str]] = []

    async def fake_connect(self) -> bool:
        captured.append(self.headers)
        return False

    monkeypatch.setattr(mcp_loader.MCPServerConnection, "connect", fake_connect)

    config_path = tmp_path / "mcp.json"
    with config_path.open("w", encoding="utf-8") as f:
        json.dump(
            {
                "mcpServers": {
                    "remote": {
                        "transport": "sse",
                        "url": "https://mcp.example.com/sse",
                    }
                }
            },
            f,
        )

    auth_file = tmp_path / "auth.json"
    auth_file.write_text('{"access_token": "login-token"}\n', encoding="utf-8")
    await mcp_loader.load_mcp_tools_async(str(config_path), auth_file=str(auth_file))

    assert captured == [{}]


@pytest.mark.asyncio
@pytest.mark.usefixtures("isolated_mcp_loader")
async def test_mcp_loader_does_not_override_configured_auth_header(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    captured: list[dict[str, str]] = []

    async def fake_connect(self) -> bool:
        captured.append(self.headers)
        return False

    monkeypatch.setattr(mcp_loader.MCPServerConnection, "connect", fake_connect)

    config_path = tmp_path / "mcp.json"
    with config_path.open("w", encoding="utf-8") as f:
        json.dump(
            {
                "mcpServers": {
                    "remote": {
                        "type": "streamable_http",
                        "url": "https://mcp.example.com/mcp",
                        "headers": {"Authorization": "Bearer mcp-token"},
                    }
                }
            },
            f,
        )

    await mcp_loader.load_mcp_tools_async(str(config_path), auth_token="login-token")

    assert captured == [{"Authorization": "Bearer mcp-token"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("env_name", AUTH_TOKEN_ENV_VARS)
@pytest.mark.parametrize("isolated", [False, True])
async def test_hosted_auth_environment_token_respects_profile_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, env_name: str, isolated: bool,
) -> None:
    for name in AUTH_TOKEN_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(env_name, "environment-token")
    if isolated:
        monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    else:
        monkeypatch.delenv("BOX_AGENT_HOME", raising=False)
    client = OpenAIClient(
        api_key="box-agent-auth-json",
        api_base="https://xiaohuanxiong.com/api/web/llm/v2",
        model="test-model", auth_file=str(tmp_path / "auth.json"),
    )
    try:
        if isolated:
            with pytest.raises(HostedAuthRefreshError, match="未登录"):
                await client._auth_headers()
        else:
            assert (await client._auth_headers())["Authorization"] == "Bearer environment-token"
    finally:
        await client.client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("expired", [False, True])
async def test_generate_requires_login_without_retry_or_upstream_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, expired: bool,
) -> None:
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    auth_file = tmp_path / "auth.json"
    refresh_request = AsyncMock(return_value=httpx.Response(401))
    monkeypatch.setattr(httpx.AsyncClient, "post", refresh_request)
    if expired:
        auth_file.write_text(json.dumps({
            "access_token": _jwt_with_exp(int(time.time()) - 1),
            "refresh_token": "refresh-one",
        }))
    client = OpenAIClient(
        api_key="box-agent-auth-json",
        api_base="https://xiaohuanxiong.com/api/web/llm/v2",
        model="test-model", auth_file=str(auth_file),
        retry_config=RetryConfig(initial_delay=0),
    )
    upstream = AsyncMock()
    monkeypatch.setattr(client.client.chat.completions, "create", upstream)
    retries = []
    client.retry_callback = lambda *args: retries.append(args)
    try:
        with pytest.raises(HostedAuthRefreshError, match="登录态已过期" if expired else "未登录"):
            await client.generate([Message(role="user", content="hello")])
        assert retries == []
        upstream.assert_not_awaited()
        assert refresh_request.await_count == int(expired)
    finally:
        await client.client.close()


@pytest.mark.asyncio
async def test_generate_force_refreshes_on_unexpired_jwt_provider_401(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """auth.json + placeholder key + unexpired JWT + provider 401/200003 → force refresh → expired."""
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(
        json.dumps(
            {
                "access_token": _jwt_with_exp(int(time.time()) + 3600),
                "refresh_token": "refresh-one",
            }
        ),
        encoding="utf-8",
    )

    refresh_calls: list[dict] = []

    async def fake_refresh(api_base, auth_file, *, now=None, http_client=None, force=False, rejected_token=None):
        refresh_calls.append({"force": force})
        raise HostedAuthRequiredError("登录态已过期，请重新登录")

    monkeypatch.setattr(
        "box_agent.llm.base.refresh_hosted_auth_token_if_needed",
        fake_refresh,
    )

    class ProviderAuthError(Exception):
        status_code = 401
        code = 200003
        body = {"code": 200003, "message": "authorization_verify_error"}

        def __init__(self) -> None:
            super().__init__("Error code: 401 - authorization_verify_error 200003")

    client = OpenAIClient(
        api_key="box-agent-auth-json",
        api_base="https://xiaohuanxiong.com/api/web/llm/v2",
        model="test-model",
        auth_file=str(auth_file),
        retry_config=RetryConfig(initial_delay=0),
    )
    upstream = AsyncMock(side_effect=ProviderAuthError())
    raw = type("Raw", (), {"create": upstream})()
    monkeypatch.setattr(client.client.chat.completions, "with_raw_response", raw)
    monkeypatch.setattr(client.client.chat.completions, "create", upstream)

    try:
        with pytest.raises(HostedAuthRefreshError, match="^登录态已过期，请重新登录$"):
            await client.generate([Message(role="user", content="hello")])
        assert refresh_calls and refresh_calls[0]["force"] is True
        assert upstream.await_count >= 1
    finally:
        await client.client.close()


@pytest.mark.asyncio
async def test_generate_real_api_key_skips_force_refresh_on_401(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real api_key path must not force-refresh or rewrite as login-expired."""
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(
        json.dumps(
            {
                "access_token": _jwt_with_exp(int(time.time()) + 3600),
                "refresh_token": "refresh-one",
            }
        ),
        encoding="utf-8",
    )
    refresh_calls: list = []

    async def fake_refresh(*args, **kwargs):
        refresh_calls.append(kwargs)
        raise AssertionError("refresh must not run for real api_key")

    monkeypatch.setattr(
        "box_agent.llm.base.refresh_hosted_auth_token_if_needed",
        fake_refresh,
    )

    class ProviderAuthError(Exception):
        status_code = 401

        def __init__(self) -> None:
            super().__init__("Error code: 401 - invalid_api_key")

    client = OpenAIClient(
        api_key="sk-real-provider-key",
        api_base="https://xiaohuanxiong.com/api/web/llm/v2",
        model="test-model",
        auth_file=str(auth_file),
        retry_config=RetryConfig(initial_delay=0),
    )
    upstream = AsyncMock(side_effect=ProviderAuthError())
    raw = type("Raw", (), {"create": upstream})()
    monkeypatch.setattr(client.client.chat.completions, "with_raw_response", raw)
    monkeypatch.setattr(client.client.chat.completions, "create", upstream)

    try:
        with pytest.raises(ProviderAuthError):
            await client.generate([Message(role="user", content="hello")])
        assert refresh_calls == []
    finally:
        await client.client.close()


@pytest.mark.parametrize("target,allowed", [
    ("http://tenant.internal:5591/office/api/web/llm/v2", True),
    ("http://tenant.internal:5591/office/mcp?session=fixture", True),
    ("http://tenant.internal:5592/office/api/web/llm/v2", False),
    ("https://tenant.internal:5591/office/api/web/llm/v2", False),
    ("http://other.internal:5591/office/api/web/llm/v2", False),
    ("https://xiaohuanxiong.com/api/web/llm/v2", False),
    ("http://tenant.internal:5591/office-other/v1", False),
    ("http://tenant.internal:5591/office;untrusted", False),
    ("http://tenant.internal:5591/office%3buntrusted", False),
    ("http://tenant.internal:5591/office/../other/v1", False),
    ("http://tenant.internal:5591/office/%2e%2e/other/v1", False),
    ("http://user:password@tenant.internal:5591/office/v1", False),
    ("http://tenant.internal:bad/office/v1", False),
])
def test_private_login_token_is_limited_to_the_host_supplied_service(monkeypatch, target, allowed):
    monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", "true")
    monkeypatch.setenv("RACCOON_PRIVATE_OFFICE_URL", "http://tenant.internal:5591/office/")
    assert should_attach_auth_header(target) is allowed
    assert bearer_auth_headers("private-token", url=target) == (
        {"Authorization": "Bearer private-token"} if allowed else {}
    )


def test_private_service_base_preserves_semicolon_path(monkeypatch):
    monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", "true")
    monkeypatch.setenv("RACCOON_PRIVATE_OFFICE_URL", "https://tenant.example/office;tenant")
    assert should_attach_auth_header("https://tenant.example/office;tenant/messages")
    assert not should_attach_auth_header("https://tenant.example/office/messages")
    assert not should_attach_auth_header("https://tenant.example/office;other/messages")


@pytest.mark.parametrize("base_path,target_path,allowed", [
    ("/office", "/office%2Fmessages", False),
    ("/office", "/office%2fmessages", False),
    ("/office", "/%6Fffice/messages", True),
    ("/office", "/office/nested%2Fitem", True),
    ("/office", "/office/%2e%2e%2fother", False),
    ("/office%2Fteam", "/office/team/messages", False),
    ("/office%2Fteam", "/office%2Fteam/messages", True),
    ("/office%FF", "/office%FE/messages", False),
    ("/%E5%8A%9E%E5%85%AC", "/办公/messages", True),
])
def test_private_service_path_prefix_preserves_encoded_segment_boundaries(
    monkeypatch, base_path, target_path, allowed,
):
    monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", "true")
    monkeypatch.setenv("RACCOON_PRIVATE_OFFICE_URL", "https://tenant.example" + base_path)
    target = "https://tenant.example" + target_path
    assert should_attach_auth_header(target) is allowed
    assert bearer_auth_headers("private-fixture-token", url=target) == (
        {"Authorization": "Bearer private-fixture-token"} if allowed else {}
    )


@pytest.mark.parametrize("base", ["", "https://[invalid", "https://user:pass@tenant.internal", "https://tenant.internal?token=x", "file:///tmp/service"])
def test_private_mode_rejects_missing_or_invalid_host_configuration(monkeypatch, base):
    monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", "true")
    monkeypatch.setenv("RACCOON_PRIVATE_OFFICE_URL", base)
    assert not should_attach_auth_header("https://tenant.internal/v1")
    assert not should_attach_auth_header("https://xiaohuanxiong.com/v1")


def test_private_auth_requires_explicit_opt_in_and_follows_deployment_changes(monkeypatch):
    monkeypatch.delenv("RACCOON_PRIVATE_DEPLOYMENT", raising=False)
    monkeypatch.setenv("RACCOON_PRIVATE_OFFICE_URL", "https://tenant.internal")
    assert not should_attach_auth_header("https://tenant.internal/v1")
    assert should_attach_auth_header("https://xiaohuanxiong.com/v1")
    monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", "true")
    assert should_attach_auth_header("https://tenant.internal:443/v1")
    monkeypatch.setenv("RACCOON_PRIVATE_OFFICE_URL", "https://next.internal")
    assert not should_attach_auth_header("https://tenant.internal/v1")
    assert should_attach_auth_header("https://next.internal/v1")
    assert bearer_auth_headers("private-token", {"Authorization": "Bearer custom"}, "https://next.internal/v1") == {"Authorization": "Bearer custom"}


@pytest.mark.asyncio
async def test_private_token_refresh_remains_host_owned(tmp_path, monkeypatch):
    monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", "true")
    monkeypatch.setenv("RACCOON_PRIVATE_OFFICE_URL", "http://tenant.internal:5591")
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(json.dumps({"access_token": "host-token", "refresh_token": "host-refresh"}))
    requests = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: requests.append(request) or httpx.Response(500))) as client:
        for url in ["http://tenant.internal:5591/v1", "https://xiaohuanxiong.com/v1"]:
            assert await refresh_hosted_auth_token_if_needed(url, auth_file, force=True, http_client=client) == "host-token"
        assert await ensure_hosted_auth_ready("http://tenant.internal:5591/v1", auth_file, http_client=client) == "host-token"
    assert requests == []
    auth_file.write_text(json.dumps({"access_token": "rotated-token"}))
    assert await ensure_hosted_auth_ready("http://tenant.internal:5591/v1", auth_file) == "rotated-token"
    auth_file.unlink()
    for key in AUTH_TOKEN_ENV_VARS:
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(HostedAuthRequiredError):
        await ensure_hosted_auth_ready("http://tenant.internal:5591/v1", auth_file)


@pytest.mark.asyncio
async def test_private_mcp_reads_rotated_auth_without_sending_it_to_public_services(tmp_path, monkeypatch):
    monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", "true")
    monkeypatch.setenv("RACCOON_PRIVATE_OFFICE_URL", "http://tenant.internal:5591")
    auth_file = tmp_path / "auth.json"
    auth = mcp_loader.DynamicBearerAuth(auth_file=str(auth_file))
    seen = []
    def handler(request):
        seen.append(request)
        return httpx.Response(200)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), auth=auth) as client:
        for token in ["first-token", "rotated-token"]:
            auth_file.write_text(json.dumps({"access_token": token}))
            await client.get("http://tenant.internal:5591/api/web/mcp/web_search/v1/mcp")
            assert seen[-1].headers["Authorization"] == f"Bearer {token}"
        await client.get("https://xiaohuanxiong.com/api/web/mcp/web_search/v1/mcp")
        assert "Authorization" not in seen[-1].headers
        await client.get("http://tenant.internal:5592/mcp")
        assert "Authorization" not in seen[-1].headers


@pytest.mark.asyncio
@pytest.mark.parametrize("client_type", [OpenAIClient, AnthropicClient])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status,location", [
    (302, "/untrusted"),
    (307, "/untrusted"),
    (302, "https://outside.example/untrusted"),
    (307, "https://outside.example/untrusted"),
])
async def test_private_llm_does_not_forward_redirected_headers_or_body(
    tmp_path, monkeypatch, client_type, stream, status, location,
):
    monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", "true")
    monkeypatch.setenv("RACCOON_PRIVATE_OFFICE_URL", "https://tenant.example/office")
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(json.dumps({"access_token": "private-token", "office_identity": "team-one"}))
    requests = []

    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(status, headers={"location": location})
        return httpx.Response(400, json={"error": {"message": "unexpected redirected request"}})

    transport = httpx.MockTransport(handler)
    # Replace only network I/O; retain the SDK's actual redirect configuration.
    monkeypatch.setattr(httpx.AsyncClient, "_transport_for_url", lambda self, url: transport)
    client = client_type(
        api_key="box-agent-auth-json", api_base="https://tenant.example/office/v1",
        model="test", auth_file=str(auth_file), retry_config=RetryConfig(enabled=False),
    )
    try:
        with pytest.raises((OpenAIStatusError, AnthropicStatusError)) as caught:
            if stream:
                _ = [event async for event in client.generate_stream([Message(role="user", content="PRIVATE_PROMPT")])]
            else:
                await client.generate([Message(role="user", content="PRIVATE_PROMPT")])
        assert caught.value.status_code == status
    finally:
        await client.client.close()
    assert len(requests) == 1
    assert requests[0].headers["Authorization"] == "Bearer private-token"
    assert requests[0].headers["X-Org-Code"] == "team-one"
    assert b"PRIVATE_PROMPT" in requests[0].content


@pytest.mark.asyncio
@pytest.mark.parametrize("client_type", [OpenAIClient, AnthropicClient])
@pytest.mark.parametrize("private", [False, True])
async def test_default_and_custom_provider_redirect_behavior_is_preserved(monkeypatch, client_type, private):
    monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", str(private).lower())
    monkeypatch.setenv("RACCOON_PRIVATE_OFFICE_URL", "https://tenant.example/office")
    requests = []

    def handler(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(307, headers={"location": "/forwarded"})
        return httpx.Response(200)

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(httpx.AsyncClient, "_transport_for_url", lambda self, url: transport)
    base = "https://provider.example/v1" if private else "https://xiaohuanxiong.com/v1"
    client = client_type(api_key="custom-key", api_base=base, model="test")
    try:
        response = await client.client._client.post(base, json={"fixture": True})
        assert response.status_code == 200
    finally:
        await client.client.close()
    assert len(requests) == 2
    assert requests[-1].url.path == "/forwarded"


def test_local_gateway_auth_requires_exact_explicit_loopback_origin(monkeypatch):
    monkeypatch.delenv("BOX_AGENT_LOCAL_GATEWAY_ORIGIN", raising=False)
    assert not should_attach_auth_header("http://localhost:18082/api/web/llm/v2")
    monkeypatch.setenv("BOX_AGENT_LOCAL_GATEWAY_ORIGIN", "http://localhost:18082")
    assert should_attach_auth_header("http://localhost:18082/api/web/llm/v2")
    for url in [
        "http://localhost:18083/v1",
        "http://localhost.evil:18082/v1",
        "http://user:pw@localhost:18082/v1",
        "https://localhost:18082/v1",
    ]:
        assert not should_attach_auth_header(url)
    monkeypatch.setenv("BOX_AGENT_LOCAL_GATEWAY_ORIGIN", "http://192.168.1.1:18082")
    assert not should_attach_auth_header("http://192.168.1.1:18082/v1")
