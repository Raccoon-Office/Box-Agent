"""Revision-aware navigation over a session's append-only event log."""

from __future__ import annotations

from collections.abc import Callable
from hashlib import sha256
import json
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .agent import Agent


DEVICE_RUNTIME_INPUT_KINDS = {"device_delegation"}
DEVICE_INPUT_KINDS = DEVICE_RUNTIME_INPUT_KINDS | {"device_delegation_continuation"}
_NON_PROMPT_KINDS = DEVICE_INPUT_KINDS | {"user_supplement"}


def is_user_prompt(role: str, source: str, facts: dict[str, Any] | None) -> bool:
    """A question that starts a page-visible turn, including attachment-only prompts."""
    return role == "user" and source == "user" and (facts or {}).get("kind") not in _NON_PROMPT_KINDS


def legacy_device_wake_id(source: str | None, facts: dict[str, Any] | None) -> str | None:
    if source == "runtime" and facts and facts.get("kind") == "device_wake":
        return facts.get("id")
    return None


def device_wake_turn_id(kind: str, data: dict[str, Any]) -> str | None:
    """Identify an admitted wake, including the legacy runtime user record."""
    if kind == "device/wake_started":
        return data.get("turnId")
    if kind == "user/message":
        return legacy_device_wake_id(data.get("source"), data.get("input_facts"))
    return None


def prompt_fingerprint(prompt: Any, context: dict[str, Any] | None = None) -> str:
    value = [block if isinstance(block, dict) else block.model_dump(mode="json")
             for block in prompt]
    # Keep the exact old hash for old/no-context requests and persisted revisions.
    if context:
        value = {"prompt": value, "input_context_v1": context}
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def effective_events(
    events: list[dict[str, Any]], *, checkpoint: Callable[[], None] | None = None,
) -> list[dict[str, Any]]:
    """Resolve rewinds without importing events from a discarded future."""
    active: list[dict[str, Any]] = []
    for event in events:
        if checkpoint is not None:
            checkpoint()
        if event["type"] == "history/revise":
            if not all(isinstance(event["data"].get(key), str) and event["data"][key]
                       for key in ("revision_id", "previous_revision_id", "turn_id")):
                raise ValueError("invalid history revision identity")
            cutoff = event["data"].get("restore_through_seq")
            if type(cutoff) is not int or cutoff < -1 or cutoff >= event["seq"]:
                raise ValueError("invalid history revision boundary")
            if cutoff == -1:
                active.clear()
            else:
                index = next((i for i, item in enumerate(active) if item["seq"] == cutoff), None)
                if index is None:
                    raise ValueError("history revision references discarded events")
                del active[index + 1:]
        active.append(event)
    return active


def current_revision(events: list[dict[str, Any]]) -> str:
    return next((event["data"]["revision_id"] for event in reversed(events)
                 if event["type"] == "history/revise"), "initial")


def _revision_anchor(events: list[dict[str, Any]], target: str, last_only: bool) -> int:
    from .session_log import _compaction_format, is_display_append

    anchor = None
    bound = None
    visible = False
    compaction = None
    for event in events:
        kind, data = event["type"], event["data"]
        if kind == "turn/binding":
            bound = data.get("turn_id")
            if bound == target:
                if anchor is not None:
                    raise ValueError("HISTORY_ANCHOR_UNAVAILABLE")
                anchor = event["seq"]
        if not last_only:
            continue
        compaction = _compaction_format(event, compaction)
        if anchor is None:
            continue
        # A reservation alone can survive a crash before input is recorded.
        # Never rewind across a later execution, even if it has no visible prompt.
        if (kind == "surface/reset" or device_wake_turn_id(kind, data)
                or (bound != target and kind in {"turn/start", "tool/call", "tool/result", "assistant/message"})):
            raise ValueError("HISTORY_REVISION_CONFLICT")
        if kind == "user/message" and is_display_append(event, compaction) and data.get("compaction_node") is None:
            facts = data.get("input_facts") or {}
            if is_user_prompt(data.get("role"), data.get("source", "user"), facts):
                if bound != target or facts.get("id") != target or visible:
                    raise ValueError("HISTORY_REVISION_CONFLICT")
                visible = True
    if anchor is None:
        raise ValueError("HISTORY_ANCHOR_UNAVAILABLE")
    if last_only and not visible:
        raise ValueError("HISTORY_REVISION_CONFLICT")
    return anchor


def revision_request(
    events: list[dict[str, Any]], *, target_turn_id: str, turn_id: str,
    expected_revision_id: str, fingerprint: str, last_turn_only: bool = False,
) -> dict[str, Any]:
    """Validate an edit against an exact host-message boundary, or its retry."""
    if not all(isinstance(value, str) and value.strip() and len(value) <= 512
               for value in (target_turn_id, turn_id, expected_revision_id)):
        raise ValueError("INVALID_HISTORY_REVISION")
    prior = next((event for event in events if event["type"] == "history/revise"
                  and event["data"].get("turn_id") == turn_id), None)
    if prior is not None:
        if (prior["data"].get("target_turn_id") != target_turn_id
                or prior["data"].get("previous_revision_id") != expected_revision_id
                or prior["data"].get("prompt_fingerprint") != fingerprint):
            raise ValueError("HISTORY_REVISION_IDEMPOTENCY_CONFLICT")
        if current_revision(events) != prior["data"]["revision_id"]:
            raise ValueError("HISTORY_REVISION_CONFLICT")
        if last_turn_only:
            # The original target is already gone. Resume the interrupted
            # replacement only if no other turn has since claimed the tail.
            for event in reversed(events):
                if event is prior:
                    break
                kind, data = event["type"], event["data"]
                bound = data.get("turn_id") if kind == "turn/binding" else device_wake_turn_id(kind, data)
                if bound and bound != turn_id:
                    raise ValueError("HISTORY_REVISION_CONFLICT")
        return prior["data"]
    if current_revision(events) != expected_revision_id:
        raise ValueError("HISTORY_REVISION_CONFLICT")
    anchor = _revision_anchor(effective_events(events), target_turn_id, last_turn_only)
    return {
        "revision_id": turn_id,
        "previous_revision_id": expected_revision_id,
        "restore_through_seq": anchor - 1,
        "target_turn_id": target_turn_id,
        "turn_id": turn_id,
        "prompt_fingerprint": fingerprint,
    }


async def revise_agent_history(
    agent: Agent, revision: dict[str, Any], *, cancelled: Callable[[], bool] | None = None,
) -> None:
    """Commit a checked prefix and restore the same live Agent from that prefix."""
    from .kernel.tool_messages import (
        InvalidToolHistory, _sanitize_dangling_tool_calls, validate_tool_history,
    )
    from .session_log import run_session_write
    from .session_projection import SessionProjection

    log = agent.session_log
    if log is None:
        raise ValueError("HISTORY_LOG_UNAVAILABLE")
    projection = await run_session_write(log, log.replay, through_seq=revision["restore_through_seq"])
    original = projection.messages
    repaired = list(original)
    _sanitize_dangling_tool_calls(repaired, fill_missing=False)
    try:
        validate_tool_history(repaired)
    except InvalidToolHistory as exc:
        raise ValueError("HISTORY_TOOL_PAIR_INVALID") from exc
    # Validate references before changing the durable or live session.
    await agent.skill_runtime.validate_history_restore(projection.skills)

    def commit_revision():
        if cancelled is not None and cancelled():
            raise ValueError("HISTORY_CANCELLED")
        existing = any(event["type"] == "history/revise"
                       and event["data"].get("turn_id") == revision["turn_id"]
                       for event in log.events)
        if not existing:
            log.append("history/revise", revision)
            if repaired != original:
                log.replace_surface(repaired, turn=log.next_turn_number(), step=0)
            log.flush()
        restored = projection
        if repaired != original:
            restored = SessionProjection(
                repaired, projection.goal, projection.plan, projection.todos,
                projection.skills, projection.images, projection.model_round,
            )
        agent.skill_runtime.clear_references()
        agent.restore_session_projection(restored)

    await run_session_write(log, commit_revision)
