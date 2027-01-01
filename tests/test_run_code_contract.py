"""Exercise the native result contract through the real QuickJS worker."""

import asyncio
import base64
import json
import time
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from box_agent.events import ToolCallResult
from box_agent.kernel.hook_types import ResultTextDecision
from box_agent.plugins.hooks import HookSpec
from box_agent.plugins.repl.tools import ReplTool
from box_agent.schema import FunctionCall, Message, ToolCall
from box_agent.tools import mcp_loader
from box_agent.tools.base import Tool, ToolInvocationContext, ToolResult
from box_agent.tools.engine.engine import DefaultToolEngine
from box_agent.tools.engine.nested import SHORTCUTS
from box_agent.tools.file_tools import AppendTool, EditTool, WriteTool
from box_agent.tools.image_generation_tool import GenerateImageTool
from box_agent.tools.image_inspection_tool import ImageInspectionTool
from box_agent.tools.file_change_receipts import committed_file_changes
from box_agent.tools.mcp_config_tool import McpConfigTool
from box_agent.tools.run_code import RunCodeTool
from box_agent.tools.schedule_tool import CreateScheduledTaskTool
from box_agent.tools.sub_agent_handoff import SubAgentHandoff
from tests.test_image_context import RecordingLLM, image_block, image_blocks, make_agent, request_text
from tests.test_image_context import run as run_agent
from tests.test_image_generation_tool import PNG_BYTES, patch_async_client
from tests.test_run_code import document_reference, document_tools, requires_quickjs, run
from tests.test_video_tool import make_tool as make_video_tool
from tests.test_video_tool import media as video_media


class SampleTool(Tool):
    name = "sample"
    description = "An independently registered tool."
    parameters = {
        "type": "object", "properties": {
            "mode": {"enum": ["structured", "model", "text"]},
            "legacy": {"type": "string"},
        }, "required": ["mode"],
    }

    def to_schema(self):
        schema = super().to_schema()
        schema["input_schema"] = {**self.parameters, "properties": {"mode": self.parameters["properties"]["mode"]}}
        return schema

    async def execute(self, mode, legacy=None):
        return ToolResult(
            success=True, content="display", model_context="for model" if mode != "text" else None,
            program_data={"ok": False} if mode == "structured" else None,
            image_content=[image_block()], image_source="sample",
            raw_output={"private": "host only"},
        )


@requires_quickjs
async def test_unregistered_shortcut_uses_public_schema_and_all_result_channels(tmp_path):
    target = SampleTool()
    target.script_description = "Use the program's result directly."
    assert target.name not in SHORTCUTS
    tools = {target.name: target, "run_code": RunCodeTool(exposure_mode="hide_all")}
    view, = DefaultToolEngine(tools=tools).prepare_tools().definitions
    for params in (view.to_schema()["input_schema"], view.to_openai_schema()["function"]["parameters"]):
        help_text = params["properties"]["code"]["description"]
        assert target.script_description in help_text and target.description not in help_text
        assert "legacy" not in help_text
        assert 'mode: "structured"|"model"|"text"' in help_text
    reply = await run(tmp_path, """
for (const mode of ["structured", "model", "text"]) console.log(await tools.sample({mode}));
""", tools=tools)
    assert reply.success, reply.error
    assert reply.content.splitlines() == ['{"ok":false}', "for model", "display"]
    assert reply.image_source == "sample" and len(reply.image_content) == 3
    assert "host only" not in str(reply.raw_output)
    assert image_block()["data"] not in str(reply.raw_output)


@requires_quickjs
@pytest.mark.parametrize("mode", ["structured", "model"])
async def test_explicit_same_text_hook_revokes_side_channels(tmp_path, mode):
    async def after(ctx):
        if ctx.payload["tool_name"] == "sample":
            return ResultTextDecision.replace("display")
        return ResultTextDecision.keep()

    reply = await run(tmp_path, f'console.log(await tools.sample({{mode: "{mode}"}}))',
                      tools={"sample": SampleTool(), "run_code": RunCodeTool()},
                      specs=(HookSpec("filter", ("tool.after_execution",), "result_text", after),))
    assert reply.success and reply.content == "display\n"
    assert not reply.image_content


@requires_quickjs
@pytest.mark.parametrize("parallel", [True, False])
async def test_new_tool_controls_parallelism(tmp_path, parallel):
    target = SampleTool()
    target.parallel_safe = parallel
    active = peak = 0

    async def execute(mode):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.04)
        active -= 1
        return ToolResult(success=True, content=mode)

    target.execute = execute
    reply = await run(tmp_path, """
return await Promise.all([tools.sample({mode:"text"}), tools.sample({mode:"model"})]);
""", tools={"sample": target, "run_code": RunCodeTool()}, max_parallel_tools=2)
    assert reply.success, reply.error
    assert peak == (2 if parallel else 1)


@requires_quickjs
@pytest.mark.parametrize("inspect_first", [False, True])
@pytest.mark.parametrize("fail", [False, True])
async def test_mixed_images_keep_source_and_only_anchor_inspections(tmp_path, inspect_first, fail):
    from box_agent.llm.anthropic_client import AnthropicClient
    from box_agent.llm.openai_client import OpenAIClient

    (tmp_path / "blue.png").write_bytes(base64.b64decode(image_block("blue")["data"]))
    tools = [RunCodeTool(exposure_mode="hide_all"), SampleTool(),
             ImageInspectionTool(None, str(tmp_path), native_supported=True)]
    calls = ['console.log(await tools.sample({mode: "text"}))',
             'await tools.inspect_images({image_paths: ["blue.png"], question: "what color?"})']
    if inspect_first:
        calls.reverse()
    if fail:
        calls.append('throw Error("test error")')
    llm = RecordingLLM([ToolCall(id="parent", type="function", function=FunctionCall(
        name="run_code", arguments={"code": "\n".join(calls)},
    ))])
    agent = make_agent(tmp_path, llm, tools=tools)
    agent.add_user_message("Capture")
    await run_agent(agent)
    sent = llm.requests[-1]
    assert ("test error" in request_text(sent)) is fail
    assert len(image_blocks(sent)) == 2
    assert "what color?" in request_text(sent)
    for client in (AnthropicClient, OpenAIClient):
        wire = [client._convert_input_content(message.content) for message in sent]
        assert "_image_source" not in json.dumps(wire)
    refs = {ref["source"]: ref for ref in agent.image_context.images}
    assert refs["image_inspect"]["anchored"]
    assert not refs["sample"].get("anchored")
    followup, = [m for m in sent if m.name == "inspect_images"]
    assert len(image_blocks([followup])) == 1
    assert image_blocks([followup])[0]["data"] != image_block()["data"]


@requires_quickjs
@pytest.mark.parametrize("mode", ["coexist", "hide_all"])
async def test_independent_repls_keep_native_code_and_session_boundary(tmp_path, mode):
    runtime = SimpleNamespace(cua_service=None, invalidate_user_target=lambda: None, reset=AsyncMock(),
                              execute=AsyncMock(return_value=ToolResult(
                                  success=True, content="captured", image_content=[image_block()],
                                  image_source="browser",
                              )))
    repls = [ReplTool(runtime, capability, reset=reset)
             for capability in ("browser", "cua") for reset in (True, False)]
    tools = {tool.name: tool for tool in [RunCodeTool(exposure_mode=mode), *repls]}
    prepared = DefaultToolEngine(tools=tools).prepare_tools()
    assert {view.name for view in prepared.definitions} == set(tools)
    script = next(view for view in prepared.definitions if view.name == "run_code")
    for tool in repls:
        assert tool.name not in script.shortcuts
        assert tool.name not in prepared.script_routes
    code = "/*" + "x" * 99996 + "*/"
    direct = FunctionCall(name="browser_repl_js", arguments={"mode": "managed", "code": code})
    reply = await run(tmp_path, "", tools=tools, direct=direct)
    assert reply.success and reply.image_source == "browser" and reply.image_content == [image_block()]
    assert runtime.execute.await_args.args[2] == code
    denied = await run(tmp_path, 'await tools.browser_repl_reset({mode: "managed"})', tools=tools)
    assert not denied.success and "TypeError: not a function" in denied.error
    assert "CHILD_TOOL_UNAVAILABLE" not in denied.error
    assert denied.raw_output["child_calls"] == 0
    runtime.reset.assert_not_awaited()


def test_read_only_tools_retain_parallel_admission_for_all_backends():
    from box_agent.agent import _GoalReadTool
    from box_agent.desktop_memory.tools import DesktopMemoryTool

    from box_agent.tools.todo_tool import TodoReadTool

    checks = {"goal_read": [_GoalReadTool], "todo_read": [TodoReadTool]}
    for name in ("validate_table", "list_skills", "sandbox_status", "memory_read",
                 "memory_search", "memory_list_corrections", "memory_managed_read", "memory_experience_search"):
        checks[name] = [DesktopMemoryTool(None, name.removeprefix("memory_")) if cls is DesktopMemoryTool else cls
                        for cls in SHORTCUTS[name].targets]
    for name, targets in checks.items():
        assert targets and all(t.parallel_safe for t in targets), name
    for operation in ("write", "edit"):
        assert not DesktopMemoryTool(None, operation).parallel_safe


@requires_quickjs
async def test_independent_table_reads_can_overlap_in_a_script(tmp_path, monkeypatch):
    from box_agent.tools.file.validate_table_tool import ValidateTableTool

    tool = ValidateTableTool(str(tmp_path), False)
    for path in ("a.csv", "b.csv"):
        (tmp_path / path).write_text("id\n1\n")
    active = set()
    ready = asyncio.Event()
    invoke = tool._invoke_validated

    async def read(arguments, *, context):
        active.add(arguments["path"])
        if len(active) == 2:
            ready.set()
        await asyncio.wait_for(ready.wait(), timeout=2)
        return await invoke(arguments, context=context)

    monkeypatch.setattr(tool, "_invoke_validated", read)
    reply = await run(tmp_path, """
const fields = {id: {type: "integer"}};
const rows = await Promise.all(["a.csv", "b.csv"].map(path => tools.validate_table({path, fields})));
return rows.map(row => row.records);
""", tools={tool.name: tool, "run_code": RunCodeTool()}, max_parallel_tools=2)
    assert reply.success and json.loads(reply.content) == [1, 1], reply.error


@requires_quickjs
async def test_image_generation_peers_overlap_but_wait_for_readers_on_both_sides(tmp_path, monkeypatch):
    from tests.test_image_inspection_tool import FakeVisionLLM, _ONE_PIXEL_PNG

    (tmp_path / "before.png").write_bytes(_ONE_PIXEL_PNG)
    inspected = []
    started = 0
    both = asyncio.Event()

    async def generate(request):
        nonlocal started
        assert inspected == ["before.png"]
        started += 1
        if started == 2:
            both.set()
        await asyncio.wait_for(both.wait(), 2)
        return httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(_ONE_PIXEL_PNG).decode()}]})

    patch_async_client(monkeypatch, generate)
    generator = GenerateImageTool(workspace_dir=str(tmp_path), allow_full_access=False,
                                  endpoint="https://image.example.test/v1/images/generations", api_key="fixture")
    reader = ImageInspectionTool(FakeVisionLLM(), str(tmp_path), allow_full_access=False, native_supported=True)
    inspect = reader._invoke_validated

    async def read(args, *, context):
        result = await inspect(args, context=context)
        inspected.extend(args["image_paths"])
        return result

    monkeypatch.setattr(reader, "_invoke_validated", read)
    reply = await run(tmp_path, """
await Promise.all([
  tools.inspect_images({image_paths:["before.png"], question:"inspect"}),
  tools.generate_image({prompt:"tree", output_path:"tree.png"}),
  tools.generate_image({prompt:"lake", output_path:"lake.png"}),
  tools.inspect_images({image_paths:["tree.png","lake.png"], question:"inspect"})
]);
""", tools={t.name: t for t in (generator, reader, RunCodeTool())}, max_parallel_tools=4)
    assert reply.success, reply.error
    assert both.is_set() and inspected == ["before.png", "tree.png", "lake.png"]


@requires_quickjs
@pytest.mark.parametrize("publish", [False, True])
async def test_generated_path_from_model_context_and_native_file_receipt(tmp_path, monkeypatch, publish):
    patch_async_client(monkeypatch, lambda request: httpx.Response(
        200, json={"data": [{"b64_json": base64.b64encode(PNG_BYTES).decode("ascii")}]},
    ))
    generator = GenerateImageTool(workspace_dir=str(tmp_path), allow_full_access=False,
                                  endpoint="https://image.example.test/v1/images/generations", api_key="fixture")
    reply = await run(tmp_path, f"""
const result = await tools.generate_image({{prompt: "tree", output_path: "tree.png", publish_artifact: {json.dumps(publish)}}});
return JSON.parse(result).rel_path;
""", tools={"generate_image": generator, "run_code": RunCodeTool(exposure_mode="hide_all")})
    assert reply.success, reply.error
    assert reply.content.strip() == "tree.png"
    assert (tmp_path / "tree.png").read_bytes() == PNG_BYTES
    assert reply.raw_output["file_changes"][0]["path"] == "tree.png"
    assert reply.raw_output["calls"][0]["paths"] == ["tree.png"]


@requires_quickjs
async def test_acknowledged_mcp_reference_keeps_model_context_and_image(tmp_path, monkeypatch):
    docs = document_tools()
    docs.tools["run_code"] = RunCodeTool(exposure_mode="hide_all")
    ref = await document_reference(docs)
    invoke = AsyncMock(return_value=ToolResult(
        success=True, content="display", model_context='{"title":"report"}',
        image_content=[image_block()], image_source="docs",
    ))
    monkeypatch.setattr(docs.readers[0], "execute", invoke)
    reply = await run(tmp_path, f'console.log((await tools.call({ref!r}, {{"query": "q"}}))["title"])',
                      tools=docs.tools, tool_exposure_manager=docs.manager)
    assert reply.success and reply.content == "report\n", reply.error
    assert reply.image_source == "docs" and reply.image_content == [image_block()]
    invoke.assert_awaited_once_with(query="q")


@requires_quickjs
@pytest.mark.parametrize("filtered", [False, True])
async def test_new_tool_file_receipt_respects_replacement_and_survives_later_failure(tmp_path, filtered):
    target = SampleTool()

    async def execute(mode):
        return ToolResult(success=True, content="saved", raw_output={
            "file_changes_version": 2,
            "file_changes": [{"path": "example.txt", "before_sha256": None,
                              "after_sha256": "a" * 64, "private": "unrelated"}],
        })

    async def after(ctx):
        if filtered and ctx.payload["tool_name"] == target.name:
            return ResultTextDecision.replace("saved")
        return ResultTextDecision.keep()

    target.execute = execute
    reply = await run(tmp_path, 'await tools.sample({mode: "text"})\nthrow Error("test error")',
                      tools={target.name: target, "run_code": RunCodeTool()},
                      specs=(HookSpec("filter", ("tool.after_execution",), "result_text", after),))
    assert not reply.success and reply.raw_output["calls"][0]["write_completed"]
    assert ("example.txt" in reply.error) is not filtered
    assert ("file_changes" in reply.raw_output) is not filtered
    assert "unrelated" not in str(reply.raw_output)
    handoff = SubAgentHandoff()
    handoff.observe(reply)
    assert handoff.artifacts == ({} if filtered else {"example.txt": "a" * 64})
    assert any(committed_file_changes(reply.raw_output)) is not filtered


async def _discover_hidden(docs, *names):
    docs.tools["run_code"] = RunCodeTool(exposure_mode="hide_all")
    engine = DefaultToolEngine(tools=docs.tools, tool_exposure=docs.manager)
    engine.prepare_tools()
    found = await docs.search.invoke(
        {"tool_names": list(names)}, context=ToolInvocationContext(parent_tool_call_id="search"),
    )
    docs.manager.record_search_result("search", found.content)
    docs.manager.acknowledge_search_results([Message(
        role="tool", name="tool_search", tool_call_id="search", content=found.content,
    )])
    hits = {item["name"]: item for item in json.loads(found.content)["tools" if docs.manager.by_name else "activated"]}
    return hits, engine.prepare_tools()


@requires_quickjs
async def test_discovered_host_dialog_keeps_its_own_draft_event(tmp_path):
    docs = document_tools()
    target, config = CreateScheduledTaskTool(), McpConfigTool()
    docs.tools.update({target.name: target, config.name: config})
    hits, prepared = await _discover_hidden(docs, target.name, config.name)
    for tool in (target, config):
        assert hits[tool.name]["callable_function"] == "call_tool"
        assert tool.name not in prepared.script_routes
    hit = hits[target.name]
    args = {"name": "Daily", "prompt": "Check the weather"}
    direct = FunctionCall(name="call_tool", arguments={
        "tool_ref": hit["tool_ref"], "arguments_json": json.dumps(args),
    })
    reply = await run(tmp_path, "", direct=direct, tools=docs.tools, tool_exposure_manager=docs.manager)
    assert reply.success and reply.tool_name == target.name
    assert reply.raw_output["kind"] == "officev3_schedule_draft"
    assert reply.raw_output["draft"]["prompt"] == args["prompt"]


@requires_quickjs
@pytest.mark.parametrize("filtered", ["sample", "run_code"])
async def test_failure_does_not_restore_filtered_child_images(tmp_path, filtered):
    async def after(ctx):
        if ctx.payload["tool_name"] == filtered:
            return ResultTextDecision.suppress("withheld")
        return ResultTextDecision.keep()

    reply = await run(tmp_path, 'await tools.sample({mode: "text"})\nthrow Error("test error")',
                      tools={"sample": SampleTool(), "run_code": RunCodeTool()},
                      specs=(HookSpec("filter", ("tool.after_execution",), "result_text", after),))
    assert not reply.success and not reply.image_content


@requires_quickjs
async def test_failed_video_keeps_the_native_diagnostic_in_a_catchable_error(tmp_path, video_media):
    video = make_video_tool(tmp_path, proxy_llm_resolver=lambda: None)
    tools = {video.name: video, "run_code": RunCodeTool()}
    messages = []
    direct = FunctionCall(name=video.name, arguments={"path": "clip.mp4", "instruction": "Read"})
    native = await run(tmp_path, "", direct=direct, tools=tools, model_replies=messages)
    assert not native.success
    tools[video.name] = make_video_tool(tmp_path, proxy_llm_resolver=lambda: None)
    tools["run_code"] = RunCodeTool(exposure_mode="hide_all")
    reply = await run(tmp_path, """
try {
    await tools.read_video({path: "clip.mp4", instruction: "Read"})
} catch (error) { console.log(error.message); }
""", tools=tools)
    assert reply.success and reply.raw_output["successful_child_calls"] == 0
    assert json.loads(reply.content) == json.loads(messages[0])
    assert "No image-capable model" in reply.content


@requires_quickjs
@pytest.mark.parametrize("filtered", [False, True])
async def test_failed_child_obeys_model_projection_and_hook_redaction(tmp_path, filtered):
    target = SampleTool()
    target.execute = AsyncMock(return_value=ToolResult(
        success=False, error="internal error", content="host detail", model_context="model diagnostic",
        image_content=[image_block()], raw_output={"private": "host secret"},
    ))

    async def after(ctx):
        if filtered and ctx.payload["tool_name"] == target.name:
            return ResultTextDecision.replace("", "filtered")
        return ResultTextDecision.keep()

    code = """
try {
    await tools.sample({mode: "text"})
} catch (error) { console.log(error.message); }
"""
    reply = await run(tmp_path, code, tools={target.name: target, "run_code": RunCodeTool()},
                      specs=(HookSpec("filter", ("tool.after_execution",), "result_text", after),))
    assert not reply.image_content
    if filtered:
        assert not reply.success and "filtered" in reply.error
        assert "model diagnostic" not in str(reply)
    else:
        assert reply.success and reply.content.strip() == "model diagnostic"
    assert "host secret" not in str(reply) and "host detail" not in str(reply)


@requires_quickjs
@pytest.mark.parametrize("tool_name", ["apply_patch", "edit_file", "append_file", "write_file"])
async def test_timeout_after_file_commit_keeps_verified_changes_once(tmp_path, monkeypatch, tool_name):
    from box_agent.tools import attachment_versions, file_tools
    from box_agent.tools.background_delegation import _WriteScopedTool
    from box_agent.tools.file import apply_patch_tool
    from tests.test_apply_patch import batch, selected_reader

    path = tmp_path / "a.txt"
    path.write_text("old\n")
    expected = ["a.txt"]
    if tool_name == "apply_patch":
        (tmp_path / "b.txt").write_text("old\n")
        (tmp_path / "alias.txt").hardlink_to(path)
        tool = apply_patch_tool.ApplyPatchTool(str(tmp_path), allow_full_access=False)
        reader, _ = selected_reader(tool, tmp_path, full=False)
        assert (await reader.invoke({"path": path.name})).success
        owner, operation = apply_patch_tool, "_release_links"
        args = batch("a.txt", "b.txt")
        expected = ["a.txt", "b.txt"]
    elif tool_name == "edit_file":
        tool = EditTool(str(tmp_path), allow_full_access=False)
        owner, operation = tool, "_commit_edit"
        args = {"path": "a.txt", "old_str": "old", "new_str": "new"}
    elif tool_name == "append_file":
        tool = _WriteScopedTool(AppendTool(str(tmp_path), allow_full_access=False), str(tmp_path), (path.name,))
        owner, operation = file_tools, "_replace_child_file"
        args = {"path": "a.txt", "content": "new\n"}
    else:
        tool = WriteTool(str(tmp_path), allow_full_access=False)
        owner, operation = attachment_versions, "record_unrestricted_write"
        args = {"path": "a.txt", "content": "new\n"}
    original = getattr(owner, operation)

    def slow_return(*args, **kwargs):
        result = original(*args, **kwargs)
        time.sleep(1.1)  # The file is committed, but the I/O worker has not returned.
        return result

    monkeypatch.setattr(owner, operation, slow_return)
    replies = []
    token = file_tools.child_file_versions.set({} if tool_name == "append_file" else None)
    try:
        if tool_name == "append_file":
            file_tools.record_child_write(path)
        reply = await run(tmp_path, f"await tools.{tool_name}({json.dumps(args)})", timeout=1,
                          tools={tool_name: tool, "run_code": RunCodeTool()}, model_replies=replies)
    finally:
        file_tools.child_file_versions.reset(token)
    assert not reply.success and "timed out" in reply.error
    contents = "old\nnew\n" if tool_name == "append_file" else "new\n"
    assert all((tmp_path / name).read_text() == contents for name in expected)
    assert [change["path"] for change in committed_file_changes(reply.raw_output)] == expected
    for change in committed_file_changes(reply.raw_output):
        assert change["after_sha256"] == sha256((tmp_path / change["path"]).read_bytes()).hexdigest()
    assert reply.raw_output["calls"] == [{"name": tool_name, "status": "unconfirmed", "write_completed": True}]
    assert f"Completed writes before failure: 1 {tool_name}" in replies[0]


@requires_quickjs
@pytest.mark.parametrize("hook", ["tool.after_execution", "tool.finished"])
async def test_timeout_during_append_result_hook_keeps_only_committed_receipt(tmp_path, hook):
    path = tmp_path / "notes.txt"
    path.write_bytes(b"A")
    writer = AppendTool(str(tmp_path), allow_full_access=False)
    invoke = writer._invoke_validated

    async def append(*args, **kwargs):
        result = await invoke(*args, **kwargs)
        return result.model_copy(update={"content": "private result", "image_content": [image_block()]})

    writer._invoke_validated = append
    entered = asyncio.Event()

    async def after(ctx):
        if ctx.payload["tool_name"] == "append_file":
            entered.set()
            await asyncio.Event().wait()
        if hook == "tool.after_execution":
            return ResultTextDecision.keep()

    kind = "result_text" if hook == "tool.after_execution" else "observer"
    replies = []
    reply = await run(tmp_path, 'console.log(await tools.append_file({path:"notes.txt", content:"B"}))',
                      tools={writer.name: writer, "run_code": RunCodeTool()}, timeout=1, model_replies=replies,
                      specs=(HookSpec("filter", (hook,), kind, after),))
    assert entered.is_set() and not reply.success and "timed out" in reply.error
    assert path.read_bytes() == b"AB"
    call, = reply.raw_output["calls"]
    assert call["status"] == ("unconfirmed" if hook == "tool.after_execution" else "ok")
    assert call["write_completed"] and "paths" not in call
    assert "Completed writes before failure: 1 append_file" in replies[0]
    assert reply.raw_output["file_changes_version"] == 2
    assert reply.raw_output["file_changes"] == [{
        "path": "notes.txt", "before_sha256": sha256(b"A").hexdigest(), "after_sha256": sha256(b"AB").hexdigest(),
    }]
    # Only the observer runs after native media have cleared the result filter.
    assert bool(reply.image_content) is (hook == "tool.finished")
    assert "private result" not in str((replies, reply.raw_output, reply.error))
    handoff = SubAgentHandoff()
    handoff.observe(reply)
    assert handoff.artifacts == {"notes.txt": sha256(b"AB").hexdigest()}


@requires_quickjs
@pytest.mark.parametrize("fail", [False, True])
async def test_child_agent_handoff_recognizes_completed_writes_without_artifact_detection(tmp_path, fail):
    tools = {"write_file": WriteTool(str(tmp_path), allow_full_access=False),
             "run_code": RunCodeTool(exposure_mode="hide_all")}
    code = 'await tools.write_file({path: "doc.txt", content: "saved"})'
    reply = await run(tmp_path, code + ('\nthrow Error("test error")' if fail else ""), tools=tools, artifact_detection_enabled=False)
    assert reply.success is not fail
    assert (tmp_path / "doc.txt").read_text() == "saved"
    handoff = SubAgentHandoff()
    handoff.observe(reply)
    assert handoff.artifacts == {"doc.txt": reply.raw_output["file_changes"][0]["after_sha256"]}
    assert any(committed_file_changes(reply.raw_output))


@requires_quickjs
@pytest.mark.parametrize("surface", ["card", "aux_pane"])
@pytest.mark.parametrize("version", [2, 3])
async def test_host_mcp_surface_keeps_direct_event_while_plain_query_uses_script(tmp_path, surface, monkeypatch, version):
    docs = document_tools(version=version)
    plain = docs.readers[0]
    descriptor = {"name": "panel", "description": "Open panel", "inputSchema": plain.parameters}
    standard = None
    if surface == "card":
        descriptor["_meta"] = {"ui": {"resourceUri": "ui://docs/panel.html"}}
    else:
        standard = SimpleNamespace(fingerprint="fixture", owner="fixture", standard_package={
            "id": "docs", "version": "1.0.0", "slots": [{"type": "aux_pane", "tool": "panel"}],
        })
    connection = mcp_loader.MCPServerConnection("docs", command="fake", connector_id="docs")
    connection.session = SimpleNamespace(call_tool=docs.remote)
    connection._app_epoch = object()
    monkeypatch.setattr(mcp_loader, "_mcp_connections", [connection])
    monkeypatch.setattr(mcp_loader, "_mcp_connection_epochs", {"docs": connection._app_epoch})
    panel = mcp_loader.MCPTool(
        "mcp__docs__panel", "Open panel", plain.parameters, connection.session,
        server_name="docs", remote_name="panel", connector_id="docs",
        descriptor=descriptor, standard_definition=standard,
    )
    docs.catalog.replace_server("docs", [panel, plain])
    hits, prepared = await _discover_hidden(docs, panel.name, plain.name)
    assert hits[panel.name]["callable_function"] == "call_tool"
    assert "tools.call(" not in hits[panel.name]["invocation"]
    if version == 3:
        assert "tool_ref" not in hits[panel.name]
        assert "call_tool(name, arguments)" in hits[panel.name]["invocation"]
    else:
        assert "arguments_json" in hits[panel.name]["invocation"]
    assert hits[plain.name]["callable_function"] == "run_code"
    assert set(prepared.script_routes) == {plain.name}
    opts = dict(tools=docs.tools, tool_exposure_manager=docs.manager)
    ref = hits[panel.name]["name" if version == 3 else "tool_ref"]
    refused = await run(tmp_path, f'await tools.call({ref!r}, {{"query": "show"}})', **opts)
    assert not refused.success
    docs.remote.assert_not_awaited()
    wrapper = ({"name": ref, "arguments": {"query": "show"}} if version == 3 else
               {"tool_ref": ref, "arguments_json": '{"query":"show"}'})
    reply = await run(tmp_path, "", direct=FunctionCall(name="call_tool", arguments=wrapper), **opts)
    assert reply.success, reply.error
    assert reply.tool_name == panel.name and reply.tool_call_id == "parent"
    docs.remote.assert_awaited_once()


@requires_quickjs
async def test_script_timeout_preserves_only_already_completed_images(tmp_path):
    target = SampleTool()

    async def execute(mode):
        if mode == "model":
            await asyncio.Event().wait()
        return ToolResult(success=True, image_content=[image_block()], image_source="sample")

    target.execute = execute
    reply = await run(tmp_path, 'await tools.sample({mode: "text"})\nawait tools.sample({mode: "model"})',
                      tools={target.name: target, "run_code": RunCodeTool()}, timeout=1)
    assert not reply.success and "timed out" in reply.error
    assert reply.image_content == [image_block()]


@requires_quickjs
async def test_failure_with_partial_output_keeps_the_error_prefix(tmp_path):
    target = SampleTool()
    target.execute = AsyncMock(return_value=ToolResult(success=False, error="PARTIAL: stopped", content="row 1"))
    reply = await run(tmp_path, """
try {
    await tools.sample({mode: "text"})
} catch (error) { console.log(error.message); }
""", tools={target.name: target, "run_code": RunCodeTool()})
    assert reply.success and reply.content.startswith("PARTIAL: stopped") and "row 1" in reply.content


def test_handoff_ignores_malformed_file_receipts():
    reply = ToolCallResult("child", "sample", True, "", raw_output={
        "file_changes_version": 2, "file_changes": [
            None, {"path": "../outside", "after_sha256": "a" * 64}, {"path": "bad", "after_sha256": "invalid"},
        ],
    })
    handoff = SubAgentHandoff()
    handoff.observe(reply)
    assert not handoff.artifacts
    assert not any(committed_file_changes(reply.raw_output))


@requires_quickjs
def test_interactive_tools_stay_outside_timed_programs_only_while_confirmation_is_active(tmp_path):
    from box_agent.tools.billing import confirmation

    image = GenerateImageTool(workspace_dir=str(tmp_path), api_key="",
                              endpoint="https://image.xiaohuanxiong.com/v1/images/generations")
    tools = {image.name: image, "run_code": RunCodeTool(exposure_mode="hide_all")}
    engine = DefaultToolEngine(tools=tools)
    assert image.name in engine.prepare_tools().script_routes
    token = confirmation.set(AsyncMock())
    try:
        assert image.may_require_user_input
        prepared = engine.prepare_tools()
        assert image.name in {view.name for view in prepared.definitions}
        assert image.name not in prepared.script_routes
        script = next(view for view in prepared.definitions if view.name == "run_code")
        assert image.name not in script.shortcuts
    finally:
        confirmation.reset(token)
    assert image.name in engine.prepare_tools().script_routes


@requires_quickjs
async def test_user_browser_keeps_its_own_tab_receipt_in_full_hiding(tmp_path):
    from tests.test_browser_continuation_compatibility import B
    from tests.test_browser_policy_followup import Gateway, tool

    target = tool("user_browser_read_page", Gateway())
    runner = RunCodeTool(exposure_mode="hide_all")
    engine = DefaultToolEngine(tools={target.name: target, runner.name: runner})
    assert target.name not in engine.prepare_tools().script_routes
    llm = RecordingLLM([ToolCall(id="page", type="function", function=FunctionCall(
        name=target.name, arguments={"url": "https://example.test/read"},
    ))])
    agent = make_agent(tmp_path, llm, tools=[runner, target])
    agent.add_user_message("Read the URL in my browser")
    await run_agent(agent)
    reply, = [m for m in agent.messages if m.role == "tool"]
    assert reply.user_browser_tab == B and B not in reply.content


def test_scoped_writer_preserves_dynamic_scheduling_and_turn_contracts(tmp_path):
    from box_agent.tools.background_delegation import _WriteScopedTool

    target = SampleTool()
    wrapped = _WriteScopedTool(target, str(tmp_path), ("output",))
    target.script_description = "Script-specific guidance."
    assert wrapped.script_description == target.script_description
    target.parallel_safe = target.may_require_user_input = True
    target.ends_turn_on_success = target.transient_followup_allowed = True
    target.is_concurrency_safe = lambda args: not args.get("exclusive", False)
    target.invocation_may_require_user_input = lambda args: args.get("confirm", False)
    target.ends_turn_after_success = lambda result: result.content == "stop"
    assert wrapped.parallel_safe and wrapped.may_require_user_input
    assert wrapped.is_concurrency_safe({})
    assert not wrapped.is_concurrency_safe({"exclusive": True})
    assert wrapped.ends_turn_on_success and wrapped.transient_followup_allowed
    assert wrapped.invocation_may_require_user_input({"confirm": True})
    assert not wrapped.invocation_may_require_user_input({})
    assert wrapped.ends_turn_after_success(ToolResult(success=True, content="stop"))
    assert not wrapped.ends_turn_after_success(ToolResult(success=True, content="continue"))
