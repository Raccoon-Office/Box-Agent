"""Session-owned image occurrences and request-only multimodal projections.

Images never become Message content in durable history. The store owns exact
bytes, the SessionLog owns recovery, and this controller owns retention only.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from copy import copy, deepcopy
from dataclasses import dataclass, field, replace
import hashlib
import inspect
import os
from pathlib import Path
import re
import stat
from tempfile import TemporaryDirectory
from typing import Any, Callable
from uuid import uuid4

from .config import ImageContextConfig
from .image_store import SessionImageStore
from .input_images import NATIVE_IMAGE_PROMPT
from .llm.capabilities import image_input_support
from .llm.image_payload import MAX_IMAGE_CONTEXT_BODY_BYTES, request_body_bytes
from .schema import Message


_MAX_REQUEST_IMAGES = 50
_IMAGE_BLOCK_TYPES = {"input_image", "image", "image_url"}
_REQUEST_LIMIT_NOTE = "[Media removed: request limit."
_PROVIDER_IMAGE_COUNT_LIMIT = "provider_image_count_limit"
_INSPECTION_REPLAY_LIMIT = "inspection_replay_limit"
_INSPECTION_REPLAY_BYTES = 2_000_000
RETENTION_LIMIT_REASONS = frozenset({
    "provider_body_limit", _PROVIDER_IMAGE_COUNT_LIMIT, "encoded_byte_budget", "round_limit",
})
_REREAD_GUIDANCE = (
    "This makes room for newer images. Re-reading resends the retained images and can push others out. "
    "Re-read only the specific images you still need."
)
_ImageKey = str | tuple[int, int]


def append_image_notices(text: str, notices: list[str]) -> str:
    parts = [text]
    include_guidance = _REREAD_GUIDANCE not in text
    for notice in notices:
        parts.append(notice)
        if include_guidance and notice.startswith(_REQUEST_LIMIT_NOTE):
            parts.append(_REREAD_GUIDANCE)
            include_guidance = False
    return "\n\n".join(filter(None, parts))


def _append_notices(blocks: list[dict], notices: list[str]) -> list[dict]:
    for index in range(len(blocks) - 1, -1, -1):
        if blocks[index].get("type") == "text":
            block = blocks[index]
            blocks[index] = {**block, "text": append_image_notices(block["text"], notices)}
            break
    else:
        blocks.append({"type": "text", "text": append_image_notices("", notices)})
    return blocks


def remove_image_references(
    blocks: list[dict], removals: dict[str, str], *, native_inspection: bool = False,
) -> list[dict]:
    """Remove matching pixels and append each occurrence's notice once."""
    if not removals:
        return blocks
    kept = []
    removed = set()
    for block in blocks:
        if block.get("type") == "input_image_reference" and block.get("imageId") in removals:
            image_id = block["imageId"]
            removed.add(image_id)
        else:
            kept.append(block)
    if not removed:
        return blocks
    if (native_inspection and kept and kept[0].get("type") == "text"
            and kept[0]["text"].startswith(NATIVE_IMAGE_PROMPT + "\n\n")
            and not any(block.get("type") in _IMAGE_BLOCK_TYPES or block.get("type") == "input_image_reference"
                        for block in kept)):
        kept[0] = {**kept[0], "text": kept[0]["text"].removeprefix(NATIVE_IMAGE_PROMPT + "\n\n")}
    return _append_notices(kept, [notice for key, notice in removals.items() if key in removed])


def _is_native_inspection(message: Message) -> bool:
    return message.role == "user" and message.source == "runtime" and message.name == "inspect_images"


def _removal_order(
    refs: list[dict[str, Any]], messages: list[Message], *, oldest_first: bool = False,
) -> tuple[deque[_ImageKey], dict[_ImageKey, int]]:
    """Interleave dated occurrences and inline images, then prioritize their sources."""
    positions = {}
    sizes = {}
    priorities = {}
    inline = deque()
    for index, message in enumerate(messages):
        if not isinstance(message.content, list):
            continue
        for offset, block in enumerate(message.content):
            position = (index, offset)
            if block.get("type") == "input_image_reference":
                positions.setdefault(block["imageId"], position)
            elif block.get("type") in _IMAGE_BLOCK_TYPES:
                inline.append(position)
                priorities[position] = 1 if message.source == "runtime" else 2
                # Lower bound for the wire size. Unknown encodings need full preflight.
                data = block.get("data")
                sizes[position] = len(data) if isinstance(data, str) else 0
    if oldest_first and refs:
        # Some tool snapshots live in an overlay instead of an inline reference.
        for index, message in enumerate(messages):
            for image_id in message._image_ids:
                positions.setdefault(image_id, (index, 0))
    ordered = []
    for ref in refs:
        image_id = ref["imageId"]
        position = positions.get(image_id, (-1, -1))
        while inline and inline[0] < position:
            ordered.append(inline.popleft())
        ordered.append(image_id)
        source = ref.get("source")
        if source == "image_inspect" and ref.get("toolName") in (None, "inspect_images"):
            # Older inspection occurrences may lack a tool name.
            priorities[image_id] = 0
        else:
            priorities[image_id] = 2 if source == "user_upload" else 1
        sizes[image_id] = ref.get("base64Bytes", 0)
    ordered.extend(inline)
    if not oldest_first:
        ordered.sort(key=priorities.__getitem__)
    return deque(ordered), sizes


def _render_images(
    messages: list[Message], hydrated: dict, removals: dict[str, str], raw_removed: set,
    *, text_only: bool,
) -> tuple[list[Message], set[str]]:
    rendered = set()
    result = []
    for i, message in enumerate(messages):
        if isinstance(message.content, list):
            blocks = []
            raw_notices = []
            for j, block in enumerate(message.content):
                if (i, j) in raw_removed:
                    raw_notices.append(
                        "[Image omitted because this model has no confirmed image support.]"
                        if text_only else f"{_REQUEST_LIMIT_NOTE} Delivery of this image is unconfirmed.]"
                    )
                    continue
                if block.get("type") != "input_image_reference" or block["imageId"] in removals:
                    blocks.append(block)
                    continue
                image_id = block["imageId"]
                if image_id in rendered:
                    blocks.append({"type": "text", "text": f"[Image {image_id} already attached above]"})
                elif image_id in hydrated:
                    blocks.append(hydrated[image_id][1])
                    rendered.add(image_id)
                else:
                    blocks.append({"type": "text", "text": f"[Image {image_id} unavailable for this request]"})
            blocks = remove_image_references(blocks, removals, native_inspection=_is_native_inspection(message))
            if raw_notices:
                blocks = _append_notices(blocks, raw_notices)
            content = blocks
            has_image_context = (
                bool((message.input_facts or {}).get("images"))
                or _is_native_inspection(message)
                or any(block.get("type") in _IMAGE_BLOCK_TYPES or block.get("type") == "input_image_reference"
                       for block in message.content)
                or bool(message.removed_image_ids)
            )
            if text_only and has_image_context and message.role == "user" and all(
                block.get("type") == "text" and block.keys() == {"type", "text"} for block in blocks
            ):
                content = "\n".join(block["text"] for block in blocks)
            message = message.model_copy(update={"content": content, "trace_redact_content": True})
        result.append(message)
    return result, rendered


def _request_image_limit(reported: int | None) -> int:
    return _MAX_REQUEST_IMAGES if reported is None else min(reported, _MAX_REQUEST_IMAGES)


def measure_image_request(messages: list[Message], *, llm: Any, tools: Any, thinking_enabled: bool,
                          measure_fallback: bool) -> tuple[dict[str, Any] | None, bool]:
    """Check the wire budget without selecting or evicting images."""
    preflight = getattr(llm, "preflight_image_request", None)
    if callable(preflight) and not inspect.iscoroutinefunction(preflight):
        metrics = preflight(messages, tools, thinking_enabled=thinking_enabled)
        if isinstance(metrics, dict):
            body_bytes = metrics.get("required_body_bytes", metrics.get("body_bytes", 0))
            return metrics, metrics.get("fits", True) and body_bytes <= MAX_IMAGE_CONTEXT_BODY_BYTES
        if inspect.iscoroutine(metrics):
            metrics.close()
    if not measure_fallback:
        return None, True
    # Custom adapters without wire preflight expose only messages and tool schemas.
    body = {"messages": [m.model_dump(include={"role", "content", "tool_calls", "tool_call_id",
                                               "thinking", "name"}, exclude_none=True) for m in messages],
            "tools": [tool.to_schema() if hasattr(tool, "to_schema") else tool for tool in tools or ()]}
    return None, request_body_bytes(body) <= MAX_IMAGE_CONTEXT_BODY_BYTES


def limit_projected_image_count(messages: list[Message], limit: int | None) -> list[Message]:
    """Omit the oldest image blocks from an already projected request."""
    oldest, _ = _removal_order([], messages, oldest_first=True)
    excess = len(oldest) - _request_image_limit(limit)
    if excess <= 0:
        return messages
    removed = {oldest.popleft() for _ in range(excess)}
    limited, _ = _render_images(messages, {}, {}, removed, text_only=False)
    return limited


@dataclass(frozen=True)
class ImageProjection:
    messages: list[Message]
    manifest: dict[str, Any]
    input_tokens: int = 0
    blocked_reason: str | None = None
    notices: tuple[str, ...] = ()
    on_committed: Callable[[], None] | None = None
    removals: dict[str, str] = field(default_factory=dict)


class ImageContext:
    def __init__(
        self, session_log: Any = None, config: ImageContextConfig | None = None,
        *, restore: bool = True, pin_small_turn_uploads: bool = False,
    ):
        self.session_log = session_log
        self.config = config or ImageContextConfig()
        # pin_small_turn_uploads is accepted for callers using the former profile-specific policy.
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
        self._legacy_uploads: dict[int, list[str]] = {}
        self.model_round = 0
        self._selected: list[str] = []
        self._notice_ids: list[str] = []
        self._notices: dict[str, str] = {}
        self._live_source_paths: dict[str, str] = {}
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
            seq = ref.get("messageSeq")
            if (type(seq) is int and ref.get("source") == "user_upload"
                    and ref.get("eligible", True) and not ref.get("anchored")):
                self._legacy_uploads.setdefault(seq, []).append(ref["imageId"])
            if (
                ref.get("evicted")
                and (not ref.get("delivered") or (
                    ref.get("evictionReason") in RETENTION_LIMIT_REASONS and not ref.get("anchored")
                ))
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
        self._legacy_uploads.clear()
        self._selected.clear()
        self._notice_ids.clear()
        self._notices.clear()
        self._live_source_paths.clear()

    def register(self, message: Message, blocks: list[dict[str, Any]], *,
                 source: str, eligible: bool = True, anchored: bool = False) -> list[dict[str, Any]]:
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
            if anchored or message.input_facts is not None:
                ref["anchored"] = True
            if "attachment_path" in block:
                ref["attachmentPath"] = block["attachment_path"]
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
            message._image_ids += tuple(ref["imageId"] for ref in refs
                                        if ref["imageId"] not in message._image_ids)
        return refs

    def _notice(self, ref: dict[str, Any], reason: str) -> str:
        source_label = ref.get("sourceLabel")
        label = source_label or ref.get("contentRef") or ref["imageId"]
        if reason == _INSPECTION_REPLAY_LIMIT:
            return (f"[Earlier visual inspection: {label}. Use any recorded findings from that snapshot. "
                    "Re-open the file with inspect_images only if you need to see its current contents.]")
        if reason in ("provider_body_limit", _PROVIDER_IMAGE_COUNT_LIMIT):
            source_path = self._resolve_inspect_source_path(ref)
            if source_path is not None:
                label = str(source_path)
            elif not isinstance(source_label, str) or not Path(source_label).is_absolute():
                # Inline uploads and older relative labels have no unambiguous source file.
                try:
                    label = str(self.store.path_for(ref).absolute())
                except ValueError:
                    label = ref["imageId"]
            if ref.get("source") == "user_upload" and isinstance(ref.get("imageIndex"), int):
                label = f"upload #{ref['imageIndex']} ({label})"
            if ref.get("delivered"):
                return (f"{_REQUEST_LIMIT_NOTE} You have already seen this image: {label}. "
                        "Your earlier conclusions still stand.]")
            return f"{_REQUEST_LIMIT_NOTE} {label} was not delivered. You have not seen this image.]"
        if reason == "superseded_by_newer_inspection":
            delivery = "You saw this version earlier." if ref.get("delivered") else "You have not seen this version."
            return f"[Image replaced by a newer inspection of {label}. {delivery}]"
        if reason == "source_file_modified":
            return f"[Image removed: {label} has changed since you saw it. Earlier observations refer to the previous version.]"
        if ref.get("delivered"):
            return (f"[Image removed. You have already seen this image: {label}. "
                    "Earlier observations about its contents remain in the conversation.]")
        return (f"[Image {label} ({ref.get('source', 'unknown')}) was not delivered "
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
        # Existing logs use "Image N: relative/path". New inspections persist
        # the absolute source path. Restrict restored filesystem checks to the
        # session workspace in either case.
        source = matched.group(1).strip() if matched else label.strip()
        if not source:
            return None
        ws_root = Path(self._workspace_cwd)
        candidate = (ws_root / source).resolve(strict=False)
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
            source = matched.group(1).strip() if matched else label.strip()
            if source:
                return os.path.normcase(os.path.normpath(source))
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

    def _anchor_legacy_upload(self, message: Message) -> Message:
        """Link a v1 plain-text upload only when the log identifies its owner."""
        if (message.role == "user" and message.source == "user" and not message.input_facts
                and isinstance(message.content, str) and (ids := self._legacy_uploads.get(message._surface_seq))):
            blocks = [{"type": "text", "text": message.content}]
            blocks.extend({"type": "input_image_reference", "imageId": image_id} for image_id in ids
                          if image_id not in (message.removed_image_ids or ()))
            return message.model_copy(update={"content": blocks})
        return message

    def replace_removed_images(self, message: Message, removals: dict[str, str]) -> Message:
        """Return a durable, idempotent edit of an image's original user message."""
        if message.role != "user" or not removals:
            return message
        facts = message.input_facts
        updates = {}
        if facts:
            previous = facts.get("removedImages", {})
            added = {ref["imageId"]: removals[ref["imageId"]] for ref in facts.get("images", ())
                     if ref["imageId"] in removals and ref["imageId"] not in previous}
            if added:
                updates["input_facts"] = {**facts, "removedImages": {**previous, **added}}
                if isinstance(message.content, str):
                    updates["content"] = append_image_notices(message.content, list(added.values()))
        anchored = self._anchor_legacy_upload(message)
        if isinstance(anchored.content, list):
            blocks = remove_image_references(anchored.content, removals, native_inspection=_is_native_inspection(message))
            if blocks is not anchored.content:
                updates["content"] = blocks
                if anchored is not message or message.removed_image_ids:
                    removed_ids = [block["imageId"] for block in anchored.content
                                   if block.get("type") == "input_image_reference" and block["imageId"] in removals]
                    previous_ids = message.removed_image_ids or ()
                    updates["removed_image_ids"] = tuple(dict.fromkeys([*previous_ids, *removed_ids]))
        return message.model_copy(update=updates) if updates else message

    def preview(self, messages: list[Message], **options: Any) -> ImageProjection:
        """Prepare against isolated retention state until the request is accepted."""
        staged = copy(self)
        staged.session_log = None
        staged.images = deepcopy(self.images)
        staged._notices = dict(self._notices)
        staged._live_source_paths = dict(self._live_source_paths)
        projection = staged.prepare(messages, **options)

        def commit() -> None:
            self.images[:] = staged.images
            self._notices = staged._notices
            self._selected = staged._selected
            self._notice_ids = staged._notice_ids

        return replace(projection, on_committed=commit)

    @staticmethod
    def _inspection_boundaries(
        messages: list[Message],
    ) -> tuple[dict[int, int], dict[str, int | None], dict[str, int | None]]:
        from .kernel.tool_messages import InvalidToolHistory, tool_message_groups

        sequences: dict[int, int] = {}
        calls: dict[str, int | None] = {}
        images: dict[str, int | None] = {}
        try:
            for group in tool_message_groups(messages):
                for index in group:
                    message = messages[index]
                    if message.role in {"user", "tool"}:
                        for image_id in message._image_ids:
                            images[image_id] = None if image_id in images else group.stop
                        if type(message._surface_seq) is int:
                            sequences[message._surface_seq] = group.stop
                    if message.role == "tool" and message.tool_call_id:
                        call_id = message.tool_call_id
                        calls[call_id] = None if call_id in calls else group.stop
        except InvalidToolHistory:
            # Legacy or edited history may omit the source result. Keep its
            # snapshot as historical context without splitting an open batch.
            return {}, {}, {}
        return sequences, calls, images

    def _seen_inspection_references(
        self, candidates: list[dict[str, Any]], linked: set[str],
    ) -> dict[str, str]:
        """Keep a confirmed inspection batch for one more round if the batch fits."""
        seen = [
            ref for ref in candidates
            if ref["imageId"] in linked and ref.get("source") == "image_inspect"
            and ref.get("toolName") == "inspect_images" and ref.get("delivered")
            and type(ref.get("firstDeliveredRound")) is int
        ]
        recent = [ref for ref in seen if ref["firstDeliveredRound"] == self.model_round]
        recent_bytes = sum(ref.get("base64Bytes", _INSPECTION_REPLAY_BYTES + 1) for ref in recent)
        kept = {ref["imageId"] for ref in recent} if recent_bytes <= _INSPECTION_REPLAY_BYTES else set()
        return {
            ref["imageId"]: self._notice(ref, _INSPECTION_REPLAY_LIMIT)
            for ref in seen if ref["imageId"] not in kept
        }

    def prepare(self, messages: list[Message], *, llm: Any = None, tools: Any = None,
                thinking_enabled: bool = False, purpose: str = "main",
                max_image_count: int | None = None) -> ImageProjection:
        from .kernel.context_engine import _fallback_context_estimate, _is_summary_marker

        max_image_count = _request_image_limit(max_image_count)
        request_round = self.model_round + 1
        evicted: list[dict[str, Any]] = []

        def evict(ref: dict[str, Any], reason: str, *, suppress_notice: bool = False) -> None:
            ref.update(active=False, evicted=True, evictionReason=reason)
            if suppress_notice:
                ref["noticeDelivered"] = True
            evicted.append({"imageId": ref["imageId"], "reason": reason,
                            "neverDelivered": not ref.get("delivered", False)})
            unowned_budget_notice = (
                reason in RETENTION_LIMIT_REASONS and not ref.get("anchored")
                and ref["imageId"] not in message_image_ids
            )
            if not suppress_notice and (not ref.get("delivered", False) or unowned_budget_notice):
                self._notices[ref["imageId"]] = self._notice(ref, reason)

        if self._legacy_uploads:
            messages = [self._anchor_legacy_upload(message) for message in messages]
        linked = {block["imageId"] for message in messages if isinstance(message.content, list)
                  for block in message.content if block.get("type") == "input_image_reference"}
        message_image_ids = linked | {ref["imageId"] for m in messages if m.input_facts
                                      for ref in m.input_facts.get("images", ())}
        compacted = any(m.source == "runtime" and (_is_summary_marker(m) or m.compaction_node == "fallback_head"
                                                  or m.runtime_kind == "compaction_notice")
                        for m in messages)
        excluded: list[dict[str, Any]] = []

        active_refs = [ref for ref in self.images
                       if ref.get("active", True) and ref.get("eligible", True) and not ref.get("evicted")]
        # Message-owned images keep the bytes captured at that point in history.
        # Only inspections shown in the legacy request overlay track the current file.
        overlay_inspections = {ref["imageId"] for ref in active_refs
                               if ref.get("source") == "image_inspect" and not ref.get("anchored")
                               and ref["imageId"] not in message_image_ids}
        latest_inspect_entry: dict[str, tuple[int, int, str]] = {}
        if overlay_inspections:
            for idx, ref in enumerate(active_refs):
                target_key = self._inspect_target_key(ref)
                if target_key is not None:
                    rank = (ref.get("createdRound", request_round), idx)
                    prev = latest_inspect_entry.get(target_key)
                    if prev is None or rank >= (prev[0], prev[1]):
                        latest_inspect_entry[target_key] = (rank[0], rank[1], ref["imageId"])

        candidates = []
        image_support = image_input_support(llm)
        for ref in active_refs:
            if (ref.get("anchored") or (compacted and ref.get("source") == "user_upload")) and (
                ref["imageId"] not in message_image_ids
            ):
                continue
            if (self.config.keep_rounds is not None
                    and request_round - ref.get("createdRound", request_round) >= self.config.keep_rounds):
                evict(ref, "round_limit")
                continue
            if ref["imageId"] in overlay_inspections:
                target_key = self._inspect_target_key(ref)
                latest = latest_inspect_entry.get(target_key) if target_key is not None else None
                if latest is not None and latest[2] != ref["imageId"]:
                    evict(ref, "superseded_by_newer_inspection", suppress_notice=True)
                    continue
                if request_round > ref.get("createdRound", request_round) and self._source_file_was_modified(ref):
                    evict(ref, "source_file_modified")
                    continue
            if image_support is True:
                candidates.append(ref)
            elif purpose == "summary":
                excluded.append({"imageId": ref["imageId"], "reason": "summary_model_without_vision"})
            else:
                evict(ref, "model_does_not_support_images" if image_support is False
                      else "model_image_support_unknown")

        def omit_for_limit(ref: dict[str, Any], reason: str = "provider_body_limit") -> None:
            if purpose == "summary":
                excluded.append({"imageId": ref["imageId"], "reason": reason})
            else:
                evict(ref, reason)

        # Stable age across edited continuations; equal rounds keep registration order.
        candidates.sort(key=lambda ref: ref.get("createdRound", request_round))
        if self.config.max_encoded_bytes is not None:
            encoded_bytes = sum(ref.get("base64Bytes", 0) for ref in candidates)
            while candidates and encoded_bytes > self.config.max_encoded_bytes:
                ref = candidates.pop(0)
                encoded_bytes -= ref.get("base64Bytes", 0)
                evict(ref, "encoded_byte_budget")
        replay_references = self._seen_inspection_references(candidates, linked)
        if replay_references:
            candidates = [ref for ref in candidates if ref["imageId"] not in replay_references]
            excluded.extend({"imageId": image_id, "reason": _INSPECTION_REPLAY_LIMIT}
                            for image_id in replay_references)
        victims, sizes = _removal_order(candidates, messages)
        available_refs = {ref["imageId"]: ref for ref in candidates}
        raw_images = {key for key in sizes if isinstance(key, tuple)}
        raw_removed = set(raw_images) if image_support is not True else set()
        victims = deque(key for key in victims if key not in raw_removed)
        # Removing images in the same order as full preflight bounds hydration
        # memory even if the catalog contains many large images.
        remaining = sum(sizes[key] for key in victims)
        while remaining > MAX_IMAGE_CONTEXT_BODY_BYTES and victims:
            key = victims.popleft()
            remaining -= sizes[key]
            if isinstance(key, tuple):
                raw_removed.add(key)
            else:
                omit_for_limit(available_refs.pop(key))

        hydrated = {}
        for ref in available_refs.values():
            try:
                block = self.store.load_block(ref)
            except (OSError, ValueError):
                evict(ref, "missing_or_corrupt_file")
                continue
            for key in ("width", "height", "base64Bytes", "source_bytes"):
                ref[key] = block[key]
            block["preserve_image_bytes"] = True
            hydrated[ref["imageId"]] = (ref, block)
        # Older sidecars can omit encoded sizes; enforce explicit limits on
        # verified archive bytes too, before any provider request is rendered.
        if self.config.max_encoded_bytes is not None:
            encoded_bytes = sum(block["base64Bytes"] for _, block in hydrated.values())
            for image_id in list(hydrated):
                if encoded_bytes <= self.config.max_encoded_bytes:
                    break
                ref, block = hydrated.pop(image_id)
                encoded_bytes -= block["base64Bytes"]
                evict(ref, "encoded_byte_budget")
        victims = deque(key for key in victims if isinstance(key, tuple) or key in hydrated)
        removals = {ref["imageId"]: self._notice(ref, ref.get("evictionReason", "unavailable"))
                    for ref in self.images if ref.get("evicted")}
        anchored = {ref["imageId"] for ref in self.images if ref.get("anchored")}
        anchored.update(image_id for message in messages for image_id in message.removed_image_ids or ())

        sequence_boundaries, call_boundaries, image_boundaries = self._inspection_boundaries(messages) if any(
            ref.get("source") == "image_inspect" for ref, _ in hydrated.values()
        ) else ({}, {}, {})
        historical_prefix = next((index for index, message in enumerate(messages)
                                  if message.role != "system"), len(messages))

        def overlays() -> dict[int, Message]:
            linked = {block["imageId"] for message in messages if isinstance(message.content, list)
                      for block in message.content if block.get("type") == "input_image_reference"}
            positions: dict[int, list[dict[str, Any]]] = {}
            notices = [notice for image_id, notice in self._notices.items()
                       if image_id not in linked and image_id not in anchored]
            if notices:
                positions[len(messages)] = [{"type": "text", "text": append_image_notices("", notices)}]
            for ref, block in hydrated.values():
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
                    position = image_boundaries.get(ref["imageId"])
                    sequence = ref.get("messageSeq")
                    if position is None and type(sequence) is int:
                        position = sequence_boundaries.get(sequence)
                    call_id = ref.get("toolCallId")
                    source_id = ref.get("messageId")
                    known_source = isinstance(source_id, str) and bool(source_id)
                    # Reused IDs must not reattach a known, missing source to
                    # a different step. Only legacy refs may fall back to IDs.
                    if (position is None and not known_source and type(sequence) is not int
                            and isinstance(call_id, str)):
                        position = call_boundaries.get(call_id)
                    if position is None:
                        position = historical_prefix
                    # Stable from first delivery onward: a later round must not
                    # relabel the same bytes and invalidate the retained prefix.
                    label += " | status=historical_snapshot (captured at its original tool step; not a new user request)"
                positions.setdefault(position, []).extend(({"type": "text", "text": label}, block))
            return {position: Message(role="user", source="runtime",
                                      content=("\n".join(block["text"] for block in blocks)
                                               if all(block.get("type") == "text" for block in blocks) else blocks),
                                      trace_redact_content=True)
                    for position, blocks in positions.items()}

        def remove_image(key: _ImageKey, reason: str) -> None:
            if isinstance(key, tuple):
                raw_removed.add(key)
            else:
                ref, _ = hydrated.pop(key)
                omit_for_limit(ref, reason)
                if purpose != "summary":
                    removals[key] = self._notice(ref, reason)

        blocked = None
        while True:
            image_messages = overlays()
            rendered_history, rendered_images = _render_images(
                messages, hydrated, {**replay_references, **removals}, raw_removed,
                text_only=image_support is not True,
            )
            provider_messages = []
            for index, message in enumerate(rendered_history):
                if index in image_messages:
                    provider_messages.append(image_messages[index])
                provider_messages.append(message)
            if len(messages) in image_messages:
                provider_messages.append(image_messages[len(messages)])
            metrics, fits = measure_image_request(
                provider_messages, llm=llm, tools=tools, thinking_enabled=thinking_enabled,
                # Avoid serializing oversized image batches before enforcing the count limit.
                measure_fallback=bool(candidates or raw_images) and len(victims) <= max_image_count,
            )
            # Each remaining occurrence maps to one image for adapters without wire counts.
            image_count = metrics.get("image_count") if metrics is not None else None
            if type(image_count) is not int:
                image_count = len(victims)
            if image_count > max_image_count:
                oldest, _ = _removal_order(
                    [ref for ref, _ in hydrated.values()], messages, oldest_first=True,
                )
                to_remove = [key for key in oldest if key not in raw_removed][:image_count - max_image_count]
                if not to_remove:
                    blocked = "The complete model request exceeds the provider image count limit."
                    break
                removed = set(to_remove)
                for key in to_remove:
                    remove_image(key, _PROVIDER_IMAGE_COUNT_LIMIT)
                victims = deque(key for key in victims if key not in removed)
                continue
            if fits:
                break
            if not victims:
                blocked = "The complete model request exceeds the provider body-size limit after all images were removed."
                break
            remove_image(victims.popleft(), "provider_body_limit")

        selected = [{key: ref[key] for key in (
            "imageId", "contentRef", "sha256", "media_type", "width", "height", "base64Bytes",
        ) if key in ref} for ref, _ in hydrated.values()]
        manifest = {"phase": "prepared", "purpose": purpose, "requestRound": request_round,
                    "selected": selected, "encodedBytes": sum(item["base64Bytes"] for item in selected),
                    "evicted": evicted, "excluded": excluded}
        if candidates or raw_images:
            manifest["imageCountLimit"] = max_image_count
            manifest["requestSize"] = {**(metrics or {}), "image_count": image_count}
        elif metrics is not None:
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
        inline_images = [block for ref, block in hydrated.values() if ref["imageId"] in rendered_images]
        if inline_images:
            accounting_messages.append(Message(role="user", content=inline_images))
        image_tokens = (_fallback_context_estimate(accounting_messages, {}) if accounting_messages else 0)
        return ImageProjection(provider_messages, manifest, image_tokens,
                               blocked, tuple(self._notices.values()), removals=removals)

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
                ref.setdefault("firstDeliveredRound", next_round)
            if ref["imageId"] in self._notice_ids:
                ref["noticeDelivered"] = True
        self._notices.clear()
