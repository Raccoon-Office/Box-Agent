"""Exercise the Worker ports with the production kernel and no network."""

import asyncio
import json
import zipfile
from tempfile import TemporaryDirectory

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
    "enableMemory": False,
    "tools": [{
        "name": "echo", "description": "Echo text",
        "parameters": {
            "type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"],
        },
    }],
})


@pytest.fixture(autouse=True)
def browser_profile(monkeypatch):
    with TemporaryDirectory() as home:
        monkeypatch.setenv("BOX_AGENT_HOME", home)
        yield


def test_browser_package_reuses_acp_assembly(tmp_path):
    target = tmp_path / "kernel.zip"
    bundle(target)
    with zipfile.ZipFile(target) as archive:
        for path in ("kernel/loop.py", "tools/engine/engine.py", "run_control.py"):
            assert archive.read(f"box_agent/{path}") == (SOURCE / path).read_bytes()
        for path in ("agent_session.py", "agent.py", "session_assembly.py", "config/system_prompt.md"):
            assert archive.read(f"box_agent/{path}") == (SOURCE / path).read_bytes()


async def test_acp_and_worker_compose_the_same_managed_run_services(monkeypatch):
    from types import SimpleNamespace

    from box_agent import composition
    from box_agent.acp import BoxACPAgent
    from box_agent.config import Config
    from box_agent.llm.task_budgets import SMALL_TASK_MAX_OUTPUT_TOKENS
    from box_agent.schema import Message
    from tests.acp_helpers import acp_params
    from tests.test_acp import DoneLLM, DummyConn

    services, requests, events = [], [], []
    original = composition.AgentLoopKernel

    def observe(**kwargs):
        services.append(kwargs["_services"])
        return original(**kwargs)

    monkeypatch.setattr(composition, "AgentLoopKernel", observe)
    config = Config(
        llm={"model": "test-agent"}, agent={"enable_memory": False},
        tools={"enable_mcp": False, "enable_skills": False, "enable_bash": False},
    )
    local = BoxACPAgent(DummyConn(), config, DoneLLM(), [], "system")
    try:
        session = await local.new_session(**acp_params(SimpleNamespace(cwd=None)))
        answer = await local.prompt(**acp_params(SimpleNamespace(
            sessionId=session.sessionId, prompt=[{"text": "hello"}],
        )))
        assert answer.stopReason == "end_turn"
    finally:
        await local.aclose()

    async def stream(endpoint, body):
        if endpoint == "prepare":
            yield PREPARED
            return
        requests.append(json.loads(body))
        yield json.dumps({"type": "text", "delta": "done"})
        yield json.dumps({"type": "finish", "finish_reason": "stop"})

    async def persist(line):
        return "{}"

    browser = BrowserSession(CONFIG, stream, lambda line: events.append(json.loads(line)), persist)
    await browser.prompt("run", "hello", SETTINGS)
    await browser.aclose()
    assert events[-1]["content"] == "done"
    acp, worker = services
    for field in ("session_store", "tool_exposure", "tool_result_store", "summary_llm",
                  "context_engine", "compact_engine", "skill_engine", "hook_bus", "permission_gateway"):
        assert getattr(worker, field) is not None, field
        assert type(getattr(worker, field)) is type(getattr(acp, field)), field
    assert worker.hook_dispatch is worker.hook_bus
    assert worker.hook_context is worker.hook_bus.context
    assert worker.memory_lookup is None and worker.memory_extraction is None
    assert {"tool_search", "call_tool"} <= worker.tool_catalog.keys()
    assert not any("browser-grants" in str(m) or "input_facts" in m for m in requests[0]["messages"])
    assert any(m.content == "hello" and m.input_facts for m in worker.session_store.replay().messages)
    response = await worker.summary_llm.generate([Message(role="user", content="compact")])
    assert response.content == "done"
    assert requests[-1]["callKind"] == "context_summary"
    assert requests[-1]["maxOutputTokens"] == SMALL_TASK_MAX_OUTPUT_TOKENS
    assert requests[-1]["model"] == "test-agent" and requests[-1]["tools"] == []


async def test_compacted_native_context_survives_reopen_with_complete_display_history():
    history = [
        {"role": role, "content": str(index) + "Long message " * 350}
        for index in range(9) for role in ("user", "assistant")
    ]
    requests, saves, events = [], [], []

    async def persist(line):
        saves.append(json.loads(line))
        return "{}"

    async def stream(endpoint, body):
        if endpoint == "prepare":
            yield json.dumps({"tools": [], "enableMemory": False, "contextWindow": 42000, "maxOutputTokens": 8192})
            return
        request = json.loads(body)
        requests.append(request)
        summary = request["callKind"] == "context_summary"
        yield json.dumps({"type": "text", "delta": "<summary>compact prefix</summary>" if summary else "ok"})
        yield json.dumps({"type": "finish", "finish_reason": "stop"})

    for i in range(2):
        config = dict(json.loads(CONFIG), messages=saves[-1]["messages"] if saves else history)
        browser = BrowserSession(json.dumps(config), stream, lambda line: events.append(json.loads(line)), persist)
        try:
            await browser.prompt(str(i), "hello", SETTINGS)
        finally:
            await browser.aclose()
        assert events[-1]["type"] == "done"
        assert saves[-1]["messages"][:len(history)] == history
        assert len(requests[-1]["messages"]) < len(history)
        assert any("compact prefix" in str(m["content"]) for m in requests[-1]["messages"])
    assert [r["callKind"] for r in requests].count("context_summary") == 1


async def test_enabled_memory_and_native_log_survive_reopening_without_display_rows():
    from box_agent.user_paths import configured_box_agent_home

    models, managers = [], []

    async def stream(endpoint, body):
        if endpoint == "prepare":
            yield json.dumps({"tools": [], "enableMemory": True, "enableMemoryExtraction": False})
            return
        models.append(json.loads(body))
        yield json.dumps({"type": "text", "delta": "done"})
        yield json.dumps({"type": "finish", "finish_reason": "stop"})

    async def persist(line):
        if json.loads(line)["status"] == "start":
            manager = browser.active.memory_manager
            managers.append(manager)
            if len(managers) == 1:
                manager.write_core("Wear blue on Fridays")
        return "{}"

    for i in range(2):
        browser = BrowserSession(CONFIG, stream, lambda _: None, persist)
        await browser.prompt(str(i), f"Question {i}", SETTINGS)
        await browser.aclose()
    assert len(managers) == 2 and managers[0] is not managers[1]
    assert managers[1].memory_file.is_relative_to(configured_box_agent_home())
    assert "Wear blue on Fridays" in managers[1].read_core()
    assert "Question 0" in [m["content"] for m in models[1]["messages"]]
    assert any("Wear blue on Fridays" in str(m["content"]) for m in models[1]["messages"])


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
        assert endpoint in ("model/stream", "tool")
        assert request["sessionId"] == "demo-id" and "revision" not in request
        assert "permissionMode" not in request
        assert {k: v for k, v in json.loads(SETTINGS).items() if k != "permissionMode"}.items() <= request.items()
        if endpoint == "model/stream":
            schemas = {spec["name"]: spec for spec in request["tools"]}
            assert "tool_search" in schemas and "echo" in schemas
            assert "## Working Guidelines" in request["messages"][0]["content"]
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
    await session.aclose()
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
    await session.aclose()
    assert len(requests) == len(calls) + 3
    assert requests[-1][0] == "model/stream"
    assert sum(m["role"] == "system" for m in requests[-1][1]["messages"]) == 1
    assert any(m["tool_call_id"] == "call1" for m in requests[-1][1]["messages"])
    assert saves[-2]["messages"][:-1] == saves[3]["messages"]
    visible = [m for m in requests[-1][1]["messages"] if m["role"] != "user" or m["content"] == "Follow up"]
    assert [m["content"] for m in visible[-2:]] == ["Done", "Follow up"]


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
    await session.aclose()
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
    assert requests == ([] if fail_on == "start" else ["model/stream"])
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
    await session.aclose()
    assert [kind for kind, _ in calls] == ["model/stream"]
    assert [m["content"] for m in calls[0][1]["messages"] if m["role"] == "tool"] == ["outcome unknown"]
    assert snapshots[0]["messages"][-2]["source"] == "runtime"
    assert snapshots[-1]["status"] == "error"
    assert events[-1]["type"] == "error"


@pytest.mark.parametrize("name", ["request_user_input", "request_user_decision", "report_execution_result"])
async def test_native_interaction_asks_once_and_receipts_stay_inside_kernel(name):
    question = "Which folder should I use?"
    args = {
        "request_user_input": {"question": question, "missing_fields": ["folder"]},
        "request_user_decision": {
            "question": question, "decision_kind": "folder",
            "options": [{"id": "a", "label": "Alpha"}, {"id": "b", "label": "Beta"}],
        },
        "report_execution_result": {
            "outcome": "needs_input", "summary": "Need folder", "questions": [question],
        },
    }[name]
    events, requests, saves = [], [], []

    async def persist(line):
        saves.append(json.loads(line))
        return "{}"

    async def stream(endpoint, body):
        requests.append(endpoint)
        if endpoint == "prepare":
            yield PREPARED
        elif requests.count("model/stream") <= (2 if name == "report_execution_result" else 1):
            request = json.loads(body)
            function = {"name": name, "arguments": args}
            if name == "report_execution_result":
                if requests.count("model/stream") == 1:
                    function = {"name": "tool_search", "arguments": {"tool_names": [name]}}
                else:
                    receipt = next(m for m in request["messages"] if m["role"] == "tool")
                    ref = json.loads(receipt["content"])["activated"][0]["tool_ref"]
                    function = {"name": "call_tool", "arguments": {
                        "tool_ref": ref, "arguments_json": json.dumps(args),
                    }}
            assert function["name"] in {t["name"] for t in request["tools"]}
            yield json.dumps({
                "type": "finish", "finish_reason": "tool_calls",
                "tool_calls": [{"id": str(len(requests)), "type": "function", "function": function}],
            })
        else:
            yield json.dumps({"type": "text", "delta": "Final reply"})
            yield json.dumps({"type": "finish", "finish_reason": "stop"})

    session = BrowserSession(CONFIG, stream, lambda line: events.append(json.loads(line)), persist)
    await session.prompt("first", "Choose a folder", SETTINGS)
    await session.aclose()
    assert events[-1]["type"] == "done", events
    assert all(t["status"] == "ok" for t in saves[-1]["tools"]), saves[-1]["tools"]
    if name == "report_execution_result":
        assert "tool" not in requests
        assert [t["name"] for t in saves[-1]["tools"]] == ["tool_search", name]
    else:
        assert requests == ["prepare", "model/stream"]
        assert question in events[-1]["content"]
        call = next(m for m in saves[-1]["messages"] if m.get("tool_calls"))
        assert call["tool_calls"][0]["function"]["arguments"]["question"] == question
        if name == "request_user_decision":
            assert all(label in events[-1]["content"] for label in ("Alpha", "Beta"))


async def test_live_turns_retain_session_and_rebind_on_capability_change():
    requests, events = [], []

    async def persist(line):
        return "{}"

    async def stream(endpoint, body):
        data = json.loads(body)
        if endpoint == "prepare":
            yield PREPARED if data["turnId"] != "third" else '{"tools":[],"enableMemory":false}'
            return
        requests.append(data)
        yield json.dumps({"type": "text", "delta": "ok"})
        yield json.dumps({"type": "finish", "finish_reason": "stop"})

    browser = BrowserSession(CONFIG, stream, lambda line: events.append(json.loads(line)), persist)
    try:
        await browser.prompt("first", "one", SETTINGS)
        original = browser.active
        await browser.prompt("second", "two", SETTINGS)
        assert browser.active is original
        assert "echo" in browser.tools
        await browser.prompt("third", "three", SETTINGS)
        assert browser.active is not original and "echo" not in browser.tools
        assert [row["turnId"] for row in requests] == ["first", "second", "third"]
        assert [m["content"] for m in requests[-1]["messages"]
                if m["content"] in {"one", "two", "three"}] == ["one", "two", "three"]
        assert len([event for event in events if event["type"] == "done"]) == 3
    finally:
        await browser.aclose()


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
    await session.aclose()
    assert not session.tools
    assert requests == ["prepare", "model/stream", "prepare"]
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
    from box_agent.runtime import invoke_tool_with_permissions
    from box_agent.tools.base import ToolInvocationContext
    from scripts.browser_worker.browser_tools import HostTool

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
        result, _ = await invoke_tool_with_permissions(
            tool, {"path": root}, permission_negotiator=policy,
            invocation_context=ToolInvocationContext(parent_tool_call_id="call"),
        )
        return result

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
    from box_agent.runtime import invoke_tool_with_permissions
    from box_agent.tools.base import ToolInvocationContext
    from scripts.browser_worker.browser_tools import HostTool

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

    async def invoke(tool, args):
        result, _ = await invoke_tool_with_permissions(
            tool, args, permission_negotiator=policy, invocation_context=context,
        )
        return result

    assert (await invoke(bash, {"command": "echo hello"})).success and not events
    for _ in range(2):
        assert (await invoke(bash, {"command": "rm -rf ./fixture"})).success
        assert (await invoke(mcp, {"text": "test"})).success
    assert len(calls) == 5 and len(events) == (2 if mode == "full_access" else 4)
    assert all(e["scope"] == "safety" and not e["persistent_supported"] for e in events)
