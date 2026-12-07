"""Host render-tool grants do not expand document access or block peer ACP sessions."""

import asyncio
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import pytest

from tests.acp_host.probe import (
    AcpHostProbe, collect_session_updates, message_text_from_updates,
)
from acp_eval.transport import _send


@pytest.mark.skipif(os.name == "nt", reason="The executable fixture uses a POSIX shell script")
@pytest.mark.parametrize("external_input", [False, True])
async def test_render_tool_permission_preserves_document_scope_and_peer_session(external_input):
    workspace = Path(__file__).resolve().parents[1] / "workspace"
    workspace.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="libreoffice-acp-", dir=workspace) as directory:
        root = Path(directory)
        runtime = root / "render runtime"
        soffice = runtime / "libreoffice/fixture/bin/soffice"
        soffice.parent.mkdir(parents=True)
        soffice.write_text("#!/bin/sh\nprintf 'ran' > .soffice-ran\nprintf 'FIXTURE_CONVERTED\\n'\n")
        soffice.chmod(0o755)
        first_dir, peer_dir = root / "files/first", root / "files/peer"
        first_dir.mkdir(parents=True)
        peer_dir.mkdir(parents=True)
        source = (root / "external" if external_input else first_dir) / "legacy deck.ppt"
        source.parent.mkdir(exist_ok=True)
        source.write_bytes(b"owned synthetic legacy input")
        probe = AcpHostProbe(
            command=[sys.executable, "-m", "tests.libreoffice_runtime_fixture"], cwd=root,
            env={
                "HOME": str(root),
                "BOX_AGENT_DESKTOP_TEST_ROOT": str(root),
                "BOX_AGENT_DESKTOP_TEST_SHELL_EXIT": "1",
                "BOX_AGENT_RENDER_RUNTIME": str(runtime), "BOX_AGENT_SOFFICE": str(soffice),
                "BOX_AGENT_PDFTOPPM": "", "BOX_AGENT_CLIENT_ROOT": "",
                "BOX_AGENT_CLIENT_DATA_ROOT": "", "BOX_AGENT_RUNTIME_ROOT": "",
                "PYTHONUTF8": "1",
            }, timeout_s=10,
        )
        await probe.start()
        process = probe._proc
        updates, permissions, responses = [], [], {}

        async def read_until(predicate):
            while True:
                eof, frame = await probe._reader.read_frame(deadline=None)
                assert not eof, probe.stderr_text
                assert not probe._protocol.parse_errors
                if not frame:
                    continue
                if frame.get("method") == "session/update":
                    updates.append(frame)
                elif frame.get("method") == "session/request_permission":
                    permissions.append(frame)
                elif "id" in frame:
                    responses[frame["id"]] = frame
                if predicate(frame):
                    return frame

        async def session(cwd):
            return await probe.session_new(cwd=str(cwd), meta={
                "permission_mode": "default",
                "filesystem_policy": {"filesystem_scope": "session_workspace",
                                      "session_workspace_root": str(cwd), "allowed_directories": []},
            })

        try:
            await probe.initialize()
            first = await session(first_dir)
            probe.drain_notifications()
            original_pid = process.pid
            prompt = "fixture:libreoffice\n" + json.dumps({"input": str(source), "output": str(first_dir)})
            await _send(process, probe._protocol, {
                "jsonrpc": "2.0", "id": 900, "method": "session/prompt",
                "params": {"sessionId": first, "prompt": [{"type": "text", "text": prompt}]},
            })
            first_event = await asyncio.wait_for(read_until(
                lambda frame: frame.get("method") == "session/request_permission" or frame.get("id") == 900,
            ), 10)
            if external_input:
                assert first_event.get("method") == "session/request_permission", message_text_from_updates(
                    collect_session_updates(updates))
                permission = first_event
                assert permission["params"]["sessionId"] == first
                details = permission["params"]["toolCall"]["rawInput"]
                assert details.get("path") == str(source), permission
                assert details.get("scope") == "filesystem", permission
                assert 900 not in responses and not (first_dir / ".soffice-ran").exists()

                # Create the peer after the first turn is awaiting host authorization.
                peer = await session(peer_dir)
                result = await probe.session_prompt(peer, "fixture:normal")
                assert result["stopReason"] == "end_turn"
                peer_updates = [note for note in probe.drain_notifications()
                                if note.get("params", {}).get("sessionId") == peer]
                assert '"fixture": "normal"' in message_text_from_updates(
                    collect_session_updates(peer_updates))
                assert process.pid == original_pid and process.returncode is None
                assert 900 not in responses and not (first_dir / ".soffice-ran").exists()
                completed = [json.loads(line) for line in (root / "results.jsonl").read_text().splitlines()]
                assert any(item["session_id"] == peer for item in completed)
                assert not any(item["session_id"] == first for item in completed)

                reject = next(option["optionId"] for option in permission["params"]["options"]
                              if option["kind"] == "reject_once")
                await _send(process, probe._protocol, {
                    "jsonrpc": "2.0", "id": permission["id"],
                    "result": {"outcome": {"outcome": "selected", "optionId": reject}},
                })
                first_event = await asyncio.wait_for(read_until(lambda frame: frame.get("id") == 900), 10)
                assert len(permissions) == 1
                assert not (first_dir / ".soffice-ran").exists()
                assert any(update.get("status") == "failed" for update in collect_session_updates(updates))
                assert (await probe.session_prompt(first, "fixture:normal"))["stopReason"] == "end_turn"
            else:
                assert first_event.get("id") == 900, first_event
                assert not permissions
                assert (first_dir / ".soffice-ran").read_text() == "ran"
                assert "FIXTURE_CONVERTED" in message_text_from_updates(collect_session_updates(updates))
            assert "error" not in first_event, first_event
            assert first_event["result"]["stopReason"] == "end_turn"
            assert source.read_bytes() == b"owned synthetic legacy input"
            assert not (peer_dir / ".soffice-ran").exists()
            assert process.pid == original_pid and process.returncode is None
            assert not probe._protocol.parse_errors
        finally:
            await probe.stop()
