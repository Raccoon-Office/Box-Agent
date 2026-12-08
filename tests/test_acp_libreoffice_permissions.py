"""Host render-tool grants do not expand document access or block peer ACP sessions."""

import asyncio
import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory

import pytest

from tests.acp_host.probe import (
    AcpHostProbe, collect_session_updates, message_text_from_updates,
)
from acp_eval.transport import _send


@pytest.mark.skipif(os.name == "nt", reason="The executable fixture uses a POSIX shell script")
@pytest.mark.parametrize("external_input", [False, True])
@pytest.mark.parametrize("default_output", [False, True])
async def test_render_tool_permission_preserves_document_scope_and_peer_session(external_input, default_output):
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
            prompt = "fixture:libreoffice\n" + json.dumps({
                "input": str(source), "output": str(first_dir), "default_output": default_output,
            })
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


@pytest.mark.skipif(os.name == "nt", reason="The executable fixture uses a POSIX shell script")
@pytest.mark.parametrize("phase", ["session_new", "bash_recheck"])
async def test_slow_render_fingerprint_does_not_block_existing_peer_session(phase):
    workspace = Path(__file__).resolve().parents[1] / "workspace"
    workspace.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix=f"libreoffice-hash-{phase}-", dir=workspace) as directory:
        root = Path(directory)
        runtime = root / "render runtime"
        soffice = runtime / "libreoffice/fixture/bin/soffice"
        soffice.parent.mkdir(parents=True)
        soffice.write_text("#!/bin/sh\nprintf ran > .soffice-ran\nprintf 'FIXTURE_CONVERTED\\n'\n")
        soffice.chmod(0o755)
        first_dir, peer_dir = root / "files/first", root / "files/peer"
        first_dir.mkdir(parents=True)
        peer_dir.mkdir(parents=True)
        source = first_dir / "legacy.ppt"
        source.write_bytes(b"owned synthetic legacy input")
        release = root / "soffice-hash-release"
        entered = root / "soffice-hash-entered.json"
        probe = AcpHostProbe(
            command=[sys.executable, "-m", "tests.libreoffice_runtime_fixture"], cwd=root,
            env={
                "HOME": str(root), "BOX_AGENT_DESKTOP_TEST_ROOT": str(root),
                "BOX_AGENT_DESKTOP_TEST_SHELL_EXIT": "1",
                "BOX_AGENT_DESKTOP_TEST_SOFFICE_HASH_GATE": "1",
                "BOX_AGENT_RENDER_RUNTIME": str(runtime), "BOX_AGENT_SOFFICE": str(soffice),
                "BOX_AGENT_PDFTOPPM": "", "BOX_AGENT_CLIENT_ROOT": "",
                "BOX_AGENT_CLIENT_DATA_ROOT": "", "BOX_AGENT_RUNTIME_ROOT": "",
                "PYTHONUTF8": "1",
            }, timeout_s=10,
        )
        await probe.start()
        process = probe._proc
        updates, responses = [], {}

        def session_params(cwd):
            return {"cwd": str(cwd), "mcpServers": [], "_meta": {
                "permission_mode": "default",
                "filesystem_policy": {"filesystem_scope": "session_workspace",
                                      "session_workspace_root": str(cwd), "allowed_directories": []},
            }}

        async def read_until_response(request_id):
            while True:
                eof, frame = await probe._reader.read_frame(deadline=None)
                assert not eof, probe.stderr_text
                assert not probe._protocol.parse_errors
                if not frame:
                    continue
                if frame.get("method") == "session/update":
                    updates.append(frame)
                assert frame.get("method") != "session/request_permission", frame
                if "id" in frame:
                    responses[frame["id"]] = frame
                if frame.get("id") == request_id:
                    return frame

        async def wait_for_hash_entry():
            # Wait for an explicit operation marker, never a guessed delay.
            while not entered.is_file():
                assert process.returncode is None, probe.stderr_text
                await asyncio.sleep(0.01)

        try:
            await probe.initialize()
            peer = (await probe.request("session/new", session_params(peer_dir)))["sessionId"]
            assert (await probe.session_prompt(peer, "fixture:normal"))["stopReason"] == "end_turn"
            first = None
            if phase == "bash_recheck":
                first = (await probe.request("session/new", session_params(first_dir)))["sessionId"]
            probe.drain_notifications()
            original_pid = process.pid

            # Preserve bytes but invalidate metadata so Bash must verify the
            # original fingerprint instead of taking its unchanged-file path.
            metadata = soffice.stat()
            os.utime(soffice, ns=(metadata.st_atime_ns, metadata.st_mtime_ns + 1_000_000))
            (root / "soffice-hash-arm").touch()
            if phase == "session_new":
                method, params = "session/new", session_params(first_dir)
            else:
                prompt = "fixture:libreoffice\n" + json.dumps({"input": str(source), "output": str(first_dir)})
                method, params = "session/prompt", {
                    "sessionId": first, "prompt": [{"type": "text", "text": prompt}],
                }
            await _send(process, probe._protocol, {
                "jsonrpc": "2.0", "id": 900, "method": method, "params": params,
            })
            await asyncio.wait_for(wait_for_hash_entry(), 5)
            assert not release.exists()
            assert not (first_dir / ".soffice-ran").exists()

            # A's fingerprint remains held until after this peer reply.
            # The old synchronous implementation times out here for both paths.
            try:
                peer_result = await asyncio.wait_for(probe.session_prompt(peer, "fixture:normal"), 2)
            except asyncio.TimeoutError:
                pytest.fail(f"{phase} fingerprint blocked the shared ACP loop: {entered.read_text()}")
            assert peer_result["stopReason"] == "end_turn"
            peer_updates = [note for note in probe.drain_notifications()
                            if note.get("params", {}).get("sessionId") == peer]
            assert '"fixture": "normal"' in message_text_from_updates(collect_session_updates(peer_updates))
            assert process.pid == original_pid and process.returncode is None
            assert not release.exists()
            assert not (first_dir / ".soffice-ran").exists()

            # Admission and setup for a new conversation must also remain
            # available while A is waiting on its independent file read.
            fresh_dir = root / "files/fresh-peer"
            fresh_dir.mkdir()

            async def start_and_prompt_fresh_peer():
                fresh = (await probe.request("session/new", session_params(fresh_dir)))["sessionId"]
                fresh_result = await probe.session_prompt(fresh, "fixture:normal")
                return fresh, fresh_result

            fresh, fresh_result = await asyncio.wait_for(start_and_prompt_fresh_peer(), 3)
            assert fresh_result["stopReason"] == "end_turn"
            fresh_updates = [note for note in probe.drain_notifications()
                             if note.get("params", {}).get("sessionId") == fresh]
            assert '"fixture": "normal"' in message_text_from_updates(collect_session_updates(fresh_updates))
            assert process.pid == original_pid and process.returncode is None
            assert not release.exists()
            assert not (first_dir / ".soffice-ran").exists()
            completed = [json.loads(line) for line in (root / "results.jsonl").read_text().splitlines()]
            assert any(item["session_id"] == peer for item in completed)
            assert any(item["session_id"] == fresh for item in completed)
            if first:
                assert not any(item["session_id"] == first for item in completed)

            release.touch()
            result = await asyncio.wait_for(read_until_response(900), 10)
            assert "error" not in result, result
            if phase == "session_new":
                first = result["result"]["sessionId"]
                assert (await probe.session_prompt(first, "fixture:normal"))["stopReason"] == "end_turn"
            else:
                assert result["result"]["stopReason"] == "end_turn"
                assert (first_dir / ".soffice-ran").read_text() == "ran"
                assert "FIXTURE_CONVERTED" in message_text_from_updates(collect_session_updates(updates))
            assert process.pid == original_pid and process.returncode is None
            assert not probe._protocol.parse_errors
        finally:
            release.touch()
            if evidence := os.environ.get("BOX_AGENT_LIBREOFFICE_TEST_EVIDENCE"):
                destination = Path(evidence) / phase
                destination.mkdir(parents=True, exist_ok=True)
                if entered.exists():
                    shutil.copy2(entered, destination / entered.name)
                if probe._temp:
                    shutil.copytree(probe._temp.name, destination / "protocol", dirs_exist_ok=True)
            await probe.stop()
