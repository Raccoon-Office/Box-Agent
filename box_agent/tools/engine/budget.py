"""Tool-call budgets owned by one engine run."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from hashlib import sha256
import json
import logging
from pathlib import Path
import re
import time
from typing import Any

from ...loop_guards import (
    SEARCH_FILES_TOOL_NAME,
    delegated_tool_call_budget_message,
    search_files_empty_result_message,
    tool_call_budget_message,
    total_tool_call_budget_message,
)
from ..base import ToolInvocationRejected, ToolResult
from ..execution_result_tool import ExecutionReview, ReportExecutionResultTool
from ..file.verify_excel_tool import ExcelReview
from ..skill_tool import GetSkillTool
from .call_contracts import ToolCallRecord
from .delivery_review import PublicationDrafts
from .convergence import (
    BLOCKED_DOMAIN_CONSECUTIVE_LIMIT,
    DELIVERABLE_REPAIR_ROUND_LIMIT,
    blocked_external_domain_guidance,
    classify_post_deliverable_qa_call,
    deliverable_display_name,
    deliverable_repair_convergence_guidance,
    deliverable_target_path,
    extract_blocked_external_domain,
    extract_non_input_inspect_paths,
    extract_qa_target_hints,
    extract_tool_generated_paths,
    extract_user_referenced_image_paths,
    file_signature,
    is_local_url,
    is_visual_deliverable_path,
    match_verified_deliverables,
    resolve_deliverable_path,
    snapshot_preexisting_workspace_images,
)

_REPEATED_FAILURE_LIMIT = 3
_REPAIR_EDIT = b"edit"
_RECEIPT_ATTEMPTS = 2  # Initial submission and one correction.
_MAX_TRACKED_FAILURES = 64


def _operation_key(call: ToolCallRecord) -> bytes:
    """Compare resolved calls without keeping argument payloads in the retry history."""
    identity = (call.name, call.server_name, call.tool_id, id(call.target), call.arguments, call.requested_filename)
    return sha256(json.dumps(identity, sort_keys=True, separators=(",", ":"), default=str).encode()).digest()


_RENDER_CHECK_SNIPPETS: tuple[str, ...] = (
    "playwright",
    "chromium",
    "chrome-headless",
    "soffice",
    "libreoffice",
    "pdftoppm",
    "xelatex",
    "pdflatex",
    "tectonic",
    "image.open",
    "cv2.imread",
    "deck.py",
)


def _check_observation(text: str) -> bytes | None:
    """Recognize short check reports and result vectors without retaining their content."""
    if len(text) > 4096:
        return None
    if text.startswith("{"):
        try:
            report = json.loads(text)
        except (ValueError, RecursionError):
            return None
        if {"expected", "actual"} <= report.keys() or "issues" in report or "errors" in report:
            return b"report:" + sha256(json.dumps(report, sort_keys=True).encode()).digest()
        return None
    if "[" not in text:
        return None
    observation = None
    for match in re.finditer(r"\[([-+\d., eE]{5,256})\]", text):
        parts = tuple(part.strip() for part in match[1].split(","))
        if not 3 <= len(parts) <= 16 or not all(
            re.fullmatch(r"[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?", p) for p in parts
        ):
            continue
        if observation is not None and parts != observation:
            return None  # A second, changing series can be evidence of progress.
        observation = parts
    if observation is None:
        return None
    return b"vector:" + sha256(",".join(observation).encode()).digest()


def _reported_failure(content: str) -> bool:
    """Recognize explicit failures from render probes even when the process exits zero."""
    if not isinstance(content, str):
        return False
    text = content[:65536].strip()
    if re.match(
        r"(?:\w*Error:|Traceback \(most recent call last\)|Cannot (?:read|set) properties of (?:null|undefined)\b)",
        text,
    ):
        return True
    if not text.startswith(("{", "[")):
        return False
    try:
        report = json.loads(text)
    except (ValueError, RecursionError):
        return False
    return any(
        isinstance(row, dict) and (row.get("ok") is False or row.get("errors") or row.get("issues"))
        for row in (report if isinstance(report, list) else [report])
    )


@dataclass
class ToolBudgetState:
    """Track direct and delegated tool budgets for one agent-loop run."""

    tool_call_limits: Mapping[str, int]
    max_tool_calls: int | None
    max_delegated_tool_calls: int | None
    search_files_empty_result_limit: int
    logger: logging.Logger | None = None
    has_publish_artifact: bool = True
    has_verify_excel: bool = field(default=False, kw_only=True)
    excel_review: ExcelReview | None = field(default=None, init=False)
    _excel_hint_sent: bool = field(default=False, init=False)
    tool_call_counts: dict[str, int] = field(default_factory=dict)
    tool_call_total: int = 0
    delegated_tool_call_total: int = 0
    delegated_reports: set[str] = field(default_factory=set)
    delegated_budget_guidance_injected: bool = False
    tool_budget_wrapup_injected: set[str] = field(default_factory=set)
    search_files_consecutive_empty_results: int = 0
    closeout_reserve_guidance_injected: bool = False
    deliverable_verified_since_write: dict[str, bool] = field(default_factory=dict)
    deliverable_repair_rounds: dict[str, int] = field(default_factory=dict)
    deliverable_signatures: dict[str, tuple[int, int]] = field(default_factory=dict)
    script_revisions: dict[str, int] = field(default_factory=dict)
    last_previews: frozenset[str | bytes] = frozenset()
    preview_rounds: int = 0
    _background_probes: dict[str, bytes] = field(default_factory=dict)
    _recent_checks: deque[bytes | None] = field(default_factory=lambda: deque(maxlen=16))
    _check_step: int = 0
    _check_backoff: dict[str, tuple[int, int]] = field(default_factory=dict)
    _inspections: dict[tuple[str, tuple[bytes, ...]], bool] = field(default_factory=dict)
    deliverable_convergence_notified: set[str] = field(default_factory=set)
    pending_deliverable_guidance: list[str] = field(default_factory=list)
    publication_drafts: PublicationDrafts = field(default_factory=PublicationDrafts)
    execution_review: ExecutionReview = field(default_factory=ExecutionReview)
    last_touched_deliverable: str | None = None
    browser_on_local_url: bool = False
    last_local_browser_url: str | None = None
    run_started_ns: int = field(default_factory=time.time_ns)
    _baseline_workspace: str | None = None
    preexisting_images: dict[str, tuple[int, int]] = field(default_factory=dict)
    known_input_paths: set[str] = field(default_factory=set)
    input_file_signatures: dict[str, tuple[int, int]] = field(default_factory=dict)
    generated_paths: set[str] = field(default_factory=set)
    _seen_user_message_ids: set[int] = field(default_factory=set)
    _stalled_skill_steps: int = 0
    _last_skill_step: tuple = ()
    _completion_failures: int = 0
    _last_receipt: bytes | None = None
    _failed_operations: dict[bytes, tuple[bytes, int]] = field(default_factory=dict)
    blocked_domain_counts: dict[str, int] = field(default_factory=dict)
    blocked_domain_notified: set[str] = field(default_factory=set)
    pending_blocked_domain_guidance: list[str] = field(default_factory=list)

    def _ensure_workspace_baseline(self, workspace_dir: str | None) -> None:
        if not workspace_dir or self._baseline_workspace is not None:
            return
        self._baseline_workspace = workspace_dir
        for path_str, sig in snapshot_preexisting_workspace_images(workspace_dir).items():
            if path_str not in self.generated_paths:
                self.preexisting_images[path_str] = sig

    def _record_input_path(self, norm_path: str) -> None:
        if norm_path in self.generated_paths:
            return
        self.known_input_paths.add(norm_path)
        sig = file_signature(Path(norm_path))
        if sig is not None:
            self.input_file_signatures[norm_path] = sig

    def record_generated_path(self, norm_path: str) -> None:
        """Mark ``norm_path`` as created/overwritten during this run."""
        self.generated_paths.add(norm_path)
        self.known_input_paths.discard(norm_path)
        self.input_file_signatures.pop(norm_path, None)
        self.preexisting_images.pop(norm_path, None)

    def _uses_workbook_verifier(self, path: str | Path) -> bool:
        return self.has_verify_excel and Path(path).suffix.casefold() == ".xlsx"

    def observe_generated_files(
        self, changed_files: Mapping[Path, tuple[int, int]], *, workspace_dir: str,
    ) -> None:
        """Consume files corroborated by this call's output and a workspace change."""
        for path, signature in changed_files.items():
            target = resolve_deliverable_path(str(path), workspace_dir)
            if target is None:
                continue
            workbook = self._uses_workbook_verifier(path)
            if workbook or is_visual_deliverable_path(target):
                self._record_deliverable_write(target, workspace_dir, signature)
            if workbook and not self._excel_hint_sent:
                self._excel_hint_sent = True
                self.pending_deliverable_guidance.append(
                    "已保存 Excel。优先用 verify_excel 一次完成独立回读，无需自写核验脚本或安装计算器。"
                    "按原始 CSV/TSV 核对时传 path、source、sheet、key、rules，汇总与图表用 summary，"
                    "需要核对说明文字可加 text_sheet。"
                )

    def observe_deliverable_revisions(
        self, before: Mapping[Path, tuple[int, int]], after: Mapping[Path, tuple[int, int]] | None,
        *, workspace_dir: str,
    ) -> bool:
        """Invalidate stale QA even when an editing script prints only 'ok'.

        Only revisit known outputs. Snapshots alone must not discover or publish
        a new deliverable, or count edits as independent verification.
        """
        changed = False
        for target in self.deliverable_signatures:
            path = Path(target)
            if path not in before:
                continue
            # A script can save a file and then fail its own check. Failed
            # commands have no discovery snapshot. Stat only tracked outputs.
            signature = file_signature(path) if after is None else after.get(path)
            if before[path] == signature:
                continue
            changed = True
            if signature is None:
                self.deliverable_verified_since_write[target] = False
                continue
            if self.deliverable_signatures[target] == signature:
                continue  # One shared snapshot for a parallel batch.
            self._record_deliverable_write(target, workspace_dir, signature)
            count = self.script_revisions.get(target, 0) + 1
            self.script_revisions[target] = count
            # Unverified revisions and verified repair rounds are different events.
            # The monotonic revision count already makes this reminder one-shot.
            if (count == DELIVERABLE_REPAIR_ROUND_LIMIT
                    and self.deliverable_repair_rounds[target] < DELIVERABLE_REPAIR_ROUND_LIMIT):
                self.pending_deliverable_guidance.append(
                    f"文件 `{deliverable_display_name(target, workspace_dir)}` 已多次改写。"
                    "上次检查不能证明修改后的文件符合要求。请针对最终版本复验，只修正已确认的问题，"
                    "未复验的部分请如实说明。"
                )
        return changed

    def _record_deliverable_write(
        self, target: str, workspace_dir: str | None,
        signature: tuple[int, int] | None = None,
    ) -> None:
        self.record_generated_path(target)
        signature = signature if signature is not None else file_signature(Path(target))
        if signature is not None:
            if self.deliverable_signatures.get(target) == signature:
                return
            self.deliverable_signatures[target] = signature
        if target not in self.deliverable_verified_since_write:
            self.deliverable_verified_since_write[target] = False
            self.deliverable_repair_rounds[target] = 0
        elif self.deliverable_verified_since_write[target]:
            rounds = self.deliverable_repair_rounds.get(target, 0) + 1
            self.deliverable_repair_rounds[target] = rounds
            self.deliverable_verified_since_write[target] = False
            if (rounds > DELIVERABLE_REPAIR_ROUND_LIMIT
                    and target not in self.deliverable_convergence_notified):
                self.deliverable_convergence_notified.add(target)
                self.pending_deliverable_guidance.append(
                    deliverable_repair_convergence_guidance(
                        deliverable_display_name(target, workspace_dir), rounds,
                        has_publish_artifact=self.has_publish_artifact,
                    )
                )

    def sync_user_messages(
        self,
        messages: Iterable[Any],
        *,
        workspace_dir: str | None = None,
    ) -> None:
        """Track user inputs and allow retries after new user guidance."""
        self._ensure_workspace_baseline(workspace_dir)
        unseen = []
        for msg in messages:
            msg_id = id(msg)
            if msg_id not in self._seen_user_message_ids:
                self._seen_user_message_ids.add(msg_id)
                unseen.append(msg)
        if not unseen:
            return
        latest = next((msg for msg in reversed(unseen)
                       if getattr(msg, "role", None) == "user" and getattr(msg, "source", "user") == "user"
                       and getattr(msg, "is_user_request", True)), None)
        if latest is not None:
            self.execution_review.observe_request(latest)
            self._failed_operations.clear()
            self._stalled_skill_steps = 0
            self._last_skill_step = ()
            self._reset_receipts()
            self._inspections.clear()
            self.excel_review = None
            self._excel_hint_sent = False
            self._background_probes.clear()
            self._recent_checks.clear()
            self._check_step = 0
            self._check_backoff.clear()
            self.last_previews = frozenset()
            self.preview_rounds = 0
        for norm_path in extract_user_referenced_image_paths(
            unseen, workspace_dir=workspace_dir
        ):
            self._record_input_path(norm_path)

    def visual_deliverable_count(self) -> int:
        return sum(
            1
            for path in self.deliverable_verified_since_write
            if is_visual_deliverable_path(path)
        )

    def observe_browser_repl_operation(
        self, name: str, url: str | None, result: Any, *, workspace_dir: str,
    ) -> None:
        """Account for the observed tab without changing the legacy direct-tool cursor."""
        if not url or not is_local_url(url):
            return
        previous = self.browser_on_local_url, self.last_local_browser_url
        self.browser_on_local_url, self.last_local_browser_url = True, url
        try:
            self.observe_completed_call(name, {"url": url}, result, workspace_dir=workspace_dir)
        finally:
            self.browser_on_local_url, self.last_local_browser_url = previous

    def observe_skill_step(self, calls: list[ToolCallRecord]) -> None:
        """Count steps spent only on skipped retries or unchanged Skill results."""
        observations = []
        for call in calls:
            if not isinstance(call.target, GetSkillTool) or call.execution_result is None:
                break
            result = call.execution_result
            raw = result.raw_output or {}
            if raw.get("code") == "REPEATED_TOOL_FAILURE":
                continue
            if not result.success:
                # Invalid arguments never execute. Changing just the text of a
                # rejected deferral also evades the ordinary exact-retry check.
                invalid = raw.get("code") == "INVALID_TOOL_ARGUMENTS"
                if call.invoked and (invalid or "not_needed_reason" in call.arguments):
                    name = call.arguments.get("skill_name")
                    observations.append(("invalid", name if isinstance(name, str) else None))
                    continue
                break
            page = raw.get("skill_reference")
            if not isinstance(page, dict) or not {"name", "revision", "offset", "end_offset"} <= page.keys():
                break
            observations.append((page["name"], page["revision"], page["offset"], page["end_offset"]))
        else:
            current = tuple(observations)
            unchanged = not current or current == self._last_skill_step
            self._stalled_skill_steps = self._stalled_skill_steps + 1 if calls and unchanged else 0
            self._last_skill_step = current
            return
        self._stalled_skill_steps = 0
        self._last_skill_step = ()

    def take_skill_pause(self, messages: Iterable[Any], workspace_dir: str | None) -> bool:
        if self._stalled_skill_steps < 2:
            return False
        # A supplement reopens retries before the next request is prepared.
        self.sync_user_messages(messages, workspace_dir=workspace_dir)
        pause = self._stalled_skill_steps >= 2
        self._stalled_skill_steps = 0
        return pause

    def _reset_receipts(self) -> None:
        self._completion_failures = 0
        self._last_receipt = None

    def record_outcome(self, call: ToolCallRecord, result: ToolResult) -> ToolResult:
        """Count consecutive completion attempts separately from exact retries."""
        receipt = isinstance(call.target, ReportExecutionResultTool)
        if result.success:
            self._failed_operations.clear()
            if receipt:
                self._last_receipt = _operation_key(call)
            else:
                # Any successful operation can supply new evidence, including
                # a delegated or remote check. Required checks still stand.
                self._reset_receipts()
            return result
        key = _operation_key(call)
        error = sha256((result.error or result.content).encode("utf-8", "surrogatepass")).digest()
        previous, count = self._failed_operations.pop(key, (None, 0))
        self._failed_operations[key] = (error, count + 1 if previous == error else 1)
        if len(self._failed_operations) > _MAX_TRACKED_FAILURES:
            self._failed_operations.pop(next(iter(self._failed_operations)))
        if receipt and call.arguments.get("outcome") == "completed":
            self._completion_failures += 1
            guidance = self._receipt_error(call, key) or "At most one correction."
            return result.model_copy(update={"error": f"{result.error} {guidance}"})
        return result

    def _receipt_error(self, call: ToolCallRecord, key: bytes) -> str | None:
        if self._last_receipt == key:
            return "Result already reported. Continue without resubmitting it."
        if call.arguments.get("outcome") == "completed" and self._completion_failures >= _RECEIPT_ATTEMPTS:
            return ("Stop retrying completed until you have new evidence. "
                    "Report partial, blocked or needs_input as appropriate, or explain the limitation.")
        return None

    def reject_repeated_failure(self, call: ToolCallRecord) -> ToolResult | None:
        """Check final arguments after hooks and release the skipped call's reservation."""
        receipt = isinstance(call.target, ReportExecutionResultTool)
        if not self._failed_operations and not receipt:
            return None
        key = _operation_key(call)
        reason = self._receipt_error(call, key) if receipt else None
        failure = self._failed_operations.get(key)
        limit = _RECEIPT_ATTEMPTS if receipt else _REPEATED_FAILURE_LIMIT
        if reason is None:
            if failure is None or failure[1] < limit:
                return None
            reason = (
                f"This operation failed {failure[1]} times with the same arguments and error. "
                "This retry was skipped. Use the previous error to adjust the arguments, "
                "try another approach, or ask for missing information. Other operations remain available."
            )
        self.tool_call_total -= 1
        if call.name in self.tool_call_counts:
            self.tool_call_counts[call.name] -= 1
        return ToolInvocationRejected("REPEATED_TOOL_FAILURE", reason).to_result()

    def reserve(
        self,
        tool_name: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        workspace_dir: str | None = None,
    ) -> tuple[bool, str | None]:
        """Reserve one direct tool call without changing counters on rejection."""
        del arguments
        self._ensure_workspace_baseline(workspace_dir)
        if (
            tool_name == SEARCH_FILES_TOOL_NAME
            and self.search_files_consecutive_empty_results
            >= self.search_files_empty_result_limit
        ):
            return False, search_files_empty_result_message(
                self.search_files_empty_result_limit
            )
        if (
            tool_name == "sub_agent"
            and self.max_delegated_tool_calls is not None
            and self.delegated_tool_call_total >= self.max_delegated_tool_calls
        ):
            return False, delegated_tool_call_budget_message(
                self.max_delegated_tool_calls
            )
        if (
            self.max_tool_calls is not None
            and self.tool_call_total >= self.max_tool_calls
        ):
            return False, total_tool_call_budget_message(self.max_tool_calls)
        limit = self.tool_call_limits.get(tool_name)
        if limit is not None and self.tool_call_counts.get(tool_name, 0) >= limit:
            return False, tool_call_budget_message(tool_name, limit)
        if limit is not None:
            self.tool_call_counts[tool_name] = (
                self.tool_call_counts.get(tool_name, 0) + 1
            )
        self.tool_call_total += 1
        return True, None

    def record_delegated_tool_budget(
        self,
        tool_name: str,
        raw_output: Any,
        call_id: str | None = None,
    ) -> None:
        """Record valid positive child tool counts reported by a sub-agent."""
        if (
            tool_name != "sub_agent"
            or not isinstance(raw_output, dict)
            or raw_output.get("type") != "sub_agent_delegation"
        ):
            return
        nested_tool_calls = raw_output.get("tool_calls")
        if (
            isinstance(nested_tool_calls, bool)
            or not isinstance(nested_tool_calls, int)
            or nested_tool_calls <= 0
        ):
            return
        if call_id is not None:
            if call_id in self.delegated_reports:
                return
            self.delegated_reports.add(call_id)
        self.delegated_tool_call_total += nested_tool_calls
        if self.logger is not None:
            self.logger.info(
                "tool_budget/delegated_tool_calls count=%d total=%d limit=%s "
                "parent_total=%d",
                nested_tool_calls,
                self.delegated_tool_call_total,
                self.max_delegated_tool_calls,
                self.tool_call_total,
            )

    def _mark_deliverables_verified(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
        *,
        workspace_dir: str | None = None,
        inspection_paths: tuple[str, ...] = (),
        allow_fallback: bool = True,
    ) -> None:
        hints = extract_qa_target_hints(
            tool_name,
            arguments,
            last_local_browser_url=self.last_local_browser_url,
        )
        unverified = [
            path
            for path, was_verified in self.deliverable_verified_since_write.items()
            if not was_verified
        ]
        if inspection_paths:
            matched = []
            for inspected in inspection_paths:
                if inspected in self.deliverable_verified_since_write:
                    if inspected in unverified:
                        matched.append(inspected)
                    continue
                # A batch can contain both an exact output and another
                # deliverable's preview. Resolve each independently; an
                # unknown or ambiguous image must not check an unrelated file.
                preview = Path(inspected)
                candidates = match_verified_deliverables(
                    self.deliverable_verified_since_write,
                    (preview.name.casefold(), preview.stem.casefold()),
                    allow_fallback=False,
                )
                if len(candidates) == 1 and candidates[0] in unverified:
                    matched.extend(candidates)
        else:
            matched = match_verified_deliverables(
                unverified,
                hints,
                last_touched_deliverable=self.last_touched_deliverable,
                allow_fallback=allow_fallback,
            )
        for path in matched:
            # Rendering a workbook cannot establish or revoke its independent readback.
            if not self._uses_workbook_verifier(path):
                self._record_successful_check(path, workspace_dir)

    def _record_successful_check(self, path: str, workspace_dir: str | None) -> None:
        self.deliverable_verified_since_write[path] = True
        rounds = self.deliverable_repair_rounds.get(path, 0)
        if rounds < DELIVERABLE_REPAIR_ROUND_LIMIT or path in self.deliverable_convergence_notified:
            return
        self.deliverable_convergence_notified.add(path)
        self.pending_deliverable_guidance.append(
            deliverable_repair_convergence_guidance(
                deliverable_display_name(path, workspace_dir), rounds,
                has_publish_artifact=self.has_publish_artifact,
            )
        )

    def _observe_inspection(self, tool: str, keys: tuple[bytes, ...]) -> None:
        """One reminder per identical observation, even across intervening work.

        Never cache a tool response, skip an invocation or satisfy a required check.
        """
        identity = (tool, keys)
        if identity not in self._inspections:
            if len(self._inspections) >= 32:
                self._inspections.pop(next(iter(self._inspections)))
            self._inspections[identity] = False
        elif not self._inspections[identity]:
            self._inspections[identity] = True
            self.pending_deliverable_guidance.append(
                "本轮已用相同内容做过同一项检查。可复用已确认的结论，优先核对改动、疑点和缺项。"
                "读到材料不代表验收通过。"
            )

    def _observe_script_checks(
        self, name: str, args: Mapping[str, Any], result: ToolResult, *, allow_check: bool,
    ) -> None:
        """Surface recurring evidence across successful edits, never infer pass/fail or block work."""
        # Starting a job and reading its output can both succeed even if the command fails.
        # Keep only the command digest until the first terminal receipt in this turn.
        probe = None
        success = result.success
        command = ""
        text = ""
        job = getattr(result, "bash_id", None)
        if name in {"execute_code", "bash"}:
            command = str(args.get("code") or args.get("command") or "")
            if command:
                probe = sha256((name + "\0" + command).encode("utf-8", errors="replace")).digest()
            if name == "bash" and job and success and probe:
                if len(self._background_probes) >= _MAX_TRACKED_FAILURES:
                    self._background_probes.pop(next(iter(self._background_probes)))
                self._background_probes[job] = probe
                return
            text = (getattr(result, "content", "") or "").strip()
        elif name == "bash_output" and job:
            status = getattr(result, "status", None)
            if status in {"failed", "completed", "terminated", "error"}:
                probe = self._background_probes.pop(job, None)
                if not success or status not in {"failed", "completed"}:
                    return
                success = status == "completed"
                text = (getattr(result, "stdout", "") or "").strip()
        key = None
        if probe is not None:
            if success:
                # A successful rerun resolves this probe, not failures of unrelated commands.
                for old in tuple(self._recent_checks):
                    if old and old.startswith(probe):
                        self._recent_checks.remove(old)
            else:
                detail = text[-96:] or getattr(result, "error", "") or ""
                key = probe + sha256(detail.encode("utf-8", errors="replace")).digest()
            # A successful generator can clear its own failures, but an identical
            # save receipt says nothing about the contents of successive files.
            if success and command and allow_check:
                key = _check_observation(text)
                if key is None and len(text) >= 96:
                    command = command.casefold()
                    # Render probes often append changing page geometry or scratch paths.
                    preview = "fitz.open(" in command or any(s in command for s in _RENDER_CHECK_SNIPPETS)
                    sample = text[:96] if preview else text
                    key = sha256(sample.encode("utf-8", errors="replace")).digest()
        edited = result.success and name in {"write_file", "edit_file", "apply_patch"}
        self._recent_checks.append(_REPAIR_EDIT if edited else key)
        self._check_step += 1
        if key is None:
            return
        # A repeated check must not consume an unrelated failure warning (or vice versa).
        channel = "check" if success else "failure"
        muted_through, delay = self._check_backoff.get(channel, (0, 16))
        if self._check_step <= muted_through:
            return
        repeated = self._recent_checks.count(key) >= 3
        if not repeated:
            # Repairs can change the traceback on every run of the same failing script.
            if success or probe is None or _REPAIR_EDIT not in self._recent_checks or sum(
                1 for old in self._recent_checks if old and old.startswith(probe)
            ) < 4:
                return
        # The old observations expire within the first 16-call cooldown.
        self._check_backoff[channel] = (self._check_step + delay, min(delay * 2, 128))
        if key.startswith((b"vector:", b"report:")):
            finding = "同一组数值" if key.startswith(b"vector:") else "相同检查结果"
            self.pending_deliverable_guidance.append(
                f"近期三次脚本检查出现{finding}。先对照原始输入和预期值，确认每个引用对应的字段、"
                "记录和计算步骤。若没有新证据，换一个能区分原因的检查。复用已确认的结果，"
                "继续核对必要的缺项，不要因数值重复就判定通过。"
            )
            return
        if not repeated:
            self.pending_deliverable_guidance.append(
                "近期同一脚本已失败至少四次，报错在变化。先核对目标文件和最早失败的输入。"
                "区分用户要求与自加的辅助步骤。若反复修补仍无可用结果，保留已有工作，"
                "尝试在独立副本用更简单的实现先生成完整成品，再用现有工具核验。不要省略必要检查。"
            )
            return
        if not success:
            self.pending_deliverable_guidance.append(
                "近期同一脚本调用已三次失败，报错末尾相同。先比较具体报错，区分交付物问题和自检脚本问题。"
                "只复现首个失败项，核对实际输入和预期值，再决定修改哪一处。"
                "保留已验证的版本，避免原样重跑整套检查。"
            )
            return
        self.pending_deliverable_guidance.append(
            "近期三次脚本返回了相同内容或相同的预览开头。复用已有证据，只补查尚未覆盖的要求。"
            "若仍有具体错误，请针对它换一种检查或修复方法。需求已满足就保留已验证的版本并交付。"
        )

    def observe_completed_call(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
        result: Any,
        *,
        workspace_dir: str | None = None,
        allow_render_check: bool = True,
    ) -> None:
        """Update post-deliverable QA/repair and external blocked-domain state."""
        self._ensure_workspace_baseline(workspace_dir)
        self._observe_script_checks(tool_name, arguments, result, allow_check=allow_render_check)
        self.publication_drafts.observe(tool_name, arguments, result)
        self.execution_review.observe(tool_name, arguments, result, workspace_dir, allow_render_check)
        keys = getattr(result, "_inspection_keys", ())
        if keys and result.success:
            self._observe_inspection(tool_name, keys)
        if tool_name == "verify_excel":
            self._excel_hint_sent = True
            self.excel_review = (
                ExcelReview(keys[0]) if result.success and keys and arguments.get("rules")
                and isinstance((result.raw_output or {}).get("business"), dict) else None
            )
        domain, outcome = extract_blocked_external_domain(
            tool_name, arguments, result
        )
        if domain is not None:
            if outcome == "blocked":
                count = self.blocked_domain_counts.get(domain, 0) + 1
                self.blocked_domain_counts[domain] = count
                if (
                    count >= BLOCKED_DOMAIN_CONSECUTIVE_LIMIT
                    and domain not in self.blocked_domain_notified
                ):
                    self.blocked_domain_notified.add(domain)
                    self.pending_blocked_domain_guidance.append(
                        blocked_external_domain_guidance(domain, count)
                    )
            elif outcome == "clean":
                self.blocked_domain_counts[domain] = 0

        if tool_name == "apply_patch" and not result.success:
            # Failed batches are not new outputs. Only revoke stale QA for
            # known files whose original bytes could not be confirmed.
            raw = result.raw_output
            uncertain = raw.get("needs_review") if isinstance(raw, Mapping) else None
            if isinstance(uncertain, list):
                for path in uncertain:
                    if isinstance(path, str) and path in self.deliverable_verified_since_write:
                        self.deliverable_verified_since_write[path] = False

        for gen_path in extract_tool_generated_paths(
            tool_name, arguments, result, workspace_dir=workspace_dir
        ):
            if tool_name == "apply_patch" and (target := resolve_deliverable_path(gen_path, workspace_dir)):
                self._record_deliverable_write(target, workspace_dir)
            else:
                self.record_generated_path(gen_path)

        if tool_name == "managed_browser_navigate" and bool(
            getattr(result, "success", False)
        ):
            nav_url = arguments.get("url")
            if isinstance(nav_url, str):
                self.browser_on_local_url = is_local_url(nav_url)
                if self.browser_on_local_url:
                    self.last_local_browser_url = nav_url

        target = deliverable_target_path(
            tool_name, arguments, result, workspace_dir=workspace_dir
        )
        if target is not None:
            self._record_deliverable_write(target, workspace_dir)
            return

        if not self.deliverable_verified_since_write:
            return

        if tool_name == "verify_excel":
            inspected = resolve_deliverable_path(arguments.get("path"), workspace_dir)
            if inspected is not None and inspected in self.deliverable_verified_since_write:
                if result.success and keys:
                    self._record_successful_check(inspected, workspace_dir)
                else:
                    self.deliverable_verified_since_write[inspected] = False
            return

        # A failed command may have no post-run snapshot. Only granting a
        # successful check requires evidence that the invocation made no edits.
        if tool_name in {"bash", "execute_code"}:
            command = str(arguments.get("command") or arguments.get("code") or "").casefold()
            if any(snippet in command for snippet in _RENDER_CHECK_SNIPPETS):
                if not getattr(result, "success", False) or _reported_failure(getattr(result, "content", "")):
                    hints = extract_qa_target_hints(tool_name, arguments)
                    for path in match_verified_deliverables(
                        self.deliverable_verified_since_write, hints, allow_fallback=False,
                    ):
                        if not self._uses_workbook_verifier(path):
                            self.deliverable_verified_since_write[path] = False
                elif allow_render_check:
                    self._mark_deliverables_verified(
                        tool_name, arguments, workspace_dir=workspace_dir, allow_fallback=False,
                    )
                return

        if not bool(getattr(result, "success", False)):
            return

        if tool_name == "managed_browser_take_screenshot" and self.browser_on_local_url:
            self._mark_deliverables_verified(
                tool_name, arguments, workspace_dir=workspace_dir
            )
            return

        if tool_name == "inspect_images":
            non_input_paths = extract_non_input_inspect_paths(
                arguments,
                workspace_dir=workspace_dir,
                known_input_paths=self.known_input_paths,
                input_file_signatures=self.input_file_signatures,
                preexisting_images=self.preexisting_images,
                generated_paths=self.generated_paths,
                run_started_ns=self.run_started_ns,
            )
            if non_input_paths:
                # A renderer may create a new export on every pass, reusing only
                # the previews. Their repetition is not proof of a verified file.
                # Fixed reference images must not count toward a majority of repeated outputs.
                # For a mixed set we can still recognize an exact repeat of the whole request.
                if self.preview_rounds <= DELIVERABLE_REPAIR_ROUND_LIMIT and (
                    not keys or len(keys) == len(non_input_paths)
                ):
                    previews = frozenset(keys or non_input_paths)
                    # Require the same core set across rounds. One shared reference
                    # or a rolling sequence of different scenes is not a repeat.
                    shared = previews & self.last_previews
                    repeated = previews == self.last_previews or (
                        len(shared) >= 2 and 2 * len(shared) > max(len(previews), len(self.last_previews))
                    )
                    self.preview_rounds = self.preview_rounds + 1 if repeated else 1
                    self.last_previews = shared if repeated else previews
                    if self.preview_rounds > DELIVERABLE_REPAIR_ROUND_LIMIT and not (
                        keys and self._inspections.get((tool_name, keys))
                    ):
                        self.pending_deliverable_guidance.append(
                            "已反复查看同一组预览。请对比实际变化，避免重复执行相同检查。"
                            "修正已确认的问题后，针对指定位置的最终文件复验。"
                        )
                self._mark_deliverables_verified(
                    tool_name, arguments, workspace_dir=workspace_dir,
                    inspection_paths=non_input_paths,
                )
            return

        qa_kind = classify_post_deliverable_qa_call(
            tool_name,
            arguments,
            browser_on_local_url=self.browser_on_local_url,
            workspace_dir=workspace_dir,
            known_input_paths=self.known_input_paths,
            input_file_signatures=self.input_file_signatures,
            preexisting_images=self.preexisting_images,
            generated_paths=self.generated_paths,
            run_started_ns=self.run_started_ns,
        )
        if qa_kind == "browser":
            self._mark_deliverables_verified(
                tool_name, arguments, workspace_dir=workspace_dir
            )
            return
