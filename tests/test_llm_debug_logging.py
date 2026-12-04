"""Tests for provider-level LLM request/debug logging."""

from __future__ import annotations

import json
import os
import stat
from types import SimpleNamespace

import pytest

from box_agent.acp.debug_logger import ACPDebugLogger
from box_agent.core import run_agent_loop
from box_agent.llm.debug_logging import (
    reset_llm_debug_sink,
    sanitize_for_logging,
    set_llm_debug_sink,
    summarize_request_payload_for_logging,
)
from box_agent.llm.openai_client import OpenAIClient
from box_agent.logger import AgentLogger
from box_agent.schema import FunctionCall, Message, StreamEvent, ToolCall
from box_agent.session_trace import SessionTraceWriter
from box_agent.tools.base import Tool, ToolResult


def test_acp_debug_logger_honors_explicit_log_path(tmp_path, monkeypatch) -> None:
    log_file = tmp_path / "repo/.logs/box-agent.debug.log"
    log_file.parent.mkdir(parents=True)
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path / "profile"))
    monkeypatch.setenv("BOX_AGENT_LOG_FILE", str(log_file))

    logger = ACPDebugLogger()
    try:
        logger.error("test/log_path", message="written")
    finally:
        logger.close()

    assert "test/log_path" in log_file.read_text(encoding="utf-8")


def test_repaired_tool_arguments_retain_credentials_only_in_the_runtime_result(caplog):
    from box_agent.llm.openai_client import _repair_tool_call_arguments

    prefix = '{"command":"'
    userinfo = "https://user:fixture-boundary"
    # The original 80-character preview ends immediately before @.
    value = " " * (80 - len(prefix) - len(userinfo)) + userinfo + "@host.invalid"
    malformed = prefix + value + '",}'
    assert _repair_tool_call_arguments(malformed, "bash") == prefix + value + '"}'
    assert "Repaired malformed tool_call arguments" in caplog.text
    assert "https://<redacted>@" in caplog.text
    assert "fixture-boundary" not in caplog.text


def test_sanitize_for_logging_redacts_auth_headers() -> None:
    payload = {
        "model": "m",
        "messages": [{"role": "user", "content": "hello"}],
        "extra_headers": {
            "Authorization": "Bearer secret",
            "x-api-key": "secret",
            "X-Trace": "keep",
        },
    }

    sanitized = sanitize_for_logging(payload)

    assert sanitized["messages"][0]["content"] == "hello"
    assert sanitized["extra_headers"]["Authorization"] == "<redacted>"
    assert sanitized["extra_headers"]["x-api-key"] == "<redacted>"
    assert sanitized["extra_headers"]["X-Trace"] == "keep"


@pytest.mark.parametrize(("name", "value"), [
    ("Authorization", 'Digest username="example", realm="test", response="fixture-value"'),
    ("Proxy-Authorization", "AWS4-HMAC-SHA256 Credential=fixture-value, SignedHeaders=host;date, Signature=fixture-value"),
    ("Authorization", "Token fixture-value"),
])
@pytest.mark.parametrize("prefix", ["> ", "[INFO] "])
def test_trace_preserves_http_headers_after_a_multiword_authorization_value(tmp_path, name, value, prefix):
    writer = SessionTraceWriter(session_id="headers", acp_session_id="", enabled=True, trace_dir=tmp_path)
    content = f"HTTP diagnostic\r\n{prefix}{name}: {value}\r\n> X-Request-ID: req-3\r\nPermission denied"
    writer.write("tool.response", data={"content": content})
    recorded = json.loads(writer.file_path.read_text())["data"]["content"]
    assert recorded == content.replace(value, "<redacted>")
    assert "fixture-value" in content


@pytest.mark.parametrize(("flag", "separate"), [
    ("-H", True), ("-H", False), ("--header", True), ("--header=", False), ("--proxy-header", True),
])
def test_trace_filters_only_the_authentication_value_in_curl_header_arguments(tmp_path, flag, separate):
    writer = SessionTraceWriter(session_id="curl", acp_session_id="", enabled=True, trace_dir=tmp_path)
    value = 'Digest username="example", response="fixture-value"'
    header = f"Proxy-Authorization: {value}"
    following = ["-H", "X-Request-ID: req-3", "https://example.invalid/path"]
    argv = ["curl", *([flag, header] if separate else [flag + header]), *following]
    command = f"curl {flag}{' ' if separate else ''}'{header}' -H '{following[1]}' {following[2]}"
    arguments = {"command": command, "argv": argv}
    writer.write("tool.request", data={"arguments": arguments})
    recorded = json.loads(writer.file_path.read_text())["data"]["arguments"]
    assert recorded["command"] == command.replace(value, "<redacted>")
    assert recorded["argv"] == [arg.replace(value, "<redacted>") for arg in argv]
    assert value in arguments["command"] and any(value in arg for arg in arguments["argv"])


@pytest.mark.parametrize(
    "block, redacted_field",
    [
        (
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": "image/png",
                    "data": "secret-image-payload",
                },
            },
            ("source", "data"),
        ),
        (
            {
                "type": "image_url",
                "image_url": {
                    "url": "data:image/png;base64,secret-image-payload",
                },
            },
            ("image_url", "url"),
        ),
    ],
)
def test_sanitize_for_logging_always_redacts_inline_image_payloads(
    block,
    redacted_field,
) -> None:
    sanitized = sanitize_for_logging(block)

    assert "secret-image-payload" not in str(sanitized)
    redacted = sanitized[redacted_field[0]][redacted_field[1]]
    assert redacted["redacted"] is True
    assert redacted["characters"] > 0


def test_summarize_request_payload_for_logging_compacts_large_messages_and_tools() -> None:
    long_text = "x" * 2000
    payload = {
        "model": "m",
        "system": long_text,
        "messages": [
            {"role": "system", "content": long_text},
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "type": "function",
                        "function": {"name": "write_file", "arguments": long_text},
                    }
                ],
            },
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "write_file",
                    "description": long_text,
                    "parameters": {
                        "type": "object",
                        "properties": {f"field_{index}": {"type": "string"} for index in range(25)},
                    },
                },
            }
        ],
    }

    summarized = summarize_request_payload_for_logging(payload)

    assert summarized["_payload_logging"]["mode"] == "summary"
    assert summarized["system"]["characters"] == 2000
    assert summarized["messages"][0]["content"]["characters"] == 2000
    assert summarized["messages"][1]["tool_calls"][0]["function"]["arguments"]["characters"] == 2000
    assert summarized["tools"][0]["function"]["description"]["characters"] == 2000
    assert summarized["tools"][0]["function"]["parameters"]["property_count"] == 25
    assert summarized["tools"][0]["function"]["parameters"]["properties_omitted"] == 5
    assert long_text not in str(summarized)


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX permission bits")
@pytest.mark.parametrize("existing_dir", [False, True])
def test_agent_run_log_is_private_when_it_records_a_reply(tmp_path, monkeypatch, existing_dir):
    profile = tmp_path / "profile"
    log_dir = profile / "log"
    monkeypatch.setenv("BOX_AGENT_HOME", str(profile))
    if existing_dir:
        log_dir.mkdir(parents=True)
        log_dir.chmod(0o755)

    previous_umask = os.umask(0o022)
    try:
        agent_logger = AgentLogger()
        agent_logger.start_new_run()
        agent_logger.log_response("synthetic private reply")
    finally:
        os.umask(previous_umask)

    path = agent_logger.get_log_file_path()
    assert path is not None and "synthetic private reply" in path.read_text(encoding="utf-8")
    assert stat.S_IMODE(log_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.skipif(os.name != "posix", reason="requires POSIX file links")
@pytest.mark.parametrize("link", ["symlink", "hardlink"])
def test_agent_run_does_not_log_private_text_through_a_replaced_path(tmp_path, monkeypatch, link):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path / "profile"))
    agent_logger = AgentLogger()
    agent_logger.start_new_run()
    path = agent_logger.get_log_file_path()
    assert path is not None

    other = tmp_path / "untouched.txt"
    other.write_text("untouched", encoding="utf-8")
    path.unlink()
    if link == "symlink":
        path.symlink_to(other)
    else:
        os.link(other, path)
    agent_logger.log_response("synthetic private reply")

    assert other.read_text(encoding="utf-8") == "untouched"
    assert agent_logger.get_log_file_path() is None


def test_agent_logger_summarizes_large_records_by_default(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("BOX_AGENT_LOG_FULL_PAYLOAD", raising=False)
    monkeypatch.delenv("BOX_AGENT_LLM_DEBUG_FULL_PAYLOAD", raising=False)
    long_text = "x" * 2000
    agent_logger = AgentLogger()
    agent_logger.log_dir = tmp_path
    agent_logger.start_new_run()

    agent_logger.log_request([Message(role="user", content=long_text)], tools=[])
    agent_logger.log_response(
        long_text,
        tool_calls=[
            ToolCall(
                id="t1",
                type="function",
                function=FunctionCall(name="write_file", arguments={"content": long_text}),
            )
        ],
    )
    agent_logger.log_tool_result(
        "read_file",
        {"path": "deck.html"},
        result_success=True,
        result_content=long_text,
        raw_output={"full": long_text},
        tool_id="mcp:files/read_file",
        server_name="files",
    )

    log_text = agent_logger.get_log_file_path().read_text(encoding="utf-8")
    assert long_text not in log_text
    assert '"characters": 2000' in log_text
    assert '"mode": "summary"' in log_text
    assert '"tool_id": "mcp:files/read_file"' in log_text
    assert '"server_name": "files"' in log_text


def test_agent_logger_records_cache_fingerprint(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("BOX_AGENT_LOG_FULL_PAYLOAD", raising=False)
    monkeypatch.delenv("BOX_AGENT_LLM_DEBUG_FULL_PAYLOAD", raising=False)
    agent_logger = AgentLogger()
    agent_logger.log_dir = tmp_path
    agent_logger.start_new_run()

    agent_logger.log_request(
        [Message(role="system", content="system"), Message(role="user", content="hi")],
        tools=[],
        cache_fingerprint={
            "system_prompt_hash": "sha256:system",
            "tool_schema_hash": "sha256:tools",
            "mcp_tool_schema_hash": "sha256:mcp",
            "filtered_skill_names": ["pptx"],
            "preloaded_skill_names": ["pptx"],
        },
    )

    log_text = agent_logger.get_log_file_path().read_text(encoding="utf-8")
    assert '"cache_fingerprint"' in log_text
    assert '"system_prompt_hash": "sha256:system"' in log_text
    assert '"tool_schema_hash": "sha256:tools"' in log_text
    assert '"mcp_tool_schema_hash": "sha256:mcp"' in log_text
    assert '"pptx"' in log_text


@pytest.mark.parametrize("separate_logger", [False, True])
def test_agent_logger_uses_unique_run_files_within_one_second(tmp_path, monkeypatch, separate_logger) -> None:
    from datetime import datetime
    monkeypatch.setattr("box_agent.logger.datetime", SimpleNamespace(
        now=lambda: datetime(2026, 1, 1),
    ))
    agent_logger = AgentLogger()
    agent_logger.log_dir = tmp_path

    agent_logger.start_new_run()
    first = agent_logger.get_log_file_path()
    first.write_text("first run must remain intact", encoding="utf-8")
    if separate_logger:
        agent_logger = AgentLogger()
        agent_logger.log_dir = tmp_path
    agent_logger.start_new_run()
    second = agent_logger.get_log_file_path()

    assert first != second
    assert first.exists()
    assert first.read_text(encoding="utf-8") == "first run must remain intact"
    assert second.exists()


@pytest.mark.asyncio
async def test_openai_completion_logs_request_and_request_id(monkeypatch) -> None:
    records: list[dict] = []
    client = OpenAIClient(api_key="k", api_base="https://x.example/v1", model="m")

    parsed = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="ok", tool_calls=None, reasoning_details=None))],
        usage=None,
    )

    class FakeRawResponse:
        request_id = "req-openai-123"
        headers = {"x-request-id": "req-openai-123"}

        def parse(self):
            return parsed

    class FakeRawCompletions:
        async def create(self, **_params):
            return FakeRawResponse()

    class FakeCompletions:
        with_raw_response = FakeRawCompletions()

    class FakeChat:
        completions = FakeCompletions()

    client.client.chat = FakeChat()
    monkeypatch.delenv("BOX_AGENT_LLM_DEBUG", raising=False)

    token = set_llm_debug_sink(records.append)
    try:
        await client._make_api_request(
            [{"role": "user", "content": "hi"}],
            thinking_enabled=True,
        )
    finally:
        reset_llm_debug_sink(token)

    request_record = next(record for record in records if record["event"] == "llm/request")
    response_record = next(record for record in records if record["event"] == "llm/response_meta")
    assert request_record["provider"] == "openai"
    assert request_record["mode"] == "completion"
    assert request_record["payload"]["model"] == "m"
    assert request_record["payload"]["max_tokens"] == 64000
    assert request_record["payload"]["messages"][0]["content"] == "hi"
    assert request_record["payload"]["_payload_logging"]["mode"] == "summary"
    assert response_record["request_id"] == "req-openai-123"


@pytest.mark.asyncio
async def test_run_agent_loop_writes_llm_debug_records_to_agent_log(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("BOX_AGENT_LLM_DEBUG", "1")

    class DebugLLM:
        async def generate_stream(self, *, messages, tools, thinking_enabled=False, session_id="", **_):
            from box_agent.llm.debug_logging import log_llm_request, log_llm_response_meta

            log_llm_request(
                provider="openai",
                mode="stream",
                api_base="https://x.example/v1",
                params={
                    "model": "m",
                    "messages": [{"role": "user", "content": "hi"}],
                    "extra_headers": {"Authorization": "Bearer secret"},
                },
            )
            log_llm_response_meta(
                provider="openai",
                mode="stream",
                request_id="req-logger-123",
                headers={"x-request-id": "req-logger-123"},
            )
            yield StreamEvent(type="text", delta="ok")
            yield StreamEvent(type="finish", finish_reason="stop", provider_request_id="req-logger-123")

    agent_logger = AgentLogger()
    agent_logger.log_dir = tmp_path

    events = []
    async for event in run_agent_loop(
        llm=DebugLLM(),
        messages=[Message(role="user", content="hi")],
        tools={},
        max_steps=1,
        logger=agent_logger,
    ):
        events.append(event)

    log_text = agent_logger.get_log_file_path().read_text(encoding="utf-8")
    assert "LLM_DEBUG" in log_text
    assert "llm/request" in log_text
    assert "llm/response_meta" in log_text
    assert "req-logger-123" in log_text
    assert "Bearer secret" not in log_text
    assert "<redacted>" in log_text


@pytest.mark.asyncio
async def test_run_agent_loop_logs_cache_fingerprint_context(tmp_path) -> None:
    class OneShotLLM:
        async def generate_stream(self, *, messages, tools, thinking_enabled=False, session_id="", **_):
            yield StreamEvent(type="text", delta="ok")
            yield StreamEvent(type="finish", finish_reason="stop")

    class DemoTool(Tool):
        @property
        def name(self) -> str:
            return "demo"

        @property
        def description(self) -> str:
            return "Demo"

        @property
        def parameters(self) -> dict:
            return {"type": "object", "properties": {}}

        async def execute(self) -> ToolResult:
            return ToolResult(success=True, content="ok")

    agent_logger = AgentLogger()
    agent_logger.log_dir = tmp_path
    seen_fingerprints: list[dict] = []

    async for _event in run_agent_loop(
        llm=OneShotLLM(),
        messages=[Message(role="system", content="system"), Message(role="user", content="hi")],
        tools={"demo": DemoTool()},
        max_steps=1,
        logger=agent_logger,
        cache_fingerprint_context={
            "filtered_skill_names": ["pptx"],
            "preloaded_skill_names": ["pptx"],
        },
        cache_fingerprint_sink=seen_fingerprints.append,
    ):
        pass

    log_text = agent_logger.get_log_file_path().read_text(encoding="utf-8")
    assert '"cache_fingerprint"' in log_text
    assert '"system_prompt_hash": "sha256:' in log_text
    assert '"tool_schema_hash": "sha256:' in log_text
    assert '"mcp_tool_schema_hash": "sha256:' in log_text
    assert '"filtered_skill_names": [' in log_text
    assert '"preloaded_skill_names": [' in log_text
    assert seen_fingerprints
    assert seen_fingerprints[0]["filtered_skill_names"] == ["pptx"]
