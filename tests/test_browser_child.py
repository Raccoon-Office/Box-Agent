"""Exercise a real nested Worker kernel with synthetic model and execution ports."""

import json
import zipfile

import pytest

from box_agent.tools.sub_agent_tool import SubAgentTool
from scripts.browser_worker.browser_session import BrowserModel, browser_config
from box_agent.tools.base import ToolInvocationContext
from scripts.browser_worker.adapter import BrowserSession
from scripts.browser_worker.browser_tools import add_browser_tools
from scripts.browser_worker.build import HERE, bundle


def _spec(name, **extra):
    return {
        "name": name, "description": name,
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
        **extra,
    }


def _call(name, arguments):
    return json.dumps({
        "type": "finish", "finish_reason": "tool_calls",
        "tool_calls": [{"id": "step", "type": "function", "function": {
            "name": name, "arguments": arguments,
        }}],
    })


def _session(stream, events, approve=True):
    def emit(line):
        event = json.loads(line)
        events.append(event)
        if event["type"] == "permission":
            session.permissions.decide(json.dumps({
                "requestId": event["requestId"], "allow": approve, "grantScope": "prompt",
            }))

    async def persist(line):
        return "{}"

    session = BrowserSession(json.dumps({
        "workspace": "C:/demo", "sessionId": "parent", "messages": [],
    }), stream, emit, persist)
    session.model = "selected"
    session.turn_id = "turn"
    session.settings = {"model": "selected", "thinkingEnabled": True}
    session.permissions.begin(session, "default")
    session.permissions.system_prompt({"systemPrompt": "", "tools": []})
    session.prepared = {"enableMemory": False, "onDemandToolExposure": False,
                        "tools": [_spec("read_file"), _spec("write_file"), _spec("execute_code")]}
    tools = []
    add_browser_tools(session, tools, browser_config(session), session.workspace,
                      llm=BrowserModel(session, "selected", 1024))
    session.tools = {tool.name: tool for tool in tools}
    assert type(session.tools["sub_agent"]) is SubAgentTool
    session.tools["sub_agent"].set_permission_negotiator(session.permissions)
    return session


@pytest.mark.parametrize("approve", [True, False])
async def test_child_inherits_worker_approval_model_and_only_safe_parent_tools(approve):
    calls, events = [], []

    async def stream(endpoint, body):
        request = json.loads(body)
        calls.append(endpoint)
        if endpoint == "paths":
            yield json.dumps({"paths": [{"path": "C:/other/a.txt", "isDirectory": False}]})
            return
        assert request["model"] == "selected" and request["sessionId"] == "parent"
        if endpoint == "tool":
            assert request["name"] == "read_file"
            yield json.dumps({"type": "result", "result": {"success": True, "content": "receipt"}})
            return
        assert endpoint == "model/stream" and [tool["name"] for tool in request["tools"]] == ["read_file"]
        assert "parent-only" not in body
        if calls.count("model/stream") == 1:
            yield _call("read_file", {"path": "C:/other/a.txt"})
        else:
            assert ("receipt" in request["messages"][-1]["content"]) == approve
            yield json.dumps({"type": "text", "delta": "child answer"})
            yield json.dumps({"type": "finish", "finish_reason": "stop"})

    session = _session(stream, events, approve)
    result = await session.tools["sub_agent"].invoke(
        {"task": "Read the file", "required_tools": ["read_file"]}, context=ToolInvocationContext(parent_tool_call_id="delegate"),
    )
    assert result.success and result.content == "child answer", result
    assert calls.count("tool") == int(approve)
    assert not session.history
    assert [e["allow"] for e in events if e["type"] == "permissionResolved"] == [approve]


@pytest.mark.parametrize("arguments", [
    {"required_tools": ["sub_agent"]}, {"required_tools": ["mcp_remote"]},
    {"required_tools": ["web_search"]}, {"skills": ["other"]}, {"resume_from": "old"},
])
async def test_child_cannot_invent_parent_capabilities(arguments):
    session = _session(None, [])
    result = await session.tools["sub_agent"].invoke(
        {"task": "do one thing", **arguments}, context=ToolInvocationContext(parent_tool_call_id="d"),
    )
    assert not result.success


@pytest.mark.parametrize("resolved,allowed", [("C:/demo/output/a.txt", True), ("C:/demo/other/a.txt", False)])
async def test_child_write_scope_checks_resolved_host_path_before_execution(resolved, allowed):
    calls = []

    async def stream(endpoint, body):
        request = json.loads(body)
        calls.append(endpoint)
        if endpoint == "paths":
            yield json.dumps({"paths": [
                {"path": "C:/demo/output" if p == "output" else resolved, "isDirectory": p == "output"}
                for p in request["paths"]
            ]})
        elif endpoint == "tool":
            assert request["writeTargets"] == [resolved]
            yield json.dumps({"type": "result", "result": {"success": True, "content": "saved"}})
        elif calls.count("model/stream") == 1:
            yield _call("write_file", {"path": "output/a.txt"})
        else:
            assert ("WRITE_SCOPE_VIOLATION" in body) != allowed
            yield json.dumps({"type": "text", "delta": "child done"})
            yield json.dumps({"type": "finish", "finish_reason": "stop"})

    session = _session(stream, [])
    result = await session.tools["sub_agent"].invoke(
        {"task": "write", "required_tools": ["write_file"], "write_scope": ["output"]},
        context=ToolInvocationContext(parent_tool_call_id="d"),
    )
    assert result.success, result
    assert calls.count("tool") == int(allowed)


def test_browser_package_includes_child_and_worker_permission_code(tmp_path):
    target = tmp_path / "kernel.zip"
    bundle(target)
    with zipfile.ZipFile(target) as archive:
        for path in ("browser_permissions.py", "browser_child.py", "browser_tools.py"):
            assert archive.read(path) == (HERE / path).read_bytes()
        assert "box_agent/tools/sub_agent_capabilities.py" in archive.namelist()
        assert "box_agent/tools/file/patch_parser.py" in archive.namelist()


async def test_parent_kernel_receives_only_child_report_and_never_sends_sub_agent_to_execution(tmp_path, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    calls, events = [], []

    async def stream(endpoint, body):
        if endpoint == "prepare":
            yield json.dumps({"enableMemory": False, "onDemandToolExposure": False, "tools": [_spec("read_file")]})
            return
        assert endpoint == "model/stream"
        request = json.loads(body)
        calls.append(request)
        assert request["model"] == "test-model" and request["thinkingEnabled"]
        if len(calls) == 1:
            assert "sub_agent" in [tool["name"] for tool in request["tools"]]
            yield _call("sub_agent", {"task": "foreground", "required_tools": []})
        else:
            if len(calls) == 2:
                assert not [tool["name"] for tool in request["tools"]] and "parent-only" not in body
                answer = "child report"
            else:
                assert "child report" in request["messages"][-1]["content"]
                answer = "parent answer"
            yield json.dumps({"type": "text", "delta": answer})
            yield json.dumps({"type": "finish", "finish_reason": "stop"})

    session = _session(stream, events)
    await session.prompt("turn", "start", json.dumps({
        "model": "test-model", "permissionMode": "default", "thinkingEnabled": True,
    }))
    await session.aclose()
    assert events[-1]["type"] == "done" and events[-1]["content"] == "parent answer", events
    assert [e["delta"] for e in events if e["type"] == "text"] == ["parent answer"]
    assert len(calls) == 3
    assert all("foreground" != m.get("content") for m in session.history)


async def test_native_child_uses_fresh_kernel_and_releases_only_its_handle():
    kernels, released = [], []
    counts = {"model": 0}

    async def stream(endpoint, body):
        request = json.loads(body)
        if endpoint == "model/stream":
            counts["model"] += 1
            if counts["model"] % 2:
                yield _call("execute_code", {"code": "value = 42"})
            else:
                assert "isolated" in body
                yield json.dumps({"type": "text", "delta": "done"})
                yield json.dumps({"type": "finish", "finish_reason": "stop"})
        elif endpoint == "tool":
            kernels.append(request["childKernel"])
            yield json.dumps({"type": "result", "result": {"success": True, "content": "isolated"}})
        else:
            assert endpoint == "kernel/release"
            released.append(request["childKernel"])
            yield json.dumps({"type": "released"})

    session = _session(stream, [])
    session.tools["execute_code"].spec["parameters"] = {"type": "object", "properties": {"code": {"type": "string"}}}
    for index in range(2):
        result = await session.tools["sub_agent"].invoke(
            {"task": "execute", "required_tools": ["execute_code"]},
            context=ToolInvocationContext(parent_tool_call_id=f"delegate-{index}"),
        )
        assert result.success, result
    assert len(set(kernels)) == 2 and kernels == released


async def test_parent_and_child_share_denial_even_after_sibling_directory_approval():
    from box_agent.runtime import invoke_tool_with_permissions

    calls, events = [], []

    async def stream(endpoint, body):
        request = json.loads(body)
        calls.append(endpoint)
        if endpoint == "paths":
            yield json.dumps({"paths": [{"path": request["paths"][0], "isDirectory": False}]})
        elif endpoint == "model/stream":
            if calls.count(endpoint) == 1:
                yield _call("read_file", {"path": "D:/shared/blocked.txt"})
            else:
                assert "Access was not granted" in body
                yield json.dumps({"type": "text", "delta": "reported"})
                yield json.dumps({"type": "finish", "finish_reason": "stop"})
        else:
            assert request["arguments"]["path"] == "D:/shared/allowed.txt"
            yield json.dumps({"type": "result", "result": {"success": True, "content": "ok"}})

    session = _session(stream, events, approve=False)
    result = await session.tools["sub_agent"].invoke(
        {"task": "read", "required_tools": ["read_file"]},
        context=ToolInvocationContext(parent_tool_call_id="delegate"),
    )
    assert result.success, result
    from scripts.browser_worker.browser_permissions import _grant_key
    session.permissions.grants.add_filesystem_dir_grant(_grant_key("D:/shared"), "prompt")
    for file, allowed in (("blocked", False), ("allowed", True)):
        result, _ = await invoke_tool_with_permissions(
            session.tools["read_file"], {"path": f"D:/shared/{file}.txt"},
            invocation_context=ToolInvocationContext(parent_tool_call_id="parent-call"),
            permission_negotiator=session.permissions,
        )
        assert result.success == allowed
    assert calls.count("tool") == 1
    assert [e["allow"] for e in events if e["type"] == "permissionResolved"] == [False]


async def test_write_proxy_drives_shared_completion_gate_from_chunk_receipts():
    states = iter(["active", "committed"])

    async def stream(endpoint, body):
        if endpoint == "paths":
            yield json.dumps({"paths": [{"path": "C:/demo/out.txt", "isDirectory": False}]})
            return
        assert endpoint == "tool"
        yield json.dumps({"type": "result", "result": {"success": True, "raw_output": {
            "path": "C:/demo/out.txt", "transaction_state": next(states), "next_chunk_index": 1,
        }}})

    session = _session(stream, [])
    write = session.tools["write_file"]
    gate = await write.create_completion_gate(None)
    context = ToolInvocationContext(parent_tool_call_id="write", completion_gate=gate)
    assert (await write.invoke({"path": "out.txt"}, context=context)).success
    issue = await gate.check()
    assert issue.code == "WRITE_FILE_UNCOMMITTED" and "chunk_index=1" in issue.message
    restored = await write.restore_completion_gate(None, gate.snapshot())
    assert (await restored.check()).code == issue.code
    assert (await write.invoke({"path": "out.txt"}, context=context)).success
    assert await gate.check() is None
