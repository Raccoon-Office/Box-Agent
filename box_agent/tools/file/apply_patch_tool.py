"""Batched text updates using the existing per-destination lock and V2 receipts."""

from __future__ import annotations

import asyncio
import hashlib
import os
import stat
from contextlib import AsyncExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator
from uuid import uuid4

from ...session_log import run_session_io
from ..argument_limits import MAX_PATCH_CHARS
from ..attachment_versions import (
    attachment_baseline, check_pinned_version, guard_unrestricted_tool, record_unrestricted_write,
)
from ..base import (
    Tool, ToolInterruptionReceipt, ToolInvocationContext, ToolInvocationRejected, ToolResult,
    check_tool_cancellation,
)
from ..file_change_receipts import (
    FileWriteInvocationContext, acapture_before_bytes, destination_lock, file_change_result, file_hash,
    shared_file_locks,
)
from ..file_tools import (
    MAX_WRITE_FILE_BYTES, _binary_file_error, _decode_text, _edit_destination, _file_stamp,
    _model_history_placeholder_error, _resolve_from_active_root,
)
from ..pptx_safety import detect_pptx_self_check_bypass
from ..safety import backup_file, builtin_skill_write_error, validate_path_in_workspace
from .atomic_write import open_draft, replace_preserving_access
from .patch_parser import Hunk, PatchError, apply_hunks, parse_patch

if TYPE_CHECKING:
    from ..permissions import PermissionEngine

MAX_BATCH_INPUT_BYTES = 32 * 1024 * 1024


@dataclass(frozen=True)
class _Update:
    path: Path
    original: bytes
    updated: bytes
    stamp: tuple[int, ...]
    before: str
    after: str
    source_version: tuple[int, int, str] | None


def _check_path(path: Path, source_version: tuple[int, int, str] | None = None) -> os.stat_result:
    if path.resolve() != path:
        raise PatchError("UNSAFE_PATH", "Use a direct path without symlinks.", str(path))
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or (info.st_nlink != 1 and source_version is None):
        raise PatchError("UNSAFE_PATH", "Expected a regular workspace file or a read attachment.", str(path))
    return info


def _stale(path: Path) -> PatchError:
    return PatchError("FILE_CHANGED", "File changed. Use read_file again before retrying.", str(path))


def _prepare(
    path: Path, hunks: list[Hunk], source_version: tuple[int, int, str] | None, remaining_bytes: int,
    seen_files: set[tuple[int, int]],
) -> _Update:
    check_tool_cancellation()
    info = _check_path(path, source_version)
    if str(_edit_destination(path)) != str(path):
        raise _stale(path)  # A case-only rename while waiting changed the lock key.
    # Only compare identities under the batch locks. A replacement can recycle an inode while we wait.
    identity = (info.st_dev, info.st_ino)
    if identity in seen_files:
        raise PatchError("DUPLICATE_TARGET", "Two paths reference the same file.")
    seen_files.add(identity)
    if info.st_size > remaining_bytes:
        raise PatchError("PATCH_TOO_LARGE", "Split the batch into at most 32 MiB of input.")
    if info.st_size > MAX_WRITE_FILE_BYTES:
        raise PatchError("FILE_TOO_LARGE", "File exceeds the 10 MiB patch limit.")
    if _binary_file_error(path):
        raise PatchError("BINARY_FILE", "Expected an existing text file.")
    with path.open("rb") as stream:
        stamp = _file_stamp(os.fstat(stream.fileno()))
        original = stream.read(MAX_WRITE_FILE_BYTES + 1)
    if stamp != _file_stamp(info) or len(original) != info.st_size:
        raise _stale(path)
    before = hashlib.sha256(original).hexdigest()
    if b"\x00" in original:
        raise PatchError("BINARY_FILE", "Cannot patch text containing NUL.")
    try:
        text, encoding = _decode_text(original)
        changed = apply_hunks(text, hunks)
        updated = changed.encode(encoding)
    except UnicodeError as exc:
        raise PatchError("ENCODING_ERROR", "Cannot safely patch this file in its original encoding.") from exc
    if len(updated) > MAX_WRITE_FILE_BYTES:
        raise PatchError("FILE_TOO_LARGE", "Result exceeds the 10 MiB patch limit.")
    for content in (text, changed):
        if error := detect_pptx_self_check_bypass(str(path), content):
            raise PatchError("UNSAFE_CHANGE", error)
    return _Update(path, original, updated, stamp, before, hashlib.sha256(updated).hexdigest(), source_version)


@contextmanager
def _draft(target: Path, data: bytes) -> Iterator[Path]:
    path = target.with_name(f".box-patch-{uuid4().hex}.tmp")
    stream = open_draft(path)
    try:
        with stream:
            if stream.write(data) != len(data):
                raise OSError("Incomplete patch write.")
            stream.flush()
            os.fsync(stream.fileno())
        yield path
    finally:
        path.unlink(missing_ok=True)


@dataclass(frozen=True)
class _RollbackLink:
    path: Path
    original: os.stat_result
    replacement: os.stat_result

    def matches(self, path: Path) -> bool:
        info = path.lstat()
        return os.path.samestat(info, self.original) and info.st_nlink == self.original.st_nlink


def _release_links(links: dict[Path, _RollbackLink]) -> list[str]:
    remaining = []
    for link in links.values():
        try:
            if os.path.samestat(link.path.lstat(), link.original):
                link.path.unlink()
        except FileNotFoundError:
            pass  # Consumed by a successful rollback.
        except OSError:
            remaining.append(str(link.path))
    return remaining


def _commit(update: _Update, committed: list[_Update], links: dict[Path, _RollbackLink]) -> None:
    target = update.path
    check_tool_cancellation()
    if _file_stamp(_check_path(target, update.source_version)) != update.stamp:
        raise _stale(target)
    backup_file(target)
    with _draft(target, update.updated) as draft:
        if error := check_pinned_version(target, update.source_version):
            raise PatchError("ATTACHMENT_EXTERNAL_CHANGED", error, str(target))
        digest = file_hash(target)
        info = _check_path(target, update.source_version)
        if digest != update.before or _file_stamp(info) != update.stamp:
            raise _stale(target)
        if info.st_nlink > 1:
            # Keep the original inode until the whole batch settles. Linking changes POSIX ctime.
            saved = target.with_name(f".box-patch-{uuid4().hex}.link")
            link = _RollbackLink(saved, info, draft.lstat())
            os.link(target, saved, follow_symlinks=False)
            links[target] = link
            if (not os.path.samestat(info, saved.lstat()) or check_pinned_version(target, update.source_version)
                    or not os.path.samestat(info, _check_path(target, update.source_version))):
                raise _stale(target)
        check_tool_cancellation()
        replace_preserving_access(draft, target)
        committed.append(update)


def _recovery_output(states: dict[str, str]) -> dict[str, Any]:
    unresolved = [path for path, state in states.items() if state != "rolled_back"]
    return {
        "write_verified": False, "files_changed": None if unresolved else 0,
        "rollback": states.copy(), "needs_review": unresolved,
    }


def _save_interruption(receipt: ToolInterruptionReceipt | None, states: dict[str, str]) -> None:
    if receipt is not None:
        # Publish a fresh snapshot. The scheduler can finish waiting while disk I/O continues.
        receipt.result = ToolResult(
            success=False, raw_output={"code": "TOOL_EXECUTION_CANCELLED", **_recovery_output(states)},
        )


def _rollback(
    committed: list[_Update], receipt: ToolInterruptionReceipt | None, links: dict[Path, _RollbackLink],
) -> dict[str, str]:
    """Restore only our writes, preserving the original inode for shared attachments."""
    states = {str(update.path): "unconfirmed" for update in committed}
    _save_interruption(receipt, states)
    for update in reversed(committed):
        path = update.path
        try:
            current = _check_path(path)
            if link := links.get(path):
                if (not link.matches(link.path) or check_pinned_version(link.path, update.source_version)
                        or not os.path.samestat(current, link.replacement) or file_hash(path) != update.after
                        or not os.path.samestat(_check_path(path), link.replacement)):
                    states[str(path)] = "skipped_external_change"
                    continue
                # This is the original, not a draft. Never modify its shared permissions.
                os.replace(link.path, path)
                restored = link.matches(path) and not check_pinned_version(path, update.source_version)
                states[str(path)] = "rolled_back" if restored else "rollback_failed"
                continue
            with _draft(path, update.original) as draft:
                if file_hash(path) != update.after:
                    states[str(path)] = "skipped_external_change"
                    continue
                _check_path(path)
                replace_preserving_access(draft, path)
            states[str(path)] = "rolled_back" if file_hash(path) == update.before else "rollback_failed"
        except (OSError, ValueError, RuntimeError):
            states[str(path)] = "rollback_failed"
        finally:
            _save_interruption(receipt, states)
    return states


def _receipts(workspace: Path, changes: list[_Update]) -> list[dict[str, str]]:
    receipts = []
    for update in changes:
        _check_path(update.path)
        result = file_change_result(
            ToolResult(success=True), workspace, update.path, update.before, update.after,
            verify_current=True,
        )
        if not result.raw_output:
            raise _stale(update.path)
        receipts.extend(result.raw_output["file_changes"])
    return receipts


class ApplyPatchTool(Tool):
    """Apply an update-only patch. A batch has one preflight and per-file commits."""

    uses_invocation_context = True

    def __init__(
        self,
        workspace_dir: str = ".",
        allow_full_access: bool = True,
        permission_engine: PermissionEngine | None = None,
        relative_root_dir: str | None = None,
        builtin_skills_dir: Path | None = None,
    ):
        self.workspace_dir = Path(workspace_dir).resolve()
        self.relative_root_dir = Path(relative_root_dir).resolve() if relative_root_dir else self.workspace_dir
        self.allow_full_access = allow_full_access
        self._perm = permission_engine
        self._builtin_skills_dir = builtin_skills_dir

    @property
    def name(self) -> str:
        return "apply_patch"

    @property
    def description(self) -> str:
        return (
            "Use one patch to update multiple regions in one or more existing workspace text files. "
            "Match complete original lines. Partial lines fail even if unique. "
            "write_verified=true means the written bytes were verified."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "patch": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": MAX_PATCH_CHARS,
                    "description": (
                        "Start with *** Begin Patch and end with *** End Patch. "
                        "Use *** Update File: path for each file and @@ for each hunk. "
                        "Prefix every content line with a space (context), - (remove) or + (add). "
                        "Copy removal and context lines in full, including indentation and unchanged text.\n\n"
                        "*** Begin Patch\n"
                        "*** Update File: orders.md\n"
                        "@@\n"
                        " ## 订单 42\n"
                        "-| 状态 | 待办 | 张三 |\n"
                        "+| 状态 | 完成 | 张三 |\n"
                        "*** Update File: summary.md\n"
                        "@@\n"
                        "-待办订单：2\n"
                        "+待办订单：1\n"
                        "*** End Patch"
                    ),
                },
            },
            "required": ["patch"],
            "additionalProperties": False,
        }

    def _targets(self, patch: str) -> dict[Path, list[Hunk]]:
        files = parse_patch(patch)
        if len(files) > 32 or sum(map(len, files.values())) > 128:
            raise PatchError("PATCH_TOO_LARGE", "Split into batches of at most 32 files and 128 hunks.")
        targets = {}
        for name, hunks in files.items():
            path = _resolve_from_active_root(
                name, workspace_dir=self.workspace_dir, relative_root_dir=self.relative_root_dir,
            )
            if not path.exists() and not Path(name).is_absolute() and (self.workspace_dir / name).exists():
                path = self.workspace_dir / name
            if (".." in path.parts or path.resolve() != path or not path.is_relative_to(self.workspace_dir)
                    or len(str(path).splitlines()) != 1):
                raise PatchError("UNSAFE_PATH", "Use a direct workspace path without symlinks or '..'.", name)
            if path in targets:
                raise PatchError("DUPLICATE_TARGET", "Use one spelling per target.", name)
            for i, hunk in enumerate(hunks, 1):
                if error := _model_history_placeholder_error(*(line[1:] for line in hunk.lines)):
                    raise PatchError("INVALID_PATCH", error, name, i)
            targets[path] = hunks
        return targets

    def _check_candidate(self, path: Path) -> None:
        _check_path(path, attachment_baseline(self, path))

    def _denied(self, path: Path, context: ToolInvocationContext | None) -> ToolResult | None:
        if isinstance(context, FileWriteInvocationContext) and context.validate_write_target:
            if error := context.validate_write_target(path):
                return error
        if error := builtin_skill_write_error(path, self._builtin_skills_dir):
            return ToolResult(success=False, error=error)
        if error := guard_unrestricted_tool(self, path, write=True):
            return ToolResult(success=False, error=error)
        if self._perm:
            decision = self._perm.check(
                capability="filesystem.write", resource={"path": str(path)}, tool_name=self.name,
            )
            if not decision.allowed:
                return ToolResult(success=False, error=decision.reason, permission_request=decision.permission_request)
        elif not self.allow_full_access:
            if error := validate_path_in_workspace(path, self.workspace_dir):
                return ToolResult(success=False, error=error)
        return None

    def _record_attachment_writes(self, updates: list[_Update], restored: bool = False) -> None:
        for update in updates:
            digest = update.before if restored else update.after
            record_unrestricted_write(self, update.path, digest)
            if self._perm:
                self._perm.record_attachment_write(update.path, digest)

    async def execute(self, patch: str) -> ToolResult:
        return await self._invoke_validated({"patch": patch}, context=None)

    async def _invoke_validated(
        self, arguments: dict[str, Any], *, context: ToolInvocationContext | None,
    ) -> ToolResult:
        current = ""
        committed: list[_Update] = []
        rollback: dict[str, str] = {}
        links: dict[Path, _RollbackLink] = {}
        remaining_links: list[str] = []
        receipt = context.interruption_receipt if context is not None else None
        try:
            requested = await run_session_io(self._targets, arguments["patch"])
            targets: dict[Path, list[Hunk]] = {}
            for path, hunks in requested.items():
                current = str(path)
                if denied := await run_session_io(self._denied, path, context):
                    return denied
                await run_session_io(self._check_candidate, path)
                target = await run_session_io(_edit_destination, path)
                if not target.is_relative_to(self.workspace_dir):
                    raise PatchError("UNSAFE_PATH", "Expected a direct workspace path.", current)
                if target in targets:
                    raise PatchError("DUPLICATE_TARGET", "Use one spelling per target.", current)
                targets[target] = hunks

            async with AsyncExitStack() as locks:
                # Every direct path has one lock key. Use the same order across calls.
                try:
                    for path in sorted(targets, key=str):
                        current = str(path)
                        await run_session_io(self._check_candidate, path)
                        await asyncio.wait_for(locks.enter_async_context(destination_lock(path)), timeout=30)
                    await asyncio.wait_for(locks.enter_async_context(shared_file_locks(tuple(targets))), timeout=30)
                except asyncio.TimeoutError as exc:
                    raise PatchError("LOCK_TIMEOUT", "Timed out waiting for a file lock", current) from exc
                seen_files: set[tuple[int, int]] = set()
                updates: list[_Update] = []
                remaining_bytes = MAX_BATCH_INPUT_BYTES
                for path, hunks in targets.items():
                    current = str(path)
                    baseline = await run_session_io(attachment_baseline, self, path)
                    if denied := await run_session_io(self._denied, path, context):
                        return denied
                    update = await run_session_io(_prepare, path, hunks, baseline, remaining_bytes, seen_files)
                    remaining_bytes -= len(update.original)
                    if update.before != update.after:
                        updates.append(update)
                if not updates:
                    return ToolResult(
                        success=True, content="No changes. write_verified=false.",
                        raw_output={"files_changed": 0, "write_verified": False},
                    )
                for update in updates:
                    current = str(update.path)
                    await acapture_before_bytes(update.path, update.original)
                try:
                    for update in updates:
                        current = str(update.path)
                        if denied := await run_session_io(self._denied, update.path, context):
                            if not committed:
                                return denied
                            raise PatchError("PERMISSION_CHANGED", denied.error or "Write permission changed.")
                        # Cancellation can arrive after replacement but before the worker returns.
                        if receipt is not None:
                            _save_interruption(receipt, {str(u.path): "unconfirmed" for u in [*committed, update]})
                        await run_session_io(_commit, update, committed, links)
                    receipts = await run_session_io(_receipts, self.workspace_dir, updates)
                    await run_session_io(self._record_attachment_writes, updates)
                    check_tool_cancellation()
                    # Past this point cleanup can consume the original links. Publish
                    # verified writes before cancellation can interrupt that cleanup.
                    count = sum(len(targets[u.path]) for u in updates)
                    output = {
                        "files_changed": len(updates), "hunks": count, "write_verified": True,
                        "file_changes_version": 2, "file_changes": receipts,
                    }
                    if receipt is not None:
                        receipt.result = ToolResult(success=True, raw_output=output)
                except (Exception, asyncio.CancelledError):
                    # run_session_io settles even on repeated cancellation, before locks release.
                    rollback = await run_session_io(_rollback, committed, receipt, links)
                    restored = [u for u in committed if rollback[str(u.path)] == "rolled_back"]
                    await run_session_io(self._record_attachment_writes, restored, True)
                    raise
                finally:
                    if links:
                        remaining_links = await run_session_io(_release_links, links)
                return ToolResult(
                    success=True,
                    content=f"Updated {len(updates)} file(s), {count} hunk(s). write_verified=true.\n"
                            + "\n".join(f"Updated: {u.path}" for u in updates)
                            + "".join(f"\nTemporary hard link needs cleanup: {p}" for p in remaining_links),
                    raw_output=output,
                )
        except (OSError, ValueError, RuntimeError) as exc:
            if isinstance(exc, ToolInvocationRejected):
                if not rollback:
                    raise
                result = exc.to_result()
            else:
                result = ToolResult(success=False)
            code = getattr(exc, "code", "PATCH_IO_ERROR")
            path = getattr(exc, "path", "") or current
            hunk = getattr(exc, "hunk", 0)
            where = f" {path}" if path else ""
            if hunk:
                where += f" hunk {hunk}"
            status = "No changes made." if not rollback else "Rollback: " + ", ".join(
                f"{name}={state}" for name, state in rollback.items()
            )
            if any(state != "rolled_back" for state in rollback.values()):
                if any(rollback.get(str(path), "rolled_back") != "rolled_back" for path in links):
                    status += ". Original hard-link relationships could not be confirmed"
                status += ". Read the needs_review files again before retrying"
            if remaining_links:
                status += ". Temporary hard links need cleanup: " + ", ".join(remaining_links)
            result.error = f"{code}{where}: {str(exc).rstrip('.')}. {status}"
            result.raw_output = {
                "code": code, "path": path, "hunk": hunk, **_recovery_output(rollback),
            }
            return result
