"""Safety utilities for agent tools.

Provides dangerous command detection, path validation, file backup,
and user confirmation for destructive operations.
"""

import glob
import os
import platform
import re
import shlex
import shutil
import sys
from collections.abc import Iterable, Mapping
from datetime import datetime
from pathlib import Path

from .skill_scratch import _is_link_or_reparse_point
from .shell_inspection import (
    UNRESOLVED_DIRECTORY,
    ShellInspection,
    ShellInvocation,
    ShellRedirection,
    inspect_shell_command,
    mask_data_heredoc_bodies,
    mask_openssl_subject_args,
    mask_readonly_awk_programs,
    mask_readonly_sed_programs,
)
from .python_shell_inspection import mask_python_non_path_literals

from box_agent.user_paths import state_path
from box_agent.resource_paths import bundled_resource_dir

# Global trash directory for file backups
TRASH_DIR = state_path('trash')
BUILTIN_SKILLS_ROOT = bundled_resource_dir("skills", package_dir=Path(__file__).resolve().parents[1])


def builtin_skill_write_error(
    path: Path, skills_root: Path | None = None, *, include_ancestors: bool = False,
) -> str | None:
    """Packaged Skill resources and shared expert caches are never task output."""
    resolved = path.resolve()
    experts_root = state_path("experts/packages").resolve()
    if (resolved.is_relative_to(experts_root)
            or (include_ancestors and experts_root.is_relative_to(resolved))):
        return (
            "EXPERT_PACKAGE_READ_ONLY: cached expert files cannot be changed by task tools. "
            "Write task artifacts in the task workspace."
        )
    bundled_root = BUILTIN_SKILLS_ROOT.resolve()
    managed_root = skills_root.resolve() if skills_root is not None else None
    contains_managed_source = (
        include_ancestors and managed_root is not None
        and managed_root != bundled_root and managed_root.is_relative_to(resolved)
    )
    if (resolved.is_relative_to(bundled_root)
            or (managed_root is not None and resolved.is_relative_to(managed_root))
            or contains_managed_source
            or (include_ancestors and bundled_root.is_relative_to(resolved))):
        return (
            "BUILTIN_SKILL_READ_ONLY: bundled Skill files cannot be changed by task tools. "
            "Write task outputs in the workspace. If a bundled script fails, "
            "report the error; do not patch the script or bypass its validator."
        )
    return None


def builtin_skill_command_write_error(
    command: str, workspace: Path | None, skills_root: Path | None = None, *,
    environment: Mapping[str, str] | None = None,
) -> str | None:
    """Reject direct shell/inline-code mutations of bundled Skill resources.

    This is a command guard, not an OS sandbox for arbitrary external programs.
    File-tool writes are checked separately against their resolved target.
    """
    initial_cwd = workspace or Path.cwd()
    environment = {**(os.environ if environment is None else environment), "PWD": str(initial_cwd)}
    inspection = inspect_shell_command(command, environment=environment)
    invalidated_directories: set[Path] = set()

    def directory_may_change(path: Path) -> bool:
        resolved = path.resolve(strict=False)
        return any(
            path.is_relative_to(changed) or resolved.is_relative_to(changed)
            for changed in invalidated_directories
        )

    directory_error = (
        "BUILTIN_SKILL_READ_ONLY: No part of this command ran. Cannot resolve a relative write after changing directories. "
        "Use an absolute output path or a separate Bash call."
    )

    def working_directories(changes: tuple[str, ...]) -> tuple[Path, ...] | None:
        directories = (initial_cwd,)
        for change in changes:
            if change == UNRESOLVED_DIRECTORY:
                return None
            possible: dict[Path, None] = {}
            for cwd in directories:
                candidate = Path(change).expanduser()
                candidate = Path(os.path.abspath(candidate if candidate.is_absolute() else cwd / candidate))
                possible[candidate] = None
                try:
                    available = (
                        candidate.is_dir() and os.access(candidate, os.X_OK)
                        and not directory_may_change(candidate)
                    )
                except (OSError, RuntimeError):
                    available = False
                if not available:
                    # A preceding command may create the directory. Both a
                    # successful cd and a failed cd remain possible.
                    possible[cwd] = None
                if len(possible) > 128:
                    return None
            directories = tuple(possible)
        return directories

    skills_root = (skills_root or BUILTIN_SKILLS_ROOT).resolve()
    if any(
        "BOX_AGENT_SOFFICE" in invocation.executable
        or Path(invocation.expand_word(invocation.executable_index, invocation.executable)).name.lower().removesuffix(".exe")
        in {"soffice", "libreoffice"}
        or invocation.expand_word(invocation.executable_index, invocation.executable) == environment.get("BOX_AGENT_SOFFICE")
        for invocation in inspection.invocations
    ):
        # Reuse the same output roles even when full access has no permission engine.
        from .permissions import extract_relative_shell_paths

        try:
            paths = extract_relative_shell_paths(command, initial_cwd, environment=environment)
        except ValueError as exc:
            return str(exc)
        for path, write in paths.items():
            if write and (error := builtin_skill_write_error(Path(path), skills_root)):
                return error
    events = sorted(
        (*inspection.invocations, *inspection.redirections),
        key=lambda event: event.sequence_index,
    )
    for event in events:
        if isinstance(event, ShellRedirection):
            if ">" not in event.operator:
                continue
            target = event.expand_target()
            if event.operator.endswith("&") and (target.isdigit() or target == "-"):
                continue
            path = Path(target).expanduser()
            directories = (initial_cwd,) if path.is_absolute() else working_directories(event.directory_changes)
            if directories is None:
                return directory_error
            for cwd in directories:
                destination = path if path.is_absolute() else cwd / path
                pattern = Path(event.target_glob_pattern()).expanduser()
                pattern = pattern if pattern.is_absolute() else cwd / pattern
                targets = glob.glob(str(pattern)) if event.glob_target else []
                for target in targets or [str(destination)]:
                    if error := builtin_skill_write_error(Path(target), skills_root):
                        return error
            continue
        invocation = event
        name = Path(invocation.executable).name.lower().removesuffix(".exe")
        args = invocation.arguments
        if name in {"cd", "set-location"} and args:
            continue
        targets: tuple[str, ...] = ()
        target_indices: tuple[int, ...] = ()
        copy_sources: list[str] = []
        copy_source_indices: list[int] = []
        protect_ancestors = True
        if name in {"cp", "install", "mv", "copy-item", "move-item"} and args:
            operands: list[str] = []
            operand_indices: list[int] = []
            explicit_target: str | None = None
            explicit_target_index = 0
            no_target_directory = False
            protect_ancestors = name in {"mv", "move-item"}
            options = iter(enumerate(args))
            for option_index, option in options:
                if option == "--":
                    for index, value in options:
                        operands.append(value)
                        operand_indices.append(index)
                    break
                if not option.startswith("-") or option == "-":
                    operands.append(option)
                    operand_indices.append(option_index)
                    continue
                if name in {"copy-item", "move-item"}:
                    parameter, has_value, value = option.lower().partition(":")
                    parameter = next((
                        known for known in ("-path", "-literalpath", "-destination", "-recurse")
                        if len(parameter) > 1 and known.startswith(parameter)
                    ), parameter)
                    if parameter in {"-pspath", "-lp"}:
                        parameter = "-literalpath"
                    if parameter in {"-path", "-literalpath", "-destination"}:
                        value_index, value = (
                            (option_index, option.partition(":")[2]) if has_value
                            else next(options, (option_index, ""))
                        )
                        if parameter == "-destination":
                            explicit_target_index, explicit_target = value_index, value
                        else:
                            operands.append(value)
                            operand_indices.append(value_index)
                    elif parameter == "-recurse":
                        protect_ancestors = True
                    continue
                long_option, has_value, value = option.partition("=")
                is_long_option = long_option.startswith("--") and len(long_option) > 2
                if name == "cp" and is_long_option and any(
                    mode.startswith(long_option) for mode in ("--recursive", "--archive", "--parents")
                ):
                    protect_ancestors = True
                    continue
                if option.lower() == "-recurse":
                    protect_ancestors = True
                    continue
                if option == "--no-target-directory":
                    no_target_directory = True
                    continue
                if option == "-t" or option.lower() == "-destination":
                    explicit_target_index, explicit_target = next(options, (option_index, ""))
                    continue
                if is_long_option and "--target-directory".startswith(long_option):
                    if has_value:
                        explicit_target_index, explicit_target = option_index, value
                    else:
                        explicit_target_index, explicit_target = next(options, (option_index, ""))
                    continue
                value_options = {"--suffix"}
                if name == "install":
                    value_options.update({"--mode", "--owner", "--group", "--strip-program"})
                if is_long_option and any(value_option.startswith(long_option) for value_option in value_options):
                    if not has_value:
                        next(options, None)
                elif option.startswith("-") and not option.startswith("--"):
                    for index, letter in enumerate(option[1:], start=1):
                        if letter == "T":
                            no_target_directory = True
                        if letter == "Z":
                            break
                        if name == "cp" and letter in {"R", "r", "a"}:
                            protect_ancestors = True
                        if letter in ({"S", "t", "m", "o", "g"} if name == "install" else {"S", "t"}):
                            value_index, value = (option_index, option[index + 1:]) if option[index + 1:] else next(options, (option_index, ""))
                            if letter == "t":
                                explicit_target = value
                                explicit_target_index = value_index
                            break
            targets = (explicit_target,) if explicit_target is not None else tuple(operands[-1:])
            target_indices = (explicit_target_index,) if explicit_target is not None else tuple(operand_indices[-1:])
            copy_sources = operands if explicit_target is not None else operands[:-1]
            copy_source_indices = operand_indices if explicit_target is not None else operand_indices[:-1]
        elif name == "rsync":
            value_options = {
                "--rsh", "--filter", "--exclude", "--exclude-from", "--include", "--include-from",
                "--files-from", "--compare-dest", "--copy-dest", "--link-dest", "--rsync-path",
                "--backup-dir", "--temp-dir", "--partial-dir", "--out-format", "--log-file",
                "--password-file", "--bwlimit", "--port", "--timeout", "--contimeout",
                "--modify-window", "--max-size", "--min-size", "--block-size", "--chmod",
                "--suffix", "--chown", "--usermap", "--groupmap", "--max-delete",
                "--remote-option", "--compress-level", "--compress-choice", "--checksum-seed",
                "--address", "--sockopts", "--protocol", "--iconv", "--skip-compress",
                "--write-batch", "--only-write-batch", "--read-batch", "--info", "--debug",
            }
            operands = []
            operand_indices = []
            options = iter(enumerate(args))
            for option_index, option in options:
                if option == "--":
                    for index, value in options:
                        operands.append(value)
                        operand_indices.append(index)
                    break
                if not option.startswith("-") or option == "-":
                    operands.append(option)
                    operand_indices.append(option_index)
                    continue
                long_option, has_value, _ = option.partition("=")
                if long_option.startswith("--") and len(long_option) > 2 and not has_value and any(
                    value_option.startswith(long_option) for value_option in value_options
                ):
                    next(options, None)
                elif not option.startswith("--"):
                    for index, letter in enumerate(option[1:], start=1):
                        if letter in {"e", "f", "B", "T", "M"}:
                            if index == len(option) - 1:
                                next(options, None)
                            break
            targets = tuple(operands[-1:])
            target_indices = tuple(operand_indices[-1:])
        elif name in DELETE_COMMAND_REASONS or name in {"tee", "chmod", "chown", "touch"}:
            targets = args
            target_indices = tuple(range(len(args)))
        elif name == "sed" and any(arg.startswith("-i") for arg in args):
            targets = args
            target_indices = tuple(range(len(args)))
        else:
            # Quoted paths inside Python/JS are not shell words of their own.
            # Inspect path arguments, not arbitrary quoted file contents.
            code = " ".join(args)
            literal = r"['\"]([^'\"\n]+)['\"]"
            targets = tuple(
                match
                for pattern in (
                    rf"\b(?:writeFile(?:Sync)?|appendFile(?:Sync)?|unlink(?:Sync)?|remove|rmtree)\s*\(\s*{literal}",
                    rf"\bPath\s*\(\s*{literal}\s*\)\.(?:write_text|write_bytes|unlink)\s*\(",
                    rf"\bopen\s*\(\s*{literal}\s*,\s*['\"][wax]",
                )
                for match in re.findall(pattern, code)
            )
        if not targets:
            continue
        expanded_targets = (
            tuple(invocation.expand_argument(index, target) for index, target in zip(target_indices, targets))
            if target_indices else tuple(invocation.expand_known_parameters(target) for target in targets)
        )
        expanded_sources = tuple(
            invocation.expand_argument(index, source)
            for source, index in zip(copy_sources, copy_source_indices)
        )
        # A relative source still depends on earlier cd commands when the
        # destination is absolute (including mv/Move-Item source protection).
        directories = (
            (initial_cwd,) if all(Path(path).expanduser().is_absolute() for path in (*expanded_targets, *expanded_sources))
            else working_directories(invocation.directory_changes)
        )
        if directories is None:
            return directory_error
        changed_directories: set[Path] = set()
        for cwd in directories:
            candidates = expanded_targets
            stable_copy_directory: Path | None = None
            if name in DELETE_COMMAND_REASONS or name in {
                "cp", "install", "copy-item", "move-item", "rsync", "mv", "tee", "chmod", "chown", "touch", "sed",
            }:
                # Shell destination patterns can themselves name a protected
                # file/link. Check every match, including directory-form copies.
                target_matches: list[str] = []
                for target, index, value in zip(expanded_targets, target_indices, targets):
                    path = Path(target).expanduser()
                    literal = str(path if path.is_absolute() else cwd / path)
                    pattern = Path(invocation.expand_argument(index, value, glob_pattern=True)).expanduser()
                    pattern = pattern if pattern.is_absolute() else cwd / pattern
                    target_matches.extend(glob.glob(str(pattern)) or [literal])
                candidates = tuple(target_matches)
            if name in {"cp", "install", "mv", "copy-item", "move-item"} and not no_target_directory:
                destinations = candidates
                for destination_value in destinations:
                    destination = Path(destination_value).expanduser()
                    destination = destination if destination.is_absolute() else cwd / destination
                    destination = destination.resolve(strict=False)
                    if len(destinations) == 1 and destination.is_dir() and copy_sources:
                        stable_copy_directory = destination
                    for source, source_index in zip(copy_sources, copy_source_indices):
                        source_path = Path(invocation.expand_argument(source_index, source)).expanduser()
                        source_path = source_path if source_path.is_absolute() else cwd / source_path
                        source_pattern = Path(invocation.expand_argument(source_index, source, glob_pattern=True)).expanduser()
                        source_pattern = source_pattern if source_pattern.is_absolute() else cwd / source_pattern
                        matches = glob.glob(str(source_pattern)) or [str(source_path)]
                        candidates += tuple(str(destination / Path(match).name) for match in matches)
                        candidates += (str(destination / source_path.name),)
                        copy_contents = name in {"cp", "copy-item"} and (
                            source in {".", ".."} or source.rstrip("/\\").endswith(("/.", "\\."))
                            or (sys.platform == "darwin" and protect_ancestors and source.endswith("/"))
                        )
                        if copy_contents:
                            if source_path.is_dir() and destination.is_dir():
                                candidates += tuple(str(destination / child.name) for child in source_path.iterdir())
                            stable_copy_directory = None
                        if not source_path.exists() or any(
                            arg.startswith("--") and len(arg) > 2
                            and "--parents".startswith(arg.partition("=")[0]) for arg in args
                        ):
                            stable_copy_directory = None
                        if glob.has_magic(source_pattern.name):
                            # The source or destination directory may be created
                            # before the copy; inspect existing target entries too.
                            candidates += tuple(str(match) for match in destination.glob(source_pattern.name))
            if name in {"mv", "move-item"}:
                for source, source_index in zip(copy_sources, copy_source_indices):
                    source_path = Path(invocation.expand_argument(source_index, source)).expanduser()
                    source_path = source_path if source_path.is_absolute() else cwd / source_path
                    source_pattern = Path(invocation.expand_argument(source_index, source, glob_pattern=True)).expanduser()
                    source_pattern = source_pattern if source_pattern.is_absolute() else cwd / source_pattern
                    for source_target in glob.glob(str(source_pattern)) or [str(source_path)]:
                        if error := builtin_skill_write_error(Path(source_target), skills_root, include_ancestors=True):
                            return error
                        candidates += (source_target,)
            for candidate_index, target in enumerate(candidates):
                if target.startswith("-") and name not in {"cp", "install", "rsync"}:
                    continue
                path = Path(target).expanduser()
                path = path if path.is_absolute() else cwd / path
                container = (
                    candidate_index < len(expanded_targets)
                    and stable_copy_directory is not None
                    and path.resolve(strict=False) == stable_copy_directory
                    and skills_root != BUILTIN_SKILLS_ROOT.resolve()
                    and not BUILTIN_SKILLS_ROOT.resolve().is_relative_to(path.resolve())
                )
                if error := builtin_skill_write_error(
                    path, skills_root, include_ancestors=protect_ancestors and not container,
                ):
                    return error
                if (
                    candidate_index < len(expanded_targets)
                    and stable_copy_directory is not None
                    and path.resolve(strict=False) == stable_copy_directory
                ):
                    # A copy into an existing directory changes its entries,
                    # not the availability of the directory itself.
                    continue
                try:
                    if path.is_dir():
                        changed_directories.add(Path(os.path.abspath(path)))
                        if name == "mv" or name in DELETE_COMMAND_REASONS:
                            changed_directories.add(path.parent.resolve(strict=False) / path.name)
                        else:
                            changed_directories.add(path.resolve(strict=False))
                except (OSError, RuntimeError):
                    pass
        invalidated_directories.update(changed_directories)
    return None

# Approval, per-turn refusals and backup target parsing must recognize the same verbs.
DELETE_COMMAND_REASONS = {
    "remove-item": "Remove-Item: removes files/directories",
    "del": "del: removes files/directories",
    "erase": "erase: removes files/directories",
    "unlink": "unlink: removes a file",
    "rm": "rm: removes files/directories",
    "rmdir": "rmdir: removes directories",
    "ri": "ri: removes files/directories",
    "rd": "rd: removes files/directories",
}
_DANGEROUS_EXECUTABLE_REASONS = {
    **DELETE_COMMAND_REASONS,
    "chmod": "chmod: changes file permissions",
    "chown": "chown: changes file ownership",
    "dd": "dd: raw disk write",
    "format": "format: formats disk",
    "kill": "kill: terminates processes",
    "killall": "killall: terminates processes by name",
    "launchctl": "launchctl: manages system services",
    "pkill": "pkill: terminates processes by pattern",
    "reboot": "reboot: reboots the system",
    "shutdown": "shutdown: shuts down the system",
}
_DANGEROUS_CANDIDATE_RE = re.compile(
    r"(?i)(?:^|[;&|\n])\s*(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*"
    r"(?:command\s+|env(?:\s+\S+)*?\s+|exec\s+|nohup\s+|sudo\s+)?"
    rf"(?:{'|'.join(map(re.escape, DELETE_COMMAND_REASONS))}|kill|killall|pkill|mkfs(?:\.[^\s;&|]+)?|dd|shutdown|"
    r"reboot|sudo|chmod|chown|format|diskutil|launchctl)(?:\s|$)"
)
_TRUSTED_DYNAMIC_EXECUTABLE_REFERENCES = frozenset(
    {
        "$BOX_AGENT_DINGTALK_CLI",
        "${BOX_AGENT_DINGTALK_CLI}",
    }
)
_RUNTIME_EXECUTABLE_FALLBACKS: dict[str, tuple[str, ...]] = {
    "BOX_AGENT_NODE": ("node",),
    "BOX_AGENT_NPM": ("npm",),
    "BOX_AGENT_NPX": ("npx",),
    "BOX_AGENT_PYTHON": ("python3",),
    "BOX_AGENT_PYTHON3": ("python3",),
    "BOX_AGENT_SOFFICE": ("soffice", "libreoffice"),
    "BOX_AGENT_SANDBOX_PYTHON": ("python3",),
    "BOX_AGENT_BUNDLED_PYTHON": ("python3",),
    "HYPERFRAMES_BROWSER_PATH": (),
    "PRODUCER_HEADLESS_SHELL_PATH": (),
}
_SHELL_ASSIGNMENT_WORD_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)(?:\[[^\]]+\])?\+?=")
_SHELL_VARIABLE_NAME_RE = re.compile(
    r"^(?:\$([A-Za-z_][A-Za-z0-9_]*)|\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-[^}]*)?\}|%([A-Za-z_][A-Za-z0-9_]*)%)$"
)
_HOME_EXECUTABLE_PATH_RE = re.compile(r"\$(?:HOME|\{HOME\})/[\w./~+,:=@% \-]+")
# Deliberately recognize only a literal path word, not general shell expansion.
_LITERAL_PATH_WORD = (
    r"(?:[\w./~+,:=@%\-]|\\[ \t])+"
    r"|'[\w./~+,:=@% \-]+'"
    r'|"[\w./~+,:=@% \-]+"'
)
_LITERAL_EXECUTABLE_PREFIX_RE = re.compile(
    rf'^\s*(?:cd\s+(?P<directory>{_LITERAL_PATH_WORD})\s*&&\s*)?'
    rf'(?P<name>[A-Za-z_][A-Za-z0-9_]*)=(?P<path>{_LITERAL_PATH_WORD})\s*&&\s*'
    r'(?P<reference>"\$(?:[A-Za-z_][A-Za-z0-9_]*|\{[A-Za-z_][A-Za-z0-9_]*\})")'
    r'(?=\s|[;&|<>]|$)'
)
_MALFORMED_RUNTIME_FALLBACK_RE = re.compile(
    r"(?P<quote>['\"]?)\$(?P<name>BOX_AGENT_(?:PYTHON|PYTHON3|NPM|NPX|NODE))"
    r":-(?P<fallback>[A-Za-z0-9_.+-]+)(?P=quote)"
)

# Patterns indicating scope escape (absolute paths, cd to outside workspace)
_ESCAPE_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"\bcd\s+/"), "cd to absolute path"),
    (re.compile(r"\bcd\s+~"), "cd to home directory"),
    # Windows: `cd C:\...` / `cd D:/...`. Single drive letter only so URL
    # schemes (`http:`, `file:`) aren't mistaken for drives.
    (re.compile(r"\bcd\s+[A-Za-z]:[\\/]"), "cd to Windows absolute path"),
    (re.compile(r'(?:^|\s|;|&&|\|\|)(?:cat|less|head|tail|grep|awk|sed)\s+/'), "read from absolute path"),
    # Windows read tools: `cat/type/Get-Content C:\...`. Include PowerShell
    # equivalents that models reach for on Windows once POSIX tools are blocked.
    (re.compile(r'(?:^|\s|;|&&|\|\|)(?:cat|type|less|head|tail|grep|awk|sed|Get-Content|gc)\s+[A-Za-z]:[\\/]'),
     "read from Windows absolute path"),
    # `cp`/`mv`/`ln` writing to an absolute path. Match only when the FIRST
    # argument (source) starts with `/`. The previous form `\s+.*/` matched
    # any `cp ... /` anywhere on the line, which falsely flagged commands like
    # `cp slides/x.png output/rendered/` (all relative, just contains a slash).
    (re.compile(r'(?:^|\s|;|&&|\|\|)(?:cp|mv|ln)\s+/'), "file operation with absolute path"),
    # Windows copy/move first-arg drive-letter path.
    (re.compile(r'(?:^|\s|;|&&|\|\|)(?:cp|mv|ln|copy|move|Copy-Item|Move-Item)\s+[A-Za-z]:[\\/]'),
     "file operation with Windows absolute path"),
    # Real shell redirects: `>`/`>>` (optionally with fd prefix like `2>`) followed
    # by `/`. Must be preceded by whitespace, start-of-string, or an fd digit so
    # that `>/` appearing inside an HTML tag or a sed/perl substitution body
    # (e.g. `<\/h1>/<h1>` after the closing `>` of the previous tag) is not
    # mis-classified as a redirect to an absolute path.
    (re.compile(r'(?:^|[\s\d])>{1,2}\s*/'), "redirect to absolute path"),
    # Redirect to Windows absolute path.
    (re.compile(r'(?:^|[\s\d])>{1,2}\s*[A-Za-z]:[\\/]'), "redirect to Windows absolute path"),
    # Home directory references: ~ and $HOME/${HOME} anywhere as path tokens
    # Exclude awk/perl regex match operators `~`, `!~`, `=~`.
    (re.compile(r'(?<![\w!=])~(?=/|\s|;|"|\'|&|\||$)'), "command references home directory via ~"),
    (re.compile(r'\$(?:HOME\b|\{HOME\})'), "command references home directory via $HOME"),
]

# sed/perl-style substitution `s<delim>pattern<delim>replacement<delim>[flags]`.
# Stripped from the command BEFORE pattern matching so the regex bodies in
# `sed 's/.../.../g'`, `perl -0pi -e 's|...|...|'`, etc. do not yield false
# positives like "redirect to absolute path" via a stray `>/` inside the
# pattern (e.g. `<\/strong>/<strong>` ends with `>/<`). Mirror of the same
# constant in `permissions.py::extract_absolute_paths`.
#
# The expression must stand alone as a shell argument (or one `;`-separated
# command inside a sed/perl script): `s` has to start the string or follow
# whitespace, a quote, `;`, `{`, `(`, `|`, `&` or `=`, and the trailing flags
# must be followed by the end, whitespace, a quote, `;`, `}`, `)`, `|` or `&`.
# Without these boundaries a plain absolute path with a directory named `s`
# (e.g. `/private/tmp/claude-1/s/3187/scratchpad/ppt_ws/deck`) was mangled
# into `/private/tmp/claude-1/ _ws/deck` and then denied as out of scope.
# Shared by `permissions.extract_absolute_paths`.
_SED_SUBST_RE = re.compile(
    r"""
    (?<![^\s'"`;{(|&=])         # start, or after whitespace/quote/separator
    s
    ([/|#,@!:%])                # the chosen delimiter (group 1)
    # Bodies: an escape pair, or any other char that is neither the delimiter
    # nor a backslash. A lone `\\` must only match through the escape branch;
    # letting `.` also take it made the split ambiguous and backtracking
    # exponential on long backslash runs once the trailing lookahead failed.
    (?:\\.|(?!\1)[^\\\n])*      # pattern body
    \1
    (?:\\.|(?!\1)[^\\\n])*      # replacement body
    \1
    [a-zA-Z0-9]*                # optional flags (g, i, m, numeric occurrence, ...)
    (?=$|[\s'"`;})|&])          # must end the argument / script command
    """,
    re.VERBOSE,
)

# /dev/ special files that are safe to redirect to / read from.
# Only sinks and standard streams — NOT unbounded sources like
# /dev/zero, /dev/random, /dev/urandom which can OOM via communicate().
_DEV_ALLOWLIST = re.compile(
    r"^/dev/(null|stdin|stdout|stderr)$"
)


def trusted_runtime_executable_references(
    environment: Mapping[str, str] | None,
) -> frozenset[str]:
    """Return trusted shell references backed by injected executable paths."""

    if not environment:
        return frozenset()
    references: set[str] = set()
    for name, fallbacks in _RUNTIME_EXECUTABLE_FALLBACKS.items():
        value = environment.get(name)
        if not isinstance(value, str) or not value.strip():
            continue
        executable = Path(value)
        try:
            trusted = (
                executable.is_absolute()
                and executable.is_file()
                and os.access(executable, os.X_OK)
            )
        except OSError:
            trusted = False
        if not trusted:
            continue
        references.update({f"${name}", f"${{{name}}}", f"%{name}%"})
        references.update(f"${{{name}:-{fallback}}}" for fallback in fallbacks)
    return frozenset(references)


def _literal_executable_inspection_command(
    command: str, inspection: ShellInspection, trusted_references: frozenset[str],
) -> str | None:
    """Rewrite one provably literal executable for inspection, never execution.

    Restrict the prefix to an optional literal ``cd`` followed by an assignment
    and an immediately adjacent quoted invocation joined by ``&&``.  General
    shell control flow and variable expansion cannot be resolved by this parser.
    """
    if platform.system() == "Windows" or inspection.substitutions or inspection.ambiguous_regions:
        return None
    match = _LITERAL_EXECUTABLE_PREFIX_RE.match(command)
    if match is None:
        return None
    if _shell_environment_mutations(inspection)[1]:
        return None
    name = match.group("name")
    # Reassignment of a host-owned executable variable must not inherit trust.
    if name in _RUNTIME_EXECUTABLE_FALLBACKS or any(
        _shell_reference_variable(reference) == name for reference in trusted_references
    ):
        return None
    if match.group("reference") not in {f'"${name}"', f'"${{{name}}}"'}:
        return None

    def literal_path(word: str) -> str | None:
        words = shlex.split(word, posix=True)
        if len(words) != 1:
            return None
        value = words[0]
        if value.startswith("/") or (word.startswith("~/") and value.startswith("~/")):
            return value
        return None

    if match.group("directory") and literal_path(match.group("directory")) is None:
        return None
    executable = literal_path(match.group("path"))
    if executable is None:
        return None
    start, end = match.span("reference")
    return command[:start] + shlex.quote(executable) + command[end:]


def _literal_home_executable_path(
    invocation: ShellInvocation, *, inherited_home: str, allow_unquoted: bool,
) -> bool:
    """Recognize a HOME directory prefix followed by a fixed executable path."""
    if platform.system() == "Windows":
        return False
    if invocation.dynamic_executable_sources not in {("$HOME",), ("${HOME}",)}:
        return False
    if _HOME_EXECUTABLE_PATH_RE.fullmatch(invocation.executable) is None:
        return False
    suffix = invocation.executable.split("/", 1)[1]
    if not suffix.strip() or suffix.endswith("/") or ".." in suffix.split("/"):
        return False
    # Nested -c inspection also retains the original word with local bindings only.
    home = dict(invocation.known_variables).get("HOME", inherited_home)
    if not home.startswith("/"):
        return False
    index = invocation.executable_index
    raw = invocation.raw_words[index] if index < len(invocation.raw_words) else None
    if raw is None:
        return False
    if raw.startswith(('"$HOME/', '"${HOME}/', '"$HOME"/', '"${HOME}"/')):
        return True
    # Unquoted expansion must stay one word and cannot introduce pathname globs.
    return (
        allow_unquoted
        and raw.startswith(("$HOME/", "${HOME}/"))
        and re.fullmatch(r"[\w./~+,:=@%\-]+", home) is not None
    )


def detect_dangerous_command(
    command: str,
    *,
    trusted_executable_references: Iterable[str] = (),
    environment: Mapping[str, str] | None = None,
) -> str | None:
    """Check whether the shell actually invokes a dangerous operation.

    Args:
        command: The shell command string to check.
        trusted_executable_references: Exact variable references whose current
            environment values were verified as executable absolute paths.
        environment: Subprocess environment; defaults to the current environment.

    Returns:
        A human-readable reason string if the command is dangerous, or None if safe.
    """
    trusted_references = _TRUSTED_DYNAMIC_EXECUTABLE_REFERENCES | frozenset(
        trusted_executable_references
    )
    home = (os.environ if environment is None else environment).get("HOME")
    home_environment = {"HOME": home} if isinstance(home, str) else {}
    inspection = inspect_shell_command(command, environment=home_environment)
    if inspection_command := _literal_executable_inspection_command(
        command, inspection, trusted_references
    ):
        inspection = inspect_shell_command(inspection_command, environment=home_environment)
    mutated_variables, unknown_environment_mutation = _shell_environment_mutations(
        inspection
    )
    for invocation in inspection.invocations:
        reference_variable = _shell_reference_variable(invocation.executable)
        trusted_dynamic_reference = (
            invocation.executable in trusted_references
            and invocation.dynamic_executable_evidence == invocation.executable
            and not unknown_environment_mutation
            and reference_variable not in mutated_variables
        )
        literal_home_path = (
            "HOME" not in mutated_variables
            and not unknown_environment_mutation
            and _literal_home_executable_path(
                invocation,
                inherited_home=home_environment.get("HOME", ""),
                allow_unquoted="IFS" not in mutated_variables,
            )
        )
        if (
            invocation.dynamic_executable_sources
            and not trusted_dynamic_reference
            and not literal_home_path
        ):
            return "Dynamically constructed shell executable"
        if reason := _dangerous_invocation_reason(invocation):
            return reason
    if any(_DANGEROUS_CANDIDATE_RE.search(region) for region in inspection.ambiguous_regions):
        return "Unparseable potentially dangerous shell command"
    for redirection in inspection.redirections:
        if ">" in redirection.operator and redirection.target.startswith("/etc/"):
            return "write to /etc: modifies system config"
    return None


def detect_invalid_runtime_executable_syntax(command: str) -> str | None:
    """Return guidance for a common malformed shell fallback expression."""

    match = _MALFORMED_RUNTIME_FALLBACK_RE.search(command)
    if match is None:
        return None
    name = match.group("name")
    fallback = match.group("fallback")
    return (
        "BASH_INVALID_RUNTIME_EXECUTABLE: malformed shell parameter expansion "
        f"'${name}:-{fallback}'. Use \"${name}\" when the injected runtime is "
        f"available, or \"${{{name}:-{fallback}}}\" for an explicit fallback."
    )


def is_safe_scratch_cleanup(command: str, scratch_root: str | Path | None) -> bool:
    """Return whether a simple deletion only targets real scratch descendants."""

    if not scratch_root:
        return False
    inspection = inspect_shell_command(command)
    if (
        inspection.has_control_operators
        or inspection.substitutions
        or inspection.redirections
        or inspection.ambiguous_regions
        or len(inspection.invocations) != 1
    ):
        return False
    invocation = inspection.invocations[0]
    executable = invocation.executable.casefold()
    if (
        executable not in DELETE_COMMAND_REASONS
        or invocation.prefix
        or invocation.dynamic_executable_sources
    ):
        return False

    allowed_options = (
        {
            "-f",
            "-r",
            "-R",
            "-d",
            "-v",
            "-i",
            "-I",
            "--force",
            "--recursive",
            "--dir",
            "--verbose",
        }
        if executable == "rm"
        else {
            "-p",
            "-v",
            "--parents",
            "--verbose",
            "--ignore-fail-on-non-empty",
        }
    )
    targets: list[str] = []
    options_done = False
    for argument in invocation.arguments:
        if executable not in {"rm", "rmdir", "unlink"}:
            if argument.casefold() in {"-literalpath", "-recurse", "-force"}:
                continue
            # Only a single literal path can use the scratch exemption in PowerShell.
            if targets or argument.startswith("-") or any(c in argument for c in ",`"):
                return False
            prefix = "$env:BOX_AGENT_SCRATCH_DIR"
            if argument.startswith((prefix + "/", prefix + os.sep)):
                argument = str(Path(scratch_root) / argument[len(prefix) + 1:])
            if "$" in argument:
                return False
            targets.append(argument)
        elif not options_done and argument == "--":
            options_done = True
        elif not options_done and argument.startswith("-"):
            if executable == "unlink":
                return False
            if argument in allowed_options or (
                not argument.startswith("--")
                and set(argument[1:]).issubset(
                    set("fRrdviI") if executable == "rm" else set("pv")
                )
            ):
                continue
            return False
        else:
            targets.append(argument)
    if not targets:
        return False

    try:
        root = Path(scratch_root).expanduser()
        if _is_link_or_reparse_point(root.lstat()):
            return False
        root = root.resolve(strict=True)
    except (OSError, RuntimeError):
        return False
    for target in targets:
        expanded = _expand_scratch_reference(target, root)
        if expanded is None or not _is_real_scratch_descendant(expanded, root):
            return False
    return True


def _expand_scratch_reference(target: str, root: Path) -> Path | None:
    for reference in ("${BOX_AGENT_SCRATCH_DIR}", "$BOX_AGENT_SCRATCH_DIR"):
        if target == reference:
            return root
        prefix = reference + "/"
        if target.startswith(prefix):
            suffix = target[len(prefix) :]
            return None if any(char in suffix for char in "*?[]{}") else root / suffix
    if any(char in target for char in "*?[]{}"):
        return None
    path = Path(target).expanduser()
    return path if path.is_absolute() else None


def _is_real_scratch_descendant(target: Path, root: Path) -> bool:
    absolute = Path(os.path.abspath(os.fspath(target)))
    try:
        relative = absolute.relative_to(root)
    except ValueError:
        return False
    if not relative.parts:
        return False
    current = root
    for part in relative.parts:
        if part in {"", ".", ".."}:
            return False
        current /= part
        try:
            stats = current.lstat()
        except FileNotFoundError:
            continue
        if _is_link_or_reparse_point(stats):
            return False
    return True


def _normalized_executable(value: str) -> str:
    executable = value.strip("'\"").replace("\\", "/").rsplit("/", 1)[-1].casefold()
    if executable.endswith((".exe", ".cmd", ".com")):
        executable = executable.rsplit(".", 1)[0]
    return executable


def _shell_reference_variable(reference: str) -> str | None:
    match = _SHELL_VARIABLE_NAME_RE.fullmatch(reference)
    if match is None:
        return None
    return next((value for value in match.groups() if value), None)


def _shell_environment_mutations(
    inspection: ShellInspection,
) -> tuple[set[str], bool]:
    mutated = set(inspection.assigned_variables)
    unknown = inspection.mutating_arithmetic
    ident_re = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

    def record_target(raw_name: str) -> None:
        nonlocal unknown
        base_name = raw_name.split("[", 1)[0]
        if ident_re.fullmatch(base_name):
            mutated.add(base_name)
        else:
            unknown = True

    for invocation in inspection.invocations:
        words = invocation.words
        executable = _normalized_executable(invocation.executable)
        for word in words:
            if match := _SHELL_ASSIGNMENT_WORD_RE.match(word):
                mutated.add(match.group(1))
        prefix = invocation.prefix
        prefix_index = 0
        while prefix_index < len(prefix):
            if _normalized_executable(prefix[prefix_index]) != "env":
                prefix_index += 1
                continue
            cursor = prefix_index + 1
            while cursor < len(prefix) and prefix[cursor].startswith("-"):
                option = prefix[cursor]
                cursor += 1
                if option == "--":
                    break
                if option in {"-i", "--ignore-environment"} or (
                    not option.startswith("--") and "i" in option[1:]
                ):
                    unknown = True
                    continue
                if option in {"-u", "--unset"}:
                    if cursor < len(prefix):
                        record_target(prefix[cursor])
                        cursor += 1
                    else:
                        unknown = True
                    continue
                if option.startswith("--unset="):
                    record_target(option.split("=", 1)[1])
                    continue
                if option.startswith("-u") and len(option) > 2:
                    record_target(option[2:])
                    continue
                if option in {"-C", "--argv0", "--chdir", "--split-string", "-S"} and cursor < len(prefix):
                    cursor += 1
            prefix_index = cursor
        if executable in {"read", "unset"}:
            for word in invocation.arguments:
                if ident_re.fullmatch(word):
                    mutated.add(word)
                elif not word.startswith("-"):
                    unknown = True
        if executable == "printf":
            arg_index = 0
            while arg_index < len(invocation.arguments):
                arg = invocation.arguments[arg_index]
                arg_index += 1
                if arg == "--" or not arg.startswith("-"):
                    break
                if arg == "-v":
                    if arg_index < len(invocation.arguments):
                        record_target(invocation.arguments[arg_index])
                        arg_index += 1
                    else:
                        unknown = True
                elif arg.startswith("-v") and len(arg) > 2:
                    record_target(arg[2:])
        if executable in {"for", "select"} and invocation.arguments:
            record_target(invocation.arguments[0])
        if executable in {"mapfile", "readarray"}:
            arg_index = 0
            positional_targets: list[str] = []
            options_done = False
            while arg_index < len(invocation.arguments):
                arg = invocation.arguments[arg_index]
                arg_index += 1
                if not options_done and arg == "--":
                    options_done = True
                    continue
                if not options_done and arg.startswith("-"):
                    if arg in {"-d", "-n", "-O", "-s", "-u", "-C", "-c"} and arg_index < len(invocation.arguments):
                        arg_index += 1
                    continue
                positional_targets.append(arg)
            for target in positional_targets:
                record_target(target)
        if executable == "getopts" and len(invocation.arguments) >= 2:
            record_target(invocation.arguments[1])
        if executable in {"declare", "typeset", "local"}:
            for arg in invocation.arguments:
                if arg == "--" or not arg.startswith("-"):
                    break
                if not arg.startswith("--") and "n" in arg[1:]:
                    unknown = True
                    break
        if executable in {".", "eval", "source"}:
            unknown = True
    return mutated, unknown


def _dangerous_invocation_reason(invocation: ShellInvocation) -> str | None:
    prefix_names = {_normalized_executable(value) for value in invocation.prefix}
    if "sudo" in prefix_names:
        return "sudo: runs command as root"

    executable = _normalized_executable(invocation.executable)
    arguments = tuple(invocation.expand_argument(index, value) for index, value in enumerate(invocation.arguments))
    if executable == "sudo":
        return "sudo: runs command as root"
    if executable == "mkfs" or executable.startswith("mkfs."):
        return "mkfs: formats filesystem"
    if executable == "mv" and any(
        argument.rstrip("/") == "/dev/null"
        for argument in arguments
    ):
        return "mv to /dev/null: destroys file"
    if executable == "diskutil" and any(
        argument.casefold() in {"erase", "erasedisk", "erasevolume", "secureerase"}
        for argument in arguments
    ):
        return "diskutil erase: erases disk"
    return _DANGEROUS_EXECUTABLE_REASONS.get(executable)


def _resolve_home_dir(environment: Mapping[str, str] | None = None) -> str:
    """Return HOME from the subprocess environment when set, else Path.home()."""
    if environment is not None:
        home = environment.get("HOME")
        if isinstance(home, str) and home:
            return home
    return str(Path.home())


def _extract_path_token(
    command: str,
    match: re.Match,
    reason: str,
    *,
    environment: Mapping[str, str] | None = None,
) -> str | None:
    """Extract the path token from a scope-escape match.

    Handles absolute paths (POSIX and Windows drive-letter), ``cd`` arguments,
    ``~`` and ``$HOME`` / ``${HOME}`` expansion.
    Factored out so both the /dev/ allowlist and workspace check can use it
    regardless of whether ``workspace_dir`` is set.
    """
    path_token = None
    matched_text = command[match.start():]

    # Try Windows drive-letter path first (`C:\...` / `D:/...`).
    win_match = re.search(r'([A-Za-z]:[\\/][^\s;|&"\']*)', matched_text)
    if win_match:
        path_token = win_match.group(1)

    # Try POSIX absolute path next
    if path_token is None:
        abs_match = re.search(r'(/(?:\\ |[^\s;|&])*)', matched_text)
        if abs_match:
            path_token = abs_match.group(1).replace("\\ ", " ")

    # For "cd" specifically, grab the argument directly
    if reason.startswith("cd"):
        cd_match = re.search(r'\bcd\s+([^\s;|&]+)', command)
        if cd_match:
            path_token = cd_match.group(1)

    # For ~ and $HOME/${HOME} patterns, extract and expand the path
    if (
        path_token is None
        or path_token.startswith("~")
        or "$HOME" in (path_token or "")
        or "${HOME}" in (path_token or "")
        or reason.endswith(("via ~", "via $HOME"))
    ):
        home_str = _resolve_home_dir(environment)
        tilde_match = re.search(r'(?<!\w)(~(?:/[^\s;|&"\']*)?)', matched_text)
        home_var_match = re.search(
            r'\$(?:HOME\b|\{HOME\})(?:["\'](?=/))?(/[^\s;|&"\']*)?',
            matched_text,
        )
        if tilde_match:
            path_token = home_str + tilde_match.group(1)[1:]  # strip leading ~
        elif home_var_match:
            path_token = home_str + (home_var_match.group(1) or "")

    return path_token


# Regex to extract literal absolute paths from a command string.
# Excludes URL schemes (://path) and protocol-relative (//host) patterns.
_ABS_PATH_SCAN_RE = re.compile(r'(?<![:/])(/(?!/)(?:\\ |[^\s;|&"\'])+)')

# Windows drive-letter absolute path scanner. Must be at a token boundary
# (start-of-string or shell separator) with a single letter drive so URL
# schemes (`http:`, `file:`) are not mistaken for drives.
_WIN_ABS_PATH_SCAN_RE = re.compile(r'(?:^|[\s;|&])([A-Za-z]:[\\/][^\s;|&"\']*)')

# URL pattern stripped before scanning for filesystem paths.
_URL_RE = re.compile(r'https?://[^\s;|&"\']+')


def _is_path_inside(target: Path, root: Path) -> bool:
    """Component-wise containment check (both paths must be resolved).

    Uses ``Path.relative_to`` instead of ``str.startswith`` so it works with
    both ``/`` and ``\\`` separators (the old ``startswith(root + "/")`` form
    never matched on Windows) and does not false-match sibling prefixes like
    ``/x/Downloads`` against root ``/x/Download``.
    """
    if target == root:
        return True
    try:
        target.relative_to(root)
        return True
    except ValueError:
        return False


def _path_is_safe(path: str, workspace_dir: str | None) -> bool:
    """Return True if *path* is a /dev/ special file or inside the workspace."""
    if _DEV_ALLOWLIST.match(path):
        return True
    if workspace_dir:
        try:
            return _is_path_inside(Path(path).resolve(), Path(workspace_dir).resolve())
        except Exception:
            pass
    return False


def _command_has_unsafe_paths(command: str, workspace_dir: str | None) -> bool:
    """Scan *command* for absolute paths that are not /dev/ and not in workspace.

    This is used as a secondary check when the primary matched path is
    allowlisted — the command may still reference other unsafe paths
    (e.g. ``cat /dev/null /etc/passwd``).

    URLs (``https://...``) are stripped before scanning so their path
    components are not misclassified as filesystem paths.
    """
    cleaned = _URL_RE.sub("", command)
    # Drop sed/perl substitution bodies so their literal `/…/` regex segments
    # are not scanned as filesystem paths (mirrors the same strip in
    # `extract_absolute_paths`).
    cleaned = _SED_SUBST_RE.sub(
        " ",
        mask_openssl_subject_args(
            mask_readonly_awk_programs(
                mask_readonly_sed_programs(
                    mask_python_non_path_literals(mask_data_heredoc_bodies(cleaned))
                )
            )
        ),
    )
    for m in _ABS_PATH_SCAN_RE.finditer(cleaned):
        p = m.group(1).replace("\\ ", " ").rstrip(";")
        if not _path_is_safe(p, workspace_dir):
            return True
    for m in _WIN_ABS_PATH_SCAN_RE.finditer(cleaned):
        p = m.group(1).rstrip(";")
        if not _path_is_safe(p, workspace_dir):
            return True
    return False


def detect_scope_escape(
    command: str,
    workspace_dir: str | None = None,
    *,
    environment: Mapping[str, str] | None = None,
) -> str | None:
    """Check if a shell command attempts to escape the workspace.

    This is a heuristic check — not a security sandbox. It catches common
    patterns like `cd /`, absolute path references, etc.

    If ``workspace_dir`` is provided, absolute paths that stay within the
    workspace are allowed (e.g. ``cd /mnt/workspace/subdir`` when the
    workspace is ``/mnt/workspace``).

    Args:
        command: The shell command string to check.
        workspace_dir: Absolute path to the current workspace (optional).
        environment: Subprocess environment; defaults to the current environment.

    Returns:
        A reason string if escape is detected, or None if the command looks safe.
    """
    # Strip sed/perl substitution bodies first so their `s/.../.../`
    # regex literals can't be mis-read as redirects, `cat /…` reads, etc.
    # Replace with same-length spaces so all downstream string indices
    # (used by `_extract_path_token`) stay aligned with the original.
    sanitized = _SED_SUBST_RE.sub(
        lambda m: " " * (m.end() - m.start()),
        mask_openssl_subject_args(
            mask_readonly_awk_programs(
                mask_readonly_sed_programs(
                    mask_python_non_path_literals(mask_data_heredoc_bodies(command))
                )
            )
        ),
    )

    for pattern, reason in _ESCAPE_PATTERNS:
        match = pattern.search(sanitized)
        if match:
            path_token = _extract_path_token(
                command, match, reason, environment=environment,
            )

            # If the primary matched path is safe (/dev/ or workspace),
            # still scan the full command for other unsafe absolute paths
            # before skipping — prevents bypass via mixed paths like
            # ``cat /dev/null /etc/passwd``.
            if path_token and _path_is_safe(path_token, workspace_dir):
                if not _command_has_unsafe_paths(command, workspace_dir):
                    continue  # all paths in command are safe
                # Fall through — other unsafe paths exist

            return reason
    return None


async def ask_user_confirmation(message: str, non_interactive: bool = False) -> bool:
    """Ask the user to confirm a dangerous operation via terminal.

    Args:
        message: Description of the dangerous operation.
        non_interactive: If True, always returns False (reject) without prompting.

    Returns:
        True if the user confirms, False otherwise.
    """
    if non_interactive:
        return False

    try:
        print(f"\n⚠️  {message}")
        response = input("Continue? [y/N] ").strip().lower()
        return response in ("y", "yes", "ok", "可以", "是", "确认", "好", "行")
    except (EOFError, KeyboardInterrupt):
        return False


def validate_path_in_workspace(file_path: Path, workspace_dir: Path) -> str | None:
    """Validate that a resolved path is within the workspace directory.

    Resolves both paths to catch ../ traversal and symlink escapes.

    Args:
        file_path: The path to validate (should already be absolute).
        workspace_dir: The workspace root directory.

    Returns:
        An error message if the path is outside workspace, or None if valid.
    """
    try:
        resolved = file_path.resolve()
        workspace_resolved = workspace_dir.resolve()
        if not _is_path_inside(resolved, workspace_resolved):
            return (
                f"Access denied: {file_path} is outside the workspace ({workspace_dir}). "
                f"Set 'allow_full_access: true' in config to allow full system access."
            )
    except (OSError, ValueError) as e:
        return f"Path validation error: {e}"
    return None


def backup_file(file_path: Path) -> Path | None:
    """Backup a file to the global trash directory before modification.

    Copies the file to ~/.box-agent/trash/{timestamp}/{original_path}.
    Uses shutil.copy2 to preserve file metadata.

    Args:
        file_path: The file to backup (must exist).

    Returns:
        The backup path if successful, or None if the file doesn't exist or backup fails.
    """
    try:
        resolved = file_path.resolve()
        if not resolved.exists() or not resolved.is_file():
            return None

        timestamp = datetime.now().strftime("%Y-%m-%d_%H%M%S_%f")
        # Preserve original path structure under trash dir
        # e.g., /home/user/project/foo.py → ~/.box-agent/trash/2024-01-01_120000_000000/home/user/project/foo.py
        relative = Path(*resolved.parts[1:])
        if resolved.drive:
            drive = re.sub(r"[^A-Za-z0-9_.-]", "_", resolved.drive)
            relative = Path(drive) / relative
        backup_path = TRASH_DIR / timestamp / relative
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(resolved, backup_path)
        return backup_path
    except Exception:
        # Backup is best-effort; don't block the operation
        return None


def _shell_word_chars(written: str) -> list[tuple[str, bool]]:
    """Split a POSIX shell word into ``(char, quoted)`` pairs, dropping quote marks.

    A backslash outside single quotes escapes the next character (inside
    double quotes only before ``$ ` " \\``, as in Bash).
    """
    chars: list[tuple[str, bool]] = []
    quote = None
    index = 0
    while index < len(written):
        char = written[index]
        if quote == "'":
            if char == "'":
                quote = None
            else:
                chars.append((char, True))
        elif char == "\\" and index + 1 < len(written):
            following = written[index + 1]
            if quote == '"' and following not in '$`"\\':
                chars.append((char, True))
            else:
                chars.append((following, True))
                index += 1
        elif quote == '"':
            if char == '"':
                quote = None
            else:
                chars.append((char, True))
        elif char in "'\"":
            quote = char
        else:
            chars.append((char, False))
        index += 1
    return chars


_PARAMETER_START = set("{(@*#?$!-_") | set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")


def _expands_at_runtime(written: str) -> bool:
    """Whether a shell word, as written with its quotes, has a runtime expansion.

    Only real expansions count: ``$name``/``${...}``/``$(...)`` and backticks
    outside single quotes, and brace expansion (an unquoted ``{...}`` holding a
    top-level ``,`` or ``..``). ``FY{2026}-*.txt`` and ``budget$.txt`` are
    literal text with a wildcard, exactly as Bash treats them.
    """
    quote = None
    escaped = False
    for index, char in enumerate(written):
        if escaped:
            escaped = False
        elif quote == "'":
            if char == "'":
                quote = None
        elif char == "\\":
            escaped = True
        elif char == "`":
            return True
        elif char == "$":
            if index + 1 < len(written) and written[index + 1] in _PARAMETER_START:
                return True
        elif quote == '"':
            if char == '"':
                quote = None
        elif char in "'\"":
            quote = char
        elif char == "{" and _is_brace_expansion(written, index):
            return True
    return False


def _is_brace_expansion(written: str, start: int) -> bool:
    """Whether the unquoted ``{`` at ``start`` opens a Bash brace expansion."""
    depth = 0
    quote = None
    escaped = False
    for index in range(start, len(written)):
        char = written[index]
        if escaped:
            escaped = False
        elif quote:
            if char == quote:
                quote = None
        elif char == "\\":
            escaped = True
        elif char in "'\"":
            quote = char
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return False
        elif depth == 1 and (char == "," or written.startswith("..", index)):
            return True
    return False


def _literal_glob(written: str) -> tuple[str, bool]:
    """The word as a ``glob`` pattern: quoted characters escaped, unquoted wildcards kept."""
    parts: list[str] = []
    wildcard = False
    for char, quoted in _shell_word_chars(written):
        if quoted or char not in "*?[":
            parts.append(glob.escape(char))
        else:
            parts.append(char)
            wildcard = True
    return "".join(parts), wildcard


def _commands_run_in_powershell() -> bool:
    """Bash tool commands run in PowerShell on Windows without the bundled Bash."""
    if sys.platform != "win32":
        return False
    from .runtime import bundled_win_bash

    return bundled_win_bash() is None


def direct_deletion_targets(
    invocation: ShellInvocation, directory: Path | None, *, skip_dynamic: bool = False,
) -> Iterable[Path]:
    """Use the same argument boundaries and wildcard rules for backups and refusals."""
    args = invocation.arguments
    start = invocation.executable_index + 1
    raw_words = getattr(invocation, "raw_words", ()) or ()
    # POSIX quoting decides literal vs. expanded words only where Bash runs the
    # command. PowerShell's -Path expands wildcards even inside quotes, so there
    # only -LiteralPath makes a name literal (the token rules below).
    written: tuple[str | None, ...] = (
        tuple(raw_words[start:])
        if len(raw_words) - start == len(args) and not _commands_run_in_powershell()
        else (None,) * len(args)
    )
    literal = any(arg.casefold() in {"-literalpath", "-pspath", "-lp"} for arg in args)
    if "," in invocation.raw_segment:
        name = _normalized_executable(invocation.executable)
        powershell = name not in {"rm", "rmdir", "unlink"} or literal or any(
            arg.casefold() == "-path" for arg in args
        )
        if not powershell and sys.platform == "win32" and name in {"rm", "rmdir"}:
            # Both shells support these names, but Git Bash treats commas literally.
            from .runtime import bundled_win_bash

            powershell = bundled_win_bash() is None
        if powershell:
            # Only unquoted commas separate PowerShell paths. The inspected
            # arguments have already lost the quotes around literal commas.
            lexer = shlex.shlex(invocation.raw_segment, posix=True)
            lexer.whitespace_split = True
            lexer.whitespace += ","
            lexer.commenters = ""
            lexer.escape = "`"
            try:
                args = tuple(lexer)[invocation.executable_index + 1:]
                written = (None,) * len(args)
            except ValueError:
                pass  # Fall back to the inspected arguments.

    options_finished = False
    for token, raw in zip(args, written):
        if token == "--":
            options_finished = True
            continue
        if not options_finished and token.startswith("-"):
            continue
        if not token or re.match(r"^\d*(?:>|>>|<)", token):
            continue
        if directory is None and not Path(token).is_absolute():
            continue
        path = directory / token if directory is not None else Path(token)
        if skip_dynamic and (
            _expands_at_runtime(raw) if raw is not None
            else any(char in token for char in "$`")
        ) and not os.path.lexists(path):
            # A real expansion cannot be resolved here. A name the shell would
            # take literally (quoted, or a file that exists under that name) is
            # still a target: backing it up or recording it is always safe.
            continue
        yield path
        if literal:
            continue
        if raw is not None:
            # Bash: quoted or escaped characters (even within one word, as in
            # 'report[1]'-*.txt) stay literal; only unquoted wildcards match.
            pattern, wildcard = _literal_glob(raw)
            if wildcard:
                base = glob.escape(str(directory)) if directory is not None else ""
                yield from map(Path, glob.glob(os.path.join(base, pattern) if base else pattern))
        elif glob.has_magic(str(path)):
            # PowerShell -Path expands wildcards even when quoted.
            yield from map(Path, glob.glob(str(path)))


def extract_rm_targets(command: str, cwd: str | None = None) -> list[Path]:
    """Find direct deletion targets for best-effort backup after approval."""
    targets: list[Path] = []
    seen: set[Path] = set()
    current_dir: Path | None = Path(cwd or Path.cwd())
    for invocation in inspect_shell_command(command).invocations:
        if _normalized_executable(invocation.executable) in {"cd", "set-location"} and invocation.arguments:
            index = len(invocation.arguments) - 1
            try:
                path = Path(invocation.resolve_argument(index, invocation.arguments[index])).expanduser()
            except ValueError:
                current_dir = None
                continue
            if path.is_absolute():
                current_dir = path
            elif current_dir is not None:
                current_dir /= path
            continue
        if _normalized_executable(invocation.executable) not in DELETE_COMMAND_REASONS:
            continue
        for path in direct_deletion_targets(invocation, current_dir, skip_dynamic=True):
            if any(marker in str(path) for marker in invocation.unresolved_markers):
                continue
            resolved = path.resolve()
            if resolved not in seen:
                seen.add(resolved)
                targets.append(resolved)

    return targets
