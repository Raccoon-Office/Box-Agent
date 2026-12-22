"""Contracts for shared tool-result post-processing."""

from __future__ import annotations

import json
import shutil
import sys
from hashlib import sha256
from pathlib import Path

import pytest

from box_agent.events import ArtifactEvent, DoneEvent, ToolCallResult
from box_agent.kernel.tool_result_pipeline import (
    ToolResultPipelineInput,
    process_tool_result,
)
from box_agent.runtime import run_agent_loop
from box_agent.schema import FunctionCall, Message, StreamEvent, ToolCall
from box_agent.tool_result_storage import MAX_RAW_OUTPUT_BYTES, MAX_TOOL_RESULT_BYTES, ToolResultStorage
from box_agent.tools.base import Tool, ToolResult
from box_agent.tools.engine import artifact_results


_AUTO_SNAPSHOT = "- [Snapshot](.playwright-mcp/page-2026-11-19T18-06-05-997Z.yml)"
_CONSOLE_EVENT = "- New console entries: .playwright-mcp/console-2026-11-19T18-06-05-970Z.log#L1"


@pytest.mark.parametrize("content", ["", " \n"])
def test_empty_tool_output_gets_a_completion_receipt(tmp_path, content):
    messages = []
    outcome = process_tool_result(ToolResultPipelineInput(
        messages=messages, tool_call_id="call-1", tool_name="cua_repl_js",
        arguments={}, result=ToolResult(success=True, content=content),
        visible_content=content, visible_error=None, result_storage=ToolResultStorage(tmp_path),
    ))

    assert outcome.visible_content == content
    assert messages[-1].content == outcome.model_content == "(cua_repl_js completed with no output)"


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


def test_repeated_policy_blocks_across_tools_keep_first_guidance_and_stop_retry_hint(tmp_path):
    code = "BROAD_HOME_SEARCH_BLOCKED"
    messages = []
    counts = {}
    error = f"{code}: Search a narrower directory."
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
            assert "Search a narrower directory" in outcome.model_content
        else:
            assert "REPEATED_FRAMEWORK_FAILURE" in outcome.model_content
            assert "Do not retry" in outcome.model_content
            assert code in outcome.model_content


class _OneToolCallLLM:
    def __init__(self, tool_name: str, arguments: dict | None = None) -> None:
        self._tool_name = tool_name
        self._arguments = arguments or {}
        self._calls = 0
        self.tool_replies = []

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
        self.tool_replies = [m.content for m in messages if m.role == "tool"]
        yield StreamEvent(type="text", delta="done")
        yield StreamEvent(type="finish", finish_reason="stop")


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["search_files", "grep", "bash"])
async def test_next_request_preserves_literal_plot_markers_in_search_results(tmp_path, name):
    from box_agent.tools.bash_tool import BashTool
    from box_agent.tools.file_tools import SearchFilesTool
    from box_agent.tools.ripgrep_tool import GrepTool

    marker = '<!--PLOT_DATA:{"type":"bar","filename":"chart.png"}-->'
    (tmp_path / "sample.txt").write_text(f"print('{marker}')\n{marker}\n")
    args = {"path": "sample.txt", "pattern": "PLOT_DATA"}
    if name == "search_files":
        tool = SearchFilesTool(workspace_dir=str(tmp_path))
    elif name == "grep":
        if not (rg := shutil.which("rg")):
            pytest.skip("ripgrep is not installed")
        tool = GrepTool(workspace_dir=str(tmp_path), executable=rg)
    else:
        if sys.platform == "win32":
            pytest.skip("POSIX grep command")
        tool = BashTool(workspace_dir=str(tmp_path), non_interactive=True)
        args = {"command": "grep '^<!--PLOT_DATA:' sample.txt"}

    llm = _OneToolCallLLM(tool.name, args)
    events = [event async for event in run_agent_loop(
        llm=llm, tools={tool.name: tool}, messages=[Message(role="user", content="Find the markers")],
        tool_result_storage=ToolResultStorage(tmp_path), max_steps=2, artifact_detection_enabled=False,
    )]
    result = next(event for event in events if isinstance(event, ToolCallResult))
    assert result.success and result.content.count(marker) == (1 if name == "bash" else 2)
    assert llm.tool_replies == [result.content]


@pytest.mark.asyncio
@pytest.mark.parametrize("storage_available", [True, False])
async def test_long_mcp_failure_keeps_diagnostic_and_allows_next_request(tmp_path, storage_available):
    from mcp.types import CallToolResult, TextContent

    from box_agent.tools.mcp_loader import MCPTool

    diagnostic = "validation started\n" + "line rejected\n" * 14_000 + "last failure"

    class Session:
        async def call_tool(self, name, arguments):
            return CallToolResult(content=[TextContent(type="text", text=diagnostic)], isError=True)

    tool = MCPTool(name="validate", description="Check rows", parameters={"type": "object"}, session=Session())
    llm = _OneToolCallLLM(tool.name)
    root = tmp_path / "results"
    if not storage_available:
        root.write_text("not a directory", encoding="utf-8")
    events = [event async for event in run_agent_loop(
        llm=llm, tools={tool.name: tool}, messages=[Message(role="user", content="Validate these rows")],
        tool_result_storage=ToolResultStorage(root), max_steps=2, token_limit=24_000,
        workspace_dir=str(tmp_path), artifact_detection_enabled=False,
    )]
    result = next(event for event in events if isinstance(event, ToolCallResult))
    assert not result.success and result.error == diagnostic
    assert events[-1].stop_reason == "end_turn"
    reply, = llm.tool_replies
    assert len(reply) < 4_000
    assert "Error: validation started" in reply and "last failure" in reply
    if storage_available:
        path = Path(reply.split("Full output saved to: ", 1)[1].splitlines()[0])
        assert path.read_text(encoding="utf-8") == f"Error: {diagnostic}"
    else:
        assert "Full output unavailable" in reply and "Full output saved to:" not in reply


def test_failure_projections_share_the_batch_budget_without_saving_private_output(tmp_path):
    storage = ToolResultStorage(tmp_path, default_result_limit=20_000, aggregate_budget=50_000)
    messages = []
    for index in range(4):
        result = ToolResult(
            success=False, content="private host output", error="private host error",
            model_context=f"Error: validation {index}\n" + "x" * 14_000 + "\nlast failure",
        )
        process_tool_result(ToolResultPipelineInput(
            messages=messages, tool_call_id=f"check-{index}", tool_name="validate", arguments={},
            result=result, visible_content=result.content, visible_error=result.error, result_storage=storage,
        ))
    budget = storage.enforce_fresh_budget(messages, tools={})
    assert budget.fresh_count == 4 and budget.persisted_count > 0
    assert sum(len(m.content) for m in messages) <= storage.aggregate_budget
    for index, message in enumerate(messages):
        assert f"Error: validation {index}" in message.content and "last failure" in message.content
        assert "private host" not in message.content
    for edit in budget.edits.values():
        saved = Path(edit["persistedPath"]).read_text(encoding="utf-8")
        assert "private host" not in saved and "last failure" in saved


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [64, 20_000])
async def test_failed_skill_setup_delivers_guidance_once_and_keeps_host_error(tmp_path, monkeypatch, limit):
    from box_agent.tools.skill_loader import SkillLoader
    from box_agent.tools.skill_tool import GetSkillTool

    monkeypatch.setenv("BOX_AGENT_PLUGIN_SKILLS_DIR", str(tmp_path))
    tool = GetSkillTool(SkillLoader(sources=[(tmp_path, "plugin")]))
    llm = _OneToolCallLLM(tool.name, {"skill_name": "hyperframes-video"})
    events = [event async for event in run_agent_loop(
        llm=llm, tools={tool.name: tool}, messages=[Message(role="user", content="Load the video Skill")],
        tool_result_storage=ToolResultStorage(tmp_path, default_result_limit=limit),
        max_steps=2, artifact_detection_enabled=False,
    )]
    result = next(event for event in events if isinstance(event, ToolCallResult))
    assert not result.success and not result.content
    assert result.error.startswith("VIDEO_GENERATION_SETUP_REQUIRED:")
    assert "end this turn" not in result.error
    reply, = llm.tool_replies
    if limit == 64:
        path = Path(reply.split("Full output saved to: ", 1)[1].splitlines()[0])
        guidance = path.read_text(encoding="utf-8")
        assert guidance.startswith(result.error + "\n") and guidance in reply
    else:
        assert reply.startswith(result.error + "\n")
        assert not list(tmp_path.rglob("*.txt"))
    assert reply.count("VIDEO_GENERATION_SETUP_REQUIRED") == 1
    assert "end this turn" not in reply
    assert "Continue independent work" in reply
    assert "After the host confirms readiness" in reply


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


@pytest.mark.parametrize(("success", "content", "error", "context", "expected"), [
    (False, "row 1", "bad row 2", None, "row 1\n\nError: bad row 2"),
    (False, "", "permission denied", None, "Error: permission denied"),
    (False, "row 1", None, None, "row 1\n\nTool reported failure."),
    (False, "", None, None, "Tool reported failure."),
    (False, "  ", " \n", None, "Tool reported failure."),
    (False, "private data", "private error", "Safe summary", "Safe summary"),
    (True, "row 1", "optional lookup failed", None, "row 1\n\nError: optional lookup failed"),
    (True, "private data", "private error", "Safe summary", "Safe summary"),
    (True, "", None, None, "(echo completed with no output)"),
])
@pytest.mark.asyncio
async def test_next_request_receives_the_complete_visible_result(
    tmp_path, success, content, error, context, expected,
):
    class ResultTool(_EchoTool):
        async def execute(self) -> ToolResult:
            return ToolResult(
                success=success, content=content, error=error, model_context=context,
                raw_output={"private": "host only"},
            )

    tool = ResultTool(parallel_safe=False)
    llm = _OneToolCallLLM(tool.name)
    events = [event async for event in run_agent_loop(
        llm=llm, tools={tool.name: tool}, messages=[Message(role="user", content="Inspect the result")],
        tool_result_storage=ToolResultStorage(tmp_path), max_steps=2, artifact_detection_enabled=False,
    )]
    result = next(event for event in events if isinstance(event, ToolCallResult))
    assert (result.success, result.content, result.error) == (success, content, error)
    assert llm.tool_replies == [expected]


@pytest.mark.parametrize("explicit", [True, False])
def test_replaced_failure_cannot_reintroduce_original_output_through_storage(tmp_path, explicit):
    result = ToolResult(
        success=False, content="original", error="private error", model_context="private summary",
        persistence_content="private full output",
    )
    outcome = process_tool_result(ToolResultPipelineInput(
        messages=[], tool_call_id="call-1", tool_name="echo", arguments={}, result=result,
        visible_content="replaced" if explicit else result.content, visible_error="safe error",
        hook_text_modified=explicit, result_storage=ToolResultStorage(tmp_path),
    ))
    expected = "replaced\n\nError: safe error" if explicit else "Error: safe error"
    assert outcome.model_content == expected
    assert not list(tmp_path.rglob("*.txt"))


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell command")
@pytest.mark.parametrize("chunk", ["abc", "a" * 6000, "构建" * 8990, "x" * 30_000],
                         ids=["short", "long", "cjk", "host-truncated"])
async def test_failed_bash_delivers_both_streams_and_one_exit_status_to_the_next_request(tmp_path, chunk):
    from box_agent.tools.bash_tool import BashTool

    tool = BashTool(workspace_dir=str(tmp_path), non_interactive=True)
    output = f"FIRST\n{chunk}MIDDLE{chunk}\nLAST"
    (tmp_path / "report").write_text(output)
    llm = _OneToolCallLLM(tool.name, {"command": "cat report; printf 'bad row' >&2; exit 7"})
    events = [event async for event in run_agent_loop(
        llm=llm, tools={tool.name: tool}, messages=[Message(role="user", content="Check the report")],
        tool_result_storage=ToolResultStorage(tmp_path), max_steps=2, artifact_detection_enabled=False,
        token_limit=24_000, workspace_dir=str(tmp_path),
    )]
    result = next(event for event in events if isinstance(event, ToolCallResult))
    assert not result.success and result.error == "Command failed with exit code 7"
    assert "[exit_code]:\n7" in result.content
    assert events[-1].stop_reason == "end_turn"
    reply, = llm.tool_replies
    assert reply.count("bad row") == reply.count("exit code 7") == 1
    assert "[exit_code]" not in reply
    assert "FIRST" in reply and "LAST" in reply
    assert len(reply) < 10_000
    if len(output) < 8_000:
        assert reply == f"{output}\n[stderr]:\nbad row\n\nError: {result.error}"
        assert not list(tmp_path.rglob("*.txt"))
    else:
        path = Path(reply.split("Full output saved to: ", 1)[1].splitlines()[0])
        assert path.read_text(encoding="utf-8") == f"{output}\n[stderr]:\nbad row\n[exit_code]:\n7"
    if len(output) < 50_000:
        assert output in result.content


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell command")
@pytest.mark.parametrize("chunks", [1_900, 5_000], ids=["initially-inline", "already-saved"])
@pytest.mark.parametrize("storage_available", [True, False])
async def test_batch_of_failed_bash_previews_fits_next_request_and_reuses_full_logs(tmp_path, chunks, storage_available):
    from box_agent.tools.bash_tool import BashTool

    class BatchLLM(_OneToolCallLLM):
        async def generate_stream(self, messages, tools=None, **kwargs):
            if self._calls:
                async for event in super().generate_stream(messages, tools, **kwargs):
                    yield event
                return
            self._calls += 1
            yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[
                ToolCall(id=f"check-{i}", type="function", function=FunctionCall(
                    name=self._tool_name, arguments={"command": f"cat report-{i}; printf 'bad-{i}' >&2; exit 7"},
                )) for i in range(8)
            ])

    reports = [f"FIRST-{i}\n" + "构建日志" * chunks + f"\nLAST-{i}" for i in range(8)]
    for i, report in enumerate(reports):
        (tmp_path / f"report-{i}").write_text(report, encoding="utf-8")
    tool = BashTool(workspace_dir=str(tmp_path), non_interactive=True)
    llm = BatchLLM(tool.name)
    if storage_available:
        storage = ToolResultStorage(tmp_path)
    else:
        root = tmp_path / "blocked"
        root.write_text("not a directory")
        storage = ToolResultStorage(root, aggregate_budget=7_500)
    events = [event async for event in run_agent_loop(
        llm=llm, tools={tool.name: tool}, messages=[Message(role="user", content="Check the reports")],
        tool_result_storage=storage, max_steps=2, artifact_detection_enabled=False,
        token_limit=64_000 if storage_available else 12_000, workspace_dir=str(tmp_path),
    )]
    results = [event for event in events if isinstance(event, ToolCallResult)]
    assert len(results) == 8 and all(not result.success for result in results)
    assert events[-1].stop_reason == "end_turn"
    assert len(llm.tool_replies) == 8
    assert sum(map(len, llm.tool_replies)) <= storage.aggregate_budget
    paths = set()
    for i, reply in enumerate(llm.tool_replies):
        assert f"FIRST-{i}" in reply and f"LAST-{i}" in reply
        assert reply.count(f"bad-{i}") == reply.count("exit code 7") == 1
        if not storage_available and "Full output unavailable" in reply:
            assert reply.count("Full output unavailable") == 1 and "Full output saved to:" not in reply
            continue
        if "Full output saved to: " not in reply:
            assert reports[i] in reply
            continue
        assert reply.count("Full output saved to: ") == 1
        path = Path(reply.split("Full output saved to: ", 1)[1].splitlines()[0])
        paths.add(path)
        status = "[exit_code]:\n7" if chunks == 5_000 else "\nError: Command failed with exit code 7"
        assert path.read_text(encoding="utf-8") == f"{reports[i]}\n[stderr]:\nbad-{i}\n{status}"
    assert paths == set(tmp_path.rglob("*.txt"))
    if not storage_available:
        assert not paths and any("Full output unavailable" in reply for reply in llm.tool_replies)
    elif chunks == 5_000:
        assert len(paths) == 8
    else:
        assert 0 < len(paths) < 8


@pytest.mark.parametrize("success", [True, False])
def test_result_store_with_original_signature_still_limits_output(tmp_path, success):
    class CustomStore(ToolResultStorage):
        def process_message(self, message, *, tool, session_id="", persistence_content=None,
                            content_already_processed=False):
            return super().process_message(
                message, tool=tool, session_id=session_id, persistence_content=persistence_content,
                content_already_processed=content_already_processed,
            )

    result = ToolResult(success=success, content="x" * 30_000, error=None if success else "bad row")
    messages = []
    process_tool_result(ToolResultPipelineInput(
        messages=messages, tool_call_id="check", tool_name="validate", arguments={},
        result=result, visible_content=result.content, visible_error=result.error, result_storage=CustomStore(tmp_path),
    ))
    reply = messages[0].content
    assert "Full output saved to:" in reply and "TypeError" not in reply and len(reply) < 4_000
    assert ("bad row" in reply) is (not success)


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
    marker = metadata_path(target)
    write_metadata(target, {"type": "intermediate_asset"})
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
    # Citation binding leaves top-level lists as they are; the saved file is
    # the complete list the model was given.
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
