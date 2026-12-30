"""A real stdio peer, with no Codex installation or network required."""

import asyncio
import os
import sys
from types import SimpleNamespace

import pytest
from acp import schema, text_block

from box_agent.acp import BoxACPAgent
from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.schema import FunctionCall, StreamEvent, ToolCall
from box_agent.tools import acp_assistant, code_assistant_tool
from box_agent.tools.base import ToolInvocationContext
from box_agent.tools.code_assistant_tool import CodeAssistantTool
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
mode = os.environ.get("INITIAL_AGENT_MODE") or os.environ["ASSISTANT_POLICY"]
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
        if mode == "inspect":
            assert params.get("_meta", {}) == {"example": {"temporary": True}}
            assert "INITIAL_AGENT_MODE" not in os.environ
        else:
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
        Path("task").write_text(task)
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


class ApprovingConn(DummyConn):
    async def request_permission(self, session_id, tool_call, options):
        assert [o.option_id for o in options] == ["approve", "reject"]
        assert tool_call.raw_input["requestedScope"] == "code_assistant"
        return schema.RequestPermissionResponse(outcome=schema.AllowedOutcome(outcome="selected", option_id="approve"))


def context(allow=True):
    async def negotiate(request):
        assert request["scope"] == "safety" and request["persistent_supported"] is False
        assert request["requested_scope"] == "code_assistant"
        return allow
    return ToolInvocationContext(permission_negotiator=SimpleNamespace(negotiate=negotiate))


async def invoke(tool, task):
    return await tool.invoke({"assistant": "codex", "task": task}, context=context())


def test_registration_requires_explicit_adapter_code_workspace_and_permission(tmp_path, adapter):
    def offered(path=None, mode="code_agent", full=True, **flags):
        return CodeAssistantTool.name in resolve_workspace_tool_availability(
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
    assert CodeAssistantTool.name in DELEGATION_TOOLS
    assert not can_delegate_tool(CodeAssistantTool.name, CodeAssistantTool(tmp_path, adapter))


async def test_codex_returns_final_text_only_and_limits_model_inputs(tmp_path, adapter, caplog, capfd):
    tool = CodeAssistantTool(tmp_path, adapter)
    for args in ({"task": "  "}, {"task": "/logout"}, {"task": "\x1b[2Khide"}, {"task": "x", "mode": "agent-full-access"},
                 {"task": "x", "cwd": ".."}, {"task": "x", "executable": "other"}):
        assert not (await tool.invoke({"assistant": "codex", **args}, context=context())).success
    assert not (tmp_path / "methods").exists()
    result = await invoke(tool, "read")
    assert result.success and result.content == "answer read-only"
    assert not (tmp_path / "result").exists()
    assert (tmp_path / "methods").read_text().splitlines() == [
        "initialize", "session/new", "session/prompt", "session/close",
    ]
    captured = capfd.readouterr()
    assert "private" not in str(result) + captured.out + captured.err + caplog.text
    assert "Unhandled error" not in caplog.text
    literal_task = "写入 $(touch bad)\nsecond line"
    result = await invoke(tool, literal_task)
    assert result.success and result.content == "answer read-only"
    assert (tmp_path / "task").read_text() == literal_task
    assert not (tmp_path / "result").exists()
    assert not (tmp_path / "bad").exists()


@pytest.mark.parametrize("case,reason", [
    ("auth", "codex login"), ("unsafe", "未发送任务"), ("disconnect", "连接中断"),
    ("short", "max_tokens"), ("empty", "没有返回文本"), ("denied", "已拒绝"),
])
async def test_failures_return_to_caller_without_replaying_writes(tmp_path, adapter, case, reason):
    (tmp_path / case).touch()
    result = await invoke(CodeAssistantTool(tmp_path, adapter), case)
    assert not result.success and reason in result.error
    assert "private" not in str(result)
    sent = case not in {"auth", "unsafe"}
    assert (tmp_path / "methods").read_text().count("session/prompt") == int(sent)
    assert not (tmp_path / "result").exists()
    if case == "short":
        assert result.content == "answer read-only"
    if case == "denied":
        assert result.content == "permission refused" and result.raw_output["permissionDenied"]


async def test_protected_workspace_and_oversized_frame_are_isolated(tmp_path, adapter, monkeypatch):
    tool = CodeAssistantTool(tmp_path, adapter)
    result = await tool.invoke({"assistant": "codex", "task": "write", "mode": "workspace-write"}, context=context())
    assert not result.success and "INVALID_TOOL_ARGUMENTS" in result.error
    assert not (tmp_path / "methods").exists()
    monkeypatch.setattr(acp_assistant, "_FRAME_LIMIT", 1024)
    invalid = await asyncio.wait_for(invoke(tool, "oversized"), 5)
    assert not invalid.success and "连接中断" in invalid.error
    assert (await invoke(tool, "read")).success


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
    turn = asyncio.create_task(invoke(CodeAssistantTool(tmp_path, adapter), "read"))
    await asyncio.wait_for(started.wait(), 5)
    turn.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(turn, 5)
    assert children[0].returncode is not None
    assert not (tmp_path / "methods").exists()


async def test_unavailable_executable_and_bounded_output(tmp_path, adapter, monkeypatch):
    result = await invoke(CodeAssistantTool(tmp_path, str(tmp_path / "missing")), "read")
    assert not result.success and "无法启动" in result.error
    monkeypatch.setattr(acp_assistant, "_REPLY_LIMIT", 6)
    result = await invoke(CodeAssistantTool(tmp_path, adapter), "read")
    assert result.content.startswith("answer") and result.raw_output["truncated"]


@pytest.mark.parametrize("timeout", [False, True])
async def test_stop_notifies_only_the_active_child(tmp_path, adapter, monkeypatch, timeout):
    if timeout:
        monkeypatch.setattr(acp_assistant, "_TURN_TIMEOUT", 0.5)
    tool = CodeAssistantTool(tmp_path, adapter)
    turn = asyncio.create_task(invoke(tool, "wait"))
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
    assert (await invoke(tool, "read")).success


async def test_acp_code_agent_sees_failure_and_continues_with_result(tmp_path, adapter):
    seen = []

    class Parent(DummyLLM):
        async def generate_stream(self, messages, tools, **kwargs):
            assert CodeAssistantTool.name in {tool.name for tool in tools}
            results = [m.content for m in messages if m.role == "tool"]
            if results:
                seen.append(results[-1])
            if len(results) == 2:
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="finish", finish_reason="stop")
                return
            call = ToolCall(id=f"codex-{len(results)}", type="function", function=FunctionCall(
                name=CodeAssistantTool.name, arguments={"assistant": "codex", "task": "read" if results else "denied"},
            ))
            yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[call])

    host = BoxACPAgent(ApprovingConn(), config(tmp_path, adapter), Parent(), [], "system")
    try:
        for permission in ("default", "unrestricted_filesystem", "full_access"):
            session = await host.new_session(**acp_params(SimpleNamespace(
                cwd=str(tmp_path), field_meta={"session_mode": "code_agent", "permission_mode": permission},
            )))
            state = host._sessions[session.session_id]
            assert (CodeAssistantTool.name in state.agent.tools) == (permission == "full_access")
        tool = state.agent.tools[CodeAssistantTool.name]
        blocked = await tool.invoke({"assistant": "codex", "task": "write", "mode": "workspace-write"})
        assert not blocked.success and "INVALID_TOOL_ARGUMENTS" in blocked.error
        response = await host.prompt(session_id=session.session_id, prompt=[text_block("Ask Codex to read")])
        assert response.stop_reason == "end_turn"
        assert len(seen) == 2 and "已拒绝" in seen[0] and "answer read-only" in seen[1]
    finally:
        await host.aclose()


async def test_no_approval_or_no_host_means_no_process(tmp_path, adapter):
    tool = CodeAssistantTool(tmp_path, adapter)
    args = {"assistant": "codex", "task": "read"}
    for ctx in (None, context(False)):
        result = await tool.invoke(args, context=ctx)
        assert not result.success and "未发送任务" in result.error
    for extra in ({"mode": "workspace-write"}, {"assistant": "other"}, {"_negotiator": True}):
        assert not (await tool.invoke({**args, **extra}, context=context())).success
    assert not (tmp_path / "methods").exists()
    assert (await invoke(tool, "read")).success
    assert not (await tool.invoke(args, context=context(False))).success
    assert (tmp_path / "methods").read_text().count("initialize") == 1


async def test_acp_runner_respects_another_providers_session_and_mode(tmp_path, adapter):
    second = acp_assistant.AcpAdapter("Example", (adapter,), "inspect", {"ASSISTANT_POLICY": "inspect"},
                                     {"example": {"temporary": True}})
    result = await acp_assistant.run_assistant(second, tmp_path, "inspect")
    assert result.success and result.content == "answer inspect"


async def test_cli_approval_is_for_this_exact_task_only(tmp_path, adapter, capsys, monkeypatch):
    from box_agent import cli_permissions

    choices = iter(["1", "2"])

    async def pick():
        return next(choices)

    monkeypatch.setattr(cli_permissions, "_prompt_choice", pick)
    tool = CodeAssistantTool(tmp_path, adapter)
    negotiator = cli_permissions.CLIPermissionNegotiator(cli_permissions.GrantStore())
    ctx = ToolInvocationContext(permission_negotiator=negotiator)
    assert (await tool.invoke({"assistant": "codex", "task": "read"}, context=ctx)).success
    assert not (await tool.invoke({"assistant": "codex", "task": "again"}, context=ctx)).success
    assert (tmp_path / "task").read_text() == "read"
    output = capsys.readouterr().out
    assert output.count("将要发送的任务") == 2 and "始终允许" not in output


async def test_bundled_adapter_pins_paths_and_excludes_project_programs(tmp_path, monkeypatch):
    from pathlib import Path

    project = tmp_path / "project"
    project.mkdir()
    suffix = ".exe" if os.name == "nt" else ""
    for root in (tmp_path, project):
        for name in ("node", "codex"):
            exe = root / (name + suffix)
            exe.touch()
            exe.chmod(0o755)
    script = tmp_path / "dist" / "index.js"
    script.parent.mkdir()
    script.touch()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("BOX_AGENT_CODEX_ACP_JS", str(script))
    monkeypatch.setenv("BOX_AGENT_NODE", str(tmp_path / ("node" + suffix)))
    monkeypatch.setenv("PATH", os.pathsep.join((".", str(project), str(tmp_path))))
    adapter = code_assistant_tool._codex(project, None)
    assert adapter.command == (os.environ["BOX_AGENT_NODE"], str(script))
    assert adapter.env["CODEX_PATH"] == str(tmp_path / ("codex" + suffix))
    assert adapter.read_only_mode == "read-only"

    async def launch(*args, **kwargs):
        assert args == adapter.command
        assert kwargs["env"]["PATH"] == str(tmp_path)
        raise FileNotFoundError()

    if os.name != "nt":
        monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
        result = await invoke(CodeAssistantTool(project), "read")
        assert not result.success and "无法启动" in result.error
    monkeypatch.setenv("BOX_AGENT_NODE", str(tmp_path / "missing"))
    assert "Node.js" in code_assistant_tool._codex(project, None)


@pytest.mark.parametrize("choice", ["approve", "approve_session", "reject", "lost"])
async def test_desktop_selection_is_explicit_one_shot_and_only_shares_user_request(tmp_path, adapter, choice):
    seen = []
    requests = []

    class Host(DummyConn):
        async def request_permission(self, session_id, tool_call, options):
            requests.append(tool_call.raw_input)
            assert [option.option_id for option in options] == ["approve", "reject"]
            if choice == "lost":
                raise ConnectionError()
            return schema.RequestPermissionResponse(outcome=schema.AllowedOutcome(outcome="selected", option_id=choice))

    class Parent(DummyLLM):
        async def generate_stream(self, messages, tools, **kwargs):
            if not seen:
                seen.append([m.content for m in messages if m.role == "user" and m.source != "runtime"][-1])
                call = ToolCall(id="retry", type="function", function=FunctionCall(
                    name=CodeAssistantTool.name, arguments={"assistant": "codex", "task": "retry"},
                ))
                yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[call])
                return
            if len([m for m in messages if m.role == "user" and m.source != "runtime"]) > 1:
                seen.append([m.content for m in messages if m.role == "user" and m.source != "runtime"][-1])
            else:
                assert any(m.role == "tool" and "未获本次" in m.content for m in messages)
            yield StreamEvent(type="text", delta="done")
            yield StreamEvent(type="finish", finish_reason="stop")

    conn = Host()
    host = BoxACPAgent(conn, config(tmp_path, adapter), Parent(), [], "system")
    try:
        session = await host.new_session(cwd=str(tmp_path), mcp_servers=[], sessionMode="code_agent",
                                         permissionMode="full_access")
        assert session.field_meta["capabilities"]["codeAssistantVersions"] == [1]
        response = await host.prompt(session_id=session.session_id, prompt=[text_block("original")],
            codeAssistant="codex", inputContext={"schemaVersion": 1, "userRequest": "original",
                                                 "appshot": {"text": "private clipboard"}})
        assert response.stop_reason == "end_turn"
        assert len(requests) == 1 and requests[0]["command"] == "original"
        assert requests[0]["operation"] == "codex" and requests[0]["persistentSupported"] is False
        if choice == "approve":
            assert (tmp_path / "task").read_text() == "original"
            assert "answer read-only" in seen[0]
            assert "exact values" in seen[0]
        else:
            assert not (tmp_path / "methods").exists()
            assert "未获本次" in seen[0]
        await host.prompt(session_id=session.session_id, prompt=[text_block("next")])
        assert len(requests) == 1 and "answer read-only" not in seen[-1]
        assert len(seen) == 2 and "next" in seen[-1]
    finally:
        await host.aclose()


async def test_desktop_never_runs_assistant_in_ordinary_or_non_full_access_sessions(tmp_path, adapter):
    host = BoxACPAgent(ApprovingConn(), config(tmp_path, adapter), DummyLLM(), [], "system")
    try:
        for session_mode, perm in [("general", "full_access"), ("code_agent", "unrestricted_filesystem")]:
            session = await host.new_session(cwd=str(tmp_path), mcp_servers=[], sessionMode=session_mode,
                                             permissionMode=perm)
            response = await host.prompt(session_id=session.session_id, prompt=[text_block("read")],
                                         codeAssistant="codex")
            assert response.stop_reason == "end_turn"
        assert not (tmp_path / "methods").exists()
    finally:
        await host.aclose()


async def test_partial_result_and_failure_visible_to_host_and_parent(tmp_path, adapter):
    conn = ApprovingConn()
    host = BoxACPAgent(conn, config(tmp_path, adapter), DummyLLM(), [], "system")
    try:
        session = await host.new_session(cwd=str(tmp_path), mcp_servers=[], sessionMode="code_agent",
                                         permissionMode="full_access")
        await host.prompt(session_id=session.session_id, prompt=[text_block("short")], codeAssistant="codex")
        failed = [u.update for u in conn.updates if getattr(u.update, "status", None) == "failed"]
        assert any("answer read-only" in str(u.content) and "max_tokens" in str(u.content) for u in failed)
        messages = host._sessions[session.session_id].agent.messages
        record = next(m.input_facts for m in messages if m.role == "user")
        assert "max_tokens" in record["code_assistant_tool"]["content"]
        calls = (tmp_path / "methods").read_bytes()
        conn.updates.clear()
        await host.load_session(str(tmp_path), session.session_id)
        replay = [u.update for u in conn.updates if getattr(u.update, "status", None) == "failed"]
        assert any("answer read-only" in str(u.content) and "max_tokens" in str(u.content) for u in replay)
        assert (tmp_path / "methods").read_bytes() == calls
    finally:
        await host.aclose()
