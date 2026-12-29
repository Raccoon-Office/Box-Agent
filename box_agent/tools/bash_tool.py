"""Shell command execution tool with background process management.

Supports both bash (Unix/Linux/macOS) and PowerShell (Windows).
"""

from __future__ import annotations

import asyncio
import codecs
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
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import Field, model_validator

from .permissions import local_permission_request
from ..config import ToolsConfig
from ..payload_privacy import redact_diagnostic_text
from .base import (
    JobAwareTool,
    ToolInvocationContext,
    ToolResult,
    current_tool_run_control,
    tool_cancellation_requested,
)
from .jobs import (
    BackgroundJob,
    BackgroundJobLimitError,
    BackgroundJobRegistry,
    JOB_LIFETIME_RUNTIME,
    JOB_LIFETIME_TURN,
    MAX_JOB_OUTPUT_CHARS,
    default_job_registry,
    format_promoted_notice,
    truncate_middle_output,
)
from .output_capture import (
    FAILURE_PREVIEW_CHARS,
    READ_CHUNK_BYTES as _BACKGROUND_READ_CHUNK_BYTES,
    SPOOL_MEMORY_BYTES as _BACKGROUND_MEMORY_BYTES,
)
from .process_cleanup import await_cleanup, start_cleanup
from .bash_windows_job import create_owned_windows_subprocess
from .argument_limits import MAX_BASH_COMMAND_CHARS
from .pptx_safety import (
    detect_pptx_image_status_command_bypass,
    detect_pptx_self_check_bypass,
)
from .runtime import bundled_win_bash, managed_python_shell_command
from .schema_validation import ToolArgumentIssue
from .shell_inspection import inspect_shell_command
from .owned_file_cleanup import OwnedFileCleanup
from .skill_scratch import (
    SKILL_SCRATCH_ENV,
    SessionSkillScratch,
    SkillScratchUnavailable,
    _run_scratch_io,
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
    validate_path_in_workspace,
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
MAX_BASH_OUTPUT_CHARS = MAX_JOB_OUTPUT_CHARS
_DEFAULT_TOOLS_CONFIG = ToolsConfig()
BASH_LIFETIME_TURN = JOB_LIFETIME_TURN
BASH_LIFETIME_RUNTIME = JOB_LIFETIME_RUNTIME
_PIPE_DRAIN_SECONDS = 0.5
_FOREGROUND_PROCESS_TREE_MEMORY_LIMIT_BYTES = 2 * 1024 * 1024 * 1024
_FOREGROUND_RESOURCE_POLL_SECONDS = 0.5
_PROCESS_CLEANUP_TIMEOUT = 5.0
_MONITOR_DRAIN_SECONDS = 2.0

_BASH_TRUNCATION_TIP = (
    "Tip: use narrower search patterns, `rg -m N`, or restrict the "
    "search path; cap displayed lines with `head -N` on POSIX or "
    "`Select-Object -First N` on PowerShell."
)


def _truncate_bash_output(text: str, label: str, limit: int = MAX_BASH_OUTPUT_CHARS) -> tuple[str, int]:
    """Truncate bash output to ``limit`` payload chars using head 40% + tail 60%."""
    return truncate_middle_output(text, label, limit=limit, tip=_BASH_TRUNCATION_TIP)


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


def _background_program_data(job: BackgroundJob, stdout: str = "", stderr: str = "") -> dict[str, Any]:
    """Both explicit starts and foreground handoffs return the same script receipt."""
    return {
        "job_id": job.job_id, "status": job.status, "lifetime": job.lifetime,
        "stdout": stdout, "stderr": stderr, "exit_code": job.exit_code,
    }


def _format_bash_result_content(
    stdout: str,
    stderr: str,
    *,
    job_id: str | None = None,
    status: str | None = None,
    exit_code: int | None = 0,
) -> str:
    """Format Bash streams once for host display or shared persistence."""

    output = stdout
    if stderr:
        output += f"\n[stderr]:\n{stderr}"
    if job_id:
        output += f"\n[job_id]:\n{job_id}"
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
    job_id: str | None = Field(default=None, description="Background job ID for job_output and job_kill")

    @property
    def bash_id(self) -> str | None:
        """Legacy Python accessor. Only job_id is serialized."""
        return self.job_id

    @model_validator(mode="after")
    def format_content(self) -> "BashOutputResult":
        """Auto-format content from stdout and stderr if content is empty."""
        self.content = _format_bash_result_content(
            self.stdout,
            self.stderr,
            job_id=self.job_id,
            status=self.status,
            exit_code=self.exit_code,
        )
        outcome = (self.raw_output or {}).get("command_outcome")
        if self.success and outcome in {"no_matches", "differences"}:
            label = "No matches found" if outcome == "no_matches" else "Differences found"
            self.content = f"{label} (normal query result; exit code 1).\n{self.content}"
        return self


def _bash_failure(
    error: str, *, exit_code: int, stderr: str | None = None,
    permission_request: dict | None = None, raw_output: dict | None = None,
) -> BashOutputResult:
    """Report a tool failure without treating synthetic stderr as process output."""
    return BashOutputResult(
        success=False, error=error, error_kind="internal", model_context=f"Error: {error}",
        stdout="", stderr=error if stderr is None else stderr, exit_code=exit_code,
        permission_request=permission_request, raw_output=raw_output,
    )


def is_process_group_alive(
    process: Any,
    monitor_task: asyncio.Task[Any] | None = None,
) -> bool:
    """Return True if the process, its monitor, or its process group may still be alive."""
    if monitor_task is not None and not monitor_task.done():
        return True
    if getattr(process, "returncode", None) is None:
        return True
    if win_job := getattr(process, "_box_agent_windows_job", None):
        try:
            if win_job.active_processes():
                return True
        except OSError:
            return True  # Retain ownership when liveness is unknown.
    if not sys.platform.startswith("win") and getattr(process, "pid", None) is not None:
        # The wrapper may have exited while a child service still uses
        # its process group, even when that child closed stdout.
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            return True  # Unknown ownership/liveness: retain the handle.
        else:
            return True
    return False


async def _drain_pipe_to_job(stream: Any, job: BackgroundJob) -> None:
    while chunk := await stream.read(_BACKGROUND_READ_CHUNK_BYTES):
        job.append_output(chunk)


def _close_output_pipes(process: Any) -> None:
    transport = getattr(process, "_transport", None)
    if transport is not None:
        for fd in (1, 2):
            if pipe := transport.get_pipe_transport(fd):
                pipe.close()


async def _wait_for_command(process: Any, readers: tuple[asyncio.Task, ...], job: BackgroundJob | None = None) -> int:
    """Process.wait() can wait for inherited pipe handles even after the shell exits."""
    pending = set(readers)
    while pending and process.returncode is None:
        done, pending = await asyncio.wait(pending, timeout=0.02, return_when=asyncio.FIRST_COMPLETED)
        for reader in done:
            reader.result()
    if not pending:
        if job is not None:
            job.output.finish()
        return process.returncode if process.returncode is not None else await process.wait()

    # The leader exited. Give both pipes a single, shared drain deadline.
    done, pending = await asyncio.wait(pending, timeout=_PIPE_DRAIN_SECONDS)
    if pending:
        _close_output_pipes(process)
        for reader in pending:
            reader.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    for reader in done:
        reader.result()
    return process.returncode


async def _settle_process_monitor(job: BackgroundJob) -> None:
    """Drain the killed process monitor before releasing its temporary output file."""
    task = job.task
    if task is None:
        return
    # Bound pipe drainage only. The caller bounds its own wait and retains
    # this cleanup until the attachment writes and result hooks actually finish.
    _, pending = await asyncio.wait((task,), timeout=_MONITOR_DRAIN_SECONDS)
    if pending and not job._preparing_result:
        job.output_error = "Timed out draining background output after termination"
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    else:
        await asyncio.shield(task)


def start_process_monitor(
    registry: BackgroundJobRegistry,
    job: BackgroundJob,
    *,
    existing_readers: tuple[asyncio.Task[Any], ...] = (),
    on_exit: Callable[[int], Awaitable[None]] | None = None,
) -> asyncio.Task[Any]:
    """Start draining a process-backed job's pipes and settling it on exit."""
    process = job.process

    async def monitor() -> None:
        readers = existing_readers or tuple(
            asyncio.create_task(_drain_pipe_to_job(pipe, job))
            for pipe in (getattr(process, "stdout", None), getattr(process, "stderr", None))
            if pipe is not None
        )
        try:
            returncode = await _wait_for_command(process, readers, job)
        except Exception as exc:
            job.output_error = f"Failed to read background output: {exc}"
            log.warning("bash/background_read_failed job_id=%s error=%s", job.job_id, exc)
            # A failed reader must not strand a writer on a full pipe, or
            # publish a terminal status while the shell is still running.
            _close_output_pipes(process)
            returncode = process.returncode if process.returncode is not None else await process.wait()
        finally:
            for reader in readers:
                if not reader.done():
                    reader.cancel()
            if readers:
                await asyncio.gather(*readers, return_exceptions=True)

        job._preparing_result = True
        if on_exit is not None:
            try:
                await on_exit(returncode)
            except Exception as exc:
                job.output_error = job.output_error or f"Failed to finalize background writes: {exc}"
                log.warning("bash/background_finalize_failed job_id=%s error=%s", job.job_id, exc)

        if job.is_active:
            job.output.finish()
            await registry.prepare_stream_result(job, returncode)
            status = "completed" if returncode == 0 else "failed"
            registry.settle(
                job.job_id,
                status="cancelled" if job.cancel_cause else status,
                cause=job.cancel_cause or "producer",
                exit_code=returncode,
                output_error=job.output_error,
            )
        elif job.exit_code is None:
            job.exit_code = returncode
        if (win_job := getattr(process, "_box_agent_windows_job", None)) and not is_process_group_alive(process):
            win_job.close()

    task = asyncio.create_task(monitor(), name=f"bash-monitor-{job.job_id}")
    registry.track_monitor(job, task)
    return task


def attach_process_job(
    registry: BackgroundJobRegistry,
    *,
    process: Any,
    command: str,
    owner_id: str | None = None,
    lifetime: str = BASH_LIFETIME_TURN,
    service: bool = False,
    entry: str = "explicit",
    job_id: str | None = None,
    invocation_context: ToolInvocationContext | None = None,
    origin_tool_name: str = "bash",
    existing_readers: tuple[asyncio.Task[Any], ...] = (),
    on_exit: Callable[[int], Awaitable[None]] | None = None,
    on_registered: Callable[[BackgroundJob], None] | None = None,
    start_monitor: bool = True,
    enforce_limit: bool = False,
) -> BackgroundJob:
    """Register a live subprocess directly on BackgroundJobRegistry."""
    job_holder: list[BackgroundJob] = []
    cleanup_state: dict[str, Any] = {"task": None, "control": None, "has_control": False}

    async def _terminate_process(job: BackgroundJob) -> None:
        # A stopped reader cannot drain a paused pipe. Close that pipe before
        # process.wait(), which can otherwise wait for pipe EOF after exit.
        reader = job.task
        if reader is None or reader.done():
            _close_output_pipes(process)

        await BashTool._kill_process_tree(process)
        if job.exit_code is None and getattr(process, "returncode", None) is not None:
            job.exit_code = process.returncode

        try:
            try:
                await _settle_process_monitor(job)
            finally:
                # A failed/cancelled reader can leave a paused pipe open after
                # the child exits. Explicitly release its asyncio transport.
                transport = getattr(process, "_transport", None)
                if transport is not None:
                    transport.close()
                    await asyncio.sleep(0)  # Run queued pipe-close callbacks.
                if win_job := getattr(process, "_box_agent_windows_job", None):
                    win_job.close()
            # The caller may already have returned and a reader cancelled at
            # its drain deadline cannot settle itself.
            if job.status == "stopping":
                registry.settle(
                    job.job_id, status="cancelled", cause=job.cancel_cause or "model_kill",
                    exit_code=job.exit_code, output_error=job.output_error,
                )
        finally:
            # A timed-out job_kill still owes its unread bytes to job_output.
            # Only teardown requests discarding them, even on a repeated stop.
            if job._discard_on_cancel:
                job.output.close()

    async def _cancel_process(_reason: str | None, _preserve_output: bool) -> None:
        job = job_holder[0]
        if not cleanup_state["has_control"]:
            cleanup_state["control"] = registry.cleanup_control
            cleanup_state["has_control"] = True
        task = cleanup_state["task"]
        if task is None or (task.done() and (task.cancelled() or task.exception() is not None)):
            task = cleanup_state["task"] = start_cleanup(
                _terminate_process(job),
                name="bash-background-cleanup",
                owner=("bash", id(job)),
                control=cleanup_state["control"],
            )
        await await_cleanup(task, timeout=_PROCESS_CLEANUP_TIMEOUT)

    job = registry.register_job(
        kind="bash",
        service=service or lifetime == BASH_LIFETIME_RUNTIME,
        label=command,
        owner_id=owner_id,
        lifetime=lifetime,  # type: ignore[arg-type]
        entry=entry,  # type: ignore[arg-type]
        job_id=job_id,
        invocation_context=invocation_context,
        origin_tool_name=origin_tool_name,
        cancel_fn=_cancel_process,
        is_alive_fn=lambda: is_process_group_alive(process, job_holder[0].task if job_holder else None),
        process=process,
        output_max_memory_bytes=_BACKGROUND_MEMORY_BYTES,
        enforce_limit=enforce_limit,
    )
    job_holder.append(job)
    if on_registered is not None:
        on_registered(job)
    if start_monitor:
        start_process_monitor(registry, job, existing_readers=existing_readers, on_exit=on_exit)
    return job


class BashTool(JobAwareTool):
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
        pptx_sync_script_provider: Callable[[], Path | tuple[Path, ...] | None] | None = None,
        builtin_skills_dir: Path | None = None,
        skill_scratch_dir: SessionSkillScratch | None = None,
        job_registry: BackgroundJobRegistry | None = None,
        promote_on_timeout: bool = True,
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
            default_timeout_seconds: Foreground wait before automatic background promotion.
        """
        if default_timeout_seconds < 1:
            raise ValueError("default_timeout_seconds must be positive")
        self._pptx_sync_script_provider = pptx_sync_script_provider
        self._builtin_skills_dir = builtin_skills_dir
        self._skill_scratch_dir = skill_scratch_dir
        self.default_timeout_seconds = default_timeout_seconds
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
        self.job_registry = job_registry or default_job_registry()
        self.promote_on_timeout = promote_on_timeout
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
        return await self.job_registry.cancel_owner(
            self.process_owner_id,
            lifetime=lifetime,
            cause="turn_cancel" if lifetime == BASH_LIFETIME_TURN else "session_end",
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

    def _backup_rm_targets(self, command: str) -> None:
        """Best-effort backup of an approved delete; never stops the command.

        Any failure (parsing the command, resolving or checking a candidate,
        copying it) skips only that backup and is logged. Approval and
        permission decisions for the command itself are made elsewhere.
        """
        from .permissions import FILESYSTEM_WRITE

        try:
            targets = extract_rm_targets(command, self.workspace_dir)
        except Exception:
            log.warning("bash/backup_targets_unavailable", exc_info=True)
            return
        for target in targets:
            try:
                if self._perm is not None:
                    if not self._perm.check(capability=FILESYSTEM_WRITE, resource={"path": str(target)},
                                            tool_name="bash").allowed:
                        continue
                elif not self.allow_full_access and validate_path_in_workspace(
                        target, Path(self.workspace_dir or ".")):
                    continue
                backup_file(target)
            except Exception:
                log.warning("bash/backup_target_skipped path=%s", target, exc_info=True)

    def _command_environment(self) -> dict[str, str] | None:
        """Use the same session scratch path for preflight and process creation."""
        if self._skill_scratch_dir is None:
            return self._subprocess_env
        env = (os.environ if self._subprocess_env is None else self._subprocess_env).copy()
        if self._skill_scratch_dir.can_export:
            env[SKILL_SCRATCH_ENV] = str(self._skill_scratch_dir.path)
        else:
            env.pop(SKILL_SCRATCH_ENV, None)
        return env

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
            # Detach stdin so the child shell does not inherit the parent's
            # stdin pipe (e.g. box-agent-acp piped to Electron). On Windows,
            # MSYS bash.exe / powershell.exe may also keep the handle alive
            # after the command finishes, leading to hangs.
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
                guarded_command = f"set -o pipefail\n{command}"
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
            if Path(self._login_shell).name.lower() in _PIPEFAIL_SHELLS:
                command = f"set -o pipefail\n{command}"
            args.extend(["-c", command])
            # Detach stdin so the shell and its children (e.g. node/npm) never
            # inherit or consume bytes from a piped parent stdin (such as
            # box-agent-acp stdio RPC or eval workers).
            # start_new_session=True puts the shell in its own session/process
            # group so a timeout can kill the *whole* tree (shell + any children
            # it spawned, e.g. ``python server.py``) via killpg, not just the
            # shell — otherwise grandchildren are orphaned and keep running.
            return await asyncio.create_subprocess_exec(
                *args,
                stdin=asyncio.subprocess.DEVNULL,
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

    def _invalid_arguments_result(self, issues: tuple[ToolArgumentIssue, ...]) -> ToolResult:
        result = super()._invalid_arguments_result(issues)
        if result.error and any(i.path == "/timeout" and i.keyword == "additionalProperties" for i in issues):
            result.error += (
                "\nThe command was not executed. Remove the timeout argument. "
                "For a normal command, pass only command. The runtime manages the wait."
            )
        return result

    @property
    def description(self) -> str:
        return self._description(script=False)

    @property
    def script_description(self) -> str:
        return self._description(script=True)

    def _description(self, *, script: bool) -> str:
        powershell = self.is_windows and self._bundled_win_bash is None
        shell = "PowerShell" if powershell else "bash"
        scratch = f"$env:{SKILL_SCRATCH_ENV}" if powershell else f"${SKILL_SCRATCH_ENV}"
        listing = "Get-ChildItem -Name" if powershell else "find . -mindepth 1 -maxdepth 1 -print"
        python = managed_python_shell_command(self.shell_name)
        grouping = "Group calls in the same script" if script else "Use separate calls in one response"
        direct = "" if script else "Call directly once the command and target are clear, including an explicit request to continue. "
        deadline = ("Foreground commands share the script deadline." if script else
                    f"Commands still running after {self.default_timeout_seconds}s move to a background job.")
        directory = "" if script else f" List one level with {listing}."
        description = f"""Execute {shell} commands for builds, tests, git, scripts and processes. {deadline} The shell's exit code determines the result. Output is collected for up to 500ms after shell exit. Use wait explicitly to wait for child processes.
Run independent slow commands concurrently by default, even without an explicit speed request. {grouping}, e.g. {{"run_in_background":true,"command":"..."}} for each. Collect all results before combining them.
{direct}The runtime handles permission and dangerous-command confirmation.
Use "{scratch}" when available for candidate downloads, probe scripts, verification files and disposable previews. Run required deletions separately from checks and builds.
Use only application-managed Python, Node and Git. Follow local_environment shell changes. If missing, prepare the managed Python through local_environment or request the needed capability with local_environment(action="ensure"); join an active installation. Do not use or install alternate runtimes. Preview example (run_in_background=true, service=true): {python} -u -m http.server 0 --bind 127.0.0.1.
If the user forbids installation, avoid provisioning, including automatic downloads by npx/uvx. Read-only version/import/location probes remain allowed. Use existing capabilities or report the blocker.
Read text with read_file; use glob/grep when available or search_files for routine searches. Use bash rg only for specialized operations such as exact counts.{directory}
Do not commit, push, amend, rebase, stash, reset, clean, overwrite uncommitted work, force, skip hooks or change git config without explicit request."""
        if not self.is_windows and platform.system() == "Darwin":
            description += """
Host platform: macOS. System strings does not support GNU encoding options: -e, -el, -e l or --encoding. Do not use these options with macOS system strings. For UTF-16LE binary text, use execute_code or application-managed Python to read bytes and decode the required encoding. Simply removing the encoding option can lose Unicode text; raw string candidates do not establish document structure or page order."""
        if powershell:
            return description
        return description + """
Use && for dependent steps. grep/rg exit 1 means no matches; diff exit 1 means differences. Avoid blanket || true. Preserve usable artifacts after optional QA failures."""

    @property
    def parameters(self) -> dict[str, Any]:
        # The same schema stays callable after local_environment switches shells.
        return {
            "type": "object",
            "properties": {
                "run_in_background": {
                    "type": "boolean",
                    "description": (
                        "TRUE for independent slow commands. "
                        "Start them together even when exact commands are provided. "
                        "False blocks later calls: use it for short, dependent or explicitly sequential work. "
                        "True returns job_id for job_output or job_kill."
                    ),
                    "default": False,
                },
                "command": {
                    "type": "string",
                    "maxLength": MAX_BASH_COMMAND_CHARS,
                    "description": (
                        "Command in the active shell's syntax. "
                        "Quote file paths with spaces using double quotes."
                    ),
                },
                "service": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Set true with run_in_background=true for servers (including temporary HTTP previews). "
                        "Verify readiness without waiting for exit. The turn waits for ordinary jobs only."
                    ),
                },
                "lifetime": {
                    "type": "string",
                    "enum": [BASH_LIFETIME_TURN, BASH_LIFETIME_RUNTIME],
                    "default": BASH_LIFETIME_TURN,
                    "description": (
                        "turn cleans up temporary services at turn end. Only for user-requested persistent "
                        "services, use runtime with run_in_background=true. Verify and report URL and job_id. "
                        "Stops on job_kill or runtime exit."
                    ),
                },
            },
            "required": ["command"],
            "additionalProperties": False,
        }

    @staticmethod
    def _require_background_choice(schema: dict[str, Any]) -> None:
        # Ask new model calls to decide up front. Historical calls without the
        # flag still validate against parameters and execute in the foreground.
        schema["required"] = ["run_in_background", "command"]
        schema["properties"]["run_in_background"].pop("default")

    def to_schema(self) -> dict[str, Any]:
        schema = super().to_schema()
        self._require_background_choice(schema["input_schema"])
        return schema

    def to_openai_schema(self) -> dict[str, Any]:
        schema = super().to_openai_schema()
        self._require_background_choice(schema["function"]["parameters"])
        return schema

    async def execute(
        self,
        command: str,
        *,
        run_in_background: bool = False,
        service: bool = False,
        lifetime: str = BASH_LIFETIME_TURN,
        _invocation_context: ToolInvocationContext | None = None,
    ) -> ToolResult:
        # Take one-shot consent before any preflight await or early return.
        # A filesystem retry receives it again only from this permission chain.
        approvals, self._approved_safety_commands = self._approved_safety_commands, set()
        if not isinstance(service, bool) or (service and run_in_background is not True):
            return _bash_failure(
                "service must be a boolean. Set run_in_background=true for a service.",
                exit_code=-1, raw_output={"code": "INVALID_TOOL_ARGUMENTS"},
            )
        if lifetime not in (BASH_LIFETIME_TURN, BASH_LIFETIME_RUNTIME) or (
            lifetime == BASH_LIFETIME_RUNTIME and not run_in_background
        ):
            return _bash_failure(
                "Use lifetime=turn or set run_in_background=true for lifetime=runtime.",
                exit_code=-1, raw_output={"code": "INVALID_TOOL_ARGUMENTS"},
            )
        if lifetime == BASH_LIFETIME_RUNTIME and self._resolve_registry(_invocation_context) is not self.job_registry:
            return _bash_failure(
                "A persistent service needs the main session. Use a turn job or ask the parent to start it.",
                exit_code=-1, raw_output={"code": "BACKGROUND_NOT_SUPPORTED"},
            )
        # Scratch is optional for a shell command: an access error is logged
        # and the command still runs. A path rejected by a safety check (or
        # not yet validated) is never handed to the command.
        if self._skill_scratch_dir is not None:
            try:
                await try_prepare_scratch(self._skill_scratch_dir)
            except SkillScratchUnavailable as exc:
                # Never let "$BOX_AGENT_SCRATCH_DIR/file" expand to "/file".
                if SKILL_SCRATCH_ENV in command.upper() or str(self._skill_scratch_dir.path) in command:
                    return _bash_failure(str(exc), exit_code=-1, raw_output={"code": exc.code})
        return await self._execute_command(
            command, approvals=approvals, run_in_background=run_in_background, lifetime=lifetime,
            service=service, invocation_context=_invocation_context,
        )

    async def _execute_command(
        self,
        command: str,
        *,
        approvals: set[str],
        run_in_background: bool = False,
        service: bool = False,
        lifetime: str = BASH_LIFETIME_TURN,
        invocation_context: ToolInvocationContext | None = None,
    ) -> ToolResult:
        transferred = False
        try:
            if len(command) > MAX_BASH_COMMAND_CHARS:
                error = (
                    "BASH_ARGUMENT_TOO_LARGE: bash.command is "
                    f"{len(command)} characters; limit is {MAX_BASH_COMMAND_CHARS}. "
                    "Do not put generated file bodies, heredocs, or base64 payloads in bash. "
                    "Use ordered write_file chunks for large text artifacts."
                )
                return _bash_failure(error, exit_code=1)
            runtime_syntax_error = detect_invalid_runtime_executable_syntax(command)
            if runtime_syntax_error:
                return _bash_failure(runtime_syntax_error, exit_code=1)
            # --- Safety checks ---
            command_env = self._command_environment()
            if source_error := builtin_skill_command_write_error(
                command, self.workspace_dir, self._builtin_skills_dir,
                environment=command_env,
            ):
                return _bash_failure(source_error, exit_code=1)
            bypass_error = detect_pptx_self_check_bypass(None, command)
            if bypass_error:
                return _bash_failure(bypass_error, exit_code=1)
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
                return _bash_failure(image_status_error, exit_code=1)

            lark_identity_error = _detect_lark_user_mode_violation(command)
            if lark_identity_error:
                return _bash_failure(
                    error=f"Blocked: {lark_identity_error}\nCommand: {command}",
                    stderr=f"Blocked: {lark_identity_error}",
                    exit_code=1,
                )

            dingtalk_workspace_error = _detect_dingtalk_workspace_violation(command)
            if dingtalk_workspace_error:
                return _bash_failure(
                    error=f"Blocked: {dingtalk_workspace_error}\nCommand: {command}",
                    stderr=f"Blocked: {dingtalk_workspace_error}",
                    exit_code=1,
                )

            obsidian_cli_error = _detect_obsidian_cli_violation(command)
            if obsidian_cli_error:
                return _bash_failure(
                    error=f"Blocked: {obsidian_cli_error}\nCommand: {command}",
                    stderr=f"Blocked: {obsidian_cli_error}",
                    exit_code=1,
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
                if scratch_root:
                    try:
                        if await asyncio.wait_for(_run_scratch_io(is_safe_scratch_cleanup, command, scratch_root), 2):
                            danger_reason = None
                    except Exception:
                        # Keep normal approval when the scratch exemption cannot be verified.
                        log.warning("skill_scratch/cleanup_check_failed", exc_info=True)
            owned_cleanup_targets = (
                self.owned_file_cleanup.targets(command)
                if danger_reason == "rm: removes files/directories" else []
            )
            if owned_cleanup_targets:
                danger_reason = None
            if danger_reason:
                if (
                    not self.bypass_dangerous_command_approval
                    and _safety_approval_key(command, danger_reason) not in approvals
                ):
                    return _bash_failure(
                        error=(
                            f"Dangerous command requires approval: {danger_reason}. "
                            f"Command: {command}"
                        ),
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
                    return _bash_failure(
                        error=(
                            f"Command blocked (phase 1 permission engine): {escape_reason}. "
                            f"Cannot verify path permissions for this command pattern. "
                            f"Use absolute paths or request broader access."
                        ),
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
                        return _bash_failure(
                            error=(decision.reason or "Permission denied") + extracted_summary,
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
                    return _bash_failure(
                        error=(
                            f"Command blocked: {escape_reason}. "
                            f"Tools are restricted to workspace ({self.scope_root_dir}). "
                            f"Set 'allow_full_access: true' in config to allow full system access."
                        ),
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
                        return _bash_failure(error, exit_code=1)
                    if writing:
                        attachment_write_paths.append(target)

            if owned_cleanup_targets and self._perm:
                from .permissions import FILESYSTEM_WRITE
                for path in owned_cleanup_targets:
                    decision = await asyncio.to_thread(
                        self._perm.check, capability=FILESYSTEM_WRITE, resource={"path": str(path)}, tool_name="bash",
                    )
                    if not decision.allowed:
                        return _bash_failure(
                            decision.reason or "Permission denied", exit_code=1,
                            permission_request=decision.permission_request,
                        )

            # Best-effort backup of an approved delete, as before. Predicted
            # targets never refuse the command: shell semantics cannot be
            # predicted completely, so approval (not this list) controls the
            # delete. A target outside the allowed scope is simply not copied.
            if danger_reason:
                await asyncio.to_thread(self._backup_rm_targets, command)

            if tool_cancellation_requested():
                error = "Command cancelled before launch."
                return _bash_failure(error, exit_code=-1)

            registry = self._resolve_registry(invocation_context)

            async def finish_writes(exit_code: int) -> None:
                if exit_code != 0:
                    return
                from ..session_log import run_session_io
                from .attachment_versions import record_unrestricted_write

                def record_writes() -> None:
                    for target in attachment_write_paths:
                        record_unrestricted_write(self, target)
                        if self._perm:
                            self._perm.record_attachment_write(target)

                await run_session_io(record_writes)

            finalize = finish_writes if attachment_write_paths else None
            if run_in_background:
                try:
                    with registry.reserve_start(self.process_owner_id):
                        process = await self._create_subprocess(command, merge_stderr=True)
                except BackgroundJobLimitError as exc:
                    return BashOutputResult(
                        success=False,
                        error=str(exc),
                        stdout="",
                        stderr=str(exc),
                        exit_code=-1,
                        raw_output={"code": "BACKGROUND_JOB_LIMIT", "active_jobs": exc.active_ids},
                    )

                job = attach_process_job(
                    registry,
                    process=process,
                    command=command,
                    owner_id=self.process_owner_id,
                    entry="explicit",
                    lifetime=lifetime,
                    service=service,
                    on_exit=finalize,
                    invocation_context=invocation_context,
                    origin_tool_name=self.name,
                )

                return BashOutputResult(
                    success=True,
                    program_data=_background_program_data(job),
                    stdout=f"Background job started with ID: {job.job_id}",
                    stderr="",
                    status=job.status,
                    exit_code=job.exit_code,
                    job_id=job.job_id,
                    raw_output={
                        "code": "BACKGROUND_JOB_STARTED",
                        "job_id": job.job_id,
                        "kind": "bash",
                        **({"service": True} if job.service else {}),
                    },
                )

            else:
                # Foreground execution: stream stdout/stderr so timeout can promote to background.
                process = await self._create_subprocess(command, merge_stderr=False)
                stdout_chunks: list[bytes] = []
                stderr_chunks: list[bytes] = []
                promoted_job: list[BackgroundJob] = []

                async def _read_stream(stream: Any, target: list[bytes]) -> None:
                    # Keep an incomplete character with its stream across promotion.
                    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
                    while True:
                        chunk = await stream.read(_BACKGROUND_READ_CHUNK_BYTES)
                        data = decoder.decode(chunk, final=not chunk).encode("utf-8")
                        if promoted_job:
                            promoted_job[0].append_output(data)
                        else:
                            target.append(data)
                        if not chunk:
                            break

                readers = tuple(
                    asyncio.create_task(_read_stream(stream, chunks))
                    for stream, chunks in ((getattr(process, "stdout", None), stdout_chunks),
                                           (getattr(process, "stderr", None), stderr_chunks))
                    if stream is not None
                )
                if readers:
                    communicate_task = asyncio.create_task(_wait_for_command(process, readers))
                else:
                    communicate_task = asyncio.create_task(process.communicate())
                try:
                    timeout = self.default_timeout_seconds
                    deadline = time.monotonic() + timeout
                    resource_error: str | None = None
                    while not communicate_task.done():
                        if tool_cancellation_requested():
                            error = "Foreground command interrupted. Verify any partial effects before retrying."
                            return _bash_failure(error, exit_code=-1)
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            if readers and process.returncode is not None:
                                await asyncio.shield(communicate_task)
                            break
                        try:
                            await asyncio.wait_for(
                                asyncio.shield(communicate_task),
                                timeout=min(_FOREGROUND_RESOURCE_POLL_SECONDS, remaining),
                            )
                        except asyncio.TimeoutError:
                            if readers and process.returncode is not None:
                                continue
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
                    if (
                        resource_error is None
                        and not communicate_task.done()
                        and readers
                        and self.promote_on_timeout
                        and registry.has_capacity(self.process_owner_id)
                    ):
                        # Promote the live foreground process to a turn-scoped background job.
                        # Detach only the outer wait wrapper; keep stdout_reader/stderr_reader alive.
                        with registry.reserve_start(self.process_owner_id):
                            communicate_task.cancel()
                            await asyncio.gather(communicate_task, return_exceptions=True)

                        job = attach_process_job(
                            registry,
                            process=process,
                            command=command,
                            owner_id=self.process_owner_id,
                            entry="handoff",
                            invocation_context=invocation_context,
                            origin_tool_name=self.name,
                            existing_readers=readers,
                            on_registered=promoted_job.append,
                            on_exit=finalize,
                        )
                        transferred = True

                        partial_out = b"".join(stdout_chunks).decode("utf-8", errors="replace")
                        partial_err = b"".join(stderr_chunks).decode("utf-8", errors="replace")
                        notice, raw_output = format_promoted_notice(job, timeout_seconds=timeout)
                        stdout_display, stderr_display, dropped = _truncate_bash_streams(partial_out, partial_err)
                        program_data = _background_program_data(job, stdout_display, stderr_display)
                        stdout_display = f"{stdout_display}\n{notice}" if stdout_display else notice
                        if dropped:
                            raw_output["dropped_chars"] = dropped
                        return BashOutputResult(
                            success=True,
                            program_data=program_data,
                            stdout=stdout_display,
                            stderr=stderr_display,
                            persistence_content=(
                                _format_bash_result_content(partial_out, partial_err, job_id=job.job_id,
                                                            status=job.status, exit_code=None)
                                if dropped else None
                            ),
                            status=job.status,
                            exit_code=None,
                            job_id=job.job_id,
                            raw_output=raw_output,
                        )

                    if resource_error is not None or not communicate_task.done():
                        # Kill the whole process group and reap; readers are cleaned in finally.
                        await self._kill_process_tree(process)
                        if not communicate_task.done():
                            communicate_task.cancel()
                        await asyncio.gather(communicate_task, return_exceptions=True)
                        error_msg = resource_error or (
                            f"Command timed out after {timeout} seconds and its process "
                            "tree was stopped. Preserve existing artifacts, skip or fix "
                            "this step, and continue with a warning when possible."
                        )
                        return _bash_failure(error_msg, exit_code=-1)
                    if readers:
                        communicate_task.result()
                        stdout, stderr = b"".join(stdout_chunks), b"".join(stderr_chunks)
                    else:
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
                    if is_success and finalize is not None:
                        await finalize(0)
                    error_msg = None
                    model_context = None
                    preview_omitted = False
                    if not is_success:
                        error_msg = f"Command failed with exit code {process.returncode}"
                        # Keep the native exit-code field in the host receipt.
                        # The model already gets the code in the diagnostic.
                        model_context = f"Error: {error_msg}"
                        if stdout_text or stderr_text:
                            from ..tool_result_storage import generate_preview

                            # Reserve the exit diagnostic before a long log can
                            # force the whole result out of a small context.
                            streams = _format_bash_result_content(stdout_text, stderr_text)
                            preview, preview_omitted = generate_preview(
                                streams, max_chars=FAILURE_PREVIEW_CHARS - len(model_context) - 2,
                            )
                            model_context = f"{preview}\n\n{model_context}"

                    return BashOutputResult(
                        success=is_success,
                        program_data={"stdout": stdout_text, "stderr": stderr_text, "exit_code": process.returncode},
                        error=error_msg,
                        model_context=model_context,
                        stdout=stdout_text,
                        stderr=stderr_text,
                        exit_code=process.returncode or 0,
                        raw_output=raw_output,
                        persistence_content=complete_content if dropped or preview_omitted else None,
                    )

                finally:
                    if not transferred:
                        for t in readers:
                            if not t.done():
                                t.cancel()
                        if (process.returncode is None or not communicate_task.done()
                                or getattr(process, "_box_agent_windows_job", None)):
                            await self._cleanup_foreground_process(process, communicate_task)
                        elif readers and is_process_group_alive(process):
                            # The foreground caller has no job_id with which to stop leftover children.
                            start_cleanup(self._kill_process_tree(process), name="bash-reap-group",
                                          owner=("bash", id(process)))
                        if readers:
                            await asyncio.gather(*readers, return_exceptions=True)
                        if guard_task := getattr(process, "_box_agent_guard_task", None):
                            await asyncio.shield(guard_task)

        except Exception as e:
            return _bash_failure(str(e), exit_code=-1)
