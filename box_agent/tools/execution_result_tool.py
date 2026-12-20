"""Host-neutral machine-readable execution result reporting."""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .base import Tool, ToolInvocationContext, ToolResult

_OUTCOMES = ("completed", "partial", "blocked", "needs_input")
_CHANGE_KINDS = ("code", "document", "design", "configuration", "other")
_CHECK_STATUSES = ("passed", "failed", "skipped")
_CRITERION_STATUSES = ("passed", "needs_human", "failed")


def _text_list(values: list[Any] | None) -> list[str]:
    return [text for value in values or [] if (text := str(value).strip())]


def _valid_text(value: Any, max_length: int) -> bool:
    return isinstance(value, str) and 1 <= len(value.strip()) <= max_length


EXECUTION_RESULT_TOOL_NAME = "report_execution_result"


def build_execution_result_prompt(tools: Collection[str] | None = None) -> str:
    """Ask for one receipt after a turn that delivers files.

    Without the instruction the receipt is skipped in roughly one of every
    three to five file-producing turns, and hosts then read the run as an
    unqualified success. With ``tools`` known and no receipt tool registered
    nothing is added, so the prompt never names an unavailable tool.
    """
    if tools is not None and EXECUTION_RESULT_TOOL_NAME not in tools:
        return ""
    return (
        "## Execution Result\n\n"
        "- When this turn creates or modifies files for the user, call "
        f"`{EXECUTION_RESULT_TOOL_NAME}` once after verification, in the same response as your "
        "final reply: write the reply text and make this call together. The turn ends as soon as "
        "it is accepted, so that text is your final reply (without text, the summary is shown "
        "instead); if it is rejected, fix the report and send it again. Report only observed "
        "changes and checks. Do not call it for a turn that only answers questions and changes no files."
    )


# A pipeline such as ``pytest | tail`` exits zero although its tests failed.
_FAILURE_SUMMARY = re.compile(
    r"\b[1-9]\d* (?:failed|failures?|errors?)\b|\bFAIL(?:ED)?\b|^Traceback \(most recent call last\)", re.M,
)


def _json_report(content: str) -> dict[str, Any]:
    try:
        report = json.loads(content)
    except (ValueError, RecursionError):
        return {}
    return report if isinstance(report, dict) else {}


@dataclass
class ExecutionReview:
    """Run-local record of required checks the agent itself reported as failed."""

    pending: dict[str, set[str]] = field(default_factory=dict)
    verified: set[str] = field(default_factory=set)
    # Commands whose latest run failed, and those that passed again since the last edit.
    failing: set[str] = field(default_factory=set)
    recovered: set[str] = field(default_factory=set)
    # Next line expected from a paged read of each output.
    _read_to: dict[str, int] = field(default_factory=dict)

    def _invalidate(self) -> None:
        """A possible edit makes earlier inspections and passing reruns stale."""
        self.verified.clear()
        self._read_to.clear()
        self.failing |= self.recovered
        self.recovered.clear()

    def _matching(self, paths: list[Any], workspace: str | None) -> set[str]:
        refs = set().union(*self.pending.values())
        return {
            ref for path in paths if isinstance(path, str) and path for ref in refs
            if path == ref or (workspace and Path(workspace) / ref == Path(workspace) / path)
        }

    def observe(
        self, name: str, args: Mapping[str, Any], result: ToolResult,
        workspace: str | None, unchanged: bool,
    ) -> None:
        """Record inspections of reported outputs and reruns of failed commands."""
        if name in {"write_file", "edit_file", "apply_patch", "append_file"}:
            self._invalidate()
        elif name in {"bash", "execute_code"}:
            self._observe_command(args, result, workspace, unchanged)
        elif name in {"read_file", "validate_table", "inspect_images"}:
            refs = self._matching(args.get("image_paths") or [args.get("path")], workspace)
            meta = getattr(result, "raw_output", None) or {}
            if not result.success:
                self.verified -= refs
            elif name == "read_file":
                self._observe_read(refs, args, meta)
            elif not any(meta.get(k) for k in ("has_more", "partial", "truncated")):
                self.verified |= refs

    def _observe_command(
        self, args: Mapping[str, Any], result: ToolResult, workspace: str | None, unchanged: bool,
    ) -> None:
        content = getattr(result, "content", None) or ""
        report = _json_report(content)
        rejected = report.get("ok") is False or bool(report.get("errors") or report.get("issues"))
        if not unchanged or not result.success:
            self._invalidate()
        command = " ".join(str(args.get("command") or args.get("code") or "").split())
        if command:
            output = f"{content}\n{getattr(result, 'error', None) or ''}"
            if not result.success or rejected or _FAILURE_SUMMARY.search(output):
                self.recovered.discard(command)
                self.failing.add(command)
            elif unchanged and command in self.failing and not args.get("run_in_background"):
                self.failing.discard(command)
                self.recovered.add(command)
        if not unchanged or not result.success:
            return
        path = report.get("file") or report.get("path")
        refs = self._matching([path], workspace)
        if rejected:
            if path:
                self.verified -= refs
            else:
                self.verified.clear()
        elif report.get("ok") is True or report.get("status") == "valid":
            self.verified |= refs

    def _observe_read(self, refs: set[str], args: Mapping[str, Any], meta: Mapping[str, Any]) -> None:
        """Accept a complete read, including one continued page by page from the start."""
        if args.get("byte_offset"):
            return
        offset = args.get("offset") or 1
        for ref in refs:
            if offset > self._read_to.get(ref, 1):
                continue
            if any(meta.get(k) for k in ("has_more", "partial", "truncated")):
                following = meta.get("next_offset")
                if isinstance(following, int):
                    self._read_to[ref] = max(following, self._read_to.get(ref, 1))
            else:
                self.verified.add(ref)

    def review(self, arguments: dict[str, Any], result: ToolResult) -> ToolResult:
        checks = arguments.get("checks") or []
        outputs = {c["reference"] for c in arguments.get("changes") or []}
        for check in checks:
            if check["status"] == "failed" and not check.get("advisory"):
                refs = {check["reference"]} if check.get("reference") else outputs
                if refs:
                    original = self.pending.setdefault(check["name"], refs)
                    self.verified -= original
                    for ref in original:
                        self._read_to.pop(ref, None)
                    # Only a rerun after this report can answer it.
                    self.recovered.clear()
        if arguments["outcome"] != "completed" or not self.pending:
            return result
        passed = {
            c["name"]: {c["reference"]} if c.get("reference") else outputs
            for c in checks if c["status"] == "passed" and not c.get("advisory")
        }
        # One rerun answers one check, so passing tests cannot also clear a visual defect.
        reruns = len(self.recovered)
        unresolved = []
        for name, refs in self.pending.items():
            if self.verified.intersection(refs, passed.get(name, set())):
                continue
            if name in passed and reruns:
                reruns -= 1
                continue
            unresolved.append(name)
        if unresolved:
            return ToolResult(success=False, error=(
                f"Required check still unresolved: {unresolved[0]}. "
                "Recheck after the last edit, then report the same required check as passed: rerun the "
                "command that failed, unchanged and in the foreground, until it succeeds (one per check), "
                "read or inspect the whole referenced output, or run a separate validator returning JSON "
                "with file and ok. Otherwise report partial with the failed check and known limitations "
                "for a usable draft. Do not omit or relabel the check as advisory."
            ))
        if result.success:
            self.pending.clear()
            self.verified.clear()
            self.recovered.clear()
        return result


class ReportExecutionResultTool(Tool):
    """Publish the execution facts that a host can bind to its own workflow."""

    # Hosts that predate ``partial`` drop a receipt with an unknown outcome.
    # ACP sessions set this from ``host_capabilities.execution_result_partial``;
    # when False a partial draft is sent as ``blocked`` with ``partial: true``,
    # keeping its changes, checks and known limitations readable.
    partial_supported: bool = True
    uses_invocation_context = True

    async def _invoke_validated(
        self, arguments: dict[str, Any], *, context: ToolInvocationContext | None,
    ) -> ToolResult:
        result = await super()._invoke_validated(arguments, context=context)
        if context is not None and context.execution_review is not None:
            result = context.execution_review.review(arguments, result)
        if result.success and context is not None:
            for gate in context.capability_gates:
                reported = getattr(gate, "execution_result_reported", None)
                if reported is not None:
                    reported()
        return result

    @property
    def name(self) -> str:
        return EXECUTION_RESULT_TOOL_NAME

    @property
    def description(self) -> str:
        return (
            "After the work and verification are finished, report the machine-readable result "
            "to the host in the same response as your final reply text; the turn ends once it is "
            "accepted, and that text (or, without it, the summary) is the final reply. Report only observed changes, checks, limitations, and questions. completed "
            "requires nonempty changes, passed checks, and criteria_evaluations with observed "
            "evidence; checks alone do not replace criteria_evaluations. partial: the requested "
            "deliverables exist and are usable but some quality checks still fail after repair; "
            "requires a change and a known limitation naming what remains. blocked: only when work "
            "cannot continue without something outside the agent's control (missing environment, "
            "permission, data, or a required output that could not be produced). needs_input "
            "requires a question. This does not submit, accept, or authorize work in any external "
            "team system: the host owns workflow identity, task versions, context, and submission."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "outcome": {
                    "type": "string",
                    "enum": list(_OUTCOMES),
                    "description": (
                        "Execution outcome; never use completed to mean accepted. "
                        "partial = usable deliverable with remaining quality defects; "
                        "blocked = cannot continue."
                    ),
                },
                "summary": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 4000,
                    "description": "Concise factual summary of the execution result.",
                },
                "changes": {
                    "type": "array",
                    "maxItems": 200,
                    "items": {
                        "type": "object",
                        "properties": {
                            "kind": {
                                "type": "string",
                                "enum": list(_CHANGE_KINDS),
                            },
                            "summary": {
                                "type": "string",
                                "minLength": 1,
                                "maxLength": 1000,
                            },
                            "reference": {
                                "type": "string",
                                "minLength": 1,
                                "maxLength": 2000,
                                "description": (
                                    "Host-resolvable file, artifact, URL, or other reference."
                                ),
                            },
                        },
                        "required": ["kind", "summary", "reference"],
                        "additionalProperties": False,
                    },
                },
                "checks": {
                    "type": "array",
                    "maxItems": 200,
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {
                                "type": "string",
                                "minLength": 1,
                                "maxLength": 240,
                            },
                            "status": {
                                "type": "string",
                                "enum": list(_CHECK_STATUSES),
                            },
                            "summary": {
                                "type": "string",
                                "minLength": 1,
                                "maxLength": 1000,
                            },
                            "reference": {
                                "type": "string",
                                "minLength": 1,
                                "maxLength": 2000,
                            },
                            "advisory": {
                                "type": "boolean",
                                "description": "True when this check is informative and does not block delivery.",
                            },
                        },
                        "required": ["name", "status", "summary"],
                        "additionalProperties": False,
                    },
                },
                "criteria_evaluations": {
                    "type": "array",
                    "maxItems": 50,
                    "description": (
                        "For outcome=completed this array MUST NOT be empty: evaluate the actual "
                        "host/task acceptance criteria in zero-based order with observed evidence. "
                        "Example: criterion_index=0, status=passed, summary=Output opened and checked, "
                        "evidence=[result.pptx]. Never invent evidence. Use needs_human when the evidence exists but the "
                        "criterion requires human judgment."
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "criterion_index": {
                                "type": "integer",
                                "minimum": 0,
                                "maximum": 49,
                            },
                            "status": {
                                "type": "string",
                                "enum": list(_CRITERION_STATUSES),
                            },
                            "summary": {
                                "type": "string",
                                "minLength": 1,
                                "maxLength": 1000,
                            },
                            "evidence": {
                                "type": "array",
                                "minItems": 1,
                                "maxItems": 100,
                                "items": {
                                    "type": "string",
                                    "minLength": 1,
                                    "maxLength": 2000,
                                },
                            },
                        },
                        "required": [
                            "criterion_index",
                            "status",
                            "summary",
                            "evidence",
                        ],
                        "additionalProperties": False,
                    },
                },
                "known_limitations": {
                    "type": "array",
                    "maxItems": 100,
                    "items": {"type": "string", "minLength": 1, "maxLength": 1000},
                },
                "questions": {
                    "type": "array",
                    "maxItems": 100,
                    "items": {"type": "string", "minLength": 1, "maxLength": 1000},
                },
            },
            "required": [
                "outcome",
                "summary",
                "changes",
                "checks",
                "criteria_evaluations",
                "known_limitations",
                "questions",
            ],
            "additionalProperties": False,
            "anyOf": [
                {"properties": {"outcome": {"enum": ["blocked", "needs_input"]}}},
                {"properties": {
                    "outcome": {"enum": ["partial"]},
                    "changes": {"minItems": 1},
                    "known_limitations": {"minItems": 1},
                }},
                {"properties": {
                    "outcome": {"enum": ["completed"]},
                    "changes": {"minItems": 1},
                    "checks": {"minItems": 1},
                    "criteria_evaluations": {"minItems": 1},
                }},
            ],
        }

    async def execute(
        self,
        outcome: str,
        summary: str,
        changes: list[dict[str, Any]] | None = None,
        checks: list[dict[str, Any]] | None = None,
        criteria_evaluations: list[dict[str, Any]] | None = None,
        known_limitations: list[Any] | None = None,
        questions: list[Any] | None = None,
    ) -> ToolResult:
        normalized_outcome = outcome.strip().lower()
        normalized_summary = summary.strip()
        normalized_changes = [dict(item) for item in changes or []]
        normalized_checks = [dict(item) for item in checks or []]
        normalized_criteria = [dict(item) for item in criteria_evaluations or []]
        normalized_limitations = _text_list(known_limitations)
        normalized_questions = _text_list(questions)

        if normalized_outcome not in _OUTCOMES:
            return ToolResult(
                success=False,
                error=f"Unknown execution outcome: {outcome}",
            )
        if not normalized_summary:
            return ToolResult(
                success=False,
                error="Execution result summary is required.",
            )
        if any(
            change.get("kind") not in _CHANGE_KINDS
            or not _valid_text(change.get("summary"), 1000)
            or not _valid_text(change.get("reference"), 2000)
            for change in normalized_changes
        ):
            return ToolResult(
                success=False,
                error="Execution result contains an invalid change.",
            )
        if any(
            not _valid_text(check.get("name"), 240)
            or check.get("status") not in _CHECK_STATUSES
            or not _valid_text(check.get("summary"), 1000)
            or (
                check.get("reference") is not None
                and not _valid_text(check.get("reference"), 2000)
            )
            for check in normalized_checks
        ):
            return ToolResult(
                success=False,
                error="Execution result contains an invalid verification check.",
            )
        seen_criterion_indices: set[int] = set()
        for criterion in normalized_criteria:
            criterion_index = criterion.get("criterion_index")
            evidence = criterion.get("evidence")
            if (
                not isinstance(criterion_index, int)
                or isinstance(criterion_index, bool)
                or not 0 <= criterion_index <= 49
                or criterion.get("status") not in _CRITERION_STATUSES
                or not _valid_text(criterion.get("summary"), 1000)
                or not isinstance(evidence, list)
                or not 1 <= len(evidence) <= 100
                or any(not _valid_text(item, 2000) for item in evidence)
            ):
                return ToolResult(
                    success=False,
                    error=(
                        "Execution result contains an invalid criterion evaluation."
                    ),
                )
            if criterion_index in seen_criterion_indices:
                return ToolResult(
                    success=False,
                    error="Criterion indices must be unique.",
                )
            seen_criterion_indices.add(criterion_index)
        if normalized_outcome == "completed" and not normalized_changes:
            return ToolResult(
                success=False,
                error="Completed execution results require at least one change.",
            )
        if normalized_outcome == "completed" and not normalized_checks:
            return ToolResult(
                success=False,
                error="Completed execution results require all checks to pass.",
            )
        if normalized_outcome == "completed" and any(
            check.get("status") != "passed" and check.get("advisory") is not True
            for check in normalized_checks
        ):
            return ToolResult(
                success=False,
                error="Completed execution results require all checks to pass.",
            )
        if normalized_outcome == "completed" and not normalized_criteria:
            return ToolResult(
                success=False,
                error=(
                    "Completed execution results require acceptance criterion evidence."
                ),
            )
        if normalized_outcome == "completed" and any(
            criterion.get("status") == "failed"
            for criterion in normalized_criteria
        ):
            return ToolResult(
                success=False,
                error="Completed execution results cannot contain failed criteria.",
            )
        if normalized_outcome == "completed" and any(
            not _text_list(criterion.get("evidence"))
            for criterion in normalized_criteria
        ):
            return ToolResult(
                success=False,
                error=(
                    "Completed execution results require evidence for every criterion."
                ),
            )
        if normalized_outcome == "partial" and not normalized_changes:
            return ToolResult(
                success=False,
                error="Partial execution results require at least one delivered change.",
            )
        if normalized_outcome == "partial" and not normalized_limitations:
            return ToolResult(
                success=False,
                error=(
                    "Partial execution results require a known limitation naming "
                    "what remains unresolved."
                ),
            )
        if normalized_outcome == "needs_input" and not normalized_questions:
            return ToolResult(
                success=False,
                error="needs_input execution results require at least one question.",
            )

        wire_outcome = normalized_outcome
        if normalized_outcome == "partial" and not self.partial_supported:
            wire_outcome = "blocked"
        raw_output = {
            "type": "execution_result",
            "version": 1,
            "outcome": wire_outcome,
            "summary": normalized_summary,
            "changes": normalized_changes,
            "checks": normalized_checks,
            "criteriaEvaluations": [
                {
                    "criterionIndex": criterion.get("criterion_index"),
                    "status": criterion.get("status"),
                    "summary": str(criterion.get("summary", "")).strip(),
                    "evidence": _text_list(criterion.get("evidence")),
                }
                for criterion in normalized_criteria
            ],
            "knownLimitations": normalized_limitations,
            "questions": normalized_questions,
        }
        if wire_outcome != normalized_outcome:
            raw_output["partial"] = True
        return ToolResult(
            success=True,
            content=f"Reported execution result: {normalized_outcome}.",
            raw_output=raw_output,
            model_context=(
                "The host received the machine-readable execution result. "
                "Do not claim that an external team workflow accepted it."
            ),
        )
