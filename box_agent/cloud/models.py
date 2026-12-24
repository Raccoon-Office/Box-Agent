"""Model transport and per-run product identity. Credentials never become agent data."""
from __future__ import annotations

from contextlib import asynccontextmanager
from functools import partial
from typing import Any, AsyncIterator
from urllib.parse import urlsplit

from ..agent_runtime import build_llm_client
from ..auth import normalize_request_org, scoped_request_org
from ..client_info import ClientInfo, is_gateway_chat_url, scoped_client_info
from ..config import LLMConfig
from ..llm.llm_wrapper import LLMClient
from ..schema import LLMProvider
from .backend import BackendError
from .contracts import digest
from .delegation import SessionExecutor


def hosted_gateway(base: str) -> bool:
    url = urlsplit(base)
    return (url.scheme == "https" and url.username is None and not url.query and not url.fragment
            and is_gateway_chat_url(base.rstrip("/") + "/chat/completions"))


def model_client(config: LLMConfig, *, login: str = "") -> LLMClient:
    if login and not hosted_gateway(config.api_base):
        raise ValueError("product login requires a trusted LiteLLM gateway")
    return build_llm_client(
        client_factory=partial(LLMClient, auth_token=login),
        api_key="box-agent-no-auth" if login else config.api_key,
        provider=LLMProvider.ANTHROPIC if config.provider == "anthropic" else LLMProvider.OPENAI,
        api_base=config.api_base, model=config.model, retry_config=None, max_output_tokens=config.max_output_tokens,
        auth_file="", timeout=config.timeout, context_window=config.context_window,
        max_request_body_bytes=config.max_request_body_bytes, image_input=config.image_input,
        reasoning_effort_when_disabled=config.reasoning_effort_when_disabled,
    )


@asynccontextmanager
async def run_model(client: Any, config: LLMConfig, executor: SessionExecutor) -> AsyncIterator[Any]:
    if client is not None:
        yield client
        return
    if config.provider != "openai" or not hosted_gateway(config.api_base):
        raise BackendError("untrusted_model_gateway")
    # Only 2c chooses the billing principal. Never accept a credential, endpoint
    # or organization from a prompt, an inbound event or the process owner's home.
    params: dict[str, Any] = {"model": config.model}
    events = getattr(executor.batch, "events", ())
    if events and events[0].get("acp", {}).get("turnId"):
        # 2c rechecks the *original* turn bindings. Never forward client _meta or a payer claim.
        params["turnIds"] = [event["acp"]["turnId"] for event in events]
    elif events and events[0].get("acp", {}).get("background"):
        event = events[0]
        if event.get("type") == "session.updated":
            # Use the verified contiguous device state, not the incoming RPC
            # (a gap-filling response may have advanced several sequence numbers).
            state = event["payload"]
            params["triggerEventId"] = digest("device", state["operationId"], state["seq"])
        else:
            params["triggerEventId"] = event["eventId"]
    auth = await executor.backend.call(executor.batch, "model.authorize", params)
    token = auth.get("accessToken")
    if (not isinstance(token, str) or not token or not token.isascii()
            or any(ord(ch) < 33 or ord(ch) > 126 for ch in token) or "orgCode" not in auth):
        raise BackendError("invalid_model_authorization")
    try:
        org = normalize_request_org(auth["orgCode"])
    except ValueError:
        raise BackendError("invalid_model_organization") from None
    info = ClientInfo.from_meta(auth.get("clientInfo"))
    with scoped_request_org(org), scoped_client_info(info):
        bound = model_client(config, login=token)
        try:
            yield bound
        finally:
            await bound.aclose()
