"""Exercise the Worker ports with the production kernel and no network."""

import asyncio
import json
import zipfile

import pytest

from scripts.browser_worker.adapter import BrowserSession
from scripts.browser_worker.build import SOURCE, bundle

CONFIG = json.dumps({
    "workspace": "C:/demo", "sessionId": "demo-id", "revision": 0, "messages": [],
})
SETTINGS = json.dumps({
    "model": "test-agent", "permissionMode": "default",
    "thinkingEnabled": True, "reasoningEffort": "medium", "raccoonThinkingLevel": "medium",
})
PREPARED = json.dumps({
    "systemPrompt": "Native session prompt",
    "tools": [{
        "name": "echo", "description": "Echo text",
        "parameters": {
            "type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"],
        },
    }],
})


def test_browser_package_reuses_kernel_and_skips_desktop_registration(tmp_path):
    target = tmp_path / "kernel.zip"
    bundle(target)
    with zipfile.ZipFile(target) as archive:
        for path in ("kernel/loop.py", "tools/engine/engine.py", "run_control.py"):
            assert archive.read(f"box_agent/{path}") == (SOURCE / path).read_bytes()
        assert archive.read("box_agent/__init__.py") == b""
        assert all(name.endswith(".py") for name in archive.namelist())


@pytest.mark.parametrize("outcome", ["ok", "denied", "disconnect", "invalid"])
async def test_tool_feedback_reaches_model_and_next_turn(outcome):
    events, requests, saves = [], [], []

    async def persist(line):
        saves.append(json.loads(line))
        return json.dumps({"revision": len(saves)})

    async def stream(endpoint, body):
        if endpoint == "prepare":
            yield PREPARED
            return
        request = json.loads(body)
        assert endpoint in ("model", "tool")
        assert request["sessionId"] == "demo-id" and "revision" not in request
        assert "permissionMode" not in request
        assert {k: v for k, v in json.loads(SETTINGS).items() if k != "permissionMode"}.items() <= request.items()
        if endpoint == "model":
            assert request["toolNames"] == ["echo"]
            assert request["messages"][0]["content"].startswith("Native session prompt")
        requests.append((endpoint, request))
        if endpoint == "tool":
            if outcome == "disconnect":
                return
            if outcome == "denied":
                yield json.dumps({"error": "denied by user"})
            else:
                yield json.dumps({"type": "result", "result": {"success": True, "content": "receipt"}})
        elif len(requests) == 1:
            yield json.dumps({"type": "text", "delta": "Checking"})
            yield json.dumps({
                "type": "finish", "finish_reason": "tool_calls",
                "tool_calls": [{"id": "call1", "type": "function", "function": {
                    "name": "echo", "arguments": {} if outcome == "invalid" else {"text": "hi"},
                }}],
            })
        else:
            yield json.dumps({"type": "text", "delta": "Done"})
            yield json.dumps({"type": "finish", "finish_reason": "stop"})

    session = BrowserSession(CONFIG, stream, lambda line: events.append(json.loads(line)), persist)
    await session.prompt("first", "Echo hi", SETTINGS)
    assert all(req["turnId"] == "first" and req["workspace"] == "C:/demo" for _, req in requests)
    calls = [req for endpoint, req in requests if endpoint == "tool"]
    assert len(calls) == (0 if outcome == "invalid" else 1)
    assert [save["status"] for save in saves] == ["start", "progress", "progress", "done"]
    assert saves[1]["tools"] == [{"id": "call1", "name": "echo", "status": "unknown"}]
    expected_status = {"ok": "ok", "disconnect": "unknown"}.get(outcome, "error")
    assert saves[2]["tools"][0]["status"] == expected_status
    assert saves[1]["messages"][-1]["tool_calls"][0]["id"] == "call1"
    assert saves[2]["messages"][-1]["tool_call_id"] == "call1"
    assert saves[3]["messages"][-1]["content"] == "Done"
    assert all(m["role"] != "system" for m in saves[-1]["messages"])
    if calls:
        assert calls[0]["id"] == "call1"
        assert calls[0]["arguments"] == {"text": "hi"}
    expected = {
        "ok": "receipt", "denied": "denied by user", "disconnect": "执行结果未知",
        "invalid": "INVALID_TOOL_ARGUMENTS",
    }
    history = requests[-1][1]["messages"]
    assert history[-1]["tool_call_id"] == "call1"
    assert expected[outcome] in history[-1]["content"]
    assert [e["delta"] for e in events if e["type"] == "text"] == ["Checking", "Done"]
    assert events[-1] == {"type": "done", "turnId": "first", "content": "Done", "cancelled": False}
    restored = dict(json.loads(CONFIG), revision=len(saves), messages=saves[-1]["messages"])
    session = BrowserSession(json.dumps(restored), stream, lambda line: events.append(json.loads(line)), persist)
    assert len(requests) == len(calls) + 2  # Loading the log dispatches nothing.
    await session.prompt("next", "Follow up", SETTINGS)
    assert len(requests) == len(calls) + 3
    assert requests[-1][0] == "model"
    assert sum(m["role"] == "system" for m in requests[-1][1]["messages"]) == 1
    assert any(m["tool_call_id"] == "call1" for m in requests[-1][1]["messages"])
    assert saves[-2]["messages"][:-1] == saves[3]["messages"]
    assert requests[-1][1]["messages"][-2]["content"] == "Done"


async def test_stop_interrupts_model_and_emits_one_terminal_event():
    waiting = asyncio.Event()
    events, saves = [], []

    async def persist(line):
        saves.append(json.loads(line))
        return json.dumps({"revision": len(saves)})

    async def stream(endpoint, body):
        if endpoint == "prepare":
            yield PREPARED
            return
        waiting.set()
        await asyncio.Event().wait()
        yield ""

    session = BrowserSession(CONFIG, stream, lambda line: events.append(json.loads(line)), persist)
    task = asyncio.create_task(session.prompt("slow", "Wait", SETTINGS))
    await asyncio.wait_for(waiting.wait(), timeout=5)
    session.stop()
    await asyncio.wait_for(task, timeout=5)
    assert [save["status"] for save in saves] == ["start", "cancelled"]
    assert events[0] == {"type": "saved", "turnId": "slow", "sessionId": "demo-id"}
    assert events[1:] == [{"type": "done", "turnId": "slow", "content": "", "cancelled": True}]


@pytest.mark.parametrize("base", ["https://example.org", "", "https://code-test.xiaohuanxiong.com.example.org/api/web/llm/v2"])
def test_launcher_rejects_non_test_profiles(tmp_path, base):
    from scripts.browser_worker.start import test_settings

    config = tmp_path / "config"
    config.mkdir()
    (config / "config.yaml").write_text(json.dumps({"api_base": base, "model": "demo"}))
    with pytest.raises(ValueError, match="api_base"):
        test_settings(tmp_path)


def test_launcher_resolves_model_and_auth_only_from_test_profile(tmp_path):
    from box_agent.browser_host.model import TEST_GATEWAY
    from scripts.browser_worker.start import test_settings

    config = tmp_path / "config"
    config.mkdir()
    (config / "config.yaml").write_text(json.dumps({"api_base": TEST_GATEWAY + "/", "model": "demo"}))
    assert test_settings(tmp_path) == ("demo", config / "auth.json")


@pytest.mark.parametrize("status,body,expected", [
    (200, b"BrowserSession kernel.zip", True),
    (302, b"BrowserSession kernel.zip", False),
    (200, b"Other application", False),
])
def test_launcher_recognizes_only_workspace_worker(monkeypatch, status, body, expected):
    from unittest.mock import Mock
    from scripts.browser_worker import start

    connection = Mock()
    response = connection.getresponse.return_value
    response.status = status
    response.read.return_value = body
    monkeypatch.setattr(start.http.client, "HTTPConnection", lambda *args, **kwargs: connection)
    assert start.workspace_running(8765) is expected
    connection.request.assert_called_once_with("GET", "/runtime/worker.js")
    connection.close.assert_called_once()


def test_double_click_reuses_running_workspace_without_launching_host(monkeypatch):
    from unittest.mock import Mock
    from scripts.browser_worker import start

    monkeypatch.setattr(start.sys, "argv", [
        "start.py", "--web-root", "../dist", "--workspace", "../Work",
        "--test-profile", "fake-profile", "--open-chrome",
    ])
    monkeypatch.setattr(start.socket, "socket", Mock(side_effect=OSError()))
    monkeypatch.setattr(start, "workspace_running", lambda port: True)
    browser, host = Mock(), Mock()
    monkeypatch.setattr(start, "open_browser", browser)
    monkeypatch.setattr(start.subprocess, "Popen", host)
    assert start.main() == 0
    browser.assert_called_once_with(8765)
    host.assert_not_called()


@pytest.mark.parametrize("fail_on", ["start", "progress", "done"])
async def test_unconfirmed_checkpoint_prevents_dispatch_and_stale_writes(fail_on):
    requests, events, snapshots = [], [], []

    async def persist(line):
        snapshot = json.loads(line)
        snapshots.append(snapshot)
        if snapshot["status"] == fail_on:
            return json.dumps({"error": "HISTORY_CONFLICT"})
        return json.dumps({"revision": len(snapshots)})

    async def stream(endpoint, body):
        if endpoint == "prepare":
            yield PREPARED
            return
        requests.append(endpoint)
        if fail_on == "progress":
            yield json.dumps({
                "type": "finish", "finish_reason": "tool_calls",
                "tool_calls": [{"id": "write", "type": "function", "function": {
                    "name": "echo", "arguments": {"text": "example"},
                }}],
            })
        else:
            yield json.dumps({"type": "text", "delta": "answer"})
            yield json.dumps({"type": "finish", "finish_reason": "stop"})

    session = BrowserSession(CONFIG, stream, lambda line: events.append(json.loads(line)), persist)
    await session.prompt("one", "first", SETTINGS)
    assert requests == ([] if fail_on == "start" else ["model"])
    assert events[-1]["code"] == "HISTORY_CONFLICT" and events[-1]["reload"]
    assert not any(event["type"] == "done" for event in events)
    if fail_on == "start":
        assert not any(event["type"] == "saved" for event in events)
    count = len(snapshots)
    await session.prompt("two", "second", SETTINGS)
    assert events[-1]["reload"] and len(snapshots) == count


async def test_reopening_interrupted_batch_never_dispatches_historical_calls():
    config = json.loads(CONFIG)
    config["messages"] = [
        {"role": "user", "source": "user", "content": "Prior turn"},
        {"role": "assistant", "content": "", "tool_calls": [{
            "id": "old", "type": "function", "function": {"name": "echo", "arguments": {"text": "old"}},
        }]},
        {"role": "tool", "tool_call_id": "old", "content": "outcome unknown"},
        {"role": "user", "source": "runtime", "content": "prior runtime notice"},
    ]
    calls, snapshots, events = [], [], []

    async def persist(line):
        snapshots.append(json.loads(line))
        return json.dumps({"revision": len(snapshots)})

    async def stream(endpoint, body):
        if endpoint == "prepare":
            yield PREPARED
            return
        calls.append((endpoint, json.loads(body)))
        yield json.dumps({"error": "模型服务暂时不可用"})

    session = BrowserSession(json.dumps(config), stream, lambda line: events.append(json.loads(line)), persist)
    assert not calls and not snapshots
    await session.prompt("new", "Continue", SETTINGS)
    assert [kind for kind, _ in calls] == ["model"]
    assert calls[0][1]["messages"][-3]["content"] == "outcome unknown"
    assert snapshots[0]["messages"][-2]["source"] == "runtime"
    assert snapshots[-1]["status"] == "error"
    assert events[-1]["type"] == "error"


@pytest.mark.parametrize("name", ["request_user_input", "request_user_decision", "report_execution_result"])
async def test_native_interaction_asks_once_and_receipts_stay_inside_kernel(name):
    from box_agent.tools.execution_result_tool import ReportExecutionResultTool
    from box_agent.tools.request_user_decision_tool import RequestUserDecisionTool
    from box_agent.tools.request_user_input_tool import RequestUserInputTool

    question = "Which folder should I use?"
    tool, args = {
        "request_user_input": (RequestUserInputTool(), {"question": question, "missing_fields": ["folder"]}),
        "request_user_decision": (RequestUserDecisionTool(), {
            "question": question, "decision_kind": "folder",
            "options": [{"id": "a", "label": "Alpha"}, {"id": "b", "label": "Beta"}],
        }),
        "report_execution_result": (ReportExecutionResultTool(), {
            "outcome": "needs_input", "summary": "Need folder", "questions": [question],
        }),
    }[name]
    events, requests, saves = [], [], []

    async def persist(line):
        saves.append(json.loads(line))
        return "{}"

    async def stream(endpoint, body):
        requests.append(endpoint)
        if endpoint == "prepare":
            yield json.dumps({"systemPrompt": "Test", "tools": [{
                "name": name, "description": tool.description, "parameters": tool.parameters,
                "endsTurnOnSuccess": tool.ends_turn_on_success,
            }]})
        elif endpoint == "tool":
            result = await tool.invoke(json.loads(body)["arguments"])
            yield json.dumps({"type": "result", "result": result.model_dump(mode="json")})
        elif requests.count("model") == 1:
            yield json.dumps({
                "type": "finish", "finish_reason": "tool_calls",
                "tool_calls": [{"id": "first", "type": "function", "function": {"name": name, "arguments": args}}],
            })
        else:
            yield json.dumps({"type": "text", "delta": "Final reply"})
            yield json.dumps({"type": "finish", "finish_reason": "stop"})

    session = BrowserSession(CONFIG, stream, lambda line: events.append(json.loads(line)), persist)
    await session.prompt("first", "Choose a folder", SETTINGS)
    assert events[-1]["type"] == "done" and saves[-1]["tools"][0]["status"] == "ok", events
    if name == "report_execution_result":
        assert "tool" not in requests
    else:
        assert requests == ["prepare", "model", "tool"]
        assert question in events[-1]["content"]
        assert question in saves[-1]["messages"][-1]["content"]
        if name == "request_user_decision":
            assert all(label in events[-1]["content"] for label in ("Alpha", "Beta"))


async def test_reprepare_never_reuses_previous_tool_set_on_failure():
    events, requests = [], []

    async def persist(line):
        return "{}"

    async def stream(endpoint, body):
        request = json.loads(body)
        assert "permissionMode" not in request
        requests.append(endpoint)
        if endpoint == "prepare":
            yield PREPARED if request["turnId"] == "a" else json.dumps({"error": "Invalid selection"})
        else:
            yield json.dumps({"type": "thinking_summary", "delta": "Checking choices"})
            yield json.dumps({"type": "text", "delta": "Ready"})
            yield json.dumps({"type": "finish", "finish_reason": "stop"})

    session = BrowserSession(CONFIG, stream, lambda line: events.append(json.loads(line)), persist)
    await session.prompt("a", "hi", SETTINGS)
    assert "echo" in session.tools
    assert {"type": "thinking", "turnId": "a", "delta": "Checking choices"} in events
    await session.prompt("b", "again", SETTINGS.replace("default", "full_access"))
    assert not session.tools
    assert requests == ["prepare", "model", "prepare"]
    assert session.permissions.mode == "full_access"
    assert events[-1]["type"] == "error" and events[-1]["message"] == "Invalid selection"


def test_remote_grants_preserve_executor_case_and_directory_boundaries():
    from scripts.browser_worker.browser_permissions import _grant_key, _remote_path

    assert _grant_key(r"C:\User\Demo") == _grant_key("c:/USER/demo")
    assert not _grant_key("D:/User/Demo").is_relative_to(_grant_key("C:/User"))
    base = "/mnt/user/workspaces/Case"
    assert _grant_key(base + "/a").is_relative_to(_grant_key(base))
    assert not _grant_key(base.lower() + "/a").is_relative_to(_grant_key(base))
    assert not _grant_key(base + "/../other").is_relative_to(_grant_key(base))
    assert str(_remote_path(base + "/example.txt").parent) == base
    with pytest.raises(ValueError):
        _grant_key("../unresolved")


def test_worker_collects_file_patch_code_and_shell_operands():
    from scripts.browser_worker.browser_permissions import _operands

    def operands(tool, **args):
        return _operands(tool, args, "C:/Demo", {"HOME": "C:/DemoProfile"})

    assert operands("extract_email_attachment", path="in.eml", output_path="out.zip") == ["in.eml", "out.zip"]
    assert operands("validate_table", path="a", destination_path="b") == ["a", "b"]
    assert operands("inspect_images", image_paths=["a", "b", "a"]) == ["a", "b"]
    patch = "*** Begin Patch\n*** Update File: data.txt\n@@\n-a\n+b\n*** End Patch"
    assert operands("apply_patch", patch=patch) == ["data.txt"]
    assert operands("execute_code", code="open('notes.txt').read()") == ["notes.txt"]
    assert "C:/DemoProfile/Desktop" in operands("bash", command='ls "$HOME/Desktop"')
    assert operands("bash", command="echo hello") == []


@pytest.mark.parametrize("choice", ["session", "prompt", "deny", "expired", "stop"])
async def test_browser_controls_directory_grant_lifetime_before_tool_dispatch(choice):
    from box_agent.tools.base import ToolInvocationContext
    from scripts.browser_worker.adapter import HostTool

    requests, events = [], []
    root = "D:/Redirected Desktop"

    async def stream(endpoint, body):
        payload = json.loads(body)
        assert "permissionMode" not in payload
        if endpoint == "paths":
            assert payload == {"workspace": "C:/demo", "paths": [root]}
            yield json.dumps({"paths": [{"path": root, "isDirectory": True}]})
        else:
            assert endpoint == "tool"
            requests.append(payload)
            yield json.dumps({"type": "result", "result": {"success": True, "content": "report.txt"}})

    def send(line):
        event = json.loads(line)
        events.append(event)
        if event["type"] != "permission":
            return
        assert event["grant_directory"] == root
        if choice == "stop":
            session.stop()
        elif choice != "expired":
            session.permissions.decide(json.dumps({
                "requestId": event["requestId"], "allow": choice != "deny",
                "grantScope": "session" if choice == "session" else "prompt",
            }))

    session = BrowserSession(CONFIG, stream, send, None)
    session.turn_id = "one"
    policy = session.permissions
    policy.timeout = 0.02
    policy.begin(session, "default")
    spec = {"name": "search_files", "description": "Find files", "parameters": {"type": "object"}}
    prompt = policy.system_prompt({"systemPrompt": "kernel", "desktop": root, "tools": [spec]})
    assert root in prompt and "标准模式" in prompt and "不要先拒绝" in prompt
    tool = HostTool(session, spec)

    async def invoke():
        return await tool.invoke({"path": root}, context=ToolInvocationContext(parent_tool_call_id="call"))

    result = await invoke()
    approved = choice in ("session", "prompt")
    assert result.success == approved
    assert [e["type"] for e in events] == ["permission", "permissionResolved"]
    assert events[-1]["allow"] == approved
    assert bool(events[-1].get("expired")) == (choice == "expired")
    if not approved:
        assert not requests
        assert not (await invoke()).success and len(events) == 2
        return
    assert requests[0]["targets"] == [root]
    await invoke()
    assert len(events) == 2
    policy.begin(session, "default")
    await invoke()
    assert len(events) == (2 if choice == "session" else 4)
    policy.change_mode("full_access")
    policy.begin(session, "default")
    await invoke()
    assert len(events) == (4 if choice == "session" else 6)


@pytest.mark.parametrize("mode", ["default", "unrestricted_filesystem", "full_access"])
async def test_browser_risk_checks_and_mcp_grants_are_single_use(mode):
    from box_agent.tools.base import ToolInvocationContext
    from scripts.browser_worker.adapter import HostTool

    events, calls = [], []

    def send(line):
        event = json.loads(line)
        if event["type"] == "permission":
            events.append(event)
            session.permissions.decide(json.dumps({
                "requestId": event["requestId"], "allow": True, "grantScope": "prompt",
            }))

    async def stream(endpoint, body):
        if endpoint == "paths":
            yield json.dumps({"paths": [{"path": "C:/demo/fixture", "isDirectory": False}]})
            return
        assert endpoint == "tool"
        calls.append(json.loads(body))
        yield json.dumps({"type": "result", "result": {"success": True, "content": "ok"}})

    session = BrowserSession(CONFIG, stream, send, None)
    policy = session.permissions
    policy.begin(session, mode)
    policy.system_prompt({"systemPrompt": "test", "tools": []})
    context = ToolInvocationContext(parent_tool_call_id="test")
    spec = {"name": "bash", "description": "Run", "parameters": {"type": "object"}}
    bash = HostTool(session, spec)
    mcp = HostTool(session, {**spec, "name": "demo_remote", "isMcp": True})
    assert (await bash.invoke({"command": "echo hello"}, context=context)).success and not events
    for _ in range(2):
        assert (await bash.invoke({"command": "rm -rf ./fixture"}, context=context)).success
        assert (await mcp.invoke({"text": "test"}, context=context)).success
    assert len(calls) == 5 and len(events) == (2 if mode == "full_access" else 4)
    assert all(e["scope"] == "safety" and not e["persistent_supported"] for e in events)
