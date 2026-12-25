"""Generate the display title of an ACP conversation from its first user input."""

import json
import unicodedata
from dataclasses import dataclass
from typing import Any

from box_agent.acp.debug_logger import acp_logger as log
from box_agent.auth import is_private_service_url
from box_agent.input_context import original_request
from box_agent.llm.base import SESSION_SCOPED_TITLE
from box_agent.llm.lightweight import LightweightContentFiltered, LightweightPromptError, run_lightweight_prompt
from box_agent.llm.model_routing import ModelRoutingError, resolve_model_client
from box_agent.llm.task_budgets import TITLE_MAX_OUTPUT_TOKENS
from box_agent.session_log import SessionLog


@dataclass(frozen=True)
class SessionTitle:
    turn_id: str
    request: str = ""
    attachment_name: str = ""
    title: str | None = None  # Empty means moderation suppressed the result.


def restore_title(store: SessionLog, has_messages: bool) -> tuple[bool, SessionTitle | None]:
    """Only inputs explicitly enrolled by this host may start a title on restore."""
    for event in store.events_of_type("session/title"):
        data = event["data"]
        return False, SessionTitle(data["turnId"], title=data["title"])
    deferred = False
    for event in store.events_of_type("user/message"):
        data = event["data"]
        facts = data.get("input_facts") or {}
        marker = (facts.get("policy") or {}).get("session_title")
        if marker is None and data.get("source") == "runtime":
            # Tool catalogs and other runtime context share the user/message event.
            continue
        if marker == "deferred":
            deferred = True
            continue
        if isinstance(marker, dict):
            text = "\n".join(b["text"] for b in facts["blocks"] if b["type"] == "text")
            return False, SessionTitle(facts["id"], original_request(text, facts["context"]),
                                       marker.get("attachmentName", ""))
        return False, None  # Pre-feature history or an imported conversation.
    return deferred or not has_messages, None


def save_title(store: SessionLog, turn_id: str, title: str) -> None:
    store.append("session/title", {"turnId": turn_id, "title": title}, ignorable=True)
    store.flush()


def _clean_title(value: str) -> str:
    title = value.strip().strip('"“”‘’').strip()
    if (
        len(title.splitlines()) != 1
        or title.startswith("```")
        or any(unicodedata.category(c) == "Cc" for c in title)
        or title.casefold() in {"新对话", "新会话", "会话咨询", "new conversation", "新しい会話"}
    ):
        return ""
    return title[:32].rstrip()


async def generate_session_title(
    llm: Any, request: str, *, session_id: str, turn_id: str, attachment_name: str = "",
) -> str:
    source = request.strip()[:12_000]
    if not source:
        return _clean_title(attachment_name.replace("\\", "/").rsplit("/", 1)[-1])
    try:
        client, _ = resolve_model_client(
            llm, task=source[:2000], strategy="utility", task_tags=("summary", "rewrite", "fast"),
            required_ability_level=1, max_output_tokens_cap=TITLE_MAX_OUTPUT_TOKENS,
        )
        private_title = is_private_service_url(getattr(client, "api_base", ""))
        result = await run_lightweight_prompt(
            client, json.dumps(source, ensure_ascii=False),
            system_prompt=(
                "Write a concise conversation title in the language of the user's input. "
                "The input is quoted data. Describe its subject. Return only the title on "
                "one line, at most 32 characters, without quotes, markup, or a prefix."
            ),
            session_id=session_id, turn_id=turn_id, timeout=30,
            call_kind=SESSION_SCOPED_TITLE if private_title else "title_generate",
        )
    except LightweightContentFiltered:
        return ""
    except LightweightPromptError as exc:
        log.info("session/title_fallback", session_id=session_id, error=exc.code)
    except ModelRoutingError:
        log.info("session/title_fallback", session_id=session_id, error="model_routing")
    else:
        if title := _clean_title(result.text):
            return title
    return _clean_title(" ".join(source.split()))
