"""Batch contracts as seen by tools and by the next model request."""

import asyncio
from contextlib import closing
from unittest.mock import AsyncMock

import pytest

from box_agent.config import ToolLimitsConfig
from box_agent.events import ToolCallResult
from box_agent.hooks import BaseHook
from box_agent.runtime import run_agent_loop
from box_agent.schema import FunctionCall, Message, StreamEvent, ToolCall
from box_agent.session_log import SessionLog
from box_agent.tools.base import Tool, ToolResult
from box_agent.tools.file_tools import ReadTool, SearchFilesTool
from box_agent.tools.todo_tool import TodoReadTool, TodoStore, TodoWriteTool
from box_agent.tools.web_tools import FirstPartyWebTool


async def batch(calls, **options):
    proposals = [
        ToolCall(id=f"c{i}", type="function", function=FunctionCall(name=tool.name, arguments=args))
        for i, (tool, args) in enumerate(calls)
    ]
    received = []

    class Model:
        async def generate_stream(self, messages, **kwargs):
            if not any(m.role == "tool" for m in messages):
                yield StreamEvent(type="finish", finish_reason="tool", tool_calls=proposals)
                return
            received.extend(m.tool_call_id for m in messages if m.role == "tool")
            yield StreamEvent(type="text", delta="done")
            yield StreamEvent(type="finish", finish_reason="stop")

    results = [event async for event in run_agent_loop(
        llm=Model(), tools={tool.name: tool for tool, _ in calls},
        messages=[Message(role="user", content="Run the batch.")], max_steps=3,
        artifact_detection_enabled=False, **options,
    ) if isinstance(event, ToolCallResult)]
    assert received == [r.tool_call_id for r in results] == [c.id for c in proposals]
    return results


async def test_queued_search_does_not_take_a_global_slot_from_a_read(tmp_path, monkeypatch):
    search = FirstPartyWebTool("web_search")
    reader = ReadTool(str(tmp_path), allow_full_access=False)
    (tmp_path / "sample").write_text("local")
    read_started = asyncio.Event()
    order = []

    async def web(arguments, **kwargs):
        order.append(arguments["query"])
        await asyncio.wait_for(read_started.wait(), 2)
        return ToolResult(success=True, content="remote")

    async def read(**args):
        order.append("local")
        read_started.set()
        return await ReadTool.execute(reader, **args)

    monkeypatch.setattr(search, "invoke", web)
    monkeypatch.setattr(reader, "execute", read)
    results = await batch([
        (search, {"query": "planets"}), (search, {"query": "volcanoes"}),
        (reader, {"path": "sample"}),
    ], max_parallel_tools=2, tool_limits=ToolLimitsConfig(web_search={"concurrency": 1}))
    assert all(r.success for r in results)
    assert order == ["planets", "local", "volcanoes"]
    assert "local" in results[-1].content


async def test_extracts_share_global_capacity_with_search_and_isolate_failures(monkeypatch):
    search = FirstPartyWebTool("web_search")
    extract = FirstPartyWebTool("web_extract")
    full = asyncio.Event()
    active = peak = 0

    async def request(arguments, **kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            if active == 3:
                full.set()
            await asyncio.wait_for(full.wait(), 2)
            if arguments.get("url") == "https://example.org/fail":
                return ToolResult(success=False, error="Page unavailable")
            return ToolResult(success=True, content=arguments.get("url") or arguments["query"])
        finally:
            active -= 1

    monkeypatch.setattr(search, "invoke", request)
    monkeypatch.setattr(extract, "invoke", request)
    results = await batch([
        (search, {"query": "planets"}),
        (extract, {"url": "https://example.org/a"}),
        (extract, {"url": "https://example.org/fail"}),
        (extract, {"url": "https://example.org/b"}),
    ], max_parallel_tools=3, tool_limits=ToolLimitsConfig(web_search={"concurrency": 1}))
    assert peak == 3
    assert [r.success for r in results] == [True, True, False, True]
    assert "Page unavailable" in results[2].error
    assert "https://example.org/b" in results[3].content


async def test_todo_read_allows_extracts_to_overlap_but_todo_write_separates_snapshots(monkeypatch):
    store = TodoStore()
    store.apply_batch("create", [{"task": "Review pages", "status": "pending"}])
    reader, writer = TodoReadTool(store), TodoWriteTool(store)
    extract = FirstPartyWebTool("web_extract")
    second_page = asyncio.Event()

    async def fetch(arguments, **kwargs):
        if arguments["url"].endswith("/a"):
            await asyncio.wait_for(second_page.wait(), 2)
        else:
            second_page.set()
        return ToolResult(success=True, content=store.get("1")["status"])

    monkeypatch.setattr(extract, "invoke", fetch)
    results = await batch([
        (extract, {"url": "https://example.org/a"}),
        (reader, {"status": "pending"}),
        (extract, {"url": "https://example.org/b"}),
        (writer, {"action": "update", "todos": [{"id": "1", "status": "in_progress"}]}),
        (reader, {"todo_id": "1"}),
    ])
    assert all(r.success for r in results)
    assert results[0].content == results[2].content == "pending"
    assert results[1].raw_output["items"][0]["status"] == "pending"
    assert results[4].raw_output["items"][0]["status"] == "in_progress"


class Probe(Tool):
    name = "probe"
    description = "Record local execution order."
    parameters = {"type": "object", "properties": {"value": {"type": "string"}}}

    def __init__(self):
        self.started = []

    async def execute(self, value):
        self.started.append(value)
        return ToolResult(success=True, content=value)


@pytest.mark.parametrize("parallel", [False, True])
async def test_duplicate_keeps_its_original_position_without_reexecution(tmp_path, parallel):
    tool = Probe()
    tool.parallel_safe = parallel
    tool.deduplicate_within_batch = True
    with closing(SessionLog.create(tmp_path, session_id="ordered", cwd=tmp_path)) as log:
        results = await batch([(tool, {"value": value}) for value in "aabac"], session_log=log, session_turn=1)
    with closing(SessionLog.open(tmp_path, session_id="ordered", cwd=tmp_path)) as log:
        assert [m.tool_call_id for m in log.replay().messages if m.role == "tool"] == [f"c{i}" for i in range(5)]
    assert tool.started == ["a", "b", "c"]
    assert [r.user_visible for r in results] == [True, False, True, False, True]
    assert all(r.success for r in results)


@pytest.mark.parametrize("barrier", ["declared", "rewritten", "unknown"])
async def test_argument_barrier_keeps_hooks_and_both_parallel_groups_ordered(barrier):
    events = []
    gates = {"a": asyncio.Event(), "c": asyncio.Event()}

    class Dynamic(Probe):
        parallel_safe = True

        def is_concurrency_safe(self, arguments):
            if arguments["value"] == "unknown":
                raise ValueError("unrecognized")
            return arguments["value"] != "exclusive"

        async def execute(self, value):
            events.append("start:" + value)
            if value in gates:
                await asyncio.wait_for(gates[value].wait(), 2)
            elif value in ("b", "d"):
                gates[{"b": "a", "d": "c"}[value]].set()
            events.append("end:" + value)
            return ToolResult(success=True, content=value)

    class Before(BaseHook):
        async def on_tool_start(self, *, arguments, **kwargs):
            value = arguments["value"]
            events.append("hook:" + value)
            return {"value": "exclusive"} if value == "rewrite" else arguments

    proposal = {"declared": "exclusive", "rewritten": "rewrite", "unknown": "unknown"}[barrier]
    tool = Dynamic()
    results = await batch([(tool, {"value": v}) for v in ("a", "b", proposal, "c", "d")], hooks=[Before()])
    actual = "unknown" if barrier == "unknown" else "exclusive"
    assert [r.content for r in results] == ["a", "b", actual, "c", "d"]
    assert events.index("end:b") < events.index("end:a") < events.index("start:" + actual)
    assert events.index("end:" + actual) < events.index("hook:c")
    assert events.index("end:d") < events.index("end:c")
    assert events.count("hook:" + proposal) == 1
    if barrier != "rewritten":
        assert events.index("end:a") < events.index("hook:" + proposal)


@pytest.mark.parametrize("with_write", [False, True])
async def test_lone_read_ignores_parallel_deadline_even_after_write(tmp_path, with_write):
    from box_agent.tools.file_tools import WriteTool

    reader = ReadTool(str(tmp_path), allow_full_access=False)
    calls = []
    if with_write:
        writer = WriteTool(str(tmp_path), allow_full_access=False)
        calls.append((writer, {"path": "sample", "content": "local"}))
    else:
        (tmp_path / "sample").write_text("local")
    calls.append((reader, {"path": "sample"}))
    results = await batch(calls, workspace_dir=str(tmp_path), parallel_tool_timeout_seconds=1e-9)
    assert all(r.success for r in results)
    assert "local" in results[-1].content


async def test_rejected_peer_does_not_turn_one_read_into_a_timed_batch(tmp_path):
    reader = ReadTool(str(tmp_path), allow_full_access=False)
    (tmp_path / "sample").write_text("local")
    results = await batch([(reader, {"path": "sample"}), (reader, {})],
                          parallel_tool_timeout_seconds=1e-9)
    assert results[0].success and "local" in results[0].content
    assert not results[1].success and "path" in results[1].error


async def test_read_group_larger_than_capacity_refills_as_calls_finish(tmp_path, monkeypatch):
    reader = ReadTool(str(tmp_path), allow_full_access=False)
    third_started = asyncio.Event()
    active = peak = 0

    async def read(path):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            if path == "0":
                await asyncio.wait_for(third_started.wait(), 2)
            if path == "2":
                third_started.set()
            return await ReadTool.execute(reader, path)
        finally:
            active -= 1

    monkeypatch.setattr(reader, "execute", read)
    for i in range(5):
        (tmp_path / str(i)).write_text(f"content-{i}")
    results = await batch([(reader, {"path": str(i)}) for i in range(5)], max_parallel_tools=2)
    assert peak == 2
    assert all(r.success and f"content-{i}" in r.content for i, r in enumerate(results))


@pytest.mark.parametrize("name", ["sub_agent", "generate_image"])
async def test_special_tool_cannot_overlap_readers_on_either_side(tmp_path, name):
    reader = ReadTool(str(tmp_path), allow_full_access=False)
    path = tmp_path / "output"
    path.write_text("old")

    class Producer(Probe):
        parallel_safe = True

        async def execute(self, value):
            path.write_text(value)
            return ToolResult(success=True, content="written")

    producer = Producer()
    producer.name = name
    results = await batch([
        (reader, {"path": "output"}), (producer, {"value": "new"}), (reader, {"path": "output"}),
    ])
    assert "old" in results[0].content and "new" in results[2].content


def test_file_helper_inheritance_and_tool_names_do_not_grant_concurrency(tmp_path):
    from box_agent.tools.file.email_tool import ExtractEmailAttachmentTool, ReadEmailTool
    from box_agent.tools.file.jsonl_tool import JsonlQueryTool

    args = {"path": "inbox"}
    assert ReadEmailTool(str(tmp_path)).is_concurrency_safe(args)
    assert JsonlQueryTool(str(tmp_path)).is_concurrency_safe(args)
    assert not ExtractEmailAttachmentTool(str(tmp_path)).is_concurrency_safe(args)
    tool = Probe()
    for name in ("web_search", "web_extract", "todo_read"):
        tool.name = name
        assert not tool.is_concurrency_safe({})


async def test_mixed_reads_prompt_once_for_denied_path_and_keep_other_results(tmp_path, monkeypatch):
    from box_agent.cli_permissions import CLIPermissionNegotiator
    from box_agent.tools.permissions import CapabilityPolicy, GrantStore, PermissionEngine

    root = tmp_path / "workspace"
    root.mkdir()
    (root / "public").write_text("allowed")
    private = tmp_path / "outside"
    private.write_text("private data")
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    grants = GrantStore()
    permissions = PermissionEngine(CapabilityPolicy(
        filesystem_scope="session_workspace", session_workspace_root=str(root),
    ), root, grant_store=grants)
    reader = ReadTool(str(root), permission_engine=permissions)
    search = SearchFilesTool(str(root), permission_engine=permissions)
    deny = AsyncMock(return_value="3")
    monkeypatch.setattr("box_agent.cli_permissions._prompt_choice", deny)
    results = await batch([
        (reader, {"path": str(private)}), (search, {"path": str(private), "pattern": "data"}),
        (reader, {"path": "public"}),
    ], permission_negotiator=CLIPermissionNegotiator(grants))
    deny.assert_awaited_once()
    assert grants.prompt_path_denied(private.resolve())
    assert [r.success for r in results] == [False, False, True]
    assert "allowed" in results[2].content
    assert all("private data" not in (r.content or r.error or "") for r in results)


async def test_mixed_file_reads_overlap_on_each_side_of_a_write(tmp_path, monkeypatch):
    from box_agent.tools.file_tools import WriteTool

    (tmp_path / "record.txt").write_text("version_old")
    reader = ReadTool(str(tmp_path), allow_full_access=False)
    search = SearchFilesTool(str(tmp_path), allow_full_access=False)
    writer = WriteTool(str(tmp_path), allow_full_access=False)
    gates = [asyncio.Event(), asyncio.Event()]
    seen = []

    async def read(**args):
        await asyncio.wait_for(gates[len(seen)].wait(), 2)
        result = await ReadTool.execute(reader, **args)
        seen.append(result.content)
        return result

    async def lookup(**args):
        gates[len(seen)].set()
        return await SearchFilesTool.execute(search, **args)

    monkeypatch.setattr(reader, "execute", read)
    monkeypatch.setattr(search, "execute", lookup)
    pair = [(reader, {"path": "record.txt"}), (search, {"path": "record.txt", "pattern": "version_"})]
    results = await batch([*pair, (writer, {"path": "record.txt", "content": "version_new"}), *pair],
                          workspace_dir=str(tmp_path))
    assert all(r.success for r in results)
    assert all("version_old" in r.content for r in results[:2])
    assert all("version_new" in r.content for r in results[3:])
