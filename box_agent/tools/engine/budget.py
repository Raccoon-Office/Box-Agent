"""Tool-call budgets owned by one engine run."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from hashlib import sha256
import json
from pathlib import Path
import re
import time
from typing import Any

from ...loop_guards import (
    SEARCH_FILES_TOOL_NAME,
    search_files_empty_result_message,
    tool_call_budget_message,
    total_tool_call_budget_message,
)
from ..base import ToolInvocationRejected, ToolResult
from ..execution_result_tool import ExecutionReview, ReportExecutionResultTool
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
_SCRIPT_DOCUMENT_SUFFIXES = {".csv", ".xlsx", ".md", ".docx", ".pdf"}
_REPAIR_EDIT = b"edit"
_RECEIPT_ATTEMPTS = 2  # Initial submission and one correction.
_MAX_TRACKED_FAILURES = 64


def _operation_key(call: ToolCallRecord) -> bytes:
    """Compare resolved calls without keeping argument payloads in the retry history."""
    identity = (call.name, call.server_name, call.tool_id, id(call.target), call.arguments, call.requested_filename)
    return sha256(json.dumps(identity, sort_keys=True, separators=(",", ":"), default=str).encode()).digest()


def _failure_identity(name: str, message: str) -> str:
    # IPython assigns a new execution number on every run, including exact retries.
    if name == "execute_code" and "Traceback (most recent call last)" in message:
        return re.sub(r"(?m)^Cell In\[\d+\](?=, line \d+\b)", "Cell In[]", message)
    return message


def _check_observation(
    name: str, args: Mapping[str, Any], result: ToolResult,
) -> tuple[bytes, bytes | None] | None:
    """Compare explicit diagnostics, never the surrounding command, revision or timing."""
    script = name in {"bash", "execute_code"}
    target = args.get("path")
    if not script:
        # A file read can itself contain JSON that looks like a failed check.
        raw = getattr(result, "raw_output", None)
        if not target or not isinstance(raw, dict) or not raw.keys() & {"valid", "ok", "status"}:
            return None
    text = (getattr(result, "content", "") or "")[-65536:].strip()
    if name == "bash":
        text = text.rsplit("\n[exit_code]:", 1)[0].rsplit("[stderr]:", 1)[-1].strip()
    if script and not result.success:
        # A rewritten probe can fail at a different source line for the same reason.
        for output in ((getattr(result, "error", "") or "")[-65536:], text):
            if "Traceback (most recent call last)" in output:
                last = output.rstrip().rsplit("\n", 1)[-1]
                if name == "execute_code" and last in {"AssertionError", "AssertionError:"}:
                    # IPython marks the failing source line even when the assertion has no message.
                    lines = re.findall(r"(?m)^-+>[ \t]+[0-9]+[ \t]+(\S.*)$", output)
                    if lines and lines[-1].startswith("assert "):
                        last = f"AssertionError: {lines[-1].strip()}"
                if re.fullmatch(r"[\w.]+Error: \S.{0,1023}", last):
                    return name.encode(), sha256(last.encode("utf-8", "replace")).digest()
    # Shell tools may print one independent JSON record per line.
    if name == "bash" and (last_line := text.rsplit("\n", 1)[-1]).startswith("{"):
        text = last_line
    if not text.startswith("{"):
        return None
    try:
        report = json.loads(text)
    except (ValueError, RecursionError):
        return None
    target = report.get("file") or report.get("path") or target
    if target is not None and not isinstance(target, str):
        return None
    scope = sha256(f"{name}\0{target}".encode("utf-8", "replace")).digest() if target else name.encode()
    failed = report.get("ok") is False or report.get("valid") is False or report.get("status") == "invalid"
    if not failed:
        passed = report.get("ok") is True or report.get("valid") is True or report.get("status") == "valid"
        if result.success and passed:
            return scope, None
        return None
    problem = report.get("issues") or report.get("errors") or report.get("error")
    if not isinstance(problem, (list, str, dict)) or not problem:
        return None
    try:
        detail = json.dumps(problem, sort_keys=True, separators=(",", ":"))
    except (ValueError, RecursionError):
        return None
    return scope, sha256(detail.encode()).digest()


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
    """Track direct calls and per-tool limits for one agent-loop run."""

    tool_call_limits: Mapping[str, int]
    max_tool_calls: int | None
    search_files_empty_result_limit: int
    has_publish_artifact: bool = True
    tool_call_counts: dict[str, int] = field(default_factory=dict)
    tool_call_total: int = 0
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
    _recent_checks: deque[bytes | None] = field(default_factory=lambda: deque(maxlen=16))
    _recent_findings: deque[tuple[bytes, bytes | None] | None] = field(default_factory=lambda: deque(maxlen=16))
    _failure_cooldown: int = 0
    _failure_delay: int = 16
    _script_document_seen: bool = False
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

    def observe_generated_files(
        self, changed_files: Mapping[Path, tuple[int, int]], *, workspace_dir: str,
    ) -> None:
        """Consume files corroborated by this call's output and a workspace change."""
        for path, signature in changed_files.items():
            target = resolve_deliverable_path(str(path), workspace_dir)
            if target is None:
                continue
            if is_visual_deliverable_path(target):
                self._record_deliverable_write(target, workspace_dir, signature)
            else:
                self.record_generated_path(target)
            # Previews and web assets often appear before the document itself.
            if not self._script_document_seen and path.suffix.casefold() in _SCRIPT_DOCUMENT_SUFFIXES:
                self._script_document_seen = True
                self.pending_deliverable_guidance.append(
                    "脚本已写出文件。对最终版本，复用已有证据，优先用专用工具集中核验尚未覆盖的要求。"
                    "直接核对交付文件，额外的校验文件放在会话临时目录，不为收尾删除文件。"
                    "自写检查时让报错指出首个差异。若只是检查方法有误且已有充分证据，就舍弃这项检查。"
                    "保留必要的全量校验和独立审计，要求已满足就交付，不另写脚本重复核验。"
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
        if any(
            getattr(msg, "role", None) == "user" and getattr(msg, "source", "user") == "user"
            and getattr(msg, "is_user_request", True)
            for msg in unseen
        ):
            self._failed_operations.clear()
            self._reset_receipts()
            self._inspections.clear()
            self._recent_checks.clear()
            self._recent_findings.clear()
            self._script_document_seen = False
            self._failure_cooldown = 0
            self._failure_delay = 16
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
        if isinstance(call.target, GetSkillTool) and (result.raw_output or {}).get("code") == "SKILL_VALIDATION_TIMEOUT":
            # A pending discovery can finish without a change to the tool arguments.
            self._failed_operations.pop(key, None)
            return result
        message = _failure_identity(call.name, result.error or result.content)
        error = sha256(message.encode("utf-8", "surrogatepass")).digest()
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
            if not is_visual_deliverable_path(path):
                continue
            self.deliverable_verified_since_write[path] = True
            rounds = self.deliverable_repair_rounds.get(path, 0)
            if (
                rounds >= DELIVERABLE_REPAIR_ROUND_LIMIT
                and path not in self.deliverable_convergence_notified
            ):
                self.deliverable_convergence_notified.add(path)
                self.pending_deliverable_guidance.append(
                    deliverable_repair_convergence_guidance(
                        deliverable_display_name(path, workspace_dir),
                        rounds,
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

    def _observe_script_failures(
        self, name: str, args: Mapping[str, Any], result: ToolResult,
    ) -> None:
        """Track explicit check findings and terminal script failures, including background results."""
        key = None
        if name in {"bash", "execute_code"} and (command := args.get("command") or args.get("code")):
            probe = sha256(f"{name}\0{command}".encode("utf-8", errors="replace")).digest()
            if result.success:
                # A successful rerun resolves only this command's failures.
                for old in tuple(self._recent_checks):
                    if old and old.startswith(probe):
                        self._recent_checks.remove(old)
            else:
                detail = _failure_identity(name, result.error or "")
                text = _failure_identity(name, (result.content or "").strip())
                key = probe + sha256((detail + "\0" + text).encode("utf-8", errors="replace")).digest()
        edited = result.success and name in {"write_file", "edit_file", "apply_patch"}
        self._recent_checks.append(_REPAIR_EDIT if edited else key)
        observation = _check_observation(name, args, result)
        repeated = False
        if observation and observation[1] is not None:
            # Only the latest result for this target counts. A pass or changed issue resets it.
            previous = next((item for item in reversed(self._recent_findings)
                             if item and item[0] == observation[0]), None)
            repeated = previous == observation
        self._recent_findings.append(observation)
        if self._failure_cooldown:
            self._failure_cooldown -= 1
            return
        if key is None and not repeated:
            return
        recent = list(self._recent_checks)[-_REPEATED_FAILURE_LIMIT:]
        if repeated:
            reason = "再次出现相同的检查差异或异常。先输出失败样本的实际值，追溯预期的来源。不要猜值或放宽检查。"
        elif self._recent_checks.count(key) >= _REPEATED_FAILURE_LIMIT:
            reason = "同一命令近期三次失败，错误相同。"
        elif _REPAIR_EDIT in self._recent_checks and sum(
            1 for old in self._recent_checks if old and old.startswith(probe)
        ) >= 4:
            reason = "同一命令近期已四次失败，报错内容有变化。"
        elif (
            self._script_document_seen and len(recent) == _REPEATED_FAILURE_LIMIT
            and None not in recent and _REPAIR_EDIT not in recent
        ):
            # Rewritten checks can fail differently. Do not infer a duplicate or a defect.
            reason = "写出文件后连续三次脚本报错。"
        else:
            return
        # The old observations expire within the first 16-call cooldown.
        self._failure_cooldown = self._failure_delay
        self._failure_delay = min(self._failure_delay * 2, 128)
        self.pending_deliverable_guidance.append(
            reason + "先区分产物缺陷和检查本身出错。核对数据时先看首个差异的预期值和实际值，避免盲目整段重跑。"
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
        self._observe_script_failures(tool_name, arguments, result)
        self.publication_drafts.observe(tool_name, arguments, result)
        self.execution_review.observe(tool_name, arguments, result, workspace_dir, allow_render_check)
        keys = getattr(result, "_inspection_keys", ())
        if keys and result.success:
            self._observe_inspection(tool_name, keys)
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
                        if is_visual_deliverable_path(path):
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
