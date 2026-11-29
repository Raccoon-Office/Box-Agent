"""Tool-call budgets owned by one engine run."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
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
    blocked_external_domain_guidance,
    deliverable_display_name,
    deliverable_repair_convergence_guidance,
    deliverable_target_path,
    extract_blocked_external_domain,
    extract_qa_target_hints,
    is_hard_capped_visual_qa_tool,
    is_local_url,
    is_post_deliverable_qa_call,
    is_visual_deliverable_path,
    match_verified_deliverables,
    post_deliverable_qa_limits,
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
    visual_qa_guidance_injected: bool = False
    blocked_domain_counts: dict[str, int] = field(default_factory=dict)
    blocked_domain_notified: set[str] = field(default_factory=set)
    pending_blocked_domain_guidance: list[str] = field(default_factory=list)

    def visual_deliverable_count(self) -> int:
        return sum(
            1
            for path in self.deliverable_verified_since_write
            if is_visual_deliverable_path(path)
        )

    def reserve(
        self,
        tool_name: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        workspace_dir: str | None = None,
    ) -> tuple[bool, str | None]:
        """Reserve one direct tool call without changing counters on rejection."""
        visual_count = self.visual_deliverable_count()
        if visual_count > 0 and is_hard_capped_visual_qa_tool(
            tool_name,
            arguments,
            browser_on_local_url=self.browser_on_local_url,
            workspace_dir=workspace_dir,
        ):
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

        if not self.deliverable_verified_since_write or not bool(
            getattr(result, "success", False)
        ):
            return

        if is_post_deliverable_qa_call(
            tool_name,
            arguments,
            browser_on_local_url=self.browser_on_local_url,
            workspace_dir=workspace_dir,
        ):
            if self.visual_deliverable_count() > 0:
                self.post_deliverable_qa_calls += 1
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
