"""Loopback transport and operation isolation tests. No live login or network."""

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import pytest_asyncio

from box_agent.browser_host import model, picker, server
from box_agent.browser_host.model import TEST_GATEWAY
from box_agent.browser_host.workspace import MAX_PREVIEW
from box_agent.schema import StreamEvent

ORIGIN = "http://127.0.0.1:8765"


@pytest.fixture
def host(monkeypatch, request):
    # Commit locks include a full digest. Keep below Windows MAX_PATH.
    tmp = tempfile.TemporaryDirectory()
    request.addfinalizer(tmp.cleanup)
    root, web, home = [Path(tmp.name).resolve() / name for name in ("data", "web", "profile")]
    for path in (root, web, home):
        path.mkdir()
    monkeypatch.setenv("BOX_AGENT_HOME", str(home))
    (web / "index.html").write_text("local")
    (web / "runtime").mkdir()
    (web / "runtime" / "kernel.wasm").write_bytes(b"wasm")
    bash = Path("C:/Program Files/Git/usr/bin/bash.exe")
    monkeypatch.setattr(model, "validate_selection", AsyncMock(return_value={"model": "test-model"}))
    (home / "config.yaml").write_text(
        f"api_base: {TEST_GATEWAY}\ntools:\n  enable_mcp: false\n  enable_skills: false"
    )
    return server.BrowserHost(
        workspace=root, web_root=web, port=8765, model="test-model",
        auth_file=home / "auth.json", bash=bash if bash.exists() else Path(__file__),
    )


@pytest_asyncio.fixture
async def client(host):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=host), base_url=ORIGIN,
        headers={"Origin": ORIGIN, "X-Box-Web": "1"},
    ) as session:
        try:
            yield session
        finally:
            await host.executor.close()


@pytest.mark.asyncio
async def test_host_only_serves_trusted_assets_and_same_origin_json(client, host):
    page = await client.get("/")
    assert page.text == "local"
    assert page.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert "access-control-allow-origin" not in page.headers
    wasm = await client.get("/runtime/kernel.wasm")
    assert wasm.headers["content-type"] == "application/wasm"
    assert (await client.get("/", headers={"Host": "wrong"})).status_code == 403
    assert (await client.get("/api/info")).status_code == 403
    for headers in ({"Host": "wrong"}, {"Origin": "null"}, {"X-Box-Web": ""},
                    {"Content-Type": "text/plain"}):
        assert (await client.post("/api/info", json={}, headers=headers)).status_code == 403
    assert (await client.options("/api/info")).status_code == 403
    with pytest.raises(ValueError):
        host.select(host.web)
    with pytest.raises(ValueError):
        host.select(host.auth.parent)


async def prepare(client, host):
    host.auth.write_text('{"token":"fixture-token"}')
    data = {"turnId": "turn", "sessionId": "test", "workspace": str(host.root), "model": "test-model"}
    response = await client.post("/api/prepare", json=data)
    assert response.status_code == 200, response.text
    return data


def operation(host, name, **args):
    return {"turnId": "turn", "sessionId": "test", "model": "test-model", "workspace": str(host.root), "name": name,
            "arguments": args, "id": "tool-id"}


@pytest.mark.asyncio
async def test_real_tools_reject_outside_writes_and_remain_available(client, host):
    await prepare(client, host)

    async def invoke(name, **args):
        res = await client.post("/api/tool", json=operation(host, name, **args))
        return res.json()["result"]

    assert not (await invoke("write_file", path="../outside.txt", content="blocked"))["success"]
    assert not (host.root.parent / "outside.txt").exists()
    # The desktop engine normally trusts writes inside its own profile.
    marker = host.auth.parent / "marker.txt"
    marker.write_text("private")
    assert not (await invoke("read_file", path=str(marker)))["success"]
    assert not (await invoke("write_file", path=str(marker), content="overwrite"))["success"]
    assert marker.read_text() == "private"
    assert not (await invoke("write_file", path="missing.txt"))["success"]
    write = await invoke("write_file", path="data.txt", content="10")
    assert write["success"], write["error"]
    assert "10" in (await invoke("read_file", path="data.txt"))["content"]
    assert (await client.post("/api/files", json={})).json()["files"] == [
        {"name": "data.txt", "size": 2, "directory": False}
    ]
    assert (await client.post("/api/preview", json={"path": "data.txt"})).json()["content"] == "10"
    (host.root / "large").write_bytes(b"a" * (MAX_PREVIEW + 1))
    (host.root / "binary").write_bytes(b"\0")
    for path in ("large", "binary", "../web/index.html"):
        assert (await client.post("/api/preview", json={"path": path})).status_code == 400
    assert (await client.post("/api/tool", json=operation(host, "unknown"))).status_code == 400


@pytest.mark.asyncio
async def test_switch_uses_native_choice_and_invalidates_old_workspace(client, host, monkeypatch):
    old = operation(host, "write_file", path="data", content="1")
    new = host.root.parent / "中文目录"
    new.mkdir()
    children = [
        SimpleNamespace(returncode=code, communicate=AsyncMock(return_value=(output, None)))
        for code, output in [(0, b""), (0, str(new).encode()), (1, b"")]
    ]
    spawn = AsyncMock(side_effect=children)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    assert (await client.post("/api/choose", json={})).json()["workspace"] == old["workspace"]
    assert (await client.post("/api/choose", json={"path": "ignored"})).json()["workspace"] == str(new)
    assert (await client.post("/api/choose", json={})).status_code == 503
    assert host.root == new and not host.choosing
    assert [call.args[-1] for call in spawn.await_args_list] == [
        old["workspace"], old["workspace"], str(new),
    ]
    assert (await client.post("/api/tool", json=old)).status_code == 409
    assert not (new / "data").exists()


def test_picker_destroys_its_own_window_on_cancel_and_failure(monkeypatch):
    windows = [Mock(), Mock()]
    dialog = Mock(side_effect=["", RuntimeError("closed")])
    monkeypatch.setitem(sys.modules, "tkinter", SimpleNamespace(Tk=Mock(side_effect=windows)))
    monkeypatch.setitem(sys.modules, "tkinter.filedialog", SimpleNamespace(askdirectory=dialog))
    assert picker.choose("first") == ""
    with pytest.raises(RuntimeError):
        picker.choose("second")
    for window in windows:
        window.destroy.assert_called_once_with()


@pytest.mark.asyncio
async def test_unbound_workers_must_refresh(client, host):
    data = operation(host, "bash", command="echo stale")
    del data["sessionId"]
    for endpoint in ("prepare", "tool", "model"):
        response = await client.post("/api/" + endpoint, json=data)
        assert response.status_code == 409 and "刷新" in response.text


@pytest.mark.asyncio
async def test_login_only_uses_test_profile_and_stream_never_exposes_auth(client, host, monkeypatch):
    monkeypatch.setenv("RACCOON_TOKEN", "ignored")
    assert not (await client.post("/api/info", json={})).json()["authenticated"]
    data = await prepare(client, host)
    data["messages"] = [{"role": "user", "content": "hello"}]
    host.auth.unlink()
    assert (await client.post("/api/model/stream", json=data)).status_code == 401
    host.auth.write_text('{"token":"fixture-token"}')
    config = host.auth.with_name("config.yaml")
    config.write_text("api_base: https://invalid.example")
    assert (await client.post("/api/model/stream", json=data)).status_code == 400
    config.write_text(f"api_base: {TEST_GATEWAY}")
    info = await client.post("/api/info", json={})
    assert info.json()["authenticated"] and "fixture-token" not in info.text

    async def generate(messages, tools, model, turn, auth, *, selection, **kwargs):
        assert messages[0].content == "hello"
        assert model == "test-model"
        assert auth == host.auth
        assert tools == []
        yield StreamEvent(type="text", delta="ok")
        raise ValueError("fixture-token")

    monkeypatch.setattr(server, "generate", generate)
    res = await client.post("/api/model/stream", json={**data, "api_base": "other"})
    first, last = map(json.loads, res.text.splitlines())
    assert first["delta"] == "ok" and "error" in last
    assert "fixture-token" not in res.text


@pytest.mark.asyncio
@pytest.mark.skipif(
    os.name == "nt" and os.getenv("BOX_TEST_GIT_BASH") != "1",
    reason="MSYS needs Windows named objects unavailable in some sandboxes",
)
async def test_foreground_bash_uses_host_python(client, host):
    command = (
        'echo "BASH=$BASH_VERSION" && python -I -S -c "import sys; print(sys.executable)"'
        ' && "$BOX_AGENT_PYTHON" -I -S -c "import sys; print(sys.executable)"'
    )
    await prepare(client, host)
    reply = await client.post("/api/tool", json=operation(host, "bash", command=command))
    message = reply.json()
    result = message["result"]
    assert result["success"], result
    version, executable, explicit = result["stdout"].strip().splitlines()
    assert version.startswith("BASH=") and version != "BASH="
    assert Path(executable).samefile(sys.executable)
    assert Path(explicit).samefile(sys.executable)


@pytest.mark.asyncio
@pytest.mark.parametrize("redirect", [False, True])
async def test_native_sdk_only_posts_to_test_gateway(host, client, monkeypatch, redirect):
    host.auth.write_text('{"token":"fixture-token"}')
    data = await prepare(client, host)
    seen = []

    async def capture(self, request):
        seen.append(request)
        if redirect:
            return httpx.Response(307, headers={"Location": "https://invalid.example"})
        chunk = {
            "id": "chatcmpl-1", "created": 0, "model": "test-model",
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {"content": "done"}, "finish_reason": "stop"}],
        }
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"},
            text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n",
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", capture)
    response = await client.post("/api/model/stream", json={
        **data, "api_base": "https://invalid.example",
        "tools": [{"name": "worker_only", "description": "dynamic",
                   "parameters": {"type": "object", "properties": {}}}],
        "messages": [{"role": "user", "content": "hello"}],
    })
    assert [str(req.url) for req in seen] == [TEST_GATEWAY + "/chat/completions"]
    assert seen[0].headers["authorization"] == "Bearer fixture-token"
    body = json.loads(seen[0].content)
    assert body["model"] == "test-model"
    assert {t["function"]["name"] for t in body["tools"]} == {"worker_only"}
    assert "fixture-token" not in response.text
    events = list(map(json.loads, response.text.splitlines()))
    if redirect:
        assert "error" in events[-1]
    else:
        assert events[-1]["type"] == "finish"
        assert "".join(e["delta"] for e in events if e["type"] == "text") == "done"


@pytest.mark.asyncio
async def test_stop_closes_model_stream_and_releases_workspace(host, client, monkeypatch):
    host.auth.write_text('{"token":"fixture-token"}')
    data = await prepare(client, host)
    started, closed = asyncio.Event(), asyncio.Event()

    async def generate(*args, **kwargs):
        try:
            yield StreamEvent(type="text", delta="partial")
            started.set()
            await asyncio.Event().wait()
        finally:
            closed.set()

    monkeypatch.setattr(server, "generate", generate)
    task = asyncio.create_task(client.post("/api/model/stream", json={
        **data,
        "messages": [{"role": "user", "content": "hello"}],
    }))
    await asyncio.wait_for(started.wait(), 3)
    assert (await client.post("/api/choose", json={})).status_code == 409
    await client.post("/api/cancel", json={"turnId": "turn"})
    response = await asyncio.wait_for(task, 3)
    assert closed.is_set() and not host.running
    assert response.json()["delta"] == "partial"
    assert (await client.post("/api/tool", json=operation(host, "bash", command="noop"))).status_code == 409
