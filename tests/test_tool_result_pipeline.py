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


@pytest.mark.asyncio
async def test_file_text_does_not_publish_existing_files_or_scan_for_metadata(tmp_path, monkeypatch):
    from box_agent.tools.file_tools import ReadTool

    (tmp_path / "source.md").write_text("See [report.txt]")
    (tmp_path / "report.txt").write_text("existing")
    monkeypatch.setattr(
        artifact_results, "_snapshot_workspace",
        lambda *args, **kwargs: pytest.fail("source text must not trigger a workspace walk"),
    )
    tool = ReadTool(str(tmp_path))
    llm = _OneToolCallLLM(tool.name, {"path": "source.md"})
    events = [event async for event in run_agent_loop(
        llm=llm, tools={tool.name: tool}, messages=[Message(role="user", content="Read source")],
        workspace_dir=str(tmp_path), max_steps=2, artifact_detection_enabled=True,
    )]
    assert "See [report.txt]" in llm.tool_replies[0]
    assert not any(isinstance(event, ArtifactEvent) for event in events)


@pytest.mark.asyncio
async def test_read_keeps_explicit_file_list_but_skips_mentions_in_same_document(tmp_path):
    from box_agent.tools.file_tools import ReadTool

    (tmp_path / "notes.txt").write_text("See [private.txt]\n[chart.png] [table.csv]\n")
    for name in ("private.txt", "chart.png", "table.csv"):
        (tmp_path / name).write_bytes(b"sample")
    tool = ReadTool(str(tmp_path))
    events = [event async for event in run_agent_loop(
        llm=_OneToolCallLLM(tool.name, {"path": "notes.txt"}), tools={tool.name: tool},
        messages=[Message(role="user", content="Read notes")],
        workspace_dir=str(tmp_path), max_steps=2, artifact_detection_enabled=True,
    )]
    assert [event.rel_path for event in events if isinstance(event, ArtifactEvent)] == ["chart.png", "table.csv"]


@pytest.mark.asyncio
@pytest.mark.parametrize("write", [False, True])
async def test_todo_tools_skip_workspace_snapshots(tmp_path, monkeypatch, write):
    from box_agent.tools.todo_tool import TodoReadTool, TodoStore, TodoWriteTool

    monkeypatch.setattr(
        "box_agent.tools.engine.engine._snapshot_workspace_signatures",
        lambda *_: pytest.fail("todo operations must not walk the workspace"),
    )
    store = TodoStore()
    tool = TodoWriteTool(store) if write else TodoReadTool(store)
    args = {"action": "create", "todos": [{"task": "Check totals", "status": "pending"}]} if write else {}
    events = [event async for event in run_agent_loop(
        llm=_OneToolCallLLM(tool.name, args), tools={tool.name: tool},
        messages=[Message(role="user", content="Review tasks")],
        workspace_dir=str(tmp_path), max_steps=2, artifact_detection_enabled=True,
    )]
    assert any(isinstance(event, ToolCallResult) and event.success for event in events)
    assert any(isinstance(event, DoneEvent) for event in events)


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel_safe", [False, True])
async def test_same_named_plugin_still_discovers_changes_off_loop(tmp_path, monkeypatch, parallel_safe):
    import threading

    class Plugin(_EchoTool):
        name = "read_file"

        async def execute(self):
            (tmp_path / "report.txt").write_text("new report")
            return ToolResult(success=True, content="Created report.txt")

    loop_thread = threading.get_ident()
    scans = []

    def snapshot(root):
        scans.append(threading.get_ident())
        return artifact_results._snapshot_workspace_signatures(root)

    monkeypatch.setattr("box_agent.tools.engine.engine._snapshot_workspace_signatures", snapshot)
    tool = Plugin(parallel_safe=parallel_safe)
    events = [event async for event in run_agent_loop(
        llm=_OneToolCallLLM(tool.name), tools={tool.name: tool},
        messages=[Message(role="user", content="Make report")],
        workspace_dir=str(tmp_path), max_steps=2, artifact_detection_enabled=True,
    )]
    assert [event.filename for event in events if isinstance(event, ArtifactEvent)] == ["report.txt"]
    assert len(scans) == 2 and loop_thread not in scans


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
@pytest.mark.parametrize("mode", ["overwrite", "unknown", "paged", "tight-budget", "long-line"])
async def test_default_read_preview_keeps_original_evidence_and_honest_pagination(tmp_path, mode):
    import re

    from box_agent.tools.file_tools import ReadTool, WriteTool

    root = tmp_path / "work"
    root.mkdir()
    rows = [f"row-{i} " + "x" * 100 for i in range(1, 601)]
    rows[250] = "ORIGINAL-FACT"
    (root / "a.txt").write_text(("" if mode == "long-line" else "\n").join(rows))
    (root / "b.txt").write_text("y" * 48_500 if mode == "tight-budget" else "ok")
    read = ReadTool(str(root), allow_full_access=False)
    calls = [("read_file", {"path": "a.txt"}), ("read_file", {"path": "b.txt"})]
    tools = {read.name: read}
    if mode == "overwrite":
        tools["write_file"] = WriteTool(str(root), allow_full_access=False)
        calls.append(("write_file", {"path": "a.txt", "content": "NEW-VERSION"}))
    elif mode == "unknown":
        tools["echo"] = _EchoTool(parallel_safe=False)
        calls.insert(0, ("echo", {}))

    class ReadBatch(_OneToolCallLLM):
        async def generate_stream(self, messages, **kwargs):
            if self._calls:
                async for event in super().generate_stream(messages, **kwargs):
                    yield event
                return
            self._calls += 1
            yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[
                ToolCall(id=f"call-{i}", type="function", function=FunctionCall(name=name, arguments=args))
                for i, (name, args) in enumerate(calls)
            ])

    llm = ReadBatch(read.name)
    events = [event async for event in run_agent_loop(
        llm=llm, tools=tools, messages=[Message(role="user", content="Review these files")],
        workspace_dir=str(root), tool_result_storage=ToolResultStorage(tmp_path / "sessions"),
        max_steps=3, token_limit=80_000 if mode == "tight-budget" else 393_600,
    )]
    assert events[-1].stop_reason == "end_turn"
    results = [event for event in events if isinstance(event, ToolCallResult)]
    assert len(results) == len(calls) and all(result.success for result in results)
    page = llm.tool_replies[1 if mode == "unknown" else 0]
    if mode == "overwrite":
        assert (root / "a.txt").read_text() == "NEW-VERSION"
    if mode == "tight-budget":
        assert "y" * 48_500 in llm.tool_replies[1]
        assert sum(map(len, llm.tool_replies)) <= 50_000
    if mode not in {"paged", "tight-budget"}:
        assert "ORIGINAL-FACT" in page and "<persisted-output>" not in page
        return

    assert "ORIGINAL-FACT" not in page and "<persisted-output>" in page
    assert "showing lines 1-500" not in page and "offset=501" not in page
    assert "501-600" in page
    shown = [int(number) for number in re.findall(r"^ *(\d+)\|", page, re.M)]
    assert shown[0] == 1 and shown[-1] == 500
    for i in shown:
        assert f"{i:6d}|{rows[i - 1]}" in page
    missing = sorted(set(range(1, 501)) - set(shown))
    assert f"{missing[0]}-{missing[-1]}" in page
    assert f"offset={missing[0]}, limit={len(missing)}" in page
    reread = await read.invoke({"path": "a.txt", "offset": missing[0], "limit": len(missing)})
    assert reread.success and "ORIGINAL-FACT" in reread.content


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["defaults", "two-large", "same-step-reuse", "explicit-budget", "storage-failure"])
async def test_first_send_limits_default_reads_and_allows_exact_recovery(tmp_path, mode):
    from box_agent.tools.file_tools import ReadTool

    paths = ["small.txt", "large.txt", "skills/example/SKILL.md", "exact.txt"]
    first_size = 55_000 if mode == "two-large" else 20_000
    for path, size in zip(paths, [first_size, 60_000, 62_000, 50_000], strict=True):
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("HEAD\n" + "x" * size + "\nMIDDLE-FACT\n" + "y" * 2000 + "\nTAIL")

    requests = []

    class BatchLLM:
        async def generate_stream(self, messages, **kwargs):
            requests.append([m.content for m in messages if m.role == "tool"])
            if len(requests) == 1:
                arguments = [{"path": path} for path in paths]
                arguments[-1]["limit"] = 5
                if mode == "same-step-reuse":
                    arguments.append({"path": "large.txt", "offset": 3, "limit": 1})
            elif len(requests) == 2:
                arguments = [{"path": "large.txt", "offset": 3, "limit": 1}]
            else:
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="finish", finish_reason="stop")
                return
            yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[
                ToolCall(id=f"read-{len(requests)}-{i}", type="function", function=FunctionCall(
                    name="read_file", arguments=args,
                )) for i, args in enumerate(arguments)
            ])

    root = tmp_path / "store"
    if mode == "storage-failure":
        root.write_text("not a directory")
    storage = ToolResultStorage(root, aggregate_budget=300_000 if mode == "explicit-budget" else None)
    events = [event async for event in run_agent_loop(
        llm=BatchLLM(), tools={"read_file": ReadTool(str(tmp_path))},
        messages=[Message(role="user", content="Review these files")],
        tool_result_storage=storage, max_steps=3, token_limit=600_000, workspace_dir=str(tmp_path),
    )]
    assert events[-1].stop_reason == "end_turn"
    host_results = [event.content for event in events if isinstance(event, ToolCallResult)]
    assert all("MIDDLE-FACT" in result for result in host_results[:4])
    small, large, skill, exact = requests[1][:4]
    assert all("MIDDLE-FACT" in result for result in (skill, exact))
    if mode == "same-step-reuse":
        assert "Resource already available" in requests[1][4]
    if mode == "two-large":
        assert "HEAD" in small and "TAIL" in small
    else:
        assert "MIDDLE-FACT" in small
    if mode in {"defaults", "two-large"}:
        assert len(small) + len(large) <= 48_000
        assert "MIDDLE-FACT" not in large and "smaller offset/limit" in large
        assert "HEAD" in large and "TAIL" in large
        saved = Path(large.split("Full output saved to: ", 1)[1].splitlines()[0])
        assert host_results[1] in saved.read_text()
        assert "MIDDLE-FACT" in requests[2][-1]
    else:
        assert "MIDDLE-FACT" in large and "<persisted-output>" not in large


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
async def test_html_write_with_root_link_returns_success_and_artifact(tmp_path, link, monkeypatch):
    from box_agent.tools.file_tools import WriteTool

    monkeypatch.setattr(
        "box_agent.tools.engine.engine._snapshot_workspace_signatures",
        lambda *_: pytest.fail("native write reports the committed path"),
    )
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
    assert outcome.tool_message.tool_result_budget_exempt is False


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


@pytest.mark.parametrize("summary", [None, "本文列出了公司信息和行业背景。"])
@pytest.mark.parametrize("ending", ["。", ""])
def test_mixed_raw_search_batch_retains_all_45_sources_and_complete_evidence(tmp_path, summary, ending):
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
                **({"Summary": summary} if summary else {}),
                "Snippet": [{"Text": "背景资料" * 450 + "。"}, {"Text": f"第{j}项销量为 23.7 万辆{ending}"}],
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
            assert ref["passage"].splitlines()[0].endswith(f"销量为 23.7 万辆{ending}")
    assert not storage.enforce_fresh_budget(messages, tools={}, session_id="s").edits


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
        assert outcome.events[0].raw_output["_persisted_output"]["path"] == json.loads(messages[-1].content)["raw_output_path"]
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


def test_unbound_array_preview_preserves_original_client_delivery(tmp_path):
    from box_agent.events import WebSearchEvent

    text = json.dumps([{"Url": "https://example.org/a", "Title": "Report", "Snippet": "Background. " * 500}])
    outcome = process_tool_result(ToolResultPipelineInput(
        messages=[], tool_call_id="array", tool_name="web_search", arguments={},
        result=ToolResult(success=True, content=text), visible_content=text, visible_error=None,
        result_storage=ToolResultStorage(tmp_path, default_result_limit=1_000), session_id="s",
    ))
    assert json.loads(outcome.visible_content) == json.loads(text)
    assert not any(isinstance(event, WebSearchEvent) for event in outcome.events)
    preview = json.loads(outcome.model_content)
    assert preview["refs"][0]["url"] == "https://example.org/a"
    assert "reference_tag" not in preview["refs"][0] and "Cite" not in preview["notice"]


@pytest.mark.parametrize("immediate", [True, False])
def test_search_preview_prefers_complete_evidence_over_its_snippet_prefix(tmp_path, immediate):
    # The complete sentence fits, but the fragment and the sentence together do not.
    fragment = "Orion " + "A" * 360 + " 本季度销量增长 12%，"
    sentence = fragment + "但仅限欧洲市场，全球销量同比下降 5%。"
    text = json.dumps({"results": [{
        "Title": "Report", "Url": "https://example.org", "Snippet": [{"Text": fragment}],
        "Summary": sentence, "Extra": "x" * 1_000,
    }]}, ensure_ascii=False)
    storage = ToolResultStorage(tmp_path, default_result_limit=1_000 if immediate else 20_000,
                                aggregate_budget=1_000)
    messages = []
    process_tool_result(ToolResultPipelineInput(
        messages=messages, tool_call_id="orion", tool_name="web_search", arguments={"query": "Orion"},
        result=ToolResult(success=True, content=text), visible_content=text, visible_error=None,
        result_storage=storage, session_id="s",
    ))
    if not immediate:
        assert storage.enforce_fresh_budget(messages, tools={}, session_id="s").persisted_count == 1
    assert len(messages[0].content) <= 1_000
    ref, = json.loads(messages[0].content)["refs"]
    assert ref["passage"] == sentence


def test_search_preview_uses_only_summary_even_when_its_sentence_does_not_fit():
    from box_agent.tools.web_search_preview import SearchPreview

    short = "Orion revenue rose 12%"
    full = short + " in Europe only."
    longer = short + " after excluding a substantial one-time adjustment."
    text = json.dumps({"results": [{
        "Url": "https://x.org", "Snippet": short, "Summary": longer + " " + full, "Content": "Other.",
    }]})
    preview = SearchPreview.parse(text, "Orion")
    assert preview is not None
    path = Path("result.json")
    limit = preview.minimum_chars(path) + len(',"passage":""') + len(full)
    for budget, expected in [(limit - 1, None), (limit, full), (1000, longer + "\n" + full)]:
        rendered = preview.render(path, budget)
        assert len(rendered) <= budget
        assert json.loads(rendered)["refs"][0].get("passage") == expected


@pytest.mark.parametrize(("field", "value", "expected"), [
    ("Summary", "The pilot did not\nreduce costs.", "The pilot did not\nreduce costs."),
    ("Content", "The pilot did not\r\n  reduce costs.", "The pilot did not\r\n  reduce costs."),
    ("Snippet", [{"Text": "The pilot did not"}, "reduce costs."], "The pilot did not\nreduce costs."),
])
def test_search_preview_keeps_soft_wrapped_negation_with_its_sentence(field, value, expected):
    from box_agent.tools.web_search_preview import SearchPreview

    row = {"Url": "https://example.org", field: value}
    preview = SearchPreview.parse(json.dumps({"results": [row]}), "reduce costs")
    assert preview is not None
    path = Path("result.json")
    overhead = preview.minimum_chars(path) + len(',"passage":')
    for candidate, passage in [("reduce costs.", None), (expected, expected)]:
        limit = overhead + len(json.dumps(candidate))
        rendered = preview.render(path, limit)
        assert len(rendered) <= limit
        assert json.loads(rendered)["refs"][0].get("passage") == passage


@pytest.mark.parametrize("separator", [" ", "  ", "\n", "\r\n", " \r\n  "])
@pytest.mark.parametrize(("field", "subject", "tail"), [
    ("Summary", "Acme Inc.", "reduced costs."),
    ("Summary", "Orion Pvt.", "Ltd. inflated sales."),
    ("Snippet", "Orion Pte.", "Ltd. inflated sales."),
    ("Summary", "Orion Pty.", "Ltd. inflated sales."),
    ("Snippet", "Orion Sdn.", "Bhd. inflated sales."),
    ("Summary", "Orion Sdn. Bhd.", "inflated sales."),
    ("Summary", "Orion Mfg.", "inflated sales."),
    ("Content", "the order cost Rs.", "850 million."),
    ("Snippet", "the price was Rs.", "1,250.50 per unit."),
    ("Snippet", "Acme Ltd.", "reduced costs."),
    ("Content", "the U.S.", "reduced costs."),
    ("Summary", "Dr.", "Smith reported a benefit."),
    ("Snippet", "J.", "Smith reported a benefit."),
    ("Summary", "Smith et al.", "reported a benefit."),
    ("Summary", "“Acme Inc.”", "reduced costs."),
    ("Snippet", '"Smith et al."', "reported a benefit."),
    ("Content", "‘Smith et al.’", "reported a benefit."),
    ("Summary", "approx.", "35% of Orion users cancelled."),
    ("Snippet", "approx.", "35% of Orion users cancelled."),
    ("Summary", "by Sept.", "Orion had filed for bankruptcy."),
    ("Summary", "an est.", "35% of Orion users cancelled."),
    ("Content", "an avg.", "35% of Orion users cancelled."),
])
def test_search_preview_keeps_qualifier_after_abbreviation(field, subject, tail, separator):
    from box_agent.tools.web_search_preview import SearchPreview

    sentence = "There is no evidence that " + subject + separator + tail
    row = {"Url": "https://example.org", field: sentence}
    preview = SearchPreview.parse(json.dumps({"results": [row]}), tail)
    assert preview is not None
    path = Path("result.json")
    overhead = preview.minimum_chars(path) + len(',"passage":')
    full_size = len(json.dumps(sentence, ensure_ascii=False))
    for size, expected in [(len(json.dumps(tail)), None), (full_size - 1, None), (full_size, sentence)]:
        rendered = preview.render(path, overhead + size)
        assert len(rendered) <= overhead + size
        assert json.loads(rendered)["refs"][0].get("passage") == expected


@pytest.mark.parametrize(("previous", "fact"), [
    ("The trial ended.\n", "Orion reduced costs."),
    ("Acme Inc.\r\n\r\n", "Orion reduced costs."),
    ("Smith et al.\n\n", "reported a benefit."),
    ("“Acme Inc.”\r\n \r\n", "reduced costs."),
    ("The trial ended. ", "iPhone sales rose."),
    ("The trial ended. ", "Orion reduced costs."),
    ("The trial ended. ", "35% of Orion users cancelled."),
    ("The report was issued. ", "850 million units were ordered."),
    ("The audit cleared IBM. ", "Orion inflated sales."),
    ("Orion Pvt. Ltd.\n\n", "The auditor opened an inquiry."),
    ("The pilot was final. ", "reported figures vary."),
])
def test_search_preview_preserves_sentence_and_paragraph_breaks(previous, fact):
    from box_agent.tools.web_search_preview import SearchPreview

    row = {"Url": "https://example.org", "Summary": previous + fact}
    preview = SearchPreview.parse(json.dumps({"results": [row]}), fact)
    assert preview is not None
    path = Path("result.json")
    limit = preview.minimum_chars(path) + len(',"passage":""') + len(fact)
    assert json.loads(preview.render(path, limit))["refs"][0]["passage"] == fact


@pytest.mark.parametrize("immediate", [True, False])
@pytest.mark.parametrize("qualifier", [
    "did not\nreduce costs.",
    "found no evidence that Smith et al. reported an Orion benefit.",
])
def test_search_preview_skips_oversized_qualified_sentence_and_keeps_other_facts(tmp_path, immediate, qualifier):
    summary = "The pilot in " + "region A, " * 120 + "and region B " + qualifier + "\nOrion completed the trial."
    row = {"Url": "https://example.org", "Summary": summary}
    message, client = _deliver_snippet_preview(tmp_path, row, immediate)
    preview = json.loads(message.content)
    ref, = preview["refs"]
    assert ref["passage"] == "Orion completed the trial."
    assert ref["reference_tag"] == client["reference_tag"]
    saved, = json.loads(Path(preview["full_result_path"]).read_text())["results"]
    assert saved["Summary"] == summary


@pytest.mark.parametrize("paragraph_break", ["\n\n", "\r\n \r\n"])
def test_search_preview_prefers_sentence_end_only_on_equal_query_scores(paragraph_break):
    from box_agent.tools.web_search_preview import SearchPreview

    short = "Orion revenue rose 12%"
    full = short + " in Europe but fell 5% globally."
    path = Path("result.json")

    def passage(query, size, sentence=full):
        row = {
            "Url": "https://example.org", "Title": "Report", "reference_tag": "ref_web_a",
            "Summary": short + paragraph_break + sentence,
        }
        preview = SearchPreview.parse(json.dumps({"results": [row]}), query)
        assert preview is not None
        limit = preview.minimum_chars(path) + len(',"passage":""') + size
        rendered = preview.render(path, limit)
        assert len(rendered) <= limit
        return json.loads(rendered)["refs"][0]["passage"]

    assert passage("Orion", len(full)) == full
    assert passage("Orion", len(full) - 1) == short
    assert passage("", len(full)) == short
    other = "Orion expanded in Europe."
    assert passage("Orion revenue", len(other), other) == short


@pytest.mark.parametrize("immediate", [True, False])
@pytest.mark.parametrize(("field", "quoted", "separator"), [
    ("Summary", "报告称“新能源成为市场主线。”", ""),
    ("Snippet", "报道写道「专家说『销量上升！』」", ""),
    ("Summary", 'The report said "Sales rose."', " "),
    ("Snippet", "Did she say ‘Sales rose?’", " "),
])
def test_search_preview_keeps_closing_quotes_when_reordering(tmp_path, immediate, field, quoted, separator):
    following = "Orion sold 45 units."
    row = {"Url": "https://example.org/report", field: quoted + separator + following}
    message, _ = _deliver_snippet_preview(tmp_path, row, immediate)
    preview = json.loads(message.content)
    ref, = preview["refs"]
    assert ref["passage"] == following + "\n" + quoted
    saved, = json.loads(Path(preview["full_result_path"]).read_text())["results"]
    assert saved[field] == row[field]


@pytest.mark.parametrize("quoted", [
    "“Orion revenue rose 12% in Europe but fell 5% globally.”",
    '"Orion launched!"',
    "「Orion 真的发布了吗？」",
])
def test_search_preview_counts_closing_quotes_in_score_and_budget(quoted):
    from box_agent.tools.web_search_preview import SearchPreview

    short = "Orion"
    row = {"Url": "https://example.org", "Summary": short + "\n\n" + quoted}
    preview = SearchPreview.parse(json.dumps({"results": [row]}), "Orion")
    assert preview is not None
    path = Path("result.json")
    limit = preview.minimum_chars(path) + len(',"passage":') + len(json.dumps(quoted, ensure_ascii=False))
    for budget, expected in [(limit, quoted), (limit - 1, short)]:
        rendered = preview.render(path, budget)
        assert len(rendered) <= budget
        assert json.loads(rendered)["refs"][0]["passage"] == expected


@pytest.mark.parametrize("field", ["snippet", "Summary", "Content", "passage", "Description"])
@pytest.mark.parametrize("snippet", [
    "吉利星愿销量为8\n2270辆，位居第一。",
    "累计销量达572\r\n  175辆。",
    "Price: 45.\n67 dollars.",
    "本季度订单合计 45.\r\n67 万元，计入星光公司年度销量。",
    "Revenue: 12\n,345 units.",
    "2025\n2026",
])
def test_numeric_wrap_keeps_original_separator_and_both_sides_or_neither(field, snippet):
    from box_agent.tools.web_search_preview import SearchPreview

    row = {"Url": "https://x.org", field: snippet}
    preview = SearchPreview.parse(json.dumps({"results": [row]}), "2270")
    assert preview is not None
    path = Path("result.json")
    limit = preview.minimum_chars(path) + len(',"passage":') + len(json.dumps(snippet, ensure_ascii=False))
    for budget, expected in [(limit - 1, None), (limit, snippet)]:
        rendered = preview.render(path, budget)
        assert len(rendered) <= budget
        assert json.loads(rendered)["refs"][0].get("passage") == expected


@pytest.mark.parametrize("immediate", [True, False])
def test_snippet_numeric_wrap_skips_oversized_pair_and_keeps_other_evidence(tmp_path, immediate):
    snippet = [{"Text": "Orion sold 8"}, {"Text": "2270 units " + "x" * 1200 + "."}, {"Text": "Other fact."}]
    row = {"Url": "https://example.org/report", "Snippet": snippet}
    message, client = _deliver_snippet_preview(tmp_path, row, immediate)
    preview = json.loads(message.content)
    ref, = preview["refs"]
    assert ref["passage"] == "Other fact."
    assert ref["reference_tag"] == client["reference_tag"]
    assert client["passage"] == "\n".join(part["Text"] for part in snippet)
    saved, = json.loads(Path(preview["full_result_path"]).read_text())["results"]
    assert saved["Snippet"] == snippet


def test_parallel_search_keeps_summary_qualifications_for_all_sources(tmp_path):
    short = "Orion regional revenue rose 12%"
    full = short + " in Europe but fell 5% globally."
    storage = ToolResultStorage(tmp_path)
    storage.set_context_token_limit(128_000)
    calls = [ToolCall(id=f"s{i}", type="function", function=FunctionCall(
        name="web_search", arguments={"query": "Orion"},
    )) for i in range(5)]
    messages = [Message(role="assistant", content="", tool_calls=calls)]
    for call in calls:
        text = json.dumps({"results": [
            {"Url": f"https://example.org/{call.id}/{j}?token=" + "a" * 1_040,
             "Title": f"Report {call.id}-{j}", "Snippet": short, "Summary": full, "Extra": "x" * 360}
            for j in range(10)
        ]})
        process_tool_result(ToolResultPipelineInput(
            messages=messages, tool_call_id=call.id, tool_name="web_search", arguments=call.function.arguments,
            result=ToolResult(success=True, content=text), visible_content=text, visible_error=None,
            result_storage=storage, session_id="s",
        ))
    budget = storage.enforce_fresh_budget(messages, tools={}, session_id="s")
    assert budget.original_chars > 64_000
    assert budget.remaining_chars == sum(len(m.content) for m in messages[1:]) <= 64_000
    refs = [ref for message in messages[1:] for ref in json.loads(message.content)["refs"]]
    assert len(refs) == 50
    assert all(ref["passage"] == full for ref in refs)


@pytest.mark.parametrize("immediate", [True, False])
@pytest.mark.parametrize(("summary", "fact"), [
    ("本文列出了公司信息和行业背景。", "星光公司年度销量为1100辆。"),
    ("Orion 2025 company profile.", "Orion sold 1100 units."),
    ("Company profile.", "Orion completed the trial."),
])
def test_search_preview_keeps_distinct_snippet_evidence(tmp_path, immediate, summary, fact):
    row = {"Url": "https://example.org", "Summary": summary,
           "Snippet": [{"Text": fact}, {"Text": "Background. " * 50}]}
    message, client = _deliver_snippet_preview(tmp_path, row, immediate)
    preview = json.loads(message.content)
    ref, = preview["refs"]
    assert fact in ref["passage"].splitlines()
    assert ref["reference_tag"] == client["reference_tag"]
    assert len(message.content) <= 1_000
    saved, = json.loads(Path(preview["full_result_path"]).read_text())["results"]
    assert saved["Summary"] == summary and saved["Snippet"] == row["Snippet"]


@pytest.mark.parametrize("immediate", [True, False])
@pytest.mark.parametrize("fact", [
    "星光公司年度销量为1100辆",
    "Orion sold 1,100 units",
    "Orion completed the trial",
])
def test_search_preview_accepts_unpunctuated_field_end(tmp_path, immediate, fact):
    row = {"Url": "https://example.org", "Summary": "Company overview.", "Snippet": fact}
    message, client = _deliver_snippet_preview(tmp_path, row, immediate)
    ref, = json.loads(message.content)["refs"]
    assert fact in ref["passage"].splitlines()
    assert ref["reference_tag"] == client["reference_tag"]
    assert len(message.content) <= 1000


@pytest.mark.parametrize("ending", ["。", ""])
def test_search_preview_prefers_new_figure_over_generic_summary_at_same_relevance(ending):
    from box_agent.tools.web_search_preview import SearchPreview

    fact = "星光公司年度销量为1100辆" + ending
    row = {"Url": "https://example.org", "Summary": "星光公司简介。", "Snippet": fact}
    preview = SearchPreview.parse(json.dumps({"results": [row]}), "星光公司")
    assert preview is not None
    path = Path("result.json")
    limit = preview.minimum_chars(path) + len(',"passage":""') + len(fact)
    for size, expected in [(limit, fact), (limit - 1, row["Summary"])]:
        rendered = preview.render(path, size)
        assert len(rendered) <= size
        assert json.loads(rendered)["refs"][0]["passage"] == expected


@pytest.mark.parametrize("tail", ["…", "...", "…[excerpt]", "…[+900 chars omitted]", "，", ",", ":", "—", "-"])
def test_search_preview_skips_visibly_cut_off_supplements(tmp_path, tail):
    row = {"Url": "https://example.org", "Summary": "Company overview.", "Snippet": "Orion sold 1100" + tail}
    message, _ = _deliver_snippet_preview(tmp_path, row, True)
    ref, = json.loads(message.content)["refs"]
    assert ref["passage"] == row["Summary"]


@pytest.mark.parametrize("snippet", ["Orion sold 11", "orion sold 11", "Orion  sold 11"])
def test_search_preview_does_not_promote_a_partial_number_from_a_longer_summary(tmp_path, snippet):
    row = {"Url": "https://example.org", "Summary": "Orion sold 1100 units in Europe only.",
           "Snippet": snippet}
    message, _ = _deliver_snippet_preview(tmp_path, row, True)
    ref, = json.loads(message.content)["refs"]
    assert ref["passage"] == row["Summary"]


@pytest.mark.parametrize("immediate", [True, False])
@pytest.mark.parametrize("ending", ["", "."])
def test_search_preview_does_not_repeat_a_denied_snippet_claim(tmp_path, immediate, ending):
    claim = "35% of Orion users cancelled"
    summary = "There is no evidence that approx. " + claim + "."
    row = {"Url": "https://example.org", "Summary": summary, "Snippet": claim + ending}
    message, _ = _deliver_snippet_preview(tmp_path, row, immediate)
    ref, = json.loads(message.content)["refs"]
    assert ref["passage"] == summary


def test_search_preview_selects_the_evidence_field_per_source(tmp_path):
    fragment = "Orion produced 45 units,"
    sentence = fragment + " all in Europe."
    text = json.dumps({"results": [
        {"Url": "https://example.org/a", "Snippet": fragment + "\nBackground.",
         "Summary": sentence, "Extra": "x" * 2_000},
        {"Url": "https://example.org/b", "Snippet": fragment},
    ]})
    result = process_tool_result(ToolResultPipelineInput(
        messages=[], tool_call_id="orion", tool_name="web_search", arguments={"query": "Orion"},
        result=ToolResult(success=True, content=text), visible_content=text, visible_error=None,
        result_storage=ToolResultStorage(tmp_path, default_result_limit=1_500), session_id="s",
    ))
    first, second = json.loads(result.model_content)["refs"]
    assert first["passage"] == sentence
    assert second["passage"] == fragment


@pytest.mark.parametrize("immediate", [True, False])
@pytest.mark.parametrize(("fields", "expected"), [
    ({"Summary": "Background. Orion report.", "Snippet": "Orion snippet.", "Content": "Orion page."},
     "Orion report.\nBackground."),
    ({"summary": ["Overview.", {"Text": "Orion report."}], "snippet": "Orion snippet."},
     "Orion report.\nOverview."),
    ({"Summary": "  ", "Snippet": "Background.", "Content": "Orion page."}, "Background."),
    ({"Summary": [], "snippet": [{"text": "  "}], "content": "Background. Orion page."},
     "Orion page.\nBackground."),
    ({"Content": "Orion page."}, "Orion page."),
    ({"passage": "Legacy passage."}, "Legacy passage."),
    ({"Description": "Legacy description."}, "Legacy description."),
    ({}, None),
])
def test_search_preview_uses_one_nonempty_field_and_preserves_original(tmp_path, immediate, fields, expected):
    row = {"Url": "https://example.org", **fields}
    message, client = _deliver_snippet_preview(tmp_path, row, immediate)
    preview = json.loads(message.content)
    ref, = preview["refs"]
    assert ref.get("passage") == expected
    assert ref["reference_tag"] == client["reference_tag"]
    if "Snippet" in fields:
        assert client["passage"] == fields["Snippet"]
    saved, = json.loads(Path(preview["full_result_path"]).read_text())["results"]
    assert all(saved[key] == value for key, value in fields.items())


@pytest.mark.parametrize(("fragment", "continuation", "complete"), [
    ("Orion produced 45.", "67 units.", False),
    ("Open the Orion report at https://example.org/report?token=abc", "def&view=full.", False),
    ("Open the Orion report at https://example.org/report!part", "two.", False),
    ("Orion produced 45.", " More details.", True),
    ("Did Orion launch?", " More details.", True),
    ("Orion launched!", " More details.", True),
    ('"Orion launched!"', " More details.", True),
])
def test_search_preview_distinguishes_sentence_ends_from_cut_values(fragment, continuation, complete):
    from box_agent.tools.web_search_preview import SearchPreview
    from box_agent.tools.web_search_runtime import _compact_web_search_model_content

    page = "Earlier fact.".ljust(300 - len(fragment)) + fragment + continuation
    text = json.dumps({"results": [{
        "Url": "https://example.org", "Snippet": "Background.", "Content": page,
    }]})
    excerpt = json.loads(_compact_web_search_model_content(text))["results"][0]["Content"]
    # A result with only an excerpt can use it as the fallback evidence field.
    fallback = json.dumps({"results": [{"Url": "https://example.org", "Content": excerpt}]})
    preview = SearchPreview.parse(fallback, "Orion")
    assert preview is not None
    evidence = json.loads(preview.render(Path("result.json"), 1000))["refs"][0]["passage"].splitlines()
    assert "Earlier fact." in evidence
    if complete:
        assert evidence[0] == fragment
    else:
        assert all("Orion" not in sentence for sentence in evidence)


@pytest.mark.parametrize("limit", [220, 420])
@pytest.mark.parametrize("field", ["Summary", "Snippet"])
def test_long_run_search_excerpt_keeps_whole_matching_evidence(tmp_path, field, limit):
    from box_agent.tools.web_search_runtime import _compact_web_search_model_content

    fact = "星光公司年度销量为1100辆。"
    denied = "The audit found no evidence that approx. 35% of Orion users cancelled."
    price = "本季度订单合计 45.\n67 万元，计入星光公司年度销量。"
    passage = "".join(f"第{i}份公司资料。" for i in range(70)) + denied + " " + price + fact
    text = json.dumps({"results": [{"Url": "https://example.org", field: passage}]})
    storage = ToolResultStorage(tmp_path)
    preview = json.loads(_compact_web_search_model_content(
        text, lambda raw: storage.save_full_result(raw, "lookup", session_id="s", label="full"),
        query="Orion 星光公司年度销量", passage_chars=limit,
    ))
    shown = preview["results"][0][field]
    assert len(shown) <= limit
    assert fact in shown and denied in shown and price in shown
    saved = tmp_path / "s" / "tool-results" / "lookup-full.json"
    assert str(saved) in preview["ExcerptNotice"] and saved.read_text() == text


@pytest.mark.parametrize("immediate", [True, False])
def test_long_search_keeps_query_fact_through_both_preview_limits(tmp_path, immediate):
    fact = "星光公司年度销量为1100辆。"
    snippet = "".join(f"公司资料第{i}页。" for i in range(1600)) + fact
    row = {"Url": "https://example.org", "Summary": "介绍公司概况。", "Snippet": snippet}
    text = json.dumps({"results": [row], "padding": "x" * 1200}, ensure_ascii=False)
    args = {"query": "星光公司年度销量"}
    call = ToolCall(id="s", type="function", function=FunctionCall(name="web_search", arguments=args))
    messages = [Message(role="assistant", content="", tool_calls=[call])]
    storage = ToolResultStorage(tmp_path, default_result_limit=1000 if immediate else 20000, aggregate_budget=1000)
    outcome = process_tool_result(ToolResultPipelineInput(
        messages=messages, tool_call_id="s", tool_name="web_search", step=14, arguments=args,
        result=ToolResult(success=True, content=text), visible_content=text, visible_error=None,
        result_storage=storage, session_id="s",
    ))
    if not immediate:
        assert "Search passages are partial." in messages[-1].content
        assert storage.enforce_fresh_budget(messages, tools={}, session_id="s").persisted_count == 1
    assert len(messages[-1].content) <= 1000
    preview = json.loads(messages[-1].content)
    ref, = preview["refs"]
    assert ref["passage"].splitlines()[0] == fact
    assert ref["reference_tag"] == outcome.events[1].payload["refs"][0]["reference_tag"]
    assert json.loads(Path(preview["full_result_path"]).read_text())["results"][0]["Snippet"] == snippet


def test_search_preview_skips_partial_summary_and_duplicate_snippet_marker():
    from box_agent.tools.web_search_preview import SearchPreview
    from box_agent.tools.web_search_runtime import _compact_web_search_model_content

    text = json.dumps({"results": [{
        "Url": "https://example.org", "Summary": "x" * 800, "Snippet": "x" * 800,
        "Content": "Orion reported 42 units.",
    }]})
    compacted = _compact_web_search_model_content(text, lambda _: Path("full.json"), passage_chars=220)
    assert "[same as summary]" in compacted
    preview = SearchPreview.parse(compacted, "Orion")
    assert preview is not None
    assert preview.refs[0]["sentences"] == ["Orion reported 42 units."]


@pytest.mark.parametrize("step", [1, 20])
@pytest.mark.parametrize("immediate", [True, False])
def test_search_preview_directly_recovers_original_page_tail(tmp_path, immediate, step):
    page = "prefix " * 1_000 + "Final fact: 987 units."
    # Long runs can excerpt the passage as well as the page before budget enforcement.
    snippet = "Background. " * 150 if step == 1 else "Background. " + "正文" * 6_500
    text = json.dumps({"results": [{
        "Title": "Report", "Url": "https://example.org", "Snippet": snippet,
        "Content": page,
    }]}, ensure_ascii=False)
    storage = ToolResultStorage(tmp_path, default_result_limit=1_000 if immediate else 20_000,
                                aggregate_budget=1_000)
    # A reused call ID must reference this result, even when the default path is occupied.
    existing = storage.save_full_result("{}", "orion", session_id="s", label="full")
    assert existing is not None
    messages = []
    outcome = process_tool_result(ToolResultPipelineInput(
        messages=messages, tool_call_id="orion", tool_name="web_search", step=step, arguments={"query": "Orion"},
        result=ToolResult(success=True, content=text, raw_output={"data": "x" * 70_000}),
        visible_content=text, visible_error=None,
        result_storage=storage, session_id="s",
    ))
    if not immediate:
        assert "Final fact" not in messages[0].content
        if step == 20:
            assert "Search passages are partial." in messages[0].content
        messages = [Message.model_validate_json(messages[0].model_dump_json())]
        budget = storage.enforce_fresh_budget(messages, tools={}, session_id="s")
        assert budget.remaining_chars == len(messages[0].content) <= 1_000
        edit = budget.edits[0]
    preview, _ = json.JSONDecoder().raw_decode(messages[0].content)
    path = Path(preview["full_result_path"])
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["results"][0]["Content"] == page
    assert saved["results"][0]["Snippet"] == snippet
    assert preview["refs"][0]["passage"] == "Background."
    assert saved == json.JSONDecoder().raw_decode(outcome.visible_content)[0]
    if not immediate:
        assert str(path) == edit["persistedPath"]
    assert path != existing and existing.read_text() == "{}"
    raw = Path(outcome.events[0].raw_output["_persisted_output"]["path"])
    assert preview["raw_output_path"] == str(raw)
    assert json.loads(raw.read_text()) == {"data": "x" * 70_000}
    assert set(path.parent.iterdir()) == {existing, path, raw}


def _deliver_snippet_preview(tmp_path, row, immediate):
    args = {"query": "Orion"}
    call = ToolCall(id="s", type="function", function=FunctionCall(name="web_search", arguments=args))
    messages = [Message(role="assistant", content="", tool_calls=[call])]
    storage = ToolResultStorage(tmp_path, default_result_limit=1_000 if immediate else 20_000,
                                aggregate_budget=1_000)
    text = json.dumps({"results": [{**row, "Extra": "x" * 5_000}]})
    outcome = process_tool_result(ToolResultPipelineInput(
        messages=messages, tool_call_id="s", tool_name="web_search", arguments=args,
        result=ToolResult(success=True, content=text), visible_content=text, visible_error=None,
        result_storage=storage, session_id="s",
    ))
    if not immediate:
        budget = storage.enforce_fresh_budget(messages, tools={}, session_id="s")
        assert budget.remaining_chars == len(messages[-1].content) <= 1_000
    client_ref, = outcome.events[1].payload["refs"]
    return messages[-1], client_ref


@pytest.mark.parametrize("immediate", [True, False])
@pytest.mark.parametrize(("short", "long"), [
    ("Orion revenue: $10", "Orion revenue: $100 was the forecast, not the actual result."),
    ("Orion revenue: $10", "Orion revenue: $10.50 was the forecast."),
    ("Orion revenue: $10", "Orion revenue: $10,000 was the forecast."),
    ("Orion sold", "Orion solders components."),
    ("Orion produced 45", "Orion produced 45 million units."),
])
def test_search_preview_keeps_independent_facts_within_summary(tmp_path, immediate, short, long):
    row = {"Url": "https://example.org/report", "Summary": short + "\n" + long}
    message, _ = _deliver_snippet_preview(tmp_path, row, immediate)
    ref, = json.loads(message.content)["refs"]
    assert ref["passage"] == short + "\n" + long


@pytest.mark.parametrize("immediate", [True, False])
def test_search_preview_ranks_string_and_dict_snippet_segments(tmp_path, immediate):
    fact = "Orion delivered 42 units."
    row = {"Url": "https://example.org", "Snippet": [{"Text": "Background."}, fact, {"text": "Overview."}]}
    message, client = _deliver_snippet_preview(tmp_path, row, immediate)
    ref, = json.loads(message.content)["refs"]
    assert ref["passage"].splitlines() == [fact, "Background.", "Overview."]
    assert client["passage"] == "Background.\nOverview."
    assert ref["reference_tag"] == client["reference_tag"]


@pytest.mark.parametrize("immediate", [True, False])
def test_search_preview_skips_only_the_invalid_source(tmp_path, immediate):
    from box_agent.core import _signed_web_image_url_map

    rows = [
        {"Title": f"Report {i}", "Url": f"https://example.org/report-{i}",
         "Snippet": f"Orion report {i}.", "Extra": "x" * 520}
        for i in range(7)
    ]
    urls = {row["Url"] for row in rows}
    caption = "https://p26-volcsearch-sign.byteimg.com/a.jpg?x-expires=9&x-signature=abc caption"
    rows.insert(3, {"Title": "Photo", "Snippet": [caption]})
    text = json.dumps({"results": rows})
    storage = ToolResultStorage(tmp_path, default_result_limit=1_600 if immediate else 20_000,
                                aggregate_budget=1_600)
    messages = []
    outcome = process_tool_result(ToolResultPipelineInput(
        messages=messages, tool_call_id="mixed", tool_name="web_search", arguments={"query": "Orion"},
        result=ToolResult(success=True, content=text), visible_content=text, visible_error=None,
        result_storage=storage, session_id="s",
    ))
    if not immediate:
        assert storage.enforce_fresh_budget(messages, tools={}, session_id="s").persisted_count == 1
    client = {ref["url"]: ref["reference_tag"] for ref in outcome.events[1].payload["refs"]}
    assert set(client) == urls | {caption}
    assert len(messages[0].content) <= 1_600
    preview = json.loads(messages[0].content)
    assert preview["result_count"] == len(urls)
    assert {ref["url"]: ref["reference_tag"] for ref in preview["refs"]} == {url: client[url] for url in urls}
    assert not _signed_web_image_url_map(messages)
    assert Path(preview["full_result_path"]).read_text(encoding="utf-8") == outcome.visible_content
    assert caption in outcome.visible_content


@pytest.mark.parametrize("immediate", [True, False])
def test_search_preview_falls_back_when_image_source_contains_caption(tmp_path, immediate):
    from box_agent.core import _signed_web_image_url_map
    from box_agent.tool_result_storage import is_persisted_output

    url = "https://p26-volcsearch-sign.byteimg.com/a.jpg?x-expires=9&x-signature=abc"
    caption = url + " " + "caption " * 430
    row = {"Title": "Photo", "Snippet": [caption, url.replace("a.jpg", "b.jpg")]}
    message, client = _deliver_snippet_preview(tmp_path, row, immediate)
    assert client["url"] == caption.strip()
    assert is_persisted_output(message.content)
    assert not _signed_web_image_url_map([message])


def test_search_preview_keeps_valid_image_source_without_repeating_it_as_evidence(tmp_path):
    from box_agent.core import _signed_web_image_url_map

    url = "https://p26-volcsearch-sign.byteimg.com/a.jpg?x-expires=9&x-signature=abc"
    row = {"Title": "Photo", "Snippet": [url, "Orion launch."]}
    message, client = _deliver_snippet_preview(tmp_path, row, immediate=True)
    ref, = json.loads(message.content)["refs"]
    assert ref["url"] == client["url"] == url
    assert ref["reference_tag"] == client["reference_tag"]
    assert ref["passage"] == "Orion launch."
    assert _signed_web_image_url_map([message]) == {url.split("?")[0]: url}


@pytest.mark.parametrize("immediate", [True, False])
def test_search_preview_rejects_invalid_signed_images_before_budgeting(tmp_path, immediate):
    from box_agent.core import _SignedWebImageUrlStreamRewriter, _signed_web_image_url_map

    base = "https://p26-volcsearch-sign.byteimg.com/train.jpg"
    valid = base + "?x-expires=9&x-signature=a%2Fb"
    invalid = [
        valid.replace(".com/", ".com:70000/") + "a" * 1_500,
        valid.replace("https://", "https://demo@"),
        base + "?x-expires=9&not-x-signature=abc",
        base + "?q=x-expires=9&x-signature=abc",
        base + "?x-signature=abc&x-expires=",
        base + "?x-expires=9&x-signature=",
    ]
    row = {"Url": "https://example.org/report", "Images": [valid, *invalid], "Snippet": "Orion launched."}
    message, client = _deliver_snippet_preview(tmp_path, row, immediate)
    assert client["images"] == row["Images"]
    assert len(message.content) <= 1_000
    ref, = json.loads(message.content)["refs"]
    assert ref["images"] == [valid]
    assert ref["passage"] == "Orion launched."
    repair = _SignedWebImageUrlStreamRewriter(_signed_web_image_url_map([message]))
    assert repair.feed(base) + repair.flush() == valid


def test_search_preview_drops_bad_image_link_but_keeps_snippet_caption(tmp_path):
    from box_agent.core import _signed_web_image_url_map

    bad = "https://p26-volcsearch-sign.byteimg.com/train.jpg?x-expires=9&x-signature="
    caption = bad + "abc Orion launched."
    row = {"Url": "https://example.org/report", "Snippet": [bad, caption]}
    message, _ = _deliver_snippet_preview(tmp_path, row, immediate=True)
    ref, = json.loads(message.content)["refs"]
    assert "images" not in ref
    assert ref["passage"] == caption
    assert not _signed_web_image_url_map([message])


def test_search_preview_rejects_invalid_signed_source_without_rebinding(tmp_path):
    from box_agent.core import _signed_web_image_url_map
    from box_agent.tool_result_storage import is_persisted_output

    bad = "https://p26-volcsearch-sign.byteimg.com/train.jpg?x-expires=9&x-signature="
    row = {"Title": "Train", "Images": [bad, "https://example.org/train.jpg"]}
    message, client = _deliver_snippet_preview(tmp_path, row, immediate=False)
    assert client["url"] == bad
    assert is_persisted_output(message.content)
    assert not _signed_web_image_url_map([message])


def test_replayed_search_preview_cannot_replace_valid_signature_with_invalid_one():
    from box_agent.core import _signed_web_image_url_map

    base = "https://p26-volcsearch-sign.byteimg.com/train.jpg"
    valid = base + "?x-expires=9&x-signature=abc"
    payload = {"type": "web_search", "full_result_path": "saved.txt", "refs": [
        {"url": valid, "images": [base + "?x-expires=9&not-x-signature=abc"]},
        {"url": base + "?x-signature=abc&x-expires="},
    ]}
    message = Message(role="tool", name="web_search", tool_call_id="s", content=json.dumps(payload))
    assert _signed_web_image_url_map([message]) == {base: valid}


def test_search_preview_skips_signed_site_logos_and_preserves_original_image(tmp_path):
    base = "https://p26-volcsearch-sign.byteimg.com/"
    photo = base + "photo.jpg?x-expires=9&x-signature=abc"
    logo = base + "logo.png?x-expires=9&x-signature=" + "a" * 1_500
    row = {"Url": "https://example.org/report", "LogoUrl": logo, "metadata": {"logo_url": logo},
           "Image": {"thumbnail": "https://example.org/thumb.jpg", "Url": photo}, "Snippet": "Orion photo."}
    message, client = _deliver_snippet_preview(tmp_path, row, immediate=False)
    preview = json.loads(message.content)
    assert preview["refs"][0]["images"] == [*client["images"], photo]
    assert logo not in message.content
    assert logo in Path(preview["full_result_path"]).read_text(encoding="utf-8")


def test_preview_stream_repair_uses_image_fields_not_ranked_passages(tmp_path):
    from box_agent.core import _signed_web_image_url_map

    url = "https://p26-volcsearch-sign.byteimg.com/a.jpg?x-expires=9&x-signature=first"
    other = url.replace("first", "second")
    text = json.dumps({"results": [{
        "Title": url, "Url": url, "Images": [url, other], "Snippet": "Photo. " * 500,
    }, {
        "Url": "https://example.org", "Snippet": "Background. " + url.replace("a.jpg", "b.jpg") + " caption. " + "x" * 3000,
    }]})
    messages = []
    process_tool_result(ToolResultPipelineInput(
        messages=messages, tool_call_id="img", tool_name="web_search", arguments={"query": "caption"},
        result=ToolResult(success=True, content=text), visible_content=text, visible_error=None,
        result_storage=ToolResultStorage(tmp_path, default_result_limit=1_000), session_id="s",
    ))
    refs = {ref["url"]: ref for ref in json.loads(messages[0].content)["refs"]}
    photo, page = refs[url], refs["https://example.org"]
    assert photo["url"] == url and photo["images"] == [other] and "title" not in photo
    assert "caption." in page["passage"] and "images" not in page
    assert _signed_web_image_url_map(messages) == {url.split("?")[0]: other}


@pytest.mark.parametrize(("quoted", "continuation"), [
    ("“Orion reduced costs by 35%!”", " was a claim that the audit explicitly rejected."),
    ('"Orion reduced costs by 35%."', "\r\nis false, according to the audit."),
    ("「Orion 成本降低了 35%！」", "的说法被审计否定。"),
])
def test_quoted_claim_keeps_its_denial_in_search_excerpts(quoted, continuation):
    from box_agent.tools.web_search_preview import SearchPreview
    from box_agent.tools.web_search_runtime import _excerpt_passage

    sentence = quoted + continuation
    text = sentence + " " + "Other details. " * 50
    assert sentence in _excerpt_passage(text, 420, ("orion",))
    preview = SearchPreview.parse(json.dumps({"results": [{"url": "https://example.org", "summary": text}]}), "Orion")
    path = Path("full.json")
    limit = preview.minimum_chars(path) + len(',"passage":') + len(json.dumps(quoted, ensure_ascii=False))
    assert quoted not in json.loads(preview.render(path, limit))["refs"][0].get("passage", "")
    assert sentence in json.loads(preview.render(path, limit + 150))["refs"][0]["passage"]


def test_single_search_draft_retains_evidence_boundary_during_batch_reduction(tmp_path):
    fact = "Orion sold 1,100 units"
    background = "Background " * 47 + "information."
    draft, _ = _deliver_snippet_preview(tmp_path, {
        "Url": "https://example.org", "Summary": fact + "\n\n" + background,
    }, True)
    assert fact in draft.content and background in draft.content
    messages = [Message.model_validate_json(draft.model_dump_json())]
    storage = ToolResultStorage(tmp_path, aggregate_budget=len(draft.content) - len(background))
    outcome = storage.enforce_fresh_budget(messages, tools={}, session_id="s")
    assert outcome.remaining_chars <= storage.aggregate_budget
    assert json.loads(messages[0].content)["refs"][0]["passage"] == fact


async def test_python_next_request_receives_ordered_results_and_actionable_error(tmp_path):
    from box_agent.tools.jupyter_tool import JupyterSandboxTool

    workspace = tmp_path / "Amy's analysis"
    tool = JupyterSandboxTool(workspace_dir=str(workspace), process_owner_id="model-python",
                              runtime_env={"BOX_AGENT_SANDBOX_PYTHON": sys.executable})

    async def run(code):
        llm = _OneToolCallLLM(tool.name, {"code": code})
        events = [event async for event in run_agent_loop(
            llm=llm, tools={tool.name: tool}, messages=[Message(role="user", content="Compute")],
            tool_result_storage=ToolResultStorage(tmp_path), max_steps=2, workspace_dir=str(workspace),
        )]
        event = next(event for event in events if isinstance(event, ToolCallResult))
        reply, = llm.tool_replies
        return event, reply

    try:
        event, text = await run("from IPython.display import display\nvalue = 41\nprint('before')\ndisplay('middle')\nvalue + 1")
        assert event.success and text == "before\n'middle'\n42"
        event, text = await run("print(value)\nraise ValueError('bad row')")
        assert not event.success and text.startswith("41\n")
        assert "ValueError: bad row" in text and "line 2" in text.lower()
        assert "ipykernel" not in text
        event, text = await run("value + 2")
        assert event.success and text == "43"
        event, text = await run("value = 7")
        assert event.success and text == "(No output)"
    finally:
        await tool.shutdown_owned_sessions()


async def test_python_previews_recoverable_logs_once_and_keeps_failure_reason(tmp_path):
    from box_agent.tools.jupyter_tool import JupyterSandboxTool
    from box_agent.tools.file.read_tool import ReadTool

    tool = JupyterSandboxTool(workspace_dir=str(tmp_path), process_owner_id="python-log",
                              runtime_env={"BOX_AGENT_SANDBOX_PYTHON": sys.executable})
    try:
        for n, fail in [(4000, False), (26000, False), (200000, True)]:
            payload = "HEAD" + "x" * (n - 8) + "TAIL"
            code = f"print('HEAD' + 'x' * {n - 8} + 'TAIL')" + ("\nraise KeyError('last error')" if fail else "")
            llm = _OneToolCallLLM(tool.name, {"code": code})
            events = [event async for event in run_agent_loop(
                llm=llm, tools={tool.name: tool}, messages=[Message(role="user", content="Compute")],
                tool_result_storage=ToolResultStorage(tmp_path), max_steps=2, workspace_dir=str(tmp_path),
            )]
            event = next(event for event in events if isinstance(event, ToolCallResult))
            text, = llm.tool_replies
            assert event.success == (not fail)
            if n == 4000:
                assert text == payload
                continue
            assert "HEAD" in text and "TAIL" in text and len(text) < 4000
            assert text.count("Full output saved to:") == 1
            path = Path(text.split("Full output saved to: ", 1)[1].splitlines()[0])
            expected = payload
            if fail:
                assert "Traceback (most recent call last)" in event.error
                diagnostic = "Error: KeyError: 'last error'\nLine 2: raise KeyError('last error')"
                assert diagnostic in text and "Traceback (most recent call last)" not in text
                expected += "\n\n" + diagnostic
            assert path.parent.name == "tool-results" and path.name == f"{event.tool_call_id}.txt"
            assert path.read_text().rstrip() == expected
            page = await ReadTool(str(tmp_path)).execute(str(path), byte_offset=0)
            assert page.success and "HEAD" in page.content
            if fail:
                assert text.count("KeyError: 'last error'") == 1
    finally:
        await tool.shutdown_owned_sessions()


@pytest.mark.parametrize("failure", ["before", "after", "detect"])
async def test_workspace_discovery_cannot_hide_execution_or_block_event_loop(tmp_path, monkeypatch, failure):
    import threading
    from box_agent.tools.engine import engine

    class Code(_EchoTool):
        name = "execute_code"

    threads = []
    observations = []

    def snapshot(workspace):
        threads.append(threading.get_ident())
        phase = "before" if not observations else "after"
        observations.append(phase)
        if phase == failure:
            raise PermissionError("unreadable directory")
        return {}

    def detect(*args):
        threads.append(threading.get_ident())
        if failure == "detect":
            raise OSError("file disappeared")
        return []

    monkeypatch.setattr(engine, "_snapshot_workspace_signatures", snapshot)
    monkeypatch.setattr(engine, "_detect_tool_artifacts", detect)
    tool = Code(parallel_safe=False)
    llm = _OneToolCallLLM(tool.name)
    events = [event async for event in run_agent_loop(
        llm=llm, tools={tool.name: tool}, messages=[Message(role="user", content="Compute")],
        tool_result_storage=ToolResultStorage(tmp_path), max_steps=2, workspace_dir=str(tmp_path),
        artifact_detection_enabled=True,
    )]
    assert any(isinstance(event, ToolCallResult) and event.success for event in events)
    assert llm.tool_replies == ["echoed"]
    assert observations == ["before", "after"]
    assert threading.get_ident() not in threads
