"""Exercise image inspection through the SDK, loopback HTTP, and Session Log replay."""

import base64
from collections import deque
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from threading import Thread
from types import SimpleNamespace

from PIL import Image
import pytest

from box_agent.agent import Agent
from box_agent.api.input import UserInput
from box_agent.events import DoneEvent, ErrorEvent, StopReason
from box_agent.llm.llm_wrapper import LLMClient
from box_agent.schema import LLMProvider
from box_agent.session_log import SessionLog
from box_agent.tools.setup import add_workspace_tools
from tests.test_image_inspection_tool import ToolConfig
from tests.test_image_request_limits import reply


PROXY_FINDING = "The chart has a green legend."
TOOL_HEADER = "[Host tool result: inspect_images. Agent self-check, not a user request.]\n"
NATIVE_PROMPT = TOOL_HEADER + "Question: "


@pytest.fixture
def provider(tmp_path, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("PLAYWRIGHT_BROWSERS_PATH", raising=False)
    monkeypatch.delenv("BOX_AGENT_SKILL_TOOLS_ROOT", raising=False)
    scripted = SimpleNamespace(main=[], proxy=[], steps=deque(), sizes=[])

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            size = int(self.headers["Content-Length"])
            body = json.loads(self.rfile.read(size))
            scripted.sizes.append(size)
            if body["model"] == "fixture-proxy":
                scripted.proxy.append(body)
                response = reply(PROXY_FINDING)
            elif body.get("stream"):
                scripted.main.append(body)
                step = scripted.steps.popleft() if scripted.steps else "Done."
                if callable(step):
                    step = step(body)
                response = (reply(stream=True, tools=step) if isinstance(step, list)
                            else reply(step, stream=True))
            else:
                response = reply('{"continue":false}')
            self.send_response(200)
            self.send_header("Content-Type", response.headers["Content-Type"])
            self.send_header("Content-Length", str(len(response.content)))
            self.end_headers()
            self.wfile.write(response.content)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        scripted.url = f"http://127.0.0.1:{server.server_port}/v1"
        try:
            yield scripted
        finally:
            server.shutdown()
            thread.join()


def _model(provider, vision, *, max_request_body_bytes=None, model="fixture-main"):
    llm = LLMClient(provider=LLMProvider.OPENAI, api_base=provider.url, api_key="test",
                    model=model, max_output_tokens=1000,
                    max_request_body_bytes=max_request_body_bytes)
    llm.auto_model_candidates = (
        {"model": llm.model, "tags": ["vision" if vision else "code"], "abilityLevel": 4},
        {"model": "fixture-proxy", "tags": ["vision"], "abilityLevel": 5},
    )
    return llm


def _agent(workspace, llm, log, *, image_context=None):
    tools = []
    add_workspace_tools(tools, ToolConfig(), workspace, allow_full_access=False, llm=llm,
                        output=lambda *_: None)
    inspector = next(tool for tool in tools if tool.name == "inspect_images")
    return Agent(llm_client=llm, system_prompt="Inspect the supplied images.", tools=[inspector],
                 session_log=log, workspace_dir=str(workspace), enable_builtin_tools=False,
                 deferred_mcp_loading_enabled=False, max_steps=4, image_context=image_context)


def _tool_call(call_id, name, arguments, *, index=0):
    return [{"index": index, "id": call_id, "type": "function", "function": {
        "name": name, "arguments": json.dumps(arguments),
    }}]


def _call(call_id, paths, question, *, index=0, overview=None):
    arguments = {"image_paths": paths, "question": question}
    if overview is not None:
        arguments["overview"] = overview
    return _tool_call(call_id, "inspect_images", arguments, index=index)


def _png(color, size=8):
    buffer = io.BytesIO()
    Image.new("RGB", (size, size), color).save(buffer, format="PNG", compress_level=0)
    return buffer.getvalue()


def _upload(prompt, *images):
    blocks = ({"type": "image", "mimeType": "image/png", "data": base64.b64encode(png).decode("ascii")}
              for png in images)
    return UserInput(({"type": "text", "text": prompt}, *blocks))


def _urls(messages):
    return [block["image_url"]["url"] for msg in messages if isinstance(msg.get("content"), list)
            for block in msg["content"] if block["type"] == "image_url"]


def _text(message):
    content = message["content"]
    return content if isinstance(content, str) else "\n".join(
        block["text"] for block in content if block["type"] == "text"
    )


def _wire_url(png):
    return "data:image/png;base64," + base64.b64encode(png).decode("ascii")


def _assert_seen_notice(text):
    notice = text.lower()
    assert "media removed: request limit." in notice
    assert "you have already seen this image" in notice
    assert "your earlier conclusions still stand" in notice
    assert notice.count("re-read only") == 1


def _assert_unseen_notice(text):
    notice = text.lower()
    assert "media removed: request limit." in notice
    assert "was not delivered" in notice and "you have not seen this image" in notice
    assert "already seen" not in notice and "earlier conclusions" not in notice
    assert notice.count("re-read only") == 1


async def _run(agent):
    events = [event async for event in agent.run_events(artifact_detection_enabled=False)]
    assert not [event for event in events if isinstance(event, ErrorEvent) and event.is_fatal]
    assert [event.stop_reason for event in events if isinstance(event, DoneEvent)] == [StopReason.END_TURN]


@pytest.mark.asyncio
async def test_text_only_main_receives_proxy_answer_as_ordinary_tool_result(tmp_path, provider):
    question = "What color is the legend?"
    raw = _png("green")
    (tmp_path / "chart.png").write_bytes(raw)
    provider.steps.extend([_call("read", ["chart.png"], question), "Green."])
    llm = _model(provider, vision=False)
    try:
        with closing(SessionLog.create(tmp_path / "logs", session_id="proxy", cwd=tmp_path)) as log:
            agent = _agent(tmp_path, llm, log)
            agent.add_user_message("Inspect the chart.")
            await _run(agent)
            assert not any(ref.get("active") or ref.get("eligible") for ref in log.replay().images)
            assert not any(m.source == "runtime" and NATIVE_PROMPT in str(m.content)
                           for m in log.replay().messages)
    finally:
        await llm.aclose()

    first, after_inspect = provider.main
    schema = next(t["function"]["parameters"] for t in first["tools"]
                  if t["function"]["name"] == "inspect_images")
    assert "question" in schema["properties"] and "strategy" not in schema["properties"]
    proxy_request, = provider.proxy
    assert _urls(proxy_request["messages"]) == [_wire_url(raw)]
    assert any(question in _text(m) for m in proxy_request["messages"])
    assert all(not _urls(request["messages"]) for request in provider.main)
    tool, = [m for m in after_inspect["messages"] if m["role"] == "tool"]
    assert tool["tool_call_id"] == "read" and tool["content"] == PROXY_FINDING


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy, vision", [("proxy", True), ("native", False), ("native", True)])
async def test_legacy_explicit_recipient_is_preserved_at_the_provider_boundary(tmp_path, provider, strategy, vision):
    raw = _png("green")
    (tmp_path / "chart.png").write_bytes(raw)
    provider.steps.extend([_tool_call("read", "inspect_images", {
        "image_paths": ["chart.png"], "instruction": "Describe the chart.", "strategy": strategy,
    }), "Finished."])
    llm = _model(provider, vision=vision)
    proxy_llm = _model(provider, vision=True, model="fixture-proxy")
    try:
        with closing(SessionLog.create(tmp_path / "logs", session_id="legacy-recipient", cwd=tmp_path)) as log:
            agent = _agent(tmp_path, llm, log)
            inspector = agent.tools["inspect_images"]
            inspector._proxy_llm_resolver = lambda: proxy_llm
            agent.add_user_message("Inspect the chart using the requested recipient.")
            await _run(agent)
    finally:
        await llm.aclose()
        await proxy_llm.aclose()
    first, after = provider.main
    schema = next(tool["function"]["parameters"] for tool in first["tools"]
                  if tool["function"]["name"] == "inspect_images")
    assert set(schema["properties"]) == {"image_paths", "question", "overview"}
    if strategy == "proxy":
        proxy, = provider.proxy
        assert _urls(proxy["messages"]) == [_wire_url(raw)]
        assert all(not _urls(request["messages"]) for request in provider.main)
    elif vision:
        assert not provider.proxy and _urls(after["messages"]) == [_wire_url(raw)]
    else:
        assert not provider.proxy and all(not _urls(request["messages"]) for request in provider.main)
        assert any("IMAGE_NATIVE_UNSUPPORTED" in _text(message)
                   for message in after["messages"] if message["role"] == "tool")


@pytest.mark.asyncio
async def test_native_hard_limit_edits_oldest_inspection_before_replay_window_ends(tmp_path, provider):
    filenames = [f"page-{i}.png" for i in range(6)]
    pages = [_png((i, 128, 0), 128) for i in range(6)]
    for name, png in zip(filenames, pages):
        (tmp_path / name).write_bytes(png)
    upload = _png("blue", 128)
    first_question = "Read five pages."
    provider.steps.extend([
        _call("first", filenames[:5], first_question, overview=False),
        _call("last", filenames[5:], "Read the next page.", overview=False),
        "Page five has a green legend.",
        "I still have the written findings.",
    ])
    logs = tmp_path / "logs"
    llm = _model(provider, vision=True, max_request_body_bytes=449_000)
    try:
        with closing(SessionLog.create(logs, session_id="native", cwd=tmp_path)) as log:
            agent = _agent(tmp_path, llm, log)
            agent.add_user_message(_upload("Compare these pages with my original.", upload))
            await _run(agent)
            assert log.replay().messages == agent.messages[1:]
            edits = [e["surfaceOp"] for e in log.events if isinstance(e.get("surfaceOp"), dict)]
            assert len(edits) == 1 and edits[0]["op"] == "replace"
            assert edits[0]["start"] == edits[0]["end"]
        # Replay must continue from session-owned snapshots after the originals move.
        for path in filenames:
            (tmp_path / path).unlink()
        with closing(SessionLog.open(logs, session_id="native", cwd=tmp_path)) as restored:
            continued = _agent(tmp_path, llm, restored)
            continued.add_user_message("Recall the findings.")
            await _run(continued)
            assert len([e for e in restored.events if isinstance(e.get("surfaceOp"), dict)]) == 1
    finally:
        await llm.aclose()

    assert not provider.proxy
    initial, inspected, after_overflow, resumed = [r["messages"] for r in provider.main]
    assert _urls(initial) == [_wire_url(upload)]
    assert _urls(inspected) == [_wire_url(png) for png in (upload, *pages[:5])]
    assert len(_urls(inspected)) == 6
    assert max(provider.sizes) <= 449_000
    index = next(i for i, m in enumerate(inspected) if m.get("tool_call_id") == "first")
    receipt = inspected[index]["content"]
    assert receipt.splitlines() == [
        "Image files read:",
        *(str(tmp_path / name) for name in filenames[:5]),
        "Mode: native image input; this tool produced no OCR or textual descriptions.",
        "See the next message for the image content.",
    ]
    attachment = inspected[index + 1]
    assert attachment["role"] == "user"
    assert attachment["content"][0] == {"type": "text", "text": NATIVE_PROMPT + first_question}
    assert _urls([attachment]) == [_wire_url(png) for png in pages[:5]]
    assert after_overflow[:index + 1] == inspected[:index + 1]
    edited = after_overflow[index + 1]
    assert _urls([edited]) == [_wire_url(png) for png in pages[1:5]]
    note = _text(edited)
    _assert_seen_notice(note)
    assert note.startswith(NATIVE_PROMPT + first_question)
    assert f"You have already seen this image: {tmp_path / filenames[0]}." in note
    assert _urls(after_overflow) == [_wire_url(png) for png in (upload, *pages[1:])]
    assert resumed[:index + 1] == after_overflow[:index + 1]
    assert _urls(resumed) == [_wire_url(upload), _wire_url(pages[5])]
    resumed_note = _text(resumed[index + 1])
    assert resumed_note.startswith(TOOL_HEADER) and first_question not in resumed_note
    assert all(str(tmp_path / name) in resumed_note for name in filenames[:5])
    assert "You have already seen this image" in resumed_note
    assert "Earlier visual inspection" in resumed_note


@pytest.mark.asyncio
async def test_rewriting_and_reinspecting_a_file_preserves_each_native_message_through_resume(tmp_path, provider):
    path = tmp_path / "slide.png"
    blue, red = _png("blue"), _png("red")
    path.write_bytes(blue)
    original_question = "What was the original background?"
    new_question = "What is the updated background?"
    provider.steps.extend([
        _call("original", [path.name], original_question), "It was blue.",
        "The original was blue.",
        _call("updated", [path.name], new_question), "It is now red.",
        "It changed from blue to red.",
    ])
    logs = tmp_path / "logs"
    llm = _model(provider, vision=True)
    try:
        with closing(SessionLog.create(logs, session_id="versions", cwd=tmp_path)) as log:
            agent = _agent(tmp_path, llm, log)
            agent.add_user_message("Inspect the original slide.")
            await _run(agent)
            original_history = log.replay().messages

            path.write_bytes(red)
            agent.add_user_message("Recall the original without reopening it.")
            await _run(agent)
            agent.add_user_message("Inspect the updated slide.")
            await _run(agent)
            replay = log.replay()
            assert replay.messages[:len(original_history)] == original_history
            assert [m.tool_call_id for m in replay.messages if m.source == "runtime"
                    and m.name == "inspect_images"] == ["original", "updated"]
            assert [(log.path.parent / ref["contentRef"]).read_bytes() for ref in replay.images] == [blue, red]
        with closing(SessionLog.open(logs, session_id="versions", cwd=tmp_path)) as restored:
            assert restored.replay().messages == replay.messages
            continued = _agent(tmp_path, llm, restored)
            continued.add_user_message("Compare the two versions.")
            await _run(continued)
    finally:
        await llm.aclose()

    _, original, recall, before_reread, updated, resumed = [r["messages"] for r in provider.main]
    first = next(i for i, m in enumerate(original) if m.get("tool_call_id") == "original") + 1
    assert original[first]["role"] == "user" and _text(original[first]) == NATIVE_PROMPT + original_question
    assert _urls([original[first]]) == [_wire_url(blue)]
    assert recall[:len(original)] == original
    assert _urls(recall) == [_wire_url(blue)]
    assert before_reread[:first] == original[:first]
    assert not _urls(before_reread)
    old_reference = _text(before_reread[first])
    assert original_question not in old_reference and str(path) in old_reference
    assert updated[:len(before_reread)] == before_reread
    second = next(i for i, m in enumerate(updated) if m.get("tool_call_id") == "updated") + 1
    assert updated[second]["role"] == "user" and _text(updated[second]) == NATIVE_PROMPT + new_question
    assert _urls([updated[second]]) == [_wire_url(red)]
    assert _urls(updated) == [_wire_url(red)]
    assert resumed[:len(updated)] == updated
    assert "It was blue." in [_text(message) for message in resumed if message["role"] == "assistant"]


@pytest.mark.asyncio
async def test_fully_evicted_seen_inspection_starts_with_question_and_keeps_absolute_path(tmp_path, provider):
    question = "What color is the chart?"
    path = tmp_path / "charts" / "sales.png"
    path.parent.mkdir()
    chart = _png("green", 128)
    path.write_bytes(chart)
    upload = _png("blue", 128)
    provider.steps.extend([
        _call("chart", ["charts/sales.png"], question, overview=False), "It is green.", "Done.",
    ])
    llm = _model(provider, vision=True, max_request_body_bytes=95_000)
    try:
        with closing(SessionLog.create(tmp_path / "logs", session_id="seen", cwd=tmp_path)) as log:
            agent = _agent(tmp_path, llm, log)
            agent.add_user_message("Inspect the sales chart.")
            await _run(agent)
            agent.add_user_message(_upload("Compare it to my upload.", upload))
            await _run(agent)
            replay = log.replay()
            assert replay.messages == agent.messages[1:]
    finally:
        await llm.aclose()

    _, inspected, after = [r["messages"] for r in provider.main]
    index = next(i for i, m in enumerate(inspected) if m.get("tool_call_id") == "chart") + 1
    assert _urls([inspected[index]]) == [_wire_url(chart)]
    assert _urls(after) == [_wire_url(upload)]
    note = _text(after[index])
    archived, = [m for m in replay.messages if m.source == "runtime" and m.name == "inspect_images"]
    assert TOOL_HEADER + _text(archived.model_dump()) == note
    assert note.startswith(f"{NATIVE_PROMPT}{question}\n\n[Media removed: request limit.")
    assert f"You have already seen this image: {path}." in note
    _assert_seen_notice(note)


@pytest.mark.asyncio
async def test_30mb_wire_limit_removes_an_older_real_upload_when_only_two_images_exist(
    tmp_path, provider,
):
    first, second = _png("blue", 2024), _png("red", 2024)
    combined_base64_bytes = sum(4 * ((len(png) + 2) // 3) for png in (first, second))
    assert combined_base64_bytes > 30 * 1024 * 1024
    provider.steps.extend(["The first image is blue.", "The second image is red."])
    llm = _model(provider, vision=True)
    try:
        with closing(SessionLog.create(tmp_path / "logs", session_id="uploads", cwd=tmp_path)) as log:
            agent = _agent(tmp_path, llm, log)
            agent.add_user_message(_upload("Remember the first color.", first))
            await _run(agent)
            agent.add_user_message(_upload("Compare with the second.", second))
            await _run(agent)
            assert log.replay().messages == agent.messages[1:]
    finally:
        await llm.aclose()

    before, after = [r["messages"] for r in provider.main]
    assert max(provider.sizes) <= 30_000_000
    assert _urls(before) == [_wire_url(first)]
    assert _urls(after) == [_wire_url(second)]
    old_upload = next(m for m in after if "Remember the first color." in _text(m))
    _assert_seen_notice(_text(old_upload))
    assert any(m.get("content") == "The first image is blue." for m in after)


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", ["rounds", "bytes"])
async def test_explicit_image_limits_bound_real_uploads_at_the_provider_boundary(tmp_path, provider, limit):
    from box_agent.config import ImageContextConfig

    raw = _png("blue")
    config = (ImageContextConfig(keep_rounds=1) if limit == "rounds" else
              ImageContextConfig(max_encoded_bytes=4 * ((len(raw) + 2) // 3) - 1))
    provider.steps.extend(["Initial response.", "Continue from the written findings."])
    llm = _model(provider, vision=True)
    try:
        with closing(SessionLog.create(tmp_path / "logs", session_id="explicit-limit", cwd=tmp_path)) as log:
            agent = _agent(tmp_path, llm, log, image_context=config)
            agent.add_user_message(_upload("Inspect this image.", raw))
            await _run(agent)
            if limit == "rounds":
                agent.add_user_message("Continue without rereading.")
                await _run(agent)
            ref, = log.replay().images
            assert ref["evictionReason"] == ("round_limit" if limit == "rounds" else "encoded_byte_budget")
            assert log.replay().messages == agent.messages[1:]
    finally:
        await llm.aclose()
    assert not provider.proxy
    assert [_urls(request["messages"]) for request in provider.main] == (
        [[_wire_url(raw)], []] if limit == "rounds" else [[]]
    )


@pytest.mark.asyncio
async def test_first_request_identifies_unseen_images_on_the_original_upload(tmp_path, provider):
    prompt = "Inspect the images I just uploaded."
    images = [_png(color, 128) for color in ("blue", "green", "red")]
    llm = _model(provider, vision=True, max_request_body_bytes=95_000)
    try:
        with closing(SessionLog.create(tmp_path / "logs", session_id="batch-upload", cwd=tmp_path)) as log:
            agent = _agent(tmp_path, llm, log)
            agent.add_user_message(_upload(prompt, *images))
            await _run(agent)
            replay = log.replay()
            assert replay.messages == agent.messages[1:]
    finally:
        await llm.aclose()

    request, = provider.main
    message, = [m for m in request["messages"] if m["role"] == "user" and prompt in _text(m)]
    assert _urls([message]) == [_wire_url(images[-1])]
    assert [ref["delivered"] for ref in replay.images] == [False, False, True]
    note = _text(message)
    original, = [m for m in replay.messages if m.input_facts]
    assert note == original.content
    for number, unseen in enumerate(replay.images[:2], start=1):
        assert f"upload #{number} ({log.path.parent / unseen['contentRef']})" in note
    assert replay.images[-1]["contentRef"] not in note
    _assert_unseen_notice(note)


@pytest.mark.asyncio
async def test_large_seen_inspection_batch_uses_references_on_the_next_wire_request(tmp_path, provider):
    paths = ["red.png", "blue.png"]
    originals = [_png(color, 640) for color in ("red", "blue")]
    for name, data in zip(paths, originals):
        (tmp_path / name).write_bytes(data)
    assert sum(len(base64.b64encode(data)) for data in originals) > 2_000_000
    provider.steps.extend([
        _call("inspect-batch", paths, "Compare the two colors.", overview=False),
        "The first image is red and the second is blue.",
        "I continued from those findings.",
        "I finished the work.",
    ])
    llm = _model(provider, vision=True)
    try:
        with closing(SessionLog.create(tmp_path / "logs", session_id="seen-batch", cwd=tmp_path)) as log:
            agent = _agent(tmp_path, llm, log)
            for prompt in ("Read the images.", "Continue working.", "Finish writing."):
                agent.add_user_message(prompt)
                await _run(agent)

            first, delivered, after_budget, later = [request["messages"] for request in provider.main]
            assert not _urls(first)
            assert _urls(delivered) == [_wire_url(data) for data in originals]
            assert not _urls(after_budget) and not _urls(later)
            index = next(i for i, message in enumerate(delivered) if _urls([message]))
            reference = _text(after_budget[index])
            assert _text(later[index]) == reference
            assert reference.startswith(TOOL_HEADER) and "Compare the two colors." not in reference
            assert all(str(tmp_path / path) in reference for path in paths)
            assert "The first image is red and the second is blue." in [
                _text(message) for message in after_budget if message["role"] == "assistant"
            ]
            assert provider.sizes[1] - provider.sizes[2] > 2_000_000
            replay = log.replay()
            assert len(replay.images) == 2
            assert all(ref["delivered"] and ref["active"] for ref in replay.images)
            assert all((log.path.parent / ref["contentRef"]).is_file() for ref in replay.images)
    finally:
        await llm.aclose()


@pytest.mark.asyncio
async def test_upload_keeps_distinct_seen_and_unseen_notices_through_later_requests_and_resume(
    tmp_path, provider,
):
    prompt = "Read my first batch of uploads."
    first, second, third = [_png(color, 128) for color in ("blue", "green", "red")]
    provider.steps.extend(["The second image is green.", "The newest image is red.",
                           "I recall both colors.", "I still recall both colors."])
    logs = tmp_path / "logs"
    llm = _model(provider, vision=True, max_request_body_bytes=95_000)
    try:
        with closing(SessionLog.create(logs, session_id="mixed-delivery", cwd=tmp_path)) as log:
            agent = _agent(tmp_path, llm, log)
            agent.add_user_message(_upload(prompt, first, second))
            await _run(agent)
            agent.add_user_message(_upload("Read my next image.", third))
            await _run(agent)
            agent.add_user_message("Recall the colors.")
            await _run(agent)
            replay = log.replay()
            assert replay.messages == agent.messages[1:]
        with closing(SessionLog.open(logs, session_id="mixed-delivery", cwd=tmp_path)) as restored:
            assert restored.replay().messages == replay.messages
            continued = _agent(tmp_path, llm, restored)
            continued.add_user_message("Which colors do you remember?")
            await _run(continued)
    finally:
        await llm.aclose()

    initial, after_eviction, following, resumed = [request["messages"] for request in provider.main]
    assert max(provider.sizes) <= 95_000
    assert _urls(initial) == [_wire_url(second)]
    assert _urls(after_eviction) == [_wire_url(third)]
    index = next(i for i, m in enumerate(initial) if m["role"] == "user" and prompt in _text(m))
    _assert_unseen_notice(_text(initial[index]))
    note = _text(after_eviction[index])
    original, = [m for m in replay.messages if m.role == "user" and m.content.startswith(prompt)]
    assert original.content == note
    assert [ref["delivered"] for ref in replay.images] == [False, True, True]
    entries = [line.lower() for line in note.splitlines() if "media removed: request limit." in line.lower()]
    unseen, seen = entries
    assert f"upload #1 ({log.path.parent / replay.images[0]['contentRef']})".lower() in unseen
    assert "was not delivered" in unseen and "you have not seen this image" in unseen
    assert "already seen" not in unseen and "earlier conclusions" not in unseen
    assert f"upload #2 ({log.path.parent / replay.images[1]['contentRef']})".lower() in seen
    assert "you have already seen this image" in seen and "your earlier conclusions still stand" in seen
    assert "not delivered" not in seen and "not seen" not in seen
    assert note.lower().count("re-read only") == 1
    assert following[:len(after_eviction)] == after_eviction
    assert resumed[:len(following)] == following


@pytest.mark.asyncio
async def test_same_batch_inspections_identify_unseen_images_on_their_own_runtime_user_messages(tmp_path, provider):
    paths = ["a.png", "b.png", "c.png", "d.png"]
    images = [_png(color, 128) for color in ("blue", "green", "red", "purple")]
    for name, png in zip(paths, images):
        (tmp_path / name).write_bytes(png)
    questions = ["What is shown in the first pair?", "What is shown in the second pair?"]
    provider.steps.append([
        *_call("first", paths[:2], questions[0], overview=False),
        *_call("second", paths[2:], questions[1], index=1, overview=False),
    ])
    llm = _model(provider, vision=True, max_request_body_bytes=95_000)
    try:
        with closing(SessionLog.create(tmp_path / "logs", session_id="batch-inspect", cwd=tmp_path)) as log:
            agent = _agent(tmp_path, llm, log)
            agent.add_user_message("Inspect both pairs of images.")
            await _run(agent)
            replay = log.replay()
            assert replay.messages == agent.messages[1:]
    finally:
        await llm.aclose()

    initial, final = provider.main
    assert not _urls(initial["messages"])
    messages = final["messages"]
    start = next(i for i, m in enumerate(messages) if m.get("tool_call_id") == "first")
    receipts = messages[start:start + 2]
    assert [(m["role"], m["tool_call_id"]) for m in receipts] == [("tool", "first"), ("tool", "second")]
    first, second = messages[start + 2:start + 4]
    assert first["role"] == second["role"] == "user"
    assert not _urls([first]) and _urls([second]) == [_wire_url(images[-1])]
    archived = [m for m in replay.messages if m.source == "runtime" and m.name == "inspect_images"]
    assert [_text({"content": m.model_content()}) for m in archived] == [_text(first), _text(second)]
    assert _text(first).startswith(f"{NATIVE_PROMPT}{questions[0]}\n\n[Media removed: request limit.")
    assert _text(second).startswith(NATIVE_PROMPT + questions[1])
    for index, (message, omitted) in enumerate(((first, paths[:2]), (second, paths[2:3]))):
        note = _text(message)
        assert f"Question: {questions[index]}" in note
        for path in paths:
            assert (str(tmp_path / path) in note) == (path in omitted)
        _assert_unseen_notice(note)


@pytest.mark.asyncio
async def test_native_preview_defaults_to_jpeg_and_can_reread_the_original_png(tmp_path, provider):
    raw = _png("orange", 640)
    path = tmp_path / "badge.png"
    path.write_bytes(raw)
    provider.steps.extend([
        _call("preview", [path.name], "What color is the badge?"),
        "It is orange.",
        _call("exact", [path.name], "Check the exact pixels.", overview=False),
        "I checked the original.",
    ])
    llm = _model(provider, vision=True)
    try:
        with closing(SessionLog.create(tmp_path / "logs", session_id="preview", cwd=tmp_path)) as log:
            agent = _agent(tmp_path, llm, log)
            agent.add_user_message("Look at the badge.")
            await _run(agent)
            agent.add_user_message("Read the exact pixels.")
            await _run(agent)
    finally:
        await llm.aclose()

    _, preview, _, exact = [request["messages"] for request in provider.main]
    view, = _urls(preview)
    assert view.startswith("data:image/jpeg;base64,")
    with Image.open(io.BytesIO(base64.b64decode(view.split(",", 1)[1]))) as received:
        assert received.size == (640, 640)
    assert any("overview=false" in _text(m) for m in preview if m["role"] == "tool")
    assert _urls(exact) == [_wire_url(raw)]
    assert provider.sizes[1] < provider.sizes[3]
    assert path.read_bytes() == raw


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [2, 3])
async def test_acp_calls_inspect_images_directly_on_the_first_request(tmp_path, provider, version):
    from box_agent.acp import BoxACPAgent
    from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
    from tests.test_acp import DummyConn

    raw = _png("orange")
    (tmp_path / "badge.png").write_bytes(raw)
    question = "What color is the badge?"

    provider.steps.extend([_call("read-badge", ["badge.png"], question), "The badge is orange."])
    config = Config(llm=LLMConfig(api_key="test"), agent=AgentConfig(max_steps=2, tool_interface_version=version),
                    tools=ToolsConfig(enable_sub_agent=False, enable_mcp=False, enable_skills=False))
    model = _model(provider, vision=True)
    model.capabilities = {"image_input": True}
    host = BoxACPAgent(DummyConn(), config, model, [], "Inspect the badge.")
    try:
        session = await host.new_session(cwd=str(tmp_path))
        await host.prompt(session_id=session.sessionId, prompt=[{"type": "text", "text": question}])
        state = host._sessions[session.sessionId]
        assert state.agent.tool_interface_version == version
        history = state.agent.session_log.replay().messages
        tool_i = next(i for i, m in enumerate(history) if m.tool_call_id == "read-badge")
        assert history[tool_i].role == "tool" and history[tool_i].name == "inspect_images"
        assert history[tool_i + 1].role == "user" and history[tool_i + 1].source == "runtime"
    finally:
        await host.aclose()
        await model.aclose()

    assert not provider.proxy
    first, second = provider.main
    inspector, = [tool["function"] for tool in first["tools"] if tool["function"]["name"] == "inspect_images"]
    assert set(inspector["parameters"]["required"]) == {"image_paths", "question"}
    assert second["tools"] == first["tools"]
    rendered = second["messages"]
    index = next(i for i, m in enumerate(rendered) if m.get("tool_call_id") == "read-badge")
    assert rendered[index + 1]["content"][0] == {"type": "text", "text": NATIVE_PROMPT + question}
    assert _urls(rendered) == [_wire_url(raw)]


def test_old_inspection_question_is_removed_only_from_runtime_projection():
    from box_agent.schema import Message

    text = "Question: change the chart?\n\n[Earlier visual inspection: diagram.png.]"
    content = [{"type": "text", "text": text}]
    old = Message(role="user", source="runtime", name="inspect_images", content=content)
    assert old.model_content()[0]["text"] == TOOL_HEADER + "[Earlier visual inspection: diagram.png.]"
    assert old.content == content
    assert Message(role="user", content=content).model_content() == content
