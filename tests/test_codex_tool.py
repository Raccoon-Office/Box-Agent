"""A real stdio peer, with no Codex installation or network required."""

import asyncio
import os
import sys
from types import SimpleNamespace

import pytest
from acp import text_block

from box_agent.acp import BoxACPAgent
from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.schema import FunctionCall, StreamEvent, ToolCall
from box_agent.tools import codex_tool
from box_agent.tools.codex_tool import CodexTool
from box_agent.tools.setup import resolve_workspace_tool_availability
from box_agent.tools.sub_agent_capabilities import DELEGATION_TOOLS, can_delegate_tool
from tests.acp_helpers import acp_params
from tests.test_acp import DummyConn, DummyLLM


@pytest.fixture
def adapter(tmp_path, monkeypatch):
    script = tmp_path / "test adapter.py"
    script.write_text(r'''
import json, os, sys
from pathlib import Path

def send(**message):
    print(json.dumps(dict(jsonrpc="2.0", **message)), flush=True)

def chunk(text, message="final", session="child", kind="agent_message_chunk"):
    send(method="session/update", params=dict(sessionId=session, _meta={"session_id": "child"},
        update=dict(sessionUpdate=kind, messageId=message, content=dict(type="text", text=text))))

print("private stderr", file=sys.stderr)
mode = os.environ["INITIAL_AGENT_MODE"]
assert not {"BOX_AGENT_HOST_SECRET", "CODEX_CONFIG", "OPENAI_API_KEY"} & os.environ.keys()
for line in sys.stdin:
    request = json.loads(line)
    method = request.get("method")
    params = request.get("params")
    with open("methods", "a") as f:
        print(method, file=f)
    if method == "initialize":
        assert params["protocolVersion"] == 1
        send(id=request["id"], result=dict(protocolVersion=1,
            agentCapabilities={"sessionCapabilities": {"close": {}}}))
        send(method="quota/status_update", params={})
    elif method == "session/new":
        assert Path(params["cwd"]).samefile(".") and params["mcpServers"] == []
        assert params["_meta"]["codex"]["ephemeral"] is True
        if Path("auth").exists():
            send(id=request["id"], error={"code": -32000, "message": "private details"})
            continue
        if Path("unsafe").exists():
            mode = "agent-full-access"
        send(id=request["id"], result=dict(sessionId="child", modes=dict(
            currentModeId=mode, availableModes=[{"id": mode, "name": mode}])))
    elif method == "session/prompt":
        assert params["sessionId"] == "child"
        task = params["prompt"][0]["text"]
        turn = request["id"]
        chunk("progress", "before")
        if task == "denied":
            send(id=80, method="session/request_permission", params=dict(sessionId="child",
                toolCall={"toolCallId": "cmd"}, options=[dict(optionId="yes", kind="allow_once", name="Allow")]))
            continue
        if task == "disconnect":
            sys.exit(1)
        if task == "oversized":
            print("x" * 8192, flush=True)
            continue
        if task == "wait":
            Path("started").touch()
            continue
        if task == "empty":
            chunk("")
        else:
            chunk("answer ")
            chunk("wrong session", session="someone-else")
            chunk("private thought", kind="agent_thought_chunk")
            chunk(mode)
        if mode == "workspace-write":
            Path("result").write_text(task)
        send(id=turn, result=dict(stopReason="max_tokens" if task == "short" else "end_turn"))
    elif method is None:
        assert request["id"] == 80 and request["result"]["outcome"]["outcome"] == "cancelled"
        chunk("permission refused")
        send(id=turn, result=dict(stopReason="end_turn"))
    elif method == "session/cancel":
        assert params["sessionId"] == "child"
        Path("cancelled").touch()
    elif method == "session/close":
        send(id=request["id"], result={})
''', encoding="utf-8")
    launch = asyncio.create_subprocess_exec

    async def spawn(program, *args, **kwargs):
        if program == str(script):
            assert not args
            return await launch(sys.executable, "-I", str(script), **kwargs)
        return await launch(program, *args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setenv("BOX_AGENT_HOST_SECRET", "test-only")
    monkeypatch.setenv("CODEX_CONFIG", "test-only")
    return str(script)


def config(workspace, adapter=None, **flags):
    return Config(
        llm=LLMConfig(api_key="test"),
        agent=AgentConfig(workspace_dir=str(workspace), enable_memory=False),
        tools=ToolsConfig(codex_acp_path=adapter, enable_mcp=False, enable_skills=False, **flags),
    )


def test_registration_requires_explicit_adapter_code_workspace_and_permission(tmp_path, adapter):
    def offered(path=None, mode="code_agent", full=True, **flags):
        return CodexTool.name in resolve_workspace_tool_availability(
            config(tmp_path, path, **flags), session_mode=mode, bypass_dangerous_command_approval=full,
        )

    assert offered(adapter)
    for invalid in (None, "", 42, "codex-acp", "./codex-acp", adapter + "\0"):
        assert not offered(invalid)
    assert not offered(adapter, mode="general")
    assert not offered(adapter, full=False)
    assert not offered(adapter, enable_bash=False)
    assert not offered(adapter, enable_sub_agent=False)
    assert not offered(adapter, enable_file_tools=False)
    assert CodexTool.name in DELEGATION_TOOLS
    assert not can_delegate_tool(CodexTool.name, CodexTool(tmp_path, adapter))


async def test_codex_returns_final_text_only_and_limits_model_inputs(tmp_path, adapter, caplog, capfd):
    tool = CodexTool(tmp_path, adapter)
    for args in ({"task": "  "}, {"task": "/logout"}, {"task": "x", "mode": "agent-full-access"},
                 {"task": "x", "cwd": ".."}, {"task": "x", "executable": "other"}):
        assert not (await tool.invoke(args)).success
    assert not (tmp_path / "methods").exists()
    result = await tool.invoke({"task": "read"})
    assert result.success and result.content == "answer read-only"
    assert not (tmp_path / "result").exists()
    assert (tmp_path / "methods").read_text().splitlines() == [
        "initialize", "session/new", "session/prompt", "session/close",
    ]
    captured = capfd.readouterr()
    assert "private" not in str(result) + captured.out + captured.err + caplog.text
    assert "Unhandled error" not in caplog.text
    literal_task = "写入 $(touch bad)\nsecond line"
    result = await tool.invoke({"task": literal_task, "mode": "workspace-write"})
    assert result.success and result.content == "answer workspace-write"
    assert (tmp_path / "result").read_text() == literal_task
    assert not (tmp_path / "bad").exists()


@pytest.mark.parametrize("case,reason", [
    ("auth", "codex login"), ("unsafe", "未发送任务"), ("disconnect", "连接中断"),
    ("short", "max_tokens"), ("empty", "没有返回文本"), ("denied", "已拒绝"),
])
async def test_failures_return_to_caller_without_replaying_writes(tmp_path, adapter, case, reason):
    (tmp_path / case).touch()
    result = await CodexTool(tmp_path, adapter).invoke({"task": case, "mode": "workspace-write"})
    assert not result.success and reason in result.error
    assert "private" not in str(result)
    sent = case not in {"auth", "unsafe"}
    assert (tmp_path / "methods").read_text().count("session/prompt") == int(sent)
    assert ("不要直接重试" in result.error) == sent
    if case == "short":
        assert result.content == "answer workspace-write"
    if case == "denied":
        assert result.content == "permission refused" and result.raw_output["permissionDenied"]


async def test_protected_workspace_and_oversized_frame_are_isolated(tmp_path, adapter, monkeypatch):
    tool = CodexTool(tmp_path, adapter, builtin_skills_dir=tmp_path / "managed")
    result = await tool.invoke({"task": "write", "mode": "workspace-write"})
    assert not result.success and "BUILTIN_SKILL_READ_ONLY" in result.error
    assert not (tmp_path / "methods").exists()
    monkeypatch.setattr(codex_tool, "_FRAME_LIMIT", 1024)
    invalid = await asyncio.wait_for(tool.invoke({"task": "oversized"}), 5)
    assert not invalid.success and "连接中断" in invalid.error
    assert (await tool.invoke({"task": "read"})).success


@pytest.mark.skipif(os.name == "nt", reason="Windows uses the existing suspended job launcher")
async def test_cancellation_before_process_handle_is_returned(tmp_path, adapter, monkeypatch):
    original = asyncio.create_subprocess_exec
    started, release = asyncio.Event(), asyncio.Event()
    children = []

    async def launch(*args, **kwargs):
        children.append(await original(*args, **kwargs))
        started.set()
        await release.wait()
        return children[-1]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    turn = asyncio.create_task(CodexTool(tmp_path, adapter).invoke({"task": "read"}))
    await asyncio.wait_for(started.wait(), 5)
    turn.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(turn, 5)
    assert children[0].returncode is not None
    assert not (tmp_path / "methods").exists()


async def test_unavailable_executable_and_bounded_output(tmp_path, adapter, monkeypatch):
    result = await CodexTool(tmp_path, str(tmp_path / "missing")).invoke({"task": "read"})
    assert not result.success and "codex_acp_path" in result.error
    monkeypatch.setattr(codex_tool, "_REPLY_LIMIT", 6)
    result = await CodexTool(tmp_path, adapter).invoke({"task": "read"})
    assert result.content.startswith("answer") and result.raw_output["truncated"]


@pytest.mark.parametrize("timeout", [False, True])
async def test_stop_notifies_only_the_active_child(tmp_path, adapter, monkeypatch, timeout):
    if timeout:
        monkeypatch.setattr(codex_tool, "_TURN_TIMEOUT", 0.5)
    tool = CodexTool(tmp_path, adapter)
    turn = asyncio.create_task(tool.invoke({"task": "wait"}))
    if timeout:
        result = await asyncio.wait_for(turn, 5)
        assert not result.success and "超时" in result.error
    else:
        async def started():
            while not (tmp_path / "started").exists():
                await asyncio.sleep(0.01)

        await asyncio.wait_for(started(), 5)
        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(turn, 5)
    assert (tmp_path / "cancelled").exists()
    assert (await tool.invoke({"task": "read"})).success


async def test_acp_code_agent_sees_failure_and_continues_with_result(tmp_path, adapter):
    seen = []

    class Parent(DummyLLM):
        async def generate_stream(self, messages, tools, **kwargs):
            assert CodexTool.name in {tool.name for tool in tools}
            results = [m.content for m in messages if m.role == "tool"]
            if results:
                seen.append(results[-1])
            if len(results) == 2:
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="finish", finish_reason="stop")
                return
            call = ToolCall(id=f"codex-{len(results)}", type="function", function=FunctionCall(
                name=CodexTool.name, arguments={"task": "read" if results else "denied"},
            ))
            yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[call])

    host = BoxACPAgent(DummyConn(), config(tmp_path, adapter), Parent(), [], "system")
    try:
        for permission in ("default", "unrestricted_filesystem", "full_access"):
            session = await host.new_session(**acp_params(SimpleNamespace(
                cwd=str(tmp_path), field_meta={"session_mode": "code_agent", "permission_mode": permission},
            )))
            state = host._sessions[session.session_id]
            assert (CodexTool.name in state.agent.tools) == (permission == "full_access")
        tool = state.agent.tools[CodexTool.name]
        assert tool._attachment_versions is state.grant_store.attachment_versions
        tool._attachment_versions.replace([str(tmp_path / "original")])
        blocked = await tool.invoke({"task": "write", "mode": "workspace-write"})
        assert not blocked.success and "附件" in blocked.error
        response = await host.prompt(session_id=session.session_id, prompt=[text_block("Ask Codex to read")])
        assert response.stop_reason == "end_turn"
        assert len(seen) == 2 and "已拒绝" in seen[0] and "answer read-only" in seen[1]
    finally:
        await host.aclose()
