"""Capability-based permission engine.

Phase 1 capabilities:
- filesystem.read  — read file/directory
- filesystem.write — write/edit/delete file
- memory.openclaw_import — import memory from OpenClaw

PermissionDecision = PermissionEngine(CapabilityPolicy).check(capability, resource)

permission_request payload format (canonical, matches box-agent-permissions.md):
{
    "type": "permission_request",
    "scope": "filesystem",          # capability namespace
    "requested_scope": "user_home", # scope being requested
    "path": "/Users/.../file",      # flat path field (filesystem only)
    "reason": "...",
    "temporary_supported": true,
    "persistent_supported": true
}
"""

from __future__ import annotations

import glob
import hashlib
import logging
import os
import re
import stat
import sys
from collections import deque
from collections.abc import Container, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from copy import copy, deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import unquote, urlsplit

from pydantic import BaseModel

from box_agent.user_paths import state_path
from box_agent.resource_paths import bundled_resource_dir
from .attachment_versions import AttachmentVersions
from .safety import _SED_SUBST_RE as _SAFETY_SED_SUBST_RE
from .safety import builtin_skill_write_error
from .shell_inspection import (
    UNRESOLVED_DIRECTORY,
    inspect_shell_command,
    mask_data_heredoc_bodies,
    mask_openssl_subject_args,
    mask_readonly_awk_programs,
    mask_readonly_sed_programs,
)
from .python_shell_inspection import (
    mask_python_non_path_literals,
    python_argument_literals,
    python_source_readonly,
)

if TYPE_CHECKING:
    from box_agent.config import Config

log = logging.getLogger(__name__)

# Phase 1 capability constants
FILESYSTEM_READ = "filesystem.read"
FILESYSTEM_WRITE = "filesystem.write"
MEMORY_OPENCLAW_IMPORT = "memory.openclaw_import"


@dataclass(frozen=True)
class _ManagedSoffice:
    root: Path
    root_target: Path
    executable: Path
    target: Path
    identity: tuple[int, int, int, int, int]
    digest: bytes


def _file_identity(value: os.stat_result) -> tuple[int, int, int, int, int]:
    return value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns


def _executable_identity(path: Path, expected_size: int) -> tuple[tuple[int, int, int, int, int], bytes]:
    """Fingerprint a stable regular file without following a replacement link."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "rb") as source:
        before = os.fstat(source.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size != expected_size:
            raise ValueError("Managed executable changed while being checked")
        digest = hashlib.sha256()
        remaining = before.st_size
        while remaining:
            chunk = source.read(min(remaining, 65536))
            if not chunk:
                raise ValueError("Managed executable changed while being checked")
            digest.update(chunk)
            remaining -= len(chunk)
        identity = _file_identity(before)
        if identity != _file_identity(os.fstat(source.fileno())) or identity != _file_identity(path.stat()):
            raise ValueError("Managed executable changed while being checked")
        return identity, digest.digest()


def _managed_soffice_from_environment(home: Path) -> _ManagedSoffice | None:
    """Capture only the host's managed LibreOffice executable, never a directory grant."""
    raw_root = os.environ.get("BOX_AGENT_RENDER_RUNTIME")
    raw_executable = os.environ.get("BOX_AGENT_SOFFICE")
    if not raw_root or not raw_executable:
        return None
    try:
        root, executable = Path(raw_root), Path(raw_executable)
        if not root.is_absolute() or not executable.is_absolute():
            return None
        root = Path(os.path.abspath(root))
        executable = Path(os.path.abspath(executable))
        root_target, target = root.resolve(strict=True), executable.resolve(strict=True)
        if (
            not root_target.is_dir()
            or home.is_relative_to(root_target)
            or root_target == root_target.parent
            or not executable.is_relative_to(root)
            or not target.is_relative_to(root_target)
        ):
            return None
        metadata = target.stat()
        if not stat.S_ISREG(metadata.st_mode) or not os.access(executable, os.X_OK):
            return None
        identity, digest = _executable_identity(target, metadata.st_size)
        return _ManagedSoffice(root, root_target, executable, target, identity, digest)
    except (OSError, RuntimeError, ValueError):
        return None


_approval_turn: ContextVar[str | None] = ContextVar("device_approval_turn", default=None)


@contextmanager
def scoped_device_approval_turn(turn_id: str | None):
    token = _approval_turn.set(turn_id)
    try:
        yield
    finally:
        _approval_turn.reset(token)


def approval_turn_id() -> str | None:
    return _approval_turn.get()


# Network tool results cannot attest to a host permission decision. Capture requests
# issued by local policy during this invocation, including checks run via to_thread.
_issued_permissions: ContextVar[deque[dict] | None] = ContextVar("issued_permissions", default=None)


@contextmanager
def capture_permission_requests():
    issued = deque(maxlen=16) if approval_turn_id() else None
    token = _issued_permissions.set(issued)
    try:
        yield issued
    finally:
        _issued_permissions.reset(token)


def local_permission_request(request: dict) -> dict:
    issued = _issued_permissions.get()
    if issued is not None and request not in issued:
        issued.append(deepcopy(request))
    return request


class CapabilityPolicy(BaseModel):
    """Immutable capability policy. Constructed once, never mutated.

    Canonical config field is a single ``filesystem_scope`` (maps to
    ``officev3.permissions.filesystem.scope``). Read and write share the same
    scope — no read/write split in the protocol.

    ``allowed_directories`` is an additive whitelist layered on top of the
    selected base scope.
    """

    filesystem_scope: str = "session_workspace"
    allowed_directories: tuple[str, ...] = ()
    openclaw_import_enabled: bool = True
    session_workspace_root: str = ""
    # Internal source identity, derived from tools.skills_dir, never a host permission override.
    builtin_skills_dir: Path | None = None

    @classmethod
    def from_config(cls, config: Config) -> CapabilityPolicy:
        from box_agent.skill_paths import managed_builtin_skills_dir

        o = config.officev3
        builtin = managed_builtin_skills_dir(config)
        return cls(
            filesystem_scope=o.permissions.filesystem.scope,
            allowed_directories=tuple(o.permissions.filesystem.allowed_directories),
            openclaw_import_enabled=o.permissions.memory.openclaw_import,
            session_workspace_root=o.paths.session_workspace_root,
            builtin_skills_dir=builtin,
        )

    def with_overrides(self, overrides: dict) -> CapabilityPolicy:
        """Produce a new CapabilityPolicy by applying session-level overrides.

        Canonical override key is ``filesystem.scope``.
        Never mutates self. Returns a new instance.
        """
        updates: dict = {}
        fs = overrides.get("filesystem", {})
        if isinstance(fs, dict) and "scope" in fs:
            updates["filesystem_scope"] = fs["scope"]

        mem = overrides.get("memory", {})
        if isinstance(mem, dict) and "openclaw_import" in mem:
            updates["openclaw_import_enabled"] = mem["openclaw_import"]

        if not updates:
            return self
        return self.model_copy(update=updates)

    def with_filesystem_overrides(
        self,
        session_workspace_root: str | None = None,
        allowed_directories: tuple[str, ...] | list[str] | None = None,
        filesystem_scope: str | None = None,
        replace_allowed_directories: bool = False,
    ) -> CapabilityPolicy:
        """Apply per-session filesystem context from a trusted host.

        Unlike ``with_overrides`` this is intended for the host (e.g. an ACP
        client like office-raccoon) to declare *where* the session lives —
        the workspace root and additional whitelisted directories — rather
        than for runtime escalation. Escalation should still go through
        in-band ``permission/request`` negotiation.

        Any field left as ``None`` is left unchanged.
        """
        updates: dict = {}
        if session_workspace_root is not None:
            updates["session_workspace_root"] = session_workspace_root
        if allowed_directories is not None:
            if replace_allowed_directories:
                updates["allowed_directories"] = tuple(dict.fromkeys(allowed_directories))
            else:
                # Legacy host context remains additive for clients that have
                # not opted into the session permission protocol.
                merged = list(self.allowed_directories) + [
                    d for d in allowed_directories if d not in self.allowed_directories
                ]
                updates["allowed_directories"] = tuple(merged)
        if filesystem_scope is not None:
            updates["filesystem_scope"] = filesystem_scope
        if not updates:
            return self
        return self.model_copy(update=updates)


class PermissionDecision(BaseModel):
    """Result of a permission check."""

    allowed: bool
    reason: str | None = None
    permission_request: dict | None = None  # None means "denied without escalation option"


class PermissionEngine:
    """Capability-based permission enforcement.

    Takes a frozen CapabilityPolicy and a workspace_dir. Policy is never
    mutated in place; verified executable metadata is cached separately.
    """

    def __init__(
        self,
        policy: CapabilityPolicy,
        workspace_dir: Path,
        grant_store: GrantStore | None = None,
    ):
        self._policy = policy
        self._workspace_dir = workspace_dir.resolve()
        self._session_scratch: Path | None = None
        self._sessions_dir: Path | None = None
        self._scratch_roots: tuple[Path, ...] = ()
        self._grant_store = grant_store
        if policy.session_workspace_root:
            self._session_workspace_root = Path(policy.session_workspace_root).expanduser().resolve()
        else:
            log.warning(
                "permission/no_session_workspace_root: "
                "officev3.paths.session_workspace_root is not set; "
                "falling back to workspace_dir=%s for session_workspace scope. "
                "officev3 should always write this field.",
                workspace_dir,
            )
            self._session_workspace_root = self._workspace_dir
        self._home_dir = Path.home().resolve()
        # Pre-resolve the allow-list once. Skip entries that fail to resolve
        # (e.g. the user typed garbage into config) so a single bad entry
        # doesn't disable the whole engine.
        resolved_dirs: list[Path] = []
        for d in policy.allowed_directories:
            try:
                resolved_dirs.append(Path(d).expanduser().resolve())
            except (OSError, RuntimeError) as exc:
                log.warning("permission/bad_allowed_dir", extra={"path": d, "error": str(exc)})
        self._allowed_dirs: tuple[Path, ...] = tuple(resolved_dirs)

        # Product directories belong to this process and its launching host.
        package_root = Path(__file__).resolve().parents[1]
        product_roots = [package_root]
        try:
            profile = state_path("", home_dir=self._home_dir).resolve()
            product_roots.append(profile)
            self._sessions_dir = profile / "sessions"
            self._scratch_roots = (self._sessions_dir, profile / "recovered-sessions", profile / "scratch")
        except (OSError, RuntimeError):
            pass
        if getattr(sys, "frozen", False):
            entry_dir = Path(sys.executable).resolve().parent
            runtime_root = entry_dir.parent
            if entry_dir.name == "bin" and (runtime_root / "manifest.json").is_file():
                product_roots.append(runtime_root)
        for name in ("BOX_AGENT_RUNTIME_ROOT", "BOX_AGENT_CLIENT_ROOT", "BOX_AGENT_CLIENT_DATA_ROOT"):
            raw = os.environ.get(name)
            if raw and Path(raw).is_absolute():
                product_roots.append(Path(raw))
        self._product_dirs = self._resolve_product_dirs(product_roots)
        self._managed_soffice = _managed_soffice_from_environment(self._home_dir)
        self._managed_soffice_verified_identity = (
            self._managed_soffice.identity if self._managed_soffice else None
        )

        # Built-in Skill write protection takes precedence over product
        # directory grants, using the canonical root and requested target.
        try:
            self._builtin_skills_dir: Path | None = (
                Path(policy.builtin_skills_dir) if policy.builtin_skills_dir
                else bundled_resource_dir("skills", package_dir=package_root)
            ).resolve()
        except (OSError, RuntimeError):
            self._builtin_skills_dir = None

        app_candidates = [
            "/Applications",
            "/System/Applications",
            "/usr/bin",
            "/usr/local/bin",
            "/opt",
            "/snap/bin",
        ]
        for env_name in ("ProgramFiles", "ProgramFiles(x86)"):
            if value := os.environ.get(env_name):
                app_candidates.append(value)
        resolved_app_dirs: list[Path] = []
        for d in app_candidates:
            try:
                resolved = Path(d).expanduser().resolve()
            except (OSError, RuntimeError):
                continue
            if resolved not in resolved_app_dirs:
                resolved_app_dirs.append(resolved)
        self._app_read_dirs: tuple[Path, ...] = tuple(resolved_app_dirs)

    def _resolve_product_dirs(self, roots: list[Path]) -> tuple[Path, ...]:
        resolved_dirs = []
        for path in roots:
            try:
                root = path.resolve()
                if self._home_dir.is_relative_to(root) or root == root.parent:
                    continue
            except (OSError, RuntimeError, ValueError):
                continue
            if root not in resolved_dirs:
                resolved_dirs.append(root)
        return tuple(resolved_dirs)

    def _is_bash_product_path(self, path: Path) -> bool:
        # Normalize lexical traversal before identifying the trusted product
        # root. Resolve ancestors to support a symlinked runtime/client entry,
        # while allowing links below that entry to lead outside its real tree.
        candidate = Path(os.path.abspath(path.expanduser()))
        for ancestor in (candidate, *candidate.parents):
            try:
                resolved = ancestor.resolve(strict=False)
            except (OSError, RuntimeError, ValueError):
                continue
            if any(self._is_inside(resolved, root) for root in self._product_dirs):
                return True
        return False

    def _is_managed_soffice_read(self, path: Path, resolved: Path) -> bool:
        runtime = self._managed_soffice
        if runtime is None:
            return False
        try:
            # A same-package repair can replace the file at the same path.
            # Accept only the original trusted bytes, never a new target/content.
            matches_path = (
                Path(os.path.abspath(path)) == runtime.executable
                and resolved == runtime.target
                and runtime.root.resolve(strict=True) == runtime.root_target
                and runtime.executable.resolve(strict=True) == runtime.target
                and os.access(runtime.executable, os.X_OK)
            )
            if not matches_path:
                return False
            current = runtime.target.stat()
            if not stat.S_ISREG(current.st_mode):
                return False
            if _file_identity(current) == self._managed_soffice_verified_identity:
                return True
            identity, digest = _executable_identity(runtime.target, runtime.identity[2])
            if digest != runtime.digest:
                return False
            # Keep the original trusted digest while remembering an identical
            # replacement, so later calls do not hash the same bytes again.
            self._managed_soffice_verified_identity = identity
            return True
        except (OSError, RuntimeError, ValueError):
            return False

    @property
    def policy(self) -> CapabilityPolicy:
        return self._policy

    def check(
        self,
        capability: str,
        resource: dict,
        tool_name: str | None = None,
    ) -> PermissionDecision:
        if capability == FILESYSTEM_READ:
            return self._check_filesystem(
                Path(resource["path"]),
                self._policy.filesystem_scope,
                "read",
                tool_name,
            )
        elif capability == FILESYSTEM_WRITE:
            return self._check_filesystem(
                Path(resource["path"]),
                self._policy.filesystem_scope,
                "write",
                tool_name,
            )
        elif capability == MEMORY_OPENCLAW_IMPORT:
            return self._check_memory_openclaw()
        return PermissionDecision(
            allowed=False, reason=f"Unknown capability: {capability}"
        )

    def is_attachment_file(self, target: Path) -> bool:
        return bool(self._grant_store and str(target.resolve()) in self._grant_store.attachment_versions)

    @property
    def attachment_versions(self) -> AttachmentVersions | None:
        return self._grant_store.attachment_versions if self._grant_store else None

    def with_session_scratch(self, path: Path, *, session_id: str | None = None) -> PermissionEngine:
        """Scope the profile's scratch exception to this tool set, sharing its regular grants."""
        engine = copy(self)
        # Resolve storage aliases (e.g. /var or an 8.3 name), never a symlink
        # replacing the session directory or scratch itself.
        storage = path.parent.parent
        try:
            canonical = storage.resolve(strict=False)
        except (OSError, RuntimeError):
            log.warning("permission/scratch_root_unresolved path=%s", storage, exc_info=True)
            canonical = storage
        engine._session_scratch = canonical / path.parent.name / path.name
        for base in (storage, canonical):
            root = base if path.name == "scratch" else base / path.parent.name
            if root not in engine._scratch_roots:
                engine._scratch_roots += (root,)
        return engine

    def with_attachment_grants(self, grants: GrantStore) -> PermissionEngine:
        """Use candidate grants for input validation without changing live tools."""

        engine = copy(self)
        engine._grant_store = grants
        return engine

    def record_attachment_write(self, target: Path, digest: str | None = None) -> None:
        if self._grant_store:
            self._grant_store.attachment_versions.record_write(target.resolve(), digest)

    # ── filesystem ──

    def _check_filesystem(
        self, path: Path, scope: str, operation: str, tool_name: str | None = None
    ) -> PermissionDecision:
        try:
            # Resolve through missing targets as well, including dangling links
            # and ".." after a directory the command has yet to create.
            resolved = path.resolve(strict=False)
        except (OSError, RuntimeError, ValueError):
            return PermissionDecision(allowed=False, reason=f"Access denied: cannot resolve {path}")

        if self._grant_store:
            # Refusing A must survive a later directory grant from approving B.
            if self._grant_store.prompt_path_denied(resolved):
                # New input is prepared before the previous prompt is retired.
                # Only an exact host attachment grant can admit the new link.
                if (operation == "read" and tool_name == "input_resource"
                        and self._grant_store.has_attachment_file_grant(resolved)):
                    return PermissionDecision(allowed=True)
                return PermissionDecision(
                    allowed=False,
                    reason=f"Access denied for this prompt: {path}. Do not retry via another tool.",
                )
            versions = self._grant_store.attachment_versions
            if operation == "write":
                if error := versions.check_write(resolved):
                    return PermissionDecision(allowed=False, reason=error)

        if operation == "write":
            if error := builtin_skill_write_error(resolved, self._builtin_skills_dir):
                return PermissionDecision(allowed=False, reason=error)

        if (
            operation == "read"
            and tool_name == "bash"
            and self._is_managed_soffice_read(path, resolved)
        ):
            return PermissionDecision(allowed=True)

        # Session isolation restricts writes only: product grants must not let
        # one session modify a sibling session's files or follow a link out of
        # its own scratch. Reads are never refused here (logs, tool results,
        # sub-agent output): they fall through to the ordinary read rules, so
        # the agent can always recover its own context.
        scratch = self._session_scratch
        if scratch is not None:
            if resolved.is_relative_to(scratch):
                return PermissionDecision(allowed=True)
            if operation != "read" and any(
                candidate.is_relative_to(root) for candidate in (resolved, path.absolute())
                for root in self._scratch_roots
            ):
                return PermissionDecision(allowed=False, reason=f"Access denied outside this session's scratch: {path}")

        if tool_name == "bash" and self._is_bash_product_path(path):
            return PermissionDecision(allowed=True)

        if self._grant_store and self._grant_store.has_attachment_file_grant(
            resolved, for_write=operation == "write",
        ):
            return PermissionDecision(allowed=True)

        # Directory-level grants take precedence over scope checks. These are
        # recorded by the negotiator after the user approves a permission
        # request; subsequent reads under the granted directory must succeed
        # without another round-trip.
        if self._grant_store and self._grant_store.has_filesystem_dir_grant(resolved):
            return PermissionDecision(allowed=True)

        # Legacy elevation: an ACP caller (or a test) may still record a
        # broad ("filesystem", "user_home") grant via add_grant(). Honor it
        # by elevating the working scope for this check only.
        if self._grant_store and scope == "session_workspace":
            if self._grant_store.has_grant("filesystem", "user_home"):
                scope = "user_home"

        if self._path_allowed_by_scope(resolved, scope, operation, tool_name):
            return PermissionDecision(allowed=True)

        escalation = self._compute_escalation(resolved, scope, requested_path=path)
        if escalation is None:
            log.warning(
                "permission/denied path=%s resolved=%s scope=%s op=%s reason=no-escalation",
                path, resolved, scope, operation,
            )
            return PermissionDecision(
                allowed=False,
                reason=(
                    f"Access denied: {operation} to {path} (resolved: {resolved}) "
                    f"is outside all allowed scopes (active scope: {scope})."
                ),
            )

        log.warning(
            "permission/denied path=%s resolved=%s scope=%s op=%s escalation=%s",
            path, resolved, scope, operation, escalation,
        )
        return PermissionDecision(
            allowed=False,
            reason=f"Access denied: {operation} to {path} is outside {scope}.",
            permission_request=local_permission_request({
                "type": "permission_request",
                "scope": "filesystem",
                "requested_scope": escalation,
                "path": str(path),
                "grant_directory": str(resolved if resolved.is_dir() else resolved.parent),
                "operation": operation,
                "reason": f"Path is outside {scope}",
                "temporary_supported": True,
                "persistent_supported": True,
                "persistent_label": "始终允许此目录",
            }),
        )

    def _compute_escalation(
        self,
        resolved: Path,
        current_scope: str,
        *,
        requested_path: Path,
    ) -> str | None:
        """Return the host protocol escalation for an out-of-scope path.

        Existing home-directory escalation semantics remain unchanged.
        officev3 also persists explicit Windows drive/UNC approvals as
        path-specific custom directories. The host protocol currently uses
        ``requested_scope=user_home`` as the filesystem approval discriminator
        even when the approved grant is a narrower directory outside home.
        """
        if current_scope not in ("session_workspace", "custom", "user_home"):
            return None
        if current_scope in ("session_workspace", "custom"):
            if self._is_under_home(resolved):
                return "user_home"
        raw = str(requested_path)
        explicit_windows_path = bool(re.match(r"^(?:[A-Za-z]:[\\/]|\\\\)", raw))
        if explicit_windows_path:
            return "user_home"
        return None

    def _is_inside(self, target: Path, root: Path) -> bool:
        """True if ``target`` equals or is contained within ``root``.

        Both paths must already be resolved. Uses ``Path.relative_to`` for
        component-wise containment so ``/Users/x/Download`` does not match
        ``/Users/x/Downloads`` (the bug spec section 6 calls out).
        """
        try:
            target.relative_to(root)
            return True
        except ValueError:
            return False

    def _is_under_home(self, resolved: Path) -> bool:
        return self._is_inside(resolved, self._home_dir)

    def kernel_read_policy(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Snapshot directory grants and prompt refusals for one Python cell.

        Exact original-file grants travel with the attachment version snapshot.
        A dynamic read cannot negotiate access after a cell has started.
        """
        grants = self._grant_store
        roots = [self._workspace_dir, *self._product_dirs, *self._app_read_dirs]
        roots.extend(path for path in (self._session_scratch, self._builtin_skills_dir) if path)
        scope = self._policy.filesystem_scope
        if grants:
            roots.extend(tuple(grants._session_dirs))
            roots.extend(tuple(grants._prompt_dirs))
            if scope == "session_workspace" and grants.has_grant("filesystem", "user_home"):
                scope = "user_home"
        if scope in ("user_home", "session_workspace", "custom"):
            roots.extend(self._allowed_dirs)
            roots.append(self._home_dir if scope == "user_home" else self._session_workspace_root)
        denied = tuple(grants._prompt_denials) if grants else ()
        return tuple(map(str, roots)), tuple(map(str, denied))

    def _path_allowed_by_scope(
        self, resolved: Path, scope: str, operation: str, tool_name: str | None = None
    ) -> bool:
        # workspace_dir is always allowed regardless of scope
        if self._is_inside(resolved, self._workspace_dir):
            return True

        if any(self._is_inside(resolved, root) for root in self._product_dirs):
            return True

        # Packaged Skills are readable product data, never task output.
        # Downloaded expert caches already belong to BOX_AGENT_HOME above.
        if operation == "read" and self._builtin_skills_dir is not None and self._is_inside(resolved, self._builtin_skills_dir):
            return True

        # Only direct children of OS temp roots are legacy scratch files.
        # A matching filename inside a user/test directory grants no access.
        if resolved.name.startswith("box_agent_"):
            for temp_dir in (Path("/tmp"), Path("/var/tmp")):
                try:
                    if resolved.parent == temp_dir.resolve():
                        return True
                except (OSError, RuntimeError):
                    continue

        # Read-only access to common application / executable install roots is
        # allowed so tools can probe or run dependencies such as LibreOffice
        # without requiring broad user-home access. Bash command paths stay
        # gated so absolute binaries like /bin/echo do not bypass negotiation.
        # Writes remain blocked.
        if operation == "read" and tool_name != "bash":
            for app_dir in self._app_read_dirs:
                if self._is_inside(resolved, app_dir):
                    return True

        if scope == "user_home":
            if self._is_under_home(resolved):
                return True
            return any(self._is_inside(resolved, allowed) for allowed in self._allowed_dirs)

        # session_workspace and custom share the same semantics:
        # session_workspace_root + workspace_dir + allowed_directories.
        if scope in ("session_workspace", "custom"):
            if self._is_inside(resolved, self._session_workspace_root):
                return True
            return any(self._is_inside(resolved, allowed) for allowed in self._allowed_dirs)

        # Unknown scope — fail closed.
        log.warning("permission/unknown_scope", extra={"scope": scope})
        return False

    # ── memory ──

    def _check_memory_openclaw(self) -> PermissionDecision:
        if self._policy.openclaw_import_enabled:
            return PermissionDecision(allowed=True)
        # Check grant store override
        if self._grant_store and self._grant_store.has_grant("memory", "openclaw_import"):
            return PermissionDecision(allowed=True)
        return PermissionDecision(
            allowed=False,
            reason="OpenClaw memory import is disabled by officev3 policy.",
            permission_request=local_permission_request({
                "type": "permission_request",
                "scope": "memory",
                "requested_scope": "openclaw_import",
                "reason": "OpenClaw memory import is disabled",
                "temporary_supported": True,
                "persistent_supported": True,
            }),
        )

class GrantStore:
    """Tracks in-band permission grants at prompt and session scope.

    Two grant tables coexist:

    * Capability grants — keyed by ``(scope, requested_scope)`` tuples, e.g.
      ``("memory", "openclaw_import")``. Used for non-filesystem capabilities
      (and as a legacy back-compat path for ``("filesystem", "user_home")``).
    * Filesystem directory grants — resolved ``Path`` objects. Recorded by the
      ACP negotiator after the user approves a filesystem request, so
      subsequent reads under the same directory bypass the prompt.

    Prompt grants are cleared between prompts; session grants persist for the
    ACP session lifetime.
    """

    def __init__(self) -> None:
        self._session_grants: set[tuple[str, str]] = set()
        self._prompt_grants: set[tuple[str, str]] = set()
        self._session_dirs: set[Path] = set()
        self._prompt_dirs: set[Path] = set()
        self._prompt_denials: set[Path] = set()
        self.code_assistant_blocked = False
        self._attachment_files: frozenset[str] = frozenset()
        self.attachment_versions = AttachmentVersions()

    # ── capability-style grants ──

    @property
    def has_session_grants(self) -> bool:
        return bool(self._session_grants or self._session_dirs or self._attachment_files)

    def has_grant(self, scope: str, requested_scope: str) -> bool:
        key = (scope, requested_scope)
        return key in self._session_grants or key in self._prompt_grants

    def add_grant(self, scope: str, requested_scope: str, grant_scope: str) -> None:
        """Record a grant.  *grant_scope* is ``"prompt"`` or ``"session"``."""
        key = (scope, requested_scope)
        if grant_scope == "session":
            self._session_grants.add(key)
        else:
            self._prompt_grants.add(key)

    def preview_attachment_files(self, paths: object) -> GrantStore:
        """Share existing directory policy but isolate the candidate file snapshot."""

        preview = copy(self)
        preview.attachment_versions = AttachmentVersions()
        preview.replace_attachment_files(paths)
        return preview

    def accept_attachment_files(self, preview: GrantStore) -> None:
        self._attachment_files = preview._attachment_files
        self.attachment_versions.replace(self._attachment_files)

    def replace_attachment_files(self, paths: object) -> None:
        """Trusted host snapshot of exact session-owned attachments, never directories."""
        if not isinstance(paths, list) or len(paths) > 10000:
            raise ValueError("INVALID_ATTACHMENT_FILE_GRANTS")
        checked: set[str] = set()
        for value in paths:
            if not isinstance(value, str) or not value or len(value) > 16384:
                raise ValueError("INVALID_ATTACHMENT_FILE_GRANTS")
            target = Path(value)
            if not target.is_absolute():
                raise ValueError("INVALID_ATTACHMENT_FILE_GRANTS")
            # Admission only parses host metadata. Disk validation belongs to
            # the protected read/write, not the shared ACP event loop.
            # Host paths are canonical. WindowsPath equality would merge distinct
            # files in directories that explicitly enable case sensitivity.
            checked.add(str(target))
        self._attachment_files = frozenset(checked)
        self.attachment_versions.replace(checked)

    def match_unc_attachment(self, target: Path) -> Path | None:
        """Recover the registered spelling before any network I/O. URLs fold only the host."""
        if str(target) in self._attachment_files:
            return target
        host, _, rest = str(target)[2:].partition("\\")
        for registered in self._attachment_files:
            if registered.startswith("\\\\"):
                server, _, suffix = registered[2:].partition("\\")
                if server.lower() == host.lower() and suffix == rest:
                    return Path(registered)
        return None

    def has_attachment_file_grant(self, target: Path, *, for_write: bool = False) -> bool:
        # Only reads may vary the UNC server's case. Keep the share and path exact.
        if not for_write and target.drive.startswith("\\\\"):
            if self.match_unc_attachment(target) is None:
                return False
        elif str(target) not in self._attachment_files:
            return False
        try:
            info = target.stat()
            return (str(target.resolve(strict=True)) == str(target)
                    and stat.S_ISREG(info.st_mode))
        except (OSError, RuntimeError, ValueError):
            return False

    # ── filesystem directory grants ──

    def add_filesystem_dir_grant(self, directory: Path, grant_scope: str) -> None:
        """Allow reads/writes under ``directory`` for the lifetime of *grant_scope*.

        ``directory`` is resolved before storage so equality / containment
        checks are stable against symlinks and ``..`` segments.
        """
        resolved = directory.expanduser().resolve()
        if grant_scope == "session":
            self._session_dirs.add(resolved)
        else:
            self._prompt_dirs.add(resolved)

    def has_filesystem_dir_grant(self, target: Path) -> bool:
        """True if any granted dir equals or contains *target*.

        ``target`` should already be resolved by the caller (the engine does
        this before querying the grant store).
        """
        # Checks may run in a disk worker while the session records a grant.
        # Iterate snapshots rather than live sets that another thread mutates.
        for d in tuple(self._session_dirs):
            if target == d:
                return True
            try:
                target.relative_to(d)
                return True
            except ValueError:
                pass
        for d in tuple(self._prompt_dirs):
            if target == d:
                return True
            try:
                target.relative_to(d)
                return True
            except ValueError:
                pass
        return False

    @staticmethod
    def filesystem_target(request: Mapping[str, object]) -> Path | None:
        path = request.get("path")
        if request.get("scope") != "filesystem" or not path:
            return None
        try:
            return Path(str(path)).expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            return None

    def deny_prompt_path(self, target: Path) -> None:
        """Remember the resolved target across tools, never its siblings."""
        self._prompt_denials.add(target)

    def prompt_path_denied(self, target: Path) -> bool:
        return target in self._prompt_denials

    def clear_prompt_grants(self) -> None:
        """Called at the start of each prompt to reset prompt-level grants."""
        self._prompt_grants.clear()
        self._prompt_dirs.clear()
        self._prompt_denials.clear()
        self.code_assistant_blocked = False

    def apply_permission_grant(
        self, request: Mapping[str, object], grant_scope: str,
    ) -> bool:
        """Apply an approved host decision with the requested scope and lifetime."""
        if grant_scope not in {"prompt", "session"}:
            return False
        support_key = "temporary_supported" if grant_scope == "prompt" else "persistent_supported"
        if request.get(support_key, True) is False:
            return False
        scope = str(request.get("scope") or "")
        requested_scope = str(request.get("requested_scope") or "")
        if scope == "safety":
            # Dangerous-command approval is consumed once by the tool retry.
            return True
        path = str(request.get("path") or "")
        if scope == "filesystem" and path:
            try:
                resolved = Path(path).expanduser().resolve()
                directory = resolved if resolved.is_dir() else resolved.parent
                if "grant_directory" in request and str(directory) != request["grant_directory"]:
                    return False
                self.add_filesystem_dir_grant(directory, grant_scope)
            except (OSError, RuntimeError, ValueError):
                return False
            return True
        if not scope or not requested_scope:
            return False
        self.add_grant(scope, requested_scope, grant_scope)
        return True


# ── Bash helper ──


# Absolute paths: a leading '/' followed by chars that are plausibly part of a
# real filesystem path. We exclude shell/regex metacharacters (`<>$(){};|&`) so
# that fragments embedded in `sed`/HTML/redirects do not get mis-extracted as
# paths (e.g. `/<strong>$1<\/strong>/g`). Backslash is also excluded except
# for a shell-escaped space (`Application\ Support`), which stays part of the
# path and is unescaped after matching.
#
# Prefix `["\']` may anchor a path (e.g. `cp "/tmp/a"`), but only when it is
# an *opening* quote — a closing quote after `"$VAR"` / `"${VAR}"` followed by
# `/slide-*.png` would otherwise produce a phantom `/slide-*.png` absolute
# path. The negative lookbehind `(?<![\w}])` enforces that the quote is not
# preceded by a word char or `}` (variable close).
_ABS_PATH_RE = re.compile(r'(?:^|\s|(?<![\w}])["\'])(\/(?:[^\s"\'\\<>$(){};|&]|\\ )+)')
_TILDE_PATH_RE = re.compile(r'(?:^|\s|["\';=])(~(?:/[^\s"\'\\;|&]*)?)')
_HOME_VAR_RE = re.compile(r'\$(?:HOME\b|\{HOME\})((?:/[^\s"\'\\;|&]*)?)')
_SHELL_PATH_ASSIGNMENT_RE = re.compile(
    r"(?m)(?:^|[;\n]\s*)(?:export\s+)?"
    r"([A-Za-z_][A-Za-z0-9_]*)="
    r"(?:\"([^\"]*)\"|'([^']*)'|([^\s;]+))"
)

# Real shell redirect operators (`>`, `>>`, `2>`, `2>>`, ...). When followed by
# a path, that path is what we want to extract — but we must distinguish a real
# redirect from a `>` that happens to be the closing bracket of an HTML/XML
# tag (e.g. `</strong>/g`). A redirect is preceded by whitespace, start-of-
# string, or an fd digit. We rewrite those to whitespace before extraction so
# the existing whitespace-prefix path regex picks the target up cleanly.
_REDIRECT_RE = re.compile(r'(^|[\s\d])>{1,2}')

# Balanced quoted segments: `"..."` or `'...'`. Used by the quote-aware
# pre-pass so paths containing spaces (e.g. `"/Users/me/Box 工作区/x"`,
# `"C:\Users\foo bar\x"`) get extracted as a single token instead of being
# truncated at the first space by `_ABS_PATH_RE`'s whitespace-bounded char
# class. Non-greedy and matches `"` / `'` symmetrically.
_QUOTED_SEGMENT_RE = re.compile(r'(["\'])([^"\']*?)\1')
_QUOTED_ABSOLUTE_SUFFIX_RE = re.compile(
    r'(["\'])((?:/[^"\']*|\$(?:HOME|\{HOME\})(?:/[^"\']*)?))\1(/[^\s"\'<>;|&]*)'
)

# Windows-style absolute path: drive letter + `:` + `\` or `/`.
_WIN_DRIVE_RE = re.compile(r'^[A-Za-z]:[\\/]')

# Unquoted Windows drive paths: `C:\foo\bar` or `D:/foo/bar`. Must be a single
# letter (so `https:` / `file:` URL schemes are not mistaken for drives) at a
# non-word boundary. The wider boundary also supports cmd's escaped quotes
# (`\"D:\path\"`). Stops at whitespace, shell metachars, or quotes; backslash
# IS kept (it's a path separator on Windows, not a shell escape inside an
# unquoted path on cmd/PowerShell). Regular quoted Windows drive paths are
# already handled by the `_QUOTED_SEGMENT_RE` pre-pass.
_WIN_DRIVE_PATH_RE = re.compile(
    r'(?<![A-Za-z0-9])([A-Za-z]:[\\/][^\s"\'<>;|&]*)'
)

# ``cmd.exe`` and its built-ins use slash-prefixed switches (``/d``, ``/c``,
# ``exit /b``). They look like short POSIX absolute paths to
# ``_ABS_PATH_RE`` even though they are command syntax, not filesystem
# resources. Only suppress these ambiguous one-letter tokens when the command
# explicitly invokes the Windows command processor; ``/d`` remains a valid
# path for ordinary POSIX shell commands.
_WINDOWS_CMD_INVOKE_RE = re.compile(
    r'(?:^|[\s;&|])cmd(?:\.exe)?(?=\s|$)',
    re.IGNORECASE,
)
_WINDOWS_CMD_SWITCH_RE = re.compile(
    r'(?<!\S)/(?:[a-z?](?::(?:on|off))?)(?=\s|["\');&|]|$)',
    re.IGNORECASE,
)

# ``exit /b`` is valid cmd syntax even when the command string is passed
# directly instead of being wrapped in ``cmd.exe /c``. In that form the
# general cmd-wrapper check above cannot identify the dialect, but ``/b`` is
# still unambiguously an option to the ``exit`` builtin rather than a path.
_WINDOWS_EXIT_SWITCH_RE = re.compile(
    r'(?P<prefix>(?:^|[\s;&|])exit\s+)/b(?=\s|["\');&|]|$)',
    re.IGNORECASE,
)


def _resolve_home_dir(environment: Mapping[str, str] | None = None) -> str:
    """Return HOME from the subprocess environment when set, else Path.home()."""
    if environment is not None:
        home = environment.get("HOME")
        if isinstance(home, str) and home:
            return home
    return str(Path.home())


def expand_inline_shell_path_variables(
    command: str,
    *,
    environment: Mapping[str, str] | None = None,
) -> str:
    """Expand absolute path variables declared inside one shell command.

    This is intentionally narrower than shell evaluation: only variables
    assigned in the command itself and resolving to absolute filesystem paths
    are substituted. It lets permission analysis understand common Skill
    commands such as ``OUT=/abs/path; mkdir -p "$OUT/assets"`` without reading
    ambient environment values or executing shell code.
    """

    path_vars: dict[str, str] = {}
    if environment is not None:
        scratch_dir = environment.get("BOX_AGENT_SCRATCH_DIR")
        if isinstance(scratch_dir, str) and scratch_dir.strip() and os.path.isabs(scratch_dir):
            path_vars["BOX_AGENT_SCRATCH_DIR"] = scratch_dir
            path_vars["env:BOX_AGENT_SCRATCH_DIR"] = scratch_dir
    home = _resolve_home_dir(environment)

    def substitute_known(value: str) -> str:
        for name, resolved in path_vars.items():
            value = re.sub(
                rf"\$\{{{re.escape(name)}\}}|\${re.escape(name)}\b",
                lambda _m, r=resolved: r,
                value,
            )
        return value

    for match in _SHELL_PATH_ASSIGNMENT_RE.finditer(command):
        name = match.group(1)
        raw_value = next(
            (value for value in match.groups()[1:] if value is not None),
            "",
        )
        expanded = substitute_known(raw_value)
        if expanded == "~" or expanded.startswith("~/"):
            expanded = home + expanded[1:]
        else:
            expanded = os.path.expanduser(expanded)
        if expanded in ("$HOME", "${HOME}"):
            expanded = home
        elif expanded.startswith("$HOME/"):
            expanded = home + expanded[5:]
        elif expanded.startswith("${HOME}/"):
            expanded = home + expanded[7:]
        if os.path.isabs(expanded):
            path_vars[name] = expanded

    return substitute_known(command)

# sed/perl-style substitution: `s<delim>pattern<delim>replacement<delim>[flags]`.
# Stripped before path extraction so the regex bodies of `sed 's/.../.../g'`,
# `perl -pe 's|...|...|'` etc. don't get scanned for absolute paths.
# Defined once in `safety.py` (argument-boundary aware); see the comment there.
_SED_SUBST_RE = _SAFETY_SED_SUBST_RE

# Bare system roots that almost never represent a real user write/read target.
# When the regex catches one of these (typically because of shell punctuation
# like `cd /; ls` collapsing to `/` after rstrip), we drop it rather than
# triggering a permission denial that confuses both the LLM and the user.
_SYSTEM_ROOT_NOISE: frozenset[str] = frozenset({
    "/",
    "/.",
    "/bin", "/sbin", "/usr", "/etc", "/var", "/opt", "/lib", "/lib64",
    "/proc", "/sys", "/run", "/boot", "/dev",
    "/private", "/Library", "/System", "/Applications",
    "/cores", "/Volumes", "/Network", "/tmp",
})


def _classify_quoted_path(body: str, home: str) -> str | None:
    """Return the absolute path a quoted token resolves to, or None.

    Supports POSIX absolute (`/...`), Windows drive letter (`C:\\...`,
    `C:/...`), bare `~`, `~/...`, bare `$HOME`, and `$HOME/...`. The body
    may contain spaces — the caller is responsible for having already
    pulled it from a balanced quoted segment.
    """
    if not body:
        return None
    if body.startswith("/"):
        return body
    if _WIN_DRIVE_RE.match(body):
        return body
    if body == "~":
        return home
    if body.startswith("~/") or body.startswith("~\\"):
        return home + body[1:]
    if body in ("$HOME", "${HOME}"):
        return home
    if body.startswith(("$HOME/", "$HOME\\")):
        return home + body[5:]
    if body.startswith(("${HOME}/", "${HOME}\\")):
        return home + body[7:]
    return None


_MUTATING_SHELL_COMMAND_RE = re.compile(
    r"\b(cp|mv|rsync|tee|dd|install|scp|tar\s+.*-x|sed\s+-i)\b"
)

_SOFFICE_REFERENCES = frozenset({
    "$BOX_AGENT_SOFFICE", "${BOX_AGENT_SOFFICE}",
    "${BOX_AGENT_SOFFICE:-soffice}", "${BOX_AGENT_SOFFICE:-libreoffice}",
})


def _expand_soffice_fallback(
    word: str, expanded: str, raw_word: str | None, known_variables: tuple[tuple[str, str], ...],
) -> str:
    # The shell inspector already preserves quoting and local assignments for
    # ordinary references. Only its unsupported, exact host fallback needs
    # resolving here, using bindings from this invocation, never ambient env.
    if word.startswith("${BOX_AGENT_SOFFICE:-") and expanded == word:
        if raw_word in {word, f'"{word}"'}:
            return dict(known_variables).get("BOX_AGENT_SOFFICE") or word.split(":-", 1)[1][:-1]
        if raw_word is None:
            raise ValueError("Cannot verify LibreOffice path: unknown shell quoting")
    return expanded


def _soffice_path_argument(value: str) -> str:
    """Decode LibreOffice's local file URLs without exempting them from scope checks."""
    if any(char in value for char in ("\x00", "\r", "\n", "\t")):
        raise ValueError("Cannot verify LibreOffice path: unresolved or invalid path argument")
    if value.lower().startswith("file:"):
        uri = urlsplit(value)
        if (
            uri.netloc.lower() not in {"", "localhost"}
            or uri.query
            or uri.fragment
            or re.search(r"%(?![0-9a-fA-F]{2})", uri.path)
        ):
            raise ValueError("Cannot verify LibreOffice path: expected a local file URL")
        value = unquote(uri.path, errors="strict")
        if os.name == "nt" and re.match(r"^/[A-Za-z]:/", value):
            value = value[1:]
        if not Path(value).is_absolute() or any(char in value for char in ("\x00", "\r", "\n", "\t")):
            raise ValueError("Cannot verify LibreOffice path: expected an absolute local file URL")
    elif re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", value):
        raise ValueError("Cannot verify LibreOffice path: expected a filesystem path")
    return value


def attachment_command_may_write(
    command: str, target: str, workspace_dir: str | None,
    *, environment: dict[str, str] | None = None,
) -> bool:
    """An unknown command is not evidence that a selected original is read-only.

    Output redirects are checked separately by the shell operand scanner.
    """
    from .python_shell_inspection import python_attachment_readonly

    inspection = inspect_shell_command(command, environment=environment)
    if inspection.ambiguous_regions or inspection.substitutions or not inspection.invocations:
        return True
    readers = {'cat', 'head', 'tail', 'wc', 'ls', 'stat', 'pwd', 'grep', 'diff',
               'echo', 'printf', 'true', 'false', 'cd'}
    for invocation in inspection.invocations:
        if invocation.prefix or invocation.indirect:
            return True
        # A workspace executable such as ./cat need not be the system utility.
        executable = invocation.executable
        if '/' in executable:
            if executable.rsplit('/', 1)[0] not in {'/bin', '/usr/bin'}:
                return True
            executable = executable.rsplit('/', 1)[1]
        if executable in readers and not invocation.dynamic_executable_sources:
            continue
        if len(inspection.invocations) == 1:
            return not python_attachment_readonly(command, target, workspace_dir)
        return True
    return False


def _workspace_script_writes(invocation, executable, cwd: Path, workspace: Path, selected: Container[str]):
    """Inspect one explicitly invoked local script, never its imports or child scripts."""
    program = Path(executable).name.lower().removesuffix(".exe")
    if program in {"sh", "bash", "zsh", "dash", "node", "perl"} or re.fullmatch(r"python[0-9.]*", program):
        if not invocation.arguments or invocation.arguments[0].startswith("-"):
            return
        operand = invocation.expand_argument(0, invocation.arguments[0])
    elif "/" in executable and executable.endswith((".sh", ".bash", ".py", ".pl", ".js")):
        operand = executable
    else:
        return

    # Do not inspect external paths, devices, pipes or large/binary payloads.
    limit = 65536
    try:
        script = (cwd / operand).resolve(strict=True)
        if not script.is_relative_to(workspace):
            return
        info = script.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
            return
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(script, flags), "rb") as stream:
            if not os.path.samestat(info, os.fstat(stream.fileno())):
                return
            data = stream.read(limit + 1)
        if len(data) > limit or b"\0" in data:
            return
        source = data.decode("utf-8")
    except (OSError, RuntimeError, ValueError):
        return

    # Only classify a literal when it names a selected original. Do not
    # derive any directory grants or follow further scripts from its contents.
    is_shell = program in {"sh", "bash", "zsh", "dash"} or script.suffix in {".sh", ".bash"}
    is_python = program.startswith("python") or script.suffix == ".py"
    literals = set(extract_absolute_paths(source))
    literals.update(match[2] for match in _QUOTED_SEGMENT_RE.finditer(source))
    if is_shell:
        parsed = inspect_shell_command(source)
        literals.update(redirect.expand_target() for redirect in parsed.redirections if ">" in redirect.operator)
        for nested in parsed.invocations:
            literals.update(nested.arguments)
    for literal in literals:
        try:
            target = str((cwd / literal).resolve())
        except (OSError, RuntimeError, ValueError):
            continue
        if target not in selected:
            continue
        if is_python and python_source_readonly(source, target, str(cwd)):
            continue
        if is_shell and not parsed.redirections and not attachment_command_may_write(source, target, str(cwd)):
            continue
        yield target


def extract_relative_shell_paths(
    command: str,
    workspace_dir: str | Path | None,
    *,
    environment: Mapping[str, str] | None = None,
    attachment_files: Container[str] = frozenset(),
) -> dict[str, bool]:
    """Resolve relative operands and record shell path read/write roles.

    Use the shell inspector's quoting, variable and directory-change facts.
    Absolute operands also retain their invocation's role, so a later mutator
    does not turn an earlier directory or executable read into a write.
    This remains a command guard, not a sandbox for arbitrary program code.
    """
    initial = Path(workspace_dir or Path.cwd()).resolve()
    environment = {**(os.environ if environment is None else environment), "PWD": str(initial)}
    inspection = inspect_shell_command(command, environment=environment)
    absolute_paths = set(extract_absolute_paths(command, environment=environment))
    paths: dict[str, bool] = {}
    directories: dict[tuple[str, ...], tuple[Path, ...]] = {(): (initial,)}
    # These builtins cannot create a missing directory. Avoid inventing a
    # successful cd for every missing target when the tree stays unchanged.
    directory_tree_stable = not inspection.ambiguous_regions and all(
        not invocation.prefix
        and invocation.executable.lower() in {
            "cd", "set-location", "echo", "printf", "pwd", "true", "false",
            "write-output", "write-host",
        }
        for invocation in inspection.invocations
    )

    def working_directories(changes: tuple[str, ...]) -> tuple[Path, ...]:
        if changes in directories:
            return directories[changes]
        current = (initial,)
        for change in changes:
            possible: dict[Path, None] = {}
            for cwd in current:
                target = Path(change)
                target = target if target.is_absolute() else cwd / target
                paths.setdefault(str(target), False)
                available = target.is_dir() and os.access(target, os.X_OK)
                if available or not directory_tree_stable:
                    possible[target.resolve()] = None
                if not available:
                    # An earlier command can create it; a failed cd also leaves
                    # the original cwd active when commands use semicolons.
                    possible[cwd] = None
            if len(possible) > 128:
                raise ValueError(
                    "Too many uncertain shell directories; use absolute paths or separate commands"
                )
            current = tuple(possible)
        directories[changes] = current
        return current

    def include_attachment(value: str, changes: tuple[str, ...], *, write: bool = False,
                           pattern: str | None = None) -> None:
        # Check only the operands and explicit shell globs in this invocation.
        # A bare workspace filename can itself be an original.
        if not value or '\x00' in value:
            return
        for cwd in working_directories(changes):
            candidates = (value,)
            if pattern and glob.has_magic(pattern):
                candidates = glob.iglob(pattern, root_dir=cwd)
            for candidate in candidates:
                try:
                    key = str((cwd / candidate).resolve())
                except (OSError, ValueError, RuntimeError):
                    continue
                if key in attachment_files:
                    paths[key] = paths.get(key, False) or write

    def include(
        value: str, changes: tuple[str, ...], *, write: bool = False, force: bool = False,
        absolute: bool = True, path_operand: bool = False,
    ) -> None:
        if value.startswith("-") and not path_operand:
            _, equals, value = value.partition("=")
            if not equals:
                return
        if not value or re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", value):
            return
        path = Path(value)
        if path.is_absolute():
            # Preserve the absolute scanner's language-specific exclusions
            # (sed/awk programs, PDF keys, etc.) when assigning operand roles.
            if absolute and (force or value in absolute_paths):
                paths[value] = paths.get(value, False) or write
            return
        if value.startswith("~") and not path_operand:
            return  # Existing absolute-path extraction expands these operands.
        path_shaped = force or value in {".", ".."} or "/" in value or (
            os.name == "nt" and "\\" in value
        )
        for cwd in working_directories(changes):
            target = cwd / path
            if path_shaped or target.is_symlink():
                key = str(target)
                paths[key] = paths.get(key, False) or write

    if attachment_files:
        # A quoted name inside an interpreter payload is not a shell operand.
        # Match it only against selected originals, including unquoted heredocs.
        literals = {m[2] for m in _QUOTED_SEGMENT_RE.finditer(mask_data_heredoc_bodies(command))}
        for changes in {i.directory_changes for i in inspection.invocations}:
            for literal in literals:
                include_attachment(literal, changes)

    for invocation in inspection.invocations:
        working_directories(invocation.directory_changes)
        executable = invocation.expand_word(invocation.executable_index, invocation.executable)
        soffice_reference = invocation.executable in _SOFFICE_REFERENCES
        if soffice_reference:
            raw = invocation.raw_words[invocation.executable_index] if invocation.raw_words else None
            executable = _expand_soffice_fallback(
                invocation.executable, executable, raw, invocation.known_variables,
            )
        include(
            executable, invocation.directory_changes,
            absolute=soffice_reference, force=soffice_reference,
        )
        name = Path(invocation.executable).name.lower().removesuffix(".exe")
        soffice_name = Path(executable).name.lower().removesuffix(".exe")
        soffice = soffice_reference or soffice_name in {"soffice", "libreoffice"} or (
            environment is not None and executable == environment.get("BOX_AGENT_SOFFICE")
        )
        if soffice and UNRESOLVED_DIRECTORY in invocation.directory_changes:
            raise ValueError("Cannot verify LibreOffice path: unresolved working directory; use a separate Bash call")
        if name in {"echo", "printf", "write-output", "write-host"} and (
            not attachment_files or invocation.executable in {"echo", "printf", "write-output", "write-host"}
        ):
            continue  # Their arguments are text; redirections are checked below.
        if attachment_files:
            for cwd in working_directories(invocation.directory_changes):
                for target in _workspace_script_writes(invocation, executable, cwd, initial, attachment_files):
                    paths[target] = True
            for literal in python_argument_literals(command, inspection, invocation):
                include_attachment(literal, invocation.directory_changes)
        changes_directory = name in {"cd", "set-location", "pushd"}
        writes = not changes_directory and bool(
            _MUTATING_SHELL_COMMAND_RE.search(invocation.raw_segment)
            or (
                executable != invocation.executable
                and _MUTATING_SHELL_COMMAND_RE.search(" ".join((executable, *invocation.arguments)))
            )
        )
        symbolic_target = None
        if name == "ln" and any(
            arg == "--symbolic" or (arg.startswith("-") and not arg.startswith("--") and "s" in arg)
            for arg in invocation.arguments
        ):
            # A symbolic-link target is stored as text relative to the link's
            # parent, not read relative to the command cwd.
            symbolic_target = next(
                (i for i, arg in enumerate(invocation.arguments) if not arg.startswith("-")), None,
            )
        soffice_output = False
        soffice_outdir = False
        for index, argument in enumerate(invocation.arguments):
            if index == symbolic_target:
                continue
            expanded = invocation.expand_argument(index, argument)
            if attachment_files and expanded:
                include_attachment(expanded, invocation.directory_changes, write=writes,
                                   pattern=invocation.expand_argument(index, argument, glob_pattern=True))
                if '=' in expanded:
                    include_attachment(expanded.partition('=')[2], invocation.directory_changes, write=writes)
            soffice_argument = argument in _SOFFICE_REFERENCES
            if soffice_argument:
                word_index = invocation.executable_index + 1 + index
                raw = invocation.raw_words[word_index] if word_index < len(invocation.raw_words) else None
                expanded = _expand_soffice_fallback(argument, expanded, raw, invocation.known_variables)
            if soffice:
                try:
                    expanded = invocation.resolve_argument(index, argument)
                except ValueError as exc:
                    raise ValueError("Cannot verify LibreOffice path: unresolved shell argument") from exc
                previous = (
                    invocation.expand_argument(index - 1, invocation.arguments[index - 1])
                    if index else None
                )
                output = previous in {"--outdir", "-outdir"} or expanded.startswith(("--outdir=", "-outdir="))
                profile = expanded.startswith("-env:UserInstallation=")
                file_url = expanded.lower().startswith("file:")
                if output or profile or file_url:
                    value = (
                        expanded.split("=", 1)[1]
                        if profile or expanded.startswith(("--outdir=", "-outdir=")) else expanded
                    )
                    if output:
                        soffice_outdir = bool(value)
                    include(
                        _soffice_path_argument(value), invocation.directory_changes,
                        write=output or profile, force=True, path_operand=True,
                    )
                    continue
                if expanded in {"--convert-to", "-convert-to", "--print-to-file", "-print-to-file"}:
                    soffice_output = True
            include(
                expanded, invocation.directory_changes,
                write=writes,
                force=changes_directory or soffice_argument or (soffice and Path(expanded).is_absolute()),
                path_operand=soffice and not expanded.startswith("-"),
            )
        if soffice_output and not soffice_outdir:
            # Both batch modes write to the invocation's cwd without --outdir.
            include(".", invocation.directory_changes, write=True, force=True)
    for redirect in inspection.redirections:
        if redirect.operator.endswith("&") and (redirect.target.isdigit() or redirect.target == "-"):
            continue
        target = redirect.expand_target()
        if attachment_files and redirect.operator not in {'<<', '<<-', '<<<'}:
            include_attachment(target, redirect.directory_changes, write='>' in redirect.operator,
                               pattern=redirect.target_glob_pattern())
        soffice_target = redirect.target in _SOFFICE_REFERENCES
        if soffice_target:
            target = _expand_soffice_fallback(
                redirect.target, target, redirect.raw_target, redirect.known_variables,
            )
        include(target, redirect.directory_changes, write=">" in redirect.operator, force=soffice_target)
    return paths


def extract_absolute_paths(
    command: str,
    *,
    environment: Mapping[str, str] | None = None,
) -> list[str]:
    """Extract absolute paths from a shell command (best-effort).

    Handles literal absolute paths (/...), tilde paths (~/...), and
    $HOME/${HOME} paths ($HOME/...). Tilde and $HOME are expanded to the real
    home directory. Deduplicates results.

    Quoted segments (`"..."`, `'...'`) are handled by a pre-pass so paths
    containing spaces — e.g. `cat "/Users/me/Box 工作区/file.txt"` or
    `Get-Content "C:\\Users\\foo bar\\x"` — are kept whole rather than
    truncated at the first space. Windows drive letter paths are only
    detected inside quotes.
    """
    seen: set[str] = set()
    paths: list[str] = []
    home = _resolve_home_dir(environment)

    # Strip sed/perl substitution expressions first so the regex bodies don't
    # get mis-parsed as absolute paths (e.g. the `/g` flag at the end of
    # `sed 's|a|b|g'` or the literal `/` delimiters in `s/foo/bar/`).
    command = mask_data_heredoc_bodies(command)
    command = expand_inline_shell_path_variables(command, environment=environment)
    # Normalize shell tokens such as `"/abs/root"/slide-*.png` into one
    # quoted path before the quote-aware extractor runs. Otherwise consuming
    # the quoted prefix leaves a phantom `/slide-*.png` absolute path behind.
    command = _QUOTED_ABSOLUTE_SUFFIX_RE.sub(
        lambda match: (
            f'{match.group(1)}{match.group(2).rstrip("/")}'
            f'{match.group(3)}{match.group(1)}'
        ),
        command,
    )
    sanitized = _SED_SUBST_RE.sub(
        " ",
        mask_openssl_subject_args(
            mask_readonly_awk_programs(
                mask_readonly_sed_programs(mask_python_non_path_literals(command))
            )
        ),
    )

    sanitized = _WINDOWS_EXIT_SWITCH_RE.sub(r'\g<prefix> ', sanitized)

    if _WINDOWS_CMD_INVOKE_RE.search(command):
        sanitized = _WINDOWS_CMD_SWITCH_RE.sub(" ", sanitized)

    # Quote-aware pre-pass: extract absolute paths from `"..."` / `'...'`
    # bodies, then replace the entire quoted span (including the quote
    # chars) with whitespace so the downstream regex doesn't double-match
    # and so the lookbehind `(?<![\w}])["\']` heuristics aren't confused.
    def _consume_quoted(m: re.Match) -> str:
        body = m.group(2)
        expanded = _classify_quoted_path(body, home)
        if expanded is not None and expanded not in _SYSTEM_ROOT_NOISE \
                and expanded not in ("/dev/null", "/dev/stdin",
                                     "/dev/stdout", "/dev/stderr"):
            if expanded not in seen:
                seen.add(expanded)
                paths.append(expanded)
            return " " * (m.end() - m.start())
        return m.group(0)

    sanitized = _QUOTED_SEGMENT_RE.sub(_consume_quoted, sanitized)

    # Normalize real shell redirects (`>`, `>>`, `2>`) to whitespace so the
    # path immediately following them is picked up via the whitespace-prefix
    # branch of `_ABS_PATH_RE`. We do this only for redirects preceded by
    # whitespace/SOL/fd-digit so that `>` inside an HTML/XML tag like
    # `</strong>/g` is left alone (and therefore not treated as a path
    # boundary).
    sanitized = _REDIRECT_RE.sub(lambda m: m.group(1) + " ", sanitized)

    for m in _ABS_PATH_RE.finditer(sanitized):
        p = m.group(1).replace("\\ ", " ").rstrip(";")
        if p in ("/dev/null", "/dev/stdin", "/dev/stdout", "/dev/stderr"):
            continue
        # Drop bare system roots that almost certainly came from shell
        # punctuation collapsing the regex match (e.g. `cd /; ls` →  "/").
        # These are not real targets the AI is trying to access.
        if p in _SYSTEM_ROOT_NOISE:
            continue
        if p not in seen:
            seen.add(p)
            paths.append(p)

    for m in _TILDE_PATH_RE.finditer(sanitized):
        raw = m.group(1)  # e.g. "~" or "~/Downloads"
        suffix = raw[1:]  # strip leading ~
        expanded = home + suffix
        if expanded not in seen:
            seen.add(expanded)
            paths.append(expanded)

    for m in _HOME_VAR_RE.finditer(sanitized):
        suffix = m.group(1)  # e.g. "" or "/file.txt"
        expanded = home + suffix
        if expanded not in seen:
            seen.add(expanded)
            paths.append(expanded)

    # Unquoted Windows drive-letter paths (`C:\…`, `D:/…`). Quoted variants
    # are already consumed by the quote-aware pre-pass. Backslash-trailing
    # punctuation that some shells append (e.g. `;`) is stripped.
    for m in _WIN_DRIVE_PATH_RE.finditer(sanitized):
        p = m.group(1).rstrip(";")
        if p not in seen:
            seen.add(p)
            paths.append(p)

    return paths
