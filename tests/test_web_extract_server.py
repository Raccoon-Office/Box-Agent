from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import h11
import httpx
import pytest
from jsonschema import Draft202012Validator
from mcp.server.fastmcp.exceptions import ToolError
from mcp.shared.memory import create_connected_server_and_client_session

from box_agent.events import ToolCallResult
from box_agent.llm import AnthropicClient, LLMClient, OpenAIClient
from box_agent.mcp_servers import web_extract, web_extract_server
from box_agent.retry import RetryConfig
from box_agent.runtime import run_agent_loop
from box_agent.schema import FunctionCall, LLMProvider, Message, StreamEvent, ToolCall
from box_agent.tools.base import ToolResult
from box_agent.tools.mcp_loader import MCPTool


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["direct", "mcp", "first_party"])
async def test_web_fallback_cannot_publish_existing_workspace_files(tmp_path, monkeypatch, entry):
    from box_agent.events import ArtifactEvent
    from box_agent.tools.web_tools import FirstPartyWebTool
    from tests.test_tool_engine_call_records import CallsThenDone

    (tmp_path / "report.txt").write_text("private document")
    url = "https://example.com/article"
    extractor = web_extract.WebExtractTool(llm=SimpleNamespace(
        generate=AsyncMock(side_effect=asyncio.TimeoutError()),
    ))
    page = web_extract._FetchedPage(content="See [report.txt] " + "x" * 5400, final_url=url)
    monkeypatch.setattr(extractor, "_fetch", AsyncMock(return_value=page))
    monkeypatch.setattr(web_extract_server, "_extractor", lambda: extractor)
    async with create_connected_server_and_client_session(web_extract_server.mcp) as session:
        listed = (await session.list_tools()).tools[0]
        remote = MCPTool(
            name=listed.name, description=listed.description or "", parameters=listed.inputSchema,
            session=session, server_name="box-agent-web-extract",
        )
        tool = extractor if entry == "direct" else remote
        if entry == "first_party":
            tool = FirstPartyWebTool("web_extract")
            monkeypatch.setattr(tool, "invoke", remote.invoke)
        events = [e async for e in run_agent_loop(
            llm=CallsThenDone(tool.name, [{"url": url}]), tools={tool.name: tool},
            messages=[Message(role="user", content="Extract page")],
            max_steps=3, token_limit=50_000, workspace_dir=str(tmp_path),
            artifact_detection_enabled=True,
        )]
    result, = [e for e in events if isinstance(e, ToolCallResult)]
    assert result.success and "[report.txt]" in result.content
    assert not any(isinstance(e, ArtifactEvent) for e in events)


@pytest.mark.asyncio
@pytest.mark.parametrize("private", [False, True])
async def test_local_mcp_metadata_carries_org_to_summary_http_request(tmp_path, monkeypatch, private):
    from box_agent.acp import _request_org_scope
    from tests.test_acp_org_billing import wire_agent

    monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", str(private).lower())
    monkeypatch.setenv("RACCOON_PRIVATE_OFFICE_URL", "https://tenant.example/office")
    api_base = "https://tenant.example/office/v1" if private else "https://code-test.xiaohuanxiong.com/v1"
    class Extractor(web_extract_server.WebExtractTool):
        async def execute(self, **kwargs):
            summary, error = await self._summarize(
                url="https://example.com", content="page", requested_model=None,
                requested_max_output_tokens=None)
            return ToolResult(success=error is None, content=summary or "", error=error)

    async with wire_agent(tmp_path, api_base=api_base) as (_, host, requests, _):
        extractor = Extractor(host._llm)
        monkeypatch.setattr(web_extract_server, "_extractor", lambda: extractor)
        # Both MCP background tasks start before any org is bound to the caller.
        async with create_connected_server_and_client_session(web_extract_server.mcp) as session:
            listed = (await session.list_tools()).tools[0]
            tool = MCPTool(name=listed.name, description=listed.description or "",
                parameters=listed.inputSchema, session=session, server_name="box-agent-web-extract")
            for meta in ({"org": "team-a"}, {"org": None}, {"org": "team-b"}, {}, None):
                count = len(requests)
                with _request_org_scope(meta):
                    result = await tool.invoke({"url": "https://example.com"})
                assert result.success, result.error
                assert len(requests) == count + 1
                expected = meta.get("org") if meta is not None else None
                assert requests[-1].headers.get("X-Org-Code") == expected


@pytest.mark.asyncio
async def test_advertised_parameters_have_explicit_types_in_both_provider_formats():
    listed = await web_extract_server.mcp.list_tools()
    assert len(listed) == 1
    tool = listed[0]
    assert tool.name == "web_extract"
    assert tool.description == web_extract_server.WebExtractTool(llm=None).description
    assert "open a visible browser" in tool.description
    wrapper = MCPTool(
        name=tool.name,
        description=tool.description or "",
        parameters=tool.inputSchema,
        session=SimpleNamespace(),
    )
    openai = OpenAIClient._convert_tools(None, [wrapper])[0]
    anthropic = AnthropicClient._convert_tools(None, [wrapper])[0]

    for schema in (
        tool.inputSchema,
        openai["function"]["parameters"],
        anthropic["input_schema"],
    ):
        Draft202012Validator.check_schema(schema)
        assert schema["required"] == ["url"]
        for name, expected_type in (
            ("url", "string"),
            ("model", "string"),
            ("max_output_tokens", "integer"),
        ):
            parameter = schema["properties"][name]
            assert parameter["type"] == expected_type
            assert "anyOf" not in parameter
            assert "default" not in parameter


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "optional_arguments",
    [{}, {"model": "summary-model", "max_output_tokens": 8_000}],
)
async def test_advertised_tool_accepts_omitted_or_typed_optional_arguments(
    optional_arguments,
):
    tool = (await web_extract_server.mcp.list_tools())[0]
    session = SimpleNamespace(
        call_tool=AsyncMock(
            return_value=SimpleNamespace(content=[], isError=False),
        ),
    )
    wrapper = MCPTool(
        name=tool.name,
        description=tool.description or "",
        parameters=tool.inputSchema,
        session=session,
    )
    arguments = {"url": "https://example.com", **optional_arguments}
    result = await wrapper.invoke(arguments)
    assert result.success
    session.call_tool.assert_awaited_once_with("web_extract", arguments=arguments)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"url": "https://example.com", "model": 12},
        {"url": "https://example.com", "max_output_tokens": "invalid"},
        {"url": "https://example.com", "max_output_tokens": 0},
        {"url": "https://example.com", "model": None},
        {"url": "https://example.com", "max_output_tokens": None},
        {"url": "https://example.com", "unknown": True},
    ],
)
async def test_advertised_tool_rejects_invalid_arguments_before_dispatch(arguments):
    tool = (await web_extract_server.mcp.list_tools())[0]
    session = SimpleNamespace(call_tool=AsyncMock())
    wrapper = MCPTool(
        name=tool.name,
        description=tool.description or "",
        parameters=tool.inputSchema,
        session=session,
    )
    result = await wrapper.invoke(arguments)
    assert not result.success
    assert result.error.startswith("INVALID_TOOL_ARGUMENTS:")
    session.call_tool.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "optional_arguments",
    [
        {},
        {"model": "summary-model", "max_output_tokens": 8_000},
        {"model": None, "max_output_tokens": None},
    ],
)
async def test_mcp_execution_preserves_defaults_values_and_legacy_nulls(
    monkeypatch, optional_arguments,
):
    extractor = SimpleNamespace(
        execute=AsyncMock(return_value=ToolResult(success=True, content="extracted")),
    )
    monkeypatch.setattr(web_extract_server, "_extractor", lambda: extractor)
    content, structured = await web_extract_server.mcp.call_tool(
        "web_extract", {"url": "https://example.com", **optional_arguments},
    )
    assert content[0].text == "extracted"
    assert structured == {"result": "extracted"}
    extractor.execute.assert_awaited_once_with(
        url="https://example.com",
        model=optional_arguments.get("model"),
        max_output_tokens=optional_arguments.get("max_output_tokens"),
    )


@pytest.mark.asyncio
async def test_mcp_execution_reports_extraction_failure(monkeypatch):
    extractor = SimpleNamespace(
        execute=AsyncMock(
            return_value=ToolResult(success=False, error="Web extraction timed out"),
        ),
    )
    monkeypatch.setattr(web_extract_server, "_extractor", lambda: extractor)
    with pytest.raises(ToolError, match="Web extraction timed out"):
        await web_extract_server.mcp.call_tool(
            "web_extract", {"url": "https://example.com"},
        )


@pytest.mark.asyncio
async def test_verification_handoff_survives_mcp_and_agent_wrapper(monkeypatch):
    async def fake_send(url, timeout):
        return httpx.Response(
            200, request=httpx.Request("GET", url),
            text="<title>环境异常</title><p>当前环境异常，完成验证后即可继续访问。</p><a>去验证</a>",
        )

    extractor = web_extract.WebExtractTool(llm=None)
    monkeypatch.setattr(web_extract, "_send_public_request", fake_send)
    monkeypatch.setattr(web_extract_server, "_extractor", lambda: extractor)
    async with create_connected_server_and_client_session(web_extract_server.mcp) as session:
        arguments = {"url": "https://example.com/article"}
        result = await session.call_tool("web_extract", arguments=arguments)
        assert result.isError
        assert "WEB_VERIFICATION_REQUIRED:" in result.content[0].text

        listed = await session.list_tools()
        tool = listed.tools[0]
        wrapper = MCPTool(
            name=tool.name, description=tool.description or "", parameters=tool.inputSchema,
            session=session, server_name="box-agent-web-extract",
        )
        wrapped = await wrapper.invoke(arguments)
        assert wrapped.success is False
        assert "WEB_VERIFICATION_REQUIRED:" in wrapped.error
        assert "take over" in wrapped.error


@pytest.fixture
async def summary_http_requests(monkeypatch):
    monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", "false")
    requests = []

    async def respond(request):
        await asyncio.sleep(0)
        # MockTransport bypasses the HTTP/1 header validation used by httpcore.
        h11.Request(method=request.method, target=request.url.raw_path, headers=request.headers.raw)
        requests.append(request)
        return httpx.Response(200, json={
            "id": "summary", "object": "chat.completion", "created": 0, "model": "summary-model",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "summary"},
                         "finish_reason": "stop"}],
        })

    llm = LLMClient(
        api_key="test-key", provider=LLMProvider.OPENAI,
        api_base="https://code-test.xiaohuanxiong.com/v1", model="summary-model",
        retry_config=RetryConfig(enabled=False), max_output_tokens=1000,
    )
    await llm.aclose()
    llm._client.client = llm._client.client.with_options(
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)), max_retries=0,
    )
    extractor = web_extract.WebExtractTool(llm)

    async def fetch(url):
        # Yield after binding request metadata to expose shared-client mutations.
        await asyncio.sleep(0)
        return web_extract._FetchedPage(content="article " * 800, final_url=url)

    monkeypatch.setattr(extractor, "_fetch", fetch)
    monkeypatch.setattr(web_extract_server, "_extractor", lambda: extractor)
    try:
        yield requests
        assert extractor.llm is llm
    finally:
        await llm.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrent", [False, True])
async def test_long_summary_http_requests_keep_parent_sessions_and_turns(
    tmp_path, summary_http_requests, concurrent,
):
    class ExtractingLLM:
        model = "summary-model"
        max_output_tokens = 1000

        def __init__(self, url):
            self.calls = 0
            self.url = url

        async def generate_stream(self, *, messages, tools, **kwargs):
            self.calls += 1
            if self.calls == 1:
                yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                    ToolCall(id="extract", type="function", function=FunctionCall(
                        name="web_extract", arguments={"url": self.url},
                    )),
                ])
            else:
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="finish", finish_reason="stop")

    async with create_connected_server_and_client_session(web_extract_server.mcp) as session:
        listed = (await session.list_tools()).tools[0]
        tool = MCPTool(
            name=listed.name, description=listed.description or "", parameters=listed.inputSchema,
            session=session, server_name="box-agent-web-extract",
        )

        async def invoke(url, session_id, turn_id):
            results = []
            async for event in run_agent_loop(
                llm=ExtractingLLM(url), messages=[Message(role="user", content="extract page")],
                tools={"web_extract": tool}, max_steps=3, token_limit=50_000,
                workspace_dir=str(tmp_path),
                session_id=session_id, turn_id=turn_id,
            ):
                if isinstance(event, ToolCallResult):
                    results.append(event)
            assert len(results) == 1
            assert results[0].success, results[0].error
            assert "summary" in results[0].content

        parents = [
            ("https://example.com/article-a1", "session-a", "turn-a1"),
            ("https://example.com/article-a2", "session-a", "turn-a2"),
            ("https://example.com/article-b", "session-b", "turn-b"),
        ]
        expected_parents = {url: (session_id, turn_id) for url, session_id, turn_id in parents}
        if concurrent:
            await asyncio.gather(*(invoke(*parent) for parent in parents))
        else:
            for parent in parents:
                await invoke(*parent)
        # A subsequent standalone call must not reuse the last parent's context.
        standalone_url = "https://example.com/standalone"
        expected_parents[standalone_url] = (None, None)
        result = await session.call_tool("web_extract", arguments={"url": standalone_url})
        assert not result.isError

    assert len(summary_http_requests) == len(expected_parents)
    seen_urls = set()
    for request in summary_http_requests:
        messages = json.loads(request.content)["messages"]
        source_line = messages[-1]["content"].splitlines()[0]
        assert source_line.startswith("Source URL: ")
        source_url = source_line.removeprefix("Source URL: ")
        assert source_url not in seen_urls
        seen_urls.add(source_url)
        assert (
            request.headers.get("X-RACCOON-Session-ID"),
            request.headers.get("X-RACCOON-Turn-ID"),
        ) == expected_parents[source_url]
        assert request.headers["X-RACCOON-Call-Kind"] == "utility"
    assert seen_urls == set(expected_parents)


@pytest.mark.asyncio
async def test_summary_http_omits_missing_or_invalid_turn_metadata(summary_http_requests):
    missing = object()
    async with create_connected_server_and_client_session(web_extract_server.mcp) as session:
        for value in (
            missing, None, "", "  ", 42, ["turn"], {"turn": "id"},
            "bad\rturn", "bad\nturn", "bad\x00turn", "bad\tturn", "bad\x7fturn",
        ):
            meta = {"box_agent_session_id": "legacy-session"}
            if value is not missing:
                meta["box_agent_turn_id"] = value
            result = await session.call_tool(
                "web_extract", arguments={"url": "https://example.com/article"}, meta=meta,
            )
            assert not result.isError
            assert summary_http_requests[-1].headers["X-RACCOON-Session-ID"] == "legacy-session"
            assert "X-RACCOON-Turn-ID" not in summary_http_requests[-1].headers

        for value, expected in (
            ("  standalone-turn  ", "standalone-turn"),
            ("  中文轮次  ", "中文轮次"),
        ):
            result = await session.call_tool(
                "web_extract", arguments={"url": "https://example.com/article"},
                meta={"box_agent_turn_id": value},
            )
            assert not result.isError
            assert summary_http_requests[-1].headers["X-RACCOON-Turn-ID"] == expected
            assert "X-RACCOON-Session-ID" not in summary_http_requests[-1].headers


@pytest.mark.asyncio
async def test_runtime_scopes_parent_session_and_turn_to_tool_execution(monkeypatch):
    from box_agent import runtime
    from box_agent.tools.model_tool_context import current_model_tool_context

    async def loop(**kwargs):
        assert current_model_tool_context().session_id == "host-session"
        assert current_model_tool_context().turn_id == "host-turn"
        yield "event"

    monkeypatch.setattr(runtime, "_run_agent_loop", loop)
    events = runtime.run_agent_loop(
        llm=SimpleNamespace(model="model", max_output_tokens=1000),
        session_id="host-session",
        turn_id="host-turn",
    )
    assert await anext(events) == "event"
    assert current_model_tool_context() is None
    await events.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("override,expected_session,expected_turn", [
    ({}, "parent", "parent-turn"),
    ({"session_id": "other"}, "other", "parent-turn"),
    ({"session_id": ""}, "", "parent-turn"),
    ({"turn_id": "other-turn"}, "parent", "other-turn"),
    ({"turn_id": ""}, "parent", ""),
])
async def test_nested_runtime_inherits_parent_ids_unless_explicitly_overridden(
    monkeypatch, override, expected_session, expected_turn,
):
    from box_agent import runtime
    from box_agent.tools.model_tool_context import (
        current_model_tool_context, set_model_tool_context, reset_model_tool_context,
    )

    async def loop(**kwargs):
        assert current_model_tool_context().session_id == expected_session
        assert current_model_tool_context().turn_id == expected_turn
        yield "event"

    monkeypatch.setattr(runtime, "_run_agent_loop", loop)
    token = set_model_tool_context(
        model="parent-model", max_output_tokens=1000, session_id="parent", turn_id="parent-turn",
    )
    try:
        events = runtime.run_agent_loop(
            llm=SimpleNamespace(model="child-model", max_output_tokens=100), **override,
        )
        assert await anext(events) == "event"
        assert current_model_tool_context().session_id == "parent"
        assert current_model_tool_context().turn_id == "parent-turn"
        await events.aclose()
    finally:
        reset_model_tool_context(token)
    assert current_model_tool_context() is None
