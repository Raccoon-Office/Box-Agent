"""ACP v1 session/set_title on the pinned SDK's actual JSON-RPC transport."""

import asyncio
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from acp import RequestError

from box_agent.schema import LLMProvider
from tests.acp_host.probe import AcpHostProbe
from tests.test_acp_org_billing import completion, new, prompt, wire_agent


async def rename(rpc, sid, title):
    return await rpc("session/set_title", {"sessionId": sid, "title": title})


@pytest.mark.asyncio
async def test_manual_title_during_prompt_wins_over_inflight_generation(tmp_path):
    chat, generating, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    updates = []

    async def respond(req):
        (generating if req.headers.get("X-RACCOON-Call-Kind") == "title_generate" else chat).set()
        await release.wait()
        return completion(req, LLMProvider.OPENAI)

    async with wire_agent(tmp_path, respond=respond, on_update=updates.append) as (rpc, host, requests, _):
        info = await rpc("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        assert info["protocolVersion"] == 1
        caps = info["agentCapabilities"]["sessionCapabilities"]
        assert all(caps[key] == {} for key in ("list", "close", "resume", "title"))
        assert caps["delete"] == {}
        sid = await new(rpc, tmp_path)
        state = host._sessions[sid]
        task = asyncio.create_task(prompt(rpc, sid, turnId="T1"))
        try:
            await asyncio.wait_for(asyncio.gather(chat.wait(), generating.wait()), 5)
            assert await rename(rpc, sid, "  项目日报  ") == {"title": "项目日报"}
            assert not task.done() and host._sessions[sid] is state
        finally:
            release.set()
            reply = await task
        assert reply["stopReason"] == "end_turn"
        await asyncio.gather(*tuple(host._session_title_tasks.values()))
        assert [p for p in updates if p["update"]["sessionUpdate"] == "session_info_update"] == [
            {"sessionId": sid, "update": {"sessionUpdate": "session_info_update", "title": "项目日报"}}
        ]
        assert [e["data"]["title"] for e in state.agent.session_log.events_of_type("session/title")] == ["项目日报"]
        assert len(requests) == 2


@pytest.mark.asyncio
async def test_rename_closed_session_and_restore_after_restart(tmp_path):
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        sid = await new(rpc, tmp_path, scheduleTaskId="schedule")
        await prompt(rpc, sid, turnId="T1")
        await asyncio.gather(*tuple(host._session_title_tasks.values()))
        original = (await rpc("session/list", {}))["sessions"][0]
        assert original["title"] == "ok"
        await rename(rpc, sid, "周报")
        await rpc("session/close", {"sessionId": sid})
        count = len(requests)
        assert await rename(rpc, sid, "月报") == {"title": "月报"}
        assert sid not in host._sessions and len(requests) == count
        for old in ("周报", "ok"):
            assert not (await rpc("session/list", {"_meta": {"title": old}}))["sessions"]

    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        assert (await rpc("session/list", {"_meta": {"title": "月报"}}))["sessions"] == [
            {**original, "title": "月报"}
        ]
        params = {"sessionId": sid, "cwd": str(tmp_path), "mcpServers": []}
        await rpc("session/resume", {**params, "_meta": {"replayFrom": {"type": "cursor"}, "replayRequestId": "page-1"}})
        assert sid not in host._sessions
        await rpc("session/resume", params)
        assert host._sessions[sid].session_title.title == "月报"
        assert not requests
        assert (await prompt(rpc, sid, turnId="T2"))["stopReason"] == "end_turn"
        assert len(requests) == 1


@pytest.mark.asyncio
async def test_title_validation_and_empty_session_do_not_trigger_generation(tmp_path):
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        sid = await new(rpc, tmp_path)
        for fields in ({}, {"title": None}, {"title": 1}, {"title": "  "}, {"title": "a\nb"}, {"title": "x" * 129}):
            with pytest.raises(RequestError) as error:
                await rpc("session/set_title", {"sessionId": sid, **fields})
            assert error.value.code == -32602
        with pytest.raises(RequestError) as error:
            await rename(rpc, "019b4d31-7b01-7000-8000-000000000001", "unknown")
        assert error.value.code == -32002
        assert await rpc("session/set_title", {
            "sessionId": sid, "title": "自定义", "_meta": {"session_id": "other", "title": "override"},
        }) == {"title": "自定义"}
        assert not (await rpc("session/list", {}))["sessions"]
        assert (await prompt(rpc, sid, turnId="T1"))["stopReason"] == "end_turn"
        assert len(requests) == 1
        assert (await rpc("session/list", {}))["sessions"][0]["title"] == "自定义"


@pytest.mark.asyncio
async def test_recovered_writer_contention_and_child_isolation(tmp_path):
    from box_agent.acp.session_query import _handle
    from box_agent.session_log import SessionLog
    from box_agent.user_paths import state_path

    root = state_path("recovered-sessions")
    raw = "desktop-recovery-90eb2590-5c6f-473c-9178-5caf9f6bd821"
    sid = _handle(raw)
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        writer = SessionLog.create(root, session_id=raw, cwd=tmp_path)
        try:
            with pytest.raises(RequestError) as busy:
                await rename(rpc, sid, "locked")
            assert busy.value.data["code"] == "SESSION_BUSY"
            assert not list(writer.events_of_type("session/title"))
        finally:
            writer.close()
        child = SessionLog.create(root, session_id="child", cwd=tmp_path, parent_session=raw)
        child.close()
        with pytest.raises(RequestError) as hidden:
            await rename(rpc, _handle("child"), "hidden")
        assert hidden.value.code == -32002
        assert await rename(rpc, sid, "已恢复") == {"title": "已恢复"}
        assert not host._sessions and not requests
        await rpc("session/load", {"sessionId": sid, "cwd": str(tmp_path), "mcpServers": []})
        assert host._sessions[sid].session_title.title == "已恢复"


@pytest.mark.asyncio
async def test_failed_write_does_not_publish_and_notification_failure_does_not_undo_title(tmp_path, monkeypatch):
    import box_agent.acp as acp

    updates = asyncio.Queue()
    async with wire_agent(tmp_path, on_update=updates.put_nowait) as (rpc, host, _, _):
        sid = await new(rpc, tmp_path)
        state = host._sessions[sid]

        def fail_write(*args):
            raise PermissionError("test")

        async def fail_notify(**kwargs):
            raise BrokenPipeError("test")

        with monkeypatch.context() as patch:
            patch.setattr(acp, "save_manual_title", fail_write)
            with pytest.raises(RequestError) as error:
                await rename(rpc, sid, "未保存")
            assert error.value.data["code"] == "SESSION_STORAGE_UNAVAILABLE"
            assert state.session_title is None and state.auto_title_pending
            assert updates.empty()
        with monkeypatch.context() as patch:
            patch.setattr(host._conn, "session_update", fail_notify)
            assert await rename(rpc, sid, "已保存") == {"title": "已保存"}
            assert not state.title_delivered
        await rpc("session/resume", {"sessionId": sid, "cwd": str(tmp_path), "mcpServers": []})
        notification = await asyncio.wait_for(updates.get(), 3)
        assert notification["update"]["title"] == "已保存"


@pytest.mark.asyncio
async def test_title_survives_stdio_process_restart():
    repository = Path(__file__).resolve().parents[1]
    (repository / "workspace").mkdir(exist_ok=True)
    with TemporaryDirectory(dir=repository / "workspace") as directory:
        await _check_restart(Path(directory), repository)


async def _check_restart(tmp_path, repository):
    workspace = tmp_path / "files"
    workspace.mkdir()
    for first in (True, False):
        probe = AcpHostProbe(
            command=[sys.executable, "-m", "tests.desktop_runtime_fixture"],
            cwd=repository,
            env={"BOX_AGENT_DESKTOP_TEST_ROOT": str(tmp_path), "BOX_AGENT_DESKTOP_TEST_FILE_INPUTS": "1"},
            timeout_s=30,
        )
        await probe.start()
        try:
            info = await probe.initialize()
            assert info["agentCapabilities"]["sessionCapabilities"]["title"] == {}
            if first:
                sid = await probe.session_new(cwd=str(workspace))
                await probe.session_prompt(sid, "first turn", meta={"turnId": "T1"})
                assert await rename(probe.request, sid, "跨进程") == {"title": "跨进程"}
            else:
                result = await probe.request("session/list", {"cwd": str(workspace), "_meta": {"title": "跨进程"}})
                assert [(item["sessionId"], item["title"]) for item in result["sessions"]] == [(sid, "跨进程")]
        finally:
            await probe.stop()


@pytest.mark.asyncio
async def test_cancel_during_commit_keeps_manual_title_and_other_session_responsive(tmp_path, monkeypatch):
    import threading

    import box_agent.acp as acp

    entered, release = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    save = acp.save_manual_title

    def blocked(store, title):
        if title == "first":
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(10)
        save(store, title)

    monkeypatch.setattr(acp, "save_manual_title", blocked)
    async with wire_agent(tmp_path) as (rpc, host, requests, _):
        sid, peer = await new(rpc, tmp_path), await new(rpc, tmp_path)
        task = asyncio.create_task(host.set_session_title(sid, "first"))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            task.cancel()
            with pytest.raises(RequestError) as busy:
                await rpc("session/close", {"sessionId": sid})
            assert busy.value.data["code"] == "SESSION_BUSY"
            assert await rename(rpc, peer, "other") == {"title": "other"}
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        state = host._sessions[sid]
        assert not state.auto_title_pending and state.session_title.title == "first"
        assert (await prompt(rpc, sid, turnId="T1"))["stopReason"] == "end_turn"
        await asyncio.gather(*tuple(host._session_title_tasks.values()))
        assert len(requests) == 1
        assert (await rpc("session/list", {}))["sessions"][0]["title"] == "first"
