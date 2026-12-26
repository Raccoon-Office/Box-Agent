"""Workspace cleanup via ACP extensions on a real SDK connection."""

import asyncio
import sys
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import pytest
from acp import RequestError

from box_agent.session_log import SessionLog
from box_agent.user_paths import state_path
from tests.acp_host.probe import AcpHostProbe
from tests.test_acp_org_billing import new, prompt, wire_agent


async def purge(rpc, cwd):
    return await rpc("_session/delete_by_cwd", {"cwd": str(cwd)})


async def busy(request):
    with pytest.raises(RequestError) as error:
        await request
    assert error.value.code == -32010 and error.value.data["code"] == "SESSION_BUSY"


def saved(cwd, key, *, recovered=False, parent=None):
    store = SessionLog.create(state_path("recovered-sessions" if recovered else "sessions"),
                              session_id=key, cwd=cwd, parent_session=parent)
    store.close()
    return store.path


@pytest.mark.asyncio
async def test_delete_all_logs_only_in_exact_workspace(tmp_path):
    work, other = tmp_path / "a", tmp_path / "ab"
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        sid = await new(rpc, work, scheduleTaskId="schedule")
        peer = await new(rpc, other)
        await prompt(rpc, sid, turnId="T1")
        await asyncio.gather(*tuple(host._session_title_tasks.values()))
        count = len(requests)
        artifact = work / "report.csv"
        artifact.write_text("keep")
        logs = [host._sessions[sid].agent.session_log.path, saved(work, "empty"),
                saved(work, "recovered", recovered=True), saved(work, "child", parent=sid),
                saved(work, "nested", parent="child", recovered=True), saved(work, "orphan", parent="missing")]
        unrelated = saved(work / "different", "different")
        assert await purge(rpc, f"{work}/") == {"deletedCount": len(logs)}
        assert not any(path.parent.exists() for path in logs)
        assert unrelated.exists() and artifact.read_text() == "keep"
        assert sid not in host._sessions and peer in host._sessions and len(requests) == count
        assert await purge(rpc, work) == {"deletedCount": 0}
        work.rename(tmp_path / "removed")
        for method in ("session/load", "session/resume"):
            with pytest.raises(RequestError) as missing:
                await rpc(method, {"cwd": str(work), "sessionId": sid, "mcpServers": []})
            assert missing.value.data["code"] == "UNKNOWN_SESSION_ID"
        assert not work.exists()
        assert (await prompt(rpc, peer, turnId="T2"))["stopReason"] == "end_turn"


@pytest.mark.asyncio
async def test_invalid_or_conflicting_workspace_keeps_all_logs(tmp_path):
    async with wire_agent(tmp_path) as (rpc, host, _, _):
        sid = await new(rpc, tmp_path)
        for cwd in (None, "", ".", "/", "/tmp/../a", 123, "/a\x00b"):
            with pytest.raises(RequestError) as invalid:
                await rpc("_session/delete_by_cwd", {"cwd": cwd})
            assert invalid.value.code == -32602
        foreign = saved(tmp_path / "other", "foreign", parent=sid)
        with pytest.raises(RequestError) as conflict:
            await purge(rpc, tmp_path)
        assert conflict.value.data["code"] == "SESSION_LOG_CORRUPTED"
        assert foreign.exists() and host._sessions[sid].agent.session_log.path.exists()


@pytest.mark.asyncio
async def test_preflight_all_writers_and_active_sessions_before_retirement(tmp_path):
    async with wire_agent(tmp_path) as (rpc, host, _, _):
        first, second = await new(rpc, tmp_path), await new(rpc, tmp_path)
        states = dict(host._sessions)
        writer = SessionLog.create(state_path("recovered-sessions"), session_id="external", cwd=tmp_path)
        try:
            await busy(purge(rpc, tmp_path))
            assert writer.path.exists()
        finally:
            writer.close()
        states[second]._prompt_in_progress = True
        try:
            await busy(purge(rpc, tmp_path))
            assert all(host._sessions[key] is state and state.agent.session_log.path.exists()
                       for key, state in states.items())
            assert writer.path.exists() and not host._session_bindings_in_progress
        finally:
            states[second]._prompt_in_progress = False
        assert await purge(rpc, tmp_path) == {"deletedCount": 3}


@pytest.mark.asyncio
async def test_rename_failure_rolls_back_and_can_retry(tmp_path, monkeypatch):
    logs = [saved(tmp_path, str(i)) for i in range(3)]
    rename = Path.rename
    moves = []

    def fail_second(path, target):
        if target.parent.name.startswith(".deleting-"):
            moves.append(path)
            if len(moves) == 2:
                raise OSError("cannot detach")
        return rename(path, target)

    async with wire_agent(tmp_path) as (rpc, host, _, _):
        with monkeypatch.context() as patch:
            patch.setattr(Path, "rename", fail_second)
            with pytest.raises(RequestError) as error:
                await purge(rpc, tmp_path)
            assert error.value.data["code"] == "SESSION_STORAGE_UNAVAILABLE"
        assert len(moves) == 2 and all(path.exists() for path in logs)
        assert await purge(rpc, tmp_path) == {"deletedCount": 3}


def pause_after_scan(monkeypatch):
    import box_agent.acp as acp

    collect = acp.collect_workspace_sessions
    ready, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()

    def stalled(*args):
        records = collect(*args)
        loop.call_soon_threadsafe(ready.set)
        assert release.wait(10)
        return records

    monkeypatch.setattr(acp, "collect_workspace_sessions", stalled)
    return ready, release


@pytest.mark.asyncio
async def test_scan_excludes_same_project_bindings_and_allows_peer(tmp_path, monkeypatch):
    work = tmp_path / "project"
    async with wire_agent(tmp_path) as (rpc, host, _, _):
        sid = await new(rpc, work)
        ready, release = pause_after_scan(monkeypatch)
        task = asyncio.create_task(purge(rpc, work))
        try:
            await asyncio.wait_for(ready.wait(), 4)
            await busy(new(rpc, work))
            await busy(prompt(rpc, sid, turnId="T1"))
            await busy(rpc("session/resume", {"sessionId": sid, "cwd": str(work), "mcpServers": []}))
            await busy(rpc("_history/import", {"token": "opaque"}))
            peer = await new(rpc, tmp_path / "other")
            assert (await prompt(rpc, peer, turnId="T2"))["stopReason"] == "end_turn"
        finally:
            release.set()
            assert await task == {"deletedCount": 1}
        assert await purge(rpc, work) == {"deletedCount": 0}
        assert not host._session_bindings_in_progress


@pytest.mark.asyncio
async def test_inflight_new_rejects_purge_before_log_exists(tmp_path, monkeypatch):
    ready, release = asyncio.Event(), asyncio.Event()
    async with wire_agent(tmp_path) as (rpc, host, _, _):
        original = host._new_session

        async def stalled(*args, **kwargs):
            ready.set()
            await asyncio.wait_for(release.wait(), 10)
            return await original(*args, **kwargs)

        existing = saved(tmp_path, "existing")
        monkeypatch.setattr(host, "_new_session", stalled)
        task = asyncio.create_task(new(rpc, tmp_path))
        try:
            await asyncio.wait_for(ready.wait(), 4)
            await busy(purge(rpc, tmp_path))
            assert existing.exists()
        finally:
            release.set()
            await task
        results = await asyncio.gather(purge(rpc, tmp_path), purge(rpc, tmp_path))
        assert sorted(r["deletedCount"] for r in results) == [0, 2]


@pytest.mark.asyncio
async def test_purge_waits_for_failed_close_to_settle_and_retries_kernel_cleanup(tmp_path, monkeypatch):
    from box_agent.tools.jupyter_tool import JupyterSandboxTool

    entered, release = asyncio.Event(), asyncio.Event()
    attempts = 0

    async def stop_kernels():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            entered.set()
            await asyncio.wait_for(release.wait(), 5)
        if attempts <= 2:
            raise OSError("temporary kernel shutdown failure")

    async with wire_agent(tmp_path) as (rpc, host, _, _):
        first, sid = await new(rpc, tmp_path), await new(rpc, tmp_path)
        state = host._sessions[sid]
        tool = JupyterSandboxTool(workspace_dir=str(tmp_path), process_owner_id="purge-test")
        monkeypatch.setattr(tool, "shutdown_owned_sessions", stop_kernels)
        state.agent.tools["execute_code"] = tool
        logs = [host._sessions[key].agent.session_log.path for key in (first, sid)]
        closing = asyncio.create_task(rpc("session/close", {"sessionId": sid}))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            await busy(purge(rpc, tmp_path))
            assert attempts == 1 and first in host._sessions
        finally:
            release.set()
            with pytest.raises(RequestError) as error:
                await closing
            assert error.value.code == -32603

        with pytest.raises(RequestError) as failure:
            await purge(rpc, tmp_path)
        assert failure.value.data["code"] == "SESSION_STORAGE_UNAVAILABLE"
        assert attempts == 2 and all(path.exists() for path in logs)
        assert host._sessions[sid] is state and not state.agent.session_log._handle.closed
        assert await purge(rpc, tmp_path) == {"deletedCount": 2}
        assert attempts == 3 and not any(path.parent.exists() for path in logs)
        assert await purge(rpc, tmp_path) == {"deletedCount": 0}


@pytest.mark.asyncio
async def test_cleanup_failure_retry_and_no_false_success_for_corrupt_header(tmp_path, monkeypatch):
    from box_agent.acp import session_deletion

    def denied(path):
        raise PermissionError("cleanup denied")

    async with wire_agent(tmp_path) as (rpc, host, _, _):
        log = saved(tmp_path, "saved")
        other = saved(tmp_path, "second", recovered=True)
        data = other.read_bytes()
        other.write_bytes(b"invalid\n")
        with pytest.raises(RequestError) as error:
            await purge(rpc, tmp_path)
        assert error.value.data["code"] == "SESSION_LOG_CORRUPTED"
        assert log.exists() and other.exists()
        other.write_bytes(data)
        with monkeypatch.context() as patch:
            patch.setattr(session_deletion.shutil, "rmtree", denied)
            with pytest.raises(RequestError) as error:
                await purge(rpc, tmp_path)
            assert error.value.data["code"] == "SESSION_STORAGE_UNAVAILABLE"
        assert not log.exists() and not other.exists()
        assert await purge(rpc, tmp_path) == {"deletedCount": 0}
        assert not list(log.parent.parent.glob(".deleting-*"))
        assert not list(other.parent.parent.glob(".deleting-*"))


@pytest.mark.asyncio
@pytest.mark.parametrize("existing", [False, True])
async def test_import_keeps_ownership_until_worker_finishes(tmp_path, monkeypatch, existing):
    from box_agent.acp.session_query import _encoded_handle, _handle
    from box_agent.session_import_jobs import HistoryImportJobs
    from tests.test_session_import_jobs import STALLED_WORKER

    monkeypatch.setenv("IMPORT_JOB_TEST_ROOT", str(tmp_path))
    ready = asyncio.Event()

    async def notify(update):
        if update.get("stage") == "read":
            ready.set()

    async with wire_agent(tmp_path) as (rpc, host, _, _):
        host._history_imports = HistoryImportJobs(notify, command=lambda: [sys.executable, "-c", STALLED_WORKER])
        token = await new(rpc, tmp_path) if existing else str(uuid4())
        peer = await new(rpc, tmp_path)
        params = {"token": token, "attemptId": str(uuid4())}
        task = asyncio.create_task(rpc("_history/import", params))
        try:
            await asyncio.wait_for(ready.wait(), 5)
            await busy(purge(rpc, tmp_path))
            for handle in {_handle(token), _encoded_handle(token)}:
                await busy(rpc("session/delete", {"sessionId": handle}))
            assert await rpc("session/delete", {"sessionId": peer}) == {}
            if existing:
                assert host._sessions[token].agent.session_log.path.exists()
            assert not task.done()
        finally:
            (tmp_path / "release").touch()
            await task
        assert await rpc("session/delete", {"sessionId": _handle(token)}) == {}


@pytest.mark.asyncio
async def test_stdio_cold_start_purges_without_restoring_or_opening_session():
    repository = Path(__file__).resolve().parents[1]
    (repository / "workspace").mkdir(exist_ok=True)
    with TemporaryDirectory(dir=repository / "workspace") as directory:
        work, peer = Path(directory) / "work", Path(directory) / "peer"
        work.mkdir()
        peer.mkdir()
        for stage in ("create", "purge", "verify"):
            probe = AcpHostProbe(
                command=[sys.executable, "-m", "tests.desktop_runtime_fixture"],
                cwd=repository,
                env={"BOX_AGENT_DESKTOP_TEST_ROOT": directory, "BOX_AGENT_DESKTOP_TEST_FILE_INPUTS": "1"},
                timeout_s=30,
            )
            await probe.start()
            try:
                await probe.initialize()
                if stage == "create":
                    for project in (work, peer):
                        sid = await probe.session_new(cwd=str(project))
                        await probe.session_prompt(sid, "test", meta={"turnId": "T1"})
                elif stage == "purge":
                    assert await purge(probe.request, work) == {"deletedCount": 1}
                else:
                    result = await probe.request("session/list", {})
                    assert [item["sessionId"] for item in result["sessions"]] == [sid]
                    assert await purge(probe.request, work) == {"deletedCount": 0}
                    assert work.is_dir()
            finally:
                await probe.stop()


@pytest.mark.asyncio
async def test_writer_arriving_after_scan_prevents_every_detach(tmp_path, monkeypatch):
    from box_agent.session_log import lock_session_directory

    logs = [saved(tmp_path, "first"), saved(tmp_path, "second", recovered=True)]
    async with wire_agent(tmp_path) as (rpc, host, _, _):
        ready, release = pause_after_scan(monkeypatch)
        task = asyncio.create_task(purge(rpc, tmp_path))
        try:
            await asyncio.wait_for(ready.wait(), 4)
            with lock_session_directory(logs[1].parent):
                release.set()
                await busy(task)
        finally:
            release.set()
        assert all(path.exists() for path in logs)
        assert await purge(rpc, tmp_path) == {"deletedCount": 2}


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", [False, True])
async def test_purge_retries_failed_single_delete_only_for_own_project(tmp_path, monkeypatch, partial):
    from box_agent.acp import session_deletion
    from box_agent.acp.session_query import _handle

    work, peer = tmp_path / "a", tmp_path / "ab"
    target = saved(work, "target")
    child = saved(work, "child", recovered=True, parent="target")
    foreign = saved(peer, "foreign")
    live = saved(work, "live")
    kept = saved(peer, "kept")

    def denied(path):
        if partial:
            for header in path.rglob("session.jsonl"):
                header.unlink()
        raise PermissionError("interrupted physical cleanup")

    async with wire_agent(tmp_path) as (rpc, host, _, _):
        with monkeypatch.context() as patch:
            patch.setattr(session_deletion.shutil, "rmtree", denied)
            for key in ("target", "foreign"):
                with pytest.raises(RequestError) as error:
                    await rpc("session/delete", {"sessionId": _handle(key)})
                assert error.value.data["code"] == "SESSION_STORAGE_UNAVAILABLE"
    # A fresh Agent must identify ownership even after rmtree unlinked the header.
    async with wire_agent(tmp_path) as (rpc, host, _, _):
        def remnants(log):
            return list(log.parent.parent.glob(f".deleting-*/**/{log.parent.name}"))

        assert all(remnants(log) for log in (target, child, foreign))
        assert await purge(rpc, work) == {"deletedCount": 1}
        assert not live.exists() and not remnants(target) and not remnants(child)
        assert kept.exists() and remnants(foreign)
        assert await purge(rpc, work) == {"deletedCount": 0}
        assert await rpc("session/delete", {"sessionId": _handle("foreign")}) == {}
        assert not remnants(foreign) and kept.exists()


@pytest.mark.asyncio
async def test_purge_checks_legacy_staging_headers_before_removing_any_logs(tmp_path):
    work, peer = tmp_path / "a", tmp_path / "ab"
    live = saved(work, "live")
    one, two = saved(work, "one"), saved(peer, "two")
    stage = one.parent.parent / (".deleting-" + one.parent.name)
    stage.mkdir()
    one.parent.rename(stage / one.parent.name)
    two.parent.rename(stage / two.parent.name)
    async with wire_agent(tmp_path) as (rpc, host, _, _):
        with pytest.raises(RequestError) as error:
            await purge(rpc, work)
        assert error.value.data["code"] == "SESSION_LOG_CORRUPTED"
        assert live.exists() and (stage / one.parent.name).exists()
        (stage / two.parent.name).rename(two.parent)
        assert await purge(rpc, work) == {"deletedCount": 1}
        assert not stage.exists() and two.exists()


@pytest.mark.asyncio
async def test_failed_legacy_cleanup_can_retry_without_detaching_live_sessions(tmp_path, monkeypatch):
    from box_agent.acp import session_deletion

    live = saved(tmp_path, "live")
    old = saved(tmp_path, "old")
    stage = old.parent.parent / (".deleting-" + old.parent.name)
    stage.mkdir()
    old.parent.rename(stage / old.parent.name)

    def interrupted(path):
        (path / old.parent.name / "session.jsonl").unlink()
        raise PermissionError("failed after removing header")

    async with wire_agent(tmp_path) as (rpc, host, _, _):
        with monkeypatch.context() as patch:
            patch.setattr(session_deletion.shutil, "rmtree", interrupted)
            with pytest.raises(RequestError) as error:
                await purge(rpc, tmp_path)
            assert error.value.data["code"] == "SESSION_STORAGE_UNAVAILABLE"
        assert live.exists()
        assert await purge(rpc, tmp_path) == {"deletedCount": 1}
        assert not list(old.parent.parent.glob(".deleting-*"))


@pytest.mark.asyncio
async def test_legacy_remnant_without_ownership_is_never_guessed(tmp_path):
    live = saved(tmp_path, "live")
    foreign = saved(tmp_path / "peer", "foreign")
    stage = foreign.parent.parent / (".deleting-" + foreign.parent.name)
    stage.mkdir()
    detached = foreign.parent.rename(stage / foreign.parent.name)
    (detached / "session.jsonl").unlink()
    async with wire_agent(tmp_path) as (rpc, host, _, _):
        with pytest.raises(RequestError) as error:
            await purge(rpc, tmp_path)
        assert error.value.data["code"] == "SESSION_LOG_CORRUPTED"
        assert detached.exists() and live.exists()


@pytest.mark.asyncio
async def test_purge_only_remnants_rejects_unsafe_staging_and_ignores_unrelated_names(tmp_path):
    work, peer = tmp_path / "a", tmp_path / "ab"
    peer_log = saved(peer, "peer")
    old = saved(work, "old")
    root = old.parent.parent
    stage = root / (".deleting-" + old.parent.name)
    stage.mkdir()
    old.parent.rename(stage / old.parent.name)
    unrelated = root / ".deleting-not-a-session"
    unrelated.mkdir()
    link = root / (".deleting-" + peer_log.parent.name)
    link.symlink_to(peer_log.parent, target_is_directory=True)
    async with wire_agent(tmp_path) as (rpc, host, _, _):
        with pytest.raises(RequestError) as error:
            await purge(rpc, work)
        assert error.value.data["code"] == "SESSION_LOG_CORRUPTED"
        assert stage.exists() and link.is_symlink() and peer_log.exists()
        link.unlink()
        assert await purge(rpc, work) == {"deletedCount": 0}
        assert not stage.exists() and peer_log.exists() and unrelated.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["directory", "header"])
async def test_purge_during_foreign_session_creation(tmp_path, monkeypatch, stage):
    import box_agent.acp as acp
    import box_agent.session_log as session_log

    work, peer = tmp_path / "a", tmp_path / "ab"
    live = saved(work, "live")
    ready, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    acquire = session_log._acquire_writer_lock
    encode = session_log._encode_record
    collect = acp.collect_workspace_sessions
    scanning, resume_scan = asyncio.Event(), threading.Event()

    def before_scan(*args):
        loop.call_soon_threadsafe(scanning.set)
        assert resume_scan.wait(10)
        return collect(*args)

    def pause():
        loop.call_soon_threadsafe(ready.set)
        assert release.wait(10)

    def before_lock(path):
        if path.parent != live.parent:
            pause()
        return acquire(path)

    def before_header(record):
        if record.get("type") == "session":
            pause()
        return encode(record)

    async with wire_agent(tmp_path) as (rpc, host, _, _):
        deletion = None
        if stage == "directory":
            monkeypatch.setattr(session_log, "_acquire_writer_lock", before_lock)
        else:
            # Start creation after the purge has already reserved its project.
            monkeypatch.setattr(acp, "collect_workspace_sessions", before_scan)
            monkeypatch.setattr(session_log, "_encode_record", before_header)
            deletion = asyncio.create_task(purge(rpc, work))
            await asyncio.wait_for(scanning.wait(), 4)
        creating = asyncio.create_task(new(rpc, peer))
        try:
            await asyncio.wait_for(ready.wait(), 4)
            if deletion is None:
                await busy(purge(rpc, peer))
                deletion = asyncio.create_task(purge(rpc, work))
            resume_scan.set()
            assert await deletion == {"deletedCount": 1}
            assert not live.exists() and not creating.done()
        finally:
            resume_scan.set()
            release.set()
            sid = await creating
        assert host._sessions[sid].agent.session_log.path.exists()
        assert (await prompt(rpc, sid, turnId="peer"))["stopReason"] == "end_turn"


@pytest.mark.asyncio
async def test_unidentified_partial_header_never_skipped(tmp_path):
    from box_agent.session_log import lock_session_directory

    live = saved(tmp_path, "live")
    partial = saved(tmp_path, "partial", recovered=True)
    original = partial.read_bytes()
    partial.write_bytes(original[:12])
    async with wire_agent(tmp_path) as (rpc, host, _, _):
        with lock_session_directory(partial.parent):
            await busy(purge(rpc, tmp_path))
        assert live.exists() and partial.exists()
        with pytest.raises(RequestError) as error:
            await purge(rpc, tmp_path)
        assert error.value.data["code"] == "SESSION_LOG_CORRUPTED"
        assert live.exists() and partial.exists()
        partial.write_bytes(original)
        assert await purge(rpc, tmp_path) == {"deletedCount": 2}


@pytest.mark.asyncio
async def test_unbound_child_before_writer_lock_blocks_purge_until_identified(tmp_path):
    from box_agent.session_log import session_directory

    live = saved(tmp_path, "parent")
    child = session_directory(state_path("sessions"), "child")
    child.mkdir()
    async with wire_agent(tmp_path) as (rpc, host, _, _):
        await busy(purge(rpc, tmp_path))
        assert live.exists() and not list(child.iterdir())
        saved(tmp_path, "child", parent="parent")
        assert await purge(rpc, tmp_path) == {"deletedCount": 2}
        assert not child.exists() and not live.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("same_project", [False, True])
async def test_header_published_during_scan_is_checked_again(tmp_path, monkeypatch, same_project):
    from box_agent.acp import session_deletion
    from box_agent.session_log import SessionHeaderIncomplete

    live = saved(tmp_path, "live")
    writer = SessionLog.create(state_path("sessions"), session_id="writer",
                               cwd=tmp_path if same_project else tmp_path / "peer")
    read = session_deletion.read_session_header
    first = True

    def incomplete_once(directory):
        nonlocal first
        if directory == writer.path.parent and first:
            first = False
            raise SessionHeaderIncomplete("header not flushed yet")
        return read(directory)

    monkeypatch.setattr(session_deletion, "read_session_header", incomplete_once)
    try:
        async with wire_agent(tmp_path) as (rpc, host, _, _):
            if same_project:
                await busy(purge(rpc, tmp_path))
                assert live.exists()
            else:
                assert await purge(rpc, tmp_path) == {"deletedCount": 1}
                assert not live.exists()
            assert not first and writer.path.exists()
    finally:
        writer.close()
