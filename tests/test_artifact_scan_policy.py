"""Workspace size must not determine the cost of an ordinary read or a known write."""

import threading

import pytest

from box_agent.artifact_publication import write_metadata
from box_agent.events import ArtifactEvent, ToolCallResult
from box_agent.tools.base import ToolResult
from box_agent.tools.engine import artifact_results
from box_agent.tools.file.apply_patch_tool import ApplyPatchTool
from box_agent.tools.file.read_tool import ReadTool
from box_agent.tools.file_tools import WriteTool
from box_agent.tools.publish_artifact_tool import PublishArtifactTool
from box_agent.tools.todo_tool import TodoReadTool, TodoStore, TodoWriteTool
from tests.test_script_output_convergence import ScriptedLLM, ScriptTool, call, run_with_engine


@pytest.fixture
def scans(monkeypatch):
    calls = []
    original = artifact_results._snapshot_workspace

    def observe(*args, **kwargs):
        calls.append((threading.get_ident(), kwargs.get("include_publication_metadata", False)))
        return original(*args, **kwargs)

    monkeypatch.setattr(artifact_results, "_snapshot_workspace", observe)
    return calls


async def run(root, tools, *steps):
    _, events = await run_with_engine(ScriptedLLM([*steps, "Done."]), {t.name: t for t in tools}, root)
    results = [e for e in events if isinstance(e, ToolCallResult)]
    assert results and all(e.success for e in results)
    return results, [(e.tool_call_id, e.rel_path, e.placement) for e in events if isinstance(e, ArtifactEvent)]


@pytest.mark.asyncio
async def test_read_batch_and_todo_keep_references_without_workspace_snapshots(tmp_path, scans):
    (tmp_path / "chart.png").write_bytes(b"chart")
    (tmp_path / "a.txt").write_text("[chart.png]")
    (tmp_path / "b.txt").write_text("b")
    store = TodoStore()
    results, files = await run(
        tmp_path, [TodoWriteTool(store), TodoReadTool(store), ReadTool(str(tmp_path))],
        call("todo_write", 3, action="create", todos=[{"task": "Read notes", "status": "pending"}]),
        call("todo_read", 0), [call("read_file", 1, path="a.txt"), call("read_file", 2, path="b.txt")],
    )
    assert len(results) == 4
    assert files == [("read_file-1", "chart.png", "supporting")]
    assert scans == []


@pytest.mark.asyncio
async def test_committed_paths_keep_changes_and_placement_without_workspace_snapshots(tmp_path, scans):
    (tmp_path / "second.txt").write_text("old\n")
    patch = ("*** Begin Patch\n*** Update File: first.txt\n@@\n-old\n+updated\n"
             "*** Update File: second.txt\n@@\n-old\n+updated\n*** End Patch")
    results, files = await run(
        tmp_path, [WriteTool(str(tmp_path)), ApplyPatchTool(str(tmp_path)), PublishArtifactTool(tmp_path)],
        call("write_file", 1, path="first.txt", content="old\n"),
        call("apply_patch", 2, patch=patch), call("publish_artifact", 3, path="first.txt"),
    )
    assert len(results) == 3
    written, patched = (r.raw_output["file_changes"] for r in results[:2])
    assert written[0]["after_sha256"] == patched[0]["before_sha256"]
    assert [item["path"] for item in patched] == ["first.txt", "second.txt"]
    assert files == [
        ("write_file-1", "first.txt", "supporting"), ("apply_patch-2", "first.txt", "supporting"),
        ("apply_patch-2", "second.txt", "supporting"), ("publish_artifact-3", "first.txt", "primary"),
    ]
    assert scans == []


@pytest.mark.asyncio
async def test_mixed_batch_does_not_credit_reader_for_script_write(tmp_path, scans):
    (tmp_path / "notes.txt").write_text("same.txt")

    async def produce(version):
        (tmp_path / "same.txt").write_text("new")
        return ToolResult(success=True, content="wrote same.txt")

    _, files = await run(
        tmp_path, [ReadTool(str(tmp_path)), ScriptTool("external", tmp_path, parallel_safe=True, handler=produce)],
        [call("read_file", 0, path="notes.txt"), call("external", 1, version=1)],
    )
    assert files == [("external-1", "same.txt", "supporting")]
    assert all(tid != threading.get_ident() for tid, _ in scans)

    assert sum(not metadata for _, metadata in scans) == 2


@pytest.mark.asyncio
async def test_direct_references_keep_intermediates_and_copies_private(tmp_path, scans):
    original = tmp_path / "original.png"
    original.write_bytes(b"work")
    write_metadata(original, {"type": "intermediate_asset"}, tmp_path)
    (tmp_path / "copy.png").write_bytes(original.read_bytes())
    (tmp_path / "legacy.png").write_bytes(b"legacy")
    (tmp_path / ".legacy.png.artifact.json").write_text('{"type":"intermediate_asset"}')
    (tmp_path / "notes.txt").write_text("[original.png] [copy.png] [legacy.png]")
    _, files = await run(tmp_path, [ReadTool(str(tmp_path))], call("read_file", 0, path="notes.txt"))
    assert files == []
    assert scans == []


def test_receipts_reject_replaced_files_and_paths_outside_workspace(tmp_path):
    import hashlib

    root = tmp_path / "workspace"
    root.mkdir()
    (root / "report.txt").write_text("replaced")
    (tmp_path / "other.txt").write_text("old")
    digest = hashlib.sha256(b"old").hexdigest()
    raw = {"file_changes_version": 2, "file_changes": [
        {"path": name, "after_sha256": digest} for name in ("report.txt", "../other.txt")
    ]}
    assert artifact_results._receipt_signatures(str(root), raw) == {}


@pytest.mark.parametrize("marker", ["legacy", "nested"])
@pytest.mark.parametrize("same_directory", [False, True])
@pytest.mark.asyncio
async def test_copied_intermediates_keep_provenance_across_stores(tmp_path, scans, marker, same_directory):
    source = tmp_path / "render"
    source.mkdir()
    original = source / "working.png"
    original.write_bytes(b"private")
    if marker == "nested":
        write_metadata(original, {"type": "intermediate_asset"}, source)
    else:
        (source / ".working.png.artifact.json").write_text('{"type":"intermediate_asset"}')
    copy = (source if same_directory else tmp_path) / "copy.png"
    copy.write_bytes(original.read_bytes())
    (tmp_path / "report.png").write_bytes(b"visible")
    (tmp_path / "notes.txt").write_text(f"[{copy.relative_to(tmp_path).as_posix()}] [report.png]")
    _, files = await run(tmp_path, [ReadTool(str(tmp_path))], call("read_file", 0, path="notes.txt"))
    assert files == [("read_file-0", "report.png", "supporting")]
    assert scans == []


@pytest.mark.asyncio
async def test_extension_reusing_builtin_name_still_reports_plain_path(tmp_path, scans):
    async def produce(version):
        (tmp_path / "custom.txt").write_text("new")
        return ToolResult(success=True, content="wrote custom.txt")

    _, files = await run(tmp_path, [ScriptTool("write_file", tmp_path, handler=produce)],
                         call("write_file", 0, version=1))
    assert files == [("write_file-0", "custom.txt", "supporting")]
    assert sum(not metadata for _, metadata in scans) == 2


@pytest.mark.asyncio
async def test_ordinary_read_and_missing_references_never_walk(tmp_path, monkeypatch):
    (tmp_path / "notes.txt").write_text("[missing.png]")

    def unexpected(*args, **kwargs):
        pytest.fail("ordinary reads must not enumerate workspace directories")

    monkeypatch.setattr(artifact_results.os, "walk", unexpected)
    _, files = await run(tmp_path, [ReadTool(str(tmp_path)), TodoReadTool(TodoStore())],
                         call("todo_read", 0), call("read_file", 1, path="notes.txt"))
    assert files == []


@pytest.mark.asyncio
async def test_metadata_check_never_stats_unrelated_business_files(tmp_path, monkeypatch, scans):
    from pathlib import Path

    unrelated = tmp_path / "unrelated" / "large.txt"
    unrelated.parent.mkdir()
    unrelated.write_text("other data")
    (tmp_path / "chart.png").write_bytes(b"chart")
    (tmp_path / "notes.txt").write_text("[chart.png]")
    original = Path.stat

    def checked(path, *args, **kwargs):
        if path == unrelated:
            pytest.fail("metadata lookup must not stat business files")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", checked)
    _, files = await run(tmp_path, [ReadTool(str(tmp_path))], call("read_file", 0, path="notes.txt"))
    assert files == [("read_file-0", "chart.png", "supporting")]
    assert scans == []


@pytest.mark.asyncio
async def test_incomplete_metadata_lookup_does_not_expose_copy_or_lose_result(tmp_path, monkeypatch, scans):
    for name in ("one.png", "two.png"):
        write_metadata(tmp_path / name, {"type": "intermediate_asset"}, tmp_path)
    (tmp_path / "copy.png").write_bytes(b"unknown")
    (tmp_path / "notes.txt").write_text("[copy.png]")
    monkeypatch.setenv("BOX_AGENT_ARTIFACT_SCAN_MAX_FILES", "1")
    results, files = await run(tmp_path, [ReadTool(str(tmp_path))], call("read_file", 0, path="notes.txt"))
    assert "[copy.png]" in results[0].content
    assert files == []
    assert scans == []
