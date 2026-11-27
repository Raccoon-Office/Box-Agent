"""CLI permission negotiator — interactive terminal prompt."""

from __future__ import annotations

import asyncio
import sys
from _thread import LockType
from pathlib import Path
from threading import Lock

from .tools.permissions import GrantStore


class CLIPermissionNegotiator:
    """In-band permission negotiation via interactive terminal prompt.

    When a tool is denied with a ``permission_request``, this negotiator
    asks the user in the terminal whether to grant access.

    Filesystem grants are recorded at directory granularity (parent of the
    requested path, or the path itself when it is already a directory) —
    mirroring the ACP negotiator and matching the spec: "approve / allow
    once" only opens the *containing directory*, not the entire user_home.
    Memory grants continue to use the capability-level grant table.
    """

    def __init__(self, grant_store: GrantStore, stdin_lock: LockType | None = None) -> None:
        self._store = grant_store
        self._stdin_lock = stdin_lock if stdin_lock is not None else Lock()

    async def negotiate(self, permission_request: dict) -> bool:
        scope = permission_request.get("scope", "")
        requested_scope = permission_request.get("requested_scope", "")
        path = permission_request.get("path", "")
        command = permission_request.get("command", "")
        is_safety_request = scope == "safety"

        # Dedup: filesystem requests look up directory grants; other
        # capabilities use the legacy (scope, requested_scope) table.
        target = None
        if scope == "filesystem" and path:
            target = await asyncio.to_thread(GrantStore.filesystem_target, permission_request)
            if target is not None and self._store.prompt_path_denied(target):
                return False
            if target is not None and self._store.has_filesystem_dir_grant(target):
                return True
        elif not is_safety_request and self._store.has_grant(scope, requested_scope):
            return True

        reason = permission_request.get("reason", "")
        temporary_supported = permission_request.get("temporary_supported", True) is not False
        persistent_supported = permission_request.get("persistent_supported", True) is not False

        menu = ["", "\033[1m\033[33m🔒 权限申请\033[0m"]
        if path:
            menu.append(f"   路径: \033[36m{path}\033[0m")
        if command:
            menu.append(f"   命令: \033[36m{command}\033[0m")
        menu.extend((f"   原因: {reason}", ""))
        choices: dict[str, str] = {}
        next_choice = 1
        if temporary_supported:
            key = str(next_choice)
            choices[key] = "prompt"
            menu.append(f"   \033[1m[{key}]\033[0m 仅本次允许")
            next_choice += 1
        if persistent_supported:
            key = str(next_choice)
            choices[key] = "session"
            menu.append(f"   \033[1m[{key}]\033[0m 始终允许（本次会话）")
            next_choice += 1
        reject_key = str(next_choice)
        choices[reject_key] = "reject"
        menu.append(f"   \033[1m[{reject_key}]\033[0m 拒绝")

        choice = await _prompt_choice(self._stdin_lock, menu)
        selected = choices.get(choice, "reject")

        if selected in ("prompt", "session"):
            grant_lifetime = selected
            label = "仅本次" if selected == "prompt" else "本次会话"
            if scope == "filesystem" and path:
                grant_dir = _derive_grant_dir(path)
                if grant_dir is None:
                    print("\033[31m   ✗ 无法解析路径，已拒绝\033[0m\n")
                    return False
                self._store.add_filesystem_dir_grant(grant_dir, grant_lifetime)
            elif not is_safety_request:
                self._store.add_grant(scope, requested_scope, grant_lifetime)
            print(f"\033[32m   ✓ 已允许（{label}）\033[0m\n")
            return True
        if choice == reject_key and target is not None:
            self._store.deny_prompt_path(target)
        print("\033[31m   ✗ 已拒绝\033[0m\n")
        return False


def _derive_grant_dir(path: str) -> Path | None:
    """Return the directory that should be opened by a filesystem grant.

    For an existing directory, that directory itself; otherwise the
    parent of the resolved target. ``None`` if the path cannot be
    resolved (rare — bad characters or filesystem error).
    """
    try:
        resolved = Path(path).expanduser().resolve()
    except (OSError, RuntimeError):
        return None
    if resolved.is_dir():
        return resolved
    return resolved.parent


def _read_with_echo() -> str:
    """Read a line from stdin with echo forcibly enabled.

    prompt_toolkit may leave the terminal in raw mode (no echo) after
    its prompt session returns.  We restore canonical mode + echo via
    termios before calling ``input()``, then put the old state back.
    """
    prompt_text = "\n   请选择: "

    try:
        import termios
    except ImportError:
        return input(prompt_text).strip()

    try:
        fd = sys.stdin.fileno()
        old_attrs = termios.tcgetattr(fd)
        new_attrs = old_attrs.copy()
        new_attrs[3] |= termios.ECHO | termios.ICANON
        termios.tcsetattr(fd, termios.TCSANOW, new_attrs)
    except (termios.error, OSError):
        # Redirected stdin uses plain input.
        return input(prompt_text).strip()

    try:
        return input(prompt_text).strip()
    finally:
        termios.tcsetattr(fd, termios.TCSANOW, old_attrs)


async def _prompt_choice(stdin_lock: LockType, menu: list[str]) -> str:
    """Own the terminal from menu display through line input and mode restoration."""
    def read_choice() -> str:
        with stdin_lock:
            print("\n".join(menu), flush=True)
            return _read_with_echo()

    try:
        return await asyncio.get_running_loop().run_in_executor(None, read_choice)
    except (EOFError, KeyboardInterrupt):
        return ""
