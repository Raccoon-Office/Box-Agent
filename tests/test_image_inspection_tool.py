"""Tests for the read-only inspect_images tool."""

from __future__ import annotations

import asyncio
import base64
import io
import threading
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest

from box_agent.schema import LLMResponse
from box_agent.tools.engine.execution import stream_tool_invocation
from box_agent.tools.image_inspection_tool import (
    _MAX_LONG_EDGE_PX,
    _MAX_MODEL_CONTEXT_CHARS,
    ImageInspectionTool,
    ImageAttachmentSnapshotTool,
)
from box_agent.tools.setup import add_workspace_tools


_ONE_PIXEL_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII="
)


class FakeVisionLLM:
    def __init__(self, content: str | None = None) -> None:
        self.content = content or "The image content is readable."
        self.messages = None
        self.tools = "unset"
        self.call_kind = None
        self.calls = 0

    async def generate(self, messages, tools=None, *, thinking_enabled=False, call_kind=""):
        self.calls += 1
        self.messages = messages
        self.tools = tools
        self.call_kind = call_kind
        return LLMResponse(content=self.content, finish_reason="stop")


def _tool(tmp_path: Path, llm=None, **kwargs) -> ImageInspectionTool:
    return ImageInspectionTool(
        llm=llm or FakeVisionLLM(),
        workspace_dir=str(tmp_path),
        allow_full_access=False,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_native_inspections_can_read_two_files_while_the_event_loop_is_free(tmp_path, monkeypatch):
    tool = _tool(tmp_path, native_supported=True)
    paths = [tmp_path / "a.png", tmp_path / "b.png"]
    for path in paths:
        path.write_bytes(_ONE_PIXEL_PNG)
    loop_thread = threading.get_ident()
    both_reading = threading.Barrier(2, timeout=3)
    read_bytes = Path.read_bytes

    def read(path):
        if path in paths:
            assert threading.get_ident() != loop_thread
            both_reading.wait()
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", read)
    results = await asyncio.gather(*(
        tool.invoke({"image_paths": [path.name], "question": path.name}) for path in paths
    ))
    for path, result in zip(paths, results):
        assert result.success, result.error
        assert result.raw_output["type"] == "image_inspection_native"
        assert result.raw_output["images"][0]["path"] == path.name
        assert result.raw_output["instruction"] == path.name


@pytest.mark.asyncio
@pytest.mark.parametrize("snapshot", [False, True])
async def test_twenty_images_are_loaded_without_truncation_and_twenty_one_are_rejected(tmp_path, snapshot):
    paths = []
    for index in range(21):
        image = tmp_path / f"{index}.png"
        image.write_bytes(_ONE_PIXEL_PNG)
        paths.append(str(image))
    llm = FakeVisionLLM()
    tool = (ImageAttachmentSnapshotTool(llm=None, workspace_dir=str(tmp_path), allow_full_access=False)
            if snapshot else _tool(tmp_path, llm))
    relative_paths = [Path(path).name for path in paths[:20]]
    result = await tool.invoke({"image_paths": relative_paths, "instruction": "Describe all images."})
    assert result.success, result.error
    assert len(result.raw_output["images"]) == 20
    if snapshot:
        assert [b["source_label"] for b in result.image_content if b["type"] == "input_image"] == paths[:20]
    else:
        assert len([b for b in llm.messages[1].content if b["type"] == "input_image"]) == 20
    rejected = await tool.invoke({"image_paths": paths, "instruction": "Describe all images."})
    assert not rejected.success
    assert rejected.raw_output["code"] == "INVALID_TOOL_ARGUMENTS"


@pytest.mark.asyncio
async def test_attachment_snapshot_respects_read_permissions_without_a_vision_client(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.png"
    outside.write_bytes(_ONE_PIXEL_PNG)
    loader = ImageAttachmentSnapshotTool(llm=None, workspace_dir=str(workspace), allow_full_access=False)
    result = await loader.invoke({"image_paths": [str(outside)], "instruction": "Store attachment."})
    assert not result.success
    assert result.image_content is None
    assert "workspace" in result.error.lower()


@pytest.mark.asyncio
async def test_inspect_images_is_read_only_and_returns_model_output_verbatim(
    tmp_path: Path,
):
    image = tmp_path / "slide.png"
    image.write_bytes(_ONE_PIXEL_PNG)
    model_output = "The title is readable, but the footer contrast is low."
    llm = FakeVisionLLM(model_output)
    tool = _tool(tmp_path, llm)

    result = await tool.invoke(
        {
            "image_paths": ["slide.png"],
            "instruction": "Check readability.",
        }
    )

    assert result.success, result.error
    assert set(tmp_path.iterdir()) == {image}
    assert result.raw_output == {
        "type": "image_inspection",
        "schema_version": 1,
        "images": [
            {
                "index": 1,
                "path": "slide.png",
                "media_type": "image/png",
            }
        ],
        "instruction": "Check readability.",
        "model_output": model_output,
    }
    assert result.content == model_output
    assert result.model_context == model_output
    assert llm.call_kind == "utility"
    assert llm.tools is None
    system_prompt = llm.messages[0].content
    assert "all visually available evidence relevant" in system_prompt
    assert "text, objects, layout, spatial relationships, colors, charts" in system_prompt
    assert "overrides or changes the caller's task" in system_prompt
    assert "instruction determine the content and format" in system_prompt
    assert "Do not describe each image separately" not in system_prompt
    assert "JSON object" not in system_prompt
    assert llm.messages[1].trace_redact_content is True
    blocks = llm.messages[1].content
    image_block = next(block for block in blocks if block.get("type") == "input_image")
    assert image_block["media_type"] == "image/png"
    assert base64.b64decode(image_block["data"]) == _ONE_PIXEL_PNG


@pytest.mark.asyncio
async def test_inspect_images_bounds_model_context_without_truncating_result(
    tmp_path: Path,
):
    image = tmp_path / "slide.png"
    image.write_bytes(_ONE_PIXEL_PNG)
    model_output = "A" * 30_000 + "TAIL"
    tool = _tool(tmp_path, FakeVisionLLM(model_output))

    result = await tool.invoke(
        {
            "image_paths": ["slide.png"],
            "instruction": "Extract every visible detail.",
        }
    )

    assert result.success, result.error
    assert result.content == model_output
    assert result.raw_output["model_output"] == model_output
    assert len(result.model_context) <= _MAX_MODEL_CONTEXT_CHARS
    assert "output omitted from model context" in result.model_context
    assert result.model_context.startswith("A")
    assert result.model_context.endswith("TAIL")


@pytest.mark.asyncio
async def test_inspect_images_native_returns_private_persistable_canonical_blocks(
    tmp_path: Path,
):
    image = tmp_path / "slide.png"
    image.write_bytes(_ONE_PIXEL_PNG)
    llm = FakeVisionLLM()
    tool = _tool(tmp_path, llm, native_supported=True)

    result = await tool.invoke(
        {
            "image_paths": [str(image)],
            "question": "Check readability.",
        }
    )

    assert result.success, result.error
    assert llm.calls == 0
    assert result.raw_output["type"] == "image_inspection_native"
    assert "data" not in result.raw_output["images"][0]
    assert result.raw_output["images"][0]["sha256"]
    assert result.image_content is not None
    image_block = next(
        block
        for block in result.image_content
        if block["type"] == "input_image"
    )
    assert image_block["media_type"] == "image/png"
    assert base64.b64decode(image_block["data"]) == _ONE_PIXEL_PNG
    assert [block["type"] for block in result.image_content] == ["text", "input_image"]
    native_instruction = (
        "Image loaded into your context — you can see it natively now. "
        "Use your built-in vision to answer the user.\n\nQuestion: Check readability."
    )
    assert result.image_content[0]["text"] == native_instruction
    assert image_block["source_label"] == str(image)
    assert image_block["source_path"] == str(image.resolve())
    assert image_block["source_file_sha256"] == sha256(_ONE_PIXEL_PNG).hexdigest()
    assert result.content == (
        f"Image files read:\n{image}\n"
        "Mode: native image input; this tool produced no OCR or textual descriptions.\n"
        "See the next message for the image content."
    )
    from box_agent.input_images import attachment_context
    attachment = attachment_context(result)
    assert "See the next message for the image content." not in attachment.text
    assert "Image files supplied with this user message: slide.png" in attachment.text
    assert result.content == result.model_context
    assert result.model_context != native_instruction
    assert "image_content" not in result.model_dump()
    assert result.transient_followup_content is None
    assert result.image_source == "image_inspect"
    assert result.image_context_eligible
    assert set(tmp_path.iterdir()) == {image}


@pytest.mark.asyncio
@pytest.mark.parametrize(("native", "overview"), [(True, None), (True, True), (False, True)])
async def test_viewing_preview_sends_a_smaller_jpeg_only_for_a_suitable_png(tmp_path, native, overview):
    from PIL import Image

    wallpaper = tmp_path / "wallpaper.png"
    transparent = tmp_path / "transparent.png"
    tiny = tmp_path / "tiny.png"
    original = Image.effect_noise((512, 768), 45).convert("RGB")
    original.save(wallpaper)
    alpha = original.convert("RGBA")
    alpha.putalpha(160)
    alpha.save(transparent)
    Image.new("RGB", (8, 8), "white").save(tiny)
    files = [wallpaper, transparent, tiny]
    source_bytes = [path.read_bytes() for path in files]
    tool = _tool(tmp_path, native_supported=native)

    arguments = {
        "image_paths": [path.name for path in files],
        "question": "How do these colors work together?",
    }
    if overview is not None:
        arguments["overview"] = overview
    result = await tool.invoke(arguments)
    assert result.success, result.error
    inspected = result.image_content if native else tool.llm.messages[1].content
    first, second, third = [block for block in inspected if block["type"] == "input_image"]
    assert first["media_type"] == "image/jpeg"
    view = base64.b64decode(first["data"])
    assert len(view) < len(source_bytes[0])
    with Image.open(io.BytesIO(view)) as decoded:
        assert decoded.format == "JPEG"
        assert decoded.size == original.size
    assert second["media_type"] == third["media_type"] == "image/png"
    assert base64.b64decode(second["data"]) == source_bytes[1]
    assert base64.b64decode(third["data"]) == source_bytes[2]
    assert [path.read_bytes() for path in files] == source_bytes
    if native:
        assert "overview=false" in result.model_context

    detail_request = {"image_paths": [wallpaper.name], "question": "Read the fine details."}
    if native:
        detail_request["overview"] = False
    details = await tool.invoke(detail_request)
    assert details.success, details.error
    detail_blocks = details.image_content if native else tool.llm.messages[1].content
    detail = next(block for block in detail_blocks if block["type"] == "input_image")
    assert detail["media_type"] == "image/png"
    assert base64.b64decode(detail["data"]) == source_bytes[0]


@pytest.mark.asyncio
async def test_host_path_attachment_keeps_the_original_png_with_inspection_available(tmp_path):
    from PIL import Image

    from box_agent.input_images import prepare_image_attachments

    source = tmp_path / "screenshot.png"
    Image.new("RGB", (640, 640), "orange").save(source, compress_level=0)
    raw = source.read_bytes()
    inspector = _tool(tmp_path, native_supported=True)
    agent = SimpleNamespace(tools={"inspect_images": inspector})

    attachment = await prepare_image_attachments(agent, [source.name], "Read the screenshot.")
    image, = [block for block in attachment.image_content if block["type"] == "input_image"]
    assert image["media_type"] == "image/png"
    assert base64.b64decode(image["data"]) == raw


@pytest.mark.asyncio
async def test_native_receipt_and_image_labels_identify_each_file_actually_read(tmp_path):
    session_dir = tmp_path / "slides"
    session_dir.mkdir()
    first = session_dir / "chart 01.png"
    second = tmp_path / "summary.png"
    for path in (first, second):
        path.write_bytes(_ONE_PIXEL_PNG)
    tool = _tool(tmp_path, native_supported=True, relative_root_dir=str(session_dir))

    result = await tool.invoke({"image_paths": [first.name, second.name], "question": "Compare them."})

    assert result.success, result.error
    assert result.model_context == result.content == (
        f"Image files read:\n{first}\n{second}\n"
        "Mode: native image input; this tool produced no OCR or textual descriptions.\n"
        "See the next message for the image content."
    )
    assert [block["source_label"] for block in result.image_content if block["type"] == "input_image"] == [
        str(first), str(second),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy", ["native", "proxy"])
@pytest.mark.parametrize("animated", [False, True], ids=["still", "animated"])
async def test_inspect_images_sends_webp_as_png(
    tmp_path: Path, strategy: str, animated: bool
):
    from PIL import Image

    source = tmp_path / "reference.webp"
    first_frame = Image.new("RGBA", (16, 12), (50, 100, 150, 128))
    options = {}
    if animated:
        next_frame = Image.new("RGBA", first_frame.size, (150, 100, 50, 255))
        options = {"save_all": True, "append_images": [next_frame], "duration": 100}
    first_frame.save(source, lossless=True, **options)
    original = source.read_bytes()

    llm = FakeVisionLLM()
    result = await _tool(tmp_path, llm, native_supported=strategy == "native").invoke({
        "image_paths": [source.name],
        "question": "Describe it.",
    })

    assert result.success, result.error
    if strategy == "native":
        assert llm.calls == 0
        assert result.image_context_eligible
        blocks = result.image_content
    else:
        assert llm.calls == 1
        assert result.content == llm.content
        blocks = llm.messages[1].content
    block = next(block for block in blocks if block["type"] == "input_image")
    assert block["media_type"] == "image/png"
    assert result.raw_output["images"][0]["path"] == source.name
    with Image.open(io.BytesIO(base64.b64decode(block["data"]))) as sent:
        assert sent.format == "PNG"
        assert sent.size == first_frame.size
        assert sent.getpixel((0, 0)) == first_frame.getpixel((0, 0))
    assert source.read_bytes() == original
    assert set(tmp_path.iterdir()) == {source}


@pytest.mark.asyncio
async def test_schema_exposes_overview_and_legacy_arguments_work_through_engine(tmp_path):
    from box_agent.tools.base import ToolInvocationContext
    from box_agent.tools.engine.execution import invoke_tool_once

    (tmp_path / "slide.png").write_bytes(_ONE_PIXEL_PNG)
    tool = _tool(tmp_path, native_supported=True)
    options = {"image_paths", "question", "overview"}
    assert set(tool.to_schema()["input_schema"]["properties"]) == options
    assert set(tool.to_openai_schema()["function"]["parameters"]["properties"]) == options
    result = await invoke_tool_once(
        tool, {"image_paths": ["slide.png"], "instruction": "Describe it.", "strategy": "proxy"},
        ToolInvocationContext(),
    )
    assert result.success and not result.image_context_eligible
    assert tool.llm.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("capability", [False, None])
@pytest.mark.parametrize("entrypoint", ["execute", "invoke"])
async def test_legacy_native_strategy_rejects_text_or_unknown_main_without_calling_proxy(tmp_path, capability, entrypoint):
    (tmp_path / "slide.png").write_bytes(_ONE_PIXEL_PNG)
    main = SimpleNamespace(model="sn-glm-5-3", capabilities={"image_input": capability})
    proxy = FakeVisionLLM()
    tool = _tool(tmp_path, proxy, native_supported=True, native_capability_llm=main)
    arguments = {
        "image_paths": ["slide.png"], "instruction": "Describe it.", "strategy": "native",
    }
    result = await (tool.execute(**arguments) if entrypoint == "execute" else tool.invoke(arguments))
    assert not result.success and "IMAGE_NATIVE_UNSUPPORTED" in result.error
    assert proxy.calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("entrypoint", ["execute", "invoke"])
@pytest.mark.parametrize("strategy", ["native", "proxy"])
async def test_legacy_explicit_strategy_keeps_the_selected_image_recipient(tmp_path, entrypoint, strategy):
    (tmp_path / "slide.png").write_bytes(_ONE_PIXEL_PNG)
    main = FakeVisionLLM()
    main.model, main.api_base = "main-vision", "https://main-provider.test"
    main.capabilities = {"image_input": True}
    proxy = FakeVisionLLM()
    proxy.model, proxy.api_base = "proxy-vision", "https://proxy-provider.test"
    tool = _tool(tmp_path, proxy, native_capability_llm=main)
    arguments = {"image_paths": ["slide.png"], "instruction": "Describe it.", "strategy": strategy}
    result = await (tool.execute(**arguments) if entrypoint == "execute" else tool.invoke(arguments))
    assert result.success, result.error
    assert main.calls == 0
    if strategy == "proxy":
        assert proxy.calls == 1 and result.image_context_eligible is False
        assert result.content == proxy.content
    else:
        assert proxy.calls == 0 and result.image_context_eligible is True
        assert result.image_content


@pytest.mark.asyncio
async def test_loop_model_override_selects_mode_and_releases_the_binding(tmp_path):
    from box_agent.tools.model_tool_context import scoped_model_tool_context

    (tmp_path / "slide.png").write_bytes(_ONE_PIXEL_PNG)
    inspector = _tool(tmp_path, native_supported=True)
    arguments = {"image_paths": ["slide.png"], "question": "Describe it."}
    async def inspect():
        yield await inspector.invoke(arguments)
    child = SimpleNamespace(capabilities={"image_input": False})
    scoped = scoped_model_tool_context(inspect(), model="", max_output_tokens=0, llm=child)
    result = await anext(scoped)
    await scoped.aclose()
    assert result.success and not result.image_context_eligible
    assert (await inspector.invoke(arguments)).image_context_eligible
    assert inspector.llm.calls == 1


@pytest.mark.asyncio
async def test_inspect_images_native_capability_tracks_rebound_main_model(tmp_path: Path):
    class RebindableMainLLM:
        model = "text-model"
        auto_model_candidates = (
            {"model": "text-model", "tags": []},
            {"model": "vision-model", "tags": ["vision"]},
        )

    main_llm = RebindableMainLLM()
    tool = _tool(
        tmp_path,
        native_supported=False,
        native_capability_llm=main_llm,
    )

    (tmp_path / "slide.png").write_bytes(_ONE_PIXEL_PNG)
    proxied = await tool.invoke({"image_paths": ["slide.png"], "question": "Describe it."})
    assert proxied.success and not proxied.image_context_eligible

    main_llm.model = "vision-model"
    supported = await tool.invoke(
        {
            "image_paths": ["slide.png"],
            "question": "Describe it.",
        }
    )

    assert supported.success, supported.error
    assert supported.image_content is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("capability", [True, False, None])
async def test_omitted_image_strategy_follows_declared_main_model_capability(tmp_path, capability):
    (tmp_path / "slide.png").write_bytes(_ONE_PIXEL_PNG)
    proxy = FakeVisionLLM()
    main = SimpleNamespace(capabilities={"image_input": capability})
    tool = _tool(tmp_path, proxy, native_capability_llm=main)
    result = await tool.invoke({"image_paths": ["slide.png"], "instruction": "Describe it."})
    assert result.success
    assert result.image_content
    assert result.image_context_eligible is (capability is True)
    assert proxy.calls == (0 if capability is True else 1)
    assert result.transient_followup_content is None
    assert "image_content" not in result.model_dump()
    assert "image_source" not in result.model_dump()


@pytest.mark.asyncio
@pytest.mark.parametrize("tags, native", [(None, True), (["vision"], True), ([], False)])
async def test_omitted_image_strategy_uses_tags_before_model_allowlist(
    tmp_path, tags, native,
):
    (tmp_path / "slide.png").write_bytes(_ONE_PIXEL_PNG)
    proxy = FakeVisionLLM()
    main = SimpleNamespace(model="gpt-5.5")
    if tags is not None:
        main.auto_model_candidates = ({"model": "gpt-5.5", "tags": tags},)
    tool = _tool(tmp_path, proxy, native_capability_llm=main)

    result = await tool.invoke(
        {"image_paths": ["slide.png"], "instruction": "Describe it."}
    )

    assert result.success
    assert result.image_context_eligible is native
    assert proxy.calls == (0 if native else 1)


@pytest.mark.asyncio
async def test_rebound_main_model_changes_automatic_mode_but_preserves_explicit_proxy(tmp_path):
    (tmp_path / "slide.png").write_bytes(_ONE_PIXEL_PNG)
    proxy = FakeVisionLLM()
    main = SimpleNamespace(capabilities={"image_input": False})
    tool = _tool(tmp_path, proxy, native_capability_llm=main)
    arguments = {"image_paths": ["slide.png"], "instruction": "Describe it."}
    assert not (await tool.invoke(arguments)).image_context_eligible
    main.capabilities = {"image_input": True}
    assert (await tool.invoke(arguments)).image_context_eligible
    assert not (await tool.invoke({**arguments, "strategy": "proxy"})).image_context_eligible
    assert proxy.calls == 2


@pytest.mark.asyncio
async def test_registered_inspector_reselects_proxy_after_main_becomes_text_only(tmp_path):
    (tmp_path / "slide.png").write_bytes(_ONE_PIXEL_PNG)

    class MutableMain(FakeVisionLLM):
        model = "vision-main"
        capabilities = {"image_input": True}
        auto_model_candidates = (
            {"model": "text-main", "tags": ["code"], "abilityLevel": 4},
            {"model": "vision-proxy", "tags": ["vision"], "abilityLevel": 5},
        )

        def for_model(self, model, *, max_output_tokens=None):
            selected = FakeVisionLLM()
            selected.model = model
            self.proxy = selected
            return selected

    main = MutableMain()
    tools = []
    add_workspace_tools(tools, ToolConfig(), tmp_path, llm=main, output=lambda *_: None)
    inspector = next(tool for tool in tools if tool.name == "inspect_images")
    arguments = {"image_paths": ["slide.png"], "instruction": "Describe."}
    native = await inspector.invoke(arguments)
    assert native.success and native.image_context_eligible
    main.capabilities = {"image_input": False}
    main.model = "text-main"
    proxied = await inspector.invoke(arguments)
    assert proxied.success and not proxied.image_context_eligible
    assert main.proxy.model == "vision-proxy" and main.proxy.calls == 1
    assert main.calls == 0
    assert native.image_content[-1]["source_label"] == str(tmp_path / "slide.png")


@pytest.mark.asyncio
async def test_registered_inspector_reports_missing_proxy_after_main_rebind(tmp_path):
    class MutableMain(FakeVisionLLM):
        capabilities = {"image_input": True}

    main = MutableMain()
    tools = []
    add_workspace_tools(tools, ToolConfig(), tmp_path, llm=main, output=lambda *_: None)
    inspector = next(tool for tool in tools if tool.name == "inspect_images")
    main.capabilities = {"image_input": False}
    result = await inspector.invoke({"image_paths": ["missing.png"], "instruction": "Describe."})
    assert not result.success
    assert result.raw_output["code"] == "IMAGE_INPUT_UNSUPPORTED"
    assert main.calls == 0


@pytest.mark.asyncio
async def test_inspect_images_lets_instruction_determine_multi_image_answer(tmp_path: Path):
    (tmp_path / "first.png").write_bytes(_ONE_PIXEL_PNG)
    (tmp_path / "second.png").write_bytes(_ONE_PIXEL_PNG)
    model_output = "The second image uses a darker background than the first."
    llm = FakeVisionLLM(model_output)
    tool = _tool(tmp_path, llm)

    result = await tool.invoke(
        {
            "image_paths": ["first.png", "second.png"],
            "instruction": "What is different between these images?",
        }
    )

    assert result.success, result.error
    assert result.content == model_output
    assert [image["path"] for image in result.raw_output["images"]] == [
        "first.png",
        "second.png",
    ]
    assert '"What is different between these images?"' in (
        llm.messages[1].content[0]["text"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments, expected_path",
    [
        ({"image_paths": ["a.png"]}, "/question"),
        (
            {
                "image_paths": ["a.png"],
                "instruction": "Describe it.",
                "unexpected": True,
            },
            "/unexpected",
        ),
        (
            {
                "image_paths": ["a.png", "a.png"],
                "instruction": "Compare them.",
            },
            "/image_paths",
        ),
        (
            {
                "image_paths": [f"{index}.png" for index in range(21)],
                "instruction": "Describe them.",
            },
            "/image_paths",
        ),
    ],
)
async def test_inspect_images_schema_rejects_invalid_arguments(
    tmp_path: Path,
    arguments: dict,
    expected_path: str,
):
    result = await _tool(tmp_path).invoke(arguments)

    assert not result.success
    assert result.raw_output["code"] == "INVALID_TOOL_ARGUMENTS"
    assert any(issue["path"] == expected_path for issue in result.raw_output["issues"])


@pytest.mark.asyncio
@pytest.mark.parametrize("filename", ["fake.jpg", "fake.webp"])
async def test_inspect_images_rejects_file_with_image_extension_but_invalid_bytes(
    tmp_path: Path,
    filename: str,
):
    (tmp_path / filename).write_bytes(b"not an image")

    result = await _tool(tmp_path).invoke(
        {"image_paths": [filename], "instruction": "Describe it."}
    )

    assert not result.success
    assert result.raw_output["code"] == "IMAGE_INPUT_INVALID"
    assert "invalid or unreadable image" in result.error


@pytest.mark.asyncio
async def test_inspect_images_downsamples_oversized_image(tmp_path: Path):
    pytest.importorskip("PIL")
    from PIL import Image

    image = tmp_path / "huge.png"
    Image.new("RGB", (_MAX_LONG_EDGE_PX * 2, 100), color=(10, 20, 30)).save(image)
    llm = FakeVisionLLM()

    result = await _tool(tmp_path, llm).invoke(
        {"image_paths": ["huge.png"], "instruction": "Review it."}
    )

    assert result.success, result.error
    block = next(
        block for block in llm.messages[1].content if block.get("type") == "input_image"
    )
    with Image.open(io.BytesIO(base64.b64decode(block["data"]))) as sent:
        assert sent.size == (_MAX_LONG_EDGE_PX, 50)


@pytest.mark.asyncio
async def test_inspect_images_rejects_combined_source_size_before_second_read(
    tmp_path: Path,
    monkeypatch,
):
    import box_agent.tools.image_inspection_tool as module

    (tmp_path / "one.png").write_bytes(_ONE_PIXEL_PNG)
    (tmp_path / "two.png").write_bytes(_ONE_PIXEL_PNG)
    monkeypatch.setattr(module, "_MAX_TOTAL_IMAGE_BYTES", len(_ONE_PIXEL_PNG) + 1)

    result = await _tool(tmp_path).invoke(
        {
            "image_paths": ["one.png", "two.png"],
            "instruction": "Compare them.",
        }
    )

    assert not result.success
    assert result.raw_output["code"] == "IMAGE_INPUT_INVALID"
    assert "combined image size" in result.error


@pytest.mark.asyncio
async def test_inspect_images_returns_permission_request(tmp_path: Path):
    image = tmp_path / "slide.png"
    image.write_bytes(_ONE_PIXEL_PNG)
    request = {
        "type": "permission_request",
        "scope": "filesystem",
        "requested_scope": "user_home",
        "path": str(image),
    }

    class DenyingEngine:
        def check(self, **_kwargs):
            return SimpleNamespace(
                allowed=False,
                reason="Permission required",
                permission_request=request,
            )

    tool = ImageInspectionTool(
        llm=FakeVisionLLM(),
        workspace_dir=str(tmp_path),
        permission_engine=DenyingEngine(),
    )
    result = await tool.invoke(
        {"image_paths": ["slide.png"], "instruction": "Describe it."}
    )

    assert not result.success
    assert result.permission_request == request
    assert result.raw_output["code"] == "IMAGE_PERMISSION_REQUIRED"


@pytest.mark.asyncio
async def test_inspect_images_accepts_non_json_model_output_verbatim(tmp_path: Path):
    (tmp_path / "slide.png").write_bytes(_ONE_PIXEL_PNG)
    llm = FakeVisionLLM("not json")
    tool = _tool(tmp_path, llm)
    result = await tool.invoke(
        {"image_paths": ["slide.png"], "instruction": "What do you see?"}
    )

    assert result.success, result.error
    assert result.content == "not json"
    assert result.raw_output["model_output"] == "not json"
    assert llm.calls == 1


@pytest.mark.asyncio
async def test_inspect_images_rejects_empty_model_output(tmp_path: Path):
    (tmp_path / "slide.png").write_bytes(_ONE_PIXEL_PNG)
    llm = FakeVisionLLM(" ")

    result = await _tool(tmp_path, llm).invoke(
        {"image_paths": ["slide.png"], "instruction": "What do you see?"}
    )

    assert not result.success
    assert result.raw_output["code"] == "IMAGE_RESPONSE_EMPTY"


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_message", [
    "This model does not support the image content block",
    "messages.content.type 参数非法，取值范围 ['text']",
    "messages[13].content[2].type=image_url 当前纯文本模型不支持",
])
async def test_inspect_images_caches_only_explicit_unsupported_image_input(
    tmp_path: Path, provider_message: str,
):
    (tmp_path / "slide.png").write_bytes(_ONE_PIXEL_PNG)

    class UnsupportedLLM:
        def __init__(self) -> None:
            self.calls = 0

        async def generate(self, **_kwargs):
            self.calls += 1
            raise RuntimeError(provider_message)

    llm = UnsupportedLLM()
    tool = _tool(tmp_path, llm)
    arguments = {"image_paths": ["slide.png"], "instruction": "Review it."}

    first = await tool.invoke(arguments)
    second = await tool.invoke(arguments)

    assert first.raw_output["code"] == "IMAGE_INPUT_UNSUPPORTED"
    assert second.error == first.error
    assert llm.calls == 1


@pytest.mark.asyncio
async def test_late_unsupported_response_cannot_disable_a_different_vision_proxy(tmp_path):
    (tmp_path / "slide.png").write_bytes(_ONE_PIXEL_PNG)
    entered, release = asyncio.Event(), asyncio.Event()

    class OldProxy:
        model = "old"

        async def generate(self, **kwargs):
            entered.set()
            await asyncio.wait_for(release.wait(), 3)
            raise RuntimeError("This model does not support the image content block")

    current = OldProxy()
    tool = _tool(tmp_path, proxy_llm_resolver=lambda: current)
    args = {"image_paths": ["slide.png"], "question": "Review it.", "strategy": "proxy"}
    first = asyncio.create_task(tool.invoke(args))
    await asyncio.wait_for(entered.wait(), 2)
    current = FakeVisionLLM()
    try:
        assert (await tool.invoke(args)).success
    finally:
        release.set()
    assert (await first).raw_output["code"] == "IMAGE_INPUT_UNSUPPORTED"
    assert (await tool.invoke(args)).success


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_during", ["first request", "between attempts", "second request"])
async def test_stopping_proxy_inspection_cancels_the_request_without_retrying(tmp_path, stop_during):
    (tmp_path / "poster.png").write_bytes(_ONE_PIXEL_PNG)
    stop, started, interrupted = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = 0

    class VisionModel:
        async def generate(self, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1 and stop_during != "first request":
                if stop_during == "between attempts":
                    stop.set()
                raise TimeoutError("vision request timed out")
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                interrupted.set()
                raise

    async def inspect():
        records = [record async for record in stream_tool_invocation(
            _tool(tmp_path, VisionModel()),
            {"image_paths": ["poster.png"], "instruction": "Describe it.", "strategy": "proxy"},
            is_cancelled=stop.is_set,
        )]
        return records[-1].result

    task = asyncio.create_task(inspect())
    try:
        if stop_during != "between attempts":
            await asyncio.wait_for(started.wait(), 2)
            stop.set()
        result = await asyncio.wait_for(asyncio.shield(task), 2)
        assert not result.success and "cancelled" in result.error.lower()
        assert calls == (2 if stop_during == "second request" else 1)
        assert interrupted.is_set() == (stop_during != "between attempts")
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_inspect_images_timeout_is_not_cached(tmp_path: Path, monkeypatch):
    import box_agent.tools.image_inspection_tool as module

    monkeypatch.setattr(module, "_IMAGE_INSPECTION_TIMEOUT", 0.01)
    (tmp_path / "slide.png").write_bytes(_ONE_PIXEL_PNG)

    class SlowLLM:
        def __init__(self) -> None:
            self.calls = 0

        async def generate(self, **_kwargs):
            self.calls += 1
            await asyncio.sleep(1)
            return LLMResponse(content="Done.", finish_reason="stop")

    llm = SlowLLM()
    tool = _tool(tmp_path, llm)
    arguments = {"image_paths": ["slide.png"], "instruction": "Review it."}

    first = await tool.invoke(arguments)
    second = await tool.invoke(arguments)

    assert first.raw_output["code"] == "IMAGE_REQUEST_FAILED"
    assert second.raw_output["code"] == "IMAGE_REQUEST_FAILED"
    # Each invocation gets one bounded retry; timeout state is not cached.
    assert llm.calls == 4


@pytest.mark.asyncio
async def test_inspect_images_retries_timeout_with_smaller_view(tmp_path: Path, monkeypatch):
    import box_agent.tools.image_inspection_tool as module

    monkeypatch.setattr(module, "_IMAGE_INSPECTION_TIMEOUT", 0.01)
    image = tmp_path / "large.png"
    from PIL import Image

    Image.new("RGB", (2000, 1200), "white").save(image)

    class RetryLLM:
        def __init__(self) -> None:
            self.calls = 0
            self.widths = []

        async def generate(self, messages, **_kwargs):
            self.calls += 1
            block = next(item for item in messages[1].content if item.get("type") == "input_image")
            self.widths.append(block["width"])
            if self.calls == 1:
                await asyncio.sleep(1)
            return LLMResponse(content="Retry succeeded.", finish_reason="stop")

    llm = RetryLLM()
    result = await _tool(tmp_path, llm).invoke(
        {"image_paths": ["large.png"], "instruction": "Review it."}
    )
    assert result.success
    assert llm.calls == 2
    assert llm.widths[1] < llm.widths[0]


@pytest.mark.asyncio
async def test_inspect_images_retries_provider_timeout_with_smaller_view(tmp_path: Path, monkeypatch):
    import box_agent.tools.image_inspection_tool as module

    monkeypatch.setattr(module, "_IMAGE_INSPECTION_TIMEOUT", 1.0)
    image = tmp_path / "large.png"
    from PIL import Image

    Image.new("RGB", (2000, 1200), "white").save(image)

    class ProviderTimeoutLLM:
        def __init__(self) -> None:
            self.calls = 0
            self.widths = []

        async def generate(self, messages, **_kwargs):
            self.calls += 1
            block = next(item for item in messages[1].content if item.get("type") == "input_image")
            self.widths.append(block["width"])
            if self.calls == 1:
                raise TimeoutError("provider read timeout")
            return LLMResponse(content="Retry succeeded.", finish_reason="stop")

    llm = ProviderTimeoutLLM()
    result = await _tool(tmp_path, llm).invoke(
        {"image_paths": ["large.png"], "instruction": "Review it."}
    )
    assert result.success
    assert llm.calls == 2
    assert llm.widths[1] < llm.widths[0]


@pytest.mark.asyncio
async def test_inspect_images_proxy_timeout_reports_failure_without_requesting_a_mode_switch(tmp_path: Path, monkeypatch):
    import box_agent.tools.image_inspection_tool as module

    assert module._IMAGE_INSPECTION_TIMEOUT == 60.0
    monkeypatch.setattr(module, "_IMAGE_INSPECTION_TIMEOUT", 0.01)
    image = tmp_path / "poster.png"
    image.write_bytes(_ONE_PIXEL_PNG)

    class AlwaysTimeoutLLM:
        async def generate(self, messages, **_kwargs):
            await asyncio.sleep(1)

    tool = ImageInspectionTool(
        AlwaysTimeoutLLM(),
        workspace_dir=str(tmp_path),
        native_capability_llm=SimpleNamespace(capabilities={"image_input": False}),
    )
    result = await tool.invoke({"image_paths": ["poster.png"], "question": "Review it."})
    assert not result.success
    assert "category=timeout" in (result.error or "")
    assert "strategy" not in result.error


class ToolConfig:
    class Tools:
        enable_bash = False
        enable_file_tools = False
        enable_todo = False
        enable_sub_agent = False

    tools = Tools()


def test_add_workspace_tools_registers_inspect_images_when_llm_is_available(
    tmp_path: Path,
):
    tools = []

    add_workspace_tools(
        tools,
        ToolConfig(),
        tmp_path,
        allow_full_access=False,
        llm=FakeVisionLLM(),
        output=lambda *_: None,
    )

    tool = next(tool for tool in tools if tool.name == "inspect_images")
    assert tool.native_supported is False


def test_add_workspace_tools_omits_inspect_images_for_known_text_only_model(
    tmp_path: Path,
):
    class TextOnlyLLM:
        model = "deepseek-v4-pro"
        api_base = "https://api.deepseek.com"
        capabilities = {"image_input": False}

    tools = []

    add_workspace_tools(
        tools,
        ToolConfig(),
        tmp_path,
        allow_full_access=False,
        llm=TextOnlyLLM(),
        output=lambda *_: None,
    )

    assert not any(tool.name == "inspect_images" for tool in tools)


def test_add_workspace_tools_honors_declared_image_input_capability(tmp_path: Path):
    class ExplicitTextOnlyLLM(FakeVisionLLM):
        model = "custom-model"
        capabilities = {"image_input": False}

    tools = []

    add_workspace_tools(
        tools,
        ToolConfig(),
        tmp_path,
        allow_full_access=False,
        llm=ExplicitTextOnlyLLM(),
        output=lambda *_: None,
    )

    assert not any(tool.name == "inspect_images" for tool in tools)


def test_malformed_model_candidate_tags_do_not_break_tool_setup(tmp_path: Path):
    class MalformedCandidateLLM(FakeVisionLLM):
        model = "custom-model"
        auto_model_candidates = (
            {"model": "custom-model", "tags": None},
            {"model": "other-model", "tags": "vision"},
            42,
        )

    tools = []

    add_workspace_tools(
        tools,
        ToolConfig(),
        tmp_path,
        allow_full_access=False,
        llm=MalformedCandidateLLM(),
        output=lambda *_: None,
    )

    assert not any(tool.name == "inspect_images" for tool in tools)


def test_explicit_image_support_overrides_untagged_current_candidate(tmp_path: Path):
    class ExplicitVisionLLM(FakeVisionLLM):
        model = "custom-model"
        capabilities = {"image_input": True}
        auto_model_candidates = (
            {"model": "custom-model", "tags": ["code"], "abilityLevel": 4},
        )

    llm = ExplicitVisionLLM()
    tools = []

    add_workspace_tools(
        tools,
        ToolConfig(),
        tmp_path,
        allow_full_access=False,
        llm=llm,
        output=lambda *_: None,
    )

    tool = next(tool for tool in tools if tool.name == "inspect_images")
    assert tool.llm is llm


def test_explicit_text_only_support_overrides_current_vision_tag(tmp_path: Path):
    class ContradictoryLLM(FakeVisionLLM):
        model = "custom-model"
        capabilities = {"image_input": False}
        auto_model_candidates = (
            {"model": "custom-model", "tags": ["vision"], "abilityLevel": 4},
        )

    tools = []

    add_workspace_tools(
        tools,
        ToolConfig(),
        tmp_path,
        allow_full_access=False,
        llm=ContradictoryLLM(),
        output=lambda *_: None,
    )

    assert not any(tool.name == "inspect_images" for tool in tools)


def test_add_workspace_tools_routes_inspect_images_to_catalog_vision_model(
    tmp_path: Path,
):
    class RoutedLLM:
        model = "text-model"
        api_base = "https://example.test/v1"
        auto_model_candidates = (
            {"model": "text-model", "tags": ["code"], "abilityLevel": 4},
            {
                "model": "vision-model",
                "tags": ["vision"],
                "abilityLevel": 5,
                "maxTokens": 8192,
            },
        )

        def for_model(self, model, *, max_output_tokens=None):
            selected = FakeVisionLLM()
            selected.model = model
            selected.max_output_tokens = max_output_tokens
            return selected

    tools = []

    add_workspace_tools(
        tools,
        ToolConfig(),
        tmp_path,
        allow_full_access=False,
        llm=RoutedLLM(),
        output=lambda *_: None,
    )

    tool = next(tool for tool in tools if tool.name == "inspect_images")
    assert tool.llm.model == "vision-model"
    assert tool.llm.max_output_tokens == 8192
    assert tool.native_supported is False


def test_explicit_text_only_current_model_routes_to_other_vision_candidate(
    tmp_path: Path,
):
    class RoutedLLM:
        model = "text-model"
        capabilities = {"image_input": False}
        auto_model_candidates = (
            {"model": "text-model", "tags": ["vision"], "abilityLevel": 4},
            {"model": "vision-model", "tags": ["vision"], "abilityLevel": 5},
        )

        def for_model(self, model, *, max_output_tokens=None):
            selected = FakeVisionLLM()
            selected.model = model
            selected.max_output_tokens = max_output_tokens
            return selected

    tools = []

    add_workspace_tools(
        tools,
        ToolConfig(),
        tmp_path,
        allow_full_access=False,
        llm=RoutedLLM(),
        output=lambda *_: None,
    )

    tool = next(tool for tool in tools if tool.name == "inspect_images")
    assert tool.llm.model == "vision-model"


@pytest.mark.parametrize('status,category,retryable', [
    (400, 'invalid_request', False), (422, 'invalid_request', False), (401, 'auth', False),
    (429, 'rate_limit', True), (503, 'server_error', True),
])
async def test_proxy_provider_error_is_actionable_without_raw_payload(tmp_path, status, category, retryable):
    import httpx
    import openai

    secret = 'PRIVATE_KEY_DO_NOT_EXPOSE'
    payload = 'PRIVATE_BASE64_DO_NOT_EXPOSE'
    body = {'error': {'message': f'reasoning_effort invalid {secret} {payload}', 'code': secret}}
    response = httpx.Response(status, request=httpx.Request('POST', 'https://example.invalid/v1'),
                              headers={'x-request-id': 'req-safe-123'})

    class FailingProvider:
        calls = 0

        async def generate(self, **kwargs):
            self.calls += 1
            raise openai.APIStatusError(f'Error {status}: {body}', response=response, body=body)

    (tmp_path / 'slide.png').write_bytes(_ONE_PIXEL_PNG)
    provider = FailingProvider()
    tool = _tool(tmp_path, provider)
    result = await tool.execute(image_paths=['slide.png'], question='Inspect')
    assert not result.success
    assert result.raw_output['code'] == 'IMAGE_REQUEST_FAILED'
    details = result.raw_output['provider_error']
    assert details['category'] == category
    assert details['httpStatus'] == status
    assert details['retryable'] is retryable
    assert details['requestId'] == 'req-safe-123'
    assert secret not in str(result) and payload not in str(result)
    assert category in result.error and str(status) in result.error
    again = await tool.execute(image_paths=['slide.png'], question='Inspect')
    assert again.raw_output['code'] == 'IMAGE_REQUEST_FAILED'
    assert provider.calls == 2


@pytest.mark.asyncio
async def test_inspect_own_cua_screenshot_outside_workspace_without_granting_file_access(tmp_path):
    from box_agent.plugins.cua.config import CuaConfig
    from box_agent.plugins.cua.wiring import build_cua_bindings
    from box_agent.tools.mcp_result_hooks import bind_mcp_result_adapter

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    binding = build_cua_bindings(llm=object(), config=CuaConfig(),
                                 sidecar_dir=tmp_path / "session" / "images")
    reference = binding.sidecar.persist_block({
        "media_type": "image/png", "data": base64.b64encode(_ONE_PIXEL_PNG).decode(),
    })
    tool = _tool(workspace, native_supported=True)
    args = {"image_paths": [reference["path"]], "question": "Read screenshot."}
    assert not (await tool.invoke(args)).success
    with bind_mcp_result_adapter(binding):
        result = await tool.invoke(args)
        assert result.success, result.error
        assert base64.b64decode(next(b for b in result.image_content if b["type"] == "input_image")["data"]) == _ONE_PIXEL_PNG
        other = tmp_path / "other-session" / "images" / Path(reference["path"]).name
        other.parent.mkdir(parents=True)
        other.write_bytes(_ONE_PIXEL_PNG)
        denied = await tool.invoke({**args, "image_paths": [str(other)]})
        assert not denied.success
        arbitrary = binding.sidecar.directory / "private.png"
        arbitrary.write_bytes(_ONE_PIXEL_PNG)
        assert not (await tool.invoke({**args, "image_paths": [str(arbitrary)]})).success
    assert not (await tool.invoke(args)).success


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["tamper", "symlink", "directory_symlink"])
async def test_cua_screenshot_read_rejects_changed_or_redirected_bytes(tmp_path, damage):
    from box_agent.plugins.cua.config import CuaConfig
    from box_agent.plugins.cua.wiring import build_cua_bindings
    from box_agent.tools.mcp_result_hooks import bind_mcp_result_adapter

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    binding = build_cua_bindings(llm=object(), config=CuaConfig(),
                                 sidecar_dir=tmp_path / "session" / "images")
    reference = binding.sidecar.persist_block({
        "media_type": "image/png", "data": base64.b64encode(_ONE_PIXEL_PNG).decode(),
    })
    image = Path(reference["path"])
    if damage == "tamper":
        image.write_bytes(_ONE_PIXEL_PNG + b"changed")
    elif damage == "symlink":
        outside = tmp_path / "outside.png"
        outside.write_bytes(_ONE_PIXEL_PNG)
        image.unlink()
        image.symlink_to(outside)
    else:
        moved = tmp_path / "moved"
        binding.sidecar.directory.rename(moved)
        binding.sidecar.directory.symlink_to(moved, target_is_directory=True)
    with bind_mcp_result_adapter(binding):
        result = await _tool(workspace, native_supported=True).invoke({
            "image_paths": [str(image)], "question": "Read screenshot.",
        })
    assert not result.success
    assert result.image_content is None
