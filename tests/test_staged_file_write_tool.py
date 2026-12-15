from pathlib import Path

import pytest

from box_agent.tools.argument_limits import MAX_GENERATED_BODY_CHARS
from box_agent.tools.staged_file_write_tool import StagedFileWriteTool


@pytest.mark.asyncio
async def test_staged_write_commits_chunks_atomically(tmp_path: Path):
    target = tmp_path / "large.html"
    target.write_text("old", encoding="utf-8")
    tool = StagedFileWriteTool(workspace_dir=str(tmp_path))

    begin = await tool.execute(
        action="begin", path="large.html", expected_chunks=2
    )
    write_id = begin.raw_output["write_id"]
    first = await tool.execute(
        action="append_text", write_id=write_id, chunk_index=0, content="<html>"
    )
    second = await tool.execute(
        action="append_text", write_id=write_id, chunk_index=1, content="</html>"
    )

    assert begin.success and first.success and second.success
    assert target.read_text(encoding="utf-8") == "old"

    committed = await tool.execute(action="commit", write_id=write_id)

    assert committed.success
    assert target.read_text(encoding="utf-8") == "<html></html>"
    assert committed.raw_output["type"] == "artifact"


@pytest.mark.asyncio
async def test_staged_write_commit_can_override_begin_chunk_count(tmp_path: Path):
    tool = StagedFileWriteTool(workspace_dir=str(tmp_path))
    begin = await tool.execute(
        action="begin", path="replanned.txt", expected_chunks=2
    )
    write_id = begin.raw_output["write_id"]

    appended = await tool.execute(
        action="append_text", write_id=write_id, chunk_index=0, content="done"
    )
    committed = await tool.execute(
        action="commit", write_id=write_id, expected_chunks=1
    )

    assert begin.raw_output["expected_chunks"] == 2
    assert appended.success and committed.success
    assert (tmp_path / "replanned.txt").read_text(encoding="utf-8") == "done"


@pytest.mark.asyncio
async def test_staged_write_rejects_second_begin_for_same_target(tmp_path: Path):
    tool = StagedFileWriteTool(workspace_dir=str(tmp_path))
    first = await tool.execute(
        action="begin", path="deck.patch.json", expected_chunks=4
    )

    duplicate = await tool.execute(
        action="begin", path="./deck.patch.json", expected_chunks=5
    )

    assert first.success
    assert not duplicate.success
    assert duplicate.error.startswith("STAGED_FILE_WRITE_TARGET_ACTIVE")
    assert first.raw_output["write_id"] in duplicate.error
    assert "next_chunk_index=0" in duplicate.error
    assert duplicate.raw_output["write_id"] == first.raw_output["write_id"]
    assert len(tool._writes) == 1
    assert len(list((tmp_path / ".box-agent-staging").glob("*.part"))) == 1


@pytest.mark.asyncio
async def test_staged_write_recovers_missing_write_id_with_one_active_write(tmp_path: Path):
    tool = StagedFileWriteTool(workspace_dir=str(tmp_path))
    begin = await tool.execute(action="begin", path="recovered.txt", expected_chunks=1)

    appended = await tool.execute(action="append_text", chunk_index=0, content="done")
    committed = await tool.execute(action="commit")

    assert begin.success and appended.success and committed.success
    assert appended.raw_output["write_id"] == begin.raw_output["write_id"]
    assert (tmp_path / "recovered.txt").read_text(encoding="utf-8") == "done"


@pytest.mark.asyncio
async def test_staged_write_missing_write_id_is_ambiguous_with_multiple_active_writes(
    tmp_path: Path,
):
    tool = StagedFileWriteTool(workspace_dir=str(tmp_path))
    await tool.execute(action="begin", path="first.txt")
    await tool.execute(action="begin", path="second.txt")

    result = await tool.execute(action="append_text", chunk_index=0, content="no")

    assert not result.success
    assert result.error.startswith("STAGED_FILE_WRITE_ID_REQUIRED")
    assert "active_writes=2" in result.error


@pytest.mark.asyncio
async def test_staged_write_recovers_unknown_write_id_with_one_active_write(tmp_path: Path):
    tool = StagedFileWriteTool(workspace_dir=str(tmp_path))
    begin = await tool.execute(action="begin", path="active.txt", expected_chunks=1)

    appended = await tool.execute(
        action="append_text",
        write_id="not-active",
        chunk_index=0,
        content="recovered",
    )
    committed = await tool.execute(action="commit", write_id="still-not-active")

    assert begin.success and appended.success and committed.success
    assert appended.raw_output["write_id"] == begin.raw_output["write_id"]
    assert (tmp_path / "active.txt").read_text(encoding="utf-8") == "recovered"


@pytest.mark.asyncio
async def test_staged_write_rejects_unknown_write_id_with_multiple_active_writes(
    tmp_path: Path,
):
    tool = StagedFileWriteTool(workspace_dir=str(tmp_path))
    await tool.execute(action="begin", path="first.txt")
    await tool.execute(action="begin", path="second.txt")

    result = await tool.execute(
        action="append_text",
        write_id="not-active",
        chunk_index=0,
        content="no",
    )

    assert not result.success
    assert result.error.startswith("STAGED_FILE_WRITE_ID_UNKNOWN")


@pytest.mark.asyncio
async def test_staged_write_rejects_large_and_out_of_order_chunks(tmp_path: Path):
    tool = StagedFileWriteTool(workspace_dir=str(tmp_path))
    begin = await tool.execute(action="begin", path="large.html")
    write_id = begin.raw_output["write_id"]

    out_of_order = await tool.execute(
        action="append_text", write_id=write_id, chunk_index=1, content="x"
    )
    oversized = await tool.execute(
        action="append_text",
        write_id=write_id,
        chunk_index=0,
        content="x" * (MAX_GENERATED_BODY_CHARS + 1),
    )

    assert not out_of_order.success
    assert out_of_order.error.startswith("STAGED_FILE_CHUNK_OUT_OF_ORDER")
    assert not oversized.success
    assert oversized.error.startswith("STAGED_FILE_CHUNK_TOO_LARGE")
    assert not (tmp_path / "large.html").exists()


@pytest.mark.asyncio
async def test_staged_write_accepts_chunk_at_generated_body_limit(tmp_path: Path):
    tool = StagedFileWriteTool(workspace_dir=str(tmp_path))
    begin = await tool.execute(action="begin", path="at-limit.html", expected_chunks=1)

    appended = await tool.execute(
        action="append_text",
        write_id=begin.raw_output["write_id"],
        chunk_index=0,
        content="x" * MAX_GENERATED_BODY_CHARS,
    )
    committed = await tool.execute(action="commit", write_id=begin.raw_output["write_id"])

    assert appended.success and committed.success
    assert (tmp_path / "at-limit.html").stat().st_size == MAX_GENERATED_BODY_CHARS


@pytest.mark.asyncio
async def test_staged_write_can_append_existing_utf8_file(tmp_path: Path):
    source = tmp_path / "library.js"
    source.write_text("const qr = true;", encoding="utf-8")
    tool = StagedFileWriteTool(workspace_dir=str(tmp_path))
    begin = await tool.execute(action="begin", path="bundle.html")
    write_id = begin.raw_output["write_id"]

    result = await tool.execute(
        action="append_file", write_id=write_id, chunk_index=0, path="library.js"
    )
    committed = await tool.execute(
        action="commit", write_id=write_id, expected_chunks=1
    )

    assert result.success and committed.success
    assert (tmp_path / "bundle.html").read_text(encoding="utf-8") == "const qr = true;"


@pytest.mark.asyncio
async def test_staged_write_cleanup_discards_uncommitted_transactions(tmp_path: Path):
    tool = StagedFileWriteTool(workspace_dir=str(tmp_path))
    first = await tool.execute(action="begin", path="first.html")
    second = await tool.execute(action="begin", path="second.html")

    cleaned = tool.cleanup_pending_writes()

    assert set(cleaned) == {
        first.raw_output["write_id"],
        second.raw_output["write_id"],
    }
    assert list((tmp_path / ".box-agent-staging").glob("*.part")) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "copy", "replace", "revoked", "changed_during_copy", "revoked_during_copy"])
async def test_cross_volume_original_commit_preserves_file_grants_and_failed_sources(
    tmp_path: Path, monkeypatch, failure,
):
    import errno
    import os
    import shutil

    from box_agent.tools.permissions import CapabilityPolicy, GrantStore, PermissionEngine

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    originals = tmp_path / "other-volume"
    originals.mkdir()
    target = originals / "原件 % #.txt"
    target.write_text("original", encoding="utf-8")
    sibling = originals / "unselected.txt"
    sibling.write_text("untouched", encoding="utf-8")
    grants = GrantStore()
    grants.replace_attachment_files([str(target)])
    grants.attachment_versions.observe(target)
    permission = PermissionEngine(CapabilityPolicy(), workspace, grant_store=grants)
    tool = StagedFileWriteTool(
        workspace_dir=str(workspace), allow_full_access=False, permission_engine=permission,
    )
    begin = await tool.execute(action="begin", path=str(target), expected_chunks=1)
    assert begin.success
    write_id = begin.raw_output["write_id"]
    assert (await tool.execute(
        action="append_text", write_id=write_id, chunk_index=0, content="updated 日本語\n",
    )).success
    real_replace = os.replace
    attempts = []

    def replace(source, destination):
        source, destination = Path(source), Path(destination)
        attempts.append((source, destination))
        if source.parent != destination.parent:
            raise OSError(errno.EXDEV, "different volumes")
        if failure == "replace":
            raise PermissionError(errno.EACCES, "target unavailable")
        return real_replace(source, destination)

    monkeypatch.setattr(os, "replace", replace)
    if failure == "copy":
        def broken_copy(source, destination):
            destination.write(b"partial")
            raise OSError(errno.ENOSPC, "destination volume full")
        monkeypatch.setattr(shutil, "copyfileobj", broken_copy)
    if failure in {"changed_during_copy", "revoked_during_copy"}:
        real_copy = shutil.copyfileobj
        def changed_copy(source, destination):
            real_copy(source, destination)
            if failure == "changed_during_copy":
                target.write_text("external")
            else:
                grants.replace_attachment_files([])
        monkeypatch.setattr(shutil, "copyfileobj", changed_copy)
    if failure == "revoked":
        grants.replace_attachment_files([])
    committed = await tool.execute(action="commit", write_id=write_id)
    assert committed.success is (failure is None)
    assert target.read_text(encoding="utf-8") == (
        "updated 日本語\n" if failure is None else "external" if failure == "changed_during_copy" else "original"
    )
    assert sibling.read_text(encoding="utf-8") == "untouched"
    assert sorted(p.name for p in originals.iterdir()) == sorted([target.name, sibling.name])
    for path in (originals, sibling):
        assert not permission.check("filesystem.write", {"path": str(path)}).allowed
    if failure == "revoked":
        assert not attempts
    else:
        assert attempts[0][0].parent == workspace / ".box-agent-staging"
        assert all(destination == target for _, destination in attempts)
    if failure is None:
        assert write_id not in tool._writes
        assert list((workspace / ".box-agent-staging").iterdir()) == []
    else:
        assert tool._writes[write_id].temporary.read_text(encoding="utf-8") == "updated 日本語\n"
        assert (await tool.execute(action="abort", write_id=write_id)).success
        assert list((workspace / ".box-agent-staging").iterdir()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel', [False, True])
async def test_cross_volume_copy_keeps_other_work_responsive_and_cancel_never_replaces(tmp_path, monkeypatch, cancel):
    import asyncio
    import errno
    import os
    import shutil
    import threading
    from box_agent.tools.file_tools import WriteTool

    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    target = tmp_path / 'original.txt'
    target.write_text('original')
    tool = StagedFileWriteTool(workspace_dir=str(workspace))
    begin = await tool.execute(action='begin', path=str(target), expected_chunks=1)
    token = begin.raw_output['write_id']
    await tool.execute(action='append_text', write_id=token, chunk_index=0, content='updated')
    real_replace, real_copy = os.replace, shutil.copyfileobj
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    def replace(source, destination):
        if Path(source).parent != Path(destination).parent:
            raise OSError(errno.EXDEV, 'different volumes')
        return real_replace(source, destination)
    def copy(source, destination):
        entered.set()
        try:
            assert release.wait(5)
            real_copy(source, destination)
        finally:
            finished.set()
    monkeypatch.setattr(os, 'replace', replace)
    monkeypatch.setattr(shutil, 'copyfileobj', copy)
    saving = asyncio.create_task(tool.execute(action='commit', write_id=token))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        result = await asyncio.wait_for(WriteTool(workspace_dir=str(workspace)).execute('other.txt', 'independent'), 1)
        assert result.success and not saving.done()
        if cancel:
            saving.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(saving, 1)
            assert target.read_text() == 'original'
    finally:
        release.set()
    if cancel:
        assert await asyncio.to_thread(finished.wait, 2)
        for _ in range(100):
            if not list(tmp_path.glob('.*.box-agent-*.part')):
                break
            await asyncio.sleep(.01)
        assert target.read_text() == 'original'
        assert not list(tmp_path.glob('.*.box-agent-*.part'))
    else:
        assert (await saving).success
        assert target.read_text() == 'updated'
