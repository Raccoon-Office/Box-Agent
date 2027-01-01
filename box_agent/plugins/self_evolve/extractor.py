"""Structured utility calls and evidence-grounded tool-error Facts."""

from __future__ import annotations

import asyncio
from hashlib import sha256
import inspect
import json
import logging
import time
from typing import Any, Callable
from urllib.parse import urlsplit

from box_agent.correction import classify_forbidden_content
from box_agent.kernel.context_engine import request_input_tokens
from box_agent.llm import SessionBoundLLM
from box_agent.llm.model_routing import resolve_model_client
from box_agent.schema import Message

from .models import (
    EXTRACTOR_VERSION, EvidenceRejected, LearningSource, canonical, digest, valid_text,
)
from .prompts import EXTRACTION_PROMPT
from .qa_context import ErrorWindow

_log = logging.getLogger(__name__)


def _correlation_kwargs(generate: Callable, source: LearningSource, kind: str, operation_id: str) -> dict[str, str]:
    # Older SDK providers accept only messages and call_kind. Never retry a model call on TypeError.
    values = {"turn_id": source.turn_id(kind, operation_id)}
    if source.session_id:
        values["session_id"] = source.session_id
    try:
        params = inspect.signature(generate).parameters
    except (TypeError, ValueError):
        return {}
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return values
    return {k: v for k, v in values.items() if k in params and params[k].kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY,
    )}


def parse_json(text):
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        raise EvidenceRejected('invalid_model_json') from None


def parse_object(text):
    value = parse_json(text)
    if not isinstance(value, dict):
        raise EvidenceRejected("invalid_model_response")
    return value


def learning_route(llm) -> str | None:
    """Identify the service and model selection, never credentials or request headers."""
    client = llm._delegate if isinstance(llm, SessionBoundLLM) else llm
    endpoint = getattr(client, "api_base", None)
    if not isinstance(endpoint, str) or not endpoint:
        return None
    url = urlsplit(endpoint)
    if not url.hostname or url.username is not None or url.query or url.fragment:
        return None
    candidates = [row["model"] for row in getattr(llm, "auto_model_candidates", ()) or ()]
    return digest(type(client).__module__, type(client).__qualname__, getattr(client, "provider", None),
                  endpoint.rstrip("/"), client.model, candidates)


class UtilityModel:
    def __init__(self, llm, config, *, context_window: int | None = None) -> None:
        self.llm, self.config = llm, config
        self.route = learning_route(llm)
        self.context_window = context_window
        self.calls = self.attempts = 0
        self.elapsed_seconds = 0.0
        self.usage: list[Any] = []
        self.last_input_chars = 0
        self.last_estimated_input_tokens = 0
        self.inputs: dict[str, dict] = {}
        self._warned_missing_session: set[str] = set()

    def _window(self, model, diagnostic: dict) -> int | None:
        selected = diagnostic.get("selected_model", getattr(model, "model", ""))
        for row in getattr(self.llm, "auto_model_candidates", ()) or ():
            if row.get("model") == selected:
                value = row.get("contextWindow", row.get("context_window"))
                return value if type(value) is int and value > 0 else None
        value = getattr(model, "context_window", None) or self.context_window
        return value if type(value) is int and value > 0 else None

    async def ask(self, system: str, payload: dict | Callable[[int], dict], *, call_kind: str,
                  source: LearningSource, operation_id: str) -> dict:
        if learning_route(self.llm) != self.route:
            raise EvidenceRejected("learning_route_unavailable")
        budget = max(0, self.config.max_extraction_input_chars - len(system))
        for _ in range(8):
            data = payload(budget) if callable(payload) else payload
            text = canonical(data)
            if len(system) + len(text) > self.config.max_extraction_input_chars or len(text) > budget:
                raise EvidenceRejected("input_too_large")
            messages = [Message(role="system", content=system), Message(role="user", content=text)]
            estimated = max(1, request_input_tokens(messages, {}))
            model, diagnostic = resolve_model_client(
                self.llm, task="Contextual experience learning", strategy="utility",
                task_tags=("summary", "analysis"), required_ability_level=1,
                estimated_input_tokens=estimated, max_output_tokens_cap=32_768,
            )
            window = self._window(model, diagnostic)
            output = diagnostic.get("max_output_tokens", 4096)
            if window is None or estimated <= max(0, int((window - output) * 0.9)):
                break
            if not callable(payload):
                raise EvidenceRejected("input_too_large")
            reduced = int(budget * max(0, window - output) * 0.8 / estimated)
            if reduced >= budget or reduced < 1:
                raise EvidenceRejected("input_too_large")
            budget = reduced
        else:
            raise EvidenceRejected("input_too_large")
        self.last_input_chars, self.last_estimated_input_tokens = len(system) + len(text), estimated
        self.inputs[call_kind] = {"input_chars": len(system) + len(text), "estimated_input_tokens": estimated,
                                  "tool_result_excerpt_chars": data.get("source_metadata", {}).get("tool_result_excerpt_chars")}
        if not source.session_id and call_kind not in self._warned_missing_session:
            self._warned_missing_session.add(call_kind)
            try:
                _log.warning("llm_request_missing_session_id call_kind=%s action=continue", call_kind, extra={
                    "component": "self_evolve", "call_kind": call_kind, "action": "continue",
                    "session_id_present": False,
                })
            except Exception:
                pass  # Diagnostics must not interrupt background learning.
        correlation = _correlation_kwargs(model.generate, source, call_kind, operation_id)
        self.attempts += 1
        started = time.monotonic()
        try:
            response = await asyncio.wait_for(
                model.generate(messages=messages, call_kind=call_kind, **correlation),
                self.config.model_timeout_seconds,
            )
        finally:
            self.elapsed_seconds += time.monotonic() - started
        self.calls += 1
        usage = getattr(response, "usage", None)
        self.usage.append(usage.reported_usage() if hasattr(usage, "reported_usage") else usage)
        if (response.finish_reason in {'length', 'max_tokens'}
                or response.raw_finish_reason in {'length', 'max_tokens'}
                or response.stream_dropped_mid_tool):
            raise EvidenceRejected('model_output_truncated')
        return parse_json(response.content)


class FactExtractor:
    def __init__(self, model):
        self.model = model
        self.source_refs = []
        self.input_profile = {}

    async def extract(self, window: ErrorWindow, *, extraction_id: str | None = None) -> list[dict]:
        def payload(budget):
            data, self.source_refs, limit = window.fit(budget)
            self.input_profile = {'window_id': window.window_id, 'excerpt_limit': limit,
                                  'prompt_sha256': sha256(EXTRACTION_PROMPT.encode()).hexdigest(),
                                  'input_sha256': sha256(canonical(data).encode()).hexdigest()}
            return data

        proposed = await self.model.ask(
            EXTRACTION_PROMPT, payload, call_kind="experience_extract",
            source=LearningSource.from_job(window.turn.job), operation_id=digest(window.window_id, extraction_id),
        )
        if not isinstance(proposed, dict) or set(proposed) != {"facts"}:
            raise EvidenceRejected("invalid_fact_response")
        rows = proposed["facts"]
        if not isinstance(rows, list):
            raise EvidenceRejected("invalid_fact_list")
        source_qa_id = window.turn.job["qa_id"]
        skill = window.turn.step_skills[window.failed_step]
        result = []
        for i, row in enumerate(rows):
            if not isinstance(row, dict) or set(row) != {"content"}:
                raise EvidenceRejected("invalid_fact_format")
            content = row["content"]
            if (not valid_text(content, None)
                    or classify_forbidden_content(content) == "secret"):
                raise EvidenceRejected("unsafe_or_unbounded_fact")
            result.append({
                "source_qa_id": source_qa_id,
                "content": content,
                "entities": skill.entities if skill else [],
                **({"base_generation": skill.generation} if skill and skill.revision else {}),
                "evidence_ids": [window.failed_step],
                "source_refs": self.source_refs,
                "fact_id": "F-" + digest(source_qa_id, window.window_id, EXTRACTOR_VERSION, extraction_id, i),
                "occurred_at": window.turn.job["closed_at"],
                "extractor_version": EXTRACTOR_VERSION,
            })
        return result
