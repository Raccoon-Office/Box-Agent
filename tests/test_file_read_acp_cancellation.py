"""A real ACP child preserves same-workspace peers while a file read retires."""

import asyncio
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from acp import spawn_agent_process, text_block


async def test_cancelled_slow_file_read_allows_peer_and_resume_before_worker_exit():
    repository = Path(__file__).resolve().parents[1]
    workspace = repository / "workspace"
    workspace.mkdir(exist_ok=True)
    updates = []

    class Client:
        async def session_update(self, session_id, update, **kwargs):
            updates.append({"session_id": session_id, "update": update.model_dump(mode="json")})

    with TemporaryDirectory(prefix="file-stop-", dir=workspace) as directory:
        root = Path(directory)
        (root / "synthetic-slow.txt").write_text("synthetic read body\n", encoding="utf-8")
        env = os.environ | {
            "BOX_AGENT_DESKTOP_TEST_ROOT": directory, "PYTHONUTF8": "1",
            "BOX_AGENT_DESKTOP_TEST_FILE_INPUTS": "1",
        }
        async with spawn_agent_process(
            Client(), sys.executable, "-m", "tests.file_read_runtime_fixture",
            cwd=repository, env=env, transport_kwargs={"stderr": asyncio.subprocess.DEVNULL},
        ) as (conn, process):
            await conn.initialize(protocol_version=1)
            first = (await conn.new_session(cwd=directory, mcp_servers=[])).session_id
            peer = (await conn.new_session(cwd=directory, mcp_servers=[])).session_id

            async def prompt(session, mode):
                return await conn.prompt(session_id=session, prompt=[text_block("fixture:" + mode)])

            turn = asyncio.create_task(prompt(first, "file_read_cancel"))

            async def marker(name):
                while not (root / name).exists():
                    if name == "file-reader-started" and turn.done():
                        raise AssertionError(f"Read finished before gate: {await turn}")
                    await asyncio.sleep(0.02)

            def cleanup_completed():
                return any(
                    item["session_id"] == first
                    and (item["update"].get("field_meta") or item["update"].get("_meta") or {}).get("cleanup_complete")
                    for item in updates
                )

            evidence = {"same_cwd": True, "pid": process.pid}
            try:
                await asyncio.wait_for(marker("file-reader-started"), 15)
                evidence["peer_before_cancel"] = (await asyncio.wait_for(prompt(peer, "normal"), 6)).stop_reason
                await conn.cancel(session_id=first, cancelReason="user")
                response = await asyncio.wait_for(turn, 5)
                evidence["cancel_response"] = response.model_dump(mode="json")
                assert response.stop_reason == "cancelled"
                assert response.field_meta["cleanup_pending"] is True
                assert not cleanup_completed()
                assert not (root / "file-reader-exited").exists()
                evidence["peer_after_cancel"] = (await asyncio.wait_for(prompt(peer, "normal"), 6)).stop_reason
                evidence["first_resume_before_worker_exit"] = (
                    await asyncio.wait_for(prompt(first, "normal"), 6)
                ).stop_reason
                assert evidence["peer_before_cancel"] == "end_turn"
                assert evidence["peer_after_cancel"] == "end_turn"
                assert evidence["first_resume_before_worker_exit"] == "end_turn"
                assert not (root / "file-reader-exited").exists()
                assert not cleanup_completed()
                (root / "file-reader-release").touch()
                await asyncio.wait_for(marker("file-reader-exited"), 5)

                async def cleanup_notification():
                    while not cleanup_completed():
                        await asyncio.sleep(0.02)

                await asyncio.wait_for(cleanup_notification(), 5)
                evidence["cleanup_complete_after_worker_exit"] = True
                evidence["process_still_running"] = process.returncode is None
                assert process.returncode is None
            finally:
                (root / "file-reader-release").touch()
                if not turn.done():
                    await conn.cancel(session_id=first)
                await asyncio.wait_for(asyncio.gather(turn, return_exceptions=True), 5)
                if destination := os.environ.get("BOX_AGENT_FILE_TEST_EVIDENCE"):
                    evidence["lifecycle"] = [json.loads(line) for line in (root / "lifecycle.jsonl").read_text().splitlines()]
                    Path(destination).write_text(json.dumps(evidence, indent=2), encoding="utf-8")
