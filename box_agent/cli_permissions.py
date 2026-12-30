"""CLI permission negotiator — interactive terminal prompt."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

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

    def __init__(self, grant_store: GrantStore) -> None:
        self._store = grant_store

    async def ask_code_assistant(self, assistant, tool_call, options):
        """Display the assistant's own alternatives without creating a Box grant."""
        from acp import schema

        print(f"\n{assistant} · {tool_call.title!r}")
        for location in tool_call.locations or ():
            print(repr(location.path))
        if tool_call.raw_input is not None:
            print(repr(tool_call.raw_input))
        for block in tool_call.content or ():
            print(repr(block))
        for number, option in enumerate(options, 1):
            print(f"   [{number}] {option.name!r}")
        choice = await _prompt_choice()
        for number, option in enumerate(options, 1):
            if choice == str(number):
                return schema.RequestPermissionResponse(outcome=schema.AllowedOutcome(
                    outcome="selected", option_id=option.option_id,
                ))
        return schema.RequestPermissionResponse(outcome=schema.DeniedOutcome(outcome="cancelled"))

    async def negotiate(self, permission_request: dict) -> bool:
        scope = permission_request.get("scope", "")
        requested_scope = permission_request.get("requested_scope", "")
        path = permission_request.get("path", "")
        command = permission_request.get("command", "")
        is_safety_request = scope == "safety"
        code_assistant = requested_scope == "code_assistant"
        if code_assistant:
            if not is_safety_request or self._store.code_assistant_blocked or not command or not path:
                return False
            # Block concurrent prompts and keep a denial until the next user input.
            self._store.code_assistant_blocked = True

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
        persistent_supported = not code_assistant and permission_request.get("persistent_supported", True) is not False

        print()
        print("\033[1m\033[33m🔒 权限申请\033[0m")
        if path:
            print(f"   路径: \033[36m{repr(path) if code_assistant else path}\033[0m")
        if command:
            label = "将要发送的任务" if code_assistant else "命令"
            print(f"   {label}: \033[36m{repr(command) if code_assistant else command}\033[0m")
        print(f"   原因: {reason}")
        print()
        choices: dict[str, str] = {}
        next_choice = 1
        if temporary_supported:
            key = str(next_choice)
            choices[key] = "prompt"
            print(f"   \033[1m[{key}]\033[0m 仅本次允许")
            next_choice += 1
        if persistent_supported:
            key = str(next_choice)
            choices[key] = "session"
            print(f"   \033[1m[{key}]\033[0m 始终允许（本次会话）")
            next_choice += 1
        reject_key = str(next_choice)
        choices[reject_key] = "reject"
        print(f"   \033[1m[{reject_key}]\033[0m 拒绝")

        choice = await _prompt_choice()
        selected = choices.get(choice, "reject")

        if selected in ("prompt", "session"):
            if code_assistant:
                self._store.code_assistant_blocked = False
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

        fd = sys.stdin.fileno()
        old_attrs = termios.tcgetattr(fd)
        try:
            new_attrs = termios.tcgetattr(fd)
            # Enable ECHO and ICANON (canonical / cooked mode)
            new_attrs[3] |= termios.ECHO | termios.ICANON
            termios.tcsetattr(fd, termios.TCSADRAIN, new_attrs)
            return input(prompt_text).strip()
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)
    except (ImportError, termios.error, OSError):
        # Non-POSIX or no tty — fall back to plain input
        return input(prompt_text).strip()


async def _prompt_choice() -> str:
    """Read the user's permission choice asynchronously.

    Runs ``_read_with_echo`` in a thread-pool executor so the async
    event loop is not blocked while waiting for user input.
    """
    loop = asyncio.get_event_loop()
    try:
        return await loop.run_in_executor(None, _read_with_echo)
    except (EOFError, KeyboardInterrupt):
        return ""
