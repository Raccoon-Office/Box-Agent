"""Cross-turn acceptance tests. Gates keep the original work demonstrably live."""
import asyncio
import json

import pytest

from box_agent.agent_profiles import PROMPTS, Role
from box_agent.llm.worker_models import WorkerModels
from box_agent.orchestration_session import OrchestrationSession
from box_agent.schema import ToolCall, FunctionCall
from box_agent.session_log import SessionLog
from box_agent.tools.delegation_store import DelegationStore
from box_agent.tools.base import Tool, ToolResult
from box_agent.tools.jobs import JobOutputTool
from tests.test_async_background_jobs import _ScriptedLLM, _reply


def call(name, tag="c1", **kw):
    return ToolCall(id=tag, type="function", function=FunctionCall(name=name, arguments=kw))


def action(name, **kw):
    return _reply(tool_calls=[call(name, **kw)])


def wait_for_job(messages):
    receipt = next(m.content for m in messages if m.role == "tool")
    job_id = receipt.split("Background job started with ID: ", 1)[1].split()[0]
    return action("job_output", job_id=job_id, wait=True)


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
            assert first.text == "" and first.accepted == ("D1",) and first.dispatches == ()
            primary = session.models.clients["primary"]
            assert len(primary.calls) == 1
            await asyncio.wait_for(gate.started.wait(), 2)
            assert (await session.submit("question")).text == "independent answer"
            assert (await session.submit("fast", "b")).accepted == ("D2",)
            notice = await reply_for(session, "b")
            assert notice.dispatches == ("D2",) and notice.accepted == ()
            assert "finished fast" in notice.text
            assert not gate.release.is_set() and session.branches["D1"]
            gate.release.set()
            assert "finished slow" in (await reply_for(session, "a")).text
            await session.wait_idle()
            assert gate.calls == ["slow", "fast"]
            assert not session.registry.list_jobs()
            history = log.replay().messages if log else session.histories["root"]
            assert [m.role for m in history] == [
                "user", "assistant", "tool", "assistant", "user", "assistant",
                "user", "assistant", "tool", "assistant", "user", "assistant", "user", "assistant",
            ]
            assert history[3].content == history[9].content == "Accepted."
            assert all("[D1 · W1]" not in str(m.content) for m in history if m.role == "assistant")
            assert history[10].source == history[12].source == "runtime"
            for request in (primary.calls[1], primary.calls[3]):
                check_provider_messages(request, "Accepted.")
        if log:
            log.close()
            log = SessionLog.open(tmp_path, session_id="test", cwd=tmp_path)
            assert log.replay().messages == history
            assert [e["data"]["reason"] for e in log.events_of_type("turn/end")] == [
                {"kind": "completed"}] * 5
            async with make(tmp_path, gate, log=log) as session:
                resumed = await session.submit("continue", "next")
                assert resumed.text == "" and resumed.accepted == ("D3",)
                assert session.store.records["D3"].worker_id == "W1"
                check_provider_messages(session.models.clients["primary"].calls[0], "Accepted.")
                assert "context restored" in (await reply_for(session, "next")).text
                assert len(session.models.clients["primary"].calls) == 2
    finally:
        if log:
            log.close()


def check_provider_messages(messages, ack):
    from box_agent.llm.anthropic_client import AnthropicClient
    from box_agent.llm.openai_client import OpenAIClient

    _, openai = OpenAIClient(api_key="test")._convert_messages(messages)
    _, anthropic = AnthropicClient(api_key="test")._convert_messages(messages)
    assert [m["role"] for m in anthropic] == ["user", "assistant"] * (len(anthropic) // 2) + ["user"]
    for i, msg in enumerate(openai):
        if msg.get("tool_calls"):
            result, reply, follow_up = openai[i+1:i+4]
            assert result["role"] == "tool" and result["tool_call_id"] == msg["tool_calls"][0]["id"]
            assert reply["role"] == "assistant" and follow_up["role"] == "user"
    assert any(m["content"] == ack for m in openai)
    assert any(m["content"] == ack for m in anthropic)
    for i, msg in enumerate(anthropic):
        if msg["role"] == "assistant" and isinstance(msg["content"], list):
            use = next(b for b in msg["content"] if b["type"] == "tool_use")
            result = anthropic[i+1]["content"][0]
            assert result["type"] == "tool_result" and result["tool_use_id"] == use["id"]


@pytest.mark.parametrize("enabled, expected", [(True, 1), (False, 2)])
async def test_dispatch_ack_model_calls_and_body(tmp_path, enabled, expected):
    def root(step, messages, tools):
        if step == 1:
            return _reply("The answer is 42.", [call("dispatch_worker", task="slow")])
        return _reply("model receipt")

    gate = Gate()
    async with make(tmp_path, gate, root=root, auto_ack_dispatches=enabled) as session:
        reply = await session.submit("question and work")
        assert len(session.models.clients["primary"].calls) == expected
        assert reply.accepted == ("D1",)
        assert reply.text == ("The answer is 42." if enabled else "model receipt")
        gate.release.set()
        await asyncio.wait_for(session.wait_idle(), 3)


@pytest.mark.parametrize("extra", [
    call("dispatch_worker", "bad", task=" "),
    call("resume_worker", "missing", worker_id="W99", task="continue"),
    call("list_workers", "list"),
    call("get_worker_result", "get", dispatch_id="D1"),
    call("stop_worker", "stop", dispatch_id="D1"),
    call("dispatch_worker", "second", task="other"),
])
async def test_only_all_successful_dispatches_short_circuit(tmp_path, extra):
    def root(step, messages, tools):
        if step == 1:
            return _reply(tool_calls=[call("dispatch_worker", task="slow"), extra])
        return _reply("continued")

    async with make(tmp_path, Gate(), root=root) as session:
        reply = await session.submit("pair")
        if extra.id == "second":
            assert reply.accepted == ("D1", "D2") and reply.text == ""
        else:
            assert reply.accepted == ("D1",) and reply.text == "continued"


@pytest.mark.parametrize("include_success", [False, True])
async def test_execution_ledger_in_notification_and_replay(tmp_path, include_success):
    class FailingGate(Gate):
        async def execute(self, path):
            return ToolResult(success=path == "ok", content=path, error=None if path == "ok" else "failed")

    def worker(step, messages, tools):
        if step == 1:
            batch = [call("read_file", "a", path="bad"), call("read_file", "b", path="worse"),
                     call("read_file", "invalid"), call("missing_tool", "unknown")]
            if include_success:
                batch.append(call("read_file", "c", path="ok"))
            return _reply(tool_calls=batch)
        return _reply("finished")

    log = SessionLog.create(tmp_path, session_id="ledger", cwd=tmp_path)
    try:
        async with make(tmp_path, FailingGate(), child=worker, log=log) as session:
            await session.submit("verify", "task")
            response = await reply_for(session, "task")
            await session.wait_idle()
            n = int(include_success)
            expected = dict(total_calls=2+n, ok_calls=n, failed_calls=2, rejected_calls=2, tools=[
                dict(name="read_file", ok=n, failed=2, rejected=1),
                dict(name="missing_tool", ok=0, failed=0, rejected=1),
            ])
            assert json.loads(response.text.split("\n", 1)[1])[0]["execution"] == expected
            assert session.store.records["D1"].execution == expected
        log.close()
        log = SessionLog.open(tmp_path, session_id="ledger", cwd=tmp_path)
        assert DelegationStore(log).records["D1"].execution == expected
    finally:
        log.close()



def test_delivery_and_resume_guidance():
    worker = " ".join(PROMPTS[Role.WORKER].split())
    assert "Reuse valid evidence" in worker and "recheck only affected parts" in worker
    assert "at most two rounds of fixes per artifact" in worker and "Stop polishing" in worker
    assert "keep the usable work" in worker and "report unverified items and gaps" in worker
    assert "Never claim a check passed when it did not" in worker
    root = " ".join(PROMPTS[Role.ORCHESTRATOR].split())
    assert "resume_worker only for new evidence, changed conditions or unmet core requirements" in root
    assert "summarize the result and disclose the gaps" in root
    assert "Do not keep resuming the same worker without new information" in root


@pytest.mark.parametrize("sandbox", [False, True])
@pytest.mark.parametrize("persistent", [False, True])
async def test_resumed_sandbox_notice_is_request_only(tmp_path, sandbox, persistent):
    from box_agent.tools.jupyter_tool import JupyterSandboxTool

    notice = (
        "Resumed dispatch started a fresh Python sandbox (execute_code). "
        "Prior in-memory variables and imports were cleared; workspace files on disk remain intact."
    )

    def worker(step, messages, tools):
        if step == 2:
            return action("read_file", path="check")
        return _reply("done")

    log = SessionLog.create(tmp_path, session_id="resume", cwd=tmp_path) if persistent else None
    try:
        async with make(tmp_path, Gate(), log=log, child=worker) as session:
            if sandbox:
                session.catalog["execute_code"] = JupyterSandboxTool(workspace_dir=str(tmp_path))
            for task in ("start", "continue"):
                await session.submit(task)
                await session.wait_idle()
            first, resumed, later = session.models.clients["fast"].calls
            assert first[0] == resumed[0] == later[0]
            assert resumed[:len(first)] == first
            assert [str(messages).count(notice) for messages in (first, resumed, later)] == [0, int(sandbox), 0]
            if sandbox:
                assert any(m.source == "runtime" and notice in str(m.content) for m in resumed)
            assert notice not in str(session.models.clients["primary"].calls)
    finally:
        if log:
            log.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("background", [False, True])
async def test_real_worker_python_deduplication(tmp_path, monkeypatch, background):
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
        if step == 1:
            return action("execute_code", code=code, run_in_background=background)
        if background and step == 2:
            return wait_for_job(messages)
        return _reply(str(messages[-1].content))

    sandbox = JupyterSandboxTool(
        workspace_dir=str(tmp_path),
        runtime_env={"BOX_AGENT_SANDBOX_PYTHON": sys.executable},
        process_owner_id="dedup-test",
    )
    async with make(tmp_path, Gate(), child=worker) as session:
        session.catalog["execute_code"] = sandbox
        session.catalog["job_output"] = JobOutputTool()
        await session.submit("dedup", "python")
        await asyncio.wait_for(session.wait_idle(), 40)
        result = await reply_for(session, "python")
        assert "COUNT 846" in result.text, result.text
        assert (tmp_path / "dedup.txt").read_text() == "846"
        assert not sandbox.has_live_kernel
        expected = [dict(name="execute_code", ok=1, failed=0, rejected=0)]
        if background:
            expected.append(dict(name="job_output", ok=1, failed=0, rejected=0))
        assert session.store.records["D1"].execution["tools"] == expected


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("persistent", [False, True])
async def test_dispatch_lifecycle_and_mixed_answer_history(tmp_path, enabled, persistent):
    lifecycle = []

    class Observer:
        async def on_agent_start(self, **kwargs):
            if asyncio.current_task() is session._reader:
                lifecycle.append("start")

        async def on_step_end(self, *, step, **kwargs):
            if asyncio.current_task() is session._reader:
                lifecycle.append(step)

        async def on_done(self, *, stop_reason, **kwargs):
            if asyncio.current_task() is session._reader:
                lifecycle.append(stop_reason.value)

    def root(step, messages, tools):
        if step == 1:
            return _reply("ANSWER", [call("dispatch_worker", task="slow")])
        return _reply("manual")

    gate = Gate()
    log = SessionLog.create(tmp_path, session_id="mixed", cwd=tmp_path) if persistent else None
    try:
        async with make(tmp_path, gate, root=root, log=log, hooks=[Observer()],
                        auto_ack_dispatches=enabled) as session:
            first = await session.submit("both")
            assert lifecycle == (["start", 1, "end_turn"] if enabled else ["start", 1, 2, "end_turn"])
            history = log.replay().messages if log else session.histories["root"]
            assert [m.content for m in history if m.role == "assistant"] == [
                "ANSWER", "Accepted." if enabled else "manual",
            ]
            assert first.accepted == ("D1",)
            assert first.text == ("ANSWER" if enabled else "manual")
            if log:
                assert [e["data"]["reason"]["kind"] for e in log.events_of_type("turn/end")] == ["completed"]
            gate.release.set()
            await asyncio.wait_for(session.wait_idle(), 4)
    finally:
        if log:
            log.close()


async def test_root_cancel_during_auto_ack_keeps_terminal_text_and_dispatch(tmp_path):
    from box_agent.events import StopReason

    entered = asyncio.Event()
    gate = Gate()
    reasons = []

    class Observer:
        async def on_done(self, *, stop_reason, **kwargs):
            if asyncio.current_task() is session._reader:
                reasons.append(stop_reason)
                if stop_reason == StopReason.END_TURN:
                    entered.set()
                    await gate.release.wait()

    def root(step, messages, tools):
        if step == 1:
            return _reply("ANSWER", [call("dispatch_worker", task="slow")])
        return _reply("DONE")

    async with asyncio.timeout(5), make(tmp_path, gate, root=root, hooks=[Observer()]) as session:
        pending = session.submit("both")
        await entered.wait()
        assert session.root.ack_body == "ANSWER"
        session.root.control.request_cancel()
        reply = await pending
        assert reasons == [StopReason.END_TURN, StopReason.CANCELLED]
        assert reply.success is False and reply.ack_body is None
        assert reply.text == "Task cancelled by user."
        assert reply.accepted == ("D1",)
        gate.release.set()
        await session.wait_idle()


def filtered_dispatch_session(tmp_path, gate, suppress):
    from box_agent.kernel.hook_types import ResultTextDecision
    from box_agent.plugins.hooks import HookSpec
    from tests.test_hook_plugins import plugin

    async def filter_text(ctx):
        if ctx.payload["tool_name"] == "dispatch_worker":
            return ResultTextDecision.suppress("hidden") if suppress else ResultTextDecision.replace("filtered")
        return ResultTextDecision.keep()

    def root(step, messages, tools):
        if step == 1:
            return action("dispatch_worker", task="slow", title="SECRET")
        return _reply("safe" if step == 2 else "DONE")

    descriptor = plugin([HookSpec("filter", ("tool.after_execution",), "result_text", filter_text)])
    return make(tmp_path, gate, root=root, plugins=(descriptor,))


@pytest.mark.parametrize("suppress", [True, False])
async def test_filtered_dispatch_never_synthesizes_original_title(tmp_path, suppress):
    gate = Gate()
    async with filtered_dispatch_session(tmp_path, gate, suppress) as session:
        first = await session.submit("work")
        assert first.accepted == ("D1",)
        assert first.text == "safe" and first.ack_body is None
        assert len(session.models.clients["primary"].calls) == 2
        assert "SECRET" not in str([m.content for m in session.histories["root"]])
        gate.release.set()
        await asyncio.wait_for(session.wait_idle(), 4)


@pytest.mark.parametrize("outcome", ["completed", "failed", "cancelled"])
async def test_background_ledger_tracks_settlement_not_start(tmp_path, outcome):
    from tests.test_async_background_jobs import _SlowBackgroundTool

    tool = _SlowBackgroundTool(name="read_file", fail=outcome == "failed")

    def worker(step, messages, tools):
        if step == 1:
            args = dict(tag="job", run_in_background=True, delay=60 if outcome == "cancelled" else .05)
            return _reply(tool_calls=[ToolCall(id="bg", type="function",
                                               function=FunctionCall(name="read_file", arguments=args))])
        if step == 2:
            return wait_for_job(messages)
        return _reply(str(messages[-1].content))

    started = asyncio.Event()

    def observe(kind, data):
        if data.get("activity") == "Background job started: read_file":
            started.set()

    async with asyncio.timeout(6), make(tmp_path, tool, child=worker, on_state=observe) as session:
        session.catalog["job_output"] = JobOutputTool()
        await session.submit("job")
        await started.wait()
        row = session.store.records["D1"]
        assert row.execution["total_calls"] == row.execution["rejected_calls"] == 0
        if outcome == "cancelled":
            job = session.branches["D1"].scope.registry.list_jobs()[0]
            while not job._waiters:
                await asyncio.sleep(.01)
            session.stop("D1")
        await session.wait_idle()
        ok = int(outcome == "completed")
        read_ok = int(outcome != "cancelled")
        assert row.execution == dict(
            total_calls=2, ok_calls=ok + read_ok, failed_calls=2 - ok - read_ok, rejected_calls=0,
            tools=[dict(name="read_file", ok=ok, failed=1-ok, rejected=0),
                   dict(name="job_output", ok=read_ok, failed=1-read_ok, rejected=0)],
        )
        if outcome == "cancelled":
            assert row.status == job.status == "cancelled"
        else:
            assert f"status: {outcome}" in row.text
        assert tool.completed_runs == ([] if outcome == "cancelled" else ["job"])


async def test_unconfirmed_background_receipt_is_incomplete(tmp_path):
    class Unconfirmed(Gate):
        async def execute(self, path):
            return ToolResult(success=True, content="starting", raw_output={"job_id": "no-settlement"})

    async with make(tmp_path, Unconfirmed()) as session:
        await session.submit("run")
        await asyncio.wait_for(session.wait_idle(), 4)
        assert session.store.records["D1"].execution == dict(
            total_calls=0, ok_calls=0, failed_calls=0, rejected_calls=0, incomplete_calls=1,
            tools=[dict(name="read_file", ok=0, failed=0, rejected=0, incomplete=1)],
        )


async def test_background_quota_rejection_never_counts_as_failed_execution(tmp_path):
    from tests.test_async_background_jobs import _SlowBackgroundTool

    tool = _SlowBackgroundTool(name="read_file")

    def worker(step, messages, tools):
        if step <= 2:
            args = dict(tag=str(step), run_in_background=step == 2)
            return _reply(tool_calls=[ToolCall(id=str(step), type="function",
                                               function=FunctionCall(name="read_file", arguments=args))])
        return _reply("done")

    async with asyncio.timeout(5), make(tmp_path, tool, child=worker, budget=1) as session:
        await session.submit("job")
        await session.wait_idle()
        assert tool.completed_runs == ["1"]
        assert session.store.records["D1"].execution == dict(
            total_calls=1, ok_calls=1, failed_calls=0, rejected_calls=1,
            tools=[dict(name="read_file", ok=1, failed=0, rejected=1)],
        )


@pytest.mark.parametrize("reason", ["admission", "cancelled"])
async def test_background_rejected_before_invocation(tmp_path, reason, monkeypatch):
    from dataclasses import replace
    from box_agent.tools.engine.scheduler import ToolEngine
    from tests.test_async_background_jobs import _SlowBackgroundTool

    original = ToolEngine.invoke_background

    async def reject(engine, request, tool):
        if reason == "cancelled":
            raise asyncio.CancelledError()
        return await original(engine, replace(request, admission_check=lambda: "not admitted"), tool)

    monkeypatch.setattr(ToolEngine, "invoke_background", reject)
    tool = _SlowBackgroundTool(name="read_file")

    def worker(step, messages, tools):
        if step == 1:
            args = dict(tag="never", run_in_background=True)
            return _reply(tool_calls=[ToolCall(id="bg", type="function",
                                               function=FunctionCall(name="read_file", arguments=args))])
        return _reply("done")

    async with asyncio.timeout(5), make(tmp_path, tool, child=worker) as session:
        await session.submit("job")
        await session.wait_idle()
        assert not tool.completed_runs
        assert session.store.records["D1"].execution == dict(
            total_calls=0, ok_calls=0, failed_calls=0, rejected_calls=1,
            tools=[dict(name="read_file", ok=0, failed=0, rejected=1)],
        )


@pytest.mark.parametrize("via_specialist", [False, True])
async def test_worker_final_reply_stops_live_background_bash(tmp_path, via_specialist):
    import shlex
    import sys

    import psutil

    from box_agent.tools.bash_tool import BashTool

    pid_file = tmp_path / "ready.pid"
    (tmp_path / "server.py").write_text(
        "import os, pathlib, time\n"
        "pathlib.Path('ready.pid').write_text(str(os.getpid()))\n"
        "time.sleep(300)\n"
    )
    command = "python server.py" if sys.platform == "win32" else f"{shlex.quote(sys.executable)} server.py"
    process = None

    async def worker(step, messages, tools):
        nonlocal process
        has_result = any(m.role == "tool" for m in messages)
        if via_specialist and current(messages).content == "preview":
            if not has_result:
                return action("dispatch_worker", task="check server")
            return _reply("preview checked" if "preview checked" in str(messages) else "missing result")
        if not has_result:
            return action("bash", command=command, run_in_background=True)
        while not pid_file.exists() or not pid_file.stat().st_size:
            await asyncio.sleep(.01)
        process = psutil.Process(int(pid_file.read_text()))
        assert process.is_running()
        return _reply("preview checked")

    async with make(tmp_path, Gate(), child=worker) as session:
        session.catalog["bash"] = BashTool(workspace_dir=str(tmp_path))
        async with asyncio.timeout(5):
            await session.submit("preview", "server")
            result = await reply_for(session, "server")
            assert "preview checked" in result.text
            assert session.store.records["D1"].status == "completed"
            expected = dict(
                total_calls=1, ok_calls=0, failed_calls=0, rejected_calls=0, stopped_on_exit_calls=1,
                tools=[dict(name="bash", ok=0, failed=0, rejected=0, stopped_on_exit=1)],
            )
            if via_specialist:
                assert session.store.records["D2"].status == "completed"
                assert session.store.records["D2"].execution == expected
                expected["subtasks"] = [dict(
                    dispatch_id="D2", status="completed", ok_calls=0, failed_calls=0,
                    rejected_calls=0, stopped_on_exit_calls=1,
                )]
            assert session.store.records["D1"].execution == expected
            assert json.loads(result.text.split("\n", 1)[1])[0]["execution"] == expected
            assert process is not None and not process.is_running()


async def test_bash_background_capacity_rejected_before_launch(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock

    from box_agent.tools.bash_tool import BashTool
    from box_agent.tools.jobs import BackgroundJobRegistry

    registry = BackgroundJobRegistry(max_concurrent_jobs=1)
    bash = BashTool(workspace_dir=str(tmp_path), job_registry=registry)
    monkeypatch.setattr(bash, "_resolve_registry", lambda context: registry)
    launch = AsyncMock(side_effect=AssertionError("unexpected subprocess"))
    monkeypatch.setattr(bash, "_create_subprocess", launch)

    def worker(step, messages, tools):
        if step == 1:
            return action("bash", command="echo hello", run_in_background=True)
        return _reply("saw limit" if "BACKGROUND_JOB_LIMIT" in str(messages) else "missing")

    async with asyncio.timeout(5), make(tmp_path, Gate(), child=worker) as session:
        session.catalog["bash"] = bash
        with registry.reserve_start(bash.process_owner_id):
            await session.submit("job")
            await session.wait_idle()
        launch.assert_not_called()
        row = session.store.records["D1"]
        assert row.text == "saw limit"
        assert row.execution == dict(
            total_calls=0, ok_calls=0, failed_calls=0, rejected_calls=1,
            tools=[dict(name="bash", ok=0, failed=0, rejected=1)],
        )


async def test_mixed_answer_survives_mid_turn_compaction(tmp_path, monkeypatch):
    from box_agent import orchestration_run
    from box_agent.events import StepStart
    from box_agent.schema import Message

    loop = orchestration_run.run_agent_loop

    async def compact(**kwargs):
        async for event in loop(**kwargs):
            if kwargs["stop_after_step"] and isinstance(event, StepStart) and event.step == 2:
                messages = kwargs["messages"]
                messages[1:] = [Message(role="user", content="summary")]
            yield event

    monkeypatch.setattr(orchestration_run, "run_agent_loop", compact)

    def root(step, messages, tools):
        if step == 1:
            return _reply("FIRST", [call("list_workers")])
        if step == 2:
            return _reply("SECOND", [call("dispatch_worker", tag="c2", task="slow")])
        return _reply("done")

    gate = Gate()
    async with make(tmp_path, gate, root=root, auto_ack_dispatches=True) as session:
        session.histories["root"] = [Message(role="assistant", content="OLD") for _ in range(6)]
        first = await session.submit("both")
        gate.release.set()
        assert first.accepted == ("D1",)
        assert first.text == "FIRST\n\nSECOND"
        assert [m.content for m in session.histories["root"] if m.role == "assistant"] == [
            "SECOND", "Accepted.",
        ]
        await asyncio.wait_for(session.wait_idle(), 4)


@pytest.mark.parametrize("enabled", [True, False])
async def test_acceptance_spans_mixed_and_dispatch_only_steps(tmp_path, enabled):
    def root(step, messages, tools):
        if step == 1:
            return _reply("FIRST", [call("list_workers"), call("dispatch_worker", tag="a", task="slow")])
        if step == 2:
            return _reply("SECOND", [call("dispatch_worker", tag=k, task=k) for k in ("b", "c")])
        return _reply("manual")

    async with make(tmp_path, Gate(), root=root, auto_ack_dispatches=enabled) as session:
        reply = await session.submit("three tasks")
        assert reply.accepted == ("D1", "D2", "D3")
        assert reply.text == ("FIRST\n\nSECOND" if enabled else "manual")


async def test_full_session_does_not_accept_follow_up(tmp_path):
    async with make(tmp_path, Gate(), capacity=1) as session:
        assert (await session.submit("slow")).accepted == ("D1",)
        refused = await session.submit("fast")
        assert "BUSY" in refused.text and refused.accepted == ()
        assert list(session.store.records) == ["D1"]


@pytest.mark.parametrize("error", [asyncio.CancelledError, RuntimeError])
async def test_root_interruption_keeps_registered_dispatch(tmp_path, monkeypatch, error):
    from contextlib import aclosing
    from box_agent import orchestration_run
    from box_agent.events import ToolCallResult

    loop = orchestration_run.run_agent_loop

    async def interrupt(**kwargs):
        async with aclosing(loop(**kwargs)) as events:
            async for event in events:
                if isinstance(event, ToolCallResult) and event.tool_name == "dispatch_worker":
                    raise error("after registration, before acknowledgement")
                yield event

    monkeypatch.setattr(orchestration_run, "run_agent_loop", interrupt)
    gate = Gate()
    async with make(tmp_path, gate) as session:
        reply = await session.submit("slow")
        assert not reply.success and reply.accepted == ("D1",)
        assert "D1" in session.branches
        gate.release.set()
        notice = await reply_for(session, reply.request_id)
        assert notice.dispatches == ("D1",) and notice.accepted == ()
        assert "finished slow" in notice.text
