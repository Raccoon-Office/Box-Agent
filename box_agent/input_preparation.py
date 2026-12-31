"""Shared input preparation, before any history mutation or model request."""

from __future__ import annotations

import asyncio
import base64
from concurrent.futures import Future
from contextvars import copy_context
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from threading import BoundedSemaphore, Event, Thread
from typing import Any
from uuid import uuid4

from .api.input import UserInput
from .input_images import MAX_INPUT_IMAGES
from .input_resources import normalize_file_inputs


_READ_SLOTS = BoundedSemaphore(8)
_READ_TIMEOUT = 60.0


class _ReadUnavailable(ValueError):
    """The attachment worker could not start or finish within its budget."""


async def prepare_file_input(
    value: UserInput, workspace_dir: str | Path, permission_engine, *, cancelled: asyncio.Event,
    attachment_grants, allow_full_access: bool,
) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
    """Only compute input facts here. The session owner publishes them after admission."""
    return await _read_attachments(
        prepare_user_input, value, workspace_dir, permission_engine, cancelled=cancelled,
        attachment_grants=attachment_grants, allow_full_access=allow_full_access,
    )


async def _read_attachments(operation, *args, cancelled=None, **kwargs):
    # A blocked OS read can outlive cancellation. Keep it off the session log
    # and protocol executors, and hold its slot until the worker actually exits.
    slots = _READ_SLOTS
    if not slots.acquire(blocking=False):
        raise _ReadUnavailable("INVALID_INPUT_RESOURCE:busy")
    pending = Future()
    stopped = Event()
    context = copy_context()

    def read():
        try:
            if pending.set_running_or_notify_cancel():
                pending.set_result(context.run(operation, *args, stopped=stopped, **kwargs))
        except BaseException as exc:
            pending.set_exception(exc)
        finally:
            slots.release()

    try:
        Thread(target=read, name="attachment-read", daemon=True).start()
    except RuntimeError:
        slots.release()
        raise
    worker = asyncio.wrap_future(pending)
    stop = asyncio.create_task(cancelled.wait()) if cancelled is not None else None
    try:
        await asyncio.wait((worker, stop) if stop else (worker,), timeout=_READ_TIMEOUT,
                           return_when=asyncio.FIRST_COMPLETED)
        if cancelled is not None and cancelled.is_set():
            return None
        if not worker.done():
            raise _ReadUnavailable("INVALID_INPUT_RESOURCE:timeout")
        return worker.result()
    finally:
        stopped.set()
        if stop is not None:
            stop.cancel()
        if not worker.done():
            worker.cancel()
        elif not worker.cancelled():
            worker.exception()  # Cancellation may race a failed read.


def file_changes(batches, permission_engine, *, attachment_grants, allow_full_access, stopped=None):
    from .input_resources import verify_input_versions

    changed, unavailable = [], []
    for files, workspace in batches:
        if stopped is not None and stopped.is_set():
            break
        changed.extend(verify_input_versions(
            files, workspace, permission_engine, allow_full_access=allow_full_access,
            attachment_grants=attachment_grants, unavailable=unavailable, stopped=stopped,
        ))
    return changed, unavailable


async def recheck_files(batches, permission_engine, *, attachment_grants, allow_full_access):
    """A late or unavailable check must not authorize sending previously captured images."""
    if not batches:
        return [], []
    try:
        return await _read_attachments(
            file_changes, batches, permission_engine,
            attachment_grants=attachment_grants, allow_full_access=allow_full_access,
        )
    except _ReadUnavailable:
        return [], [item["path"] for files, _ in batches for item in files]


def prepare_user_input(
    value: str | UserInput, workspace_dir: str | Path, permission_engine=None,
    *, local_reply: str | None = None, allow_full_access: bool = False, attachment_grants=None,
    stopped: Event | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    value = UserInput.text(value) if isinstance(value, str) else value
    if not isinstance(value, UserInput):
        raise TypeError("input must be a string or UserInput")
    if local_reply is not None:
        record, images = prepare_user_input(
            UserInput.text(value.user_text, input_id=value.input_id), workspace_dir,
        )
        record["context"] = deepcopy(value.context)
        record["fingerprint"] = value.fingerprint()
        record["policy"]["local_reply"] = local_reply
        return record, images
    resolved_paths: dict[str, str] = {}
    files = normalize_file_inputs(list(value.blocks), workspace_dir, permission_engine,
                                 allow_full_access=allow_full_access, attachment_grants=attachment_grants,
                                 resolved_paths=resolved_paths, stopped=stopped)
    if sum(block["type"] == "image" for block in value.blocks) + sum(
        item.get("mimeType", "").startswith("image/") for item in files
    ) > MAX_INPUT_IMAGES:
        raise ValueError("INVALID_INPUT_IMAGE_COUNT")
    images = []
    blocks = []
    for block in value.blocks:
        copied = deepcopy(block)
        if block["type"] == "image":
            try:
                data = base64.b64decode(block["data"], validate=True)
            except ValueError as exc:
                raise ValueError("INVALID_INPUT_IMAGE") from exc
            if not data or len(data) > 20 * 1024 * 1024:
                raise ValueError("INVALID_INPUT_IMAGE_SIZE")
            from .image_store import SessionImageStore
            SessionImageStore._dimensions(data, {"media_type": block["mimeType"]})
            copied = {"type": "image", "mimeType": block["mimeType"],
                      "sha256": sha256(data).hexdigest(), "imageIndex": len(images)}
            images.append({"type": "input_image", "media_type": block["mimeType"], "data": block["data"]})
        blocks.append(copied)
    context = deepcopy(value.context)
    if files:
        context["files"] = files
    image_files = [item for item in files if item.get("mimeType", "").startswith("image/")]
    positions = {item["path"]: len(images) + index for index, item in enumerate(image_files)}
    resource_images = {uri: positions[path] for uri, path in resolved_paths.items() if path in positions}
    return {"schemaVersion": 1, "id": value.input_id or uuid4().hex,
            "fingerprint": value.fingerprint(), "blocks": blocks, "context": context,
            "workspace": str(Path(workspace_dir).resolve()), "policy": {},
            "resourceImages": resource_images}, images


def resource_image_paths(record: dict[str, Any]) -> list[str]:
    return [item["path"] for item in record["context"].get("files", [])
            if item.get("mimeType", "").startswith("image/")]


def register_legacy_image_paths(record, paths, workspace, permission_engine, grants, allow_full_access, *,
                                resolve_image=None):
    """Track legacy file sources without granting access or changing user blocks."""
    known = set(resource_image_paths(record))
    resolved = []
    for raw in paths:
        try:
            path = Path(workspace) / raw
            if callable(resolve_image) and not Path(raw).is_absolute():
                candidate = resolve_image(raw)
                if candidate.exists():
                    path = candidate
            path = path.resolve()
            uri = path.as_uri()
        except (ValueError, OSError, RuntimeError):
            continue
        resolved.append(str(path))
        if str(path) in known:
            continue
        link = {"type": "resource_link", "name": path.name, "uri": uri, "mimeType": "image/*"}
        try:
            fact, = normalize_file_inputs(
                [link], workspace, permission_engine, attachment_grants=grants, allow_full_access=allow_full_access,
            )
        except ValueError:
            # The image tool may still negotiate access. Keep a reference for
            # dispatch checks, without claiming to have read a version.
            fact = {"name": path.name, "uri": uri, "mimeType": "image/*", "path": str(path)}
        record["context"].setdefault("files", []).append(fact)
        known.add(str(path))
    return list(dict.fromkeys(resolved))


def combine_attachment_images(record, prefix, attachments, paths, eligible):
    """Match file links to the occurrences that ImageContext will register."""
    start = sum(block.get("type") == "input_image" for block in prefix)
    if not eligible and start:
        # A proxy's private archive must never become eligible alongside a user upload.
        attachments = []
        eligible = True
    paths_in_input = resource_image_paths(record)
    if not paths_in_input:
        return [*prefix, *attachments], eligible
    pixels = [block for block in attachments if block.get("type") == "input_image"]
    # Built-in tools label each image. An ordered, one-for-one custom result
    # can also be matched. Never guess a source for a partial, unlabelled batch.
    # Match the exact resolved grant, even on case-sensitive Windows directories.
    canonical = set(paths)
    indices = {}
    tagged = []
    for i, block in enumerate(pixels):
        source = block.get("source_path") or (paths[i] if len(pixels) == len(paths) else None)
        path = source if isinstance(source, str) and source in canonical else None
        tagged.append({**block, "attachment_path": path})
        if path:
            indices[path] = start + i
    inline = sum(block["type"] == "image" for block in record["blocks"])
    positions = {inline + i: indices[path] for i, path in enumerate(paths_in_input) if path in indices}
    record["resourceImages"] = {uri: positions[i] for uri, i in record["resourceImages"].items()
                                if i in positions}
    return [*prefix, *tagged], eligible
