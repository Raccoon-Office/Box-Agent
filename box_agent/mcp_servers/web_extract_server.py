"""Expose Box-Agent's direct web extractor as a stdio MCP server."""

from __future__ import annotations

from copy import copy
from functools import lru_cache
from typing import Any

from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.fastmcp.tools import Tool as MCPFunctionTool
from mcp.types import CallToolResult, TextContent

from box_agent.auth import normalize_request_org, scoped_request_org
from box_agent.config import Config
from box_agent.llm import LLMClient
from box_agent.llm.llm_wrapper import SessionBoundLLM
from box_agent.mcp_servers.web_extract import WebExtractTool
from box_agent.retry import RetryConfig
from box_agent.schema import LLMProvider


def _create_configured_llm() -> LLMClient:
    config = Config.load()
    retry = config.llm.retry
    provider = (
        LLMProvider.ANTHROPIC
        if config.llm.provider.lower() == "anthropic"
        else LLMProvider.OPENAI
    )
    return LLMClient(
        api_key=config.llm.api_key,
        provider=provider,
        api_base=config.llm.api_base,
        model=config.llm.model,
        retry_config=RetryConfig(
            enabled=retry.enabled,
            max_retries=retry.max_retries,
            initial_delay=retry.initial_delay,
            max_delay=retry.max_delay,
            exponential_base=retry.exponential_base,
        ),
        max_output_tokens=config.llm.max_output_tokens,
        max_request_body_bytes=config.llm.max_request_body_bytes,
        auth_file=config.llm.auth_file,
        timeout=config.llm.timeout,
        reasoning_effort_when_disabled=config.llm.reasoning_effort_when_disabled,
    )


@lru_cache(maxsize=1)
def _extractor() -> WebExtractTool:
    return WebExtractTool(llm=_create_configured_llm())


class _PageFailure(ValueError):
    """Only the extractor can mark a failure as recoverable."""


class _WebExtractServer(FastMCP):
    async def call_tool(self, name: str, arguments: dict[str, Any]):
        # Preserve FastMCP's str output schema and successful result conversion.
        # FastMCP wraps exceptions in ToolError, retaining the original cause.
        try:
            return await super().call_tool(name, arguments)
        except ToolError as exc:
            if not isinstance(exc.__cause__, _PageFailure):
                raise
            return CallToolResult(
                isError=True,
                content=[TextContent(type="text", text=str(exc))],
                _meta={"box_agent/error_kind": "business"},
            )


async def web_extract(
    url: str,
    model: str | None = None,
    max_output_tokens: int | None = None,
    ctx: Context = None,
) -> str:
    """Fetch one URL and return extracted text or an LLM summary."""
    extractor = _extractor()
    org = None
    if ctx is not None:
        try:
            meta = ctx.request_context.meta
        except ValueError:
            meta = None
        if meta is not None and hasattr(meta, "box_agent_org"):
            value = meta.box_agent_org
            org = normalize_request_org(None if value == "" else value)
        session_id = getattr(meta, "box_agent_session_id", None)
        session_id = session_id.strip() if isinstance(session_id, str) else ""
        turn_id = getattr(meta, "box_agent_turn_id", None)
        turn_id = turn_id.strip() if isinstance(turn_id, str) else ""
        if any(ord(char) < 32 or ord(char) == 127 for char in turn_id):
            turn_id = ""
        if session_id or turn_id:
            extractor = copy(extractor)
            extractor.llm = SessionBoundLLM(extractor.llm)
            extractor.llm.set_request_context(session_id=session_id, turn_id=turn_id)
    with scoped_request_org(org):
        result = await extractor.execute(
            url=url,
            model=model,
            max_output_tokens=max_output_tokens,
        )
    if not result.success:
        if result.error_kind == "business":
            raise _PageFailure(result.error or "Web extraction failed")
        raise ValueError(result.error or "Web extraction failed")
    return result.content or ""


_mcp_tool = MCPFunctionTool.from_function(
    web_extract,
    name="web_extract",
    description=WebExtractTool(llm=None).description,
)
# Reuse the tool's explicit schema: FastMCP's inferred nullable unions can be
# rejected by model APIs. Keep the function metadata accepting legacy nulls.
_mcp_tool.parameters = WebExtractTool(llm=None).parameters
mcp = _WebExtractServer(
    "box-agent-web-extract",
    instructions=(
        "Fetch public HTTP(S) pages without executing JavaScript. Long pages are "
        "summarized with the configured Box-Agent model or the model requested by "
        "the caller."
    ),
    tools=[_mcp_tool],
)


def main() -> None:
    """Run the bundled MCP server over stdio."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
