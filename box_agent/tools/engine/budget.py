"""Tool-call budgets owned by one engine run."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
import logging
from pathlib import Path
import time
from typing import Any

from ...loop_guards import (
    SEARCH_FILES_TOOL_NAME,
    delegated_tool_call_budget_message,
    search_files_empty_result_message,
    tool_call_budget_message,
    total_tool_call_budget_message,
)
from .convergence import (
    BLOCKED_DOMAIN_CONSECUTIVE_LIMIT,
    DELIVERABLE_REPAIR_ROUND_LIMIT,
    LOCAL_PAGE_SCREENSHOT_HARD_LIMIT,
    LOCAL_PAGE_SCREENSHOT_SOFT_LIMIT,
    PER_IMAGE_INSPECT_LIMIT,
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
    local_browser_page_key,
    local_page_screenshot_budget_message,
    local_page_screenshot_guidance,
    match_verified_deliverables,
    per_image_inspect_budget_message,
    post_deliverable_qa_limits,
    snapshot_preexisting_workspace_images,
    visual_qa_budget_message,
)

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
    inspect_path_counts: dict[str, int] = field(default_factory=dict)
    local_page_screenshot_counts: dict[str, int] = field(default_factory=dict)
    local_page_screenshot_notified: set[str] = field(default_factory=set)
    pending_local_page_guidance: list[str] = field(default_factory=list)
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

    def screenshot_budget_error(self, url: str | None) -> str | None:
        page_key = local_browser_page_key(url)
        if page_key and self.local_page_screenshot_counts.get(page_key, 0) >= LOCAL_PAGE_SCREENSHOT_HARD_LIMIT:
            return local_page_screenshot_budget_message(page_key, LOCAL_PAGE_SCREENSHOT_HARD_LIMIT)
        return None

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

    def reserve(
        self,
        tool_name: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        workspace_dir: str | None = None,
    ) -> tuple[bool, str | None]:
        """Reserve one direct tool call without changing counters on rejection."""
        self._ensure_workspace_baseline(workspace_dir)
        visual_count = self.visual_deliverable_count()
        if visual_count > 0:
            if tool_name == "managed_browser_take_screenshot" and self.browser_on_local_url:
                error = self.screenshot_budget_error(self.last_local_browser_url)
                if error:
                    return False, error
            elif tool_name == "inspect_images" and arguments is not None:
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
                    for norm_path in non_input_paths:
                        if self.inspect_path_counts.get(norm_path, 0) >= PER_IMAGE_INSPECT_LIMIT:
                            return False, per_image_inspect_budget_message(
                                deliverable_display_name(norm_path, workspace_dir),
                                PER_IMAGE_INSPECT_LIMIT,
                            )
                    _, hard_qa_limit = post_deliverable_qa_limits(visual_count)
                    if self.post_deliverable_qa_calls >= hard_qa_limit:
                        return False, visual_qa_budget_message(hard_qa_limit)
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

        for gen_path in extract_tool_generated_paths(
            tool_name, arguments, result, workspace_dir=workspace_dir
        ):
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
            self.record_generated_path(target)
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

        if self.visual_deliverable_count() == 0 and tool_name == "inspect_images":
            raw_paths = arguments.get("image_paths") or arguments.get("paths")
            if isinstance(raw_paths, list):
                resolved_ws = (
                    Path(workspace_dir).expanduser().resolve(strict=False)
                    if workspace_dir
                    else None
                )
                for item in raw_paths:
                    if isinstance(item, str) and item.strip():
                        cand = Path(item.strip()).expanduser()
                        if not cand.is_absolute() and resolved_ws is not None:
                            cand = resolved_ws / cand
                        self._record_input_path(str(cand.resolve(strict=False)))

        if not self.deliverable_verified_since_write:
            return

        if tool_name == "managed_browser_take_screenshot" and self.browser_on_local_url:
            if self.visual_deliverable_count() > 0:
                page_key = local_browser_page_key(self.last_local_browser_url)
                if page_key is not None:
                    count = self.local_page_screenshot_counts.get(page_key, 0) + 1
                    self.local_page_screenshot_counts[page_key] = count
                    if (
                        count >= LOCAL_PAGE_SCREENSHOT_SOFT_LIMIT
                        and page_key not in self.local_page_screenshot_notified
                    ):
                        self.local_page_screenshot_notified.add(page_key)
                        self.pending_local_page_guidance.append(
                            local_page_screenshot_guidance(
                                page_key,
                                count,
                                LOCAL_PAGE_SCREENSHOT_SOFT_LIMIT,
                                has_publish_artifact=self.has_publish_artifact,
                            )
                        )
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
                if self.visual_deliverable_count() > 0:
                    self.post_deliverable_qa_calls += 1
                    for norm_path in non_input_paths:
                        self.inspect_path_counts[norm_path] = (
                            self.inspect_path_counts.get(norm_path, 0) + 1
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
