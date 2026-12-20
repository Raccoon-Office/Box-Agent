import asyncio
import base64
import hashlib
import json
import shutil
import subprocess
import time
from pathlib import Path

import httpx
import pytest

from box_agent.config import Config, ImageGenerationConfig, Officev3Config, ToolsConfig
from box_agent.llm.debug_logging import reset_llm_debug_sink, set_llm_debug_sink
from box_agent.llm.request_context import scoped_request_context
from box_agent.tools.base import bind_tool_cancellation
from box_agent.tools.billing import confirmation
from box_agent.tools.engine.execution import stream_tool_invocation
from box_agent.tools.image_generation_tool import GenerateImageTool
from box_agent.tools.setup import (
    add_workspace_tools,
    build_image_generation_prompt,
    image_generation_service_configured,
)


PNG_BYTES = b"\x89PNG\r\n\x1a\nimage-bytes"
JPEG_BYTES = b"\xff\xd8\xff\xe0jpeg-bytes"


def test_generate_image_is_parallel_safe() -> None:
    assert GenerateImageTool.parallel_safe is True


def patch_async_client(monkeypatch: pytest.MonkeyPatch, handler) -> None:
    original = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: original(transport=httpx.MockTransport(handler), **kwargs),
    )


@pytest.mark.asyncio
async def test_stop_serial_image_request_closes_http_connection_before_response(tmp_path, monkeypatch):
    received, closed, cancel = (asyncio.Event() for _ in range(3))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")

    async def hold_response(reader, writer):
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            length = httpx.Headers(
                line.split(b":", 1) for line in headers.split(b"\r\n")[1:] if line
            )["content-length"]
            await reader.readexactly(int(length))
            received.set()
            if await reader.read() == b"":
                closed.set()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(hold_response, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        tool = GenerateImageTool(workspace_dir=str(tmp_path), api_key="test",
                                 endpoint=f"http://127.0.0.1:{port}/v1/images/generations")
        async def invoke():
            return [record async for record in stream_tool_invocation(
                tool, {"prompt": "draw", "output_path": "result.png"}, is_cancelled=cancel.is_set,
            )]

        task = asyncio.create_task(invoke())
        try:
            await asyncio.wait_for(received.wait(), 3)
            cancel.set()
            records = await asyncio.wait_for(task, 3)
            assert not records[-1].result.success and "cancelled" in records[-1].result.error
            await asyncio.wait_for(closed.wait(), 3)
            assert not (tmp_path / "result.png").exists()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_generate_image_requires_endpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BOX_AGENT_IMAGE_GENERATION_ENDPOINT", raising=False)
    monkeypatch.delenv("BOX_AGENT_IMAGE_GEN_ENDPOINT", raising=False)

    tool = GenerateImageTool(workspace_dir=str(tmp_path), allow_full_access=False)
    result = await tool.execute(prompt="test", output_path="assets/generated/test.png")

    assert not result.success
    assert "BOX_AGENT_IMAGE_GENERATION_ENDPOINT" in (result.error or "")


@pytest.mark.asyncio
async def test_generate_image_saves_base64_response(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert request.headers["authorization"] == "Bearer secret"
        assert payload == {
            "model": "gpt-image-1",
            "prompt": "editorial hero\n\nStyle: magazine illustration\n\nAvoid: text",
            "size": "1536x1024",
        }
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "b64_json": base64.b64encode(PNG_BYTES).decode("ascii"),
                    }
                ]
            },
        )

    patch_async_client(monkeypatch, handler)
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        endpoint="https://image.example.test/v1/images/generations",
        api_key="secret",
    )

    result = await tool.execute(
        prompt="editorial hero",
        output_path="assets/generated/hero.png",
        width=1600,
        height=900,
        style="magazine illustration",
        negative_prompt="text",
        metadata={"slide": "03"},
    )

    assert result.success
    assert (tmp_path / "assets/generated/hero.png").read_bytes() == PNG_BYTES
    assert result.raw_output
    assert result.raw_output["type"] == "artifact"
    assert result.raw_output["kind"] == "image"
    assert result.raw_output["filename"] == "hero.png"
    assert Path(result.raw_output["rel_path"]) == Path("assets/generated/hero.png")
    assert result.raw_output["abs_path"] == str(tmp_path / "assets/generated/hero.png")
    assert result.raw_output["uri"] == (tmp_path / "assets/generated/hero.png").as_uri()
    assert result.raw_output["mime"] == "image/png"
    assert result.raw_output["size_bytes"] == len(PNG_BYTES)
    assert Path(result.raw_output["path"]) == Path("assets/generated/hero.png")
    assert result.raw_output["mime_type"] == "image/png"
    assert result.raw_output["width"] == 1536
    assert result.raw_output["height"] == 1024
    assert result.raw_output["size"] == "1536x1024"
    assert result.raw_output["requested_height"] == 900
    assert str(Path("assets/generated/hero.png")) in result.content


@pytest.mark.asyncio
async def test_generate_image_logs_full_json_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records: list[dict] = []
    long_prompt = "deep brand scene " + ("with detailed lighting " * 80)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"b64_json": base64.b64encode(PNG_BYTES).decode("ascii")},
        )

    patch_async_client(monkeypatch, handler)
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        endpoint="https://image.example.test/v1/images/generations",
        api_key="secret",
    )

    token = set_llm_debug_sink(records.append)
    try:
        result = await tool.execute(
            prompt=long_prompt,
            output_path="assets/generated/full-log.png",
            style="cinematic",
            negative_prompt="text",
        )
    finally:
        reset_llm_debug_sink(token)

    assert result.success
    request_record = next(record for record in records if record["event"] == "image_generation/request")
    response_record = next(record for record in records if record["event"] == "image_generation/response_meta")
    assert request_record["mode"] == "text_to_image"
    assert request_record["method"] == "POST"
    assert request_record["endpoint"] == "https://image.example.test/v1/images/generations"
    assert request_record["configured_model"] == "gpt-image-1"
    assert request_record["payload"]["json"]["model"] == "gpt-image-1"
    assert request_record["payload"]["json"]["prompt"] == (
        f"{long_prompt.strip()}\n\nStyle: cinematic\n\nAvoid: text"
    )
    assert request_record["payload"]["json"]["size"] == "1024x1024"
    assert "<redacted>" in json.dumps(request_record, ensure_ascii=False)
    assert "secret" not in json.dumps(request_record, ensure_ascii=False)
    assert response_record["status_code"] == 200


@pytest.mark.asyncio
async def test_generate_image_saves_relative_paths_under_output_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"data": [{"b64_json": base64.b64encode(PNG_BYTES).decode("ascii")}]},
        )

    patch_async_client(monkeypatch, handler)
    artifact_root = tmp_path / "session-a" / "output"
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        output_dir=str(artifact_root),
        allow_full_access=False,
        endpoint="https://image.example.test/v1/images/generations",
        api_key="secret",
    )

    result = await tool.execute(prompt="hero", output_path="assets/generated/hero.png")

    target = artifact_root / "assets/generated/hero.png"
    assert result.success
    assert target.read_bytes() == PNG_BYTES
    assert not (tmp_path / "assets/generated/hero.png").exists()
    assert Path(result.raw_output["rel_path"]) == Path("session-a/output/assets/generated/hero.png")
    assert Path(result.raw_output["artifact_rel_path"]) == Path("assets/generated/hero.png")
    assert Path(result.raw_output["path"]) == Path("assets/generated/hero.png")
    assert result.raw_output["abs_path"] == str(target)
    assert f"[{Path('assets/generated/hero.png')}]" in result.content


@pytest.mark.asyncio
async def test_generate_image_does_not_duplicate_workspace_relative_output_prefix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"data": [{"b64_json": base64.b64encode(PNG_BYTES).decode("ascii")}]},
        )

    patch_async_client(monkeypatch, handler)
    workspace = tmp_path / "session-a"
    artifact_root = workspace / "output"
    tool = GenerateImageTool(
        workspace_dir=str(workspace),
        output_dir=str(artifact_root),
        allow_full_access=False,
        endpoint="https://image.example.test/v1/images/generations",
    )

    result = await tool.execute(
        prompt="hero",
        output_path="output/assets/generated/legacy-path.png",
    )

    assert result.success
    assert (artifact_root / "assets/generated/legacy-path.png").read_bytes() == PNG_BYTES
    assert not (artifact_root / "output/assets/generated/legacy-path.png").exists()


@pytest.mark.asyncio
async def test_generate_image_accepts_explicit_size(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert payload["size"] == "2048x2048"
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "b64_json": base64.b64encode(PNG_BYTES).decode("ascii"),
                    }
                ]
            },
        )

    patch_async_client(monkeypatch, handler)
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        endpoint="https://image.example.test/v1/images/generations",
    )

    result = await tool.execute(
        prompt="seasonal sequence",
        output_path="assets/generated/seasonal.png",
        size="2048x2048",
    )

    assert result.success
    assert (tmp_path / "assets/generated/seasonal.png").read_bytes() == PNG_BYTES
    assert result.raw_output
    assert Path(result.raw_output["path"]) == Path("assets/generated/seasonal.png")
    assert result.raw_output["size"] == "2048x2048"
    assert result.raw_output["width"] == 2048
    assert result.raw_output["height"] == 2048


def test_image_generation_config_default_max_dimension() -> None:
    assert ImageGenerationConfig().max_dimension == 1024


@pytest.mark.asyncio
async def test_generate_image_clamps_oversized_size_for_generic_endpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert payload["size"] == "1024x1024"
        return httpx.Response(
            200,
            json={"data": [{"b64_json": base64.b64encode(PNG_BYTES).decode("ascii")}]},
        )

    patch_async_client(monkeypatch, handler)
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        endpoint="https://custom.example.test/v1/generate",
        max_dimension=1024,
    )

    result = await tool.execute(
        prompt="oversized hero",
        output_path="assets/generated/hero.png",
        size="1400x1400",
    )

    assert result.success
    assert result.raw_output["size"] == "1024x1024"
    assert result.raw_output["width"] == 1024
    assert result.raw_output["height"] == 1024


@pytest.mark.asyncio
async def test_generate_image_generic_clamp_preserves_aspect_ratio(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert payload["size"] == "1024x512"
        return httpx.Response(
            200,
            json={"data": [{"b64_json": base64.b64encode(PNG_BYTES).decode("ascii")}]},
        )

    patch_async_client(monkeypatch, handler)
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        endpoint="https://custom.example.test/v1/generate",
        max_dimension=1024,
    )

    result = await tool.execute(
        prompt="wide banner",
        output_path="assets/generated/banner.png",
        size="2000x1000",
    )

    assert result.success
    assert result.raw_output["width"] == 1024
    assert result.raw_output["height"] == 512


@pytest.mark.asyncio
async def test_generate_image_generic_clamp_disabled_forwards_size(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert payload["size"] == "1400x1400"
        return httpx.Response(
            200,
            json={"data": [{"b64_json": base64.b64encode(PNG_BYTES).decode("ascii")}]},
        )

    patch_async_client(monkeypatch, handler)
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        endpoint="https://custom.example.test/v1/generate",
        max_dimension=0,  # clamp disabled
    )

    result = await tool.execute(
        prompt="oversized on purpose",
        output_path="assets/generated/big.png",
        size="1400x1400",
    )

    assert result.success
    assert result.raw_output["size"] == "1400x1400"


@pytest.mark.asyncio
async def test_generate_image_max_dimension_env_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BOX_AGENT_IMAGE_MAX_DIM", "768")

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert payload["size"] == "768x768"
        return httpx.Response(
            200,
            json={"data": [{"b64_json": base64.b64encode(PNG_BYTES).decode("ascii")}]},
        )

    patch_async_client(monkeypatch, handler)
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        endpoint="https://custom.example.test/v1/generate",
        max_dimension=1024,  # env override wins over this
    )

    result = await tool.execute(
        prompt="env clamp",
        output_path="assets/generated/env.png",
        size="1400x1400",
    )

    assert result.success
    assert result.raw_output["width"] == 768


@pytest.mark.asyncio
async def test_generate_image_seedream_endpoint_not_clamped_by_max_dimension(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A Doubao/Seedream service reached through a generic (non /images/gen)
    # endpoint must keep its own size mapping — the generic max-dimension clamp
    # must not shrink the explicit size before _seedream_size_for_ratio runs.
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert payload["size"] == "4096x4096"
        return httpx.Response(
            200,
            json={"data": [{"b64_json": base64.b64encode(PNG_BYTES).decode("ascii")}]},
        )

    patch_async_client(monkeypatch, handler)
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        endpoint="https://custom.example.test/v1/generate",
        model="Doubao-Seedream-5.0-lite",
        max_dimension=1024,
    )

    result = await tool.execute(
        prompt="wide courtyard",
        output_path="assets/generated/ds.png",
        size="4096x4096",
    )

    assert result.success
    assert result.raw_output["width"] == 4096
    assert result.raw_output["height"] == 4096


@pytest.mark.asyncio
async def test_generate_image_openai_endpoint_size_not_clamped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        # OpenAI-style endpoints keep their own normalization; the generic
        # max-dimension clamp must not shrink them.
        assert payload["size"] == "2048x2048"
        return httpx.Response(
            200,
            json={"data": [{"b64_json": base64.b64encode(PNG_BYTES).decode("ascii")}]},
        )

    patch_async_client(monkeypatch, handler)
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        endpoint="https://image.example.test/v1/images/generations",
        max_dimension=1024,
    )

    result = await tool.execute(
        prompt="high-res",
        output_path="assets/generated/openai.png",
        size="2048x2048",
    )

    assert result.success
    assert result.raw_output["width"] == 2048
    assert result.raw_output["height"] == 2048


@pytest.mark.asyncio
async def test_generate_image_upscales_too_small_explicit_size_for_openai_style_endpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert payload["size"] == "1366x768"
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "b64_json": base64.b64encode(PNG_BYTES).decode("ascii"),
                    }
                ]
            },
        )

    patch_async_client(monkeypatch, handler)
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        endpoint="https://image.example.test/v1/images/generations",
    )

    result = await tool.execute(
        prompt="wide edit frame",
        output_path="assets/generated/wide-safe.png",
        size="1024x576",
    )

    assert result.success
    assert result.raw_output
    assert result.raw_output["size"] == "1366x768"
    assert result.raw_output["width"] == 1366
    assert result.raw_output["height"] == 768


@pytest.mark.asyncio
async def test_generate_image_preserves_host_16_9_explicit_size_with_alignment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert payload["size"] == "1536x864"
        return httpx.Response(
            200,
            json={"b64_json": base64.b64encode(PNG_BYTES).decode("ascii")},
        )

    patch_async_client(monkeypatch, handler)
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        endpoint="https://image.example.test/api/web/llm/v2/images/gen",
    )

    result = await tool.execute(
        prompt="wide infographic",
        output_path="assets/generated/wide-host.png",
        size="1280x720",
    )

    assert result.success, result.error
    assert result.raw_output
    assert result.raw_output["size"] == "1536x864"
    assert result.raw_output["width"] % 16 == 0
    assert result.raw_output["height"] % 16 == 0


@pytest.mark.asyncio
async def test_generate_image_preserves_host_16_9_legacy_dimensions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert payload["size"] == "1536x864"
        return httpx.Response(
            200,
            json={"b64_json": base64.b64encode(PNG_BYTES).decode("ascii")},
        )

    patch_async_client(monkeypatch, handler)
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        endpoint="https://image.example.test/api/web/llm/v2/images/gen",
    )

    result = await tool.execute(
        prompt="wide infographic",
        output_path="assets/generated/wide-legacy.png",
        width=1024,
        height=576,
    )

    assert result.success, result.error
    assert result.raw_output
    assert result.raw_output["size"] == "1536x864"


@pytest.mark.asyncio
async def test_generate_image_saves_direct_image_response(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=PNG_BYTES, headers={"content-type": "image/png"})

    patch_async_client(monkeypatch, handler)
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        endpoint="https://image.example.test/v1/images/generations",
    )

    result = await tool.execute(prompt="direct image", output_path="assets/generated/direct")

    assert result.success
    assert (tmp_path / "assets/generated/direct.png").read_bytes() == PNG_BYTES
    assert result.raw_output
    assert Path(result.raw_output["path"]) == Path("assets/generated/direct.png")


@pytest.mark.asyncio
async def test_generate_image_downloads_url_response(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://image.example.test/v1/images/generations":
            return httpx.Response(200, json={"url": "https://cdn.example.test/image.webp"})
        return httpx.Response(200, content=b"webp", headers={"content-type": "image/webp"})

    patch_async_client(monkeypatch, handler)
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        endpoint="https://image.example.test/v1/images/generations",
    )

    result = await tool.execute(prompt="url image", output_path="assets/generated/from-url")

    assert result.success
    assert (tmp_path / "assets/generated/from-url.webp").read_bytes() == b"webp"
    assert result.raw_output
    assert result.raw_output["mime_type"] == "image/webp"


@pytest.mark.asyncio
async def test_generate_image_accepts_minimax_image_base64_list_response(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "data": {
                    "image_base64": [
                        base64.b64encode(JPEG_BYTES).decode("ascii"),
                    ],
                },
            },
        )

    patch_async_client(monkeypatch, handler)
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        endpoint="https://api.minimaxi.com/v1/image_generation",
    )

    result = await tool.execute(prompt="minimax image", output_path="assets/generated/minimax")

    assert result.success
    assert (tmp_path / "assets/generated/minimax.jpg").read_bytes() == JPEG_BYTES
    assert result.raw_output
    assert Path(result.raw_output["path"]) == Path("assets/generated/minimax.jpg")
    assert result.raw_output["mime_type"] == "image/jpeg"


@pytest.mark.asyncio
async def test_generate_image_accepts_nested_image_url_list_response(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://image.example.test/v1/images/generations":
            return httpx.Response(
                200,
                json={"result": {"image_urls": ["https://cdn.example.test/nested.webp"]}},
            )
        return httpx.Response(200, content=b"webp", headers={"content-type": "image/webp"})

    patch_async_client(monkeypatch, handler)
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        endpoint="https://image.example.test/v1/images/generations",
    )

    result = await tool.execute(prompt="nested url", output_path="assets/generated/nested")

    assert result.success
    assert (tmp_path / "assets/generated/nested.webp").read_bytes() == b"webp"


@pytest.mark.asyncio
async def test_generate_image_uses_auth_file_for_hosted_endpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth_file = tmp_path / "auth.json"
    auth_file.write_text('{"access_token": "login-token"}', encoding="utf-8")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer login-token"
        payload = json.loads(request.content)
        assert payload["model"] == "gpt-image-1"
        assert payload["size"] == "1536x1024"
        assert "wide image" in payload["prompt"]
        return httpx.Response(
            200,
            json={"b64_json": base64.b64encode(PNG_BYTES).decode("ascii")},
        )

    patch_async_client(monkeypatch, handler)
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        endpoint="https://image.xiaohuanxiong.com/v1/images/generations",
        auth_file=str(auth_file),
    )

    result = await tool.execute(prompt="wide image", output_path="assets/generated/wide.png", width=4096, height=900)

    assert result.success
    assert result.raw_output
    assert result.raw_output["width"] == 1536
    assert result.raw_output["height"] == 1024
    assert result.raw_output["size"] == "1536x1024"


@pytest.mark.asyncio
async def test_generate_image_uses_default_size_for_seedream_models(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert payload["size"] == "2048x2048"
        return httpx.Response(
            200,
            json={
                "b64_json": base64.b64encode(PNG_BYTES).decode("ascii"),
            },
        )

    patch_async_client(monkeypatch, handler)
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        endpoint="https://code-dev.xiaohuanxiong.com/api/web/llm/v2/images/gen",
        api_key="test-image-key",
        model="Doubao-Seedream-5.0-lite",
    )

    result = await tool.execute(
        prompt="seasonal courtyard",
        output_path="assets/generated/ds.png",
        width=1024,
        height=1024,
    )

    assert result.success
    assert (tmp_path / "assets/generated/ds.png").read_bytes() == PNG_BYTES
    assert result.raw_output
    assert result.raw_output["size"] == "2048x2048"


@pytest.mark.asyncio
async def test_generate_image_passes_explicit_size_through_for_remote_passthrough_endpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert payload["size"] == "1024x1024"
        return httpx.Response(
            200,
            json={"b64_json": base64.b64encode(PNG_BYTES).decode("ascii")},
        )

    patch_async_client(monkeypatch, handler)
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        endpoint="http://10.158.136.99:9000/api/web/llm/v2/images/gen",
    )

    result = await tool.execute(
        prompt="海边的落日",
        output_path="assets/generated/sunset.png",
        size="1024x1024",
    )

    assert result.success, result.error
    assert result.raw_output
    assert result.raw_output["size"] == "1024x1024"
    assert result.raw_output["image_mode"] == "text_to_image"


@pytest.mark.asyncio
async def test_generate_image_maps_seedream_explicit_size_to_supported(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert payload["size"] == "2848x1600"
        return httpx.Response(
            200,
            json={
                "b64_json": base64.b64encode(PNG_BYTES).decode("ascii"),
            },
        )

    patch_async_client(monkeypatch, handler)
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        endpoint="https://code-dev.xiaohuanxiong.com/api/web/llm/v2/images/gen",
        api_key="test-image-key",
        model="Doubao-Seedream-5.0-lite",
    )

    result = await tool.execute(
        prompt="unsupported ratio",
        output_path="assets/generated/ds-unsupported.png",
        size="2048x1024",
    )

    assert result.success
    assert result.raw_output
    assert result.raw_output["size"] == "2848x1600"


@pytest.mark.asyncio
async def test_generate_image_respects_seedream_exact_ratio_input(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert payload["size"] == "4096x2304"
        return httpx.Response(
            200,
            json={
                "b64_json": base64.b64encode(PNG_BYTES).decode("ascii"),
            },
        )

    patch_async_client(monkeypatch, handler)
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        endpoint="https://code-dev.xiaohuanxiong.com/api/web/llm/v2/images/gen",
        api_key="test-image-key",
        model="Doubao-Seedream-5.0-lite",
    )

    result = await tool.execute(
        prompt="wide season",
        output_path="assets/generated/ds-wide.png",
        width=4096,
        height=2304,
    )

    assert result.success
    assert (tmp_path / "assets/generated/ds-wide.png").read_bytes() == PNG_BYTES
    assert result.raw_output
    assert result.raw_output["size"] == "4096x2304"


@pytest.mark.asyncio
async def test_generate_image_edits_reference_image_with_multipart(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reference = tmp_path / "reference.png"
    reference.write_bytes(PNG_BYTES)

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://image.example.test/api/web/llm/v2/images/edits"
        assert request.headers["authorization"] == "Bearer secret"
        assert request.headers["content-type"].startswith("multipart/form-data")
        body = request.read()
        assert b'name="image"; filename="reference.png"' in body
        assert PNG_BYTES in body
        assert b'name="prompt"' in body
        assert "图片里添加水印".encode("utf-8") in body
        assert b'name="size"' in body
        assert b"1024x1024" in body
        assert b"gpt-image-1" not in body
        return httpx.Response(
            200,
            json={"b64_json": base64.b64encode(JPEG_BYTES).decode("ascii")},
        )

    patch_async_client(monkeypatch, handler)
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        endpoint="https://image.example.test/api/web/llm/v2/images/gen",
        api_key="secret",
    )

    result = await tool.execute(
        prompt="图片里添加水印: 网宿科技",
        output_path="assets/generated/edited.jpg",
        size="1024x1024",
        image_mode="image_to_image",
        reference_images=["reference.png"],
    )

    assert result.success, result.error
    assert (tmp_path / "assets/generated/edited.jpg").read_bytes() == JPEG_BYTES
    assert result.raw_output
    assert result.raw_output["image_mode"] == "image_to_image"
    assert result.raw_output["reference_images"] == ["reference.png"]


@pytest.mark.asyncio
async def test_generate_image_edit_logs_full_multipart_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records: list[dict] = []
    reference = tmp_path / "reference.png"
    reference.write_bytes(PNG_BYTES)
    prompt = "把参考图改成深色版本，保留构图和主体。" + (" 背景降低亮度但保留细节。" * 50)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"b64_json": base64.b64encode(JPEG_BYTES).decode("ascii")},
        )

    patch_async_client(monkeypatch, handler)
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        endpoint="https://image.example.test/api/web/llm/v2/images/gen",
        api_key="secret",
    )

    token = set_llm_debug_sink(records.append)
    try:
        result = await tool.execute(
            prompt=prompt,
            output_path="assets/generated/edited.jpg",
            size="1366x768",
            image_mode="image_to_image",
            reference_images=["reference.png"],
        )
    finally:
        reset_llm_debug_sink(token)

    assert result.success
    request_record = next(record for record in records if record["event"] == "image_generation/request")
    assert request_record["mode"] == "image_to_image"
    assert request_record["endpoint"] == "https://image.example.test/api/web/llm/v2/images/edits"
    assert request_record["configured_model"] == "gpt-image-1"
    assert "multipart/form-data" in request_record["headers"]["content-type"]
    assert request_record["payload"]["multipart_fields"] == {
        "prompt": prompt,
        "size": "1376x768",
    }
    assert "model" not in request_record["payload"]["multipart_fields"]
    assert request_record["payload"]["files"] == [
        {
            "field": "image",
            "filename": "reference.png",
            "path": "reference.png",
            "mime_type": "image/png",
            "size_bytes": len(PNG_BYTES),
            "sha256": hashlib.sha256(PNG_BYTES).hexdigest(),
            "content": "<binary omitted>",
        }
    ]
    serialized = json.dumps(request_record, ensure_ascii=False)
    assert "secret" not in serialized
    assert str(PNG_BYTES) not in serialized


@pytest.mark.asyncio
async def test_generate_image_error_log_keeps_full_response_body(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    records: list[dict] = []
    reference = tmp_path / "reference.png"
    reference.write_bytes(PNG_BYTES)
    error_body = {
        "error": {
            "message": "/images/edits: Invalid model name passed in model=openai/gpt-image-1-full-tail"
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json=error_body)

    patch_async_client(monkeypatch, handler)
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        endpoint="https://image.example.test/api/web/llm/v2/images/gen",
        api_key="secret",
    )

    token = set_llm_debug_sink(records.append)
    try:
        result = await tool.execute(
            prompt="深色版本",
            output_path="assets/generated/edited.jpg",
            image_mode="image_to_image",
            reference_images=["reference.png"],
        )
    finally:
        reset_llm_debug_sink(token)

    assert not result.success
    error_record = next(record for record in records if record["event"] == "image_generation/error_meta")
    assert error_record["status_code"] == 400
    assert "openai/gpt-image-1-full-tail" in error_record["response_body"]
    assert "secret" not in json.dumps(error_record, ensure_ascii=False)


@pytest.mark.asyncio
async def test_generate_image_edit_upscales_too_small_explicit_size_for_openai_style_endpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reference = tmp_path / "reference.png"
    reference.write_bytes(PNG_BYTES)

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.read()
        assert b'name="size"' in body
        assert b"1536x864" in body
        return httpx.Response(
            200,
            json={"b64_json": base64.b64encode(JPEG_BYTES).decode("ascii")},
        )

    patch_async_client(monkeypatch, handler)
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        endpoint="https://image.example.test/api/web/llm/v2/images/gen",
    )

    result = await tool.execute(
        prompt="给图右下角加一个角标",
        output_path="assets/generated/edit-safe.jpg",
        size="1024x576",
        image_mode="image_to_image",
        reference_images=["reference.png"],
    )

    assert result.success, result.error
    assert result.raw_output
    assert result.raw_output["size"] == "1536x864"
    assert result.raw_output["width"] == 1536
    assert result.raw_output["height"] == 864


@pytest.mark.asyncio
async def test_generate_image_edit_requires_reference_image(tmp_path: Path) -> None:
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        endpoint="https://image.example.test/api/web/llm/v2/images/gen",
    )

    result = await tool.execute(
        prompt="edit image",
        output_path="assets/generated/edit.png",
        image_mode="image_to_image",
    )

    assert not result.success
    assert "requires at least one reference image" in (result.error or "")


@pytest.mark.asyncio
async def test_generate_image_edit_rejects_reference_outside_workspace(tmp_path: Path) -> None:
    outside = tmp_path.parent / "outside-reference.png"
    outside.write_bytes(PNG_BYTES)
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        endpoint="https://image.example.test/api/web/llm/v2/images/gen",
    )

    result = await tool.execute(
        prompt="edit image",
        output_path="assets/generated/edit.png",
        reference_images=[str(outside)],
    )

    assert not result.success
    assert "outside the workspace" in (result.error or "")


@pytest.mark.asyncio
async def test_generate_image_rejects_output_outside_workspace(tmp_path: Path) -> None:
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        endpoint="https://image.example.test/v1/images/generations",
    )

    result = await tool.execute(prompt="bad path", output_path="../outside.png")

    assert not result.success
    assert "outside the workspace" in (result.error or "")


def test_add_workspace_tools_registers_generate_image(tmp_path: Path) -> None:
    tools = []

    class Config:
        tools = ToolsConfig(enable_bash=False, enable_file_tools=False, enable_todo=False, enable_sub_agent=False)
        image_generation = ImageGenerationConfig(
            endpoint="https://image.example.test/v1/images/generations"
        )

    add_workspace_tools(tools, Config(), tmp_path, allow_full_access=False, output=lambda *_: None)

    assert any(tool.name == "generate_image" for tool in tools)


def test_add_workspace_tools_skips_generate_image_without_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BOX_AGENT_IMAGE_GENERATION_ENDPOINT", raising=False)
    monkeypatch.delenv("BOX_AGENT_IMAGE_GEN_ENDPOINT", raising=False)
    tools = []

    class Config:
        tools = ToolsConfig(enable_bash=False, enable_file_tools=False, enable_todo=False, enable_sub_agent=False)
        image_generation = ImageGenerationConfig()  # endpoint unset

    add_workspace_tools(tools, Config(), tmp_path, allow_full_access=False, output=lambda *_: None)

    assert not any(tool.name == "generate_image" for tool in tools)


def test_image_generation_service_is_box_agent_configured_for_cli_and_acp() -> None:
    class Config:
        image_generation = ImageGenerationConfig(
            endpoint="https://image.example.test/api/web/llm/v2/images/gen"
        )

    assert image_generation_service_configured(Config(), {}) is True
    prompt = build_image_generation_prompt(Config(), {})
    assert "当前生图服务：已配置" in prompt
    assert "不由宿主 `env_context` 控制" in prompt
    assert "以 `generate_image` 工具说明及返回为准" in prompt
    # When-to-use, edit modes and fallback limits live once, in the tool description.
    assert "优先调用 `generate_image`" not in prompt
    description = GenerateImageTool().description
    assert "configured default service" in description
    assert "unless the user explicitly selects another" in description
    assert "including follow-up edits" in description
    assert "prefer this tool over HTML/CSS, SVG, PIL" in description
    for use_case in ("illustrations", "posters", "covers", "bitmap infographics"):
        assert use_case in description
    assert "image-to-image with reference_images" in description
    assert "HTML/PPTX" in description
    assert "If unavailable" in description
    assert "user forbids fallback and generation fails, report blocked" in description
    assert "never claim a missing image exists" in description
    assert "call this tool directly" in description
    assert "runtime handles billing" in description
    assert "Do not ask again" in description
    assert "explicit request to continue" in description


def test_image_generation_service_accepts_cli_environment_override() -> None:
    class Config:
        image_generation = ImageGenerationConfig()

    env = {
        "BOX_AGENT_IMAGE_GENERATION_ENDPOINT": (
            "https://image.example.test/api/web/llm/v2/images/gen"
        )
    }
    assert image_generation_service_configured(Config(), env) is True
    assert "已配置" in build_image_generation_prompt(Config(), env)


def test_image_generation_prompt_reports_unconfigured_service() -> None:
    class Config:
        image_generation = ImageGenerationConfig()

    assert image_generation_service_configured(Config(), {}) is False
    prompt = build_image_generation_prompt(Config(), {})
    assert "未配置" in prompt
    assert "不得假装已生成图片" in prompt


def test_add_workspace_tools_passes_image_generation_config(tmp_path: Path) -> None:
    tools = []

    class LLM:
        auth_file = str(tmp_path / "auth.json")

    class Config:
        llm = LLM()
        tools = ToolsConfig(enable_bash=False, enable_file_tools=False, enable_todo=False, enable_sub_agent=False)
        image_generation = ImageGenerationConfig(
            endpoint="https://image.example.test/v1/images/generations",
            api_key="image-token",
            model="chatgpt-image-latest",
            timeout=45.0,
        )

    add_workspace_tools(tools, Config(), tmp_path, allow_full_access=False, output=lambda *_: None)

    tool = next(tool for tool in tools if tool.name == "generate_image")
    assert isinstance(tool, GenerateImageTool)
    assert tool.endpoint == "https://image.example.test/v1/images/generations"
    assert tool.api_key == "image-token"
    assert tool.model == "chatgpt-image-latest"
    assert tool.auth_file == str(tmp_path / "auth.json")
    assert tool.timeout == 45.0


@pytest.mark.parametrize(
    ("default_image", "image_endpoint", "llm_endpoint", "expected"),
    [
        (
            True,
            "https://code-test.xiaohuanxiong.com/api/web/llm/v2/images/gen",
            "https://xiaohuanxiong.com/api/web/llm/v2",
            "https://xiaohuanxiong.com/api/web/llm/v2/images/gen",
        ),
        (
            True,
            "https://xiaohuanxiong.com/api/web/llm/v2/images/gen",
            "https://code-test.xiaohuanxiong.com/api/web/llm/v2",
            "https://code-test.xiaohuanxiong.com/api/web/llm/v2/images/gen",
        ),
        (
            False,
            "https://code-test.xiaohuanxiong.com/api/web/llm/v2/images/gen",
            "https://xiaohuanxiong.com/api/web/llm/v2",
            "https://code-test.xiaohuanxiong.com/api/web/llm/v2/images/gen",
        ),
        (
            True,
            "https://images.example.test/v1/images/generations",
            "https://xiaohuanxiong.com/api/web/llm/v2",
            "https://images.example.test/v1/images/generations",
        ),
    ],
)
def test_workspace_image_endpoint_follows_hosted_session_only_for_default_preset(
    tmp_path: Path,
    default_image: bool,
    image_endpoint: str,
    llm_endpoint: str,
    expected: str,
) -> None:
    class ToolConfig:
        tools = ToolsConfig(enable_bash=False, enable_file_tools=False, enable_todo=False, enable_sub_agent=False)
        image_generation = ImageGenerationConfig(endpoint=image_endpoint)
        officev3 = Officev3Config(use_default_image_generation_preset=default_image)

    class SessionLlm:
        api_base = llm_endpoint

    tools = []
    add_workspace_tools(
        tools, ToolConfig(), tmp_path, llm=SessionLlm(), output=lambda *_: None,
    )

    tool = next(tool for tool in tools if tool.name == "generate_image")
    assert tool.endpoint == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("base", [
    "https://tenant.example",
    "https://tenant.example:8443/office",
])
async def test_private_managed_image_requests_use_host_configured_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, base: str,
) -> None:
    monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", "true")
    monkeypatch.setenv("RACCOON_PRIVATE_OFFICE_URL", base)
    requests = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append((str(request.url), await request.aread()))
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(PNG_BYTES).decode()}]})

    patch_async_client(monkeypatch, handler)

    class ToolConfig:
        tools = ToolsConfig(enable_bash=False, enable_file_tools=False, enable_todo=False, enable_sub_agent=False)
        image_generation = ImageGenerationConfig(
            endpoint=f"{base}/api/web/llm/v2/images/gen",
            api_key="synthetic-key",
        )
        officev3 = Officev3Config(use_default_image_generation_preset=True)

    class SessionLlm:
        api_base = f"{base}/api/web/llm/v2"

    tools = []
    add_workspace_tools(tools, ToolConfig(), tmp_path, llm=SessionLlm(), output=lambda *_: None)
    tool = next(tool for tool in tools if tool.name == "generate_image")
    reference = tmp_path / "reference.png"
    reference.write_bytes(PNG_BYTES)
    await tool._request_image(prompt="sample prompt", size="1024x1024", style=None, negative_prompt=None)
    await tool._request_image_edit(
        prompt="sample edit", size="1024x1024", style=None, negative_prompt=None,
        reference_paths=[reference],
    )
    assert [url for url, _ in requests] == [
        f"{base}/api/web/llm/v2/images/gen",
        f"{base}/api/web/llm/v2/images/edits",
    ]
    assert b"sample prompt" in requests[0][1]
    assert b"sample edit" in requests[1][1]
    assert PNG_BYTES in requests[1][1]


@pytest.mark.parametrize("endpoint,llm_base,private_base", [
    ("https://code-test.xiaohuanxiong.com/api/web/llm/v2/images/gen", "https://other.example/api/web/llm/v2", "https://tenant.example/office"),
    ("https://code-test.xiaohuanxiong.com/api/web/llm/v2/images/gen", "https://tenant.example/office/api/web/llm/v2", "https://tenant.example/office"),
    ("https://other.example/custom", "https://tenant.example/office/api/web/llm/v2", "https://tenant.example/office"),
    ("https://tenant.example/office/images/gen", "https://tenant.example/office/images/gen", "https://tenant.example/office/images/gen"),
])
@pytest.mark.parametrize("endpoint_in_config", [True, False])
def test_private_managed_image_untrusted_or_unknown_endpoint_is_not_registered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, endpoint: str, llm_base: str, private_base: str,
    endpoint_in_config: bool,
) -> None:
    monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", "true")
    monkeypatch.setenv("RACCOON_PRIVATE_OFFICE_URL", private_base)
    monkeypatch.setenv("BOX_AGENT_IMAGE_GENERATION_ENDPOINT", endpoint)

    class ToolConfig:
        tools = ToolsConfig(enable_bash=False, enable_file_tools=False, enable_todo=False, enable_sub_agent=False)
        image_generation = ImageGenerationConfig(endpoint=endpoint if endpoint_in_config else "")
        officev3 = Officev3Config(use_default_image_generation_preset=True)

    class SessionLlm:
        api_base = llm_base

    tools = []
    add_workspace_tools(tools, ToolConfig(), tmp_path, llm=SessionLlm(), output=lambda *_: None)
    assert all(tool.name != "generate_image" for tool in tools)


def test_private_explicit_custom_image_service_remains_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", "true")
    monkeypatch.setenv("RACCOON_PRIVATE_OFFICE_URL", "https://tenant.example/office")

    class ToolConfig:
        tools = ToolsConfig(enable_bash=False, enable_file_tools=False, enable_todo=False, enable_sub_agent=False)
        image_generation = ImageGenerationConfig(endpoint="https://custom.example/v1/images/generations")
        officev3 = Officev3Config(use_default_image_generation_preset=False)

    class SessionLlm:
        api_base = "https://tenant.example/office/api/web/llm/v2"

    tools = []
    add_workspace_tools(tools, ToolConfig(), tmp_path, llm=SessionLlm(), output=lambda *_: None)
    tool = next(tool for tool in tools if tool.name == "generate_image")
    assert tool.endpoint == "https://custom.example/v1/images/generations"


def test_default_image_endpoint_is_pinned_for_each_session(tmp_path: Path) -> None:
    class ToolConfig:
        tools = ToolsConfig(enable_bash=False, enable_file_tools=False, enable_todo=False, enable_sub_agent=False)
        image_generation = ImageGenerationConfig(
            endpoint="https://code-test.xiaohuanxiong.com/api/web/llm/v2/images/gen"
        )
        officev3 = Officev3Config(use_default_image_generation_preset=True)

    class SessionLlm:
        def __init__(self, api_base: str) -> None:
            self.api_base = api_base

    first_tools = []
    second_tools = []
    add_workspace_tools(
        first_tools, ToolConfig(), tmp_path,
        llm=SessionLlm("https://xiaohuanxiong.com/api/web/llm/v2"),
        output=lambda *_: None,
    )
    add_workspace_tools(
        second_tools, ToolConfig(), tmp_path,
        llm=SessionLlm("https://code-test.xiaohuanxiong.com/api/web/llm/v2"),
        output=lambda *_: None,
    )

    first = next(tool for tool in first_tools if tool.name == "generate_image")
    second = next(tool for tool in second_tools if tool.name == "generate_image")
    assert first.endpoint == "https://xiaohuanxiong.com/api/web/llm/v2/images/gen"
    assert second.endpoint == "https://code-test.xiaohuanxiong.com/api/web/llm/v2/images/gen"


def test_officev3_default_image_preset_flag_is_loaded_from_config(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        "api_base: https://xiaohuanxiong.com/api/web/llm/v2\n"
        "provider: openai\n"
        "model: raccoon-test\n"
        "officev3:\n"
        "  llm:\n"
        "    use_default_image_generation_preset: true\n",
        encoding="utf-8",
    )

    assert Config.from_yaml(config_path).officev3.use_default_image_generation_preset is True


@pytest.mark.asyncio
async def test_workspace_tools_share_stable_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"data": [{"b64_json": base64.b64encode(PNG_BYTES).decode("ascii")}]},
        )

    patch_async_client(monkeypatch, handler)
    workspace = tmp_path / "session-a"
    workspace.mkdir()
    (workspace / "source.txt").write_text("uploaded", encoding="utf-8")
    tools = []

    class Config:
        tools = ToolsConfig(
            enable_bash=True,
            enable_file_tools=True,
            enable_todo=False,
            enable_sub_agent=False,
        )
        image_generation = ImageGenerationConfig(
            endpoint="https://image.example.test/v1/images/generations",
        )

    scratch = add_workspace_tools(
        tools,
        Config(),
        workspace,
        allow_full_access=False,
        output=lambda *_: None,
    )
    by_name = {tool.name: tool for tool in tools}

    write_result = await by_name["write_file"].execute(
        path="assets/generated/manifest.json",
        content=json.dumps(
            {
                "mode": "creative_image_mode",
                "image_plan": [
                    {
                        "slide": 1,
                        "decision": "generate",
                        "status": "generated",
                        "output_path": "assets/generated/hero.png",
                    }
                ],
            }
        ),
    )
    image_result = await by_name["generate_image"].execute(
        prompt="hero",
        output_path="assets/generated/hero.png",
    )
    read_result = await by_name["read_file"].execute(path="source.txt")
    nested_write_result = await by_name["write_file"].execute(
        path="nested/result.txt",
        content="nested",
    )

    assert write_result.success
    assert image_result.success
    assert read_result.success
    assert nested_write_result.success
    assert "uploaded" in read_result.content
    assert (workspace / "assets/generated/manifest.json").is_file()
    assert (workspace / "assets/generated/hero.png").is_file()
    assert (workspace / "nested/result.txt").read_text(encoding="utf-8") == "nested"
    assert by_name["bash"].workspace_dir == str(workspace)
    assert by_name["bash"].scope_root_dir == str(workspace)
    assert "BOX_AGENT_OUTPUT_DIR" not in by_name["bash"]._subprocess_env
    assert scratch.path.parent == Path.home() / ".box-agent" / "scratch"
    assert not scratch.path.parent.exists()

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is required for the PPT image-manifest validator")
    validator = (
        Path(__file__).parents[1]
        / "box_agent/skills/document-skills/pptx/scripts/validate_image_manifest.js"
    )
    completed = subprocess.run(
        [
            node,
            str(validator),
            "assets/generated/manifest.json",
            "--mode",
            "creative_image_mode",
            "--min-generated",
            "1",
            "--report",
            "qa/image_manifest.json",
        ],
        cwd=workspace,
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr


def test_workspace_tools_do_not_create_implicit_output_root(tmp_path: Path) -> None:
    tools = []

    class Config:
        tools = ToolsConfig(
            enable_bash=True,
            enable_file_tools=True,
            enable_todo=False,
            enable_sub_agent=False,
        )
        image_generation = ImageGenerationConfig(
            endpoint="https://image.example.test/v1/images/generations"
        )

    add_workspace_tools(
        tools,
        Config(),
        tmp_path,
        allow_full_access=False,
        output=lambda *_: None,
    )
    by_name = {tool.name: tool for tool in tools}

    assert by_name["bash"].workspace_dir == str(tmp_path)
    assert by_name["write_file"].relative_root_dir == tmp_path
    assert by_name["generate_image"].output_dir == tmp_path
    assert not (tmp_path / "output").exists()


def _real_png(size=(256, 256), color=(40, 40, 40)) -> bytes:
    import io as _io

    from PIL import Image as _Image

    buf = _io.BytesIO()
    _Image.new("RGB", size, color).save(buf, "PNG")
    return buf.getvalue()


def _b64_handler(payload_bytes: bytes):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"data": [{"b64_json": base64.b64encode(payload_bytes).decode("ascii")}]},
        )

    return handler


@pytest.mark.asyncio
@pytest.mark.parametrize("alpha", [255, 128, 0])
async def test_image_receipt_reports_real_transparency_not_just_rgba(tmp_path, monkeypatch, alpha):
    import io

    from PIL import Image

    image = Image.new("RGBA", (48, 48), "white")
    image.paste("silver", (0, 0, 24, 24))
    image.paste("silver", (24, 24, 48, 48))
    image.putpixel((25, 22), (255, 255, 255, alpha))
    source = io.BytesIO()
    image.save(source, "PNG")
    patch_async_client(monkeypatch, _b64_handler(source.getvalue()))
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path), endpoint="https://image.example.test/v1/images/generations",
    )

    result = await tool.execute(prompt="transparent background", output_path="layer.png")

    assert result.success, result.error
    expected = alpha < 255
    assert result.raw_output["has_transparency"] is expected
    assert json.loads(result.model_context)["has_transparency"] is expected
    assert f"has_transparency: {json.dumps(expected)}" in result.content


@pytest.mark.asyncio
async def test_generate_image_watermarks_by_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _real_png()
    patch_async_client(monkeypatch, _b64_handler(source))
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        endpoint="https://image.example.test/v1/images/generations",
        api_key="secret",
    )

    result = await tool.execute(prompt="hero", output_path="assets/generated/hero.png")

    assert result.success, result.error
    saved = (tmp_path / "assets/generated/hero.png").read_bytes()
    assert saved != source  # watermark changed the bytes
    assert result.raw_output["watermark"]["applied"] is True
    assert "watermark: applied" in result.content


@pytest.mark.asyncio
async def test_published_image_cannot_disable_ai_label(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _real_png()
    patch_async_client(monkeypatch, _b64_handler(source))
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        endpoint="https://image.example.test/v1/images/generations",
        api_key="secret",
    )

    result = await tool.execute(
        prompt="hero",
        output_path="assets/generated/plain.png",
        watermark=False,
    )

    assert result.success, result.error
    saved = (tmp_path / "assets/generated/plain.png").read_bytes()
    assert saved != source
    assert result.raw_output["watermark"]["applied"] is True
    assert result.raw_output["aigc_metadata_applied"] is True


@pytest.mark.asyncio
async def test_generate_image_custom_watermark_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _real_png()
    patch_async_client(monkeypatch, _b64_handler(source))
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        endpoint="https://image.example.test/v1/images/generations",
        api_key="secret",
    )

    result = await tool.execute(
        prompt="hero",
        output_path="assets/generated/branded.png",
        watermark_text="网宿科技",
    )

    assert result.success, result.error
    saved = (tmp_path / "assets/generated/branded.png").read_bytes()
    assert saved != source
    assert result.raw_output["watermark"]["applied"] is True


@pytest.mark.asyncio
async def test_generate_image_edit_path_is_also_watermarked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _real_png()
    (tmp_path / "reference.png").write_bytes(_real_png(color=(10, 10, 10)))
    patch_async_client(monkeypatch, _b64_handler(source))
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        endpoint="https://image.example.test/api/web/llm/v2/images/gen",
        api_key="secret",
    )

    result = await tool.execute(
        prompt="restyle",
        output_path="assets/generated/edited.png",
        image_mode="image_to_image",
        reference_images=["reference.png"],
    )

    assert result.success, result.error
    saved = (tmp_path / "assets/generated/edited.png").read_bytes()
    assert saved != source
    assert result.raw_output["image_mode"] == "image_to_image"
    assert result.raw_output["watermark"]["applied"] is True


@pytest.mark.asyncio
async def test_generate_image_svg_response_skips_watermark(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    svg_bytes = b"<svg xmlns='http://www.w3.org/2000/svg'><rect/></svg>"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=svg_bytes,
            headers={"content-type": "image/svg+xml"},
        )

    patch_async_client(monkeypatch, handler)
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        endpoint="https://image.example.test/v1/images/generations",
        api_key="secret",
    )

    result = await tool.execute(prompt="logo", output_path="assets/generated/logo.svg")

    assert result.success, result.error
    saved = (tmp_path / "assets/generated/logo.svg").read_bytes()
    assert saved == svg_bytes  # vector untouched
    assert result.raw_output["watermark"]["applied"] is False
    assert result.raw_output["has_transparency"] is None
    assert json.loads(result.model_context)["has_transparency"] is None
    assert "has_transparency: unknown" in result.content


@pytest.mark.asyncio
@pytest.mark.parametrize("publish_artifact", [True, False])
async def test_intermediate_image_is_skipped_until_primary_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, publish_artifact: bool
) -> None:
    from box_agent.core import _detect_tool_artifacts, _snapshot_workspace_signatures

    patch_async_client(
        monkeypatch,
        lambda request: httpx.Response(
            200, json={"data": [{"b64_json": base64.b64encode(PNG_BYTES).decode("ascii")}]}
        ),
    )
    before = _snapshot_workspace_signatures(str(tmp_path))
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        endpoint="https://image.example.test/v1/images/generations",
    )
    result = await tool.execute(
        prompt="slide illustration", output_path="assets/generated/hero.png",
        watermark=False, publish_artifact=publish_artifact,
    )
    assert result.success
    target = tmp_path / "assets/generated/hero.png"
    assert target.read_bytes() == PNG_BYTES
    assert json.loads(result.model_context)["absolute_path"] == str(target)
    assert result.raw_output["type"] == ("artifact" if publish_artifact else "intermediate_asset")
    # An unrelated file remains inspectable, but is not a declared deliverable.
    other = tmp_path / "deck.html"
    other.write_text("<html></html>")
    events = _detect_tool_artifacts(
        "image-call", "generate_image",
        result.content + "\n[deck.html]\n[assets/generated/hero.png]",
        result.raw_output, before, _snapshot_workspace_signatures(str(tmp_path)),
        str(tmp_path),
    )
    artifact_paths = {event.abs_path for event in events}
    assert str(other) in artifact_paths
    if publish_artifact:
        assert str(target) in artifact_paths
    else:
        assert str(target) not in artifact_paths

    # A later shell call renames the image without moving its sidecar.
    before_rename = _snapshot_workspace_signatures(str(tmp_path))
    renamed = target.with_name("slide-02-image.png")
    target.rename(renamed)
    events = _detect_tool_artifacts(
        "rename-call", "bash", "[assets/generated/slide-02-image.png]", None,
        before_rename, _snapshot_workspace_signatures(str(tmp_path)), str(tmp_path),
    )
    assert (str(renamed) in {event.abs_path for event in events}) == publish_artifact


def test_image_tool_preserves_standalone_publication_contract(tmp_path: Path) -> None:
    tool = GenerateImageTool(workspace_dir=str(tmp_path))
    description = tool.parameters["properties"]["publish_artifact"]["description"]
    assert "standalone user deliverable" in description


@pytest.mark.asyncio
@pytest.mark.parametrize("scoped,publish,expected", [
    (True, None, "intermediate_asset"), (True, False, "intermediate_asset"),
    (True, True, "artifact"), (False, None, "artifact"),
])
async def test_image_publication_defaults_to_workspace_contract(tmp_path, monkeypatch, scoped, publish, expected):
    patch_async_client(monkeypatch, lambda request: httpx.Response(
        200, json={"data": [{"b64_json": base64.b64encode(PNG_BYTES).decode("ascii")}]}))
    if scoped:
        (tmp_path / ".artifact-delivery.json").write_text('{"schema_version":1,"default":"intermediate"}')
    tool = GenerateImageTool(workspace_dir=str(tmp_path), endpoint="https://image.example.test/v1/images/generations")
    kwargs = {} if publish is None else {"publish_artifact": publish}
    result = await tool.execute(prompt="illustration", output_path="assets/hero.png", watermark=False, **kwargs)
    assert result.success, result.error
    assert result.raw_output["type"] == expected
    assert (tmp_path / "assets/hero.png").read_bytes() == PNG_BYTES


@pytest.mark.asyncio
async def test_intermediate_image_failure_does_not_publish_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    patch_async_client(monkeypatch, lambda request: httpx.Response(500, text="failed"))
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path), endpoint="https://image.example.test/v1/images/generations",
    )
    result = await tool.execute(prompt="slide", output_path="hero.png", publish_artifact=False)
    assert not result.success
    assert not result.raw_output
    assert not (tmp_path / "hero.png").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", [False, True])
@pytest.mark.parametrize("scenario", [
    "expired", "near_expiry", "401", "200003", "200003_string", "rejected_twice",
    "refresh_401", "refresh_503", "missing_refresh", "missing_login",
    "explicit_key", "custom_host", "environment", "environment_ip", "isolated_ip",
    "server_error", "download_401",
])
async def test_image_requests_handle_hosted_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edit: bool, scenario: str,
) -> None:
    def jwt(expiry: int) -> str:
        payload = base64.urlsafe_b64encode(json.dumps({"exp": expiry}).encode()).decode().rstrip("=")
        return f"header.{payload}.signature"

    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", "false")
    now = int(time.time())
    old_token = jwt(now - 60 if scenario == "expired" else now + 60 if scenario == "near_expiry" else now + 3600)
    new_token = jwt(now + 7200)
    state = {"access_token": old_token, "refresh_token": "refresh-secret", "office_identity": "team-one"}
    if scenario == "missing_refresh":
        state.pop("refresh_token")
    if scenario in {"missing_login", "environment", "environment_ip", "isolated_ip"}:
        state = {}
    if scenario in {"environment", "environment_ip"}:
        monkeypatch.delenv("BOX_AGENT_HOME")
    if scenario in {"environment", "environment_ip", "isolated_ip"}:
        monkeypatch.setenv("BOX_AGENT_AUTH_TOKEN", "environment-token")
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(json.dumps(state))
    calls: list[str] = []
    bodies: list[bytes] = []
    authorizations: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/web/auth/v1/refresh":
            calls.append("refresh")
            assert json.loads(request.content) == {"refresh_token": "refresh-secret"}
            if scenario in {"refresh_401", "refresh_503"}:
                return httpx.Response(401 if scenario == "refresh_401" else 503)
            return httpx.Response(200, json={"data": {"access_token": new_token}})
        if request.url.path == "/result.png":
            calls.append("download")
            return httpx.Response(401)
        calls.append("image")
        expected_org = None if scenario == "explicit_key" else state.get("office_identity")
        assert request.headers.get("X-Org-Code") == expected_org
        assert request.headers["X-RACCOON-Session-ID"] == "billing-session"
        assert request.headers["X-RACCOON-Turn-ID"] == "billing-turn"
        assert dict(request.headers.raw)[b"X-RACCOON-Title"] == "生成测试图片".encode("utf-8")
        assert request.url.path.endswith("/images/edits" if edit else "/images/generations")
        bodies.append(request.content)
        authorizations.append(request.headers.get("Authorization", ""))
        if scenario == "download_401":
            return httpx.Response(200, json={"url": "https://cdn.example.test/result.png"})
        if scenario == "server_error":
            return httpx.Response(500)
        if scenario not in {"expired", "near_expiry"} and (len(bodies) == 1 or scenario == "rejected_twice"):
            if scenario.startswith("200003"):
                return httpx.Response(200, json={"code": "200003" if scenario.endswith("string") else 200003})
            return httpx.Response(401)
        return httpx.Response(200, content=PNG_BYTES, headers={"Content-Type": "image/png"})

    patch_async_client(monkeypatch, handler)
    origin = {
        "custom_host": "https://image.example.test",
        "environment_ip": "http://10.158.136.99:9000",
        "isolated_ip": "http://10.158.136.99:9000",
    }.get(scenario, "https://image.xiaohuanxiong.com")
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path), allow_full_access=False,
        endpoint=f"{origin}/v1/images/generations",
        auth_file=str(auth_file), api_key="dedicated-key" if scenario == "explicit_key" else "",
    )
    (tmp_path / "reference.png").write_bytes(PNG_BYTES)
    with scoped_request_context(
        session_id="billing-session", turn_id="billing-turn", title="生成测试图片",
    ):
        result = await tool.execute(
            prompt="draw a tree", output_path="result.png", watermark=False,
            reference_images=["reference.png"] if edit else None,
            image_mode="image_to_image" if edit else "text_to_image",
        )
    success = scenario in {"expired", "near_expiry", "401", "200003", "200003_string"}
    assert result.success == success, result.error
    if scenario in {"expired", "near_expiry"}:
        assert calls == ["refresh", "image"]
        assert authorizations == [f"Bearer {new_token}"]
    elif scenario in {"401", "200003", "200003_string", "rejected_twice"}:
        assert calls == ["image", "refresh", "image"]
        assert authorizations == [f"Bearer {old_token}", f"Bearer {new_token}"]
        assert bodies[0] == bodies[1]
        if edit:
            assert PNG_BYTES in bodies[1]
    elif scenario in {"refresh_401", "refresh_503"}:
        assert calls == ["image", "refresh"]
    elif scenario == "missing_login":
        assert calls == []
        assert "未登录" in result.error
    elif scenario == "download_401":
        assert calls == ["image", "download"]
    else:
        assert calls == ["image"]
    if scenario in {"rejected_twice", "refresh_401", "missing_refresh"}:
        assert "重新登录" in result.error
    if scenario == "explicit_key":
        assert authorizations == ["Bearer dedicated-key"]
    if scenario in {"custom_host", "isolated_ip"}:
        assert authorizations == [""]
    if scenario in {"environment", "environment_ip"}:
        assert authorizations == ["Bearer environment-token"]
    assert (tmp_path / "result.png").exists() == success


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", [False, True])
@pytest.mark.parametrize("phase", ["before_first_post", "before_retry"])
async def test_cancel_during_auth_refresh_prevents_next_image_post(tmp_path, monkeypatch, edit, phase):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", "false")
    expiry = int(time.time()) + (10 if phase == "before_first_post" else 3600)
    claims = base64.urlsafe_b64encode(json.dumps({"exp": expiry}).encode()).decode().rstrip("=")
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(json.dumps({
        "access_token": f"header.{claims}.signature", "refresh_token": "refresh", "office_identity": "team",
    }))
    refresh_started = asyncio.Event()
    release_refresh = asyncio.Event()
    cancelled = asyncio.Event()
    image_posts = []

    async def handler(request):
        if request.url.path.endswith("/auth/v1/refresh"):
            refresh_started.set()
            await release_refresh.wait()
            new_claims = base64.urlsafe_b64encode(
                json.dumps({"exp": int(time.time()) + 7200}).encode(),
            ).decode().rstrip("=")
            return httpx.Response(200, json={"data": {"access_token": f"header.{new_claims}.signature"}})
        image_posts.append(request)
        return httpx.Response(401)

    async def approve(_capability):
        return True

    patch_async_client(monkeypatch, handler)
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path), endpoint="https://image.xiaohuanxiong.com/v1/images/generations",
        auth_file=str(auth_file), api_key="",
    )
    reference = tmp_path / "ref.png"
    reference.write_bytes(PNG_BYTES)
    billing = confirmation.set(approve)
    try:
        with bind_tool_cancellation(cancelled.is_set):
            task = asyncio.create_task(tool.execute(
                prompt="draw", output_path="result.png",
                reference_images=[str(reference)] if edit else None,
            ))
            try:
                await asyncio.wait_for(refresh_started.wait(), 2)
                cancelled.set()
                release_refresh.set()
                result = await asyncio.wait_for(task, 2)
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    finally:
        confirmation.reset(billing)
    assert not result.success
    assert "cancelled" in result.error
    assert len(image_posts) == (0 if phase == "before_first_post" else 1)
    assert not (tmp_path / "result.png").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("intermediate", [True, False])
async def test_saved_image_labels_dimensions_and_digest(tmp_path, monkeypatch, intermediate):
    import io
    from PIL import Image
    source = _real_png()
    patch_async_client(monkeypatch, _b64_handler(source))
    tool = GenerateImageTool(workspace_dir=str(tmp_path), endpoint="https://image.example.test/v1/images/generations")
    result = await tool.execute(prompt="hero", output_path="result.png", watermark=False,
                                publish_artifact=not intermediate)
    assert result.success, result.error
    saved = (tmp_path / "result.png").read_bytes()
    image = Image.open(io.BytesIO(saved))
    original = Image.open(io.BytesIO(source))
    assert json.loads(image.info["AIGC"])["Label"] == "1"
    assert result.raw_output["aigc_metadata_applied"]
    assert result.raw_output["width"] == image.width
    assert result.raw_output["height"] == image.height
    assert result.raw_output["size_bytes"] == len(saved)
    if intermediate:
        assert image.size == original.size
        assert image.convert("RGB").tobytes() == original.tobytes()
    else:
        assert image.height > original.height
    from box_agent.artifact_metadata import read_metadata
    metadata = read_metadata(tmp_path / "result.png", tmp_path)
    assert metadata["sha256"] == hashlib.sha256(saved).hexdigest()


@pytest.mark.asyncio
async def test_labeling_failure_does_not_publish_or_overwrite(tmp_path, monkeypatch):
    import io
    from PIL import Image, PngImagePlugin
    info = PngImagePlugin.PngInfo()
    info.add_itxt("XML:com.adobe.xmp", "<broken")
    data = io.BytesIO()
    Image.new("RGB", (100, 100)).save(data, "PNG", pnginfo=info)
    patch_async_client(monkeypatch, _b64_handler(data.getvalue()))
    tool = GenerateImageTool(workspace_dir=str(tmp_path), endpoint="https://image.example.test/v1/images/generations")
    for name in ("existing.png", "new.png"):
        target = tmp_path / name
        if name == "existing.png":
            target.write_bytes(_real_png())
        before = target.read_bytes() if target.exists() else None
        result = await tool.execute(prompt="hero", output_path=name)
        assert not result.success
        assert "required image labels" in result.error
        if before is None:
            assert not target.exists()
        else:
            assert target.read_bytes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", [False, True])
@pytest.mark.parametrize("status", [307, 308])
@pytest.mark.parametrize("location", ["/untrusted", "https://outside.example/untrusted"])
@pytest.mark.parametrize("explicit_key", [False, True])
async def test_private_image_requests_do_not_forward_redirects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    edit: bool, status: int, location: str, explicit_key: bool,
) -> None:
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", "true")
    monkeypatch.setenv("RACCOON_PRIVATE_OFFICE_URL", "https://tenant.example/office")
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(json.dumps({"access_token": "host-login-token"}))
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path.startswith("/office/"):
            expected = "dedicated-key" if explicit_key else "host-login-token"
            assert request.headers["authorization"] == f"Bearer {expected}"
            return httpx.Response(status, headers={"Location": location})
        return httpx.Response(200, content=PNG_BYTES, headers={"Content-Type": "image/png"})

    patch_async_client(monkeypatch, handler)
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path),
        endpoint="https://tenant.example/office/v1/images/generations",
        auth_file=str(auth_file), api_key="dedicated-key" if explicit_key else "",
    )
    reference = tmp_path / "reference.png"
    reference.write_bytes(PNG_BYTES)
    result = await tool.execute(
        prompt="private prompt", output_path="result.png", watermark=False,
        reference_images=["reference.png"] if edit else None,
        image_mode="image_to_image" if edit else "text_to_image",
    )
    assert not result.success
    assert len(calls) == 1  # 重定向目标不能收到令牌、提示词或参考图片。
    assert calls[0].url.path.endswith("/images/edits" if edit else "/images/generations")
    assert not (tmp_path / "result.png").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", [False, True])
@pytest.mark.parametrize("status", [307, 308])
@pytest.mark.parametrize("private_mode", [False, True])
async def test_non_private_image_services_keep_redirect_behavior(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    edit: bool, status: int, private_mode: bool,
) -> None:
    monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", "true" if private_mode else "false")
    monkeypatch.setenv("RACCOON_PRIVATE_OFFICE_URL", "https://tenant.example/office")
    origin = "https://custom.example" if private_mode else "https://image.xiaohuanxiong.com"
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.headers["authorization"] == "Bearer dedicated-key"
        if request.url.path != "/final":
            return httpx.Response(status, headers={"Location": "/final"})
        return httpx.Response(200, content=PNG_BYTES, headers={"Content-Type": "image/png"})

    patch_async_client(monkeypatch, handler)
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path), endpoint=f"{origin}/v1/images/generations",
        api_key="dedicated-key",
    )
    (tmp_path / "reference.png").write_bytes(PNG_BYTES)
    result = await tool.execute(
        prompt="draw", output_path="result.png", watermark=False,
        reference_images=["reference.png"] if edit else None,
        image_mode="image_to_image" if edit else "text_to_image",
    )
    assert result.success, result.error
    assert len(calls) == 2
    assert calls[0].content == calls[1].content


@pytest.mark.asyncio
async def test_private_image_edit_auth_uses_actual_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    endpoint = "https://tenant.example/office/images/generations"
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", "true")
    monkeypatch.setenv("RACCOON_PRIVATE_OFFICE_URL", endpoint)
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(json.dumps({"access_token": "host-login-token"}))
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert request.url.path == "/office/images/edits"
        assert "authorization" not in request.headers
        return httpx.Response(200, content=PNG_BYTES, headers={"Content-Type": "image/png"})

    patch_async_client(monkeypatch, handler)
    tool = GenerateImageTool(workspace_dir=str(tmp_path), endpoint=endpoint, auth_file=str(auth_file), api_key="")
    (tmp_path / "reference.png").write_bytes(PNG_BYTES)

    async def reject(_capability):
        pytest.fail("A custom edit endpoint does not request hosted billing")

    billing = confirmation.set(reject)
    try:
        assert tool.invocation_may_require_user_input({"image_mode": "image_to_image"}) is False
        result = await tool.execute(
            prompt="edit", reference_images=["reference.png"], image_mode="image_to_image",
            output_path="result.png", watermark=False,
        )
    finally:
        confirmation.reset(billing)
    assert result.success, result.error
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", [False, True])
async def test_private_image_service_accepts_successful_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edit: bool,
) -> None:
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path))
    monkeypatch.setenv("RACCOON_PRIVATE_DEPLOYMENT", "true")
    monkeypatch.setenv("RACCOON_PRIVATE_OFFICE_URL", "https://tenant.example/office")
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(json.dumps({"access_token": "host-login-token"}))

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/office/v1/images/{'edits' if edit else 'generations'}"
        assert request.headers["authorization"] == "Bearer host-login-token"
        return httpx.Response(200, content=PNG_BYTES, headers={"Content-Type": "image/png"})

    patch_async_client(monkeypatch, handler)
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path), endpoint="https://tenant.example/office/v1/images/generations",
        auth_file=str(auth_file),
    )
    (tmp_path / "reference.png").write_bytes(PNG_BYTES)
    result = await tool.execute(
        prompt="draw", output_path="result.png", watermark=False,
        reference_images=["reference.png"] if edit else None,
        image_mode="image_to_image" if edit else "text_to_image",
    )
    assert result.success, result.error
    assert (tmp_path / "result.png").read_bytes() == PNG_BYTES


@pytest.mark.asyncio
async def test_unconfigured_and_failed_image_results_forbid_switching_services(tmp_path, monkeypatch) -> None:
    # The system prompt no longer repeats "do not switch to Seko on failure";
    # every default-service failure result has to carry it.
    from unittest.mock import AsyncMock

    for name in ("BOX_AGENT_IMAGE_GENERATION_ENDPOINT", "BOX_AGENT_IMAGE_GEN_ENDPOINT"):
        monkeypatch.delenv(name, raising=False)
    unconfigured = await GenerateImageTool(workspace_dir=str(tmp_path), endpoint="").execute(
        prompt="draw", output_path="out.png")
    tool = GenerateImageTool(workspace_dir=str(tmp_path), endpoint="https://images.example/v1/images/generations",
                             api_key="custom")
    monkeypatch.setattr(tool, "_request_image", AsyncMock(side_effect=RuntimeError("upstream 500")))
    failed = await tool.execute(prompt="draw", output_path="out.png")
    for result in (unconfigured, failed):
        assert not result.success
        assert "Do not switch to Seko or another image service unless the user explicitly selected it" in result.error
    assert "blocked" in unconfigured.error
    assert failed.error.startswith("Image generation failed: upstream 500")
