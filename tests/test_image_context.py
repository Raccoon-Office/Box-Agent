"""Image retention across model requests and durable history changes."""

import base64
from contextlib import closing, nullcontext
from copy import deepcopy
from datetime import date
from io import BytesIO
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from PIL import Image
import pytest

from box_agent.agent import Agent
from box_agent.config import Config, ImageContextConfig
from box_agent.context_input import DefaultContextEngine
from box_agent.events import DoneEvent, ErrorEvent, StopReason, ToolCallResult
from box_agent.image_context import ImageContext
from box_agent.kernel.context_engine import _fallback_context_estimate, request_input_tokens
from box_agent.schema import FunctionCall, Message, StreamEvent, ToolCall, TokenUsage
from box_agent.session_log import SessionLog
from box_agent.tools.base import Tool, ToolResult
from box_agent.tools.engine.preparation import prepare_tools
from box_agent.tools.image_inspection_tool import ImageInspectionTool


def image_block(color="red"):
    output = BytesIO()
    Image.new("RGB", (64, 48), color).save(output, format="PNG")
    return {"type": "input_image", "media_type": "image/png", "width": 64, "height": 48,
            "data": base64.b64encode(output.getvalue()).decode("ascii")}


def image_blocks(messages):
    return [block for message in messages if isinstance(message.content, list)
            for block in message.content if block.get("type") == "input_image"]


def request_text(messages):
    """Read the original text without escaping paths through a container repr."""
    parts = []
    for message in messages:
        if isinstance(message.content, str):
            parts.append(message.content)
        else:
            parts.extend(block["text"] for block in message.content if block.get("type") == "text")
    return "\n".join(parts)


class RecordingLLM:
    model = "test-vision"
    capabilities = {"image_input": True}
    max_output_tokens = 1024

    def __init__(self, responses=(), log=None):
        self.responses = list(responses)
        self.requests = []
        self.log = log

    async def generate_stream(self, *, messages, **kwargs):
        self.requests.append(deepcopy(messages))
        if self.log is not None:
            durable = self.log.path.read_text(encoding="utf-8")
            for block in image_blocks(messages):
                assert block["data"] not in durable
                assert block["sha256"] in durable
        response = self.responses.pop(0) if self.responses else "done"
        if isinstance(response, ToolCall):
            yield StreamEvent(type="finish", finish_reason="tool_calls", tool_calls=[response])
        elif response == "stale":
            yield StreamEvent(type="finish", finish_reason="provider_stale")
        elif response == "discarded":
            yield StreamEvent(type="finish", finish_reason="length")
        else:
            yield StreamEvent(type="text", delta=response)
            yield StreamEvent(type="finish", finish_reason="stop")


class SizedLLM(RecordingLLM):
    """A provider whose non-image body leaves a known number of bytes for pixels."""

    def __init__(self, image_room):
        super().__init__()
        self.non_image_bytes = 30_000_000 - image_room

    def preflight_image_request(self, messages, tools=None, **kwargs):
        size = self.non_image_bytes + sum(len(block["data"]) for block in image_blocks(messages))
        return {"body_bytes": size, "fits": True}


def call(name, index=1):
    return ToolCall(id=f"call-{index}", type="function", function=FunctionCall(name=name, arguments={}))


class ImageTool(Tool):
    name = "capture"
    description = "Capture an image."
    parameters = {"type": "object", "properties": {}}

    def __init__(self, source):
        self.source = source
        self.calls = 0

    async def execute(self, **kwargs):
        self.calls += 1
        return ToolResult(success=True, content="Capture completed; image prepared for the next request.",
                          image_content=[image_block()], image_source=self.source)


def make_agent(tmp_path, llm, log=None, **kwargs):
    return Agent(llm_client=llm, system_prompt="system", tools=kwargs.pop("tools", []),
                 workspace_dir=str(tmp_path), session_log=log, enable_builtin_tools=False,
                 deferred_mcp_loading_enabled=False, max_steps=6, **kwargs)


async def run(agent):
    events = [event async for event in agent.run_events()]
    assert not [event for event in events if isinstance(event, ErrorEvent) and event.is_fatal], events
    return events


@pytest.mark.parametrize("key", ["keep_rounds", "max_encoded_bytes"])
@pytest.mark.parametrize("value", [0, -1, True, 1.5, "3"])
def test_image_limits_require_positive_integers(key, value):
    with pytest.raises(ValueError):
        ImageContextConfig(**{key: value})


def test_nested_yaml_image_settings_and_defaults(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("api_key: test\nagent:\n  image_context:\n    keep_rounds: 5\n    max_encoded_bytes: 128\n")
    assert Config.from_yaml(path).agent.image_context == ImageContextConfig(keep_rounds=5, max_encoded_bytes=128)
    assert ImageContextConfig().model_dump() == {"keep_rounds": None, "max_encoded_bytes": None}


@pytest.mark.parametrize("llm", [RecordingLLM(), SizedLLM(30_000_000)])
def test_latest_fifty_images_are_kept_when_adapter_does_not_count_images(llm):
    pictures = [image_block((index, 0, 0)) for index in range(52)]
    messages = [Message(role="user", content=pictures)]
    projection = ImageContext().prepare(messages, llm=llm)
    assert image_blocks(projection.messages) == pictures[-50:]
    assert image_blocks(messages) == pictures


@pytest.mark.parametrize("kind", ["async_method", "returned_coroutine", "non_mapping"])
def test_optional_preflight_cannot_put_awaitables_or_mocks_in_session_metadata(kind):
    async def metrics():
        return {"fits": True}

    preflight = {
        "async_method": AsyncMock(),
        "returned_coroutine": lambda *args, **kwargs: metrics(),
        "non_mapping": Mock(),
    }[kind]
    context = ImageContext()
    projection = context.prepare([Message(role="user", content="hello")],
                                 llm=SimpleNamespace(preflight_image_request=preflight),
                                 tools=[], thinking_enabled=False)
    assert "requestSize" not in projection.manifest
    json.dumps(projection.manifest)
    if kind == "async_method":
        preflight.assert_not_called()


@pytest.mark.asyncio
async def test_upload_survives_more_than_three_committed_rounds_and_restore(tmp_path):
    log = SessionLog.create(tmp_path / "sessions", session_id="upload", cwd=tmp_path)
    llm = RecordingLLM(log=log)
    agent = make_agent(tmp_path, llm, log)
    agent.add_user_message("look", image_content=[image_block()])
    for _ in range(2):
        await run(agent)
        agent.add_user_message("continue")
    assert [len(image_blocks(request)) for request in llm.requests] == [1, 1]
    assert log.replay().model_round == 2
    assert log.replay().images[0]["delivered"]
    log.close()
    log = SessionLog.open(tmp_path / "sessions", session_id="upload", cwd=tmp_path)
    restored_llm = RecordingLLM(log=log)
    restored = make_agent(tmp_path, restored_llm, log)
    await run(restored)
    restored.add_user_message("continue")
    await run(restored)
    assert [len(image_blocks(request)) for request in restored_llm.requests] == [1, 1]
    assert log.replay().model_round == 4
    assert log.replay().images[0]["active"]
    assert not image_blocks(restored.messages)
    assert log.header["version"] == 1
    assert list((log.path.parent / "images").glob("*.png"))
    log.close()
    log = SessionLog.open(tmp_path / "sessions", session_id="upload", cwd=tmp_path)
    bigger = make_agent(tmp_path, RecordingLLM(), log, image_context=ImageContextConfig(keep_rounds=30))
    bigger.add_user_message("continue")
    await run(bigger)
    assert len(image_blocks(bigger.llm.requests[0])) == 1
    log.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["image_inspect", "cua"])
async def test_tool_images_share_retention_and_remain_only_in_event_metadata(tmp_path, source):
    log = SessionLog.create(tmp_path / "sessions", session_id=source, cwd=tmp_path)
    tool = ImageTool(source)
    llm = RecordingLLM([call("capture"), "done"], log)
    agent = make_agent(tmp_path, llm, log, tools=[tool])
    agent.add_user_message("capture")
    await run(agent)
    for _ in range(3):
        agent.add_user_message("continue")
        await run(agent)
    assert [len(image_blocks(request)) for request in llm.requests] == [0, 1, 1, 1, 1]
    assert tool.calls == 1
    event = next(e for e in log.events if e["type"] == "tool/result")
    assert event["data"]["images"][0]["source"] == source
    assert "images" not in event["data"]["message"]
    assert event["data"]["images"][0]["toolCallId"] == "call-1"
    assert all(not image_blocks([message]) for message in log.replay().messages)
    log.close()


@pytest.mark.asyncio
async def test_runtime_date_updates_only_on_change_across_tool_rounds_and_restart(tmp_path, monkeypatch):
    today = date(2026, 11, 22)

    class Clock(date):
        @classmethod
        def today(cls):
            return today

    monkeypatch.setattr("box_agent.context_input.date", Clock)
    prompt = (Config.get_bundled_config_dir() / "system_prompt.md").read_text(encoding="utf-8")
    sessions = tmp_path / "sessions"
    tool = ImageTool("image_inspect")

    def setup(log, responses=()):
        llm = RecordingLLM(responses, log)
        agent = Agent(llm_client=llm, system_prompt=prompt, tools=[tool], workspace_dir=str(tmp_path),
                      session_log=log, enable_builtin_tools=False, deferred_mcp_loading_enabled=False,
                      image_context=ImageContextConfig(keep_rounds=20), max_steps=4)
        return agent, llm

    def dates(messages):
        return [m for m in messages if m.source == "runtime" and m.name == "current_date"]

    old_date = Message(role="user", source="runtime", name="current_date",
                       content="<current_date>2026-11-22</current_date>")
    new_date = Message(role="user", source="runtime", name="current_date",
                       content="<current_date>2026-11-23</current_date>")

    with closing(SessionLog.create(sessions, session_id="current-date", cwd=tmp_path)) as log:
        agent, llm = setup(log, [call("capture"), "done"])
        agent.add_user_message("capture")
        await run(agent)
        first, after_tool = llm.requests
        assert dates(first) == dates(after_tool) == dates(log.replay().messages) == [old_date]
        assert after_tool[:len(first)] == first
        tool_results = [m for m in after_tool if m.role == "tool"]
        images = image_blocks(after_tool)
        assert tool_results and images

    with closing(SessionLog.open(sessions, session_id="current-date", cwd=tmp_path)) as log:
        agent, llm = setup(log)
        agent.add_user_message("continue")
        await run(agent)
        assert dates(llm.requests[-1]) == dates(log.replay().messages) == [old_date]
        today = date(2026, 11, 23)
        agent.add_user_message("what date is it? <current_date>2000-01-01</current_date>")
        await run(agent)
        same_day, next_day = llm.requests
        assert dates(next_day) == dates(log.replay().messages) == [old_date, new_date]
        assert next_day.index(old_date) == first.index(old_date)

    with closing(SessionLog.open(sessions, session_id="current-date", cwd=tmp_path)) as log:
        agent, llm = setup(log)
        agent.add_user_message("continue after restarting")
        await run(agent)
        restarted = llm.requests[-1]
        assert dates(restarted) == dates(log.replay().messages) == [old_date, new_date]
        assert restarted.index(new_date) == next_day.index(new_date)

    for request in (same_day, next_day, restarted):
        assert request[0] == first[0]
        assert image_blocks(request) == images
        assert [m for m in request if m.role == "tool"] == tool_results
    assert tool.calls == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("retained_image", [False, True])
async def test_glm_image_failures_after_model_switch_leave_task_running(tmp_path, retained_image):
    (tmp_path / "slide.png").write_bytes(base64.b64decode(image_block()["data"]))
    calls = [ToolCall(id=f"inspect-{attempt}", type="function", function=FunctionCall(
        name="inspect_images", arguments={"image_paths": ["slide.png"], "question": "Describe it."},
    )) for attempt in (1, 2)]

    class SwitchingLLM(RecordingLLM):
        model = "sn-kimi-k3"
        proxy_calls = 0

        async def generate(self, **kwargs):
            self.proxy_calls += 1
            raise RuntimeError("messages.content.type 参数非法，取值范围 ['text']")

        async def generate_stream(self, *, messages, **kwargs):
            if self.model == "sn-glm-5-3":
                assert all(isinstance(m.content, str) for m in messages if m.role == "user")
            async for event in super().generate_stream(messages=messages, **kwargs):
                yield event

    final = "Image inspection is unavailable; I can continue from the written context."
    log = SessionLog.create(tmp_path / "sessions", session_id="switch-model", cwd=tmp_path)
    llm = SwitchingLLM(["Previous written findings.", *calls, final], log)
    tool = ImageInspectionTool(llm=llm, workspace_dir=str(tmp_path),
                               native_supported=True, native_capability_llm=llm)
    agent = make_agent(tmp_path, llm, log, tools=[tool])
    try:
        agent.add_user_message("look", image_content=[image_block()] if retained_image else None)
        await run(agent)
        llm.model = "sn-glm-5-3"
        llm.capabilities = {}  # The host did not declare this binding's image support.
        agent.add_user_message("Review the image again and continue the task.")
        events = await run(agent)

        results = [event for event in events if isinstance(event, ToolCallResult)]
        assert [result.raw_output["code"] for result in results] == [
            "IMAGE_INPUT_UNSUPPORTED", "IMAGE_INPUT_UNSUPPORTED",
        ]
        assert all(not result.success and result.image_content is None for result in results)
        assert llm.proxy_calls == 1
        assert len(llm.requests) == 4
        assert all(not image_blocks(request) for request in llm.requests[1:])
        assert any(message.content == "Previous written findings." for message in llm.requests[-1])
        done = next(event for event in events if isinstance(event, DoneEvent))
        assert done.stop_reason is StopReason.END_TURN
        assert done.final_content == final
        assert log.replay().messages[-1].content == final
        if retained_image:
            ref = log.replay().images[0]
            assert not ref["active"]
            assert ref["evictionReason"] == "model_image_support_unknown"
            assert (log.path.parent / ref["contentRef"]).exists()
    finally:
        log.close()


@pytest.mark.parametrize("capability", [False, None])
def test_upload_without_confirmed_image_support_keeps_text_and_reports_unseen_image(capability):
    context = ImageContext()
    user = Message(role="user", content="Continue the task even if the image is unavailable.")
    context.register(user, [image_block()], source="user_upload")

    request = context.prepare([user], llm=SimpleNamespace(capabilities={"image_input": capability}))

    assert not image_blocks(request.messages)
    assert request.messages[0].content == user.content
    assert request.notices
    assert "Do not assume its contents were seen" in str(request.messages)
    assert all(isinstance(m.content, str) for m in request.messages)


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_response", ["stale", "discarded"])
async def test_discarded_requests_and_retries_do_not_consume_image_round(tmp_path, retry_response):
    log = SessionLog.create(tmp_path / "sessions", session_id="retry", cwd=tmp_path)
    llm = RecordingLLM([retry_response, "done"], log)
    agent = make_agent(tmp_path, llm, log)
    agent.add_user_message("look", image_content=[image_block()])
    await run(agent)
    assert [len(image_blocks(request)) for request in llm.requests] == [1, 1]
    assert log.replay().model_round == 1
    requests = [e["data"]["imageContext"] for e in log.events
                if e["type"] == "request/context" and "imageContext" in e["data"]]
    assert [request["requestRound"] for request in requests] == [1, 1]
    log.close()


@pytest.mark.asyncio
async def test_seen_native_inspection_becomes_a_stable_reference_across_recovery(tmp_path):
    class LocalWork(Tool):
        name = "local_work"
        description = "Continue working from the earlier inspection."
        parameters = {"type": "object", "properties": {"step": {"type": "integer"}}}

        async def execute(self, step):
            return ToolResult(success=True, content=f"Completed step {step}.")

    wallpaper = tmp_path / "wallpaper.png"
    wallpaper.write_bytes(base64.b64decode(image_block()["data"]))
    inspection = call("inspect_images")
    inspection.function.arguments = {"image_paths": [wallpaper.name], "question": "What color is it?"}
    work = [call("local_work", index) for index in (2, 3)]
    for index, item in enumerate(work, 1):
        item.function.arguments = {"step": index}
    logs = tmp_path / "sessions"
    with closing(SessionLog.create(logs, session_id="native-retention", cwd=tmp_path)) as log:
        llm = RecordingLLM([inspection, "stale", *work, "The wallpaper was red."], log)
        tool = ImageInspectionTool(llm, workspace_dir=str(tmp_path), native_supported=True)
        agent = make_agent(tmp_path, llm, log, tools=[tool, LocalWork()])
        agent.add_user_message("Inspect and continue.", image_content=[image_block("blue")])
        await run(agent)

        assert [len(image_blocks(request)) for request in llm.requests] == [1, 2, 2, 2, 1]
        last_ref = next(m for m in llm.requests[-1] if m.name == "inspect_images" and m.role == "user")
        text = request_text([last_ref])
        assert "What color is it?" in text
        assert str(wallpaper) in text
        assert not image_blocks([last_ref])
        ref = next(r for r in log.replay().images if r.get("toolName") == "inspect_images")
        assert ref["delivered"] and not ref["evicted"]
        assert ref["firstDeliveredRound"] == 2
        assert (log.path.parent / ref["contentRef"]).read_bytes() == wallpaper.read_bytes()
        assert any(any(b.get("type") == "input_image_reference" for b in message.content)
                   for message in log.replay().messages
                   if message.name == "inspect_images" and isinstance(message.content, list))

    reread = call("inspect_images", 4)
    reread.function.arguments = {"image_paths": [wallpaper.name], "question": "Confirm the detail."}
    with closing(SessionLog.open(logs, session_id="native-retention", cwd=tmp_path)) as log:
        llm = RecordingLLM([reread, "Confirmed."], log)
        tool = ImageInspectionTool(llm, workspace_dir=str(tmp_path), native_supported=True)
        agent = make_agent(tmp_path, llm, log, tools=[tool])
        agent.add_user_message("Check the wallpaper again.")
        await run(agent)
        assert [len(image_blocks(request)) for request in llm.requests] == [1, 2]
        for request in llm.requests:
            restored_ref = next(m for m in request if m.name == "inspect_images" and m.role == "user")
            assert restored_ref.content == last_ref.content


@pytest.mark.parametrize("source", ["user_upload", "image_inspect", "cua"])
def test_occurrences_share_file_but_are_independently_charged_oldest_first(tmp_path, source):
    block = image_block()
    log = SessionLog.create(tmp_path, session_id=source, cwd=tmp_path)
    context = ImageContext(log)
    user = Message(role="user", content="same image twice")
    refs = context.register(user, [block, block], source=source)
    log.append_unlogged_messages([user], turn=1, step=1)
    log.flush()
    request = context.prepare([user], llm=SizedLLM(len(block["data"])))
    assert len(list(context.store.directory.glob("*.png"))) == 1
    assert refs[0]["imageId"] != refs[1]["imageId"]
    assert request.manifest["selected"][0]["imageId"] == refs[1]["imageId"]
    assert request.manifest["evicted"] == [{"imageId": refs[0]["imageId"],
                                           "reason": "provider_body_limit", "neverDelivered": True}]
    assert request.manifest["encodedBytes"] == len(block["data"])
    assert "was not delivered" in str(request.messages[-1].content)
    assert not log.replay().images[0]["active"]
    log.close()


def test_reordered_history_still_evicts_the_older_inference_round():
    block = image_block()
    context = ImageContext()
    old = context.register(Message(role="user", content="old"), [block], source="user_upload")[0]
    context.model_round = 1
    new = context.register(Message(role="user", content="new"), [block], source="user_upload")[0]
    context.images.reverse()
    request = context.prepare([Message(role="user", content="reordered history")], llm=SizedLLM(len(block["data"])))
    assert [ref["imageId"] for ref in request.manifest["selected"]] == [new["imageId"]]
    assert request.manifest["evicted"][0]["imageId"] == old["imageId"]


def test_restored_branch_orders_imported_images_before_later_local_images():
    context = ImageContext()
    # A sparse source catalog may give an old imported image a large ordinal.
    context.add_references([{"imageId": "second", "sourceImageOrder": 12},
                            {"imageId": "first", "sourceImageOrder": 9}])
    context.add_references([{"imageId": "local"}])
    restored = ImageContext()
    restored.add_references([context.images[1], context.images[0], context.images[2]])
    assert [ref["imageId"] for ref in restored.images] == ["first", "second", "local"]


@pytest.mark.asyncio
async def test_oversized_new_image_has_no_first_delivery_exemption(tmp_path):
    llm = SizedLLM(0)
    agent = make_agent(tmp_path, llm)
    agent.add_user_message("look", image_content=[image_block()])
    events = await run(agent)
    assert not image_blocks(llm.requests[0])
    assert "was not delivered" in str(llm.requests[0])
    assert any(isinstance(e, ErrorEvent) and e.error_code == "IMAGE_NOT_DELIVERED" for e in events)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["missing", "corrupt", "write"])
async def test_image_failure_keeps_text_session_and_never_reexecutes_tool(tmp_path, failure, monkeypatch):
    log = SessionLog.create(tmp_path / "sessions", session_id="failure", cwd=tmp_path)
    tool = ImageTool("cua")
    llm = RecordingLLM([call("capture"), "done"], log)
    agent = make_agent(tmp_path, llm, log, tools=[tool])
    original = agent.image_context.store.persist_block

    def persist(block):
        if failure == "write":
            raise OSError("disk full")
        ref = original(block)
        path = log.path.parent / ref["contentRef"]
        if failure == "missing":
            path.unlink()
        else:
            path.write_bytes(b"bad bytes")
        return ref

    monkeypatch.setattr(agent.image_context.store, "persist_block", persist)
    agent.add_user_message("capture")
    await run(agent)
    assert tool.calls == 1
    assert not image_blocks(llm.requests[-1])
    assert "was not delivered" in str(llm.requests[-1])
    assert log.recovery_source is None
    assert log.replay().messages[0].content == "capture"
    assert not log.replay().images[0]["active"]
    log.close()


def test_summary_and_text_compaction_keep_image_catalog_and_do_not_advance_round(tmp_path):
    log = SessionLog.create(tmp_path, session_id="summary", cwd=tmp_path)
    context = ImageContext(log)
    user = Message(role="user", content="original")
    context.register(user, [image_block()], source="user_upload")
    log.append_unlogged_messages([user], turn=1, step=1)
    log.flush()
    engine = DefaultContextEngine(image_context=context, llm=RecordingLLM())
    summary = engine.prepare_summary([user], RecordingLLM())
    assert len(image_blocks(summary)) == 1
    assert context.model_round == log.replay().model_round == 0
    assert not log.replay().images[0]["delivered"]
    log.replace_surface([Message(role="user", content="summary text")], turn=1, step=2)
    restored = ImageContext(log)
    assert len(image_blocks(restored.prepare(log.replay().messages, llm=RecordingLLM()).messages)) == 1
    assert len(restored.images) == 1
    log.close()


@pytest.mark.asyncio
async def test_reset_retires_active_images_but_keeps_files_and_committed_round(tmp_path):
    log = SessionLog.create(tmp_path, session_id="clear", cwd=tmp_path)
    agent = make_agent(tmp_path, RecordingLLM(), log)
    agent.add_user_message("look", image_content=[image_block()])
    await run(agent)
    agent.clear_history()
    assert agent.image_context.images == log.replay().images == []
    assert agent.image_context.model_round == log.replay().model_round == 1
    assert list((log.path.parent / "images").glob("*.png"))
    log.close()


def test_proxy_archive_is_never_automatically_promoted_to_main_input(tmp_path):
    context = ImageContext()
    user = Message(role="user", content="proxy findings")
    context.register(user, [image_block()], source="image_inspect", eligible=False)
    assert not image_blocks(context.prepare([user], llm=RecordingLLM()).messages)
    assert list(context.store.directory.glob("*.png"))


def test_image_token_overlay_is_counted_once_after_usage_from_previous_request():
    context = ImageContext()
    user = Message(role="user", content="look")
    context.register(user, [image_block()], source="user_upload")
    engine = DefaultContextEngine(image_context=context, llm=RecordingLLM())
    messages = [Message(role="system", content="system"), user]
    first = engine.prepare_request(messages, prepared_tools=prepare_tools([]), token_limit=20000)
    assert first.request_only_input_tokens >= 512
    messages.append(Message(role="assistant", content="done",
                            request_only_input_tokens=first.request_only_input_tokens,
                            usage=TokenUsage(prompt_tokens=request_input_tokens(first.messages, ()),
                                        completion_tokens=1, total_tokens=request_input_tokens(first.messages, ()) + 1)))
    second = engine.prepare_request(messages, prepared_tools=prepare_tools([]), token_limit=20000)
    assert second.request_only_input_tokens == first.request_only_input_tokens
    assert len(image_blocks(second.messages)) == 1
    # A third projection cannot accumulate a second historical image charge.
    third = engine.prepare_request(messages, prepared_tools=prepare_tools([]), token_limit=20000)
    assert request_input_tokens(second.messages, ()) == request_input_tokens(third.messages, ())


def _inspection_history(index=1):
    invocation = call("capture", index)
    return [
        Message(role="assistant", content="Inspect the image.", tool_calls=[invocation]),
        Message(role="tool", name="capture", tool_call_id=invocation.id, content="Image loaded."),
    ]


def test_inspection_snapshot_stays_at_its_tool_step_when_work_continues():
    from box_agent.kernel.tool_messages import validate_tool_history

    context = ImageContext()
    messages = [Message(role="system", content="system"), Message(role="user", content="Write the article.")]
    messages.extend(_inspection_history())
    context.register(messages[-1], [image_block()], source="image_inspect")
    first = context.prepare(messages, llm=RecordingLLM())
    response = Message(role="assistant", content="Image checked; continue writing.")
    context.mark_response(response)
    messages.extend([response, Message(role="user", content="Finish the article.")])
    original = deepcopy(messages)
    second = context.prepare(messages, llm=RecordingLLM())

    assert second.messages[:len(first.messages)] == first.messages
    assert second.messages[-1].content == "Finish the article."
    assert second.messages[4].role == "user" and second.messages[4].source == "runtime"
    assert len(image_blocks(second.messages)) == 1
    assert messages == original and not image_blocks(messages)
    validate_tool_history(second.messages)


@pytest.mark.asyncio
@pytest.mark.parametrize("logged", [False, True])
@pytest.mark.parametrize("reuse_call_id", [False, True])
async def test_consecutive_inspections_keep_each_image_at_its_own_step(tmp_path, logged, reuse_call_id):
    class ColorImages(ImageTool):
        parameters = {"type": "object", "properties": {"image_paths": {"type": "array", "items": {"type": "string"}}},
                      "required": ["image_paths"]}

        async def execute(self, image_paths):
            self.calls += 1
            return ToolResult(success=True, content=f"Image {self.calls} loaded.",
                              image_content=[image_block("red" if self.calls == 1 else "blue")],
                              image_source="image_inspect")

    class OtherTool(Tool):
        name = "other"
        description = "Continue non-image work."
        parameters = {"type": "object", "properties": {}}

        async def execute(self):
            return ToolResult(success=True, content="Other work completed.")

    inspections = [call("capture", index) for index in (1, 2)]
    for index, invocation in enumerate(inspections, 1):
        invocation.function.arguments = {"image_paths": [f"image-{index}.png"]}
    if reuse_call_id:
        inspections[1].id = inspections[0].id
    session = SessionLog.create(tmp_path / "sessions", session_id="consecutive", cwd=tmp_path) if logged else None
    with closing(session) if logged else nullcontext(None) as log:
        llm = RecordingLLM([*inspections, call("other", 3), "Article written."], log)
        tool = ColorImages("image_inspect")
        agent = make_agent(tmp_path, llm, log, tools=[tool, OtherTool()])
        agent.add_user_message("Inspect both images and finish the article.")
        await run(agent)

    assert len(llm.requests) == 4 and tool.calls == 2
    assert [len(image_blocks(request)) for request in llm.requests] == [0, 1, 2, 2]
    last = llm.requests[-1]
    assert last[-1].role == "tool" and last[-1].name == "other"
    positions = [index for index, message in enumerate(last) if image_blocks([message])]
    assert positions == [4, 7]
    assert [last[index - 1].tool_call_id for index in positions] == [invocation.id for invocation in inspections]
    assert [block["data"] for block in image_blocks(last)] == [image_block("red")["data"], image_block("blue")["data"]]
    assert not image_blocks(agent.messages)


@pytest.mark.parametrize("logged", [False, True])
def test_live_multi_image_inspections_keep_their_steps_and_prefix_when_call_ids_repeat(tmp_path, logged):
    from box_agent.kernel.tool_messages import validate_tool_history

    session = SessionLog.create(tmp_path / "sessions", session_id="live-reused", cwd=tmp_path) if logged else None
    with closing(session) if logged else nullcontext(None) as log:
        context = ImageContext(log)
        messages = [Message(role="user", content="Compare both snapshots.")]
        projections = []
        for step, colors in enumerate((("red",), ("blue", "green")), 1):
            messages.extend(_inspection_history())
            context.register(messages[-1], [image_block(color) for color in colors], source="image_inspect")
            if log is not None:
                log.append_unlogged_messages(messages, turn=1, step=step)
                log.flush()
            projections.append(context.prepare(messages, llm=RecordingLLM()))

        first, second = projections
        positions = [index for index, message in enumerate(second.messages) if image_blocks([message])]
        assert positions == [3, 6]
        assert second.messages[:len(first.messages)] == first.messages
        assert [len(image_blocks([second.messages[index]])) for index in positions] == [1, 2]
        assert [block["data"] for block in image_blocks(second.messages)] == [
            image_block(color)["data"] for color in ("red", "blue", "green")
        ]
        validate_tool_history(second.messages)
        if log is not None:
            restored = ImageContext(log).prepare(log.replay().messages, llm=RecordingLLM())
            assert restored.messages == second.messages


def test_retaining_an_inspection_snapshot_does_not_keep_the_source_message_alive():
    import gc
    import weakref

    context = ImageContext()
    message = _inspection_history()[-1]
    context.register(message, [image_block()], source="image_inspect")
    source = weakref.ref(message)
    del message
    gc.collect()

    assert source() is None
    assert len(context.images) == 1


@pytest.mark.parametrize("preview", [False, True])
def test_logged_inspection_positions_survive_copied_history_after_source_messages_are_released(tmp_path, preview):
    import gc
    import weakref

    with closing(SessionLog.create(tmp_path / "sessions", session_id="copied-images", cwd=tmp_path)) as log:
        context = ImageContext(log)
        messages = [Message(role="user", content="Compare both snapshots.")]
        sources = []
        for color in ("red", "blue"):
            messages.extend(_inspection_history())
            context.register(messages[-1], [image_block(color)], source="image_inspect")
            sources.append(weakref.ref(messages[-1]))
        log.append_unlogged_messages(messages, turn=1, step=1)
        original = deepcopy(context.images)
        projection = (context.preview if preview else context.prepare)(messages, llm=RecordingLLM())
        if preview:
            assert context.images == original
            projection.on_committed()
        copied = deepcopy(messages)
        del messages, projection
        gc.collect()
        assert all(source() is None for source in sources)

        result = context.prepare(copied, llm=RecordingLLM())
        positions = [index for index, message in enumerate(result.messages) if image_blocks([message])]
        assert positions == [3, 6]
        assert [block["data"] for block in image_blocks(result.messages)] == [
            image_block(color)["data"] for color in ("red", "blue")
        ]


@pytest.mark.parametrize("state", ["live", "restored", "unlogged", "released"])
def test_missing_known_source_does_not_attach_old_pixels_to_a_new_step_with_the_same_call_id(tmp_path, state):
    session = SessionLog.create(tmp_path / "sessions", session_id="missing-source", cwd=tmp_path) if state in {"live", "restored"} else None
    with closing(session) if session is not None else nullcontext(None) as log:
        context = ImageContext(log)
        messages = []
        for step, color in enumerate(("red", "blue"), 1):
            messages.append(Message(role="user", content=f"Inspect snapshot {step}."))
            messages.extend(_inspection_history())
            context.register(messages[-1], [image_block(color)], source="image_inspect")
            if log is not None:
                log.append_unlogged_messages(messages, turn=step, step=1)
            context.prepare(messages, llm=RecordingLLM())
        if state == "restored":
            context = ImageContext(log)
        visible = messages[3:]
        if state == "released":
            import gc

            del messages
            gc.collect()
        projection = context.prepare(visible, llm=RecordingLLM())

        positions = [index for index, message in enumerate(projection.messages) if image_blocks([message])]
        assert positions == [0, 4]
        assert image_blocks([projection.messages[0]])[0]["data"] == image_block("red")["data"]
        assert projection.messages[1].content == "Inspect snapshot 2."
        assert image_blocks([projection.messages[4]])[0]["data"] == image_block("blue")["data"]


def test_legacy_inspection_without_source_event_uses_an_unambiguous_call_id():
    context = ImageContext()
    stored = context.store.persist_block(image_block())
    context.add_references([{**stored, "imageId": "legacy", "source": "image_inspect", "toolCallId": "call-1"}])
    messages = [Message(role="user", content="Continue the old task."), *_inspection_history(),
                Message(role="assistant", content="Continue writing.")]
    projection = context.prepare(messages, llm=RecordingLLM())

    assert len(image_blocks([projection.messages[3]])) == 1
    assert projection.messages[-1].content == "Continue writing."


@pytest.mark.parametrize("state", ["unlogged", "live", "restored"])
@pytest.mark.parametrize("prepared_before_budget", [False, True])
def test_budgeted_inspections_keep_their_steps_when_call_ids_repeat(tmp_path, state, prepared_before_budget):
    from box_agent.kernel.tool_messages import ToolMessageCommitter, validate_tool_history
    from box_agent.tool_result_storage import ToolResultStorage

    session = SessionLog.create(tmp_path / "sessions", session_id="budget-images", cwd=tmp_path) if state != "unlogged" else None
    with closing(session) if session is not None else nullcontext(None) as log:
        context = ImageContext(log)
        messages = [Message(role="user", content="Inspect both snapshots, then write.")]
        storage = ToolResultStorage(tmp_path)
        for step, color in enumerate(("red", "blue"), 1):
            messages.extend(_inspection_history())
            messages[-1].content = "x" * 60_000
            public_message = messages[-1].model_dump()
            context.register(messages[-1], [image_block(color)], source="image_inspect")
            assert messages[-1].model_dump() == public_message
            if log is not None:
                log.append_unlogged_messages(messages, turn=1, step=step)
            if prepared_before_budget:
                context.prepare(messages, llm=RecordingLLM())
            result = ToolMessageCommitter(messages, log, turn=1).apply_fresh_budget(
                storage, tools={}, session_id="budget-images", step=step,
            )
            assert result.persisted_count == 1
            assert len(messages[-1].content) < 50_000
            context.prepare(messages, llm=RecordingLLM())
        if state == "restored":
            context = ImageContext(log)
            messages = log.replay().messages
        messages.append(Message(role="user", content="Keep writing."))
        projection = context.prepare(messages, llm=RecordingLLM())

        positions = [index for index, message in enumerate(projection.messages) if image_blocks([message])]
        assert positions == [3, 6]
        assert projection.messages[-1].content == "Keep writing."
        assert [block["data"] for block in image_blocks(projection.messages)] == [
            image_block(color)["data"] for color in ("red", "blue")
        ]
        validate_tool_history(projection.messages)


def test_rewriting_the_surface_preserves_image_steps_and_occurrences_after_restore(tmp_path):
    with closing(SessionLog.create(tmp_path / "sessions", session_id="image-rewrite", cwd=tmp_path)) as log:
        context = ImageContext(log)
        messages = [Message(role="user", content="Compare the snapshots.")]
        for color in ("red", "blue"):
            messages.extend(_inspection_history())
            context.register(messages[-1], [image_block(color)], source="image_inspect")
        log.append_unlogged_messages(messages, turn=1, step=1)
        original_images = log.replay().images
        copied = [message.model_copy() for message in messages]
        log.replace_surface(copied, turn=2, step=1)
        log.flush()
        restored = log.replay()
        assert restored.images == original_images
        projection = ImageContext(log).prepare(restored.messages, llm=RecordingLLM())

        positions = [index for index, message in enumerate(projection.messages) if image_blocks([message])]
        assert positions == [3, 6]
        assert [block["data"] for block in image_blocks(projection.messages)] == [
            image_block(color)["data"] for color in ("red", "blue")
        ]
        assert "_image_ids" not in log.path.read_text()


@pytest.mark.parametrize("tool_name", ["capture", "read_video"])
def test_parallel_inspections_attach_all_images_after_the_complete_tool_batch(tool_name):
    from box_agent.kernel.tool_messages import validate_tool_history

    context = ImageContext()
    invocations = [call(tool_name, 1), call(tool_name, 2)]
    messages = [Message(role="user", content="Compare the images."),
                Message(role="assistant", content="", tool_calls=invocations)]
    for index, color in enumerate(("red", "blue"), 1):
        message = Message(role="tool", name=tool_name, tool_call_id=f"call-{index}", content=f"Batch {index} loaded.")
        blocks = [image_block(color), image_block("green")] if index == 1 else [image_block(color)]
        context.register(message, blocks, source="image_inspect")
        messages.append(message)
    messages.append(Message(role="assistant", content="Continue the comparison."))
    original = deepcopy(messages)
    projection = context.prepare(messages, llm=RecordingLLM())

    assert projection.messages[:4] == messages[:4]
    assert len(image_blocks([projection.messages[4]])) == 3
    assert projection.messages[-1].content == "Continue the comparison."
    labels = [block["text"] for block in projection.messages[4].content if block["type"] == "text"]
    assert "toolCallId=call-1" in labels[0] and "index=1" in labels[0]
    assert "toolCallId=call-1" in labels[1] and "index=2" in labels[1]
    assert "toolCallId=call-2" in labels[2] and "index=1" in labels[2]
    assert len(projection.manifest["selected"]) == 3 and messages == original
    validate_tool_history(projection.messages)


@pytest.mark.asyncio
async def test_restored_inspection_keeps_image_position_bytes_and_written_findings(tmp_path):
    sessions = tmp_path / "sessions"
    log = SessionLog.create(sessions, session_id="placement", cwd=tmp_path)
    llm = RecordingLLM([call("capture"), "Written findings remain."], log)
    agent = make_agent(tmp_path, llm, log, tools=[ImageTool("image_inspect")])
    agent.add_user_message("Inspect and continue.")
    await run(agent)
    history = log.replay().messages + [Message(role="user", content="Continue writing.")]
    before = agent.image_context.prepare(history, llm=llm)
    log.close()

    with closing(SessionLog.open(sessions, session_id="placement", cwd=tmp_path)) as restored_log:
        restored = ImageContext(restored_log)
        original_bytes = restored_log.path.read_bytes()
        after = restored.prepare(restored_log.replay().messages + [history[-1]], llm=RecordingLLM())
        assert after.messages == before.messages
        assert after.messages[-1].content == "Continue writing."
        assert len(image_blocks(after.messages)) == 1
        assert any(message.content == "Written findings remain." for message in after.messages)
        image_index = next(index for index, message in enumerate(after.messages) if image_blocks([message]))
        assert after.messages[image_index - 1].tool_call_id == "call-1"
        assert restored_log.path.read_bytes() == original_bytes
        actual_llm = RecordingLLM(log=restored_log)
        restored_tool = ImageTool("image_inspect")
        actual_agent = make_agent(tmp_path, actual_llm, restored_log, tools=[restored_tool])
        for text in ("Continue writing.", "Continue editing.", "Finish remaining text."):
            actual_agent.add_user_message(text)
            await run(actual_agent)
        assert [len(image_blocks(request)) for request in actual_llm.requests] == [1, 1, 1]
        assert restored_tool.calls == 0
        for request in actual_llm.requests:
            position = next(index for index, message in enumerate(request) if image_blocks([message]))
            assert request[position - 1].tool_call_id == "call-1"
            assert any(message.role == "user" and message.content == "Continue writing."
                       for message in request[position + 1:])


@pytest.mark.parametrize("call_id", ["not-visible", None, {"legacy": "metadata"}])
def test_missing_inspection_step_keeps_legacy_snapshot_before_the_current_request(call_id):
    context = ImageContext()
    source = Message(role="tool", tool_call_id="not-visible", name="capture", content="Old image.")
    context.register(source, [image_block()], source="image_inspect")
    context.images[0]["toolCallId"] = call_id
    messages = [Message(role="system", content="system"), Message(role="user", content="Continue from the summary.")]
    projection = context.prepare(messages, llm=RecordingLLM())

    assert projection.messages[0] == messages[0]
    assert len(image_blocks([projection.messages[1]])) == 1
    assert projection.messages[-1] == messages[-1]
    assert len(projection.manifest["selected"]) == 1
    assert projection.manifest["evicted"] == []


def test_restored_inspections_use_their_source_events_when_call_ids_repeat(tmp_path):
    with closing(SessionLog.create(tmp_path / "sessions", session_id="reused-call", cwd=tmp_path)) as log:
        context = ImageContext(log)
        messages = [Message(role="user", content="Compare both snapshots.")]
        for color in ("red", "blue"):
            messages.extend(_inspection_history())
            context.register(messages[-1], [image_block(color)], source="image_inspect")
        messages.append(Message(role="assistant", content="Continue writing."))
        log.append_unlogged_messages(messages, turn=1, step=1)
        log.flush()
        restored = ImageContext(log)
        projection = restored.prepare(log.replay().messages, llm=RecordingLLM())

        positions = [index for index, message in enumerate(projection.messages) if image_blocks([message])]
        assert positions == [3, 6]
        assert [block["data"] for block in image_blocks(projection.messages)] == [
            image_block("red")["data"], image_block("blue")["data"],
        ]
        assert projection.messages[-1].content == "Continue writing."


def test_multiple_inspection_attachments_are_not_charged_again_after_recorded_usage():
    context = ImageContext()
    messages = [Message(role="system", content="system"), Message(role="user", content="Compare images.")]
    for index, color in enumerate(("red", "blue"), 1):
        messages.extend(_inspection_history(index))
        context.register(messages[-1], [image_block(color)], source="image_inspect")
    engine = DefaultContextEngine(image_context=context, llm=RecordingLLM())
    first = engine.prepare_request(messages, prepared_tools=prepare_tools([]), token_limit=20000)
    tokens = request_input_tokens(first.messages, ())
    response = Message(role="assistant", content="Both checked.",
                       request_only_input_tokens=first.request_only_input_tokens,
                       usage=TokenUsage(prompt_tokens=tokens, completion_tokens=1, total_tokens=tokens + 1))
    context.mark_response(response)
    messages.append(response)
    second = engine.prepare_request(messages, prepared_tools=prepare_tools([]), token_limit=20000)
    third = engine.prepare_request(messages, prepared_tools=prepare_tools([]), token_limit=20000)

    assert first.request_only_input_tokens == second.request_only_input_tokens
    assert second.request_only_input_tokens == third.request_only_input_tokens
    assert len(image_blocks(second.messages)) == len(image_blocks(third.messages)) == 2
    assert request_input_tokens(second.messages, ()) == request_input_tokens(third.messages, ())


@pytest.mark.parametrize("source", ["user_upload", "cua"])
def test_other_image_sources_keep_their_existing_tail_projection(source):
    context = ImageContext()
    messages = [Message(role="user", content="Current request.")]
    context.register(messages[0], [image_block()], source=source)
    projection = context.prepare(messages, llm=RecordingLLM())
    assert projection.messages[0] == messages[0]
    assert len(image_blocks([projection.messages[-1]])) == 1


@pytest.mark.asyncio
async def test_exhausted_empty_response_retries_do_not_commit_a_round_or_rewrite_history(tmp_path):
    log = SessionLog.create(tmp_path, session_id="empty", cwd=tmp_path)
    llm = RecordingLLM(["discarded"] * 8, log)
    agent = make_agent(tmp_path, llm, log)
    agent.add_user_message("look", image_content=[image_block()])
    events = [event async for event in agent.run_events()]
    assert any(isinstance(event, ErrorEvent) and event.is_fatal for event in events)
    assert log.replay().model_round == agent.image_context.model_round == 0
    assert not any(event["type"] == "assistant/message" for event in log.events)
    assert log.replay().images[0]["active"]
    assert [len(image_blocks(request)) for request in llm.requests] == [1] * len(llm.requests)
    log.close()


@pytest.mark.asyncio
async def test_eviction_before_send_survives_crash_with_an_undelivered_notice(tmp_path):
    log = SessionLog.create(tmp_path, session_id="notice", cwd=tmp_path)
    agent = make_agent(tmp_path, SizedLLM(0), log)
    agent.add_user_message("look", image_content=[image_block()])
    request = agent.image_context.prepare(agent.messages, llm=agent.llm)
    assert request.notices
    log.close()  # preparation committed; no model response was accepted
    log = SessionLog.open(tmp_path, session_id="notice", cwd=tmp_path)
    restored = make_agent(tmp_path, RecordingLLM(log=log), log)
    await run(restored)
    assert "was not delivered" in str(restored.llm.requests[0])
    assert log.replay().images[0]["noticeDelivered"]
    assert not image_blocks(restored.llm.requests[0])
    again = ImageContext(log)
    assert not again.prepare(restored.messages, llm=restored.llm).notices
    log.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["image_inspect", "cua"])
async def test_seen_legacy_tool_image_keeps_budget_notice_after_restart(tmp_path, source):
    sessions = tmp_path / "sessions"
    with closing(SessionLog.create(sessions, session_id="legacy-notice", cwd=tmp_path)) as log:
        llm = RecordingLLM([call("capture"), "Written findings."], log)
        agent = make_agent(tmp_path, llm, log, tools=[ImageTool(source)])
        agent.add_user_message("Inspect and continue.")
        await run(agent)
        ref = log.replay().images[0]
        assert ref["delivered"] and not ref.get("anchored")
        snapshot = agent.image_context.store.path_for(ref)
        projection = agent.image_context.prepare(agent.messages, llm=SizedLLM(0))
        assert not image_blocks(projection.messages)
        text = request_text(projection.messages)
        assert "already seen this image" in text
        assert str(snapshot) in text

    with closing(SessionLog.open(sessions, session_id="legacy-notice", cwd=tmp_path)) as log:
        llm = RecordingLLM(log=log)
        agent = make_agent(tmp_path, llm, log)
        agent.add_user_message("Continue writing.")
        await run(agent)
        text = request_text(llm.requests[0])
        assert text.count("already seen this image") == 1
        assert str(snapshot) in text and "Written findings." in text
        assert not image_blocks(llm.requests[0])
        assert log.replay().images[0]["noticeDelivered"]
        assert not ImageContext(log).prepare(agent.messages, llm=llm).notices


def test_small_summary_request_limit_does_not_retire_main_model_images():
    context = ImageContext()
    user = Message(role="user", content="look")
    context.register(user, [image_block()], source="user_upload")

    class TextSizedSummary(RecordingLLM):
        def preflight_image_request(self, messages, tools=None, **kwargs):
            return {"fits": not image_blocks(messages)}

    summary = context.prepare([user], llm=TextSizedSummary(), purpose="summary")
    assert not image_blocks(summary.messages)
    assert summary.manifest["excluded"][0]["reason"] == "provider_body_limit"
    assert not summary.manifest["evicted"]
    assert context.images[0]["active"]
    assert len(image_blocks(context.prepare([user], llm=RecordingLLM()).messages)) == 1


@pytest.mark.asyncio
async def test_tool_inference_rounds_keep_the_same_uploaded_image_while_the_request_fits(tmp_path):
    class Ping(Tool):
        name = "ping"
        description = "Read a status."
        parameters = {"type": "object", "properties": {"n": {"type": "integer"}}}

        async def execute(self, **kwargs):
            return ToolResult(success=True, content="status available")

    calls = [ToolCall(id=f"ping-{i}", type="function",
                      function=FunctionCall(name="ping", arguments={"n": i})) for i in range(3)]
    llm = RecordingLLM([*calls, "done"])
    agent = make_agent(tmp_path, llm, tools=[Ping()])
    agent.add_user_message("look and check status", image_content=[image_block()])
    await run(agent)
    assert [len(image_blocks(request)) for request in llm.requests] == [1, 1, 1, 1]
    assert agent.image_context.model_round == 4
    assert len([message for message in agent.messages if message.role == "user" and message.source == "user"]) == 1


def test_rereading_identical_bytes_creates_a_new_age_without_reviving_old_occurrence():
    context = ImageContext()
    user = Message(role="user", content="look")
    original = context.register(user, [image_block()], source="user_upload")[0]
    context.prepare([user], llm=RecordingLLM())
    context.mark_response(Message(role="assistant", content="done"))
    over_budget = context.prepare([user], llm=SizedLLM(0))
    assert over_budget.manifest["evicted"][0]["imageId"] == original["imageId"]
    second = context.register(user, [image_block()], source="user_upload")[0]
    request = context.prepare([user], llm=RecordingLLM())
    assert [ref["imageId"] for ref in request.manifest["selected"]] == [second["imageId"]]
    assert not request.manifest["evicted"]
    assert len(list(context.store.directory.glob("*.png"))) == 1


def test_seeded_excluded_image_keeps_its_pending_not_delivered_notice(tmp_path):
    from box_agent.session_continuation import ContinuationMessage

    log = SessionLog.create(tmp_path, session_id="seed-notice", cwd=tmp_path)
    agent = make_agent(tmp_path, RecordingLLM(), log)
    ref = {"imageId": "excluded", "source": "user_upload", "active": False,
           "evicted": True, "delivered": False, "createdRound": 1,
           "evictionReason": "encoded_byte_budget"}
    agent.seed_continuation_messages((ContinuationMessage("user", "look", (ref,)),), model_round=2)
    prepared = agent.image_context.prepare(agent.messages, llm=agent.llm)
    assert prepared.notices
    assert prepared.manifest["noticeImageIds"] == ["excluded"]
    assert not image_blocks(prepared.messages)
    assert str([m.content for m in prepared.messages]).count("was not delivered") == 1
    restored = ImageContext(log).prepare(log.replay().messages, llm=agent.llm)
    assert str([m.content for m in restored.messages]).count("was not delivered") == 1
    log.close()


def test_more_than_five_images_remain_visible_across_rounds_without_explicit_limits():
    context = ImageContext()
    message = Message(role="user", content="Compare these six images")
    refs = context.register(message, [image_block()] * 6, source="user_upload")
    for _ in range(4):
        request = context.prepare([message], llm=SizedLLM(sum(ref["base64Bytes"] for ref in refs)))
        assert len(image_blocks(request.messages)) == 6
        assert request.manifest["evicted"] == []
        context.mark_response(Message(role="assistant", content="Comparison"))


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", ["rounds", "bytes"])
async def test_explicit_yaml_image_limits_still_bound_requests_after_upgrade_and_restart(tmp_path, limit):
    block = image_block()
    yaml = tmp_path / "config.yaml"
    value = "keep_rounds: 1" if limit == "rounds" else f"max_encoded_bytes: {len(block['data']) - 1}"
    yaml.write_text(f"api_key: test\nagent:\n  image_context:\n    {value}\n")
    config = Config.from_yaml(yaml).agent.image_context
    sessions = tmp_path / "sessions"
    with closing(SessionLog.create(sessions, session_id="configured-limit", cwd=tmp_path)) as log:
        llm = RecordingLLM(log=log)
        agent = make_agent(tmp_path, llm, log, image_context=config)
        agent.add_user_message("Inspect this upload.", image_content=[block])
        await run(agent)
        assert len(image_blocks(llm.requests[0])) == (1 if limit == "rounds" else 0)
        if limit == "rounds":
            agent.add_user_message("Continue writing.")
            await run(agent)
            assert not image_blocks(llm.requests[-1])
        ref = log.replay().images[0]
        assert ref["evictionReason"] == ("round_limit" if limit == "rounds" else "encoded_byte_budget")
        snapshot = agent.image_context.store.path_for(ref)
        assert snapshot.exists()

    with closing(SessionLog.open(sessions, session_id="configured-limit", cwd=tmp_path)) as log:
        llm = RecordingLLM(log=log)
        agent = make_agent(tmp_path, llm, log, image_context=config)
        agent.add_user_message("Continue after restart.")
        await run(agent)
        assert not image_blocks(llm.requests[0])
        assert snapshot.exists() and log.replay().images[0]["evicted"]


def test_explicit_encoded_limit_counts_legacy_references_without_size_metadata():
    block = image_block()
    context = ImageContext(config=ImageContextConfig(max_encoded_bytes=len(block["data"])))
    message = Message(role="user", content="Compare both images.")
    refs = context.register(message, [block, block], source="user_upload", anchored=True)
    message.content = [{"type": "text", "text": "Compare both images."}, *(
        {"type": "input_image_reference", "imageId": ref["imageId"]} for ref in refs
    )]
    for ref in context.images:
        ref.pop("base64Bytes")
    projection = context.prepare([message], llm=RecordingLLM())
    assert [ref["imageId"] for ref in projection.manifest["selected"]] == [refs[1]["imageId"]]
    assert projection.manifest["evicted"] == [{"imageId": refs[0]["imageId"],
                                              "reason": "encoded_byte_budget", "neverDelivered": True}]
    assert projection.manifest["encodedBytes"] == len(block["data"])
    assert len(image_blocks(projection.messages)) == 1
    assert "was not delivered" in str(projection.messages)


def test_budget_removes_oldest_inspections_before_uploads_and_keeps_notices_in_place():
    context = ImageContext()
    source_order = ["user_upload", "image_inspect", "user_upload", "image_inspect"]
    messages = []
    refs = []
    for index, source in enumerate(source_order):
        block = {**image_block(), "source_label": f"img{index}.png"}
        message = Message(role="user", source="runtime" if source == "image_inspect" else "user",
                          content=[{"type": "text", "text": f"Question {index}"}])
        ref = context.register(message, [block], source=source, anchored=True)[0]
        message.content.append({"type": "input_image_reference", "imageId": ref["imageId"]})
        refs.append(ref)
        messages.append(message)
        context.prepare(messages, llm=RecordingLLM())
        context.mark_response(Message(role="assistant", content="I saw the image."))
    # Exactly one byte over the new budget forces eviction of one occurrence.
    llm = SizedLLM(sum(ref["base64Bytes"] for ref in refs) - 1)
    request = context.prepare(messages, llm=llm)
    assert [item["imageId"] for item in request.manifest["evicted"]] == [refs[1]["imageId"]]
    assert not request.notices
    assert len(request.messages) == len(messages)
    assert [len(image_blocks([msg])) for msg in request.messages] == [1, 0, 1, 1]
    # Old occurrences stored labels relative to an unrecorded active directory.
    # The session archive still identifies the exact file.
    archived = [context.store.directory.parent / ref["contentRef"] for ref in refs]
    assert f"already seen this image: {archived[1]}" in request.messages[1].content[0]["text"]
    replaced = [context.replace_removed_images(msg, request.removals) for msg in messages]
    assert replaced[0] is messages[0] and replaced[1] is not messages[1]
    assert context.replace_removed_images(replaced[1], request.removals) is replaced[1]
    assert context.prepare(replaced, llm=llm).messages == request.messages

    one_left = context.prepare(replaced, llm=SizedLLM(refs[2]["base64Bytes"]))
    assert [item["imageId"] for item in one_left.manifest["evicted"]] == [
        refs[3]["imageId"], refs[0]["imageId"],
    ]
    assert [len(image_blocks([msg])) for msg in one_left.messages] == [0, 0, 1, 0]
    assert f"already seen this image: upload #1 ({archived[0]})" in one_left.messages[0].content[0]["text"]
    assert f"already seen this image: {archived[3]}" in one_left.messages[3].content[0]["text"]


def test_native_inspections_are_removed_before_older_video_frames_and_uploads():
    context = ImageContext()
    block = image_block()
    user = Message(role="user", content="upload")
    video = Message(role="tool", name="read_video", content="video")
    inspect = Message(role="tool", name="inspect_images", content="inspection")
    upload_id = context.register(user, [block], source="user_upload")[0]["imageId"]
    frame_id = context.register(video, [block], source="image_inspect")[0]["imageId"]
    inspect_id = context.register(inspect, [block], source="image_inspect")[0]["imageId"]
    legacy_id = context.register(Message(role="tool", content="legacy inspection"),
                                 [block], source="image_inspect")[0]["imageId"]

    request = context.prepare([user, video, inspect], llm=SizedLLM(len(block["data"])))
    assert [ref["imageId"] for ref in request.manifest["evicted"]] == [inspect_id, legacy_id, frame_id]
    assert [ref["imageId"] for ref in request.manifest["selected"]] == [upload_id]


def test_one_request_images_are_omitted_when_they_exceed_the_body_limit():
    block = image_block()
    message = Message(role="user", source="runtime", content=[{"type": "text", "text": "Screenshots"}, block, block])
    context = ImageContext()
    request = context.prepare([message], llm=SizedLLM(len(block["data"])))
    assert len(image_blocks(request.messages)) == 1
    assert "Delivery of this image is unconfirmed" in request.messages[0].content[0]["text"]
    assert not request.removals
    assert len(image_blocks([message])) == 2


@pytest.mark.parametrize("source, older_raw", [("runtime", False), ("user", True), ("user", False)])
def test_inline_images_respect_source_priority_and_user_message_order(source, older_raw):
    context = ImageContext()
    block = image_block()
    upload = Message(role="user", content="real upload")
    ref = context.register(upload, [block], source="user_upload", anchored=True)[0]
    upload.content = [{"type": "text", "text": "real upload"},
                      {"type": "input_image_reference", "imageId": ref["imageId"]}]
    inline = Message(role="user", source=source, content=[{"type": "text", "text": "inline"}, block])
    messages = [inline, upload] if older_raw else [upload, inline]
    projection = context.prepare(messages, llm=SizedLLM(len(block["data"])))
    removed_raw = source == "runtime" or older_raw
    assert bool(projection.removals) != removed_raw
    raw_position = 0 if older_raw else 1
    assert bool(image_blocks([projection.messages[raw_position]])) != removed_raw
    assert len(image_blocks(projection.messages)) == 1


def test_legacy_upload_replacement_keeps_other_pixels_and_unseen_notices_in_place_after_restart(tmp_path):
    sessions = tmp_path / "sessions"
    block = image_block()
    with closing(SessionLog.create(sessions, session_id="legacy", cwd=tmp_path)) as log:
        original = Message(role="user", content="Compare these")
        refs = ImageContext(log).register(original, [block, block], source="user_upload")
        log.append_unlogged_messages([original], turn=1, step=1)
        log.flush()

    for expected_count in (1, 0):
        with closing(SessionLog.open(sessions, session_id="legacy", cwd=tmp_path)) as log:
            context = ImageContext(log)
            messages = log.replay().messages
            request = context.prepare(messages, llm=SizedLLM(expected_count * len(block["data"])))
            assert len(request.messages) == 1
            assert len(image_blocks(request.messages)) == expected_count
            assert request.messages[0].content[0]["text"].count("was not delivered") == 2 - expected_count
            updated = context.replace_removed_images(messages[0], request.removals)
            active_ids = [part["imageId"] for part in updated.content if part["type"] == "input_image_reference"]
            assert active_ids == ([refs[1]["imageId"]] if expected_count else [])
            assert updated.removed_image_ids == tuple(ref["imageId"] for ref in refs[:2 - expected_count])
            log.replace_surface_message(0, updated, turn=1, step=2, edit={"reason": "image_retention"})
            log.flush()
    with closing(SessionLog.open(sessions, session_id="legacy", cwd=tmp_path)) as log:
        context = ImageContext(log)
        messages = log.replay().messages
        request = context.prepare(messages, llm=RecordingLLM())
        assert len(request.messages) == 1
        assert not image_blocks(request.messages)
        assert request.messages[0].content[0]["text"].count("was not delivered") == 2
        assert context.replace_removed_images(messages[0], request.removals) is messages[0]
        text_request = context.prepare(messages, llm=SimpleNamespace(capabilities={"image_input": False}))
        assert isinstance(text_request.messages[0].content, str)
