"""Session-scoped scratch storage for subprocess-backed Skills."""

from __future__ import annotations

import asyncio
import errno
import logging
import os
import shutil
import stat
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from contextvars import copy_context
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypeVar
from uuid import uuid4

from ..user_paths import box_agent_home


SKILL_SCRATCH_DIR_NAME = ".box-agent-scratch"
SKILL_SCRATCH_ENV = "BOX_AGENT_SCRATCH_DIR"
_RETENTION_SECONDS = 7 * 24 * 60 * 60
_SWEEP_INTERVAL_SECONDS = 3600
_SWEEP_TIMEOUT_SECONDS = 10.0
_last_sweep: dict[Path, float] = {}
_sweep_lock = threading.Lock()
_PREPARE_TIMEOUT_SECONDS = 5.0
_CLEANUP_TIMEOUT_SECONDS = 10.0
_DIAGNOSE_TIMEOUT_SECONDS = 2.0
_T = TypeVar("_T")


def _settle(future: asyncio.Future, result: object, error: BaseException | None) -> None:
    if future.done():  # the waiter timed out or was cancelled
        return
    if error is not None:
        future.set_exception(error)
    else:
        future.set_result(result)


async def _run_scratch_io(operation: Callable[..., _T], /, *args, **kwargs) -> _T:
    """Run optional scratch file I/O on its own daemon thread.

    A shared pool would let a hung cleanup starve preparation, and pool
    workers are joined at interpreter exit. A daemon thread per operation
    keeps a stuck Windows file call from blocking other sessions or shutdown;
    callers bound the wait with their own timeouts.
    """
    loop = asyncio.get_running_loop()
    future: asyncio.Future[_T] = loop.create_future()
    context = copy_context()

    def worker() -> None:
        result: object = None
        error: BaseException | None = None
        try:
            result = context.run(operation, *args, **kwargs)
        except BaseException as exc:  # delivered to the awaiting task
            error = exc
        try:
            loop.call_soon_threadsafe(_settle, future, result, error)
        except RuntimeError:  # event loop already closed
            pass

    threading.Thread(target=worker, name="skill-scratch-io", daemon=True).start()
    return await future


@dataclass(frozen=True)
class SkillScratchDirectory:
    path: Path
    device: int
    inode: int
    _recovery_dirs: set[Path] = field(default_factory=set, init=False, repr=False, compare=False)
    _cleanup_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False, compare=False)


class SkillScratchUnavailable(RuntimeError):
    code = "SKILL_SCRATCH_UNAVAILABLE"

    def __init__(self, path: Path, reason: str, *, path_validated: bool = False):
        super().__init__(f"{self.code}: {path}: {reason}")
        # True only when every existing component was checked to be a real
        # directory under the trusted root, so a command may still be given it.
        self.path_validated = path_validated


_log = logging.getLogger(__name__)

# Windows folders that Defender "Controlled folder access" protects by default.
_PROTECTED_USER_FOLDERS = ("Documents", "Desktop", "Pictures", "Videos", "Music", "Favorites")


def _describe_path(path: Path) -> str:
    """One-word state of a path for diagnostics; never raises."""
    try:
        stats = path.lstat()
    except FileNotFoundError:
        return "missing"
    except OSError as exc:
        return f"unreadable({type(exc).__name__}:{getattr(exc, 'winerror', None) or exc.errno})"
    kind = "link" if stat.S_ISLNK(stats.st_mode) else "dir" if stat.S_ISDIR(stats.st_mode) else "file"
    attributes = getattr(stats, "st_file_attributes", None)
    return kind if attributes is None else f"{kind}(attrs=0x{attributes:x})"


def _location_hints(workspace: Path) -> list[str]:
    """Name likely Windows causes of access-denied for this workspace location."""
    hints: list[str] = []
    try:
        absolute = _absolute_without_resolving(workspace)
        text = os.path.normcase(str(absolute))
        for variable in ("OneDrive", "OneDriveCommercial", "OneDriveConsumer"):
            root = os.environ.get(variable)
            if root and text.startswith(os.path.normcase(root)):
                hints.append("onedrive")
                break
        profile = os.environ.get("USERPROFILE") or str(Path.home())
        for folder in _PROTECTED_USER_FOLDERS:
            if text.startswith(os.path.normcase(os.path.join(profile, folder))):
                hints.append(f"user_{folder.lower()}")
        if absolute.anchor.startswith("\\\\"):
            hints.append("network_share")
    except Exception:  # Diagnostics must never fail preparation handling.
        pass
    return hints


def _diagnose_failure(workspace: Path, planned: Path, error: BaseException) -> dict[str, object]:
    """Collect what is needed to tell ACL, Defender, delete-pending and lock cases apart."""
    fields: dict[str, object] = {
        "error_type": type(error).__name__,
        "winerror": getattr(error, "winerror", None),
        "errno": getattr(error, "errno", None),
        "error": str(error),
        "failed_path": getattr(error, "filename", None),
        "workspace": str(workspace),
        "planned_path": str(planned),
        "os": os.name,
    }
    try:
        fields["workspace_state"] = _describe_path(workspace)
        fields["scratch_root_state"] = _describe_path(planned.parent)
        fields["planned_state"] = _describe_path(planned)
        fields["hints"] = ",".join(_location_hints(workspace)) or "none"
    except Exception:
        pass
    return fields


def _format_fields(fields: dict[str, object]) -> str:
    return " ".join(f"{key}={value!r}" for key, value in fields.items())


class SessionSkillScratch:
    """Prepare one session-owned directory on first use by a tool."""

    def __init__(self, workspace: Path, *, session_dir: Path | None = None):
        self._workspace = workspace
        self.session_dir = session_dir
        if session_dir is not None:
            # The open SessionLog owns this directory and holds its writer lock.
            self._path = session_dir / "scratch"
        else:
            self._path = box_agent_home() / "scratch" / uuid4().hex
        self.prepared: SkillScratchDirectory | None = None
        self.can_export = True
        self._preparing: asyncio.Task[SkillScratchDirectory | SkillScratchUnavailable] | None = None
        self._cleanup: asyncio.Future[list[str]] | None = None
        self._retired: list[SkillScratchDirectory] = []
        # Log each distinct failure once per session, then recovery once.
        self._logged_failure: tuple[object, ...] | None = None

    @property
    def path(self) -> Path:
        return self.prepared.path if self.prepared is not None else self._path

    async def ensure(self) -> Path:
        if self.prepared is not None:
            return self.prepared.path
        task = self._preparing
        if task is None or task.done():
            task = self._preparing = asyncio.create_task(self._prepare())
        try:
            result = await asyncio.wait_for(asyncio.shield(task), _PREPARE_TIMEOUT_SECONDS)
        # Python 3.10's asyncio.TimeoutError is not the builtin TimeoutError.
        except asyncio.TimeoutError:
            self._log_failure(("timeout",), {
                "error_type": "Timeout", "timeout_seconds": _PREPARE_TIMEOUT_SECONDS,
                "workspace": str(self._workspace), "planned_path": str(self._path),
            })
            # Unknown state: preparation has not validated the path yet.
            self.can_export = False
            raise SkillScratchUnavailable(self._path, "timed out preparing the directory") from None
        if isinstance(result, SkillScratchUnavailable):
            raise result
        return result.path

    def _log_failure(self, key: tuple[object, ...], fields: dict[str, object]) -> None:
        if key == self._logged_failure:
            return
        self._logged_failure = key
        _log.warning("skill_scratch/unavailable %s", _format_fields(fields))

    def _prepare_directory(self) -> SkillScratchDirectory:
        root = self.session_dir
        if root is None:
            root = self._path.parent.parent
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
        elif _is_link_or_reparse_point(root.lstat()):
            raise RuntimeError(f"Session directory must be a real directory: {root}")
        directory = prepare_skill_scratch_dir(root, scratch_root_dir=self._path)
        if self.session_dir is not None:
            os.utime(directory.path)
        return directory

    async def _prepare(self) -> SkillScratchDirectory | SkillScratchUnavailable:
        # A cancelled or timed-out tool can leave the OS call running. Keep it
        # shared so retries cannot start duplicate preparation while it runs.
        try:
            directory = await _run_scratch_io(self._prepare_directory)
        except Exception as exc:
            try:
                fields = await asyncio.wait_for(
                    _run_scratch_io(_diagnose_failure, self._workspace, self._path, exc),
                    _DIAGNOSE_TIMEOUT_SECONDS,
                )
            except Exception:  # including a diagnosis that hangs on the same file system
                fields = {"error_type": type(exc).__name__, "error": str(exc),
                          "workspace": str(self._workspace), "planned_path": str(self._path),
                          "diagnostics": "unavailable"}
            # prepare_skill_scratch_dir raises RuntimeError for its safety checks
            # (links, reparse points, non-directories, root escape). Only a
            # plain OS error leaves the checked components trustworthy.
            path_validated = isinstance(exc, OSError)
            self.can_export = path_validated
            fields["path_validated"] = path_validated
            self._log_failure(
                (type(exc).__name__, getattr(exc, "winerror", None), getattr(exc, "errno", None),
                 getattr(exc, "filename", None)),
                fields,
            )
            return SkillScratchUnavailable(
                self._path, str(exc) or type(exc).__name__, path_validated=path_validated,
            )
        if self._logged_failure is not None:
            _log.info("skill_scratch/recovered path=%r", str(directory.path))
            self._logged_failure = None
        self.can_export = True
        self.prepared = directory
        return directory


async def try_prepare_scratch(scratch: SessionSkillScratch) -> bool:
    """Prepare scratch for a general-purpose tool without making it a hard dependency.

    After a plain OS error (for example access denied) Bash and Python still
    run: the env var keeps pointing at the planned session path (never unset,
    so ``$VAR/x`` cannot expand to ``/x``), a command that writes there fails
    on its own, and nothing extra is added to the result. The failure is
    logged with diagnostics by ``SessionSkillScratch``.

    Raises ``SkillScratchUnavailable`` when the path was rejected by a safety
    check or its state is unknown (timeout): handing it to a command could
    follow an untrusted link. Unrelated commands can still run without it.
    """
    try:
        await scratch.ensure()
    except SkillScratchUnavailable as exc:
        if not exc.path_validated:
            raise
        return False
    return True


def _absolute_without_resolving(path: Path) -> Path:
    return Path(os.path.abspath(os.fspath(path.expanduser())))


def _is_link_or_reparse_point(stats: os.stat_result) -> bool:
    if stat.S_ISLNK(stats.st_mode):
        return True
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    return bool(getattr(stats, "st_file_attributes", 0) & reparse_flag)


def _prepare_real_directory_chain(root: Path, relative_path: Path) -> os.stat_result:
    current = root
    stats = root.lstat()
    if _is_link_or_reparse_point(stats) or not stat.S_ISDIR(stats.st_mode):
        raise RuntimeError(f"Skill scratch workspace must be a real directory: {root}")
    for part in relative_path.parts:
        current /= part
        try:
            stats = current.lstat()
        except FileNotFoundError:
            try:
                current.mkdir(mode=0o700)
            except FileExistsError:
                pass
            stats = current.lstat()
        if _is_link_or_reparse_point(stats) or not stat.S_ISDIR(stats.st_mode):
            raise RuntimeError(
                f"Skill scratch path must contain only real directories: {current}"
            )
    return stats


def prepare_skill_scratch_dir(
    workspace_dir: Path,
    *,
    scratch_root_dir: str | Path | None = None,
) -> SkillScratchDirectory:
    """Create scratch below the supplied trusted root without accepting links."""
    workspace_path = _absolute_without_resolving(workspace_dir)
    workspace_root = workspace_path.resolve(strict=True)
    requested_path = (
        _absolute_without_resolving(Path(scratch_root_dir))
        if scratch_root_dir is not None
        else workspace_path / SKILL_SCRATCH_DIR_NAME
    )
    try:
        relative_path = requested_path.relative_to(workspace_path)
    except ValueError as error:
        raise RuntimeError(
            f"Skill scratch root must stay within the workspace: {requested_path}"
        ) from error
    if not relative_path.parts or ".." in relative_path.parts:
        raise RuntimeError("Skill scratch root must not be the workspace root")

    scratch_dir = workspace_root / relative_path
    stats = _prepare_real_directory_chain(workspace_root, relative_path)
    if os.name != "nt":
        scratch_dir.chmod(0o700)
    return SkillScratchDirectory(
        path=scratch_dir,
        device=stats.st_dev,
        inode=stats.st_ino,
    )


def _prepared_scratch(scratch: SkillScratchDirectory | SessionSkillScratch) -> SkillScratchDirectory | None:
    return scratch.prepared if isinstance(scratch, SessionSkillScratch) else scratch


class _CleanupLease:
    """The waiter can revoke live-path moves without waiting for filesystem I/O."""

    def __init__(self) -> None:
        self.stopped = False
        self._lock = threading.Lock()
        self._moving_from: Path | None = None

    def revoke(self) -> Path | None:
        with self._lock:
            self.stopped = True
            return self._moving_from

    def clean(self, prepared: SkillScratchDirectory) -> list[str]:
        if not prepared._cleanup_lock.acquire(blocking=False):
            return []
        try:
            return _clean_prepared_scratch(prepared, self)
        finally:
            prepared._cleanup_lock.release()

    def detach(self, entry: Path, isolated: Path, prepared: SkillScratchDirectory) -> bool:
        # Order the handoff against the live rename without holding the lock
        # across the filesystem call. The event loop can always revoke it.
        with self._lock:
            if self.stopped:
                return False
            self._moving_from = entry.parent
        try:
            entry.rename(isolated)
        finally:
            with self._lock:
                self._moving_from = None
                expired = self.stopped
        if expired:
            # A late move might have claimed an explicitly reused absolute path.
            try:
                _restore_scratch_entry(isolated, entry)
            except OSError:
                # Protect the private directory as a unit, including isolated symlinks.
                recovery_dir = isolated.parent
                prepared._recovery_dirs.add(recovery_dir)
                _log.warning("skill_scratch/cleanup_restore_failed path=%r isolated=%r",
                             str(entry), str(isolated), exc_info=True)
        return not expired


def _rename_directory_no_replace(source: Path, target: Path) -> None:
    """Use the native exclusive rename when restoring a POSIX directory."""
    import ctypes

    if sys.platform == "darwin":
        symbol, at_fdcwd, flags = "renameatx_np", -2, 0x4  # RENAME_EXCL
    elif sys.platform.startswith("linux"):
        symbol, at_fdcwd, flags = "renameat2", -100, 1  # RENAME_NOREPLACE
    else:
        raise OSError(errno.ENOTSUP, "Exclusive directory rename unavailable", str(target))
    rename = getattr(ctypes.CDLL(None, use_errno=True), symbol, None)
    if rename is None:
        raise OSError(errno.ENOTSUP, "Exclusive directory rename unavailable", str(target))
    rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
    if rename(at_fdcwd, os.fsencode(source), at_fdcwd, os.fsencode(target), flags):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(target))


def _restore_scratch_entry(isolated: Path, entry: Path) -> None:
    """Restore an isolated entry, raising if its original path is occupied."""
    if os.name == "nt":
        isolated.rename(entry)
    elif stat.S_ISDIR(isolated.lstat().st_mode):
        _rename_directory_no_replace(isolated, entry)
    else:
        os.link(isolated, entry, follow_symlinks=False)
        isolated.unlink()


def cleanup_skill_scratch_dir(scratch: SkillScratchDirectory | SessionSkillScratch) -> list[str]:
    """Detach disposable entries before deleting them, preserving their public paths for reuse."""
    prepared = _prepared_scratch(scratch)
    return _CleanupLease().clean(prepared) if prepared is not None else []


def _clean_prepared_scratch(prepared: SkillScratchDirectory, lease: _CleanupLease) -> list[str]:
    scratch_dir = prepared.path
    try:
        stats = scratch_dir.lstat()
    except FileNotFoundError:
        return []
    if (
        stat.S_ISLNK(stats.st_mode)
        or not stat.S_ISDIR(stats.st_mode)
        or stats.st_dev != prepared.device
        or stats.st_ino != prepared.inode
    ):
        raise RuntimeError(f"Skill scratch root must be a real directory: {scratch_dir}")

    removed: list[str] = []
    quarantine = None
    try:
        for entry in scratch_dir.iterdir():
            if lease.stopped:
                break
            if entry == quarantine or entry in prepared._recovery_dirs:
                continue
            if quarantine is None:
                quarantine = Path(tempfile.mkdtemp(prefix=".cleanup-", dir=scratch_dir))
            isolated = quarantine / entry.name
            if not lease.detach(entry, isolated, prepared):
                break
            try:
                entry_mode = isolated.lstat().st_mode
                if stat.S_ISDIR(entry_mode) and not stat.S_ISLNK(entry_mode):
                    shutil.rmtree(isolated)
                else:
                    isolated.unlink()
            except OSError:
                if not lease.stopped:
                    # This entry was confirmed disposable. A later cleanup can retry it.
                    with suppress(FileExistsError):
                        _restore_scratch_entry(isolated, entry)
                raise
            removed.append(str(entry))
    finally:
        if quarantine is not None:
            # A failed deletion leaves its private entry for a later cleanup.
            try:
                quarantine.rmdir()
            except OSError as exc:
                if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                    raise
    return removed


async def acleanup_skill_scratch_dir(
    scratch: SkillScratchDirectory | SessionSkillScratch, *, remove_empty_root: bool = False,
) -> list[str]:
    """Clean scratch off the event loop, waiting at most ``_CLEANUP_TIMEOUT_SECONDS``.

    A timed-out or cancelled waiter revokes further moves from the live directory.
    """
    prepared = _prepared_scratch(scratch)
    session = scratch if isinstance(scratch, SessionSkillScratch) else None
    directories = [prepared] if prepared is not None else []
    if session is not None:
        directories.extend(session._retired)
    if not directories:
        return []
    if session is not None and session._cleanup is not None and not session._cleanup.done():
        _log.warning("skill_scratch/cleanup_skipped reason='previous cleanup still running' path=%r",
                     str(directories[0].path))
        return []
    lease = _CleanupLease()

    async def clean_directories() -> list[str]:
        removed = []
        for directory in directories:
            if lease.stopped:
                break
            removed.extend(await _run_scratch_io(lease.clean, directory))
            if remove_empty_root and not lease.stopped:
                await _run_scratch_io(directory.path.rmdir)
            if session is not None and directory in session._retired and not lease.stopped:
                session._retired.remove(directory)
        return removed

    task = asyncio.create_task(clean_directories())
    if session is not None:
        session._cleanup = task
    try:
        return await asyncio.wait_for(asyncio.shield(task), _CLEANUP_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        _log.warning("skill_scratch/cleanup_timeout timeout_seconds=%s path=%r",
                     _CLEANUP_TIMEOUT_SECONDS, str(directories[0].path))
        return []
    finally:
        moving_from = lease.revoke()
        if session is not None and prepared is not None and moving_from == prepared.path:
            # An already-issued rename cannot be cancelled on a stuck file
            # system. New tools must never reuse its source namespace.
            session._retired.append(prepared)
            session._path = session._path.with_name(uuid4().hex)
            session.prepared = None
            session._preparing = None
        if not task.done():
            task.add_done_callback(lambda done: done.cancelled() or done.exception())


async def close_skill_scratch_dir(scratch: SessionSkillScratch) -> None:
    """Unlogged sessions have no resumable state. Leave logged sessions intact."""
    if scratch.session_dir is not None:
        return
    try:
        await acleanup_skill_scratch_dir(scratch, remove_empty_root=True)
    except FileNotFoundError:
        pass
    except Exception:
        _log.warning("skill_scratch/close_failed path=%r", str(scratch.path), exc_info=True)


def _expire_scratch(root: Path, cutoff: float, deadline: float) -> None:
    """Detach idle scratch under the existing session lock. Never sweep a workspace."""
    from ..session_log import SessionLogInUseError, _acquire_writer_lock, _release_writer_lock

    if _is_link_or_reparse_point(root.lstat()):
        return
    for session in root.iterdir():
        if time.monotonic() >= deadline:
            return
        if len(session.name) != 64 or any(c not in "0123456789abcdef" for c in session.name):
            continue
        path = session / "scratch"
        expired = session / ".scratch-expired"
        try:
            if _is_link_or_reparse_point(session.lstat()):
                continue
            # Only process directories owned by a SessionLog. A previous cleanup
            # may have left a detached tree after a Windows file sharing error.
            log = session / "session.jsonl"
            marker = session / ".writer.lock"
            if _is_link_or_reparse_point(marker.lstat()):
                continue
            # A partially removed tree is already detached. Its own mtime and
            # new activity in the live session must not restart its retention.
            if expired.exists():
                detached = expired.lstat()
                if not stat.S_ISDIR(detached.st_mode) or _is_link_or_reparse_point(detached):
                    continue
                if time.monotonic() >= deadline:
                    return
                shutil.rmtree(expired)

            stats = path.lstat()
            if (not stat.S_ISDIR(stats.st_mode) or _is_link_or_reparse_point(stats)
                    or stats.st_mtime >= cutoff or log.stat().st_mtime >= cutoff):
                continue
            if time.monotonic() >= deadline:
                return
            lock = _acquire_writer_lock(marker)
            try:
                current = path.lstat()
                if (not os.path.samestat(stats, current) or current.st_mtime >= cutoff
                        or log.stat().st_mtime >= cutoff or time.monotonic() >= deadline):
                    continue
                path.rename(expired)
            finally:
                _release_writer_lock(lock)
            # A slow recursive removal must not hold up a subsequent session open.
            if time.monotonic() < deadline:
                shutil.rmtree(expired)
        except FileNotFoundError:
            continue
        except SessionLogInUseError:
            _log.debug("skill_scratch/active path=%r", str(path))
        except Exception:
            _log.warning("skill_scratch/expiry_failed path=%r", str(path), exc_info=True)


def schedule_scratch_expiry(root: Path) -> None:
    """Start bounded, best-effort maintenance without waiting for storage on startup."""
    now = time.monotonic()
    if now - _last_sweep.get(root, float("-inf")) < _SWEEP_INTERVAL_SECONDS:
        return
    if not _sweep_lock.acquire(blocking=False):
        return

    def sweep():
        try:
            cutoff = time.time() - _RETENTION_SECONDS
            deadline = now + _SWEEP_TIMEOUT_SECONDS
            _expire_scratch(root, cutoff, deadline)
            # Recovery sessions can outlive the desktop entry that opened them.
            profile = box_agent_home()
            if time.monotonic() < deadline and root.resolve() == (profile / "sessions").resolve():
                recovered = profile / "recovered-sessions"
                if recovered.is_dir():
                    _expire_scratch(recovered, cutoff, deadline)
        except Exception:
            _log.warning("skill_scratch/sweep_failed", exc_info=True)
        finally:
            timer.cancel()
            _sweep_lock.release()

    timer = None
    try:
        # A stalled OS call cannot be cancelled. Stop admitting further work at
        # the deadline and never join its daemon worker on the request path.
        timer = threading.Timer(_SWEEP_TIMEOUT_SECONDS, _log.warning, args=("skill_scratch/sweep_timeout",))
        timer.daemon = True
        timer.start()
        threading.Thread(target=sweep, name="scratch-expiry", daemon=True).start()
        _last_sweep[root] = now
    except Exception:
        if timer is not None:
            timer.cancel()
        _sweep_lock.release()
        _log.warning("skill_scratch/sweep_unavailable", exc_info=True)
