"""Observable behavior of update-only batches, including failure during publication."""

import asyncio
import hashlib
import os
import threading
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.kernel.tool_engine import ToolEngine, ToolInvocationRequest
from box_agent.project_context import compose_prompt_segments
from box_agent.run_control import RunControl
from box_agent.session_assembly import build_session_prompt
from box_agent.tools import ApplyPatchTool, EditTool, ReadTool, safety
from box_agent.tools.base import ToolResult, bind_tool_cancellation
from box_agent.tools.engine.budget import ToolBudgetState
from box_agent.tools.engine.convergence import extract_tool_generated_paths
from box_agent.tools.file import apply_patch_tool as patch_module
from box_agent.tools.file.patch_parser import PatchError, apply_hunks, parse_patch
from box_agent.tools.file_change_receipts import (
    ChangeCheckpointTarget, destination_lock, reset_change_checkpoint, set_change_checkpoint,
)
from box_agent.tools.permissions import CapabilityPolicy, GrantStore, PermissionEngine
from box_agent.tools.sub_agent_capabilities import ResolvedCapabilityBundle, parse_delegation_spec
from box_agent.tools.sub_agent_tool import SubAgentTool, _WriteScopedTool


def patch(body):
    return "*** Begin Patch\n" + body + "\n*** End Patch"


def update(name, old="old", new="new"):
    return f"*** Update File: {name}\n@@\n-{old}\n+{new}"


@pytest.fixture
def tool(tmp_path, monkeypatch):
    monkeypatch.setattr(safety, "TRASH_DIR", tmp_path / "trash")
    for name in ("a.txt", "b.txt"):
        (tmp_path / name).write_text("old\n")
    return ApplyPatchTool(str(tmp_path), allow_full_access=False)


@pytest.mark.parametrize("available", [None, {"edit_file"}, {"edit_file", "apply_patch"}])
def test_patch_guidance_follows_each_agents_own_tools(tool, tmp_path, available):
    config = Config(llm=LLMConfig(api_key="test"), agent=AgentConfig(enable_memory=False),
                    tools=ToolsConfig(enable_mcp=False, enable_skills=False))
    segments = []
    parent = build_session_prompt(
        config, "Task instructions", session_mode="general", workspace=tmp_path,
        sandbox_mode=False, available_tools=available, child_prompt_segments=segments,
    )
    marker = "优先用一次 `apply_patch` 完成"
    assert parent.count(marker) == int("apply_patch" in (available or ()))
    inherited = compose_prompt_segments(segments[0], segments=segments[1:])
    assert marker not in inherited
    if "apply_patch" in (available or ()):
        child = SubAgentTool(llm=None, parent_tools={"apply_patch": tool}, parent_system_prompt=inherited)
        spec = parse_delegation_spec(task="Update orders")
        for tools in ({}, {"apply_patch": tool}):
            bundle = ResolvedCapabilityBundle(spec, tools, (), ())
            prompt = child._explicit_messages(spec, bundle)[0].content
            assert prompt.count(marker) == int(bool(tools))


async def test_patch_parameter_example_updates_only_the_named_order_and_summary(tool, tmp_path):
    example = tool.parameters["properties"]["patch"]["description"].split("\n\n", 1)[1]
    orders = tmp_path / "orders.md"
    summary = tmp_path / "summary.md"
    row = "| 状态 | 待办 | 张三 |\n"
    orders.write_text(f"## 订单 41\n{row}## 订单 42\n{row}")
    summary.write_text("待办订单：2\n")
    result = await tool.invoke({"patch": example})
    assert result.success, result.error
    assert orders.read_text() == f"## 订单 41\n{row}## 订单 42\n| 状态 | 完成 | 张三 |\n"
    assert summary.read_text() == "待办订单：1\n"


def batch(*names):
    return {"patch": patch("\n".join(update(n) for n in names))}


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "gbk"])
async def test_two_shared_context_hunks_preserve_untouched_bytes_and_permissions(tool, tmp_path, encoding):
    path = tmp_path / "page.txt"
    original = "标题\r\n中间\n按钮".encode(encoding)
    path.write_bytes(original)
    path.chmod(0o750)
    result = await tool.invoke({"patch": patch(
        "*** Update File: page.txt\n@@\n-标题\n+新标题\n 中间\n@@\n 中间\n-按钮\n+提交"
    )})
    assert result.success, result.error
    assert path.read_bytes() == "新标题\r\n中间\n提交".encode(encoding)
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o750
    assert result.raw_output["hunks"] == 2
    assert result.raw_output["write_verified"]
    assert result.raw_output["file_changes"] == [{
        "path": "page.txt", "before_sha256": hashlib.sha256(original).hexdigest(),
        "after_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }]


async def test_one_call_reports_all_and_only_changed_files(tool, tmp_path):
    (tmp_path / "app.js").write_text("btn.className = 'old'")
    (tmp_path / "app.css").write_text(".old { color: red; }\n")
    request = {"patch": patch("\n".join((
        update("app.js", "btn.className = 'old'", "btn.className = 'new'"),
        update("app.css", ".old { color: red; }", ".new { color: blue; }"),
        update("a.txt", "old", "old"),
    )))}
    result = await tool.invoke(request)
    assert result.success, result.error
    assert (tmp_path / "app.js").read_text() == "btn.className = 'new'"
    assert (tmp_path / "app.css").read_text() == ".new { color: blue; }\n"
    assert result.raw_output["file_changes_version"] == 2
    names = ["app.js", "app.css"]
    assert [c["path"] for c in result.raw_output["file_changes"]] == names
    assert all(name in result.content for name in names)
    assert extract_tool_generated_paths(tool.name, request, result, str(tmp_path)) == tuple(
        str(tmp_path / name) for name in names
    )
    noop = await tool.invoke({"patch": patch(update("a.txt", "old", "old"))})
    assert noop.success and not noop.raw_output["write_verified"]
    assert not list((tmp_path / "trash").rglob("a.txt"))


@pytest.mark.parametrize("body,code", [
    ("*** Add File: x\n+foo", "INVALID_PATCH"),
    ("*** Delete File: a.txt", "INVALID_PATCH"),
    ("*** Update File: a.txt\n*** Move to: other", "INVALID_PATCH"),
    ("*** Update File: a.txt\n@@\n+insert", "INVALID_PATCH"),
    ("*** Update File: a.txt\n@@\n-old\nbad", "INVALID_PATCH"),
    (update("a.txt") + "\n@@\n-new\n+next", "NO_MATCH"),
    (update("a.txt") + "\n" + update("a.txt"), "OVERLAPPING_HUNKS"),
    (update("a.txt", new="[Full tool-call argument omitted from model history]"), "INVALID_PATCH"),
    (update("a.txt", new="domToPptx.exportToPptx()"), "UNSAFE_CHANGE"),
])
async def test_invalid_batch_does_not_start_writing(tool, tmp_path, body, code):
    result = await tool.invoke({"patch": patch(body)})
    assert not result.success and result.raw_output["code"] == code, result
    assert (tmp_path / "a.txt").read_text() == "old\n"
    assert not (tmp_path / "trash").exists()


@pytest.mark.parametrize("header,suffix", [("@@ second", ""), ("@@", "\n*** End of File")])
def test_repeated_line_needs_context_or_eof(header, suffix):
    original = "first\nsame\nsecond\nsame"
    with pytest.raises(PatchError, match="Multiple"):
        apply_hunks(original, parse_patch(patch(update("a", "same", "x")))["a"])
    body = f"*** Update File: a\n{header}\n-same\n+x{suffix}"
    assert apply_hunks(original, parse_patch(patch(body))["a"]) == "first\nsame\nsecond\nx"


def test_fenced_unified_header_blank_line_and_trailing_spaces():
    body = "*** Update File: a\n@@ -1,3 +1,3 @@\n first\n\n-last\n+changed"
    hunks = parse_patch("```diff\n" + patch(body) + "\n```")["a"]
    assert apply_hunks("first  \r\n\r\nlast\t\r\n", hunks) == "first  \r\n\r\nchanged\r\n"
    with pytest.raises(PatchError, match="substring"):
        apply_hunks(" first\n\nlast", hunks)
    with pytest.raises(PatchError):
        parse_patch(patch(body)[:-5])


def test_change_cannot_delete_context_another_hunk_depends_on():
    body = "*** Update File: a\n@@\n-first\n+x\n@@\n first\n-last\n+y"
    with pytest.raises(PatchError, match="Overlapping"):
        apply_hunks("first\nlast", parse_patch(patch(body))["a"])


@pytest.mark.parametrize("old", ["<div>", "Send", "</div>", "header\n<div>Send"])
async def test_partial_lines_suggest_edit_without_applying_any_file(tool, tmp_path, old):
    path = tmp_path / "b.txt"
    original = b"header\r\n<div>Send</div>\r\n"
    path.write_bytes(original)
    body = update("a.txt") + "\n" + update(path.name, old.replace("\n", "\n-"), "Submit")
    result = await tool.invoke({"patch": patch(body)})
    assert not result.success and result.raw_output["code"] == "NO_MATCH"
    assert "b.txt hunk 1" in result.error and "No changes made" in result.error
    assert "substring" in result.error and "edit_file" in result.error
    assert "complete lines" in result.error
    assert (tmp_path / "a.txt").read_text() == "old\n"
    assert path.read_bytes() == original
    assert not (tmp_path / "trash").exists()


@pytest.mark.parametrize("header,suffix", [("@@ second", ""), ("@@", "\n*** End of File")])
def test_partial_text_outside_patch_search_range_does_not_suggest_edit(header, suffix):
    body = f"*** Update File: a\n{header}\n-old\n+new{suffix}"
    with pytest.raises(PatchError) as failure:
        apply_hunks("prefix old\nsecond\nother", parse_patch(patch(body))["a"])
    assert failure.value.code == "NO_MATCH"
    assert "read_file" in str(failure.value) and "edit_file" not in str(failure.value)


async def test_second_mismatch_leaves_first_untouched_and_retry_succeeds(tool, tmp_path):
    args = batch("a.txt", "b.txt")
    (tmp_path / "b.txt").write_text("other")
    failed = await tool.invoke(args)
    assert not failed.success and failed.raw_output["files_changed"] == 0
    assert "b.txt" in failed.error and "hunk 1" in failed.error
    assert "read_file" in failed.error and "edit_file" not in failed.error
    assert not (tmp_path / "trash").exists()
    assert (tmp_path / "a.txt").read_text() == "old\n"
    retry = patch(update("a.txt") + "\n" + update("b.txt", "other"))
    assert (await tool.invoke({"patch": retry})).success


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "binary", "outside", "builtin", "fifo"])
async def test_unsafe_second_target_blocks_the_batch(tool, tmp_path, kind):
    other = tmp_path / "other"
    if kind == "symlink":
        other.symlink_to(tmp_path / "b.txt")
    elif kind == "hardlink":
        os.link(tmp_path / "b.txt", other)
    elif kind == "binary":
        other.write_bytes(b"old\n\x00")
    elif kind == "outside":
        other = tmp_path / ".." / "outside"
    elif kind == "builtin":
        other.mkdir()
        tool._builtin_skills_dir = other
        other = other / "SKILL.md"
        other.write_text("old")
    elif hasattr(os, "mkfifo"):
        os.mkfifo(other)
    else:
        pytest.skip("No FIFO support")
    result = await tool.invoke(batch("a.txt", str(other)))
    assert not result.success
    assert (tmp_path / "a.txt").read_text() == "old\n"
    assert not (tmp_path / "trash").exists()


async def test_child_checks_write_scope_for_every_patch_target(tool, tmp_path):
    spec = SimpleNamespace(constraints=SimpleNamespace(write_scope=("a.txt",)))
    scoped = SubAgentTool._apply_write_scopes(
        SimpleNamespace(_workspace_dir=str(tmp_path)), {"apply_patch": tool}, spec,
    )
    child = scoped["apply_patch"]
    denied = await child.invoke(batch("a.txt", "b.txt"))
    assert not denied.success and "WRITE_SCOPE_VIOLATION" in denied.error
    assert (tmp_path / "a.txt").read_text() == "old\n"
    assert (tmp_path / "b.txt").read_text() == "old\n"
    assert (await child.invoke(batch("a.txt"))).success
    assert (tmp_path / "a.txt").read_text() == "new\n"


async def test_next_patch_matches_current_lines_after_external_edit(tool, tmp_path):
    assert (await tool.invoke(batch("a.txt"))).success
    path = tmp_path / "a.txt"
    path.write_text("new\nuser addition\n")
    result = await tool.invoke({"patch": patch(update("a.txt", "new", "final"))})
    assert result.success and result.raw_output["write_verified"] is True
    assert path.read_text() == "final\nuser addition\n"


def selected_reader(tool, tmp_path, full):
    grants = GrantStore()
    target = tmp_path / "a.txt"
    grants.replace_attachment_files([str(target)])
    if not full:
        tool._perm = PermissionEngine(
            CapabilityPolicy(filesystem_scope="session_workspace", session_workspace_root=str(tmp_path)),
            tmp_path, grant_store=grants,
        )
    reader = ReadTool(str(tmp_path), permission_engine=tool._perm)
    tool._attachment_versions = reader._attachment_versions = grants.attachment_versions
    return reader, grants


async def test_batch_rejects_two_selected_names_of_one_file_without_locking_twice(tool, tmp_path):
    target = tmp_path / "a.txt"
    alias = tmp_path / "alias.txt"
    alias.hardlink_to(target)
    reader, grants = selected_reader(tool, tmp_path, full=False)
    grants.replace_attachment_files([str(target), str(alias)])
    for path in (target, alias):
        assert (await reader.invoke({"path": path.name})).success
    result = await asyncio.wait_for(tool.invoke(batch(alias.name, target.name)), timeout=3)
    assert not result.success and result.raw_output["code"] == "DUPLICATE_TARGET"
    assert target.samefile(alias) and target.read_text() == "old\n"


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("shared", [False, True])
async def test_selected_original_requires_read_and_tracks_replaced_inode(tool, tmp_path, full, shared):
    target = tmp_path / "a.txt"
    alias = tmp_path / "alias.txt"
    if shared:
        alias.hardlink_to(target)
    reader, grants = selected_reader(tool, tmp_path, full)
    denied = await tool.invoke(batch("a.txt"))
    assert not denied.success and "ATTACHMENT_READ_REQUIRED" in denied.error
    assert (await reader.invoke({"path": "a.txt"})).success
    target.write_text("old\nuser change")
    denied = await tool.invoke(batch("a.txt"))
    assert not denied.success and "ATTACHMENT_EXTERNAL_CHANGED" in denied.error
    assert (await reader.invoke({"path": "a.txt"})).success
    assert (await tool.invoke(batch("a.txt"))).success
    assert grants.attachment_versions.check_write(target) is None
    if shared:
        assert not target.samefile(alias)
        assert alias.read_text() == "old\nuser change"
        assert alias.stat().st_nlink == 1
        assert not list(tmp_path.glob(".box-patch-*"))


@pytest.mark.parametrize("full", [False, True])
@pytest.mark.parametrize("external", [None, "target", "alias", "missing_link"])
async def test_failed_batch_restores_selected_hardlink(tool, tmp_path, monkeypatch, full, external):
    first, second = tmp_path / "a.txt", tmp_path / "b.txt"
    alias = tmp_path / "alias.txt"
    alias.hardlink_to(first)
    reader, grants = selected_reader(tool, tmp_path, full)
    assert (await reader.invoke({"path": first.name})).success
    replace = patch_module.replace_preserving_access

    def fail(draft, target):
        if target == second:
            assert first.read_text() == "new\n" and alias.read_text() == "old\n"
            if external == "missing_link":
                next(tmp_path.glob(".box-patch-*.link")).unlink()
            elif external:
                (alias if external == "alias" else first).write_text("user edit")
            raise OSError("disk failure")
        replace(draft, target)

    monkeypatch.setattr(patch_module, "replace_preserving_access", fail)
    result = await tool.invoke(batch(first.name, second.name))
    assert not result.success and "disk failure" in result.error
    assert second.read_text() == "old\n"
    assert not list(tmp_path.glob(".box-patch-*"))
    if external:
        if external == "missing_link":
            assert result.raw_output["rollback"] == {str(first): "rollback_failed"}
        else:
            assert (alias if external == "alias" else first).read_text() == "user edit"
            assert result.raw_output["rollback"] == {str(first): "skipped_external_change"}
        assert "hard-link" in result.error
        assert result.raw_output["files_changed"] is None
        assert result.raw_output["needs_review"] == [str(first)]
    else:
        assert first.read_text() == "old\n"
        assert first.samefile(alias) and first.stat().st_nlink == 2
        assert grants.attachment_versions.check_write(first) is None
        assert result.raw_output["rollback"] == {str(first): "rolled_back"}
        assert result.raw_output["files_changed"] == 0
        assert not result.raw_output["needs_review"]


@pytest.mark.parametrize("external", [False, True])
async def test_second_write_failure_rolls_back_only_our_bytes(tool, tmp_path, monkeypatch, external):
    first, second = tmp_path / "a.txt", tmp_path / "b.txt"
    replace = patch_module.replace_preserving_access

    def fail(draft, target):
        if target == second:
            assert first.read_text() == "new\n"
            if external:
                first.write_text("user edit")
            raise OSError("disk failure")
        replace(draft, target)

    monkeypatch.setattr(patch_module, "replace_preserving_access", fail)
    result = await tool.invoke(batch(first.name, second.name))
    assert not result.success and "disk failure" in result.error
    assert result.raw_output["rollback"][str(first)] == ("skipped_external_change" if external else "rolled_back")
    # Recovery guidance rides on the error instead of every system prompt.
    assert ("Read the needs_review files again" in result.error) is external
    assert first.read_text() == ("user edit" if external else "old\n")
    assert second.read_text() == "old\n"
    assert not list(tmp_path.glob(".box-patch-*"))


@pytest.mark.parametrize("shared", [False, True])
async def test_task_cancellation_during_replace_restores_before_releasing_lock(tool, tmp_path, monkeypatch, shared):
    entered, release = threading.Event(), threading.Event()
    replace = patch_module.replace_preserving_access
    first = tmp_path / "a.txt"
    alias = tmp_path / "alias.txt"
    if shared:
        alias.hardlink_to(first)
        reader, _ = selected_reader(tool, tmp_path, full=False)
        assert (await reader.invoke({"path": first.name})).success

    def pause(draft, target):
        replace(draft, target)
        if not entered.is_set():
            entered.set()
            assert release.wait(5)

    monkeypatch.setattr(patch_module, "replace_preserving_access", pause)
    task = asyncio.create_task(tool.invoke(batch("a.txt", "b.txt")))
    assert await asyncio.to_thread(entered.wait, 3)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    async with destination_lock(first):
        assert first.read_text() == "old\n"
        if shared:
            assert first.samefile(alias) and first.stat().st_nlink == 2
    assert (tmp_path / "b.txt").read_text() == "old\n"
    assert not list(tmp_path.glob(".box-patch-*"))


@pytest.mark.parametrize("scoped", [False, True], ids=["direct", "child"])
@pytest.mark.parametrize("outcome", ["rolled_back", "rollback_failed", "skipped_external_change", "unconfirmed"])
async def test_cancelled_batch_reports_recovery_through_scheduler(tool, tmp_path, monkeypatch, scoped, outcome):
    first, second = tmp_path / "a.txt", tmp_path / "b.txt"
    if scoped:
        tool = _WriteScopedTool(tool, str(tmp_path), (first.name, second.name))
    control = RunControl()
    delayed = outcome == "unconfirmed"
    engine = ToolEngine(
        tools={tool.name: tool}, is_cancelled=lambda: control.cancelled, run_control=control,
        activity_interval_seconds=15, event_poll_interval_seconds=0.01,
        cancel_grace_seconds=0.05 if delayed else 2, max_parallel_tools=1,
        batch_timeout_seconds=None, web_search_concurrency=1, web_search_tool_name="web_search",
    )
    entered, release = threading.Event(), threading.Event()
    replace = patch_module.replace_preserving_access

    def pause_after_publish(draft, target):
        if entered.is_set() and target == first and outcome == "rollback_failed":
            raise OSError("cannot restore a.txt")
        replace(draft, target)
        if not entered.is_set() and target == (first if delayed else second):
            entered.set()
            assert release.wait(5)

    monkeypatch.setattr(patch_module, "replace_preserving_access", pause_after_publish)
    request = ToolInvocationRequest("patch", tool.name, batch(first.name, second.name))

    async def run():
        records = [record async for record in engine.invoke_serial(request)]
        return records[-1].result

    runner = asyncio.create_task(run())
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        if outcome == "skipped_external_change":
            first.write_text("user edit")
        control.request_cancel()
        if not delayed:
            release.set()
        result = await asyncio.wait_for(runner, 3)
        assert not result.success and "cancelled" in result.error
        if delayed:
            assert control.has_pending_cleanup
    finally:
        release.set()
        await runner
        assert await control.wait_cleanup(timeout=2)

    # A result already delivered at the grace deadline must not change during late cleanup.
    states = {str(first): outcome}
    if not delayed:
        states[str(second)] = "rolled_back"
    assert result.raw_output["rollback"] == states
    assert result.raw_output["needs_review"] == ([] if outcome == "rolled_back" else [str(first)])
    assert result.raw_output["files_changed"] == (0 if outcome == "rolled_back" else None)
    assert result.raw_output["write_verified"] is False
    assert not result.raw_output.get("file_changes")
    assert first.read_text() == {"rollback_failed": "new\n", "skipped_external_change": "user edit"}.get(outcome, "old\n")
    assert second.read_text() == "old\n"


async def test_cancellation_during_hardlink_cleanup_reports_committed_files(tool, tmp_path, monkeypatch):
    first, second = tmp_path / "a.txt", tmp_path / "b.txt"
    alias = tmp_path / "alias.txt"
    alias.hardlink_to(first)
    reader, _ = selected_reader(tool, tmp_path, full=False)
    assert (await reader.invoke({"path": first.name})).success
    control = RunControl()
    engine = ToolEngine(
        tools={tool.name: tool}, is_cancelled=lambda: control.cancelled, run_control=control,
        activity_interval_seconds=15, event_poll_interval_seconds=0.01,
        cancel_grace_seconds=0.05, max_parallel_tools=1,
        batch_timeout_seconds=None, web_search_concurrency=1, web_search_tool_name="web_search",
    )
    entered, release = threading.Event(), threading.Event()
    cleanup = patch_module._release_links

    def pause(links):
        entered.set()
        assert release.wait(5)
        return cleanup(links)

    monkeypatch.setattr(patch_module, "_release_links", pause)
    request = ToolInvocationRequest("patch", tool.name, batch(first.name, second.name))

    async def run():
        records = [record async for record in engine.invoke_serial(request)]
        return records[-1].result

    runner = asyncio.create_task(run())
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        control.request_cancel()
        result = await asyncio.wait_for(runner, 3)
        assert not result.success and "cancelled" in result.error
        assert result.raw_output["write_verified"] is True
        assert result.raw_output["files_changed"] == len(result.raw_output["file_changes"]) == 2
    finally:
        release.set()
        assert await control.wait_cleanup(timeout=2)
    assert first.read_text() == second.read_text() == "new\n"
    assert alias.read_text() == "old\n" and alias.stat().st_nlink == 1
    assert not list(tmp_path.glob(".box-patch-*"))


async def test_cooperative_cancel_and_reversed_batches_release_locks(tool, tmp_path):
    first = tmp_path / "a.txt"
    with bind_tool_cancellation(lambda: first.read_text() == "new\n"):
        result = await tool.invoke(batch("a.txt", "b.txt"))
    assert result.raw_output["code"] == "TOOL_EXECUTION_CANCELLED"
    assert first.read_text() == "old\n"
    results = await asyncio.wait_for(asyncio.gather(
        tool.invoke(batch("a.txt", "b.txt")), tool.invoke(batch("b.txt", "a.txt")),
    ), timeout=5)
    assert sum(r.success for r in results) == 1
    assert "NO_MATCH" in next(r.error for r in results if not r.success)


async def test_permission_request_for_second_file_returns_before_locking(tool, tmp_path):
    request = {"path": str(tmp_path / "b.txt")}

    def check(*, capability, resource, tool_name):
        return SimpleNamespace(allowed=resource != request, reason="Approval needed", permission_request=request)

    tool._perm = SimpleNamespace(check=check)
    async with destination_lock(tmp_path / "a.txt"):
        result = await asyncio.wait_for(tool.invoke(batch("a.txt", "b.txt")), timeout=2)
    assert not result.success and result.permission_request == request
    assert (tmp_path / "a.txt").read_text() == "old\n"


async def test_prepared_file_modified_by_user_is_not_replaced(tool, tmp_path, monkeypatch):
    target = tmp_path / "b.txt"
    replace = patch_module.replace_preserving_access

    def change_next(draft, path):
        replace(draft, path)
        if path.name == "a.txt":
            target.write_text("user change")

    monkeypatch.setattr(patch_module, "replace_preserving_access", change_next)
    result = await tool.invoke(batch("a.txt", "b.txt"))
    assert not result.success and result.raw_output["code"] == "FILE_CHANGED"
    assert (tmp_path / "a.txt").read_text() == "old\n"
    assert target.read_text() == "user change"


async def test_failed_restore_marks_only_uncertain_files_for_inspection(tool, tmp_path, monkeypatch):
    first = tmp_path / "a.txt"
    replace = patch_module.replace_preserving_access

    def fail_after_first(draft, target):
        if target == first and draft.read_bytes() == b"new\n":
            replace(draft, target)
        else:
            raise OSError("disk failure")

    monkeypatch.setattr(patch_module, "replace_preserving_access", fail_after_first)
    result = await tool.invoke(batch("a.txt", "b.txt"))
    assert not result.success and result.raw_output["needs_review"] == [str(first)]
    assert "rollback_failed" in result.error
    assert "Read the needs_review files again before retrying" in result.error
    assert first.read_text() == "new\n"
    assert (tmp_path / "b.txt").read_text() == "old\n"
    assert not list(tmp_path.glob(".box-patch-*"))


@pytest.mark.parametrize("body", [
    "*** Update File: a\n@@\n one\n+middle\n two",
    "*** Update File: a\n@@\n one\n-old\n+middle\n two",
    "*** Update File: a\n@@\n one\n-old\n+middle\n@@\n two\n-extra",
])
def test_insert_replace_and_delete_preserve_final_newline_policy(body):
    original = "one\r\ntwo"
    if "-old" in body:
        original = original.replace("two", "old\r\ntwo")
    if "-extra" in body:
        original += "\r\nextra"
    assert apply_hunks(original, parse_patch(patch(body))["a"]) == "one\r\nmiddle\r\ntwo"


async def test_patch_size_limit_is_checked_before_any_write(tool, tmp_path):
    result = await tool.invoke({"patch": patch(update("a.txt", new="x" * 24_000))})
    assert not result.success and "maxLength" in str(result.raw_output)
    assert (tmp_path / "a.txt").read_text() == "old\n"


async def test_batch_input_limit_counts_unchanged_files_before_writing(tool, tmp_path, monkeypatch):
    request = {"patch": patch(update("a.txt", "old", "old") + "\n" + update("b.txt"))}
    monkeypatch.setattr(patch_module, "MAX_BATCH_INPUT_BYTES", 7)
    result = await tool.invoke(request)
    assert not result.success and result.raw_output["code"] == "PATCH_TOO_LARGE"
    assert (tmp_path / "b.txt").read_text() == "old\n"
    assert not (tmp_path / "trash").exists()
    monkeypatch.setattr(patch_module, "MAX_BATCH_INPUT_BYTES", 8)
    assert (await tool.invoke(request)).success
    assert (tmp_path / "b.txt").read_text() == "new\n"


async def test_patch_registers_each_changed_path_once_and_only_reviews_deliverables(tool, tmp_path, monkeypatch):
    report = tmp_path / "report.md"
    report.write_text("old\n")
    request = batch(report.name, "a.txt")
    result = await tool.invoke(request)
    assert result.success, result.error
    budget = ToolBudgetState({}, None, None, 3)
    register = Mock(wraps=budget.record_generated_path)
    monkeypatch.setattr(budget, "record_generated_path", register)
    budget.observe_completed_call(tool.name, request, result, workspace_dir=str(tmp_path))
    assert budget.generated_paths == {str(report), str(tmp_path / "a.txt")}
    assert register.call_count == 2
    assert budget.deliverable_verified_since_write == {str(report): False}


async def test_checkpoints_and_delivery_review_cover_both_outputs(tool, tmp_path):
    checkpoint = tmp_path / "checkpoint"
    checkpoint.mkdir()
    names = ["index.html", "style.css"]
    for name in names:
        (tmp_path / name).write_text("old")
    token = set_change_checkpoint(ChangeCheckpointTarget(checkpoint, tmp_path))
    try:
        request = batch(*names)
        result = await tool.invoke(request)
        assert result.success, result.error
    finally:
        reset_change_checkpoint(token)
    budget = ToolBudgetState({}, None, None, 3)
    budget.observe_completed_call(tool.name, request, result, workspace_dir=str(tmp_path))
    for name in names:
        assert (checkpoint / "before" / name).read_text() == "old"
        assert budget.deliverable_verified_since_write[str(tmp_path / name)] is False


@pytest.fixture
def waiting_for_lock(monkeypatch):
    waiting = asyncio.Event()

    @asynccontextmanager
    async def wait_for_destination(path):
        waiting.set()
        async with destination_lock(path):
            yield

    monkeypatch.setattr(patch_module, "destination_lock", wait_for_destination)
    return waiting


@pytest.mark.parametrize("current", ["old", "changed"])
async def test_batch_uses_current_file_identities_after_lock_wait(tool, tmp_path, waiting_for_lock, current):
    first, second = tmp_path / "a.txt", tmp_path / "b.txt"
    replacement = tmp_path / "replacement"
    replacement.write_text(current + "\n")
    async with destination_lock(first), destination_lock(second):
        task = asyncio.create_task(tool.invoke(batch("b.txt", "a.txt")))
        await asyncio.wait_for(waiting_for_lock.wait(), timeout=2)
        # Give B the former identity of A without relying on filesystem inode reuse.
        first.replace(second)
        replacement.replace(first)
    result = await asyncio.wait_for(task, timeout=3)
    if current == "old":
        assert result.success, result.error
        assert first.read_text() == second.read_text() == "new\n"
    else:
        assert not result.success and result.raw_output["code"] == "NO_MATCH"
        assert first.read_text() == "changed\n"
        assert second.read_text() == "old\n"


async def test_revalidate_symlink_after_waiting_for_lock(tool, tmp_path, waiting_for_lock):
    path = tmp_path / "a.txt"
    async with destination_lock(path):
        task = asyncio.create_task(tool.invoke(batch("a.txt")))
        await asyncio.wait_for(waiting_for_lock.wait(), timeout=2)
        path.rename(tmp_path / "original")
        path.symlink_to(tmp_path / "b.txt")
    result = await asyncio.wait_for(task, timeout=3)
    assert not result.success and result.raw_output["code"] == "UNSAFE_PATH"
    assert path.is_symlink() and path.read_text() == "old\n"


@pytest.mark.parametrize("use_edit", [False, True])
async def test_case_alias_waits_for_the_actual_destination(tool, tmp_path, use_edit):
    folder = tmp_path / "Reports"
    folder.mkdir()
    path = folder / "Item.md"
    path.write_text("A\nold\n")
    alias = tmp_path / "reports" / "ITEM.md"
    if not alias.exists() or not alias.samefile(path):
        pytest.skip("Requires a case-insensitive filesystem")
    if use_edit:
        call = EditTool(str(tmp_path)).invoke(dict(path=str(alias), old_str="old", new_str="new"))
    else:
        call = tool.invoke(batch(str(alias)))
    async with destination_lock(path):
        task = asyncio.create_task(call)
        done, _ = await asyncio.wait([task], timeout=0.25)
        path.write_text("B\nold\n")
    result = await asyncio.wait_for(task, timeout=3)
    assert not done
    assert result.success, result.error
    assert path.read_text() == "B\nnew\n"


async def test_case_variants_share_a_lock_only_when_they_name_the_same_file(tool, tmp_path):
    first, second = tmp_path / "a.txt", tmp_path / "A.txt"
    if not second.exists():
        second.write_text("old\n")
    same = first.samefile(second)
    result = await asyncio.wait_for(tool.invoke(batch(first.name, second.name)), timeout=3)
    if same:
        assert not result.success and result.raw_output["code"] == "DUPLICATE_TARGET"
        assert first.read_text() == "old\n"
    else:
        assert result.success and first.read_text() == second.read_text() == "new\n"


async def test_case_only_rename_during_lock_wait_does_not_use_stale_lock(tool, tmp_path, waiting_for_lock):
    first, alias = tmp_path / "a.txt", tmp_path / "A.txt"
    if not alias.exists() or not alias.samefile(first):
        pytest.skip("Requires a case-insensitive filesystem")
    async with destination_lock(first):
        task = asyncio.create_task(tool.invoke(batch(first.name)))
        await asyncio.wait_for(waiting_for_lock.wait(), timeout=2)
        first.rename(alias)
    result = await asyncio.wait_for(task, timeout=3)
    assert not result.success and result.raw_output["code"] == "FILE_CHANGED"
    assert alias.read_text() == "old\n"


async def test_lock_timeout_reports_target_and_releases_earlier_locks(tool, tmp_path, monkeypatch):
    @asynccontextmanager
    async def timeout_on_second(path):
        if path.name == "b.txt":
            raise asyncio.TimeoutError()
        async with destination_lock(path):
            yield

    monkeypatch.setattr(patch_module, "destination_lock", timeout_on_second)
    result = await tool.invoke(batch("a.txt", "b.txt"))
    assert not result.success and "Timed out waiting for a file lock" in result.error
    assert result.raw_output["code"] == "LOCK_TIMEOUT"
    assert result.raw_output["path"] == str(tmp_path / "b.txt")
    assert result.raw_output["files_changed"] == 0
    assert (tmp_path / "a.txt").read_text() == "old\n"
    assert (await asyncio.wait_for(tool.invoke(batch("a.txt")), timeout=2)).success


@pytest.mark.parametrize("before,body,after", [
    (b"A\n\nB", "-B", b"A\n\n"),
    (b"A", " A\n+", b"A\n\n"),
    (b"A\r\n\r\nB", "-B", b"A\r\n\r\n"),
    (b"A\r\nB", "-B\n+", b"A\r\n\r\n"),
    (b"A\nB", "-B", b"A"),
])
async def test_patch_preserves_empty_rows_at_eof(tool, tmp_path, before, body, after):
    path = tmp_path / "a.txt"
    path.write_bytes(before)
    result = await tool.invoke({"patch": patch("*** Update File: a.txt\n@@\n" + body)})
    assert result.success and result.raw_output["write_verified"]
    assert path.read_bytes() == after


async def test_patch_rejects_coalescing_cr_and_lf_before_any_write(tool, tmp_path):
    path = tmp_path / "b.txt"
    before = b"A\rB\n\nC\n"
    path.write_bytes(before)
    result = await tool.invoke({"patch": patch(update("a.txt") + "\n*** Update File: b.txt\n@@\n-B")})
    assert not result.success and "line ending" in result.error
    assert path.read_bytes() == before
    assert (tmp_path / "a.txt").read_text() == "old\n"


@pytest.mark.parametrize("restore", [True, False])
async def test_failed_patch_invalidates_only_unrestored_deliverables(tool, tmp_path, monkeypatch, restore):
    html = tmp_path / "report.html"
    html.write_text("v1\n")
    state = ToolBudgetState({}, None, None, 3)
    initial = {"patch": patch(update(html.name, "v1", "v2"))}
    state.observe_completed_call(tool.name, initial, await tool.invoke(initial), workspace_dir=str(tmp_path))
    state.observe_completed_call("bash", {"command": "playwright screenshot report.html report.png"},
                                 ToolResult(success=True), workspace_dir=str(tmp_path))
    assert state.deliverable_verified_since_write[str(html)]
    replace = patch_module.replace_preserving_access

    def fail(draft, target):
        if target != html or (not restore and draft.read_bytes() == b"v2\n"):
            raise OSError("disk failure")
        replace(draft, target)

    monkeypatch.setattr(patch_module, "replace_preserving_access", fail)
    request = {"patch": patch(update(html.name, "v2", "v3") + "\n" + update("a.txt"))}
    result = await tool.invoke(request)
    assert not result.success and html.read_text().strip() == ("v2" if restore else "v3")
    state.observe_completed_call(tool.name, request, result, workspace_dir=str(tmp_path))
    assert state.deliverable_verified_since_write == {str(html): restore}


@pytest.mark.parametrize("malformed", [False, True])
async def test_patch_receipts_preserve_literal_tilde_and_skip_invalid_paths(tool, tmp_path, malformed):
    path = tmp_path / "~backup.md"
    path.write_text("old\n")
    request = batch(str(path))
    result = await tool.invoke(request)
    assert result.success and path.read_text() == "new\n"
    if malformed:
        result.raw_output["file_changes"][:0] = [
            {"path": "../outside.html"}, {"path": "bad\0name"}, {"path": str(tmp_path / "other.html")},
        ]
    state = ToolBudgetState({}, None, None, 3)
    state.observe_completed_call(tool.name, request, result, workspace_dir=str(tmp_path))
    assert state.generated_paths == {str(path)}


def test_patch_guidance_is_capability_gated_and_brief():
    from box_agent.prompt_capabilities import render_apply_patch_guidance

    assert render_apply_patch_guidance(None) == ""
    assert render_apply_patch_guidance({"edit_file"}) == ""
    guidance = render_apply_patch_guidance({"edit_file", "apply_patch"})
    assert "`apply_patch`" in guidance and "完整的原文行" in guidance
    # Format, preflight and rollback details belong to the tool schema and its errors.
    assert "回滚" not in guidance and len(guidance.encode()) < 300
