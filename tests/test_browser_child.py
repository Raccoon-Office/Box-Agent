"""Exercise a real nested Worker kernel with synthetic model and execution ports."""

import json
import zipfile

import pytest

from box_agent.schema import Message
from box_agent.tools.base import ToolInvocationContext
from scripts.browser_worker.adapter import BrowserSession, HostTool
from scripts.browser_worker.browser_child import run_child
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
    session.turn_id = "turn"
    session.settings = {"model": "selected", "thinkingEnabled": True}
    session.permissions.begin(session, "default")
    session.permissions.system_prompt({"systemPrompt": "", "tools": []})
    session.messages.append(Message(role="user", content="parent-only"))
    for name in ["read_file", "bash", "sub_agent", "execute_code", "write_file", "mcp_remote"]:
        session.tools[name] = HostTool(session, _spec(name))
    session.tools["grep"] = HostTool(session, _spec("grep", isMcp=True))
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
        assert endpoint == "model" and request["toolNames"] == ["read_file"]
        assert "parent-only" not in body
        if calls.count("model") == 1:
            yield _call("read_file", {"path": "C:/other/a.txt"})
        else:
            assert ("receipt" in request["messages"][-1]["content"]) == approve
            yield json.dumps({"type": "text", "delta": "child answer"})
            yield json.dumps({"type": "finish", "finish_reason": "stop"})

    session = _session(stream, events, approve)
    result = await session.tools["sub_agent"].invoke(
        {"task": "Read the file"}, context=ToolInvocationContext(parent_tool_call_id="delegate"),
    )
    assert result.success and result.content == "child answer", result
    assert calls.count("tool") == int(approve)
    assert session.messages[-1].content == "parent-only"
    assert [e["allow"] for e in events if e["type"] == "permissionResolved"] == [approve]
    assert session.results[0]["name"] == "sub_agent · read_file"


@pytest.mark.parametrize("arguments", [
    {"required_tools": ["sub_agent"]}, {"required_tools": ["execute_code"]},
    {"required_tools": ["mcp_remote"]}, {"required_tools": ["grep"]},
    {"required_tools": ["write_file"], "write_scope": ["out.txt"]},
    {"required_tools": ["web_search"]}, {"files": ["input.txt"], "required_tools": []},
    {"background": True}, {"skills": ["other"]}, {"resume_from": "old"},
])
async def test_child_never_expands_tools_or_runs_unsupported_formats(arguments):
    session = _session(None, [])
    result = await run_child(
        session, {"task": "do one thing", **arguments}, ToolInvocationContext(parent_tool_call_id="d"),
    )
    assert not result.success


async def test_child_cannot_execute_unselected_tool_or_run_after_cancellation():
    calls = []

    async def stream(endpoint, body):
        assert endpoint == "model"
        assert json.loads(body)["toolNames"] == ["read_file"]
        calls.append(endpoint)
        if len(calls) == 1:
            yield _call("sub_agent", {"task": "nested"})
        else:
            yield json.dumps({"type": "text", "delta": "done"})
            yield json.dumps({"type": "finish", "finish_reason": "stop"})

    session = _session(stream, [])
    context = ToolInvocationContext(parent_tool_call_id="d")
    result = await run_child(session, {"task": "read", "required_tools": ["read_file"]}, context)
    assert result.success and calls == ["model", "model"]
    session.stop()
    assert not (await run_child(session, {"task": "stop"}, context)).success
    assert len(calls) == 2


def test_browser_package_includes_child_and_worker_permission_code(tmp_path):
    target = tmp_path / "kernel.zip"
    bundle(target)
    with zipfile.ZipFile(target) as archive:
        for path in ("browser_permissions.py", "browser_child.py"):
            assert archive.read(path) == (HERE / path).read_bytes()
        assert "box_agent/tools/sub_agent_capabilities.py" in archive.namelist()
        assert "box_agent/tools/file/patch_parser.py" in archive.namelist()


async def test_parent_kernel_receives_only_child_report_and_never_sends_sub_agent_to_execution():
    calls, events = [], []
    child = _spec("sub_agent")
    child["parameters"] = {
        "type": "object", "properties": {
            "task": {"type": "string"}, "required_tools": {"type": "array", "items": {"type": "string"}},
        },
    }

    async def stream(endpoint, body):
        if endpoint == "prepare":
            yield json.dumps({"systemPrompt": "Agent", "tools": [child, _spec("read_file")]})
            return
        assert endpoint == "model"
        request = json.loads(body)
        calls.append(request)
        assert request["model"] == "test-model" and request["thinkingEnabled"]
        if len(calls) == 1:
            assert "sub_agent" in request["toolNames"]
            yield _call("sub_agent", {"task": "foreground", "required_tools": []})
        else:
            if len(calls) == 2:
                assert not request["toolNames"] and "parent-only" not in body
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
    assert events[-1]["type"] == "done" and events[-1]["content"] == "parent answer", events
    assert [e["delta"] for e in events if e["type"] == "text"] == ["parent answer"]
    assert len(calls) == 3
    assert all("foreground" != m.content for m in session.messages)
