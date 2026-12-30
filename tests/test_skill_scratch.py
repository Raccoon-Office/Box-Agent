from __future__ import annotations

import asyncio
import os
import threading
import time
from pathlib import Path

import pytest

from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.tools import skill_scratch
from box_agent.tools.setup import add_workspace_tools
from box_agent.tools.skill_scratch import (
    SKILL_SCRATCH_DIR_NAME,
    SessionSkillScratch,
    SkillScratchUnavailable,
    cleanup_skill_scratch_dir,
    prepare_skill_scratch_dir,
)


@pytest.mark.parametrize(
    ("first_owner", "second_owner"),
    [(None, None), (None, "acp-session"), ("acp-session", None)],
)
@pytest.mark.asyncio
async def test_workspace_tool_cleanup_preserves_other_sessions_scratch(
    tmp_path: Path, first_owner: str | None, second_owner: str | None
) -> None:
    config = Config(
        llm=LLMConfig(api_key="test-key"),
        agent=AgentConfig(workspace_dir=str(tmp_path)),
        tools=ToolsConfig(enable_sub_agent=False),
    )
    first_tools = []
    first = add_workspace_tools(
        first_tools, config, tmp_path, process_owner_id=first_owner
    )
    second = add_workspace_tools(
        [], config, tmp_path, process_owner_id=second_owner
    )
    assert not (tmp_path / SKILL_SCRATCH_DIR_NAME).exists()
    assert cleanup_skill_scratch_dir(first) == []
    assert not (tmp_path / SKILL_SCRATCH_DIR_NAME).exists()
    first_file = (await first.ensure()) / "first-session.txt"
    first_file.write_text("remove", encoding="utf-8")
    second_file = (await second.ensure()) / "second-session.txt"
    second_file.write_text("keep", encoding="utf-8")

    cleanup_skill_scratch_dir(first)

    assert not first_file.exists()
    assert second_file.read_text(encoding="utf-8") == "keep"
    bash_tool = next(tool for tool in first_tools if tool.name == "bash")
    assert Path(bash_tool.workspace_dir) == tmp_path.resolve()


@pytest.mark.asyncio
async def test_expiry_only_reclaims_idle_session_scratch(tmp_path, monkeypatch):
    from box_agent.session_log import SessionLog

    root = tmp_path / "custom-session-storage"
    current = SessionLog.create(root, session_id="active", cwd=tmp_path)
    idle = SessionLog.create(root, session_id="idle", cwd=tmp_path)
    recent = SessionLog.create(root, session_id="recent", cwd=tmp_path)
    idle.close()
    recent.close()
    now = time.time()
    old = now - 8 * 86400
    cutoff = now - skill_scratch._RETENTION_SECONDS
    try:
        active_path = await SessionSkillScratch(tmp_path, session_dir=current.path.parent).ensure()
        idle_path = await SessionSkillScratch(tmp_path, session_dir=idle.path.parent).ensure()
        recent_path = await SessionSkillScratch(tmp_path, session_dir=recent.path.parent).ensure()
        untouched = idle.path.parent / "other"
        untouched.mkdir()
        for path in (active_path, idle_path, recent_path, untouched):
            (path / "chart.png").write_bytes(b"chart")
        for path in (active_path, idle_path, current.path, recent.path, untouched):
            os.utime(path, (old, old))
        assert idle_path == idle.path.parent / "scratch"
        skill_scratch._expire_scratch(root, cutoff, time.monotonic() + 5)
        assert idle_path.exists()  # A recent conversation can reuse an older file.
        os.utime(idle.path, (old, old))
        skill_scratch._expire_scratch(root, cutoff, time.monotonic() - 1)
        assert idle_path.exists()  # Expired scan budget.
        skill_scratch._expire_scratch(root, cutoff, time.monotonic() + 5)
        assert not idle_path.exists()
        assert idle.path.exists()
        for path in (active_path, recent_path, untouched):
            assert (path / "chart.png").read_bytes() == b"chart"
    finally:
        current.close()


@pytest.mark.parametrize("recent_log,recent_retry", [(True, False), (False, True), (False, False)])
def test_expiry_retries_detached_tree_independently(tmp_path, recent_log, recent_retry):
    from box_agent.session_log import SessionLog

    log = SessionLog.create(tmp_path, session_id="retry", cwd=tmp_path)
    log.close()
    current = log.path.parent / "scratch"
    expired = log.path.parent / ".scratch-expired"
    current.mkdir()
    expired.mkdir()
    (expired / "busy.txt").touch()
    old = time.time() - 8 * 86400
    os.utime(current, (old, old))
    if not recent_retry:
        os.utime(expired, (old, old))
    if not recent_log:
        os.utime(log.path, (old, old))
    skill_scratch._expire_scratch(tmp_path, time.time() - 7 * 86400, time.monotonic() + 5)
    assert not expired.exists()
    assert current.exists() == recent_log
    assert log.path.exists()


def test_expiry_worker_start_failure_cancels_timeout(tmp_path, monkeypatch):
    from unittest.mock import Mock

    timer = Mock()
    worker = Mock()
    worker.start.side_effect = RuntimeError("no thread")
    monkeypatch.setattr(skill_scratch.threading, "Timer", lambda *a, **kw: timer)
    monkeypatch.setattr(skill_scratch.threading, "Thread", lambda **kw: worker)
    skill_scratch.schedule_scratch_expiry(tmp_path)
    timer.cancel.assert_called_once()
    assert not skill_scratch._sweep_lock.locked()


@pytest.mark.asyncio
async def test_expiry_releases_session_before_slow_or_failed_removal(tmp_path, monkeypatch, caplog):
    from box_agent.session_log import SessionLog

    root = tmp_path / "sessions"
    idle = SessionLog.create(root, session_id="idle", cwd=tmp_path)
    scratch = SessionSkillScratch(tmp_path, session_dir=idle.path.parent)
    path = await scratch.ensure()
    idle.close()
    old = time.time() - 8 * 86400
    for target in (path, idle.path):
        os.utime(target, (old, old))
    entered, release = threading.Event(), threading.Event()

    def stuck(target):
        entered.set()
        release.wait(5)
        raise PermissionError("file in use")

    monkeypatch.setattr(skill_scratch.shutil, "rmtree", stuck)
    monkeypatch.setattr(skill_scratch, "_SWEEP_TIMEOUT_SECONDS", 0.1)
    try:
        skill_scratch.schedule_scratch_expiry(root)
        assert await asyncio.to_thread(entered.wait, 2)
        reopened = SessionLog.open(root, session_id="idle", cwd=tmp_path)
        try:
            fresh = await asyncio.wait_for(SessionSkillScratch(tmp_path, session_dir=path.parent).ensure(), 2)
            (fresh / "new.txt").touch()
            await asyncio.sleep(0.15)
            assert "skill_scratch/sweep_timeout" in caplog.text
        finally:
            reopened.close()
    finally:
        release.set()
        for _ in range(100):
            if not skill_scratch._sweep_lock.locked():
                break
            await asyncio.sleep(0.01)
    assert "skill_scratch/expiry_failed" in caplog.text
    assert (path / "new.txt").exists()


@pytest.mark.asyncio
async def test_close_only_cleans_anonymous_scratch_and_isolates_failures(tmp_path, monkeypatch, caplog):
    logged = SessionSkillScratch(tmp_path, session_dir=tmp_path)
    preview = (await logged.ensure()) / "preview"
    preview.touch()
    await skill_scratch.close_skill_scratch_dir(logged)
    assert preview.exists()
    anonymous = SessionSkillScratch(tmp_path)
    path = await anonymous.ensure()
    (path / "chart").touch()
    await skill_scratch.close_skill_scratch_dir(anonymous)
    assert not path.exists()
    denied = SessionSkillScratch(tmp_path)
    await denied.ensure()

    def refuse(*args):
        raise PermissionError("locked")

    monkeypatch.setattr(skill_scratch, "_clean_prepared_scratch", refuse)
    await skill_scratch.close_skill_scratch_dir(denied)
    assert "skill_scratch/close_failed" in caplog.text


@pytest.mark.asyncio
async def test_external_scratch_access_belongs_to_one_session(tmp_path, monkeypatch):
    from box_agent.tools.permissions import CapabilityPolicy, FILESYSTEM_READ, FILESYSTEM_WRITE, PermissionEngine

    profile = tmp_path / "profile"
    monkeypatch.setenv("BOX_AGENT_HOME", str(profile))
    workspace = tmp_path / "project"
    workspace.mkdir()
    config = Config(llm=LLMConfig(api_key="test-key"), agent=AgentConfig(), tools=ToolsConfig(enable_sub_agent=False))
    engine = PermissionEngine(CapabilityPolicy(), workspace)
    tools = []
    root = profile / "sessions"
    mine, theirs = root / "mine", root / "theirs"
    mine.mkdir(parents=True)
    theirs.mkdir()
    first = add_workspace_tools(tools, config, workspace, allow_full_access=False,
                                permission_engine=engine, session_dir=mine)
    second = SessionSkillScratch(workspace, session_dir=theirs)
    assert first.path == mine / "scratch"
    assert not first.path.exists()
    path = await first.ensure()
    other = await second.ensure()
    assert not (workspace / SKILL_SCRATCH_DIR_NAME).exists()
    for tool in tools:
        if tool.name not in {"bash", "execute_code", "read_file", "write_file"}:
            continue
        def check(operation, candidate):
            return tool._perm.check(operation, {"path": str(candidate)}, tool.name)
        assert check(FILESYSTEM_WRITE, path / "chart.csv").allowed
        # Isolation restricts writes only.
        for candidate in (other / "data.csv", path / ".." / ".." / theirs.name / "scratch" / "data.csv",
                          profile / "recovered-sessions" / "theirs" / "scratch" / "data.csv", path.parent,
                          path.parent / "session.jsonl"):
            assert not check(FILESYSTEM_WRITE, candidate).allowed
        # Reads are never dead ends: this session's own log, scratch and
        # sibling files all stay readable (the agent must never be stuck).
        for candidate in (path / "chart.csv", path.parent / "session.jsonl",
                          path.parent / "tool-results" / "r.txt", other / "data.csv"):
            assert check(FILESYSTEM_READ, candidate).allowed, candidate
        assert not check(FILESYSTEM_WRITE, tmp_path / "unrelated").allowed


def test_scratch_permissions_resolve_storage_alias_but_never_trust_link_targets(tmp_path, monkeypatch):
    from box_agent.tools.permissions import CapabilityPolicy, FILESYSTEM_READ, FILESYSTEM_WRITE, PermissionEngine

    profile = tmp_path / "profile"
    mine = profile / "sessions" / "mine"
    mine.mkdir(parents=True)
    alias, external = tmp_path / "alias", tmp_path / "outside"
    external.mkdir()
    try:
        alias.symlink_to(profile, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks unavailable")
    monkeypatch.setenv("BOX_AGENT_HOME", str(profile))
    engine = PermissionEngine(CapabilityPolicy(), tmp_path / "project")
    planned = alias / "sessions" / "mine" / "scratch"
    actual = mine / "scratch"
    bound = engine.with_session_scratch(planned)
    for op in (FILESYSTEM_READ, FILESYSTEM_WRITE):
        for directory in (planned, actual):
            assert bound.check(op, {"path": str(directory / "a")}, "bash").allowed
    actual.mkdir()
    (actual / "link").symlink_to(external, target_is_directory=True)
    assert not bound.check(FILESYSTEM_WRITE, {"path": str(planned / "link" / "b")}, "bash").allowed
    # A pre-existing scratch link must not make its target a trusted directory.
    bad = alias / "sessions" / "other" / "scratch"
    bad.parent.mkdir()
    bad.symlink_to(external, target_is_directory=True)
    unsafe = engine.with_session_scratch(bad)
    for directory in (bad, external):
        assert not unsafe.check(FILESYSTEM_WRITE, {"path": str(directory / "c")}, "bash").allowed


@pytest.mark.asyncio
async def test_scratch_retries_after_a_failed_preparation(tmp_path, monkeypatch):
    scratch = SessionSkillScratch(tmp_path)

    def deny(*args, **kwargs):
        raise PermissionError("scratch refused")

    with monkeypatch.context() as patch:
        patch.setattr(skill_scratch, "prepare_skill_scratch_dir", deny)
        with pytest.raises(SkillScratchUnavailable, match="scratch refused"):
            await scratch.ensure()
    assert not scratch.path.exists()
    assert (await scratch.ensure()).is_dir()


@pytest.mark.asyncio
async def test_scratch_timeouts_share_one_preparation(tmp_path, monkeypatch):
    scratch = SessionSkillScratch(tmp_path)
    prepare = skill_scratch.prepare_skill_scratch_dir
    release = threading.Event()
    attempts = []

    def delayed_prepare(*args, **kwargs):
        attempts.append(1)
        assert release.wait(3), "test did not release scratch preparation"
        return prepare(*args, **kwargs)

    monkeypatch.setattr(skill_scratch, "prepare_skill_scratch_dir", delayed_prepare)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(skill_scratch, "_PREPARE_TIMEOUT_SECONDS", 0.02)
            for _ in range(2):
                with pytest.raises(SkillScratchUnavailable, match="timed out"):
                    await scratch.ensure()
        assert not scratch.path.exists()
        assert cleanup_skill_scratch_dir(scratch) == []
    finally:
        release.set()
    assert (await asyncio.wait_for(scratch.ensure(), 2)).is_dir()
    assert attempts == [1]


def test_prepare_and_cleanup_skill_scratch_dir(tmp_path: Path) -> None:
    scratch = prepare_skill_scratch_dir(tmp_path)
    scratch_dir = scratch.path
    task_dir = scratch_dir / "roadmap-task"
    task_dir.mkdir()
    (task_dir / "draft.json").write_text("{}", encoding="utf-8")
    link = scratch_dir / "external-link"
    outside = tmp_path / "outside.txt"
    outside.write_text("keep", encoding="utf-8")
    try:
        link.symlink_to(outside)
    except (NotImplementedError, OSError) as error:
        pytest.skip(f"symlinks are unavailable in this environment: {error}")

    removed = cleanup_skill_scratch_dir(scratch)

    assert sorted(Path(item).name for item in removed) == [
        "external-link",
        "roadmap-task",
    ]
    assert scratch_dir.is_dir()
    assert not list(scratch_dir.iterdir())
    assert outside.read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize("reuse_path", [False, True], ids=["available", "reused"])
def test_scratch_retries_failed_deletion_without_nesting_quarantines(tmp_path, monkeypatch, reuse_path):
    scratch = prepare_skill_scratch_dir(tmp_path)
    preview = scratch.path / "draft.html"
    preview.write_text("discard")
    unlink = Path.unlink

    def refuse_once(path, *args, **kwargs):
        monkeypatch.setattr(Path, "unlink", unlink)
        if reuse_path:
            preview.write_text("new preview")
        raise PermissionError("busy")

    monkeypatch.setattr(Path, "unlink", refuse_once)
    with pytest.raises(PermissionError, match="busy"):
        cleanup_skill_scratch_dir(scratch)
    if reuse_path:
        isolated, = scratch.path.glob(".cleanup-*/draft.html")
        assert isolated.read_text() == "discard"
        assert preview.read_text() == "new preview"
        assert set(cleanup_skill_scratch_dir(scratch)) == {str(isolated.parent), str(preview)}
        assert not list(scratch.path.iterdir())
        return
    assert list(scratch.path.iterdir()) == [preview]
    assert preview.read_text() == "discard"
    assert cleanup_skill_scratch_dir(scratch) == [str(preview)]
    assert not list(scratch.path.iterdir())


def test_restore_scratch_directory_to_an_available_path(tmp_path):
    isolated = tmp_path / "isolated"
    isolated.mkdir()
    (isolated / "draft.html").write_text("preview")
    target = tmp_path / "public"

    skill_scratch._restore_scratch_entry(isolated, target)

    assert (target / "draft.html").read_text() == "preview"
    assert not isolated.exists()


@pytest.mark.skipif(os.name == "nt", reason="Windows rename already refuses an existing directory")
def test_restore_scratch_directory_preserves_a_new_empty_directory(tmp_path, monkeypatch):
    isolated = tmp_path / "isolated"
    isolated.mkdir()
    (isolated / "draft.html").write_text("old preview")
    target = tmp_path / "public"
    new_directory = None
    lstat = Path.lstat

    def create_target_before_move(path):
        nonlocal new_directory
        if path == isolated and new_directory is None:
            target.mkdir()
            new_directory = target.stat()
        return lstat(path)

    monkeypatch.setattr(Path, "lstat", create_target_before_move)
    with pytest.raises(FileExistsError):
        skill_scratch._restore_scratch_entry(isolated, target)

    assert new_directory is not None and os.path.samestat(new_directory, target.stat())
    assert list(target.iterdir()) == []
    assert (isolated / "draft.html").read_text() == "old preview"


def test_prepare_skill_scratch_dir_accepts_session_private_root(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    scratch_root = workspace / ".box-agent" / "scratch" / "session-a"

    scratch = prepare_skill_scratch_dir(
        workspace,
        scratch_root_dir=scratch_root,
    )

    assert scratch.path == scratch_root.resolve()
    assert scratch.path.is_dir()
    assert not (workspace / SKILL_SCRATCH_DIR_NAME).exists()


def test_prepare_skill_scratch_dir_rejects_root_outside_workspace(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    scratch_root = tmp_path / "runtime" / "session-a"

    with pytest.raises(RuntimeError, match="must stay within the workspace"):
        prepare_skill_scratch_dir(workspace, scratch_root_dir=scratch_root)

    assert not scratch_root.exists()


def test_prepare_skill_scratch_dir_rejects_parent_symlink(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    parent_link = workspace / ".box-agent"
    try:
        parent_link.symlink_to(outside, target_is_directory=True)
    except (NotImplementedError, OSError) as error:
        pytest.skip(f"symlinks are unavailable in this environment: {error}")

    with pytest.raises(RuntimeError, match="must contain only real directories"):
        prepare_skill_scratch_dir(
            workspace,
            scratch_root_dir=workspace / ".box-agent" / "scratch" / "session-a",
        )

    assert not (outside / "scratch").exists()


def test_prepare_skill_scratch_dir_rejects_nested_parent_symlink(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    scratch_parent = workspace / ".box-agent"
    scratch_parent.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    nested_link = scratch_parent / "scratch"
    try:
        nested_link.symlink_to(outside, target_is_directory=True)
    except (NotImplementedError, OSError) as error:
        pytest.skip(f"symlinks are unavailable in this environment: {error}")

    with pytest.raises(RuntimeError, match="must contain only real directories"):
        prepare_skill_scratch_dir(
            workspace,
            scratch_root_dir=nested_link / "session-a",
        )

    assert not (outside / "session-a").exists()


def test_prepare_skill_scratch_dir_rejects_reserved_path_symlink(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    scratch_dir = tmp_path / SKILL_SCRATCH_DIR_NAME
    try:
        scratch_dir.symlink_to(outside, target_is_directory=True)
    except (NotImplementedError, OSError) as error:
        pytest.skip(f"symlinks are unavailable in this environment: {error}")

    with pytest.raises(RuntimeError, match="must contain only real directories"):
        prepare_skill_scratch_dir(tmp_path)


def test_cleanup_skill_scratch_dir_rejects_replaced_root(tmp_path: Path) -> None:
    scratch = prepare_skill_scratch_dir(tmp_path)
    moved = tmp_path / "moved-scratch"
    scratch.path.rename(moved)
    scratch.path.mkdir()
    replacement = scratch.path / "keep.txt"
    replacement.write_text("keep", encoding="utf-8")

    with pytest.raises(RuntimeError, match="must be a real directory"):
        cleanup_skill_scratch_dir(scratch)

    assert replacement.read_text(encoding="utf-8") == "keep"


@pytest.mark.asyncio
async def test_qa_scratch_outputs_are_reclaimed_without_removing_retained_qa(
    tmp_path: Path, posix_shell,
) -> None:
    config = Config(
        llm=LLMConfig(api_key="test-key"),
        agent=AgentConfig(workspace_dir=str(tmp_path)),
        tools=ToolsConfig(enable_sub_agent=False),
    )
    tools = []
    scratch = add_workspace_tools(tools, config, tmp_path)
    bash = next(tool for tool in tools if tool.name == "bash")
    assert not scratch.path.exists()
    retained = tmp_path / "qa" / "visual" / "existing.png"
    retained.parent.mkdir(parents=True)
    retained.write_bytes(b"retained preview")
    report = tmp_path / "qa" / "report.json"
    report.write_text('{"ok": true}', encoding="utf-8")

    result = await bash.execute(
        command='mkdir -p "$BOX_AGENT_SCRATCH_DIR/visual" && '
        'printf thumbnail > "$BOX_AGENT_SCRATCH_DIR/visual/crop.png"'
    )
    assert result.success, result.error
    assert result.permission_request is None
    crop = scratch.path / "visual" / "crop.png"
    assert crop.read_bytes() == b"thumbnail"

    cleanup_skill_scratch_dir(scratch)

    assert not crop.exists()
    assert retained.read_bytes() == b"retained preview"
    assert report.read_text(encoding="utf-8") == '{"ok": true}'


@pytest.fixture
def scratch_workspace(tmp_path, posix_shell):
    from box_agent.tools.permissions import CapabilityPolicy, PermissionEngine

    workspace = tmp_path / "project"
    workspace.mkdir()
    tools = []
    config = Config(
        llm=LLMConfig(api_key="test-key"), agent=AgentConfig(), tools=ToolsConfig(enable_sub_agent=False),
    )
    scratch = add_workspace_tools(
        tools, config, workspace, allow_full_access=False,
        permission_engine=PermissionEngine(CapabilityPolicy(), workspace),
    )
    return workspace, scratch, {tool.name: tool for tool in tools}


@pytest.mark.asyncio
async def test_only_selected_assets_need_to_survive_scratch_cleanup(scratch_workspace):
    workspace, scratch, tools = scratch_workspace
    assets = workspace / "任务 目录" / "assets"
    assets.mkdir(parents=True)
    existing = assets / "old-candidate.jpg"
    existing.write_bytes(b"user image")
    shell = tools["bash"]
    result = await shell.execute(
        command='printf unused > "$BOX_AGENT_SCRATCH_DIR/unused.jpg" && '
        'printf chosen > "$BOX_AGENT_SCRATCH_DIR/chosen.jpg" && '
        'cp "$BOX_AGENT_SCRATCH_DIR/chosen.jpg" "任务 目录/assets/cover.jpg"'
    )
    assert result.success, result.error
    assert result.permission_request is None
    assert (scratch.path / "unused.jpg").exists()

    blocked = await shell.execute(command="rm -f '任务 目录/assets/old-candidate.jpg'; printf checked")
    assert blocked.permission_request["requested_scope"] == "dangerous_command"
    assert "checked" not in blocked.stdout
    assert (await shell.execute(command="printf checked")).stdout == "checked"

    cleanup_skill_scratch_dir(scratch)
    assert not (scratch.path / "unused.jpg").exists()
    assert existing.read_bytes() == b"user image"
    assert (assets / "cover.jpg").read_bytes() == b"chosen"


@pytest.mark.asyncio
async def test_disposable_check_can_read_workspace_output_without_creating_a_sibling(scratch_workspace):
    workspace, scratch, tools = scratch_workspace
    final = workspace / "report.csv"
    final.write_text("total\n19\n", encoding="utf-8")
    shell = tools["bash"]
    location = await shell.execute(command='printf "%s" "$BOX_AGENT_SCRATCH_DIR"')
    assert location.success, location.error
    probe = Path(location.stdout) / "verify.sh"
    saved = await tools["write_file"].execute(
        path=str(probe), content='head -n 1 report.csv > "$BOX_AGENT_SCRATCH_DIR/check.csv"\n', temporary=True,
    )
    assert saved.success and saved.raw_output["type"] == "intermediate_asset"
    checked = await shell.execute(command='sh "$BOX_AGENT_SCRATCH_DIR/verify.sh"')
    assert checked.success and checked.permission_request is None
    check = scratch.path / "check.csv"
    assert check.read_text(encoding="utf-8") == "total\n"

    cleanup_skill_scratch_dir(scratch)
    assert not probe.exists() and not check.exists()
    assert final.read_text(encoding="utf-8") == "total\n19\n"
    assert not (workspace / "check.csv").exists()


@pytest.mark.asyncio
async def test_scratch_failure_logs_diagnostics_once_and_recovery(tmp_path, monkeypatch, caplog):
    import errno
    import logging

    prepare = skill_scratch.prepare_skill_scratch_dir
    denied = [True]

    def flaky_prepare(*args, **kwargs):
        if denied[0]:
            error = PermissionError(errno.EACCES, "Access is denied", str(tmp_path / ".box-agent-scratch"))
            error.winerror = 5
            raise error
        return prepare(*args, **kwargs)

    monkeypatch.setattr(skill_scratch, "prepare_skill_scratch_dir", flaky_prepare)
    scratch = SessionSkillScratch(tmp_path)
    scratch.path.parent.parent.mkdir(parents=True, exist_ok=True)
    scratch.path.parent.write_text("not a directory")
    caplog.set_level(logging.INFO, logger="box_agent.tools.skill_scratch")

    for _ in range(3):
        assert not await skill_scratch.try_prepare_scratch(scratch)
    failures = [r for r in caplog.records if "skill_scratch/unavailable" in r.getMessage()]
    assert len(failures) == 1  # the same failure is not repeated on every tool call
    message = failures[0].getMessage()
    for expected in (
        "error_type='PermissionError'", "winerror=5", f"errno={errno.EACCES}",
        "failed_path=", "workspace_state='dir", "scratch_root_state='file", "planned_state=",
        "hints=",
    ):
        assert expected in message, (expected, message)

    scratch.path.parent.unlink()
    denied[0] = False
    assert await skill_scratch.try_prepare_scratch(scratch)
    assert any("skill_scratch/recovered" in r.getMessage() for r in caplog.records)


def test_location_hints_flag_onedrive_and_protected_folders(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    monkeypatch.setenv("USERPROFILE", str(profile))
    monkeypatch.setenv("OneDrive", str(profile / "OneDrive"))
    assert skill_scratch._location_hints(profile / "Documents" / "proj") == ["user_documents"]
    assert skill_scratch._location_hints(profile / "OneDrive" / "proj") == ["onedrive"]
    assert skill_scratch._location_hints(tmp_path / "elsewhere") == []


def _link_scratch_root_outside(tmp_path: Path) -> tuple[Path, Path]:
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    try:
        root = SessionSkillScratch(workspace).path.parent
        root.parent.mkdir(parents=True, exist_ok=True)
        root.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not available")
    return workspace, outside


@pytest.mark.asyncio
async def test_bash_never_receives_a_scratch_path_rejected_by_safety_checks(tmp_path):
    from box_agent.tools.bash_tool import BashTool

    workspace, outside = _link_scratch_root_outside(tmp_path)
    scratch = SessionSkillScratch(workspace)
    tool = BashTool(workspace_dir=str(workspace), non_interactive=True, skill_scratch_dir=scratch)
    result = await tool.execute(
        command='mkdir -p "$BOX_AGENT_SCRATCH_DIR" && echo escaped > "$BOX_AGENT_SCRATCH_DIR/f"',
    )
    assert not result.success
    assert result.raw_output["code"] == "SKILL_SCRATCH_UNAVAILABLE"
    assert list(outside.iterdir()) == []  # nothing was written through the link


@pytest.mark.asyncio
async def test_python_sandbox_never_receives_a_scratch_path_rejected_by_safety_checks(tmp_path, monkeypatch):
    from box_agent.tools.jupyter_tool import JupyterSandboxTool

    workspace, outside = _link_scratch_root_outside(tmp_path)
    scratch = SessionSkillScratch(workspace)
    tool = JupyterSandboxTool(workspace_dir=str(workspace), skill_scratch_dir=scratch)
    monkeypatch.setattr(tool, "_get_sandbox_env", lambda: pytest.fail("kernel initialization was reached"))
    result = await tool.execute("import os; print(os.environ['BOX_AGENT_SCRATCH_DIR'])")
    assert not result.success
    assert result.raw_output["code"] == "SKILL_SCRATCH_UNAVAILABLE"
    assert skill_scratch.SKILL_SCRATCH_ENV not in tool.runtime_env
    assert list(outside.iterdir()) == []


@pytest.mark.asyncio
async def test_preparation_timeout_does_not_block_unrelated_commands(tmp_path, monkeypatch):
    from box_agent.tools.bash_tool import BashTool
    from box_agent.tools.jupyter_tool import JupyterSandboxTool

    scratch = SessionSkillScratch(tmp_path)
    shell = BashTool(workspace_dir=str(tmp_path), non_interactive=True, skill_scratch_dir=scratch)
    kernel = JupyterSandboxTool(workspace_dir=str(tmp_path), skill_scratch_dir=scratch)
    release = threading.Event()
    prepare = skill_scratch.prepare_skill_scratch_dir

    def slow(*args, **kwargs):
        release.wait(5)
        return prepare(*args, **kwargs)

    def reached_kernel():
        assert skill_scratch.SKILL_SCRATCH_ENV not in kernel.runtime_env
        raise RuntimeError("reached kernel")

    monkeypatch.setattr(kernel, "_get_sandbox_env", reached_kernel)
    monkeypatch.setattr(skill_scratch, "prepare_skill_scratch_dir", slow)
    monkeypatch.setattr(skill_scratch, "_PREPARE_TIMEOUT_SECONDS", 0.02)
    try:
        result = await asyncio.wait_for(shell.execute(command="echo ready"), 3)
        assert result.success and "ready" in result.stdout
        assert skill_scratch.SKILL_SCRATCH_ENV not in shell._command_environment()
        with pytest.raises(RuntimeError, match="reached kernel"):
            await kernel.execute("print(1)")
        result = await shell.execute(command='echo "$BOX_AGENT_SCRATCH_DIR/note.txt"')
        assert result.raw_output["code"] == "SKILL_SCRATCH_UNAVAILABLE"
    finally:
        release.set()
    await asyncio.wait_for(scratch._preparing, 2)
    assert shell._command_environment()[skill_scratch.SKILL_SCRATCH_ENV] == str(scratch.path)


@pytest.mark.asyncio
async def test_scratch_timeout_is_not_treated_as_a_validated_path(tmp_path, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(skill_scratch, "prepare_skill_scratch_dir",
                        lambda *a, **k: release.wait(3) and pytest.fail("released"))
    monkeypatch.setattr(skill_scratch, "_PREPARE_TIMEOUT_SECONDS", 0.02)
    try:
        with pytest.raises(SkillScratchUnavailable) as caught:
            await skill_scratch.try_prepare_scratch(SessionSkillScratch(tmp_path))
        assert caught.value.path_validated is False
    finally:
        release.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("is_directory", [False, True], ids=["file", "directory"])
async def test_late_scratch_deletion_preserves_reused_preview_path(tmp_path, monkeypatch, is_directory):
    scratch = SessionSkillScratch(tmp_path)
    directory = await scratch.ensure()
    entry = directory / ("bundle" if is_directory else "preview.html")
    if is_directory:
        entry.mkdir()
    preview = entry / "preview.html" if is_directory else entry
    preview.write_text("first turn")
    deleting = threading.Event()
    resume = threading.Event()

    def pause_delete(operation):
        def delete(path, *args, **kwargs):
            if Path(path).name == entry.name and not deleting.is_set():
                deleting.set()
                assert resume.wait(5)
            return operation(path, *args, **kwargs)
        return delete

    if is_directory:
        monkeypatch.setattr(skill_scratch.shutil, "rmtree", pause_delete(skill_scratch.shutil.rmtree))
    else:
        monkeypatch.setattr(Path, "unlink", pause_delete(Path.unlink))
    monkeypatch.setattr(skill_scratch, "_CLEANUP_TIMEOUT_SECONDS", 0.5)
    try:
        assert await skill_scratch.acleanup_skill_scratch_dir(scratch) == []
        assert deleting.is_set()
        assert cleanup_skill_scratch_dir(scratch.prepared) == []
        assert await scratch.ensure() == directory
        if is_directory:
            entry.mkdir(exist_ok=True)
        preview.write_text("second turn")
    finally:
        resume.set()
    assert await asyncio.wait_for(scratch._cleanup, 2) == [str(entry)]
    assert preview.read_text() == "second turn"


@pytest.mark.asyncio
@pytest.mark.parametrize("is_directory", [
    pytest.param(False, id="file"),
    pytest.param(True, id="directory"),
])
async def test_restore_conflict_preserves_recovery_directory_across_cleanups(
    tmp_path, monkeypatch, caplog, is_directory,
):
    scratch = SessionSkillScratch(tmp_path)
    root = await scratch.ensure()
    entry = root / ("bundle" if is_directory else "preview.html")
    if is_directory:
        entry.mkdir()
    preview = entry / "preview.html" if is_directory else entry
    preview.write_text("draft")
    moving, resume = threading.Event(), threading.Event()
    rename = Path.rename

    def move_then_reuse_path(path, target):
        if path != entry or moving.is_set():
            return rename(path, target)
        moving.set()
        assert resume.wait(5)
        result = rename(path, target)
        # Another writer takes the public path before the late move can be undone.
        if is_directory:
            entry.mkdir()
        preview.write_text("new occupant")
        return result

    monkeypatch.setattr(Path, "rename", move_then_reuse_path)
    monkeypatch.setattr(skill_scratch, "_CLEANUP_TIMEOUT_SECONDS", 0.5)
    cleanup = asyncio.create_task(skill_scratch.acleanup_skill_scratch_dir(scratch))
    try:
        assert await asyncio.to_thread(moving.wait, 2)
        assert await asyncio.wait_for(cleanup, 2) == []
        assert await scratch.ensure() != root
        preview.write_text("published preview")
    finally:
        resume.set()
    assert await asyncio.wait_for(scratch._cleanup, 2) == []

    isolated, = root.glob(f".cleanup-*/{entry.name}")
    recovered = isolated / preview.name if is_directory else isolated
    assert preview.read_text() == "new occupant"
    disposable = root / "discard.tmp"
    disposable.touch()
    assert str(disposable) in await skill_scratch.acleanup_skill_scratch_dir(scratch)
    assert recovered.read_text() == "published preview"
    warning = f"skill_scratch/cleanup_restore_failed path={str(entry)!r} isolated={str(isolated)!r}"
    assert warning in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt", ["timeout", "cancel"])
@pytest.mark.parametrize("phase", ["before-rename", "after-rename"])
async def test_interrupted_cleanup_releases_scratch_without_losing_new_files(
    tmp_path, monkeypatch, phase, interrupt,
):
    scratch = SessionSkillScratch(tmp_path)
    first_root = await scratch.ensure()
    preview = first_root / "preview.html"
    preview.write_text("old")
    entered, resume = threading.Event(), threading.Event()

    def pause():
        entered.set()
        assert resume.wait(5)

    rename = Path.rename

    def delayed_rename(path, target):
        if path == preview and phase == "before-rename":
            pause()
        result = rename(path, target)
        if path == preview and phase == "after-rename":
            pause()
        return result

    monkeypatch.setattr(Path, "rename", delayed_rename)

    monkeypatch.setattr(skill_scratch, "_CLEANUP_TIMEOUT_SECONDS", 0.5 if interrupt == "timeout" else 10)
    cleanup = asyncio.create_task(skill_scratch.acleanup_skill_scratch_dir(scratch))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        if interrupt == "cancel":
            cleanup.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cleanup
        else:
            assert await asyncio.wait_for(cleanup, 2) == []
        next_root = await scratch.ensure()
        # Only an already-issued move requires new tools to change namespace.
        assert (next_root == first_root) == (phase == "scan")
        next_preview = next_root / preview.name
        next_preview.write_text("new preview")
        leftover = first_root / "leftover.tmp"
        leftover.touch()
        if first_root != next_root:
            # The model may also explicitly edit a path from the old conversation.
            preview.write_text("updated at the original path")
    finally:
        resume.set()
    assert await asyncio.wait_for(scratch._cleanup, 2) == []
    assert next_preview.read_text() == "new preview"
    assert leftover.is_file()
    if first_root != next_root:
        assert preview.read_text() == "updated at the original path"
    assert str(leftover) in await skill_scratch.acleanup_skill_scratch_dir(scratch)
    assert not leftover.exists()
    assert not next_preview.exists()


@pytest.mark.asyncio
async def test_cleanup_wait_is_bounded_and_does_not_overlap(tmp_path, monkeypatch, caplog):
    import logging

    scratch = SessionSkillScratch(tmp_path)
    await scratch.ensure()
    release = threading.Event()
    calls = []
    real_cleanup = skill_scratch._clean_prepared_scratch

    def stuck_cleanup(prepared, lease):
        calls.append(1)
        release.wait(3)
        return real_cleanup(prepared, lease)

    monkeypatch.setattr(skill_scratch, "_clean_prepared_scratch", stuck_cleanup)
    monkeypatch.setattr(skill_scratch, "_CLEANUP_TIMEOUT_SECONDS", 0.05)
    caplog.set_level(logging.WARNING, logger="box_agent.tools.skill_scratch")
    try:
        # A stuck file system returns control instead of holding the turn open.
        assert await asyncio.wait_for(skill_scratch.acleanup_skill_scratch_dir(scratch), 1) == []
        assert any("cleanup_timeout" in r.getMessage() for r in caplog.records)
        # The next turn does not start a second cleanup on top of the stuck one.
        assert await asyncio.wait_for(skill_scratch.acleanup_skill_scratch_dir(scratch), 1) == []
        assert calls == [1]
        assert any("cleanup_skipped" in r.getMessage() for r in caplog.records)
    finally:
        release.set()
    for _ in range(100):
        if scratch._cleanup.done():
            break
        await asyncio.sleep(0.01)
    disposable = scratch.path / "later.txt"
    disposable.write_text("x")
    assert await skill_scratch.acleanup_skill_scratch_dir(scratch) == [str(disposable)]


@pytest.mark.asyncio
async def test_stuck_cleanup_does_not_starve_other_sessions_preparation(tmp_path, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(skill_scratch, "_clean_prepared_scratch", lambda prepared, lease: release.wait(5) and [])
    monkeypatch.setattr(skill_scratch, "_CLEANUP_TIMEOUT_SECONDS", 0.01)
    stuck = []
    try:
        for index in range(8):  # more than any small fixed pool
            scratch = SessionSkillScratch(tmp_path / f"stuck-{index}")
            (tmp_path / f"stuck-{index}").mkdir()
            await scratch.ensure()
            await skill_scratch.acleanup_skill_scratch_dir(scratch)
            stuck.append(scratch)
        fresh = SessionSkillScratch(tmp_path)
        assert (await asyncio.wait_for(fresh.ensure(), 2)).is_dir()
    finally:
        release.set()


@pytest.mark.asyncio
async def test_hanging_diagnosis_does_not_hold_preparation(tmp_path, monkeypatch, caplog):
    import logging

    release = threading.Event()

    def deny(*args, **kwargs):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(skill_scratch, "prepare_skill_scratch_dir", deny)
    monkeypatch.setattr(skill_scratch, "_diagnose_failure", lambda *a: release.wait(3) and {})
    monkeypatch.setattr(skill_scratch, "_DIAGNOSE_TIMEOUT_SECONDS", 0.02)
    caplog.set_level(logging.WARNING, logger="box_agent.tools.skill_scratch")
    try:
        assert await asyncio.wait_for(skill_scratch.try_prepare_scratch(SessionSkillScratch(tmp_path)), 1) is False
        assert any("diagnostics='unavailable'" in r.getMessage() for r in caplog.records)
    finally:
        release.set()
