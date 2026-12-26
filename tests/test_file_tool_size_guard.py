import json
import os
from pathlib import Path

import pytest

from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.tools.argument_limits import streamed_argument_limit
from box_agent.tools.file_tools import (
    AppendTool,
    EditTool,
    MAX_FILE_TOOL_CONTENT_CHARS,
    MAX_WRITE_FILE_BYTES,
    MAX_WRITE_FILE_CHUNKS,
    WriteTool,
)
from box_agent.tools.setup import add_workspace_tools


def test_write_file_schema_has_no_content_size_limit_and_supports_chunks():
    content_schema = WriteTool().parameters["properties"]["content"]

    assert "maxLength" not in content_schema
    assert WriteTool().parameters["properties"]["chunk_index"]["default"] == 0
    assert WriteTool().parameters["properties"]["final"]["default"] is True
    assert streamed_argument_limit("write_file") is None


def test_append_file_schema_exposes_content_size_limit():
    content_schema = AppendTool().parameters["properties"]["content"]

    assert content_schema["maxLength"] == MAX_FILE_TOOL_CONTENT_CHARS
    assert f"{MAX_FILE_TOOL_CONTENT_CHARS:,} characters" in content_schema["description"]
    assert "multiple append calls" in content_schema["description"]


@pytest.mark.asyncio
async def test_write_file_writes_content_larger_than_the_legacy_limit(tmp_path):
    tool = WriteTool(workspace_dir=str(tmp_path))
    target = tmp_path / "output" / "large.html"
    content = "<!doctype html>\n" + ("x" * MAX_FILE_TOOL_CONTENT_CHARS)

    result = await tool.execute(path="output/large.html", content=content)

    assert result.success is True
    assert target.read_text(encoding="utf-8") == content


@pytest.mark.asyncio
async def test_write_file_chunks_leave_target_unchanged_until_final_commit(tmp_path):
    target = tmp_path / "large.html"
    target.write_text("old", encoding="utf-8")
    tool = WriteTool(workspace_dir=str(tmp_path))

    first = await tool.execute(
        path="large.html", content="<html>", chunk_index=0, final=False
    )
    assert first.success is True
    assert target.read_text(encoding="utf-8") == "old"

    second = await tool.execute(
        path="large.html", content="</html>", chunk_index=1, final=True
    )
    assert second.success is True
    assert target.read_text(encoding="utf-8") == "<html></html>"
    assert second.raw_output["chunks"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("final", [False, True])
async def test_write_file_preserves_accepted_chunks_when_continuation_omits_index(tmp_path, final):
    tool = WriteTool(workspace_dir=str(tmp_path))
    target = tmp_path / "a.txt"
    target.write_text("original")
    for index, content in enumerate(["one-", "two-", "three-"]):
        assert (await tool.invoke({
            "path": "a.txt", "content": content, "chunk_index": index, "final": False,
        })).success

    rejected = await tool.invoke({"path": "a.txt", "content": "last", "final": final})

    assert not rejected.success
    assert "WRITE_FILE_CHUNK_INDEX_REQUIRED" in rejected.error
    assert rejected.raw_output["transaction_state"] == "active"
    assert rejected.raw_output["next_chunk_index"] == 3
    assert rejected.raw_output["restart_required"] is False
    assert target.read_text() == "original"
    committed = await tool.invoke({
        "path": "a.txt", "content": "last", "chunk_index": 3, "final": True,
    })
    assert committed.success
    assert target.read_text() == "one-two-three-last"


@pytest.mark.asyncio
async def test_write_file_chunks_enforce_order_and_idempotent_retries(tmp_path):
    tool = WriteTool(workspace_dir=str(tmp_path))

    first = await tool.execute(path="a.txt", content="a", chunk_index=0, final=False)
    duplicate = await tool.execute(path="a.txt", content="a", chunk_index=0, final=False)
    negative = await tool.execute(path="a.txt", content="c", chunk_index=-1, final=True)
    assert not negative.success and negative.error.startswith("WRITE_FILE_CHUNK_OUT_OF_ORDER")
    skipped = await tool.execute(path="a.txt", content="c", chunk_index=2, final=True)

    assert first.success is True
    assert duplicate.success is True
    assert duplicate.raw_output["duplicate"] is True
    assert duplicate.raw_output["action"] == "continue"
    assert duplicate.raw_output["next_chunk_index"] == 1
    assert json.loads(duplicate.content) == {
        "duplicate": True,
        "next_chunk_index": 1,
        "action": "continue",
    }
    assert duplicate.raw_output["transaction_state"] == "active"
    assert skipped.success is False
    assert skipped.error.startswith("WRITE_FILE_CHUNK_OUT_OF_ORDER")
    assert skipped.raw_output["transaction_state"] == "active"
    assert skipped.raw_output["next_chunk_index"] == 1
    assert not (tmp_path / "a.txt").exists()


@pytest.mark.asyncio
async def test_write_file_rejects_empty_first_nonfinal_chunk_without_transaction(tmp_path):
    tool = WriteTool(workspace_dir=str(tmp_path))

    rejected = await tool.execute(
        path="a.txt", content="", chunk_index=0, final=False
    )

    assert rejected.success is False
    assert rejected.raw_output["transaction_state"] == "none"
    assert rejected.raw_output["next_chunk_index"] == 0
    assert rejected.raw_output["restart_required"] is True
    assert not list(tmp_path.glob(".a.txt.box-agent-*.part"))
    accepted = await tool.execute(
        path="a.txt", content="first", chunk_index=0, final=False
    )
    assert accepted.raw_output["next_chunk_index"] == 1


@pytest.mark.asyncio
async def test_write_file_rejects_empty_middle_chunk_without_advancing(tmp_path):
    tool = WriteTool(workspace_dir=str(tmp_path))
    await tool.execute(path="a.txt", content="first", chunk_index=0, final=False)

    rejected = await tool.execute(
        path="a.txt", content="", chunk_index=1, final=False
    )

    assert rejected.success is False
    assert rejected.error.startswith("WRITE_FILE_EMPTY_CHUNK")
    assert rejected.raw_output["transaction_state"] == "active"
    assert rejected.raw_output["next_chunk_index"] == 1
    assert rejected.raw_output["size_bytes"] == 5
    assert next(tmp_path.glob(".a.txt.box-agent-*.part")).read_text() == "first"
    committed = await tool.execute(
        path="a.txt", content="last", chunk_index=1, final=True
    )
    assert committed.success is True
    assert (tmp_path / "a.txt").read_text() == "firstlast"


@pytest.mark.asyncio
async def test_write_file_accepts_empty_final_chunk_with_or_without_transaction(tmp_path):
    tool = WriteTool(workspace_dir=str(tmp_path))

    empty = await tool.execute(
        path="a.txt", content="", chunk_index=0, final=True
    )
    assert empty.success is True
    assert empty.raw_output["size_bytes"] == 0
    assert (tmp_path / "a.txt").read_text() == ""

    await tool.execute(path="a.txt", content="body", chunk_index=0, final=False)
    committed = await tool.execute(
        path="a.txt", content="", chunk_index=1, final=True
    )
    assert committed.success is True
    assert committed.raw_output["chunks"] == 2
    assert (tmp_path / "a.txt").read_text() == "body"

    cleared = await tool.execute(path="a.txt", content="", chunk_index=0, final=True)
    assert cleared.success is True
    assert (tmp_path / "a.txt").read_text() == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_target", [False, True])
@pytest.mark.parametrize("final", [False, True])
async def test_write_file_conflict_keeps_accepted_chunks_until_commit(
    tmp_path, existing_target, final,
):
    tool = WriteTool(workspace_dir=str(tmp_path))
    target = tmp_path / "a.txt"
    if existing_target:
        target.write_text("original")
    for index, text in enumerate(("first-", "第二块-")):
        accepted = await tool.execute(path="a.txt", content=text, chunk_index=index, final=False)
        assert accepted.success

    for index in (0, 1):
        conflict = await tool.execute(
            path="a.txt", content="changed", chunk_index=index, final=final
        )
        assert not conflict.success
        assert conflict.error.startswith("WRITE_FILE_CHUNK_CONFLICT")
        assert "replay" in conflict.error.lower()
        assert conflict.raw_output["replay_chunk_index"] == 0
        assert "cancel=true" in conflict.error
        assert "Do not delete the target" in conflict.error
        assert conflict.raw_output["transaction_state"] == "active"
        assert conflict.raw_output["next_chunk_index"] == 2
        assert conflict.raw_output["chunk_index"] == index
        assert conflict.raw_output["restart_required"] is False
        assert conflict.raw_output["action"] == "replay"
        assert conflict.raw_output["target_written"] is False
        assert conflict.raw_output["size_bytes"] == len("first-第二块-".encode())
        if existing_target:
            assert target.read_text() == "original"
        else:
            assert not target.exists()

    retry = await tool.execute(path="a.txt", content="first-", chunk_index=0, final=False)
    assert retry.success and retry.raw_output["duplicate"]
    assert retry.raw_output["replay_chunk_index"] == 1
    for final_tail in (False, True):
        rejected = await tool.execute(
            path="a.txt", content="wrong-tail", chunk_index=2, final=final_tail,
        )
        assert not rejected.success
        assert rejected.error.startswith("WRITE_FILE_PRIOR_CHUNK_CONFLICT")
        assert rejected.raw_output["replay_chunk_index"] == 1
        assert rejected.raw_output["next_chunk_index"] == 2
        assert rejected.raw_output["size_bytes"] == len("first-第二块-".encode())
        assert (target.read_text() if target.exists() else None) == ("original" if existing_target else None)
    premature = await tool.execute(path="a.txt", content="第二块-", chunk_index=1, final=True)
    assert not premature.success and premature.raw_output["replay_chunk_index"] == 1
    missing_index = await tool.execute(path="a.txt", content="wrong-tail")
    assert not missing_index.success and missing_index.raw_output["action"] == "replay"
    verified = await tool.execute(path="a.txt", content="第二块-", chunk_index=1, final=False)
    assert verified.success and verified.raw_output["duplicate"]
    assert "replay_chunk_index" not in verified.raw_output
    committed = await tool.execute(path="a.txt", content="last", chunk_index=2, final=True)
    assert committed.success and committed.raw_output["transaction_state"] == "committed"
    assert target.read_text(encoding="utf-8") == "first-第二块-last"
    assert not list(tmp_path.glob(".a.txt.box-agent-*.part"))


@pytest.mark.asyncio
async def test_write_file_conflict_allows_explicit_cancel_then_restart(tmp_path):
    tool = WriteTool(workspace_dir=str(tmp_path))
    target = tmp_path / "a.txt"
    target.write_text("original")
    await tool.execute(path="a.txt", content="first", chunk_index=0, final=False)
    conflict = await tool.execute(path="a.txt", content="changed", chunk_index=0, final=False)
    assert not conflict.success
    cancelled = await tool.execute(path="a.txt", content="", cancel=True)
    assert cancelled.success
    assert target.read_text() == "original"
    assert not list(tmp_path.glob(".a.txt.box-agent-*.part"))
    restarted = await tool.execute(path="a.txt", content="changed")
    assert restarted.success and target.read_text() == "changed"


@pytest.mark.asyncio
async def test_write_file_final_chunk_retry_acknowledges_commit_without_new_write(tmp_path):
    tool = WriteTool(workspace_dir=str(tmp_path))

    first = await tool.execute(
        path="a.txt", content="first-", chunk_index=0, final=False
    )
    committed = await tool.execute(
        path="a.txt", content="last", chunk_index=1, final=True
    )
    retried = await tool.execute(
        path="a.txt", content="last", chunk_index=1, final=True
    )

    assert first.success is True
    assert committed.success is True
    assert retried.success and retried.content == committed.content
    assert retried.raw_output["transaction_state"] == "committed"
    assert retried.raw_output["replayed"] is True
    assert "file_changes" not in retried.raw_output
    original_fields = {k: v for k, v in committed.raw_output.items() if k not in {"file_changes", "file_changes_version"}}
    assert {k: v for k, v in retried.raw_output.items() if k != "replayed"} == original_fields
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "first-last"


@pytest.mark.asyncio
async def test_write_file_rejects_conflicting_final_chunk_retry(tmp_path):
    tool = WriteTool(workspace_dir=str(tmp_path))
    await tool.execute(path="a.txt", content="first-", chunk_index=0, final=False)
    committed = await tool.execute(
        path="a.txt", content="last", chunk_index=1, final=True
    )

    conflict = await tool.execute(
        path="a.txt", content="different", chunk_index=1, final=True
    )

    assert committed.success is True
    assert conflict.success is False
    assert conflict.error.startswith("WRITE_FILE_FINAL_CHUNK_CONFLICT")
    assert conflict.raw_output["transaction_state"] == "none"
    assert conflict.raw_output["next_chunk_index"] == 0
    assert conflict.raw_output["restart_required"] is True
    assert "restart from chunk_index=0" in conflict.error
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "first-last"


@pytest.mark.asyncio
async def test_write_file_missing_transaction_gives_restart_index(tmp_path):
    tool = WriteTool(workspace_dir=str(tmp_path))

    missing = await tool.execute(
        path="a.txt", content="continuation", chunk_index=2, final=True
    )

    assert missing.success is False
    assert missing.raw_output["transaction_state"] == "none"
    assert missing.raw_output["next_chunk_index"] == 0
    assert missing.raw_output["restart_required"] is True
    assert missing.raw_output["action"] == "restart"
    assert "restart_required=true" in missing.error


@pytest.mark.asyncio
async def test_write_file_final_retry_rejects_changed_committed_target(tmp_path):
    target = tmp_path / "a.txt"
    tool = WriteTool(workspace_dir=str(tmp_path))
    await tool.execute(path="a.txt", content="first-", chunk_index=0, final=False)
    await tool.execute(path="a.txt", content="last", chunk_index=1, final=True)
    target.write_text("changed elsewhere", encoding="utf-8")

    retry = await tool.execute(
        path="a.txt", content="last", chunk_index=1, final=True
    )

    assert retry.success is False
    assert retry.error.startswith("WRITE_FILE_COMMITTED_STATE_CHANGED")
    assert retry.raw_output["transaction_state"] == "none"
    assert target.read_text(encoding="utf-8") == "changed elsewhere"


@pytest.mark.asyncio
async def test_write_file_new_chunk_zero_replaces_prior_committed_receipt(tmp_path):
    target = tmp_path / "a.txt"
    tool = WriteTool(workspace_dir=str(tmp_path))
    first = await tool.execute(path="a.txt", content="first")

    second = await tool.execute(path="a.txt", content="second")

    assert first.success is True
    assert second.success is True
    assert target.read_text(encoding="utf-8") == "second"


@pytest.mark.asyncio
async def test_write_file_enforces_transaction_size_and_chunk_limits(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        "box_agent.tools.file_tools.MAX_WRITE_FILE_BYTES", 3
    )
    monkeypatch.setattr(
        "box_agent.tools.file_tools.MAX_WRITE_FILE_CHUNKS", 2
    )
    tool = WriteTool(workspace_dir=str(tmp_path))

    accepted = await tool.execute(
        path="size.txt", content="abc", chunk_index=0, final=False
    )
    oversized = await tool.execute(
        path="size.txt", content="d", chunk_index=1, final=True
    )
    await tool.execute(path="chunks.txt", content="a", chunk_index=0, final=False)
    await tool.execute(path="chunks.txt", content="b", chunk_index=1, final=False)
    too_many = await tool.execute(
        path="chunks.txt", content="c", chunk_index=2, final=True
    )

    assert accepted.success is True
    assert oversized.error.startswith("WRITE_FILE_TOTAL_SIZE_EXCEEDED")
    assert oversized.raw_output["transaction_state"] == "active"
    assert oversized.raw_output["next_chunk_index"] == 1
    assert too_many.error.startswith("WRITE_FILE_TOO_MANY_CHUNKS")
    assert too_many.raw_output["transaction_state"] == "discarded"
    assert too_many.raw_output["reason"] == "chunk_limit_reached"
    assert MAX_WRITE_FILE_BYTES == 10 * 1024 * 1024
    assert MAX_WRITE_FILE_CHUNKS == 2_048
    assert not (tmp_path / "size.txt").exists()
    assert not (tmp_path / "chunks.txt").exists()

    restarted = await tool.execute(path="chunks.txt", content="new")

    assert restarted.success is True
    assert restarted.raw_output["transaction_state"] == "committed"
    assert (tmp_path / "chunks.txt").read_text(encoding="utf-8") == "new"


@pytest.mark.asyncio
@pytest.mark.parametrize("temporary", [False, True])
async def test_write_file_commit_failure_reports_authoritative_active_index(
    tmp_path, monkeypatch, temporary
):
    tool = WriteTool(workspace_dir=str(tmp_path))
    real_replace = os.replace

    first = await tool.execute(
        path="a.txt", content="first-", chunk_index=0, final=False
    )

    def fail_replace(source, target):
        raise OSError("simulated replace failure")

    # Exercise the replacement fallback on a filesystem without hard links.
    monkeypatch.setattr("box_agent.tools.file_tools.os.link", fail_replace)
    monkeypatch.setattr("box_agent.tools.file_tools.os.replace", fail_replace)
    failed = await tool.execute(
        path="a.txt", content="last", chunk_index=1, final=True, temporary=temporary
    )

    assert first.success is True
    assert failed.success is False
    assert failed.error == "WRITE_FILE_FAILED: simulated replace failure"
    assert failed.raw_output["transaction_state"] == "active"
    assert failed.raw_output["next_chunk_index"] == 2
    assert failed.content == ""
    assert failed.model_context.startswith(f"Error: {failed.error}\n")
    assert "not been committed" in failed.model_context
    assert "Chunk 1 was retained" in failed.model_context
    assert "10 bytes" in failed.model_context
    assert 'chunk_index=2, content="", final=true' in failed.model_context
    assert ("temporary=true" in failed.model_context) is temporary
    assert not (tmp_path / "a.txt").exists()

    monkeypatch.setattr("box_agent.tools.file_tools.os.replace", real_replace)
    committed = await tool.execute(
        path="a.txt", content="", chunk_index=2, final=True, temporary=temporary
    )

    assert committed.success is True
    assert committed.raw_output["temporary"] is temporary
    assert committed.raw_output["transaction_state"] == "committed"
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "first-last"


@pytest.mark.asyncio
@pytest.mark.parametrize("draft_removed", [False, True])
async def test_write_file_failed_commit_only_suggests_an_available_retry(tmp_path, monkeypatch, draft_removed):
    tool = WriteTool(workspace_dir=str(tmp_path))
    monkeypatch.setattr("box_agent.tools.file_tools.MAX_WRITE_FILE_CHUNKS", 2 if draft_removed else 1)

    def fail_link(source, target):
        raise OSError("hard links unavailable")

    def fail_replace(source, target):
        if draft_removed:
            Path(source).unlink()
        raise OSError("replacement refused")

    monkeypatch.setattr(os, "link", fail_link)
    monkeypatch.setattr(os, "replace", fail_replace)
    failed = await tool.execute(path="a.txt", content="文")
    assert not failed.success and failed.error == "WRITE_FILE_FAILED: replacement refused"
    assert "chunk_index=1" not in (failed.model_context or "")
    if draft_removed:
        assert "retained" not in (failed.model_context or "")
    else:
        assert "3 bytes" in failed.model_context
        assert "chunk limit" in failed.model_context


@pytest.mark.asyncio
async def test_write_file_partial_append_failure_rolls_back_before_retry(
    tmp_path, monkeypatch
):
    tool = WriteTool(workspace_dir=str(tmp_path))
    first = await tool.execute(
        path="a.txt", content="abc", chunk_index=0, final=False
    )
    real_write = tool._write_bytes

    def partial_then_fail(path, data, *, append):
        with path.open("ab" if append else "wb") as stream:
            stream.write(data[:1])
            stream.flush()
        raise OSError("simulated partial append")

    monkeypatch.setattr(tool, "_write_bytes", partial_then_fail)
    failed = await tool.execute(
        path="a.txt", content="XYZ", chunk_index=1, final=False
    )

    assert first.success is True
    assert failed.success is False
    assert failed.error == "WRITE_FILE_FAILED: simulated partial append"
    assert failed.raw_output["transaction_state"] == "active"
    assert failed.raw_output["next_chunk_index"] == 1
    assert failed.content == ""
    assert failed.model_context.startswith(f"Error: {failed.error}\n")
    assert "not been committed" in failed.model_context
    assert "Chunk 1 was rolled back" in failed.model_context
    assert "3 bytes" in failed.model_context
    assert "Retry chunk_index=1 with the original content" in failed.model_context
    assert "final=false" in failed.model_context
    temporary = next(tmp_path.glob(".a.txt.box-agent-*.part"))
    assert temporary.read_bytes() == b"abc"

    monkeypatch.setattr(tool, "_write_bytes", real_write)
    retried = await tool.execute(
        path="a.txt", content="XYZ", chunk_index=1, final=True
    )

    assert retried.success is True
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "abcXYZ"


@pytest.mark.asyncio
async def test_write_file_initial_partial_append_failure_discards_transaction(
    tmp_path, monkeypatch
):
    tool = WriteTool(workspace_dir=str(tmp_path))
    real_write = tool._write_bytes

    def initial_partial_then_fail(path, data, *, append):
        if not data:
            return real_write(path, data, append=append)
        with path.open("ab" if append else "wb") as stream:
            stream.write(data[:1])
            stream.flush()
        raise OSError("simulated initial partial append")

    monkeypatch.setattr(tool, "_write_bytes", initial_partial_then_fail)
    failed = await tool.execute(path="a.txt", content="ABCDE")

    assert failed.success is False
    assert failed.raw_output["transaction_state"] == "discarded"
    assert failed.raw_output["reason"] == "initial_chunk_rejected"
    assert failed.model_context is None
    assert not list(tmp_path.glob(".a.txt.box-agent-*.part"))

    monkeypatch.setattr(tool, "_write_bytes", real_write)
    restarted = await tool.execute(path="a.txt", content="ABCDE")

    assert restarted.success is True
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "ABCDE"


@pytest.mark.asyncio
async def test_write_file_failed_partial_append_discards_when_rollback_fails(
    tmp_path, monkeypatch
):
    tool = WriteTool(workspace_dir=str(tmp_path))
    await tool.execute(path="a.txt", content="abc", chunk_index=0, final=False)
    real_write = tool._write_bytes

    def partial_then_fail(path, data, *, append):
        with path.open("ab" if append else "wb") as stream:
            stream.write(data[:1])
            stream.flush()
        raise OSError("simulated partial append")

    def fail_rollback(path, size):
        raise OSError("simulated rollback failure")

    monkeypatch.setattr(tool, "_write_bytes", partial_then_fail)
    monkeypatch.setattr(tool, "_restore_temporary_size", fail_rollback)
    failed = await tool.execute(
        path="a.txt", content="XYZ", chunk_index=1, final=True
    )

    assert failed.success is False
    assert failed.raw_output["transaction_state"] == "discarded"
    assert failed.raw_output["reason"] == "chunk_write_rollback_failed"
    assert failed.model_context is None
    assert not list(tmp_path.glob(".a.txt.box-agent-*.part"))

    monkeypatch.setattr(tool, "_write_bytes", real_write)
    restarted = await tool.execute(path="a.txt", content="fresh")

    assert restarted.success is True
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "fresh"


@pytest.mark.asyncio
async def test_write_file_discards_changed_transaction_temporary_file(tmp_path):
    tool = WriteTool(workspace_dir=str(tmp_path))
    await tool.execute(path="a.txt", content="abc", chunk_index=0, final=False)
    temporary = next(tmp_path.glob(".a.txt.box-agent-*.part"))
    temporary.write_bytes(b"tampered")

    failed = await tool.execute(
        path="a.txt", content="XYZ", chunk_index=1, final=True
    )

    assert failed.success is False
    assert failed.raw_output["transaction_state"] == "discarded"
    assert failed.raw_output["reason"] == "transaction_size_mismatch"
    assert not (tmp_path / "a.txt").exists()
    assert not temporary.exists()

    restarted = await tool.execute(path="a.txt", content="fresh")

    assert restarted.success is True
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "fresh"


@pytest.mark.asyncio
async def test_write_file_discards_transaction_with_invalid_temporary_encoding(
    tmp_path,
):
    tool = WriteTool(workspace_dir=str(tmp_path))
    await tool.execute(path="a.txt", content="ab", chunk_index=0, final=False)
    temporary = next(tmp_path.glob(".a.txt.box-agent-*.part"))
    temporary.write_bytes(b"\xff\xfe")

    failed = await tool.execute(
        path="a.txt", content="", chunk_index=1, final=True
    )

    assert failed.success is False
    assert failed.raw_output["transaction_state"] == "discarded"
    assert failed.raw_output["reason"] == "transaction_content_invalid_utf8"
    assert not (tmp_path / "a.txt").exists()
    assert not temporary.exists()

    restarted = await tool.execute(path="a.txt", content="fresh")

    assert restarted.success is True
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "fresh"


@pytest.mark.asyncio
async def test_write_file_discard_ends_transaction_when_temp_cleanup_fails(
    tmp_path, monkeypatch
):
    tool = WriteTool(workspace_dir=str(tmp_path))
    await tool.execute(path="a.txt", content="abc", chunk_index=0, final=False)
    temporary = next(tmp_path.glob(".a.txt.box-agent-*.part"))
    real_unlink = Path.unlink

    def fail_transaction_unlink(path, *args, **kwargs):
        if path == temporary:
            raise OSError("simulated cleanup failure")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", fail_transaction_unlink)
    records = tool.discard_pending_writes(reason="test_cleanup")

    assert records[0]["transaction_state"] == "discarded"
    assert records[0]["cleanup_error"] == "simulated cleanup failure"

    monkeypatch.setattr(Path, "unlink", real_unlink)
    restarted = await tool.execute(path="a.txt", content="fresh")

    assert restarted.success is True
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "fresh"
    temporary.unlink()


@pytest.mark.asyncio
async def test_append_file_appends_chunks_and_rejects_oversized_content(tmp_path):
    tool = AppendTool(workspace_dir=str(tmp_path))
    target = tmp_path / "output" / "large.html"

    first = await tool.execute(path="output/large.html", content="<html>")
    second = await tool.execute(path="output/large.html", content="<body>ok</body></html>")
    oversized = await tool.execute(
        path="output/large.html",
        content="x" * (MAX_FILE_TOOL_CONTENT_CHARS + 1),
    )

    assert first.success is True
    assert second.success is True
    assert target.read_text(encoding="utf-8") == "<html><body>ok</body></html>"
    assert oversized.success is False
    assert oversized.error is not None
    assert oversized.error.startswith("FILE_TOOL_ARGUMENT_TOO_LARGE")
    assert target.read_text(encoding="utf-8") == "<html><body>ok</body></html>"


def test_workspace_file_tools_expose_only_write_file_for_transactional_writes(tmp_path):
    tools = []
    config = Config(
        llm=LLMConfig(api_key="test-key"),
        agent=AgentConfig(),
        tools=ToolsConfig(enable_bash=False, enable_todo=False),
    )

    add_workspace_tools(tools, config, tmp_path)

    names = {tool.name for tool in tools}
    assert "append_file" in names
    assert "write_file" in names
    assert "staged_file_write" not in names


def test_system_prompt_routes_large_files_to_write_file_chunks():
    from box_agent.prompt_capabilities import resolve_capability_placeholders

    template = Path("box_agent/config/system_prompt.md").read_text(encoding="utf-8")
    prompt = resolve_capability_placeholders(template, {"execute_code", "bash", "write_file"})
    assert "大文件使用 `write_file` 有序分块" in prompt
    assert "`staged_file_write`" not in prompt
    assert "不要为绕过摘要保护而改用 `execute_code` 或 `bash` 写静态正文" in prompt


def test_write_file_schema_owns_chunk_protocol_without_system_prompt_duplication():
    prompt = Path("box_agent/config/system_prompt.md").read_text(encoding="utf-8")

    assert "chunk_index=0" in WriteTool().description
    assert "final=false" in WriteTool().description
    assert "chunk_index=0" not in prompt
    assert "final=false" not in prompt


@pytest.mark.asyncio
async def test_edit_file_rejects_oversized_replacement(tmp_path):
    target = tmp_path / "sample.txt"
    target.write_text("old", encoding="utf-8")
    tool = EditTool(workspace_dir=str(tmp_path))

    result = await tool.execute(
        path="sample.txt",
        old_str="old",
        new_str="x" * (MAX_FILE_TOOL_CONTENT_CHARS + 1),
    )

    assert result.success is False
    assert result.error is not None
    assert result.error.startswith("FILE_TOOL_ARGUMENT_TOO_LARGE")
    assert target.read_text(encoding="utf-8") == "old"


@pytest.mark.asyncio
async def test_pending_script_receipt_explains_how_to_finish_before_running(tmp_path):
    tool = WriteTool(workspace_dir=str(tmp_path))
    first = await tool.execute(path="build.py", content="print(1)", final=False)
    assert first.success and not (tmp_path / "build.py").exists()
    assert "not committed" in first.content
    assert "chunk_index=1" in first.content and "final=true" in first.content
    done = await tool.execute(path="build.py", chunk_index=1, content="", final=True)
    assert done.success and (tmp_path / "build.py").read_text() == "print(1)"
