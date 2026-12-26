"""Cross-turn acceptance tests. Gates keep the original work demonstrably live."""
import asyncio
import json

import pytest

from box_agent.llm.worker_models import WorkerModels
from box_agent.orchestration_session import OrchestrationSession
from box_agent.schema import ToolCall, FunctionCall
from box_agent.session_log import SessionLog
from box_agent.tools.base import Tool, ToolResult
from tests.test_async_background_jobs import _ScriptedLLM, _reply


def call(name, tag="c1", **kw):
    return ToolCall(id=tag, type="function", function=FunctionCall(name=name, arguments=kw))


def action(name, **kw):
    return _reply(tool_calls=[call(name, **kw)])


class Gate(Tool):
    name = "read_file"
    description = "Read the test input."
    parameters = {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}

    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = []

    async def execute(self, path):
        self.calls.append(path)
        if path == "slow":
            self.started.set()
            await self.release.wait()
        return ToolResult(success=True, content="PRIVATE-" + path)


def current(messages):
    return next(m for m in reversed(messages) if m.role == "user" and (
        m.source == "user" or "Runtime notification." in str(m.content)
    ))


def main_model(step, messages, tools):
    message = current(messages)
    if message.source == "runtime":
        return _reply("received " + message.content)
    last = next(m for m in reversed(messages) if m.source != "runtime")
    if last.role == "tool":
        return _reply("receipt " + str(last.content))
    if message.content == "question":
        return _reply("independent answer")
    if message.content == "continue":
        return action("resume_worker", worker_id="W1", task="continue")
    return action("dispatch_worker", task=message.content)


def child_model(step, messages, tools):
    task = current(messages).content
    if task == "continue":
        return _reply("context restored" if "PRIVATE-slow" in str(messages) else "missing")
    if messages[-1].role == "tool":
        return _reply("finished " + task)
    return action("read_file", path=task)


def make(path, gate, *, log=None, root=main_model, child=child_model, **kwargs):
    pool = WorkerModels(_ScriptedLLM(root), {"fast": _ScriptedLLM(child)}, {"default": "fast"})
    return OrchestrationSession(models=pool, catalog={"read_file": gate}, workspace=path,
                                log=log, max_steps=8, **kwargs)


async def reply_for(session, key):
    async with asyncio.timeout(4):
        while True:
            response = await session.replies.get()
            if response.request_id == key and response.dispatches:
                return response


@pytest.mark.asyncio
@pytest.mark.parametrize("persistent", [False, True])
async def test_follow_up_while_first_dispatch_is_blocked(tmp_path, persistent):
    log = SessionLog.create(tmp_path, session_id="test", cwd=tmp_path) if persistent else None
    gate = Gate()
    try:
        async with asyncio.timeout(10), make(tmp_path, gate, log=log) as session:
            first = await session.submit("slow", "a")
            assert "D1" in first.text
            await asyncio.wait_for(gate.started.wait(), 2)
            assert (await session.submit("question")).text == "independent answer"
            assert "D2" in (await session.submit("fast", "b")).text
            assert "finished fast" in (await reply_for(session, "b")).text
            assert not gate.release.is_set() and session.branches["D1"]
            gate.release.set()
            assert "finished slow" in (await reply_for(session, "a")).text
            await session.wait_idle()
            assert gate.calls == ["slow", "fast"]
            assert not session.registry.list_jobs()
        if log:
            log.close()
            log = SessionLog.open(tmp_path, session_id="test", cwd=tmp_path)
            assert any(m.source == "runtime" for m in log.replay().messages)
            async with make(tmp_path, gate, log=log) as session:
                assert "D3" in (await session.submit("continue", "next")).text
                assert "context restored" in (await reply_for(session, "next")).text
    finally:
        if log:
            log.close()



@pytest.mark.asyncio
async def test_real_worker_python_deduplication(tmp_path, monkeypatch):
    import sys
    from unittest.mock import AsyncMock
    from box_agent.tools.jupyter_tool import JupyterSandboxTool, SandboxEnvironment

    monkeypatch.setattr(SandboxEnvironment, "_verify_packages", AsyncMock())
    (tmp_path / "ids.txt").write_text("".join(f"{i % 846}\n" for i in range(3000)))
    code = (
        "from pathlib import Path\n"
        "count = len(set(Path('ids.txt').read_text().splitlines()))\n"
        "Path('dedup.txt').write_text(str(count))\n"
        "print('COUNT', count)"
    )

    def worker(step, messages, tools):
        if messages[-1].role == "tool":
            return _reply(str(messages[-1].content))
        return action("execute_code", code=code)

    sandbox = JupyterSandboxTool(
        workspace_dir=str(tmp_path),
        runtime_env={"BOX_AGENT_SANDBOX_PYTHON": sys.executable},
        process_owner_id="dedup-test",
    )
    async with make(tmp_path, Gate(), child=worker) as session:
        session.catalog["execute_code"] = sandbox
        await session.submit("dedup", "python")
        await asyncio.wait_for(session.wait_idle(), 40)
        result = await reply_for(session, "python")
        assert "COUNT 846" in result.text, result.text
        assert (tmp_path / "dedup.txt").read_text() == "846"
        assert not sandbox.has_live_kernel
