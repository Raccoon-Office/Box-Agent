"""A rejected or stalled page request stays local on a real ACP stdio process."""
import asyncio
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import pytest

from tests.acp_host.probe import AcpHostProbe, RpcError, _send
from tests.browser_target_runtime_fixture import TAB


async def wait_for_file(path, probe):
    while not path.exists():
        assert probe._proc.returncode is None, probe.stderr_text
        await asyncio.sleep(0.01)


async def read_response(probe, request_id):
    while True:
        eof, frame = await probe._reader.read_frame(deadline=None)
        assert not eof, probe.stderr_text
        if not frame:
            continue
        probe._updates.consume(frame)
        assert frame.get("method") != "session/request_permission", frame
        if frame.get("id") == request_id:
            return frame


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["browser_reject", "browser_stall"])
async def test_browser_target_failure_leaves_new_session_responsive_in_same_acp_process(mode):
    repository = Path(__file__).resolve().parents[1]
    workspace = repository / "workspace"
    workspace.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="browser-target-stdio-", dir=workspace) as directory:
        root = Path(directory)
        files = root / "files"
        files.mkdir()
        probe = AcpHostProbe(command=[sys.executable, "-m", "tests.browser_target_runtime_fixture"],
                             cwd=repository, env={"BOX_AGENT_DESKTOP_TEST_ROOT": str(root)}, timeout_s=15)
        await probe.start()
        try:
            await probe.initialize()
            process = probe._proc
            first = await probe.session_new(cwd=str(files))
            seeded = await probe.session_prompt(first, "查看我的Google浏览器打开的页面 fixture:browser_seed")
            assert seeded["stopReason"] == "end_turn", probe.stderr_text
            if mode == "browser_stall":
                await _send(process, probe._protocol, {
                    "jsonrpc": "2.0", "id": 900, "method": "session/prompt",
                    "params": {"sessionId": first, "prompt": [{"type": "text", "text": "逐项核对刚才页面 fixture:browser_stall"}]},
                })
                await asyncio.wait_for(wait_for_file(root / "browser-started", probe), 5)
            else:
                rejected = await probe.session_prompt(first, "逐项核对刚才页面 fixture:browser_reject")
                assert rejected["stopReason"] == "end_turn"
                notes = json.dumps(probe.drain_notifications(), ensure_ascii=False)
                assert "tab_mismatch" in notes

            async def new_session_reply():
                peer = await probe.session_new(cwd=str(files))
                return await probe.session_prompt(peer, "fixture:normal")

            peer = await asyncio.wait_for(new_session_reply(), 3)
            assert peer["stopReason"] == "end_turn"
            assert probe._proc is process and process.returncode is None
            assert not (root / "release-browser").exists()
            records = [json.loads(line) for line in (root / "lifecycle.jsonl").read_text().splitlines()]
            dispatched = [record for record in records if record.get("event") == "browser_dispatch" and record.get("scenario") == mode]
            assert dispatched and dispatched[-1]["arguments"] == {"expected_tab": TAB}
            if mode == "browser_stall":
                (root / "release-browser").touch()
                settled = await asyncio.wait_for(read_response(probe, 900), 5)
                assert settled.get("result", {}).get("stopReason") == "end_turn", settled
        finally:
            (root / "release-browser").touch()
            await probe.stop()


@pytest.mark.asyncio
async def test_confirmed_browser_probe_process_disconnect_is_reported_as_eof():
    repository = Path(__file__).resolve().parents[1]
    workspace = repository / "workspace"
    workspace.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="browser-disconnect-", dir=workspace) as directory:
        root = Path(directory)
        files = root / "files"
        files.mkdir()
        probe = AcpHostProbe(command=[sys.executable, "-m", "tests.browser_target_runtime_fixture"],
                             cwd=repository, env={"BOX_AGENT_DESKTOP_TEST_ROOT": str(root)}, timeout_s=10)
        await probe.start()
        try:
            await probe.initialize()
            session = await probe.session_new(cwd=str(files))
            assert (await probe.session_prompt(session, "fixture:browser_seed"))["stopReason"] == "end_turn"
            await probe.kill()
            with pytest.raises(RpcError) as raised:
                await probe.session_prompt(session, "fixture:normal")
            assert raised.value.code == "eof"
        finally:
            await probe.stop()
