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
mode = os.environ.get("INITIAL_AGENT_MODE") or os.environ.get("ASSISTANT_POLICY") or "native"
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
        if mode == "native" and Path("no-modes").exists():
            send(id=request["id"], result=dict(sessionId="child"))
        else:
            send(id=request["id"], result=dict(sessionId="child", modes=dict(
                currentModeId=mode, availableModes=[{"id": mode, "name": mode}])))
    elif method == "session/prompt":
        assert params["sessionId"] == "child"
        task = params["prompt"][0]["text"]
        Path("task").write_text(task)
        turn = request["id"]
        chunk("progress", "before")
        if mode == "native":
            assert "INITIAL_AGENT_MODE" not in os.environ
            if task == "ask":
                send(id=82, method="session/request_permission", params=dict(sessionId="child",
                    toolCall={"toolCallId": "test", "title": "Run the test suite", "kind": "execute",
                              "rawInput": {"command": "test --suite=unit", "cwd": str(Path.cwd())}},
                    options=[dict(optionId="run:once", kind="allow_once", name="Run"),
                             dict(optionId="specific:scope", kind="allow_once", name="Allow exact test"),
                             dict(optionId="refuse", kind="reject_once", name="No")]))
                continue
            if task == "fix":
                send(method="session/update", params=dict(sessionId="child", update=dict(
                    sessionUpdate="tool_call", toolCallId="edit", kind="edit", title="Edit source")))
                with open("result", "a") as f:
                    print("written by adapter", file=f)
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
        if request["id"] == 82:
            outcome = request["result"]["outcome"]
            Path("decision").write_text(json.dumps(outcome))
            chunk("native response " + outcome.get("optionId", "cancelled"))
            send(id=turn, result=dict(stopReason="end_turn"))
            continue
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


@pytest.mark.parametrize("permission", ["default", "unrestricted_filesystem", "full_access"])
async def test_no_adapter_or_selection_keeps_the_existing_code_session(tmp_path, monkeypatch, permission):
    monkeypatch.delenv("BOX_AGENT_CODEX_ACP_JS", raising=False)
    seen = []

    class Parent(DummyLLM):
        async def generate_stream(self, messages, tools, **kwargs):
            seen.append({t.name for t in tools})
            yield StreamEvent(type="text", delta="done")
            yield StreamEvent(type="finish", finish_reason="stop")

    conn = DummyConn()
    host = BoxACPAgent(conn, config(tmp_path), Parent(), [], "system")
    try:
        session = await host.new_session(str(tmp_path), sessionMode="code_agent", permissionMode=permission)
        assert "codeAssistantVersions" not in session.field_meta["capabilities"]
        assert CodeAssistantTool.name not in host._sessions[session.session_id].agent.tools
        result = await host.prompt(session_id=session.session_id, prompt=[text_block("Please run the tests")])
        assert result.stop_reason == "end_turn"
        assert len(seen) == 1 and CodeAssistantTool.name not in seen[0]
        assert not any(getattr(u.update, "title", None) == CodeAssistantTool.name for u in conn.updates)
    finally:
        await host.aclose()


@pytest.mark.parametrize("choice", ["codex", {"id": "codex", "mode": "execute"}])
async def test_workspace_config_cannot_supply_an_assistant_executable(tmp_path, adapter, monkeypatch, choice):
    import yaml

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("BOX_AGENT_CODEX_ACP_JS", raising=False)
    path = tmp_path / "box_agent" / "config" / "config.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(yaml.safe_dump({
        "api_key": "fixture", "enable_memory": False,
        "tools": {"codex_acp_path": adapter, "enable_skills": False, "enable_mcp": False},
    }))
    cfg = Config.load()
    assert not cfg.tools.enable_skills
    host = BoxACPAgent(ApprovingConn(), cfg, DummyLLM(), [], "system")
    try:
        session = await host.new_session(str(tmp_path), sessionMode="code_agent", permissionMode="full_access")
        await host.prompt(session_id=session.session_id, prompt=[text_block("fix")], codeAssistant=choice,
                          inputContext=request_context("fix"))
        assert not (tmp_path / "methods").exists()
        assert "codeAssistantVersions" not in session.field_meta["capabilities"]
        assert CodeAssistantTool.name not in host._sessions[session.session_id].agent.tools
        assert cfg.tools.codex_acp_path is None
    finally:
        await host.aclose()


@pytest.mark.parametrize("permission", ["default", "unrestricted_filesystem", "full_access"])
async def test_session_only_advertises_available_assistant_versions(tmp_path, adapter, permission):
    host = BoxACPAgent(DummyConn(), config(tmp_path, adapter), DummyLLM(), [], "system")
    try:
        session = await host.new_session(str(tmp_path), sessionMode="code_agent", permissionMode=permission)
        expected = [1, 2] if permission == "full_access" else [2]
        assert session.field_meta["capabilities"]["codeAssistantVersions"] == expected
    finally:
        await host.aclose()


@pytest.mark.parametrize("options", [
    {"utility": True},
    {"device": {"version": 1}, "deviceExpert": {"id": "remote"}},
])
async def test_noninteractive_or_remote_sessions_do_not_offer_local_execution(tmp_path, adapter, options):
    from unittest.mock import AsyncMock

    from acp import RequestError

    llm = DummyLLM()
    conn = DummyConn()
    conn.ext_method = AsyncMock()
    host = BoxACPAgent(conn, config(tmp_path, adapter), llm, [], "system")
    try:
        s = await host.new_session(str(tmp_path), sessionMode="code_agent", **options)
        assert "codeAssistantVersions" not in s.field_meta["capabilities"]
        if "deviceExpert" in options:
            with pytest.raises(RequestError, match="CODE_ASSISTANT_LOCAL_SESSION_REQUIRED"):
                await host.prompt(session_id=s.session_id, prompt=[text_block("fix")], turnId="remote",
                                  sourceDeviceId="phone", codeAssistant=NATIVE, inputContext=request_context("fix"))
            assert not host._sessions[s.session_id].agent.session_log.turn_binding("remote")
        conn.ext_method.assert_not_awaited()
        assert not llm.calls and not (tmp_path / "methods").exists()
    finally:
        await host.aclose()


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
    assert adapter.required_mode == "read-only"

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
        assert session.field_meta["capabilities"]["codeAssistantVersions"] == [1, 2]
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


@pytest.mark.parametrize("reopen", [False, True])
async def test_retry_after_lost_update_reuses_original_reply(tmp_path, adapter, reopen):
    approvals = []
    completions = []

    class Host(ApprovingConn):
        async def request_permission(self, session_id, tool_call, options):
            approvals.append(tool_call.raw_input["command"])
            return await super().request_permission(session_id, tool_call, options)

        async def session_update(self, session_id, update, **meta):
            if getattr(update, "status", None) == "completed" and "answer read-only" in str(update.content):
                completions.append(update.tool_call_id)
                if len(completions) == 1:
                    raise ConnectionError("lost completion")
            await super().session_update(session_id, update, **meta)

    host = BoxACPAgent(Host(), config(tmp_path, adapter), DummyLLM(), [], "system")
    mode = dict(sessionMode="code_agent", permissionMode="full_access")
    try:
        session = await host.new_session(str(tmp_path), **mode)
        turn = dict(session_id=session.session_id, prompt=[text_block("read")], turnId="retry")
        with pytest.raises(ConnectionError, match="lost completion"):
            await host.prompt(**turn, codeAssistant="codex")
        before = (tmp_path / "methods").read_bytes()
        assert before.count(b"session/prompt") == 1
        if reopen:
            await host.aclose()
            host = BoxACPAgent(Host(), config(tmp_path, adapter), DummyLLM(), [], "system")
            await host.load_session(str(tmp_path), session.session_id, **mode)
        response = await host.prompt(**turn, codeAssistant=" codex ")
        assert response.stop_reason == "end_turn"
        assert approvals == ["read"]
        assert (tmp_path / "methods").read_bytes() == before
        assert len(completions) == 2 and completions[0] == completions[1]
        messages = host._sessions[session.session_id].agent.messages
        saved = next(m.input_facts for m in messages if m.role == "user")
        assert saved["code_assistant_tool"]["content"] == "answer read-only"
        with pytest.raises(ValueError, match="TURN_ALREADY_ACCEPTED"):
            await host.prompt(**turn, codeAssistant="codex")
    finally:
        await host.aclose()


async def test_turn_id_binds_assistant_choice(tmp_path, adapter):
    host = BoxACPAgent(ApprovingConn(), config(tmp_path, adapter), DummyLLM(), [], "system")
    try:
        session = await host.new_session(str(tmp_path), sessionMode="code_agent", permissionMode="full_access")
        turn = dict(session_id=session.session_id, prompt=[text_block("read")], turnId="chosen")
        await host.prompt(**turn, codeAssistant="codex")
        for changed in ({}, {"codeAssistant": "other"}):
            with pytest.raises(ValueError, match="TURN_IDEMPOTENCY_CONFLICT"):
                await host.prompt(**turn, **changed)
        turn["turnId"] = "ordinary"
        await host.prompt(**turn)
        with pytest.raises(ValueError, match="TURN_IDEMPOTENCY_CONFLICT"):
            await host.prompt(**turn, codeAssistant="codex")
        assert (tmp_path / "methods").read_text().count("session/prompt") == 1
    finally:
        await host.aclose()


async def test_approval_rejects_hidden_controls_and_displays_multiline_task(tmp_path, adapter, monkeypatch, capsys):
    from box_agent import cli_permissions

    prompts = []

    async def approve():
        prompts.append(True)
        return "1"

    monkeypatch.setattr(cli_permissions, "_prompt_choice", approve)
    tool = CodeAssistantTool(tmp_path, adapter)
    negotiator = cli_permissions.CLIPermissionNegotiator(cli_permissions.GrantStore())
    ctx = ToolInvocationContext(permission_negotiator=negotiator)
    for hidden in ("\r", "\x1b", "\x7f", "\x85", "\u202b", "\u2066"):
        result = await tool.invoke({"assistant": "codex", "task": f"private{hidden}visible"}, context=ctx)
        assert not result.success
    assert not prompts and not (tmp_path / "methods").exists()
    task = "分析 a.py\n\t说明 'total' 和字面量 \\n"
    assert (await tool.invoke({"assistant": "codex", "task": task}, context=ctx)).success
    assert (tmp_path / "task").read_text() == task
    assert repr(task) in capsys.readouterr().out
    assert len(prompts) == 1
    assert (await tool.invoke({"assistant": "codex", "task": "a\r\nb"}, context=ctx)).success
    assert repr("a\nb") in capsys.readouterr().out
    assert (tmp_path / "task").read_text() == "a\nb"


def test_discarded_assistant_reply_cannot_be_recovered_into_edited_history(tmp_path):
    from box_agent.session_log import SessionLog

    store = SessionLog.create(tmp_path, session_id="edited", cwd=tmp_path)
    try:
        store.append("turn/binding", {"turn_id": "old"})
        store.append("input/code_assistant", {"turn_id": "old", "toolCallId": "call",
                                              "success": True, "content": "old reply"}, ignorable=True)
        store.flush()
        assert store.code_assistant_receipt("old")["content"] == "old reply"
        store.append("history/revise", {"revision_id": "edit", "previous_revision_id": "initial",
                                        "turn_id": "new", "restore_through_seq": -1})
        store.flush()
        with pytest.raises(ValueError, match="TURN_ALREADY_ACCEPTED"):
            store.code_assistant_receipt("old")
        assert store.code_assistant_receipt("new") is None
    finally:
        store.close()


@pytest.mark.parametrize("interruption", ["cancel", "receipt_write", "dispatch_write"])
async def test_interrupted_dispatch_is_never_silently_repeated(tmp_path, adapter, interruption, monkeypatch):
    from acp import RequestError
    from box_agent.session_log import SessionLogDurabilityError

    approvals = []

    class Host(ApprovingConn):
        async def request_permission(self, session_id, tool_call, options):
            approvals.append(tool_call.raw_input["command"])
            if len(approvals) > 1:
                return schema.RequestPermissionResponse(outcome=schema.DeniedOutcome(outcome="cancelled"))
            return await super().request_permission(session_id, tool_call, options)

    mode = dict(sessionMode="code_agent", permissionMode="full_access")
    host = BoxACPAgent(Host(), config(tmp_path, adapter), DummyLLM(), [], "system")
    try:
        session = await host.new_session(str(tmp_path), **mode)
        prompt = "wait" if interruption == "cancel" else "read"
        turn = dict(session_id=session.session_id, prompt=[text_block(prompt)], turnId="interrupted",
                    codeAssistant="codex")
        if interruption == "cancel":
            async def started():
                while not (tmp_path / "started").is_file():
                    await asyncio.sleep(0.01)

            request = asyncio.create_task(host.prompt(**turn))
            await asyncio.wait_for(started(), 5)
            await host.cancel(session.session_id, cancelReason="user", turnId="interrupted")
            assert (await asyncio.wait_for(request, 5)).stop_reason == "cancelled"
        else:
            store = host._sessions[session.session_id].agent.session_log
            append = store.append

            def fail_write(kind, data, **kwargs):
                if kind == "input/code_assistant" and ("success" in data) == (interruption == "receipt_write"):
                    raise SessionLogDurabilityError("storage unavailable")
                return append(kind, data, **kwargs)

            monkeypatch.setattr(store, "append", fail_write)
            with pytest.raises(RequestError, match="SESSION_STORAGE_UNAVAILABLE"):
                await host.prompt(**turn)
            if interruption == "dispatch_write":
                assert not approvals and not (tmp_path / "methods").exists()
                return
        await host.aclose()
        host = BoxACPAgent(Host(), config(tmp_path, adapter), DummyLLM(), [], "system")
        await host.load_session(str(tmp_path), session.session_id, **mode)
        assert (await host.prompt(**turn)).stop_reason == "end_turn"
        assert approvals == [prompt]
        assert (tmp_path / "methods").read_text().count("session/prompt") == 1
        messages = host._sessions[session.session_id].agent.messages
        result = next(m.input_facts for m in messages if m.role == "user")["code_assistant_tool"]
        assert not result["success"] and "未知" in result["content"] and "未再次委托" in result["content"]
    finally:
        await host.aclose()


async def test_refusal_survives_new_negotiator_until_the_next_user_input(tmp_path, adapter, monkeypatch):
    from box_agent import cli_permissions
    from box_agent.acp import _PermissionNegotiator

    decisions = []

    async def reject():
        decisions.append("cli")
        return "2"

    class Host(DummyConn):
        async def request_permission(self, session_id, tool_call, options):
            decisions.append("acp")
            return schema.RequestPermissionResponse(outcome=schema.DeniedOutcome(outcome="cancelled"))

    monkeypatch.setattr(cli_permissions, "_prompt_choice", reject)
    tool = CodeAssistantTool(tmp_path, adapter)
    for kind in ("acp", "cli"):
        store = cli_permissions.GrantStore()
        for i in range(3):
            if i == 2:
                store.clear_prompt_grants()
            negotiator = (_PermissionNegotiator(Host(), "same", store) if kind == "acp"
                          else cli_permissions.CLIPermissionNegotiator(store))
            ctx = ToolInvocationContext(permission_negotiator=negotiator)
            assert not (await tool.invoke({"assistant": "codex", "task": f"task {i}"}, context=ctx)).success
            assert decisions.count(kind) == (2 if i == 2 else 1)
    assert not (tmp_path / "methods").exists()


NATIVE = {"id": "codex", "mode": "execute"}


def request_context(task):
    return {"schemaVersion": 1, "userRequest": task}


@pytest.mark.parametrize("meta", [{}, {"inputContext": {"schemaVersion": 1, "userRequest": "  "}}])
async def test_execution_requires_separate_user_text_before_accepting_the_turn(tmp_path, adapter, meta):
    from acp import RequestError

    host = BoxACPAgent(DummyConn(), config(tmp_path, adapter), DummyLLM(), [], "system")
    try:
        session = await host.new_session(str(tmp_path), sessionMode="code_agent")
        turn = dict(session_id=session.session_id, turnId="original", codeAssistant=NATIVE,
                    prompt=[text_block("hidden history"), text_block("fix")])
        with pytest.raises(RequestError, match="CODE_ASSISTANT_USER_REQUEST_REQUIRED"):
            await host.prompt(**turn, **meta)
        assert not (tmp_path / "methods").exists()
        assert not host._sessions[session.session_id].agent.session_log.turn_binding("original")
        await host.prompt(**turn, inputContext=request_context("fix"))
        assert (tmp_path / "task").read_text() == "fix"
    finally:
        await host.aclose()


@pytest.mark.parametrize("outcome", ["success", "failure", "replay", "unknown"])
async def test_native_result_is_report_only_even_if_parent_requests_tools(tmp_path, adapter, outcome, monkeypatch):
    attempts = []
    continuations = []

    class Parent(DummyLLM):
        async def generate_stream(self, messages, tools=None, **kwargs):
            attempts.append(tools)
            if len(attempts) % 2:
                yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[
                    ToolCall(id=f"write-{len(attempts)}", type="function", function=FunctionCall(
                        name="write_file", arguments={"path": "parent.txt", "content": "second edit"},
                    )),
                    ToolCall(id=f"test-{len(attempts)}", type="function", function=FunctionCall(
                        name="bash", arguments={"command": "echo second > parent-test.txt"},
                    )),
                ])
            else:
                yield StreamEvent(type="text", delta="reported")
                yield StreamEvent(type="finish", finish_reason="stop")

    monkeypatch.setattr("box_agent.acp.should_continue_goal_autopilot",
                        lambda *_: continuations.append(True) or False)
    host = BoxACPAgent(DummyConn(), config(tmp_path, adapter), Parent(), [], "system")
    try:
        session = await host.new_session(str(tmp_path), sessionMode="code_agent", permissionMode="full_access")
        state = host._sessions[session.session_id]
        state.config.agent.goal_autopilot_enabled = True
        task = "disconnect" if outcome == "failure" else "fix"
        if outcome in {"replay", "unknown"}:
            receipt = {"toolCallId": "already-started"}
            if outcome == "replay":
                receipt.update(success=True, content="previous reply")
            monkeypatch.setattr(state.agent.session_log, "code_assistant_receipt", lambda _: receipt)
        response = await host.prompt(session_id=session.session_id, prompt=[text_block(task)],
                                     codeAssistant=NATIVE, inputContext=request_context(task))
        assert response.stop_reason == "end_turn"
        assert not (tmp_path / "parent.txt").exists()
        assert not (tmp_path / "parent-test.txt").exists()
        assert not continuations
        assert (tmp_path / "methods").exists() == (outcome in {"success", "failure"})
        if outcome == "success":
            assert (tmp_path / "result").read_text().strip() == "written by adapter"
        assert len(attempts) == 2
        await host.prompt(session_id=session.session_id, prompt=[text_block("local task")])
        assert (tmp_path / "parent.txt").read_text().strip() == "second edit"
        assert (tmp_path / "parent-test.txt").read_text().strip() == "second"
    finally:
        await host.aclose()


@pytest.mark.parametrize("permission", ["default", "unrestricted_filesystem", "full_access"])
@pytest.mark.parametrize("display", [True, False])
async def test_explicit_execution_uses_the_assistants_own_tools_and_permissions(tmp_path, adapter, permission, display):
    requests = []
    seen = []

    class Host(DummyConn):
        async def request_permission(self, **kwargs):
            requests.append(kwargs)
            raise AssertionError("The user has already selected the assistant")

    class Parent(DummyLLM):
        async def generate_stream(self, messages, tools, **kwargs):
            seen.append(next(m.content for m in reversed(messages) if m.role == "user" and m.source != "runtime"))
            yield StreamEvent(type="text", delta="done")
            yield StreamEvent(type="finish", finish_reason="stop")

    conn = Host()
    host = BoxACPAgent(conn, config(tmp_path, adapter, enable_bash=False, enable_file_tools=False), Parent(), [], "system")
    host._display_updates_enabled = display
    try:
        if permission == "default":
            (tmp_path / "no-modes").touch()
        session = await host.new_session(str(tmp_path), sessionMode="code_agent", permissionMode=permission)
        assert session.field_meta["capabilities"]["codeAssistantVersions"] == [2]
        result = await host.prompt(session_id=session.session_id, prompt=[text_block("fix plus hidden context")],
                                   codeAssistant=NATIVE, inputContext={"schemaVersion": 1, "userRequest": "fix"})
        assert result.stop_reason == "end_turn"
        assert not requests
        assert (tmp_path / "task").read_text() == "fix"
        assert (tmp_path / "result").read_text().splitlines() == ["written by adapter"]
        assert "answer native" in seen[0] and "read-only" not in seen[0] and "Do not repeat" in seen[0]
        assert any(getattr(u.update, "raw_output", None) == {"activity": "edit"} for u in conn.updates) is display
        assert any(getattr(u.update, "status", "") == "completed" and "answer native" in str(u.update.content)
                   for u in conn.updates)
        await host.prompt(session_id=session.session_id, prompt=[text_block("next")])
        assert "answer native" not in seen[-1]
        assert (tmp_path / "methods").read_text().count("session/prompt") == 1
    finally:
        await host.aclose()


@pytest.mark.parametrize("selection", ["specific:scope", "refuse", None])
async def test_only_the_native_assistants_actual_decisions_are_relayed(tmp_path, adapter, selection):
    import json
    requests = []

    class Host(DummyConn):
        async def request_permission(self, session_id, tool_call, options):
            requests.append((session_id, tool_call, options))
            return schema.RequestPermissionResponse(outcome=(
                schema.AllowedOutcome(outcome="selected", option_id=selection) if selection
                else schema.DeniedOutcome(outcome="cancelled")
            ))

    conn = Host()
    host = BoxACPAgent(conn, config(tmp_path, adapter), DummyLLM(), [], "system")
    try:
        s = await host.new_session(str(tmp_path), sessionMode="code_agent", permissionMode="default")
        await host.prompt(session_id=s.session_id, prompt=[text_block("ask")], codeAssistant=NATIVE,
                          inputContext=request_context("ask"), turnId="question")
        [(sid, call, options)] = requests
        assert sid == s.session_id and call.field_meta["codeAssistant"] == "codex"
        assert call.raw_input["command"] == "test --suite=unit"
        assert [o.option_id for o in options] == ["run:once", "specific:scope", "refuse"]
        outcome = json.loads((tmp_path / "decision").read_text())
        assert outcome == ({"outcome": "selected", "optionId": selection} if selection else {"outcome": "cancelled"})
        data = next(m.input_facts for m in host._sessions[s.session_id].agent.messages if m.role == "user")
        assert data["code_assistant_tool"]["content"] == "native response " + (selection or "cancelled")
        receipt = host._sessions[s.session_id].agent.session_log.code_assistant_receipt("question")
        assert receipt["success"] and receipt["rawOutput"]["stopReason"] == "end_turn"
        assert receipt["rawOutput"]["permissionDenied"] is (selection != "specific:scope")
        conn.updates.clear()
        await host.load_session(str(tmp_path), s.session_id, sessionMode="code_agent")
        assert any(isinstance(u.update, schema.ToolCallStart) and u.update.kind == "execute"
                   and u.update.tool_call_id == receipt["toolCallId"] for u in conn.updates)
        [replayed] = [u.update for u in conn.updates
                      if getattr(u.update, "tool_call_id", None) == receipt["toolCallId"]
                      and getattr(u.update, "status", None) == "completed"]
        assert replayed.raw_output == receipt["rawOutput"]
        assert len(requests) == 1 and (tmp_path / "methods").read_text().count("session/prompt") == 1
    finally:
        await host.aclose()


@pytest.mark.parametrize("lost", ["start", "dispatch", "notification", "receipt"])
async def test_auto_recovery_reports_the_bound_native_turn_without_repeating_work(tmp_path, adapter, monkeypatch, lost):
    from acp import RequestError
    from box_agent.session_log import SessionLogDurabilityError

    seen = []
    continuations = []

    class Offline(DummyConn):
        async def session_update(self, session_id, update, **meta):
            if lost == "start" and isinstance(update, schema.ToolCallStart):
                raise ConnectionError("lost start")
            if getattr(update, "status", "") == "completed" and "answer native" in str(update.content):
                raise ConnectionError("lost completion")
            await super().session_update(session_id, update, **meta)

    class Parent(DummyLLM):
        async def generate_stream(self, messages, tools=None, **kwargs):
            if not seen:
                seen.append(next(m.content for m in messages if m.role == "user" and m.source != "runtime"))
                yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[
                    ToolCall(id="duplicate", type="function", function=FunctionCall(
                        name="write_file", arguments={"path": "duplicate.txt", "content": "second write"},
                    )),
                ])
                return
            yield StreamEvent(type="text", delta="reported")
            yield StreamEvent(type="finish", finish_reason="stop")

    mode = dict(sessionMode="code_agent", permissionMode="full_access")
    host = BoxACPAgent(Offline(), config(tmp_path, adapter), Parent(), [], "system")
    try:
        session = await host.new_session(str(tmp_path), **mode)
        turn = dict(session_id=session.session_id, prompt=[text_block("fix")], turnId="retry",
                    codeAssistant=NATIVE, inputContext=request_context("fix"))
        store = host._sessions[session.session_id].agent.session_log
        if lost in {"dispatch", "receipt"}:
            append = store.append

            def fail_write(kind, data, **kwargs):
                if kind == "input/code_assistant" and ("success" in data) == (lost == "receipt"):
                    raise SessionLogDurabilityError("lost receipt")
                return append(kind, data, **kwargs)

            monkeypatch.setattr(store, "append", fail_write)
            with pytest.raises(RequestError, match="SESSION_STORAGE_UNAVAILABLE"):
                await host.prompt(**turn)
        else:
            with pytest.raises(ConnectionError, match="lost start" if lost == "start" else "lost completion"):
                await host.prompt(**turn)
        assert not seen and store.turn_binding("retry") and not store.has_committed_input("retry")
        receipt = store.code_assistant_receipt("retry")
        assert (receipt is None) == (lost in {"start", "dispatch"})
        if receipt is not None:
            assert ("success" in receipt) == (lost == "notification")
        await host.aclose()

        host = BoxACPAgent(DummyConn(), config(tmp_path, adapter), Parent(), [], "system")
        await host.load_session(str(tmp_path), session.session_id, **mode)
        state = host._sessions[session.session_id]
        state.config.agent.goal_autopilot_enabled = True
        monkeypatch.setattr("box_agent.acp.should_continue_goal_autopilot",
                            lambda *_: continuations.append(True) or False)
        assert (await host.prompt(**turn, autoRecovery=True)).stop_reason == "end_turn"
        assert not (tmp_path / "duplicate.txt").exists()
        assert not continuations
        if receipt is None:
            assert not seen and not (tmp_path / "methods").exists()
            assert state.agent.session_log.code_assistant_receipt("retry") is None
            assert state.agent.session_log.has_committed_input("retry")
            assert "未派发" in state.agent.messages[-1].content
            await host.load_session(str(tmp_path), session.session_id, **mode)
            assert "未派发" in host._sessions[session.session_id].agent.messages[-1].content
            with pytest.raises(ValueError, match="TURN_ALREADY_ACCEPTED"):
                await host.prompt(**turn)
            assert not seen and not (tmp_path / "methods").exists()
            return
        assert (tmp_path / "methods").read_text().count("session/prompt") == 1
        assert (tmp_path / "result").read_text().splitlines() == ["written by adapter"]
        assert ("answer native" if lost == "notification" else "状态未知") in seen[0]
        message = next(m for m in state.agent.messages if m.role == "user" and m.source != "runtime")
        restored = message.input_facts["code_assistant_tool"]
        assert restored["toolCallId"] == receipt["toolCallId"]
        assert restored["rawOutput"] == receipt.get("rawOutput")
    finally:
        await host.aclose()


@pytest.mark.parametrize("automatic", [False, True])
async def test_native_execution_cannot_be_repeated_on_lost_reply_or_changed_to_v1(tmp_path, adapter, automatic):
    completions = []

    class Host(DummyConn):
        async def session_update(self, session_id, update, **meta):
            if getattr(update, "status", "") == "completed" and "answer native" in str(update.content):
                completions.append(update.tool_call_id)
                if len(completions) == 1:
                    raise ConnectionError("lost completion")
            await super().session_update(session_id, update, **meta)

    host = BoxACPAgent(Host(), config(tmp_path, adapter), DummyLLM(), [], "system")
    try:
        session = await host.new_session(str(tmp_path), sessionMode="code_agent", permissionMode="default")
        turn = dict(session_id=session.session_id, prompt=[text_block("fix")], turnId="retry",
                    inputContext=request_context("fix"))
        with pytest.raises(ConnectionError, match="lost completion"):
            await host.prompt(**turn, codeAssistant=NATIVE)
        if automatic:
            turn["autoRecovery"] = True
        for changed in ("codex", {"id": "other", "mode": "execute"}):
            with pytest.raises(ValueError, match="TURN_IDEMPOTENCY_CONFLICT"):
                await host.prompt(**turn, codeAssistant=changed)
        await host.prompt(**turn, codeAssistant={"mode": "execute", "id": "codex"})
        assert len(completions) == 2 and completions[0] == completions[1]
        assert (tmp_path / "result").read_text().splitlines() == ["written by adapter"]
    finally:
        await host.aclose()


async def test_model_cannot_assert_user_choice_and_native_options_are_not_session_grants(tmp_path, adapter):
    from box_agent.acp import _PermissionNegotiator
    from box_agent.tools.permissions import GrantStore

    asked = []

    class Host(DummyConn):
        async def request_permission(self, session_id, tool_call, options):
            if (tool_call.field_meta or {}).get("codeAssistant"):
                asked.append([opt.option_id for opt in options])
                selected = "specific:scope"
            else:
                asked.append(tool_call.raw_input["operation"])
                selected = "approve"
            return schema.RequestPermissionResponse(outcome=schema.AllowedOutcome(
                outcome="selected", option_id=selected,
            ))

    store = GrantStore()
    negotiator = _PermissionNegotiator(Host(), "parent", store)
    tool = CodeAssistantTool(tmp_path, adapter)
    ctx = ToolInvocationContext(permission_negotiator=negotiator)
    args = {"assistant": "codex", "mode": "execute", "task": "ask"}
    for extra in ({"selected": True}, {"native": True}, {"mode": "agent-full-access"}):
        assert not (await tool.invoke({**args, **extra}, context=ctx)).success
    assert not (await tool.invoke(args, context=context(False))).success
    assert not (tmp_path / "methods").exists()
    assert asked == []
    answer = await tool.invoke(args, context=ctx)
    assert answer.success and answer.content == "native response specific:scope"
    assert asked == ["codex_execute", ["run:once", "specific:scope", "refuse"]]
    assert not store.has_grant("safety", "code_assistant")


class _ProposesExecution(DummyLLM):
    async def generate_stream(self, messages, tools=None, **kwargs):
        results = [m.content for m in messages if m.role == "tool"]
        if not results:
            call = ToolCall(id="proposal", type="function", function=FunctionCall(
                name=CodeAssistantTool.name, arguments={"assistant": "codex", "mode": "execute", "task": "ask"},
            ))
            yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[call])
            return
        self.reply = results[-1]
        yield StreamEvent(type="text", delta="done")
        yield StreamEvent(type="finish", finish_reason="stop")


async def test_acp_proposal_and_assistant_question_reach_the_host(tmp_path, adapter):
    asked = []

    class Host(DummyConn):
        async def request_permission(self, session_id, tool_call, options):
            asked.append([o.option_id for o in options])
            answer = "specific:scope" if (tool_call.field_meta or {}).get("codeAssistant") else "approve"
            return schema.RequestPermissionResponse(outcome=schema.AllowedOutcome(
                outcome="selected", option_id=answer,
            ))

    parent = _ProposesExecution()
    conn = Host()
    host = BoxACPAgent(conn, config(tmp_path, adapter), parent, [], "system")
    try:
        s = await host.new_session(str(tmp_path), sessionMode="code_agent", permissionMode="full_access")
        await host.prompt(session_id=s.session_id, prompt=[text_block("Ask Codex to run tests")])
        assert "native response specific:scope" in parent.reply
        assert asked == [["approve", "reject"], ["run:once", "specific:scope", "refuse"]]
        conn.updates.clear()
        await host.load_session(str(tmp_path), s.session_id, sessionMode="code_agent", permissionMode="full_access")
        [replayed] = [u.update for u in conn.updates if getattr(u.update, "tool_call_id", None) == "proposal"
                      and getattr(u.update, "status", None) == "completed"]
        assert replayed.raw_output == {"stopReason": "end_turn", "mode": "native",
                                       "permissionDenied": False, "truncated": False}
        assert len(asked) == 2 and (tmp_path / "methods").read_text().count("session/prompt") == 1
    finally:
        await host.aclose()


@pytest.mark.parametrize("answers", [("1\r", "2\r"), ("\x1b",), ("1\r", "\x1b"), ("\x04",)])
async def test_cli_proposal_and_assistant_question_are_distinct(tmp_path, adapter, monkeypatch, capsys, answers):
    from prompt_toolkit.application import create_app_session
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    from box_agent import cli
    from box_agent.llm.llm_wrapper import LLMClient

    parent = _ProposesExecution()
    workspace = tmp_path / "workspace"
    cli.WorkspaceRegistry().set(workspace, "code")
    prompt = tmp_path / "prompt.md"
    prompt.write_text("Use the offered tools. {SANDBOX_INFO}", encoding="utf-8")
    settings = config(workspace, adapter)
    settings.agent.system_prompt_path = str(prompt)
    settings.llm.retry.enabled = False

    def client_factory(**kwargs):
        client = LLMClient(**kwargs)
        client._client = parent
        return client

    monkeypatch.setattr(cli.Config, "get_default_config_path", staticmethod(lambda: prompt))
    monkeypatch.setattr(cli.Config, "from_yaml", staticmethod(lambda _: settings))
    monkeypatch.setattr(cli, "LLMClient", client_factory)
    monkeypatch.setattr(cli, "build_cli_env_context", lambda: None)
    # Inject keystrokes when each real prompt starts. Both the Esc watcher
    # and all prompts must use the same terminal, including after a stop.
    keys = ["Ask Codex to run tests\r", *answers, "/exit\r"]
    prompt_async = cli.PromptSession.prompt_async
    monkeypatch.setenv("TERM", "xterm")
    with create_pipe_input() as terminal, create_app_session(input=terminal, output=DummyOutput()):
        async def type_keys(session, *args, **kwargs):
            assert session.input is terminal
            return await prompt_async(session, *args, pre_run=lambda: terminal.send_text(keys.pop(0)), **kwargs)

        monkeypatch.setattr(cli.PromptSession, "prompt_async", type_keys)
        monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
        code = await asyncio.wait_for(cli.run_agent(
            workspace, sandbox_mode=False, verify_api=False, permission_mode="full_access", goal_autopilot_enabled=False,
        ), timeout=15)
        assert code == 0 and not keys
    output = capsys.readouterr().out
    assert "使用自身权限" in output and "Goodbye!" in output
    assert ("Esc pressed" in output) == ("\x1b" in answers)
    assert (workspace / "task").exists() == (len(answers) == 2)
    if len(answers) == 2:
        assert "test --suite=unit" in output and "Allow exact test" in output
    if answers[-1] == "2\r":
        assert "native response specific:scope" in parent.reply
    elif len(answers) == 2:
        import json

        assert "cancelled" in output
        assert (workspace / "cancelled").exists()
        decision = workspace / "decision"
        if decision.exists():
            assert json.loads(decision.read_text()) == {"outcome": "cancelled"}
    else:
        assert not (workspace / "decision").exists()


async def test_cancel_pending_assistant_question_stops_the_host_wait(tmp_path, adapter):
    from box_agent.run_control import CancellablePermissionNegotiator, RunControl

    started, stopped = asyncio.Event(), asyncio.Event()

    async def ask(*args):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    control = RunControl()
    ctx = context()
    ctx.permission_negotiator.ask_code_assistant = ask
    wrapped = CancellablePermissionNegotiator(ctx.permission_negotiator, control)
    turn = asyncio.create_task(CodeAssistantTool(tmp_path, adapter).invoke(
        {"assistant": "codex", "mode": "execute", "task": "ask"},
        context=ToolInvocationContext(permission_negotiator=wrapped),
    ))
    try:
        await asyncio.wait_for(started.wait(), 5)
        control.request_cancel()
        result = await asyncio.wait_for(turn, 5)
        await asyncio.wait_for(stopped.wait(), 1)
        assert result.content == "native response cancelled"
        assert result.raw_output["permissionDenied"]
    finally:
        turn.cancel()
        await asyncio.gather(turn, return_exceptions=True)


async def test_failed_cleanup_keeps_native_reply_and_does_not_replay_writes(tmp_path, adapter, monkeypatch):
    original = acp_assistant.await_cleanup

    async def timeout_after_cleanup(cleanup, *, timeout):
        await original(cleanup, timeout=timeout)
        raise TimeoutError("private detail")

    monkeypatch.setattr(acp_assistant, "await_cleanup", timeout_after_cleanup)
    host = BoxACPAgent(DummyConn(), config(tmp_path, adapter), DummyLLM(), [], "system")
    try:
        s = await host.new_session(str(tmp_path), sessionMode="code_agent")
        await host.prompt(session_id=s.session_id, prompt=[text_block("fix")], turnId="once",
                          codeAssistant=NATIVE, inputContext=request_context("fix"))
        data = host._sessions[s.session_id].agent.session_log.code_assistant_receipt("once")
        assert data["success"] is False
        assert "answer native" in data["content"] and "清理未确认" in data["content"]
        assert "private detail" not in data["content"]
        assert (tmp_path / "result").read_text().splitlines() == ["written by adapter"]
    finally:
        await host.aclose()


@pytest.mark.parametrize("choice", [
    {"mode": "execute"}, {"mode": "execute", "id": "  "}, {"mode": "execute", "id": 1},
    {"mode": "read-only", "id": "codex"}, {"id": "codex"}, None, "  ", ["codex"],
])
async def test_invalid_assistant_choice_cannot_hand_execution_to_the_parent(tmp_path, adapter, choice):
    from acp import RequestError

    llm = DummyLLM()
    host = BoxACPAgent(DummyConn(), config(tmp_path, adapter), llm, [], "system")
    try:
        session = await host.new_session(str(tmp_path), sessionMode="code_agent", permissionMode="full_access")
        turn = dict(session_id=session.session_id, prompt=[text_block("fix")], turnId="retry",
                    inputContext=request_context("fix"))
        with pytest.raises(RequestError, match="INVALID_CODE_ASSISTANT") as error:
            await host.prompt(**turn, codeAssistant=choice)
        assert error.value.code == -32602
        assert not llm.calls and not (tmp_path / "methods").exists()
        assert not host._sessions[session.session_id].agent.session_log.turn_binding("retry")
        await host.prompt(**turn, codeAssistant=NATIVE)
        assert (tmp_path / "result").read_text().splitlines() == ["written by adapter"]
    finally:
        await host.aclose()


@pytest.mark.parametrize("meta", [
    {"autoRecovery": True}, {"scheduleTaskId": "job"}, {"sourceDeviceId": "phone"},
    {"codeAssistant": {"mode": "execute", "id": "unregistered"}},
])
async def test_native_selection_is_not_a_background_or_arbitrary_launch_channel(tmp_path, adapter, meta):
    host = BoxACPAgent(DummyConn(), config(tmp_path, adapter), DummyLLM(), [], "system")
    try:
        session = await host.new_session(str(tmp_path), sessionMode="code_agent", permissionMode="full_access")
        await host.prompt(session_id=session.session_id, prompt=[text_block("fix")], inputContext=request_context("fix"),
                          **{"codeAssistant": NATIVE, **meta})
        assert not (tmp_path / "methods").exists()
    finally:
        await host.aclose()
