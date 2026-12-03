"""Tool-call budgets owned by one engine run."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
import logging
import os
from pathlib import Path
import time
from typing import Any

from ...input_images import MAX_INPUT_IMAGES
from ...loop_guards import (
    SEARCH_FILES_TOOL_NAME,
    delegated_tool_call_budget_message,
    search_files_empty_result_message,
    tool_call_budget_message,
    total_tool_call_budget_message,
)
from ..base import ToolSchemaValidationError, validate_tool_arguments
from ..safety import validate_path_in_workspace
from .convergence import (
    BLOCKED_DOMAIN_CONSECUTIVE_LIMIT,
    DELIVERABLE_REPAIR_ROUND_LIMIT,
    INSPECT_GLOBAL_HASH_CALL_LIMIT,
    INSPECT_IMAGE_HASH_LIMIT,
    LOCAL_SCREENSHOT_MAX_INTERACTION_PROBES,
    LOCAL_SCREENSHOT_MAX_RECOVERY_PROBES,
    LOCAL_SCREENSHOT_STALE_HASH_LIMIT,
    MAX_UNDELIVERED_NATIVE_REFUNDS,
    blocked_external_domain_guidance,
    browser_screenshot_capture_key,
    classify_post_deliverable_qa_call,
    deliverable_display_name,
    deliverable_repair_convergence_guidance,
    deliverable_target_path,
    extract_blocked_external_domain,
    extract_browser_screenshot_sha256,
    extract_inspected_image_fingerprints,
    extract_non_input_inspect_paths,
    extract_qa_target_hints,
    extract_tool_generated_paths,
    extract_user_referenced_image_paths,
    file_signature,
    image_content_fingerprint,
    is_local_url,
    is_state_changing_managed_browser_call,
    is_visual_deliverable_path,
    local_browser_page_key,
    local_screenshot_stale_budget_message,
    match_verified_deliverables,
    snapshot_preexisting_workspace_images,
    unchanged_image_inspect_budget_message,
)

_MAX_PREHASH_TOTAL_BYTES = 60 * 1024 * 1024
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


@dataclass(frozen=True, slots=True)
class PreparedInspectTargets:
    """Authorized pre-hashed inspection targets prepared off the event loop."""

    non_input_paths: tuple[str, ...]
    fingerprints: Mapping[str, str]
    input_signatures: Mapping[str, tuple[int, int] | None] = field(default_factory=dict)


@dataclass
class _PendingNativeInspectCall:
    """Track native inspect_images charges until ImageContext confirms delivery or eviction."""

    pending_keys: list[tuple[str, str]]
    charged_global_hashes: set[str]
    delivered_hashes: set[str] = field(default_factory=set)
    any_delivered: bool = False
    counted_qa_call: bool = True


@dataclass
class ToolBudgetState:
    """Track direct and delegated tool budgets for one agent-loop run."""

    tool_call_limits: Mapping[str, int]
    max_tool_calls: int | None
    max_delegated_tool_calls: int | None
    search_files_empty_result_limit: int
    logger: logging.Logger | None = None
    has_publish_artifact: bool = True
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
    deliverable_convergence_notified: set[str] = field(default_factory=set)
    pending_deliverable_guidance: list[str] = field(default_factory=list)
    last_touched_deliverable: str | None = None
    browser_on_local_url: bool = False
    last_local_browser_url: str | None = None
    post_deliverable_qa_calls: int = 0
    post_deliverable_browser_qa_calls: int = 0
    inspect_path_hash_counts: dict[tuple[str, str], int] = field(default_factory=dict)
    inspect_hash_call_counts: dict[str, int] = field(default_factory=dict)
    _pending_native_inspect_calls: dict[str, _PendingNativeInspectCall] = field(
        default_factory=dict
    )
    _undelivered_native_refund_counts: dict[tuple[str, str], int] = field(
        default_factory=dict
    )
    last_local_screenshot_sha256: str | None = None
    local_screenshot_same_hash_streak: int = 0
    local_screenshot_stagnated: bool = False
    stagnated_local_screenshot_capture_keys: set[str] = field(default_factory=set)
    local_screenshot_recovery_probes: int = 0
    local_screenshot_interaction_probes: int = 0
    visual_qa_guidance_injected: bool = False
    browser_qa_guidance_injected: bool = False
    run_started_ns: int = field(default_factory=time.time_ns)
    _baseline_workspace: str | None = None
    preexisting_images: dict[str, tuple[int, int]] = field(default_factory=dict)
    known_input_paths: set[str] = field(default_factory=set)
    input_file_signatures: dict[str, tuple[int, int]] = field(default_factory=dict)
    generated_paths: set[str] = field(default_factory=set)
    _seen_user_message_ids: set[int] = field(default_factory=set)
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

    def _record_input_path(
        self,
        norm_path: str,
        *,
        precomputed_signature: tuple[int, int] | None = None,
        stat_if_missing: bool = True,
    ) -> None:
        if norm_path in self.generated_paths:
            return
        self.known_input_paths.add(norm_path)
        sig = (
            precomputed_signature
            if precomputed_signature is not None
            else (file_signature(Path(norm_path)) if stat_if_missing else None)
        )
        if sig is not None:
            self.input_file_signatures[norm_path] = sig

    def record_generated_path(self, norm_path: str) -> None:
        """Mark ``norm_path`` as created/overwritten during this run."""
        self.generated_paths.add(norm_path)
        self.known_input_paths.discard(norm_path)
        self.input_file_signatures.pop(norm_path, None)
        self.preexisting_images.pop(norm_path, None)

    def record_chat_reference_paths(self, paths: Iterable[Path]) -> None:
        """Seed untouched image files from session chat references as input assets."""
        for ref_path in paths:
            if ref_path.suffix.casefold() in {
                ".png",
                ".jpg",
                ".jpeg",
                ".webp",
                ".gif",
                ".bmp",
                ".tiff",
                ".tif",
                ".svg",
            }:
                self._record_input_path(str(ref_path.resolve(strict=False)))

    def has_unseen_user_messages(self, messages: Iterable[Any]) -> bool:
        """Return whether ``messages`` contains any message not yet scanned."""
        if self._baseline_workspace is None:
            return True
        return any(id(msg) not in self._seen_user_message_ids for msg in messages)

    def sync_user_messages(
        self,
        messages: Iterable[Any],
        *,
        workspace_dir: str | None = None,
    ) -> None:
        """Record image paths referenced by new user messages as input assets."""
        self._ensure_workspace_baseline(workspace_dir)
        unseen = []
        for msg in messages:
            msg_id = id(msg)
            if msg_id not in self._seen_user_message_ids:
                self._seen_user_message_ids.add(msg_id)
                unseen.append(msg)
        if not unseen:
            return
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

    def reconcile_native_image_deliveries(self, image_context: Any) -> None:
        """Refund native inspection charges whose images were evicted before model delivery."""
        if image_context is None or not self._pending_native_inspect_calls:
            return
        refs = getattr(image_context, "images", None)
        if not isinstance(refs, list):
            return
        live_paths = getattr(image_context, "_live_source_paths", {})
        if not isinstance(live_paths, Mapping):
            live_paths = {}

        refs_by_call: dict[str, list[Mapping[str, Any]]] = {}
        for ref in refs:
            if not isinstance(ref, Mapping):
                continue
            cid = ref.get("toolCallId")
            if isinstance(cid, str) and cid in self._pending_native_inspect_calls:
                refs_by_call.setdefault(cid, []).append(ref)

        for cid, pending in list(self._pending_native_inspect_calls.items()):
            call_refs = refs_by_call.get(cid)
            if not call_refs:
                del self._pending_native_inspect_calls[cid]
                continue
            remaining_keys: list[tuple[str, str]] = []
            for key in pending.pending_keys:
                norm_key, fp = key
                matching_refs = [
                    ref
                    for ref in call_refs
                    if live_paths.get(str(ref.get("imageId") or "")) == norm_key
                    and ref.get("sourceFileSha256") == fp
                ]
                if not matching_refs:
                    continue
                if any(ref.get("delivered") is True for ref in matching_refs):
                    pending.any_delivered = True
                    pending.delivered_hashes.add(fp)
                elif all(ref.get("evicted") is True for ref in matching_refs):
                    refunds = self._undelivered_native_refund_counts.get(key, 0)
                    if refunds < MAX_UNDELIVERED_NATIVE_REFUNDS:
                        self._undelivered_native_refund_counts[key] = refunds + 1
                        prev = self.inspect_path_hash_counts.get(key, 0)
                        if prev > 0:
                            self.inspect_path_hash_counts[key] = prev - 1
                    else:
                        pending.any_delivered = True
                        pending.delivered_hashes.add(fp)
                else:
                    remaining_keys.append(key)
            pending.pending_keys = remaining_keys
            if not pending.pending_keys:
                for fp in pending.charged_global_hashes - pending.delivered_hashes:
                    prev_global = self.inspect_hash_call_counts.get(fp, 0)
                    if prev_global > 0:
                        self.inspect_hash_call_counts[fp] = prev_global - 1
                if (
                    pending.counted_qa_call
                    and not pending.any_delivered
                    and self.post_deliverable_qa_calls > 0
                ):
                    self.post_deliverable_qa_calls -= 1
                del self._pending_native_inspect_calls[cid]

    def _reset_local_screenshot_stagnation(self) -> None:
        self.last_local_screenshot_sha256 = None
        self.local_screenshot_same_hash_streak = 0
        self.local_screenshot_stagnated = False
        self.stagnated_local_screenshot_capture_keys.clear()
        self.local_screenshot_recovery_probes = 0
        self.local_screenshot_interaction_probes = 0

    def _unlock_local_screenshot_after_mutation(self) -> None:
        if (
            self.local_screenshot_stagnated
            and self.local_screenshot_recovery_probes
            < LOCAL_SCREENSHOT_MAX_RECOVERY_PROBES
        ):
            self.local_screenshot_stagnated = False
            self.stagnated_local_screenshot_capture_keys.clear()
            self.local_screenshot_recovery_probes += 1
            self.local_screenshot_interaction_probes = 0

    def _unlock_local_screenshot_after_browser_action(self) -> None:
        if (
            self.local_screenshot_stagnated
            and self.local_screenshot_interaction_probes
            < LOCAL_SCREENSHOT_MAX_INTERACTION_PROBES
        ):
            self.local_screenshot_stagnated = False
            self.stagnated_local_screenshot_capture_keys.clear()
            self.local_screenshot_interaction_probes += 1

    def prepare_inspect_targets(
        self,
        arguments: Mapping[str, Any] | None,
        *,
        workspace_dir: str | None = None,
        target_tool: Any = None,
    ) -> PreparedInspectTargets:
        """Resolve non-input paths and hash authorized files only (worker-thread safe)."""
        self._ensure_workspace_baseline(workspace_dir)
        if not isinstance(arguments, Mapping):
            return PreparedInspectTargets((), {}, {})
        can_preprocess = getattr(target_tool, "can_preprocess_arguments", None)
        if callable(can_preprocess):
            if not can_preprocess(dict(arguments)):
                return PreparedInspectTargets((), {}, {})
        elif target_tool is not None and isinstance(
            getattr(target_tool, "parameters", None), dict
        ):
            try:
                if validate_tool_arguments(target_tool.parameters, dict(arguments)):
                    return PreparedInspectTargets((), {}, {})
            except ToolSchemaValidationError:
                return PreparedInspectTargets((), {}, {})

        raw_paths = arguments.get("image_paths") or arguments.get("paths")
        if not isinstance(raw_paths, list) or not (
            1 <= len(raw_paths) <= MAX_INPUT_IMAGES
        ):
            return PreparedInspectTargets((), {}, {})
        if any(
            not isinstance(item, str) or "\x00" in item or not item.strip()
            for item in raw_paths
        ):
            return PreparedInspectTargets((), {}, {})

        path_resolver = getattr(target_tool, "resolve_argument_path", None)
        try:
            resolved_ws = (
                Path(workspace_dir).expanduser().resolve(strict=False)
                if workspace_dir
                else None
            )
            raw_by_normcase: dict[str, str] = {}
            resolved_arg_paths: list[str] = []
            for item in raw_paths:
                raw_item = item.strip()
                if callable(path_resolver):
                    resolved_str = path_resolver(raw_item)
                    if not resolved_str:
                        return PreparedInspectTargets((), {}, {})
                else:
                    cand = Path(raw_item).expanduser()
                    if not cand.is_absolute() and resolved_ws is not None:
                        cand = resolved_ws / cand
                    resolved_str = str(cand.resolve(strict=False))
                resolved_arg_paths.append(resolved_str)
                raw_by_normcase.setdefault(os.path.normcase(resolved_str), raw_item)
        except (OSError, ValueError, RuntimeError):
            return PreparedInspectTargets((), {}, {})

        non_input_paths = extract_non_input_inspect_paths(
            {"image_paths": resolved_arg_paths},
            workspace_dir=workspace_dir,
            known_input_paths=self.known_input_paths,
            input_file_signatures=self.input_file_signatures,
            preexisting_images=self.preexisting_images,
            generated_paths=self.generated_paths,
            run_started_ns=self.run_started_ns,
        )
        authorizer = getattr(target_tool, "authorize_and_fingerprint_path", None)
        has_visual = self.visual_deliverable_count() > 0
        remaining_bytes = _MAX_PREHASH_TOTAL_BYTES

        def _authorize_item(
            raw_or_norm_path: str,
        ) -> tuple[str, str | None, tuple[int, int] | None, int] | None:
            nonlocal remaining_bytes
            if remaining_bytes <= 0:
                return None
            if callable(authorizer):
                try:
                    info = authorizer(raw_or_norm_path, remaining_bytes=remaining_bytes)
                except TypeError:
                    info = authorizer(raw_or_norm_path)
                if info is None:
                    return None
                if len(info) == 4:
                    resolved, fp, sig, used = info
                else:
                    resolved, fp, sig = info
                    used = sig[0] if sig is not None else 0
                remaining_bytes -= max(0, used)
                return resolved, fp, sig, used
            cand = Path(raw_or_norm_path).expanduser()
            if not cand.is_absolute() and resolved_ws is not None:
                cand = resolved_ws / cand
            if (
                resolved_ws is not None
                and validate_path_in_workspace(cand, resolved_ws) is not None
            ):
                return None
            sig = file_signature(cand)
            if sig is None or sig[0] > remaining_bytes:
                return None
            remaining_bytes -= sig[0]
            resolved = os.path.normcase(str(cand.resolve(strict=False)))
            return (
                resolved,
                image_content_fingerprint(cand) if has_visual else None,
                sig if not has_visual else None,
                sig[0],
            )

        fingerprints: dict[str, str] = {}
        input_signatures: dict[str, tuple[int, int] | None] = {}
        if has_visual:
            for norm_path in non_input_paths:
                norm_key = os.path.normcase(norm_path)
                raw_arg = raw_by_normcase.get(norm_key, norm_path)
                info = _authorize_item(raw_arg)
                if info is not None and info[1] is not None:
                    fingerprints[norm_key] = info[1]
                    fingerprints[info[0]] = info[1]
        else:
            for raw_item, resolved_str in zip(raw_paths, resolved_arg_paths, strict=True):
                info = _authorize_item(raw_item.strip())
                if info is None:
                    continue
                input_signatures[resolved_str] = info[2]
        return PreparedInspectTargets(non_input_paths, fingerprints, input_signatures)

    def visual_qa_admission_error(
        self,
        tool_name: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        workspace_dir: str | None = None,
        prepared_inspect_targets: PreparedInspectTargets | None = None,
    ) -> str | None:
        """Return visual-QA hash/stagnation rejection reason, or ``None``."""
        if self.visual_deliverable_count() <= 0:
            return None
        if tool_name == "managed_browser_take_screenshot" and self.browser_on_local_url:
            if self.local_screenshot_stagnated:
                capture_key = browser_screenshot_capture_key(arguments)
                if (
                    not self.stagnated_local_screenshot_capture_keys
                    or capture_key in self.stagnated_local_screenshot_capture_keys
                    or len(self.stagnated_local_screenshot_capture_keys)
                    > LOCAL_SCREENSHOT_MAX_INTERACTION_PROBES
                ):
                    return local_screenshot_stale_budget_message(
                        LOCAL_SCREENSHOT_STALE_HASH_LIMIT
                    )
            return None
        if tool_name == "inspect_images" and arguments is not None:
            targets = (
                prepared_inspect_targets
                if prepared_inspect_targets is not None
                else self.prepare_inspect_targets(arguments, workspace_dir=workspace_dir)
            )
            for norm_path in targets.non_input_paths:
                norm_key = os.path.normcase(norm_path)
                fingerprint = targets.fingerprints.get(norm_key)
                if fingerprint is None:
                    continue
                if (
                    self.inspect_path_hash_counts.get((norm_key, fingerprint), 0)
                    >= INSPECT_IMAGE_HASH_LIMIT
                ):
                    return unchanged_image_inspect_budget_message(
                        deliverable_display_name(norm_path, workspace_dir),
                        INSPECT_IMAGE_HASH_LIMIT,
                    )
                if (
                    self.inspect_hash_call_counts.get(fingerprint, 0)
                    >= INSPECT_GLOBAL_HASH_CALL_LIMIT
                ):
                    return unchanged_image_inspect_budget_message(
                        deliverable_display_name(norm_path, workspace_dir),
                        INSPECT_GLOBAL_HASH_CALL_LIMIT,
                    )
        return None

    def unreserve(self, tool_name: str) -> None:
        """Roll back a previously reserved tool-call slot rejected after hooks."""
        if self.tool_call_total > 0:
            self.tool_call_total -= 1
        if tool_name in self.tool_call_limits:
            prev = self.tool_call_counts.get(tool_name, 0)
            if prev > 0:
                self.tool_call_counts[tool_name] = prev - 1

    def reserve(
        self,
        tool_name: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        workspace_dir: str | None = None,
        prepared_inspect_targets: PreparedInspectTargets | None = None,
        defer_inspect_hash_check: bool = False,
    ) -> tuple[bool, str | None]:
        """Reserve one direct tool call without changing counters on rejection."""
        if prepared_inspect_targets is None and not defer_inspect_hash_check:
            self._ensure_workspace_baseline(workspace_dir)
        if not (defer_inspect_hash_check and tool_name == "inspect_images"):
            visual_error = self.visual_qa_admission_error(
                tool_name,
                arguments,
                workspace_dir=workspace_dir,
                prepared_inspect_targets=prepared_inspect_targets,
            )
            if visual_error is not None:
                return False, visual_error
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
        matched = match_verified_deliverables(
            unverified,
            hints,
            last_touched_deliverable=self.last_touched_deliverable,
        )
        for path in matched:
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

    def observe_completed_call(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
        result: Any,
        *,
        workspace_dir: str | None = None,
        screenshot_target: Path | None = None,
        execution_result: Any = None,
        prepared_inspect_targets: PreparedInspectTargets | None = None,
        call_id: str | None = None,
    ) -> None:
        """Update post-deliverable QA/repair and external blocked-domain state."""
        self._ensure_workspace_baseline(workspace_dir)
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

        generated_from_call = extract_tool_generated_paths(
            tool_name, arguments, result, workspace_dir=workspace_dir
        )
        for gen_path in generated_from_call:
            self.record_generated_path(gen_path)

        if tool_name == "managed_browser_navigate" and bool(
            getattr(result, "success", False)
        ):
            nav_url = arguments.get("url")
            if isinstance(nav_url, str):
                prev_page_key = local_browser_page_key(self.last_local_browser_url)
                is_local = is_local_url(nav_url)
                self.browser_on_local_url = is_local
                if is_local:
                    new_page_key = local_browser_page_key(nav_url)
                    self.last_local_browser_url = nav_url
                    if new_page_key != prev_page_key:
                        self._reset_local_screenshot_stagnation()
                    else:
                        self._unlock_local_screenshot_after_browser_action()
                else:
                    self._reset_local_screenshot_stagnation()

        target = deliverable_target_path(
            tool_name, arguments, result, workspace_dir=workspace_dir
        )
        if target is not None:
            self.record_generated_path(target)
            self._unlock_local_screenshot_after_mutation()
            self.last_touched_deliverable = target
            if target not in self.deliverable_verified_since_write:
                self.deliverable_verified_since_write[target] = False
                self.deliverable_repair_rounds[target] = 0
            elif self.deliverable_verified_since_write[target]:
                rounds = self.deliverable_repair_rounds.get(target, 0) + 1
                self.deliverable_repair_rounds[target] = rounds
                self.deliverable_verified_since_write[target] = False
                if (
                    rounds > DELIVERABLE_REPAIR_ROUND_LIMIT
                    and target not in self.deliverable_convergence_notified
                ):
                    self.deliverable_convergence_notified.add(target)
                    self.pending_deliverable_guidance.append(
                        deliverable_repair_convergence_guidance(
                            deliverable_display_name(target, workspace_dir),
                            rounds,
                            has_publish_artifact=self.has_publish_artifact,
                        )
                    )
            return

        if not bool(getattr(result, "success", False)):
            return

        if self.browser_on_local_url and is_state_changing_managed_browser_call(
            tool_name, arguments
        ):
            self._unlock_local_screenshot_after_browser_action()
        elif (
            (generated_from_call and tool_name != "managed_browser_take_screenshot")
            or tool_name in {"bash", "execute_code"}
        ):
            self._unlock_local_screenshot_after_mutation()

        if self.visual_deliverable_count() == 0 and tool_name == "inspect_images":
            if prepared_inspect_targets is not None:
                for norm_str, sig in prepared_inspect_targets.input_signatures.items():
                    if sig is not None:
                        self._record_input_path(
                            norm_str,
                            precomputed_signature=sig,
                            stat_if_missing=False,
                        )
                loaded_sigs = getattr(
                    execution_result, "_inspected_source_signatures", None
                ) or getattr(result, "_inspected_source_signatures", None)
                if isinstance(loaded_sigs, Mapping):
                    for exact_path, sig in loaded_sigs.items():
                        if isinstance(exact_path, str) and isinstance(sig, tuple):
                            self._record_input_path(
                                exact_path,
                                precomputed_signature=sig,
                                stat_if_missing=False,
                            )
            else:
                raw_paths = arguments.get("image_paths") or arguments.get("paths")
                if isinstance(raw_paths, list):
                    resolved_ws = (
                        Path(workspace_dir).expanduser().resolve(strict=False)
                        if workspace_dir
                        else None
                    )
                    for item in raw_paths:
                        if (
                            isinstance(item, str)
                            and "\x00" not in item
                            and item.strip()
                        ):
                            try:
                                cand = Path(item.strip()).expanduser()
                                if not cand.is_absolute() and resolved_ws is not None:
                                    cand = resolved_ws / cand
                                self._record_input_path(
                                    str(cand.resolve(strict=False))
                                )
                            except (OSError, ValueError, RuntimeError):
                                continue

        if not self.deliverable_verified_since_write:
            return

        if tool_name == "managed_browser_take_screenshot" and self.browser_on_local_url:
            if self.visual_deliverable_count() > 0:
                shot_sha = extract_browser_screenshot_sha256(
                    result,
                    screenshot_target=screenshot_target,
                    arguments=arguments,
                    workspace_dir=workspace_dir,
                )
                if shot_sha is not None:
                    capture_key = browser_screenshot_capture_key(arguments)
                    if shot_sha == self.last_local_screenshot_sha256:
                        self.local_screenshot_same_hash_streak += 1
                        if (
                            self.local_screenshot_same_hash_streak
                            >= LOCAL_SCREENSHOT_STALE_HASH_LIMIT
                        ):
                            self.local_screenshot_stagnated = True
                            self.stagnated_local_screenshot_capture_keys.add(
                                capture_key
                            )
                    else:
                        self.last_local_screenshot_sha256 = shot_sha
                        self.local_screenshot_same_hash_streak = 1
                        self.local_screenshot_stagnated = False
                        self.stagnated_local_screenshot_capture_keys.clear()
                        self.local_screenshot_recovery_probes = 0
                        self.local_screenshot_interaction_probes = 0
            self._mark_deliverables_verified(
                tool_name, arguments, workspace_dir=workspace_dir
            )
            return

        if tool_name == "inspect_images":
            if prepared_inspect_targets is not None:
                non_input_paths = prepared_inspect_targets.non_input_paths
                precomputed_fps = prepared_inspect_targets.fingerprints
            else:
                non_input_paths = extract_non_input_inspect_paths(
                    arguments,
                    workspace_dir=workspace_dir,
                    known_input_paths=self.known_input_paths,
                    input_file_signatures=self.input_file_signatures,
                    preexisting_images=self.preexisting_images,
                    generated_paths=self.generated_paths,
                    run_started_ns=self.run_started_ns,
                )
                precomputed_fps = {}
            if non_input_paths:
                if self.visual_deliverable_count() > 0:
                    self.post_deliverable_qa_calls += 1
                    inspected_by_path, ordered_inspected = (
                        extract_inspected_image_fingerprints(
                            result,
                            execution_result,
                            workspace_dir=workspace_dir,
                        )
                    )
                    raw_paths = arguments.get("image_paths") or arguments.get("paths")
                    raw_count = (
                        sum(
                            1
                            for item in raw_paths
                            if isinstance(item, str) and item.strip()
                        )
                        if isinstance(raw_paths, list)
                        else 0
                    )
                    positional_ok = (
                        len(ordered_inspected) == len(non_input_paths) == raw_count
                    )
                    resolved_ws = (
                        Path(workspace_dir).expanduser().resolve(strict=False)
                        if workspace_dir
                        else None
                    )
                    charged_keys: list[tuple[str, str]] = []
                    seen_fingerprints: set[str] = set()
                    for idx, norm_path in enumerate(non_input_paths):
                        norm_key = os.path.normcase(norm_path)
                        fingerprint = inspected_by_path.get(norm_key)
                        if fingerprint is None and positional_ok:
                            fingerprint = ordered_inspected[idx]
                        if fingerprint is None:
                            fingerprint = precomputed_fps.get(norm_key)
                        if (
                            fingerprint is None
                            and prepared_inspect_targets is None
                            and (
                                resolved_ws is None
                                or validate_path_in_workspace(
                                    Path(norm_path), resolved_ws
                                )
                                is None
                            )
                        ):
                            fingerprint = image_content_fingerprint(Path(norm_path))
                        if fingerprint is None:
                            continue
                        key = (norm_key, fingerprint)
                        self.inspect_path_hash_counts[key] = (
                            self.inspect_path_hash_counts.get(key, 0) + 1
                        )
                        charged_keys.append(key)
                        seen_fingerprints.add(fingerprint)
                    for fingerprint in seen_fingerprints:
                        self.inspect_hash_call_counts[fingerprint] = (
                            self.inspect_hash_call_counts.get(fingerprint, 0) + 1
                        )
                    raw_out = getattr(result, "raw_output", None)
                    if (
                        isinstance(call_id, str)
                        and call_id
                        and charged_keys
                        and isinstance(raw_out, Mapping)
                        and raw_out.get("type") == "image_inspection_native"
                        and bool(getattr(result, "image_context_eligible", True))
                    ):
                        self._pending_native_inspect_calls[call_id] = (
                            _PendingNativeInspectCall(
                                pending_keys=charged_keys,
                                charged_global_hashes=set(seen_fingerprints),
                                counted_qa_call=True,
                            )
                        )
                self._mark_deliverables_verified(
                    tool_name, arguments, workspace_dir=workspace_dir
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
            if self.visual_deliverable_count() > 0:
                self.post_deliverable_browser_qa_calls += 1
            self._mark_deliverables_verified(
                tool_name, arguments, workspace_dir=workspace_dir
            )
            return

        if tool_name in {"bash", "execute_code"}:
            code_or_cmd = str(
                arguments.get("command") or arguments.get("code") or ""
            ).casefold()
            if any(snippet in code_or_cmd for snippet in _RENDER_CHECK_SNIPPETS):
                self._mark_deliverables_verified(
                    tool_name, arguments, workspace_dir=workspace_dir
                )
