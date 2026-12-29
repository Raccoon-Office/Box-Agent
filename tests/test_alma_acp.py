"""The optional Alma launcher must not turn Box-Agent receipts into fake tools."""
import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from examples import alma_acp


LAUNCHER = str(Path(alma_acp.__file__).resolve())


def notice(kind="llm_output", call_id="llm-output-1", **fields):
    update = {
        "sessionUpdate": "tool_call_update", "toolCallId": call_id,
        "rawOutput": {"type": kind}, "_meta": {"turnId": "t"}, **fields,
    }
    return {"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "s", "update": update}}


def wire(frame):
    return json.dumps(frame, ensure_ascii=False).encode() + b"\n"


@pytest.mark.parametrize("kind, call_id", [
    ("agent_activity_v1", "agent-activity-1"),
    ("agent_progress", "agent-progress-2"),
    ("llm_output", "llm-output-3"),
    ("turn_usage", "turn-usage-1357acef"),
    ("follow_up_suggestions", "follow-up-suggestions-1357acef"),
])
def test_only_recognized_standalone_notices_are_filtered(kind, call_id):
    assert alma_acp.is_notice(wire(notice(kind, call_id)))
    assert not alma_acp.is_notice(wire(notice(kind, "real-tool")))
    assert not alma_acp.is_notice(wire(notice("artifact", call_id)))


@pytest.mark.parametrize("fields", [
    {"status": "failed"}, {"status": "completed"}, {"status": "in_progress"},
    {"content": []}, {"rawInput": {}}, {"title": "Tool"}, {"sessionUpdate": "tool_call"},
    {"newExtension": True}, {"rawOutput": None}, {"rawOutput": {"type": []}},
])
def test_tool_results_and_unknown_fields_survive(fields):
    assert not alma_acp.is_notice(wire(notice(**fields)))


def test_launcher_rejects_workspace_relative_commands(tmp_path):
    result = subprocess.run(
        [sys.executable, "-I", LAUNCHER, "box-agent-acp"], cwd=tmp_path, capture_output=True, timeout=10,
    )
    assert result.returncode != 0
    assert result.stdout == b""
    assert b"absolute path" in result.stderr


@pytest.mark.skipif(os.name != "posix", reason="The Alma launcher uses POSIX pipes and exec.")
async def test_launcher_keeps_stdio_live_and_agent_as_direct_child(tmp_path):
    # Echo stdin to stdout as an agent would. Keep stdin open until Alma has a
    # reply, so buffering until EOF would fail the test.
    echo = """
import os, sys
print(os.getpid(), file=sys.stderr, flush=True)
for line in sys.stdin.buffer:
    sys.stdout.buffer.write(line)
    sys.stdout.buffer.flush()
sys.exit(7)
"""
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-I", LAUNCHER, sys.executable, "-I", "-c", echo,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        cwd=tmp_path,
    )
    try:
        assert await asyncio.wait_for(proc.stderr.readline(), 10) == f"{proc.pid}\n".encode()
        permission = {"jsonrpc": "2.0", "method": "session/request_permission", "id": 2,
                      "params": {"sessionId": "s", "toolCall": {"toolCallId": "real-tool"}, "options": []}}
        reply = wire({"jsonrpc": "2.0", "id": 3, "result": {"stopReason": "end_turn"}})
        expected = (
            wire(permission) + wire({**notice(), "id": 4}) + wire(notice(status="failed"))
            + wire(notice(status="completed", content=["测试" * 40000]))
            + wire({"jsonrpc": "2.0", "id": 5, "error": {"code": -32602, "message": "Invalid params"}})
            + b"bad tool_call_update frame\n" + reply
        )
        proc.stdin.write(wire(notice()) + expected)
        await asyncio.wait_for(proc.stdin.drain(), 10)
        assert await asyncio.wait_for(proc.stdout.readexactly(len(expected)), 10) == expected
        proc.stdin.close()
        assert await asyncio.wait_for(proc.wait(), 10) == 7
        assert await asyncio.wait_for(proc.stdout.read(), 10) == b""
        assert await asyncio.wait_for(proc.stderr.read(), 10) == b""
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
