"""Anthropic LLM client implementation."""

import inspect
import logging
import os
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from time import monotonic
from typing import Any

import anthropic
from anthropic._constants import DEFAULT_CONNECTION_LIMITS

from ..auth import is_private_service_url
from ..network_tls import async_http_client, windows_trust_enabled
from ..retry import RetryConfig, StreamInterrupted, async_retry, is_retryable_stream_error
from ..schema import FunctionCall, LLMResponse, Message, StreamEvent, TokenUsage, ToolCall
from ..tools.argument_limits import (
    PROVIDER_STREAM_ACTIVITY_INTERVAL_SECONDS,
    TOOL_ARGUMENT_ACTIVITY_BUCKET_CHARS,
    streamed_argument_limit,
)
from .base import LLMClientBase
from .image_payload import MAX_IMAGE_CONTEXT_BODY_BYTES, inspect_image_request, validate_image_request
from .error_messages import is_retryable_llm_error
from .debug_logging import (
    log_llm_error_meta,
    log_llm_request,
    log_llm_response_meta,
    request_id_from_headers,
)

logger = logging.getLogger(__name__)

# Hard-coded budget for extended thinking. Kept intentionally low — budgets
# larger than this rarely improve answer quality for agentic workflows and
# waste tokens. Tune here if we ever expose it as config.
_THINKING_BUDGET = 8000


_PROMPT_CACHE_ENV = "BOX_AGENT_PROMPT_CACHE"
_EPHEMERAL = {"type": "ephemeral"}
# Anthropic rejects cache_control on these blocks; empty text blocks are
# invalid with or without it.
_UNCACHEABLE_BLOCKS = frozenset({"thinking", "redacted_thinking"})


def prompt_cache_enabled(env: Any = None) -> bool:
    """Prompt-cache breakpoints are on unless BOX_AGENT_PROMPT_CACHE disables them."""
    value = (os.environ if env is None else env).get(_PROMPT_CACHE_ENV, "")
    return value.strip().lower() not in {"0", "false", "off", "no"}


def _has_cache_control(value: Any) -> bool:
    """True when any block already sets cache_control (a key, not message text)."""
    if isinstance(value, dict):
        return "cache_control" in value or any(_has_cache_control(item) for item in value.values())
    if isinstance(value, list):
        return any(_has_cache_control(item) for item in value)
    return False


def apply_cache_breakpoints(params: dict[str, Any]) -> None:
    """Mark the stable prefix and the conversation tail as cache breakpoints.

    Prefix order is tools -> system -> messages, so one breakpoint on the
    system block covers both fixed tool schemas and the system prompt, and a
    rolling breakpoint on the last cacheable message block lets each step read
    the previous step's prefix. At most two of Anthropic's four breakpoints
    are used. Blocks are copied before marking: message content may be shared
    with stored conversation history and must not be mutated.

    A request that already carries any cache_control (a caller's own
    breakpoints, possibly with a 1h TTL) is left untouched: adding ours could
    exceed the four-breakpoint limit, put a shorter TTL ahead of a longer one,
    or overwrite the caller's TTL.
    """
    if _has_cache_control([params.get("tools"), params.get("system"), params.get("messages")]):
        return
    system = params.get("system")
    if isinstance(system, str) and system:
        params["system"] = [{"type": "text", "text": system, "cache_control": _EPHEMERAL}]
    elif params.get("tools"):
        tools = params["tools"]
        params["tools"] = [*tools[:-1], {**tools[-1], "cache_control": _EPHEMERAL}]
    messages = params.get("messages") or []
    for index in range(len(messages) - 1, -1, -1):
        content = messages[index].get("content")
        if isinstance(content, str):
            if not content:
                continue
            blocks = [{"type": "text", "text": content}]
        elif isinstance(content, list):
            blocks = list(content)
        else:
            continue
        for position in range(len(blocks) - 1, -1, -1):
            block = blocks[position]
            if not isinstance(block, dict) or block.get("type") in _UNCACHEABLE_BLOCKS:
                continue
            if block.get("type") == "text" and not block.get("text"):
                continue
            blocks[position] = {**block, "cache_control": _EPHEMERAL}
            messages[index] = {**messages[index], "content": blocks}
            return


async def _await_if_needed(value: Any) -> Any:
    """Return awaitable SDK values and direct SDK values through one path."""
    if inspect.isawaitable(value):
        return await value
    return value


class AnthropicClient(LLMClientBase):
    """LLM client using Anthropic's protocol.

    This client uses the official Anthropic SDK and supports:
    - Extended thinking content
    - Tool calling
    - Retry logic
    """

    provider = "anthropic"

    def __init__(
        self,
        api_key: str,
        api_base: str = "https://api.anthropic.com",
        model: str = "claude-sonnet-4-20250514",
        retry_config: RetryConfig | None = None,
        max_output_tokens: int = 64000,
        auth_token: str = "",
        auth_file: str = "",
        timeout: float = 600.0,
        max_request_body_bytes: int | None = None,
    ):
        """Initialize Anthropic client.

        Args:
            api_key: API key for authentication
            api_base: Base URL for the API
            model: Model name to use
            retry_config: Optional retry configuration
            max_output_tokens: Per-request ``max_tokens`` value sent to the API.
            auth_token: Optional in-memory product login token.
            auth_file: Optional auth.json path read before every request.
            timeout: Wall-clock cap (seconds) for each request to the API.
            max_request_body_bytes: Optional lower endpoint limit. The complete request
                defaults to a maximum of 30 MB.
        """
        super().__init__(
            api_key, api_base, model, retry_config,
            auth_token=auth_token, auth_file=auth_file, timeout=timeout,
        )
        self.max_output_tokens = max_output_tokens
        if max_request_body_bytes is not None and (type(max_request_body_bytes) is not int or max_request_body_bytes <= 0):
            raise ValueError("max_request_body_bytes must be a positive integer or null")
        self.max_request_body_bytes = min(max_request_body_bytes or MAX_IMAGE_CONTEXT_BODY_BYTES,
                                          MAX_IMAGE_CONTEXT_BODY_BYTES)

        private_service = is_private_service_url(api_base)
        # Initialize Anthropic async client
        self.client = anthropic.AsyncAnthropic(
            base_url=api_base,
            api_key=api_key,
            timeout=timeout,
            **({"max_retries": 0} if self.retry_config.single_attempt else {}),
            http_client=(
                async_http_client(
                    factory=anthropic.DefaultAsyncHttpxClient, follow_redirects=not private_service,
                    limits=DEFAULT_CONNECTION_LIMITS,
                )
                if private_service or windows_trust_enabled() else None
            ),
        )

    def _request_body_params(
        self, system_message: str | None, api_messages: list[dict[str, Any]],
        tools: list[Any] | None, *, thinking_enabled: bool,
        max_output_tokens: int | None = None,
    ) -> dict[str, Any]:
        """Share exact request parameters between preflight and both transports."""
        max_tokens = self.max_output_tokens if max_output_tokens is None else max_output_tokens
        params: dict[str, Any] = {"max_tokens": max_tokens, "messages": api_messages}
        if self.model:
            params["model"] = self.model
        if system_message:
            params["system"] = system_message
        if tools:
            params["tools"] = self._convert_tools(tools)
        effort = getattr(self, "reasoning_effort", None)
        import re
        adaptive = re.search(r"(?:^|[/.])claude-opus-4[.-][78](?:$|[-:])", self.model or "")
        if adaptive and thinking_enabled and effort != "fast":
            params["thinking"] = {"type": "adaptive"}
            if effort is not None:
                # The bundled SDK predates output_config; extra_body merges at HTTP top level.
                params["extra_body"] = {"output_config": {"effort": effort}}
        elif thinking_enabled and effort != "fast":
            budget = {
                "low": 2000, "medium": 4000, "high": 8000, "xhigh": 16000, "max": 32000,
            }.get(effort, _THINKING_BUDGET)
            # Thinking and the final response share max_tokens. Reserve a
            # quarter (at least 1024 tokens) for text or tool arguments rather
            # than allowing high efforts to consume almost the entire cap.
            response_reserve = max(1024, (max_tokens + 3) // 4)
            budget = min(budget, max_tokens - response_reserve)
            if budget < 1024:
                raise ValueError(
                    "thinking requires max_output_tokens of at least 2048 "
                    "to leave room for the final response"
                )
            params["thinking"] = {"type": "enabled", "budget_tokens": budget}
        if prompt_cache_enabled():
            apply_cache_breakpoints(params)
        return params

    def preflight_image_request(
        self, messages: list[Message], tools: list[Any] | None = None, *,
        thinking_enabled: bool = False, stream: bool = True,
    ) -> dict[str, Any]:
        """Measure exact Anthropic JSON without changing image bytes or state."""
        system, api_messages = self._convert_messages(messages)
        params = self._request_body_params(system, api_messages, tools, thinking_enabled=thinking_enabled)
        if stream:
            # messages.stream adds this internally; it is not an accepted
            # keyword of that SDK helper itself.
            params["stream"] = True
        return inspect_image_request(params, getattr(self, "max_request_body_bytes", None))

    def _validate_request_body(self, params: dict[str, Any], *, stream: bool = False) -> None:
        limit = getattr(self, "max_request_body_bytes", None)
        if limit is not None:
            validate_image_request({**params, "stream": True} if stream else params, limit)

    async def _make_api_request(
        self,
        system_message: str | None,
        api_messages: list[dict[str, Any]],
        tools: list[Any] | None = None,
        *,
        thinking_enabled: bool = False,
        max_output_tokens: int | None = None,
        session_id: str = "",
        turn_id: str = "",
        title: str = "",
        call_kind: str = "",
    ) -> anthropic.types.Message:
        """Execute API request (core method that can be retried).

        Args:
            system_message: Optional system message
            api_messages: List of messages in Anthropic format
            tools: Optional list of tools
            thinking_enabled: When True, add ``thinking`` config with an
                8000-token budget (Anthropic native extended thinking).

        Returns:
            Anthropic Message response

        Raises:
            Exception: API call failed
        """

        async def _once():
            params = self._request_body_params(
                system_message, api_messages, tools, thinking_enabled=thinking_enabled,
                max_output_tokens=max_output_tokens,
            )

            auth_headers = await self._auth_headers(
                self._request_headers(session_id, turn_id, title, call_kind)
            )
            if auth_headers:
                params["extra_headers"] = auth_headers

            self._validate_request_body(params)
            log_llm_request(provider="anthropic", mode="completion", api_base=self.api_base, params=params)

            try:
                raw_response = await _await_if_needed(
                    self.client.messages.with_raw_response.create(**params)
                )
                log_llm_response_meta(
                    provider="anthropic",
                    mode="completion",
                    request_id=getattr(raw_response, "request_id", None),
                    headers=getattr(raw_response, "headers", None),
                )
                response = await _await_if_needed(raw_response.parse())
            except AttributeError:
                if self.retry_config.single_attempt:
                    raise
                # Test doubles and older SDK-compatible clients may not expose
                # ``with_raw_response``. Keep the request log and fall back to the
                # existing behavior, but request-id metadata will be unavailable.
                response = await _await_if_needed(self.client.messages.create(**params))
            except Exception as exc:
                log_llm_error_meta(provider="anthropic", mode="completion", exc=exc)
                raise

            return response
        if self.retry_config.single_attempt:
            return await _once()
        return await self._call_with_hosted_auth_retry(_once)


    def _convert_tools(self, tools: list[Any]) -> list[dict[str, Any]]:
        """Convert tools to Anthropic format.

        Anthropic tool format:
        {
            "name": "tool_name",
            "description": "Tool description",
            "input_schema": {
                "type": "object",
                "properties": {...},
                "required": [...]
            }
        }

        Args:
            tools: List of Tool objects or dicts

        Returns:
            List of tools in Anthropic dict format
        """
        result = []
        for tool in tools:
            if isinstance(tool, dict):
                result.append(tool)
            elif hasattr(tool, "to_schema"):
                # Tool object with to_schema method
                result.append(tool.to_schema())
            else:
                raise TypeError(f"Unsupported tool type: {type(tool)}")
        return result

    def _convert_messages(self, messages: list[Message]) -> tuple[str | None, list[dict[str, Any]]]:
        """Convert internal messages to Anthropic format.

        Args:
            messages: List of internal Message objects

        Returns:
            Tuple of (system_message, api_messages)
        """
        system_message = None
        api_messages = []

        for msg in messages:
            if msg.role == "system":
                system_message = msg.content
                continue

            # For user and assistant messages
            if msg.role in ["user", "assistant"]:
                # Handle assistant messages with thinking or tool calls
                if msg.role == "assistant" and (msg.thinking or msg.tool_calls):
                    # Build content blocks for assistant with thinking and/or tool calls
                    content_blocks = []

                    # Add thinking block if present
                    if msg.thinking:
                        content_blocks.append({"type": "thinking", "thinking": msg.thinking})

                    # Add text content if present
                    if msg.content:
                        content_blocks.append({"type": "text", "text": msg.content})

                    # Add tool use blocks
                    if msg.tool_calls:
                        for tool_call in msg.tool_calls:
                            content_blocks.append(
                                {
                                    "type": "tool_use",
                                    "id": tool_call.id,
                                    "name": tool_call.function.name,
                                    "input": tool_call.function.arguments,
                                }
                            )

                    api_messages.append({"role": "assistant", "content": content_blocks})
                else:
                    api_messages.append(
                        {
                            "role": msg.role,
                            "content": self._convert_input_content(msg.model_content()),
                        }
                    )

            # For tool result messages
            elif msg.role == "tool":
                # Anthropic uses user role with tool_result content blocks
                api_messages.append(
                    {
                        "role": "user",
                        "content": [
                            {
                                "type": "tool_result",
                                "tool_use_id": msg.tool_call_id,
                                "content": msg.content,
                            }
                        ],
                    }
                )

        # Anthropic requires strict user/assistant alternation. A tool result
        # is represented as a user message, and a request-only image overlay
        # may immediately follow it, so coalesce adjacent user turns.
        merged_messages: list[dict[str, Any]] = []
        for api_message in api_messages:
            if (
                merged_messages
                and api_message["role"] == "user"
                and merged_messages[-1]["role"] == "user"
            ):
                previous_content = merged_messages[-1]["content"]
                current_content = api_message["content"]
                if isinstance(previous_content, str):
                    previous_content = [{"type": "text", "text": previous_content}]
                if isinstance(current_content, str):
                    current_content = [{"type": "text", "text": current_content}]
                merged_messages[-1]["content"] = [
                    *previous_content,
                    *current_content,
                ]
            else:
                merged_messages.append(api_message)

        return system_message, merged_messages

    @staticmethod
    def _convert_input_content(content: Any) -> Any:
        """Translate canonical multimodal blocks to Anthropic wire blocks."""
        if not isinstance(content, list):
            return content
        converted: list[dict[str, Any]] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "input_image":
                media_type = block.get("media_type")
                data = block.get("data")
                if media_type not in {"image/png", "image/jpeg"} or not isinstance(
                    data, str
                ) or not data:
                    raise ValueError("invalid canonical input_image block")
                converted.append(
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": media_type,
                            "data": data,
                        },
                    }
                )
            else:
                converted.append(block)
        return converted

    def _prepare_request(
        self,
        messages: list[Message],
        tools: list[Any] | None = None,
    ) -> dict[str, Any]:
        """Prepare the request for Anthropic API.

        Args:
            messages: List of conversation messages
            tools: Optional list of available tools

        Returns:
            Dictionary containing request parameters
        """
        system_message, api_messages = self._convert_messages(messages)

        return {
            "system_message": system_message,
            "api_messages": api_messages,
            "tools": tools,
        }

    def _parse_response(self, response: anthropic.types.Message) -> LLMResponse:
        """Parse Anthropic response into LLMResponse.

        Args:
            response: Anthropic Message response

        Returns:
            LLMResponse object
        """
        # Extract text content, thinking, and tool calls
        text_content = ""
        thinking_content = ""
        tool_calls = []

        for block in (response.content or []):
            if block.type == "text":
                text_content += block.text
            elif block.type == "thinking":
                thinking_content += block.thinking
            elif block.type == "tool_use":
                # Parse Anthropic tool_use block
                tool_calls.append(
                    ToolCall(
                        id=block.id,
                        type="function",
                        function=FunctionCall(
                            name=block.name,
                            arguments=block.input,
                        ),
                    )
                )

        # Extract token usage from response
        # Anthropic usage includes: input_tokens, output_tokens, cache_read_input_tokens, cache_creation_input_tokens
        usage = None
        if hasattr(response, "usage") and response.usage:
            input_tokens = response.usage.input_tokens or 0
            output_tokens = response.usage.output_tokens or 0
            cache_read_tokens = getattr(response.usage, "cache_read_input_tokens", 0) or 0
            cache_creation_tokens = getattr(response.usage, "cache_creation_input_tokens", 0) or 0
            total_input_tokens = input_tokens + cache_read_tokens + cache_creation_tokens
            usage = TokenUsage(
                prompt_tokens=total_input_tokens,
                completion_tokens=output_tokens,
                total_tokens=total_input_tokens + output_tokens,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_creation_input_tokens=cache_creation_tokens,
                cache_read_input_tokens=cache_read_tokens,
            )

        return LLMResponse(
            content=text_content,
            thinking=thinking_content if thinking_content else None,
            tool_calls=tool_calls if tool_calls else None,
            finish_reason=response.stop_reason or "stop",
            usage=usage,
            provider_response_id=str(response.id) if getattr(response, "id", None) else None,
        )

    async def generate(
        self,
        messages: list[Message],
        tools: list[Any] | None = None,
        *,
        thinking_enabled: bool = False,
        max_output_tokens: int | None = None,
        session_id: str = "",
        turn_id: str = "",
        title: str = "",
        call_kind: str = "",
    ) -> LLMResponse:
        """Generate response from Anthropic LLM.

        Args:
            messages: List of conversation messages
            tools: Optional list of available tools
            thinking_enabled: Enable Anthropic extended thinking.
            session_id: Optional caller-owned session id.
            turn_id: Optional caller-owned turn id.
            title: Optional trace title.

        Returns:
            LLMResponse containing the generated content
        """
        # Prepare request
        request_params = self._prepare_request(messages, tools)

        # Make API request with retry logic
        if self.retry_config.enabled:
            # Apply retry logic
            retry_decorator = async_retry(
                config=self.retry_config,
                on_retry=self.retry_callback,
                should_retry=is_retryable_llm_error,
            )
            api_call = retry_decorator(self._make_api_request)
            response = await api_call(
                request_params["system_message"],
                request_params["api_messages"],
                request_params["tools"],
                thinking_enabled=thinking_enabled,
                **({"max_output_tokens": max_output_tokens} if max_output_tokens is not None else {}),
                session_id=session_id,
                turn_id=turn_id,
                title=title,
                call_kind=call_kind,
            )
        else:
            # Don't use retry
            response = await self._make_api_request(
                request_params["system_message"],
                request_params["api_messages"],
                request_params["tools"],
                thinking_enabled=thinking_enabled,
                **({"max_output_tokens": max_output_tokens} if max_output_tokens is not None else {}),
                session_id=session_id,
                turn_id=turn_id,
                title=title,
                call_kind=call_kind,
            )

        # Parse and return response
        return self._parse_response(response)

    async def generate_stream(
        self,
        messages: list[Message],
        tools: list[Any] | None = None,
        *,
        thinking_enabled: bool = False,
        max_output_tokens: int | None = None,
        session_id: str = "",
        turn_id: str = "",
        title: str = "",
        call_kind: str = "",
    ) -> AsyncIterator[StreamEvent]:
        """Generate streaming response from Anthropic LLM.

        Yields thinking/text deltas as they arrive. Tool calls are accumulated
        and emitted in the final "finish" event along with token usage.
        """
        request_params = self._prepare_request(messages, tools)

        params = self._request_body_params(
            request_params["system_message"], request_params["api_messages"], request_params["tools"],
            thinking_enabled=thinking_enabled,
            max_output_tokens=max_output_tokens,
        )

        auth_headers = await self._auth_headers(
            self._request_headers(session_id, turn_id, title, call_kind)
        )
        if auth_headers:
            params["extra_headers"] = auth_headers

        self._validate_request_body(params, stream=True)
        log_llm_request(provider="anthropic", mode="stream", api_base=self.api_base, params=params)

        # Accumulators for the finish event (reset per retry attempt below)
        text_content = ""
        thinking_content = ""
        tool_calls: list[ToolCall] = []
        finish_reason: str | None = None
        saw_message_stop = False

        # Token tracking
        input_tokens = 0
        output_tokens = 0
        cache_read_tokens = 0
        cache_create_tokens = 0

        # Track current tool_use block being streamed
        current_tool_id: str | None = None
        current_tool_name: str | None = None
        current_tool_json = ""
        current_activity_bucket = -1
        oversized_info: list[dict[str, Any]] = []
        provider_request_id: str | None = None
        provider_response_id: str | None = None

        import asyncio as _asyncio

        max_attempts = max(1, self.retry_config.max_retries + 1) if self.retry_config.enabled else 1
        any_user_yield = False

        for attempt in range(max_attempts):
            # Reset per-attempt accumulators
            text_content = ""
            thinking_content = ""
            tool_calls = []
            finish_reason = None
            saw_message_stop = False
            input_tokens = 0
            output_tokens = 0
            cache_read_tokens = 0
            cache_create_tokens = 0
            current_tool_id = None
            current_tool_name = None
            current_tool_json = ""
            current_activity_bucket = -1
            oversized_info = []
            provider_response_id = None
            last_provider_activity_at: float | None = None

            stream_stack = AsyncExitStack()
            try:
                async def _open_once():
                    auth_headers = await self._auth_headers(
                        self._request_headers(session_id, turn_id, title, call_kind)
                    )
                    if auth_headers:
                        params["extra_headers"] = auth_headers
                    return await stream_stack.enter_async_context(
                        self.client.messages.stream(**params)
                    )

                stream_context = await self._call_with_hosted_auth_retry(_open_once)
                async with stream_stack:
                    stream = stream_context
                    response_headers = getattr(getattr(stream, "response", None), "headers", None)
                    provider_request_id = request_id_from_headers(response_headers)
                    log_llm_response_meta(
                        provider="anthropic",
                        mode="stream",
                        request_id=provider_request_id,
                        headers=response_headers,
                    )
                    async for event in stream:
                        now = monotonic()
                        if (
                            last_provider_activity_at is None
                            or now - last_provider_activity_at
                            >= PROVIDER_STREAM_ACTIVITY_INTERVAL_SECONDS
                        ):
                            last_provider_activity_at = now
                            yield StreamEvent(
                                type="activity",
                                activity={
                                    "protocol": "agent_activity_v1",
                                    "phase": "provider_stream",
                                },
                            )
                        # ── Message start (input token usage) ──
                        if event.type == "message_start":
                            msg = event.message
                            if provider_response_id is None and getattr(msg, "id", None):
                                provider_response_id = str(msg.id)
                            if hasattr(msg, "usage") and msg.usage:
                                input_tokens = msg.usage.input_tokens or 0
                                cache_read_tokens = getattr(msg.usage, "cache_read_input_tokens", 0) or 0
                                cache_create_tokens = getattr(msg.usage, "cache_creation_input_tokens", 0) or 0

                        # ── Content block start ──
                        elif event.type == "content_block_start":
                            block = event.content_block
                            if block.type == "tool_use":
                                current_tool_id = block.id
                                current_tool_name = block.name
                                current_tool_json = ""
                                current_activity_bucket = -1

                        # ── Content block delta ──
                        elif event.type == "content_block_delta":
                            delta = event.delta
                            if delta.type == "thinking_delta":
                                thinking_content += delta.thinking
                                any_user_yield = True
                                yield StreamEvent(type="thinking", delta=delta.thinking)
                            elif delta.type == "text_delta":
                                text_content += delta.text
                                any_user_yield = True
                                yield StreamEvent(type="text", delta=delta.text)
                            elif delta.type == "input_json_delta":
                                current_tool_json += delta.partial_json
                                arguments_len = len(current_tool_json)
                                activity_bucket = (
                                    arguments_len // TOOL_ARGUMENT_ACTIVITY_BUCKET_CHARS
                                )
                                if activity_bucket > current_activity_bucket:
                                    current_activity_bucket = activity_bucket
                                    yield StreamEvent(
                                        type="activity",
                                        activity={
                                            "protocol": "agent_activity_v1",
                                            "phase": "tool_arguments",
                                            "tool_name": current_tool_name or "",
                                            "argument_chars": arguments_len,
                                        },
                                    )
                                limit = streamed_argument_limit(current_tool_name)
                                if limit is not None and arguments_len > limit:
                                    oversized_info.append(
                                        {
                                            "name": current_tool_name or "",
                                            "arguments_len": arguments_len,
                                            "limit": limit,
                                        }
                                    )
                                    finish_reason = "tool_argument_limit"
                                    break

                        # ── Content block stop ──
                        elif event.type == "content_block_stop":
                            if current_tool_id is not None:
                                import json

                                try:
                                    arguments = json.loads(current_tool_json) if current_tool_json else {}
                                except json.JSONDecodeError:
                                    arguments = {}
                                tool_calls.append(
                                    ToolCall(
                                        id=current_tool_id,
                                        type="function",
                                        function=FunctionCall(
                                            name=current_tool_name or "",
                                            arguments=arguments,
                                        ),
                                    )
                                )
                                current_tool_id = None
                                current_tool_name = None
                                current_tool_json = ""

                        # ── Message delta (stop reason + output tokens) ──
                        elif event.type == "message_delta":
                            if hasattr(event, "delta") and hasattr(event.delta, "stop_reason"):
                                finish_reason = event.delta.stop_reason or finish_reason
                            if hasattr(event, "usage") and event.usage:
                                output_tokens = getattr(event.usage, "output_tokens", 0) or 0

                        # ── Message stop (explicit protocol terminator) ──
                        elif event.type == "message_stop":
                            saw_message_stop = True
            except Exception as exc:
                await stream_stack.aclose()
                log_llm_error_meta(provider="anthropic", mode="stream", exc=exc)
                # Detect third-party API event order compatibility issues
                if isinstance(exc, RuntimeError) and "Unexpected event order" in str(exc):
                    raise RuntimeError(
                        f"API 返回的事件顺序不符合 Anthropic 协议规范: {exc}\n"
                        f"这通常表示第三方 API 的兼容性问题。请检查:\n"
                        f"1. API 端点是否正确实现了 Anthropic 流式协议\n"
                        f"2. 是否应该使用 OpenAI 兼容模式（provider: openai）而不是 Anthropic 模式"
                    ) from exc
                if is_retryable_stream_error(exc):
                    if any_user_yield:
                        logger.warning(
                            "anthropic stream interrupted after partial yield "
                            "(text=%d chars, thinking=%d chars): %s",
                            len(text_content), len(thinking_content), exc,
                        )
                        raise StreamInterrupted(
                            last_exception=exc,
                            partial_text=text_content,
                            partial_thinking=thinking_content,
                            provider_request_id=provider_request_id,
                        ) from exc
                    if attempt < max_attempts - 1:
                        delay = self.retry_config.calculate_delay(attempt)
                        logger.warning(
                            "anthropic generate_stream attempt %d/%d dropped before any yield: %s; "
                            "retrying from scratch in %.2fs",
                            attempt + 1, max_attempts, exc, delay,
                        )
                        if self.retry_callback:
                            try:
                                self.retry_callback(exc, attempt + 1)
                            except Exception:  # pragma: no cover - callback safety
                                logger.exception("retry_callback raised")
                        await _asyncio.sleep(delay)
                        continue
                raise
            else:
                break

        # Build final usage
        total_input = input_tokens + cache_read_tokens + cache_create_tokens
        usage = TokenUsage(
            prompt_tokens=total_input,
            completion_tokens=output_tokens,
            total_tokens=total_input + output_tokens,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_creation_input_tokens=cache_create_tokens,
            cache_read_input_tokens=cache_read_tokens,
        )

        # Always-on diagnostics, symmetric with the OpenAI client, so the
        # upstream stop_reason is visible in box-agent-stderr.log for
        # truncation triage regardless of provider.
        logger.info(
            "anthropic stream finished: finish_reason=%r message_stop=%s "
            "completion_tokens=%s text_len=%d request_id=%s",
            finish_reason,
            saw_message_stop,
            usage.completion_tokens,
            len(text_content),
            provider_request_id,
        )

        yield StreamEvent(
            type="finish",
            finish_reason=("tool_argument_limit" if oversized_info else finish_reason),
            usage=usage,
            tool_calls=None if oversized_info else (tool_calls if tool_calls else None),
            provider_response_id=provider_response_id,
            provider_request_id=provider_request_id,
            oversized_tool_calls=oversized_info or None,
            raw_finish_reason=None if oversized_info else finish_reason,
            stream_unconfirmed=not (oversized_info or saw_message_stop),
        )
