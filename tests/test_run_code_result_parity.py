"""Direct and scripted delivery through the real engine, with a local model fixture."""

from hashlib import sha256
from unittest.mock import AsyncMock

import pytest

from box_agent.events import ToolCallResult
from box_agent.kernel.hook_types import ResultTextDecision
from box_agent.plugins.hooks import HookSpec
from box_agent.schema import FunctionCall, ToolCall
from box_agent.tool_result_storage import ToolResultStorage
from box_agent.tools.base import ToolResult
from box_agent.tools.bash_tool import BashTool
from box_agent.tools.file import ReadTool
from box_agent.tools.file_tools import SearchFilesTool, WriteTool
from box_agent.tools.image_inspection_tool import ImageInspectionTool
from box_agent.tools.run_code import RunCodeTool
from box_agent.tools.todo_tool import TodoReadTool, TodoStore, TodoWriteTool
from box_agent.tools.engine.engine import DefaultToolEngine
from tests.test_run_code import requires_quickjs, run


pytestmark = requires_quickjs
READ = 'console.log(await tools.read_file({path:"x"}))'


@pytest.mark.parametrize("filtered", [False, True])
async def test_failed_tool_uses_same_safe_diagnostic_in_both_routes(tmp_path, filtered):
    reader = ReadTool(str(tmp_path), allow_full_access=False)
    reader._invoke_validated = AsyncMock(return_value=ToolResult(
        success=False, content="host only", error="Access denied: private",
        model_context="Choose another source.",
    ))

    async def redact(ctx):
        if ctx.payload["tool_name"] == reader.name:
            return ResultTextDecision.replace("public only", "Access denied: private")
        return ResultTextDecision.keep()

    specs = (HookSpec("filter", ("tool.after_execution",), "result_text", redact),) if filtered else ()
    replies = []
    for direct in (FunctionCall(name=reader.name, arguments={"path": "x"}), None):
        result = await run(tmp_path, READ, tools={reader.name: reader, "run_code": RunCodeTool()},
                           model_replies=replies, specs=specs, direct=direct)
        assert not result.success
    assert len(replies) == 2 and replies[0] in replies[1]
    assert ("public only" if filtered else "Choose another source.") in replies[0]
    assert all("private" not in text and "host only" not in text for text in replies)


async def test_failed_child_keeps_native_committed_changes_without_failed_images(tmp_path):
    # Inject a failure after the real commit. The tool must supply the actual receipt.
    for route in ("direct", "script"):
        root = tmp_path / route
        root.mkdir()
        writer = WriteTool(str(root), allow_full_access=False)
        invoke = writer._invoke_validated

        async def fail_after_commit(*args, **kwargs):
            result = await invoke(*args, **kwargs)
            assert result.success, result.error
            return result.model_copy(update={
                "success": False, "error": "PARTIAL: stopped",
                "image_content": [{"type": "image", "data": "eA==", "mimeType": "image/png"}],
            })

        writer._invoke_validated = fail_after_commit
        replies = []
        direct = FunctionCall(name=writer.name, arguments={"path": "partial.md", "content": "row 1"})
        result = await run(root, 'await tools.write_file({path:"partial.md", content:"row 1"})',
                           tools={writer.name: writer, "run_code": RunCodeTool()},
                           direct=direct if route == "direct" else None, model_replies=replies)
        assert not result.success and not result.image_content
        assert (root / "partial.md").read_bytes() == b"row 1"
        change, = result.raw_output["file_changes"]
        assert change["path"] == "partial.md" and change["before_sha256"] is None
        assert change["after_sha256"] == sha256(b"row 1").hexdigest()
        assert "partial.md" in replies[0] and "PARTIAL: stopped" in replies[0]
        if route == "script":
            assert result.raw_output["calls"][0]["write_completed"]
            assert "Completed writes before failure: 1 write_file 'partial.md'" in result.error


@pytest.mark.parametrize("exit_code", [0, 7])
async def test_script_and_direct_tool_persist_same_full_capture(tmp_path, exit_code):
    bash = BashTool(str(tmp_path), allow_full_access=False)
    command = f"printf '%034000dPARITY_MARKER%035000d' 0 0; exit {exit_code}"
    sources = []
    for direct in (FunctionCall(name=bash.name, arguments={"command": command}), None):
        directory = tmp_path / ("direct" if direct else "script")
        replies = []
        result = await run(tmp_path, f"console.log((await tools.bash({{command: {command!r}}})).exit_code)",
                           tools={bash.name: bash, "run_code": RunCodeTool()}, direct=direct,
                           tool_result_storage=ToolResultStorage(directory), session_id="parity",
                           model_replies=replies)
        path, = directory.rglob("*.txt")
        assert len(replies) == 1 and str(path) in replies[0]
        assert "PARITY_MARKER" not in replies[0]
        sources.append(path.read_text())
        if direct is None:
            assert result.success and str(exit_code) in replies[0].splitlines()
    assert sources[0] == sources[1] and "PARITY_MARKER" in sources[0]


@pytest.mark.parametrize("mode", ['coexist', 'hide_readonly', 'hide_all_eligible'])
async def test_todos_only_run_as_native_calls_and_emit_their_real_snapshots(tmp_path, mode):
    store = TodoStore()
    tools = {tool.name: tool for tool in (RunCodeTool(exposure_mode=mode), TodoReadTool(store), TodoWriteTool(store))}
    step = DefaultToolEngine(tools=tools).prepare_tools()
    definitions = {d.name: d for d in step.definitions}
    for name, code in (("todo_write", 'await tools.todo_write({action:"create",todos:[{task:"check",status:"pending"}]})'), ("todo_read", 'await tools.todo_read({})')):
        assert name in definitions and name not in definitions["run_code"].shortcuts
        assert name not in definitions["run_code"].parameters["properties"]["code"]["description"]
        failed = await run(tmp_path, code, tools=tools)
        assert not failed.success and not store.list()
    for name, args in (("todo_write", {"action": "create", "todos": [{"task": "check", "status": "pending"}]}),
                       ("todo_read", {})):
        result = await run(tmp_path, "", tools=tools, direct=FunctionCall(name=name, arguments=args))
        assert result.success and result.tool_name == name
        assert result.raw_output["type"] == "todo_snapshot"
        assert result.raw_output["items"] == store.list()


@pytest.mark.parametrize("printed", [False, True])
async def test_model_sees_real_nonzero_exit_even_when_script_reports_done(tmp_path, printed):
    replies = []
    code = 'await tools.bash({command:"exit 7"})' + ('\nconsole.log("done")' if printed else '')
    result = await run(tmp_path, code, tools={"bash": BashTool(str(tmp_path), False), "run_code": RunCodeTool()},
                       model_replies=replies)
    assert result.success and result.raw_output["calls"] == [{"name": "bash", "status": "failed"}]
    assert len(replies) == 1 and "bash" in replies[0] and "exit code 7" in replies[0]
    if printed:
        assert replies[0].index("exit code 7") < replies[0].index("done")


async def test_caught_failure_reaches_model_but_clean_success_has_no_notes(tmp_path):
    replies = []
    result = await run(tmp_path, 'try { await tools.read_file({path:"missing"}); } catch (e) {}\nconsole.log("done")', model_replies=replies)
    assert result.success and "read_file" in replies[0] and "File not found" in replies[0]
    assert replies[0].endswith("done\n")
    await run(tmp_path, 'console.log("done")', model_replies=replies)
    assert replies[1] == "done\n"


async def test_argument_failure_caught_before_dispatch_is_reported(tmp_path):
    replies = []
    result = await run(tmp_path, 'try { await tools.read_file("a", 1); } catch (e) {}\nconsole.log("done")', model_replies=replies)
    assert result.success and "INVALID_TOOL_ARGUMENTS" in replies[0] and "done" in replies[0]


async def test_unavailable_capture_never_claims_a_saved_file(tmp_path, monkeypatch):
    reader = ReadTool(str(tmp_path), allow_full_access=False)
    reader._invoke_validated = AsyncMock(return_value=ToolResult(
        success=True, content="short", persistence_content="complete",
    ))
    storage = ToolResultStorage(tmp_path / "sessions")
    monkeypatch.setattr(storage, "_persist_content", lambda *args, **kwargs: None)
    replies = []
    await run(tmp_path, READ, tools={reader.name: reader, "run_code": RunCodeTool()},
              tool_result_storage=storage, session_id="parity", model_replies=replies)
    assert "Full output unavailable" in replies[0] and "Full output saved" not in replies[0]


async def test_later_error_preserves_prior_approved_images(tmp_path):
    from tests.test_image_context import RecordingLLM, image_blocks, make_agent, run as run_agent
    from tests.test_image_inspection_tool import FakeVisionLLM, _ONE_PIXEL_PNG

    (tmp_path / "a.png").write_bytes(_ONE_PIXEL_PNG)
    code = 'await tools.inspect_images({image_paths:["a.png"], question:"describe"}); throw Error("later")'
    received = []
    for call in (FunctionCall(name="inspect_images", arguments={"image_paths": ["a.png"], "question": "describe"}),
                 FunctionCall(name="run_code", arguments={"code": code})):
        vision = FakeVisionLLM()
        inspector = ImageInspectionTool(vision, str(tmp_path), native_supported=True)
        llm = RecordingLLM([ToolCall(id="parent", type="function", function=call)])
        agent = make_agent(tmp_path, llm, tools=[RunCodeTool(), inspector])
        agent.add_user_message("Inspect a.png")
        events = await run_agent(agent)
        result, = [e for e in events if isinstance(e, ToolCallResult)]
        if call.name == "run_code":
            assert not result.success and "later" in result.error
        else:
            assert result.success
        assert vision.calls == 0 and result.image_context_eligible
        assert result.image_source == "image_inspect" and result.image_content
        block, = image_blocks(llm.requests[-1])
        received.append(block["data"])
    assert received[0] and received[0] == received[1]


@pytest.mark.parametrize("filtered", [False, True])
async def test_lazy_capture_uses_native_storage_only_after_hook_approval(tmp_path, filtered):
    reader = ReadTool(str(tmp_path), allow_full_access=False)
    capture = ToolResult(success=True, content="partial")
    capture._model_context_stream = lambda: iter(("first", "x" * 5000, "last"))
    reader._invoke_validated = AsyncMock(return_value=capture)

    async def redact(ctx):
        if ctx.payload["tool_name"] == reader.name:
            return ResultTextDecision.replace("redacted")
        return ResultTextDecision.keep()

    specs = (HookSpec("filter", ("tool.after_execution",), "result_text", redact),) if filtered else ()
    for direct in (FunctionCall(name=reader.name, arguments={"path": "x"}), None):
        directory = tmp_path / ("native" if direct else "script")
        replies = []
        await run(tmp_path, READ, direct=direct, tools={reader.name: reader, "run_code": RunCodeTool()},
                  tool_result_storage=ToolResultStorage(directory), session_id="parity",
                  model_replies=replies, specs=specs)
        paths = list(directory.rglob("*.txt"))
        if filtered:
            assert not paths and replies[0].strip() == "redacted"
        else:
            path, = paths
            assert str(path) in replies[0] and path.read_text() == "first" + "x" * 5000 + "last"


async def test_scheduler_exception_cannot_be_swallowed_by_the_script(tmp_path):
    reader = ReadTool(str(tmp_path), allow_full_access=False)
    reader._invoke_validated = AsyncMock(side_effect=RuntimeError("engine error"))
    replies = []
    result = await run(tmp_path, """
try { await tools.read_file({path: "x"}); } catch (e) { console.log("caught"); }
console.log("continued");
""", tools={reader.name: reader, "run_code": RunCodeTool()}, model_replies=replies)
    assert not result.success and "RuntimeError: engine error" in result.error
    assert all(text not in replies[0] for text in ("Traceback", "caught", "continued"))


async def test_model_sees_continuation_even_if_guest_ignores_the_page(tmp_path):
    (tmp_path / "rows").write_text("first\nsecond\n")
    replies = []
    result = await run(tmp_path, 'await tools.read_file({path:"rows",limit:1}); console.log("done")', model_replies=replies)
    assert result.success and result.content.strip() == "done"
    assert "truncated" in replies[0] and "next_offset=2" in replies[0].splitlines()[0]


@pytest.mark.parametrize("kind", ["business", "internal", None])
async def test_failure_classification_uses_native_signal_not_error_words(tmp_path, kind):
    reader = ReadTool(str(tmp_path), allow_full_access=False)
    error = "Access denied in sample data" if kind == "business" else "操作被拒绝"
    reader._invoke_validated = AsyncMock(return_value=ToolResult(success=False, error_kind=kind, error=error))
    replies = []
    code = 'try { await tools.read_file({path:"x"}); } catch (e) {}\nconsole.log("done")'
    result = await run(tmp_path, code, model_replies=replies, tools={reader.name: reader, "run_code": RunCodeTool()})
    assert error in replies[0]
    assert result.success == (kind == "business")
    assert ("done" in replies[0]) == (kind == "business")


async def test_invalid_pattern_is_recoverable_and_preserves_native_diagnostic(tmp_path):
    search = SearchFilesTool(str(tmp_path), False)
    tools = {search.name: search, "run_code": RunCodeTool()}
    direct = FunctionCall(name=search.name, arguments={"pattern": "["})
    replies = []
    native = await run(tmp_path, "", tools=tools, direct=direct, model_replies=replies)
    assert not native.success and "Invalid search regex" in replies[0]
    code = 'try { await tools.search_files({pattern:"["}); } catch (e) {}\nconsole.log("done")'
    result = await run(tmp_path, code, tools=tools, model_replies=replies)
    assert result.success and result.content.strip() == "done"
    assert native.error in replies[1] and replies[1].endswith("done\n")
