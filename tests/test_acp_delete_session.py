"""Delete only persisted ACP sessions owned by this profile."""

import asyncio
import json
import sys
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import pytest
from acp import RequestError

from box_agent.acp.session_query import _handle
from box_agent.schema import LLMProvider
from box_agent.session_log import SessionLog, SessionLogInUseError, session_directory
from box_agent.user_paths import state_path
from tests.acp_host.probe import AcpHostProbe
from tests.test_acp_org_billing import completion, new, pending_device_result, prompt, wire_agent


async def delete(rpc, sid):
    return await rpc("session/delete", {"sessionId": sid})


@pytest.mark.asyncio
async def test_delete_blocks_only_matching_import_until_physical_cleanup(tmp_path, monkeypatch):
    from box_agent.acp import session_deletion

    def stage():
        token = str(uuid4())
        snapshot = state_path("history-import") / token / "snapshot.json"
        snapshot.parent.mkdir(parents=True)
        snapshot.write_text(json.dumps({
            "version": 1, "id": token, "workspace": str(tmp_path),
            "messages": [{"role": "user", "text": "history", "timestamp": 1, "turnId": str(uuid4())}],
        }), encoding="utf-8")
        return token

    token, peer = stage(), stage()
    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    remove = session_deletion.shutil.rmtree

    def blocked(path, *args, **kwargs):
        if Path(path).name.startswith(".deleting-"):
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(15)
        return remove(path, *args, **kwargs)

    async with wire_agent(tmp_path) as (rpc, host, _, _):
        params = {"token": token}
        imported = await rpc("_history/import", params)
        assert imported == {"sessionId": _handle(token)}
        monkeypatch.setattr(session_deletion.shutil, "rmtree", blocked)
        deleting = asyncio.create_task(delete(rpc, imported["sessionId"]))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            assert not session_directory(state_path("sessions"), token).exists()
            with pytest.raises(RequestError) as busy:
                await rpc("_history/import", params)
            assert busy.value.code == -32010 and busy.value.data["code"] == "SESSION_BUSY"
            assert not host._history_imports.active
            cancel = {"token": token, "attemptId": str(uuid4())}
            assert await rpc("_history/import_cancel", cancel) == {"state": "not_found"}
            with pytest.raises(RequestError, match="HISTORY_IMPORT_FAILED") as invalid:
                await rpc("_history/import", {"token": []})
            assert invalid.value.code == -32602
            assert await rpc("_history/import", {"token": peer}) == {"sessionId": _handle(peer)}
            assert not deleting.done()
        finally:
            release.set()
            await deleting
        assert not session_directory(state_path("sessions"), token).exists()
        assert await rpc("_history/import", params) == imported


@pytest.mark.asyncio
async def test_delete_requires_one_explicit_target(tmp_path):
    async with wire_agent(tmp_path) as (rpc, host, _, _):
        sid = await new(rpc, tmp_path)
        with pytest.raises(ValueError, match="exactly one"):
            await host._delete_sessions()
        with pytest.raises(ValueError, match="exactly one"):
            await host._delete_sessions(session_id=sid, cwd=str(tmp_path))
        with pytest.raises(TypeError):
            await host._delete_sessions(str(tmp_path))
        assert not host._delete_owners
        assert host._sessions[sid].agent.session_log.path.exists()


@pytest.mark.asyncio
async def test_delete_legacy_id_matching_another_project_cwd(tmp_path):
    work = tmp_path / "project"
    async with wire_agent(tmp_path) as (rpc, host, _, _):
        sid = await new(rpc, work)
        legacy = SessionLog.create(state_path("sessions"), session_id=str(work), cwd=tmp_path)
        legacy.close()
        assert await delete(rpc, _handle(str(work))) == {}
        assert not legacy.path.exists()
        assert host._sessions[sid].agent.session_log.path.exists()
        assert await rpc("_session/delete_by_cwd", {"cwd": str(work)}) == {"deletedCount": 1}


@pytest.mark.asyncio
async def test_delete_on_wire_keeps_workspace_and_rejects_all_restores(tmp_path):
    work = tmp_path / "project"
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        info = await rpc("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        assert info["agentCapabilities"]["sessionCapabilities"]["delete"] == {}
        sid = await new(rpc, work, scheduleTaskId="scheduled")
        peer = await new(rpc, work)
        upload, artifact = work / "uploads" / "data.csv", work / "report.md"
        upload.parent.mkdir(exist_ok=True)
        upload.write_text("source")
        artifact.write_text("output")
        for handle in (sid, peer):
            await prompt(rpc, handle, turnId="T1")
        await asyncio.gather(*tuple(host._session_title_tasks.values()))
        store = host._sessions[sid].agent.session_log
        other = host._sessions[peer]
        count = len(requests)
        assert await rpc("session/delete", {"sessionId": sid, "_meta": {"session_id": peer}}) == {}
        assert sid not in host._sessions and store._handle.closed
        assert not store.path.parent.exists()
        assert await delete(rpc, sid) == {}
        assert [s["sessionId"] for s in (await rpc("session/list", {}))["sessions"]] == [peer]
        assert upload.read_text() == "source" and artifact.read_text() == "output"
        assert host._sessions[peer] is other and len(requests) == count

    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        params = {"sessionId": sid, "cwd": str(work), "mcpServers": []}
        for method, meta in [
            ("session/resume", {"replayFrom": {"type": "cursor"}, "replayRequestId": "page"}),
            ("session/resume", {}), ("session/load", {}),
        ]:
            with pytest.raises(RequestError) as error:
                await rpc(method, {**params, "_meta": meta})
            assert error.value.data["code"] == "UNKNOWN_SESSION_ID"
        with pytest.raises(RequestError) as error:
            await prompt(rpc, sid, turnId="T2")
        assert error.value.data["code"] == "SESSION_RESUME_REQUIRED"
        assert not store.path.parent.exists() and not requests
        assert await delete(rpc, sid) == {}


@pytest.mark.asyncio
async def test_busy_is_local_and_force_cannot_cancel_prompt(tmp_path):
    started, release = asyncio.Event(), asyncio.Event()

    async def respond(req):
        if req.headers.get("X-RACCOON-Call-Kind") != "title_generate":
            started.set()
            await release.wait()
        return completion(req, LLMProvider.OPENAI)

    async with wire_agent(tmp_path, respond=respond) as (rpc, host, _, _):
        sid, peer = await new(rpc, tmp_path), await new(rpc, tmp_path)
        task = asyncio.create_task(prompt(rpc, sid, turnId="T1"))
        try:
            await asyncio.wait_for(started.wait(), 5)
            with pytest.raises(RequestError) as busy:
                await rpc("session/delete", {"sessionId": sid, "_meta": {"force": True}})
            assert busy.value.code == -32010 and busy.value.data["code"] == "SESSION_BUSY"
            assert await delete(rpc, peer) == {}
            assert not task.done() and host._sessions[sid].agent.session_log.path.exists()
        finally:
            release.set()
            reply = await task
        assert reply["stopReason"] == "end_turn"
        await asyncio.gather(*tuple(host._session_title_tasks.values()))
        assert await delete(rpc, sid) == {}


@pytest.mark.asyncio
async def test_idle_agent_cannot_delete_outstanding_device_work(tmp_path):
    async with wire_agent(tmp_path) as (rpc, host, _, _):
        sid = await new(rpc, tmp_path, device={"version": 1})
        pending_device_result(host, sid)
        state = host._sessions[sid]
        assert not state.device_delegations.pending
        with pytest.raises(RequestError) as busy:
            await delete(rpc, sid)
        assert busy.value.data["code"] == "SESSION_BUSY"
        assert host._sessions[sid] is state and state.agent.session_log.path.exists()
        assert state.device_delegations.operations["op"]["status"] == "accepted"


@pytest.mark.asyncio
async def test_recovered_tree_checks_all_writers_before_deleting(tmp_path):
    primary, recovered = state_path("sessions"), state_path("recovered-sessions")
    root = "desktop-recovery-90eb2590-5c6f-473c-9178-5caf9f6bd821"
    sid = _handle(root)
    for directory, key, parent in [(recovered, root, None), (primary, "child", root), (primary, "peer", None)]:
        SessionLog.create(directory, session_id=key, cwd=tmp_path, parent_session=parent).close()
    writer = SessionLog.create(recovered, session_id="nested", cwd=tmp_path, parent_session="child")
    directories = [session_directory(recovered, root), session_directory(primary, "child"), writer.path.parent]
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        try:
            with pytest.raises(RequestError) as busy:
                await delete(rpc, sid)
            assert busy.value.data["code"] == "SESSION_BUSY"
            assert all((path / "session.jsonl").exists() for path in directories)
        finally:
            writer.close()
        with pytest.raises(RequestError) as hidden:
            await delete(rpc, _handle("child"))
        assert hidden.value.code == -32002
        assert await delete(rpc, sid) == {}
        assert not any(path.exists() for path in directories)
        assert session_directory(primary, "peer").exists()
        assert not host._sessions and not requests


@pytest.mark.asyncio
async def test_busy_child_keeps_idle_parent_bound(tmp_path):
    async with wire_agent(tmp_path) as (rpc, host, _, _):
        sid = await new(rpc, tmp_path)
        state = host._sessions[sid]
        parent = state.agent.session_log
        child = SessionLog.create(state_path("sessions"), session_id="child", cwd=tmp_path, parent_session=sid)
        try:
            with pytest.raises(RequestError) as busy:
                await delete(rpc, sid)
            assert busy.value.data["code"] == "SESSION_BUSY"
            assert host._sessions[sid] is state and not parent._handle.closed
        finally:
            child.close()
        assert await delete(rpc, sid) == {}
        assert not parent.path.exists() and not child.path.exists()


@pytest.mark.asyncio
async def test_dormant_session_is_not_reopened_by_delete_or_next_prompt(tmp_path):
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        host._MAX_IDLE_SESSIONS = 1
        sid = await new(rpc, tmp_path)
        await new(rpc, tmp_path)
        await asyncio.gather(*tuple(host._retirements.values()))
        assert sid in host._dormant
        assert await delete(rpc, sid) == {}
        assert sid not in host._dormant and sid not in host._sessions
        with pytest.raises(RequestError) as missing:
            await prompt(rpc, sid, turnId="next")
        assert missing.value.data["code"] == "SESSION_RESUME_REQUIRED"
        assert not requests


@pytest.mark.asyncio
async def test_busy_page_and_delete_exclude_each_other_without_blocking_peer(tmp_path, monkeypatch):
    import box_agent.acp as acp

    async with wire_agent(tmp_path) as (rpc, host, _, _):
        sid, peer = await new(rpc, tmp_path), await new(rpc, tmp_path)
        await prompt(rpc, sid, turnId="T1")
        await asyncio.gather(*tuple(host._session_title_tasks.values()))
        params = {"sessionId": sid, "cwd": str(tmp_path), "mcpServers": []}
        page = {**params, "_meta": {"replayFrom": {"type": "cursor"}, "replayRequestId": "page"}}
        ready, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()

        def stall(func):
            def call(*args, **kwargs):
                loop.call_soon_threadsafe(ready.set)
                assert release.wait(10)
                return func(*args, **kwargs)
            return call

        with monkeypatch.context() as patch:
            patch.setattr(acp, "history_page", stall(acp.history_page))
            task = asyncio.create_task(rpc("session/resume", page))
            try:
                await asyncio.wait_for(ready.wait(), 4)
                with pytest.raises(RequestError) as busy:
                    await delete(rpc, sid)
                assert busy.value.data["code"] == "SESSION_BUSY"
            finally:
                release.set()
                await task
        ready.clear()
        release.clear()
        monkeypatch.setattr(acp, "collect_session_tree", stall(acp.collect_session_tree))
        task = asyncio.create_task(delete(rpc, sid))
        try:
            await asyncio.wait_for(ready.wait(), 4)
            for method, fields in [
                ("session/resume", page), ("session/load", params), ("session/resume", params),
                ("session/set_title", {"sessionId": sid, "title": "race"}),
                ("session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "race"}]}),
            ]:
                with pytest.raises(RequestError) as busy:
                    await rpc(method, fields)
                assert busy.value.data["code"] == "SESSION_BUSY"
            assert (await prompt(rpc, peer, turnId="T2"))["stopReason"] == "end_turn"
        finally:
            release.set()
            assert await task == {}


@pytest.mark.asyncio
async def test_delete_retries_failed_log_close_without_reopening_session(tmp_path, monkeypatch):
    async with wire_agent(tmp_path) as (rpc, host, _, _):
        sid, peer = await new(rpc, tmp_path), await new(rpc, tmp_path)
        state = host._sessions[sid]
        store = state.agent.session_log
        close = store.close
        attempts = 0

        def fail_once():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError("temporary log close failure")
            close()

        monkeypatch.setattr(store, "close", fail_once)
        with pytest.raises(RequestError) as error:
            await delete(rpc, sid)
        assert error.value.data["code"] == "SESSION_STORAGE_UNAVAILABLE"
        assert host._sessions[sid] is state and store.path.exists()
        with pytest.raises(SessionLogInUseError):
            SessionLog.open(store.path.parent.parent, session_id=sid, cwd=tmp_path)
        with pytest.raises(RequestError) as busy:
            await prompt(rpc, sid, turnId="blocked")
        assert busy.value.data["code"] == "SESSION_BUSY"
        assert (await prompt(rpc, peer, turnId="peer"))["stopReason"] == "end_turn"
        assert await delete(rpc, sid) == {}
        assert attempts == 2 and store._handle.closed and sid not in host._sessions
        assert not store.path.parent.exists()
        assert await delete(rpc, sid) == {}


@pytest.mark.asyncio
async def test_retry_after_physical_cleanup_failure(tmp_path, monkeypatch):
    from box_agent.acp import session_deletion

    def denied(path):
        raise PermissionError("cleanup failed")

    async with wire_agent(tmp_path) as (rpc, host, _, _):
        sid = await new(rpc, tmp_path)
        directory = host._sessions[sid].agent.session_log.path.parent
        with monkeypatch.context() as patch:
            patch.setattr(session_deletion.shutil, "rmtree", denied)
            with pytest.raises(RequestError) as error:
                await delete(rpc, sid)
            assert error.value.data["code"] == "SESSION_STORAGE_UNAVAILABLE"
        assert not directory.exists()
        assert list(directory.parent.glob(".deleting-*"))
        assert await delete(rpc, sid) == {}
        assert not list(directory.parent.glob(".deleting-*"))


@pytest.mark.asyncio
async def test_refuse_mismatched_project_and_log_symlinks(tmp_path):
    root = state_path("sessions")
    async with wire_agent(tmp_path) as (rpc, host, _, _):
        sid = await new(rpc, tmp_path)
        parent = host._sessions[sid].agent.session_log.path
        child = SessionLog.create(root, session_id="other", cwd=tmp_path / "other", parent_session=sid)
        child.close()
        with pytest.raises(RequestError) as conflict:
            await delete(rpc, sid)
        assert conflict.value.data["code"] == "SESSION_LOG_CORRUPTED"
        assert child.path.exists() and parent.exists()
        link = session_directory(root, "alias")
        link.symlink_to(parent.parent, target_is_directory=True)
        with pytest.raises(RequestError):
            await delete(rpc, _handle("alias"))
        assert parent.exists() and link.is_symlink()


@pytest.mark.asyncio
async def test_delete_persists_across_stdio_process_restart():
    repository = Path(__file__).resolve().parents[1]
    (repository / "workspace").mkdir(exist_ok=True)
    with TemporaryDirectory(dir=repository / "workspace") as directory:
        workspace = Path(directory) / "files"
        workspace.mkdir()
        for first in (True, False):
            probe = AcpHostProbe(
                command=[sys.executable, "-m", "tests.desktop_runtime_fixture"],
                cwd=repository,
                env={"BOX_AGENT_DESKTOP_TEST_ROOT": directory, "BOX_AGENT_DESKTOP_TEST_FILE_INPUTS": "1"},
                timeout_s=30,
            )
            await probe.start()
            try:
                info = await probe.initialize()
                assert info["agentCapabilities"]["sessionCapabilities"]["delete"] == {}
                if first:
                    sid = await probe.session_new(cwd=str(workspace))
                    peer = await probe.session_new(cwd=str(workspace))
                    for handle in (sid, peer):
                        await probe.request("session/set_title", {"sessionId": handle, "title": "test"})
                        await probe.session_prompt(handle, "first turn", meta={"turnId": "T1"})
                else:
                    before = await probe.request("session/list", {"cwd": str(workspace)})
                    assert [item["sessionId"] for item in before["sessions"]] == [peer]
                assert await delete(probe.request, sid) == {}
                result = await probe.request("session/list", {"cwd": str(workspace)})
                assert [item["sessionId"] for item in result["sessions"]] == [peer]
                if not first:
                    await probe.request("session/resume", {"sessionId": peer, "cwd": str(workspace), "mcpServers": []})
                    await probe.session_prompt(peer, "second turn", meta={"turnId": "T2"})
            finally:
                await probe.stop()
