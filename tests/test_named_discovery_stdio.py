"""Drive default named discovery through the actual ACP stdio router."""
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from tests.acp_host.probe import AcpHostProbe


@pytest.mark.asyncio
async def test_acp_named_tool_failure_and_recovery_across_sessions():
    repository = Path(__file__).resolve().parents[1]
    workspace = repository / "workspace"
    workspace.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="named-discovery-", dir=workspace) as directory:
        root = Path(directory)
        probe = AcpHostProbe(
            command=[sys.executable, "-m", "tests.desktop_runtime_fixture"], cwd=repository,
            env={"BOX_AGENT_DESKTOP_TEST_ROOT": str(root), "BOX_AGENT_DESKTOP_TEST_FILE_INPUTS": "1"},
            timeout_s=20,
        )
        await probe.start()
        try:
            await probe.initialize()
            for folder in ("first", "second"):
                cwd = root / folder
                cwd.mkdir()
                (cwd / "orders.jsonl").write_text(
                    '{"id":41,"order":"ORDER-41"}\n{"id":42,"order":"ORDER-42"}\n', encoding="utf-8",
                )
                session = await probe.session_new(cwd=str(cwd))
                outcome = await probe.session_prompt(session, "fixture:named_discovery")
                updates = [note["params"]["update"] for note in probe.drain_notifications()
                           if note.get("method") == "session/update"]
                chunks = [u["content"]["text"] for u in updates if u["sessionUpdate"] == "agent_message_chunk"]
                assert outcome["stopReason"] == "end_turn" and "verified ORDER-42" in "".join(chunks)
                # The rejected, unoffered call is model-visible only. The fixture checks
                # that failure before searching. ACP still publishes the actual result.
                completed = [u["toolCallId"] for u in updates
                             if u["sessionUpdate"] == "tool_call_update" and u.get("status") == "completed"]
                assert len(completed) >= 2
        finally:
            await probe.stop()
