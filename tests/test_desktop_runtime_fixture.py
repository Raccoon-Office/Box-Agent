"""Deterministic desktop scenarios also run through real ACP stdio in CI."""

import asyncio
from contextlib import suppress
import json
import os
from pathlib import Path
import signal
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

import pytest

from tests.acp_host.probe import (
    AcpHostProbe, RpcError, collect_session_updates, message_text_from_updates,
)
from acp_eval.transport import _send


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["notification", "posix_pipe", "windows_pipe"])
async def test_desktop_progress_timeout_preserves_the_turn_and_peer_session(fault):
    if fault == "posix_pipe" and os.name == "nt":
        pytest.skip("POSIX stdout writer")
    workspace = Path(__file__).resolve().parents[1] / "workspace"
    workspace.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="desktop-progress-", dir=workspace) as directory:
        root = Path(directory)
        timing_log = root / "box-agent-stdout-write-timing.log"
        env = {
            "BOX_AGENT_DESKTOP_TEST_ROOT": str(root),
            "BOX_AGENT_HOME": str(root / "profile"),
            "BOX_AGENT_DESKTOP_TEST_UPDATE_TIMEOUT": "1.5",
            "BOX_AGENT_LOG_FORMAT": "json",
            "PYTHONUTF8": "1",
        }
        if fault == "windows_pipe":
            env["BOX_AGENT_DESKTOP_TEST_WINDOWS_STDOUT"] = "1"
            env["BOX_AGENT_ACP_STDIO_TIMING"] = json.dumps({
                "traceId": str(uuid4()),
                "writeLogPath": str(timing_log),
            })
        probe = AcpHostProbe(command=[sys.executable, "-m", "tests.desktop_runtime_fixture"],
                             cwd=root, env=env, timeout_s=10)
        await probe.start()
        process = probe._proc
        responses, updates = {}, []

        async def send_prompt(request_id, session, mode):
            await _send(process, probe._protocol, {
                "jsonrpc": "2.0", "id": request_id, "method": "session/prompt",
                "params": {"sessionId": session, "prompt": [{"type": "text", "text": f"fixture:{mode}"}]},
            })

        async def wait_for_marker(name):
            while not (root / name).exists():
                assert process.returncode is None
                await asyncio.sleep(0.01)

        async def read_results():
            while len(responses) < 2:
                eof, frame = await probe._reader.read_frame(deadline=None)
                assert not eof and not probe._protocol.parse_errors
                if frame is None:
                    continue
                if frame.get("method") == "session/update":
                    updates.append(frame["params"])
                elif frame.get("id") in (900, 901):
                    responses[frame["id"]] = frame

        try:
            await probe.request("initialize", {
                "protocolVersion": 1,
                "clientCapabilities": {"_meta": {"boxAgentDisplayUpdates": {"version": 1}}},
            })
            first = await probe.session_new(cwd=str(root / "profile/workspaces/first"))
            peer = await probe.session_new(cwd=str(root / "profile/workspaces/peer"))
            await send_prompt(900, first, "progress_wait" if fault == "notification" else "progress_pipe")
            marker = "progress-send-started" if fault == "notification" else "progress-send-cancelled"
            await asyncio.wait_for(wait_for_marker(marker), 5)
            if fault == "posix_pipe":
                assert (root / "stdout-paused").exists()
            await send_prompt(901, peer, "normal")
            await asyncio.wait_for(read_results(), 8)
            if fault == "notification":
                assert list(responses) == [901, 900]
            assert responses[901]["result"]["stopReason"] == "end_turn"
            assert "error" not in responses[900], responses[900]
            result = responses[900]["result"]
            assert result["stopReason"] == "end_turn"
            assert result["_meta"]["completed"] is True
            assert result["_meta"]["usage"]["totalTokens"] == 36
            first_updates = [item["update"] for item in updates if item["sessionId"] == first]
            assert "PROGRESS_FIXTURE_COMPLETED" in message_text_from_updates(first_updates)
            tool_ids = {item["toolCallId"] for item in first_updates if item["sessionUpdate"] == "tool_call"}
            assert any(
                item["sessionUpdate"] == "tool_call_update" and item.get("toolCallId") in tool_ids
                and item.get("status") == "completed"
                for item in first_updates
            )
            records = [json.loads(line) for line in (root / "results.jsonl").read_text().splitlines()]
            first_run = next(record for record in records if record["session_id"] == first)
            assert first_run["status"] == "completed"
            assert [execution["tool"] for execution in first_run["executions"]] == ["fixture_count"]
            lifecycle = [json.loads(line) for line in (root / "lifecycle.jsonl").read_text().splitlines()]
            assert sum(item["event"] == "progress_send_started" for item in lifecycle) == 1
            log = [json.loads(line) for line in probe.stderr_text.splitlines() if line.startswith("{")]
            timeouts = [item for item in log if item.get("event") == "session/update_timeout"]
            assert len(timeouts) == 1
            assert timeouts[0]["payload_type"] == "turn_usage" and timeouts[0]["best_effort"] is True
            assert (await probe.session_prompt(first, "fixture:progress_normal"))["stopReason"] == "end_turn"
            assert any(
                isinstance(item.get("rawOutput"), dict) and item["rawOutput"].get("type") == "turn_usage"
                for item in collect_session_updates(probe.drain_notifications())
            )
        finally:
            drain = asyncio.create_task(process.stdout.read())
            try:
                await probe.stop()
            finally:
                await asyncio.wait_for(drain, 3)
        if fault == "windows_pipe":
            timings = [json.loads(line.removeprefix("ACP_STDOUT_TIMING "))
                       for line in timing_log.read_text().splitlines()]
            assert any(item["event"] == "wait_cancelled" and item["waitAt"] == "write_completion"
                       and item["threadStartedAfterMs"] is not None and item["writeReturnedAfterMs"] is None
                       for item in timings)


@pytest.mark.asyncio
@pytest.mark.parametrize("finish", ["approve", "cancel"])
async def test_desktop_fixture_busy_error_preserves_original_prompt(finish):
    workspace = Path(__file__).resolve().parents[1] / "workspace"
    workspace.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="desktop-overlap-", dir=workspace) as directory:
        root = Path(directory)
        probe = AcpHostProbe(
            command=[sys.executable, "-m", "tests.desktop_runtime_fixture"], cwd=root,
            env={"BOX_AGENT_DESKTOP_TEST_ROOT": str(root), "BOX_AGENT_HOME": str(root / "profile"),
                 "PYTHONUTF8": "1"}, timeout_s=10,
        )
        await probe.start()
        process = probe._proc

        async def read_until(predicate):
            while True:
                eof, message = await probe._reader.read_frame(deadline=None)
                assert not eof, "ACP exited while the original prompt was active"
                assert not probe._protocol.parse_errors
                if message and predicate(message):
                    return message

        try:
            await probe.initialize()
            session = await probe.session_new(cwd=str(root / "profile/workspaces/test"))
            await _send(process, probe._protocol, {
                "jsonrpc": "2.0", "id": 900, "method": "session/prompt",
                "params": {"sessionId": session,
                           "prompt": [{"type": "text", "text": "fixture:permission"}]},
            })
            permission = await asyncio.wait_for(read_until(
                lambda m: m.get("method") == "session/request_permission",
            ), 5)
            supplement = {"sessionId": session, "text": "keep supplement", "injectionId": "keep"}
            assert (await probe.request("_inject", supplement))["ok"] is True
            with pytest.raises(RpcError) as raised:
                await probe.session_prompt(session, "fixture:normal")
            assert raised.value.code == -32010
            assert raised.value.data == {"code": "SESSION_BUSY", "sessionId": session}
            assert "Wait for it to finish" in raised.value.message
            assert "wait for cancellation to complete" in raised.value.message
            assert (await probe.request("_inject", supplement))["deduplicated"] is True
            assert (await probe.request("_inject", {
                "sessionId": session, "text": "new supplement", "injectionId": "new",
            }))["ok"] is True
            if finish == "approve":
                option = next(o["optionId"] for o in permission["params"]["options"]
                              if o["kind"] == "allow_once")
                await _send(process, probe._protocol, {
                    "jsonrpc": "2.0", "id": permission["id"],
                    "result": {"outcome": {"outcome": "selected", "optionId": option}},
                })
            else:
                await probe.notify("session/cancel", {"sessionId": session})
            response = await asyncio.wait_for(read_until(lambda m: m.get("id") == 900), 5)
            assert "error" not in response
            assert response["result"]["stopReason"] == ("end_turn" if finish == "approve" else "cancelled")
            record = json.loads((root / "results.jsonl").read_text().splitlines()[-1])
            assert len(record["executions"]) == (1 if finish == "approve" else 0)
            assert (await probe.session_prompt(session, "fixture:normal"))["_meta"]["ok"] is True
            process.stdin.close()
            assert await asyncio.wait_for(process.wait(), 5) == 0
            lifecycle = [json.loads(line) for line in (root / "lifecycle.jsonl").read_text().splitlines()]
            assert any(r["event"] == "adapter_closed" and r["active_runs"] == 0 for r in lifecycle)
            assert any(r["event"] == "llm_closed" for r in lifecycle)
            assert not probe._protocol.parse_errors
        finally:
            await probe.stop()
        assert "Task exception was never retrieved" not in probe.stderr_text
        assert "Task was destroyed" not in probe.stderr_text


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["normal", "slow", "oversize", "timeout", "budget", "nested"])
async def test_desktop_fixture_reports_real_run_outcome(mode):
    workspace = Path(__file__).resolve().parents[1] / "workspace"
    workspace.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="desktop-fixture-", dir=workspace) as directory:
        root = Path(directory)
        probe = AcpHostProbe(
            command=[sys.executable, "-m", "tests.desktop_runtime_fixture"], cwd=root,
            env={"BOX_AGENT_DESKTOP_TEST_ROOT": str(root), "BOX_AGENT_HOME": str(root / "profile"),
                 "PYTHONUTF8": "1"}, timeout_s=20,
        )
        await probe.start()
        try:
            await probe.initialize()
            session = await probe.session_new(cwd=str(root / "profile/workspaces/test"))
            if mode in {"oversize", "timeout"}:
                with pytest.raises(RpcError) as raised:
                    await probe.session_prompt(session, f"fixture:{mode}")
                assert raised.value.code == -32603
            else:
                response = await probe.session_prompt(session, f"fixture:{mode}")
                assert response["stopReason"] == "end_turn"
            record = json.loads((root / "results.jsonl").read_text(encoding="utf-8").splitlines()[-1])
            assert record["scenario"] == mode
            if mode in {"oversize", "timeout"}:
                assert record["status"] == "failed"
                assert record["error"]["code"] == {
                    "oversize": "RUN_EVENT_TOO_LARGE", "timeout": "RUN_EVENT_CONSUMER_TIMEOUT",
                }[mode]
            else:
                assert record["status"] == "completed"
            if mode == "slow":
                text = message_text_from_updates(collect_session_updates(probe.drain_notifications()))
                assert text == "".join(f"piece-{index};" for index in range(40))
            if mode in {"budget", "nested"}:
                assert len(record["executions"]) == 3
            if mode == "nested":
                assert sorted(item["tool"] for item in record["executions"]) == [
                    "fixture_count", "fixture_nested", "fixture_nested",
                ]
        finally:
            await probe.stop()


@pytest.mark.asyncio
async def test_request_cleanup_preserves_interleaved_sessions_and_host_permissions():
    workspace = Path(__file__).resolve().parents[1] / "workspace"
    workspace.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="desktop-rpc-state-", dir=workspace) as directory:
        root = Path(directory)
        probe = AcpHostProbe(
            command=[sys.executable, "-m", "tests.desktop_runtime_fixture"], cwd=root,
            env={"BOX_AGENT_DESKTOP_TEST_ROOT": str(root), "BOX_AGENT_HOME": str(root / "profile"),
                 "PYTHONUTF8": "1"}, timeout_s=10,
        )
        await probe.start()
        process = probe._proc

        async def read_until(predicate):
            while True:
                eof, message = await probe._reader.read_frame(deadline=None)
                assert not eof
                assert not probe._protocol.parse_errors
                if message and predicate(message):
                    return message

        async def waiting_permission(session, request_id):
            await _send(process, probe._protocol, {
                "jsonrpc": "2.0", "id": request_id, "method": "session/prompt",
                "params": {"sessionId": session,
                           "prompt": [{"type": "text", "text": "fixture:permission"}]},
            })
            return await asyncio.wait_for(read_until(
                lambda m: m.get("method") == "session/request_permission",
            ), 5)

        try:
            await probe.initialize()
            cwd = str(root / "profile/workspaces/test")
            handles = {}
            for product in ("a", "b", "c", "d"):
                handles[product] = await probe.session_new(cwd=cwd)
                response = await probe.session_prompt(handles[product], f"fixture:normal seed-{product}")
                assert response["stopReason"] == "end_turn"

            # Two independent host callbacks remain live while other sessions run.
            permission_a = await waiting_permission(handles["a"], 900)
            permission_d = await waiting_permission(handles["d"], 901)
            assert permission_a["id"] != permission_d["id"]
            response = await probe.session_prompt(handles["b"], "fixture:normal continuation-b")
            assert response["stopReason"] == "end_turn"
            with pytest.raises(RpcError) as raised:
                await probe.session_prompt(handles["c"], "fixture:oversize")
            assert raised.value.code == -32603
            assert (await probe.ext_request("inject", {
                "sessionId": handles["a"], "text": "supplement-a", "injectionId": "a-1",
            }))["ok"]
            state = await probe.ext_request("fixture_rpc_state")
            assert state["outgoing_requests"] == 2
            assert set(state["sessions"]) == set(handles.values())

            # Complete in reverse order; approval must reach D, cancellation A.
            option = next(o["optionId"] for o in permission_d["params"]["options"]
                          if o["kind"] == "allow_once")
            await _send(process, probe._protocol, {
                "jsonrpc": "2.0", "id": permission_d["id"],
                "result": {"outcome": {"outcome": "selected", "optionId": option}},
            })
            response = await asyncio.wait_for(read_until(lambda m: m.get("id") == 901), 5)
            assert response["result"]["stopReason"] == "end_turn"
            await probe.session_cancel(handles["a"])
            response = await asyncio.wait_for(read_until(lambda m: m.get("id") == 900), 5)
            assert response["result"]["stopReason"] == "cancelled"
            # Cancellation retires the ID even when the host never replies.
            state = await probe.ext_request("fixture_rpc_state")
            assert state["outgoing_requests"] == 0
            # A host reply arriving after cancellation is harmless.
            await _send(process, probe._protocol, {
                "jsonrpc": "2.0", "id": permission_a["id"],
                "result": {"outcome": {"outcome": "cancelled"}},
            })

            for index in range(12):
                product = ("a", "b", "c", "d")[index % 4]
                await probe.request("session/resume", {
                    "sessionId": handles[product], "cwd": cwd, "mcpServers": [],
                    "_meta": {"fixture_payload": "x" * (256 * 1024)},
                })
                response = await probe.session_prompt(handles[product], f"fixture:normal resumed-{product}")
                assert response["stopReason"] == "end_turn"

            state = await probe.ext_request("fixture_rpc_state")
            assert len(state["sessions"]) == 4
            for product, handle in handles.items():
                session = state["sessions"][handle]
                assert session["handle"] == handle
                assert any(f"seed-{product}" in text for text in session["users"])
                assert any(f"resumed-{product}" in text for text in session["users"])
                assert not any(f"seed-{peer}" in text for peer in handles if peer != product
                               for text in session["users"])
            process.stdin.close()
            assert await asyncio.wait_for(process.wait(), 5) == 0
            assert not probe._protocol.parse_errors
        finally:
            await probe.stop()
        assert "Task exception was never retrieved" not in probe.stderr_text
        assert "Task was destroyed" not in probe.stderr_text


@pytest.mark.asyncio
async def test_console_interrupt_and_tool_exit_preserve_peer_session_and_host_shutdown():
    # Give ACP a private console so the broadcast below cannot reach pytest.
    bootstrap = """import ctypes
kernel = ctypes.windll.kernel32
kernel.FreeConsole()
assert kernel.AllocConsole()
from tests.desktop_runtime_fixture import main
main()
"""
    workspace = Path(__file__).resolve().parents[1] / "workspace"
    workspace.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="console-owner-", dir=workspace) as directory:
        root = Path(directory)
        args = ["-c", bootstrap] if os.name == "nt" else ["-m", "tests.desktop_runtime_fixture"]
        env = {"BOX_AGENT_DESKTOP_TEST_ROOT": str(root), "PYTHONUTF8": "1",
               "BOX_AGENT_DESKTOP_TEST_SHELL_EXIT": "1"}
        probe = AcpHostProbe(command=[sys.executable, *args], cwd=root, env=env)
        await probe.start()
        try:
            await probe.initialize()
            first = await probe.session_new(cwd=str(root / "profile/workspaces/first"))
            peer = await probe.session_new(cwd=str(root / "profile/workspaces/peer"))
            if os.name == "nt":
                # Without the ACP guard this raises KeyboardInterrupt or exits
                # on CTRL_BREAK_EVENT before the next reply.
                assert await probe.ext_request("fixture_console_interrupt") == {"sent": [True, True]}
            assert (await probe.session_prompt(first, "fixture:shell_exit"))["stopReason"] == "end_turn"
            updates = collect_session_updates(probe.drain_notifications())
            assert any(item.get("status") == "failed" for item in updates)
            assert "Command failed with exit code 23" in message_text_from_updates(updates)
            assert (await probe.session_prompt(peer, "fixture:normal"))["stopReason"] == "end_turn"
            probe._proc.stdin.close()
            assert await asyncio.wait_for(probe._proc.wait(), 5) == 0
            assert not probe._protocol.parse_errors
        finally:
            await probe.stop()


@pytest.mark.asyncio
async def test_relative_parent_denial_preserves_peer_session_over_real_acp():
    workspace = Path(__file__).resolve().parents[1] / "workspace"
    workspace.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="relative-scope-", dir=workspace) as directory:
        root = Path(directory)
        probe = AcpHostProbe(
            command=[sys.executable, "-m", "tests.desktop_runtime_fixture"], cwd=root,
            env={"BOX_AGENT_DESKTOP_TEST_ROOT": str(root), "BOX_AGENT_DESKTOP_TEST_SHELL_EXIT": "1"},
        )
        await probe.start()
        try:
            await probe.initialize()
            sessions = []
            for name in ["first", "peer"]:
                # Product state is deliberately accessible across sessions;
                # use independent task files outside that internal directory.
                cwd = root / "files" / name
                cwd.mkdir(parents=True)
                sessions.append(await probe.session_new(cwd=str(cwd), meta={
                    "permissionMode": "default",
                    "filesystemPolicy": {"sessionWorkspaceRoot": str(cwd),
                                          "filesystemScope": "session_workspace", "allowedDirectories": []},
                }))
            assert (await probe.session_prompt(sessions[0], "fixture:relative_parent"))["stopReason"] == "end_turn"
            updates = collect_session_updates(probe.drain_notifications())
            assert "Access denied:" in message_text_from_updates(updates)
            assert any(update.get("status") == "failed" for update in updates)
            assert (await probe.session_prompt(sessions[1], "fixture:normal"))["stopReason"] == "end_turn"
            assert '"fixture": "normal"' in message_text_from_updates(
                collect_session_updates(probe.drain_notifications()))
            assert probe._proc.returncode is None
            assert not probe._protocol.parse_errors
        finally:
            await probe.stop()


@pytest.mark.asyncio
async def test_cancel_running_bash_reaps_child_and_preserves_both_acp_sessions(request):
    from acp import spawn_agent_process, text_block
    import psutil

    repository = Path(__file__).resolve().parents[1]
    workspace = repository / "workspace"
    workspace.mkdir(exist_ok=True)
    directory = TemporaryDirectory(prefix="shell-stop-", dir=workspace)
    request.addfinalizer(directory.cleanup)
    tmp_path = Path(directory.name)
    first_dir = tmp_path / "first"
    first_dir.mkdir()
    peer_dir = tmp_path / "peer"
    peer_dir.mkdir()
    marker = first_dir / "child.pid"
    (first_dir / "timer.py").write_text(
        "import os, time\nfrom pathlib import Path\n"
        "Path('child.pid').write_text(str(os.getpid()))\ntime.sleep(60)\n"
    )

    class Client:
        async def session_update(self, **kwargs):
            pass

    # The fixture's shell command is ``python timer.py``. Put this interpreter
    # first on PATH so the test does not depend on a system ``python`` (absent on
    # macOS) or on the venv already being on PATH.
    path = os.path.dirname(sys.executable) + os.pathsep + os.environ.get("PATH", "")
    env = os.environ | {"BOX_AGENT_DESKTOP_TEST_ROOT": str(tmp_path), "PYTHONUTF8": "1",
                        "BOX_AGENT_DESKTOP_TEST_SHELL_EXIT": "1", "PATH": path}
    async with spawn_agent_process(
        Client(), sys.executable, "-m", "tests.desktop_runtime_fixture",
        cwd=repository, env=env, transport_kwargs={"stderr": asyncio.subprocess.DEVNULL},
    ) as (conn, process):
        await conn.initialize(protocol_version=1)
        first = (await conn.new_session(cwd=str(first_dir), mcp_servers=[])).session_id
        peer = (await conn.new_session(cwd=str(peer_dir), mcp_servers=[])).session_id

        async def prompt(sid, text):
            return await conn.prompt(session_id=sid, prompt=[text_block(text)])

        task = asyncio.create_task(prompt(first, "fixture:shell_wait"))
        try:
            async def child_ready():
                while not marker.exists() or not marker.read_text():
                    if task.done():
                        pytest.fail(f"Command finished before child startup: {await task}")
                    await asyncio.sleep(.05)
                return psutil.Process(int(marker.read_text()))

            child = await asyncio.wait_for(child_ready(), 15)
            assert (await asyncio.wait_for(prompt(peer, "fixture:normal"), 5)).stop_reason == "end_turn"
            assert child.is_running() and not task.done()
            await conn.cancel(session_id=first, cancelReason="user")
            assert (await asyncio.wait_for(task, 6)).stop_reason == "cancelled"
            assert not child.is_running()
            assert (await asyncio.wait_for(prompt(first, "fixture:normal"), 5)).stop_reason == "end_turn"
            assert process.returncode is None
        finally:
            if not task.done():
                await conn.cancel(session_id=first)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_stop_parallel_subagents_requires_child_cleanup_only_for_same_session():
    from acp import spawn_agent_process, text_block

    repository = Path(__file__).resolve().parents[1]
    workspace = repository / "workspace"
    workspace.mkdir(exist_ok=True)

    class Client:
        async def session_update(self, **kwargs):
            pass

    with TemporaryDirectory(dir=workspace) as directory:
        root = Path(directory)
        env = os.environ | {"BOX_AGENT_DESKTOP_TEST_ROOT": directory, "PYTHONUTF8": "1"}
        async with spawn_agent_process(
            Client(), sys.executable, "-m", "tests.desktop_runtime_fixture", cwd=repository, env=env,
            transport_kwargs={"stderr": asyncio.subprocess.DEVNULL},
        ) as (conn, process):
            await conn.initialize(protocol_version=1)
            a = (await conn.new_session(cwd=directory, mcp_servers=[])).session_id
            b = (await conn.new_session(cwd=directory, mcp_servers=[])).session_id

            async def prompt(session, mode):
                return await conn.prompt(session_id=session, prompt=[text_block("fixture:" + mode)])

            turn = asyncio.create_task(prompt(a, "stop_tree"))

            async def markers(*names):
                while not all((root / name).exists() for name in names):
                    if turn.done():
                        pytest.fail(f"Turn finished before {names}: {await turn}")
                    await asyncio.sleep(0.02)

            try:
                await asyncio.wait_for(markers("model-started", "tool-started"), 20)
                await conn.cancel(session_id=a, cancelReason="user")
                await asyncio.wait_for(markers("model-exited", "tool-stopping"), 3)
                await conn.cancel(session_id=a, cancelReason="user")
                # The logical turn ends even though one child is still cleaning up.
                response = await asyncio.wait_for(turn, 5)
                assert response.stop_reason == "cancelled"
                assert response.field_meta["cleanup_pending"] is True
                following = asyncio.create_task(prompt(a, "normal"))
                assert (await asyncio.wait_for(prompt(b, "normal"), 6)).stop_reason == "end_turn"
                assert not following.done()
                assert not (root / "tool-exited").exists()
                (root / "release-tool").touch()
                assert (await asyncio.wait_for(following, 5)).stop_reason == "end_turn"
                assert (root / "tool-exited").exists()
                assert (await asyncio.wait_for(prompt(a, "normal"), 5)).stop_reason == "end_turn"
                assert process.returncode is None
            finally:
                (root / "release-tool").touch()
                if not turn.done():
                    await conn.cancel(session_id=a)
                await asyncio.wait_for(asyncio.gather(turn, return_exceptions=True), 5)


@pytest.mark.asyncio
async def test_only_same_session_waits_for_cancelled_provider_exit():
    from acp import spawn_agent_process, text_block

    repository = Path(__file__).resolve().parents[1]
    workspace = repository / "workspace"
    workspace.mkdir(exist_ok=True)

    class Client:
        async def session_update(self, **kwargs):
            pass

    with TemporaryDirectory(dir=workspace) as directory:
        root = Path(directory)
        env = os.environ | {"BOX_AGENT_DESKTOP_TEST_ROOT": directory, "PYTHONUTF8": "1"}
        async with spawn_agent_process(
            Client(), sys.executable, "-m", "tests.desktop_runtime_fixture", cwd=repository, env=env,
            transport_kwargs={"stderr": asyncio.subprocess.DEVNULL},
        ) as (conn, process):
            await conn.initialize(protocol_version=1)
            a = (await conn.new_session(cwd=directory, mcp_servers=[])).session_id
            b = (await conn.new_session(cwd=directory, mcp_servers=[])).session_id

            async def prompt(session, mode, turn):
                return await conn.prompt(session_id=session, prompt=[text_block("fixture:" + mode)],
                                         turnId=turn)

            running = asyncio.create_task(prompt(a, "cancel_stuck_provider", "a-old"))

            async def marker(name):
                while not (root / name).exists():
                    if running.done():
                        pytest.fail(f"Old prompt finished before {name}: {await running}")
                    await asyncio.sleep(0.02)

            try:
                await asyncio.wait_for(marker("provider-started"), 20)
                started = asyncio.get_running_loop().time()
                await conn.cancel(session_id=a, cancelReason="user", turnId="a-old")
                await asyncio.wait_for(marker("provider-stopping"), 3)
                assert not running.done()
                assert (await asyncio.wait_for(prompt(b, "normal", "b-first"), 6)).stop_reason == "end_turn"
                # The real ACP server returns the old prompt's cancelled result.
                # No synthetic client reply, session/close or session/resume is used.
                cancelled = await asyncio.wait_for(asyncio.shield(running), 7)
                elapsed = asyncio.get_running_loop().time() - started
                assert 4.8 <= elapsed < 7.5
                assert cancelled.stop_reason == "cancelled"
                assert cancelled.field_meta["cleanup_pending"] is True
                assert (root / "prompt-result-held").exists()
                following = asyncio.create_task(prompt(a, "normal", "a-new"))
                assert (await asyncio.wait_for(prompt(b, "normal", "b-next"), 5)).stop_reason == "end_turn"
                assert not following.done()
                assert not (root / "provider-exited").exists()
                (root / "release-provider").touch()
                assert (await asyncio.wait_for(following, 5)).stop_reason == "end_turn"
                assert (root / "provider-exited").exists()
                assert (await asyncio.wait_for(prompt(a, "normal", "a-third"), 6)).stop_reason == "end_turn"
                assert process.returncode is None
                print({"cancelled_provider_exited_before_next_turn": True,
                       "same_directory_peer_completed": True, "close_or_resume_sent": False,
                       "agent_cancel_reply_seconds": round(elapsed, 3),
                       "shared_agent_pid": process.pid})
            finally:
                (root / "release-provider").touch()
                if not running.done():
                    await conn.cancel(session_id=a, cancelReason="user", turnId="a-old")
                await asyncio.wait_for(asyncio.gather(running, return_exceptions=True), 5)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["idle", "background", "permission", "stream_wait"])
@pytest.mark.parametrize("shutdown", ["eof", "sigterm", "eof_and_sigterm"])
async def test_desktop_fixture_closes_resources_when_host_disconnects(mode, shutdown):
    if shutdown != "eof" and os.name == "nt":
        pytest.skip("Windows terminate() does not deliver a catchable SIGTERM")
    workspace = Path(__file__).resolve().parents[1] / "workspace"
    workspace.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="desktop-shutdown-", dir=workspace) as directory:
        root = Path(directory)
        probe = AcpHostProbe(
            command=[sys.executable, "-m", "tests.desktop_runtime_fixture"], cwd=root,
            env={"BOX_AGENT_DESKTOP_TEST_ROOT": str(root), "BOX_AGENT_HOME": str(root / "profile"),
                 "PYTHONUTF8": "1"}, timeout_s=20,
        )
        await probe.start()
        process = probe._proc
        try:
            await probe.initialize()
            session = await probe.session_new(cwd=str(root / "profile/workspaces/test"))
            if mode == "idle":
                response = await probe.session_prompt(session, "fixture:normal")
                assert response["stopReason"] == "end_turn"
            elif mode == "background":
                await probe.ext_request("fixture_start_jobs", {"sessionId": session})
            else:
                await _send(process, probe._protocol, {
                    "jsonrpc": "2.0", "id": 900, "method": "session/prompt",
                    "params": {"sessionId": session,
                               "prompt": [{"type": "text", "text": f"fixture:{mode}"}]},
                })

                async def wait_for_active_request():
                    while True:
                        eof, message = await probe._reader.read_frame(deadline=None)
                        assert not eof, "ACP exited before the test reached an active request"
                        if mode == "permission" and message.get("method") == "session/request_permission":
                            return
                        update = message.get("params", {}).get("update", {})
                        if mode == "stream_wait" and update.get("content", {}).get("text") == "STREAM_WAIT_READY":
                            return

                await asyncio.wait_for(wait_for_active_request(), 5)
            assert process.returncode is None
            if shutdown in {"eof", "eof_and_sigterm"}:
                process.stdin.close()
            if shutdown in {"sigterm", "eof_and_sigterm"}:
                process.send_signal(signal.SIGTERM)
            # Assert natural completion before probe.stop() can send TERM/KILL.
            assert await asyncio.wait_for(process.wait(), 5) == 0, probe.stderr_text
            records = [json.loads(line) for line in (root / "lifecycle.jsonl").read_text().splitlines()]
            if mode == "background":
                assert sorted((r["label"], r["cause"]) for r in records if r["event"] == "job_cancelled") == [
                    ("default", "shutdown"), ("session", "shutdown"),
                ]
            assert [r for r in records if r["event"] == "adapter_closed"] == [{
                "event": "adapter_closed", "remaining_sessions": 0,
                "closed_sessions": True, "active_runs": 0,
            }]
            assert sum(r["event"] == "llm_closed" for r in records) == 1
            if mode == "stream_wait":
                assert sum(r["event"] == "stream_closed" for r in records) == 1
            assert not probe._protocol.parse_errors
        finally:
            await probe.stop()
        assert "Task was destroyed" not in probe.stderr_text
        assert "Task exception was never retrieved" not in probe.stderr_text


@pytest.mark.asyncio
@pytest.mark.parametrize("phase,existing", [
    ("close", True), ("browser", True), ("initialization", True),
    ("initialization", False),
])
@pytest.mark.parametrize("shutdown", ["eof", "eof_and_sigterm"])
async def test_desktop_fixture_shutdown_settles_inflight_session_creation(phase, existing, shutdown):
    if shutdown != "eof" and os.name == "nt":
        pytest.skip("Windows terminate() does not deliver a catchable SIGTERM")
    workspace = Path(__file__).resolve().parents[1] / "workspace"
    workspace.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="desktop-binding-shutdown-", dir=workspace) as directory:
        root = Path(directory)
        probe = AcpHostProbe(
            command=[sys.executable, "-m", "tests.desktop_runtime_fixture"], cwd=root,
            env={"BOX_AGENT_DESKTOP_TEST_ROOT": str(root), "BOX_AGENT_HOME": str(root / "profile"),
                 "BOX_AGENT_DESKTOP_TEST_BINDING_PHASE": phase, "PYTHONUTF8": "1"},
            timeout_s=10,
        )
        await probe.start()
        process = probe._proc
        try:
            await probe.initialize()
            params = {"cwd": str(root / "profile/workspaces/test"), "mcpServers": []}
            method = "session/new"
            if existing:
                created = await probe.request(method, params)
                params["sessionId"] = created["sessionId"]
                method = "session/resume"
            await _send(process, probe._protocol, {
                "jsonrpc": "2.0", "id": 900, "method": method,
                "params": {**params, "_meta": {"fixture_block_binding": True}},
            })

            async def wait_for_binding():
                while not (root / "binding-waiting").exists():
                    assert process.returncode is None
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(wait_for_binding(), 5)
            process.stdin.close()
            if shutdown == "eof_and_sigterm":
                with suppress(ProcessLookupError):
                    process.send_signal(signal.SIGTERM)
            assert await asyncio.wait_for(process.wait(), 5) == 0
            records = [json.loads(line) for line in (root / "lifecycle.jsonl").read_text().splitlines()]
            assert sum(r["event"] == "binding_wait_closed" for r in records) == 1
            assert [r for r in records if r["event"] == "binding_shutdown"] == [{
                "event": "binding_shutdown", "creating": 0, "binding": 0,
                "opening": 0, "plugin_sessions": 0,
            }]
            assert sum(r["event"] == "adapter_closed" for r in records) == 1
            assert sum(r["event"] == "llm_closed" for r in records) == 1
            assert not probe._protocol.parse_errors
        finally:
            await probe.stop()
        assert "KeyError" not in probe.stderr_text
        assert "Task was destroyed" not in probe.stderr_text
        assert "Task exception was never retrieved" not in probe.stderr_text


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["oversized_stdin", "stdout_pressure"])
@pytest.mark.parametrize("shutdown", ["eof", "sigterm"])
async def test_desktop_fixture_exits_after_transport_failure(mode, shutdown):
    if os.name == "nt":
        pytest.skip("POSIX pipe backpressure and catchable SIGTERM regression")
    from box_agent.acp.stdio_compat import _READ_LIMIT

    workspace = Path(__file__).resolve().parents[1] / "workspace"
    workspace.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="desktop-transport-", dir=workspace) as directory:
        root = Path(directory)
        hold_shutdown = mode == "oversized_stdin" and shutdown == "sigterm"
        probe = AcpHostProbe(
            command=[sys.executable, "-m", "tests.desktop_runtime_fixture"], cwd=root,
            env={"BOX_AGENT_DESKTOP_TEST_ROOT": str(root), "BOX_AGENT_HOME": str(root / "profile"),
                 "PYTHONUTF8": "1",
                 "BOX_AGENT_DESKTOP_TEST_HOLD_SHUTDOWN": "1" if hold_shutdown else "0"}, timeout_s=20,
        )
        await probe.start()
        process = probe._proc
        try:
            await probe.initialize()
            session = await probe.session_new(cwd=str(root / "profile/workspaces/test"))
            if mode == "oversized_stdin":
                text = "x" * (_READ_LIMIT + 1)
            else:
                text = "fixture:stdout_pressure"
            with suppress(BrokenPipeError, ConnectionResetError):
                await _send(process, probe._protocol, {
                    "jsonrpc": "2.0", "id": 900, "method": "session/prompt",
                    "params": {"sessionId": session, "prompt": [{"type": "text", "text": text}]},
                })
            marker = "shutdown-waiting" if hold_shutdown else "stdout-paused"
            if hold_shutdown or mode == "stdout_pressure":
                async def wait_for_transport_state():
                    while not (root / marker).exists():
                        assert process.returncode is None
                        await asyncio.sleep(0.01)

                await asyncio.wait_for(wait_for_transport_state(), 5)
            if shutdown == "eof":
                process.stdin.close()
            elif process.returncode is None:
                process.send_signal(signal.SIGTERM)
            if hold_shutdown:
                # Oversized input already initiates shutdown. Deliver SIGTERM
                # before cleanup removes its handler, not during interpreter exit.
                (root / "shutdown-release").touch()

            # Process.wait() also waits for buffered stdout to drain. Observe
            # OS exit without consuming stdout or sending fallback signals.
            async def wait_for_exit():
                while process.returncode is None:
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(wait_for_exit(), 5)
            assert process.returncode == 0, probe.stderr_text
            records = [json.loads(line) for line in (root / "lifecycle.jsonl").read_text().splitlines()]
            assert [r for r in records if r["event"] == "adapter_closed"] == [{
                "event": "adapter_closed", "remaining_sessions": 0,
                "closed_sessions": True, "active_runs": 0,
            }]
            assert sum(r["event"] == "llm_closed" for r in records) == 1
        finally:
            if hold_shutdown:
                (root / "shutdown-release").touch()
            # Release buffered pipe data only after the natural-exit assertion.
            drain = asyncio.create_task(process.stdout.read())
            try:
                await asyncio.wait_for(probe.stop(), 8)
            finally:
                if process.returncode is None:
                    process.kill()
                await asyncio.wait_for(process.wait(), 3)
                await asyncio.wait_for(drain, 3)
        assert "Task was destroyed" not in probe.stderr_text
        assert "Task exception was never retrieved" not in probe.stderr_text


@pytest.mark.asyncio
async def test_required_update_survives_19s_stdout_stall_and_peer_can_reply(request):
    """Use the production deadlines and an actual full pipe, without a paid model."""
    workspace = Path(__file__).resolve().parents[1] / "workspace"
    workspace.mkdir(exist_ok=True)
    directory = TemporaryDirectory(prefix="desktop-stall-", dir=workspace)
    request.addfinalizer(directory.cleanup)
    tmp_path = Path(directory.name)
    probe = AcpHostProbe(
        command=[sys.executable, "-m", "tests.desktop_runtime_fixture"], cwd=tmp_path,
        env={"BOX_AGENT_DESKTOP_TEST_ROOT": str(tmp_path), "BOX_AGENT_HOME": str(tmp_path / "profile"),
             "BOX_AGENT_LOG_FORMAT": "json", "PYTHONUTF8": "1"}, timeout_s=10,
    )
    await probe.start()
    process = probe._proc
    try:
        await probe.initialize()
        first = await probe.session_new(cwd=str(tmp_path / "profile/workspaces/first"))
        peer = await probe.session_new(cwd=str(tmp_path / "profile/workspaces/peer"))
        await _send(process, probe._protocol, {
            "jsonrpc": "2.0", "id": 900, "method": "session/prompt",
            "params": {"sessionId": first, "prompt": [{"type": "text", "text": "fixture:required_pipe"}]},
        })
        # Queue another session while the 512 KiB frame is still blocking stdout.
        await asyncio.sleep(17)
        await _send(process, probe._protocol, {
            "jsonrpc": "2.0", "id": 901, "method": "session/prompt",
            "params": {"sessionId": peer, "prompt": [{"type": "text", "text": "fixture:required_pipe"}]},
        })
        await asyncio.sleep(2)
        updates = {first: [], peer: []}

        async def read_responses():
            pending = {900, 901}
            while pending:
                eof, frame = await probe._reader.read_frame()
                assert not eof and not probe._protocol.parse_errors
                if not frame:
                    continue
                if frame.get("method") == "session/update":
                    updates[frame["params"]["sessionId"]].append(frame["params"]["update"])
                if frame.get("id") in pending:
                    assert "error" not in frame, frame.get("error")
                    assert frame["result"]["stopReason"] == "end_turn"
                    pending.remove(frame["id"])

        await asyncio.wait_for(read_responses(), 8)
        for messages in updates.values():
            assert message_text_from_updates(messages) == "".join(f"piece-{i};" for i in range(40))
    finally:
        drain = asyncio.create_task(process.stdout.read())
        try:
            await probe.stop()
        finally:
            await asyncio.wait_for(drain, 3)
    records = [json.loads(line) for line in probe.stderr_text.splitlines() if line.startswith("{")]
    events = [r["event"] for r in records if r.get("update_type") == "agent_message_chunk"
              and r.get("session_id") == first]
    assert events == ["session/update_slow", "session/update_recovered"]
