"""Actual kernel exit and immediate continuation through the ACP subprocess."""

import asyncio
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time

from acp import spawn_agent_process, text_block
import psutil


async def test_kernel_stop_reaps_process_and_both_same_directory_sessions_continue():
    repository = Path(__file__).resolve().parents[1]
    workspace = repository / "workspace"
    workspace.mkdir(exist_ok=True)
    updates = []

    class Client:
        async def session_update(self, session_id, update, **kwargs):
            updates.append({"session_id": session_id, "update": update.model_dump(mode="json")})

    with TemporaryDirectory(prefix="kernel-stop-", dir=workspace) as directory:
        root = Path(directory)
        env = os.environ | {"BOX_AGENT_DESKTOP_TEST_ROOT": directory, "PYTHONUTF8": "1",
                            "BOX_AGENT_SANDBOX_PYTHON": sys.executable}
        evidence = {"same_cwd": True, "model": "synthetic", "kernel": "real ipykernel"}
        with (root / "stderr.log").open("wb") as stderr:
            async with spawn_agent_process(
                Client(), sys.executable, "-m", "tests.kernel_stop_runtime_fixture",
                cwd=repository, env=env, transport_kwargs={"stderr": stderr},
            ) as (conn, process):
                await conn.initialize(protocol_version=1)
                a = (await conn.new_session(cwd=directory, mcp_servers=[])).session_id
                b = (await conn.new_session(cwd=directory, mcp_servers=[])).session_id
                evidence["agent_pid"] = process.pid

                async def prompt(session, mode):
                    return await conn.prompt(session_id=session, prompt=[text_block("fixture:" + mode)])

                turn = asyncio.create_task(prompt(a, "kernel_stop"))

                async def started():
                    marker = root / "kernel_stop.pid"
                    while not marker.exists() or not marker.read_text():
                        if turn.done():
                            raise AssertionError(f"Kernel did not start: {await turn}; {updates}")
                        await asyncio.sleep(0.03)
                    return psutil.Process(int(marker.read_text()))

                try:
                    child = await asyncio.wait_for(started(), 25)
                    evidence["old_kernel_pid"] = child.pid
                    assert child.is_running() and not turn.done()
                    evidence["b_before_stop"] = (await asyncio.wait_for(prompt(b, "normal"), 5)).stop_reason
                    begin = time.monotonic()
                    await conn.cancel(session_id=a, cancelReason="user")
                    response = await asyncio.wait_for(turn, 6)
                    evidence["cancel_ms"] = round((time.monotonic() - begin) * 1000)
                    evidence["cancel_response"] = response.model_dump(mode="json")
                    assert response.stop_reason == "cancelled"
                    # Start both continuations without waiting for the old PID.
                    resumed, peer = await asyncio.wait_for(asyncio.gather(
                        prompt(a, "kernel_resume"), prompt(b, "kernel_peer")), 25)
                    assert resumed.stop_reason == peer.stop_reason == "end_turn"
                    evidence["a_resume"] = resumed.stop_reason
                    evidence["b_resume"] = peer.stop_reason
                    evidence["new_a_kernel_pid"] = int((root / "kernel_resume.pid").read_text())
                    evidence["b_kernel_pid"] = int((root / "kernel_peer.pid").read_text())
                    assert len({child.pid, evidence["new_a_kernel_pid"], evidence["b_kernel_pid"]}) == 3

                    async def old_exited():
                        while child.is_running():
                            await asyncio.sleep(0.03)

                    await asyncio.wait_for(old_exited(), 6)
                    evidence["old_kernel_exited"] = True
                    failed_cell = await asyncio.wait_for(prompt(a, "kernel_error"), 10)
                    assert failed_cell.stop_reason == "end_turn"
                    failed_updates = [
                        item["update"] for item in updates
                        if item["session_id"] == a and item["update"].get("status") == "failed"
                    ]
                    content = json.dumps(failed_updates[-1]["content"])
                    assert "saved row 21" in content and "ValueError: bad input" in content
                    assert process.returncode is None
                    assert evidence["b_before_stop"] == "end_turn"
                finally:
                    if not turn.done():
                        await conn.cancel(session_id=a, cancelReason="user")
                    await asyncio.wait_for(asyncio.gather(turn, return_exceptions=True), 8)
                    if destination := os.environ.get("BOX_AGENT_KERNEL_TEST_EVIDENCE"):
                        evidence["updates"] = updates
                        Path(destination).write_text(json.dumps(evidence, indent=2), encoding="utf-8")
