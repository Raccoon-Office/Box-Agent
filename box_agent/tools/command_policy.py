"""Additional per-prompt command grants supplied by the authenticated host."""
from __future__ import annotations

import asyncio
import os
import re
import shlex
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from .base import ToolInvocationContext, ToolResult
from .bash_tool import BashOutputResult, BashTool
from .safety import trusted_runtime_executable_references
from .shell_inspection import ShellInvocation, inspect_shell_command

_POLICY_TIMEOUT = 6.0
_DENIAL_MESSAGES = {
    "zh": "企业命令行策略限制了这条命令，本次未执行。",
    "en": "Your organization's command policy blocked this command. It was not run.",
    "ja": "組織のコマンドポリシーにより、このコマンドは実行されませんでした。",
}
Reader = Callable[[], Awaitable[dict[str, Any]]]
_policy: ContextVar[tuple[Reader | None, str]] = ContextVar("command_policy", default=(None, "zh"))
_pending_approval: ContextVar[tuple[BashTool, dict] | None] = ContextVar("command_approval", default=None)


@contextmanager
def bind_policy(reader: Reader | None, *, ui_language: str = "zh") -> Iterator[None]:
    token = _policy.set((reader, ui_language))
    try:
        yield
    finally:
        _policy.reset(token)


def _name(program: str) -> str:
    if os.name == "nt":
        return re.sub(r"\.(exe|com|cmd|bat)$", "", program.replace("\\", "/").casefold())
    return program


def _entry_matches(entry: str, invocation: ShellInvocation, program: str, *, posix: bool, deny: bool) -> bool:
    # A bare executable covers all arguments. A command with arguments covers only those words.
    candidates = {program}
    if deny:
        candidates.add(program.rsplit("/", 1)[-1])
    if _name(entry) in candidates:
        return True
    if not any(c.isspace() for c in entry):
        return False
    words = shlex.split(entry, posix=posix)
    if not words or _name(words[0]) not in candidates:
        return False
    expected = words[1:]
    if not expected:
        return True
    actual = [invocation.resolve_argument(i, arg) for i, arg in enumerate(invocation.arguments)]
    return expected == (actual[:len(expected)] if deny else actual)


def _source_grants(rule: dict, invocation: ShellInvocation, program: str, *, posix: bool) -> bool:
    # Programs and arguments must come from the same role/department.
    for source in rule["sources"]:
        scope = source["scope"]
        programs = scope["programs"]
        if programs is not None and not any(
            _entry_matches(p, invocation, program, posix=posix, deny=False) for p in programs
        ):
            continue
        arguments = scope.get("arguments", "")
        if arguments == "":
            return True
        expected = shlex.split(arguments, posix=posix)
        actual = [invocation.resolve_argument(i, arg) for i, arg in enumerate(invocation.arguments)]
        if expected == actual:
            return True
    return False


def _invocation_allowed(rules: list, invocation: ShellInvocation, program: str, *, posix: bool) -> bool:
    granted = False
    for rule in rules:
        deny = rule["mode"] == "deny"
        listed = any(
            _entry_matches(entry, invocation, program, posix=posix, deny=deny)
            for entry in rule["commands"]
        )
        if deny and listed:
            return False
        # Grants from different sources add up, but a later explicit denial still wins.
        if (deny or listed) and not granted:
            granted = _source_grants(rule, invocation, program, posix=posix)
    return granted


def _valid_rule(rule: dict) -> bool:
    def words(values: list) -> bool:
        return isinstance(values, list) and all(isinstance(v, str) and v.strip() for v in values)

    return (
        rule["type"] == "command" and rule["enabled"] is True and rule["usable"] is True
        and rule["mode"] in ("allow", "deny") and bool(rule["commands"]) and words(rule["commands"])
        and isinstance(rule["sources"], list) and bool(rule["sources"])
        and all(
            (source["scope"]["programs"] is None or words(source["scope"]["programs"]))
            and isinstance(source["scope"].get("arguments", ""), str)
            for source in rule["sources"]
        )
    )


def _denied(command: str, environment: Mapping[str, str] | None, rules: list, posix: bool) -> bool:
    # Only an authoritative managed response can deny. An empty list means no grants.
    if not all(_valid_rule(rule) for rule in rules):
        return False
    if not rules:
        return True
    inspection = inspect_shell_command(command, posix=posix, environment=environment)
    if inspection.ambiguous_regions:
        return False
    for item in inspection.invocations:
        program = item.executable
        if item.dynamic_executable_sources:
            if program not in trusted_runtime_executable_references(environment):
                continue
            resolved = item.resolve_word(item.executable_index, program)
            name = program.strip("${}%").split(":-", 1)[0]
            if not environment or resolved != environment.get(name) or name in inspection.assigned_variables:
                continue
            program = os.path.basename(resolved)
        if not _invocation_allowed(rules, item, _name(program), posix=posix):
            return True
    return False


class PolicyBashTool(BashTool):
    """Optional ACP policy at the tool boundary, independent of session completion."""

    def approve_permission_request(self, permission_request: dict[str, Any]) -> None:
        # Core supplies the approval in the retry task just before invoke(). Don't
        # publish it to the shared tool if this attempt is denied or cancelled.
        _pending_approval.set((self, permission_request))

    async def _invoke_validated(
        self, arguments: dict[str, Any], *, context: ToolInvocationContext | None,
    ) -> ToolResult:
        approval = _pending_approval.get()
        if approval is not None:
            _pending_approval.set(None)
        reader, ui_language = _policy.get()
        if reader is not None:
            # Wait only for the decision. A stalled host cancellation must not hold up Bash.
            check = asyncio.create_task(self._check_policy(reader, arguments["command"]))
            try:
                done, _ = await asyncio.wait({check}, timeout=_POLICY_TIMEOUT)
            finally:
                if not check.done():
                    check.cancel()
            if done and not check.cancelled() and check.result():
                error = _DENIAL_MESSAGES.get(ui_language, _DENIAL_MESSAGES["zh"])
                result = BashOutputResult(success=False, error=error, stdout="", stderr=error, exit_code=1)
                result._invocation_rejected = True
                return result
        if approval is not None and approval[0] is self:
            super().approve_permission_request(approval[1])
        return await super()._invoke_validated(arguments, context=context)

    async def _check_policy(self, reader: Reader, command: str) -> bool:
        try:
            response = await reader()
            if response.get("status") != "managed" or not isinstance(response.get("rules"), list):
                return False
            return await asyncio.to_thread(
                _denied, command, self._command_environment(), response["rules"],
                not self.is_windows or self._bundled_win_bash is not None,
            )
        except Exception:
            # Policy is optional. The normal Bash checks and approvals still run.
            return False
