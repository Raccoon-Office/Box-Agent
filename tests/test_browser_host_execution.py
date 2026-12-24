"""Native registration, single-invocation targets and browser request fencing."""

import asyncio
import json
import os
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio

from box_agent.browser_host import model, server


@pytest_asyncio.fixture
async def browser(tmp_path, monkeypatch):
    root = tmp_path / "workspace"
    web = tmp_path / "dist"
    home = tmp_path / "profile"
    for folder in (root, web, home):
        folder.mkdir()
    monkeypatch.setenv("BOX_AGENT_HOME", str(home))
    (home / "auth.json").write_text('{"token":"mock-browser-token"}')
    (home / "config.yaml").write_text(
        f"api_base: {model.TEST_GATEWAY}\ntools:\n  enable_skills: false\n  enable_mcp: false\n"
    )
    monkeypatch.setattr(model, "validate_selection", AsyncMock(return_value={
        "model": "qa", "thinkingEnabled": False,
    }))
    bash = Path("C:/Program Files/Git/usr/bin/bash.exe")
    host = server.BrowserHost(
        workspace=root, web_root=web, port=8821, model="qa", auth_file=home / "auth.json",
        bash=bash if bash.is_file() else Path(__file__),
    )
    origin = "http://127.0.0.1:8821"
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=host), base_url=origin,
            headers={"Origin": origin, "X-Box-Web": "1"},
        ) as client:
            yield host, client
    finally:
        await host.executor.close()


def params(host, sid="one", turn="first"):
    return dict(workspace=str(host.root), sessionId=sid, turnId=turn, model="qa")


async def prepare(client, data):
    response = await client.post("/api/prepare", json=data)
    assert response.status_code == 200, response.text
    return response.json()


async def invoke(client, data, name, **arguments):
    result = await client.post("/api/tool", json={**data, "id": "tool", "name": name, "arguments": arguments})
    assert result.status_code == 200, result.text
    return list(map(json.loads, result.text.splitlines()))


@pytest.mark.asyncio
async def test_prepare_binds_native_tools_and_rejects_stale_requests(browser, monkeypatch):
    host, client = browser
    data = params(host)
    assert "permissionMode" not in (await client.post("/api/info", json={})).json()
    tools = await prepare(client, data)
    assert tools["home"] and tools["desktop"]
    names = {tool["name"] for tool in tools["tools"]}
    assert {"execute_code", "sandbox_status", "bash", "bash_output", "bash_kill", "query_jsonl", "validate_table", "apply_patch",
            "read_file", "append_file", "write_file", "edit_file"} <= names
    assert not {"request_user_input", "request_user_decision", "sub_agent", "todo_write", "todo_read",
                "report_execution_result", "create_scheduled_task", "mcp_config", "generate_image"} & names
    assert tools["enableSubAgent"] and tools["enableTodo"]
    from scripts.browser_worker.browser_tools import browser_skill_runtime

    assert set(tools["runtimeFacts"]) == {"python", "node"}
    assert all(set(item) == {"status", "provider"} for item in tools["runtimeFacts"].values())
    assert browser_skill_runtime(tools).get("python").available
    assert not browser_skill_runtime({}).get("python").available
    assert not browser_skill_runtime({"runtimeFacts": {"node": {"status": "available"}}}).get("node").available
    assert "systemPrompt" not in tools and "mock-browser-token" not in json.dumps(tools)
    request = {**data, "name": "read_file", "id": "tool", "arguments": {"path": "nothing"}}
    for key, value in (("sessionId", "other"), ("turnId", "old"), ("permissionMode", "full_access"),
                       ("workspace", "different"), ("model", "other"), ("thinkingEnabled", True)):
        assert (await client.post("/api/tool", json={**request, key: value})).status_code == 409
    assert (await client.post("/api/model/stream", json={**data, "toolNames": ["absent"],
            "messages": [{"role": "user", "content": "hi"}]})).status_code == 400
    seen = []

    async def generate(messages, tools, model, turn, auth, *, selection, **kwargs):
        seen.append((model, turn, [t["function"]["name"] for t in tools], selection))
        yield {"type": "finish"}

    monkeypatch.setattr(server, "generate", generate)
    response = await client.post("/api/model/stream", json={
        **data, "tools": [next(t for t in tools["tools"] if t["name"] == "read_file")], "messages": [{"role": "user", "content": "hi"}],
    })
    assert response.json()["type"] == "finish"
    assert seen == [("qa", "first", ["read_file"], {"model": "qa", "thinkingEnabled": False})]
    assert (await client.post("/api/finish", json=data)).status_code == 200
    assert (await client.post("/api/tool", json=request)).status_code == 409
    assert not host.executor.prepared
    assert (await client.post("/api/prepare", json=data)).status_code == 409


@pytest.mark.asyncio
async def test_native_secondary_confirmation_never_auto_retries(browser, monkeypatch):
    from box_agent.tools.base import ToolResult

    host, client = browser
    data = params(host)
    await prepare(client, data)
    action = AsyncMock(return_value=ToolResult(
        success=False, error="requires approval", permission_request={"scope": "safety"},
    ))
    monkeypatch.setattr(host.executor.resolve(data).tools["read_file"], "execute", action)
    row, = await invoke(client, data, "read_file", path="sample.txt")
    assert not row["result"]["success"] and "额外确认" in row["result"]["error"]
    assert "permission_request" not in row["result"]
    action.assert_awaited_once()


@pytest.mark.asyncio
async def test_canonical_path_targets_never_carry_over_or_expose_host_resources(browser):
    host, client = browser
    data = params(host)
    await prepare(client, data)
    outside = host.root.parent / "sample.txt"
    outside.write_text("sample", encoding="utf8")
    paths = {"workspace": str(host.root), "paths": [".", "../sample.txt", "new"]}
    response = await client.post("/api/paths", json=paths)
    assert response.json()["paths"] == [
        {"path": str(host.root), "isDirectory": True},
        {"path": str(outside), "isDirectory": False},
        {"path": str(host.root / "new"), "isDirectory": False},
    ]
    for values in (None, [None], [""], ["a" * 4097], ["a"] * 257):
        assert (await client.post("/api/paths", json={**paths, "paths": values})).status_code == 400

    async def read(path, *targets):
        row, = await invoke(client, {**data, "targets": list(map(str, targets))}, "read_file", path=str(path))
        return row["result"]["success"]

    assert await asyncio.gather(read(outside, outside), read(outside)) == [True, False]
    assert not await read(outside, host.root)
    assert await read(outside, outside.parent)
    row, = await invoke(client, {**data, "targets": [str(outside.parent)]}, "search_files",
                        path=str(outside.parent), pattern="*", target="files")
    assert row["result"]["success"] and "sample.txt" in row["result"]["content"]
    assert "auth.json" not in row["result"]["content"]
    web_file = host.web / "index.html"
    web_file.write_text("browser")
    assert not await read(web_file, web_file)
    assert not await read(host.auth, host.auth)
    assert not await read(host.auth, host.auth.parent.parent)
    assert not await read(outside)
    request = {**data, "id": "child", "name": "sub_agent", "arguments": {"task": "not here"}}
    assert (await client.post("/api/tool", json=request)).status_code == 400
    for endpoint in ("permissions", "decision"):
        assert (await client.post("/api/" + endpoint, json=data)).status_code == 404
    assert (await client.post("/api/tool", json={**request, "name": "read_file",
            "targets": ["../sample.txt"]})).status_code == 400


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("BOX_TEST_JUPYTER") != "1", reason="Starts a real local kernel and Bash")
async def test_kernel_shares_files_with_bash_and_is_released_by_session(browser, monkeypatch):
    host, client = browser
    private = host.root.parent / "kernel"
    private.mkdir()
    for key in ("IPYTHONDIR", "JUPYTER_CONFIG_DIR", "JUPYTER_RUNTIME_DIR", "JUPYTER_DATA_DIR",
                "MPLCONFIGDIR", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CACHE_HOME"):
        monkeypatch.setenv(key, str(private))
    monkeypatch.setenv("RACCOON_TOKEN", "fixture-only")
    data = params(host)
    await prepare(client, data)
    kernel = host.executor.resolve(data).tools["execute_code"]
    row, = await invoke(client, data, "write_file", path="input.txt", content="42")
    assert row["result"]["success"], row
    code = ("import os\nassert not os.environ.get('RACCOON_TOKEN') and not os.environ.get('BOX_AGENT_HOME')\n"
            "from pathlib import Path\nvalue = int(Path('input.txt').read_text())\n"
            "Path('output.txt').write_text(str(value + 1))")
    row, = await invoke(client, data, "execute_code", code=code)
    assert row["result"]["success"], row
    row, = await invoke(client, data, "bash", command="cat output.txt")
    assert row["result"]["stdout"].strip() == "43", row
    assert (await client.post("/api/finish", json=data)).status_code == 200
    assert kernel.has_live_kernel
    other = params(host, sid="other", turn="second")
    await prepare(client, other)
    assert host.executor.resolve(other).tools["execute_code"].get_status()["total_sessions"] == 0
    row, = await invoke(client, other, "sandbox_status")
    assert row["result"]["success"], row
    resumed = params(host, turn="third")
    await prepare(client, resumed)
    row, = await invoke(client, resumed, "execute_code", code="assert value == 42")
    assert row["result"]["success"], row
    assert (await client.post("/api/release", json=other)).status_code == 200
    assert kernel.has_live_kernel
    assert (await client.post("/api/release", json=resumed)).status_code == 200
    assert not kernel.has_live_kernel


async def test_scoped_write_validated_again_at_commit_and_child_kernels_are_isolated(browser, monkeypatch):
    host, client = browser
    data = params(host)
    await prepare(client, data)
    dest = host.root / "scope.txt"
    request = {**data, "writeTargets": [str(dest)]}
    denied, = await invoke(client, request, "write_file", path="escape.txt", content="forbidden")
    assert not denied["result"]["success"] and "WRITE_SCOPE_VIOLATION" in denied["result"]["error"]
    appended, = await invoke(client, request, "append_file", path="escape.txt", content="forbidden")
    assert not appended["result"]["success"] and "WRITE_SCOPE_VIOLATION" in appended["result"]["error"]
    assert not (host.root / "escape.txt").exists()
    accepted, = await invoke(client, request, "write_file", path="scope.txt", content="saved")
    assert accepted["result"]["success"] and dest.read_text() == "saved"

    turn = host.executor.resolve(data)
    parent = turn.tools["execute_code"]
    first = "subagent-" + "1" * 32
    second = "subagent-" + "2" * 32
    child = turn.child_kernel(first)
    sibling = turn.child_kernel(second)
    assert child is turn.child_kernel(first)
    assert len({tool.process_owner_id for tool in (parent, child, sibling)}) == 3
    assert child._requires_subprocess
    shutdown = AsyncMock()
    monkeypatch.setattr(child, "shutdown_owned_sessions", shutdown)
    release = await client.post("/api/kernel/release", json={**data, "childKernel": first})
    assert release.json()["type"] == "released"
    shutdown.assert_awaited_once()
    assert list(turn.child_kernels) == [second]
    assert (await client.post("/api/kernel/release", json={**data, "childKernel": "parent"})).status_code == 400


async def test_model_stream_forwards_worker_schemas_and_summary_options_without_execution(browser, monkeypatch):
    host, client = browser
    data = params(host)
    await prepare(client, data)
    seen = []

    async def generate(messages, tools, model, turn, auth, **kwargs):
        seen.append((tools, kwargs))
        yield {"type": "finish"}

    monkeypatch.setattr(server, "generate", generate)
    schema = {"name": "delegated_checkpoint", "description": "child-only", "parameters": {"type": "object"}}
    request = {**data, "messages": [{"role": "user", "content": "summarize"}],
               "tools": [schema], "callKind": "summary", "maxOutputTokens": 1024, "thinking": False}
    assert (await client.post("/api/model/stream", json=request)).status_code == 200
    tools, options = seen[0]
    assert tools == [{"type": "function", "function": schema}]
    assert options["call_kind"] == "summary" and options["max_output_tokens"] == 1024
    assert options["thinking"] is False
    assert (await client.post("/api/tool", json={
        **data, "name": schema["name"], "id": "fake", "arguments": {},
    })).status_code == 400
    for patch in ({"tools": [schema, schema]}, {"tools": [{}]}, {"maxOutputTokens": True}, {"thinking": 1}):
        assert (await client.post("/api/model/stream", json={**request, **patch})).status_code == 400
    assert len(seen) == 1
