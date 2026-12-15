"""Original access rights must survive each atomic publication path."""

import errno
import os
from pathlib import Path
import stat
import subprocess
import sys

import pytest

from box_agent.tools.file.read_tool import ReadTool
from box_agent.tools.file_tools import WriteTool
from box_agent.tools.permissions import CapabilityPolicy, GrantStore, PermissionEngine
from box_agent.tools.staged_file_write_tool import StagedFileWriteTool


pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.name != "posix", reason="POSIX file modes")]


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture
def original(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = tmp_path / "original.txt"
    target.write_text("before")
    grants = GrantStore()
    grants.replace_attachment_files([str(target)])
    policy = CapabilityPolicy(filesystem_scope="session_workspace", session_workspace_root=str(workspace))
    return target, dict(
        workspace_dir=str(workspace), allow_full_access=False,
        permission_engine=PermissionEngine(policy, workspace, grant_store=grants),
    )


async def prepare(target, options, kind):
    assert (await ReadTool(**options).execute(path=str(target))).success
    if kind == "write":
        writer = WriteTool(**options)
        started = await writer.execute(path=str(target), content="new", chunk_index=0, final=False)
        assert started.success, started.error
        temporary = next(target.parent.glob(".*.box-agent-*.part"))

        async def commit():
            return await writer.execute(path=str(target), content=" content", chunk_index=1, final=True)
    else:
        writer = StagedFileWriteTool(**options)
        started = await writer.execute(action="begin", path=str(target), expected_chunks=1)
        assert started.success, started.error
        token = started.raw_output["write_id"]
        temporary = writer._writes[token].temporary
        appended = await writer.execute(
            action="append_text", write_id=token, chunk_index=0, content="new content",
        )
        assert appended.success, appended.error

        async def commit():
            return await writer.execute(action="commit", write_id=token)
    return temporary, commit


def watch_replacement(monkeypatch, target, kind, *, fail=False):
    replace = os.replace
    modes = []

    def observed(source, destination):
        if Path(destination) == target:
            modes.append(mode(Path(source)))
            if kind == "cross" and Path(source).parent != target.parent:
                raise OSError(errno.EXDEV, "different volumes")
            if fail:
                raise PermissionError("replacement refused")
        return replace(source, destination)

    monkeypatch.setattr(os, "replace", observed)
    return modes


@pytest.mark.parametrize("kind", ["write", "staged", "cross"])
@pytest.mark.parametrize("original_mode", [0o600, 0o640, 0o750])
async def test_staging_is_private_and_replacement_keeps_original_access(
    original, monkeypatch, kind, original_mode,
):
    target, options = original
    target.chmod(original_mode)
    initial = target.stat()
    temporary, commit = await prepare(target, options, kind)
    assert mode(temporary) == 0o600
    modes = watch_replacement(monkeypatch, target, kind)
    result = await commit()
    assert result.success, result.error
    assert len(modes) == (2 if kind == "cross" else 1)
    assert modes[-1] == original_mode
    assert target.read_text() == "new content"
    assert mode(target) == original_mode
    assert (target.stat().st_uid, target.stat().st_gid) == (initial.st_uid, initial.st_gid)
    assert not temporary.exists()


@pytest.mark.parametrize("kind", ["write", "staged", "cross"])
async def test_replacement_uses_permissions_in_force_at_commit(original, monkeypatch, kind):
    target, options = original
    target.chmod(0o644)
    _, commit = await prepare(target, options, kind)
    target.chmod(0o600)
    watch_replacement(monkeypatch, target, kind)
    result = await commit()
    assert result.success, result.error
    assert mode(target) == 0o600


@pytest.mark.parametrize("kind", ["write", "staged", "cross"])
async def test_failed_save_leaves_private_draft_and_other_work_available(original, monkeypatch, kind):
    target, options = original
    target.chmod(0o640)
    temporary, commit = await prepare(target, options, kind)
    watch_replacement(monkeypatch, target, kind, fail=True)
    result = await commit()
    assert not result.success and "replacement refused" in result.error
    assert target.read_text() == "before" and mode(target) == 0o640
    assert temporary.read_text() == "new content" and mode(temporary) == 0o600
    output = Path(options["workspace_dir"]) / "other.txt"
    assert (await WriteTool(**options).execute(path=str(output), content="independent")).success
    assert output.read_text() == "independent"


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS extended ACLs")
@pytest.mark.parametrize("kind", ["write", "staged", "cross"])
async def test_original_deny_acl_survives_replacement(original, monkeypatch, kind):
    target, options = original
    target.chmod(0o640)
    subprocess.run(["chmod", "+a", "everyone deny execute", str(target)], check=True)
    _, commit = await prepare(target, options, kind)
    watch_replacement(monkeypatch, target, kind)
    result = await commit()
    assert result.success, result.error
    assert "everyone deny execute" in subprocess.check_output(["ls", "-le", target], text=True)


@pytest.mark.parametrize("kind", ["write", "staged", "cross"])
async def test_permission_copy_failure_does_not_publish_or_expose_contents(original, monkeypatch, kind):
    target, options = original
    target.chmod(0o640)
    temporary, commit = await prepare(target, options, kind)
    calls = watch_replacement(monkeypatch, target, kind)
    chmod = os.fchmod

    def fail_setting_group_access(fd, value):
        if value == 0o640 and (kind != "cross" or calls):
            raise PermissionError("cannot preserve mode")
        return chmod(fd, value)

    monkeypatch.setattr(os, "fchmod", fail_setting_group_access)
    result = await commit()
    assert not result.success and "cannot preserve mode" in result.error
    assert target.read_text() == "before" and mode(target) == 0o640
    assert mode(temporary) == 0o600
    if kind == "cross":
        assert not list(target.parent.glob(".*.box-agent-*.part"))


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS extended ACLs")
@pytest.mark.parametrize("kind", ["write", "staged", "cross"])
async def test_draft_does_not_inherit_extra_readers(original, monkeypatch, kind):
    target, options = original
    target.chmod(0o600)
    staging = Path(options["workspace_dir"]) / ".box-agent-staging"
    staging.mkdir()
    for directory in (target.parent, staging):
        subprocess.run(["chmod", "+a", "everyone allow read,file_inherit", directory], check=True)
    temporary, commit = await prepare(target, options, kind)
    assert "allow read" not in subprocess.check_output(["ls", "-le", temporary], text=True)
    watch_replacement(monkeypatch, target, kind)
    result = await commit()
    assert result.success, result.error
    assert "allow read" not in subprocess.check_output(["ls", "-le", target], text=True)
    assert mode(target) == 0o600
