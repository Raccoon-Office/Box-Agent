"""Shell command execution tool with background process management.

Supports both bash (Unix/Linux/macOS) and PowerShell (Windows).
"""

from __future__ import annotations

import asyncio
import logging
import math
import ntpath
import os
import platform
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import Field, model_validator

from .permissions import local_permission_request
from ..config import ToolsConfig
from ..payload_privacy import redact_diagnostic_text
from .chat_references import bash_chat_mutation_error
from .base import Tool, ToolResult, current_tool_run_control, tool_cancellation_requested
from .process_cleanup import await_cleanup, start_cleanup
from .bash_windows_job import create_owned_windows_subprocess
from .argument_limits import MAX_BASH_COMMAND_CHARS
from .pptx_safety import (
    detect_pptx_image_status_command_bypass,
    detect_pptx_self_check_bypass,
)
from .runtime import bundled_win_bash, managed_python_shell_command
from .shell_inspection import inspect_shell_command
from .owned_file_cleanup import OwnedFileCleanup
from .skill_scratch import (
    SKILL_SCRATCH_ENV,
    SessionSkillScratch,
    SkillScratchUnavailable,
    try_prepare_scratch,
)
from .safety import (
    backup_file,
    builtin_skill_command_write_error,
    detect_dangerous_command,
    detect_invalid_runtime_executable_syntax,
    detect_scope_escape,
    extract_rm_targets,
    is_safe_scratch_cleanup,
    trusted_runtime_executable_references,
)

if TYPE_CHECKING:
    from .permissions import PermissionEngine

log = logging.getLogger(__name__)

# Maximum stdout+stderr payload retained in a single bash tool result. Beyond
# this we keep the beginning and end and add a marker guiding the model to
# narrow the command. Motivated by a live incident where two `rg` full-tree
# searches returned 3.7M chars combined and the next LLM request exceeded its
# context limit. The marker itself is intentionally additional to this payload
# budget. This mirrors Hermes terminal's 50K, 40%-head/60%-tail policy.
MAX_BASH_OUTPUT_CHARS = 50_000
_BACKGROUND_READ_CHUNK_BYTES = 64 * 1024
_BACKGROUND_MEMORY_BYTES = 256 * 1024
_MAX_BACKGROUND_WAIT_SECONDS = 300
_BACKGROUND_EXIT_CHECK_SECONDS = 0.05
_MAX_RETAINED_COMPLETED_SHELLS = 128
_DEFAULT_TOOLS_CONFIG = ToolsConfig()
BASH_LIFETIME_TURN = "turn"
BASH_LIFETIME_RUNTIME = "runtime"
_BASH_LIFETIMES = frozenset({BASH_LIFETIME_TURN, BASH_LIFETIME_RUNTIME})
_FOREGROUND_PROCESS_TREE_MEMORY_LIMIT_BYTES = 2 * 1024 * 1024 * 1024
_FOREGROUND_RESOURCE_POLL_SECONDS = 0.5
_PROCESS_CLEANUP_TIMEOUT = 5.0


def _truncate_bash_output(text: str, label: str, limit: int = MAX_BASH_OUTPUT_CHARS) -> tuple[str, int]:
    """Truncate bash output to ``limit`` payload chars using head 40% + tail 60%.

    Returns ``(truncated_text, dropped_chars)``. Empty / short-enough text is
    returned unchanged with ``dropped_chars == 0``.

    The middle marker embeds an actionable hint (use narrower patterns,
    ``head -N``, ``rg -m N``, ...) so the model sees the guidance in the
    same visual position where it would otherwise conclude "no more matches
    beyond here" mid-scroll.
    """
    if not text or len(text) <= limit:
        return text, 0
    head_n = limit * 2 // 5
    tail_n = limit - head_n
    dropped = len(text) - limit
    head, tail = text[:head_n], text[-tail_n:]
    marker = (
        f"\n\n...[{label} truncated: dropped {dropped:,} chars "
        f"(showing first {head_n:,} + last {tail_n:,} of {len(text):,}). "
        f"Tip: use narrower search patterns, `rg -m N`, or restrict the "
        f"search path; cap displayed lines with `head -N` on POSIX or "
        f"`Select-Object -First N` on PowerShell.]...\n\n"
    )
    return head + marker + tail, dropped


def _truncate_bash_streams(
    stdout: str,
    stderr: str,
    limit: int = MAX_BASH_OUTPUT_CHARS,
) -> tuple[str, str, int]:
    """Apply one shared payload budget to a command's stdout and stderr.

    Small outputs preserve the structured streams. Oversized output is first
    formatted exactly as the model would see it, then truncated as one unit so
    stdout and stderr cannot each consume a separate 50K allowance. The
    bounded combined representation is returned in ``stdout``; ``raw_output``
    metadata tells hosts that the original streams were combined.
    """
    combined = stdout
    if stderr:
        combined += f"\n[stderr]:\n{stderr}"
    if len(combined) <= limit:
        return stdout, stderr, 0
    truncated, dropped = _truncate_bash_output(combined, "combined stdout/stderr", limit)
    return truncated, "", dropped


def _format_bash_result_content(
    stdout: str,
    stderr: str,
    *,
    bash_id: str | None = None,
    lifetime: str | None = None,
    status: str | None = None,
    exit_code: int | None = 0,
) -> str:
    """Format Bash streams once for host display or shared persistence."""

    output = stdout
    if stderr:
        output += f"\n[stderr]:\n{stderr}"
    if bash_id:
        output += f"\n[bash_id]:\n{bash_id}"
    if lifetime:
        output += f"\n[lifetime]:\n{lifetime}"
        output += (
            "\n[will_survive_turn_end]:\n"
            f"{'true' if lifetime == BASH_LIFETIME_RUNTIME else 'false'}"
        )
    if status:
        output += f"\n[status]:\n{status}"
    if exit_code is not None and (status or exit_code):
        output += f"\n[exit_code]:\n{exit_code}"
    return output or "(no output)"


# Shells supporting the explicit pipeline failure contract.
_PIPEFAIL_SHELLS = frozenset({"bash", "zsh", "ksh"})


def _query_exit_outcome(command: str, exit_code: int, stderr: str) -> str | None:
    """Recognize exit 1 only when it belongs to one unambiguous query.

    Pipelines, wrappers and conditionals can fail for unrelated reasons. Keep
    their native failure status rather than guessing from the last command.
    """
    if exit_code != 1 or stderr:
        return None
    inspected = inspect_shell_command(command.strip(), posix=True)
    if (
        inspected.has_control_operators
        or inspected.substitutions
        or inspected.redirections
        or inspected.ambiguous_regions
        or len(inspected.invocations) != 1
    ):
        return None
    invocation = inspected.invocations[0]
    if invocation.prefix or invocation.indirect or invocation.dynamic_executable_sources:
        return None
    name = invocation.executable
    if name in {"grep", "rg"}:
        return "no_matches"
    if name == "diff":
        return "differences"
    return None


_LARK_CLI_RE = re.compile(
    r"(?:\blark-cli(?:\.(?:cmd|exe))?\b|\$BOX_AGENT_LARK_CLI\b|\$\{BOX_AGENT_LARK_CLI\}|%BOX_AGENT_LARK_CLI%)",
    re.IGNORECASE,
)
_LARK_USER_FLAG_RE = re.compile(r"--as(?:=|\s+)user\b", re.IGNORECASE)
_LARK_BOT_FLAG_RE = re.compile(r"--as(?:=|\s+)bot\b", re.IGNORECASE)
_LARK_BOT_ONLY_RE = re.compile(r"--(?:identity|auth)(?:=|\s+)bot-only\b", re.IGNORECASE)
_LARK_USER_DEFAULT_RE = re.compile(r"--identity(?:=|\s+)user-default\b", re.IGNORECASE)
_LARK_CONFIG_BIND_RE = re.compile(r"\bconfig\s+bind\b", re.IGNORECASE)
_LARK_STRICT_MODE_RE = re.compile(r"\bconfig\s+strict-mode\b", re.IGNORECASE)
_LARK_COMMAND_SEPARATOR_RE = re.compile(r"&&|\|\||[;\n|]")
_LARK_CLI_ENV_ASSIGNMENT_RE = re.compile(
    r"^(?:export\s+|set\s+)BOX_AGENT_LARK_CLI\s*=",
    re.IGNORECASE,
)
_DINGTALK_DWS_RE = re.compile(
    r"(?:\bdws(?:\.(?:cmd|exe))?\b|\$BOX_AGENT_DINGTALK_CLI\b|\$\{BOX_AGENT_DINGTALK_CLI\}|%BOX_AGENT_DINGTALK_CLI%)",
    re.IGNORECASE,
)
_DINGTALK_DWS_EXECUTABLE_NAMES = frozenset({"dws", "dws.exe", "dws.cmd"})
_DINGTALK_CONTROL_FLAGS = frozenset({
    "--profile",
    "--client-id",
    "--client-secret",
    "--client_id",
    "--client_secret",
})
_DINGTALK_CONTROL_ENV_ASSIGNMENT_RE = re.compile(
    r"^(?:DWS|DINGTALK)_(?:PROFILE|CLIENT_ID|CLIENT_SECRET)=",
    re.IGNORECASE,
)
_OBSIDIAN_COMMAND_SEPARATOR_RE = re.compile(r"&&|\|\||[;\n|]")
_OBSIDIAN_CLI_NAMES = frozenset({"obsidian", "obsidian.exe", "obsidian.cmd"})
_OBSIDIAN_WRITE_COMMANDS = frozenset({
    "create",
    "append",
    "prepend",
    "open",
    "daily",
    "daily:read",
    "daily:append",
    "daily:prepend",
    "delete",
    "move",
    "rename",
    "property:set",
})
_SAFETY_SCOPE = "safety"
_DANGEROUS_COMMAND_SCOPE = "dangerous_command"


def _is_shell_output_redirect_path(command: str, path: str) -> bool:
    """Return whether *path* is the target of a shell output redirect."""
    # A space in the extracted path may be written as a shell-escaped `\ `.
    escaped = re.escape(path).replace(r"\ ", r"(?: |\\ )")
    return (
        re.search(
            rf"(?:^|[\s;|&])\d*>{{1,2}}\s*['\"]?{escaped}"
            rf"(?:['\"]|(?=\s|;|\||&|$))",
            command,
        )
        is not None
    )


def _path_requires_write_permission(command: str, path: str) -> bool:
    """Classify one extracted path instead of upgrading the whole command.

    File-descriptor redirects such as ``2>&1`` have no filesystem target and
    therefore never turn a referenced script into a write. Mutating utilities
    remain conservative because their source/destination grammar varies by
    platform and flags.
    """
    from .permissions import _MUTATING_SHELL_COMMAND_RE

    return bool(_MUTATING_SHELL_COMMAND_RE.search(command)) or _is_shell_output_redirect_path(
        command, path
    )


def _resolve_login_shell() -> str:
    """Resolve Bash regardless of the user's interactive shell.

    The tool and bundled Skills advertise Bash syntax. In particular, zsh's
    equals expansion and glob rules must not change that execution contract.
    The inherited environment still supplies the user's prepared PATH.
    """
    shell = os.environ.get("SHELL", "")
    candidates = (shell, "/bin/bash", "/usr/bin/bash", shutil.which("bash") or "")
    for candidate in candidates:
        if candidate and os.path.basename(candidate) == "bash" and os.access(candidate, os.X_OK):
            return candidate
    raise RuntimeError("BASH_NOT_FOUND: the bash tool requires Bash on Unix")


def _detect_lark_user_mode_violation(command: str) -> str | None:
    """Reject lark-cli calls that can switch away from user identity.

    officev3 treats Feishu as a user-authorized integration.  The agent may
    receive bundled ``lark-cli`` through PATH, but it must not mutate the
    user's global CLI workspace into bot-only/strict bot mode.
    """
    for raw_part in _LARK_COMMAND_SEPARATOR_RE.split(command):
        part = raw_part.strip()
        if _LARK_CLI_ENV_ASSIGNMENT_RE.match(part):
            continue
        cli_match = _LARK_CLI_RE.search(part)
        if not cli_match:
            continue
        lowered = part.lower()
        cli_args = part[cli_match.end() :].lstrip()
        # A quoted absolute executable path leaves its closing quote immediately
        # after the regex match, for example `"C:\\...\\lark-cli.cmd" auth login`.
        # Normalize only that boundary so setup/OAuth commands are classified by
        # their real first argument on Windows as well as POSIX hosts.
        cli_args = cli_args.lstrip("'\"").lstrip()

        if _LARK_BOT_FLAG_RE.search(part):
            return "lark-cli bot identity is disabled in officev3 local-agent sessions; use `--as user`."
        if _LARK_BOT_ONLY_RE.search(part):
            return "lark-cli bot-only binding is disabled; officev3 requires user identity."
        if _LARK_STRICT_MODE_RE.search(part):
            return "lark-cli strict-mode changes are disabled; the product owns Feishu identity policy."
        if _LARK_CONFIG_BIND_RE.search(part) and not _LARK_USER_DEFAULT_RE.search(part):
            return "lark-cli config bind must not change Feishu to bot-only; use user-default identity or product settings."

        # Diagnostics, setup, and OAuth commands either do not accept --as or
        # are specifically how user identity is obtained.
        if (
            "--help" in lowered
            or re.search(r"\s(?:--version|-v)\b", lowered)
            or re.match(r"(?:auth|config|schema|doctor|update)\b", cli_args, re.IGNORECASE)
            or re.match(r"skills(?:\s+(?:list|read)\b|\s*$)", cli_args, re.IGNORECASE)
        ):
            continue

        if not _LARK_USER_FLAG_RE.search(part):
            return "lark-cli business commands must pass `--as user` in officev3 local-agent sessions."
    return None


def _detect_dingtalk_workspace_violation(command: str) -> str | None:
    """Allow only the officev3-supported DWS surface for the current OAuth profile.

    DWS persists its own profile/configuration.  Changing that control plane or
    invoking raw APIs would let an agent escape the desktop product's consent
    and scope model, so the runtime—not the UI prompt—enforces this allowlist.
    """
    def is_dws_executable(token: str) -> bool:
        if token in {
            "$BOX_AGENT_DINGTALK_CLI",
            "${BOX_AGENT_DINGTALK_CLI}",
            "%BOX_AGENT_DINGTALK_CLI%",
        }:
            return True
        # `os.path.basename` does not understand the opposite platform's path
        # separator, so normalize first. OfficeV3 deliberately passes the
        # bundled absolute path here on macOS/Windows.
        base = token.replace("\\", "/").rsplit("/", 1)[-1].lower()
        return base in _DINGTALK_DWS_EXECUTABLE_NAMES

    def mentions_dws(value: str) -> bool:
        if bool(
            _DINGTALK_DWS_RE.search(value)
            or _DINGTALK_DWS_RE.search(re.sub(r"\\([A-Za-z])", r"\1", value))
        ):
            return True
        # Dynamic executable construction may split the spelling across quotes,
        # parameter expansions, or static printf escapes. Normalize only for
        # evidence that a dynamic command may target DWS; ordinary static
        # invocations still use the exact executable-name check above.
        normalized = re.sub(
            r"\\([0-7]{3})",
            lambda match: chr(int(match.group(1), 8)),
            value,
        )
        normalized = re.sub(
            r"\$(?:[A-Za-z_][A-Za-z0-9_]*|\{[^}\n]+\}|[@*#?$!0-9_-])",
            "",
            normalized,
        )
        normalized = re.sub(r"[^A-Za-z]", "", normalized).casefold()
        normalized = re.sub(r"(?:echo|printf)", "", normalized)
        return "dws" in normalized

    inspection = inspect_shell_command(
        command,
        posix=platform.system() != "Windows",
    )
    dws_invocations = [
        invocation
        for invocation in inspection.invocations
        if is_dws_executable(invocation.executable)
    ]
    if any(mentions_dws(region) for region in inspection.ambiguous_regions):
        return "DWS command could not be parsed and is blocked by the DingTalk integration policy."

    # A substitution used as the executable can assemble `dws` from fragments
    # with no complete policy keyword visible before execution. Fail closed;
    # substitutions used only in assignments or arguments remain allowed.
    dynamic_invocations = [
        invocation
        for invocation in inspection.invocations
        if invocation.dynamic_executable_sources
        and not is_dws_executable(invocation.executable)
    ]
    if any(
        mentions_dws(invocation.dynamic_executable_evidence)
        for invocation in dynamic_invocations
    ):
        return (
            "Dynamic executable construction with DWS evidence is "
            "disabled by the DingTalk integration policy."
        )
    if not dws_invocations:
        return None
    if (
        inspection.has_control_operators
        or inspection.substitutions
        or any(invocation.indirect for invocation in dws_invocations)
    ):
        return (
            "Shell chaining and command substitution are disabled for DWS commands. "
            "Run one allowed DWS command directly."
        )

    invocation = dws_invocations[0]
    tokens = list(invocation.words)
    dws_index = invocation.executable_index
    prefix = tokens[:dws_index]
    if any(_DINGTALK_CONTROL_ENV_ASSIGNMENT_RE.match(token) for token in prefix):
        return "DWS OAuth profile and client credentials are managed by officev3 and cannot be overridden by the agent."
    if prefix:
        # Do not let a shell prefix replace PATH or otherwise turn a bare `dws`
        # invocation into an arbitrary binary. OfficeV3 supplies either `dws`,
        # its absolute bundled path, or $BOX_AGENT_DINGTALK_CLI directly.
        return "DWS command must invoke the bundled `dws` binary directly."

    raw_args = tokens[dws_index + 1 :]
    if any(
        token.split("=", 1)[0].lower() in _DINGTALK_CONTROL_FLAGS
        for token in raw_args
    ):
        return "DWS OAuth profile and client credentials are managed by officev3 and cannot be overridden by the agent."

    # `-v` is DWS verbose mode, not a version query. Only standalone version
    # invocations bypass the command allowlist.
    if raw_args in (["--version"], ["version"]):
        return None
    # Help does not perform a business operation, including e.g. `auth login --help`.
    if "--help" in raw_args or "-h" in raw_args:
        return None

    args = [token.lower() for token in raw_args if not token.startswith("-")]
    if not args:
        return None
    if args[:2] == ["auth", "status"]:
        return None
    if args[0] in {"auth", "profile", "config", "skill", "skills", "plugin", "plugins", "upgrade", "update", "api", "raw"}:
        return "DWS authentication, profile/configuration, skill/plugin, upgrade, and raw API commands are managed by officev3 and cannot be run by the agent."

    allowed = (
        (args[0] == "doc" and len(args) >= 2 and args[1] in {"search", "list", "read", "create", "update"})
        or (args[:3] in (["wiki", "space", "list"], ["wiki", "node", "list"]))
        or (
            args[0] == "drive"
            and len(args) >= 2
            and args[1] in {"list", "list-spaces", "info", "download", "upload", "mkdir"}
        )
    )
    if not allowed:
        return (
            "This DWS command is outside the officev3 DingTalk v1 scope. Only document/wiki/drive "
            "reads, `doc create`/`doc update`, and `drive upload`/`drive mkdir` are allowed."
        )
    return None


def _detect_obsidian_cli_violation(command: str) -> str | None:
    """Reject direct Obsidian writes/opens that should go through native tools."""
    for raw_part in _OBSIDIAN_COMMAND_SEPARATOR_RE.split(command):
        part = raw_part.strip()
        if not part:
            continue
        try:
            tokens = shlex.split(part, posix=platform.system() != "Windows")
        except ValueError:
            continue
        if not tokens:
            continue

        # Diagnostics are allowed through bash.
        if len(tokens) >= 2 and tokens[0] in {"which", "where"} and os.path.basename(tokens[1]).lower() in _OBSIDIAN_CLI_NAMES:
            continue

        exe_index = None
        for index, token in enumerate(tokens):
            if token in {"env", "command"}:
                continue
            if "=" in token and not token.startswith("-"):
                continue
            base = os.path.basename(token).lower()
            if base in _OBSIDIAN_CLI_NAMES or token in {"$BOX_AGENT_OBSIDIAN_CLI", "${BOX_AGENT_OBSIDIAN_CLI}", "%BOX_AGENT_OBSIDIAN_CLI%"}:
                exe_index = index
            break
        if exe_index is None:
            continue

        args = tokens[exe_index + 1 :]
        if not args:
            continue
        first = args[0].lower()
        if first in {"help", "--help", "-h", "version", "--version", "-v"}:
            continue
        if first in _OBSIDIAN_WRITE_COMMANDS:
            return (
                "Obsidian 写入、打开或修改命令必须通过原生工具执行；"
                "请改用 `obsidian_create_note`、`obsidian_update_note` 或 `obsidian_daily_note`。"
            )
    return None


def _safety_approval_key(command: str, risk: str) -> str:
    return f"{_DANGEROUS_COMMAND_SCOPE}\0{risk}\0{command}"


def _dangerous_command_permission_request(command: str, risk: str) -> dict[str, Any]:
    return local_permission_request({
        "type": "permission_request",
        "scope": _SAFETY_SCOPE,
        "requested_scope": _DANGEROUS_COMMAND_SCOPE,
        "path": "",
        "reason": f"Dangerous command detected: {risk}",
        "temporary_supported": True,
        "persistent_supported": False,
        "persistent_label": "",
        "command": command,
        "risk": risk,
    })


class BashOutputResult(ToolResult):
    """Bash command execution result with separated stdout and stderr.

    Inherits from ToolResult which provides:
    - success: bool
    - content: str (used for formatted output message, auto-generated from stdout/stderr)
    - error: str | None (used for error messages)
    """

    stdout: str = Field(description="The command's standard output")
    stderr: str = Field(description="The command's standard error output")
    exit_code: int | None = Field(description="The command's exit code, if known")
    status: str | None = Field(default=None, description="Background shell status")
    bash_id: str | None = Field(default=None, description="Shell process ID (only when run_in_background=True)")
    lifetime: str | None = Field(
        default=None,
        description="Background process lifetime: turn or runtime",
    )

    @model_validator(mode="after")
    def format_content(self) -> "BashOutputResult":
        """Auto-format content from stdout and stderr if content is empty."""
        self.content = _format_bash_result_content(
            self.stdout,
            self.stderr,
            bash_id=self.bash_id,
            lifetime=self.lifetime,
            status=self.status,
            exit_code=self.exit_code,
        )
        outcome = (self.raw_output or {}).get("command_outcome")
        if self.success and outcome in {"no_matches", "differences"}:
            label = "No matches found" if outcome == "no_matches" else "Differences found"
            self.content = f"{label} (normal query result; exit code 1).\n{self.content}"
        return self


class _BackgroundOutputBuffer:
    """Unread bytes, spilling to a private temporary file above the RAM budget."""

    def __init__(self) -> None:
        self._stream = None
        self.size = 0
        self._readable = 0

    def append(self, data: bytes) -> None:
        if not data:
            return
        if self._stream is None:
            self._stream = tempfile.SpooledTemporaryFile(max_size=_BACKGROUND_MEMORY_BYTES)
        self._stream.seek(0, os.SEEK_END)
        self._stream.write(data)
        last_newline = data.rfind(b"\n")
        if last_newline >= 0:
            self._readable = self.size + last_newline + 1
        self.size += len(data)

    def finish(self) -> None:
        """Expose the final unterminated line once reading has stopped."""
        self._readable = self.size

    def take_lines(self) -> list[str]:
        if not self._readable:
            return []
        stream = self._stream
        stream.seek(0)
        data = stream.read(self._readable)
        remaining = self.size - self._readable
        replacement = None
        try:
            if remaining:
                replacement = tempfile.SpooledTemporaryFile(max_size=_BACKGROUND_MEMORY_BYTES)
                # An unfinished line can itself be large. Preserve it without
                # materializing the tail in RAM during a poll of earlier lines.
                while chunk := stream.read(_BACKGROUND_READ_CHUNK_BYTES):
                    replacement.write(chunk)
        except BaseException:
            if replacement is not None:
                replacement.close()
            raise
        stream.close()
        self._stream = replacement
        self.size = remaining
        self._readable = 0
        text = data.decode("utf-8", errors="replace")
        if text.endswith("\n"):
            text = text[:-1]
        return text.split("\n")

    def close(self) -> None:
        if self._stream is not None:
            self._stream.close()
        self._stream = None
        self.size = self._readable = 0


class BackgroundShell:
    """Process state and consumable output owned by BackgroundShellManager."""

    def __init__(
        self,
        bash_id: str,
        command: str,
        process: "asyncio.subprocess.Process",
        start_time: float,
        owner_id: str | None = None,
        lifetime: str = BASH_LIFETIME_TURN,
    ):
        self.bash_id = bash_id
        self.command = command
        self.process = process
        self.start_time = start_time
        self.owner_id = owner_id
        self.lifetime = lifetime
        self._output = _BackgroundOutputBuffer()
        self._output_ready = asyncio.Event()
        self._finished = asyncio.Event()
        self._termination_task: asyncio.Task | None = None
        self.output_error: str | None = None
        self.completed_at: float | None = None
        self.status = "running"
        self.exit_code: int | None = None

    def add_output(self, line: str):
        """Add new output line."""
        self.append_output((line + "\n").encode("utf-8"))

    def append_output(self, data: bytes) -> None:
        self._output.append(data)
        if b"\n" in data:
            self._output_ready.set()

    def finish_output(self) -> None:
        self._output.finish()
        self._output_ready.set()

    async def read_output(self, filter_pattern: str | None, wait_seconds: float, wait_for: str) -> list[str]:
        """Wait for output or shell exit without cancelling the independent pipe reader."""
        deadline = time.monotonic() + wait_seconds
        while self.status == "running":
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            # A child can inherit stdout and keep both read() and an earlier
            # process.wait() pending after the shell has exited. Check asyncio's
            # cached returncode only during a query. The monitor still owns EOF.
            exited = self.process.returncode is not None
            event = self._finished
            if wait_for == "output" and not exited:
                lines = self.get_new_output(filter_pattern)
                if lines:
                    return lines
                event = self._output_ready
            try:
                await asyncio.wait_for(event.wait(), min(remaining, _BACKGROUND_EXIT_CHECK_SECONDS))
            except asyncio.TimeoutError:
                # Give buffered final bytes one interval to drain on fast exit.
                # A descendant holding the pipe must not delay us past that.
                if exited:
                    break
        if self.exit_code is None and self.process.returncode is not None:
            self.update_status(False, self.process.returncode)
        return self.get_new_output(filter_pattern)

    def get_new_output(self, filter_pattern: str | None = None) -> list[str]:
        """Get new output since last check, optionally filtered by regex."""
        new_lines = self._output.take_lines()
        if self.status == "running":
            self._output_ready.clear()

        if filter_pattern:
            try:
                pattern = re.compile(filter_pattern)
                new_lines = [line for line in new_lines if pattern.search(line)]
            except re.error:
                # Invalid regex, return all lines
                pass

        return new_lines

    def update_status(self, is_alive: bool, exit_code: int | None = None):
        """Update process status."""
        if not is_alive:
            # The reader can reap a killed child before process-tree cleanup returns.
            if self.output_error:
                self.status = "error"
            elif self._termination_task is not None and not self._termination_task.done():
                self.status = "terminated"
            elif self.status != "terminated":
                self.status = "completed" if exit_code == 0 else "failed"
            self.exit_code = exit_code
            self.completed_at = time.monotonic()
            self._finished.set()
            self._output_ready.set()
        else:
            self.status = "running"

    async def terminate(self):
        """Terminate the background process and its whole subtree.

        Delegates to ``BashTool._kill_process_tree`` — same tree-kill logic
        used by the foreground timeout path. Without this, a Windows
        background command whose wrapper spawned children (e.g. a Python
        server that forked workers) would leave orphans holding the merged
        stdout pipe alive after ``bash_kill``; on Unix ``terminate()`` alone
        (SIGTERM to the wrapper) misses grandchildren the same way.
        """
        # Always target the process group. The shell wrapper may already have
        # exited while a backgrounded grandchild still owns the group and its
        # stdout pipe; checking only ``returncode`` would miss that orphan.
        await BashTool._kill_process_tree(self.process)
        self.status = "terminated"
        self.update_status(False, self.process.returncode)


def _background_output_result(shell: BackgroundShell, stdout: str) -> BashOutputResult:
    """Bound the display while keeping the complete consumed batch for persistence."""
    original_chars = len(stdout)
    complete_content = _format_bash_result_content(
        stdout, "", bash_id=shell.bash_id, lifetime=shell.lifetime, status=shell.status, exit_code=shell.exit_code,
    )
    stdout, _stderr, dropped = _truncate_bash_streams(stdout, "")
    raw_output = None
    if dropped:
        raw_output = {
            "dropped_chars": dropped,
            "original_stdout_chars": original_chars,
            "original_stderr_chars": 0,
            "streams_combined": False,
            "max_output_chars": MAX_BASH_OUTPUT_CHARS,
        }
        log.warning(
            "bash/background_output_truncated bash_id=%s stdout_dropped=%d",
            shell.bash_id, dropped,
        )
    error = shell.output_error
    diagnostic_dropped = 0
    if error:
        # Failed tool messages use error alone in model history. Preserve
        # consumed output and known exit status within the foreground budget.
        diagnostic, diagnostic_dropped = _truncate_bash_output(complete_content, "error context", limit=8_000)
        error = f"{error}\n{diagnostic}"
    return BashOutputResult(
        success=shell.output_error is None,
        error=error,
        stdout=stdout,
        stderr="",  # Background shells combine stdout/stderr.
        exit_code=shell.exit_code,
        status=shell.status,
        bash_id=shell.bash_id,
        lifetime=shell.lifetime,
        raw_output=raw_output,
        persistence_content=complete_content if dropped or diagnostic_dropped else None,
    )


class BackgroundShellManager:
    """Manager for all background shell processes."""

    _shells: dict[str, BackgroundShell] = {}
    _monitor_tasks: dict[str, asyncio.Task] = {}

    @classmethod
    def add(cls, shell: BackgroundShell) -> None:
        """Add a background shell to management."""
        cls._shells[shell.bash_id] = shell
        cls._prune_completed()

    @classmethod
    def _prune_completed(cls) -> None:
        """Keep a bounded history without discarding unread output or services."""
        completed = sorted(
            (shell for shell in cls._shells.values()
             if shell.status in {"completed", "failed"}
             and not shell._output.size
             and shell.process.returncode is not None
             and shell.bash_id not in cls._monitor_tasks),
            key=lambda shell: shell.completed_at or shell.start_time,
        )
        excess = len(completed) - _MAX_RETAINED_COMPLETED_SHELLS
        for shell in completed:
            if excess <= 0:
                break
            if job := getattr(shell.process, "_box_agent_windows_job", None):
                try:
                    if job.active_processes():
                        continue
                except OSError:
                    continue  # Retain ownership when liveness is unknown.
            if not sys.platform.startswith("win"):
                # The wrapper may have exited while a child service still uses
                # its process group, even when that child closed stdout.
                try:
                    os.killpg(shell.process.pid, 0)
                except ProcessLookupError:
                    pass
                except OSError:
                    continue  # Unknown ownership/liveness: retain the handle.
                else:
                    continue
            cls._remove(shell.bash_id)
            excess -= 1

    @classmethod
    def get(
        cls, bash_id: str, owner_id: str | None = None
    ) -> BackgroundShell | None:
        """Get a background shell by ID."""
        shell = cls._shells.get(bash_id)
        if shell is not None and owner_id is not None and shell.owner_id != owner_id:
            return None
        return shell

    @classmethod
    def get_available_ids(
        cls,
        owner_id: str | None = None,
        *,
        lifetime: str | None = None,
    ) -> list[str]:
        """Get all available bash IDs."""
        return [
            bash_id
            for bash_id, shell in cls._shells.items()
            if (owner_id is None or shell.owner_id == owner_id)
            and (lifetime is None or shell.lifetime == lifetime)
        ]

    @classmethod
    def _remove(cls, bash_id: str, *, preserve_output: bool = False) -> None:
        """Remove a background shell from management (internal use only)."""
        if bash_id in cls._shells:
            shell = cls._shells.pop(bash_id)
            if job := getattr(shell.process, "_box_agent_windows_job", None):
                job.close()
            if not preserve_output:
                shell._output.close()

    @classmethod
    async def start_monitor(cls, bash_id: str) -> None:
        """Start monitoring a background shell's output."""
        shell = cls.get(bash_id)
        if not shell:
            return

        async def monitor():
            try:
                process = shell.process
                # Chunk reads handle arbitrarily long lines and drain buffered
                # bytes even if the process exited before this task ran.
                if process.stdout:
                    while chunk := await process.stdout.read(_BACKGROUND_READ_CHUNK_BYTES):
                        shell.append_output(chunk)
                shell.finish_output()
                returncode = await process.wait()
                shell.update_status(is_alive=False, exit_code=returncode)
                if job := getattr(process, "_box_agent_windows_job", None):
                    if not job.active_processes():
                        job.close()
            except Exception as e:
                shell.output_error = f"Failed to read background output: {e}"
                shell.update_status(False, shell.process.returncode)
                log.warning("bash/background_read_failed bash_id=%s error=%s", bash_id, e)
            finally:
                shell.finish_output()
                cls._monitor_tasks.pop(bash_id, None)
                cls._prune_completed()

        task = asyncio.create_task(monitor())
        cls._monitor_tasks[bash_id] = task

    @classmethod
    async def _settle_monitor(cls, shell: BackgroundShell) -> None:
        """Drain the killed process before releasing its temporary output file."""
        task = cls._monitor_tasks.get(shell.bash_id)
        if task is None:
            return
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=2)
        except asyncio.TimeoutError:
            shell.output_error = "Timed out draining background output after termination"
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            cls._monitor_tasks.pop(shell.bash_id, None)

    @classmethod
    async def terminate(
        cls, bash_id: str, owner_id: str | None = None, *, preserve_output: bool = False,
    ) -> BackgroundShell:
        """Terminate a background shell and clean up all resources.

        Args:
            bash_id: The unique identifier of the background shell

        Returns:
            The terminated BackgroundShell object

        Raises:
            ValueError: If shell not found
        """
        shell = cls.get(bash_id, owner_id)
        if not shell:
            raise ValueError(f"Shell not found: {bash_id}")

        task = shell._termination_task
        if not hasattr(shell, "_cleanup_control"):
            shell._cleanup_control = current_tool_run_control()
        if task is None or (task.done() and (task.cancelled() or task.exception() is not None)):
            task = shell._termination_task = start_cleanup(
                cls._terminate_shell(shell, preserve_output=preserve_output),
                name="bash-background-cleanup", owner=("bash", id(shell)),
                control=shell._cleanup_control,
            )
        try:
            await await_cleanup(task, timeout=_PROCESS_CLEANUP_TIMEOUT)
        except BaseException:
            if preserve_output:
                # An interrupted bash_kill will never consume its final output.
                def release_output(done: asyncio.Task) -> None:
                    if not done.cancelled() and done.exception() is None:
                        shell._output.close()
                task.add_done_callback(release_output)
            raise
        return shell

    @classmethod
    async def _terminate_shell(cls, shell: BackgroundShell, *, preserve_output: bool) -> None:
        bash_id = shell.bash_id

        # A stopped reader cannot drain a paused pipe. Close that pipe before
        # process.wait(), which can otherwise wait for pipe EOF after exit.
        reader = cls._monitor_tasks.get(bash_id)
        if reader is None or reader.done():
            transport = getattr(shell.process, "_transport", None)
            pipe = transport.get_pipe_transport(1) if transport is not None else None
            if pipe is not None:
                pipe.close()

        # Terminate the process
        await shell.terminate()

        # Settle the reader before closing its output file. bash_kill consumes
        # the final bytes; lifecycle cleanup closes them without materializing.
        try:
            try:
                await cls._settle_monitor(shell)
            finally:
                # A failed/cancelled reader can leave a paused pipe open after
                # the child exits. Process has no public close API; explicitly
                # release its asyncio transport rather than relying on GC.
                # Normal readers have already drained the final output above.
                transport = getattr(shell.process, "_transport", None)
                if transport is not None:
                    transport.close()
                    await asyncio.sleep(0)  # Run queued pipe-close callbacks.
        except BaseException:
            cls._remove(bash_id)
            raise
        cls._remove(bash_id, preserve_output=preserve_output)

    @classmethod
    async def terminate_owner(
        cls,
        owner_id: str,
        *,
        lifetime: str | None = None,
    ) -> list[str]:
        """Terminate and forget every background process owned by one session."""
        bash_ids = cls.get_available_ids(owner_id, lifetime=lifetime)
        if not bash_ids:
            return []

        results = await asyncio.gather(
            *(cls.terminate(bash_id, owner_id) for bash_id in bash_ids),
            return_exceptions=True,
        )
        terminated: list[str] = []
        for bash_id, result in zip(bash_ids, results):
            if isinstance(result, BaseException):
                log.warning(
                    "bash/session_cleanup_failed owner_id=%s bash_id=%s error=%s",
                    owner_id,
                    bash_id,
                    result,
                )
                continue
            terminated.append(bash_id)
        return terminated

    @classmethod
    async def terminate_all(cls) -> list[str]:
        """Terminate every managed background process before runtime exit."""
        bash_ids = cls.get_available_ids()
        if not bash_ids:
            return []

        results = await asyncio.gather(
            *(cls.terminate(bash_id) for bash_id in bash_ids),
            return_exceptions=True,
        )
        terminated: list[str] = []
        for bash_id, result in zip(bash_ids, results):
            if isinstance(result, BaseException):
                log.warning(
                    "bash/runtime_cleanup_failed bash_id=%s error=%s",
                    bash_id,
                    result,
                )
                continue
            terminated.append(bash_id)
        return terminated


class BashTool(Tool):
    """Execute shell commands in foreground or background.

    Automatically detects OS and uses appropriate shell:
    - Windows: PowerShell
    - Unix/Linux/macOS: bash
    """

    aliases = ("exec", "terminal")
    max_result_size_chars = math.inf

    def __init__(
        self,
        workspace_dir: str | None = None,
        scope_root_dir: str | None = None,
        allow_full_access: bool = True,
        non_interactive: bool = False,
        sandbox_venv_path: str | None = None,
        permission_engine: PermissionEngine | None = None,
        runtime_env: dict[str, str] | None = None,
        process_owner_id: str | None = None,
        bypass_dangerous_command_approval: bool = False,
        default_timeout_seconds: int = (
            _DEFAULT_TOOLS_CONFIG.bash_default_timeout_seconds
        ),
        max_timeout_seconds: int = _DEFAULT_TOOLS_CONFIG.bash_max_timeout_seconds,
        pptx_sync_script_provider: Callable[[], Path | tuple[Path, ...] | None] | None = None,
        builtin_skills_dir: Path | None = None,
        skill_scratch_dir: SessionSkillScratch | None = None,
    ):
        """Initialize BashTool with OS-specific shell detection.

        Args:
            workspace_dir: Working directory for command execution.
                           If provided, all commands run in this directory.
                           If None, commands run in the process's cwd.
            scope_root_dir: Optional security boundary when the command cwd is
                            a nested artifact directory.
            allow_full_access: If False, block commands that escape the workspace.
            non_interactive: If True, never prompt on stdin; dangerous commands
                             return an approval request for the core/host.
            sandbox_venv_path: If set, prepend venv bin to PATH and set VIRTUAL_ENV
                               so subprocess commands use the sandbox Python.
            permission_engine: If provided, use capability-based permission checks.
            runtime_env: Extra runtime environment variables exposed to commands.
            bypass_dangerous_command_approval: If True, skip approval for dangerous
                                                commands in a trusted session.
            default_timeout_seconds: Foreground timeout when the caller omits it.
            max_timeout_seconds: Maximum accepted foreground timeout.
        """
        if default_timeout_seconds < 1:
            raise ValueError("default_timeout_seconds must be positive")
        if max_timeout_seconds < default_timeout_seconds:
            raise ValueError(
                "max_timeout_seconds cannot be lower than default_timeout_seconds"
            )
        self._pptx_sync_script_provider = pptx_sync_script_provider
        self._builtin_skills_dir = builtin_skills_dir
        self._skill_scratch_dir = skill_scratch_dir
        self.default_timeout_seconds = default_timeout_seconds
        self.max_timeout_seconds = max_timeout_seconds
        self.is_windows = platform.system() == "Windows"
        self.shell_name = "PowerShell" if self.is_windows else "bash"
        # Win-only: prefer the PortableGit ``bash.exe`` shipped inside the
        # frozen runtime when available so the LLM can use bash syntax + the
        # unix coreutils that the skills assume. Falls back to PowerShell
        # when the bundle is absent (dev installs / older runtimes).
        # Mac/Linux behavior unchanged.
        self._bundled_win_bash: str | None = None
        self._bundled_win_path_dirs: list[str] = []
        if self.is_windows:
            self._refresh_windows_shell(runtime_env)
            log.info(
                "bash_tool/init shell=%s bundled_bash=%s frozen=%s path_dirs=%s",
                self.shell_name, self._bundled_win_bash,
                getattr(sys, "frozen", False), self._bundled_win_path_dirs,
            )
        # Unix: keep the advertised Bash syntax independent of $SHELL.
        # PATH and managed runtime environment are inherited as before.
        if not self.is_windows:
            self._login_shell = _resolve_login_shell()
        self.workspace_dir = workspace_dir
        self.owned_file_cleanup = OwnedFileCleanup(workspace_dir or ".")
        self.scope_root_dir = scope_root_dir or workspace_dir
        self.allow_full_access = allow_full_access
        self.non_interactive = non_interactive
        self._perm = permission_engine
        self.process_owner_id = process_owner_id
        self._started_background_shell = False
        self.bypass_dangerous_command_approval = bypass_dangerous_command_approval
        self._approved_safety_commands: set[str] = set()
        self._subprocess_env = None
        self._use_login_shell = True
        if sandbox_venv_path or runtime_env or workspace_dir:
            self._subprocess_env = os.environ.copy()
        if sandbox_venv_path:
            self._subprocess_env["VIRTUAL_ENV"] = sandbox_venv_path
            venv_bin = os.path.join(sandbox_venv_path, "bin")
            self._subprocess_env["PATH"] = venv_bin + os.pathsep + self._subprocess_env.get("PATH", "")
            # Don't use login shell when sandbox venv is active — profile
            # scripts (pyenv, asdf, conda) would override the venv PATH.
            self._use_login_shell = False
        if runtime_env:
            if "NPM_CONFIG_PREFIX" in runtime_env:
                for key in tuple(self._subprocess_env):
                    if key.lower() in {"npm_config_prefix", "npm_config_cache"}:
                        self._subprocess_env.pop(key, None)
            self._subprocess_env.update(runtime_env)
        if workspace_dir:
            self._subprocess_env["BOX_AGENT_WORKSPACE_DIR"] = str(Path(workspace_dir).resolve())
        if self._subprocess_env is None and "BOX_AGENT_OUTPUT_DIR" in os.environ:
            self._subprocess_env = os.environ.copy()
        if self._subprocess_env is not None:
            self._subprocess_env.pop("BOX_AGENT_OUTPUT_DIR", None)
            if self._skill_scratch_dir is not None:
                self._subprocess_env.pop(SKILL_SCRATCH_ENV, None)

    def _refresh_windows_shell(self, runtime_env: dict[str, str] | None = None) -> None:
        """Resolve the shell again after the host finishes preparing a runtime."""
        env = runtime_env or os.environ
        if "BOX_AGENT_BUNDLED_BASH" in env:
            candidate = env.get("BOX_AGENT_BUNDLED_BASH")
            bundled = Path(candidate) if candidate and Path(candidate).is_file() else None
        else:
            bundled = bundled_win_bash()
        self._bundled_win_bash = str(bundled) if bundled is not None else None
        self.shell_name = "bash" if bundled is not None else "PowerShell"
        self._bundled_win_path_dirs = []
        sys_root = env.get("SystemRoot") or os.environ.get("SystemRoot") or r"C:\Windows"
        self._powershell_executable = ntpath.join(
            sys_root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe",
        )
        if bundled is not None:
            root = bundled.parent.parent.parent
            # Non-login Bash needs PortableGit's utilities and Windows system tools.
            self._bundled_win_path_dirs = [
                str(root / "usr" / "bin"), str(root / "mingw64" / "bin"),
                str(root / "cmd"), ntpath.join(sys_root, "system32"), sys_root,
                ntpath.join(sys_root, "system32", "Wbem"),
                ntpath.dirname(self._powershell_executable),
            ]

    def update_runtime_env(self, values: dict[str, str | None]) -> None:
        """Update environment values inherited by future subprocesses.

        ACP uses this for turn-scoped provenance such as the accumulated user
        source text.  Existing commands are unaffected; only subprocesses
        created after this call inherit the new values.
        """
        if self._subprocess_env is None:
            self._subprocess_env = os.environ.copy()
        for key, value in values.items():
            if key == "BOX_AGENT_OUTPUT_DIR":
                log.warning("BOX_AGENT_OUTPUT_DIR is deprecated and ignored")
                self._subprocess_env.pop(key, None)
                continue
            if value is None:
                self._subprocess_env.pop(key, None)
            elif isinstance(value, str):
                self._subprocess_env[key] = value
        if not self.is_windows and isinstance(values.get("PATH"), str):
            prefixes = (
                values["PATH"].split(os.pathsep)
                + self._subprocess_env.get("BOX_AGENT_SKILL_PATH_PREFIX", "").split(os.pathsep)
            )
            self._subprocess_env["BOX_AGENT_SKILL_PATH_PREFIX"] = os.pathsep.join(
                dict.fromkeys(path for path in prefixes if path)
            )
        if self.is_windows and "BOX_AGENT_BUNDLED_BASH" in values:
            self._refresh_windows_shell(self._subprocess_env)

    async def cleanup_background_processes(
        self,
        *,
        lifetime: str | None = None,
    ) -> list[str]:
        """Reclaim background processes created by this ACP session."""
        if self.process_owner_id is None:
            return []
        return await BackgroundShellManager.terminate_owner(
            self.process_owner_id,
            lifetime=lifetime,
        )

    def approve_permission_request(self, permission_request: dict[str, Any]) -> None:
        """Record a one-shot approval before core retries a safety-gated command."""
        if permission_request.get("scope") != _SAFETY_SCOPE:
            return
        if permission_request.get("requested_scope") != _DANGEROUS_COMMAND_SCOPE:
            return
        command = permission_request.get("command")
        risk = permission_request.get("risk") or permission_request.get("reason")
        if isinstance(command, str) and isinstance(risk, str):
            self._approved_safety_commands.add(_safety_approval_key(command, risk))

    def _consume_safety_approval(self, command: str, risk: str) -> bool:
        key = _safety_approval_key(command, risk)
        if key not in self._approved_safety_commands:
            return False
        self._approved_safety_commands.remove(key)
        return True

    def _has_safety_approval(self, command: str, risk: str) -> bool:
        return _safety_approval_key(command, risk) in self._approved_safety_commands

    def _scratch_path_value(self) -> str | None:
        if self._skill_scratch_dir is None:
            return None
        return os.path.abspath(str(self._skill_scratch_dir.path))

    def _runs_bash(self) -> bool:
        return not self.is_windows or self._bundled_win_bash is not None

    def chat_reference_environment(self) -> dict[str, str] | None:
        """The session scratch path the command will see, for chat-reference checks.

        Only a scratch directory this session owns is reported; an ambient
        BOX_AGENT_SCRATCH_DIR from the parent environment is never trusted. It is
        reported only for Bash, where ``_pin_scratch_binding`` re-exports the
        same value after login profiles and BASH_ENV have run; PowerShell does
        not read ``$BOX_AGENT_SCRATCH_DIR`` as this variable, so nothing is
        reported there and scratch targets stay conservative.
        """
        value = self._scratch_path_value()
        if value is None or not self._runs_bash():
            return None
        return {SKILL_SCRATCH_ENV: value}

    def _pin_scratch_binding(self, command: str) -> str:
        """Re-export the checked scratch path as the command's first statement.

        Login profiles (``bash -l``) and BASH_ENV run before ``-c`` and could
        rebind the variable; this keeps execution on the path the chat-reference
        preflight used.
        """
        value = self._scratch_path_value()
        if value is None:
            return command
        quoted = shlex.quote(value)
        # Run the command only if the binding really holds the checked value.
        # A readonly variable from a profile makes the assignment fail without
        # stopping a non-errexit shell, and Bash then abandons the rest of that
        # line, so the check sits on its own line.
        # A DEBUG/RETURN trap from a startup file could rewrite the variable
        # between this check and the command, so clear those traps first.
        return (
            "trap - DEBUG RETURN\n"
            f"{SKILL_SCRATCH_ENV}={quoted}; export {SKILL_SCRATCH_ENV}\n"
            f'if [ "${{{SKILL_SCRATCH_ENV}-}}" != {quoted} ]; then '
            f"echo 'Box-Agent: could not bind {SKILL_SCRATCH_ENV} to the session scratch "
            f"directory; command not run.' >&2; exit 97; fi\n{command}"
        )

    def _command_environment(self) -> dict[str, str] | None:
        """Use the same session scratch path for preflight and process creation."""
        value = self._scratch_path_value()
        if value is None:
            return self._subprocess_env
        return {
            **(os.environ if self._subprocess_env is None else self._subprocess_env),
            SKILL_SCRATCH_ENV: value,
        }

    async def _create_subprocess(
        self, command: str, *, merge_stderr: bool = False,
    ) -> asyncio.subprocess.Process:
        environment = self._command_environment()
        launch = asyncio.create_task(self._spawn_subprocess(
            command, merge_stderr=merge_stderr, environment=environment,
        ))
        try:
            return await asyncio.shield(launch)
        except asyncio.CancelledError:
            # The OS may already have created the shell before asyncio returns
            # its handle. Keep ownership until that tree has been reaped.
            while not launch.done():
                try:
                    await asyncio.shield(launch)
                except asyncio.CancelledError:
                    pass
            process = launch.result()
            await self._cleanup_foreground_process(process, asyncio.create_task(process.communicate()))
            raise

    async def _spawn_subprocess(
        self, command: str, *, merge_stderr: bool = False, environment: dict | None = None,
    ) -> asyncio.subprocess.Process:
        """Create subprocess with platform-appropriate shell.

        On Windows uses PowerShell; on Unix uses Bash (independent of $SHELL)
        (``bash -l -c``) so that PATH from Bash profile scripts is inherited.
        When a sandbox venv is active, ``-l`` is omitted to keep the venv
        PATH authoritative.
        """
        stderr = asyncio.subprocess.STDOUT if merge_stderr else asyncio.subprocess.PIPE
        if self.is_windows:
            # Win-only: detach stdin so the child shell does not inherit the
            # ACP stdin pipe (parent box-agent-acp has stdio piped to Electron).
            # Without this, MSYS bash.exe / powershell.exe may keep the handle
            # alive even after the command finishes, leading to hangs.
            if self._bundled_win_bash is not None:
                # Copy env so we can prepend PortableGit search dirs without
                # mutating the cached ``_subprocess_env``. Fall back to the
                # process env when no custom env was prepared.
                spawn_env = (
                    dict(environment)
                    if environment is not None
                    else os.environ.copy()
                )
                if self._bundled_win_path_dirs:
                    existing_path = spawn_env.get("PATH", "")
                    path_parts = list(self._bundled_win_path_dirs)
                    if existing_path:
                        path_parts.append(existing_path)
                    spawn_env["PATH"] = os.pathsep.join(path_parts)
                log.info(
                    "bash/spawn shell=bundled_bash cmd=%r cwd=%s merge_stderr=%s path_head=%s",
                    redact_diagnostic_text(command)[:500], self.workspace_dir, merge_stderr,
                    redact_diagnostic_text(spawn_env.get("PATH", ""))[:200],
                )
                guarded_command = f"set -o pipefail\n{self._pin_scratch_binding(command)}"
                # MSYS can parse an apostrophe in argv[0] as a quote and
                # swallow -c. Keep the real executable separate from argv.
                return await create_owned_windows_subprocess(
                    "bash.exe", "-c", guarded_command,
                    executable=self._bundled_win_bash,
                    stdin=asyncio.subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    stdout=asyncio.subprocess.PIPE,
                    stderr=stderr,
                    cwd=self.workspace_dir,
                    env=spawn_env,
                )
            log.info(
                "bash/spawn shell=powershell cmd=%r cwd=%s merge_stderr=%s",
                redact_diagnostic_text(command)[:500], self.workspace_dir, merge_stderr,
            )
            return await create_owned_windows_subprocess(
                self._powershell_executable, "-NoProfile", "-Command", command,
                stdin=asyncio.subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                stdout=asyncio.subprocess.PIPE,
                stderr=stderr,
                cwd=self.workspace_dir,
                env=environment,
            )
        else:
            args = [self._login_shell]
            if self._use_login_shell:
                args.append("-l")
                command = self._restore_skill_path_after_login(command)
            command = self._pin_scratch_binding(command)
            if Path(self._login_shell).name.lower() in _PIPEFAIL_SHELLS:
                command = f"set -o pipefail\n{command}"
            args.extend(["-c", command])
            # start_new_session=True puts the shell in its own session/process
            # group so a timeout can kill the *whole* tree (shell + any children
            # it spawned, e.g. ``python server.py``) via killpg, not just the
            # shell — otherwise grandchildren are orphaned and keep running.
            return await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=stderr,
                cwd=self.workspace_dir,
                env=environment,
                start_new_session=True,
            )

    @staticmethod
    def _process_tree_rss_bytes(process: asyncio.subprocess.Process) -> int | None:
        """Best-effort RSS total for a Unix process group."""
        if sys.platform.startswith("win"):
            return None
        try:
            completed = subprocess.run(
                ["ps", "-o", "rss=", "-g", str(process.pid)],
                check=False,
                capture_output=True,
                text=True,
                timeout=1.0,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        total_kib = 0
        for value in completed.stdout.split():
            try:
                total_kib += int(value)
            except ValueError:
                continue
        return total_kib * 1024

    def _restore_skill_path_after_login(self, command: str) -> str:
        """Reapply Box-Agent's trusted PATH prefix after login profiles run."""
        if not self._subprocess_env or not self._subprocess_env.get(
            "BOX_AGENT_SKILL_PATH_PREFIX"
        ):
            return command
        return (
            'PATH="${BOX_AGENT_SKILL_PATH_PREFIX}${PATH:+:${PATH}}"; '
            f"export PATH; {command}"
        )

    async def _cleanup_foreground_process(
        self,
        process: asyncio.subprocess.Process,
        communicate_task: asyncio.Task,
    ) -> None:
        """Reap a foreground process even if its caller is cancelled again."""

        async def cleanup() -> None:
            try:
                await self._kill_process_tree(process)
            except Exception:
                if control := current_tool_run_control():
                    control.mark_cleanup_failed()
                raise
            finally:
                if not communicate_task.done():
                    communicate_task.cancel()
                await asyncio.gather(communicate_task, return_exceptions=True)

        cleanup_task = asyncio.create_task(cleanup())
        cancellation = None
        while not cleanup_task.done():
            try:
                await asyncio.shield(cleanup_task)
            except asyncio.CancelledError as error:
                cancellation = error
        cleanup_task.result()
        if cancellation is not None:
            raise cancellation

    @staticmethod
    async def _kill_process_tree(process: asyncio.subprocess.Process) -> None:
        """Kill a foreground process tree/group and reap the shell.

        The shell can outlive its own foreground command in two ways that
        both leave ``communicate()`` waiting on a never-closed pipe:

        - Backgrounded grandchild inside the command (``foo &`` or
          ``find | xargs grep`` where the xargs-spawned grep still holds the
          write end of the pipe when its parent dies).
        - Windows Git-Bash ``bash.exe`` spawning native ``find.exe``/``grep.exe``
          grandchildren that survive the wrapper's TerminateProcess.

        In both cases point-killing only the wrapper leaves the grandchild
        alive, keeps the pipe open, and hangs the tool call. So we kill the
        whole tree.

        Unix (two-beat, mirrors Hermes' ``LocalEnvironment._kill_process``):
          1. ``killpg(pgid, SIGTERM)`` — give trap handlers a chance.
          2. Poll the group up to 1s; return if empty.
          3. ``killpg(pgid, SIGKILL)`` — unconditional reap.
          4. Poll up to 2s so ``process.wait()`` actually sees exits.

        Windows: terminate the command's Job Object, even if the shell has
        already exited. Legacy/unowned process handles use bounded taskkill.

        Reap with a deadline: an inherited pipe must not block cancellation.
        """
        if not sys.platform.startswith("win"):
            await BashTool._kill_process_tree_unix(process)
        else:
            await BashTool._kill_process_tree_windows(process)
        try:
            await asyncio.wait_for(process.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            log.warning("bash/reap_timeout pid=%s", process.pid)
            if control := current_tool_run_control():
                control.mark_cleanup_failed()
        except Exception:
            # Reaping is best-effort; never let cleanup mask the timeout error.
            pass

    @staticmethod
    async def _kill_process_tree_unix(process: asyncio.subprocess.Process) -> None:
        """Unix two-beat: SIGTERM → wait → SIGKILL → wait, on the process group.

        The process was spawned with ``start_new_session=True`` so its pgid
        equals its pid. We signal ``process.pid`` directly rather than calling
        ``os.getpgid`` — once the group leader is reaped ``getpgid`` raises,
        which would defeat the purpose in exactly the case that matters
        (wrapper already dead, grandchild still alive holding the pipe).
        """
        pgid = process.pid

        def _group_alive() -> bool:
            try:
                os.killpg(pgid, 0)
                return True
            except ProcessLookupError:
                return False
            except PermissionError:
                # Group exists even if we cannot signal it.
                return True
            except OSError:
                return False

        async def _wait_for_group_exit(timeout: float) -> bool:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if not _group_alive():
                    return True
                await asyncio.sleep(0.05)
            return not _group_alive()

        # Beat 1: SIGTERM the whole group.
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except (PermissionError, OSError):
            # Cannot signal the group — fall through to point-kill the wrapper.
            if control := current_tool_run_control():
                control.mark_cleanup_failed()
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            return

        if await _wait_for_group_exit(1.0):
            return

        # Beat 2: SIGKILL — unconditional.
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            return
        except (PermissionError, OSError):
            if control := current_tool_run_control():
                control.mark_cleanup_failed()
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            return

        if not await _wait_for_group_exit(2.0):
            if control := current_tool_run_control():
                control.mark_cleanup_failed()

    @staticmethod
    async def _kill_process_tree_windows(process: asyncio.subprocess.Process) -> None:
        """Kill the owned Windows Job; retain taskkill for legacy handles.

        ``process.kill()`` on Windows maps to ``TerminateProcess(pid)`` which
        does NOT touch child processes. When a Git-for-Windows ``bash.exe``
        launches ``find | xargs grep``, killing bash leaves ``find.exe`` and
        ``grep.exe`` alive — they keep the stdout pipe open and the caller's
        ``communicate()`` never returns. ``taskkill /T /F`` walks the child
        tree by parent-PID and force-terminates every descendant.
        """
        if job := getattr(process, "_box_agent_windows_job", None):
            try:
                await job.terminate()
            finally:
                # KILL_ON_JOB_CLOSE is also the fallback if query/termination
                # fails. It targets only this command, never the shared Agent.
                job.close()
            return
        if process.returncode is not None:
            return  # already reaped by the OS

        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            killer = await asyncio.create_subprocess_exec(
                "taskkill", "/PID", str(process.pid), "/T", "/F",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                creationflags=creationflags,
            )
        except (FileNotFoundError, OSError):
            # taskkill missing (unusual — it's a Windows built-in). Point-kill.
            try:
                process.kill()
            except ProcessLookupError:
                pass
            return

        try:
            await asyncio.wait_for(killer.wait(), timeout=2.0)
        except asyncio.TimeoutError:
            try:
                killer.kill()
            except ProcessLookupError:
                pass
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
        except Exception:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
        finally:
            # Also reap the helper if taskkill itself had to be terminated.
            try:
                await asyncio.wait_for(killer.wait(), timeout=0.5)
            except (asyncio.TimeoutError, OSError):
                pass

    @property
    def name(self) -> str:
        return "bash"

    @property
    def background_controls_ready(self) -> bool:
        """Include retained handles when ACP rebinds an existing process owner."""
        return self._started_background_shell or (
            self.process_owner_id is not None
            and bool(BackgroundShellManager.get_available_ids(self.process_owner_id))
        )

    @property
    def description(self) -> str:
        powershell = self.is_windows and self._bundled_win_bash is None
        shell = "PowerShell" if powershell else "bash"
        listing = "Get-ChildItem -Name" if powershell else "find . -mindepth 1 -maxdepth 1 -print"
        python = managed_python_shell_command(self.shell_name)
        description = f"""Execute {shell} commands for builds, tests, git, scripts and processes. Foreground timeout (default: {self.default_timeout_seconds}, max: {self.max_timeout_seconds}) in seconds. Background starts return a bash_id for bash_output and bash_kill.
Call directly once the command and target are clear, including an explicit request to continue. The runtime handles permission and dangerous-command confirmation.
Use only application-managed Python, Node and Git. Follow local_environment shell changes. If missing, prepare the managed Python through local_environment or request the needed capability with local_environment(action="ensure"); join an active installation. Do not use or install alternate runtimes. Example: {python} -u -m http.server 0 --bind 127.0.0.1.
If the user forbids installation, avoid provisioning, including automatic downloads by npx/uvx. Read-only version/import/location probes remain allowed. Use existing capabilities or report the blocker.
Read text with read_file; use glob/grep when available or search_files for routine searches. Use bash rg only for specialized operations such as exact counts. List one level with {listing}.
Do not commit, push, amend, rebase, stash, reset, clean, overwrite uncommitted work, force, skip hooks or change git config without explicit request."""
        if not self.is_windows and platform.system() == "Darwin":
            description += """
Host platform: macOS. System strings does not support GNU encoding options: -e, -el, -e l or --encoding. Do not use these options with macOS system strings. For UTF-16LE binary text, use execute_code or application-managed Python to read bytes and decode the required encoding. Simply removing the encoding option can lose Unicode text; raw string candidates do not establish document structure or page order."""
        if powershell:
            return description
        return description + """
Put disposable scripts under "$BOX_AGENT_SCRATCH_DIR"; leave its cleanup to the session. Elsewhere declare temporary_files before creation and remove only unchanged, unpublished files by exact path. Preserve chat-linked files, dependencies and retained QA outputs; respect CHAT_REFERENCE_PROTECTED.
Use && for dependent steps. grep/rg exit 1 means no matches; diff exit 1 means differences. Avoid blanket || true. Preserve usable artifacts after optional QA failures."""

    @property
    def parameters(self) -> dict[str, Any]:
        # The same schema stays callable after local_environment switches shells.
        return {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "maxLength": MAX_BASH_COMMAND_CHARS,
                    "description": (
                        "Command in the active shell's syntax. "
                        "Quote file paths with spaces using double quotes."
                    ),
                },
                "timeout": {
                    "type": "integer",
                    "description": (
                        "Optional: Timeout in seconds "
                        f"(default: {self.default_timeout_seconds}, "
                        f"max: {self.max_timeout_seconds}). "
                        "Only applies to foreground commands."
                    ),
                    "minimum": 1,
                    "maximum": self.max_timeout_seconds,
                    "default": self.default_timeout_seconds,
                },
                "run_in_background": {
                    "type": "boolean",
                    "description": "Optional: Set to true to run the command in the background. Use this for long-running commands like servers. You can monitor output using bash_output tool.",
                    "default": False,
                },
                "temporary_files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": 64,
                    "description": "New disposable output files this foreground command will create, relative to the workspace (not inline cd). Parents must exist. Runtime reserves absent paths; existing files cannot be adopted. Write reserved files in place. Later exact rm is approval-free only while unchanged and unpublished.",
                },
                "lifetime": {
                    "type": "string",
                    "enum": [BASH_LIFETIME_TURN, BASH_LIFETIME_RUNTIME],
                    "description": (
                        "Optional background-process lifetime. 'turn' (default) is for "
                        "the agent's own checks, such as previewing a page it built: "
                        "bash_kill it as soon as the check is done; anything left is "
                        "reclaimed when the turn ends. Use 'runtime' only when the user "
                        "explicitly wants to use the service or command after the final "
                        "response (e.g. 'start it so I can look'): after validating, close "
                        "only the automation browser and keep the shell running; the final "
                        "response gives the URL and bash_id and says it runs until "
                        "bash_kill, a Box-Agent restart or client exit. Fully consumed, "
                        "completed shell history is limited to the most recent 128 "
                        "records per runtime."
                    ),
                    "default": BASH_LIFETIME_TURN,
                },
            },
            "required": ["command"],
            "additionalProperties": False,
        }

    async def execute(
        self,
        command: str,
        timeout: int | None = None,
        run_in_background: bool = False,
        lifetime: str = BASH_LIFETIME_TURN,
        temporary_files: list[str] | None = None,
    ) -> ToolResult:
        # Scratch is optional for a shell command: an access error is logged
        # and the command still runs. A path rejected by a safety check (or
        # not yet validated) is never handed to the command.
        if self._skill_scratch_dir is not None:
            try:
                await try_prepare_scratch(self._skill_scratch_dir)
            except SkillScratchUnavailable as exc:
                return BashOutputResult(
                    success=False, error=str(exc), stdout="", stderr=str(exc), exit_code=-1,
                    raw_output={"code": exc.code},
                )
        return await self._execute_command(
            command, timeout=timeout, run_in_background=run_in_background,
            lifetime=lifetime, temporary_files=temporary_files,
        )

    async def _execute_command(
        self,
        command: str,
        timeout: int | None = None,
        run_in_background: bool = False,
        lifetime: str = BASH_LIFETIME_TURN,
        temporary_files: list[str] | None = None,
    ) -> ToolResult:
        """Execute shell command with optional background execution.

        Args:
            command: The shell command to execute
            timeout: Timeout in seconds. Uses the configured default when omitted.
            run_in_background: Set true to run command in background
            lifetime: Background process lifetime (`turn` or `runtime`)

        Returns:
            BashExecutionResult with command output and status
        """

        reservations = {}
        try:
            if temporary_files and (run_in_background or len(temporary_files) > 64):
                raise ValueError("temporary_files supports at most 64 foreground output files")
            if lifetime not in _BASH_LIFETIMES:
                error = (
                    "BASH_INVALID_LIFETIME: lifetime must be 'turn' or 'runtime'."
                )
                return BashOutputResult(
                    success=False,
                    error=error,
                    stdout="",
                    stderr=error,
                    exit_code=1,
                )
            if lifetime == BASH_LIFETIME_RUNTIME and not run_in_background:
                error = (
                    "BASH_INVALID_LIFETIME: lifetime='runtime' requires "
                    "run_in_background=true."
                )
                return BashOutputResult(
                    success=False,
                    error=error,
                    stdout="",
                    stderr=error,
                    exit_code=1,
                )
            if len(command) > MAX_BASH_COMMAND_CHARS:
                error = (
                    "BASH_ARGUMENT_TOO_LARGE: bash.command is "
                    f"{len(command)} characters; limit is {MAX_BASH_COMMAND_CHARS}. "
                    "Do not put generated file bodies, heredocs, or base64 payloads in bash. "
                    "Use ordered write_file chunks for large text artifacts."
                )
                return BashOutputResult(
                    success=False,
                    error=error,
                    stdout="",
                    stderr=error,
                    exit_code=1,
                )
            runtime_syntax_error = detect_invalid_runtime_executable_syntax(command)
            if runtime_syntax_error:
                return BashOutputResult(
                    success=False,
                    error=runtime_syntax_error,
                    stdout="",
                    stderr=runtime_syntax_error,
                    exit_code=1,
                )
            # --- Safety checks ---
            command_env = self._command_environment()
            if source_error := builtin_skill_command_write_error(
                command, self.workspace_dir, self._builtin_skills_dir,
                environment=command_env,
            ):
                return BashOutputResult(
                    success=False, error=source_error, stdout="", stderr=source_error,
                    exit_code=1,
                )
            bypass_error = detect_pptx_self_check_bypass(None, command)
            if bypass_error:
                return BashOutputResult(
                    success=False,
                    error=bypass_error,
                    stdout="",
                    stderr=bypass_error,
                    exit_code=1,
                )
            # 仅目标同步命令查询当前会话的技能资源，不缓存可能已失效的路径。
            expert_sync_script = (
                self._pptx_sync_script_provider()
                if self._pptx_sync_script_provider is not None
                and "sync_image_manifest_status.js" in command else None
            )
            image_status_error = detect_pptx_image_status_command_bypass(
                command,
                workspace_dir=self.workspace_dir,
                runtime_env=command_env,
                expert_sync_script=expert_sync_script,
                builtin_skills_dir=self._builtin_skills_dir,
                shell_style=(
                    "powershell"
                    if self.is_windows and self._bundled_win_bash is None
                    else "posix"
                ),
            )
            if image_status_error:
                return BashOutputResult(
                    success=False,
                    error=image_status_error,
                    stdout="",
                    stderr=image_status_error,
                    exit_code=1,
                )

            lark_identity_error = _detect_lark_user_mode_violation(command)
            if lark_identity_error:
                return BashOutputResult(
                    success=False,
                    error=f"Blocked: {lark_identity_error}\nCommand: {command}",
                    stdout="",
                    stderr=f"Blocked: {lark_identity_error}",
                    exit_code=1,
                )

            dingtalk_workspace_error = _detect_dingtalk_workspace_violation(command)
            if dingtalk_workspace_error:
                return BashOutputResult(
                    success=False,
                    error=f"Blocked: {dingtalk_workspace_error}\nCommand: {command}",
                    stdout="",
                    stderr=f"Blocked: {dingtalk_workspace_error}",
                    exit_code=1,
                )

            obsidian_cli_error = _detect_obsidian_cli_violation(command)
            if obsidian_cli_error:
                return BashOutputResult(
                    success=False,
                    error=f"Blocked: {obsidian_cli_error}\nCommand: {command}",
                    stdout="",
                    stderr=f"Blocked: {obsidian_cli_error}",
                    exit_code=1,
                )

            denied = await asyncio.to_thread(
                bash_chat_mutation_error, command, Path(self.workspace_dir or "."),
                environment=self.chat_reference_environment(),
            )
            if denied is not None:
                error = denied.error
                return BashOutputResult(
                    success=False, error=error, stdout="", stderr=error, exit_code=1,
                )

            # 1. Only an explicitly trusted full-access session may bypass the
            # approval prompt. Hard product blocks above and deletion backups remain.
            danger_reason = detect_dangerous_command(
                command,
                trusted_executable_references=trusted_runtime_executable_references(
                    command_env
                ),
                environment=command_env,
            )
            if danger_reason:
                if self._skill_scratch_dir is None:
                    scratch_root = (command_env or {}).get(SKILL_SCRATCH_ENV)
                else:
                    prepared = self._skill_scratch_dir.prepared
                    scratch_root = prepared.path if prepared is not None else None
                if is_safe_scratch_cleanup(command, scratch_root):
                    danger_reason = None
            owned_cleanup_targets = (
                self.owned_file_cleanup.targets(command)
                if danger_reason == "rm: removes files/directories" else []
            )
            if owned_cleanup_targets:
                danger_reason = None
            if danger_reason:
                if (
                    not self.bypass_dangerous_command_approval
                    and not self._has_safety_approval(command, danger_reason)
                ):
                    return BashOutputResult(
                        success=False,
                        error=(
                            f"Dangerous command requires approval: {danger_reason}. "
                            f"Command: {command}"
                        ),
                        stdout="",
                        stderr=f"Approval required: {danger_reason}",
                        exit_code=-1,
                        permission_request=_dangerous_command_permission_request(
                            command,
                            danger_reason,
                        ),
                    )
            # 2. Scope control (capability-based or legacy)
            permission_env = {
                **(os.environ if command_env is None else command_env),
                "PWD": str(self.workspace_dir or Path.cwd()),
            }
            attachment_write_paths = []
            versions = (getattr(self._perm, 'attachment_versions', None) if self._perm
                        else getattr(self, '_attachment_versions', None))
            # Look up only this command's operands, including case aliases.
            selected = versions if versions and versions.selected else frozenset()
            if self._perm:
                from .permissions import (
                    FILESYSTEM_READ,
                    FILESYSTEM_WRITE,
                    attachment_command_may_write,
                    expand_inline_shell_path_variables,
                    extract_absolute_paths,
                    extract_relative_shell_paths,
                )

                permission_command = expand_inline_shell_path_variables(
                    command,
                    environment=permission_env,
                )
                escape_reason = detect_scope_escape(
                    permission_command,
                    workspace_dir=self.scope_root_dir,
                    environment=permission_env,
                )

                abs_paths = extract_absolute_paths(
                    permission_command,
                    environment=permission_env,
                )
                # Keep original quotes and assignment order for operand roles.
                # The legacy absolute-path scan rewrites variable references
                # without preserving the shell's expansion context.
                relative_paths = await asyncio.to_thread(
                    extract_relative_shell_paths, command, self.workspace_dir,
                    environment=permission_env, attachment_files=selected,
                )
                log.debug(
                    "bash/perm/extracted paths=%s reason=%s cmd=%r",
                    abs_paths, escape_reason, redact_diagnostic_text(command)[:200],
                )

                # CONSERVATIVE: if an escape pattern has no extractable path,
                # deny it rather than silently allowing an unverifiable command.
                if escape_reason and not abs_paths:
                    return BashOutputResult(
                        success=False,
                        error=(
                            f"Command blocked (phase 1 permission engine): {escape_reason}. "
                            f"Cannot verify path permissions for this command pattern. "
                            f"Use absolute paths or request broader access."
                        ),
                        stdout="",
                        stderr=f"Blocked: {escape_reason}",
                        exit_code=1,
                    )

                for p in dict.fromkeys([*abs_paths, *relative_paths]):
                    # Classify each concrete path separately. A redirect to
                    # another path (or 2>&1) must not make this path writable.
                    cap = (
                        FILESYSTEM_WRITE
                        if (
                            relative_paths[p] if p in relative_paths
                            else _path_requires_write_permission(permission_command, p)
                        )
                        else FILESYSTEM_READ
                    )
                    # Unknown commands are potential writers, not proven readers.
                    # This only tightens selected-file access; it grants no directory capability.
                    is_original = bool(selected) and await asyncio.to_thread(self._perm.is_attachment_file, Path(p))
                    if is_original and cap != FILESYSTEM_WRITE and await asyncio.to_thread(
                        attachment_command_may_write, command, p, self.workspace_dir, environment=permission_env,
                    ):
                        cap = FILESYSTEM_WRITE
                    # A repaired managed executable may need a fresh content
                    # fingerprint. Only the check runs in this disk worker;
                    # cancellation must never leave command execution behind.
                    decision = await asyncio.to_thread(
                        self._perm.check,
                        capability=cap,
                        resource={"path": p},
                        tool_name="bash",
                    )
                    if decision.allowed and cap == FILESYSTEM_WRITE and is_original:
                        attachment_write_paths.append(Path(p))
                    if not decision.allowed:
                        log.warning(
                            "bash/perm/denied path=%s cap=%s extracted=%s cmd=%r",
                            p, cap, abs_paths, redact_diagnostic_text(command)[:200],
                        )
                        extracted_summary = (
                            f" Extracted paths from command: {abs_paths}."
                            if len(abs_paths) > 1
                            else ""
                        )
                        return BashOutputResult(
                            success=False,
                            error=(decision.reason or "Permission denied") + extracted_summary,
                            stdout="",
                            stderr=decision.reason or "Permission denied",
                            exit_code=1,
                            permission_request=decision.permission_request,
                        )
            elif not self.allow_full_access:
                from .permissions import extract_relative_shell_paths

                escape_reason = detect_scope_escape(
                    command,
                    workspace_dir=self.scope_root_dir,
                    environment=permission_env,
                )
                boundary = Path(self.scope_root_dir or Path.cwd()).resolve()
                for path in extract_relative_shell_paths(
                    command, self.workspace_dir, environment=permission_env,
                ):
                    if not Path(path).resolve().is_relative_to(boundary):
                        escape_reason = "relative path is outside workspace"
                        break
                if escape_reason:
                    return BashOutputResult(
                        success=False,
                        error=(
                            f"Command blocked: {escape_reason}. "
                            f"Tools are restricted to workspace ({self.scope_root_dir}). "
                            f"Set 'allow_full_access: true' in config to allow full system access."
                        ),
                        stdout="",
                        stderr=f"Blocked: {escape_reason}",
                        exit_code=-1,
                    )

            if not self._perm and selected:
                from .attachment_versions import guard_unrestricted_tool
                from .permissions import (
                    attachment_command_may_write, expand_inline_shell_path_variables,
                    extract_absolute_paths, extract_relative_shell_paths,
                )
                checked_command = expand_inline_shell_path_variables(command, environment=permission_env)
                relative = await asyncio.to_thread(
                    extract_relative_shell_paths, command, self.workspace_dir,
                    environment=permission_env, attachment_files=selected,
                )
                absolute = extract_absolute_paths(checked_command, environment=permission_env)
                for target_name in dict.fromkeys([*absolute, *relative]):
                    target = await asyncio.to_thread(Path(target_name).resolve)
                    if await asyncio.to_thread(versions.key, str(target)) is None:
                        continue
                    writing = (relative.get(target_name)
                               or _path_requires_write_permission(checked_command, target_name)
                               or await asyncio.to_thread(
                                   attachment_command_may_write, command, target_name,
                                   self.workspace_dir, environment=permission_env,
                               ))
                    if error := await asyncio.to_thread(guard_unrestricted_tool, self, target, write=writing):
                        return BashOutputResult(success=False, error=error, stdout="", stderr=error, exit_code=1)
                    if writing:
                        attachment_write_paths.append(target)

            # --- End safety checks ---
            if temporary_files or owned_cleanup_targets:
                if self._perm:
                    from .permissions import FILESYSTEM_WRITE
                    paths = owned_cleanup_targets + [
                        self.owned_file_cleanup.path(value) for value in (temporary_files or [])
                    ]
                    for path in paths:
                        decision = await asyncio.to_thread(self._perm.check,
                            capability=FILESYSTEM_WRITE, resource={"path": str(path)}, tool_name="bash",
                        )
                        if not decision.allowed:
                            return BashOutputResult(
                                success=False, error=decision.reason or "Permission denied",
                                stdout="", stderr=decision.reason or "Permission denied", exit_code=1,
                                permission_request=decision.permission_request,
                            )
            if temporary_files:
                reservations = self.owned_file_cleanup.reserve(temporary_files)

            # Consume the one-shot approval only after every other permission
            # gate has passed. Otherwise a filesystem denial between approval
            # and execution would discard the user's decision and prompt for
            # the same dangerous command again on the next retry.
            if danger_reason:
                if not self.bypass_dangerous_command_approval:
                    self._consume_safety_approval(command, danger_reason)
                # Backups also belong after scope authorization; probing or
                # copying an out-of-scope target before filesystem approval
                # would cross the very boundary being enforced.
                if "rm" in command or "rmdir" in command:
                    for target in extract_rm_targets(command, self.workspace_dir):
                        backup_file(target)

            # Validate timeout against the configured foreground bounds.
            if timeout is None or timeout < 1:
                timeout = self.default_timeout_seconds
            elif timeout > self.max_timeout_seconds:
                timeout = self.max_timeout_seconds

            if tool_cancellation_requested():
                error = "Command cancelled before launch."
                return BashOutputResult(
                    success=False, error=error, stdout="", stderr=error, exit_code=-1,
                )

            if run_in_background:
                # Background execution: Create isolated process
                bash_id = str(uuid.uuid4())[:8]

                process = await self._create_subprocess(command, merge_stderr=True)

                # Create background shell and add to manager
                bg_shell = BackgroundShell(
                    bash_id=bash_id,
                    command=command,
                    process=process,
                    start_time=time.time(),
                    owner_id=self.process_owner_id,
                    lifetime=lifetime,
                )
                BackgroundShellManager.add(bg_shell)

                # Start monitoring task
                await BackgroundShellManager.start_monitor(bash_id)
                self._started_background_shell = True

                # Return immediately with bash_id
                return BashOutputResult(
                    success=True,
                    stdout=f"Background command started with ID: {bash_id}",
                    stderr="",
                    status=bg_shell.status,
                    exit_code=bg_shell.exit_code,
                    bash_id=bash_id,
                    lifetime=lifetime,
                )

            else:
                # Foreground execution: Create isolated process
                process = await self._create_subprocess(command, merge_stderr=False)

                communicate_task = asyncio.create_task(process.communicate())
                try:
                    deadline = time.monotonic() + timeout
                    resource_error: str | None = None
                    while not communicate_task.done():
                        if tool_cancellation_requested():
                            # The finally block reaps the foreground tree before the
                            # tool returns. Earlier external effects may still exist.
                            error = "Foreground command interrupted. Verify any partial effects before retrying."
                            return BashOutputResult(
                                success=False, error=error, stdout="", stderr=error, exit_code=-1,
                            )
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            break
                        try:
                            await asyncio.wait_for(
                                asyncio.shield(communicate_task),
                                timeout=min(_FOREGROUND_RESOURCE_POLL_SECONDS, remaining),
                            )
                        except asyncio.TimeoutError:
                            rss_bytes = self._process_tree_rss_bytes(process)
                            if (
                                rss_bytes is not None
                                and rss_bytes > _FOREGROUND_PROCESS_TREE_MEMORY_LIMIT_BYTES
                            ):
                                resource_error = (
                                    "BASH_RESOURCE_LIMIT: command process tree exceeded "
                                    f"{_FOREGROUND_PROCESS_TREE_MEMORY_LIMIT_BYTES // (1024 ** 2)} MiB RSS; "
                                    "it was stopped to protect the client. Preserve existing artifacts, "
                                    "fix or skip this step, and continue with a warning."
                                )
                                break
                    if resource_error is not None or not communicate_task.done():
                        # Kill the whole process group and reap, so the shell and any
                        # children it spawned are torn down (no orphans, no zombie).
                        await self._kill_process_tree(process)
                        if not communicate_task.done():
                            communicate_task.cancel()
                        await asyncio.gather(communicate_task, return_exceptions=True)
                        error_msg = resource_error or (
                            f"Command timed out after {timeout} seconds and its process "
                            "tree was stopped. Preserve existing artifacts, skip or fix "
                            "this step, and continue with a warning when possible."
                        )
                        return BashOutputResult(
                            success=False,
                            error=error_msg,
                            stdout="",
                            stderr=error_msg,
                            exit_code=-1,
                        )
                    stdout, stderr = communicate_task.result()

                    # Decode output
                    stdout_text = stdout.decode("utf-8", errors="replace")
                    stderr_text = stderr.decode("utf-8", errors="replace")

                    original_stdout_chars = len(stdout_text)
                    original_stderr_chars = len(stderr_text)
                    complete_content = _format_bash_result_content(
                        stdout_text,
                        stderr_text,
                        exit_code=process.returncode or 0,
                    )
                    stdout_text, stderr_text, dropped = _truncate_bash_streams(
                        stdout_text, stderr_text
                    )
                    raw_output: dict | None = None
                    if dropped:
                        raw_output = {
                            "dropped_chars": dropped,
                            "original_stdout_chars": original_stdout_chars,
                            "original_stderr_chars": original_stderr_chars,
                            "streams_combined": True,
                            "max_output_chars": MAX_BASH_OUTPUT_CHARS,
                        }
                        log.warning(
                            "bash/output_truncated command=%r dropped=%d stdout_chars=%d stderr_chars=%d",
                            redact_diagnostic_text(command)[:120], dropped, original_stdout_chars, original_stderr_chars,
                        )

                    # Create result (content auto-formatted by model_validator)
                    outcome = None
                    if not original_stderr_chars and (
                        not self.is_windows or self._bundled_win_bash is not None
                    ):
                        outcome = _query_exit_outcome(command, process.returncode, stderr_text)
                    is_success = process.returncode == 0 or outcome is not None
                    if outcome:
                        raw_output = {**(raw_output or {}), "command_outcome": outcome}
                    if is_success:
                        self.owned_file_cleanup.finish(reservations)
                        from .attachment_versions import record_unrestricted_write
                        for target in attachment_write_paths:
                            await asyncio.to_thread(record_unrestricted_write, self, target)
                        if self._perm:
                            for target in attachment_write_paths:
                                await asyncio.to_thread(self._perm.record_attachment_write, target)
                    error_msg = None
                    if not is_success:
                        error_msg = f"Command failed with exit code {process.returncode}"
                        if stdout_text or stderr_text:
                            # Failed tool messages use ``error`` in model history.
                            # Preserve both streams, including short diff/patch
                            # output, within the existing diagnostic budget.
                            diagnostic, _ = _truncate_bash_output(
                                _format_bash_result_content(stdout_text, stderr_text),
                                "error context", limit=8_000,
                            )
                            error_msg += f"\n{diagnostic.strip()}"

                    return BashOutputResult(
                        success=is_success,
                        error=error_msg,
                        stdout=stdout_text,
                        stderr=stderr_text,
                        exit_code=process.returncode or 0,
                        raw_output=raw_output,
                        persistence_content=complete_content if dropped else None,
                    )

                finally:
                    if (process.returncode is None or not communicate_task.done()
                            or getattr(process, "_box_agent_windows_job", None)):
                        await self._cleanup_foreground_process(process, communicate_task)
                    if guard_task := getattr(process, "_box_agent_guard_task", None):
                        await asyncio.shield(guard_task)

        except Exception as e:
            return BashOutputResult(
                success=False,
                error=str(e),
                stdout="",
                stderr=str(e),
                exit_code=-1,
            )
        finally:
            self.owned_file_cleanup.discard_empty(reservations)


class BashOutputTool(Tool):
    """Retrieve output from background bash shells."""

    max_result_size_chars = math.inf

    def __init__(self, process_owner_id: str | None = None):
        self.process_owner_id = process_owner_id

    @property
    def name(self) -> str:
        return "bash_output"

    @property
    def description(self) -> str:
        return """Read new combined stdout/stderr and status from background bash. Status is running, completed (exit 0), failed (nonzero exit), terminated, or error (read failure). Check status even when the read succeeded.
Finish independent work first. If still waiting, call bash_output alone with wait_seconds=60 instead of sleep or polling. Both modes return on shell exit. Children may write more later.
Reads consume output. Unread lines are retained. Turn shells expire at turn end. Active or unread runtime shells survive until bash_kill or runtime exit. Only 128 drained, completed records are kept per runtime."""

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "bash_id": {
                    "type": "string",
                    "description": "ID from bash(run_in_background=true).",
                },
                "filter_str": {
                    "type": "string",
                    "description": "Optional regex. Nonmatching lines are consumed and discarded.",
                },
                "wait_seconds": {
                    "type": "number",
                    "minimum": 0,
                    "maximum": _MAX_BACKGROUND_WAIT_SECONDS,
                    "description": "Maximum wait in seconds (default 0). Timeout reads current status and output without stopping the process.",
                },
                "wait_for": {
                    "type": "string",
                    "enum": ["output", "completion"],
                    "description": "With wait_seconds, wait for new matching lines (output, default) or exit only (completion).",
                },
            },
            "required": ["bash_id"],
        }

    async def execute(
        self,
        bash_id: str,
        filter_str: str | None = None,
        wait_seconds: float = 0,
        wait_for: str = "output",
    ) -> BashOutputResult:
        """Retrieve output from background shell.

        Args:
            bash_id: The unique identifier of the background shell
            filter_str: Optional regex pattern to filter output lines
            wait_seconds: Maximum wait, zero for a non-blocking read
            wait_for: Return on matching output or only on completion

        Returns:
            BashOutputResult with shell output including stdout, stderr, status, and success flag
        """

        try:
            # Get background shell from manager
            bg_shell = BackgroundShellManager.get(bash_id, self.process_owner_id)
            if not bg_shell:
                available_ids = BackgroundShellManager.get_available_ids(
                    self.process_owner_id
                )
                return BashOutputResult(
                    success=False,
                    error=f"Shell not found: {bash_id}. Available: {available_ids or 'none'}",
                    stdout="",
                    stderr="",
                    exit_code=-1,
                )

            if (
                type(wait_seconds) not in (float, int)
                or not 0 <= wait_seconds <= _MAX_BACKGROUND_WAIT_SECONDS
                or wait_for not in ("output", "completion")
            ):
                return BashOutputResult(
                    success=False, stdout="", stderr="", exit_code=-1,
                    error=f"Use wait_seconds between 0 and {_MAX_BACKGROUND_WAIT_SECONDS} "
                          "and wait_for 'output' or 'completion'.",
                )
            new_lines = await bg_shell.read_output(filter_str, wait_seconds, wait_for)
            result = _background_output_result(bg_shell, "\n".join(new_lines))
            BackgroundShellManager._prune_completed()
            return result

        except Exception as e:
            return BashOutputResult(
                success=False,
                error=f"Failed to get bash output: {str(e)}",
                stdout="",
                stderr=str(e),
                exit_code=-1,
            )


class BashKillTool(Tool):
    """Terminate a running background bash shell."""

    max_result_size_chars = math.inf

    def __init__(self, process_owner_id: str | None = None):
        self.process_owner_id = process_owner_id

    @property
    def name(self) -> str:
        return "bash_kill"

    @property
    def description(self) -> str:
        return """Kills a running background bash shell by its ID.

        - Takes a bash_id parameter identifying the shell to kill
        - Attempts graceful termination (SIGTERM) first, then forces (SIGKILL) if needed
        - Returns the final status and any remaining output before termination
        - Cleans up all resources associated with the shell
        - Use this tool when you need to terminate a long-running shell
        - Shell IDs can be found using the bash tool with run_in_background=true
        - Both `turn` and `runtime` shells remain explicitly stoppable by their owning session

        Example: bash_kill(bash_id="abc12345")"""

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "bash_id": {
                    "type": "string",
                    "description": "The ID of the background shell to terminate. Shell IDs are returned when starting a command with run_in_background=true.",
                },
            },
            "required": ["bash_id"],
        }

    async def execute(self, bash_id: str) -> BashOutputResult:
        """Terminate a background shell process.

        Args:
            bash_id: The unique identifier of the background shell to terminate

        Returns:
            BashOutputResult with termination status and remaining output
        """

        try:
            bg_shell = await BackgroundShellManager.terminate(
                bash_id, self.process_owner_id, preserve_output=True,
            )
            try:
                return _background_output_result(bg_shell, "\n".join(bg_shell.get_new_output()))
            finally:
                bg_shell._output.close()

        except ValueError as e:
            # Shell not found
            available_ids = BackgroundShellManager.get_available_ids(
                self.process_owner_id
            )
            return BashOutputResult(
                success=False,
                error=f"{str(e)}. Available: {available_ids or 'none'}",
                stdout="",
                stderr=str(e),
                exit_code=-1,
            )
        except Exception as e:
            return BashOutputResult(
                success=False,
                error=f"Failed to terminate bash shell: {str(e)}",
                stdout="",
                stderr=str(e),
                exit_code=-1,
            )
