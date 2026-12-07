"""Managed LibreOffice execution keeps standard-session file boundaries."""

from __future__ import annotations

import os
import shlex
from pathlib import Path
from types import SimpleNamespace

import pytest

from box_agent.tools.bash_tool import BashTool
from box_agent.tools.permissions import (
    FILESYSTEM_READ,
    FILESYSTEM_WRITE,
    CapabilityPolicy,
    PermissionEngine,
    extract_relative_shell_paths,
)

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX LibreOffice fixture")


@pytest.fixture
def managed_soffice(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "legacy-deck.ppt").write_text("fixture")
    render = tmp_path / "Library" / "Application Support" / "render-runtime"
    executable = render / "libreoffice" / "fixture" / "bin" / "soffice"
    executable.parent.mkdir(parents=True)
    marker = workspace / "soffice-started"
    executable.write_text(
        "#!/bin/sh\n"
        f"printf started > {shlex.quote(str(marker))}\n"
        "out=.\n"
        "while [ $# -gt 0 ]; do\n"
        "  case \"$1\" in\n"
        "    --outdir) shift; out=$1 ;;\n"
        "    --outdir=*) out=${1#--outdir=} ;;\n"
        "  esac\n"
        "  shift\n"
        "done\n"
        "printf QA1204-PPT-792 > \"$out/legacy-deck.pptx\"\n"
        "printf converted\n"
    )
    executable.chmod(0o755)
    for key in ("BOX_AGENT_RUNTIME_ROOT", "BOX_AGENT_CLIENT_ROOT", "BOX_AGENT_CLIENT_DATA_ROOT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path / "agent-state"))
    monkeypatch.setenv("BOX_AGENT_RENDER_RUNTIME", str(render))
    monkeypatch.setenv("BOX_AGENT_SOFFICE", str(executable))
    policy = CapabilityPolicy(session_workspace_root=str(workspace))
    engine = PermissionEngine(policy, workspace)
    tool = BashTool(
        workspace_dir=str(workspace), permission_engine=engine,
        allow_full_access=False, non_interactive=True,
    )
    tool._use_login_shell = False
    return SimpleNamespace(
        root=tmp_path, workspace=workspace, render=render, executable=executable,
        marker=marker, policy=policy, engine=engine, tool=tool,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("reference", ["absolute", '"$BOX_AGENT_SOFFICE"', '"${BOX_AGENT_SOFFICE}"',
                                       '"${BOX_AGENT_SOFFICE:-soffice}"', 'command "$BOX_AGENT_SOFFICE"'])
async def test_managed_soffice_converts_workspace_input_without_permission_prompt(managed_soffice, reference):
    f = managed_soffice
    reference = shlex.quote(str(f.executable)) if reference == "absolute" else reference
    result = await f.tool.execute(
        command=f'{reference} --headless --convert-to pptx --outdir . legacy-deck.ppt',
    )
    assert result.success, result.error
    assert result.permission_request is None
    assert (f.workspace / "legacy-deck.pptx").read_text() == "QA1204-PPT-792"


@pytest.mark.asyncio
@pytest.mark.parametrize("option", ["--outdir", '"$option"', '"${option}"'])
@pytest.mark.parametrize("protected", [False, True])
async def test_soffice_output_option_preserves_builtin_skill_write_protection(
    managed_soffice, option, protected,
):
    f = managed_soffice
    skills = f.root / "builtin-skills"
    skills.mkdir()
    policy = f.policy.model_copy(update={"builtin_skills_dir": str(skills)})
    f.tool._perm = PermissionEngine(policy, f.workspace)
    output = skills if protected else f.workspace

    result = await f.tool.execute(
        command=(f'option=--outdir; "$BOX_AGENT_SOFFICE" --headless --convert-to pptx '
                 f'{option} {shlex.quote(str(output))} legacy-deck.ppt'),
    )

    if protected:
        assert not result.success
        assert "BUILTIN_SKILL_READ_ONLY" in result.error
        assert not f.marker.exists()
        assert not (skills / "legacy-deck.pptx").exists()
    else:
        assert result.success, result.error
        assert result.permission_request is None
        assert (f.workspace / "legacy-deck.pptx").read_text() == "QA1204-PPT-792"


def test_managed_soffice_grant_is_exact_bash_read_only(managed_soffice):
    f = managed_soffice
    assert f.engine.check(FILESYSTEM_READ, {"path": str(f.executable)}, tool_name="bash").allowed
    assert not f.engine.check(FILESYSTEM_WRITE, {"path": str(f.executable)}, tool_name="bash").allowed
    assert not f.engine.check(FILESYSTEM_READ, {"path": str(f.executable)}).allowed
    sibling = f.executable.with_name("other")
    sibling.symlink_to(f.executable)
    for target in (f.render, f.executable.parent, sibling, f.executable.with_name("other.conf")):
        assert not f.engine.check(FILESYSTEM_READ, {"path": str(target)}, tool_name="bash").allowed


@pytest.mark.parametrize("invalid", ["missing_root", "relative_root", "filesystem_root", "home_root",
                                      "outside_executable", "not_executable", "missing_executable", "directory"])
def test_invalid_host_render_metadata_does_not_grant_access(managed_soffice, monkeypatch, invalid):
    f = managed_soffice
    target = f.executable
    if invalid == "missing_root":
        monkeypatch.delenv("BOX_AGENT_RENDER_RUNTIME")
    elif invalid == "relative_root":
        monkeypatch.setenv("BOX_AGENT_RENDER_RUNTIME", "render-runtime")
    elif invalid == "filesystem_root":
        monkeypatch.setenv("BOX_AGENT_RENDER_RUNTIME", "/")
    elif invalid == "home_root":
        monkeypatch.setenv("BOX_AGENT_RENDER_RUNTIME", str(f.root))
    elif invalid == "outside_executable":
        target = f.root / "system-soffice"
        target.write_bytes(f.executable.read_bytes())
        target.chmod(0o755)
        monkeypatch.setenv("BOX_AGENT_SOFFICE", str(target))
    elif invalid == "not_executable":
        target.chmod(0o644)
    elif invalid == "missing_executable":
        target.unlink()
    elif invalid == "directory":
        target.unlink()
        target.mkdir()
    engine = PermissionEngine(f.policy, f.workspace)
    assert not engine.check(FILESYSTEM_READ, {"path": str(target)}, tool_name="bash").allowed


@pytest.mark.asyncio
@pytest.mark.parametrize("reference", ["absolute", '"$BOX_AGENT_SOFFICE"', '"${BOX_AGENT_SOFFICE:-soffice}"'])
@pytest.mark.parametrize("change", ["symlink_before", "symlink_after", "root_retarget", "replacement", "in_place"])
async def test_managed_soffice_replacement_or_symlink_escape_requires_permission(managed_soffice, reference, change):
    f = managed_soffice
    original = f.executable.read_bytes()
    outside = f.root / "untrusted-soffice"
    outside.write_bytes(original)
    outside.chmod(0o755)
    if change.startswith("symlink"):
        f.executable.unlink()
        f.executable.symlink_to(outside)
        if change == "symlink_before":
            f.tool._perm = PermissionEngine(f.policy, f.workspace)
    elif change == "root_retarget":
        moved_root = f.render.with_name("moved-runtime")
        f.render.rename(moved_root)
        f.render.symlink_to(moved_root, target_is_directory=True)
    elif change == "replacement":
        outside.replace(f.executable)
    else:
        f.executable.write_bytes(original + b"\n# modified\n")
    reference = shlex.quote(str(f.executable)) if reference == "absolute" else reference
    result = await f.tool.execute(command=f'{reference} --outdir . legacy-deck.ppt')
    assert not result.success
    assert result.permission_request is not None
    assert result.permission_request["scope"] == "filesystem"
    assert not f.marker.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("reference", ["absolute", '"$BOX_AGENT_SOFFICE"'])
@pytest.mark.parametrize("escape", ["input", "file_url_input", "output", "relative_output", "equals_output",
                                     "profile", "encoded_profile", "runtime_output", "runtime_write", "neighbor_read", "second_read"])
async def test_managed_soffice_does_not_allow_other_outside_paths(managed_soffice, reference, escape):
    f = managed_soffice
    outside = f.root / "outside data"
    outside.mkdir()
    source = outside / "secret.ppt"
    source.write_text("private")
    reference = shlex.quote(str(f.executable)) if reference == "absolute" else reference
    arguments = '--headless --convert-to pptx --outdir . legacy-deck.ppt'
    if escape == "input":
        arguments = f'--outdir . {shlex.quote(str(source))}'
    elif escape == "file_url_input":
        arguments = f'--outdir . {shlex.quote(source.as_uri())}'
    elif escape == "output":
        arguments = f'--outdir {shlex.quote(str(outside))} legacy-deck.ppt'
    elif escape == "relative_output":
        arguments = '--outdir "../outside data" legacy-deck.ppt'
    elif escape == "equals_output":
        arguments = f'--outdir={shlex.quote(str(outside))} legacy-deck.ppt'
    elif escape in {"profile", "encoded_profile"}:
        uri = (outside / "profile").as_uri()
        if escape == "encoded_profile":
            uri = uri.replace("outside", "%6Futside")
        arguments = f'{shlex.quote("-env:UserInstallation=" + uri)} {arguments}'
    elif escape == "runtime_output":
        arguments = f'--outdir {shlex.quote(str(f.executable))} legacy-deck.ppt'
    elif escape == "runtime_write":
        arguments += f' > {shlex.quote(str(f.executable))}'
    elif escape == "neighbor_read":
        arguments = f'--outdir . {shlex.quote(str(f.executable.with_name("config")))}'
    elif escape == "second_read":
        arguments += f'; cat {shlex.quote(str(source))}'
    result = await f.tool.execute(command=f'{reference} {arguments}')
    assert not result.success
    assert result.permission_request is not None
    assert result.permission_request["scope"] == "filesystem"
    assert not f.marker.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("uri", ["file://remote-host/private/profile", "file:///tmp/bad%00path",
                                "file:///tmp/bad%0Apath", "file:///tmp/bad%0Dpath", "file:///tmp/bad%09path",
                                "file:///tmp/bad%GGpath", "file:relative", "file:///tmp/profile?x=1"])
async def test_unverifiable_soffice_profile_urls_fail_without_launch(managed_soffice, uri):
    f = managed_soffice
    result = await f.tool.execute(
        command=f'"$BOX_AGENT_SOFFICE" {shlex.quote("-env:UserInstallation=" + uri)} --outdir . legacy-deck.ppt',
    )
    assert not result.success
    assert "Cannot verify LibreOffice path" in result.error
    assert not f.marker.exists()


@pytest.mark.asyncio
async def test_local_file_urls_with_workspace_profile_still_run(managed_soffice):
    f = managed_soffice
    profile = (f.workspace / "profile space").as_uri().replace("file:///", "file://localhost/")
    command = (f'"$BOX_AGENT_SOFFICE" {shlex.quote("-env:UserInstallation=" + profile)} '
               f'--outdir . {shlex.quote((f.workspace / "legacy-deck.ppt").as_uri())}')
    paths = extract_relative_shell_paths(command, f.workspace, environment=dict(os.environ))
    assert paths[str(f.workspace / "profile space")] is True
    assert paths[str(f.workspace / "legacy-deck.ppt")] is False
    result = await f.tool.execute(command=command)
    assert result.success, result.error
    assert result.permission_request is None


@pytest.mark.asyncio
async def test_copied_soffice_variable_still_requires_dangerous_command_approval(managed_soffice):
    f = managed_soffice
    result = await f.tool.execute(command='SOFFICE="$BOX_AGENT_SOFFICE"; "$SOFFICE" --outdir . legacy-deck.ppt')
    assert not result.success
    assert "Dynamically constructed shell executable" in result.error
    assert result.permission_request is not None
    assert not f.marker.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("command", [
    'printf changed > "$BOX_AGENT_SOFFICE"',
    'printf changed >> "${BOX_AGENT_SOFFICE}"',
    'cp legacy-deck.ppt "$BOX_AGENT_SOFFICE"',
    'cp legacy-deck.ppt "${BOX_AGENT_SOFFICE:-soffice}"',
])
async def test_soffice_environment_variable_does_not_authorize_runtime_writes(managed_soffice, command):
    f = managed_soffice
    original = f.executable.read_bytes()
    result = await f.tool.execute(command=command)
    assert not result.success
    assert result.permission_request is not None
    assert result.permission_request["scope"] == "filesystem"
    assert f.executable.read_bytes() == original


@pytest.mark.asyncio
@pytest.mark.parametrize("reference", ["'$BOX_AGENT_SOFFICE'", r"\$BOX_AGENT_SOFFICE", "'${BOX_AGENT_SOFFICE}'",
                                       "'${BOX_AGENT_SOFFICE:-soffice}'"])
@pytest.mark.parametrize("operation", ["read", "write"])
async def test_literal_soffice_names_keep_symlink_scope_checks(managed_soffice, reference, operation):
    f = managed_soffice
    outside = f.root / "outside.txt"
    outside.write_text("private")
    literal = shlex.split(reference)[0]
    (f.workspace / literal).symlink_to(outside)
    command = f"cat {reference}" if operation == "read" else f"printf changed > {reference}"
    result = await f.tool.execute(command=command)
    assert not result.success
    assert result.permission_request is not None
    assert outside.read_text() == "private"
    assert "private" not in result.stdout


@pytest.mark.asyncio
@pytest.mark.parametrize("reference", ["'$BOX_AGENT_SOFFICE'", r"\$BOX_AGENT_SOFFICE", "'${BOX_AGENT_SOFFICE:-soffice}'"])
async def test_literal_soffice_filename_remains_a_normal_workspace_file(managed_soffice, reference):
    f = managed_soffice
    result = await f.tool.execute(command=f"printf local > {reference}; cat {reference}")
    assert result.success, result.error
    assert result.permission_request is None
    assert result.stdout == "local"


@pytest.mark.asyncio
@pytest.mark.parametrize("reference", ['"$BOX_AGENT_SOFFICE"', '"${BOX_AGENT_SOFFICE:-soffice}"'])
@pytest.mark.parametrize("external", [False, True])
async def test_rebound_soffice_file_operand_uses_its_actual_shell_value(managed_soffice, reference, external):
    f = managed_soffice
    target = f.root / "outside.txt" if external else f.workspace / "local-out"
    assignment = str(target) if external else "local-out"
    result = await f.tool.execute(
        command=f'BOX_AGENT_SOFFICE={shlex.quote(assignment)}; cp legacy-deck.ppt {reference}',
    )
    if external:
        assert not result.success
        assert result.permission_request is not None
        assert not target.exists()
    else:
        assert result.success, result.error
        assert result.permission_request is None
        assert target.read_text() == "fixture"
