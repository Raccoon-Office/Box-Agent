"""Managed LibreOffice execution keeps standard-session file boundaries."""

from __future__ import annotations

import asyncio
import os
import shlex
import threading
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
        "    --outdir|-outdir) shift; out=$1 ;;\n"
        "    --outdir=*|-outdir=*) out=${1#*=} ;;\n"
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
@pytest.mark.parametrize("reference", ['"$BOX_AGENT_SOFFICE"', '"${BOX_AGENT_SOFFICE:-soffice}"'])
@pytest.mark.parametrize("destination", ["workspace", "child", "authorized", "external", "builtin", "symlink"])
async def test_soffice_default_output_preserves_directory_write_scope(
    managed_soffice, reference, destination,
):
    f = managed_soffice
    skills = f.root / "builtin-skills"
    skills.mkdir()
    outside = f.root / "outside"
    outside.mkdir()
    child = f.workspace / "converted"
    child.mkdir()
    link = f.workspace / "skill-link"
    link.symlink_to(skills, target_is_directory=True)
    output = {
        "workspace": f.workspace, "child": child, "authorized": outside,
        "external": outside, "builtin": skills, "symlink": link,
    }[destination]
    allowed = destination in {"workspace", "child", "authorized"}
    sentinel = output / "legacy-deck.pptx"
    sentinel.write_text("keep original")
    policy = f.policy.model_copy(update={
        "builtin_skills_dir": str(skills),
        "allowed_directories": (str(outside),) if destination == "authorized" else (),
    })
    f.tool._perm = PermissionEngine(policy, f.workspace)

    result = await f.tool.execute(command=(
        f'cd {shlex.quote(str(output))} && {reference} --headless --convert-to pptx '
        f'{shlex.quote(str(f.workspace / "legacy-deck.ppt"))}'
    ))

    if allowed:
        assert result.success, result.error
        assert result.permission_request is None
        assert sentinel.read_text() == "QA1204-PPT-792"
    else:
        assert not result.success
        if destination in {"builtin", "symlink"}:
            assert "BUILTIN_SKILL_READ_ONLY" in result.error
        else:
            assert result.permission_request is not None
        assert sentinel.read_text() == "keep original"
        assert not f.marker.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("option", ["--outdir", "--outdir="])
async def test_soffice_explicit_workspace_output_allows_read_only_cwd(managed_soffice, option):
    f = managed_soffice
    skills = f.root / "builtin-skills"
    skills.mkdir()
    f.tool._perm = PermissionEngine(
        f.policy.model_copy(update={"builtin_skills_dir": str(skills)}), f.workspace,
    )
    separator = "" if option.endswith("=") else " "
    result = await f.tool.execute(command=(
        f'cd {shlex.quote(str(skills))} && "$BOX_AGENT_SOFFICE" --headless --convert-to pptx '
        f'{option}{separator}{shlex.quote(str(f.workspace))} '
        f'{shlex.quote(str(f.workspace / "legacy-deck.ppt"))}'
    ))
    assert result.success, result.error
    assert result.permission_request is None
    assert (f.workspace / "legacy-deck.pptx").read_text() == "QA1204-PPT-792"
    assert not (skills / "legacy-deck.pptx").exists()


@pytest.mark.parametrize("arguments", [
    "--convert-to pptx legacy-deck.ppt",
    '"$mode" pptx legacy-deck.ppt',
    "--print-to-file legacy-deck.ppt",
    "-convert-to pptx legacy-deck.ppt",
    "-print-to-file legacy-deck.ppt",
    '--convert-to pptx --outdir="" legacy-deck.ppt',
    '--convert-to pptx --outdir output --outdir="" legacy-deck.ppt',
])
def test_soffice_implicit_output_directory_is_a_write(managed_soffice, arguments):
    f = managed_soffice
    paths = extract_relative_shell_paths(
        f'mode=--convert-to; "$BOX_AGENT_SOFFICE" {arguments}', f.workspace,
        environment={"BOX_AGENT_SOFFICE": str(f.executable)},
    )
    assert paths[str(f.workspace)] is True


@pytest.mark.parametrize("arguments", ["--version", "--help", "--cat legacy-deck.ppt"])
def test_soffice_read_only_modes_do_not_require_cwd_write(managed_soffice, arguments):
    f = managed_soffice
    paths = extract_relative_shell_paths(
        f'cd {shlex.quote(str(f.render))} && "$BOX_AGENT_SOFFICE" {arguments}', f.workspace,
        environment={"BOX_AGENT_SOFFICE": str(f.executable)},
    )
    assert paths[str(f.render)] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("prelude", [
    'pushd "$SKILLS"', 'cd', 'cd -P', 'HOME="$SKILLS" cd',
    'cd -P "$BOX_AGENT_WORKSPACE_DIR/skill-child/.."',
    'cd "~"',
    'cd "$SKILLS" && cd "$BOX_AGENT_WORKSPACE_DIR" && cd -',
    'cd "$(printf %s "$SKILLS")"',
])
@pytest.mark.parametrize("output", ["", "--outdir .", '--outdir "$PWD"'])
async def test_soffice_directory_changes_cannot_overwrite_builtin_skills(
    managed_soffice, prelude, output,
):
    f = managed_soffice
    skills = f.root / "builtin-skills"
    skills.mkdir()
    (skills / "child").mkdir()
    (f.workspace / "skill-child").symlink_to(skills / "child", target_is_directory=True)
    (f.workspace / "~").symlink_to(skills, target_is_directory=True)
    sentinel = skills / "legacy-deck.pptx"
    sentinel.write_text("keep original")
    home = f.workspace if prelude == 'cd "~"' else skills
    f.tool._subprocess_env.update(HOME=str(home), SKILLS=str(skills), PWD=str(f.workspace))
    f.tool._builtin_skills_dir = skills
    f.tool._perm = PermissionEngine(
        f.policy.model_copy(update={"builtin_skills_dir": str(skills)}), f.workspace,
    )
    result = await f.tool.execute(command=(
        f'{prelude} && "$BOX_AGENT_SOFFICE" --headless --convert-to pptx {output} '
        f'{shlex.quote(str(f.workspace / "legacy-deck.ppt"))}'
    ))
    assert not result.success
    assert "BUILTIN_SKILL_READ_ONLY" in result.error or "Cannot verify LibreOffice path" in result.error
    assert sentinel.read_text() == "keep original"
    assert not f.marker.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("prelude", ["", 'cd "$BOX_AGENT_WORKSPACE_DIR/converted" && '])
async def test_soffice_pwd_output_uses_actual_session_cwd(managed_soffice, prelude):
    f = managed_soffice
    child = f.workspace / "converted"
    child.mkdir()
    f.tool._subprocess_env["PWD"] = str(f.root / "stale-parent-cwd")
    result = await f.tool.execute(command=(
        f'{prelude}"$BOX_AGENT_SOFFICE" --convert-to pptx --outdir "$PWD" '
        f'{shlex.quote(str(f.workspace / "legacy-deck.ppt"))}'
    ))
    assert result.success, result.error
    assert result.permission_request is None
    assert ((child if prelude else f.workspace) / "legacy-deck.pptx").read_text() == "QA1204-PPT-792"


@pytest.mark.asyncio
@pytest.mark.parametrize("output", ["", "--outdir ."])
async def test_soffice_full_access_preserves_builtin_skill_read_only(managed_soffice, output):
    f = managed_soffice
    skills = f.root / "builtin-skills"
    skills.mkdir()
    f.tool._builtin_skills_dir = skills
    f.tool._perm = None
    f.tool.allow_full_access = True
    result = await f.tool.execute(command=(
        f'cd {shlex.quote(str(skills))} && "$BOX_AGENT_SOFFICE" --convert-to pptx {output} '
        f'{shlex.quote(str(f.workspace / "legacy-deck.ppt"))}'
    ))
    assert not result.success
    assert "BUILTIN_SKILL_READ_ONLY" in result.error
    assert not f.marker.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("option", ["--outdir", "-outdir", '"$option"', '"${option}"'])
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
@pytest.mark.parametrize("change", ["symlink_before", "symlink_after", "root_retarget", "replacement",
                                    "in_place", "mtime_restored"])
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
        outside.write_bytes(original.replace(b"converted", b"tampered!"))
        outside.replace(f.executable)
    elif change == "mtime_restored":
        metadata = f.executable.stat()
        f.executable.write_bytes(original.replace(b"converted", b"tampered!"))
        os.utime(f.executable, ns=(metadata.st_atime_ns, metadata.st_mtime_ns))
        assert f.executable.stat().st_size == metadata.st_size
        assert f.executable.stat().st_mtime_ns == metadata.st_mtime_ns
    else:
        f.executable.write_bytes(original + b"\n# modified\n")
    reference = shlex.quote(str(f.executable)) if reference == "absolute" else reference
    result = await f.tool.execute(command=f'{reference} --outdir . legacy-deck.ppt')
    assert not result.success
    assert result.permission_request is not None
    assert result.permission_request["scope"] == "filesystem"
    assert not f.marker.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("repair", ["atomic_replace", "metadata_only"])
async def test_identical_managed_soffice_repair_remains_usable_in_existing_session(managed_soffice, repair):
    f = managed_soffice
    original = f.executable.read_bytes()
    if repair == "atomic_replace":
        staged = f.executable.with_name("replacement")
        staged.write_bytes(original)
        staged.chmod(0o755)
        staged.replace(f.executable)
    else:
        metadata = f.executable.stat()
        os.utime(f.executable, ns=(metadata.st_atime_ns, metadata.st_mtime_ns + 1_000_000))

    result = await f.tool.execute(command='"$BOX_AGENT_SOFFICE" --outdir . legacy-deck.ppt')

    assert result.success, result.error
    assert result.permission_request is None
    assert (f.workspace / "legacy-deck.pptx").read_text() == "QA1204-PPT-792"


@pytest.mark.asyncio
async def test_repaired_soffice_is_not_rehashed_until_it_changes_again(managed_soffice, monkeypatch):
    from box_agent.tools import permissions

    f = managed_soffice
    original = permissions._executable_identity
    reads = []

    def fingerprint(path, expected_size):
        reads.append(path)
        return original(path, expected_size)

    monkeypatch.setattr(permissions, "_executable_identity", fingerprint)
    metadata = f.executable.stat()
    os.utime(f.executable, ns=(metadata.st_atime_ns, metadata.st_mtime_ns + 1_000_000))
    for _ in range(2):
        result = await f.tool.execute(command='"$BOX_AGENT_SOFFICE" --outdir . legacy-deck.ppt')
        assert result.success, result.error
    assert len(reads) == 1

    f.marker.unlink()
    f.executable.write_bytes(f.executable.read_bytes().replace(b"converted", b"tampered!"))
    result = await f.tool.execute(command='"$BOX_AGENT_SOFFICE" --outdir . legacy-deck.ppt')
    assert not result.success
    assert len(reads) == 2
    assert not f.marker.exists()


@pytest.mark.asyncio
async def test_cancelled_soffice_fingerprint_cannot_launch_command_later(managed_soffice, monkeypatch):
    from box_agent.tools import permissions

    f = managed_soffice
    original = permissions._executable_identity
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()

    def fingerprint(path, expected_size):
        entered.set()
        try:
            if not release.wait(5):
                raise TimeoutError("fingerprint test was not released")
            return original(path, expected_size)
        finally:
            finished.set()

    monkeypatch.setattr(permissions, "_executable_identity", fingerprint)
    metadata = f.executable.stat()
    os.utime(f.executable, ns=(metadata.st_atime_ns, metadata.st_mtime_ns + 1_000_000))
    task = asyncio.create_task(f.tool.execute(command='"$BOX_AGENT_SOFFICE" --outdir . legacy-deck.ppt'))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
        assert not f.marker.exists()
    finally:
        release.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        assert await asyncio.to_thread(finished.wait, 2)
    assert not f.marker.exists()
    assert not (f.workspace / "legacy-deck.pptx").exists()


@pytest.mark.asyncio
async def test_managed_soffice_losing_execute_permission_cannot_keep_read_grant(managed_soffice):
    f = managed_soffice
    f.executable.chmod(0o644)
    result = await f.tool.execute(command='"$BOX_AGENT_SOFFICE" --outdir . legacy-deck.ppt')
    assert not result.success
    assert result.permission_request is not None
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


@pytest.mark.asyncio
@pytest.mark.parametrize("equals", [False, True])
@pytest.mark.parametrize("external", [False, True])
async def test_soffice_dash_prefixed_output_directory_preserves_scope(managed_soffice, equals, external):
    f = managed_soffice
    output = f.workspace / "-rendered"
    if external:
        destination = f.root / "external-output"
        destination.mkdir()
        output.symlink_to(destination, target_is_directory=True)
    else:
        destination = output
        output.mkdir()
    option = "--outdir=-rendered" if equals else "--outdir -rendered"

    result = await f.tool.execute(
        command=f'{shlex.quote(str(f.executable))} --headless --convert-to pptx {option} legacy-deck.ppt',
    )

    if external:
        assert not result.success
        assert result.permission_request is not None
        assert result.permission_request["scope"] == "filesystem"
        assert not f.marker.exists()
        assert not (destination / "legacy-deck.pptx").exists()
    else:
        assert result.success, result.error
        assert result.permission_request is None
        assert (destination / "legacy-deck.pptx").read_text() == "QA1204-PPT-792"


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["cash$2026", "cash`2026"])
@pytest.mark.parametrize("known_variable", [False, True])
@pytest.mark.parametrize("equals", [False, True])
async def test_soffice_output_directory_accepts_literal_shell_characters(
    managed_soffice, name, known_variable, equals,
):
    f = managed_soffice
    output = f.workspace / name
    output.mkdir()
    prefix = f"output={shlex.quote(name)}; " if known_variable else ""
    value = '"$output"' if known_variable else shlex.quote(name)
    option = f"--outdir={value}" if equals else f"--outdir {value}"

    result = await f.tool.execute(
        command=f'{prefix}"$BOX_AGENT_SOFFICE" --headless --convert-to pptx {option} legacy-deck.ppt',
    )

    assert result.success, result.error
    assert result.permission_request is None
    assert (output / "legacy-deck.pptx").read_text() == "QA1204-PPT-792"


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["cash$2026", "cash`2026"])
@pytest.mark.parametrize("known_variable", [False, True])
@pytest.mark.parametrize("operand", ["profile", "input"])
@pytest.mark.parametrize("external", [False, True])
async def test_soffice_file_urls_with_literal_shell_characters_preserve_scope(
    managed_soffice, name, known_variable, operand, external,
):
    f = managed_soffice
    directory = f.workspace / name
    if external:
        destination = f.root / "external-data"
        destination.mkdir()
        directory.symlink_to(destination, target_is_directory=True)
    else:
        directory.mkdir()
    target = directory / ("profile" if operand == "profile" else "input.ppt")
    if operand == "input":
        target.write_text("synthetic input")
    # Keep the characters visible to the shell parser; a known variable's
    # value must not undergo a second round of shell expansion.
    uri = target.as_uri().replace("%24", "$").replace("%60", "`")
    prefix = f"document_path={shlex.quote(uri)}; " if known_variable else ""
    if operand == "profile":
        option = ('"-env:UserInstallation=$document_path"' if known_variable
                  else shlex.quote("-env:UserInstallation=" + uri))
        arguments = f"{option} --outdir . legacy-deck.ppt"
    else:
        value = '"$document_path"' if known_variable else shlex.quote(uri)
        arguments = f"--outdir . {value}"

    result = await f.tool.execute(command=f'{prefix}"$BOX_AGENT_SOFFICE" {arguments}')

    if external:
        assert not result.success
        assert result.permission_request is not None
        assert result.permission_request["scope"] == "filesystem"
        assert not f.marker.exists()
        assert not (f.workspace / "legacy-deck.pptx").exists()
    else:
        assert result.success, result.error
        assert result.permission_request is None
        assert (f.workspace / "legacy-deck.pptx").read_text() == "QA1204-PPT-792"


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [
    '--outdir "$BOX_AGENT_UNRESOLVED_LO_TEST_PATH" legacy-deck.ppt',
    '--outdir="$BOX_AGENT_UNRESOLVED_LO_TEST_PATH" legacy-deck.ppt',
    '"-env:UserInstallation=file:///$BOX_AGENT_UNRESOLVED_LO_TEST_PATH" --outdir . legacy-deck.ppt',
    '--outdir . "file:///$BOX_AGENT_UNRESOLVED_LO_TEST_PATH"',
])
async def test_soffice_unresolved_path_variable_is_rejected_before_launch(managed_soffice, arguments):
    f = managed_soffice
    f.tool._subprocess_env.pop("BOX_AGENT_UNRESOLVED_LO_TEST_PATH", None)

    result = await f.tool.execute(command=f'"$BOX_AGENT_SOFFICE" {arguments}')

    assert not result.success
    assert "Cannot verify LibreOffice path" in result.error
    assert not f.marker.exists()
    assert not (f.workspace / "legacy-deck.pptx").exists()


@pytest.mark.asyncio
async def test_soffice_unquoted_output_variable_cannot_introduce_more_arguments(managed_soffice):
    f = managed_soffice
    outside = f.root / "outside-output"
    outside.mkdir()
    f.tool._subprocess_env["SOFFICE_OUTPUT"] = "local --outdir ../outside-output"

    result = await f.tool.execute(
        command='"$BOX_AGENT_SOFFICE" --outdir $SOFFICE_OUTPUT legacy-deck.ppt',
    )

    assert not result.success
    assert "Cannot verify LibreOffice path" in result.error
    assert not f.marker.exists()
    assert not (outside / "legacy-deck.pptx").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("protected", [False, True])
async def test_soffice_tilde_output_keeps_write_role(managed_soffice, protected):
    f = managed_soffice
    skills = f.root / "builtin-skills"
    skills.mkdir()
    f.tool._perm = PermissionEngine(f.policy.model_copy(update={"builtin_skills_dir": str(skills)}), f.workspace)
    output = "~/builtin-skills" if protected else "~/workspace"

    result = await f.tool.execute(command=f'"$BOX_AGENT_SOFFICE" --outdir {output} legacy-deck.ppt')

    if protected:
        assert not result.success
        assert "BUILTIN_SKILL_READ_ONLY" in result.error
        assert not f.marker.exists()
        assert not (skills / "legacy-deck.pptx").exists()
    else:
        assert result.success, result.error
        assert (f.workspace / "legacy-deck.pptx").read_text() == "QA1204-PPT-792"


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["protected", "outside", "workspace"])
@pytest.mark.parametrize("use_assignment", [False, True])
async def test_soffice_tilde_output_uses_subprocess_home(
    managed_soffice, monkeypatch, scope, use_assignment,
):
    f = managed_soffice
    agent_home_parent = f.root if scope == "workspace" else f.workspace
    agent_home = agent_home_parent / "agent-home"
    agent_home.mkdir()
    child_home = f.workspace if scope == "workspace" else f.root / "child-home"
    target = child_home / "output"
    target.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(agent_home))
    f.tool._subprocess_env["HOME"] = str(child_home)
    if scope == "protected":
        policy = f.policy.model_copy(update={"builtin_skills_dir": str(target)})
        f.tool._perm = PermissionEngine(policy, f.workspace)

    assignment, operand = ('LO_OUT=~/output; ', '"$LO_OUT"') if use_assignment else ("", "~/output")
    result = await f.tool.execute(
        command=f'{assignment}"$BOX_AGENT_SOFFICE" --outdir {operand} legacy-deck.ppt',
    )

    if scope == "workspace":
        assert result.success, result.error
        assert result.permission_request is None
        assert (target / "legacy-deck.pptx").read_text() == "QA1204-PPT-792"
    else:
        assert not result.success
        expected_error = "BUILTIN_SKILL_READ_ONLY" if scope == "protected" else "write to"
        assert expected_error in result.error
        if scope == "outside":
            assert str(target) in result.error
        assert not f.marker.exists()
        assert not (target / "legacy-deck.pptx").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("substitution", ['"$(printf %s {name})"', '"`printf %s {name}`"'])
@pytest.mark.parametrize("operand", ["output", "input"])
async def test_soffice_command_substitution_path_is_rejected_before_launch(
    managed_soffice, substitution, operand,
):
    f = managed_soffice
    outside = f.root / "external-data"
    outside.mkdir()
    source = outside / "synthetic-input.ppt"
    source.write_text("private synthetic input")
    if operand == "output":
        link = f.workspace / "output-link"
        link.symlink_to(outside, target_is_directory=True)
        arguments = f'--outdir {substitution.format(name=link.name)} legacy-deck.ppt'
    else:
        link = f.workspace / "input-link.ppt"
        link.symlink_to(source)
        arguments = f'--outdir . {substitution.format(name=link.name)}'

    result = await f.tool.execute(command=f'"$BOX_AGENT_SOFFICE" {arguments}')

    assert not result.success
    assert "Cannot verify LibreOffice path" in result.error
    assert not f.marker.exists()
    assert not (outside / "legacy-deck.pptx").exists()
    assert not (f.workspace / "legacy-deck.pptx").exists()
    assert source.read_text() == "private synthetic input"


@pytest.mark.asyncio
@pytest.mark.parametrize("external", [False, True])
async def test_soffice_input_from_host_environment_preserves_scope(managed_soffice, external):
    f = managed_soffice
    source = (f.root if external else f.workspace) / "synthetic-input.ppt"
    source.write_text("synthetic input")
    f.tool._subprocess_env["SOFFICE_INPUT"] = str(source)

    result = await f.tool.execute(
        command='"$BOX_AGENT_SOFFICE" --headless --convert-to pptx --outdir . "$SOFFICE_INPUT"',
    )

    if external:
        assert not result.success
        assert result.permission_request is not None
        assert result.permission_request["scope"] == "filesystem"
        assert not f.marker.exists()
        assert not (f.workspace / "legacy-deck.pptx").exists()
    else:
        assert result.success, result.error
        assert result.permission_request is None
        assert (f.workspace / "legacy-deck.pptx").read_text() == "QA1204-PPT-792"
    assert source.read_text() == "synthetic input"


@pytest.mark.asyncio
@pytest.mark.parametrize("quoted", [False, True])
async def test_soffice_output_variable_preserves_shell_word_boundaries(managed_soffice, quoted):
    f = managed_soffice
    outside = f.root / "outside"
    outside.mkdir()
    value = "safe --outdir ../outside"
    literal_output = f.workspace / value
    literal_output.mkdir(parents=True)
    f.tool._subprocess_env["SOFFICE_OUTPUT"] = value
    argument = '"$SOFFICE_OUTPUT"' if quoted else "$SOFFICE_OUTPUT"

    result = await f.tool.execute(
        command=f'"$BOX_AGENT_SOFFICE" --outdir {argument} legacy-deck.ppt',
    )

    if quoted:
        assert result.success, result.error
        assert result.permission_request is None
        assert (literal_output / "legacy-deck.pptx").read_text() == "QA1204-PPT-792"
    else:
        assert not result.success
        assert "Cannot verify LibreOffice path" in result.error
        assert not f.marker.exists()
        assert not (literal_output / "legacy-deck.pptx").exists()
    assert not (outside / "legacy-deck.pptx").exists()
