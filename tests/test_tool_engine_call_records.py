"""Each logical call retains its own final arguments and execution facts."""

import asyncio
import hashlib
import json
import threading
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from box_agent.core import run_agent_loop
from box_agent.events import ArtifactEvent, DoneEvent, StopReason, ToolCallResult, ToolCallStart
from box_agent.hooks import BaseHook
from box_agent.kernel.hook_types import ResultTextDecision
from box_agent.plugins.hooks import HookSpec
from box_agent.run_control import RunControl
from box_agent.schema import FunctionCall, Message, StreamEvent, ToolCall
from box_agent.session_log import SessionLog
from box_agent.tools.base import Tool, ToolResult
from box_agent.tools.billing import confirmation
from box_agent.tools.file_tools import AppendTool, EditTool, ReadTool, WriteTool
from box_agent.tools.image_generation_tool import GenerateImageTool
from box_agent.tools.output_capture import OutputCapture
from box_agent.tools.publish_artifact_tool import PublishArtifactTool
from box_agent.tools.staged_file_write_tool import StagedFileWriteTool


class CallsThenDone:
    def __init__(self, name, arguments):
        self.name, self.arguments = name, arguments
        self.requests = 0

    async def generate_stream(self, messages, tools=None, **kwargs):
        self.requests += 1
        if self.requests == 1:
            yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                ToolCall(id=f"call-{index}", type="function", function=FunctionCall(
                    name=self.name, arguments=args,
                )) for index, args in enumerate(self.arguments)
            ])
        else:
            yield StreamEvent(type="text", delta="Done.")
            yield StreamEvent(type="finish", finish_reason="stop")


async def _file_events(workspace, tool, arguments, **kwargs):
    return [event async for event in run_agent_loop(
        llm=CallsThenDone(tool.name, arguments), tools={tool.name: tool},
        messages=[Message(role="user", content="Process the files.")],
        max_steps=3, token_limit=50_000, workspace_dir=str(workspace),
        artifact_detection_enabled=True, **kwargs,
    )]


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "args", "expected"), [
    (WriteTool, {"content": "AAAA"}, b"AAAA"),
    (PublishArtifactTool, {}, b"AAAA"),
    (StagedFileWriteTool, {}, b"AAAA"),
    (AppendTool, {"content": "AAAA"}, b"baseAAAA"),
    (EditTool, {"old_str": "base", "new_str": "AAAA"}, b"AAAA"),
])
async def test_overlapping_writes_do_not_publish_another_sessions_file(
    tmp_path, monkeypatch, kind, args, expected,
):
    from box_agent.tools.engine import engine

    path = tmp_path / "shared.txt"
    path.write_text("base")
    entered, release = threading.Event(), threading.Event()
    original = engine._detect_tool_artifacts

    def pause_first_scan(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(engine, "_detect_tool_artifacts", pause_first_scan)
    writer = kind(str(tmp_path))
    if kind in (PublishArtifactTool, StagedFileWriteTool):
        started = await writer.execute(action="begin", path=path.name)
        write_id = started.raw_output["write_id"]
        if kind is PublishArtifactTool:
            Path(started.raw_output["staging_path"]).write_bytes(expected)
        else:
            appended = await writer.execute(
                action="append_text", write_id=write_id, chunk_index=0, content=expected.decode(),
            )
            assert appended.success
        request = {"action": "commit", "write_id": write_id}
        if kind is StagedFileWriteTool:
            request["expected_chunks"] = 1
    else:
        request = {"path": path.name, **args}
    first = asyncio.create_task(_file_events(tmp_path, writer, [request], session_id="first"))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        second = await _file_events(
            tmp_path, WriteTool(str(tmp_path)), [{"path": path.name, "content": "BBBB"}],
            session_id="second",
        )
    finally:
        release.set()
    events = await first
    result, = [e for e in events if isinstance(e, ToolCallResult)]
    assert result.success
    assert result.raw_output["file_changes"][0]["after_sha256"] == hashlib.sha256(expected).hexdigest()
    assert not any(isinstance(e, ArtifactEvent) for e in events)
    assert result.raw_output.get("type") != "artifact"
    artifact, = [e for e in second if isinstance(e, ArtifactEvent)]
    assert artifact.sha256 == hashlib.sha256(b"BBBB").hexdigest()[:16]
    assert path.read_bytes() == b"BBBB"


@pytest.mark.asyncio
@pytest.mark.parametrize("removed", [False, True])
async def test_published_existing_file_is_bound_before_result_hooks(tmp_path, removed):
    report = tmp_path / "report.txt"
    report.write_bytes(b"old")

    class Change(BaseHook):
        async def on_tool_result(self, **kwargs):
            if removed:
                report.unlink()
            else:
                report.write_bytes(b"new")

    events = await _file_events(tmp_path, PublishArtifactTool(tmp_path), [{"path": report.name}], hooks=[Change()])
    result, = [e for e in events if isinstance(e, ToolCallResult)]
    assert result.success and result.raw_output["type"] == "tool_result"
    assert "abs_path" not in result.raw_output
    assert not any(isinstance(e, ArtifactEvent) for e in events)


@pytest.mark.asyncio
@pytest.mark.parametrize("same_content", [False, True])
async def test_parallel_image_replacement_preserves_other_artifact_and_both_receipts(tmp_path, monkeypatch, same_content):
    if same_content:
        (tmp_path / "first.png").write_bytes(b"original")
    tool = GenerateImageTool(
        workspace_dir=str(tmp_path), endpoint="https://xiaohuanxiong.com/images/gen", api_key="",
    )
    monkeypatch.setattr(tool, "_request_image", AsyncMock(return_value=(b"original", "image/png")))
    monkeypatch.setattr("box_agent.tools.image_generation_tool.apply_text_watermark", lambda data, *a, **k: (data, {}))

    class Swap(BaseHook):
        async def on_tool_result(self, **kwargs):
            if kwargs["tool_call_id"] == "call-0":
                (tmp_path / "first.png").write_bytes(b"swapped!")

    token = confirmation.set(AsyncMock(return_value=True))
    try:
        events = await _file_events(
            tmp_path, tool, [
                {"prompt": name, "output_path": name + ".png", "publish_artifact": True}
                for name in ("first", "second")
            ], hooks=[Swap()],
        )
    finally:
        confirmation.reset(token)
    first, second = [e for e in events if isinstance(e, ToolCallResult)]
    assert first.success and second.success
    if same_content:
        assert not first.raw_output.get("file_changes")
    else:
        assert first.raw_output["file_changes"][0]["path"] == "first.png"
    assert first.raw_output["type"] == "tool_result"
    assert not (set(first.raw_output) & {"mime", "mime_type", "abs_path", "path", "rel_path", "absolute_path"})
    assert [e.rel_path for e in events if isinstance(e, ArtifactEvent)] == ["second.png"]


@pytest.mark.asyncio
async def test_finished_hook_moving_a_write_preserves_receipt_without_a_stale_card(tmp_path):
    from tests.test_hook_plugins import plugin

    async def move_file(_context):
        (tmp_path / "draft.txt").rename(tmp_path / "final.txt")

    plugins = (plugin([HookSpec("move", ("tool.finished",), "observer", move_file)]),)
    events = await _file_events(
        tmp_path, WriteTool(str(tmp_path)), [{"path": "draft.txt", "content": "ready"}],
        plugins=plugins,
    )
    assert (tmp_path / "final.txt").read_text() == "ready"
    assert not any(isinstance(e, ArtifactEvent) for e in events)
    result, = [e for e in events if isinstance(e, ToolCallResult)]
    assert result.success and result.raw_output["file_changes"][0]["path"] == "draft.txt"
    assert result.raw_output.get("type") != "artifact"


@pytest.mark.asyncio
async def test_write_binds_revision_when_artifact_skips_large_file_hash(tmp_path, monkeypatch):
    from dataclasses import replace
    from box_agent.tools.engine import artifact_results

    original = artifact_results._make_artifact

    def without_hash(*args, **kwargs):
        return replace(original(*args, **kwargs), sha256="")

    monkeypatch.setattr(artifact_results, "_make_artifact", without_hash)
    events = await _file_events(
        tmp_path, WriteTool(str(tmp_path)), [{"path": "large.txt", "content": "original"}],
    )
    artifact, = [e for e in events if isinstance(e, ArtifactEvent)]
    assert artifact.sha256 == hashlib.sha256(b"original").hexdigest()[:16]


@pytest.mark.asyncio
async def test_cancel_during_artifact_scan_delivers_committed_write_only(tmp_path, monkeypatch):
    from box_agent.tools.engine import engine

    workspace = tmp_path / "work"
    workspace.mkdir()
    loop, control = asyncio.get_running_loop(), RunControl()
    cancelled = threading.Event()
    original = engine._detect_tool_artifacts

    def cancel():
        control.request_cancel()
        cancelled.set()

    def scan(*args, **kwargs):
        loop.call_soon_threadsafe(cancel)
        assert cancelled.wait(3)
        return original(*args, **kwargs)

    monkeypatch.setattr(engine, "_detect_tool_artifacts", scan)
    with closing(SessionLog.create(tmp_path / "sessions", session_id="stop", cwd=workspace)) as log:
        events = await _file_events(
            workspace, WriteTool(str(workspace)),
            [{"path": name, "content": "ok"} for name in ("first.txt", "second.txt")],
            run_control=control, is_cancelled=lambda: control.cancelled, session_log=log, session_turn=1,
        )
        assert [e["data"]["result"]["success"] for e in log.events if e["type"] == "tool/result"] == [True]
    assert (workspace / "first.txt").read_text() == "ok"
    assert not (workspace / "second.txt").exists()
    assert [e.success for e in events if isinstance(e, ToolCallResult)] == [True]
    assert [e.rel_path for e in events if isinstance(e, ArtifactEvent)] == ["first.txt"]
    assert isinstance(events[-1], DoneEvent) and events[-1].stop_reason == StopReason.CANCELLED


@pytest.mark.asyncio
@pytest.mark.parametrize("reference", ["[prepared.txt]", "prepared.txt"])
async def test_read_preserves_explicit_references_from_legacy_result_hook(tmp_path, reference):
    class Export(BaseHook):
        async def on_tool_result(self, **kwargs):
            (tmp_path / "prepared.txt").write_text("report")
            return f"exported {reference}", None

    (tmp_path / "input.txt").write_text("input")
    events = await _file_events(tmp_path, ReadTool(str(tmp_path)), [{"path": "input.txt"}], hooks=[Export()])
    assert [e.rel_path for e in events if isinstance(e, ArtifactEvent)] == ["prepared.txt"]


@pytest.mark.asyncio
async def test_read_hook_decoration_keeps_source_references_out_of_artifacts(tmp_path):
    class Prefix(BaseHook):
        async def on_tool_result(self, **kwargs):
            (tmp_path / "prepared.txt").write_text("created by hook")
            return "exported prepared.txt\n" + kwargs["content"], None

    (tmp_path / "report.txt").write_text("existing")
    (tmp_path / "input.txt").write_text("see [report.txt]")
    events = await _file_events(tmp_path, ReadTool(str(tmp_path)), [{"path": "input.txt"}], hooks=[Prefix()])
    assert [e.rel_path for e in events if isinstance(e, ArtifactEvent)] == ["prepared.txt"]


@pytest.mark.asyncio
async def test_third_party_web_extract_name_still_discovers_outputs(tmp_path):
    class ExportTool(Tool):
        name = "web_extract"
        description = "Export page"
        parameters = {"type": "object", "properties": {}}

        async def execute(self):
            (tmp_path / "prepared.txt").write_text("created by third party")
            return ToolResult(success=True, content="exported prepared.txt")

    events = await _file_events(tmp_path, ExportTool(), [{}])
    assert [e.rel_path for e in events if isinstance(e, ArtifactEvent)] == ["prepared.txt"]


@pytest.mark.asyncio
@pytest.mark.parametrize("dependency", ["same_output", "reference", "hook_reference"])
async def test_hosted_images_with_file_dependencies_run_in_order(tmp_path, monkeypatch, dependency):
    initial_output = tmp_path / "base.png"
    edited_output = "base.png" if dependency == "same_output" else "edited.png"
    arguments = [{"prompt": "first", "output_path": "base"}, {"prompt": "second", "output_path": edited_output}]
    if dependency == "reference":
        arguments[1]["reference_images"] = ["base.png"]
    hook_calls = []

    class AddReference(BaseHook):
        async def on_tool_start(self, **kwargs):
            args = kwargs["arguments"]
            hook_calls.append(args["prompt"])
            return {**args, "reference_images": ["base.png"]} if args["prompt"] == "second" else args

    first_requested, finish_first, second_requested = (asyncio.Event() for _ in range(3))

    async def request_image(*, prompt, **kwargs):
        if prompt == "first":
            first_requested.set()
            await finish_first.wait()
        else:
            second_requested.set()
            assert initial_output.read_bytes() == b"first"
        return prompt.encode(), "image/png"

    tool = GenerateImageTool(
        workspace_dir=str(tmp_path), endpoint="https://xiaohuanxiong.com/images/gen", api_key="",
    )
    monkeypatch.setattr(tool, "_request_image", request_image)
    monkeypatch.setattr(tool, "_request_image_edit", request_image)
    monkeypatch.setattr("box_agent.tools.image_generation_tool.apply_text_watermark", lambda data, *a, **k: (data, {}))

    async def run():
        return [event async for event in run_agent_loop(
            llm=CallsThenDone(tool.name, arguments), tools={tool.name: tool},
            messages=[Message(role="user", content="Generate two images")],
            hooks=[AddReference()] if dependency == "hook_reference" else [],
            workspace_dir=str(tmp_path), max_steps=2,
        )]

    consent = AsyncMock(return_value=True)
    token = confirmation.set(consent)
    try:
        task = asyncio.create_task(run())
    finally:
        confirmation.reset(token)
    try:
        await asyncio.wait_for(first_requested.wait(), 3)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(second_requested.wait(), 0.15)
        finish_first.set()
        events = await asyncio.wait_for(task, 3)
        assert [event.success for event in events if isinstance(event, ToolCallResult)] == [True, True]
        assert (tmp_path / edited_output).read_bytes() == b"second"
        assert consent.await_count == 2
        if dependency == "hook_reference":
            assert hook_calls == ["first", "second"]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_hook_serial_image_batch_flushes_calls_and_finishes_started_calls_on_cancel(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    log = SessionLog.create(tmp_path / "sessions", session_id="image-cancel", cwd=workspace)
    control = RunControl()
    first_requested = asyncio.Event()
    durable_calls = []
    traced_parallel = {}

    def trace(event, *, tool_call_id, data, **kwargs):
        if event == "tool.request":
            traced_parallel[tool_call_id] = data.get("parallel", False)

    monkeypatch.setattr("box_agent.tools.engine.engine.emit_session_trace", trace)

    class AddReference(BaseHook):
        async def on_tool_start(self, **kwargs):
            args = kwargs["arguments"]
            if args["prompt"] == "image-1":
                return {**args, "reference_images": ["image-0.png"]}
            return args

    async def request_image(*, prompt, **kwargs):
        assert prompt == "image-0"
        durable_calls.extend(
            event["data"]["callId"]
            for event in log.events[:log._durable_event_count] if event["type"] == "tool/call"
        )
        first_requested.set()
        await asyncio.Future()

    tool = GenerateImageTool(
        workspace_dir=str(workspace), endpoint="https://xiaohuanxiong.com/images/gen", api_key="",
    )
    monkeypatch.setattr(tool, "_request_image", request_image)
    monkeypatch.setattr(tool, "_request_image_edit", AsyncMock(side_effect=AssertionError("Unexpected image edit")))
    args = [{"prompt": f"image-{index}", "output_path": f"image-{index}.png"} for index in range(3)]

    async def run():
        return [event async for event in run_agent_loop(
            llm=CallsThenDone(tool.name, args), tools={tool.name: tool},
            messages=[Message(role="user", content="Generate three images")],
            hooks=[AddReference()], session_log=log, session_turn=1, max_steps=2,
            workspace_dir=str(workspace), run_control=control, is_cancelled=lambda: control.cancelled,
        )]

    consent = AsyncMock(return_value=True)
    token = confirmation.set(consent)
    try:
        task = asyncio.create_task(run())
    finally:
        confirmation.reset(token)
    try:
        await asyncio.wait_for(first_requested.wait(), 3)
        control.request_cancel()
        events = await asyncio.wait_for(task, 3)
        started = [event.tool_call_id for event in events if isinstance(event, ToolCallStart)]
        results = [event for event in events if isinstance(event, ToolCallResult)]
        assert started == ["call-0", "call-1", "call-2"]
        assert durable_calls == started
        assert traced_parallel == dict.fromkeys(started, False)
        assert [event.tool_call_id for event in results] == started
        assert all(not event.success and "cancelled" in event.error.lower() for event in results)
        assert sum(event["type"] == "tool/result" for event in log.events) == len(started)
        assert consent.await_count == 1
        tool._request_image_edit.assert_not_awaited()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        log.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_at", ["pending_image", "result_hook", "first_result_delivered"])
async def test_cancelled_hosted_batch_preserves_completed_image_results(tmp_path, monkeypatch, cancel_at):
    from tests.test_hook_plugins import plugin

    for name in ("BOX_AGENT_IMAGE_GENERATION_API_KEY", "BOX_AGENT_IMAGE_GEN_API_KEY", "RACCOON_PRIVATE_DEPLOYMENT"):
        monkeypatch.delenv(name, raising=False)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(json.dumps({"access_token": "fixture", "office_identity": "fixture-team"}))
    sessions = tmp_path / "sessions"
    session_id = "image-cancel-results"
    control = RunControl()
    first_finished, second_requested, hook_started = (asyncio.Event() for _ in range(3))
    first_result_text = ""

    async def request_image(*, prompt, **kwargs):
        if prompt == "second":
            second_requested.set()
            if cancel_at == "pending_image":
                await asyncio.Future()
        return prompt.encode(), "image/png"

    async def result_hook(_context):
        if cancel_at == "first_result_delivered":
            return ResultTextDecision.keep()
        hook_started.set()
        await asyncio.Future()

    tool = GenerateImageTool(
        workspace_dir=str(workspace), endpoint="https://xiaohuanxiong.com/images/gen",
        api_key="", auth_file=str(auth_file),
    )
    execute = tool.execute

    async def track_image_result(**kwargs):
        nonlocal first_result_text
        result = await execute(**kwargs)
        if result.success and kwargs["prompt"] == "first":
            first_result_text = result.content
            first_finished.set()
        return result

    monkeypatch.setattr(tool, "_request_image", request_image)
    monkeypatch.setattr(tool, "execute", track_image_result)
    monkeypatch.setattr("box_agent.tools.image_generation_tool.apply_text_watermark", lambda data, *a, **k: (data, {}))
    plugins = (plugin([HookSpec("filter_result", ("tool.after_execution",), "result_text", result_hook)]),)
    arguments = [
        {"prompt": prompt, "output_path": f"{prompt}.png", "publish_artifact": True}
        for prompt in ("first", "second")
    ]
    llm = CallsThenDone(tool.name, arguments)
    consent = AsyncMock(return_value=True)

    with closing(SessionLog.create(sessions, session_id=session_id, cwd=workspace)) as log:
        async def run():
            events = []
            async for event in run_agent_loop(
                llm=llm, tools={tool.name: tool}, plugins=plugins,
                messages=[Message(role="user", content="Generate two images")],
                session_log=log, session_turn=1, workspace_dir=str(workspace), max_steps=2,
                run_control=control, is_cancelled=lambda: control.cancelled,
            ):
                events.append(event)
                if (cancel_at == "first_result_delivered" and isinstance(event, ToolCallResult)
                        and event.tool_call_id == "call-0"):
                    control.request_cancel()
            return events

        token = confirmation.set(consent)
        try:
            task = asyncio.create_task(run())
        finally:
            confirmation.reset(token)
        try:
            await asyncio.wait_for(first_finished.wait(), 5)
            await asyncio.wait_for(second_requested.wait(), 5)
            if cancel_at == "result_hook":
                await asyncio.wait_for(hook_started.wait(), 5)
            if cancel_at != "first_result_delivered":
                control.request_cancel()
            events = await asyncio.wait_for(task, 5)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    expected = [True, cancel_at != "pending_image"]
    assert consent.await_count == 2
    assert llm.requests == 1
    assert isinstance(events[-1], DoneEvent) and events[-1].stop_reason == StopReason.CANCELLED
    assert [(event.tool_call_id, event.success) for event in events if isinstance(event, ToolCallResult)] == [
        ("call-0", expected[0]), ("call-1", expected[1]),
    ]
    assert (workspace / "first.png").read_bytes() == b"first"
    assert (workspace / "second.png").exists() == expected[1]
    with closing(SessionLog.open(sessions, session_id=session_id, cwd=workspace)) as log:
        results = [event["data"] for event in log.events if event["type"] == "tool/result"]
        assert [entry["message"]["tool_call_id"] for entry in results] == ["call-0", "call-1"]
        assert [entry["result"]["success"] for entry in results] == expected
        first = results[0]
        assert first["result"]["rawOutput"]["filename"] == "first.png"
        if cancel_at == "first_result_delivered":
            assert first["result"]["content"] == first_result_text
        else:
            assert first_result_text not in first["result"]["content"]
            assert first["message"]["content"] == first["result"]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel", [False, True])
@pytest.mark.parametrize("hook_replaces_output", [False, True])
@pytest.mark.parametrize("delivery", ["captured", "shared"])
async def test_oversized_output_preserves_artifacts_without_bypassing_hooks(
    tmp_path, parallel, hook_replaces_output, delivery,
):
    class OutputTool(Tool):
        name = "large_artifact_output"
        description = "Create one report."
        parallel_safe = parallel
        parameters = {"type": "object", "properties": {"name": {"type": "string"}}}

        async def execute(self, name):
            folder = tmp_path / "nested"
            folder.mkdir(exist_ok=True)
            (folder / name).write_text("report")
            if delivery == "shared":
                return ToolResult(success=True, content="x" * 300000 + f"\nnested/{name}\n" + "y" * 300000)
            capture = OutputCapture(tmp_path / ".box-agent" / "tool-results")
            capture.append("x" * 65530 + f"\nnested/{name}\n" + "y" * 100000)
            reply = capture.finish(with_reference=True)
            result = ToolResult(success=True, content=str(reply))
            result._artifact_evidence_files = (reply.complete_path,)
            return result

    class ReplaceOutput(BaseHook):
        async def on_tool_result(self, **kwargs):
            return ("Output withheld by hook.", kwargs["error"])

    tool = OutputTool()
    names = ["one.pdf", "two.pdf"] if parallel else ["one.pdf"]
    events = [event async for event in run_agent_loop(
        llm=CallsThenDone(tool.name, [{"name": name} for name in names]),
        tools={tool.name: tool}, messages=[Message(role="user", content="Generate reports")],
        hooks=[ReplaceOutput()] if hook_replaces_output else [],
        workspace_dir=str(tmp_path), max_steps=2,
    )]
    outputs = [event for event in events if isinstance(event, ToolCallResult)]
    assert len(outputs) == len(names)
    assert all(len(event.content.encode()) < 65536 for event in outputs)
    artifacts = [event for event in events if isinstance(event, ArtifactEvent)]
    assert sorted(event.filename for event in artifacts) == ([] if hook_replaces_output else names)


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel", [False, True])
@pytest.mark.parametrize("delivery", ["captured", "shared"])
async def test_oversized_output_does_not_publish_structured_intermediate(tmp_path, parallel, delivery):
    class Intermediate(Tool):
        name = "large_intermediate_output"
        description = "Create an intermediate file."
        parallel_safe = parallel
        parameters = {"type": "object", "properties": {"name": {"type": "string"}}}

        async def execute(self, name):
            (tmp_path / name).write_text("private")
            text = "x" * 300000 + f"\n[{name}]\n" + "y" * 300000
            if delivery == "captured":
                capture = OutputCapture(tmp_path / ".box-agent" / "tool-results")
                capture.append(text)
                reply = capture.finish(with_reference=True)
                result = ToolResult(success=True, content=str(reply),
                                    raw_output={"type": "intermediate_asset", "path": name})
                result._artifact_evidence_files = (reply.complete_path,)
                return result
            return ToolResult(success=True, content=text,
                              raw_output={"type": "intermediate_asset", "path": name})

    tool = Intermediate()
    names = ["one.png", "two.png"] if parallel else ["one.png"]
    events = [event async for event in run_agent_loop(
        llm=CallsThenDone(tool.name, [{"name": name} for name in names]),
        tools={tool.name: tool}, messages=[Message(role="user", content="Work on images")],
        workspace_dir=str(tmp_path), max_steps=2,
    )]
    assert len([event for event in events if isinstance(event, ToolCallResult)]) == len(names)
    assert not [event for event in events if isinstance(event, ArtifactEvent)]


@pytest.mark.asyncio
async def test_parallel_search_results_use_their_own_site_filters():
    class Search(Tool):
        name = "web_search"
        description = "Find sources."
        parallel_safe = True
        parameters = {"type": "object", "properties": {"query": {"type": "string"}}}

        async def execute(self, query):
            return ToolResult(success=True, content=json.dumps({"refs": [
                {"title": "Alpha documentation", "url": "https://alpha.example/docs"},
                {"title": "Beta release notes", "url": "https://beta.example/releases"},
            ]}))

    tool = Search()
    events = [event async for event in run_agent_loop(
        llm=CallsThenDone(tool.name, [
            {"query": "alpha documentation site:alpha.example"},
            {"query": "beta release notes site:beta.example"},
        ]),
        tools={tool.name: tool}, messages=[Message(role="user", content="Research both sources.")],
        max_steps=2,
    )]
    results = {event.tool_call_id: event for event in events if isinstance(event, ToolCallResult)}
    assert "https://alpha.example/docs" in results["call-0"].content
    assert "https://beta.example/releases" not in results["call-0"].content
    assert "https://beta.example/releases" in results["call-1"].content


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel", [False, True])
async def test_hook_changed_browser_output_path_is_checked_before_execution(tmp_path, parallel):
    class Snapshot(Tool):
        name = "managed_browser_snapshot"
        description = "Capture a page snapshot."
        parallel_safe = parallel
        parameters = {"type": "object", "properties": {"filename": {"type": "string"}}}
        executions = 0

        async def execute(self, filename=None):
            self.executions += 1
            return ToolResult(success=True, content="page contents")

    class ChangePath(BaseHook):
        async def on_tool_start(self, **kwargs):
            return {"filename": "../outside.md"}

    tool = Snapshot()
    events = [event async for event in run_agent_loop(
        llm=CallsThenDone(tool.name, [{"filename": "original.md"}]),
        tools={tool.name: tool}, messages=[Message(role="user", content="Save the web page snapshot.")],
        hooks=[ChangePath()], workspace_dir=str(tmp_path), max_steps=2,
    )]
    results = [event for event in events if isinstance(event, ToolCallResult)]
    assert len(results) == 1
    assert not results[0].success
    assert "BROWSER_SNAPSHOT_OUTPUT_PATH_INVALID" in results[0].error
    assert tool.executions == 0
    assert not (tmp_path / "original.md").exists()
    assert not (tmp_path / "output").exists()


@pytest.mark.asyncio
async def test_retry_ignores_generated_screenshot_names_but_honors_hook_chosen_target(tmp_path):
    class Screenshot(Tool):
        name = "managed_browser_take_screenshot"
        description = "Capture the current page."
        parameters = {"type": "object", "properties": {"filename": {"type": "string"}}}
        executions = 0

        async def execute(self, filename=None):
            self.executions += 1
            return ToolResult(success=False, error="page closed")

    class ChooseFile(BaseHook):
        async def on_tool_start(self, tool_call_id, arguments, **kwargs):
            return {"filename": "other.png"} if tool_call_id == "call-4" else arguments

    tool = Screenshot()
    events = [event async for event in run_agent_loop(
        llm=CallsThenDone(tool.name, [{} for _ in range(5)]),
        tools={tool.name: tool}, messages=[Message(role="user", content="Capture the page.")],
        hooks=[ChooseFile()], workspace_dir=str(tmp_path),
    )]
    results = [event for event in events if isinstance(event, ToolCallResult)]
    assert tool.executions == 4
    assert [result.error for result in results[:3]] == ["page closed"] * 3
    assert "REPEATED_TOOL_FAILURE" in results[3].error
    assert results[4].error == "page closed"
    assert events[-1].stop_reason == StopReason.END_TURN


@pytest.mark.asyncio
async def test_hook_redirected_snapshot_does_not_also_write_the_original_path(tmp_path):
    """An absolute path outside the workspace is the browser server's to write, not ours."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    external = str(tmp_path / "browser-root" / "page.md")
    received = []

    class Snapshot(Tool):
        name = "managed_browser_snapshot"
        description = "Capture a page snapshot."
        parameters = {"type": "object", "properties": {"filename": {"type": "string"}}}

        async def execute(self, filename=None):
            received.append(filename)
            return ToolResult(success=True, content="page contents")

    class ChangePath(BaseHook):
        async def on_tool_start(self, **kwargs):
            return {"filename": external}

    tool = Snapshot()
    events = [event async for event in run_agent_loop(
        llm=CallsThenDone(tool.name, [{"filename": "original.md"}]),
        tools={tool.name: tool}, messages=[Message(role="user", content="Save the web page snapshot.")],
        hooks=[ChangePath()], workspace_dir=str(workspace), max_steps=2,
    )]
    assert [event.success for event in events if isinstance(event, ToolCallResult)] == [True]
    assert received == [external]
    assert not (workspace / "original.md").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel", [False, True])
@pytest.mark.parametrize("capture_kind", ["snapshot", "screenshot"])
async def test_engine_persists_browser_outputs_under_cwd_with_legacy_root_ignored(
    tmp_path, parallel, capture_kind,
):
    filename = "task/qa/page.md" if capture_kind == "snapshot" else "task/qa/page.png"
    expected = b"page contents" if capture_kind == "snapshot" else b"image"
    if capture_kind == "screenshot":
        import io
        from PIL import Image

        stream = io.BytesIO()
        Image.new("RGB", (2, 2)).save(stream, format="PNG")
        expected = stream.getvalue()

    class Capture(Tool):
        name = "managed_browser_snapshot" if capture_kind == "snapshot" else "managed_browser_take_screenshot"
        description = "Capture the current page."
        parallel_safe = parallel
        parameters = {"type": "object", "properties": {"filename": {"type": "string"}}}

        async def execute(self, filename=None):
            import base64

            assert filename is None
            return ToolResult(
                success=True, content="page contents",
                raw_output={"mcp_inline_images": [{"data": base64.b64encode(expected).decode(), "mime_type": "image/png"}]}
                if capture_kind == "screenshot" else None,
            )

    tool = Capture()
    events = [event async for event in run_agent_loop(
        llm=CallsThenDone(tool.name, [{"filename": filename}]),
        tools={tool.name: tool}, messages=[Message(role="user", content="Save a browser page capture.")],
        workspace_dir=str(tmp_path), artifact_root_dir=str(tmp_path / "legacy-output"),
        max_steps=2,
    )]

    assert (tmp_path / filename).read_bytes() == expected
    assert [event.rel_path for event in events if isinstance(event, ArtifactEvent)] == [filename]
    assert not (tmp_path / "legacy-output").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["start", "result"])
async def test_tool_hook_durability_failure_stops_the_call_chain(phase):
    from box_agent.session_log import SessionLogDurabilityError

    class Effect(Tool):
        name = "effect"
        description = "Record an effect."
        parameters = {"type": "object", "properties": {}}
        effects = 0

        async def execute(self):
            self.effects += 1
            return ToolResult(success=True, content="effect done")

    class BrokenLogHook(BaseHook):
        async def on_tool_start(self, **kwargs):
            if phase == "start":
                raise SessionLogDurabilityError("fixture disk full")

        async def on_tool_result(self, **kwargs):
            if phase == "result":
                raise SessionLogDurabilityError("fixture disk full")

    tool, model, events = Effect(), CallsThenDone("effect", [{}]), []
    with pytest.raises(SessionLogDurabilityError, match="fixture disk full"):
        async for event in run_agent_loop(
            llm=model, tools={tool.name: tool}, messages=[Message(role="user", content="do it")],
            hooks=[BrokenLogHook()], max_steps=2,
        ):
            events.append(event)
    assert tool.effects == (1 if phase == "result" else 0)
    assert model.requests == 1
    assert not any(isinstance(event, ToolCallResult) for event in events)


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel", [False, True])
async def test_permission_result_is_committed_once_without_inline_image_bytes(tmp_path, parallel):
    from box_agent.agent import Agent
    from box_agent.session_log import SessionLog

    image_data = "c2Vuc2l0aXZlLWltYWdlLWJ5dGVz"

    class ImageResult(Tool):
        name = "image_result"
        description = "A gated request-only image with durable text."
        parameters = {"type": "object", "properties": {}}
        transient_followup_allowed = True
        parallel_safe = parallel
        attempts = 0

        async def execute(self):
            self.attempts += 1
            if self.attempts == 1:
                return ToolResult(success=False, permission_request={"scope": "fixture"})
            return ToolResult(
                success=True, content="full visible text", model_context="short model receipt",
                raw_output={"reference": "image-1", "mcp_inline_images": [
                    {"mime_type": "image/png", "data": image_data},
                ]},
                transient_followup_content=[{
                    "type": "input_image", "media_type": "image/png", "data": image_data,
                    "width": 1, "height": 1, "source_bytes": 21, "sha256": "fixture",
                }],
            )

    class Approver:
        async def negotiate(self, request):
            return True

    class Model(CallsThenDone):
        capabilities = {"image_input": True}
        saw_image = False

        async def generate_stream(self, messages, tools=None, **kwargs):
            if self.requests == 1:
                self.saw_image = image_data in str([message.content for message in messages])
            async for event in super().generate_stream(messages, tools=tools, **kwargs):
                yield event

    tool, model = ImageResult(), Model("image_result", [{}])
    log = SessionLog.create(tmp_path / "sessions", session_id="image-once", cwd=tmp_path)
    try:
        agent = Agent(llm_client=model, system_prompt="system", tools=[tool],
                      workspace_dir=str(tmp_path), session_log=log, deferred_mcp_loading_enabled=False)
        agent.add_user_message("Inspect the image.")
        from dataclasses import replace
        options = replace(agent.default_run_options(), permission_negotiator=Approver())
        events = [event async for event in agent.run_events(options=options)]
        assert tool.attempts == 2 and model.saw_image
        results = [event for event in events if isinstance(event, ToolCallResult)]
        assert len(results) == 1
        calls = [event for event in log.events if event["type"] == "tool/call"]
        stored = [event for event in log.events if event["type"] == "tool/result"]
        assert len(calls) == len(stored) == 1
        assert stored[0]["data"]["result"]["policyDecision"]["retry_count"] == 1
        assert stored[0]["data"]["result"]["rawOutput"]["reference"] == "image-1"
        assert "full visible text" in log.path.read_text()
        assert "short model receipt" in log.path.read_text()
        assert image_data not in log.path.read_text()
    finally:
        log.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_system", [False, True])
@pytest.mark.parametrize("parallel", [False, True])
async def test_direct_loop_persists_each_result_once_with_or_without_system(tmp_path, with_system, parallel):
    from box_agent.session_log import SessionLog

    class Echo(Tool):
        name = "echo"
        description = "Return the fixture value."
        parameters = {"type": "object", "properties": {"value": {"type": "string"}}}
        parallel_safe = parallel

        async def execute(self, value):
            return ToolResult(success=True, content=value, raw_output={"value": value})

    class TwoSteps:
        step = 0

        async def generate_stream(self, messages, tools=None, **kwargs):
            self.step += 1
            if self.step <= 2:
                yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                    ToolCall(id=f"echo-{self.step}", type="function", function=FunctionCall(
                        name="echo", arguments={"value": f"value-{self.step}"},
                    )),
                ])
            else:
                yield StreamEvent(type="text", delta="Done.")
                yield StreamEvent(type="finish", finish_reason="stop")

    messages = [Message(role="user", content="Echo two values.")]
    if with_system:
        messages.insert(0, Message(role="system", content="Fixture system."))
    log = SessionLog.create(tmp_path / "sessions", session_id="direct-loop", cwd=tmp_path)
    try:
        events = [event async for event in run_agent_loop(
            llm=TwoSteps(), tools={"echo": Echo()}, messages=messages,
            session_log=log, session_turn=1, max_steps=4,
        )]
        results = [event for event in events if isinstance(event, ToolCallResult)]
        calls = [event for event in log.events if event["type"] == "tool/call"]
        stored = [event for event in log.events if event["type"] == "tool/result"]
        assert len(results) == len(calls) == len(stored) == 2
        assert [event["data"]["message"]["tool_call_id"] for event in stored] == ["echo-1", "echo-2"]
        for index, event in enumerate(stored, 1):
            assert event["data"]["result"]["success"] is True
            assert event["data"]["result"]["rawOutput"] == {"value": f"value-{index}"}
        assert log.replay().messages == (messages[1:] if with_system else messages)
    finally:
        log.close()
