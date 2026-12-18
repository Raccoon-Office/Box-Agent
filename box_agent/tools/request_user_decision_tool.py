"""Structured user-visible decisions with policy-bounded automatic defaults."""

from __future__ import annotations

import json
import re
from typing import Any
from uuid import uuid4

from .base import Tool, ToolResult


_OPTION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_DECISION_KIND_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_MIN_OPTIONS = 2
_MAX_OPTIONS = 6
_MIN_AUTO_SUBMIT_SECONDS = 10
_MAX_AUTO_SUBMIT_SECONDS = 120
_FORBIDDEN_AUTO_SUBMIT_KINDS = frozenset(
    {
        "authentication",
        "authorization",
        "delete",
        "destructive_action",
        "external_message",
        "payment",
        "permission",
        "purchase",
        "publish",
    }
)


def _decision_options(options: Any, *, strict: bool = False) -> tuple[list[dict[str, str]], set[str]]:
    """Keep local argument normalization and remote option validation on the same contract."""
    if not isinstance(options, list) or not _MIN_OPTIONS <= len(options) <= _MAX_OPTIONS:
        raise ValueError(f"options must contain {_MIN_OPTIONS}-{_MAX_OPTIONS} choices")
    normalized = []
    option_ids: set[str] = set()
    for option in options:
        if not isinstance(option, dict):
            raise ValueError("each option must be an object")
        if strict and any(not isinstance(option.get(key, ""), str) for key in ("id", "label", "description")):
            raise ValueError("invalid decision option field")
        option_id = str(option.get("id") or "").strip()
        label = str(option.get("label") or "").strip()
        description = str(option.get("description") or "").strip()
        if not _OPTION_ID_RE.fullmatch(option_id) or strict and option_id != option.get("id"):
            raise ValueError("option ids must be unique stable ASCII identifiers")
        if option_id in option_ids:
            raise ValueError("option ids must be unique")
        if not label or len(label) > 120:
            raise ValueError("option labels must contain 1-120 characters")
        if len(description) > 500:
            raise ValueError("option descriptions must contain at most 500 characters")
        option_ids.add(option_id)
        item = {"id": option_id, "label": label}
        if description:
            item["description"] = description
        normalized.append(item)
    return normalized, option_ids


def delegated_input_card(raw: Any, question: str, tool_call_id: str) -> dict[str, Any]:
    """Allow only a pending, user-visible Ask User result to cross the device boundary."""
    if (not isinstance(raw, dict) or raw.get("status") != "waiting" or raw.get("question") != question
            or raw.get("resumeBehavior", "continue_existing_task") != "continue_existing_task"):
        raise ValueError("invalid device input card")
    kind = raw.get("type")
    is_text = kind == "user_input_request"
    key = "version" if is_text else "schemaVersion"
    request = raw.get("requestId", tool_call_id if is_text else None)
    reason = raw.get("reason", "")
    if (kind not in ("user_input_request", "user_decision_request")
            or type(raw.get(key)) is not int or raw[key] != 1
            or not isinstance(request, str) or not request.strip() or len(request) > 4096 or "\0" in request
            or not isinstance(reason, str)):
        raise ValueError("invalid device input card identity")
    card = {"type": kind, key: 1, "status": "waiting", "question": question, "requestId": request,
            "reason": reason, "resumeBehavior": "continue_existing_task"}
    if is_text:
        fields = raw.get("missingFields")
        if (not isinstance(fields, list) or not 1 <= len(fields) <= 6
                or any(not isinstance(field, str) or not field.strip() for field in fields)):
            raise ValueError("invalid device input fields")
        return {**card, "missingFields": list(fields)}

    decision = raw.get("decisionKind")
    allow_freeform = raw.get("allowFreeform", False)
    preview = raw.get("preview", "")
    multiple = raw.get("selectionMode") == "multiple"
    if (not isinstance(decision, str) or not _DECISION_KIND_RE.fullmatch(decision)
            or len(question) > 1000 or len(reason) > 500 or not isinstance(allow_freeform, bool)
            or not isinstance(preview, str) or len(preview) > 4000
            or raw.get("selectionMode", "single") not in ("single", "multiple")):
        raise ValueError("invalid device decision")
    options, ids = _decision_options(raw.get("options"), strict=True)
    # A device can recommend a choice. Only an explicit response may resume its task.
    card.update(decisionKind=decision, options=options, allowFreeform=allow_freeform, autoSubmit={"allowed": False})
    if multiple:
        card["selectionMode"] = "multiple"
    if preview:
        card["preview"] = preview
    if "defaultOptionId" in raw:
        default = raw["defaultOptionId"]
        if multiple or not isinstance(default, str) or default not in ids:
            raise ValueError("invalid device decision default")
        card["defaultOptionId"] = default
    return card


def decision_response_fields(raw: Any, *, strict: bool = False) -> dict[str, Any]:
    """Read the two ACP spellings without coercing authorization inputs."""
    if not isinstance(raw, dict):
        return {}
    fields = {"trigger": raw.get("trigger")}
    for key in ("request_id", "decision_kind", "tool_call_id", "request_type",
                "selected_option_id", "selected_option_ids", "selected_option_label", "custom_text", "missing_fields"):
        first, *parts = key.split("_")
        alias = first + "".join(part.title() for part in parts)
        if strict and key in raw and alias in raw and raw[key] != raw[alias]:
            return {}
        if key in raw or alias in raw:
            fields[key] = raw.get(key, raw.get(alias)) if strict else raw.get(key) or raw.get(alias)
    return fields


def matches_input_response(tool: Any, request: Any, response: dict[str, Any]) -> bool:
    if not isinstance(request, dict) or request.get("status") != "waiting":
        return False
    choice = response.get("selected_option_id")
    choices = response.get("selected_option_ids")
    custom = response.get("custom_text")
    if ((choice is not None and not isinstance(choice, str))
            or (custom is not None and not isinstance(custom, str))):
        return False
    custom_text = isinstance(custom, str) and bool(custom.strip())
    trigger = response.get("trigger")
    if choices is not None and request.get("selectionMode") != "multiple":
        return False
    if tool in {"request_user_input", "clarify"} and request.get("type") == "user_input_request":
        return (response.get("request_type") == "input"
                and response.get("request_id") == (request.get("requestId") or response["tool_call_id"])
                and response.get("decision_kind") == "missing_input" and trigger == "user"
                and not choice and custom_text
                and response.get("missing_fields", request.get("missingFields")) == request.get("missingFields"))
    if tool != "request_user_decision" or request.get("type") != "user_decision_request":
        return False
    if (response.get("request_type") != "decision" or response.get("request_id") != request.get("requestId")
            or response.get("decision_kind") != request.get("decisionKind")):
        return False
    if request.get("selectionMode") == "multiple":
        if trigger != "user" or choice:
            return False
        if choices is not None:
            valid = {item["id"] for item in request.get("options", [])}
            return (isinstance(choices, list) and 0 < len(choices) <= len(valid)
                    and all(isinstance(v, str) and v in valid for v in choices)
                    and len(set(choices)) == len(choices) and not custom_text)
        return custom_text and request.get("allowFreeform") is True
    if trigger == "timeout":
        return (request.get("autoSubmit", {}).get("allowed") is True and isinstance(choice, str)
                and choice == request.get("defaultOptionId") and not custom_text)
    if trigger != "user":
        return False
    if choice:
        return not custom_text and any(option.get("id") == choice for option in request.get("options", []))
    return custom_text and request.get("allowFreeform") is True


class RequestUserDecisionTool(Tool):
    """Pause for one user-visible execution decision without losing task state."""

    ends_turn_on_success = True

    def __init__(self, *, auto_resolve_defaults: bool = False, defaults_only: bool = False,
                 rich_cards: bool = False) -> None:
        self._rich_cards = rich_cards
        super().__init__()
        # Unattended entry points have no host to render the
        # card or run its countdown. There, a decision whose timeout default the
        # policy already allows is resolved immediately instead of ending the run.
        self._auto_resolve_defaults = auto_resolve_defaults
        self._defaults_only = defaults_only

    @property
    def name(self) -> str:
        return "request_user_decision"

    def ends_turn_after_success(self, result: ToolResult) -> bool:
        raw = result.raw_output if isinstance(result.raw_output, dict) else {}
        return raw.get("status") not in {"auto_submitted", "model_decides"}

    @property
    def description(self) -> str:
        unattended_policy = (
            "response; in unattended runs, a choice declared low or medium risk and reversible "
            "without a timeout is made by the model instead of stopping the task. "
        )
        if self._auto_resolve_defaults and self._defaults_only:
            unattended_policy = (
                "response. This session uses automatic defaults only: a policy-allowed "
                "timeout default is submitted immediately in this turn; a missing or denied "
                "default still waits for a person, never a model-selected alternative. "
            )
        return (
            "Pause for one finite, user-visible decision whose options materially change the "
            "deliverable, scope, format, or other user-facing outcome. Not for internal "
            "implementation choices (choose those yourself), missing facts (use request_user_input), "
            "or command-execution or image-generation/editing authorization (call the operation tool "
            "and let its runtime handle approval). Clarify unresolved content, targets, or scope only. "
            "If a safe path does not change the user-visible outcome, do not call this tool. "
            "Provide 2-6 concise options with stable IDs. Prefer progress over waiting: when one "
            "option safely continues the user's explicit request, put it first, set it as the default "
            "and request a 30 second timeout. A timeout default is allowed only when it preserves the "
            "user's stated intent, is low-risk and reversible, and must come with the default, risk, "
            "reversibility and intent-preservation declarations; the runtime decides whether automatic "
            "submission is allowed and denies it for sensitive or unsafe choices. When the user's "
            "preference is unknown and must be chosen by the user, omit the default, timeout and "
            "safety declarations to wait for a manual "
            f"{unattended_policy}After calling this tool, end the turn and do not repeat the options "
            "in Markdown."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        schema = {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": "One concise user-facing decision question.",
                },
                "decision_kind": {
                    "type": "string",
                    "description": (
                        "Stable snake_case category such as delivery_scope, "
                        "delivery_format, or content_direction."
                    ),
                },
                "options": {
                    "type": "array",
                    "minItems": _MIN_OPTIONS,
                    "maxItems": _MAX_OPTIONS,
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {
                                "type": "string",
                                "description": "Stable ASCII option identifier.",
                            },
                            "label": {
                                "type": "string",
                                "description": "Short user-facing option label.",
                            },
                            "description": {
                                "type": "string",
                                "description": "Concise effect or tradeoff of this option.",
                            },
                        },
                        "required": ["id", "label"],
                        "additionalProperties": False,
                    },
                },
                "default_option_id": {
                    "type": "string",
                    "description": (
                        "Option to submit if an allowed timeout expires. Prefer the option that "
                        "safely continues the user's explicit request without reducing scope."
                    ),
                },
                "requested_auto_submit_seconds": {
                    "type": "integer",
                    "minimum": _MIN_AUTO_SUBMIT_SECONDS,
                    "maximum": _MAX_AUTO_SUBMIT_SECONDS,
                    "default": 30,
                    "description": (
                        "Optional timeout; omit to wait for the user without automatic selection. "
                        "The runtime may remove it. Requires a default "
                        "option plus low risk, reversible, and intent-preserving declarations. "
                        "Request 30 seconds when those conditions hold."
                    ),
                },
                "risk_level": {
                    "type": "string",
                    "enum": ["low", "medium", "high"],
                    "description": "Impact if the default is submitted without a click.",
                },
                "reversible": {
                    "type": "boolean",
                    "description": "Whether the selected branch can be safely undone.",
                },
                "preserves_user_intent": {
                    "type": "boolean",
                    "description": "Whether the default preserves the explicit user request.",
                },
                "allow_freeform": {
                    "type": "boolean",
                    "description": "Allow a custom text response instead of an option.",
                },
                "reason": {
                    "type": "string",
                    "description": "Why this user-visible decision is required.",
                },
            },
            "required": [
                "question",
                "decision_kind",
                "options",
            ],
            "additionalProperties": False,
        }
        if self._rich_cards:
            schema["properties"].update({
                "multiple": {"type": "boolean", "description": "Allow several options. Manual choice only."},
                "preview": {"type": "string", "maxLength": 4000, "description": "Plain text to review."},
            })
        return schema

    async def execute(
        self,
        question: str,
        decision_kind: str,
        options: list[dict[str, Any]],
        default_option_id: str = "",
        requested_auto_submit_seconds: int | None = None,
        risk_level: str | None = None,
        reversible: bool | None = None,
        preserves_user_intent: bool | None = None,
        allow_freeform: bool = True,
        reason: str = "",
        multiple: bool = False,
        preview: str = "",
    ) -> ToolResult:
        if (not isinstance(multiple, bool) or not isinstance(preview, str) or len(preview) > 4000
                or (multiple or preview) and not self._rich_cards):
            return ToolResult(success=False, error="Unsupported decision card fields")
        if multiple and (default_option_id or requested_auto_submit_seconds is not None):
            return ToolResult(success=False, error="Multiple choice requires explicit user input, omit defaults")
        normalized_question = str(question).strip()
        normalized_kind = str(decision_kind).strip().lower()
        normalized_reason = str(reason).strip()
        if not normalized_question or len(normalized_question) > 1_000:
            return ToolResult(
                success=False,
                error="question must contain 1-1000 characters",
            )
        if not _DECISION_KIND_RE.fullmatch(normalized_kind):
            return ToolResult(
                success=False,
                error="decision_kind must be a stable snake_case identifier",
            )
        try:
            normalized_options, option_ids = _decision_options(options)
        except ValueError as exc:
            return ToolResult(success=False, error=str(exc))

        normalized_default = str(default_option_id).strip()
        auto_requested = requested_auto_submit_seconds is not None
        if auto_requested and not normalized_default:
            return ToolResult(
                success=False,
                error="default_option_id is required when requesting automatic submission",
            )
        if normalized_default and normalized_default not in option_ids:
            return ToolResult(
                success=False,
                error="default_option_id must match one of the supplied option ids",
            )
        if auto_requested and (
            isinstance(requested_auto_submit_seconds, bool)
            or not isinstance(requested_auto_submit_seconds, int)
            or not (
                _MIN_AUTO_SUBMIT_SECONDS
                <= requested_auto_submit_seconds
                <= _MAX_AUTO_SUBMIT_SECONDS
            )
        ):
            return ToolResult(
                success=False,
                error="requested_auto_submit_seconds must contain an integer from 10 to 120",
            )
        normalized_risk = str(risk_level or "").strip().lower()
        if (auto_requested or risk_level is not None) and normalized_risk not in {
            "low", "medium", "high"
        }:
            return ToolResult(
                success=False,
                error="risk_level is required and must be low, medium, or high",
            )
        if (auto_requested or reversible is not None) and not isinstance(reversible, bool):
            return ToolResult(success=False, error="reversible must be explicitly declared")
        if (auto_requested or preserves_user_intent is not None) and not isinstance(
            preserves_user_intent, bool
        ):
            return ToolResult(
                success=False,
                error="preserves_user_intent must be explicitly declared",
            )
        if len(normalized_reason) > 500:
            return ToolResult(success=False, error="reason must contain at most 500 characters")

        auto_submit = self._auto_submit_policy(
            decision_kind=normalized_kind,
            default_option_id=normalized_default,
            requested_seconds=requested_auto_submit_seconds,
            risk_level=normalized_risk,
            reversible=reversible is True,
            preserves_user_intent=preserves_user_intent is True,
        )
        request_id = f"decision_{uuid4().hex}"
        payload: dict[str, Any] = {
            "type": "user_decision_request",
            "schemaVersion": 1,
            "requestId": request_id,
            "status": "waiting",
            "question": normalized_question,
            "decisionKind": normalized_kind,
            "options": normalized_options,
            "allowFreeform": allow_freeform is True,
            "reason": normalized_reason,
            "autoSubmit": auto_submit,
            "resumeBehavior": "continue_existing_task",
        }
        if multiple:
            payload["selectionMode"] = "multiple"
        if preview.strip():
            payload["preview"] = preview.strip()
        if normalized_default:
            payload["defaultOptionId"] = normalized_default

        if self._auto_resolve_defaults and auto_submit.get("allowed") is True:
            return self._auto_resolved_result(payload, normalized_options, normalized_default)
        if (
            self._auto_resolve_defaults
            and not self._defaults_only
            and not self._must_wait_unattended(
                decision_kind=normalized_kind,
                risk_level=normalized_risk,
                reversible=reversible,
            )
        ):
            return self._model_decides_result(payload, normalized_options)

        fallback_lines = [f"Decision required: {normalized_question}"]
        fallback_lines.extend(
            f"- {option['id']}: {option['label']}"
            + (f" — {option['description']}" if option.get("description") else "")
            for option in normalized_options
        )
        if normalized_default:
            fallback_lines.append(f"Default option: {normalized_default}")

        return ToolResult(
            success=True,
            content="\n".join(fallback_lines),
            raw_output=payload,
            model_context=(
                "The host received a structured user decision request. End the turn now "
                "without repeating the question or options in prose. Preserve all existing "
                "artifacts and continue this same task after the host returns the selection."
            ),
        )

    @staticmethod
    def _must_wait_unattended(
        *, decision_kind: str, risk_level: str, reversible: bool | None,
    ) -> bool:
        """Whether an unattended run must stop for a person rather than decide.

        Omitting the safety declarations is the contract for "a person must
        answer" (for example an outline the user asked to confirm), so only a
        non-sensitive choice explicitly declared low/medium risk and reversible
        is the model's to make; everything else still waits.
        """
        return (
            decision_kind in _FORBIDDEN_AUTO_SUBMIT_KINDS
            or risk_level not in {"low", "medium"}
            or reversible is not True
        )

    @staticmethod
    def _model_decides_result(
        payload: dict[str, Any],
        options: list[dict[str, str]],
    ) -> ToolResult:
        unattended = {
            **payload,
            "status": "model_decides",
            "resumeBehavior": "continue_in_turn",
        }
        listed = "\n".join(f"- {option['id']}: {option['label']}" for option in options)
        return ToolResult(
            success=True,
            content=(
                f"No interactive user to answer (unattended run): {payload['question']}\n{listed}"
            ),
            raw_output=unattended,
            model_context=(
                "This run is unattended, so nobody can answer this decision and the task "
                "must not stop for it. Choose the option that best preserves the user's "
                "explicit request (keep all supplied data and the requested format; prefer "
                "the reversible option), then continue the same task now with the next "
                "concrete action. Do not call request_user_decision again for this decision. "
                "State the choice and its consequence in the final reply and as a known "
                "limitation in any execution result report; do not describe it as the "
                "user's choice."
            ),
        )

    @staticmethod
    def _auto_resolved_result(
        payload: dict[str, Any],
        options: list[dict[str, str]],
        default_option_id: str,
    ) -> ToolResult:
        label = next(option["label"] for option in options if option["id"] == default_option_id)
        response = {
            "request_id": payload["requestId"],
            "decision_kind": payload["decisionKind"],
            "selected_option_id": default_option_id,
            "selected_option_label": label,
            "custom_text": "",
            "trigger": "timeout",
        }
        resolved = {
            **payload,
            "status": "auto_submitted",
            "resumeBehavior": "continue_in_turn",
            "selectedOptionId": default_option_id,
            "trigger": "timeout",
        }
        return ToolResult(
            success=True,
            content=(
                f"Decision auto-submitted (no interactive user): {payload['question']}\n"
                f"- selected: {default_option_id}: {label}"
            ),
            raw_output=resolved,
            model_context=(
                "This run is unattended, so no user can answer the decision. The runtime "
                "submitted the default option under the timeout policy:\n"
                "[HOST_USER_DECISION_RESPONSE]\n"
                f"{json.dumps(response, ensure_ascii=False)}\n"
                "[/HOST_USER_DECISION_RESPONSE]\n"
                "Continue the same task now with the next concrete action. Do not call "
                "request_user_decision again for this decision, and do not describe the "
                "timeout default as a user choice."
            ),
        )

    @staticmethod
    def _auto_submit_policy(
        *,
        decision_kind: str,
        default_option_id: str,
        requested_seconds: int | None,
        risk_level: str,
        reversible: bool,
        preserves_user_intent: bool,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "allowed": False,
            "requestedSeconds": requested_seconds,
        }
        if requested_seconds is None:
            result["denialReason"] = "not_requested"
            return result
        if isinstance(requested_seconds, bool) or not isinstance(requested_seconds, int):
            result["denialReason"] = "invalid_timeout"
            return result
        if not (_MIN_AUTO_SUBMIT_SECONDS <= requested_seconds <= _MAX_AUTO_SUBMIT_SECONDS):
            result["denialReason"] = "invalid_timeout"
            return result
        if not default_option_id:
            result["denialReason"] = "missing_default"
            return result
        if decision_kind in _FORBIDDEN_AUTO_SUBMIT_KINDS:
            result["denialReason"] = "sensitive_decision"
            return result
        if str(risk_level).strip().lower() != "low":
            result["denialReason"] = "risk_not_low"
            return result
        if reversible is not True:
            result["denialReason"] = "not_reversible"
            return result
        if preserves_user_intent is not True:
            result["denialReason"] = "does_not_preserve_user_intent"
            return result

        return {
            "allowed": True,
            "requestedSeconds": requested_seconds,
            "effectiveSeconds": requested_seconds,
            "behavior": "submit_default",
        }
