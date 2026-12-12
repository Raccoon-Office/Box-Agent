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
from .delivery_review import DeliveryReview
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
    deliverable_signatures: dict[str, tuple[int, int]] = field(default_factory=dict)
    html_script_revisions: dict[str, int] = field(default_factory=dict)
    last_motion_previews: frozenset[str] = frozenset()
    motion_preview_rounds: int = 0
    deliverable_convergence_notified: set[str] = field(default_factory=set)
    pending_deliverable_guidance: list[str] = field(default_factory=list)
    review: DeliveryReview = field(default_factory=DeliveryReview)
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
            if target is not None and is_visual_deliverable_path(target):
                self._record_deliverable_write(target, workspace_dir, signature)

    def observe_html_revisions(
        self, before: Mapping[Path, tuple[int, int]], after: Mapping[Path, tuple[int, int]] | None,
        *, workspace_dir: str,
    ) -> bool:
        """Invalidate stale QA even when an editing script prints only 'ok'.

        Only revisit known pages. Snapshots alone must not discover or publish
        a new deliverable, or count edits as independent verification.
        """
        changed = False
        for target in self.deliverable_signatures:
            if not target.lower().endswith((".html", ".htm")):
                continue
            path = Path(target)
            if path not in before:
                continue
            # A script can save a file and then fail its own check. Failed
            # commands have no discovery snapshot. Stat only tracked pages.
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
            count = self.html_script_revisions.get(target, 0) + 1
            self.html_script_revisions[target] = count
            if count >= DELIVERABLE_REPAIR_ROUND_LIMIT and target not in self.deliverable_convergence_notified:
                self.deliverable_convergence_notified.add(target)
                self.pending_deliverable_guidance.append(
                    f"网页 `{deliverable_display_name(target, workspace_dir)}` 已多次改写。"
                    "保留可运行版本，停止非必要微调。用最终目录重新加载，核对 pageerror、"
                    "本地资源和关键控件前后的实际画面。检查脚本打印错误但退出码为零也算失败。"
                    "动画要连续播放并核对运动轨迹，排除跳变、越界。"
                    "若仍报错，先还原最近可运行版本或简化出错部分。"
                    "按用户要求的最终文件名交付并重新打开核对，预览文件不能代替成品。"
                )
            elif count == 2 * DELIVERABLE_REPAIR_ROUND_LIMIT and path in self.review.notified:
                self.pending_deliverable_guidance.append(
                    "交互动画已反复修改。对比最近两次实播的跳变位置和越界帧数。"
                    "若同一故障没有改善，保留可运行稿，停止在原分段函数上叠加补丁。"
                    "用一条 SVG 路径的 getPointAtLength 或等价的连续插值简化运动。"
                    "先拖动到故障点前后核对坐标，确认改善后再完整实播。"
                    "控件单位和轨迹已符合要求时，直接交付，不再调整无关样式。"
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
        if target.lower().endswith((".html", ".htm")) and target not in self.deliverable_verified_since_write:
            self.review.pending.add(Path(target))
        self.last_touched_deliverable = target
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
        allow_render_check: bool = True,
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
            self._record_deliverable_write(target, workspace_dir)
            return

        if self.review.page_error and tool_name in {"bash", "execute_code"}:
            page = str(self.review.page_error)
            if page in self.deliverable_verified_since_write:
                self.deliverable_verified_since_write[page] = False
            return
        if not bool(getattr(result, "success", False)):
            return

        if not self.deliverable_verified_since_write:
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
                if self.motion_preview_rounds <= DELIVERABLE_REPAIR_ROUND_LIMIT and any(
                    p.suffix.lower() in {".htm", ".html"} for p in self.review.notified
                ):
                    previews = frozenset(non_input_paths)
                    # Require the same core set across rounds. One shared reference
                    # or a rolling sequence of different scenes is not a repeat.
                    shared = previews & self.last_motion_previews
                    repeated = previews == self.last_motion_previews or (
                        len(shared) >= 2 and 2 * len(shared) > max(len(previews), len(self.last_motion_previews))
                    )
                    self.motion_preview_rounds = self.motion_preview_rounds + 1 if repeated else 1
                    self.last_motion_previews = shared if repeated else previews
                    if self.motion_preview_rounds > DELIVERABLE_REPAIR_ROUND_LIMIT:
                        self.pending_deliverable_guidance.append(
                            "已反复查看同一组预览。若在调整同一动画，用实际坐标确认遮挡和裁切，"
                            "仅修复影响阅读或操作的问题。把通过检查的版本放到用户指定位置，"
                            "从该位置复验播放和控件，避免继续生成编号副本。"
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

        if tool_name in {"bash", "execute_code"} and allow_render_check:
            code_or_cmd = str(
                arguments.get("command") or arguments.get("code") or ""
            ).casefold()
            if any(snippet in code_or_cmd for snippet in _RENDER_CHECK_SNIPPETS):
                self._mark_deliverables_verified(
                    tool_name, arguments, workspace_dir=workspace_dir,
                    allow_fallback=False,
                )
