"""A stalled session deletion cannot own the ACP shutdown caller."""

import asyncio
import sys
import threading
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from acp import RequestError

from box_agent.session_log import SessionLog, SessionLogInUseError, session_directory
from tests.acp_host.probe import AcpHostProbe
from tests.test_acp_org_billing import new, wire_agent


def _serve_stalled_delete(phase):
    """Run the real stdio server with a disk call that never returns."""
    import gc
    import os
    import time
    import weakref

    import box_agent.acp as acp
    from tests.desktop_runtime_fixture import main

    root = Path(os.environ["BOX_AGENT_DESKTOP_TEST_ROOT"])
    acp.BoxACPAgent._DELETE_SHUTDOWN_TIMEOUT_SECONDS = 0.5
    release = acp.BoxACPAgent._release_server_resources
    adapter = None

    async def observe(self, resources):
        nonlocal adapter
        adapter = weakref.ref(self)
        resources.callback((root / "released").touch)
        await release(self, resources)

    acp.BoxACPAgent._release_server_resources = observe

    def stall(*args, **kwargs):
        (root / "blocked").touch()
        threading.Event().wait()

    if phase == "scan":
        acp.collect_session_tree = stall
    elif phase == "retire":
        SessionLog.close = stall
    else:
        rename = Path.rename

        def intercept(path, target):
            if target.parent.name.startswith(".deleting-"):
                stall()
            return rename(path, target)

        Path.rename = intercept
    main()
    # asyncio.run has cancelled and joined its tasks. Hold the process alive
    # briefly so the parent can verify OS lock ownership after loop teardown.
    gc.collect()
    assert adapter() is not None and adapter()._delete_owners
    (root / "drained").touch()
    for _ in range(500):
        if (root / "checked").exists():
            return
        time.sleep(0.01)
    raise AssertionError("parent did not confirm writer ownership")


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["scan", "retire", "detach"])
async def test_stdio_eof_exits_with_stalled_delete(phase):
    repo = Path(__file__).resolve().parents[1]
    (repo / "workspace").mkdir(exist_ok=True)
    with TemporaryDirectory(dir=repo / "workspace") as directory:
        root = Path(directory)
        work = root / "files"
        sessions = root / "profile" / "sessions"
        probe = AcpHostProbe(
            command=[sys.executable, "-c", "from tests.test_acp_delete_shutdown import "
                     f"_serve_stalled_delete; _serve_stalled_delete({phase!r})"],
            cwd=repo, env={"BOX_AGENT_DESKTOP_TEST_ROOT": directory}, timeout_s=20,
        )
        await probe.start()
        try:
            await probe.initialize()
            sid = await probe.session_new(cwd=str(work))
            proc = probe._proc
            if phase == "retire":
                delete = probe.request("_session/delete_by_cwd", {"cwd": str(work)})
            else:
                delete = probe.request("session/delete", {"sessionId": sid})
            request = asyncio.create_task(delete)
            try:
                for _ in range(500):
                    if (root / "blocked").exists() or request.done():
                        break
                    await asyncio.sleep(0.01)
                assert (root / "blocked").exists() and not request.done()
                proc.stdin.close()
                for _ in range(400):
                    if (root / "drained").exists() or proc.returncode is not None:
                        break
                    await asyncio.sleep(0.01)
                assert (root / "drained").exists(), probe.stderr_text
                assert not (root / "released").exists()
                with pytest.raises(SessionLogInUseError):
                    SessionLog.open(sessions, session_id=sid, cwd=work)
                (root / "checked").touch()
                # No terminate/kill fallback until after the assertion.
                assert await asyncio.wait_for(proc.wait(), 4) == 0
                assert session_directory(sessions, sid).exists()
                SessionLog.open(sessions, session_id=sid, cwd=work).close()
            finally:
                request.cancel()
                await asyncio.gather(request, return_exceptions=True)
        finally:
            await probe.stop()


@pytest.mark.asyncio
async def test_cancelled_delete_keeps_disk_reservation_and_allows_peer(tmp_path, monkeypatch):
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()
    async with wire_agent(tmp_path) as (rpc, host, _, _):
        sid = await new(rpc, tmp_path)
        peer = await new(rpc, tmp_path)
        directory = host._sessions[sid].agent.session_log.path.parent
        rename = Path.rename

        def blocked(path, target):
            if path == directory:
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(8)
            return rename(path, target)

        monkeypatch.setattr(Path, "rename", blocked)
        waiter = asyncio.create_task(host.delete_session(sid))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiter
            assert await rpc("session/set_title", {"sessionId": peer, "title": "peer"}) == {"title": "peer"}
            assert sid in host._session_bindings_in_progress
            with pytest.raises(SessionLogInUseError):
                SessionLog.open(directory.parent, session_id=sid, cwd=tmp_path)
        finally:
            release.set()
            await asyncio.wait_for(asyncio.gather(*host._delete_owners, return_exceptions=True), 3)
        assert sid not in host._session_bindings_in_progress and not directory.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["scan", "retire", "detach"])
async def test_shutdown_bounds_delete_without_releasing_writer(tmp_path, monkeypatch, phase):
    import box_agent.acp as acp

    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()

    def block():
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(8)

    async with wire_agent(tmp_path) as (rpc, host, _, _):
        monkeypatch.setattr(host, "_DELETE_SHUTDOWN_TIMEOUT_SECONDS", 0.05)
        sid = await new(rpc, tmp_path)
        state = host._sessions[sid]
        store = state.agent.session_log
        if phase == "scan":
            collect = acp.collect_session_tree

            def stalled(*args):
                block()
                return collect(*args)

            monkeypatch.setattr(acp, "collect_session_tree", stalled)
        elif phase == "retire":
            close = store.close

            def stalled():
                block()
                close()

            monkeypatch.setattr(store, "close", stalled)
        else:
            rename = Path.rename

            def stalled(path, target):
                if path == store.path.parent:
                    block()
                return rename(path, target)

            monkeypatch.setattr(Path, "rename", stalled)

        if phase == "scan":
            request = rpc("session/delete", {"sessionId": sid})
        else:
            request = rpc("_session/delete_by_cwd", {"cwd": str(tmp_path)})
        deleting = asyncio.create_task(request)
        try:
            await asyncio.wait_for(entered.wait(), 3)
            await asyncio.wait_for(asyncio.gather(host.aclose(), host.aclose()), 1)
            assert not deleting.done()
            assert not host._plugin_runtime._closed
            assert sid in host._session_bindings_in_progress
            with pytest.raises(SessionLogInUseError):
                SessionLog.open(store.path.parent.parent, session_id=sid, cwd=tmp_path)
            with pytest.raises(RequestError) as closing:
                await rpc("session/delete", {"sessionId": sid})
            assert closing.value.data["code"] == "AGENT_CLOSING"
        finally:
            release.set()
            result, = await asyncio.gather(deleting, return_exceptions=True)
        if phase == "scan":
            assert isinstance(result, RequestError) and result.data["code"] == "AGENT_CLOSING"
            assert store.path.exists()
        else:
            assert result == {"deletedCount": 1}
            assert not store.path.exists()
        await asyncio.wait_for(host.aclose(), 2)
        assert host._plugin_runtime._closed and store._handle.closed
        assert not host._session_bindings_in_progress and not host._sessions


@pytest.mark.asyncio
async def test_disconnect_does_not_join_stalled_delete_or_release_shared_resources(tmp_path, monkeypatch):
    from contextlib import AsyncExitStack

    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()
    resources = AsyncExitStack()
    closed = asyncio.Event()
    resources.callback(closed.set)
    async with wire_agent(tmp_path) as (rpc, host, _, _):
        monkeypatch.setattr(host, "_DELETE_SHUTDOWN_TIMEOUT_SECONDS", 0.05)
        sid = await new(rpc, tmp_path)
        store = host._sessions[sid].agent.session_log
        rename = Path.rename

        def stalled(path, target):
            if path == store.path.parent:
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(8)
            return rename(path, target)

        monkeypatch.setattr(Path, "rename", stalled)
        deleting = asyncio.create_task(rpc("session/delete", {"sessionId": sid}))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            await asyncio.wait_for(host.aclose(), 1)
            await asyncio.wait_for(host._conn.close(), 1)
            await host._release_server_resources(resources)
            assert not closed.is_set() and sid in host._session_bindings_in_progress
            with pytest.raises(SessionLogInUseError):
                SessionLog.open(store.path.parent.parent, session_id=sid, cwd=tmp_path)
        finally:
            release.set()
            deleting.cancel()
            await asyncio.gather(deleting, return_exceptions=True)
        await asyncio.wait_for(closed.wait(), 3)
        assert not host._delete_owners and not host._session_bindings_in_progress
        assert not store.path.exists() and host._plugin_runtime._closed


@pytest.mark.asyncio
async def test_cancelled_delete_waiter_leaves_retirement_in_charge(tmp_path, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    async with wire_agent(tmp_path) as (rpc, host, _, _):
        monkeypatch.setattr(host, "_DELETE_SHUTDOWN_TIMEOUT_SECONDS", 0.05)
        sid = await new(rpc, tmp_path)
        state = host._sessions[sid]
        store = state.agent.session_log
        close = state.aclose
        calls = 0

        async def stalled():
            nonlocal calls
            calls += 1
            entered.set()
            await release.wait()
            await close()

        monkeypatch.setattr(state, "aclose", stalled)
        deleting = asyncio.create_task(host.delete_session(sid))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            deleting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await deleting
            await asyncio.wait_for(host.aclose(), 1)
            assert calls == 1 and sid in host._retirements and not store._handle.closed
            with pytest.raises(SessionLogInUseError):
                SessionLog.open(store.path.parent.parent, session_id=sid, cwd=tmp_path)
        finally:
            release.set()
        await asyncio.wait_for(host.aclose(), 2)
        assert calls == 1 and not host._sessions and not host._delete_owners
        assert store._handle.closed and store.path.exists()
