"""Old-turn cleanup and liveness probes never bind or interrupt a new turn."""

import asyncio
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import pytest

from box_agent.acp import RequestError
from box_agent.run_control import RunControl
from tests.test_acp_cancel_recovery import prompt
from tests.test_acp_history_edit import CaptureLLM, adapter
from tests.acp_host.probe import AcpHostProbe, RpcError


@pytest.mark.asyncio
async def test_cleanup_extensions_and_force_close_use_real_sdk_wire_names():
    repository = Path(__file__).resolve().parents[1]
    workspace = repository / "workspace"
    workspace.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="cleanup-sdk-", dir=workspace) as directory:
        tmp_path = Path(directory)
        files = tmp_path / "files"
        files.mkdir()
        probe = AcpHostProbe(
            command=[sys.executable, "-m", "tests.desktop_runtime_fixture"], cwd=repository,
            env={"BOX_AGENT_DESKTOP_TEST_ROOT": str(tmp_path)}, timeout_s=10,
        )
        await probe.start()
        try:
            try:
                init = await probe.initialize()
            except RpcError as error:
                pytest.fail(f"{error}: {probe.stderr_text}")
            assert init["_meta"]["session_cancel_recovery"]["ping"] == 1
            assert (await probe.request("_session/ping", {"nonce": "wire-1"}))["nonce"] == "wire-1"
            session = await probe.session_new(cwd=str(files))
            await probe.session_prompt(session, "normal", meta={"turnId": "wire-turn"})
            await probe.notify("session/cancel", {"sessionId": session})
            closed = await probe.request("session/close", {
                "sessionId": session, "_meta": {"force": True, "turn_id": "wire-turn"},
            })
            assert closed["_meta"]["turn_id"] == "wire-turn"
            retried = await probe.request("_session/retry_cleanup", {
                "sessionId": session, "turn_id": "wire-turn",
            })
            assert retried["status"] in {"running", "complete"}
            with pytest.raises(RpcError) as error:
                await probe.request("_session/retry_cleanup", {"sessionId": "foreign", "turn_id": "wire-turn"})
            assert error.value.data["code"] == "UNKNOWN_CANCELLED_TURN"
        finally:
            await probe.stop()


@pytest.mark.asyncio
async def test_ping_replies_without_session_binding_or_model_work(tmp_path, monkeypatch):
    host = adapter(tmp_path, CaptureLLM())

    async def forbidden(*args, **kwargs):
        raise AssertionError("ping must not bind or initialize a session")

    monkeypatch.setattr(host, "_bound_session", forbidden)
    host._waking_prompts["busy"] = ("turn", asyncio.Event())
    try:
        result = await asyncio.wait_for(
            host.ext_method("session/ping", {"nonce": "probe-1", "sessionId": "busy"}), 0.1,
        )
        assert result == {"nonce": "probe-1", "accepting": True}
        assert host._llm.requests == []
        for value in (None, "", [], "x" * 129):
            with pytest.raises(RequestError):
                await host.ext_method("session/ping", {"nonce": value})
    finally:
        host._waking_prompts.clear()
        await host.aclose()


@pytest.mark.asyncio
async def test_cleanup_retry_required_before_each_replacement(tmp_path, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    monkeypatch.setattr("box_agent.acp._CANCELLED_CLEANUP_RETRY_DELAYS", (60,))
    host = adapter(tmp_path, CaptureLLM())
    failures = {"t1": True, "t2": True}
    notices = []

    async def capture(**kwargs):
        if isinstance(kwargs["update"].field_meta, dict):
            notices.append(kwargs["update"].field_meta)

    host._conn.session_update = capture
    try:
        session = await host.new_session(str(tmp_path), session_id="same")
        for turn in ("t1", "t2"):
            await prompt(host, session, turn, turn)
            old = host._sessions[session.session_id]
            old.cancelled = True
            old.run_handle._control = RunControl()
            close = old.aclose

            async def cleanup(turn=turn, close=close):
                if failures[turn]:
                    raise OSError("resource exit unconfirmed")
                await close()

            monkeypatch.setattr(old, "aclose", cleanup)
            host._start_cancelled_retirement(session.session_id, old)
            await host._wait_for_retirement(session.session_id)
            await asyncio.gather(*tuple(host._cancelled_session_cleanup))
            with pytest.raises(RequestError) as error:
                await prompt(host, session, "too early", "next")
            assert error.value.data["code"] == "SESSION_BUSY"
            with pytest.raises(RequestError) as error:
                await host.resume_session(str(tmp_path), session.session_id)
            assert error.value.data["code"] == "SESSION_BUSY"

            with monkeypatch.context() as identity:
                identity.setattr(host._config.agent, "memory_user_id", "foreign-host")
                with pytest.raises(RequestError):
                    await host.ext_method("session/retry_cleanup", {
                        "sessionId": session.session_id, "turn_id": turn,
                    })
            failures[turn] = False
            result = await host.ext_method("session/retry_cleanup", {
                "sessionId": session.session_id, "turn_id": turn,
            })
            assert result["status"] in {"running", "complete"}
            attempt = host._retired_cleanups[(session.session_id, turn)].requested_attempt
            await host.ext_method("session/retry_cleanup", {
                "sessionId": session.session_id, "turn_id": turn,
            })
            assert host._retired_cleanups[(session.session_id, turn)].requested_attempt is attempt
            await asyncio.gather(*tuple(host._cancelled_session_cleanup))
        await prompt(host, session, "newest", "t3")
        newest = host._sessions[session.session_id]
        host._waking_prompts[session.session_id] = ("t3", asyncio.Event())
        host._session_bindings_in_progress["same"] = (session.session_id,)
        for turn in ("t1", "t2"):
            repeated = await host.ext_method("session/retry_cleanup", {
                "sessionId": session.session_id, "turn_id": turn,
            })
            assert repeated["status"] == "complete"
            assert host._sessions[session.session_id] is newest
        assert any(n.get("cleanup_failed") for n in notices)
        assert {n["turnId"] for n in notices if n.get("cleanup_complete")} == {"t1", "t2"}
        with pytest.raises(RequestError):
            await host.ext_method("session/retry_cleanup", {
                "sessionId": "foreign", "turn_id": "t1",
            })
    finally:
        failures.update(t1=False, t2=False)
        host._waking_prompts.clear()
        host._session_bindings_in_progress.clear()
        await host.aclose()
