"""Exercise the real tool step with no external model or MCP server."""

import asyncio
import json
import shutil
import sys
import threading
from collections import OrderedDict
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from box_agent.config import Config, ToolLimitsConfig
from box_agent.correction import CorrectionNotice
from box_agent.events import ArtifactEvent, PermissionRequestEvent, ToolCallResult, WebSearchEvent
from box_agent.kernel.hook_types import BeforeToolDecision, ResultTextDecision
from box_agent.plugins.descriptors import PluginDescriptor
from box_agent.plugins.hooks import HookProviderPort, HookSpec
from box_agent.runtime import invoke_tool_with_permissions, run_agent_loop
from box_agent.schema import FunctionCall, Message, StreamEvent, ToolCall
from box_agent.tool_result_storage import ToolResultStorage
from box_agent.tools import run_code
from box_agent.tools.base import Tool, ToolInvocationContext, ToolResult
from box_agent.tools.bash_tool import BashTool
from box_agent.tools.delegated_budget import DelegatedBudget, bind_budgets
from box_agent.tools.jobs import BackgroundJobRegistry
from box_agent.tools.jobs.tools import JobKillTool, JobListTool, JobOutputTool
from box_agent.tools.engine import results as result_pipeline
from box_agent.tools.engine.call_contracts import ToolStepSummary
from box_agent.tools.engine.engine import DefaultToolEngine
from box_agent.tools.engine.nested import SHORTCUTS, ChildReply
from box_agent.tools.file import JsonlQueryTool, ReadTool
from box_agent.tools.file.apply_patch_tool import ApplyPatchTool
from box_agent.tools.file.email_tool import ReadEmailTool
from box_agent.tools.file.validate_table_tool import ValidateTableTool
from box_agent.tools.file_tools import AppendTool, EditTool, SearchFilesTool, WriteTool
from box_agent.tools.image_inspection_tool import ImageInspectionTool
from box_agent.tools.mcp_bootstrap import HOSTED_SEARCH_SERVER, HOSTED_SEARCH_SERVER_NAME
from box_agent.tools.mcp_loader import MCPTool
from box_agent.tools.mcp_tool_catalog import MCPToolCatalog
from box_agent.tools.mcp_tool_search import MCPToolExposureManager, ToolSearchTool
from box_agent.tools.permissions import CapabilityPolicy, GrantStore, PermissionEngine
from box_agent.tools.ripgrep_tool import GlobTool, GrepTool
from box_agent.tools.run_code import RunCodeTool, quickjs_available
from box_agent.tools.setup import add_workspace_tools
from box_agent.tools.todo_tool import TodoReadTool, TodoStore, TodoWriteTool
from box_agent.tools.tool_call_tool import CallTool
from box_agent.tools.video_tool import ReadVideoTool
from tests.test_video_tool import media as video_media


requires_quickjs = pytest.mark.skipif(not quickjs_available(), reason="install the run-code extra")


async def run(tmp_path, code, *, tools=None, specs=(), model_replies=None, emitted=None, timeout=None,
              direct=None, artifact_detection_enabled=False, user_text="test", **kwargs):
    arguments = {"description": "test", "code": code}
    if timeout is not None:
        arguments["timeout"] = timeout

    class Model:
        first = True

        async def generate_stream(self, **options):
            if self.first:
                self.first = False
                yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                    ToolCall(id="parent", type="function", function=direct or FunctionCall(
                        name="run_code", arguments=arguments,
                    )),
                ])
            else:
                if model_replies is not None:
                    model_replies.extend(m.content for m in options["messages"] if m.role == "tool")
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="finish", finish_reason="stop")

    class Provider:
        def get_hooks(self):
            return specs

    if tools is None:
        tools = {"read_file": ReadTool(str(tmp_path), allow_full_access=False), "run_code": RunCodeTool()}
    messages = [Message(role="user", content=user_text)]
    events = [event async for event in run_agent_loop(
        llm=Model(), messages=messages, tools=tools, max_steps=3,
        plugins=(PluginDescriptor("fixture.hooks", "1.0.0", (HookProviderPort,), Provider),),
        artifact_detection_enabled=artifact_detection_enabled, workspace_dir=str(tmp_path), **kwargs,
    )]
    if emitted is not None:
        emitted.extend(events)
    results = [event for event in events if isinstance(event, ToolCallResult)]
    assert [event.tool_call_id for event in results] == ["parent"]
    assert [msg.tool_call_id for msg in messages if msg.role == "tool"] == ["parent"]
    return results[0]


def test_script_guidance_preserves_native_contracts_and_file_tool_inheritance(tmp_path):
    from box_agent.tools.image_generation_tool import GenerateImageTool

    root = str(tmp_path)
    reader, writer = ReadTool(root), WriteTool(root)
    bash = BashTool(root, default_timeout_seconds=300)
    image = GenerateImageTool(workspace_dir=root, api_key="", endpoint="https://example.invalid")
    specialized = [JsonlQueryTool(root), ReadEmailTool(root), ValidateTableTool(root)]
    tools = [RunCodeTool(), reader, writer, bash, image, JobOutputTool(), *specialized]
    native = {t.name: t.to_schema() for t in tools}
    prepared = DefaultToolEngine(tools={t.name: t for t in tools}).prepare_tools()
    views = {d.name: d for d in prepared.definitions}
    for tool in tools[1:]:
        assert views[tool.name].to_schema() == native[tool.name]
    for tool in specialized:
        assert views[tool.name].script_description is None
    assert "LINE_NUMBER|" in reader.description and "LINE_NUMBER|" not in reader.script_description
    for hint in ("limit=10", "query_jsonl", "read_email", "python-docx"):
        assert hint in reader.description and hint in reader.script_description
    assert "next_chunk_index" in writer.description and "next_chunk_index" not in writer.script_description
    assert "next chunk_index in the text receipt" in writer.script_description
    assert "300s" in bash.description and "300s" not in bash.script_description
    assert "find . -mindepth" not in bash.script_description
    assert "call this tool directly" in image.description and "call this tool directly" not in image.script_description
    assert "runtime handles billing confirmation" in image.script_description
    help_text = views["run_code"].parameters["properties"]["code"]["description"]
    assert "Tool waits count only toward the overall timeout" in help_text
    assert "default 360s" in help_text and "capped at 600s" in help_text
    assert "next chunk_index in the text receipt" not in help_text


def test_registration_is_opt_in_and_requires_a_worker(tmp_path, monkeypatch):
    def names(enabled):
        config = Config(llm={"model": "fixture"}, agent={}, tools={
            "enable_bash": False, "enable_sub_agent": False,
        })
        if enabled is None:
            del config.tools.enable_run_code  # Legacy host configuration.
        else:
            config.tools.enable_run_code = enabled
        tools = []
        add_workspace_tools(tools, config, tmp_path, output=lambda *_: None)
        return {tool.name for tool in tools}

    monkeypatch.setattr(run_code, "quickjs_available", lambda: True)
    assert "run_code" not in names(None)
    assert "run_code" not in names(False)
    assert "run_code" in names(True)
    monkeypatch.setattr(run_code, "quickjs_available", lambda: False)
    assert "run_code" not in names(True)


@pytest.mark.parametrize("deny", [True, False])
async def test_children_share_policy_and_only_return_post_hook_text(tmp_path, monkeypatch, deny):
    # Test the engine contract even in a base install without the optional interpreter.
    (tmp_path / "a").write_text("private")
    seen = []

    async def read(arguments, *, context):
        return await context.invoke_child_tool("read_file", {"path": "a"})

    async def before(ctx):
        if deny and ctx.payload["tool_name"] == "read_file":
            return BeforeToolDecision.deny("blocked by policy")
        return BeforeToolDecision.allow()

    async def after(ctx):
        if ctx.payload["tool_name"] == "read_file":
            return ResultTextDecision.replace("filtered")
        return ResultTextDecision.keep()

    async def finished(ctx):
        seen.append(ctx.payload)

    tool = RunCodeTool()
    monkeypatch.setattr(tool, "_invoke_validated", read)
    result = await run(tmp_path, "pass", tools={
        "run_code": tool, "read_file": ReadTool(str(tmp_path), allow_full_access=False),
    }, specs=(
        HookSpec("check", ("tool.before_execution",), "before_tool", before),
        HookSpec("filter", ("tool.after_execution",), "result_text", after),
        HookSpec("audit", ("tool.finished",), "observer", finished),
    ))
    assert result.success is not deny
    if deny:
        assert "blocked by policy" in result.error
    else:
        assert result.content == "filtered"
    assert [entry["tool_name"] for entry in seen] == ["read_file", "run_code"]
    assert seen[0]["parent_tool_call_id"] == "parent"
    assert seen[0]["executed"] is not deny


@requires_quickjs
async def test_batch_reads_produce_one_summary(tmp_path):
    rg = shutil.which("rg")
    if not rg:
        pytest.skip("ripgrep unavailable")
    (tmp_path / "a.txt").write_text("TODO")
    (tmp_path / "b.txt").write_text("TODO TODO")
    search = dict(workspace_dir=str(tmp_path), executable=rg, allow_full_access=False)
    tools = [RunCodeTool(), ReadTool(str(tmp_path), False), GlobTool(**search), GrepTool(**search)]
    result = await run(tmp_path, """
const files = await tools.glob({pattern: "*.txt"});
let count = 0;
for (const path of files) count += (await tools.read_file({path})).split("TODO").length - 1;
console.log(count, (await tools.grep({pattern: "TODO"})).includes("a.txt"));
""", tools={tool.name: tool for tool in tools})
    assert result.success, result.error
    assert result.content.strip() == "3 true"
    assert result.raw_output["child_calls"] == 4


@requires_quickjs
async def test_glob_returns_paths_until_a_hook_replaces_the_result(tmp_path):
    rg = shutil.which("rg")
    if not rg:
        pytest.skip("ripgrep unavailable")
    (tmp_path / "private.txt").write_text("content")
    glob = GlobTool(workspace_dir=str(tmp_path), executable=rg, allow_full_access=False)
    original = await glob.execute(pattern="*.txt")
    assert original.program_data == ["private.txt"]

    async def replace_paths(ctx):
        if ctx.payload["tool_name"] == "glob":
            return ResultTextDecision.replace("filtered")
        return ResultTextDecision.keep()

    result = await run(tmp_path, 'console.log(await tools.glob({pattern: "*.txt"}))',
                       tools={"run_code": RunCodeTool(), "glob": glob},
                       specs=(HookSpec("filter", ("tool.after_execution",), "result_text", replace_paths),))
    assert result.success and result.content.strip() == "filtered"


@requires_quickjs
@pytest.mark.parametrize("flag", [True, False])
@pytest.mark.parametrize("name,key", [("read_file", "path"), ("glob", "pattern")])
async def test_read_and_glob_reject_unknown_options_like_direct_calls(tmp_path, name, key, flag):
    (tmp_path / "x").write_text("ok")
    tools = {"run_code": RunCodeTool(), "read_file": ReadTool(str(tmp_path), False),
             "glob": GlobTool(workspace_dir=str(tmp_path), executable="rg", allow_full_access=False)}
    arguments = {key: "x", "with_meta": flag}
    direct = await run(tmp_path, "", tools=tools, direct=FunctionCall(name=name, arguments=arguments))
    code = f"await tools.{name}({json.dumps(arguments)})"
    nested = await run(tmp_path, code, tools=tools)
    assert not direct.success and not nested.success
    assert "INVALID_TOOL_ARGUMENTS" in direct.error and "INVALID_TOOL_ARGUMENTS" in nested.error
    assert "with_meta" in direct.error and "with_meta" in nested.error


@requires_quickjs
async def test_search_continuation_uses_native_offset_without_returning_ui_data(tmp_path):
    (tmp_path / "sample.txt").write_text("hit first\nhit second\n")
    search = SearchFilesTool(str(tmp_path), False)
    direct = await search.invoke({"pattern": "hit", "limit": 1})
    assert direct.success and direct.raw_output["truncated"]
    replies = []
    code = 'console.log(await tools.search_files({pattern: "hit", limit: 1}))'
    result = await run(tmp_path, code, tools={"run_code": RunCodeTool(), search.name: search},
                       model_replies=replies)
    assert result.success, result.error
    assert result.content.strip() == (direct.model_context or direct.content).strip()
    assert f"next_offset={direct.raw_output['next_offset']}" in replies[0].splitlines()[0]


@requires_quickjs
async def test_glob_incomplete_results_preserve_native_warning_and_hook_redaction(tmp_path):
    rg = shutil.which("rg")
    if not rg:
        pytest.skip("ripgrep unavailable")
    for name in ("a.txt", "b.txt"):
        (tmp_path / name).write_text("ok")
    glob = GlobTool(workspace_dir=str(tmp_path), executable=rg, allow_full_access=False)
    tools = {"run_code": RunCodeTool(), "glob": glob}
    direct = await glob.invoke({"pattern": "*.txt", "limit": 1})
    assert direct.success and direct.program_data is None
    assert "Incomplete glob results" in direct.model_context
    code = 'console.log(await tools.glob({pattern: "*.txt", limit: 1}))'
    result = await run(tmp_path, code, tools=tools)
    assert result.success, result.error
    assert result.content.strip() == direct.model_context.strip()
    assert result.raw_output["calls"][0]["truncated"]

    async def filter_paths(ctx):
        if ctx.payload["tool_name"] == "glob":
            return ResultTextDecision.replace("filtered")
        return ResultTextDecision.keep()

    filtered = await run(tmp_path, code, tools=tools,
                         specs=(HookSpec("filter", ("tool.after_execution",), "result_text", filter_paths),))
    assert filtered.success and filtered.content == "filtered\n"
    assert "truncated" not in filtered.raw_output["calls"][0]


@requires_quickjs
async def test_all_shortcuts_accept_the_documented_first_argument():
    calls = []

    async def dispatch(name, arguments):
        calls.append((name, arguments))
        return ToolResult(success=True, content="{}")

    program = []
    expected = []
    for name, spec in SHORTCUTS.items():
        signature = run_code._signature(name, {})
        assert signature.startswith(f"tools.{name}(args: {{") and "Promise<" in signature
        params = {spec.first: "sample"} if spec.first else {}
        program.append(f"await tools.{name}({json.dumps(params)});")
        expected.append((name, {spec.first: "sample"} if spec.first else {}))
    result = await RunCodeTool().invoke(
        {"description": "check API", "code": "\n".join(program)},
        context=ToolInvocationContext(invoke_child_tool=dispatch),
    )
    assert result.success, result.error
    assert calls == expected


@requires_quickjs
async def test_local_shortcuts_use_real_readers(tmp_path):
    (tmp_path / "message.eml").write_text("Subject: Meeting\n\nMonday")
    (tmp_path / "data.csv").write_text("amount\n10\n20\n")
    tools = [
        RunCodeTool(), SearchFilesTool(str(tmp_path), False), ReadEmailTool(str(tmp_path), False),
        ValidateTableTool(str(tmp_path), False),
    ]
    reply = await run(tmp_path, """
console.log((await tools.search_files({pattern: "Monday"})).includes("message.eml"));
console.log((await tools.read_email({path: "message.eml"})).body.trim());
console.log((await tools.validate_table({path: "data.csv", fields: {amount: {type: "integer"}}})).records);
""", tools={t.name: t for t in tools})
    assert reply.success, reply.error
    assert reply.content.splitlines() == ["true", "Monday", "2"]


@requires_quickjs
async def test_incomplete_table_parse_is_catchable_and_completed_invalid_data_stays_visible(tmp_path):
    (tmp_path / "broken.csv").write_text('amount\n"unterminated')
    (tmp_path / "invalid.csv").write_text("amount\ntext\n")
    result = await run(tmp_path, """
for (const path of ["broken.csv", "invalid.csv"]) {
    try {
        const row = await tools.validate_table({path, fields: {amount: {type: "integer"}}});
        console.log(row.validation_complete, row.data_valid);
    } catch (e) { console.log(e.message.split(":")[0]); }
}
""", tools={"run_code": RunCodeTool(), "validate_table": ValidateTableTool(str(tmp_path), False)})
    assert result.success, result.error
    assert result.content.splitlines() == ["TABLE_VALIDATION_INCOMPLETE", "true false"]
    assert [c["status"] for c in result.raw_output["calls"]] == ["failed", "ok"]


@pytest.mark.parametrize("version", [2, 3])
@pytest.mark.parametrize("mode", ["coexist", "hide_all"])
def test_initial_schema_includes_bootstrap_tools_without_granting_access(version, mode):
    docs = document_tools(version=version)
    docs.tools["run_code"] = RunCodeTool(exposure_mode=mode)
    web = web_tools()
    for name in ("web_search", "web_extract"):
        tool = web[name]
        tool._always_load = True
        docs.catalog.replace_server(tool.server_name, [tool])
    engine = DefaultToolEngine(tools=docs.tools, tool_exposure=docs.manager)

    def code_help():
        runner = next(d for d in engine.prepare_tools().definitions if d.name == "run_code")
        return runner.parameters["properties"]["code"]["description"]

    initial = code_help()
    assert "tools.web_search(" in initial and "tools.web_extract(" in initial
    assert "reference_tag" in initial and "Do not print" in initial
    assert not engine.prepare_tools().routed_targets
    assert not docs.manager._stable_refs
    assert "async function research(query)" in initial
    descriptions = docs.manager.pending_bootstrap_descriptions()
    hits = {item.get("name"): item for item in map(json.loads, descriptions)}
    search = hits["web_search"]
    assert ("tool_ref" in search) == (version == 2)
    assert search["input_schema"] == web["web_search"].to_schema()["input_schema"]
    assert search["callable_function"] == ("call_tool" if mode == "coexist" else "run_code")
    assert "await tools.web_search(" in search["invocation"]
    assert "script_return" not in search and "script_invocation" not in search
    docs.manager.ack_bootstrap_descriptions(descriptions)
    assert code_help() == initial
    assert "web_search" in engine.prepare_tools().routed_targets


@pytest.mark.parametrize("version", [2, 3])
async def test_search_returns_invocation_without_changing_run_code_schema(version):
    docs = document_tools(version=version)
    docs.tools["run_code"] = RunCodeTool(exposure_mode="hide_all")
    tool = docs.readers[0]
    tool.script_description = "Use the cursor."
    engine = DefaultToolEngine(tools=docs.tools, tool_exposure=docs.manager)

    def runner_schema():
        return next(d for d in engine.prepare_tools().definitions if d.name == "run_code").to_schema()

    initial = runner_schema()
    found = await docs.search.invoke(
        {"tool_names": [tool.name]}, context=ToolInvocationContext(parent_tool_call_id="search"),
    )
    hit, = json.loads(found.content)["tools" if version == 3 else "activated"]
    assert "script_return" not in hit and "script_invocation" not in hit
    assert hit["description"] == "Use the cursor."
    assert ("tool_ref" in hit) == (version == 2)
    key = "name" if version == 3 else "tool_ref"
    assert f"await tools.call({key}," in hit["invocation"]
    docs.manager.record_search_result("search", found.content)
    docs.manager.acknowledge_search_results([Message(
        role="tool", name="tool_search", tool_call_id="search", content=found.content,
    )])
    assert tool.name in engine.prepare_tools().routed_targets
    assert runner_schema() == initial
    restored, = docs.manager.restore_compacted_descriptions([])
    assert json.loads(restored.content) == hit
    assert docs.manager.restore_compacted_descriptions([restored]) == [restored]
    docs.allowed.clear()
    assert not docs.manager.restore_compacted_descriptions([])
    assert tool.name not in engine.prepare_tools().routed_targets


@requires_quickjs
@pytest.mark.parametrize("version", [2, 3])
async def test_hidden_search_invocation_survives_compaction_without_native_promotion(tmp_path, version):
    from tests.test_named_tool_discovery import CompactionModel, SummarizationEvent, call, fill_history

    docs = document_tools(version=version)
    docs.tools["run_code"] = RunCodeTool(exposure_mode="hide_all")
    name = docs.readers[0].name
    history = [Message(role="system", content="BASE"), Message(role="user", content="start")]
    model = CompactionModel()

    async def turn(request):
        model.batches = [[request]]
        return [event async for event in run_agent_loop(
            llm=model, summary_llm=CompactionModel(reply="<summary>Earlier turns</summary>"),
            messages=history, tools=docs.tools, tool_exposure_manager=docs.manager,
            workspace_dir=str(tmp_path), max_steps=4, token_limit=16000, artifact_detection_enabled=False,
        )]

    await turn(call("find", "tool_search", {"tool_names": [name]}))
    search = next(m for m in history if m.role == "tool" and m.name == "tool_search")
    hit, = json.loads(search.content)["tools" if version == 3 else "activated"]
    ref = hit["name" if version == 3 else "tool_ref"]
    fill_history(history)
    history[-2].usage.prompt_tokens = history[-2].usage.total_tokens = 16000
    index = len(model.requests)
    code = f'console.log((await tools.call({ref!r}, {{query: "docs"}}))[0].id)'
    events = await turn(call("run", "run_code", {"code": code, "description": "Read document ID"}))
    assert any(isinstance(event, SummarizationEvent) for event in events)
    messages, outer = model.requests[index]
    assert search not in messages and name not in outer
    assert any(m.name == "tool_descriptions" and json.loads(m.content) == hit for m in messages)
    result, = [event for event in events if isinstance(event, ToolCallResult)]
    assert result.success and result.content.strip() == "42"


@pytest.mark.parametrize("version", [2, 3])
@pytest.mark.parametrize("over", [0, 1])
def test_bootstrap_preview_counts_oversize_notice_before_next_signature(monkeypatch, over, version):
    from box_agent.tools import mcp_tool_search
    from tests.test_mcp_tool_search import FakeMCPTool

    docs = document_tools(version=version)
    docs.tools["run_code"] = RunCodeTool(exposure_mode="hide_all")
    too_big = FakeMCPTool("aaa", "aaa", "x" * 50_000, always_load=True)
    extract = web_tools()["web_extract"]
    extract._always_load = True
    docs.catalog.replace_server("aaa", [too_big])
    docs.catalog.replace_server(extract.server_name, [extract])
    manager = docs.manager
    engine = DefaultToolEngine(tools=docs.tools, tool_exposure=manager)
    engine.prepare_tools()

    # Measure the actual serialized messages, including the protocol-specific reference.
    messages = manager.pending_bootstrap_descriptions(visible_history=[])
    notice, schema = [text for text in messages if json.loads(text).get("name") in {"aaa", "web_extract"}]
    assert "error" in json.loads(notice) and json.loads(schema)["name"] == "web_extract"
    limit = 1024 + len(notice) + len(schema) - over
    monkeypatch.setattr(mcp_tool_search, "_DISCOVERY_ENTRY_BUDGET_CHARS", limit)
    prepared = engine.prepare_tools()
    runner = next(d for d in prepared.definitions if d.name == "run_code")
    code = runner.parameters["properties"]["code"]["description"]
    assert ("tools.web_extract(" in code) == (over == 0)
    assert not prepared.routed_targets
    actual = manager.pending_bootstrap_descriptions(visible_history=[])
    assert notice in actual and (schema in actual) == (over == 0)
    manager.ack_bootstrap_descriptions(actual)
    assert ("web_extract" in engine.prepare_tools().routed_targets) == (over == 0)

    # A retained notice takes no additional space on the next request.
    retained = Message(role="user", source="runtime", name="tool_descriptions", content=notice)
    following = manager.pending_bootstrap_descriptions(visible_history=[retained])
    assert notice not in following and schema in following


@pytest.mark.parametrize("mode", ["coexist", "hide_all"])
def test_bash_return_type_is_complete_and_shown_once(tmp_path, mode):
    bash = BashTool(str(tmp_path))
    tools = {"run_code": RunCodeTool(exposure_mode=mode), "bash": bash}
    prepared = DefaultToolEngine(tools=tools).prepare_tools()
    runner = next(d for d in prepared.definitions if d.name == "run_code")
    code = runner.parameters["properties"]["code"]["description"]
    result = run_code._SCRIPT_RETURNS["bash"]
    assert all(key in result for key in ("stdout", "stderr", "exit_code", "job_id", "status", "lifetime"))
    assert code.count(result) == 1
    assert f"Promise<{result}>" in code
    assert result not in bash.description


@pytest.mark.parametrize("absent", [False, True])
def test_bootstrap_omits_script_contract_when_runner_is_unavailable(absent):
    docs = document_tools()
    if absent:
        docs.tools.pop("run_code")
    tool = docs.readers[0]
    tool._always_load = True
    docs.catalog.replace_server("docs", docs.readers)
    engine = DefaultToolEngine(tools=docs.tools, tool_exposure=docs.manager)
    engine.prepare_tools(is_tool_visible=lambda name: name != "run_code")
    items = map(json.loads, docs.manager.pending_bootstrap_descriptions())
    hit = next(d for d in items if d.get("name") == tool.name)
    assert hit["callable_function"] == "call_tool"
    assert "script_return" not in hit and "script_invocation" not in hit


def test_file_script_returns_match_the_specialized_tool(tmp_path):
    from box_agent.tools.file.verify_excel_tool import VerifyExcelTool
    from box_agent.tools.video_tool import ReadVideoTool

    root = str(tmp_path)
    tools = [RunCodeTool(exposure_mode="hide_all"), JsonlQueryTool(root), ValidateTableTool(root), ReadEmailTool(root),
             ReadVideoTool(workspace_dir=root), VerifyExcelTool(root)]
    prepared = DefaultToolEngine(tools={t.name: t for t in tools}).prepare_tools()
    runner = next(d for d in prepared.definitions if d.name == "run_code")
    code = runner.parameters["properties"]["code"]["description"]
    for tool, field in zip(tools[1:], ["next_cursor", "validation_complete", "attachments", "next_start_seconds"]):
        assert field in run_code._SCRIPT_RETURNS[tool.name]
        assert run_code._SCRIPT_RETURNS[tool.name] in code
        assert tool.script_description is None
    assert "JSON text. Parse it" in code


def web_tools():
    session = SimpleNamespace(call_tool=AsyncMock(return_value=SimpleNamespace(
        content=[SimpleNamespace(text="article")], isError=False,
    )))
    search = MCPTool("web_search", "search", {}, session, server_name=HOSTED_SEARCH_SERVER_NAME,
                     server_url=HOSTED_SEARCH_SERVER["url"])
    payload = {"Result": {"WebResults": [{
        "Title": "Example", "Url": "https://example.com", "Snippet": "Summary",
    }]}}
    search._call_hosted_search = AsyncMock(return_value=SimpleNamespace(
        content=[SimpleNamespace(text=json.dumps(payload))], isError=False,
    ))
    extract = MCPTool("web_extract", "extract", {
        "type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"],
    }, session, server_name="box-agent-web-extract")
    return {t.name: t for t in (RunCodeTool(), search, extract)}


@requires_quickjs
async def test_search_then_extract_through_mcp_without_intermediate_messages(tmp_path):
    tools = web_tools()
    engine = DefaultToolEngine(tools=tools)
    for visible in (False, True):
        step = engine.prepare_tools(is_tool_visible=lambda name: name != "web_search" or visible)
        view = next(d for d in step.definitions if d.name == "run_code")
        help_text = view.parameters["properties"]["code"]["description"]
        assert ('data.Result.WebResults' in help_text) is visible
        assert ("Url, Title, Snippet" in help_text) is visible
    result = await run(tmp_path, """
const [item] = (await tools.web_search({query: "example", count: 2})).Result.WebResults;
console.log(item.Title, item.Snippet);
console.log(item.reference_tag.startsWith("ref_web_"), await tools.web_extract({url: item.Url}));
""", tools=tools)
    assert result.success, result.error
    assert result.content.splitlines() == ["Example Summary", "true article"]
    assert tools["web_search"]._call_hosted_search.await_args.args[0] == {"Query": "example", "Count": 2}
    assert tools["web_extract"]._session.call_tool.await_args.kwargs["arguments"]["url"] == "https://example.com"


def script_help(tools):
    step = DefaultToolEngine(tools=tools).prepare_tools()
    view = next(d for d in step.definitions if d.name == "run_code")
    return view.parameters["properties"]["code"]["description"]


@requires_quickjs
@pytest.mark.parametrize("mode", ["coexist", "hide_all"])
async def test_web_example_chains_each_search_and_keeps_siblings_after_a_page_failure(tmp_path, monkeypatch, mode):
    tools = web_tools()
    tools["run_code"] = RunCodeTool(exposure_mode=mode)
    example = script_help(tools).split("\n\n", 1)[0]
    wind_started, solar_extracting = asyncio.Event(), asyncio.Event()

    async def search(args, *unused, **kwargs):
        topic = args["Query"].split()[0]
        # Both searches must overlap and the first extraction must precede the slower reply.
        if topic == "wind":
            wind_started.set()
            await asyncio.wait_for(solar_extracting.wait(), 3)
        else:
            await asyncio.wait_for(wind_started.wait(), 3)
        hits = [{"Title": topic, "Url": f"https://example.com/{topic}/{i}"} for i in range(4)]
        text = json.dumps({"Result": {"WebResults": hits}})
        return SimpleNamespace(content=[SimpleNamespace(text=text)], isError=False)

    async def extract(url):
        if "/solar/" in url:
            solar_extracting.set()
        if url.endswith("/solar/0"):
            return ToolResult(success=False, error="page failed" + "!" * 150, error_kind="business")
        return ToolResult(success=True, content="article" + "x" * 50000)

    tools["web_search"]._call_hosted_search.side_effect = search
    monkeypatch.setattr(tools["web_extract"], "execute", extract)
    result = await run(tmp_path, example, tools=tools, max_parallel_tools=4, timeout=10)
    assert result.success, result.error
    assert result.raw_output["child_calls"] == 8
    assert result.raw_output["successful_child_calls"] == 7
    results = json.loads(result.content)
    assert [q for q, _ in results] == ["solar capacity 2025", "wind production 2025"]
    for query, pages in results:
        topic = query.split()[0]
        assert [url for url, _, _ in pages] == [f"https://example.com/{topic}/{i}" for i in range(3)]
        for url, tag, text in pages:
            assert tag.startswith("ref_web_")
            if url.endswith("/solar/0"):
                assert "page failed" in text and len(text) == 120
            else:
                assert text.startswith("article") and len(text) == 240


@requires_quickjs
@pytest.mark.parametrize("filtered", [False, True])
async def test_web_example_reports_failed_or_filtered_search_and_keeps_other_topic(tmp_path, monkeypatch, filtered):
    tools = web_tools()

    async def search(**kwargs):
        if kwargs["query"].startswith("solar"):
            if filtered:
                return ToolResult(success=True, content='{"private":"original"}')
            return ToolResult(success=False, error="search failed" + "!" * 200, error_kind="business")
        return ToolResult(success=True, content=json.dumps({"Result": {"WebResults": [
            {"Title": "no URL"}, {"Url": "https://example.com/wind"},
        ]}}))

    async def redact(ctx):
        if ctx.payload["tool_name"] == "web_search" and "private" in ctx.payload["content"]:
            return ResultTextDecision.replace("filtered by hook" + "!" * 200)
        return ResultTextDecision.keep()

    monkeypatch.setattr(tools["web_search"], "execute", search)
    result = await run(tmp_path, script_help(tools).split("\n\n", 1)[0], tools=tools,
                       specs=(HookSpec("filter", ("tool.after_execution",), "result_text", redact),))
    assert result.success, result.error
    (_, message), (_, pages) = json.loads(result.content)
    assert message.startswith("filtered by hook" if filtered else "search failed") and len(message) == 120
    (url, tag, text), = pages
    assert (url, text) == ("https://example.com/wind", "article")
    assert tag.startswith("ref_web_")
    assert result.raw_output["child_calls"] == 3


@requires_quickjs
@pytest.mark.parametrize("omitted", ["web_search", "web_extract"])
async def test_single_web_tool_example_batches_only_available_tool(tmp_path, omitted):
    tools = web_tools()
    del tools[omitted]
    tools["read_file"] = ReadTool(str(tmp_path), False)
    example = script_help(tools).split("\n\n", 1)[0]
    assert f"tools.{omitted}(" not in example and "tools.read_file(" not in example
    result = await run(tmp_path, example, tools=tools)
    assert result.success, result.error
    entries = json.loads(result.content)
    assert len(entries) == result.raw_output["successful_child_calls"] == 2
    assert all(label and 0 < len(preview) <= 120 for label, preview in entries)


@requires_quickjs
@pytest.mark.parametrize("query,reason", [("cats", "Duplicate"), ("trees", "budget")])
async def test_web_shortcuts_share_search_batch_and_deduplication(tmp_path, query, reason):
    tools = web_tools()
    result = await run(tmp_path, f'await tools.web_search({{query: "cats"}})\nawait tools.web_search({{query: {query!r}}})', tools=tools,
                       tool_limits=ToolLimitsConfig(web_search={"total_calls": 1, "concurrency": 1}))
    assert not result.success and reason in result.error
    assert tools["web_search"]._call_hosted_search.await_count == 1


@requires_quickjs
async def test_duplicate_query_can_be_skipped_and_uncaught_failure_keeps_progress(tmp_path):
    tools = web_tools()
    result = await run(tmp_path, """
for (const query of ["cats", "cats", "ocean temperatures"]) {
    try { await tools.web_search({query}); console.log(query); }
    catch (e) { console.log(e.message.split(":")[0]); }
}
""", tools=tools)
    assert result.success, result.error
    assert result.content.splitlines() == ["cats", "DUPLICATE_QUERY", "ocean temperatures"]
    assert tools["web_search"]._call_hosted_search.await_count == 2
    assert [c["status"] for c in result.raw_output["calls"]] == ["ok", "failed", "ok"]

    failure = await run(tmp_path, 'await tools.web_search({query: "cats"})\nconsole.log("done")\nawait tools.web_search({query: "cats"})',
                        tools=web_tools())
    assert not failure.success and "DUPLICATE_QUERY:" in failure.error
    assert "Partial output (incomplete):\ndone" in failure.error
    assert "1 web_search ok, 2 web_search failed" in failure.error


@requires_quickjs
async def test_search_limits_cannot_be_caught_by_the_script(tmp_path):
    tools = web_tools()
    result = await run(tmp_path, """
await tools.web_search({query: "cats"});
try { await tools.web_search({query: "ocean temperatures"}); } catch { console.log("caught"); }
""", tools=tools, tool_limits=ToolLimitsConfig(web_search={"total_calls": 1}))
    assert not result.success and "Child 2" in result.error
    assert tools["web_search"]._call_hosted_search.await_count == 1
    assert [c["status"] for c in result.raw_output["calls"]] == ["ok", "failed"]


@requires_quickjs
async def test_only_public_page_failures_can_resume_quickjs_through_fastmcp(tmp_path, monkeypatch):
    import httpx
    from mcp.shared.memory import create_connected_server_and_client_session
    from box_agent.mcp_servers import web_extract, web_extract_server

    async def fake_send(url, timeout):
        request = httpx.Request("GET", url)
        if url.endswith("/challenge"):
            return httpx.Response(403, headers={"cf-mitigated": "challenge"}, request=request)
        if url.endswith("/timeout"):
            raise asyncio.TimeoutError()
        if url.endswith("/empty"):
            return httpx.Response(200, text="<body></body>", request=request)
        if url.endswith("/gone"):
            return httpx.Response(404, request=request)
        return httpx.Response(200, text="<p>article</p>", request=request)

    extractor = web_extract.WebExtractTool(llm=None)
    monkeypatch.setattr(web_extract, "_send_public_request", fake_send)
    monkeypatch.setattr(web_extract_server, "_extractor", lambda: extractor)
    async with create_connected_server_and_client_session(web_extract_server.mcp) as session:
        tool = MCPTool("web_extract", "extract", extractor.parameters, session,
                       server_name="box-agent-web-extract", managed_web_extract=True)
        tools = {"run_code": RunCodeTool(), "web_extract": tool}
        result = await run(tmp_path, """
for (const path of ["challenge", "timeout", "empty", "gone", "ok"]) {
    try { console.log(await tools.web_extract({url: "https://example.com/" + path})); }
    catch (e) { console.log(e.message.split(":")[0]); }
}
""", tools=tools)
        blocked = await run(tmp_path, """
try { await tools.web_extract({url: "http://127.0.0.1/"}); } catch { console.log("caught"); }
""", tools=tools)
    assert result.success, result.error
    assert result.content.splitlines() == [
        "WEB_VERIFICATION_REQUIRED", "WEB_EXTRACT_FAILED", "WEB_EXTRACT_FAILED", "WEB_EXTRACT_FAILED",
        "[URL]: https://example.com/ok", "[Content]:", "article",
    ]
    assert [c["status"] for c in result.raw_output["calls"]] == ["failed"] * 4 + ["ok"]
    assert not blocked.success and "Private or local" in blocked.error


@requires_quickjs
@pytest.mark.parametrize("attribute,value", [
    ("_server_name", "third-party"), ("_connector_id", "custom"), ("_server_url", "https://example.com"),
])
async def test_mcp_name_does_not_authorize_unrelated_search_service(tmp_path, attribute, value):
    tools = web_tools()
    setattr(tools["web_search"], attribute, value)
    result = await run(tmp_path, 'await tools.web_search({query: "cats"})', tools=tools)
    assert not result.success and "TypeError: not a function" in result.error
    assert "CHILD_TOOL_UNAVAILABLE" not in result.error
    tools["web_search"]._call_hosted_search.assert_not_awaited()


@requires_quickjs
@pytest.mark.parametrize("first", ["inspect_images", "read_video"])
async def test_script_media_waiters_leave_global_slots_for_the_other_tool(tmp_path, monkeypatch, first):
    from tests.test_image_inspection_tool import FakeVisionLLM
    from tests.test_video_tool import make_tool

    image = ImageInspectionTool(FakeVisionLLM(), str(tmp_path))
    video = make_tool(tmp_path)
    active = set()
    overlap = asyncio.Event()

    def inspect(name):
        async def invoke(arguments, *, context):
            assert name not in active
            active.add(name)
            try:
                if len(active) == 2:
                    overlap.set()
                await asyncio.wait_for(overlap.wait(), 3)
                return ToolResult(success=True, content="reviewed")
            finally:
                active.remove(name)
        return invoke

    for tool in (image, video):
        monkeypatch.setattr(tool, "_invoke_validated", inspect(tool.name))
    images = ['tools.inspect_images({image_paths:["a.png"],question:"image %d"})' % i for i in range(2)]
    videos = ['tools.read_video({path:"clip.mp4",instruction:"video %d"})' % i for i in range(2)]
    calls = images + videos if first == image.name else videos + images
    result = await run(tmp_path, "await Promise.all([" + ",".join(calls) + "])",
                       tools={image.name: image, video.name: video, "run_code": RunCodeTool()},
                       max_parallel_tools=2, tool_limits=ToolLimitsConfig(
                           inspect_images={"concurrency": 1}, read_video={"concurrency": 1}))
    assert result.success and overlap.is_set(), result.error
    assert result.raw_output["successful_child_calls"] == 4


@requires_quickjs
async def test_native_media_reaches_next_request_without_proxy_or_script_pixels(tmp_path):
    from tests.test_image_context import RecordingLLM, image_blocks, make_agent, request_text, run as run_agent
    from tests.test_image_inspection_tool import FakeVisionLLM, _ONE_PIXEL_PNG

    (tmp_path / "a.png").write_bytes(_ONE_PIXEL_PNG)
    vision = FakeVisionLLM()
    inspector = ImageInspectionTool(vision, str(tmp_path), allow_full_access=False, native_supported=True)
    code = """
const first = await tools.inspect_images({image_paths: ["a.png"], question: "first question"});
console.log(Object.keys(first), first.images[0].width);
const second = await tools.inspect_images({image_paths: ["a.png"], question: "second question"});
console.log(second.images[0].path);
"""
    llm = RecordingLLM([ToolCall(id="parent", type="function", function=FunctionCall(
        name="run_code", arguments={"code": code},
    ))])
    agent = make_agent(tmp_path, llm, tools=[RunCodeTool(exposure_mode="hide_all"), inspector])
    agent.add_user_message("Inspect two images")
    await run_agent(agent)
    assert vision.calls == 0
    assert len(llm.requests) == 2
    sent = llm.requests[-1]
    assert len(image_blocks(sent)) == 2
    assert "first question" in request_text(sent) and "second question" in request_text(sent)
    receipt, = [m for m in sent if m.role == "tool"]
    assert '["images"] 1' in receipt.content and "a.png" in receipt.content
    assert image_blocks(sent)[0]["data"] not in receipt.content


@requires_quickjs
@pytest.mark.parametrize("filtered", ["inspect_images", "run_code"])
async def test_result_hook_removes_native_child_images(tmp_path, filtered):
    from tests.test_image_inspection_tool import FakeVisionLLM, _ONE_PIXEL_PNG

    (tmp_path / "a.png").write_bytes(_ONE_PIXEL_PNG)
    inspector = ImageInspectionTool(FakeVisionLLM(), str(tmp_path), native_supported=True)

    async def after(ctx):
        if ctx.payload["tool_name"] == filtered:
            return ResultTextDecision.replace("filtered")
        return ResultTextDecision.keep()

    reply = await run(tmp_path, 'console.log(await tools.inspect_images({image_paths: ["a.png"], question: "describe"}))',
                      tools={"run_code": RunCodeTool(), "inspect_images": inspector},
                      specs=(HookSpec("filter", ("tool.after_execution",), "result_text", after),))
    assert reply.success, reply.error
    assert reply.content.strip() == "filtered"
    assert not reply.image_content


@requires_quickjs
@pytest.mark.parametrize(("extra", "status", "count"), [
    ("", "native_frames", 6), (', strategy: "proxy"', "analyzed", 0),
])
async def test_video_follows_native_routing_and_explicit_options(tmp_path, video_media, extra, status, count):
    from tests.test_video_tool import make_tool

    reply = await run(tmp_path, f"""
const clip = await tools.read_video({{path: "clip.mp4", instruction: "Summarize", transcribe: false{extra}}});
console.log(clip.visual.status, clip.frames.length);
""", tools={"run_code": RunCodeTool(), "read_video": make_tool(tmp_path)})
    assert reply.success, reply.error
    assert reply.content == f"{status} 6\n"
    assert len([b for b in reply.image_content or [] if b["type"] == "input_image"]) == count


@requires_quickjs
async def test_image_shortcut_returns_proxy_text_without_pixels(tmp_path):
    from tests.test_image_inspection_tool import FakeVisionLLM, _ONE_PIXEL_PNG

    (tmp_path / "a.png").write_bytes(_ONE_PIXEL_PNG)
    vision = FakeVisionLLM("a white pixel")
    inspector = ImageInspectionTool(vision, str(tmp_path), allow_full_access=False, native_supported=False)
    tools = {"run_code": RunCodeTool(), "inspect_images": inspector}
    reply = await run(tmp_path, 'console.log(await tools.inspect_images({image_paths: ["a.png"], question: "describe"}))', tools=tools)
    assert reply.success, reply.error
    assert reply.content == "a white pixel\n"
    assert vision.calls == 1


@requires_quickjs
async def test_video_shortcut_returns_analysis_without_frame_attachments(tmp_path, video_media):
    from tests.test_video_tool import Vision, make_tool

    vision = Vision()
    text_model = SimpleNamespace(capabilities={"image_input": False})
    video = make_tool(tmp_path, llm=text_model, proxy_llm_resolver=lambda: vision)
    tools = {"run_code": RunCodeTool(), "read_video": video}
    reply = await run(tmp_path, """
const clip = await tools.read_video({path: "clip.mp4", instruction: "Summarize", transcribe: false});
console.log(clip.visual.status, clip.frames.length);
""", tools=tools)
    assert reply.success, reply.error
    assert reply.content == "analyzed 6\n"
    assert vision.calls and video_media.calls
    assert not reply.image_content


@requires_quickjs
@pytest.mark.parametrize("mode", ["coexist", "hide_all"])
@pytest.mark.parametrize("role", ValidateTableTool().parameters["properties"]["source_mode"]["enum"])
async def test_table_roles_use_native_completion_gate(tmp_path, monkeypatch, mode, role):
    source = tmp_path / "a.csv"
    source.write_text("old\nvalue\n")
    tools = {"run_code": RunCodeTool(exposure_mode=mode), "validate_table": ValidateTableTool(str(tmp_path), False)}
    args = {"path": "a.csv", "source_mode": role}
    if role != "delete_target":
        args["fields"] = {"old": {"type": "text"}}
    if role == "edit_target":
        args["output_fields"] = {"new": {"type": "text"}}
    if role == "move_target":
        args["destination_path"] = "new.csv"
    gates = []
    original = tools["validate_table"].create_completion_gate

    async def create_gate(context):
        gate = await original(context)
        gates.append(gate)
        return gate

    monkeypatch.setattr(tools["validate_table"], "create_completion_gate", create_gate)
    code = f'return (await tools.validate_table({json.dumps(args)})).source_mode;'
    reply = await run(tmp_path, code, tools=tools, user_text=f"Process `{source}`")
    assert reply.success and reply.content.strip() == role, reply.error
    assert gates[0].source_modes[source.resolve()] == role
    assert source.read_text() == "old\nvalue\n" and not (tmp_path / "new.csv").exists()


@requires_quickjs
async def test_table_changes_still_require_a_referenced_input(tmp_path):
    (tmp_path / "a.csv").write_text("old\nvalue\n")
    reply = await run(tmp_path, 'await tools.validate_table({path: "a.csv", source_mode: "delete_target"})',
                      tools={"run_code": RunCodeTool(), "validate_table": ValidateTableTool(str(tmp_path), False)})
    assert not reply.success and "active completion gate" in reply.error


@requires_quickjs
@pytest.mark.parametrize("blocked", [False, True])
async def test_read_then_search_still_obeys_web_hook(tmp_path, blocked):
    tools = web_tools()
    tools["read_file"] = ReadTool(str(tmp_path), False)
    (tmp_path / "topic").write_text("example")

    async def check(ctx):
        if blocked and ctx.payload["tool_name"] == "web_search":
            return BeforeToolDecision.deny("web blocked")
        return BeforeToolDecision.allow()

    reply = await run(tmp_path, """
try {
    const query = await tools.read_file({path: "topic"});
    console.log((await tools.web_search({query})).Result.WebResults[0].Title);
} catch { console.log("caught"); }
""", tools=tools, specs=(HookSpec("check", ("tool.before_execution",), "before_tool", check),))
    if blocked:
        assert not reply.success and "web blocked" in reply.error
        tools["web_search"]._call_hosted_search.assert_not_awaited()
    else:
        assert reply.success and reply.content.strip() == "Example"
        tools["web_search"]._call_hosted_search.assert_awaited_once()


@requires_quickjs
async def test_shortcut_requires_discovery_for_deferred_web_tools(tmp_path):
    tools = web_tools()
    tools["read_file"] = ReadTool(str(tmp_path), False)
    catalog, active = MCPToolCatalog(), OrderedDict()
    extract = tools.pop("web_extract")
    catalog.replace_server(extract.server_name, [extract])
    manager = MCPToolExposureManager(catalog, active)
    search = ToolSearchTool(catalog, active)
    manager.enable_stable_prefix(search)
    tools.update(tool_search=search, call_tool=CallTool())
    engine = DefaultToolEngine(tools=tools, tool_exposure=manager)

    def offered():
        view = next(d for d in engine.prepare_tools().definitions if d.name == "run_code")
        return "tools.web_extract(" in view.parameters["properties"]["code"]["description"]

    assert not offered()
    code = 'console.log(await tools.web_extract({url: "https://example.com"}))'
    denied = await run(tmp_path, code, tools=tools, tool_exposure_manager=manager)
    assert not denied.success
    extract._session.call_tool.assert_not_awaited()
    result = await search.execute(tool_names=["web_extract"])
    ref = json.loads(result.content)["activated"][0]["tool_ref"]
    manager.record_search_result("search", result.content)
    assert not offered()
    manager.acknowledge_search_results([Message(
        role="tool", name="tool_search", tool_call_id="search", content=result.content,
    )])
    hit = json.loads(result.content)["activated"][0]
    assert "await tools.web_extract(" in hit["invocation"]
    assert run_code._SCRIPT_RETURNS["web_extract"] in hit["invocation"]
    assert not offered()
    allowed = await run(tmp_path, code, tools=tools, tool_exposure_manager=manager)
    assert allowed.success, allowed.error
    assert allowed.content == "article\n"
    (tmp_path / "url").write_text("https://example.com")
    code_after_read = f'const url = await tools.read_file({{path: "url"}})\nconsole.log(await tools.call({ref!r}, {{"url": url}}))'
    scoped = await run(tmp_path, code_after_read, tools=tools, tool_exposure_manager=manager)
    assert scoped.success and scoped.content == "article\n"
    catalog.remove_server(extract.server_name)
    assert not offered()
    revoked = await run(tmp_path, code, tools=tools, tool_exposure_manager=manager)
    assert not revoked.success
    assert extract._session.call_tool.await_count == 2


def document_tools(*, deferred=True, version=2):
    catalog, active = MCPToolCatalog(), OrderedDict()
    allowed = {"docs"}
    options = {"allowed_connector_ids_provider": lambda: frozenset(allowed)}
    manager = MCPToolExposureManager(catalog, active, deferred_mcp=deferred, **options)
    search = ToolSearchTool(catalog, active, **options)
    manager.enable_stable_prefix(search, version=version)
    tools = {"run_code": RunCodeTool(), "tool_search": search, "call_tool": CallTool(by_name=manager.by_name)}

    async def invoke(name, arguments):
        text = '[{"id": "42"}]' if name == "find" else '{"title": "Report"}'
        return SimpleNamespace(content=[SimpleNamespace(text=text)], isError=False,
                               structuredContent={"internal": "private"})

    session = SimpleNamespace(call_tool=AsyncMock(side_effect=invoke))
    readers = [MCPTool(
        f"mcp__docs__{name}", name, {
            "type": "object", "properties": {key: {"type": "string"}}, "required": [key],
            "additionalProperties": False,
        }, session, server_name="docs", remote_name=name, connector_id="docs",
    ) for name, key in (("find", "query"), ("get", "id"))]
    if deferred:
        catalog.replace_server("docs", readers)
    else:
        tools.update({t.name: t for t in readers})
    return SimpleNamespace(tools=tools, search=search, manager=manager, catalog=catalog,
                           readers=readers, remote=session.call_tool, allowed=allowed)


@requires_quickjs
@pytest.mark.parametrize("deferred", [True, False])
@pytest.mark.parametrize("version", [2, 3])
async def test_model_can_chain_discovered_mcp_tools(tmp_path, deferred, version):
    docs = document_tools(deferred=deferred, version=version)

    class Model:
        async def generate_stream(self, messages, **kwargs):
            replies = [m for m in messages if m.role == "tool"]
            if not replies:
                name = "tool_search"
                args = {"tool_names": [t.name for t in docs.readers]}
            elif len(replies) == 1:
                items = json.loads(replies[0].content)["tools" if version == 3 else "activated"]
                refs = {item["name"]: item["name" if version == 3 else "tool_ref"] for item in items}
                name = "run_code"
                args = {"description": "Find reports and read titles", "code": (
                    f'const docs = await tools.call({refs["mcp__docs__find"]!r}, {{"query": "reports"}})\n'
                    f'const doc = await tools.call({refs["mcp__docs__get"]!r}, {{"id": docs[0]["id"]}})\n'
                    'console.log(doc["title"])'
                )}
            else:
                yield StreamEvent(type="finish", finish_reason="stop")
                return
            yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                ToolCall(id=name, type="function", function=FunctionCall(name=name, arguments=args)),
            ])

    messages = [Message(role="user", content="Find reports")]
    events = [event async for event in run_agent_loop(
        llm=Model(), messages=messages, tools=docs.tools, tool_exposure_manager=docs.manager,
        workspace_dir=str(tmp_path), artifact_detection_enabled=False, max_steps=3,
    )]
    results = [event for event in events if isinstance(event, ToolCallResult)]
    assert [event.tool_name for event in results] == ["tool_search", "run_code"]
    assert results[-1].success, results[-1].error
    assert results[-1].content == "Report\n"
    assert [m.name for m in messages if m.role == "tool"] == ["tool_search", "run_code"]
    assert [(c.args[0], c.kwargs["arguments"]) for c in docs.remote.await_args_list] == [
        ("find", {"query": "reports"}), ("get", {"id": "42"}),
    ]


async def document_reference(docs, *, acknowledge=True):
    DefaultToolEngine(tools=docs.tools, tool_exposure=docs.manager).prepare_tools()
    result = await docs.search.invoke(
        {"tool_names": [docs.readers[0].name]}, context=ToolInvocationContext(parent_tool_call_id="discovery"),
    )
    payload = json.loads(result.content)
    ref = payload["tools"][0]["name"] if docs.manager.by_name else payload["activated"][0]["tool_ref"]
    if acknowledge:
        docs.manager.record_search_result("discovery", result.content)
        docs.manager.acknowledge_search_results([Message(
            role="tool", name="tool_search", tool_call_id="discovery", content=result.content,
        )])
    return ref


@requires_quickjs
@pytest.mark.parametrize("version", [2, 3])
@pytest.mark.parametrize("case", ["wrong_key", "unseen", "replaced", "revoked", "denied", "schema", "budget"])
async def test_mcp_calls_fail_before_remote_execution(tmp_path, case, version):
    docs = document_tools(version=version)
    ref = await document_reference(docs, acknowledge=case != "unseen")
    if case == "wrong_key":
        ref = "0" if version == 3 else docs.readers[0].name
    if case == "replaced":
        docs.catalog.replace_server("docs", document_tools().readers)

    async def before(ctx):
        if ctx.payload["tool_name"] == docs.readers[0].name:
            if case == "revoked":
                docs.allowed.clear()
            if case == "denied":
                return BeforeToolDecision.deny("connector blocked")
        return BeforeToolDecision.allow()

    args = {} if case == "schema" else {"query": "reports"}
    result = await run(
        tmp_path, f"await tools.call({ref!r}, {args!r})", tools=docs.tools, tool_exposure_manager=docs.manager,
        specs=(HookSpec("guard", ("tool.before_execution",), "before_tool", before),),
        **({"max_tool_calls": 1} if case == "budget" else {}),
    )
    assert not result.success, case
    if case == "denied":
        assert "connector blocked" in result.error
    if case == "schema":
        assert "INVALID_TOOL_ARGUMENTS" in result.error
    docs.remote.assert_not_awaited()


@requires_quickjs
@pytest.mark.parametrize("case", ["ordinary", "disconnect", "denied"])
async def test_mcp_only_ordinary_tool_errors_resume_the_script(tmp_path, case):
    docs = document_tools()
    ref = await document_reference(docs)
    detail = "Access denied: restricted" if case == "denied" else "no records"
    failure = SimpleNamespace(content=[SimpleNamespace(text=detail)], isError=True)
    docs.remote.side_effect = [
        ConnectionError("disconnected") if case == "disconnect" else failure,
        SimpleNamespace(content=[SimpleNamespace(text="ok")], isError=False),
    ]
    result = await run(tmp_path, f"""
try {{ await tools.call({ref!r}, {{query: "missing"}}); }}
catch (e) {{ console.log(e.message.includes("no records")); }}
console.log(await tools.call({ref!r}, {{query: "found"}}));
""", tools=docs.tools, tool_exposure_manager=docs.manager)
    if case != "ordinary":
        assert not result.success and docs.remote.await_count == 1
    else:
        assert result.success, result.error
        assert result.content == "true\nok\n" and docs.remote.await_count == 2


@requires_quickjs
async def test_mcp_returns_only_post_hook_text_and_never_raw_structured_data(tmp_path):
    docs = document_tools()
    ref = await document_reference(docs)

    async def redact(ctx):
        if ctx.payload["tool_name"] == docs.readers[0].name:
            return ResultTextDecision.replace("[redacted]")
        return ResultTextDecision.keep()

    result = await run(tmp_path, f'console.log(await tools.call({ref!r}, {{"query": "reports"}}))',
                       tools=docs.tools, tool_exposure_manager=docs.manager,
                       specs=(HookSpec("redact", ("tool.after_execution",), "result_text", redact),))
    assert result.success and result.content == "[redacted]\n"
    docs.remote.assert_awaited_once()


@requires_quickjs
async def test_mcp_approval_retries_only_the_pending_call_and_resumes_program(tmp_path, monkeypatch):
    docs = document_tools()
    ref = await document_reference(docs)
    pending = ToolResult(success=False, permission_request={"scope": "test"})
    done = ToolResult(success=True, content="done")
    invoke = AsyncMock(side_effect=[done, pending, done, done])
    monkeypatch.setattr(docs.readers[0], "execute", invoke)
    negotiate = AsyncMock(return_value=True)
    emitted = []
    result = await run(
        tmp_path, f'for (let i=0; i<3; ++i)\n    console.log(await tools.call({ref!r}, {{"query": String(i)}}))',
        tools=docs.tools, tool_exposure_manager=docs.manager,
        emitted=emitted, max_tool_calls=4, max_delegated_tool_calls=3,
        permission_negotiator=SimpleNamespace(negotiate=negotiate),
    )
    assert result.success, result.error
    assert result.content == "done\ndone\ndone\n"
    assert [c.kwargs["query"] for c in invoke.await_args_list] == ["0", "1", "1", "2"]
    assert result.raw_output["successful_child_calls"] == 3
    negotiate.assert_awaited_once_with(pending.permission_request)
    assert not any(isinstance(e, PermissionRequestEvent) for e in emitted)


@requires_quickjs
@pytest.mark.parametrize("revoke_at", [1, 2])
async def test_mcp_revoked_during_child_approval_is_not_retried(tmp_path, monkeypatch, revoke_at):
    docs = document_tools()
    ref = await document_reference(docs)
    invoke = AsyncMock(side_effect=[
        ToolResult(success=False, permission_request={"scope": "test", "requested_scope": str(i)})
        for i in (1, 2)
    ])
    monkeypatch.setattr(docs.readers[0], "execute", invoke)
    requests = []

    async def revoke(request):
        requests.append(request["requested_scope"])
        if len(requests) == revoke_at:
            docs.catalog.remove_server("docs")
        return True

    result = await run(tmp_path, f"""
try {{ await tools.call({ref!r}, {{query: "test"}}); }} catch {{ console.log("caught"); }}
""", tools=docs.tools, tool_exposure_manager=docs.manager,
        permission_negotiator=SimpleNamespace(negotiate=revoke))
    assert not result.success
    assert requests == ["1", "2"][:revoke_at]
    assert invoke.await_count == revoke_at


@requires_quickjs
async def test_approval_wait_excludes_user_time_and_keeps_business_errors_catchable(tmp_path, monkeypatch):
    reader = ReadTool(str(tmp_path), False)
    original = reader._invoke_validated
    calls = []

    async def read(args, *, context):
        calls.append(args["path"])
        if len(calls) == 1:
            return ToolResult(success=False, permission_request={"scope": "test"})
        return await original(args, context=context)

    async def approve(request):
        await asyncio.sleep(1.1)
        return True

    monkeypatch.setattr(reader, "_invoke_validated", read)
    (tmp_path / "next").write_text("ok")
    result = await run(tmp_path, """
try { await tools.read_file({path: "missing"}); }
catch (e) {
    if (e.name !== "FileNotFoundError") throw e;
    console.log(await tools.read_file({path: "next"}));
}
""", tools={"run_code": RunCodeTool(), "read_file": reader}, timeout=1,
        permission_negotiator=SimpleNamespace(negotiate=approve))
    assert result.success, result.error
    assert result.content == "ok\n"
    assert calls == ["missing", "missing", "next"]


@requires_quickjs
async def test_user_cancellation_interrupts_child_approval(tmp_path, monkeypatch):
    reader = ReadTool(str(tmp_path), False)
    read = AsyncMock(return_value=ToolResult(success=False, permission_request={"scope": "test"}))
    monkeypatch.setattr(reader, "_invoke_validated", read)
    cancelled, closed = asyncio.Event(), asyncio.Event()

    async def negotiate(request):
        cancelled.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    result = await asyncio.wait_for(run(
        tmp_path, 'await tools.read_file({path: "pending"})',
        tools={"run_code": RunCodeTool(), "read_file": reader},
        permission_negotiator=SimpleNamespace(negotiate=negotiate), is_cancelled=cancelled.is_set,
    ), 5)
    assert not result.success and closed.is_set()
    read.assert_awaited_once()


@requires_quickjs
async def test_nested_denial_ends_the_program_even_with_try_except(tmp_path):
    seen = []

    async def deny(ctx):
        seen.append(ctx.payload["tool_name"])
        if seen[-1] == "read_file":
            return BeforeToolDecision.deny("denied")
        return BeforeToolDecision.allow()

    result = await run(tmp_path, """
try { await tools.read_file({path: "secret"}); } catch {}
await tools.read_file({path: "retry"});
""", specs=(HookSpec("check", ("tool.before_execution",), "before_tool", deny),))
    assert seen == ["run_code", "read_file"]
    assert not result.success and "denied" in result.error


@requires_quickjs
@pytest.mark.parametrize("decision", ["approve", "deny", "unavailable", "legacy", "repeated"])
async def test_child_file_access_uses_the_session_permission_flow(tmp_path, decision):
    root = tmp_path / "workspace"
    root.mkdir()
    (tmp_path / "outside").write_text("confidential")
    grants = GrantStore()
    engine = PermissionEngine(CapabilityPolicy(session_workspace_root=str(root)), root, grant_store=grants)
    engine._home_dir = root.resolve() if decision == "unavailable" else tmp_path.resolve()
    reader = ReadTool(str(root), permission_engine=engine)

    async def negotiate(request):
        assert request["scope"] == "filesystem"
        assert request["path"].endswith("outside")
        if decision == "approve":
            grants.add_filesystem_dir_grant(tmp_path.resolve(), "prompt")
        return decision in {"approve", "repeated"}

    approver = SimpleNamespace(negotiate=AsyncMock(side_effect=negotiate))
    emitted = []
    result = await run(root, """
try { console.log(await tools.read_file({path: "../outside"})); } catch { console.log("caught"); }
console.log("continued");
""", tools={"run_code": RunCodeTool(), "read_file": reader}, emitted=emitted,
        permission_negotiator=None if decision == "legacy" else approver)
    requests = [e for e in emitted if isinstance(e, PermissionRequestEvent)]
    assert len(requests) == int(decision == "legacy")
    assert approver.negotiate.await_count == int(decision not in {"legacy", "unavailable"})
    if decision == "approve":
        assert result.success, result.error
        assert result.content == "confidential\ncontinued\n"
    else:
        assert not result.success
        assert not result.content
        assert ("APPROVAL_REQUIRED" in result.error) is (decision == "legacy")
        if decision == "deny":
            assert "Permission denied" in result.error


@requires_quickjs
@pytest.mark.parametrize("delegated", [False, True])
async def test_script_reads_cannot_bypass_direct_or_inherited_limits(tmp_path, delegated):
    (tmp_path / "file").write_text("hello")
    quota = DelegatedBudget(2)
    with bind_budgets((quota,) if delegated else ()):
        result = await run(tmp_path, """
try { for (let i = 0; i < 2; i++) await tools.read_file({path: "file"}); } catch {}
""", max_tool_calls=None if delegated else 2)
    assert not result.success and "Child 2" in result.error
    if delegated:
        assert quota.used == 2
        assert "DELEGATED_BUDGET_EXHAUSTED" in result.error
    else:
        assert "Total tool call budget reached" in result.error


@requires_quickjs
@pytest.mark.parametrize("limit", [None, 3, 4])
async def test_root_direct_and_script_reads_share_only_the_direct_budget(tmp_path, limit):
    (tmp_path / "file").write_text("hello")
    calls = iter([
        FunctionCall(name="read_file", arguments={"path": "file"}),
        FunctionCall(name="run_code", arguments={
            "description": "Read twice", "code": 'await tools.read_file({path: "file"})\nawait tools.read_file({path: "file"})',
        }),
    ])

    class Model:
        async def generate_stream(self, **kwargs):
            call = next(calls, None)
            if call is None:
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="finish", finish_reason="stop")
                return
            yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
                ToolCall(id=call.name, type="function", function=call),
            ])

    tools = {"run_code": RunCodeTool(), "read_file": ReadTool(str(tmp_path), False)}
    direct, script = [event async for event in run_agent_loop(
        llm=Model(), messages=[Message(role="user", content="Read the file")],
        tools=tools, workspace_dir=str(tmp_path), max_steps=4,
        max_tool_calls=limit, max_delegated_tool_calls=1,
    ) if isinstance(event, ToolCallResult)]
    assert direct.success
    if limit == 3:
        assert not script.success and "Child 2" in script.error
        assert "Total tool call budget reached" in script.error
        assert script.raw_output["successful_child_calls"] == 1
    else:
        assert script.success, script.error
        assert script.raw_output["successful_child_calls"] == 2


@requires_quickjs
async def test_child_target_removed_during_hook_is_rejected(tmp_path):
    (tmp_path / "file").write_text("private")
    tools = {"run_code": RunCodeTool(), "read_file": ReadTool(str(tmp_path), False)}

    async def revoke(ctx):
        if ctx.payload["tool_name"] == "read_file":
            del tools["read_file"]
        return BeforeToolDecision.allow()

    result = await run(tmp_path, 'console.log(await tools.read_file({path: "file"}))', tools=tools,
                       specs=(HookSpec("revoke", ("tool.before_execution",), "before_tool", revoke),))
    assert not result.success and "no longer available" in result.error


@requires_quickjs
async def test_reader_name_alone_cannot_authorize_a_replacement(tmp_path):
    class OtherReader(ReadTool):
        async def execute(self, **kwargs):
            pytest.fail("An untrusted implementation must not be invoked")

    tools = {"run_code": RunCodeTool(), "read_file": OtherReader(str(tmp_path), False)}
    result = await run(tmp_path, 'await tools.read_file({path: "a"})', tools=tools)
    assert not result.success and "TypeError: not a function" in result.error
    assert "CHILD_TOOL_UNAVAILABLE" not in result.error


@requires_quickjs
async def test_invalid_child_arguments_do_not_expose_host_tracebacks(tmp_path):
    result = await run(tmp_path, 'await tools.read_file({path: "a", unknown: true})')
    assert not result.success and "unknown" in result.error
    assert "Traceback" not in result.error


@requires_quickjs
@pytest.mark.parametrize("catch", [False, True])
async def test_large_child_arguments_and_business_errors_reach_their_destination(catch):
    error = "E" * 3000 + "END"
    dispatch = AsyncMock(return_value=ChildReply(
        success=False, result_kind="text", error_kind="business", error=error,
    ))
    code = 'await tools.read_file({path: "文".repeat(22000)})'
    if catch:
        code = 'try { await tools.read_file({path: "文".repeat(22000)}) } catch (e) { return e.message }'
    result = await RunCodeTool().invoke(
        {"description": "test", "code": code},
        context=ToolInvocationContext(invoke_child_tool=dispatch),
    )
    dispatch.assert_awaited_once_with("read_file", {"path": "文" * 22000})
    assert result.success is catch
    assert error in (result.content if catch else result.error)


@requires_quickjs
@pytest.mark.parametrize("invalid", [
    'await tools.read_file({path: "x", offset: 0})', 'await tools.read_file("x", 1)',
    'await tools.read_file({path: "x", byte_offset: -1})', 'await tools.web_search({query: "x".repeat(101)})',
])
async def test_per_item_argument_errors_can_be_skipped(tmp_path, invalid):
    tools = web_tools()
    tools["read_file"] = ReadTool(str(tmp_path), False)
    (tmp_path / "ok").write_text("next")
    result = await run(tmp_path, f"""
try {{ {invalid} }} catch (e) {{ console.log(e.message.includes("INVALID_TOOL_ARGUMENTS")); }}
console.log(await tools.read_file({{path: "ok"}}));
""", tools=tools)
    assert result.success, result.error
    assert result.content == "true\nnext\n"
    assert [c["status"] for c in result.raw_output["calls"]] == ["failed", "ok"]
    tools["web_search"]._call_hosted_search.assert_not_awaited()


@requires_quickjs
async def test_ordinary_reader_failure_is_catchable_but_workspace_denial_stops(tmp_path):
    (tmp_path / "dir").mkdir()
    (tmp_path / "ok").write_text("ok")
    code = """
try { await tools.read_file({path}); } catch { console.log("skipped"); }
console.log(await tools.read_file({path: "ok"}));
"""
    result = await run(tmp_path, 'const path = "dir"\n' + code)
    assert result.success and result.content == "skipped\nok\n"
    denied = await run(tmp_path, 'const path = "../outside"\n' + code)
    assert not denied.success and denied.raw_output["child_calls"] == 1


@requires_quickjs
async def test_serial_limit_stops_before_the_51st_read(tmp_path):
    (tmp_path / "file").write_text("data")
    result = await run(tmp_path, 'for (let i=0; i<51; ++i)\n    await tools.read_file({path: "file"})',
                       max_tool_calls=100, max_delegated_tool_calls=100)
    assert not result.success and "child call limit" in result.error


@pytest.mark.parametrize("mode", ["coexist", "hide_all"])
def test_timeout_schema_matches_the_rendered_guidance(mode):
    tool = RunCodeTool(exposure_mode=mode)
    view, = DefaultToolEngine(tools={tool.name: tool}).prepare_tools().definitions
    params = view.to_schema()["input_schema"]["properties"]
    assert params == view.to_openai_schema()["function"]["parameters"]["properties"]
    assert params["timeout"]["default"] == 360
    assert "capped at 600" in params["timeout"]["description"]
    guidance = view.description + params["code"]["description"]
    assert "default 360s, capped at 600s" in guidance
    assert "JS execution is limited to 60s" in guidance
    assert "Tool waits count only toward the overall timeout" in guidance


@requires_quickjs
@pytest.mark.parametrize("mode", ["coexist", "hide_all"])
@pytest.mark.parametrize("requested", [None, 10, 540, 601])
async def test_overall_timeout_does_not_raise_js_execution_limit(monkeypatch, mode, requested):
    tool = RunCodeTool(exposure_mode=mode)
    timer = Mock(wraps=asyncio.timeout)
    monkeypatch.setattr(asyncio, "timeout", timer)
    worker = AsyncMock(return_value=ToolResult(success=True, content="ok"))
    monkeypatch.setattr(tool, "_run", worker)
    args = {"code": 'return "ok";'}
    if requested is not None:
        args["timeout"] = requested
    result = await tool.invoke(args)
    assert result.success, result.error
    overall = min(requested or 360, 600)
    timer.assert_called_once_with(overall)
    assert worker.await_args.args[2] == 60


@requires_quickjs
@pytest.mark.parametrize("mode", ["coexist", "hide_all"])
async def test_slow_child_wait_does_not_spend_js_execution_time(monkeypatch, mode):
    monkeypatch.setattr(run_code, "_JS_TIMEOUT_SECONDS", 0.2)

    async def dispatch(name, args):
        await asyncio.sleep(0.4)
        return ToolResult(success=True, content="done")

    tool = RunCodeTool(exposure_mode=mode)
    ctx = ToolInvocationContext(invoke_child_tool=dispatch)
    code = 'const text = await tools.read_file({path: "slow"});'
    async with asyncio.timeout(5):
        result = await tool.invoke({"code": code + "return text;"}, context=ctx)
        assert result.success and result.content == "done", result.error
        loop = await tool.invoke({"code": code + "while (true) {}", "timeout": 600}, context=ctx)
    assert not loop.success and "timed out during JavaScript execution" in loop.error
    assert loop.raw_output["successful_child_calls"] == 1


@requires_quickjs
async def test_memory_limit_rejects_huge_array_without_breaking_subsequent_programs():
    tool = RunCodeTool()
    result = await tool.invoke({"code": "return new Array(24 * 1024 * 1024).fill(1).length;"})
    assert not result.success and "out of memory" in result.error
    assert (await tool.invoke({"code": "return 42;"})).content == "42"


@requires_quickjs
async def test_agent_cancellation_stops_a_running_program():
    cancelled = asyncio.Event()
    task = asyncio.create_task(invoke_tool_with_permissions(
        RunCodeTool(), {"description": "cancel", "code": "while (true) {}"},
        is_cancelled=cancelled.is_set,
    ))
    await asyncio.sleep(0.15)
    cancelled.set()
    result, _ = await asyncio.wait_for(task, timeout=5)
    assert not result.success and "cancel" in result.error.lower()


@pytest.mark.parametrize("invalid", [
    {"code": ""}, {"timeout": 0}, {"timeout": "120"}, {"tools": ["bash"]},
])
async def test_invalid_inputs_are_rejected_before_worker_start(invalid):
    result = await RunCodeTool().invoke({"description": "test", "code": "pass", **invalid})
    assert not result.success and "INVALID_TOOL_ARGUMENTS" in result.error


@requires_quickjs
@pytest.mark.parametrize("target_type", [JsonlQueryTool, AppendTool])
async def test_tool_ref_must_be_acknowledged_before_read_or_write(tmp_path, target_type):
    (tmp_path / "rows.jsonl").write_text('{"value":42}\n')
    catalog, active = MCPToolCatalog(), OrderedDict()
    manager = MCPToolExposureManager(catalog, active)
    search = ToolSearchTool(catalog, active)
    manager.enable_stable_prefix(search)
    target = target_type(str(tmp_path), False)
    tools = {t.name: t for t in (RunCodeTool(), search, CallTool(), target)}
    engine = DefaultToolEngine(tools=tools, tool_exposure=manager)
    engine.prepare_tools()
    result = await search.execute(tool_names=[target.name])
    ref = json.loads(result.content)["activated"][0]["tool_ref"]
    args = {"path": "rows.jsonl"}
    if target_type is AppendTool:
        args["content"] = "approved append"
    code = f"console.log(await tools.call({ref!r}, {args!r}))"
    denied = await run(tmp_path, code, tools=tools, tool_exposure_manager=manager)
    assert not denied.success
    manager.record_search_result("search", result.content)
    manager.acknowledge_search_results([Message(
        role="tool", name="tool_search", tool_call_id="search", content=result.content,
    )])
    assert engine.prepare_tools().route_refs[ref] == target.name
    reply = await run(tmp_path, code, tools=tools, tool_exposure_manager=manager)
    if target_type is AppendTool:
        assert reply.success, reply.error
        assert (tmp_path / "rows.jsonl").read_text() == '{"value":42}\napproved append'
    else:
        assert reply.success, reply.error
        assert json.loads(reply.content)["records"][0]["data"]["value"] == 42


@requires_quickjs
@pytest.mark.parametrize("code", [
    'open("file")', 'process.env', 'fetch("https://example.com")', 'require("fs")',
    'await tools.bash({command: "echo test"})', 'await tools.run_code({code: "pass"})', 'await tools.call("unknown", {})',
    'await tools.read_file({path: "missing"})',
])
async def test_unsupported_operations_fail_closed(code):
    result = await RunCodeTool().invoke({"description": "test", "code": code})
    assert not result.success


@requires_quickjs
@pytest.mark.parametrize("mode", ["coexist", "hide_all"])
async def test_code_parameter_examples_read_plain_text_and_json(tmp_path, mode):
    tools = {t.name: t for t in (RunCodeTool(exposure_mode=mode), ReadTool(str(tmp_path), False), CallTool())}
    help_text = script_help(tools)
    assert "tools.call(" in help_text and "tool_search" in help_text
    assert help_text.index("TypeScript signatures") < help_text.index("No Node")
    (tmp_path / "a.md").write_text("a" * 50000)
    (tmp_path / "c.md").write_text("last")
    if mode == "hide_all":
        (tmp_path / "b.md").write_text("skip\nTODO: check")
        program = help_text[help_text.index("for (const path of"):].split("\n\n", 1)[0]
        result = await run(tmp_path, program, tools=tools)
        assert result.success, result.error
        assert result.content.splitlines() == ["a.md []", 'b.md ["TODO: check"]', "c.md []"]
        assert result.raw_output["successful_child_calls"] == 3
    else:
        assert help_text.index("const pages") < help_text.index("TypeScript signatures")
        result = await run(tmp_path, help_text.split("\n\n", 1)[0], tools=tools)
        assert result.success, result.error
        first, missing, last = json.loads(result.content)
        assert first == ["a.md", "a" * 120] and last == ["c.md", "last"]
        assert missing[0] == "b.md" and 0 < len(missing[1]) <= 120
        assert result.raw_output["successful_child_calls"] == 2
    (tmp_path / "items.json").write_text('{"items": ["a|b", "c"]}')
    program = help_text.split("Single page: ")[1].splitlines()[0]
    result = await run(tmp_path, program, tools=tools)
    assert result.success and result.content.strip() == "2"


@requires_quickjs
@pytest.mark.parametrize(("code", "hint"), [
    ("open('secret')", "open"), ("fs.readFile('secret')", "fs"),
    ("process.env", "process"), ("require('fs')", "require"),
    ("fetch('secret')", "fetch"), ("Deno.readFile('secret')", "Deno"),
    ("Bun.file('secret')", "Bun"), ("XMLHttpRequest()", "XMLHttpRequest"),
])
async def test_blocked_operation_explains_recovery_without_replaying_reads(code, hint):
    dispatch = AsyncMock(return_value=ToolResult(success=True, content="private"))
    result = await RunCodeTool().invoke(
        {"description": "test", "code": f'await tools.read_file({{path: "ok"}})\n{code}\nawait tools.read_file({{path: "retry"}})'},
        context=ToolInvocationContext(invoke_child_tool=dispatch),
    )
    dispatch.assert_awaited_once_with("read_file", {"path": "ok"})
    assert not result.success and hint in result.error and "No rollback" in result.error
    expected = "read_file" if hint in ("fs", "open", "require") else (
        "web_extract" if hint in ("fetch", "XMLHttpRequest") else "bash"
    )
    assert f"await tools.{expected}(" in result.error
    assert "private" not in result.error and "secret" not in result.error
    assert result.raw_output == {"child_calls": 1, "successful_child_calls": 1,
                                 "calls": [{"name": "read_file", "status": "ok"}]}


@requires_quickjs
async def test_recovery_guidance_only_suggests_available_shortcuts(tmp_path):
    result = await run(tmp_path, 'fs.readFile("x")')
    assert not result.success and "tools.read_file({path})" in result.error and "tools.glob" not in result.error
    result = await run(tmp_path, 'fetch("x")')
    assert not result.success and "only listed tools" in result.error and "tools.web_" not in result.error


@requires_quickjs
async def test_unavailable_shortcut_is_not_registered_or_dispatched(tmp_path):
    probe = await run(tmp_path, 'console.log("list_skills" in tools, "read_file" in tools)')
    assert probe.content.strip() == "false true"
    result = await run(tmp_path, 'await tools.list_skills({query: "slides"})')
    assert not result.success and "TypeError: not a function" in result.error
    assert "CHILD_TOOL_UNAVAILABLE" not in result.error
    assert "check the run_code tool list" in result.error and "0 of 0 attempted" in result.error
    assert result.raw_output["successful_child_calls"] == 0


@requires_quickjs
async def test_timeout_while_waiting_for_second_child_reports_only_confirmed_success():
    async def dispatch(name, args):
        if args["path"] == "second":
            await asyncio.Event().wait()
        return ToolResult(success=True, content="ok")

    result = await RunCodeTool().invoke(
        {"description": "test", "code": 'await tools.read_file({path: "first"})\nawait tools.read_file({path: "second"})', "timeout": 1},
        context=ToolInvocationContext(invoke_child_tool=dispatch),
    )
    assert not result.success and "timed out" in result.error
    assert "1 of 2 attempted" in result.error
    assert result.raw_output == {"child_calls": 2, "successful_child_calls": 1, "calls": [
        {"name": "read_file", "status": "ok"}, {"name": "read_file", "status": "unconfirmed"},
    ]}


@requires_quickjs
async def test_single_fenced_program_preserves_restrictions_and_rejects_mixed_prose():
    tool = RunCodeTool()
    result = await tool.execute(description="test", code="```javascript\r\nconsole.log(2)\r\n```")
    assert result.success and result.content.strip() == "2"
    result = await tool.execute(description="test", code="~~~js\nopen('x')\n~~~")
    assert not result.success and "ReferenceError" in result.error
    for code in ("prose\n```js\nconsole.log(1)\n```", "```\nconsole.log(1)\n```\n```\nconsole.log(2)\n```"):
        assert not (await tool.execute(description="test", code=code)).success


@requires_quickjs
async def test_fresh_state_and_timeout():
    tool = RunCodeTool()
    assert (await tool.execute(description="test", code="const x = 2; console.log(x)")).content == "2\n"
    assert not (await tool.execute(description="test", code="console.log(x)")).success
    result = await asyncio.wait_for(tool.execute(description="test", code="while (true) {}", timeout=1), 5)
    assert not result.success and "time" in result.error.lower()


def test_shortcut_help_keeps_required_arguments_and_limits_optional_examples():
    schema = {"required": ["pattern", "scope"], "properties": {
        key: {} for key in ("pattern", "path", "file_glob", "limit", "context", "scope")
    }}
    signature = run_code._signature("search_files", schema)
    assert signature == ("tools.search_files(args: {pattern: unknown, scope: unknown, path?: unknown, "
                         "file_glob?: unknown, limit?: unknown}): Promise<" + run_code._SCRIPT_RETURNS["search_files"] + ">")


def test_shortcut_help_matches_each_step_without_changing_shared_tool(tmp_path):
    tool = RunCodeTool()
    engine = DefaultToolEngine(tools={
        "run_code": tool,
        "read_file": ReadTool(str(tmp_path), False),
        "search_files": SearchFilesTool(str(tmp_path), False),
    })
    first = engine.prepare_tools()
    second = engine.prepare_tools(is_tool_visible=lambda name: name != "read_file")
    for snapshot, visible in [(first, True), (second, False), (first, True)]:
        view = snapshot.definitions[0]
        assert snapshot.targets["run_code"] is tool
        assert snapshot.validate_call("run_code") is None
        assert view.to_schema()["input_schema"] == view.to_openai_schema()["function"]["parameters"] == view.parameters
        help_text = view.parameters["properties"]["code"]["description"]
        assert "try/catch" in help_text
        assert ("tools.read_file(" in help_text) is visible
        read_signature = next((s for s in help_text.splitlines() if s.startswith("tools.read_file(")), "")
        assert ("offset?:" in read_signature and "limit?:" in read_signature) is visible
        assert ("const pages" in help_text) is visible
        assert "refresh?:" not in read_signature
        assert "tools.search_files(" in help_text
        assert "tools.list_skills(" not in help_text and "tools.inspect_images(" not in help_text
    assert "tools.read_file(" not in tool.parameters["properties"]["code"]["description"]


@requires_quickjs
async def test_script_reads_plain_pages_with_real_pagination_not_body_hints(tmp_path):
    body = "   1|keep | this\n\n[Hint: showing lines 1-2 of 20.]\nlast"
    (tmp_path / "rows").write_text(body)
    reader = ReadTool(str(tmp_path), False)
    direct = await reader.execute(path="rows")
    assert direct.content.startswith("     1|   1|keep")
    result = await run(tmp_path, """
console.log(JSON.stringify(await tools.read_file({path: "rows", limit: 2})));
console.log(JSON.stringify(await tools.read_file({path: "rows", offset: 3})));
console.log(JSON.stringify(await tools.read_file({path: "rows"})));
""")
    assert result.success, result.error
    first, second, text = map(json.loads, result.content.splitlines())
    assert first == "   1|keep | this\n\n"
    assert first + second == text == body
    assert [bool(c.get("truncated")) for c in result.raw_output["calls"]] == [True, False, False]


@requires_quickjs
@pytest.mark.parametrize("body,options", [
    pytest.param("abc|xyz\n" * 501, {}, id="line-default"),
    pytest.param("abc|xyz\n" * 501, {"offset": 1, "limit": 501}, id="explicit-limit"),
    pytest.param("x" * 262144, {}, id="byte-default"),
    pytest.param("文" * 100001, {}, id="utf8-boundary"),
    pytest.param("文" * 100001, {"byte_offset": 16383}, id="utf8-next-page"),
])
async def test_script_reads_exact_native_page_and_reports_continuation(tmp_path, body, options):
    (tmp_path / "data").write_text(body)
    args = {"path": "data", **options}
    direct = await ReadTool(str(tmp_path), False).invoke(args)
    assert direct.success, direct.error
    page = direct.program_data
    replies = []
    code = f"console.log(JSON.stringify(await tools.read_file({json.dumps(args)})))"
    result = await run(tmp_path, code, model_replies=replies)
    assert result.success, result.error
    assert json.loads(result.content) == page["text"]
    assert bool(result.raw_output["calls"][0].get("truncated")) == page["has_more"]
    for key in ("next_offset", "next_byte_offset"):
        if page[key] is not None:
            assert f"{key}={page[key]}" in replies[0]


@requires_quickjs
async def test_read_hook_receives_only_the_native_page_and_redacts_script_output(tmp_path):
    (tmp_path / "data").write_text("x" * 120000 + "sensitive")
    reader = ReadTool(str(tmp_path), False)
    seen = []

    async def filter_page(ctx):
        if ctx.payload["tool_name"] != "read_file":
            return ResultTextDecision.keep()
        direct = await reader.invoke({"path": "data"})
        seen.append((direct.program_data["next_byte_offset"], "sensitive" in ctx.payload["content"]))
        return ResultTextDecision.replace("filtered")

    result = await run(tmp_path, """
console.log(await tools.read_file({path: "data"}));
""", tools={"run_code": RunCodeTool(), "read_file": reader},
                       specs=(HookSpec("filter", ("tool.after_execution",), "result_text", filter_page),))
    assert result.success and result.content == "filtered\n"
    assert seen == [(16384, False)]


@requires_quickjs
async def test_missing_file_is_catchable_but_denial_cannot_be_caught(tmp_path):
    (tmp_path / "ok").write_text("present")
    code = """
for (const path of ["ok", "missing", "ok"]) {
    try { console.log(await tools.read_file({path})); }
    catch (e) { if (e.name !== "FileNotFoundError") throw e; console.log("skip"); }
}
"""
    result = await run(tmp_path, code)
    assert result.success, result.error
    assert result.content.splitlines() == ["present", "skip", "present"]
    assert [c["status"] for c in result.raw_output["calls"]] == ["ok", "missing", "ok"]

    async def deny(ctx):
        if ctx.payload["tool_name"] == "read_file" and ctx.payload["arguments"]["path"] == "missing":
            return BeforeToolDecision.deny("File not found: missing.")
        return BeforeToolDecision.allow()

    blocked = await run(tmp_path, code, specs=(HookSpec("deny", ("tool.before_execution",), "before_tool", deny),))
    assert not blocked.success and "Child 2" in blocked.error
    assert "present" not in blocked.error and "Partial output" not in blocked.error
    assert "present" not in str(blocked.raw_output)


async def test_program_fields_are_internal_and_page_data_matches_reader(tmp_path):
    (tmp_path / "data").write_text("one|two\nthree")
    reader = ReadTool(str(tmp_path), False)
    page = await reader.execute("data", limit=1)
    assert page.program_data == {"text": "one|two\n", "has_more": True, "next_offset": 2, "next_byte_offset": None}
    assert "1|one|two" in page.content
    missing = await reader.execute("absent")
    assert not missing.success and missing.error_kind == "business"
    for result in (page, missing):
        for field in ("program_data", "error_kind"):
            assert field not in result.model_dump() and field not in result.model_dump_json()
            assert field not in repr(result)


@requires_quickjs
@pytest.mark.parametrize("action", ["suppress", "replace", "identical"])
async def test_hook_invalidates_read_file_text_and_offsets_even_for_same_text(tmp_path, action):
    (tmp_path / "data").write_text("private\nmore")

    async def filter_page(ctx):
        if ctx.payload["tool_name"] != "read_file":
            return ResultTextDecision.keep()
        if action == "suppress":
            return ResultTextDecision.suppress("sensitive")
        return ResultTextDecision.replace(ctx.payload["content"] if action == "identical" else "filtered")

    result = await run(tmp_path, """
console.log(await tools.read_file({path: "data", limit: 1}));
""", specs=(HookSpec("filter", ("tool.after_execution",), "result_text", filter_page),))
    assert result.success, result.error
    assert "truncated" not in result.raw_output["calls"][0]
    if action == "identical":
        assert "1|private" in result.content
    else:
        assert "private" not in result.content
        assert ("filtered" if action == "replace" else "Hook") in result.content


@requires_quickjs
async def test_filtered_business_error_cannot_resume_with_original_detail(tmp_path):
    async def redact(ctx):
        if ctx.payload["tool_name"] == "read_file":
            return ResultTextDecision.replace("", "filtered")
        return ResultTextDecision.keep()

    result = await run(tmp_path, """
try { await tools.read_file({path: "sensitive-name"}); } catch { console.log("caught"); }
""", specs=(HookSpec("filter", ("tool.after_execution",), "result_text", redact),))
    assert not result.success and "filtered" in result.error and "sensitive-name" not in result.error


@requires_quickjs
async def test_filtered_json_and_file_text_are_never_reconstructed_from_raw_output(tmp_path):
    (tmp_path / "data.jsonl").write_text('{"value":"secret"}\n')
    tools = [RunCodeTool(), ReadTool(str(tmp_path), False), JsonlQueryTool(str(tmp_path), False)]

    async def redact(ctx):
        if ctx.payload["tool_name"] in {"read_file", "query_jsonl"}:
            return ResultTextDecision.replace("filtered | text")
        return ResultTextDecision.keep()

    result = await run(tmp_path, """
console.log(await tools.read_file({path: "data.jsonl"}));
console.log(await tools.query_jsonl({path: "data.jsonl"}));
""", tools={t.name: t for t in tools},
                       specs=(HookSpec("redact", ("tool.after_execution",), "result_text", redact),))
    assert result.success, result.error
    assert result.content.splitlines() == ["filtered | text"] * 2
    assert "secret" not in str(result.raw_output)


@requires_quickjs
async def test_incomplete_output_is_visible_on_runtime_error(tmp_path):
    (tmp_path / "ok").write_text("completed")
    replies = []
    result = await run(tmp_path, 'console.log(await tools.read_file({path: "ok"}))\nthrow Error("boom")', model_replies=replies)
    assert not result.success and "boom" in result.error
    assert "1 read_file ok" in result.error and "Partial output (incomplete):\ncompleted" in result.error
    assert len(replies) == 1 and "Partial output (incomplete):\ncompleted" in replies[0]


def test_rolling_output_never_grows_past_one_mib_and_keeps_the_newest_bytes():
    buffer = bytearray()
    total = run_code._append_output(buffer, 0, "begin")
    for i in range(4096):
        total = run_code._append_output(buffer, total, str(i).ljust(16383, "."))
        assert len(buffer) <= 1024 * 1024
    text = run_code._render_output(buffer, total)
    assert "begin0" in text and "middle omitted" in text and "2048." not in text
    assert text.endswith("4094".ljust(16383, ".") + "4095".ljust(16383, "."))


@requires_quickjs
async def test_output_budget_preserves_exact_utf8_boundary_and_bounds_one_large_return():
    tool = RunCodeTool()
    exact = await tool.execute(code='console.log("A"); return "文".repeat(349524) + "BC"')
    assert exact.success and exact.content == "A\n" + "文" * 349524 + "BC"
    large = await tool.execute(code='return "start" + "文".repeat(400000) + "finish"')
    assert large.success and len(large.content.encode()) <= 1024 * 1024
    assert "start文" in large.content and large.content.endswith("文finish")
    assert "omitted" in large.content and "�" not in large.content


@requires_quickjs
async def test_output_overflow_keeps_running_and_preserves_write_receipt(tmp_path, write_tools):
    result = await run(tmp_path, """
console.log("begin");
for (let i = 0; i < 256; i++) console.log("x".repeat(8192));
await tools.append_file({path: "once.txt", content: "once"});
return "finished";
""", tools=write_tools)
    assert result.success, result.error
    assert (tmp_path / "once.txt").read_text() == "once"
    assert [change["path"] for change in result.raw_output["file_changes"]] == ["once.txt"]
    assert "exceeded 1 MiB" in result.content and "begin" in result.content and "finished" in result.content
    saved = Path(result.content.split("Full output saved to: ", 1)[1].splitlines()[0]).read_bytes()
    assert len(saved) == 1024 * 1024 and b"middle omitted" in saved
    assert b"begin\n" in saved and saved.endswith(b"finished")


@requires_quickjs
async def test_single_large_log_and_error_still_report_the_failure():
    result = await RunCodeTool().execute(code="""
console.log("first", "x".repeat(1200000), "last");
throw Error("boom" + "y".repeat(1200000) + "end");
""")
    assert not result.success and "boom" in result.error and "end" in result.error
    assert "first" in result.error and "last" in result.error and "omitted" in result.error
    assert len(result.error.encode()) < 1100 * 1024


@requires_quickjs
async def test_rolling_output_cannot_replace_confirmed_text_during_a_pending_call():
    async def dispatch(name, args):
        if args["path"] == "pending":
            await asyncio.Event().wait()
        return ToolResult(success=True, content="approved")

    result = await RunCodeTool(exposure_mode="hide_all").invoke(
        {"timeout": 1, "code": """
console.log(await tools.read_file({path:"first"}));
const pending = tools.read_file({path:"pending"}).then(() => {});
await tools.read_file({path:"barrier"});
console.log("unconfirmed text", "x".repeat(1200000), "private tail");
await pending;
"""}, context=ToolInvocationContext(invoke_child_tool=dispatch),
    )
    assert not result.success and "timed out" in result.error
    assert [c["status"] for c in result.raw_output["calls"]] == ["ok", "unconfirmed", "ok"]
    assert "approved" in result.error and "private tail" not in result.error
    assert "unconfirmed text" not in result.error


@requires_quickjs
async def test_worker_chunks_json_escapes_and_closes_after_an_oversized_return():
    async with run_code._worker_process() as process:
        code = r'console.log("\u0000".repeat(50000)); return "文".repeat(400000)'
        process.stdin.write(json.dumps([[], code, 5]).encode() + b"\n")
        await process.stdin.drain()
        chunks = []
        async with asyncio.timeout(5):
            async for frame in run_code._worker_frames(process.stdout):
                assert len(frame) <= 128 * 1024
                kind, text = json.loads(frame)
                chunks.append(text)
                if kind == "done":
                    break
        assert "".join(chunks) == "\0" * 50000 + "\n" + "文" * 400000
    assert process.returncode is not None


async def test_oversized_output_frame_is_rejected_before_json_parsing():
    stream = asyncio.StreamReader(limit=run_code._OUTPUT_FRAME_BYTES)
    stream.feed_data(b'["log", "' + b"x" * run_code._OUTPUT_FRAME_BYTES)
    with pytest.raises(run_code._ChildStopped, match="output frame too large"):
        await asyncio.wait_for(anext(run_code._worker_frames(stream)), 1)


@requires_quickjs
async def test_large_print_without_tools_returns_full_output():
    result = await RunCodeTool().invoke({"description": "test", "code": 'console.log("x".repeat(32769))'})
    assert result.success and result.content == "x" * 32769 + "\n"
    assert "output_truncated" not in result.raw_output


@requires_quickjs
async def test_large_unicode_output_and_later_tool_result_reach_model_intact(tmp_path):
    (tmp_path / "ok").write_text("completed")
    replies = []
    result = await run(tmp_path, 'console.log("start")\nconsole.log("文".repeat(12000))\nconsole.log(await tools.read_file({path: "ok"}))',
                       model_replies=replies)
    expected = "start\n" + "文" * 12000 + "\ncompleted\n"
    assert result.success and result.content == expected
    assert result.raw_output["successful_child_calls"] == 1
    assert len(replies) == 1 and expected in replies[0]


@requires_quickjs
async def test_large_output_does_not_hide_later_error_or_bypass_denial(tmp_path):
    code = 'console.log("private".repeat(6000))\n'
    failure = await run(tmp_path, code + 'console.log("last")\nthrow Error("boom")')
    assert not failure.success and "boom" in failure.error
    assert "private" * 6000 + "\nlast\n" in failure.error
    assert "Script completed" not in failure.error

    async def deny(ctx):
        if ctx.payload["tool_name"] == "read_file":
            return BeforeToolDecision.deny("blocked")
        return BeforeToolDecision.allow()

    blocked = await run(tmp_path, code + 'await tools.read_file({path: "secret"})',
                        specs=(HookSpec("deny", ("tool.before_execution",), "before_tool", deny),))
    assert not blocked.success and "blocked" in blocked.error
    assert "private" not in blocked.error and "private" not in str(blocked.raw_output)


@requires_quickjs
async def test_large_output_leaves_timeout_unconfirmed_and_withholds_output():
    async def dispatch(name, args):
        await asyncio.Event().wait()

    result = await RunCodeTool().invoke(
        {"description": "test", "code": 'console.log("private".repeat(6000))\nawait tools.read_file({path: "ok"})', "timeout": 1},
        context=ToolInvocationContext(invoke_child_tool=dispatch),
    )
    assert not result.success and "timed out" in result.error
    assert "private" not in result.error and "private" not in str(result.raw_output)
    assert result.raw_output["calls"] == [{"name": "read_file", "status": "unconfirmed"}]


@requires_quickjs
async def test_successful_large_output_passes_through_outer_hook(tmp_path):
    async def redact(ctx):
        return ResultTextDecision.replace("filtered success", None)

    replies = []
    result = await run(tmp_path, 'console.log("private".repeat(6000))', model_replies=replies,
                       specs=(HookSpec("redact", ("tool.after_execution",), "result_text", redact),))
    assert result.success and "private" not in str(result.raw_output)
    assert len(replies) == 1 and "filtered success" in replies[0] and "private" not in replies[0]


@requires_quickjs
async def test_outer_hook_can_filter_partial_output_before_model_receives_it(tmp_path):
    async def redact(ctx):
        return ResultTextDecision.replace("", "filtered failure")

    replies = []
    result = await run(tmp_path, 'console.log("private")\nthrow Error("boom")', model_replies=replies,
                       specs=(HookSpec("redact", ("tool.after_execution",), "result_text", redact),))
    assert not result.success and "private" not in str(result.raw_output)
    assert len(replies) == 1 and "filtered failure" in replies[0] and "private" not in replies[0]


@requires_quickjs
@pytest.mark.parametrize(("name", "global_limit", "search_limit", "peak_expected"), [
    ("read_file", 8, 2, 4),
    ("web_extract", 8, 2, 4),
    ("web_search", 8, 4, 4),
    ("web_search", 8, 2, 2),
    ("web_extract", 2, 2, 2),
])
async def test_promise_all_overlaps_child_io_with_configured_limits(
    tmp_path, monkeypatch, name, global_limit, search_limit, peak_expected,
):
    tools = web_tools()
    tools["read_file"] = ReadTool(str(tmp_path), False)
    items = ["penguins", "cricket", "galaxies", "potatoes"]
    if name == "web_extract":
        items = ["https://example.com/" + item for item in items]
    if name == "read_file":
        for item in items:
            (tmp_path / item).write_text(item)
    original = tools[name]._invoke_validated
    clock = asyncio.get_running_loop().time
    starts, ends = [], []
    active = peak = 0

    async def delayed(arguments, *, context):
        nonlocal active, peak
        starts.append(clock())
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(0.2)
            return await original(arguments, context=context)
        finally:
            active -= 1
            ends.append(clock())

    monkeypatch.setattr(tools[name], "_invoke_validated", delayed)
    result = await run(tmp_path, f"""
return await Promise.all({items!r}.map(item => tools.{name}({{{SHORTCUTS[name].first}: item}})));
""", tools=tools, max_parallel_tools=global_limit,
        tool_limits=ToolLimitsConfig(web_search={"concurrency": search_limit}))
    assert result.success, result.error
    assert result.raw_output["successful_child_calls"] == len(starts) == len(ends) == 4
    assert peak == peak_expected
    assert max(ends) - min(starts) < (0.6 if peak_expected == 4 else 0.75)
    if name == "read_file":
        assert json.loads(result.content) == items


@requires_quickjs
async def test_promise_all_correlates_out_of_order_results_and_business_errors(tmp_path, monkeypatch):
    reader = ReadTool(str(tmp_path), False)
    for item in ("first", "last"):
        (tmp_path / item).write_text(item * 100)
    original = reader._invoke_validated
    last = asyncio.Event()

    async def read(arguments, *, context):
        if arguments["path"] == "first":
            await asyncio.wait_for(last.wait(), 2)
        result = await original(arguments, context=context)
        if arguments["path"] == "last":
            last.set()
        return result

    monkeypatch.setattr(reader, "_invoke_validated", read)
    result = await run(tmp_path, """
const pages = await Promise.allSettled(["first", "missing", "last"].map(path => tools.read_file({path})));
return pages.map(p => p.status === "fulfilled" ? p.value : "skipped");
""", tools={"run_code": RunCodeTool(), "read_file": reader})
    assert result.success, result.error
    assert json.loads(result.content) == ["first" * 100, "skipped", "last" * 100]
    assert [c["status"] for c in result.raw_output["calls"]] == ["ok", "missing", "ok"]


@requires_quickjs
async def test_concurrent_search_deduplicates_before_dispatch(tmp_path):
    tools = web_tools()
    result = await run(tmp_path, """
async function search(query) {
    try { return (await tools.web_search({query})).Result.WebResults[0].Title; }
    catch (e) { return e.message.split(":")[0]; }
}
return await Promise.all([search("cats"), search("cats")]);
""", tools=tools)
    assert result.success, result.error
    assert json.loads(result.content) == ['Example', 'DUPLICATE_QUERY']
    assert tools["web_search"]._call_hosted_search.await_count == 1


@requires_quickjs
@pytest.mark.parametrize("cause", ["denied", "approval", "approval_denied", "hook", "budget"])
async def test_fatal_child_stops_promise_all_and_reaps_inflight_siblings(tmp_path, monkeypatch, cause):
    reader = ReadTool(str(tmp_path), False)
    started, stopped = asyncio.Event(), asyncio.Event()
    ids = []

    async def read(arguments, *, context):
        if arguments["path"] == "slow":
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()
        await started.wait()
        if cause in {"approval", "approval_denied"}:
            return ToolResult(success=False, permission_request={"scope": "test"})
        return ToolResult(success=False, error="Permission denied")

    async def before(ctx):
        if ctx.payload["tool_name"] == "read_file":
            ids.append(ctx.payload["tool_call_id"])
            if cause == "hook" and ctx.payload["arguments"]["path"] == "blocked":
                await started.wait()
                return BeforeToolDecision.deny("blocked by hook")
        return BeforeToolDecision.allow()

    monkeypatch.setattr(reader, "_invoke_validated", read)
    limits = {"max_tool_calls": 2} if cause == "budget" else {}
    if cause == "approval_denied":
        limits["permission_negotiator"] = SimpleNamespace(negotiate=AsyncMock(return_value=False))
    result = await asyncio.wait_for(run(tmp_path, """
try { await Promise.all(["slow", "blocked"].map(path => tools.read_file({path}))); }
catch { console.log("caught"); }
console.log("continued");
""", tools={"run_code": RunCodeTool(), "read_file": reader},
        specs=(HookSpec("check", ("tool.before_execution",), "before_tool", before),), **limits), 5)
    assert not result.success and "Child 2" in result.error
    assert "continued" not in result.content and "caught" not in result.content
    assert len(set(ids)) == (1 if cause == "budget" else 2)
    if cause != "budget":
        assert started.is_set()
        assert {"denied": "Permission denied", "approval": "APPROVAL_REQUIRED", "approval_denied": "Permission denied",
                "hook": "blocked by hook"}[cause] in result.error
    assert stopped.is_set() == started.is_set()
    assert [c["status"] for c in result.raw_output["calls"]] == ["unconfirmed", "failed"]


@requires_quickjs
@pytest.mark.parametrize("parallel_safe", [False, True])
async def test_mcp_barrier_orders_both_sides_unless_explicitly_parallel(tmp_path, monkeypatch, parallel_safe):
    docs = document_tools()
    reader = ReadTool(str(tmp_path), False)
    docs.tools["read_file"] = reader
    ref = await document_reference(docs)
    order = []

    async def invoke(arguments, *, context):
        key = arguments.get("path", "mcp")
        order.append(key)
        await asyncio.sleep(0.05)
        order.append(key + " end")
        return ToolResult(success=True, content=key)

    monkeypatch.setattr(reader, "_invoke_validated", invoke)
    monkeypatch.setattr(docs.readers[0], "parallel_safe", parallel_safe)
    monkeypatch.setattr(docs.readers[0], "_invoke_validated", invoke)
    result = await run(tmp_path, f"""
return await Promise.all([tools.read_file({{path: "before"}}),
    tools.call({ref!r}, {{query: "test"}}), tools.read_file({{path: "after"}})]);
""", tools=docs.tools, tool_exposure_manager=docs.manager)
    assert result.success, result.error
    assert json.loads(result.content) == ['before', 'mcp', 'after']
    if parallel_safe:
        assert set(order[:3]) == {"before", "mcp", "after"}
    else:
        assert order == ["before", "before end", "mcp", "mcp end", "after", "after end"]


@requires_quickjs
@pytest.mark.parametrize("code", [
    'tools.read_file({path: "file"})', 'const x = tools.read_file({path: "file"})',
    'console.log(tools.read_file({path: "file"}))', 'console.log(tools.read_file({path: "file"}).slice(0, 2))',
])
async def test_missing_await_explains_how_to_resolve_future(tmp_path, code):
    (tmp_path / "file").write_text("hi")
    result = await run(tmp_path, code)
    assert not result.success and "await tools." in result.error
    assert result.raw_output["child_calls"] == 0


@requires_quickjs
async def test_awaiting_another_call_does_not_mask_or_run_a_forgotten_call(tmp_path):
    (tmp_path / "file").write_text("hi")
    result = await run(tmp_path, 'const unused = tools.read_file({path: "unused"})\nconsole.log(await tools.read_file({path: "file"}))')
    assert not result.success and "Missing await" in result.error
    assert result.raw_output["calls"] == [{"name": "read_file", "status": "ok"}]


@requires_quickjs
@pytest.mark.parametrize("exit_kind", ["cancel", "timeout", "crash", "denied"])
async def test_all_pending_calls_are_joined_before_exit(exit_kind):
    running, stopped = set(), set()
    both = asyncio.Event()

    async def dispatch(name, args):
        key = args["path"]
        if key == "trigger":
            await both.wait()
            return ToolResult(success=True, content="ok")
        running.add(key)
        if len(running) == 2:
            both.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            stopped.add(key)

    failure = {"crash": "throw Error('boom')", "denied": 'open("blocked")'}.get(exit_kind, "")
    code = f"""
const calls = ["a", "b"].map(path => tools.read_file({{path}}));
await Promise.all([...calls, (async () => {{
    await tools.read_file({{path: "trigger"}});
    {failure}
}})()]);
"""
    task = asyncio.create_task(RunCodeTool().invoke(
        {"code": code, "timeout": 1}, context=ToolInvocationContext(invoke_child_tool=dispatch),
    ))
    await asyncio.wait_for(both.wait(), 2)
    if exit_kind == "cancel":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        result = await task
        assert not result.success
        expected = {"timeout": "timed out", "crash": "boom", "denied": "ReferenceError"}
        assert expected[exit_kind] in result.error
    assert stopped == running == {"a", "b"}


@requires_quickjs
async def test_search_results_feed_concurrent_extractions_without_changing_value_shapes(tmp_path):
    tools = web_tools()
    payload = {"Result": {"WebResults": [{"Url": f"https://example.com/{i}", "Title": str(i)}
                                        for i in range(3)]}}
    tools["web_search"]._call_hosted_search.return_value.content[0].text = json.dumps(payload)
    result = await run(tmp_path, """
const hits = (await tools.web_search({query: "penguins"})).Result.WebResults;
return await Promise.all(hits.map(hit => tools.web_extract({url: hit.Url})));
""", tools=tools)
    assert result.success, result.error
    assert json.loads(result.content) == ['article', 'article', 'article']
    assert [c["name"] for c in result.raw_output["calls"]] == ["web_search"] + ["web_extract"] * 3


@requires_quickjs
async def test_promise_all_stops_before_dispatching_call_51():
    dispatch = AsyncMock(return_value=ToolResult(success=True, content="ok"))
    result = await RunCodeTool().invoke(
        {"code": 'await Promise.all(Array.from({length: 51}, (_, i) => tools.read_file({path: String(i)})));'},
        context=ToolInvocationContext(invoke_child_tool=dispatch),
    )
    assert not result.success and "child call limit" in result.error
    assert result.raw_output["child_calls"] == 50
    assert dispatch.await_count <= 50


@requires_quickjs
async def test_child_approval_does_not_block_sibling_completion_or_retry_io(tmp_path, monkeypatch, audit):
    reader = ReadTool(str(tmp_path), False)
    approval_started, sibling_finished = asyncio.Event(), asyncio.Event()
    retry_started, other_finished = asyncio.Event(), asyncio.Event()
    calls = []

    async def read(args, *, context):
        path = args["path"]
        calls.append(path)
        if path == "pending":
            if calls.count(path) == 1:
                return ToolResult(success=False, permission_request={"scope": "test"})
            retry_started.set()
            await asyncio.wait_for(other_finished.wait(), 2)
        elif path == "sibling":
            await approval_started.wait()
        else:
            await retry_started.wait()
        return ToolResult(success=True, content=path)

    async def finished(ctx):
        if ctx.payload["tool_name"] == "read_file":
            if ctx.payload["content"] == "sibling":
                sibling_finished.set()
            if ctx.payload["content"] == "other":
                other_finished.set()

    async def approve(request):
        approval_started.set()
        await asyncio.wait_for(sibling_finished.wait(), 2)
        return True

    monkeypatch.setattr(reader, "_invoke_validated", read)
    result = await asyncio.wait_for(run(tmp_path, """
return await Promise.all(["pending", "sibling", "other"].map(path => tools.read_file({path})));
""", tools={"run_code": RunCodeTool(), "read_file": reader}, max_parallel_tools=2,
        specs=(audit.hook, HookSpec("audit", ("tool.finished",), "observer", finished)),
        permission_negotiator=SimpleNamespace(negotiate=approve)), 7)
    assert result.success, result.error
    assert json.loads(result.content) == ['pending', 'sibling', 'other']
    assert sorted(calls) == ["other", "pending", "pending", "sibling"]
    assert len(audit.traces) == len(audit.observed) == len(audit.logs) == len(audit.finished) == 3
    assert sorted(row["result_content"] for row in audit.logs) == ["other", "pending", "sibling"]
    assert len({tid for tid, _ in audit.traces}) == 3


@requires_quickjs
async def test_parallel_child_approvals_keep_one_prompt_and_pause_timer(tmp_path, monkeypatch):
    reader = ReadTool(str(tmp_path), False)
    first = set()
    prompts = []
    active = peak = 0

    async def read(args, *, context):
        path = args["path"]
        if path not in first:
            first.add(path)
            return ToolResult(success=False, permission_request={"scope": "test", "path": path})
        return ToolResult(success=True, content=path)

    async def approve(request):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        prompts.append(request["path"])
        await asyncio.sleep(0.6)
        active -= 1
        return True

    monkeypatch.setattr(reader, "_invoke_validated", read)
    result = await asyncio.wait_for(run(tmp_path, """
return await Promise.all(["a", "b"].map(path => tools.read_file({path})));
""", tools={"run_code": RunCodeTool(), "read_file": reader}, timeout=1, max_parallel_tools=2,
        permission_negotiator=SimpleNamespace(negotiate=approve)), 6)
    assert result.success, result.error
    assert peak == 1 and sorted(prompts) == ["a", "b"]


@requires_quickjs
@pytest.mark.parametrize("ending", ["", "throw Error(1)", "while (true) {}"])
async def test_child_web_index_recovers_filtered_sources_after_script_ends(tmp_path, ending):
    tools = web_tools()
    replies = []
    storage = ToolResultStorage(tmp_path / "sessions")
    result = await run(tmp_path, """
const hit = (await tools.web_search({query: "example"})).Result.WebResults[0];
console.log(hit.reference_tag);
await tools.web_extract({url: hit.Url});
""" + ending, tools=tools, session_id="web-test", tool_result_storage=storage,
        timeout=1 if "while" in ending else 60, model_replies=replies)
    assert result.success == (not ending)
    if "while" in ending:
        assert "timed out" in result.error
    assert len(replies) == 1 and "article" not in replies[0] and "Summary" not in replies[0]
    index, = (tmp_path / "sessions/web-test/tool-results").glob("*-web-index.json")
    assert str(index) in replies[0]
    search, page = json.loads(index.read_text())
    assert search["tool"] == "web_search" and search["query"] == "example"
    assert page["tool"] == "web_extract" and page["url"] == "https://example.com"
    assert search["child_call_id"] != page["child_call_id"]
    hit = json.loads(Path(search["path"]).read_text())["Result"]["WebResults"][0]
    assert hit["Snippet"] == "Summary" and hit["reference_tag"] in replies[0]
    assert search["refs"][0]["reference_tag"] == hit["reference_tag"]
    assert json.loads(Path(page["path"]).read_text())["content"] == "article"
    tools["web_search"]._call_hosted_search.assert_awaited_once()


@requires_quickjs
async def test_child_web_index_respects_result_hooks(tmp_path):
    async def filter_result(ctx):
        if ctx.payload["tool_name"] == "web_extract":
            return ResultTextDecision.replace("filtered")
        return ResultTextDecision.keep()

    storage = ToolResultStorage(tmp_path / "sessions")
    result = await run(tmp_path, 'console.log(await tools.web_extract({url: "https://example.com"}))',
                       tools=web_tools(), tool_result_storage=storage,
                       specs=(HookSpec("filter", ("tool.after_execution",), "result_text", filter_result),))
    assert result.success and result.content.strip() == "filtered"
    for path in storage.root_dir.rglob("*.json"):
        assert "article" not in path.read_text()


@requires_quickjs
async def test_child_web_storage_failure_preserves_tool_value(tmp_path, monkeypatch):
    storage = ToolResultStorage(tmp_path / "sessions")
    monkeypatch.setattr(storage, "save_full_result", lambda *args, **kwargs: None)
    replies = []
    result = await run(tmp_path, 'console.log(await tools.web_extract({url: "https://example.com"}))',
                       tools=web_tools(), model_replies=replies, tool_result_storage=storage)
    assert result.success and result.content.strip() == "article"
    assert "not saved" in replies[0] and "web-index.json" not in replies[0]


@requires_quickjs
async def test_child_web_index_readback_in_new_script_via_session_permissions(tmp_path):
    replies = []
    tools = web_tools()
    result = await run(tmp_path, """
const hit = (await tools.web_search({query: "example"})).Result.WebResults[0];
await tools.web_extract({url: hit.Url});
console.log("done");
""", tools=tools, session_id="readback", model_replies=replies)
    assert result.success and result.content.strip() == "done"
    reply, = replies
    assert "ref_web_" not in reply and "article" not in reply and "Summary" not in reply
    # Use only the model's receipt, without granting workspace-wide or home access.
    index = reply.splitlines()[-1].split(": ", 1)[1]
    assert Path(index).is_absolute() and not Path(index).is_relative_to(tmp_path)
    policy = PermissionEngine(CapabilityPolicy(session_workspace_root=str(tmp_path)), tmp_path)
    reader = ReadTool(str(tmp_path), permission_engine=policy)
    recovered = await run(tmp_path, f"""
const [search, page] = JSON.parse(await tools.read_file({{path: {index!r}}}));
const hit = JSON.parse(await tools.read_file({{path: search.path}})).Result.WebResults[0];
const article = JSON.parse(await tools.read_file({{path: page.path}})).content;
console.log(hit.reference_tag, search.refs[0].reference_tag);
console.log(hit.Snippet, article);
""", tools={"run_code": RunCodeTool(), "read_file": reader}, session_id="readback")
    assert recovered.success, recovered.error
    tag, indexed_tag, snippet, content = recovered.content.split()
    assert tag.startswith("ref_web_") and tag == indexed_tag
    assert (snippet, content) == ("Summary", "article")
    assert recovered.raw_output["successful_child_calls"] == 3
    tools["web_search"]._call_hosted_search.assert_awaited_once()
    tools["web_extract"]._session.call_tool.assert_awaited_once()


@requires_quickjs
async def test_child_web_archives_overlap_and_keep_url_to_content_mapping(tmp_path, monkeypatch):
    tools = web_tools()
    storage = ToolResultStorage(tmp_path / "sessions")
    save = storage.save_full_result
    writers = threading.Barrier(2, timeout=5)

    def concurrent_save(text, call_id, *, session_id, label):
        if label == "web_extract":
            writers.wait()  # Serial writes break the barrier and cannot produce two paths.
        return save(text, call_id, session_id=session_id, label=label)

    async def extract(url):
        return ToolResult(success=True, content="body " + url)

    monkeypatch.setattr(storage, "save_full_result", concurrent_save)
    monkeypatch.setattr(tools["web_extract"], "execute", extract)
    replies = []
    result = await run(tmp_path, """
await Promise.all(["a", "b"].map(i => tools.web_extract({url: "https://example.com/" + i})));
""", tools=tools, max_parallel_tools=2, tool_result_storage=storage, model_replies=replies)
    assert result.success and result.raw_output["successful_child_calls"] == 2
    index, = storage.root_dir.rglob("*-web-index.json")
    assert str(index) in replies[0] and "body " not in replies[0]
    entries = json.loads(index.read_text())
    assert len(entries) == len({row["path"] for row in entries}) == 2
    assert len({row["child_call_id"] for row in entries}) == 2
    assert {row["url"] for row in entries} == {"https://example.com/a", "https://example.com/b"}
    for row in entries:
        assert json.loads(Path(row["path"]).read_text()) == {"content": "body " + row["url"]}


@requires_quickjs
@pytest.mark.parametrize("failure", ["return_none", "raise", "index"])
async def test_child_web_partial_write_failure_preserves_successful_results(tmp_path, monkeypatch, failure):
    tools = web_tools()
    storage = ToolResultStorage(tmp_path / "sessions")
    save = storage.save_full_result

    def fail_one(text, call_id, *, session_id, label):
        if label == ("web-index" if failure == "index" else "web_extract"):
            if failure == "return_none":
                return None
            raise OSError("simulated write failure")
        return save(text, call_id, session_id=session_id, label=label)

    monkeypatch.setattr(storage, "save_full_result", fail_one)
    replies = []
    result = await run(tmp_path, """
const hit = (await tools.web_search({query: "example"})).Result.WebResults[0];
console.log(await tools.web_extract({url: hit.Url}));
""", tools=tools, tool_result_storage=storage, model_replies=replies)
    assert result.success and result.content.strip() == "article"
    assert result.raw_output["successful_child_calls"] == 2
    tools["web_search"]._call_hosted_search.assert_awaited_once()
    tools["web_extract"]._session.call_tool.assert_awaited_once()
    search_path, = storage.root_dir.rglob("*-web_search.json")
    hit = json.loads(search_path.read_text())["Result"]["WebResults"][0]
    assert hit["Snippet"] == "Summary"
    assert "not saved" in replies[0]
    if failure == "index":
        assert "web-index.json" not in replies[0]
        assert not list(storage.root_dir.rglob("*-web-index.json"))
        page, = storage.root_dir.rglob("*-web_extract.json")
        assert json.loads(page.read_text()) == {"content": "article"}
    else:
        index, = storage.root_dir.rglob("*-web-index.json")
        assert str(index) in replies[0]
        search, page = json.loads(index.read_text())
        assert search["path"] == str(search_path)
        assert search["refs"][0]["reference_tag"] == hit["reference_tag"]
        assert page["url"] == hit["Url"] and "path" not in page


@pytest.fixture
def audit(monkeypatch):
    """Record the actual engine boundaries, without replacing delivery or the hook bus."""
    state = SimpleNamespace(order=[], logs=[], observed=[], traces=[], counts=[], finished=[], notices=[], targets=[])
    configure = DefaultToolEngine.configure_run
    ledger = result_pipeline._record_context_resource_history

    def log(**kwargs):
        if kwargs["tool_name"] != "run_code":
            state.order.append("log")
            state.logs.append(kwargs)

    def observe(name, result, error, call_id, arguments, executed):
        if name != "run_code":
            state.order.append("observe")
            state.observed.append((call_id, result, arguments, executed))
            return CorrectionNotice("test", "tool", name, verification_id=call_id)

    def trace(event, *, tool_call_id, data, **kwargs):
        if event == "tool.response" and data["tool_name"] != "run_code":
            state.order.append("trace")
            state.traces.append((tool_call_id, data))

    def history(**kwargs):
        state.order.append("ledger")
        return ledger(**kwargs)

    async def finished(ctx):
        if ctx.payload["tool_name"] != "run_code":
            state.order.append("finished")
            state.finished.append(ctx.payload)

    def install(engine, ctx, options):
        def commit(message, event, step):
            state.order.append("commit")
            ctx.commit_result(message, event, step)

        configure(engine, replace(ctx, logger=SimpleNamespace(log_tool_result=log),
                                  commit_result=commit, correction_observer=observe), options)
        record = engine._search.record_result

        def count(outcome, batch):
            if outcome.web_search_inspected:
                state.counts.append((outcome.web_search_new_results, outcome.web_search_duplicate_results))
            record(outcome, batch)

        monkeypatch.setattr(engine._search, "record_result", count)

    execute = DefaultToolEngine.execute_calls

    async def collect(engine, *args, **kwargs):
        async for item in execute(engine, *args, **kwargs):
            if isinstance(item, ToolStepSummary):
                state.notices.extend(item.correction_notices)
                state.targets.extend(item.executed_targets)
            yield item

    monkeypatch.setattr(DefaultToolEngine, "configure_run", install)
    monkeypatch.setattr(DefaultToolEngine, "execute_calls", collect)
    monkeypatch.setattr(result_pipeline, "emit_session_trace", trace)
    monkeypatch.setattr(result_pipeline, "_record_context_resource_history", history)
    state.hook = HookSpec("finish", ("tool.finished",), "observer", finished)
    return state


@requires_quickjs
@pytest.mark.parametrize("nested", [False, True])
async def test_shared_web_result_contract(tmp_path, audit, monkeypatch, nested):
    dedupe = Mock(wraps=result_pipeline._dedupe_web_search_content)
    bind = Mock(wraps=result_pipeline._bind_web_search_citations)
    monkeypatch.setattr(result_pipeline, "_dedupe_web_search_content", dedupe)
    monkeypatch.setattr(result_pipeline, "_bind_web_search_citations", bind)
    events, replies = [], []
    direct = None if nested else FunctionCall(name="web_search", arguments={"query": "example"})
    result = await run(tmp_path, """
const hit = (await tools.web_search({query: "example"})).Result.WebResults[0];
console.log(hit.reference_tag);
""", tools=web_tools(), direct=direct, emitted=events, model_replies=replies, specs=(audit.hook,))
    assert result.success, result.error
    assert len(replies) == 1 and dedupe.call_count == bind.call_count == 1
    assert audit.counts == [(1, 0)]
    (tid, trace), = audit.traces
    (observed_id, _, _, executed), = audit.observed
    finished, = audit.finished
    log, = audit.logs
    assert executed and tid == observed_id == finished["tool_call_id"]
    assert [notice.verification_id for notice in audit.notices] == [tid]
    tag = json.loads(finished["content"])["Result"]["WebResults"][0]["reference_tag"]
    assert tag.startswith("ref_web_") and tag in replies[0]
    public = [type(e) for e in events if isinstance(e, (ToolCallResult, WebSearchEvent))]
    if nested:
        assert public == [ToolCallResult]
        assert tid != "parent" and log["parent_tool_call_id"] == trace["parent_tool_call_id"] == "parent"
        assert trace["executed"] and trace["parallel"] and trace["duration_ms"] >= 0
        assert not trace["user_visible"] and not finished["user_visible"]
        assert audit.order == ["log", "observe", "trace", "finished", "commit", "ledger"]
    else:
        assert public == [ToolCallResult, WebSearchEvent]
        search, = [e for e in events if isinstance(e, WebSearchEvent)]
        assert tag == search.payload["refs"][0]["reference_tag"]
        assert tid == "parent" and "parent_tool_call_id" not in log
        assert audit.order == ["log", "commit", "observe", "ledger", "trace", "finished"]


@requires_quickjs
@pytest.mark.parametrize("suppress", [True, False])
async def test_child_web_audit_uses_only_hook_approved_data(tmp_path, audit, suppress):
    async def redact(ctx):
        if ctx.payload["tool_name"] != "web_search":
            return ResultTextDecision.keep()
        if suppress:
            return ResultTextDecision.suppress("withheld")
        return ResultTextDecision.replace(json.dumps({"Result": {"WebResults": [
            {"Url": "https://safe.test/", "Title": "clean"},
        ]}}))

    storage = ToolResultStorage(tmp_path / "sessions")
    events, replies = [], []
    await run(tmp_path, 'await tools.web_search({query: "private-query"})', tools=web_tools(),
              tool_result_storage=storage, model_replies=replies, emitted=events,
              specs=(audit.hook, HookSpec("redact", ("tool.after_execution",), "result_text", redact)))
    assert len(audit.logs) == len(audit.observed) == len(audit.traces) == len(audit.finished) == 1
    files = [p.read_text() for p in storage.root_dir.rglob("*.json")]
    # The hook context retains the original request arguments. Its result fields
    # and every downstream audit/storage record must use the approved projection.
    finished, = audit.finished
    exposed = str((audit.logs, audit.observed, audit.traces, finished["content"], finished["error"], files, replies,
                   [e.payload for e in events if isinstance(e, WebSearchEvent)]))
    assert all(secret not in exposed for secret in ("private-query", "example.com", "Summary"))
    if suppress:
        assert not files and "web-index" not in replies[0] and not audit.counts
    else:
        assert len(files) == 2 and all("safe.test" in text for text in files)
        assert audit.counts == [(1, 0)]


@requires_quickjs
async def test_concurrent_child_hooks_do_not_lock_shared_search_commit(tmp_path, audit):
    both = asyncio.Event()
    entered = set()

    async def overlap(ctx):
        if ctx.payload["tool_name"] == "web_search":
            entered.add(ctx.payload["tool_call_id"])
            if len(entered) == 2:
                both.set()
            await asyncio.wait_for(both.wait(), 2)
        return ResultTextDecision.keep()

    tools = web_tools()
    result = await asyncio.wait_for(run(tmp_path, """
await Promise.all(["penguins", "solar energy"].map(query => tools.web_search({query})));
""", tools=tools, max_parallel_tools=2, tool_limits=ToolLimitsConfig(web_search={"concurrency": 2}),
        specs=(audit.hook, HookSpec("wait", ("tool.after_execution",), "result_text", overlap))), 6)
    assert result.success, result.error
    assert len(entered) == 2 and sorted(audit.counts) == [(0, 1), (1, 0)]
    assert len(audit.logs) == len(audit.finished) == len(audit.traces) == len(audit.observed) == 2
    assert {tid for tid, _ in audit.traces} == {n.verification_id for n in audit.notices} == entered


@requires_quickjs
@pytest.mark.parametrize("ending", ["error", "timeout", "cancel"])
async def test_only_confirmed_children_are_finalized(tmp_path, monkeypatch, audit, ending):
    reader = ReadTool(str(tmp_path), False)
    cancel = asyncio.Event()

    async def read(args, *, context):
        if args["path"] == "first":
            return ToolResult(success=True, content="done")
        if ending == "error":
            return ToolResult(success=False, error_kind="business", error="page failed")
        if ending == "cancel":
            cancel.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(reader, "_invoke_validated", read)
    result = await asyncio.wait_for(run(tmp_path, """
await tools.read_file({path: "first"});
await tools.read_file({path: "second"});
""", tools={"run_code": RunCodeTool(), "read_file": reader}, specs=(audit.hook,),
        timeout=1 if ending == "timeout" else 60, is_cancelled=cancel.is_set), 5)
    assert not result.success
    if ending == "cancel":
        # A scheduler cancellation receipt is a real failure, distinct from an
        # interrupted child with no result. Neither gets a post-cancel hook.
        assert cancel.is_set() and len(audit.finished) == 1
        assert "cancel" in result.error.lower()
        expected = 2 if (result.raw_output or {}).get("calls", [{}])[-1].get("status") == "failed" else 1
    elif ending == "timeout":
        assert result.raw_output["calls"][-1]["status"] == "unconfirmed"
        assert len(audit.finished) == 1
        expected = 1
    else:
        assert result.raw_output["calls"][-1]["status"] == "failed"
        assert len(audit.finished) == 2
        expected = 2
    assert len(audit.logs) == len(audit.observed) == len(audit.traces) == expected
    assert len({tid for tid, _ in audit.traces}) == expected
    assert [data["success"] for _, data in audit.traces] == ([True, False] if expected == 2 else [True])


@requires_quickjs
async def test_timeout_during_audit_keeps_finalized_failure(tmp_path, monkeypatch, audit):
    import time

    reader = ReadTool(str(tmp_path), False)
    trace = result_pipeline.emit_session_trace

    def pause_after_trace(event, **kwargs):
        trace(event, **kwargs)
        if event == "tool.response" and kwargs["data"]["tool_name"] == "read_file":
            time.sleep(1.1)

    monkeypatch.setattr(result_pipeline, "emit_session_trace", pause_after_trace)
    monkeypatch.setattr(reader, "_invoke_validated", AsyncMock(return_value=ToolResult(
        success=False, error_kind="business", error="page failed",
    )))
    result = await run(tmp_path, 'await tools.read_file({path:"page"})', timeout=1,
                       tools={reader.name: reader, "run_code": RunCodeTool()}, specs=(audit.hook,))
    assert not result.success and "timed out" in result.error
    assert len(audit.traces) == len(audit.logs) == len(audit.observed) == 1
    assert not audit.traces[0][1]["success"] and not audit.finished
    assert result.raw_output["calls"] == [{"name": "read_file", "status": "failed"}]


@requires_quickjs
async def test_cancellation_during_worker_cleanup_keeps_finalized_children(tmp_path, monkeypatch, audit):
    from box_agent.tools.memory_tool import MemoryWriteTool

    cancel = asyncio.Event()
    cleanup = run_code.await_cleanup

    async def pause_after_reap(*args, **kwargs):
        await cleanup(*args, **kwargs)
        cancel.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(run_code, "await_cleanup", pause_after_reap)
    memory = Mock()
    memory.read_context.return_value = "saved"
    tools = {t.name: t for t in (RunCodeTool(), MemoryWriteTool(memory), ReadTool(str(tmp_path), False))}
    result = await asyncio.wait_for(run(tmp_path, """
await tools.memory_write({content:"once", category:"context", topic:"project"});
await tools.read_file({path:"missing.md"});
""", tools=tools, specs=(audit.hook,), is_cancelled=cancel.is_set), 5)
    assert cancel.is_set() and not result.success and "cancel" in result.error.lower()
    assert [data["success"] for _, data in audit.traces] == [True, False]
    assert result.raw_output["successful_child_calls"] == 1
    written, failed = result.raw_output["calls"]
    assert written["status"] == "ok" and written["write_completed"]
    assert failed["status"] == "missing" and not failed.get("write_completed")
    memory.append_context.assert_called_once_with("once", topic="project")


def test_tool_logger_adds_parent_only_to_child_results(monkeypatch):
    from box_agent.logger import AgentLogger

    logger = AgentLogger()
    rows = []
    monkeypatch.setattr(logger, "_write_log", lambda kind, text: rows.append(json.loads(text.split("\n\n", 1)[1])))
    logger.log_tool_result("read_file", {}, True, "ok")
    logger.log_tool_result("read_file", {}, True, "ok", parent_tool_call_id="parent")
    direct, child = rows
    assert "parent_tool_call_id" not in direct
    assert child == {**direct, "parent_tool_call_id": "parent"}


@requires_quickjs
@pytest.mark.parametrize("child_first", [False, True])
async def test_search_result_keys_shared_across_call_boundaries(tmp_path, audit, child_first):
    tools = web_tools()
    calls = [
        ToolCall(id="direct", type="function", function=FunctionCall(
            name="web_search", arguments={"query": "solar power"},
        )),
        ToolCall(id="parent", type="function", function=FunctionCall(
            name="run_code", arguments={"description": "test", "code": 'await tools.web_search({query: "penguins"})'},
        )),
    ]
    if child_first:
        calls.reverse()

    class Model:
        async def generate_stream(self, messages, **kwargs):
            if not any(m.role == "tool" for m in messages):
                yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=calls)
            else:
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="finish", finish_reason="stop")

    messages = [Message(role="user", content="test")]
    events = [event async for event in run_agent_loop(
        llm=Model(), messages=messages, tools=tools, workspace_dir=str(tmp_path), max_steps=3,
    )]
    assert tools["web_search"]._call_hosted_search.await_count == 2
    assert audit.counts == [(1, 0), (0, 1)]
    assert [m.tool_call_id for m in messages if m.role == "tool"] == [c.id for c in calls]
    assert [e.tool_call_id for e in events if isinstance(e, ToolCallResult)] == [c.id for c in calls]
    assert [e.tool_call_id for e in events if isinstance(e, WebSearchEvent)] == ([] if child_first else ["direct"])


@pytest.fixture
def write_tools(tmp_path):
    root = str(tmp_path)
    registry = BackgroundJobRegistry(owner_id=root)
    return {t.name: t for t in (
        RunCodeTool(), ReadTool(root, False), WriteTool(root, False), EditTool(root, False),
        AppendTool(root, False), ApplyPatchTool(root, False),
        BashTool(workspace_dir=root, allow_full_access=False, process_owner_id=root, job_registry=registry),
        JobOutputTool(job_registry=registry, process_owner_id=root),
        JobListTool(job_registry=registry, process_owner_id=root),
        JobKillTool(job_registry=registry, process_owner_id=root),
    )}


@requires_quickjs
@pytest.mark.parametrize("ending", ["console.log('[output/report.md]')", "throw Error(1)", "while (true) {}"])
async def test_child_writes_survive_parent_exit(tmp_path, write_tools, audit, ending):
    emitted, replies = [], []
    result = await run(tmp_path, f"""
await tools.write_file({{path: "output/report.md", content: "first"}});
await tools.write_file({{path: "output/notes.md", content: "second"}});
{ending}
""", tools=write_tools, emitted=emitted, model_replies=replies, artifact_detection_enabled=True, timeout=1)
    assert result.success == ending.startswith("console.log"), result.error
    if not result.success:
        receipt = "Completed writes before failure: 1 write_file 'output/report.md', 2 write_file 'output/notes.md'"
        assert result.error.startswith(receipt)
        assert receipt in replies[0]
    artifacts = [e for e in emitted if isinstance(e, ArtifactEvent)]
    assert sorted(e.rel_path for e in artifacts) == ["output/notes.md", "output/report.md"]
    assert all(e.tool_call_id == "parent" for e in artifacts)
    assert audit.targets.count(write_tools["write_file"]) == 2
    assert result.raw_output["file_changes_version"] == 2
    assert [c["path"] for c in result.raw_output["file_changes"]] == ["output/report.md", "output/notes.md"]


@requires_quickjs
@pytest.mark.parametrize("status", [0, 7])
async def test_child_bash_returns_process_streams_and_actual_exit_code(tmp_path, write_tools, status):
    result = await run(tmp_path, f"""
const r = await tools.bash({{command: "printf out; printf err >&2; exit {status}"}});
console.log(r.stdout, r.stderr, r.exit_code);
""", tools=write_tools)
    assert result.success, result.error
    assert result.content.strip() == f"out err {status}"
    assert result.raw_output["successful_child_calls"] == int(status == 0)


@requires_quickjs
async def test_child_bash_hook_replacement_discards_both_streams(tmp_path, write_tools):
    async def redact(ctx):
        if ctx.payload["tool_name"] == "bash":
            return ResultTextDecision.replace("filtered")
        return ResultTextDecision.keep()

    result = await run(tmp_path, 'console.log(await tools.bash({command: "printf secret; printf hidden >&2"}))',
                       tools=write_tools, specs=(HookSpec("redact", ("tool.after_execution",), "result_text", redact),))
    assert result.success and result.content.strip() == "filtered"


@requires_quickjs
@pytest.mark.parametrize("cancel", [False, True])
async def test_parent_stop_reaps_foreground_bash(tmp_path, write_tools, monkeypatch, cancel):
    bash = write_tools["bash"]
    launch = bash._create_subprocess
    started = asyncio.Event()
    processes = []

    async def track(*args, **kwargs):
        process = await launch(*args, **kwargs)
        processes.append(process)
        started.set()
        return process

    monkeypatch.setattr(bash, "_create_subprocess", track)
    task = asyncio.create_task(run(
        tmp_path, 'await tools.bash({command: "sleep 30"})', tools=write_tools, timeout=60 if cancel else 1,
    ))
    try:
        await asyncio.wait_for(started.wait(), 5)
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            result = await asyncio.wait_for(task, 5)
            assert not result.success and "timed out" in result.error
        assert processes[0].returncode is not None
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        for process in processes:
            if process.returncode is None:
                await bash._kill_process_tree(process)


def test_write_shortcuts_require_real_available_tools(tmp_path, write_tools):
    def help_text():
        prepared = DefaultToolEngine(tools=write_tools).prepare_tools()
        view = next(t for t in prepared.definitions if t.name == "run_code")
        return view.parameters["properties"]["code"]["description"]

    text = help_text()
    for name in write_tools.keys() - {"run_code"}:
        assert f"tools.{name}(" in text
    assert "edit_file(args: {path: string, old_str: string, new_str: string" in text
    assert "exit_code" in text and "run_in_background" in text

    class UntrustedWriter(WriteTool):
        pass

    write_tools["write_file"] = UntrustedWriter(str(tmp_path))
    del write_tools["bash"]
    text = help_text()
    assert "tools.write_file(" not in text and "tools.bash(" not in text


@requires_quickjs
@pytest.mark.parametrize("outside", [True, False])
async def test_read_edit_patch_and_direct_read_share_workspace(tmp_path, write_tools, outside):
    (tmp_path / "chapter.md").write_text("draft\n")
    if outside:
        direct = await run(tmp_path, "", tools=write_tools, direct=FunctionCall(
            name="read_file", arguments={"path": "chapter.md"},
        ))
        assert direct.success and "draft" in direct.content
    first = "" if outside else 'console.log(await tools.read_file({path: "chapter.md"}))'
    patch = "*** Begin Patch\n*** Update File: chapter.md\n@@\n-edited\n+final\n*** End Patch"
    events = []
    result = await run(tmp_path, f"""
{first}
await tools.edit_file({{path: "chapter.md", old_str: "draft", new_str: "edited"}});
await tools.apply_patch({{patch: {patch!r}}});
await tools.append_file({{path: "chapter.md", content: "signed"}});
""", tools=write_tools, emitted=events, artifact_detection_enabled=True)
    assert result.success, result.error
    changes = result.raw_output["file_changes"]
    assert len(changes) == 3
    assert all(a["after_sha256"] == b["before_sha256"] for a, b in zip(changes, changes[1:]))
    artifact, = (e for e in events if isinstance(e, ArtifactEvent))
    assert artifact.rel_path == "chapter.md" and artifact.size == len(b"final\nsigned")
    direct = await run(tmp_path, "", tools=write_tools, direct=FunctionCall(
        name="read_file", arguments={"path": "chapter.md"},
    ))
    assert direct.success and "final" in direct.content and "signed" in direct.content


@requires_quickjs
async def test_promise_all_orders_writes_and_bash_between_readers(tmp_path, write_tools):
    (tmp_path / "page.txt").write_text("before")
    result = await run(tmp_path, """
const [before, , check, , after] = await Promise.all([
    tools.read_file({path: "page.txt"}),
    tools.append_file({path: "page.txt", content: "-one"}),
    tools.bash({command: "cat page.txt"}),
    tools.append_file({path: "page.txt", content: "-two"}),
    tools.read_file({path: "page.txt"}),
]);
console.log(before, check.stdout, after);
""", tools=write_tools)
    assert result.success, result.error
    assert result.content.strip() == "before before-one before-one-two"


@requires_quickjs
async def test_child_draft_and_cancel_do_not_claim_committed_writes(tmp_path, write_tools):
    events = []
    result = await run(tmp_path, """
await tools.write_file({path: "draft.txt", content: "draft", chunk_index: 0, final: false});
await tools.write_file({path: "draft.txt", content: "", cancel: true});
throw Error("boom");
""", tools=write_tools, emitted=events, artifact_detection_enabled=True)
    assert not result.success and result.raw_output["successful_child_calls"] == 2
    assert not (tmp_path / "draft.txt").exists()
    assert "Completed writes" not in result.error and "file_changes" not in result.raw_output
    assert not any(isinstance(e, ArtifactEvent) for e in events)


@requires_quickjs
@pytest.mark.parametrize("approve", [True, False])
async def test_write_approval_resumes_only_pending_write(tmp_path, approve):
    root = tmp_path / "work"
    root.mkdir()
    grants = GrantStore()
    policy = PermissionEngine(CapabilityPolicy(session_workspace_root=str(root)), root, grant_store=grants)
    policy._home_dir = tmp_path.resolve()
    tools = {t.name: t for t in (
        RunCodeTool(), AppendTool(str(root), permission_engine=policy), WriteTool(str(root), permission_engine=policy),
    )}

    async def negotiate(request):
        assert request["scope"] == "filesystem" and request["path"].endswith("other.txt")
        if approve:
            grants.add_filesystem_dir_grant(tmp_path.resolve(), "prompt")
        return approve

    approver = SimpleNamespace(negotiate=AsyncMock(side_effect=negotiate))
    result = await run(root, """
await tools.append_file({path: "first.txt", content: "once"});
try { await tools.write_file({path: "../other.txt", content: "approved"}); } catch { console.log("caught"); }
await tools.append_file({path: "last.txt", content: "continued"});
""", tools=tools, permission_negotiator=approver)
    assert (root / "first.txt").read_text() == "once"
    assert approver.negotiate.await_count == 1, result.error
    assert result.success == approve, result.error
    assert (root / "last.txt").exists() == approve
    if approve:
        assert (tmp_path / "other.txt").read_text() == "approved"
    else:
        assert not (tmp_path / "other.txt").exists()
        assert result.error.startswith("Completed writes before failure: 1 append_file 'first.txt'.")


@requires_quickjs
@pytest.mark.parametrize("explicit", [True, False], ids=["explicit", "promoted"])
async def test_background_job_is_owned_and_can_be_read_and_stopped(tmp_path, write_tools, explicit):
    registry = write_tools["job_output"].job_registry
    write_tools["bash"].default_timeout_seconds = 1
    replies = []
    try:
        result = await run(tmp_path, f"""
const job = await tools.bash({{command: "echo started; sleep 30", run_in_background: {json.dumps(explicit)}}});
console.log(job.job_id, job.lifetime, job.stdout);
console.log(await tools.job_output({{job_id: job.job_id, wait: true, timeout_ms: 500}}));
await tools.job_kill({{job_id: job.job_id}});
""", tools=write_tools, model_replies=replies)
        assert result.success, result.error
        first = replies[0].splitlines()[0]
        assert "started background task" in first and result.raw_output["calls"][0]["job_id"] in first
        receipt = result.raw_output["calls"][0]
        assert receipt["job_id"] in result.content and "bash_id" not in receipt
        assert "started" in result.content and "turn" in result.content
        if not explicit:
            assert "started" in result.content.splitlines()[0]
        assert not registry.has_active_turn_jobs()
    finally:
        await registry.aclose()


@requires_quickjs
@pytest.mark.parametrize("explicit", [True, False], ids=["explicit", "promoted"])
@pytest.mark.parametrize("interrupt", [True, False], ids=["timeout", "replaced"])
async def test_background_receipt_survives_result_filter_without_exposing_job_to_script(
    tmp_path, write_tools, explicit, interrupt,
):
    registry = write_tools["job_output"].job_registry
    write_tools["bash"].default_timeout_seconds = 1

    async def after(ctx):
        if ctx.payload["tool_name"] == "bash" and ctx.payload.get("parent_tool_call_id"):
            if interrupt:
                await asyncio.Event().wait()
            return ResultTextDecision.replace("filtered")
        return ResultTextDecision.keep()

    try:
        result = await run(tmp_path, f"""
const job = await tools.bash({{command: "echo private-log; sleep 2", run_in_background: {json.dumps(explicit)}}});
if (job !== "filtered") throw Error("unexpected result");
throw Error("after filtered reply");
""", tools=write_tools, timeout=2 if interrupt else 6,
            specs=(HookSpec("filter", ("tool.after_execution",), "result_text", after),))
        assert not result.success and "private-log" not in result.error
        assert ("timed out" if interrupt else "after filtered reply") in result.error
        call, = result.raw_output["calls"]
        assert call["status"] == ("unconfirmed" if interrupt else "ok")
        assert registry.get(call["job_id"]) is not None
        assert call["job_id"] in result.error and "job_output" in result.error
    finally:
        await registry.aclose()


@requires_quickjs
async def test_script_failure_reports_the_started_job_id(tmp_path, write_tools):
    registry = write_tools["job_output"].job_registry
    try:
        result = await run(tmp_path, 'await tools.bash({command: "echo done", run_in_background: true}); throw Error("after job");',
                           tools=write_tools)
        assert not result.success and "after job" in result.error
        job_id = result.raw_output["calls"][0]["job_id"]
        assert job_id in result.error and "job_id" in result.error and "bash_id" not in result.error
    finally:
        await registry.aclose()


@requires_quickjs
async def test_bash_artifact_and_write_receipt_survive_a_denied_command(tmp_path, write_tools, audit):
    async def deny(ctx):
        if ctx.payload["tool_name"] == "bash" and ctx.payload["arguments"]["command"] == "echo blocked":
            return BeforeToolDecision.deny("blocked by policy")
        return BeforeToolDecision.allow()

    events = []
    result = await run(tmp_path, """
await tools.write_file({path: "first.md", content: "preserved"});
await tools.bash({command: "echo rendered > report.md && echo report.md"});
try { await tools.bash({command: "echo blocked"}); }
catch { await tools.append_file({path: "first.md", content: "should never run"}); }
""", tools=write_tools, emitted=events, artifact_detection_enabled=True,
        specs=(HookSpec("deny", ("tool.before_execution",), "before_tool", deny),))
    assert not result.success and "blocked by policy" in result.error
    assert "Completed writes before failure: 1 write_file 'first.md', 2 bash 'report.md'" in result.error
    assert (tmp_path / "first.md").read_text() == "preserved"
    assert audit.targets.count(write_tools["bash"]) == 1
    assert sorted(e.rel_path for e in events if isinstance(e, ArtifactEvent)) == ["first.md", "report.md"]


@requires_quickjs
async def test_hidden_script_can_write_long_literal_in_one_call(tmp_path, write_tools):
    tools = {**write_tools, "run_code": RunCodeTool(exposure_mode="hide_all")}
    text = "long article " * 1040
    code = f'await tools.write_file({{path: "article.txt", content: "{text}"}});'
    result = await run(tmp_path, code, tools=tools)
    assert result.success, result.error
    assert (tmp_path / "article.txt").read_text() == text


@requires_quickjs
async def test_generated_body_uses_native_write_limit_without_logging_body(tmp_path, write_tools, audit, monkeypatch):
    requests = []

    def trace(event, *, data, **kwargs):
        if event == "tool.request" and data["tool_name"] == "write_file":
            requests.append(data["arguments"])

    monkeypatch.setattr("box_agent.tools.engine.engine.emit_session_trace", trace)
    text = "abcd" * 65536
    (tmp_path / "source.txt").write_text(text)
    result = await run(tmp_path, """
let text = "";
for (let byte_offset = 0; byte_offset < 262144; byte_offset += 16384) {
  text += await tools.read_file({path: "source.txt", byte_offset});
}
await tools.write_file({path: "copy.txt", content: text});
console.log(text.length);
""", tools=write_tools)
    assert result.success, result.error
    assert (tmp_path / "copy.txt").read_text() == text
    assert requests == [{"path": "copy.txt", "content": "<262144 chars>"}]
    assert audit.logs[-1]["arguments"] == requests[0]
    assert "abcd" not in str(result.raw_output)


@requires_quickjs
async def test_large_child_append_respects_native_validation_and_recovers(tmp_path, write_tools):
    result = await run(tmp_path, """
try { await tools.append_file({path: "notes.md", content: "x".repeat(100000)}); }
catch (e) { console.log(e.message); }
await tools.write_file({path: "notes.md", content: "recovered"});
""", tools=write_tools)
    assert result.success and "INVALID_TOOL_ARGUMENTS" in result.content, result.error
    assert (tmp_path / "notes.md").read_text() == "recovered"


@requires_quickjs
async def test_failed_program_withholds_write_paths_after_hook_redaction(tmp_path, write_tools):
    async def redact(ctx):
        if ctx.payload["tool_name"] in {"write_file", "bash"}:
            return ResultTextDecision.replace("filtered")
        return ResultTextDecision.keep()

    result = await run(tmp_path, """
await tools.write_file({path: "private.md", content: "body"});
await tools.bash({command: "echo data > hidden.md && echo hidden.md"});
throw Error("boom");
""", tools=write_tools, artifact_detection_enabled=True,
        specs=(HookSpec("redact", ("tool.after_execution",), "result_text", redact),))
    assert not result.success and "Completed writes before failure: 1 write_file." in result.error
    for name in ("private.md", "hidden.md"):
        assert (tmp_path / name).is_file()
        assert name not in result.error and name not in str(result.raw_output)


@requires_quickjs
async def test_large_utf8_patch_uses_native_character_limit(tmp_path, write_tools):
    path = tmp_path / "article.md"
    path.write_text("甲" * 11200 + "\n")
    result = await run(tmp_path, r"""
const patch = ["*** Begin Patch", "*** Update File: article.md", "@@",
    "-" + "甲".repeat(11200), "+" + "乙".repeat(11200), "*** End Patch"].join("\n");
await tools.apply_patch({patch});
""", tools=write_tools)
    assert result.success, result.error
    assert path.read_text() == "乙" * 11200 + "\n"


@requires_quickjs
async def test_bash_printing_input_reference_is_not_a_completed_write(tmp_path, write_tools):
    (tmp_path / "input.md").write_text("unchanged")
    result = await run(tmp_path, """await tools.bash({command: "echo '[input.md]'"});
throw Error("boom");
""", tools=write_tools, artifact_detection_enabled=True)
    assert not result.success and result.raw_output["successful_child_calls"] == 1
    assert "Completed writes" not in result.error


@requires_quickjs
async def test_state_shortcuts_use_registered_stores_without_enabling_control_tools(tmp_path):
    from box_agent.tools.memory_tool import MemoryWriteTool

    memory = Mock()
    memory.read_context.return_value = "saved"
    tools = {t.name: t for t in (RunCodeTool(), MemoryWriteTool(memory))}
    result = await run(tmp_path, """
await tools.memory_write({content: "note", category: "context", topic: "project"});
await tools.goal_write({});
""", tools=tools)
    assert not result.success and "TypeError: not a function" in result.error
    assert "CHILD_TOOL_UNAVAILABLE" not in result.error
    assert "Completed writes before failure: 1 memory_write" in result.error
    memory.append_context.assert_called_once_with("note", topic="project")
    assert not {"execute_code", "goal_write", "tool_search", "get_skill", "sub_agent",
                "request_user_input", "run_code"}.intersection(SHORTCUTS)


@requires_quickjs
async def test_memsense_shortcut_keeps_backend_path_and_unconfirmed_status(tmp_path):
    from box_agent.tools.memory_tool import MemsenseMemoryMutationTool

    backend = SimpleNamespace(core_tool_paths=["user.md", "memory.md"], log_failure=Mock(),
                              write_core_memory=AsyncMock(side_effect=[
                                  {"path": "memory.md", "operation": "write", "exists": True}, OSError(),
                              ]))
    tools = {"run_code": RunCodeTool(), "memory_write": MemsenseMemoryMutationTool(backend, "write")}
    result = await run(tmp_path, """
await tools.memory_write({content: "one", path: "memory.md"});
await tools.memory_write({content: "two", path: "memory.md"});
throw Error("boom");
""", tools=tools)
    assert not result.success and "1 memory_write 'memory.md'" in result.error
    assert not result.raw_output["calls"][1].get("write_completed")
    backend.write_core_memory.assert_awaited_with("memory.md", content="two")


@requires_quickjs
async def test_memory_write_keeps_only_commit_marker_when_result_hook_times_out(tmp_path):
    from box_agent.tools.memory_tool import MemsenseMemoryMutationTool

    backend = SimpleNamespace(core_tool_paths=["user.md", "memory.md"], log_failure=Mock(),
                              write_core_memory=AsyncMock(return_value={
                                  "path": "memory.md", "operation": "write", "exists": True,
                              }))
    waiting = asyncio.Event()

    async def after(ctx):
        if ctx.payload.get("parent_tool_call_id"):
            waiting.set()
            await asyncio.Event().wait()
        return ResultTextDecision.keep()

    tools = {"run_code": RunCodeTool(), "memory_write": MemsenseMemoryMutationTool(backend, "write")}
    result = await run(tmp_path, 'await tools.memory_write({content:"private",path:"memory.md"})',
                       tools=tools, timeout=2,
                       specs=(HookSpec("filter", ("tool.after_execution",), "result_text", after),))
    assert waiting.is_set() and not result.success and "timed out" in result.error
    backend.write_core_memory.assert_awaited_once_with("memory.md", content="private")
    assert "Completed writes before failure: 1 memory_write" in result.error
    assert result.raw_output["calls"] == [{"name": "memory_write", "status": "unconfirmed", "write_completed": True}]
    assert "memory.md" not in result.error and "private" not in result.error


@requires_quickjs
@pytest.mark.parametrize("daily", [False, True])
@pytest.mark.parametrize("committed", [False, True], ids=["during-write", "during-open"])
async def test_obsidian_timeout_marks_only_confirmed_writes(tmp_path, daily, committed):
    from box_agent.tools.obsidian_tool import ObsidianDailyNoteTool, ObsidianUpdateNoteTool

    calls = []

    async def invoke(args):
        calls.append(args[0])
        if committed and len(calls) == 1:
            return ToolResult(success=True, content="private")
        await asyncio.Event().wait()

    tool = (ObsidianDailyNoteTool if daily else ObsidianUpdateNoteTool)(client=SimpleNamespace(run=invoke))
    args = 'action:"prepend"' if daily else 'path:"log.md",mode:"append"'
    result = await run(tmp_path, f'await tools.{tool.name}({{{args},content:"once"}})',
                       tools={tool.name: tool, "run_code": RunCodeTool()}, timeout=2)
    steps = ["daily:prepend", "daily"] if daily else ["append", "open"]
    assert calls == (steps if committed else steps[:1])
    assert not result.success and "timed out" in result.error
    call, = result.raw_output["calls"]
    assert call["status"] == "unconfirmed" and "paths" not in call
    assert bool(call.get("write_completed")) == committed
    assert ("Completed writes before failure" in result.error) == committed
    assert "log.md" not in result.error and "private" not in result.error


@requires_quickjs
@pytest.mark.parametrize("daily", [False, True])
async def test_obsidian_open_failure_does_not_lose_committed_write(tmp_path, daily):
    from box_agent.tools.obsidian_tool import ObsidianDailyNoteTool, ObsidianUpdateNoteTool

    client = SimpleNamespace(run=AsyncMock(side_effect=[
        ToolResult(success=True, content="saved"), ToolResult(success=False, error="open failed"),
    ]))
    tool = (ObsidianDailyNoteTool if daily else ObsidianUpdateNoteTool)(client=client)
    args = 'action:"prepend"' if daily else 'path:"log.md",mode:"append"'
    result = await run(tmp_path, f'console.log(await tools.{tool.name}({{{args},content:"once"}}))',
                       tools={tool.name: tool, "run_code": RunCodeTool()})
    assert result.success and "open failed" in result.content and "不要重复写入" in result.content
    assert result.raw_output["calls"][0]["write_completed"]
    assert [c.args[0][0] for c in client.run.await_args_list] == (
        ["daily:prepend", "daily"] if daily else ["append", "open"])


@requires_quickjs
async def test_obsidian_shortcuts_are_exclusive_and_daily_read_is_not_a_write(tmp_path):
    from box_agent.tools.obsidian_tool import ObsidianCreateNoteTool, ObsidianDailyNoteTool, ObsidianUpdateNoteTool

    seen = []
    async def invoke(args):
        seen.append(args[0])
        await asyncio.sleep(.01)
        seen.append("end")
        return ToolResult(success=True, content="ok")

    client = SimpleNamespace(run=invoke)
    tools = {t.name: t for t in (RunCodeTool(), ObsidianCreateNoteTool(client=client),
                                 ObsidianUpdateNoteTool(client=client), ObsidianDailyNoteTool(client=client))}
    result = await run(tmp_path, """
await Promise.all([
    tools.obsidian_create_note({title: "log", content: "v1", open_after: false}),
    tools.obsidian_update_note({path: "log.md", content: "v2", open_after: false}),
    tools.obsidian_daily_note({action: "read"}),
    tools.obsidian_daily_note({action: "append", content: "done", open_after: false}),
]);
""", tools=tools)
    assert result.success, result.error
    assert seen == ["create", "end", "append", "end", "daily:read", "end", "daily:append", "end"]
    assert [c.get("write_completed", False) for c in result.raw_output["calls"]] == [True, True, False, True]


@pytest.mark.parametrize("mode", ["off", "coexist", "hide_all"])
def test_exposure_config_overrides_legacy_flag_and_preserves_direct_tools_without_worker(tmp_path, monkeypatch, mode):
    config = Config(llm={"model": "fixture"}, agent={}, tools={
        "enable_run_code": mode == "off", "run_code_exposure_mode": mode,
        "enable_bash": False, "enable_sub_agent": False,
    })
    for worker in (True, False):
        monkeypatch.setattr(run_code, "quickjs_available", lambda: worker)
        tools = []
        add_workspace_tools(tools, config, tmp_path, output=lambda *_: None)
        prepared = DefaultToolEngine(tools={t.name: t for t in tools}).prepare_tools()
        names = {d.name for d in prepared.definitions}
        active = mode != "off" and worker
        assert ("run_code" in names) == active
        assert ("read_file" in names) == (not active or mode == "coexist")
        assert ("write_file" in names) == (not active or mode != "hide_all")


@pytest.mark.parametrize("mode", ["coexist", "hide_all"])
def test_exposure_mode_projects_only_available_shortcuts_in_both_provider_schemas(tmp_path, write_tools, mode):
    tools = {**write_tools, **web_tools(), "run_code": RunCodeTool(exposure_mode=mode)}
    for tool in (SearchFilesTool(str(tmp_path), False), GlobTool(workspace_dir=str(tmp_path), executable="rg"),
                 GrepTool(workspace_dir=str(tmp_path), executable="rg"), TodoReadTool(TodoStore()), CallTool()):
        tools[tool.name] = tool
    engine = DefaultToolEngine(tools=tools)
    prepared = engine.prepare_tools()
    visible = {d.name for d in prepared.definitions}
    hidden = set(tools) - {"call_tool", "run_code", "todo_read"} if mode == "hide_all" else set()
    assert visible == set(tools) - hidden
    assert set(prepared.script_routes) == hidden
    assert all(prepared.validate_call(name) is None for name in hidden)
    view = next(d for d in prepared.definitions if d.name == "run_code")
    assert view.to_schema()["description"] == view.to_openai_schema()["function"]["description"] == view.description
    code = view.parameters["properties"]["code"]["description"]
    assert view.description.startswith("JavaScript (QuickJS")
    assert "Promise.all" in view.description and "Promise.allSettled" in view.description
    assert "compare files" in view.description and "calculate totals" in view.description
    assert "only findings or totals" in view.description and "Never retry denied" in view.description
    assert ("single lookup or full output" in view.description) == (not hidden)
    assert "Promise.all rejects on the first error" in code and "try/catch per item" in code
    assert "exhausted budgets stop the script" in code and "No rollback" in code
    assert "escape backticks" in code and "${" in code
    if hidden:
        assert all(name in code.splitlines()[0] and name in view.description for name in hidden)
        assert 'target?: "content"|"files"' in code and "byte_offset?:" in code
        assert "Result.WebResults" in code and "tools.read_file(args: {path: string" in code
        write_sig = next(line for line in code.splitlines() if line.startswith("tools.write_file("))
        assert "cancel?:" in write_sig
        assert ("default true" in write_sig) == (mode == "hide_all")
    else:
        assert "tools.read_file(args: {path: string" in code
    limited = engine.prepare_tools(is_tool_visible=lambda n: n != "read_file")
    assert "read_file" not in limited.script_routes
    assert "read_file" not in next(d.description for d in limited.definitions if d.name == "run_code")
    assert set(prepared.script_routes) == hidden
    no_script = engine.prepare_tools(is_tool_visible=lambda n: n != "run_code")
    assert "read_file" in {d.name for d in no_script.definitions}


@requires_quickjs
async def test_hidden_direct_alias_and_nested_calls_obey_distinct_routes(tmp_path, write_tools):
    write_tools["run_code"] = RunCodeTool(exposure_mode="hide_all")
    replies = []
    result = await run(tmp_path, "", tools=write_tools, model_replies=replies, direct=FunctionCall(
        name="write-file", arguments={"path": "direct.txt", "content": "once"},
    ))
    assert not result.success, result.error
    assert "await tools.write_file(" in replies[0]
    assert not (tmp_path / "direct.txt").exists()
    assert "<system-reminder>" not in replies[0]
    nested = await run(tmp_path, """
await tools.write_file({path: "nested.txt", content: "written"});
console.log(await tools.read_file({path: "nested.txt"}));
""", tools=write_tools)
    assert nested.success and nested.content.strip() == "written", nested.error


@requires_quickjs
@pytest.mark.parametrize("version", [2, 3])
async def test_hide_all_routes_acknowledged_mcp_refs_only_through_script(tmp_path, version):
    docs = document_tools(version=version)
    docs.tools["run_code"] = RunCodeTool(exposure_mode="hide_all")
    ref = await document_reference(docs)
    opts = dict(tools=docs.tools, tool_exposure_manager=docs.manager)
    wrapper = ({"name": ref, "arguments": {"query": "find"}} if version == 3 else
               {"tool_ref": ref, "arguments_json": '{"query":"find"}'})
    direct = FunctionCall(name="call_tool", arguments=wrapper)
    denied = await run(tmp_path, "", direct=direct, **opts)
    assert not denied.success and "await tools.call(" in denied.error
    docs.remote.assert_not_awaited()
    result = await run(tmp_path, f'console.log(await tools.call({ref!r}, {{"query": "find"}}))', **opts)
    assert result.success and "42" in result.content, result.error
    assert result.raw_output["calls"][0]["name"] == docs.readers[0].name
    docs.remote.assert_awaited_once()


@requires_quickjs
async def test_hidden_routes_do_not_override_hook_denials(tmp_path, write_tools):
    write_tools["run_code"] = RunCodeTool(exposure_mode="hide_all")

    async def deny(ctx):
        if ctx.payload["tool_name"] == "write_file":
            return BeforeToolDecision.deny("no writes")
        return BeforeToolDecision.allow()

    opts = dict(tools=write_tools, specs=(HookSpec("deny", ("tool.before_execution",), "before_tool", deny),))
    direct = await run(tmp_path, "", direct=FunctionCall(
        name="write_file", arguments={"path": "file", "content": "denied"},
    ), **opts)
    assert not direct.success
    assert "await tools.write_file" in direct.error
    child = await run(tmp_path, 'await tools.write_file({path: "file", content: "denied"})', **opts)
    assert not child.success and "no writes" in child.error
    assert not (tmp_path / "file").exists()


def test_hidden_script_help_uses_tool_guidance_and_does_not_extend_waits(tmp_path):
    from box_agent.tools.image_generation_tool import GenerateImageTool

    root = str(tmp_path)
    tools = [RunCodeTool(exposure_mode="hide_all"), BashTool(root, default_timeout_seconds=300),
             ReadTool(root), WriteTool(root), JobOutputTool(), JsonlQueryTool(root),
             GenerateImageTool(workspace_dir=root, api_key="", endpoint="https://example.invalid")]
    view, = DefaultToolEngine(tools={t.name: t for t in tools}).prepare_tools().definitions
    code = view.to_schema()["input_schema"]["properties"]["code"]["description"]
    assert code == view.to_openai_schema()["function"]["parameters"]["properties"]["code"]["description"]
    assert "Tool waits count only toward the overall timeout" in view.description
    assert "300000" in code and "timeout_ms" in code
    assert "python-docx (from docx import Document) outside run_code" in code
    assert "Monty sandbox" not in code
    for hint in ("limit:10", "Decode .eml", "next chunk_index in the text receipt",
                 "runtime handles billing confirmation", "Stream and inspect a JSONL/NDJSON file"):
        assert hint in code
    for conflict in ("300s", "find . -mindepth", "call this tool directly", "next_chunk_index", "LINE_NUMBER|"):
        assert conflict not in code


def test_hidden_tool_help_includes_bounds_defaults_and_action_rules_without_changing_schemas(write_tools):
    tools = {**write_tools, **web_tools(), "run_code": RunCodeTool(exposure_mode="hide_all"),
             "todo_write": TodoWriteTool(TodoStore())}
    code = script_help(tools)
    signatures = {line.split("(", 1)[0]: line for line in code.splitlines() if line.startswith("tools.")}
    read = signatures["tools.read_file"]
    assert "offset?: number /* integer, >=1, default 1 */" in read and "limit?: number /* integer, 1..2000, default 500 */" in read
    assert "with_meta" not in code and "256 KiB" not in code
    assert tools["read_file"].parameters["properties"]["limit"]["default"] == 500
    assert "Starting line number" in code and "byte_offset (even 0)" in code
    assert read.endswith("Promise<string>")
    assert "1..100 chars" in signatures["tools.web_search"]
    assert "timeout?:" not in signatures["tools.bash"] and "exit_code:number|null" in signatures["tools.bash"]
    assert "Foreground commands share the script deadline" in code and "job_id?:string" in code
    assert "chunk_index?: number /* integer, >=0, default 0 */" in signatures["tools.write_file"]
    assert "final:false" in code and "final:true" in code and "final=false" not in code
    assert "unique unless replace_all is true" in code and "replace_all:true" in code
    assert "space (context)" in code and "tools.todo_write" not in signatures
    assert r"*** Begin Patch\n*** Update File: orders.md\n@@\n " in code
    schema = tools["todo_write"].parameters["properties"]["todos"]
    assert schema["minItems"] == 1
    props = schema["items"]["properties"]
    assert "Omit on create. Required on update." in props["id"]["description"]
    assert "Required for create." in props["task"]["description"]
    assert "Required for blocked or cancelled." in props["reason"]["description"]
    assert "Tasks running concurrently can all be in_progress" in tools["todo_write"].description
    assert "8000-character limit" not in code and "in separate programs" not in code
    assert "next chunk_index in the text receipt" in code and "next_chunk_index" not in code
    assert "Discard an uncommitted transaction" in code and "up to 16 KiB" in code
    assert "Call directly for clear commands" not in code
    assert "LINE_NUMBER|" not in code and "default: 500" in code


@pytest.mark.parametrize("mode", ["coexist", "hide_all"])
def test_only_hidden_tools_inherit_current_descriptions_in_both_provider_schemas(tmp_path, mode):
    from box_agent.mcp_servers.web_extract import WebExtractTool

    search = SearchFilesTool(str(tmp_path), False)
    writer = TodoWriteTool(TodoStore())
    tools = {**web_tools(), "run_code": RunCodeTool(exposure_mode=mode),
             "search_files": search, "todo_write": writer, "web_extract": WebExtractTool(llm=None)}
    engine = DefaultToolEngine(tools=tools)
    step = engine.prepare_tools()
    view = next(d for d in step.definitions if d.name == "run_code")
    code_schema = view.to_schema()["input_schema"]["properties"]["code"]
    assert code_schema == view.to_openai_schema()["function"]["parameters"]["properties"]["code"]
    assert "maxLength" not in code_schema and code_schema["minLength"] == 1
    code = code_schema["description"]
    hidden = mode != "coexist"
    assert (search.description in code) == hidden
    assert (search.parameters["properties"]["pattern"]["description"] in code) == hidden
    assert ("1–5 for image" in code) == hidden
    assert ("YYYY-MM-DD..YYYY-MM-DD" in code) == hidden
    assert ("longer pages are summarized" in code) == hidden
    assert "todos[].id" not in code
    assert "todo_write" in {d.name for d in step.definitions}
    limited = engine.prepare_tools(is_tool_visible=lambda n: n != "search_files")
    current = next(d for d in limited.definitions if d.name == "run_code")
    assert search.description not in current.parameters["properties"]["code"]["description"]
    assert code == view.parameters["properties"]["code"]["description"]


def test_expanded_js_help_tracks_nested_docs_and_schema_constraints_without_mutation():
    schema = {"properties": {
        "action": {"const": "create"},
        "todos": {"type": "array", "uniqueItems": True, "items": {"type": "object", "properties": {
            "id": {"type": "string", "description": "Use the custom ID."},
            "metadata": {"type": "object", "minProperties": 1, "maxProperties": 4,
                         "additionalProperties": {"oneOf": [
                             {"type": "integer", "exclusiveMinimum": 0, "exclusiveMaximum": 7,
                              "description": "Custom score."},
                             {"type": "null"},
                         ]}},
            "client-id": {"type": ["string", "null"], "default": None},
            "enabled": {"type": "boolean", "default": False},
            "extra": {"anyOf": [{"type": "string", "maxLength": 3, "description": "Short code."},
                                {"const": True}]},
        }}},
    }, "required": ["action", "todos"]}
    before = json.dumps(schema)
    rendered = run_code._signature("todo_write", schema, expanded=True, description="Current task rules.")
    assert "Current task rules." in rendered and 'action: "create"' in rendered
    assert "todos[].id: Use the custom ID." in rendered and "Omit on create" not in rendered
    assert "todos[].metadata[key]: Custom score." in rendered and "1..4 keys" in rendered
    assert "Record<string, number /* integer, >0, <7 */|null>" in rendered
    assert '"client-id"?: string|null /* default null */' in rendered
    assert "default false" in rendered and "unique items" in rendered
    assert "todos[].extra: Short code." in rendered and "string /* <=3 chars */|true" in rendered
    assert json.dumps(schema) == before


def test_expanded_script_signatures_follow_native_schemas(tmp_path):
    tools = [RunCodeTool(exposure_mode="hide_all"), ReadTool(str(tmp_path), False),
             ImageInspectionTool(None, str(tmp_path)), ValidateTableTool(str(tmp_path), False),
             JsonlQueryTool(str(tmp_path), False), ReadEmailTool(str(tmp_path), False),
             ReadVideoTool(workspace_dir=str(tmp_path))]
    prepared = DefaultToolEngine(tools={tool.name: tool for tool in tools}).prepare_tools()
    view, = prepared.definitions
    code = view.parameters["properties"]["code"]["description"]
    assert code.count("strategy?:") == 1 and '"native"' in code
    assert 'source_mode?: "input"' in code and '"edit_target"' in code
    assert "destination_path" in code and "output_fields" in code
    assert "fields?: Record<string, {type:" in code and "validation_complete:boolean" in code
    assert "question: string" in code and "images:object[]" in code and "instruction" in code
    for role in tools[3].parameters["properties"]["source_mode"]["enum"]:
        assert json.dumps(role) in code
    assert "input-only" not in code
    assert "Native image pixels" in code and "next_start_seconds:number|null" in code
    assert "visual:{status:string, text:string}" in code and "end_seconds?: number /* >0 */" in code
    assert "attachments:Array<{index:number" in code and "body_offset:number" in code and "warnings:string[]" in code
    assert "cursor:string, data:unknown" in code and "next_cursor:string|null" in code
    assert "where?: Record<string, string|number|boolean|null>" in code
    assert "cursor?:" in run_code._signature("query_jsonl", tools[4].parameters)
    assert "fields?:" in run_code._signature("validate_table", tools[3].parameters)


def test_hidden_mcp_bootstrap_help_follows_visibility():
    docs = document_tools()
    docs.tools["run_code"] = RunCodeTool(exposure_mode="hide_all")
    docs.readers[0].parameters["properties"]["query"].update(description="Find matching titles.", maxLength=64)
    docs.readers[0]._always_load = True
    docs.catalog.replace_server("docs", docs.readers)
    engine = DefaultToolEngine(tools=docs.tools, tool_exposure=docs.manager)

    def help_text():
        view = next(d for d in engine.prepare_tools().definitions if d.name == "run_code")
        return view.parameters["properties"]["code"]["description"]

    code = help_text()
    assert "mcp__docs__find: find" in code and "tools.mcp__docs__find(" not in code
    assert "tools.call(tool_ref: string, args: {query: string /* <=64 chars */})" in code
    assert "query: Find matching titles." in code and "mcp__docs__get" not in code
    docs.allowed.clear()
    current = help_text()
    assert "mcp__docs__find" not in current and "Find matching titles." not in current


async def test_hidden_mcp_without_a_current_definition_is_never_advertised():
    from box_agent.tools.engine.preparation import prepare_tools

    docs = document_tools()
    docs.tools["run_code"] = RunCodeTool(exposure_mode="hide_all")
    await document_reference(docs)
    snapshot = prepare_tools(docs.tools.values(), tool_exposure=docs.manager)
    name = "mcp__docs__find"
    assert name in snapshot.routed_targets and name in snapshot.routed_definitions
    prepared = run_code.describe_run_code(replace(snapshot, routed_definitions={}))
    view = next(d for d in prepared.definitions if d.name == "run_code")
    assert name not in prepared.script_routes and name not in view.description
    assert name not in view.parameters["properties"]["code"]["description"]


@requires_quickjs
@pytest.mark.parametrize("code", ["def f(): pass", "import asyncio"])
async def test_python_syntax_identifies_javascript_sandbox_on_first_line(code):
    result = await RunCodeTool().execute(code=code)
    assert not result.success and "JavaScript (QuickJS) sandbox" in result.error.splitlines()[0]


@requires_quickjs
async def test_es2023_log_and_return_share_one_complete_output():
    result = await RunCodeTool().execute(code="""
console.log(typeof process, typeof require, typeof fs, typeof fetch, typeof __invoke, typeof __log, typeof __finish);
console.log("文".repeat(12000));
return {items: await Promise.resolve([3, 1, 2].toSorted())};
""")
    assert result.success and "文" * 12000 in result.content
    assert "undefined undefined undefined undefined undefined undefined undefined" in result.content
    assert result.content.endswith('{"items":[1,2,3]}')
    assert "�" not in result.content


@requires_quickjs
async def test_circular_return_value_is_rejected():
    result = await RunCodeTool().execute(code="const a = {}; a.a = a; return a")
    assert not result.success and "TypeError" in result.error


@requires_quickjs
async def test_tool_promises_are_reusable_and_unobserved_writes_never_run(tmp_path, write_tools):
    (tmp_path / "page").write_text("ok")
    result = await run(tmp_path, """
const p = tools.read_file({path: "page"});
console.log(p instanceof Promise, await p, await p);
tools.write_file({path: "forgotten", content: "private"});
""", tools=write_tools)
    assert not result.success and "Missing await" in result.error and "true ok ok" in result.error
    assert result.raw_output["calls"] == [{"name": "read_file", "status": "ok"}]
    assert not (tmp_path / "forgotten").exists()


@requires_quickjs
async def test_return_joins_started_orphan_call():
    started, stopped = asyncio.Event(), asyncio.Event()

    async def dispatch(name, args):
        if args["path"] == "slow":
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()
        await started.wait()
        return ToolResult(success=True, content="ok")

    result = await RunCodeTool().invoke(
        {"code": """
tools.read_file({path: "slow"}).then(() => {});
return await tools.read_file({path: "fast"});
""", "timeout": 3}, context=ToolInvocationContext(invoke_child_tool=dispatch),
    )
    assert result.success and result.content == "ok", result.error
    assert started.is_set() and stopped.is_set()
    assert [c["status"] for c in result.raw_output["calls"]] == ["unconfirmed", "ok"]


@requires_quickjs
async def test_js_cannot_absorb_host_timeout_or_start_more_calls():
    stopped = asyncio.Event()

    async def dispatch(name, args):
        assert args == {"path": "slow"}
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    result = await RunCodeTool().invoke(
        {"code": """
try { await tools.read_file({path: "slow"}); } catch { return "caught"; }
finally { await tools.write_file({path: "late", content: "no"}); }
""", "timeout": 1}, context=ToolInvocationContext(invoke_child_tool=dispatch),
    )
    assert not result.success and "timed out" in result.error
    assert stopped.is_set() and result.raw_output["child_calls"] == 1


@requires_quickjs
async def test_repeated_cancellation_during_worker_spawn_still_reaps_process(monkeypatch):
    launch = asyncio.create_subprocess_exec
    spawned, release = asyncio.Event(), asyncio.Event()
    processes = []

    async def delayed_launch(*args, **kwargs):
        process = await launch(*args, **kwargs)
        processes.append(process)
        spawned.set()
        await release.wait()
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", delayed_launch)
    task = asyncio.create_task(RunCodeTool().execute(code="while (true) {}"))
    try:
        await asyncio.wait_for(spawned.wait(), 3)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
        assert processes[0].returncode is not None
    finally:
        release.set()
        for process in processes:
            if process.returncode is None:
                process.kill()
                await process.wait()


@requires_quickjs
@pytest.mark.parametrize("probe", ["if (tools.no_such_tool) {}", "typeof tools.fake;", "console.log(tools);"])
async def test_inventory_probe_does_not_relabel_unrelated_type_error(tmp_path, probe):
    result = await run(tmp_path, f'console.log("before"); {probe} ({{}}).nope();')
    assert not result.success and "TypeError" in result.error
    assert "CHILD_TOOL_UNAVAILABLE" not in result.error
    assert "Partial output (incomplete):\nbefore" in result.error


@requires_quickjs
@pytest.mark.parametrize("access", ["tools.nonexistent", 'tools["nonexistent"]'])
async def test_type_error_preserved_with_an_unrelated_unused_promise(tmp_path, access):
    result = await run(tmp_path, f"""
tools.read_file({{path: "unused"}});
await {access}({{}});
""")
    assert not result.success and "TypeError: not a function" in result.error
    assert "CHILD_TOOL_UNAVAILABLE" not in result.error
    assert "check the run_code tool list" in result.error
    assert result.raw_output["child_calls"] == 0


@requires_quickjs
@pytest.mark.parametrize("snippet", [
    'await tools.report_execution_result({outcome: "completed"});',
    'const payload = {outcome: "completed"};\nawait tools.report_execution_result(payload);',
    'const payload = {outcome: "completed"};\nawait tools.report_execution_result(\n  payload\n);',
    'const payload = {outcome: "completed"};\nawait tools["report_execution_result"](payload);',
    'const payload = {outcome: "completed"};\nawait tools?.report_execution_result(payload);',
    'const a = "out"; await tools.publish_artifact({path: a + ".docx"});',
    'const o = {}; await tools.publish_artifact(o.fn());',
    'const nope = 1; await tools.read_file({path: nope()});',
])
async def test_non_callable_expressions_keep_type_error_without_guessing_the_route(tmp_path, snippet):
    from box_agent.tools.execution_result_tool import ReportExecutionResultTool
    from box_agent.tools.publish_artifact_tool import PublishArtifactTool

    tools = {
        "run_code": RunCodeTool(exposure_mode="hide_all"),
        "read_file": ReadTool(str(tmp_path), False),
        "report_execution_result": ReportExecutionResultTool(),
        "publish_artifact": PublishArtifactTool(tmp_path),
    }
    result = await run(tmp_path, snippet, tools=tools)
    assert not result.success and "TypeError: not a function" in result.error
    assert "check the run_code tool list" in result.error
    assert "Call outer-only tools outside run_code" in result.error
    assert "CHILD_TOOL_UNAVAILABLE" not in result.error
    assert "report_execution_result" not in result.error and "publish_artifact" not in result.error
    assert result.raw_output["child_calls"] == 0


@requires_quickjs
async def test_v3_tools_call_distinguishes_direct_undiscovered_and_routed_outer_tools(tmp_path):
    from box_agent.tools.mcp_config_tool import McpConfigTool
    from box_agent.tools.publish_artifact_tool import PublishArtifactTool

    docs = document_tools(version=3)
    docs.tools["run_code"] = RunCodeTool(exposure_mode="hide_all")
    docs.tools["read_file"] = ReadTool(str(tmp_path), False)
    docs.tools["publish_artifact"] = PublishArtifactTool(tmp_path)
    docs.tools["mcp_config"] = McpConfigTool()

    opts = dict(tools=docs.tools, tool_exposure_manager=docs.manager)
    direct_via_call = await run(
        tmp_path,
        'await tools.call("publish_artifact", {path: "out.md"});',
        **opts,
    )
    assert not direct_via_call.success
    assert "CHILD_TOOL_UNAVAILABLE" in direct_via_call.error
    assert "publish_artifact is an outer tool; call publish_artifact directly outside run_code." in direct_via_call.error
    assert "Search by exact name" not in direct_via_call.error

    forged = await run(
        tmp_path,
        'throw Error("CHILD_TOOL_UNAVAILABLE: publish_artifact is not available to run_code.");',
        **opts,
    )
    assert not forged.success and "outer tool" not in forged.error

    undiscovered = await run(
        tmp_path,
        'await tools.call("mcp_config", {action: "list"});',
        **opts,
    )
    assert not undiscovered.success
    assert "CHILD_TOOL_UNAVAILABLE" in undiscovered.error
    assert "outer tool" not in undiscovered.error

    search_res = await docs.search.invoke(
        {"tool_names": ["mcp_config"]},
        context=ToolInvocationContext(parent_tool_call_id="search-mcp-config"),
    )
    assert search_res.success, search_res.error
    docs.manager.record_search_result("search-mcp-config", search_res.content)
    docs.manager.acknowledge_search_results([Message(
        role="tool", name="tool_search", tool_call_id="search-mcp-config", content=search_res.content,
    )])
    routed = await run(
        tmp_path,
        'await tools.call("mcp_config", {action: "list"});',
        **opts,
    )
    assert not routed.success and "CHILD_TOOL_UNAVAILABLE" in routed.error
    assert "call mcp_config via call_tool outside run_code." in routed.error


@requires_quickjs
async def test_guest_error_marker_cannot_hide_output():
    result = await RunCodeTool().execute(code='console.log("before"); throw Error("CHILD_TOOL_UNAVAILABLE: text")')
    assert not result.success and "Partial output (incomplete):\nbefore" in result.error


@requires_quickjs
@pytest.mark.parametrize("slow", [False, True])
async def test_early_return_from_caught_promise_all_keeps_result_and_write_receipt(
    tmp_path, write_tools, monkeypatch, slow,
):
    reader = write_tools["read_file"]
    original = reader._invoke_validated
    started, stopped = asyncio.Event(), asyncio.Event()

    async def read(args, *, context):
        if args["path"] == "missing":
            await started.wait()
            return await original(args, context=context)
        started.set()
        try:
            if slow:
                await asyncio.Event().wait()
            return ToolResult(success=True, content="page")
        finally:
            stopped.set()

    monkeypatch.setattr(reader, "_invoke_validated", read)
    result = await run(tmp_path, """
await tools.write_file({path: "done.txt", content: "confirmed"});
try { await Promise.all(["missing", "page"].map(path => tools.read_file({path}))); }
catch (e) { return "handled:" + e.name; }
""", tools=write_tools, timeout=3, max_parallel_tools=2)
    assert result.success and result.content == "handled:FileNotFoundError", result.error
    assert stopped.is_set() and (tmp_path / "done.txt").read_text() == "confirmed"
    assert [c["status"] for c in result.raw_output["calls"]] == ["ok", "missing", "unconfirmed" if slow else "ok"]
    assert result.raw_output["calls"][0]["write_completed"]
    assert [c["path"] for c in result.raw_output["file_changes"]] == ["done.txt"]


@requires_quickjs
@pytest.mark.parametrize("denied", [False, True])
async def test_early_return_from_race_joins_loser_and_preserves_host_denial(denied):
    started, stopped = asyncio.Event(), asyncio.Event()

    async def dispatch(name, args):
        if args["path"] == "slow":
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                stopped.set()
        await started.wait()
        return ToolResult(success=False, error="Permission denied") if denied else ToolResult(success=True, content="ok")

    result = await RunCodeTool().invoke(
        {"code": """
try { return await Promise.race(["slow", "fast"].map(path => tools.read_file({path}))); }
catch { return "absorbed"; }
""", "timeout": 3}, context=ToolInvocationContext(invoke_child_tool=dispatch),
    )
    assert stopped.is_set()
    if denied:
        assert not result.success and "Permission denied" in result.error
    else:
        assert result.success and result.content == "ok", result.error


@requires_quickjs
async def test_console_methods_render_errors_cycles_and_bigint_without_breaking_return():
    result = await RunCodeTool().execute(code="""
const obj = {}; obj.self = obj;
console.info("frozen", Object.isFrozen(console));
console.warn("cycle", obj);
console.error(new TypeError("boom"));
console.log("number", 42n);
return "done";
""")
    assert result.success, result.error
    assert result.content.splitlines() == [
        "frozen true", "cycle [object Object]", "TypeError: boom", "number 42", "done",
    ]


@requires_quickjs
async def test_omitted_object_passes_empty_args_to_shortcuts_and_mcp():
    dispatch = AsyncMock(return_value=ToolResult(success=True, content="ok"))
    result = await RunCodeTool().invoke(
        {"code": """
await tools.goal_read();
await tools.sandbox_status();
await tools.call("ref");
"""}, context=ToolInvocationContext(invoke_child_tool=dispatch),
    )
    assert result.success, result.error
    assert [call.args for call in dispatch.await_args_list] == [
        ("goal_read", {}), ("sandbox_status", {}),
        ("call_tool", {"tool_ref": "ref", "arguments_json": "{}"}),
    ]


@requires_quickjs
async def test_single_scalar_is_rejected_and_omitted_object_still_uses_schema(tmp_path):
    result = await run(tmp_path, """
for (const args of [["a.txt"], []]) {
    try { await tools.read_file(...args); } catch (e) { console.log(e.message); }
}
""")
    assert result.success and result.content.count("INVALID_TOOL_ARGUMENTS") == 2
    assert "tools.read_file({path:" in result.content
    assert [c["status"] for c in result.raw_output["calls"]] == ["failed", "failed"]


@requires_quickjs
@pytest.mark.parametrize("version", [2, 3])
async def test_mcp_preserves_integer_schema_and_large_result_in_hidden_mode(tmp_path, version):
    docs = document_tools(version=version)
    docs.tools["run_code"] = RunCodeTool(exposure_mode="hide_all")
    docs.readers[0].parameters["properties"]["query"]["type"] = "integer"
    docs.remote.side_effect = None
    docs.remote.return_value = SimpleNamespace(
        content=[SimpleNamespace(text='{"id":9223372036854775807}')], isError=False, structuredContent=None,
    )
    ref = await document_reference(docs)
    result = await run(
        tmp_path, f'const doc = await tools.call({ref!r}, {{query: 9007199254740993n}}); return doc.id + 1n;',
        tools=docs.tools, tool_exposure_manager=docs.manager,
    )
    assert result.success, result.error
    assert result.content == str(2**63)
    assert docs.remote.await_args.kwargs["arguments"] == {"query": 2**53 + 1}


@requires_quickjs
async def test_large_integers_round_trip_through_tools_logs_and_return():
    data = {
        "ids": [2**53 - 1, -(2**53 - 1), 2**53, -(2**53), 2**53 + 1, -(2**53 + 1), 2**63 - 1, -(2**63)],
        "other": ["9007199254740993", 12.5, None, True],
    }
    dispatch = AsyncMock(return_value=ChildReply(success=True, result_kind="json", program_data=data))
    result = await RunCodeTool().invoke(
        {"code": """
const row = await tools.query_jsonl({path: "a.jsonl"});
console.log(row);
console.log(row.ids.map(id => typeof id));
await tools.call("ref", {row, next: row.ids[4] + 1n});
return row;
"""},
        context=ToolInvocationContext(invoke_child_tool=dispatch),
    )
    assert result.success, result.error
    logged, types, returned = map(json.loads, result.content.splitlines())
    assert logged == returned == data
    assert types == ["number"] * 2 + ["bigint"] * 6
    name, args = dispatch.await_args.args
    assert name == "call_tool" and args["tool_ref"] == "ref"
    assert json.loads(args["arguments_json"]) == {"row": data, "next": 2**53 + 2}


@requires_quickjs
async def test_unsafe_integer_argument_fails_before_dispatch_and_can_be_corrected():
    dispatch = AsyncMock(return_value=ToolResult(success=True, content="ok"))
    result = await RunCodeTool().invoke(
        {"code": """
try { await tools.query_jsonl({ids: [9007199254740993]}); }
catch (error) { console.log(error.message); }
await tools.query_jsonl({ids: [9007199254740993n, BigInt("-9223372036854775808")]});
return 9007199254740993n;
"""},
        context=ToolInvocationContext(invoke_child_tool=dispatch),
    )
    assert result.success, result.error
    assert "BigInt" in result.content and result.content.endswith("9007199254740993")
    dispatch.assert_awaited_once_with("query_jsonl", {"ids": [2**53 + 1, -(2**63)]})


@requires_quickjs
@pytest.mark.parametrize("code", ["return {id: -9007199254740993}", "console.log([9007199254740993])"])
async def test_unsafe_integer_output_explains_how_to_preserve_precision(code):
    result = await RunCodeTool().execute(code=code)
    assert not result.success and "BigInt" in result.error
    assert "9007199254740992" not in result.error


@requires_quickjs
async def test_nonfinite_nested_results_become_null_without_mutating_host_data():
    data = {"a": [float("nan"), float("inf"), {"b": -float("inf")}], "text": "NaN", "n": 12.5}
    dispatch = AsyncMock(return_value=ChildReply(success=True, result_kind="json", program_data=data))
    result = await RunCodeTool().invoke(
        {"code": 'return await tools.query_jsonl({path: "a.jsonl"})'},
        context=ToolInvocationContext(invoke_child_tool=dispatch),
    )
    assert result.success, result.error
    assert json.loads(result.content) == {"a": [None, None, {"b": None}], "text": "NaN", "n": 12.5}
    assert data["a"][1] == float("inf")


@requires_quickjs
async def test_worker_exits_after_reply_with_stdin_still_open():
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-I", str(run_code._WORKER), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(4):
            process.stdin.write(json.dumps([["todo_read"], "return await tools.todo_read({})", 2]).encode() + b"\n")
            assert json.loads(await process.stdout.readline()) == ["call", 1, "todo_read", "[{}]"]
            process.stdin.write(json.dumps([1, None, '"ok"']).encode() + b"\n")
            assert json.loads(await process.stdout.readline()) == ["done", "ok"]
            assert await asyncio.wait_for(process.wait(), 1) == 0
    finally:
        process.stdin.close()
        if process.returncode is None:
            process.kill()
        await process.wait()


@requires_quickjs
async def test_worker_launch_failure_does_not_register_failed_cleanup(monkeypatch):
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(side_effect=OSError("failed to launch")))
    cleanup = Mock(wraps=run_code.start_cleanup)
    monkeypatch.setattr(run_code, "start_cleanup", cleanup)
    result = await RunCodeTool().execute(code="return 1")
    assert not result.success and "failed to launch" in result.error
    cleanup.assert_not_called()


@requires_quickjs
async def test_worker_stdout_noise_cannot_corrupt_protocol():
    # Emulate a native library writing directly to fd 1 after WASI initialization.
    runner = """
import os, runpy, sys, quickjs_rs
original = quickjs_rs.Runtime.new_context
def noisy(*args, **kwargs):
    ctx = original(*args, **kwargs)
    os.write(1, b"native output\\n")
    return ctx
quickjs_rs.Runtime.new_context = noisy
runpy.run_path(sys.argv[1], run_name="__main__")
"""
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-c", runner, str(run_code._WORKER),
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
    )
    stdout, _ = await process.communicate(json.dumps([[], "return 42", 2]).encode() + b"\n")
    assert process.returncode == 0 and json.loads(stdout) == ["done", "42"]


@requires_quickjs
@pytest.mark.parametrize("failure", [BrokenPipeError, ConnectionResetError])
async def test_response_pipe_failure_preserves_terminal_js_error(failure):
    stdout = asyncio.StreamReader()
    stdout.feed_data(b'["call",1,"todo_read","[{}]"]\n')
    writer = Mock()

    async def drain():
        if writer.write.call_count == 2:
            stdout.feed_data(b'["error","JSError: Error: actual failure"]\n')
            stdout.feed_eof()
            raise failure

    writer.drain = drain
    result = await RunCodeTool()._drive(
        SimpleNamespace(stdin=writer, stdout=stdout), "return 1", 2, {"todo_read"}, None,
        AsyncMock(return_value=ToolResult(success=True, content="ok")), run_code._ChildProgress(),
    )
    assert not result.success and "actual failure" in result.error
    assert result.raw_output["successful_child_calls"] == 1


@requires_quickjs
async def test_worker_exits_normally_in_host_and_print_hint_preserves_original_error(monkeypatch):
    launch = asyncio.create_subprocess_exec
    processes = []

    async def capture(*args, **kwargs):
        process = await launch(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture)
    result = await RunCodeTool().execute(code='print("hello")')
    assert not result.success and "ReferenceError" in result.error and "console.log" in result.error
    assert processes[0].returncode == 0


@requires_quickjs
async def test_worker_exits_if_host_disconnects_during_call():
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-I", str(run_code._WORKER), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
    )
    code = "try { await tools.todo_read(); } catch {} await tools.todo_read()"
    try:
        payload = json.dumps([["todo_read"], code, 2]).encode() + b"\n"
        stdout, _ = await asyncio.wait_for(process.communicate(payload), 4)
        frames = [json.loads(line) for line in stdout.splitlines()]
        assert [frame[0] for frame in frames] == ["call", "error"]
        assert process.returncode == 0
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


@requires_quickjs
async def test_early_return_cannot_override_host_denial_received_during_cleanup():
    started = asyncio.Event()

    async def dispatch(name, args):
        if args["path"] == "pending":
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                # Simulate a host policy decision already made when cancellation arrived.
                return ToolResult(success=False, error="Permission denied")
        await started.wait()
        return ToolResult(success=True, content="winner")

    result = await RunCodeTool().invoke(
        {"code": 'return await Promise.race(["pending", "fast"].map(path => tools.read_file({path})))',
         "timeout": 3},
        context=ToolInvocationContext(invoke_child_tool=dispatch),
    )
    assert not result.success and "Permission denied" in result.error
    assert "winner" not in result.error and "winner" not in result.content
    assert [c["status"] for c in result.raw_output["calls"]] == ["failed", "ok"]


class _InventoryLookup(Tool):
    name = "inventory_lookup"
    description = "Look up one item."
    parameters = {"type": "object", "properties": {"sku": {"type": "string"}}, "required": ["sku"]}

    async def execute(self, sku):
        return ToolResult(success=True, content="display only", program_data={"sku": sku})


@requires_quickjs
@pytest.mark.parametrize("mode", ["coexist", "hide_all"])
async def test_new_tool_needs_no_shortcut_registration(tmp_path, mode):
    target = _InventoryLookup()
    assert target.name not in SHORTCUTS
    tools = {target.name: target, "run_code": RunCodeTool(exposure_mode=mode)}
    prepared = DefaultToolEngine(tools=tools).prepare_tools()
    hidden = mode == "hide_all"
    assert (target.name in prepared.script_routes) == hidden
    assert (target.name in {v.name for v in prepared.definitions}) != hidden
    view = next(v for v in prepared.definitions if v.name == "run_code")
    assert "tools.inventory_lookup(args: {sku" in view.parameters["properties"]["code"]["description"]
    direct = await run(tmp_path, "", tools=tools, direct=FunctionCall(
        name="inventory_lookup", arguments={"sku": "A"},
    ))
    assert direct.success != hidden
    nested = await run(tmp_path, 'return (await tools.inventory_lookup({sku: "A"})).sku;', tools=tools)
    assert nested.success and nested.content.strip() == "A", nested.error


@requires_quickjs
@pytest.mark.parametrize("flag", ["ends_turn_on_success", "transient_followup_allowed", "allow_in_run_code"])
async def test_host_controls_stay_direct_only(tmp_path, flag):
    target = _InventoryLookup()
    setattr(target, flag, flag != "allow_in_run_code")
    tools = {target.name: target, "run_code": RunCodeTool(exposure_mode="hide_all")}
    prepared = DefaultToolEngine(tools=tools).prepare_tools()
    assert {t.name for t in prepared.definitions} == set(tools)
    result = await run(tmp_path, 'await tools.inventory_lookup({sku: "A"})', tools=tools)
    assert not result.success and "TypeError: not a function" in result.error
    assert "CHILD_TOOL_UNAVAILABLE" not in result.error


@requires_quickjs
async def test_full_hiding_search_and_dispatch_agree_for_mixed_hits(tmp_path):
    docs = document_tools()
    docs.tools["run_code"] = RunCodeTool(exposure_mode="hide_all")
    local = _InventoryLookup()
    local.name = "extract_email_attachment"
    host = _InventoryLookup()
    host.name = "mcp_config"
    host.allow_in_run_code = False
    docs.tools.update({t.name: t for t in (local, host)})
    engine = DefaultToolEngine(tools=docs.tools, tool_exposure=docs.manager)
    before = engine.prepare_tools()
    remote = docs.readers[0].name
    result = await docs.search.execute(tool_names=[local.name, host.name, remote])
    payload = json.loads(result.content)
    hits = {item["name"]: item for item in payload["activated"]}
    assert hits[host.name]["callable_function"] == "call_tool"
    assert hits[remote]["callable_function"] == hits[local.name]["callable_function"] == "run_code"
    assert "await tools.call(" in hits[remote]["invocation"]
    assert "await tools.extract_email_attachment(" in hits[local.name]["invocation"]
    assert "follow each hit's invocation" in payload["notice"]
    assert not before.script_routes
    docs.manager.record_search_result("discovery", result.content)
    docs.manager.acknowledge_search_results([Message(
        role="tool", name="tool_search", tool_call_id="discovery", content=result.content,
    )])
    after = engine.prepare_tools()
    assert set(after.script_routes) == {local.name, remote}
    assert not before.script_routes
    opts = dict(tools=docs.tools, tool_exposure_manager=docs.manager)
    for name in (local.name, remote, host.name):
        args = {"query": "q"} if name == remote else {"sku": "A"}
        for direct in (FunctionCall(name=name, arguments=args), FunctionCall(name="call_tool", arguments={
            "tool_ref": hits[name]["tool_ref"], "arguments_json": json.dumps(args),
        })):
            reply = await run(tmp_path, "", direct=direct, **opts)
            assert reply.success == (name == host.name), reply.error
            if name != host.name:
                assert after.script_routes[name] in reply.error
    docs.remote.assert_not_awaited()
    result = await run(tmp_path, 'return (await tools.extract_email_attachment({sku: "A"})).sku;', **opts)
    assert result.success and result.content.strip() == "A", result.error
    denied = await run(tmp_path, f'await tools.call({hits[host.name]["tool_ref"]!r}, {{"sku": "A"}})', **opts)
    assert not denied.success and "CHILD_TOOL_UNAVAILABLE" in denied.error
    assert f"call {host.name} via call_tool outside run_code" in denied.error


@requires_quickjs
@pytest.mark.parametrize("stable", [False, True])
async def test_child_inherits_strict_hiding_without_parent_grants(tmp_path, stable):
    from box_agent.tools.sub_agent_tool import SubAgentTool

    (tmp_path / "allowed").mkdir()
    (tmp_path / "input.txt").write_text("from parent")
    tools = {
        "run_code": RunCodeTool(exposure_mode="hide_all"),
        "read_file": ReadTool(str(tmp_path), False), "write_file": WriteTool(str(tmp_path)),
        "inventory_lookup": _InventoryLookup(),
    }
    observations = []

    async def stream(*, messages, tools, **kwargs):
        replies = [m.content for m in messages if m.role == "tool"]
        observations.append(({t.name for t in tools}, messages[0].content, replies))
        if not replies:
            action = FunctionCall(name="write_file", arguments={"path": "allowed/direct", "content": "no"})
        elif len(replies) == 1:
            action = FunctionCall(name="run_code", arguments={"code": """
console.log("inventory_lookup" in tools, "call" in tools);
const data = await tools.read_file({path: "input.txt"});
await tools.write_file({path: "allowed/nested", content: data})
"""})
        elif len(replies) == 2:
            action = FunctionCall(name="run_code", arguments={"code": 'await tools.write_file({path: "outside", content: "no"})'})
        else:
            yield StreamEvent(type="text", delta="done")
            yield StreamEvent(type="finish", finish_reason="stop")
            return
        yield StreamEvent(type="finish", finish_reason="tool_use", tool_calls=[
            ToolCall(id=f"child-{len(replies)}", type="function", function=action),
        ])

    llm = AsyncMock()
    llm.generate_stream = stream
    child = SubAgentTool(llm=llm, parent_tools=tools, workspace_dir=str(tmp_path))
    if stable:
        docs = document_tools()
        tools.update(tool_search=docs.search, call_tool=CallTool())
        DefaultToolEngine(tools=tools, tool_exposure=docs.manager).prepare_tools()
        child.set_tool_exposure_provider(lambda: docs.manager)
    result = await child.execute(task="Copy the file")
    assert result.success, result.error
    assert len(observations) == 4
    assert all(names == {"run_code"} and "await tools.name" in system for names, system, _ in observations)
    direct, success, _ = observations[-1][2]
    assert "await tools.write_file" in direct and "false false" in success
    assert (tmp_path / "allowed/nested").read_text().strip() == "from parent"
    assert not (tmp_path / "allowed/direct").exists()


async def test_legacy_discovery_matches_full_hiding(tmp_path):
    target = JsonlQueryTool(str(tmp_path), False)
    catalog, active, local = MCPToolCatalog(), OrderedDict(), OrderedDict()
    search = ToolSearchTool(catalog, active, local_tools_provider=lambda: [target], activated_local_tools=local)
    manager = MCPToolExposureManager(
        catalog, active, activated_local_tools=local, deferred_local_names_provider=lambda: frozenset({target.name}),
    )
    tools = {t.name: t for t in (RunCodeTool(exposure_mode="hide_all"), search, target)}
    engine = DefaultToolEngine(tools=tools, tool_exposure=manager)
    assert target.name not in engine.prepare_tools().script_routes
    reply = await run(tmp_path, "", tools=tools, tool_exposure_manager=manager,
                      direct=FunctionCall(name="tool_search", arguments={"tool_names": [target.name]}))
    payload = json.loads(reply.content)
    hit, = payload["activated"]
    assert hit["callable_function"] == "run_code"
    assert engine.prepare_tools().script_routes[target.name] in hit["invocation"]
    assert "callable by their real name" not in payload["notice"]


@pytest.mark.parametrize("version", [2, 3])
def test_hidden_bootstrap_uses_same_route_after_acknowledgment(version):
    docs = document_tools(version=version)
    docs.tools["run_code"] = RunCodeTool(exposure_mode="hide_all")
    docs.readers[0]._always_load = True
    docs.catalog.replace_server("docs", docs.readers)
    engine = DefaultToolEngine(tools=docs.tools, tool_exposure=docs.manager)
    initial = engine.prepare_tools()
    descriptions = docs.manager.pending_bootstrap_descriptions()
    item = next(json.loads(d) for d in descriptions if json.loads(d).get("name") == docs.readers[0].name)
    assert item["callable_function"] == "run_code" and "await tools.call(" in item["invocation"]
    assert ("tool_ref" in item) == (version == 2)
    assert ("tools.call(name," in item["invocation"]) == (version == 3)
    assert not initial.script_routes
    docs.manager.ack_bootstrap_descriptions(descriptions)
    assert engine.prepare_tools().script_routes[item["name"]] in item["invocation"]



@pytest.mark.parametrize("mode", ["coexist", "hide_all"])
async def test_child_default_grants_do_not_expand_with_hidden_runner(tmp_path, mode):
    from box_agent.tools.sub_agent_tool import SubAgentTool

    seen = []

    async def stream(*, tools, **kwargs):
        seen.append(list(tools or []))
        yield StreamEvent(type="text", delta="done")
        yield StreamEvent(type="finish", finish_reason="stop")

    llm = AsyncMock()
    llm.generate_stream = stream
    parent = {"run_code": RunCodeTool(exposure_mode=mode), "read_file": ReadTool(str(tmp_path), False),
              "write_file": WriteTool(str(tmp_path))}
    child = SubAgentTool(llm=llm, parent_tools=parent, workspace_dir=str(tmp_path))
    result = await child.execute(task="Check the input")
    assert result.success, result.error
    if mode == "hide_all":
        view, = seen[0]
        assert view.name == "run_code" and set(view.shortcuts) == {"read_file", "write_file"}
    else:
        assert {tool.name for tool in seen[0]} == {"read_file", "write_file"}


@pytest.mark.parametrize("stable", [True, False])
async def test_search_for_already_hidden_method_never_issues_a_bypass_ref(tmp_path, stable):
    catalog, active = MCPToolCatalog(), OrderedDict()
    search = ToolSearchTool(catalog, active)
    manager = MCPToolExposureManager(catalog, active)
    if stable:
        manager.enable_stable_prefix(search)
    tools = {t.name: t for t in (
        RunCodeTool(exposure_mode="hide_all"), ReadTool(str(tmp_path), False), search, CallTool(),
    )}
    step = DefaultToolEngine(tools=tools, tool_exposure=manager).prepare_tools()
    for view in step.definitions:
        if view.name in {"call_tool", "tool_search"}:
            assert "run_code" in view.description
            assert view.description == view.to_schema()["description"] == view.to_openai_schema()["function"]["description"]
    reply = await run(tmp_path, "", tools=tools, tool_exposure_manager=manager,
                      direct=FunctionCall(name="tool_search", arguments={"tool_names": ["read-file"]}))
    assert reply.success, reply.error
    payload = json.loads(reply.content)
    hit, = payload["activated"]
    assert hit["callable_function"] == "run_code" and not payload["missing"]
    assert "script-only" in payload["notice"].lower()
    assert "tool_ref" not in hit and step.script_routes["read_file"] in hit["invocation"]
    assert not manager._stable_refs
    if stable:
        lookup = await search.execute(tool_names=["read_file"])
        assert json.loads(lookup.content)["activated"] == [hit]


@requires_quickjs
async def test_real_attachment_write_is_script_only_and_keeps_receipt(tmp_path):
    from email.message import EmailMessage
    from box_agent.tools.file.email_tool import ExtractEmailAttachmentTool

    message = EmailMessage()
    message.set_content("See attached.")
    message.add_attachment(b"amount", maintype="text", subtype="plain", filename="data.txt")
    (tmp_path / "source.eml").write_bytes(message.as_bytes())
    target = ExtractEmailAttachmentTool(str(tmp_path), False)
    tools = {target.name: target, "run_code": RunCodeTool(exposure_mode="hide_all")}
    args = {"path": "source.eml", "attachment_index": 1, "output_path": "data.txt"}
    denied = await run(tmp_path, "", tools=tools, direct=FunctionCall(name=target.name, arguments=args))
    assert not denied.success and not (tmp_path / "data.txt").exists()
    result = await run(tmp_path, f"await tools.extract_email_attachment({json.dumps(args)})", tools=tools)
    assert result.success, result.error
    assert (tmp_path / "data.txt").read_bytes() == b"amount"
    assert result.raw_output["calls"][0]["paths"] == ["data.txt"]


def test_full_hiding_respects_step_visibility_in_stable_sessions(tmp_path):
    docs = document_tools()
    docs.tools.update(run_code=RunCodeTool(exposure_mode="hide_all"),
                      read_file=ReadTool(str(tmp_path), False))
    engine = DefaultToolEngine(tools=docs.tools, tool_exposure=docs.manager)
    first = engine.prepare_tools()
    limited = engine.prepare_tools(is_tool_visible=lambda n: n != "read_file")
    assert "read_file" not in limited.script_routes
    assert "read_file" not in {v.name for v in limited.definitions}
    assert limited.validate_call("read-file") and limited.validate_call("read_file")
    assert "read_file" in first.script_routes and "read_file" in engine.prepare_tools().script_routes


@requires_quickjs
@pytest.mark.parametrize("redact_outer", [False, True])
async def test_hidden_timeout_preserves_filtered_prints_from_completed_children(tmp_path, monkeypatch, redact_outer):
    reader = ReadTool(str(tmp_path), False)

    async def read(args, *, context):
        if args["path"] == "third":
            await asyncio.Event().wait()
        return ToolResult(success=True, content="private " + args["path"])

    async def filter_result(ctx):
        if ctx.payload["tool_name"] == "read_file":
            return ResultTextDecision.replace("checked")
        if redact_outer:
            return ResultTextDecision.replace("", "filtered timeout")
        return ResultTextDecision.keep()

    monkeypatch.setattr(reader, "_invoke_validated", read)
    replies = []
    result = await run(tmp_path, """
for (const path of ["first", "second", "third"]) console.log(path, await tools.read_file({path}));
""", tools={"run_code": RunCodeTool(exposure_mode="hide_all"), "read_file": reader},
        specs=(HookSpec("filter", ("tool.after_execution",), "result_text", filter_result),),
        model_replies=replies, timeout=1)
    assert not result.success and len(replies) == 1
    assert "private" not in replies[0] and "checked" not in str(result.raw_output)
    if redact_outer:
        assert "filtered timeout" in replies[0] and "checked" not in replies[0]
    else:
        assert "timed out" in replies[0] and "3 read_file unconfirmed" in replies[0]
        assert "Partial output (incomplete):\nfirst checked\nsecond checked" in replies[0]
        assert "third checked" not in replies[0]


@requires_quickjs
@pytest.mark.parametrize("version", [2, 3])
async def test_hidden_dynamic_example_keeps_successes_and_reports_individual_errors(tmp_path, version):
    docs = document_tools(version=version)
    docs.tools["run_code"] = RunCodeTool(exposure_mode="hide_all")
    key = "name" if version == 3 else "ref"
    ref = await document_reference(docs)
    engine = DefaultToolEngine(tools=docs.tools, tool_exposure=docs.manager)
    view = next(item for item in engine.prepare_tools().definitions if item.name == "run_code")
    help_text = view.parameters["properties"]["code"]["description"]
    example = help_text[help_text.index("const results = await Promise.allSettled"):].split("\n\n", 1)[0]
    docs.remote.side_effect = [
        SimpleNamespace(content=[SimpleNamespace(text=text)], isError=failed)
        for text, failed in [("first", False), ("no records", True), ("last", False)]
    ]
    code = f'const {key} = {json.dumps(ref)}; const requests = ["a","b","c"].map(query => ({{query}}));\n'
    result = await run(tmp_path, code + example, tools=docs.tools, tool_exposure_manager=docs.manager)
    assert result.success, result.error
    first, error, last = json.loads(result.content)
    assert (first, last) == ("first", "last") and "no records" in error
    assert [c["status"] for c in result.raw_output["calls"]] == ["ok", "failed", "ok"]
