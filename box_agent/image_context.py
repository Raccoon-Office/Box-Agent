"""Session-owned image occurrences and request-only multimodal projections.

Images never become Message content in durable history. The store owns exact
bytes, the SessionLog owns recovery, and this controller owns retention only.
"""

from __future__ import annotations

from collections.abc import Mapping
from copy import copy, deepcopy
from dataclasses import dataclass, replace
import hashlib
import inspect
import os
from pathlib import Path
import re
import stat
import weakref
from tempfile import TemporaryDirectory
from typing import Any, Callable
from uuid import uuid4

from .config import ImageContextConfig
from .image_store import SessionImageStore
from .llm.capabilities import image_input_support
from .schema import Message


@dataclass(frozen=True)
class ImageProjection:
    messages: list[Message]
    manifest: dict[str, Any]
    input_tokens: int = 0
    blocked_reason: str | None = None
    notices: tuple[str, ...] = ()
    on_committed: Callable[[], None] | None = None


class ImageContext:
    def __init__(
        self, session_log: Any = None, config: ImageContextConfig | None = None,
        *, restore: bool = True, pin_small_turn_uploads: bool = False,
    ):
        self.session_log = session_log
        self.config = config or ImageContextConfig()
        self.pin_small_turn_uploads = pin_small_turn_uploads
        self._temporary = None
        path = getattr(session_log, "path", None)
        if isinstance(path, (str, Path)):
            directory = Path(path).parent / "images"
        else:
            # SDK sessions without a durable Store still have the same policy.
            self._temporary = TemporaryDirectory(prefix="box-agent-images-")
            directory = Path(self._temporary.name) / "images"
        self.store = SessionImageStore(directory)
        self.images: list[dict[str, Any]] = []
        self.model_round = 0
        self._selected: list[str] = []
        self._notice_ids: list[str] = []
        self._notices: dict[str, str] = {}
        self._live_source_paths: dict[str, str] = {}
        self._live_source_messages: dict[str, weakref.ReferenceType[Message]] = {}
        self._turn_compaction_baselines: dict[
            int | str, tuple[tuple[str, str, str], ...]
        ] = {}
        header = getattr(session_log, "header", None)
        raw_cwd = header.get("cwd") if isinstance(header, Mapping) else None
        self._workspace_cwd: str | None = (
            str(Path(raw_cwd).resolve(strict=False))
            if isinstance(raw_cwd, str) and raw_cwd.strip()
            else None
        )
        replay = getattr(session_log, "replay", None)
        if restore and callable(replay):
            projection = replay()
            self.model_round = getattr(projection, "model_round", 0)
            self.add_references(getattr(projection, "images", []))

    def add_references(self, refs: list[dict[str, Any]]) -> None:
        """Adopt trusted session occurrences, including pending omission notices."""
        for ref in deepcopy(refs):
            self.images.append(ref)
            if (
                ref.get("evicted")
                and not ref.get("delivered")
                and not ref.get("noticeDelivered")
                and ref.get("evictionReason") != "superseded_by_newer_inspection"
            ):
                self._notices[ref["imageId"]] = self._notice(ref, ref.get("evictionReason", "unavailable"))
        # Branch messages may be edited into a different order. Restore the
        # imported prefix's original occurrence order before newer local images.
        prefix_end = next((index for index, ref in enumerate(self.images)
                           if type(ref.get("sourceImageOrder")) is not int), len(self.images))
        self.images[:prefix_end] = sorted(self.images[:prefix_end], key=lambda ref: ref["sourceImageOrder"])

    def reset(self) -> None:
        self.images.clear()
        self._selected.clear()
        self._notice_ids.clear()
        self._notices.clear()
        self._live_source_paths.clear()
        self._live_source_messages.clear()
        self._turn_compaction_baselines.clear()

    def register(self, message: Message, blocks: list[dict[str, Any]], *,
                 source: str, eligible: bool = True) -> list[dict[str, Any]]:
        """Snapshot images before associating references with the original event.

        A failed snapshot becomes explicit text and an unavailable occurrence;
        it must never cause a tool's already completed action to run again.
        """
        refs = []
        message_id = uuid4().hex
        for block in blocks:
            if not isinstance(block, dict) or block.get("type") != "input_image":
                continue
            image_id = uuid4().hex
            try:
                ref = self.store.persist_block(block)
            except (OSError, ValueError):
                ref = None
            failed = ref is None
            ref = ref or {}
            ref.update(imageId=image_id, source=source, createdRound=self.model_round + 1,
                       messageId=message_id, eligible=eligible,
                       active=eligible and not failed, evicted=failed, delivered=False)
            ref["imageIndex"] = len(refs) + 1
            if isinstance(block.get("source_label"), str):
                ref["sourceLabel"] = block["source_label"]
            if isinstance(block.get("source_file_sha256"), str) and block["source_file_sha256"]:
                ref["sourceFileSha256"] = block["source_file_sha256"]
            if isinstance(block.get("source_path"), str) and block["source_path"]:
                self._live_source_paths[image_id] = os.path.normcase(
                    str(Path(block["source_path"]).resolve(strict=False))
                )
            if message.tool_call_id:
                ref["toolCallId"] = message.tool_call_id
            if message.name:
                ref["toolName"] = message.name
            if failed:
                ref["evictionReason"] = "persistence_failed"
                if message.input_facts is not None:
                    raise ValueError("INPUT_IMAGE_PERSISTENCE_FAILED")
                notice = self._notice(ref, "persistence_failed")
                message.content = f"{message.content or ''}\n{notice}"
            refs.append(ref)
        if refs:
            queue = getattr(self.session_log, "queue_message_images", None)
            if self.session_log is not None and not callable(queue):
                if message.input_facts is not None:
                    raise ValueError("INPUT_IMAGE_METADATA_UNSUPPORTED")
                # A custom Store without metadata support cannot satisfy the
                # durability contract. Keep its ordinary text history usable.
                for ref in refs:
                    ref.update(active=False, evicted=True, evictionReason="image_metadata_unsupported")
                    message.content = f"{message.content or ''}\n{self._notice(ref, 'image_metadata_unsupported')}"
            elif callable(queue):
                queue(message, refs)
            self.add_references(refs)
            if source == "image_inspect":
                for ref in refs:
                    self._live_source_messages[ref["imageId"]] = weakref.ref(message)
        return refs

    @staticmethod
    def _notice(ref: dict[str, Any], reason: str) -> str:
        return (f"[Image {ref['imageId']} ({ref.get('source', 'unknown')}) was not delivered "
                f"to the model: {reason}. Do not assume its contents were seen.]")

    def _resolve_inspect_source_path(self, ref: dict[str, Any]) -> Path | None:
        if ref.get("source") != "image_inspect":
            return None
        live = self._live_source_paths.get(ref.get("imageId", ""))
        if live:
            return Path(live).resolve(strict=False)
        label = ref.get("sourceLabel")
        if not isinstance(label, str) or not self._workspace_cwd:
            return None
        matched = re.match(r"^Image\s+\d+:\s+(.+)$", label.strip())
        if not matched:
            return None
        raw_rel = matched.group(1).strip()
        rel = Path(raw_rel)
        if rel.is_absolute() or ".." in rel.parts:
            return None
        ws_root = Path(self._workspace_cwd).resolve(strict=False)
        candidate = (ws_root / rel).resolve(strict=False)
        if not candidate.is_relative_to(ws_root):
            return None
        return candidate

    def _inspect_target_key(self, ref: dict[str, Any]) -> str | None:
        if ref.get("source") != "image_inspect":
            return None
        resolved = self._resolve_inspect_source_path(ref)
        if resolved is not None:
            return os.path.normcase(str(resolved))
        label = ref.get("sourceLabel")
        if isinstance(label, str):
            matched = re.match(r"^Image\s+\d+:\s+(.+)$", label.strip())
            if matched:
                return os.path.normcase(os.path.normpath(matched.group(1).strip()))
        return None

    def _source_file_was_modified(self, ref: dict[str, Any]) -> bool:
        if (
            ref.get("source") != "image_inspect"
            or ref.get("toolName") == "read_video"
            or not ref.get("delivered")
        ):
            return False
        expected_sha = ref.get("sourceFileSha256")
        path = self._resolve_inspect_source_path(ref)
        if path is None or not isinstance(expected_sha, str) or not expected_sha:
            return False
        try:
            st = path.stat()
        except FileNotFoundError:
            # Scratch/extracted frames (e.g. video frames) may be cleaned up after
            # SessionImageStore archives them; only in-place file rewrites are stale.
            return False
        except OSError:
            return False
        if not stat.S_ISREG(st.st_mode) or st.st_size > 20 * 1024 * 1024:
            return True
        try:
            digest = hashlib.sha256()
            with path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
            actual_sha = digest.hexdigest()
            return actual_sha != expected_sha
        except OSError:
            return False

    @staticmethod
    def _is_turn_start_user_message(message: Message) -> bool:
        if message.role != "user" or message.source != "user":
            return False
        if (
            isinstance(message.input_facts, Mapping)
            and message.input_facts.get("kind") == "user_supplement"
        ):
            return False
        if isinstance(message.content, str) and message.content.startswith(
            "The user sent the following message while the current task was already running.\n"
        ):
            return False
        return True

    def preview(self, messages: list[Message], **options: Any) -> ImageProjection:
        """Prepare against isolated retention state until the request is accepted."""
        staged = copy(self)
        staged.session_log = None
        staged.images = deepcopy(self.images)
        staged._notices = dict(self._notices)
        staged._live_source_paths = dict(self._live_source_paths)
        staged._live_source_messages = dict(self._live_source_messages)
        staged._turn_compaction_baselines = dict(self._turn_compaction_baselines)
        projection = staged.prepare(messages, **options)

        def commit() -> None:
            self.images[:] = staged.images
            self._notices = staged._notices
            self._selected = staged._selected
            self._notice_ids = staged._notice_ids
            self._turn_compaction_baselines = staged._turn_compaction_baselines

        return replace(projection, on_committed=commit)

    @staticmethod
    def _inspection_boundaries(
        messages: list[Message],
    ) -> tuple[dict[int, int], dict[str, int | None], dict[int, int]]:
        from .kernel.tool_messages import InvalidToolHistory, tool_message_groups

        sequences: dict[int, int] = {}
        calls: dict[str, int | None] = {}
        identities: dict[int, int] = {}
        try:
            for group in tool_message_groups(messages):
                for index in group:
                    message = messages[index]
                    if message.role in {"user", "tool"}:
                        identities[id(message)] = group.stop
                        if type(message._surface_seq) is int:
                            sequences[message._surface_seq] = group.stop
                    if message.role == "tool" and message.tool_call_id:
                        call_id = message.tool_call_id
                        calls[call_id] = None if call_id in calls else group.stop
        except InvalidToolHistory:
            # Legacy or edited history may omit the source result. Keep its
            # snapshot as historical context without splitting an open batch.
            return {}, {}, {}
        return sequences, calls, identities

    def prepare(self, messages: list[Message], *, llm: Any = None, tools: Any = None,
                thinking_enabled: bool = False, purpose: str = "main") -> ImageProjection:
        from .kernel.context_engine import _fallback_context_estimate, _is_summary_marker

        request_round = self.model_round + 1
        evicted: list[dict[str, Any]] = []

        def evict(ref: dict[str, Any], reason: str, *, suppress_notice: bool = False) -> None:
            ref.update(active=False, evicted=True, evictionReason=reason)
            if suppress_notice:
                ref["noticeDelivered"] = True
            evicted.append({"imageId": ref["imageId"], "reason": reason,
                            "neverDelivered": not ref.get("delivered", False)})
            if not ref.get("delivered", False) and not suppress_notice:
                self._notices[ref["imageId"]] = self._notice(ref, reason)

        def _is_compaction_marker(msg: Message) -> bool:
            return msg.source == "runtime" and (
                _is_summary_marker(msg)
                or msg.compaction_node == "fallback_head"
                or msg.runtime_kind == "compaction_notice"
            )

        compacted = any(_is_compaction_marker(m) for m in messages)
        visible_uploads = {ref.get("imageId") for m in messages if m.input_facts
                           for ref in m.input_facts.get("images", ())}
        pinned_turn_uploads: set[str] = set()
        if self.pin_small_turn_uploads:
            turn_start_idx = next(
                (
                    idx
                    for idx in range(len(messages) - 1, -1, -1)
                    if self._is_turn_start_user_message(messages[idx])
                ),
                None,
            )
            if turn_start_idx is not None:
                turn_start_msg = messages[turn_start_idx]
                turn_start_seq = turn_start_msg._surface_seq
                turn_imgs: list[dict[str, Any]] = []
                for msg in messages[turn_start_idx:]:
                    if msg.role == "user" and isinstance(msg.input_facts, Mapping):
                        for item in msg.input_facts.get("images", ()):
                            if isinstance(item, dict) and isinstance(item.get("imageId"), str):
                                turn_imgs.append(item)
                if (
                    0 < len(turn_imgs) <= 2
                    and sum(int(item.get("base64Bytes", 0) or 0) for item in turn_imgs) <= 2 * 1024 * 1024
                ):
                    anchor_key: int | str = (
                        turn_start_seq
                        if turn_start_seq is not None
                        else turn_imgs[0]["imageId"]
                    )
                    pre_markers = tuple(
                        (m.compaction_node or "", m.runtime_kind or "", str(m.content))
                        for m in messages[:turn_start_idx]
                        if _is_compaction_marker(m)
                    )
                    if purpose == "main" and anchor_key not in self._turn_compaction_baselines:
                        self._turn_compaction_baselines[anchor_key] = pre_markers
                    baseline_markers = self._turn_compaction_baselines.get(
                        anchor_key, pre_markers
                    )
                    seq_compacted = (
                        turn_start_seq is not None
                        and any(
                            _is_compaction_marker(m)
                            and m._surface_seq is not None
                            and m._surface_seq > turn_start_seq
                            for m in messages
                        )
                    )
                    post_turn_compacted = any(
                        _is_compaction_marker(m) for m in messages[turn_start_idx + 1:]
                    )
                    current_turn_compacted = (
                        post_turn_compacted
                        or seq_compacted
                        or pre_markers != baseline_markers
                    )
                    if not current_turn_compacted:
                        pinned_turn_uploads = {item["imageId"] for item in turn_imgs}

        latest_inspect_entry: dict[str, tuple[int, int, str]] = {}
        for idx, ref in enumerate(self.images):
            if not ref.get("active", True) or not ref.get("eligible", True) or ref.get("evicted"):
                continue
            target_key = self._inspect_target_key(ref)
            if target_key is not None:
                rank = (ref.get("createdRound", request_round), idx)
                prev = latest_inspect_entry.get(target_key)
                if prev is None or rank >= (prev[0], prev[1]):
                    latest_inspect_entry[target_key] = (rank[0], rank[1], ref["imageId"])

        candidates = []
        for ref in self.images:
            if not ref.get("active", True) or not ref.get("eligible", True) or ref.get("evicted"):
                continue
            if compacted and ref.get("source") == "user_upload" and ref["imageId"] not in visible_uploads:
                continue
            target_key = self._inspect_target_key(ref)
            if (
                target_key is not None
                and latest_inspect_entry.get(target_key, (0, 0, ""))[2] != ref["imageId"]
            ):
                evict(ref, "superseded_by_newer_inspection", suppress_notice=True)
                continue
            if request_round > ref.get("createdRound", request_round) and self._source_file_was_modified(ref):
                evict(ref, "source_file_modified")
                continue
            if (
                ref["imageId"] not in pinned_turn_uploads
                and request_round - ref.get("createdRound", request_round) >= self.config.keep_rounds
            ):
                evict(ref, "round_limit")
            else:
                candidates.append(ref)
        # Edited continuations may reorder messages. Image age still follows
        # its original inference round; equal-round occurrences remain stable.
        candidates.sort(key=lambda ref: ref.get("createdRound", request_round))
        total = sum(ref.get("base64Bytes", 0) for ref in candidates)
        while candidates and total > self.config.max_encoded_bytes:
            ref = candidates.pop(0)
            total -= ref.get("base64Bytes", 0)
            evict(ref, "encoded_byte_budget")

        hydrated = []
        excluded: list[dict[str, Any]] = []
        # A separate text-only summary model must not retire images that are
        # still usable by the main model. Its summary simply omits the pixels.
        image_support = image_input_support(llm)
        skip_images = purpose == "summary" and image_support is not True
        for ref in candidates:
            if skip_images:
                excluded.append({"imageId": ref["imageId"], "reason": "summary_model_without_vision"})
                continue
            if image_support is not True:
                evict(ref, "model_does_not_support_images" if image_support is False
                      else "model_image_support_unknown")
                continue
            try:
                block = self.store.load_block(ref)
            except (OSError, ValueError):
                evict(ref, "missing_or_corrupt_file")
                continue
            for key in ("width", "height", "base64Bytes", "source_bytes"):
                ref[key] = block[key]
            block["preserve_image_bytes"] = True
            hydrated.append((ref, block))
        # Legacy structured references may have omitted encoded sizes. Count
        # the hydrated bytes too before they can enter any actual request.
        total = sum(block["base64Bytes"] for _, block in hydrated)
        while hydrated and total > self.config.max_encoded_bytes:
            ref, block = hydrated.pop(0)
            total -= block["base64Bytes"]
            evict(ref, "encoded_byte_budget")

        sequence_boundaries, call_boundaries, message_boundaries = self._inspection_boundaries(messages) if any(
            ref.get("source") == "image_inspect" for ref, _ in hydrated
        ) else ({}, {}, {})
        historical_prefix = next((index for index, message in enumerate(messages)
                                  if message.role != "system"), len(messages))

        def overlays() -> dict[int, Message]:
            linked = {block["imageId"] for message in messages if isinstance(message.content, list)
                      for block in message.content if block.get("type") == "input_image_reference"}
            positions: dict[int, list[dict[str, Any]]] = {}
            if self._notices:
                positions[len(messages)] = [{"type": "text", "text": "\n".join(self._notices.values())}]
            for ref, block in hydrated:
                if ref["imageId"] in linked:
                    continue
                position = len(messages)
                label = (f"Image {ref['imageId']} | source={ref.get('source', 'unknown')} | "
                         f"toolCallId={ref.get('toolCallId', '-')} | "
                         f"index={ref.get('imageIndex', '?')} | "
                         f"size={ref.get('width', '?')}x{ref.get('height', '?')}")
                if ref.get("sourceLabel"):
                    label += f" | {ref['sourceLabel']}"
                if ref.get("source") == "image_inspect":
                    source_ref = self._live_source_messages.get(ref["imageId"])
                    source_message = source_ref() if source_ref is not None else None
                    # Registration precedes the log commit that assigns the
                    # event sequence. Retain that identity for later copies too.
                    if source_message is not None and type(source_message._surface_seq) is int:
                        ref["messageSeq"] = source_message._surface_seq
                    sequence = ref.get("messageSeq")
                    position = sequence_boundaries.get(sequence) if type(sequence) is int else None
                    if position is None and source_message is not None:
                        position = message_boundaries.get(id(source_message))
                    call_id = ref.get("toolCallId")
                    # Reused IDs must not reattach a known, missing source to
                    # a different step. Only legacy refs may fall back to IDs.
                    if (position is None and source_ref is None and type(sequence) is not int
                            and isinstance(call_id, str)):
                        position = call_boundaries.get(call_id)
                    if position is None:
                        position = historical_prefix
                    # Stable from first delivery onward: a later round must not
                    # relabel the same bytes and invalidate the retained prefix.
                    label += " | status=historical_snapshot (captured at its original tool step; not a new user request)"
                positions.setdefault(position, []).extend(({"type": "text", "text": label}, block))
            return {position: Message(role="user", source="runtime", content=blocks, trace_redact_content=True)
                    for position, blocks in positions.items()}

        preflight = getattr(llm, "preflight_image_request", None)
        metrics = None
        blocked = None
        while True:
            image_messages = overlays()
            available_images = {ref["imageId"]: block for ref, block in hydrated}
            rendered_images = set()
            provider_messages = []
            for index, message in enumerate(messages):
                if index in image_messages:
                    provider_messages.append(image_messages[index])
                if isinstance(message.content, list):
                    blocks = []
                    for block in message.content:
                        if block.get("type") == "input_image_reference":
                            image = available_images.get(block["imageId"])
                            if block["imageId"] in rendered_images:
                                blocks.append({"type": "text", "text": f"[Image {block['imageId']} already attached above]"})
                            else:
                                blocks.append(image or {"type": "text", "text": f"[Image {block['imageId']} unavailable for this request]"})
                                rendered_images.add(block["imageId"])
                        else:
                            blocks.append(block)
                    message = message.model_copy(update={"content": blocks, "trace_redact_content": True})
                provider_messages.append(message)
            if len(messages) in image_messages:
                provider_messages.append(image_messages[len(messages)])
            if not callable(preflight) or inspect.iscoroutinefunction(preflight):
                break
            metrics = preflight(provider_messages, tools, thinking_enabled=thinking_enabled)
            if not isinstance(metrics, dict):
                if inspect.iscoroutine(metrics):
                    metrics.close()
                metrics = None
                break
            if metrics.get("fits", True):
                break
            if not hydrated:
                blocked = "The complete model request exceeds the provider body-size limit after all images were removed."
                break
            ref, _ = hydrated.pop(0)
            if purpose == "summary":
                excluded.append({"imageId": ref["imageId"], "reason": "provider_body_limit"})
            else:
                evict(ref, "provider_body_limit")

        selected = [{key: ref[key] for key in (
            "imageId", "contentRef", "sha256", "media_type", "width", "height", "base64Bytes",
        ) if key in ref} for ref, _ in hydrated]
        manifest = {"phase": "prepared", "purpose": purpose, "requestRound": request_round,
                    "selected": selected, "encodedBytes": sum(item["base64Bytes"] for item in selected),
                    "evicted": evicted, "excluded": excluded}
        if metrics is not None:
            manifest["requestSize"] = metrics
        if self._notices:
            manifest["notices"] = list(self._notices.values())
            manifest["noticeImageIds"] = list(self._notices)
        # Persist eviction decisions even when token compaction, cancellation,
        # or a local preflight failure prevents a subsequent provider request.
        if evicted and self.session_log is not None:
            self.session_log.append("request/context", {"imageContext": manifest})
            self.session_log.flush()
        if purpose == "main":
            self._selected = [item["imageId"] for item in selected]
            self._notice_ids = list(self._notices)
        accounting_messages = list(image_messages.values())
        inline_images = [block for ref, block in hydrated if ref["imageId"] in rendered_images]
        if inline_images:
            accounting_messages.append(Message(role="user", content=inline_images))
        image_tokens = (_fallback_context_estimate(accounting_messages, {}) if accounting_messages else 0)
        return ImageProjection(provider_messages, manifest, image_tokens,
                               blocked, tuple(self._notices.values()))

    def mark_response(self, message: Message) -> None:
        """Called only alongside an accepted assistant message commit."""
        next_round = self.model_round + 1
        mark = getattr(self.session_log, "mark_model_response", None)
        if callable(mark):
            mark(message, next_round)
        self.model_round = next_round
        for ref in self.images:
            if ref["imageId"] in self._selected:
                ref["delivered"] = True
            if ref["imageId"] in self._notice_ids:
                ref["noticeDelivered"] = True
        self._notices.clear()
