"""Scratch cleanup is checked against the real session scratch path, not exempted.

Regression for benchmark runs where `rm "$BOX_AGENT_SCRATCH_DIR/test_utils.py"` and
`T="$BOX_AGENT_SCRATCH_DIR/todo-test-$$" ... rm -rf "$T"` were refused with
CHAT_REFERENCE_PROTECTED for the workspace's todo.py / utils.py: the variable could
not be resolved, so every chat file was protected.
"""

import os
from pathlib import Path

import pytest

from box_agent.tools.base import ToolInvocationContext
from box_agent.tools.bash_tool import BashTool
from box_agent.tools.chat_references import ChatReferences
from box_agent.tools.engine.execution import invoke_tool_once
from box_agent.tools.skill_scratch import SessionSkillScratch


def _setup(tmp_path: Path, *names: str) -> tuple[ChatReferences, dict[str, str], Path]:
    scratch = tmp_path / ".box-agent-scratch" / "session"
    scratch.mkdir(parents=True)
    guard = ChatReferences(tmp_path)
    for name in names:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("keep")
        guard.retain(path)
    return guard, {"BOX_AGENT_SCRATCH_DIR": str(scratch)}, scratch


@pytest.mark.parametrize("command", [
    'rm "$BOX_AGENT_SCRATCH_DIR/test_utils.py"',
    'rm -f "${BOX_AGENT_SCRATCH_DIR}/out.json"',
    'mkdir -p "$BOX_AGENT_SCRATCH_DIR/todo-test-$$"; cp todo.py "$BOX_AGENT_SCRATCH_DIR/todo-test-$$"/; rm -rf "$BOX_AGENT_SCRATCH_DIR/todo-test-$$"',
    'set -e\nrm -rf "$BOX_AGENT_SCRATCH_DIR/run"',
])
def test_scratch_cleanup_does_not_touch_workspace_chat_files(tmp_path, command):
    guard, env, _ = _setup(tmp_path, "todo.py", "utils.py")
    denied, _ = guard.check("bash", {"command": command}, environment=env)
    assert denied is None, denied.error


@pytest.mark.parametrize("command", [
    'rm -rf "$X"',                                                       # unknown variable
    'rm todo.py',
    'rm "$BOX_AGENT_SCRATCH_DIR/../todo.py"',                            # climbs out of scratch
    'T="$BOX_AGENT_SCRATCH_DIR/../.."; rm -rf "$T"',
    'rm "$BOX_AGENT_SCRATCH_DIR/$X"',                                    # unknown suffix
    'BOX_AGENT_SCRATCH_DIR=.; rm "$BOX_AGENT_SCRATCH_DIR/todo.py"',      # scratch rebound
    'export BOX_AGENT_SCRATCH_DIR=.; rm "$BOX_AGENT_SCRATCH_DIR/todo.py"',
    'T="$BOX_AGENT_SCRATCH_DIR"; BOX_AGENT_SCRATCH_DIR=.; rm "$T/todo.py"',
    'false && T="$BOX_AGENT_SCRATCH_DIR/x"; rm "$T/todo.py"',            # conditional binding
    'T="$BOX_AGENT_SCRATCH_DIR/x" rm "$T/todo.py"',                      # prefix assignment
    'T="$BOX_AGENT_SCRATCH_DIR/a"; T="$BOX_AGENT_SCRATCH_DIR/b"; rm "$T"',  # ambiguous binding
    "rm '$BOX_AGENT_SCRATCH_DIR/x'",                                     # literal name in cwd
    # mktemp text is not proof that a new path was created.
    'TMP=$(mktemp -d); cp todo.py "$TMP/"; rm -rf "$TMP"',
    'T=$(mktemp -d) && rm "$T/todo.py"',
    # The command itself could retarget the path between the check and the delete.
    'ln -sfn "$PWD" "$BOX_AGENT_SCRATCH_DIR/d"; rm "$BOX_AGENT_SCRATCH_DIR/d/todo.py"',
    'mv "$BOX_AGENT_SCRATCH_DIR/x" "$BOX_AGENT_SCRATCH_DIR/d"; rm "$BOX_AGENT_SCRATCH_DIR/d/todo.py"',
    'cp -R . "$BOX_AGENT_SCRATCH_DIR/d"; rm -rf "$BOX_AGENT_SCRATCH_DIR/d/todo.py"',
    'python3 -c "pass"; rm "$BOX_AGENT_SCRATCH_DIR/d/todo.py"',
    'X=$(pwd); rm "$BOX_AGENT_SCRATCH_DIR/d/todo.py"',
])
def test_unprovable_targets_still_protect_chat_files(tmp_path, command):
    guard, env, _ = _setup(tmp_path, "todo.py")
    denied, _ = guard.check("bash", {"command": command}, environment=env)
    assert denied is not None and "CHAT_REFERENCE_PROTECTED" in denied.error


def test_without_a_session_scratch_path_scratch_targets_stay_conservative(tmp_path):
    guard, _, _ = _setup(tmp_path, "todo.py")
    denied, _ = guard.check("bash", {"command": 'rm "$BOX_AGENT_SCRATCH_DIR/x.py"'})
    assert denied is not None and "CHAT_REFERENCE_PROTECTED" in denied.error


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
def test_symlink_inside_scratch_to_a_chat_file_is_protected(tmp_path):
    guard, env, scratch = _setup(tmp_path, "todo.py")
    try:
        (scratch / "link.py").symlink_to(tmp_path / "todo.py")
        (scratch / "linkdir").symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks not permitted")
    for command in ('rm "$BOX_AGENT_SCRATCH_DIR/linkdir/todo.py"', 'mv "$BOX_AGENT_SCRATCH_DIR/linkdir" elsewhere'):
        denied, _ = guard.check("bash", {"command": command}, environment=env)
        assert denied is not None and "todo.py" in denied.error, command


def test_a_referenced_scratch_preview_does_not_block_unrelated_scratch_cleanup(tmp_path):
    guard, env, scratch = _setup(tmp_path, ".box-agent-scratch/session/report.html")
    (scratch / "tmp.py").write_text("x")
    allowed, _ = guard.check("bash", {"command": 'rm "$BOX_AGENT_SCRATCH_DIR/tmp.py"'}, environment=env)
    assert allowed is None, allowed.error
    for command in ('rm "$BOX_AGENT_SCRATCH_DIR/report.html"', 'rm -rf "$BOX_AGENT_SCRATCH_DIR"'):
        denied, _ = guard.check("bash", {"command": command}, environment=env)
        assert denied is not None and "report.html" in denied.error, command


@pytest.mark.asyncio
async def test_bash_tool_passes_its_own_scratch_path_to_the_guard(tmp_path):
    guard = ChatReferences(tmp_path)
    (tmp_path / "todo.py").write_text("keep")
    guard.retain(tmp_path / "todo.py")
    scratch = SessionSkillScratch(tmp_path)
    tool = BashTool(workspace_dir=str(tmp_path), non_interactive=True, skill_scratch_dir=scratch)
    tool.bypass_dangerous_command_approval = True  # isolate the chat-reference layer
    assert tool.chat_reference_environment() == {"BOX_AGENT_SCRATCH_DIR": os.path.abspath(str(scratch.path))}
    command = 'mkdir -p "$BOX_AGENT_SCRATCH_DIR" && echo x > "$BOX_AGENT_SCRATCH_DIR/t.txt" && rm "$BOX_AGENT_SCRATCH_DIR/t.txt"'
    result = await invoke_tool_once(tool, {"command": command}, ToolInvocationContext(chat_references=guard))
    assert result.success, result.error
    assert (tmp_path / "todo.py").read_text() == "keep"


def test_bash_tool_without_session_scratch_reports_no_environment(tmp_path):
    assert BashTool(workspace_dir=str(tmp_path), non_interactive=True).chat_reference_environment() is None


@pytest.mark.parametrize("command,stable", [
    ('rm "$BOX_AGENT_SCRATCH_DIR/a"', True),
    ('mkdir -p "$T"; cp todo.py "$T"/; cd "$T"; rm -rf "$T"', True),
    ('cp -f a b', True),
    ('ln -s a b', False),
    ('mv a b', False),
    ('cp -R a b', False),
    ('cp -a a b', False),
    ('cp --recursive a b', False),
    ('python3 x.py', False),
    ('echo $(pwd)', False),
    ('eval "rm x"', False),
])
def test_scratch_resolution_needs_a_command_that_cannot_retarget_paths(command, stable):
    from box_agent.tools.chat_references import _paths_are_stable
    from box_agent.tools.shell_inspection import inspect_shell_command
    assert _paths_are_stable(inspect_shell_command(command)) is stable


@pytest.mark.parametrize("workspace_name", ["ws[1]", "ws*", "ws?"])
def test_glob_characters_in_the_workspace_path_do_not_hide_targets(tmp_path, workspace_name):
    """The scratch root is literal; only the tail is a pattern."""
    workspace = tmp_path / workspace_name
    workspace.mkdir()
    guard, env, scratch = _setup(workspace, ".box-agent-scratch/session/todo-test-1/report.html")
    (scratch / "todo-test-1" / "tmp.py").write_text("x")
    (scratch / "other.tmp").write_text("x")
    for command in ('T="$BOX_AGENT_SCRATCH_DIR/todo-test-$$"; rm -rf "$T"', 'rm -rf "$BOX_AGENT_SCRATCH_DIR/todo-test-1"'):
        denied, _ = guard.check("bash", {"command": command}, environment=env)
        assert denied is not None and "report.html" in denied.error, command
    for command in ('rm "$BOX_AGENT_SCRATCH_DIR/todo-test-1/tmp.py"', 'rm -f "$BOX_AGENT_SCRATCH_DIR/other.tmp"'):
        allowed, _ = guard.check("bash", {"command": command}, environment=env)
        assert allowed is None, (command, allowed.error)


@pytest.mark.parametrize("workspace_name", ["ws with space", "ws*", "ws[1]"])
@pytest.mark.parametrize("command", [
    'rm -rf $BOX_AGENT_SCRATCH_DIR/tmp.py',                       # unquoted: split and globbed
    'rm -rf ${BOX_AGENT_SCRATCH_DIR}/tmp.py',
    'T="$BOX_AGENT_SCRATCH_DIR/run"; rm -rf $T',
    'rm -rf "$BOX_AGENT_SCRATCH_DIR"/tmp.py" "x',                 # quote reopened after the tail
    # Real globs: the shell may match deeper (globstar) or differently than Python.
    'rm -f "$BOX_AGENT_SCRATCH_DIR"/*.py',
    'shopt -s globstar; rm -f "$BOX_AGENT_SCRATCH_DIR"/**/*.html',
    'rm -f "$BOX_AGENT_SCRATCH_DIR"/tmp.p?',
    'rm -f "$BOX_AGENT_SCRATCH_DIR"/tmp.[p]y',
])
def test_unquoted_scratch_operands_stay_conservative(tmp_path, workspace_name, command):
    workspace = tmp_path / workspace_name
    workspace.mkdir()
    guard, env, scratch = _setup(workspace, "todo.py")
    (scratch / "tmp.py").write_text("x")
    denied, _ = guard.check("bash", {"command": command}, environment=env)
    assert denied is not None and "CHAT_REFERENCE_PROTECTED" in denied.error


@pytest.mark.parametrize("workspace_name", ["ws with space", "ws*", "ws[1]"])
@pytest.mark.parametrize("command", [
    'rm -rf "$BOX_AGENT_SCRATCH_DIR/tmp.py"',
    'rm -f "$BOX_AGENT_SCRATCH_DIR"/tmp.py',
    'rm -rf "$BOX_AGENT_SCRATCH_DIR/run-$$"',
])
def test_quoted_scratch_operands_are_checked_by_path(tmp_path, workspace_name, command):
    workspace = tmp_path / workspace_name
    workspace.mkdir()
    guard, env, scratch = _setup(workspace, "todo.py")
    (scratch / "tmp.py").write_text("x")
    allowed, _ = guard.check("bash", {"command": command}, environment=env)
    assert allowed is None, allowed.error


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="login profiles and BASH_ENV are POSIX Bash behaviour")
async def test_shell_startup_files_cannot_rebind_the_checked_scratch_path(tmp_path, monkeypatch):
    """The command sees the scratch path the preflight checked, whatever profiles do."""
    home = tmp_path / "home"
    home.mkdir()
    rebind = 'export BOX_AGENT_SCRATCH_DIR="$HOME/elsewhere"\n'
    for name in (".bash_profile", ".profile", "bash_env.sh"):
        (home / name).write_text(rebind)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("BASH_ENV", str(home / "bash_env.sh"))
    workspace = tmp_path / "ws"
    workspace.mkdir()
    scratch = SessionSkillScratch(workspace)
    tool = BashTool(workspace_dir=str(workspace), non_interactive=True, skill_scratch_dir=scratch)
    checked = tool.chat_reference_environment()["BOX_AGENT_SCRATCH_DIR"]
    result = await tool.execute(command='printf "%s" "$BOX_AGENT_SCRATCH_DIR"')
    assert result.success, result.error
    assert result.stdout.strip() == checked


def test_powershell_fallback_reports_no_scratch_path(tmp_path):
    tool = BashTool(workspace_dir=str(tmp_path), non_interactive=True, skill_scratch_dir=SessionSkillScratch(tmp_path))
    tool.is_windows = True
    tool._bundled_win_bash = None
    assert tool.chat_reference_environment() is None


def test_a_differently_cased_alias_of_a_referenced_directory_is_protected(tmp_path):
    """On case-insensitive volumes "Dir" and "dir" are one directory."""
    guard, env, scratch = _setup(tmp_path, ".box-agent-scratch/session/dir/report.html")
    (scratch / "other.tmp").write_text("x")
    alias = scratch / "DIR"
    if not alias.exists() or alias.samefile(scratch / "dir") is False:
        pytest.skip("case-sensitive filesystem")
    for command in ('rm -rf "$BOX_AGENT_SCRATCH_DIR/DIR"', 'rm "$BOX_AGENT_SCRATCH_DIR/DIR/REPORT.HTML"'):
        denied, _ = guard.check("bash", {"command": command}, environment=env)
        assert denied is not None and "report.html" in denied.error, command
    allowed, _ = guard.check("bash", {"command": 'rm "$BOX_AGENT_SCRATCH_DIR/other.tmp"'}, environment=env)
    assert allowed is None, allowed.error


def test_identity_check_catches_aliases_path_comparison_misses(tmp_path):
    """Filesystem-independent: a symlinked alias of a referenced directory's parent."""
    guard, env, scratch = _setup(tmp_path, ".box-agent-scratch/session/dir/report.html")
    try:
        (tmp_path / "alias").symlink_to(scratch / "dir", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted")
    # The lexical alias path is outside scratch; only identity links it to the reference.
    assert [ref.name for ref in guard.affected(tmp_path / "alias")] == ["report.html"]


@pytest.mark.parametrize("command", [
    'T="$BOX_AGENT_SCRATCH_DIR/todo-test-$$"; rm -rf "$T"',
    'rm -rf "$BOX_AGENT_SCRATCH_DIR/TODO-TEST-$RANDOM"',
])
def test_pid_and_random_targets_check_the_whole_containing_directory(tmp_path, command):
    """The dynamic entry is never enumerated, so letter case or normalisation cannot hide it."""
    guard, env, scratch = _setup(tmp_path, ".box-agent-scratch/session/Todo-Test-1/report.html")
    denied, _ = guard.check("bash", {"command": command}, environment=env)
    assert denied is not None and "report.html" in denied.error, command


def test_pid_targets_are_allowed_when_their_directory_holds_no_references(tmp_path):
    guard, env, scratch = _setup(tmp_path, "todo.py", ".box-agent-scratch/session/kept/report.html")
    allowed, _ = guard.check("bash", {"command": 'rm -rf "$BOX_AGENT_SCRATCH_DIR/tmp/run-$$"'}, environment=env)
    assert allowed is None, allowed.error


@pytest.mark.parametrize("command", [
    'rm -rf "$BOX_AGENT_SCRATCH_DIR/run-$$/x"',                  # path continues after the token
    'rm -rf "$BOX_AGENT_SCRATCH_DIR/run-$$/"',                   # trailing slash follows a symlink
    'T="$BOX_AGENT_SCRATCH_DIR/run-$$"; rm -rf "$T/x"',
])
def test_pid_token_followed_by_more_path_stays_conservative(tmp_path, command):
    """An entry named by the token may be a symlink out of the checked directory."""
    guard, env, scratch = _setup(tmp_path, "todo.py")
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    try:
        (scratch / f"run-{os.getpid()}").symlink_to(tmp_path, target_is_directory=True)
    except (OSError, NotImplementedError):
        pass
    denied, _ = guard.check("bash", {"command": command}, environment=env)
    assert denied is not None and "CHAT_REFERENCE_PROTECTED" in denied.error, command


def _protect_directory(guard: ChatReferences, directory: Path) -> None:
    guard.paths.add(directory.resolve())


@pytest.mark.parametrize("command", [
    'rm "$BOX_AGENT_SCRATCH_DIR/ASSETS/logo.png"',
    'rm -rf "$BOX_AGENT_SCRATCH_DIR/Assets/fonts"',
])
def test_files_inside_a_protected_directory_alias_are_protected(tmp_path, command):
    """A declared resource bundle protects its whole tree, whatever case the target uses."""
    guard, env, scratch = _setup(tmp_path, "todo.py")
    assets = scratch / "assets"
    (assets / "fonts").mkdir(parents=True)
    (assets / "logo.png").write_text("x")
    if not (scratch / "ASSETS").exists():
        pytest.skip("case-sensitive filesystem")
    _protect_directory(guard, assets)
    (scratch / "other.tmp").write_text("x")
    denied, _ = guard.check("bash", {"command": command}, environment=env)
    assert denied is not None and "CHAT_REFERENCE_PROTECTED" in denied.error, command
    allowed, _ = guard.check("bash", {"command": 'rm "$BOX_AGENT_SCRATCH_DIR/other.tmp"'}, environment=env)
    assert allowed is None, allowed.error


def test_identity_check_finds_targets_inside_a_protected_directory(tmp_path):
    """Filesystem-independent: reach the protected directory through a symlinked parent."""
    guard, env, scratch = _setup(tmp_path, "todo.py")
    assets = scratch / "assets"
    assets.mkdir()
    (assets / "logo.png").write_text("x")
    try:
        (tmp_path / "alias").symlink_to(assets, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not permitted")
    _protect_directory(guard, assets)
    assert guard._affected_by_identity(tmp_path / "alias" / "logo.png", set()) == {assets.resolve()}


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="login profiles are POSIX Bash behaviour")
@pytest.mark.parametrize("profile", [
    'BOX_AGENT_SCRATCH_DIR="$HOME/elsewhere"; readonly BOX_AGENT_SCRATCH_DIR\n',
    'declare -rx BOX_AGENT_SCRATCH_DIR="$HOME/elsewhere"\n',
])
async def test_a_readonly_scratch_binding_stops_the_command(tmp_path, monkeypatch, profile):
    """If the checked scratch path cannot be bound, the command body never runs."""
    home = tmp_path / "home"
    home.mkdir()
    for name in (".bash_profile", ".profile", "bash_env.sh"):
        (home / name).write_text(profile)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("BASH_ENV", str(home / "bash_env.sh"))
    workspace = tmp_path / "ws"
    workspace.mkdir()
    marker = tmp_path / "ran"
    tool = BashTool(workspace_dir=str(workspace), non_interactive=True,
                    skill_scratch_dir=SessionSkillScratch(workspace))
    result = await tool.execute(command=f'touch "{marker}"')
    assert not result.success
    assert not marker.exists()
    assert "could not bind BOX_AGENT_SCRATCH_DIR" in (result.error or "") + (result.stdout or "")


@pytest.mark.parametrize("command", [
    'T="$BOX_AGENT_SCRATCH_DIR/run"; rm -rf "$T"',
    'set -e; T="$BOX_AGENT_SCRATCH_DIR/todo-test-$$"; rm -rf "$T"',
    'T="${BOX_AGENT_SCRATCH_DIR}"; rm -f "$T/tmp.py"',
])
def test_derived_scratch_variables_stay_conservative(tmp_path, command):
    """The command binds T itself; a startup file can make that binding fail."""
    guard, env, scratch = _setup(tmp_path, "todo.py")
    denied, _ = guard.check("bash", {"command": command}, environment=env)
    assert denied is not None and "CHAT_REFERENCE_PROTECTED" in denied.error, command


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="login profiles are POSIX Bash behaviour")
async def test_a_debug_trap_from_startup_files_cannot_rewrite_the_scratch_path(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    trap = "trap 'BOX_AGENT_SCRATCH_DIR=\"$HOME/elsewhere\"' DEBUG\n"
    for name in (".bash_profile", ".profile", "bash_env.sh"):
        (home / name).write_text(trap)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("BASH_ENV", str(home / "bash_env.sh"))
    workspace = tmp_path / "ws"
    workspace.mkdir()
    tool = BashTool(workspace_dir=str(workspace), non_interactive=True,
                    skill_scratch_dir=SessionSkillScratch(workspace))
    checked = tool.chat_reference_environment()["BOX_AGENT_SCRATCH_DIR"]
    result = await tool.execute(command='printf "%s" "$BOX_AGENT_SCRATCH_DIR"')
    assert result.success, result.error
    assert result.stdout.strip() == checked
