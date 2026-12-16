"""Usage attribution on outgoing gateway requests."""

import httpx
import pytest

from box_agent.llm import OpenAIClient
from box_agent.schema import Message
from box_agent.tools.image_generation_tool import GenerateImageTool


@pytest.mark.asyncio
@pytest.mark.parametrize("location", [" Cloud ", "local", None, "1"])
@pytest.mark.parametrize("path,stream", [
    ("/api/web/llm/v2/chat/completions", False),
    ("/api/web/llm/v2/chat/completions", True),
    ("/api/desktop/llm/v1/chat/completions", False),
    ("/api/desktop/llm/v1/chat/completions", True),
    ("/api/web/llm/v2/responses", False),
])
async def test_gateway_text_request_reports_cloud_usage(monkeypatch, location, path, stream):
    if location is None:
        monkeypatch.delenv("BOX_AGENT_RUNTIME_LOCATION", raising=False)
    else:
        monkeypatch.setenv("BOX_AGENT_RUNTIME_LOCATION", location)
    monkeypatch.delenv("RACCOON_PRIVATE_DEPLOYMENT", raising=False)
    requests = []

    async def handle(_transport, request):
        requests.append(request)
        if path.endswith("/responses"):
            return httpx.Response(200, json={"id": "resp-1", "object": "response", "output": []})
        if stream:
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text=(
                'data: {"id":"1","object":"chat.completion.chunk","created":0,"model":"test",'
                '"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
                'data: [DONE]\n\n'
            ))
        return httpx.Response(200, json={
            "id": "test", "object": "chat.completion", "model": "test", "created": 0,
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
        })

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    base = path.removesuffix("/responses").removesuffix("/chat/completions")
    client = OpenAIClient(api_key="test", api_base=f"https://code.xiaohuanxiong.com{base}", model="test")
    async with client.client:
        if path.endswith("/responses"):
            await client.client.responses.create(model="test", input="hi")
        elif stream:
            _ = [event async for event in client.generate_stream([Message(role="user", content="hi")])]
        else:
            await client.generate([Message(role="user", content="hi")])
    request, = requests
    assert request.url.path == path
    assert request.headers.get("X-Raccoon-Client-Type") == ("web" if location == " Cloud " else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", [False, True])
@pytest.mark.parametrize("location,origin,expected", [
    ("cloud", "http://10.158.136.99:9000", "web"),
    ("cloud", "https://tenant.example/office", "web"),
    ("local", "https://code.xiaohuanxiong.com", None),
    ("cloud", "https://custom.example", None),
])
async def test_image_usage_header_follows_gateway_and_runtime(tmp_path, monkeypatch, edit, location, origin, expected):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    monkeypatch.setenv("BOX_AGENT_RUNTIME_LOCATION", location)
    private = origin == "https://tenant.example/office"
    monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", "true" if private else "false")
    monkeypatch.setenv("RACCOON_PRIVATE_OFFICE_URL", "https://tenant.example/office")
    requests = []
    image = b"\x89PNG\r\n\x1a\nimage-bytes"

    def handle(request):
        requests.append(request)
        if expected and not private and len(requests) == 1:
            return httpx.Response(307, headers={"Location": "https://cdn.example/file"})
        return httpx.Response(200, content=image, headers={"Content-Type": "image/png"})

    original = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: original(
        transport=httpx.MockTransport(handle), **kwargs,
    ))
    endpoint = f"{origin}/api/web/llm/v2/images/gen"
    tool = GenerateImageTool(workspace_dir=str(tmp_path), endpoint=endpoint, api_key="test")
    (tmp_path / "reference.png").write_bytes(image)
    result = await tool.execute(
        prompt="draw", output_path="out.png", watermark=False,
        image_mode="image_to_image" if edit else "text_to_image",
        reference_images=["reference.png"] if edit else None,
    )
    assert result.success, result.error
    assert str(requests[0].url) == (endpoint.removesuffix("gen") + "edits" if edit else endpoint)
    assert requests[0].headers.get("X-Raccoon-Client-Type") == expected
    if edit:
        assert requests[0].headers["Content-Type"].startswith("multipart/form-data; boundary=")
        assert image in requests[0].content
    if expected and not private:
        assert len(requests) == 2
        assert "X-Raccoon-Client-Type" not in requests[1].headers
