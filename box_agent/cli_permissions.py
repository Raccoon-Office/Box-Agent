"""CLI permission negotiator — interactive terminal prompt."""

from __future__ import annotations

import asyncio
from pathlib import Path

from .cli_input import read_choice, turn_stopped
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
        self._prompt_lock = asyncio.Lock()

    async def ask_code_assistant(self, assistant, tool_call, options):
        """Display the assistant's own alternatives without creating a Box grant."""
        # ACP permits concurrent requests. Serialize the question and its
        # answer together so that the next title cannot obscure this choice.
        async with self._prompt_lock:
            if turn_stopped():
                return None
            return await self._ask_code_assistant(assistant, tool_call, options)

    async def _ask_code_assistant(self, assistant, tool_call, options):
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
        async with self._prompt_lock:
            if turn_stopped():
                return False
            return await self._negotiate(permission_request)

    async def _negotiate(self, permission_request: dict) -> bool:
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


async def _prompt_choice() -> str:
    return await read_choice("\n   请选择: ") or ""
