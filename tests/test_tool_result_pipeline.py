"""Contracts for shared tool-result post-processing."""

from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path

import pytest

from box_agent.events import ArtifactEvent, DoneEvent, ToolCallResult
from box_agent.kernel.tool_result_pipeline import (
    ToolResultPipelineInput,
    process_tool_result,
)
from box_agent.runtime import run_agent_loop
from box_agent.schema import FunctionCall, LLMResponse, Message, StreamEvent, ToolCall
from box_agent.tool_result_storage import MAX_RAW_OUTPUT_BYTES, MAX_TOOL_RESULT_BYTES, ToolResultStorage
from box_agent.tools.base import Tool, ToolResult
from box_agent.tools.engine import artifact_results


_AUTO_SNAPSHOT = "- [Snapshot](.playwright-mcp/page-2026-11-19T18-06-05-997Z.yml)"
_CONSOLE_EVENT = "- New console entries: .playwright-mcp/console-2026-11-19T18-06-05-970Z.log#L1"


@pytest.mark.parametrize(
    ("tool_name", "content", "expected_model_content"),
    [
        ("cua_repl_js", "", "(cua_repl_js completed with no output)"),
        ("cua_repl_js", " \n", "(cua_repl_js completed with no output)"),
        ("execute_code", '<!--PLOT_DATA:{"type":"bar"}-->', "图表已生成"),
        ("execute_code", '<!--PLOT_DATA:{"type":"bar"}-->\nSaved chart.png', "Saved chart.png"),
    ],
)
def test_tool_result_reports_chart_only_when_plot_marker_is_the_only_output(
    tmp_path, tool_name, content, expected_model_content,
):
    messages = []
    outcome = process_tool_result(ToolResultPipelineInput(
        messages=messages, tool_call_id="call-1", tool_name=tool_name,
        arguments={}, result=ToolResult(success=True, content=content),
        visible_content=content, visible_error=None, result_storage=ToolResultStorage(tmp_path),
    ))

    assert outcome.visible_content == content
    assert messages[-1].content == outcome.model_content == expected_model_content


@pytest.mark.parametrize("server_name, explicit_filename", [
    ("playwright", False), ("playwright", True), ("test-mcp", False),
])
def test_browser_tool_receipt_uses_inline_snapshot_instead_of_private_cache(tmp_path, server_name, explicit_filename):
    content = f"### Snapshot\n{_AUTO_SNAPSHOT}\n### Events\n{_CONSOLE_EVENT}\n- Downloaded file notes.txt"
    old = Message(role="tool", tool_call_id="older-call", name="managed_browser_navigate", content=content)
    result = process_tool_result(ToolResultPipelineInput(
        messages=[old], tool_call_id="new-call", tool_name="managed_browser_navigate",
        arguments={"filename": "workspace-snapshot.yml"} if explicit_filename else {},
        result=ToolResult(success=True, content=content), visible_content=content,
        visible_error=None, result_storage=ToolResultStorage(tmp_path), server_name=server_name,
    ))

    assert old.content == content
    assert result.visible_content == content
    assert "- Downloaded file notes.txt" in result.model_content
    assert (_CONSOLE_EVENT in result.model_content) is (server_name != "playwright")
    assert (_AUTO_SNAPSHOT in result.model_content) is (server_name != "playwright" or explicit_filename)
    if server_name == "playwright" and not explicit_filename:
        assert "Use managed_browser_snapshot" in result.model_content


def test_browser_tool_receipt_preserves_inline_page_text(tmp_path):
    snapshot = f"### Snapshot\n```yaml\n### Events\n{_CONSOLE_EVENT}\n```\n"
    content = snapshot + f"### Events\n{_CONSOLE_EVENT}"
    result = process_tool_result(ToolResultPipelineInput(
        messages=[], tool_call_id="snapshot", tool_name="managed_browser_snapshot",
        arguments={}, result=ToolResult(success=True, content=content), visible_content=content,
        visible_error=None, result_storage=ToolResultStorage(tmp_path), server_name="playwright",
    ))
    assert result.model_content == snapshot
    assert result.visible_content == content


@pytest.mark.parametrize("code", ["CHAT_REFERENCE_PROTECTED", "CHAT_REFERENCE_DELETE_DENIED", "BROAD_HOME_SEARCH_BLOCKED"])
def test_repeated_policy_blocks_across_tools_keep_first_guidance_and_stop_retry_hint(tmp_path, code):
    messages = []
    counts = {}
    error = f"{code}: Preserve file 0; continue the task."
    for index, tool_name in enumerate(["bash", "execute_code"]):
        outcome = process_tool_result(ToolResultPipelineInput(
            messages=messages, tool_call_id=f"call-{index}", tool_name=tool_name,
            arguments={}, result=ToolResult(success=False, error=error),
            visible_content="", visible_error=error,
            result_storage=ToolResultStorage(tmp_path), framework_error_counts=counts,
        ))
        assert not outcome.events[0].success
        assert outcome.visible_error == error
        if index == 0:
            assert "Preserve file 0" in outcome.model_content
        else:
            assert "REPEATED_FRAMEWORK_FAILURE" in outcome.model_content
            assert "Do not retry" in outcome.model_content
            assert code in outcome.model_content


@pytest.mark.asyncio
async def test_policy_blocks_preserve_new_targets_and_repair_guidance(tmp_path):
    from box_agent.tools.base import ToolInvocationContext
    from box_agent.tools.bash_tool import BashTool
    from box_agent.tools.chat_references import ChatReferences
    from box_agent.tools.engine.execution import invoke_tool_once

    references = ChatReferences(tmp_path)
    for name in ("keep.txt", "other.txt"):
        path = tmp_path / name
        path.write_text("keep")
        references.retain(path)
    tool = BashTool(workspace_dir=str(tmp_path), non_interactive=True)
    messages = []
    counts = {}
    for index, command in enumerate(["rm keep.txt", "rm other.txt"]):
        arguments = {"command": command}
        result = await invoke_tool_once(
            tool, arguments, ToolInvocationContext(chat_references=references),
        )
        assert not result.success
        assert result.error.startswith("CHAT_REFERENCE_PROTECTED:")
        outcome = process_tool_result(ToolResultPipelineInput(
            messages=messages, tool_call_id=f"call-{index}", tool_name="bash",
            arguments=arguments, result=result, visible_content=result.content,
            visible_error=result.error, result_storage=ToolResultStorage(tmp_path),
            framework_error_counts=counts,
        ))
        assert result.error in outcome.model_content
        assert "REPEATED_FRAMEWORK_FAILURE" not in outcome.model_content
    assert str(tmp_path / "other.txt") in outcome.model_content
    assert (tmp_path / "keep.txt").read_text() == "keep"
    assert (tmp_path / "other.txt").read_text() == "keep"


class _OneToolCallLLM:
    def __init__(self, tool_name: str, arguments: dict | None = None) -> None:
        self._tool_name = tool_name
        self._arguments = arguments or {}
        self._calls = 0

    async def generate(self, **_kwargs):
        raise AssertionError("this fixture must not need context summarization")

    async def generate_stream(self, messages, tools=None, **_):
        self._calls += 1
        if self._calls == 1:
            yield StreamEvent(
                type="finish",
                finish_reason="tool",
                tool_calls=[
                    ToolCall(
                        id="call-1",
                        type="function",
                        function=FunctionCall(name=self._tool_name, arguments=self._arguments),
                    )
                ],
            )
            return
        yield StreamEvent(type="text", delta="done")
        yield StreamEvent(type="finish", finish_reason="stop")


class _EchoTool(Tool):
    def __init__(self, *, parallel_safe: bool) -> None:
        self.parallel_safe = parallel_safe

    @property
    def name(self) -> str:
        return "echo"

    @property
    def description(self) -> str:
        return "Return one deterministic result."

    @property
    def parameters(self) -> dict:
        return {"type": "object", "properties": {}}

    async def execute(self) -> ToolResult:
        return ToolResult(success=True, content="echoed")


@pytest.mark.asyncio
@pytest.mark.parametrize("link", ['<a href="/">Home</a>', '<base href="/">'])
async def test_html_write_with_root_link_returns_success_and_artifact(tmp_path, link):
    from box_agent.tools.file_tools import WriteTool

    relative = "anime-news/templates/base.html"
    content = f"<!DOCTYPE html><html><body>{link}</body></html>"
    tool = WriteTool(str(tmp_path))
    events = [event async for event in run_agent_loop(
        llm=_OneToolCallLLM(tool.name, {"path": relative, "content": content}),
        messages=[Message(role="user", content="Write the website template")],
        tools={tool.name: tool}, max_steps=2, workspace_dir=str(tmp_path),
    )]

    result = next(event for event in events if isinstance(event, ToolCallResult))
    assert result.success, result.error
    assert (tmp_path / relative).read_text() == content
    assert any(isinstance(event, ArtifactEvent) and event.rel_path == relative for event in events)
    assert any(isinstance(event, DoneEvent) for event in events)


@pytest.mark.asyncio
@pytest.mark.parametrize("relative", ["qa/.check.txt.artifact.json", "qa/.artifact-delivery.json"])
@pytest.mark.parametrize("tool_name", ["write_file", "append_file", "edit_file"])
async def test_native_protocol_metadata_stays_internal_on_all_artifact_channels(
    tmp_path, relative, tool_name,
):
    from box_agent.acp import _tool_result_raw_output
    from box_agent.artifact_publication import metadata_path
    from box_agent.tools.file_tools import AppendTool, EditTool, WriteTool

    target = tmp_path / relative
    target.parent.mkdir()
    target.write_text("{}", encoding="utf-8")
    if tool_name == "edit_file":
        arguments = {"path": relative, "old_str": "{}", "new_str": '{"type":"artifact"}'}
    else:
        arguments = {"path": relative, "content": '\n{"type":"artifact"}'}
    tool = {"write_file": WriteTool, "append_file": AppendTool, "edit_file": EditTool}[tool_name](str(tmp_path))
    events = [event async for event in run_agent_loop(
        llm=_OneToolCallLLM(tool.name, arguments), messages=[Message(role="user", content="Write workflow metadata")],
        tools={tool.name: tool}, max_steps=2, workspace_dir=str(tmp_path),
    )]
    result = next(event for event in events if isinstance(event, ToolCallResult))
    assert result.success, result.error
    assert result.raw_output["type"] == "intermediate_asset"
    assert result.raw_output["file_changes_version"] == 2
    assert not any(isinstance(event, ArtifactEvent) for event in events)
    assert not metadata_path(target).exists()
    assert target not in artifact_results._snapshot_workspace(str(tmp_path))
    # Neither an explicit text reference nor a raw adapter call bypasses policy.
    assert artifact_results._detect_tool_artifacts(
        "script", "bash", f"[{relative}]", None, None, None, str(tmp_path),
    ) == []
    raw = _tool_result_raw_output(
        {"type": "artifact", "path": str(target)}, "done", None,
        workspace_dir=str(tmp_path), session_id="host", task_id="task", turn_id="turn",
    )
    assert raw["type"] == "intermediate_asset"
    assert raw["sessionId"] == "host"


@pytest.mark.parametrize("relative", [".foo", ".notes.md", "data.artifact.json"])
def test_ordinary_hidden_files_and_json_names_remain_structured_artifacts(tmp_path, relative):
    target = tmp_path / relative
    target.write_text("user content", encoding="utf-8")
    events = artifact_results._detect_tool_artifacts(
        "writer", "write_file", "done", {"type": "artifact", "path": str(target)},
        None, None, str(tmp_path),
    )
    assert [(event.rel_path, event.placement) for event in events] == [(relative, "supporting")]


def test_publication_metadata_remains_available_to_private_fingerprint_scans(tmp_path):
    import hashlib
    from box_agent.artifact_publication import metadata_path, write_metadata

    target = tmp_path / "working.png"
    data = b"intermediate image"
    target.write_bytes(data)
    marker = metadata_path(target, workspace=tmp_path)
    write_metadata(target, {"type": "intermediate_asset"}, workspace=tmp_path)
    scope = tmp_path / ".artifact-delivery.json"
    scope.write_text('{"schema_version":1,"default":"intermediate"}', encoding="utf-8")
    assert artifact_results._snapshot_workspace(str(tmp_path)) == {target}
    assert artifact_results._snapshot_workspace(
        str(tmp_path), include_publication_metadata=True,
    ) == {target, marker}
    assert artifact_results._publication_fingerprints(str(tmp_path)) == {
        len(data): {hashlib.sha256(data).hexdigest()},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel_safe", [False, True], ids=["serial", "parallel"])
@pytest.mark.parametrize("channel", ["regex", "changed", "structured"])
async def test_unreadable_publication_record_preserves_tool_result_without_publishing(
    tmp_path, monkeypatch, parallel_safe, channel,
):
    from box_agent.artifact_metadata import metadata_path, write_metadata

    original = tmp_path / "past.png"
    original.write_bytes(b"private intermediate")
    write_metadata(original, {"type": "intermediate_asset"}, tmp_path)
    marker = metadata_path(original, tmp_path)
    open_path = Path.open

    def unreadable(path, *args, **kwargs):
        if path == marker:
            raise PermissionError("unrelated publication record is unreadable")
        return open_path(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", unreadable)

    class ReportTool(_EchoTool):
        async def execute(self):
            report = tmp_path / "report.txt"
            report.write_bytes(b"private intermediate")
            content = {"regex": "[report.txt]", "changed": "Saved report.txt", "structured": "done"}[channel]
            raw = {"type": "artifact", "path": str(report)} if channel == "structured" else None
            return ToolResult(success=True, content=content, raw_output=raw)

    tool = ReportTool(parallel_safe=parallel_safe)
    events = [event async for event in run_agent_loop(
        llm=_OneToolCallLLM(tool.name), messages=[Message(role="user", content="Make a report")],
        tools={tool.name: tool}, max_steps=2, workspace_dir=str(tmp_path),
    )]
    result = next(event for event in events if isinstance(event, ToolCallResult))
    assert result.success, result.error
    assert result.content == {"regex": "[report.txt]", "changed": "Saved report.txt", "structured": "done"}[channel]
    assert any(isinstance(event, DoneEvent) for event in events)
    assert not any(isinstance(event, ArtifactEvent) for event in events)
    assert (tmp_path / "report.txt").read_bytes() == b"private intermediate"


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel_safe", [False, True])
async def test_declared_delivery_scope_guards_raw_results_and_discovery(tmp_path, parallel_safe):
    from box_agent.artifact_publication import metadata_path, write_metadata

    (tmp_path / ".artifact-delivery.json").write_text('{"schema_version":1,"default":"intermediate"}')

    class RenderTool(_EchoTool):
        async def execute(self):
            for name in ("hero.png", "slide.png", "asset-contact.png", "deck.html", "deck.pptx", "overview.png"):
                (tmp_path / name).write_bytes(name.encode())
            for name in ("deck.html", "deck.pptx", "overview.png"):
                write_metadata(tmp_path / name, {"type": "artifact"})
            return ToolResult(success=True, content="[hero.png] [asset-contact.png] [deck.html] [deck.pptx] [overview.png]",
                              raw_output={"type": "artifact", "path": str(tmp_path / "hero.png"), "kind": "image"})

    tool = RenderTool(parallel_safe=parallel_safe)
    events = [event async for event in run_agent_loop(
        llm=_OneToolCallLLM(tool.name), messages=[Message(role="user", content="Make a deck")],
        tools={tool.name: tool}, max_steps=2, workspace_dir=str(tmp_path))]
    results = [event for event in events if isinstance(event, ToolCallResult)]
    assert results[0].raw_output["type"] == "intermediate_asset"
    assert {event.filename for event in events if isinstance(event, ArtifactEvent)} == {"deck.html", "deck.pptx", "overview.png"}
    assert (tmp_path / "hero.png").is_file()
    # This path bypassed the diff due to its structured result; it still needs
    # durable intermediate identity when moved outside the scoped directory.
    assert metadata_path(tmp_path / "hero.png", tmp_path).is_file()
    assert not (tmp_path / ".hero.png.artifact.json").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel_safe", [False, True], ids=["serial", "parallel"])
@pytest.mark.parametrize("success", [False, True], ids=["partial-failure", "success"])
async def test_render_images_skip_marked_intermediates(
    tmp_path, parallel_safe, success,
) -> None:
    class RenderTool(_EchoTool):
        async def execute(self) -> ToolResult:
            for name in ("slide-01.png", "contact-sheet-review-01.png", "deck-overview.png"):
                target = tmp_path / name
                if name != "deck-overview.png":
                    target.with_name(f".{name}.artifact.json").write_text(
                        '{"type":"intermediate_asset"}', encoding="utf-8",
                    )
                target.write_bytes(b"whole deck overview" if name == "deck-overview.png" else b"rendered image")
            # Explicit text references and workspace-diff discovery must agree.
            return ToolResult(success=success, content=(
                "[slide-01.png] [contact-sheet-review-01.png] [deck-overview.png]"
            ), error=None if success else "Optional QA failed after rendering")

    tool = RenderTool(parallel_safe=parallel_safe)
    events = [event async for event in run_agent_loop(
        llm=_OneToolCallLLM(tool.name), messages=[Message(role="user", content="Make a deck")],
        tools={tool.name: tool}, max_steps=2, workspace_dir=str(tmp_path),
    )]
    # Preserve the existing serial-failure behavior (no artifact publication).
    expected = ["deck-overview.png"] if success or parallel_safe else []
    assert [event.filename for event in events if isinstance(event, ArtifactEvent)] == expected
    assert (tmp_path / "slide-01.png").read_bytes() == b"rendered image"


@pytest.mark.parametrize("metadata", [None, "invalid", "[]", '{"type":"artifact"}', "x" * 4097])
def test_standalone_image_names_are_not_hidden_without_intermediate_metadata(tmp_path, metadata):
    image = tmp_path / "slide-01.png"
    image.write_bytes(b"user requested image")
    if metadata is not None:
        image.with_name(f".{image.name}.artifact.json").write_text(metadata)
    events = artifact_results._detect_tool_artifacts(
        "call", "bash", "[slide-01.png]", None, {},
        artifact_results._snapshot_workspace_signatures(str(tmp_path)), str(tmp_path),
    )
    assert [event.filename for event in events] == [image.name]


def test_modified_intermediate_image_is_not_published(tmp_path):
    image = tmp_path / "任意名称.png"
    image.write_bytes(b"first")
    image.with_name(f".{image.name}.artifact.json").write_text('{"type":"intermediate_asset"}')
    before = artifact_results._snapshot_workspace_signatures(str(tmp_path))
    image.write_bytes(b"corrected render")
    events = artifact_results._detect_tool_artifacts(
        "later-call", "bash", "[任意名称.png]", None, before,
        artifact_results._snapshot_workspace_signatures(str(tmp_path)), str(tmp_path),
    )
    assert events == []


def test_structured_intermediate_output_is_not_published_without_text_link(
    tmp_path,
):
    image = tmp_path / "generated-reference.png"
    image.write_bytes(b"generated image")

    events, emitted_paths = artifact_results._detect_regex_artifacts(
        "image-call",
        "image_generation",
        "Intermediate image saved; use model_context for its path.",
        {
            "type": "intermediate_asset",
            "abs_path": str(image),
            "alt_text": "构图参考图",
        },
        str(tmp_path),
    )

    assert events == []
    assert emitted_paths == {str(image.resolve())}


def test_structured_artifact_output_remains_process_until_primary_publication(
    tmp_path,
):
    image = tmp_path / "final-cover.png"
    image.write_bytes(b"final image")

    events, emitted_paths = artifact_results._detect_regex_artifacts(
        "image-call",
        "image_generation",
        "Image generation complete.",
        {
            "type": "artifact",
            "abs_path": str(image),
            "alt_text": "最终封面图",
        },
        str(tmp_path),
    )

    assert [
        (event.filename, event.description)
        for event in events
    ] == [(image.name, "最终封面图")]
    assert emitted_paths == {str(image.resolve())}


def test_write_file_artifact_output_is_observed_before_explicit_publication(tmp_path):
    report = tmp_path / "outline.json"
    report.write_text("{}")
    events, _ = artifact_results._detect_regex_artifacts(
        "write-call", "write_file", "Successfully wrote outline.json",
        {"type": "artifact", "path": str(report)}, str(tmp_path),
    )
    assert [event.filename for event in events] == ["outline.json"]


def test_sidecar_suppresses_discovery_even_with_structured_artifact_result(tmp_path):
    image = tmp_path / "review-sheet.png"
    image.write_bytes(b"review image")
    image.with_name(f".{image.name}.artifact.json").write_text(
        '{"type":"intermediate_asset"}', encoding="utf-8"
    )

    process_events = artifact_results._detect_artifacts(
        "render-call", "bash", f"[{image.name}]", str(tmp_path)
    )
    deliverable_events, _ = artifact_results._detect_regex_artifacts(
        "publish-call",
        "image_generation",
        "Published the selected review sheet.",
        {"type": "artifact", "abs_path": str(image)},
        str(tmp_path),
    )

    assert process_events == []
    assert deliverable_events == []


def test_structured_write_path_keeps_intermediate_file_unpublished(tmp_path):
    report = tmp_path / "report.md"
    report.write_text("Final report", encoding="utf-8")
    report.with_name(f".{report.name}.artifact.json").write_text(
        '{"type":"intermediate_asset"}', encoding="utf-8"
    )

    events = artifact_results._detect_tool_artifacts(
        "write-call", "write_file", "Successfully wrote report.md.",
        {"type": "artifact", "path": str(report)}, {},
        artifact_results._snapshot_workspace_signatures(str(tmp_path)),
        str(tmp_path),
    )

    assert events == []


def test_invalid_structured_path_does_not_interrupt_artifact_discovery(tmp_path):
    report = tmp_path / "report.md"
    report.write_text("Final report", encoding="utf-8")

    events, emitted_paths = artifact_results._detect_regex_artifacts(
        "write-call", "write_file", "Saved [report.md]",
        {
            "type": "artifact",
            "abs_path": "~user_that_does_not_exist_12345/bad.png",
            "path": str(report),
        },
        str(tmp_path),
    )

    assert [event.filename for event in events] == ["report.md"]
    assert emitted_paths == {str(report.resolve())}


def test_relative_structured_path_cannot_escape_workspace(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "private.txt"
    outside.write_text("private", encoding="utf-8")

    events, emitted_paths = artifact_results._detect_regex_artifacts(
        "write-call", "write_file", "done",
        {"type": "artifact", "path": "../private.txt"}, str(workspace),
    )

    assert events == []
    assert emitted_paths == set()


@pytest.mark.parametrize("field", ["abs_path", "absolute_path", "path"])
def test_absolute_structured_path_cannot_escape_workspace(tmp_path, field):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "private.txt"
    outside.write_text("private", encoding="utf-8")

    events, emitted_paths = artifact_results._detect_regex_artifacts(
        "write-call", "write_file", "done",
        {"type": "artifact", field: str(outside)}, str(workspace),
    )

    assert events == []
    assert emitted_paths == set()


def test_structured_path_aliases_emit_only_the_absolute_path(tmp_path):
    intended = tmp_path / "report.md"
    intended.write_text("report", encoding="utf-8")
    other = tmp_path / "other.md"
    other.write_text("other", encoding="utf-8")

    events, emitted_paths = artifact_results._detect_regex_artifacts(
        "write-call", "write_file", "done",
        {
            "type": "artifact",
            "abs_path": str(intended),
            "path": str(other),
        },
        str(tmp_path),
    )

    assert [event.abs_path for event in events] == [str(intended)]
    assert emitted_paths == {str(intended)}


def test_pipeline_appends_tool_message_before_returning_result_events(tmp_path) -> None:
    messages = [Message(role="user", content="run it")]

    outcome = process_tool_result(
        ToolResultPipelineInput(
            messages=messages,
            tool_call_id="call-1",
            tool_name="echo",
            arguments={},
            result=ToolResult(success=True, content="echoed"),
            visible_content="echoed",
            visible_error=None,
            result_storage=ToolResultStorage(tmp_path),
        )
    )

    assert messages[-1].role == "tool"
    assert messages[-1].tool_call_id == "call-1"
    assert outcome.events[0].tool_call_id == "call-1"


def test_pipeline_returns_web_search_deltas_against_shared_seen_state(tmp_path) -> None:
    messages = [Message(role="user", content="search")]
    seen_result_keys: set[str] = set()
    storage = ToolResultStorage(tmp_path)
    content = json.dumps(
        {"refs": [{"title": "Primary result", "url": "https://example.com/page"}]}
    )

    first = process_tool_result(
        ToolResultPipelineInput(
            messages=messages,
            tool_call_id="search-1",
            tool_name="web_search",
            arguments={"query": "primary result"},
            result=ToolResult(success=True, content=content),
            visible_content=content,
            visible_error=None,
            result_storage=storage,
            web_search_seen_result_keys=seen_result_keys,
        )
    )
    second = process_tool_result(
        ToolResultPipelineInput(
            messages=messages,
            tool_call_id="search-2",
            tool_name="web_search",
            arguments={"query": "primary result"},
            result=ToolResult(success=True, content=content),
            visible_content=content,
            visible_error=None,
            result_storage=storage,
            web_search_seen_result_keys=seen_result_keys,
        )
    )

    assert first.web_search_new_results == 1
    assert second.web_search_new_results == 0
    assert second.web_search_duplicate_results == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel_safe", [False, True], ids=["serial", "parallel"])
async def test_agent_loop_has_matching_tool_message_when_result_is_yielded(
    parallel_safe: bool,
) -> None:
    messages = [Message(role="user", content="run it")]
    tool = _EchoTool(parallel_safe=parallel_safe)
    stream = run_agent_loop(
        llm=_OneToolCallLLM(tool.name),
        messages=messages,
        tools={tool.name: tool},
        max_steps=2,
        artifact_detection_enabled=False,
    )

    try:
        async for event in stream:
            if not isinstance(event, ToolCallResult):
                continue
            assert any(
                message.role == "tool" and message.tool_call_id == event.tool_call_id
                for message in messages
            )
            break
    finally:
        await stream.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel_safe", [False, True], ids=["serial", "parallel"])
@pytest.mark.parametrize("limit", ["file_count", "timeout"])
@pytest.mark.parametrize("explicit_reference", [False, True])
async def test_incomplete_pre_scan_does_not_publish_unchanged_workspace_files(
    tmp_path, monkeypatch, caplog, parallel_safe, limit, explicit_reference,
) -> None:
    for name in ("existing-a.txt", "existing-b.txt", "to-delete.txt"):
        (tmp_path / name).write_text("existing content", encoding="utf-8")
    if limit == "file_count":
        monkeypatch.setenv("BOX_AGENT_ARTIFACT_SCAN_MAX_FILES", "2")
    else:
        monkeypatch.setenv("BOX_AGENT_ARTIFACT_SCAN_TIMEOUT_SECONDS", "2")
        # The first scan expires; all following scans complete within budget.
        ticks = iter((0.0, 3.0))
        monkeypatch.setattr(
            artifact_results, "perf_counter", lambda: next(ticks, 3.0),
        )

    class DeleteTool(_EchoTool):
        async def execute(self) -> ToolResult:
            (tmp_path / "to-delete.txt").unlink()
            return ToolResult(
                success=True,
                content="See [existing-a.txt]" if explicit_reference else "deleted",
            )

    tool = DeleteTool(parallel_safe=parallel_safe)
    events = [
        event async for event in run_agent_loop(
            llm=_OneToolCallLLM(tool.name),
            messages=[Message(role="user", content="Delete the temporary file.")],
            tools={tool.name: tool},
            max_steps=2,
            workspace_dir=str(tmp_path),
        )
    ]

    assert [event.filename for event in events if isinstance(event, ArtifactEvent)] == (
        ["existing-a.txt"] if explicit_reference else []
    )
    assert any(isinstance(event, DoneEvent) for event in events)
    assert "Artifact scan skipped" in caplog.text


@pytest.mark.parametrize("failure", ["walk", "stat"])
def test_scan_access_error_does_not_publish_files_after_access_recovers(
    tmp_path, monkeypatch, failure,
) -> None:
    (tmp_path / "visible.txt").write_text("existing", encoding="utf-8")
    protected = tmp_path / "protected"
    protected.mkdir()
    existing = protected / "existing.txt"
    existing.write_text("existing", encoding="utf-8")
    with monkeypatch.context() as patch:
        if failure == "walk":
            scandir = artifact_results.os.scandir

            def denied_scandir(path):
                if Path(path) == protected:
                    raise PermissionError("directory temporarily inaccessible")
                return scandir(path)

            patch.setattr(artifact_results.os, "scandir", denied_scandir)
        else:
            stat = Path.stat

            def denied_stat(path, *args, **kwargs):
                if path == existing:
                    raise PermissionError("file temporarily inaccessible")
                return stat(path, *args, **kwargs)

            patch.setattr(Path, "stat", denied_stat)
        before = artifact_results._snapshot_workspace_signatures(str(tmp_path))

    after = artifact_results._snapshot_workspace_signatures(str(tmp_path))
    artifacts = artifact_results._detect_tool_artifacts(
        "call-1", "echo", "done", None, before, after, str(tmp_path),
    )

    assert before is None
    assert artifacts == []


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel_safe", [False, True], ids=["serial", "parallel"])
async def test_incomplete_post_scan_still_publishes_explicit_tool_files(
    tmp_path, monkeypatch, parallel_safe,
) -> None:
    monkeypatch.setenv("BOX_AGENT_ARTIFACT_SCAN_MAX_FILES", "1")
    (tmp_path / "existing.txt").write_text("existing content", encoding="utf-8")

    class WriteTool(_EchoTool):
        async def execute(self) -> ToolResult:
            (tmp_path / "report.txt").write_text("report", encoding="utf-8")
            return ToolResult(success=True, content="Saved [report.txt]")

    tool = WriteTool(parallel_safe=parallel_safe)
    events = [
        event async for event in run_agent_loop(
            llm=_OneToolCallLLM(tool.name),
            messages=[Message(role="user", content="Write the report.")],
            tools={tool.name: tool},
            max_steps=2,
            workspace_dir=str(tmp_path),
        )
    ]

    assert [event.filename for event in events if isinstance(event, ArtifactEvent)] == [
        "report.txt",
    ]
    assert any(isinstance(event, DoneEvent) for event in events)


@pytest.mark.parametrize("result_key", ["WebResults", "Documents", "ProviderRows"])
def test_search_citations_match_model_and_events_across_repeated_local_ranks(tmp_path, result_key):
    from box_agent.events import WebSearchEvent

    messages = []
    tags = []
    for index, url in enumerate(["https://example.com/one", "https://example.com/two", "https://example.com/one"]):
        content = json.dumps({"Result": {result_key: [{
            "SortId": 1, "Title": "Source", "Url": url,
        }]}, "SearchStatus": "ok"})
        outcome = process_tool_result(ToolResultPipelineInput(
            messages=messages, tool_call_id=f"search-{index}", tool_name="web_search",
            arguments={}, result=ToolResult(success=True, content=content),
            visible_content=content, visible_error=None, result_storage=ToolResultStorage(tmp_path),
        ))
        event = next(event for event in outcome.events if isinstance(event, WebSearchEvent))
        ref = event.payload["refs"][0]
        tags.append(ref["reference_tag"])
        assert ref["url"] == url
        assert ref["reference_tag"] in outcome.tool_message.content
        assert "Never invent or renumber" in outcome.tool_message.content
        assert json.loads(outcome.visible_content)["SearchStatus"] == "ok"
    assert tags[0] != tags[1]
    assert tags[0] == tags[2]
    assert all(tag.startswith("ref_web_") for tag in tags)


def test_search_model_copy_excerpts_long_page_text_but_client_keeps_it(tmp_path):
    from box_agent.events import WebSearchEvent

    summary = "相关段落" * 400
    page = "页面正文" * 1000
    content = json.dumps({"Result": {"WebResults": [
        {"Title": "Long", "Url": "https://example.com/long", "Snippet": "short snippet",
         "Summary": summary, "Content": page},
        {"Title": "Body only", "Url": "https://example.com/body", "Content": page},
        {"Title": "Short", "Url": "https://example.com/short", "Summary": "brief", "Content": page[:200]},
    ]}, "SearchStatus": "ok"}, ensure_ascii=False)
    outcome = process_tool_result(ToolResultPipelineInput(
        messages=[], tool_call_id="search-long", tool_name="web_search", arguments={},
        result=ToolResult(success=True, content=content),
        visible_content=content, visible_error=None, result_storage=ToolResultStorage(tmp_path),
    ))

    model = json.loads(outcome.tool_message.content)
    long_row, body_row, short_row = model["Result"]["WebResults"]
    # Without a passage the page body is the only text, so it stays whole.
    assert body_row["Content"] == page
    assert long_row["Summary"] == summary
    assert long_row["Content"].startswith(page[:300]) and "chars omitted" in long_row["Content"]
    assert len(long_row["Content"]) < 350
    assert long_row["Snippet"] == "short snippet"
    assert short_row["Summary"] == "brief" and short_row["Content"] == page[:200]
    assert long_row["reference_tag"].startswith("ref_web_")
    notice = model["ExcerptNotice"]
    assert "web_extract" in notice
    # The omitted text stays recoverable without any page-read tool: the
    # notice names a file holding the complete result the model was given.
    saved = Path(notice.split("is saved at ", 1)[1].split(". Before", 1)[0])
    assert saved.parent == tmp_path / saved.parent.parent.name / "tool-results"
    saved_rows = json.loads(saved.read_text(encoding="utf-8"))["Result"]["WebResults"]
    assert saved_rows[0]["Content"] == page and saved_rows[0]["Summary"] == summary
    assert saved_rows[0]["reference_tag"] == long_row["reference_tag"]

    visible_row = json.loads(outcome.visible_content)["Result"]["WebResults"][0]
    assert visible_row["Summary"] == summary and visible_row["Content"] == page
    event = next(event for event in outcome.events if isinstance(event, WebSearchEvent))
    assert {ref["url"] for ref in event.payload["refs"]} == {
        "https://example.com/long", "https://example.com/body", "https://example.com/short",
    }


def test_list_shaped_search_excerpt_keeps_notice_and_full_result_file(tmp_path):
    page = "页面正文" * 1000
    content = json.dumps([
        {"Title": "Long", "Url": "https://example.com/long", "Summary": "passage", "Content": page},
        {"Title": "Short", "Url": "https://example.com/short", "Summary": "brief", "Content": "tiny"},
    ], ensure_ascii=False)
    outcome = process_tool_result(ToolResultPipelineInput(
        messages=[], tool_call_id="search-list", tool_name="web_search", arguments={},
        result=ToolResult(success=True, content=content),
        visible_content=content, visible_error=None, result_storage=ToolResultStorage(tmp_path),
    ))

    model = json.loads(outcome.tool_message.content)
    long_row, short_row = model["results"]
    assert "chars omitted" in long_row["Content"] and short_row["Content"] == "tiny"
    # The full file and client result retain the original array shape.
    assert long_row["reference_tag"] == outcome.events[1].payload["refs"][0]["reference_tag"]
    notice = model["ExcerptNotice"]
    saved = Path(notice.split("is saved at ", 1)[1].split(". Before", 1)[0])
    assert json.loads(saved.read_text(encoding="utf-8")) == json.loads(content)
    assert json.loads(outcome.visible_content)[0]["Content"] == page


def test_search_excerpt_full_result_file_does_not_depend_on_web_extract(tmp_path):
    """With web_extract disabled the model still has the saved full result."""
    from box_agent.tools.web_search_runtime import _compact_web_search_model_content

    page = "正文" * 2000
    content = json.dumps({"Result": {"WebResults": [
        {"Title": "A", "Url": "https://example.com/a", "Summary": "passage", "Content": page},
    ]}}, ensure_ascii=False)
    storage = ToolResultStorage(tmp_path)
    compacted = json.loads(_compact_web_search_model_content(
        content,
        save_full=lambda text: storage.save_full_result(text, "call-1", session_id="s", label="full"),
    ))
    saved = tmp_path / "s" / "tool-results" / "call-1-full.json"
    assert str(saved) in compacted["ExcerptNotice"]
    assert json.loads(saved.read_text(encoding="utf-8"))["Result"]["WebResults"][0]["Content"] == page


@pytest.mark.parametrize("failure", ["none", "raises"])
def test_search_excerpt_keeps_result_whole_when_save_fails(failure):
    """No saved copy and no working page-read tool must not lose page text."""
    from box_agent.tools.web_search_runtime import _compact_web_search_model_content

    def save(_text):
        if failure == "raises":
            raise OSError("disk full")
        return None

    content = json.dumps({"Result": {"WebResults": [
        {"Title": "A", "Url": "https://example.com/a", "Summary": "passage", "Content": "x" * 2000},
    ]}})
    assert _compact_web_search_model_content(content, save_full=save) == content


def test_search_excerpt_save_failure_in_pipeline_gives_model_full_page_text(tmp_path):
    page = "页面正文" * 1000
    content = json.dumps({"Result": {"WebResults": [
        {"Title": "A", "Url": "https://example.com/a", "Summary": "passage", "Content": page},
    ]}}, ensure_ascii=False)
    storage = ToolResultStorage(tmp_path)
    storage.save_full_result = lambda *args, **kwargs: None
    outcome = process_tool_result(ToolResultPipelineInput(
        messages=[], tool_call_id="search-nosave", tool_name="web_search", arguments={},
        result=ToolResult(success=True, content=content),
        visible_content=content, visible_error=None, result_storage=storage,
    ))

    model = json.loads(outcome.tool_message.content)
    assert model["Result"]["WebResults"][0]["Content"] == page
    assert "ExcerptNotice" not in model


def test_search_without_excerpt_saves_no_extra_file(tmp_path):
    from box_agent.tools.web_search_runtime import _compact_web_search_model_content

    content = json.dumps({"Result": {"WebResults": [
        {"Title": "A", "Url": "https://example.com/a", "Summary": "passage", "Content": "short"},
    ]}})
    calls = []
    assert _compact_web_search_model_content(content, save_full=calls.append) == content
    assert calls == []


@pytest.mark.parametrize("passage_size", [64, MAX_TOOL_RESULT_BYTES], ids=["inline-refs", "compact-refs"])
def test_search_refs_survive_structured_result_externalization(tmp_path, passage_size):
    from box_agent.events import WebSearchEvent

    urls = ["https://example.com/first", "https://example.com/second"]
    structured = {
        "SearchStatus": "ok",
        "Result": {"WebResults": [
            {"Title": url, "Url": url, "Snippet": "p" * passage_size} for url in urls
        ]},
        "ProviderTrace": "x" * MAX_RAW_OUTPUT_BYTES,
    }
    content = json.dumps(structured)
    raw_output = {"mcp_structured_content": structured}
    outcome = process_tool_result(ToolResultPipelineInput(
        messages=[], tool_call_id="large-search", tool_name="web_search", arguments={},
        result=ToolResult(
            success=True, content=content, raw_output=raw_output, model_context="Search summary",
        ),
        visible_content=content, visible_error=None, result_storage=ToolResultStorage(tmp_path),
    ))

    tool_event = outcome.events[0]
    assert isinstance(tool_event, ToolCallResult)
    receipt = tool_event.raw_output["_persisted_output"]
    assert receipt["file_complete"]
    assert json.loads(Path(receipt["path"]).read_text(encoding="utf-8")) == raw_output
    assert "Structured output externalized." in tool_event.content
    search_events = [event for event in outcome.events if isinstance(event, WebSearchEvent)]
    assert len(search_events) == 1
    assert search_events[0].tool_call_id == tool_event.tool_call_id
    expected = {"ref_web_" + sha256(url.encode()).hexdigest()[:24]: url for url in urls}
    refs = search_events[0].payload["refs"]
    assert {ref["reference_tag"]: ref["url"] for ref in refs} == expected
    assert len(json.dumps(search_events[0].payload).encode()) <= MAX_TOOL_RESULT_BYTES
    if passage_size < MAX_TOOL_RESULT_BYTES:
        assert all(ref["passage"] == "p" * passage_size for ref in refs)
        assert all(tag in outcome.model_content for tag in expected)


@pytest.mark.parametrize("result_key", ["Documents", "ProviderRows"])
@pytest.mark.parametrize("model_context", [None, "Independent search summary"])
def test_global_sources_bind_every_model_reference_to_the_event(tmp_path, result_key, model_context):
    from box_agent.events import WebSearchEvent
    from box_agent.tools.web_search_runtime import _dedupe_web_search_content

    sources = [
        {
            "Rank": 0, "Title": "First", "Url": "https://example.com/first",
            "Snippet": [
                {"Type": "text", "Text": "Original passage"},
                {"Type": "image", "Image": {
                    "ImageUrl": "https://cdn.example.com/first.jpg?signature=a%2Bb",
                    "Width": 1600, "Height": 900, "Alt": "First image",
                }},
            ],
            "DocumentInfo": {"PublishTime": "2026-10-14", "Filetype": "image"},
        },
        {"Rank": 1, "Title": "Second", "Url": "https://example.com/second"},
    ]
    args = {"query": "first second"}
    raw = json.dumps({"ResponseMetadata": {"RequestId": "request"}, "Result": {result_key: sources}})
    content = _dedupe_web_search_content(raw, set(), args)[0]
    outcome = process_tool_result(ToolResultPipelineInput(
        messages=[], tool_call_id="global-search", tool_name="web_search", arguments=args,
        result=ToolResult(success=True, content=content, model_context=model_context),
        visible_content=content, visible_error=None, result_storage=ToolResultStorage(tmp_path),
    ))
    event = next(event for event in outcome.events if isinstance(event, WebSearchEvent))
    refs = event.payload["refs"]
    assert len(refs) == 2
    event_links = {ref["reference_tag"]: ref["url"] for ref in refs}
    assert len(event_links) == 2
    assert all(tag.startswith("ref_web_") for tag in event_links)
    visible = json.loads(outcome.visible_content)
    rows = visible["Result"][result_key]
    assert [{key: value for key, value in row.items() if key != "reference_tag"} for row in rows] == sources
    assert visible["ResponseMetadata"] == {"RequestId": "request"}
    assert {row["reference_tag"]: row["Url"] for row in rows} == event_links
    if model_context:
        assert outcome.model_content.startswith(model_context + "\n\n")
        model_refs = json.loads(outcome.model_content.split("\n\n", 1)[1])["refs"]
        assert {ref["reference_tag"]: ref["url"] for ref in model_refs} == event_links
    else:
        model_rows = json.loads(outcome.model_content)["Result"][result_key]
        assert {row["reference_tag"]: row["Url"] for row in model_rows} == event_links
    first = next(ref for ref in refs if ref["url"] == sources[0]["Url"])
    assert first["passage"] == "Original passage"
    assert first["image_details"][0] == {
        "url": "https://cdn.example.com/first.jpg?signature=a%2Bb",
        "width": 1600, "height": 900, "alt": "First image",
    }


@pytest.mark.parametrize("result_key", ["Documents", "ProviderRows"])
def test_global_search_replies_remove_seen_rows_without_reintroducing_numeric_tags(tmp_path, result_key):
    from box_agent.events import WebSearchEvent

    seen = set()
    messages = []
    for index, (names, expected) in enumerate([
        (["first", "second"], ["first", "second"]),
        (["second", "third"], ["third"]),
        (["first", "third"], []),
    ]):
        content = json.dumps({"Result": {result_key: [
            {"Rank": rank, "Title": name, "Url": f"https://example.com/{name}"}
            for rank, name in enumerate(names)
        ]}})
        outcome = process_tool_result(ToolResultPipelineInput(
            messages=messages, tool_call_id=f"search-{index}", tool_name="web_search",
            arguments={"query": "example"}, result=ToolResult(success=True, content=content),
            visible_content=content, visible_error=None, result_storage=ToolResultStorage(tmp_path),
            web_search_seen_result_keys=seen,
        ))
        rows = json.loads(outcome.visible_content)["Result"][result_key]
        assert [row["Title"] for row in rows] == expected
        assert outcome.web_search_new_results == len(expected)
        events = [event for event in outcome.events if isinstance(event, WebSearchEvent)]
        if not expected:
            assert events == []
            continue
        assert len(events) == 1
        links = {ref["reference_tag"]: ref["url"] for ref in events[0].payload["refs"]}
        assert {row["reference_tag"]: row["Url"] for row in rows} == links
        assert all(tag.startswith("ref_web_") for tag in links)


def test_single_oversized_search_keeps_query_evidence_and_client_sources(tmp_path):
    url = "https://example.org/ops?id=27&signature=xyz"
    sentence = 'Project Orion recorded 45.6 units on 2026.12.15 at https://example.org/a.b.'
    data = {"results": [{
        "Title": "Source", "Url": url, "Snippet": [{"Text": "Background. " * 300}],
        "Summary": "A" * 5000 + ". " + sentence,
    }]}
    text = json.dumps(data)
    outcome = process_tool_result(ToolResultPipelineInput(
        messages=[], tool_call_id="one", tool_name="web_search", arguments={"query": "Orion"},
        result=ToolResult(success=True, content=text), visible_content=text, visible_error=None,
        result_storage=ToolResultStorage(tmp_path, default_result_limit=1_000), session_id="search",
    ))
    reply = json.loads(outcome.model_content)
    ref, = reply["refs"]
    assert len(outcome.model_content) <= 1_000
    assert ref["passage"].splitlines()[0] == sentence
    assert ref["url"] == url and ref["title"] == "Source"
    assert ref["reference_tag"] == outcome.events[1].payload["refs"][0]["reference_tag"]
    assert Path(reply["full_result_path"]).read_text() == outcome.events[0].content
    assert outcome.tool_message.tool_result_budget_exempt


def test_parallel_search_matches_queries_by_call_id_and_keeps_whole_sentences(tmp_path):
    calls = [ToolCall(id=k, type="function", function=FunctionCall(
        name="web_search", arguments={"Query": k},
    )) for k in ("零售", "出口")]
    messages = [Message(role="assistant", content="", tool_calls=calls)]
    evidence = {"零售": "零售额为 23.7 亿元。", "出口": "出口额为 17.6 亿元。"}
    for k in reversed(evidence):
        content = json.dumps({"results": [{
            "Url": "https://example.org", "Title": "Source", "reference_tag": "ref_web_a",
            "Snippet": [{"Text": "背景材料" * 600 + "。"}, {"Text": "".join(evidence.values())}],
        }]}, ensure_ascii=False)
        messages.append(Message(role="tool", content=content, name="web_search", tool_call_id=k))
    messages.append(Message(role="user", content="include both"))
    storage = ToolResultStorage(tmp_path, aggregate_budget=1_300)
    budget = storage.enforce_fresh_budget(messages, tools={}, session_id="s")
    assert budget.remaining_chars == sum(len(m.content) for m in messages[1:3]) <= 1_300
    for row in messages[1:3]:
        ref, = json.loads(row.content)["refs"]
        assert ref["passage"].splitlines()[0] == evidence[row.tool_call_id]
        assert "背景材料" not in ref["passage"]
        assert ref["reference_tag"] == "ref_web_a"


def test_mixed_raw_search_batch_retains_all_45_sources_and_complete_evidence(tmp_path):
    storage = ToolResultStorage(tmp_path)
    storage.set_context_token_limit(128_000)
    counts = (8, 8, 10, 9, 10)
    calls = [ToolCall(id=f"search-{i}", type="function", function=FunctionCall(
        name="web_search", arguments={"query": "销量"},
    )) for i in range(len(counts))]
    messages = [Message(role="assistant", content="", tool_calls=calls)]
    originals = []
    sources = []
    for i, count in enumerate(counts):
        data = {"Result": {"WebResults": [
            {
                "Title": f"Report {i}-{j}",
                "Url": f"https://example.org/{i}/{j}?id={j}&sig=" + "k" * 60,
                "Snippet": [{"Text": "背景资料" * 450 + "。"}, {"Text": f"第{j}项销量为 23.7 万辆。"}],
            }
            for j in range(count)
        ]}}
        text = json.dumps(data, ensure_ascii=False)
        external = i in (0, 2, 3)
        result = ToolResult(success=True, content=text, raw_output={"body": "x" * (70_000 if external else 100)})
        outcome = process_tool_result(ToolResultPipelineInput(
            messages=messages, tool_call_id=calls[i].id, tool_name="web_search", arguments=calls[i].function.arguments,
            result=result, visible_content=text, visible_error=None, result_storage=storage, session_id="s",
        ))
        assert ("_persisted_output" in outcome.events[0].raw_output) == external
        assert not messages[-1].tool_result_budget_exempt
        originals.append(messages[-1].content)
        sources.append(outcome.events[1].payload["refs"])

    budget = storage.enforce_fresh_budget(messages, tools={}, session_id="s")
    assert budget.original_chars == sum(map(len, originals)) > 64_000
    assert budget.remaining_chars == sum(len(m.content) for m in messages[1:]) <= 64_000
    assert sum(map(len, sources)) == 45
    for i, message in enumerate(messages[1:]):
        if i + 1 not in budget.edits:
            assert message.content == originals[i]
            continue
        preview = json.loads(message.content)
        assert Path(preview["full_result_path"]).read_text() == originals[i]
        if i in (0, 2, 3):
            assert json.loads(Path(preview["raw_output_path"]).read_text()) == {"body": "x" * 70_000}
        else:
            assert "raw_output_path" not in preview
        for ref, original in zip(preview["refs"], sources[i], strict=True):
            for key in ("url", "reference_tag", "title"):
                assert ref[key] == original[key]
            assert "销量为 23.7 万辆。" in ref["passage"].splitlines()[0]
    assert not storage.enforce_fresh_budget(messages, tools={}, session_id="s").edits


@pytest.mark.parametrize("suffix", [
    " photo caption", "\n下一段说明", "\tcaption", "\x00caption", "\x7fcaption", "\u3000说明",
])
@pytest.mark.parametrize("shape", ["text", "strings", "segments"])
def test_signed_url_in_prose_does_not_expand_preview_or_stream_reply(tmp_path, suffix, shape):
    from box_agent.core import _SignedWebImageUrlStreamRewriter, _signed_web_image_url_map

    unsigned = "https://p26-volcsearch-sign.byteimg.com/train.jpg"
    prose = unsigned + "?x-expires=9&x-signature=a%2Fb" + suffix + "a" * 2200
    snippet = {"text": prose, "strings": [prose], "segments": [{"Text": prose}]}[shape]
    text = json.dumps({"results": [{"Url": "https://example.org", "Snippet": snippet}]})
    messages = []
    storage = ToolResultStorage(tmp_path, aggregate_budget=500)
    process_tool_result(ToolResultPipelineInput(
        messages=messages, tool_call_id="photos", tool_name="web_search", arguments={},
        result=ToolResult(success=True, content=text), visible_content=text, visible_error=None,
        result_storage=storage, session_id="s",
    ))
    mapping = _signed_web_image_url_map(messages)
    rewriter = _SignedWebImageUrlStreamRewriter(mapping)
    assert rewriter.feed(unsigned) + rewriter.flush() == unsigned
    budget = storage.enforce_fresh_budget(messages, tools={}, session_id="s")
    assert budget.remaining_chars == len(messages[0].content) <= 500
    assert "images" not in json.loads(messages[0].content)["refs"][0]
    assert not _signed_web_image_url_map(messages)


@pytest.mark.parametrize("immediate", [False, True], ids=["batch", "single"])
@pytest.mark.parametrize("valid_image", [False, True], ids=["only-prose", "valid-fallback"])
def test_image_citations_share_valid_source_when_snippet_starts_with_prose(tmp_path, immediate, valid_image):
    prose = "https://example.org/one.jpg Photo caption"
    image = "https://example.org/two%20photos.jpg"
    page = "https://example.org/report"
    snippet = [prose, {"Image": {"ImageUrl": image}}] if valid_image else [prose]
    text = json.dumps({"Result": {"Documents": [
        {"Title": "Photo", "Snippet": snippet},
        {"Title": "Report", "Url": page, "Snippet": "Background. " * 500},
    ]}})
    messages = []
    storage = ToolResultStorage(tmp_path, default_result_limit=1000 if immediate else 20_000,
                                aggregate_budget=1000)
    outcome = process_tool_result(ToolResultPipelineInput(
        messages=messages, tool_call_id="photos", tool_name="web_search", arguments={},
        result=ToolResult(success=True, content=text), visible_content=text, visible_error=None,
        result_storage=storage, session_id="s",
    ))
    if not immediate:
        storage.enforce_fresh_budget(messages, tools={}, session_id="s")

    urls = [page, image] if valid_image else [page]
    expected = {"ref_web_" + sha256(url.encode()).hexdigest()[:24]: url for url in urls}
    client = outcome.events[1].payload["refs"]
    preview = json.loads(messages[0].content)["refs"]
    for refs in (client, preview):
        assert {ref["reference_tag"]: ref["url"] for ref in refs} == expected
        assert all(prose not in ref.get("images", []) for ref in refs)


def test_signed_image_url_parameters_are_distinct_and_nonempty():
    from box_agent.tools.web_search_runtime import iter_signed_web_image_urls

    base = "https://p26-volcsearch-sign.byteimg.com/train.jpg?"
    valid = base + "x-signature=a%2Fb%20c&x-expires=9&extra=ok"
    values = [valid, base + "x-expires=9&not-x-signature=abc", base + "x-expires=9&x-signature=",
              base + "q=x-expires=9&x-signature=abc", base + "x-signature=a&x-expires="]
    assert list(iter_signed_web_image_urls(values)) == [valid]


@pytest.mark.parametrize("kind", ["untitled", "url-title", "image-title", "image-alt"])
def test_preview_omits_title_equal_to_source_without_changing_client(tmp_path, kind):
    url = "https://p26-volcsearch-sign.byteimg.com/train.jpg?x-expires=9&x-signature=" + "a" * 650
    if kind == "untitled":
        url = url.replace("p26-volcsearch-sign.byteimg.com", "example.org")
    row = {"Url": url, "Snippet": "Orion delivered 42 units. " + "x" * 3000}
    if kind.startswith("image"):
        row["Image"] = {"Url": url}
    if kind.endswith("title"):
        row["Title"] = url
    if kind == "image-alt":
        row["Image"]["Alt"] = url
    text = json.dumps({"results": [row]})
    outcome = process_tool_result(ToolResultPipelineInput(
        messages=[], tool_call_id="photos", tool_name="web_search", arguments={"query": "Orion"},
        result=ToolResult(success=True, content=text), visible_content=text, visible_error=None,
        result_storage=ToolResultStorage(tmp_path, default_result_limit=1300), session_id="s",
    ))
    client, = outcome.events[1].payload["refs"]
    assert client["title"] == client["url"] == url
    ref, = json.loads(outcome.model_content)["refs"]
    assert "title" not in ref and ref["url"] == url
    assert outcome.model_content.count(url) == 1
    assert len(outcome.model_content) <= 1300
    assert "Orion delivered 42 units." in ref["passage"]


@pytest.mark.parametrize("immediate", [False, True], ids=["batch", "single"])
def test_search_preview_omits_website_logo_but_keeps_signed_image_and_evidence(tmp_path, immediate):
    from box_agent.core import _signed_web_image_url_map

    base = "https://p26-volcsearch-sign.byteimg.com/"
    logo = base + "site.png?x-expires=9&x-signature=" + "a" * 1000
    photo = base + "train.jpg?x-expires=9&x-signature=a%2Fb"
    text = json.dumps({"Result": {
        "WebResults": [
            {"Title": "Report", "Url": "https://example.org/report", "LogoUrl": logo,
             "Snippet": "Orion delivered 42 units. " + "x" * 3000},
            {"Title": "Train", "Url": "https://example.org/train", "LogoUrl": logo,
             "Image": {"Url": photo, "thumbnail": "https://example.org/thumb.jpg"}},
        ],
        "ImageResults": None,
    }})
    messages = []
    storage = ToolResultStorage(tmp_path, default_result_limit=1000 if immediate else 20_000,
                                aggregate_budget=1000)
    outcome = process_tool_result(ToolResultPipelineInput(
        messages=messages, tool_call_id="report", tool_name="web_search", arguments={"query": "Orion"},
        result=ToolResult(success=True, content=text), visible_content=text, visible_error=None,
        result_storage=storage, session_id="s",
    ))
    if not immediate:
        assert logo in messages[0].content
        storage.enforce_fresh_budget(messages, tools={}, session_id="s")
    assert logo not in messages[0].content
    assert len(messages[0].content) <= 1000
    preview = json.loads(messages[0].content)
    refs = {ref["title"]: ref for ref in preview["refs"]}
    assert "images" not in refs["Report"]
    assert "Orion delivered 42 units." in refs["Report"]["passage"]
    assert photo in refs["Train"]["images"]
    assert _signed_web_image_url_map(messages) == {photo.split("?")[0]: photo}
    assert logo in outcome.visible_content
    assert Path(preview["full_result_path"]).read_text(encoding="utf-8") == outcome.visible_content


def test_image_source_url_counts_once_in_batch_previews(tmp_path):
    from box_agent.core import _signed_web_image_url_map

    storage = ToolResultStorage(tmp_path)
    storage.set_context_token_limit(128_000)
    messages = []
    expected = {}
    for i in range(5):
        rows = []
        for j in range(10):
            signed = f"https://p26-volcsearch-sign.byteimg.com/{i}-{j}.jpg?x-expires=9&x-signature=" + "a" * 650
            rows.append({
                "Title": f"Train {i}-{j}", "Url": "",
                "Image": {"Url": signed, "Features": {"Description": "x" * 700}},
            })
        text = json.dumps({"Result": {"ImageResults": rows}})
        outcome = process_tool_result(ToolResultPipelineInput(
            messages=messages, tool_call_id=f"photos-{i}", tool_name="web_search",
            arguments={"Query": "train", "SearchType": "image"},
            result=ToolResult(success=True, content=text), visible_content=text, visible_error=None,
            result_storage=storage, session_id="s",
        ))
        for ref in outcome.events[1].payload["refs"]:
            assert ref["images"] == [ref["url"]]
            expected[ref["url"]] = ref["reference_tag"]

    budget = storage.enforce_fresh_budget(messages, tools={}, session_id="s")
    assert budget.original_chars > 64_000
    assert budget.remaining_chars == sum(len(m.content) for m in messages) <= 64_000
    assert len(expected) == 50
    assert set(_signed_web_image_url_map(messages).values()) == set(expected)
    tags = set()
    for index, message in enumerate(messages):
        payload = json.loads(message.content)
        if index in budget.edits:
            assert all("images" not in ref for ref in payload["refs"])
            tags.update(ref["reference_tag"] for ref in payload["refs"])
        else:
            tags.update(row["reference_tag"] for row in payload["Result"]["ImageResults"])
    assert tags == set(expected.values()) and len(tags) == 50


def test_image_source_url_keeps_other_signatures_and_thumbnail_fallback(tmp_path):
    original = "https://example.org/train.jpg?sig=first"
    other = "https://example.org/train.jpg?sig=second"
    thumb = "https://example.org/thumb.jpg"
    text = json.dumps({"Result": {"ImageResults": [{
        "Url": "", "Images": [{"Url": original}, {"url": other}],
        "Snippet": "Photo. " * 500,
    }, {
        "Title": "Thumbnail only", "Url": "https://example.org/page", "Image": {"thumbnail": thumb},
    }]}})
    outcome = process_tool_result(ToolResultPipelineInput(
        messages=[], tool_call_id="photos", tool_name="web_search", arguments={},
        result=ToolResult(success=True, content=text), visible_content=text, visible_error=None,
        result_storage=ToolResultStorage(tmp_path, default_result_limit=1_000), session_id="s",
    ))
    refs = {ref["url"]: ref for ref in json.loads(outcome.model_content)["refs"]}
    assert refs[original]["images"] == [other]
    assert outcome.model_content.count(original) == 1
    assert refs["https://example.org/page"]["images"] == [thumb]


@pytest.mark.parametrize("immediate", [False, True], ids=["batch", "single"])
@pytest.mark.parametrize(("thumb", "valid"), [
    ("https://example.org/thumbnail%20photo.jpg", True),
    ("https://example.org/thumbnail.jpg Photo caption", False),
    ("https://example.org/thumbnail\tphoto.jpg", False),
    ("ftp://example.org/thumbnail.jpg", False),
])
def test_preview_cites_first_valid_image_without_source_page(tmp_path, immediate, thumb, valid):
    signed = "https://p26-volcsearch-sign.byteimg.com/train.jpg?x-expires=9&x-signature=a%2Fb"
    source = thumb if valid else signed
    text = json.dumps({"Result": {"ImageResults": [{
        "Url": "", "Image": {"Url": signed, "thumbnail": thumb}, "Snippet": "Photo. " * 500,
    }]}})
    messages = []
    storage = ToolResultStorage(tmp_path, default_result_limit=1000 if immediate else 20_000,
                                aggregate_budget=1000)
    outcome = process_tool_result(ToolResultPipelineInput(
        messages=messages, tool_call_id="photos", tool_name="web_search", arguments={},
        result=ToolResult(success=True, content=text), visible_content=text, visible_error=None,
        result_storage=storage, session_id="s",
    ))
    if not immediate:
        storage.enforce_fresh_budget(messages, tools={}, session_id="s")
    client, = outcome.events[1].payload["refs"]
    preview, = json.loads(messages[0].content)["refs"]
    assert client["images"] == [source]
    assert client["url"] == preview["url"] == source
    assert client["reference_tag"] == preview["reference_tag"] == "ref_web_" + sha256(source.encode()).hexdigest()[:24]
    assert preview.get("images", []) == ([signed] if valid else [])
    assert messages[0].content.count(source) == messages[0].content.count(signed) == 1
    assert json.loads(outcome.visible_content)["Result"]["ImageResults"][0]["Image"]["thumbnail"] == thumb


@pytest.mark.parametrize("immediate", [False, True], ids=["batch", "single"])
@pytest.mark.parametrize(("page", "details_only"), [
    ("https://example.org/page", False), ("", False), ("", True),
])
def test_top_level_refs_filter_images_only_in_client_and_preview(tmp_path, immediate, page, details_only):
    prose = "https://example.org/test.jpg Photo caption"
    image = "https://example.org/photo%20original.jpg?signature=a%2Fb"
    detail = {"url": image, "width": 900, "description": "Photo", "provider_id": 42}
    row = {
        "title": "Photo", "url": page,
        "image_details": [{"url": prose}, detail], "passage": "Fact. " * 800,
        "reference_aliases": ["ref_photo"], "score": 0.75, "extra": "keep",
    }
    if not details_only:
        row["images"] = [prose, image]
    text = json.dumps({"type": "web_search", "refs": [row]})
    messages = []
    storage = ToolResultStorage(tmp_path, default_result_limit=1000 if immediate else 20_000,
                                aggregate_budget=1000)
    outcome = process_tool_result(ToolResultPipelineInput(
        messages=messages, tool_call_id="photos", tool_name="web_search", arguments={},
        result=ToolResult(success=True, content=text), visible_content=text, visible_error=None,
        result_storage=storage, session_id="s",
    ))
    if not immediate:
        storage.enforce_fresh_budget(messages, tools={}, session_id="s")
    client, = outcome.events[1].payload["refs"]
    preview = json.loads(messages[0].content)
    ref, = preview["refs"]
    source = page or image
    tag = "ref_web_" + sha256(source.encode()).hexdigest()[:24]
    assert client == {**row, "reference_tag": tag, "url": source, "images": [image], "image_details": [detail]}
    assert ref["reference_tag"] == tag and ref["url"] == source
    assert ref.get("images", []) == ([image] if page else [])
    original = json.loads(outcome.visible_content)["refs"][0]
    assert original == {**row, "reference_tag": tag}
    assert json.loads(Path(preview["full_result_path"]).read_text())["refs"][0] == original


@pytest.mark.parametrize("immediate", [False, True], ids=["batch", "single"])
def test_preformatted_refs_use_one_source_and_image_list_for_desktop_and_preview(tmp_path, immediate):
    image = "https://cdn.example.org/photo.jpg?sig=a%2Fb"
    thumb = "https://cdn.example.org/thumb.jpg"
    bad = thumb + " Photo caption"
    rows = [
        ({"source_url": "https://example.org/report"}, "https://example.org/report", []),
        ({"sourceUrl": "//example.org/doc?key=a%2Fb", "images": [image]},
         "https://example.org/doc?key=a%2Fb", [image]),
        ({"article_url": "www.example.org/news", "thumbnail": thumb}, "https://www.example.org/news", [thumb]),
        ({"articleUrl": "example.org:8443/story", "Images": [bad, image]},
         "https://example.org:8443/story", [image]),
        ({"Url": "", "Images": [bad, image], "images": []}, image, [image]),
        ({"Url": "https://example.org/page", "url": "", "Thumbnail": bad, "imageUrls": [image]},
         "https://example.org/page", [image]),
        ({"url": "www.example.org/photo", "ImageUrl": thumb, "image_urls": [thumb, image]},
         "https://www.example.org/photo", [thumb, image]),
    ]
    # Identical titles must not collapse distinct pages before citation binding.
    originals = [{"title": "Report", "passage": "Evidence. " * 150, **fields} for fields, _, _ in rows]
    text = json.dumps({"type": "web_search", "refs": originals})
    messages = []
    storage = ToolResultStorage(tmp_path, default_result_limit=2500 if immediate else 20_000,
                                aggregate_budget=2500)
    outcome = process_tool_result(ToolResultPipelineInput(
        messages=messages, tool_call_id="photos", tool_name="web_search", arguments={},
        result=ToolResult(success=True, content=text), visible_content=text, visible_error=None,
        result_storage=storage, session_id="s",
    ))
    if not immediate:
        storage.enforce_fresh_budget(messages, tools={}, session_id="s")
    preview = json.loads(messages[0].content)
    client = outcome.events[1].payload["refs"]
    saved = json.loads(Path(preview["full_result_path"]).read_text())["refs"]
    assert len(client) == len(preview["refs"]) == len(saved) == len(rows)
    for (_, url, images), raw, event, ref, full in zip(rows, originals, client, preview["refs"], saved, strict=True):
        tag = "ref_web_" + sha256(url.encode()).hexdigest()[:24]
        assert event["url"] == ref["url"] == url
        assert event["reference_tag"] == ref["reference_tag"] == tag
        # The desktop reader looks up keys case-insensitively and prepends
        # individual thumbnails. Only canonical fields may reach it.
        assert set(event) == {"title", "passage", "reference_tag", "url"} | ({"images"} if images else set())
        assert event.get("images", []) == images
        assert ref.get("images", []) == [address for address in images if address != url]
        assert full == {**raw, "reference_tag": tag}


@pytest.mark.parametrize("immediate", [False, True], ids=["batch", "single-with-raw-receipt"])
@pytest.mark.parametrize("thumbnail", [False, True], ids=["original-only", "with-thumbnail"])
def test_search_preview_keeps_signed_image_urls_for_stream_repair(tmp_path, immediate, thumbnail):
    from box_agent.core import _SignedWebImageUrlStreamRewriter, _signed_web_image_url_map

    storage = ToolResultStorage(tmp_path, default_result_limit=6_000 if immediate else 32_000,
                                aggregate_budget=64_000)
    messages = []
    if not immediate:
        for i, size in enumerate((27_000, 26_000)):
            snippet = " ".join(f"Train on route {n}." for n in range(1600))[:size]
            text = json.dumps({"results": [{"Url": f"https://example.org/report/{i}", "Snippet": snippet}]})
            process_tool_result(ToolResultPipelineInput(
                messages=messages, tool_call_id=f"report-{i}", tool_name="web_search", arguments={},
                result=ToolResult(success=True, content=text), visible_content=text, visible_error=None,
                result_storage=storage, session_id="s",
            ))

    images = {
        f"https://example.org/source/{i}":
        f"https://p26-volcsearch-sign.byteimg.com/train-{i}.jpg?x-expires=9&x-signature=a%2Fb"
        for i in range(14)
    }
    extra = {"thumbnail": "https://example.org/t.jpg"} if thumbnail else {}
    text = json.dumps({"Result": {"ImageResults": [
        {"Title": "Train", "Url": source, "Image": {"Url": signed, **extra},
         "Snippet": " ".join(f"Photo from route {n}." for n in range(23))}
        for source, signed in images.items()
    ]}})
    raw = {"body": "x" * 70_000} if immediate else None
    outcome = process_tool_result(ToolResultPipelineInput(
        messages=messages, tool_call_id="photos", tool_name="web_search", arguments={"Query": "train"},
        result=ToolResult(success=True, content=text, raw_output=raw), visible_content=text, visible_error=None,
        result_storage=storage, session_id="s",
    ))
    client_refs = outcome.events[1].payload["refs"]
    assert {ref["url"]: ref["images"] for ref in client_refs} == {
        source: [extra.get("thumbnail", signed)] for source, signed in images.items()
    }
    if immediate:
        assert outcome.events[0].raw_output["_persisted_output"]["path"] in messages[-1].content
    else:
        budget = storage.enforce_fresh_budget(messages, tools={}, session_id="s")
        assert budget.original_chars > 64_000 and 2 in budget.edits
        assert budget.remaining_chars == sum(len(m.content) for m in messages) <= 64_000

    preview, end = json.JSONDecoder().raw_decode(messages[-1].content)
    assert end <= (6_000 if immediate else 64_000)
    assert {ref["url"]: ref["reference_tag"] for ref in preview["refs"]} == {
        ref["url"]: ref["reference_tag"] for ref in client_refs
    }
    assert {ref["url"]: ref["images"] for ref in preview["refs"]} == {
        source: [extra["thumbnail"], signed] if thumbnail else [signed] for source, signed in images.items()
    }
    restored = Message.model_validate_json(messages[-1].model_dump_json())
    unrelated = restored.model_copy(update={"content": restored.content[:end] + "\nUnrelated text"})
    assert not _signed_web_image_url_map([unrelated])
    mapping = _signed_web_image_url_map([unrelated, restored])
    assert mapping == {url.split("?")[0]: url for url in images.values()}
    repair = _SignedWebImageUrlStreamRewriter(mapping)
    assert repair.feed(" ".join(mapping)) + repair.flush() == " ".join(mapping.values())


def test_search_uses_custom_store_without_extra_query_parameters(tmp_path):
    class CustomStore(ToolResultStorage):
        def process_message(self, message, *, tool, session_id="", persistence_content=None,
                            content_already_processed=False):
            return message.model_copy(update={"content": "custom projection"})

    result = ToolResult(success=True, content="search")
    outcome = process_tool_result(ToolResultPipelineInput(
        messages=[], tool_call_id="lookup", tool_name="web_search", arguments={"query": "topic"},
        result=result, visible_content=result.content, visible_error=None, result_storage=CustomStore(tmp_path),
    ))
    assert outcome.model_content == "custom projection"


def test_array_search_previews_share_url_stable_tags_with_the_client(tmp_path):
    from box_agent.events import WebSearchEvent

    storage = ToolResultStorage(tmp_path, default_result_limit=1_000)
    tags = []
    for i, url in enumerate(("https://example.org/a", "https://example.org/b", "https://example.org/a")):
        content = json.dumps([{"Url": url, "Title": "Report", "Snippet": "Background. " * 500}])
        outcome = process_tool_result(ToolResultPipelineInput(
            messages=[], tool_call_id=f"search-{i}", tool_name="web_search", arguments={},
            result=ToolResult(success=True, content=content), visible_content=content,
            visible_error=None, result_storage=storage, session_id="s",
        ))
        model_ref, = json.loads(outcome.model_content)["refs"]
        event, = [event for event in outcome.events if isinstance(event, WebSearchEvent)]
        client_ref, = event.payload["refs"]
        assert model_ref["url"] == client_ref["url"] == url
        assert model_ref["reference_tag"] == client_ref["reference_tag"]
        assert model_ref["reference_tag"].startswith("ref_web_")
        assert isinstance(json.loads(outcome.visible_content), list)
        tags.append(model_ref["reference_tag"])
    assert tags[0] == tags[2] != tags[1]


@pytest.mark.parametrize("key", ["Content", "content"])
def test_search_preview_ranks_complete_page_sentences_alongside_snippets(tmp_path, key):
    content = json.dumps({"results": [{
        "Title": "Report", "Url": "https://example.org", "Snippet": "Background.",
        key: "Orion produced 45 units. " + "incomplete " * 1000,
    }]})
    result = process_tool_result(ToolResultPipelineInput(
        messages=[], tool_call_id="orion", tool_name="web_search", arguments={"query": "Orion"},
        result=ToolResult(success=True, content=content), visible_content=content, visible_error=None,
        result_storage=ToolResultStorage(tmp_path, default_result_limit=1_000), session_id="s",
    ))
    ref, = json.loads(result.model_content)["refs"]
    assert ref["passage"].splitlines() == ["Orion produced 45 units.", "Background."]


@pytest.mark.parametrize(("fragment", "continuation", "complete"), [
    ("Orion produced 45.", "67 units.", False),
    ("Open the Orion report at https://example.org/report?token=abc", "def&view=full.", False),
    ("Open the Orion report at https://example.org/report!part", "two.", False),
    ("Orion produced 45.", " More details.", True),
    ("Did Orion launch?", " More details.", True),
    ("Orion launched!", " More details.", True),
])
def test_search_preview_distinguishes_sentence_ends_from_cut_values(tmp_path, fragment, continuation, complete):
    page = "Earlier fact.".ljust(300 - len(fragment)) + fragment + continuation
    text = json.dumps({"results": [{
        "Url": "https://example.org", "Snippet": "Background.", "Content": page,
    }]})
    outcome = process_tool_result(ToolResultPipelineInput(
        messages=[], tool_call_id="orion", tool_name="web_search", arguments={"query": "Orion"},
        result=ToolResult(success=True, content=text), visible_content=text, visible_error=None,
        result_storage=ToolResultStorage(tmp_path, default_result_limit=1_000), session_id="s",
    ))
    preview = json.loads(outcome.model_content)
    evidence = preview["refs"][0]["passage"].splitlines()
    assert "Earlier fact." in evidence
    if complete:
        assert evidence[0] == fragment
    else:
        assert all("Orion" not in sentence for sentence in evidence)
    assert json.loads(Path(preview["full_result_path"]).read_text())["results"][0]["Content"] == page


@pytest.mark.parametrize("immediate", [True, False])
def test_search_preview_directly_recovers_original_page_tail(tmp_path, immediate):
    page = "prefix " * 1_000 + "Final fact: 987 units."
    text = json.dumps({"results": [{
        "Title": "Report", "Url": "https://example.org", "Snippet": "Background. " * 150,
        "Content": page,
    }]})
    storage = ToolResultStorage(tmp_path, default_result_limit=1_000 if immediate else 20_000,
                                aggregate_budget=1_000)
    # A reused call ID must reference this result, even when the default path is occupied.
    existing = storage.save_full_result("{}", "orion", session_id="s", label="full")
    assert existing is not None
    messages = []
    outcome = process_tool_result(ToolResultPipelineInput(
        messages=messages, tool_call_id="orion", tool_name="web_search", arguments={"query": "Orion"},
        result=ToolResult(success=True, content=text, raw_output={"data": "x" * 70_000}),
        visible_content=text, visible_error=None,
        result_storage=storage, session_id="s",
    ))
    if not immediate:
        assert "Final fact" not in messages[0].content
        messages = [Message.model_validate_json(messages[0].model_dump_json())]
        budget = storage.enforce_fresh_budget(messages, tools={}, session_id="s")
        assert budget.remaining_chars == len(messages[0].content) <= 1_000
        edit = budget.edits[0]
    preview, _ = json.JSONDecoder().raw_decode(messages[0].content)
    path = Path(preview["full_result_path"])
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["results"][0]["Content"] == page
    assert saved == json.JSONDecoder().raw_decode(outcome.visible_content)[0]
    if not immediate:
        assert str(path) == edit["persistedPath"]
    assert path != existing and existing.read_text() == "{}"
    raw = Path(outcome.events[0].raw_output["_persisted_output"]["path"])
    if immediate:
        assert str(raw) in messages[0].content
    else:
        assert preview["raw_output_path"] == str(raw)
        assert json.loads(raw.read_text()) == {"data": "x" * 70_000}
    assert set(path.parent.iterdir()) == {existing, path, raw}
