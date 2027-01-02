"""Script output provenance reaches repair guidance without stopping work."""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from dataclasses import replace
import sys
from types import SimpleNamespace

import pytest

from box_agent.core import run_agent_loop
from box_agent.composition import compose_default_kernel_services
from box_agent.events import ArtifactEvent, DoneEvent, ToolCallResult
from box_agent.schema import FunctionCall, Message, StreamEvent, ToolCall
from box_agent.kernel.loop import AgentLoopKernel
from box_agent.tools.base import Tool, ToolResult
from box_agent.tools.engine.budget import ToolBudgetState
from box_agent.tools.engine.convergence import file_signature
from box_agent.tools.engine.engine import DefaultToolEngine
from box_agent.tools.image_inspection_tool import ImageInspectionTool


class ScriptedLLM:
    model = "test-vision"
    capabilities = {"image_input": True}
    max_output_tokens = 1024

    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []

    async def generate_stream(self, *, messages, **kwargs):
        self.requests.append(deepcopy(messages))
        response = next(self.responses)
        if isinstance(response, (ToolCall, list)):
            yield StreamEvent(type="finish", finish_reason="tool_calls",
                              tool_calls=response if isinstance(response, list) else [response])
        else:
            yield StreamEvent(type="text", delta=response)
            yield StreamEvent(type="finish", finish_reason="stop")


class ScriptTool(Tool):
    """Execute a fixture generator and return ordinary stdout or owned output evidence."""

    description = "Run the fixture generator."

    def __init__(self, name, root, *, parallel_safe=False, handler=None):
        self._name = name
        self.root = root
        self.parallel_safe = parallel_safe
        self.handler = handler

    @property
    def name(self):
        return self._name

    @property
    def parameters(self):
        return {"type": "object", "properties": {
            "version": {"type": "integer"}, "command": {"type": "string"}, "code": {"type": "string"},
        }, "required": ["version"]}

    async def execute(self, version, command=None, code=None):
        if self.handler is not None:
            return await self.handler(version)
        process = await asyncio.create_subprocess_exec(
            sys.executable, str(self.root / "draw.py"), str(version),
            cwd=self.root, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await process.communicate()
        if process.returncode:
            return ToolResult(success=False, error=stderr.decode() or "Generator failed.")
        if self.name == "execute_code":
            # Jupyter can retain the complete tool-owned stdout separately from
            # its short model-visible result. Exercise that real discovery seam.
            evidence = self.root / ".box-agent" / "stdout.txt"
            evidence.parent.mkdir(exist_ok=True)
            evidence.write_bytes(stdout)
            result = ToolResult(success=True, content="Generator finished.")
            result._artifact_evidence_files = (evidence,)
            return result
        return ToolResult(success=True, content=stdout.decode())


def call(name, index, **arguments):
    return ToolCall(id=f"{name}-{index}", type="function", function=FunctionCall(name=name, arguments=arguments))


def budget():
    return ToolBudgetState(tool_call_limits={}, max_tool_calls=None,
                          search_files_empty_result_limit=3)


@pytest.mark.asyncio
async def test_inspection_follows_content_and_question_without_skipping_a_tool(tmp_path):
    from PIL import Image

    path = tmp_path / "chart.png"
    copy = tmp_path / "copy.png"
    Image.new("RGB", (48, 48), "red").save(path)
    copy.write_bytes(path.read_bytes())

    def inspect(index, file, question="Check the labels"):
        return call("inspect_images", index, image_paths=[file.name], question=question, strategy="native")

    llm = ScriptedLLM([inspect(1, path), inspect(2, path, "Check the scale"),
                       inspect(3, copy), inspect(4, path), "done"])
    tool = ImageInspectionTool(llm, workspace_dir=str(tmp_path), native_supported=True)
    engine, events = await run_with_engine(llm, {"inspect_images": tool}, tmp_path)
    assert len([e for e in events if isinstance(e, ToolCallResult) and e.success]) == 4
    assert [sum("已用相同内容" in str(m.content) for m in req) for req in llm.requests] == [0, 0, 0, 1, 1]
    assert not engine._budget.execution_review.verified


@pytest.mark.asyncio
async def test_rewritten_preview_and_new_input_do_not_inherit_old_observations(tmp_path):
    from PIL import Image

    state = budget()
    tool = ImageInspectionTool(ScriptedLLM([]), workspace_dir=str(tmp_path), native_supported=True)
    path = tmp_path / "chart.png"
    args = {"image_paths": [path.name], "question": "Check the chart"}
    state.observe_generated_files({tmp_path / "report.html": (1, 1)}, workspace_dir=str(tmp_path))
    state.record_generated_path(str(path))
    for color in ("red", "blue", "yellow", "green"):
        Image.new("RGB", (32, 32), color).save(path)
        result = await tool.execute(**args)
        assert result.success and result._inspection_keys
        state.observe_completed_call(tool.name, args, result, workspace_dir=str(tmp_path))
    assert not state.pending_deliverable_guidance
    state.sync_user_messages([Message(role="user", content="Check again")])
    state.observe_completed_call(tool.name, args, result, workspace_dir=str(tmp_path))
    assert not state.pending_deliverable_guidance
    for _ in range(4):
        state.observe_completed_call(tool.name, args, result, workspace_dir=str(tmp_path))
    assert len(state.pending_deliverable_guidance) == 1


@pytest.mark.asyncio
async def test_shared_references_do_not_make_different_previews_repeats(tmp_path):
    from PIL import Image

    state = budget()
    tool = ImageInspectionTool(ScriptedLLM([]), workspace_dir=str(tmp_path), native_supported=True)
    refs = [tmp_path / f"{color}.png" for color in ("red", "blue")]
    for ref in refs:
        Image.new("RGB", (32, 32), ref.stem).save(ref)
        state.known_input_paths.add(str(ref))
    state.observe_generated_files({tmp_path / "report.html": (1, 1)}, workspace_dir=str(tmp_path))
    preview = tmp_path / "preview.png"
    state.record_generated_path(str(preview))
    args = {"image_paths": [p.name for p in [*refs, preview]], "question": "Compare with references"}
    for color in ("yellow", "green", "purple", "orange"):
        Image.new("RGB", (32, 32), color).save(preview)
        result = await tool.execute(**args)
        assert result.success and len(result._inspection_keys) == 3
        state.observe_completed_call(tool.name, args, result, workspace_dir=str(tmp_path))
    assert not state.pending_deliverable_guidance
    args["overview"] = False
    for expected_reminders in (0, 1):
        result = await tool.execute(**args)
        assert result.success
        state.observe_completed_call(tool.name, args, result, workspace_dir=str(tmp_path))
        assert len(state.pending_deliverable_guidance) == expected_reminders


@pytest.mark.asyncio
async def test_table_reuse_requires_valid_full_scan_same_source_and_schema(tmp_path):
    from box_agent.tools.file.validate_table_tool import ValidateTableTool

    state = budget()
    tool = ValidateTableTool(str(tmp_path))
    path = tmp_path / "data.csv"
    path.write_text("units\n10\n")

    async def scan(minimum="0", **options):
        args = dict(path=str(path), fields={"units": {"type": "decimal", "minimum": minimum}}, **options)
        result = await tool.execute(**args)
        assert result.success
        state.observe_completed_call(tool.name, args, result, workspace_dir=str(tmp_path))
        return result

    assert not (await scan(dry_run=True))._inspection_keys
    assert not (await scan("11"))._inspection_keys
    first = await scan()
    assert first._inspection_keys and "_inspection_keys" not in first.model_dump()
    await scan("5")
    path.write_text("units\n20\n")
    await scan()
    assert not state.pending_deliverable_guidance
    await scan()
    assert len(state.pending_deliverable_guidance) == 1


async def run_with_engine(llm, tools, root, input_messages=None):
    engine = DefaultToolEngine(tools=tools)
    services = replace(compose_default_kernel_services({"llm": llm, "tools": tools}), tool_engine=engine)
    events = [event async for event in AgentLoopKernel(
        _services=services,
        messages=input_messages or [Message(role="user", content="Run the fixture.")],
        workspace_dir=str(root), max_steps=30,
    ).run()]
    return engine, events


def write_generator(root):
    (root / "draw.py").write_text(
        "from pathlib import Path\nimport sys\nfrom PIL import Image\n"
        "version = int(sys.argv[1])\n"
        "if version >= 0:\n"
        "    Image.new('RGB', (80, 60), (version * 20 % 256, 0, 0)).save('scheme.png')\n"
        "print(Path('scheme.png').resolve())\n"
        "if version == 99: raise SystemExit(1)\n"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["bash", "execute_code"])
@pytest.mark.parametrize("parallel_safe", [False, True], ids=["serial", "parallel"])
async def test_script_repairs_reach_next_request_and_work_can_continue(tmp_path, tool_name, parallel_safe):
    write_generator(tmp_path)
    responses = []
    for version in range(6):
        responses.extend([
            call(tool_name, version, version=version),
            call("inspect_images", version, image_paths=["scheme.png"], instruction="Check for missing content.", strategy="native"),
        ])
    responses.append("Delivered after the remaining corrections.")
    llm = ScriptedLLM(responses)
    inspector = ImageInspectionTool(llm, workspace_dir=str(tmp_path), native_supported=True)
    events = [event async for event in run_agent_loop(
        llm=llm, tools={tool_name: ScriptTool(tool_name, tmp_path, parallel_safe=parallel_safe),
                        "inspect_images": inspector},
        messages=[Message(role="user", content="Draw the fixture and correct concrete defects.")],
        workspace_dir=str(tmp_path), max_steps=20,
    )]

    assert any(isinstance(event, ArtifactEvent) and event.rel_path == "scheme.png" for event in events)
    first_guidance = next((index for index, request in enumerate(llm.requests)
                           if any(isinstance(message.content, str) and "轮检验与修补" in message.content
                                  for message in request)), None)
    assert first_guidance is not None
    assert first_guidance < len(llm.requests) - 2
    results = [event for event in events if isinstance(event, ToolCallResult)]
    assert len(results) == 12 and all(event.success for event in results)
    assert events[-1].stop_reason == "end_turn"
    assert any(isinstance(event, DoneEvent) and "remaining corrections" in event.final_content for event in events)


def test_inspecting_an_unattributed_new_image_does_not_make_it_a_user_input(tmp_path):
    state = budget()
    state.sync_user_messages([], workspace_dir=str(tmp_path))
    image = tmp_path / "new-image.png"
    image.write_bytes(b"new file; no producer evidence")
    state.observe_completed_call("inspect_images", {"image_paths": [str(image)]},
                                 SimpleNamespace(success=True), workspace_dir=str(tmp_path))
    assert str(image) not in state.known_input_paths
    assert str(image) not in state.generated_paths
    assert not state.deliverable_verified_since_write


def test_genuine_user_image_remains_protected(tmp_path):
    state = budget()
    image = tmp_path / "reference.png"
    image.write_bytes(b"user image")
    state.sync_user_messages([Message(role="user", content=f"Analyze {image}")], workspace_dir=str(tmp_path))
    for _ in range(6):
        state.observe_completed_call("inspect_images", {"image_paths": [str(image)]},
                                     SimpleNamespace(success=True), workspace_dir=str(tmp_path))
    assert str(image) in state.known_input_paths
    assert not state.deliverable_verified_since_write
    assert not state.pending_deliverable_guidance


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel_safe", [False, True], ids=["serial", "parallel"])
async def test_printing_an_unchanged_input_path_does_not_claim_a_write(tmp_path, parallel_safe):
    image = tmp_path / "reference.png"
    image.write_bytes(b"original input")

    async def reference(version):
        return ToolResult(success=True, content="[reference.png]")

    llm = ScriptedLLM([call("bash", index, version=index) for index in range(4)] + ["Done."])
    engine, events = await run_with_engine(llm, {"bash": ScriptTool(
        "bash", tmp_path, parallel_safe=parallel_safe, handler=reference,
    )}, tmp_path, [Message(role="user", content=f"Read {image}")])
    assert any(isinstance(event, ArtifactEvent) for event in events)
    assert str(image) in engine._budget.known_input_paths
    assert str(image) not in engine._budget.generated_paths
    assert not engine._budget.deliverable_verified_since_write


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel_safe", [False, True], ids=["serial", "parallel"])
@pytest.mark.parametrize("existing", [False, True], ids=["new-file", "revision"])
async def test_waiting_script_does_not_claim_another_tasks_output(tmp_path, parallel_safe, existing):
    output = tmp_path / "report.html"
    if existing:
        output.write_text("old revision")
    waiting, produced = asyncio.Event(), asyncio.Event()

    async def wait(version):
        waiting.set()
        await produced.wait()
        return ToolResult(success=True, content="No output files.")

    async def produce(version):
        await waiting.wait()
        output.write_text("new revision produced by this call")
        produced.set()
        return ToolResult(success=True, content=f"Written {output}")

    async def run(handler):
        llm = ScriptedLLM([call("bash", 1, version=1), "Done."])
        return await run_with_engine(llm, {"bash": ScriptTool(
            "bash", tmp_path, parallel_safe=parallel_safe, handler=handler,
        )}, tmp_path)

    (waiter, _), (producer, _) = await asyncio.wait_for(asyncio.gather(run(wait), run(produce)), timeout=5)
    assert str(output) not in waiter._budget.generated_paths
    assert not waiter._budget.deliverable_verified_since_write
    assert str(output) in producer._budget.deliverable_verified_since_write


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["bash", "execute_code"])
async def test_script_output_prompts_one_review_without_approving_or_stopping_work(tmp_path, tool_name):
    (tmp_path / "input.csv").write_text("source")
    invoked = []

    async def generate(version):
        invoked.append(version)
        if version == 0:
            return ToolResult(success=True, content="[input.csv]")
        if version == 2:
            return ToolResult(success=False, error="wrong total")
        (tmp_path / "summary.csv").write_text(f"total\n{version}\n")
        return ToolResult(success=True, content="[summary.csv]")

    llm = ScriptedLLM([call(tool_name, i, version=i) for i in range(4)] + ["Fixed."])
    engine, _ = await run_with_engine(llm, {
        tool_name: ScriptTool(tool_name, tmp_path, handler=generate),
    }, tmp_path)
    counts = [sum("脚本已写出文件" in str(m.content) for m in req) for req in llm.requests]
    assert counts == [0, 0, 1, 1, 1]
    review = next(str(m.content) for m in llm.requests[2] if "脚本已写出文件" in str(m.content))
    assert "直接核对交付文件" in review and "临时目录" in review
    assert "不为收尾删除文件" in review
    assert invoked == [0, 1, 2, 3]
    assert not engine._budget.execution_review.verified
    assert (tmp_path / "summary.csv").read_text() == "total\n3\n"


def test_presentation_does_not_trigger_or_consume_script_review_guidance(tmp_path):
    state = budget()
    state.observe_generated_files({tmp_path / "deck.pptx": (1, 2)}, workspace_dir=str(tmp_path))
    for i in range(3):
        state.observe_completed_call(
            "execute_code", {"code": f"inspect_slide({i})"}, ToolResult(success=False, error=f"error {i}"),
        )
    assert not state.pending_deliverable_guidance
    state.observe_generated_files({tmp_path / "result.xlsx": (2, 2)}, workspace_dir=str(tmp_path))
    assert "脚本已写出文件" in state.pending_deliverable_guidance.pop()


def test_script_output_review_skips_scratch_and_resets_for_new_user_request(tmp_path):
    state = budget()
    output = tmp_path / "result.xlsx"
    state.observe_generated_files({tmp_path / "qa" / "copy.xlsx": (1, 2)}, workspace_dir=str(tmp_path))
    assert not state.pending_deliverable_guidance
    state.observe_generated_files({output: (2, 2)}, workspace_dir=str(tmp_path))
    assert "脚本已写出文件" in state.pending_deliverable_guidance.pop()
    messages = [Message(role="user", source="runtime", content="Check the preview.")]
    state.sync_user_messages(messages)
    state.observe_generated_files({output: (3, 2)}, workspace_dir=str(tmp_path))
    assert not state.pending_deliverable_guidance
    messages.append(Message(role="user", content="Update the report."))
    state.sync_user_messages(messages)
    state.observe_generated_files({output: (4, 2)}, workspace_dir=str(tmp_path))
    assert "脚本已写出文件" in state.pending_deliverable_guidance.pop()


def test_changing_scripts_failing_after_output_prompt_diagnosis_without_limiting_retries(tmp_path):
    state = budget()
    state.observe_generated_files({tmp_path / "result.csv": (1, 2)}, workspace_dir=str(tmp_path))
    state.pending_deliverable_guidance.clear()

    def probe(i, success=False):
        args = {"code": f"compare({i})"}
        state.observe_completed_call("execute_code", args, ToolResult(success=success, error=None if success else f"error {i}"))

    probe(0)
    probe(1)
    probe(2, success=True)
    probe(3)
    probe(4)
    assert not state.pending_deliverable_guidance
    probe(5)
    guidance = state.pending_deliverable_guidance.pop()
    assert "连续三次脚本报错" in guidance and "预期值和实际值" in guidance
    assert state.reserve("execute_code", {"code": "compare(6)"}) == (True, None)
    assert not state.execution_review.verified
    for i in range(6, 10):
        probe(i)
    assert not state.pending_deliverable_guidance
    state.sync_user_messages([Message(role="user", content="Investigate a different input.")])
    for i in range(10, 13):
        probe(i)
    assert not state.pending_deliverable_guidance


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["bash", "execute_code"])
async def test_same_check_in_rewritten_scripts_reaches_model_and_allows_repair(tmp_path, name):
    async def check(version):
        if version == 2:
            return ToolResult(success=True, content="source read")
        report = {"file": "report.json", "revision": version, "ok": version == 4,
                  "issues": [] if version == 4 else [{"code": "total", "expected": 7, "actual": 8}]}
        return ToolResult(success=True, content=json.dumps(report))

    field = "command" if name == "bash" else "code"
    llm = ScriptedLLM([
        call(name, 1, version=1, **{field: "check()"}),
        call("inspect_source", 2, version=2),
        call(name, 3, version=3, **{field: "check(verbose=True)"}),
        call(name, 4, version=4, **{field: "repair_and_check()"}),
        "Done.",
    ])
    _, events = await run_with_engine(llm, {
        name: ScriptTool(name, tmp_path, handler=check),
        "inspect_source": ScriptTool("inspect_source", tmp_path, handler=check),
    }, tmp_path)
    assert [sum("相同的检查差异" in str(m.content) for m in req) for req in llm.requests] == [0, 0, 0, 1, 1]
    assert any('"actual": 8' in str(m.content) for m in llm.requests[3] if m.role == "tool")
    assert len([e for e in events if isinstance(e, ToolCallResult) and e.success]) == 4
    assert events[-1].stop_reason == "end_turn"


def test_check_recurrence_is_scoped_to_target_and_evidence():
    state = budget()

    def check(path, actual, revision):
        report = {"status": "valid" if actual == 7 else "invalid", "revision": revision,
                  "issues": [] if actual == 7 else [{"code": "incorrect", "expected": 7, "actual": actual}]}
        result = ToolResult(success=actual == 7, content=json.dumps(report), raw_output=report)
        state.observe_completed_call("check_document", {"path": path}, result)

    check("a", 8, 1)
    check("b", 8, 1)
    check("a", 9, 2)
    check("a", 7, 3)
    check("a", 9, 4)
    assert not state.pending_deliverable_guidance
    check("a", 9, 5)
    check("a", 9, 6)
    assert len(state.pending_deliverable_guidance) == 1
    assert not state.execution_review.verified
    state.pending_deliverable_guidance.clear()
    state.sync_user_messages([Message(role="user", content="New task")])
    check("b", 8, 2)
    assert not state.pending_deliverable_guidance


def test_successful_scan_with_invalid_data_preserves_original_report(tmp_path):
    state = budget()
    args = {"path": str(tmp_path / "input.csv")}
    report = {"valid": False, "errors": [{"record": 3, "field": "amount", "code": "number"}]}
    result = ToolResult(success=True, raw_output=report, content=json.dumps(report))
    for _ in range(2):
        state.observe_completed_call("read_file", args, result.model_copy(update={"raw_output": {"size": 90}}))
    assert not state.pending_deliverable_guidance
    for _ in range(2):
        state.observe_completed_call("validate_table", args, result)
    assert "相同的检查差异" in state.pending_deliverable_guidance.pop()
    assert result.success and result.raw_output == report


@pytest.mark.parametrize("name", ["bash", "execute_code"])
def test_same_exception_in_different_probes_only_prompts_with_matching_detail(name):
    state = budget()
    for index, cause in enumerate(["bad unit", "bad key", "bad key"]):
        message = f"Traceback (most recent call last)\nline {index}\nValueError: {cause}"
        result = (ToolResult(success=False, error="exit 1", content=f"[stderr]:\n{message}\n[exit_code]:\n1")
                  if name == "bash" else ToolResult(success=False, error=message))
        state.observe_completed_call(name, {"command": f"probe {index}"}, result)
        assert len(state.pending_deliverable_guidance) == int(index == 2)
    assert "bad key" not in state.pending_deliverable_guidance[0]


def test_bare_assertion_needs_the_same_failing_expression():
    state = budget()
    for index, expression in enumerate(["assert actual == 1", "assert actual == 2", "assert actual == 2"]):
        trace = (
            f"Traceback (most recent call last)\nCell In[{index}], line {index + 2}\n"
            f"----> {index + 2}    {expression}\n      {index + 3} assert other\nAssertionError: "
        )
        state.observe_completed_call("execute_code", {"code": f"read({index})\n{expression}"},
                                     ToolResult(success=False, error=trace))
        assert len(state.pending_deliverable_guidance) == int(index == 2)
    assert "assert actual" not in state.pending_deliverable_guidance[0]


def test_terminal_shell_report_is_recognized_without_counting_unrelated_json():
    state = budget()
    result = ToolResult(success=False, content='[stderr]:\n{"ok":false,"error":"missing source"}\n[exit_code]:\n1')
    for i in range(2):
        state.observe_completed_call("bash", {"command": f"build {i}"}, ToolResult(
            success=True, content='{"ok":true,"issues":["warning"]}',
        ))
    assert not state.pending_deliverable_guidance
    state.observe_completed_call("bash", {"command": "check all"}, result.model_copy(update={
        "content": 'other output\n{"ok":false,"error":"missing source"}\n[exit_code]:\n1',
    }))
    state.observe_completed_call("bash", {"command": "check one"}, result)
    assert "相同的检查差异" in state.pending_deliverable_guidance.pop()


@pytest.mark.asyncio
async def test_repeated_readonly_script_results_do_not_count_as_repairs(tmp_path):
    write_generator(tmp_path)
    responses = []
    for index, version in enumerate([0, -1, -1, -1, -1, -1]):
        responses.extend([
            call("bash", index, version=version),
            call("inspect_images", index, image_paths=["scheme.png"], instruction="Check the fixture.", strategy="native"),
        ])
    llm = ScriptedLLM(responses + ["Done."])
    engine, _ = await run_with_engine(llm, {
        "bash": ScriptTool("bash", tmp_path),
        "inspect_images": ImageInspectionTool(llm, workspace_dir=str(tmp_path), native_supported=True),
    }, tmp_path)
    target = str(tmp_path / "scheme.png")
    assert engine._budget.deliverable_verified_since_write[target]
    assert engine._budget.deliverable_repair_rounds[target] == 0
    assert not any(isinstance(message.content, str) and "轮检验与修补" in message.content
                   for request in llm.requests for message in request)


@pytest.mark.asyncio
async def test_failed_script_output_stays_unknown_until_successful_recovery(tmp_path):
    write_generator(tmp_path)
    llm = ScriptedLLM([
        call("bash", 0, version=99),
        call("inspect_images", 0, image_paths=["scheme.png"], instruction="Check partial output.", strategy="native"),
        call("bash", 1, version=1),
        call("inspect_images", 1, image_paths=["scheme.png"], instruction="Check recovered output.", strategy="native"),
        "Recovered and delivered.",
    ])
    engine, events = await run_with_engine(llm, {
        "bash": ScriptTool("bash", tmp_path),
        "inspect_images": ImageInspectionTool(llm, workspace_dir=str(tmp_path), native_supported=True),
    }, tmp_path)
    target = str(tmp_path / "scheme.png")
    results = [event for event in events if isinstance(event, ToolCallResult)]
    assert not results[0].success
    assert all(result.success for result in results[1:])
    assert target not in engine._budget.known_input_paths
    assert engine._budget.deliverable_verified_since_write[target]
    assert engine._budget.deliverable_repair_rounds[target] == 0
    assert events[-1].stop_reason == "end_turn"


def test_exact_inspection_and_unchanged_output_do_not_touch_another_deliverable(tmp_path):
    state = budget()
    first, second = tmp_path / "first.png", tmp_path / "second.png"
    for target in (first, second):
        target.write_bytes(b"initial image")
    signatures = {target: file_signature(target) for target in (first, second)}
    state.observe_generated_files(signatures, workspace_dir=str(tmp_path))
    for _ in range(6):
        state.observe_completed_call("inspect_images", {"image_paths": [str(first)]},
                                     SimpleNamespace(success=True), workspace_dir=str(tmp_path))
        state.observe_generated_files({first: signatures[first]}, workspace_dir=str(tmp_path))
    assert state.deliverable_verified_since_write[str(first)]
    assert not state.deliverable_verified_since_write[str(second)]
    assert state.deliverable_repair_rounds[str(first)] == 0
    first.write_bytes(b"corrected first image")
    state.observe_generated_files({first: file_signature(first)}, workspace_dir=str(tmp_path))
    assert state.deliverable_repair_rounds[str(first)] == 1
    assert state.deliverable_repair_rounds[str(second)] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["bash", "execute_code"])
@pytest.mark.parametrize("parallel_safe", [False, True], ids=["serial", "parallel"])
@pytest.mark.parametrize("independent_check", [False, True], ids=["generation-only", "inspect-then-edit"])
async def test_render_words_in_a_generator_do_not_count_as_independent_checks(
    tmp_path, tool_name, parallel_safe, independent_check,
):
    write_generator(tmp_path)
    arguments = ({"command": "xelatex scheme.tex"} if tool_name == "bash"
                 else {"code": "Image.open('scheme.png')"})
    responses = [call(tool_name, index, version=index, **arguments) for index in range(4)]
    llm = ScriptedLLM([])
    if independent_check:
        responses.extend([
            call("inspect_images", 0, image_paths=["scheme.png"], instruction="Check the fixture.", strategy="native"),
            call(tool_name, 4, version=4, **arguments),
        ])
    llm.responses = iter(responses + ["Done."])
    engine, events = await run_with_engine(llm, {
        tool_name: ScriptTool(tool_name, tmp_path, parallel_safe=parallel_safe),
        "inspect_images": ImageInspectionTool(llm, workspace_dir=str(tmp_path), native_supported=True),
    }, tmp_path)
    target = str(tmp_path / "scheme.png")
    assert engine._budget.deliverable_repair_rounds[target] == int(independent_check)
    assert not engine._budget.deliverable_verified_since_write[target]
    assert not any(isinstance(message.content, str) and "轮检验与修补" in message.content
                   for request in llm.requests for message in request)
    assert events[-1].stop_reason == "end_turn"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["bash", "execute_code"])
@pytest.mark.parametrize("earlier_tool", ["read_file", "failed-script"])
@pytest.mark.parametrize("output_kind", ["ordinary", "long-text"])
async def test_parallel_display_dedup_does_not_hide_a_successful_producers_write(
    tmp_path, tool_name, earlier_tool, output_kind,
):
    write_generator(tmp_path)
    generator = ScriptTool(tool_name, tmp_path)

    async def handler(version):
        if version == 0:
            return ToolResult(success=earlier_tool == "read_file", content="[scheme.png]",
                              error=None if earlier_tool == "read_file" else "Script failed.")
        result = await generator.execute(version)
        if output_kind == "long-text":
            result.content = "diagnostic output\n" * 45000 + str(tmp_path / "scheme.png") + "\n" + "more output\n" * 45000
            result._artifact_evidence_files = ()
        return result

    first_name = "read_file" if earlier_tool == "read_file" else tool_name
    tools = {name: ScriptTool(name, tmp_path, parallel_safe=True, handler=handler)
             for name in {tool_name, first_name}}
    llm = ScriptedLLM([[call(first_name, 0, version=0), call(tool_name, 1, version=1)], "Done."])
    engine, events = await run_with_engine(llm, tools, tmp_path)
    target = str(tmp_path / "scheme.png")
    assert target in engine._budget.generated_paths
    assert engine._budget.deliverable_repair_rounds[target] == 0
    assert not engine._budget.deliverable_verified_since_write[target]
    assert any(isinstance(event, ArtifactEvent) and event.abs_path == target for event in events)
    if output_kind == "long-text":
        producer = next(event for event in events if isinstance(event, ToolCallResult)
                        and event.tool_call_id == f"{tool_name}-1")
        target_is_hidden = target not in producer.content
        assert target_is_hidden
    assert events[-1].stop_reason == "end_turn"


def test_mixed_exact_and_derived_inspections_track_both_targets(tmp_path):
    state = budget()
    first, slide = tmp_path / "first.png", tmp_path / "slide_02.html"
    for target in (first, slide):
        target.write_bytes(b"initial content")
    state.observe_generated_files({target: file_signature(target) for target in (first, slide)},
                                  workspace_dir=str(tmp_path))
    ok = SimpleNamespace(success=True)
    state.observe_completed_call("inspect_images", {"image_paths": [str(first)]}, ok, workspace_dir=str(tmp_path))
    state.observe_completed_call("inspect_images", {"image_paths": [str(first), "renders/slide_02.png"]},
                                 ok, workspace_dir=str(tmp_path))
    assert state.deliverable_verified_since_write[str(first)]
    assert state.deliverable_verified_since_write[str(slide)]
    slide.write_bytes(b"corrected slide content")
    state.observe_generated_files({slide: file_signature(slide)}, workspace_dir=str(tmp_path))
    assert state.deliverable_repair_rounds[str(slide)] == 1
    assert state.deliverable_repair_rounds[str(first)] == 0


def test_unmatched_or_ambiguous_inspection_does_not_check_a_pending_output(tmp_path):
    state = budget()
    targets = [tmp_path / "first.png", tmp_path / "slide.html", tmp_path / "slide.pdf"]
    for target in targets:
        target.write_bytes(b"initial content")
    state.observe_generated_files({target: file_signature(target) for target in targets}, workspace_dir=str(tmp_path))
    state.observe_completed_call("inspect_images", {"image_paths": ["unknown.png", "renders/slide.png"]},
                                 SimpleNamespace(success=True), workspace_dir=str(tmp_path))
    assert not any(state.deliverable_verified_since_write.values())
    # A previous inspection of one same-stem file does not disambiguate which
    # source this preview belongs to.
    state.deliverable_verified_since_write[str(targets[1])] = True
    state.observe_completed_call("inspect_images", {"image_paths": ["renders/slide.png"]},
                                 SimpleNamespace(success=True), workspace_dir=str(tmp_path))
    assert not state.deliverable_verified_since_write[str(targets[2])]


@pytest.mark.parametrize("tool_name", ["bash", "execute_code"])
def test_rendering_another_output_does_not_check_the_pending_file(tmp_path, tool_name):
    state = budget()
    first = tmp_path / "first.png"
    first.write_bytes(b"first output")
    state.observe_generated_files({first: file_signature(first)}, workspace_dir=str(tmp_path))
    argument = "command" if tool_name == "bash" else "code"
    state.observe_completed_call(tool_name, {argument: "soffice --headless --convert-to pdf second.docx"},
                                 SimpleNamespace(success=True, raw_output=None), workspace_dir=str(tmp_path))
    assert not state.deliverable_verified_since_write[str(first)]


@pytest.mark.asyncio
@pytest.mark.parametrize("parallel_safe", [False, True], ids=["serial", "parallel"])
@pytest.mark.parametrize("unknown_reason", ["incomplete-scan", "intermediate-output"])
async def test_unproven_or_intermediate_script_outputs_do_not_become_deliverables(
    tmp_path, monkeypatch, parallel_safe, unknown_reason,
):
    if unknown_reason == "incomplete-scan":
        monkeypatch.setattr("box_agent.tools.engine.engine._snapshot_workspace_signatures", lambda *_: None)
    target = tmp_path / "scheme.png"

    async def produce(version):
        target.write_bytes(b"generated image")
        return ToolResult(success=True, content="[scheme.png]", raw_output=(
            {"type": "intermediate_asset", "path": str(target)}
            if unknown_reason == "intermediate-output" else None
        ))

    llm = ScriptedLLM([call("bash", 0, version=0, command="Image.open('scheme.png')"), "Done."])
    engine, events = await run_with_engine(llm, {"bash": ScriptTool(
        "bash", tmp_path, parallel_safe=parallel_safe, handler=produce,
    )}, tmp_path)
    assert not engine._budget.deliverable_verified_since_write
    assert not engine._budget.deliverable_repair_rounds
    assert events[-1].stop_reason == "end_turn"


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["bash", "execute_code"])
async def test_repeated_save_receipts_are_not_independent_checks(tmp_path, name):
    from box_agent.tools.file.verify_excel_tool import VerifyExcelTool

    output = tmp_path / ("monthly-" + "x" * 92 + ".xlsx")

    async def generate(version):
        output.write_bytes(b"data" * version)
        return ToolResult(success=True, content=f"Saved {output}\nrows=120")

    field = "command" if name == "bash" else "code"
    llm = ScriptedLLM([
        *(call(name, i, version=i, **{field: "python build.py"}) for i in range(1, 4)), "Done.",
    ])
    verifier = VerifyExcelTool(str(tmp_path), python=sys.executable)
    engine, events = await run_with_engine(llm, {
        name: ScriptTool(name, tmp_path, handler=generate), verifier.name: verifier,
    }, tmp_path)
    assert events[-1].stop_reason == "end_turn"
    assert str(output) not in engine._budget.deliverable_repair_rounds
    assert str(output) not in engine._budget.deliverable_verified_since_write
    notices = [str(m.content) for m in llm.requests[-1] if m.role == "user"]
    assert not any("已多次改写" in text or "已保存 Excel" in text for text in notices)
    assert not any("三次脚本" in text or "预览开头" in text for text in notices)


@pytest.mark.parametrize("rendered", [False, True])
def test_render_does_not_create_or_erase_workbook_check(tmp_path, rendered):
    state = ToolBudgetState({}, None, 3)
    book = str(tmp_path / "stock.xlsx")
    state.deliverable_verified_since_write[book] = not rendered
    state.observe_completed_call(
        "bash", {"command": "soffice stock.xlsx"}, ToolResult(success=rendered),
        workspace_dir=str(tmp_path),
    )
    assert state.deliverable_verified_since_write[book] is not rendered


@pytest.mark.asyncio
async def test_workbook_checks_are_independent_of_visual_repairs_and_previews(tmp_path, monkeypatch):
    from box_agent.tools.file.verify_excel_tool import VerifyExcelTool

    book = tmp_path / "stock.xlsx"
    verifier = VerifyExcelTool(str(tmp_path), python=sys.executable)
    checks = []

    async def inspect_excel(directory):
        checks.append(book.read_bytes())
        return {"status": "valid", "issues": [], "business": "not_requested"}

    async def script(version):
        if version == 0:
            return ToolResult(success=False, error="Preview unavailable")
        if version == -1:
            return ToolResult(success=True, content="Rendered stock.xlsx")
        book.write_bytes(b"x" * version)
        return ToolResult(success=True, content="Saved stock.xlsx")

    monkeypatch.setattr(verifier, "_run", inspect_excel)
    steps = [
        call("bash", 1, command="build", version=1),
        call("bash", 2, command="soffice stock.xlsx", version=-1),
        call("bash", 3, command="build", version=2),
        call("verify_excel", 4, path=book.name),
        call("bash", 5, command="soffice stock.xlsx", version=0),
        call("bash", 6, command="build", version=3),
        call("verify_excel", 7, path=book.name),
        call("bash", 8, command="build", version=4),
        call("verify_excel", 9, path=book.name),
        call("bash", 10, command="fix a required field", version=5),
        call("verify_excel", 11, path=book.name),
    ]
    llm = ScriptedLLM([*steps, "Done."])
    engine, events = await run_with_engine(llm, {
        "bash": ScriptTool("bash", tmp_path, handler=script), verifier.name: verifier,
    }, tmp_path)
    assert checks == [b"xx", b"xxx", b"xxxx", b"xxxxx"]
    assert events[-1].stop_reason == "end_turn"
    assert str(book) not in engine._budget.deliverable_repair_rounds
    assert not any("轮检验与修补" in str(m.content) or "无需继续调整样式" in str(m.content)
                   for m in llm.requests[-1])


def test_revision_notice_does_not_consume_later_visual_repair_notice(tmp_path):
    state = budget()
    page = tmp_path / "report.html"
    workspace = str(tmp_path)
    state.observe_generated_files({page: (0, 1)}, workspace_dir=workspace)
    for i in range(1, 7):
        state.observe_deliverable_revisions({page: (i - 1, 1)}, {page: (i, 1)}, workspace_dir=workspace)
        if i >= 2:
            state.observe_completed_call("bash", {"command": "playwright report.html"},
                                         ToolResult(success=True), workspace_dir=workspace)
    assert len(state.pending_deliverable_guidance) == 2
    assert "已多次改写" in state.pending_deliverable_guidance[0]
    assert "主观审美" in state.pending_deliverable_guidance[1]
    assert state.deliverable_verified_since_write[str(page)]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["execute_code", "bash"])
async def test_silent_html_revisions_expire_old_qa_without_claiming_other_files(tmp_path, name):
    html = tmp_path / "viewer.html"

    async def handler(version):
        if version == 1:
            return ToolResult(success=True, content="checked")
        if version >= 2:
            (tmp_path / "unrelated.html").write_text(str(version))
        html.write_text("<script>start()</script>" + " " * version)
        return ToolResult(success=True, content=str(html) if version == 0 else "ok")

    field = "command" if name == "bash" else "code"
    llm = ScriptedLLM([
        call(name, i, version=i, **{field: ("playwright viewer.html" if i == 1
                                           else "update viewer.html")})
        for i in range(6)
    ] + ["Done."])
    engine, _ = await run_with_engine(llm, {name: ScriptTool(name, tmp_path, handler=handler)}, tmp_path)
    state = engine._budget
    assert not state.deliverable_verified_since_write[str(html)]
    assert str(tmp_path / "unrelated.html") not in state.deliverable_verified_since_write
    assert state.script_revisions[str(html)] == 4
    assert str(html) not in state.deliverable_convergence_notified
    guidance = [str(m.content) for m in llm.requests[-1] if "已多次改写" in str(m.content)]
    assert len(guidance) == 1 and "最终版本" in guidance[0] and "动画" not in guidance[0]
    assert len(llm.requests) == 7


@pytest.mark.asyncio
@pytest.mark.parametrize("effect", ["rewrite", "delete", "unchanged"])
async def test_failed_script_invalidates_only_changed_tracked_pages(tmp_path, effect):
    page = tmp_path / "dashboard.html"

    async def handler(version):
        if version == 0:
            page.write_text("<html>Original</html>")
            return ToolResult(success=True, content=str(page))
        if version == 1:
            return ToolResult(success=True, content="checked")
        if effect == "rewrite":
            page.write_text("<script>missing()</script>")
        elif effect == "delete":
            page.unlink()
        (tmp_path / "other.html").write_text("unrelated")
        return ToolResult(success=False, error="verification failed")

    commands = ["create", "playwright dashboard.html", "rewrite && verify"]
    llm = ScriptedLLM([call("bash", i, version=i, command=cmd)
                       for i, cmd in enumerate(commands)] + ["Done."])
    engine, _ = await run_with_engine(llm, {"bash": ScriptTool("bash", tmp_path, handler=handler)}, tmp_path)
    assert engine._budget.deliverable_verified_since_write == {str(page): effect == "unchanged"}


@pytest.mark.asyncio
async def test_reading_source_and_publishing_a_deck_do_not_inject_numeric_claims(tmp_path):
    from pptx import Presentation
    from box_agent.tools.file.read_tool import ReadTool
    from box_agent.tools.file_tools import WriteTool
    from box_agent.tools.publish_artifact_tool import PublishArtifactTool

    (tmp_path / "brief.md").write_text("计划交付 2,500 件，实际退回 180 件，周五复盘。")
    deck = Presentation()
    deck.slides.add_slide(deck.slide_layouts[6])
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    text = "净交付 2,300 件，试行两周"
    slide.shapes.add_textbox(0, 0, 2000000, 500000).text = text
    slide.notes_slide.notes_text_frame.text = text
    deck.save(tmp_path / "report.pptx")
    llm = ScriptedLLM([
        call("read_file", 1, path="brief.md"),
        call("write_file", 2, path="deck/outline.md",
             content="净交付 2,300 件由 2,500−180 推得。建议试行两周。"),
        call("publish_artifact", 3, path="report.pptx"),
        "Done.",
    ])
    tools = {tool.name: tool for tool in (ReadTool(str(tmp_path)), WriteTool(str(tmp_path)),
                                         PublishArtifactTool(tmp_path))}
    _, events = await run_with_engine(llm, tools, tmp_path)
    assert all(e.success for e in events if isinstance(e, ToolCallResult))
    before = "\n".join(str(m.content) for m in llm.requests[2])
    after = "\n".join(str(m.content) for m in llm.requests[3])
    assert "2320" not in before and "演示文稿数字复核" not in after
    assert "第2页备注" not in after
    assert len(llm.requests) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("percent, conflict", [("45%", True), ("60%", False)])
async def test_percentage_only_outline_is_checked_by_story_and_not_the_tool_engine(tmp_path, percent, conflict):
    from box_agent.tools.file_tools import WriteTool

    llm = ScriptedLLM([
        call("write_file", 1, path="deck/outline.md", content=f"## 结构\n六成来自直营\n直营 {percent}"),
        "Done.",
    ])
    _, events = await run_with_engine(
        llm, {"write_file": WriteTool(str(tmp_path))}, tmp_path,
        [Message(role="user", content=f"做一份渠道分析 PPT。直营 {percent}。")],
    )
    assert any(isinstance(e, ToolCallResult) and e.success for e in events)
    hints = [str(m.content) for m in llm.requests[1] if "文字占比" in str(m.content)]
    assert not hints and len(llm.requests) == 2
    from runpy import run_path
    from pathlib import Path

    script = Path(__file__).parents[1] / "box_agent/skills/presentation-design/skills/sn-ppt-dsl/scripts/check_numbers.py"
    report = run_path(str(script))["check_numbers"](tmp_path / "deck/outline.md")
    assert (report["status"] == "review") == conflict


@pytest.mark.asyncio
async def test_committing_an_interactive_page_does_not_inject_playback_instructions(tmp_path):
    from pathlib import Path
    from box_agent.tools.file_tools import WriteTool
    from box_agent.tools.skill_loader import SkillLoader
    from box_agent.tools.skill_tool import GetSkillTool

    loader = SkillLoader(sources=[(Path(__file__).parents[1] / "box_agent/skills", "builtin")])
    loader.discover_skills()
    llm = ScriptedLLM([
        call("write_file", 1, path="form.html", content="<input type=range>"),
        call("write_file", 2, path="walk.html", content='<input type="range">', chunk_index=0, final=False),
        call("write_file", 3, path="walk.html", content="<script>requestAnimationFrame(draw)</script>",
             chunk_index=1, final=True),
        "Done.",
    ])
    tools = {tool.name: tool for tool in (WriteTool(str(tmp_path)), GetSkillTool(loader),
                                         ScriptTool("bash", tmp_path))}
    _, events = await run_with_engine(llm, tools, tmp_path, [
        Message(role="user", content="HTML 动画，时间轴范围 0 至 15 秒。"),
        Message(role="user", source="runtime", content="时间范围 10 到 35 秒。"),
    ])
    assert all(e.success for e in events if isinstance(e, ToolCallResult))
    for marker in ("时间源", "--range", "--stage", "--phase", "check_motion.py", "--target"):
        assert marker not in str(llm.requests)
    assert len(llm.requests) == 4


@pytest.mark.parametrize("name", ["report.pdf", "table.xlsx", "display.html", "pitch.pptx", "chart.svg"])
@pytest.mark.parametrize("failed", [False, True])
def test_silent_edits_invalidate_only_the_tracked_version(tmp_path, name, failed):
    state = budget()
    path = tmp_path / name
    path.write_bytes(b"old")
    state.observe_completed_call("publish_artifact", {"path": name}, SimpleNamespace(success=True),
                                 workspace_dir=str(tmp_path))
    state.deliverable_verified_since_write[str(path)] = True
    for n in range(5):
        before = {path: file_signature(path)}
        path.write_bytes(b"revised" + b"." * n)
        after = None if failed else {path: file_signature(path)}
        assert state.observe_deliverable_revisions(before, after, workspace_dir=str(tmp_path))
        assert not state.deliverable_verified_since_write[str(path)]
    assert len(state.pending_deliverable_guidance) == 1
    assert name in state.pending_deliverable_guidance[0]


@pytest.mark.asyncio
async def test_tool_engine_does_not_guess_time_semantics_from_code(tmp_path):
    async def handler(version):
        return ToolResult(success=True, content="rows exported")

    double = "offset = pd.Timedelta(hours=9)\nlocal = (timestamps + offset).dt.tz_convert(zone)"
    normal = "local = timestamps.dt.tz_convert(zone)"
    llm = ScriptedLLM([call("execute_code", i, version=i, code=code)
                       for i, code in enumerate([normal, double, double])] + ["Done."])
    _, events = await run_with_engine(llm, {"execute_code": ScriptTool("execute_code", tmp_path, handler=handler)}, tmp_path)
    assert all(e.success for e in events if isinstance(e, ToolCallResult))
    assert "时区复核" not in str(llm.requests)
    assert len(llm.requests) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["html", "pdf", "xlsx"])
async def test_repeated_draft_edits_get_one_generic_reminder_before_publication(tmp_path, suffix):
    from pathlib import Path
    from box_agent.tools.publish_artifact_tool import PublishArtifactTool
    from box_agent.tools.skill_loader import SkillLoader
    from box_agent.tools.skill_tool import GetSkillTool

    loader = SkillLoader(sources=[(Path(__file__).parents[1] / "box_agent/skills", "builtin")])
    loader.discover_skills()
    publisher = PublishArtifactTool(tmp_path)

    async def handler(version):
        _, draft = next(iter(publisher._pending.values()))
        if version != 1:
            draft.write_text('<input type="range"><script>requestAnimationFrame(tick)</script>' + " " * version)
        return ToolResult(success=True, content="saved")

    llm = ScriptedLLM([
        call("publish_artifact", 0, action="begin", path=f"presentation/movie.{suffix}"),
        *(call("bash", i+1, command="generate", version=i) for i in range(7)),
        "Done.",
    ])
    tools = {tool.name: tool for tool in (publisher, GetSkillTool(loader),
                                          ScriptTool("bash", tmp_path, handler=handler))}
    engine, _ = await run_with_engine(llm, tools, tmp_path, [
        Message(role="user", content="交互 HTML 动画，时间轴范围 0 到 25 秒。"),
    ])
    assert "check_motion.py" not in str(llm.requests[1])
    assert "--range" not in str(llm.requests) and "--sweep" not in str(llm.requests)
    notices = [str(m.content) for m in llm.requests[-1] if "暂存稿已多次" in str(m.content)]
    assert len(notices) == 1 and "commit" in notices[0]
    assert not engine._budget.deliverable_verified_since_write
    assert not (tmp_path / f"presentation/movie.{suffix}").exists()


def test_repeated_preview_review_does_not_verify_or_stop_the_task(tmp_path):
    state = budget()
    page = tmp_path / "moving.html"
    state.observe_generated_files({page: (1, 1)}, workspace_dir=str(tmp_path))
    pair = ["start.png", "finish.png"]
    for name in pair:
        (tmp_path / name).write_bytes(b"preview")
        state.record_generated_path(str(tmp_path / name))

    def inspect(paths, success=True):
        state.observe_completed_call(
            "inspect_images", {"image_paths": paths}, SimpleNamespace(success=success),
            workspace_dir=str(tmp_path),
        )

    inspect(pair)
    inspect(pair, success=False)
    inspect(pair[::-1])
    assert not state.pending_deliverable_guidance
    for _ in range(5):
        inspect(pair)
    assert len(state.pending_deliverable_guidance) == 1
    assert "同一组预览" in state.pending_deliverable_guidance[0]
    assert not state.deliverable_verified_since_write[str(page)]


def test_preview_groups_can_vary_without_restarting_the_review(tmp_path):
    state = budget()
    page = tmp_path / "route.html"
    state.observe_generated_files({page: (1, 1)}, workspace_dir=str(tmp_path))
    for name in "abcdef":
        path = tmp_path / f"{name}.png"
        path.write_bytes(b"preview")
        state.record_generated_path(str(path))

    def inspect(group):
        state.observe_completed_call(
            "inspect_images", {"image_paths": [f"{name}.png" for name in group]},
            SimpleNamespace(success=True), workspace_dir=str(tmp_path),
        )

    for frames in ("abc", "bcd", "cde", "efa", "efb", "ec"):
        inspect(frames)
    assert not state.pending_deliverable_guidance
    for frames in ("abcd", "acd", "abcd", "acd"):
        inspect(frames)
    assert len(state.pending_deliverable_guidance) == 1
    assert not state.deliverable_verified_since_write[str(page)]


@pytest.mark.asyncio
@pytest.mark.parametrize("success", [True, False])
async def test_reported_runtime_errors_prevent_verification_without_suggesting_a_dom_fix(tmp_path, success):
    from pathlib import Path
    from box_agent.tools.file_tools import WriteTool
    from box_agent.tools.skill_loader import SkillLoader
    from box_agent.tools.skill_tool import GetSkillTool

    loader = SkillLoader(sources=[(Path(__file__).parents[1] / "box_agent/skills", "builtin")])
    loader.discover_skills()
    body = """<input type="range"><output id="speed-meter"></output>
<script>
const lookup = id => document.getElementById(id);
const view = lookup('speed-meter');
requestAnimationFrame(() => { view.value = '5' });
</script>"""
    page = tmp_path / "journey.html"

    async def run(version):
        if version == 1:
            page.write_text(body.replace(' id="speed-meter"', ''))
        error = "Cannot set properties of null (setting 'value')"
        return ToolResult(success=success, content=error if success else "", error="" if success else error)

    llm = ScriptedLLM([
        call("write_file", 1, path=page.name, content=body),
        call("bash", 2, command="python update_and_check.py", version=1),
        call("bash", 3, command="playwright journey.html", version=2),
        "Done.",
    ])
    tools = {tool.name: tool for tool in (WriteTool(str(tmp_path)), GetSkillTool(loader),
                                         ScriptTool("bash", tmp_path, handler=run))}
    engine, _ = await run_with_engine(llm, tools, tmp_path)
    assert "已移除" not in str(llm.requests)
    assert not engine._budget.deliverable_verified_since_write[str(page)]
    assert len(llm.requests) == 4
    assert page.read_text() == body.replace(' id="speed-meter"', '')


@pytest.mark.asyncio
@pytest.mark.parametrize("skill, request_text", [
    ("xlsx", "把视频观看率 60% 和完播率 40% 做成静态条形图，放进 Excel，不做动画。"),
    ("xlsx", "Make a static bar chart of video plays (65%) and skips (35%) in a workbook."),
    ("browser-use", "检查 HTML 动画教程的时间轴文案，整理成表格。"),
])
async def test_reading_a_skill_does_not_add_motion_guidance(tmp_path, skill, request_text):
    from pathlib import Path
    from box_agent.tools.skill_loader import SkillLoader
    from box_agent.tools.skill_tool import GetSkillTool

    loader = SkillLoader(sources=[(Path(__file__).parents[1] / "box_agent/skills", "builtin")])
    loader.discover_skills()
    llm = ScriptedLLM([call("get_skill", 1, skill_name=skill), "Done."])
    tools = {"get_skill": GetSkillTool(loader), "bash": ScriptTool("bash", tmp_path)}
    _, events = await run_with_engine(llm, tools, tmp_path, [Message(role="user", content=request_text)])
    results = [e for e in events if isinstance(e, ToolCallResult)]
    assert len(results) == 1 and results[0].success
    assert len(llm.requests) == 2
    following = [str(m.content) for m in llm.requests[1] if m.role != "tool"]
    for marker in ("同一比例绘制", "getPointAtLength", "check_motion.py"):
        assert not any(marker in text for text in following)


@pytest.mark.asyncio
@pytest.mark.parametrize("request_text, action, answer", [
    ("能简单打个招呼吗？", None, "你好！"),
    ("把‘七成来自渠道，渠道 30%’翻译成英语。", None, "70% comes from the channel. Channel 30%."),
    ("把代码里的 result 改名为 total。", "code", "变量已改名。"),
    ("制作静态活动页，陈列视频完播率 60% 和观看率 40%，不做动画。", "web", "页面已保存。"),
    ("把试行三周的通知整理为简单的 Markdown。", "doc", "已保存。"),
])
async def test_everyday_requests_use_only_the_requested_calls(tmp_path, request_text, action, answer):
    from box_agent.events import InjectedMessageEvent
    from box_agent.tools.file_tools import EditTool, WriteTool

    steps = []
    if action == "code":
        (tmp_path / "sum.py").write_text("result = sum(items)\n")
        steps.append(call("edit_file", 1, path="sum.py", old_str="result", new_str="total"))
    elif action == "web":
        steps.append(call("write_file", 1, path="index.html", content="<p>完播率 60% 观看率 40%</p>"))
    elif action == "doc":
        steps.append(call("write_file", 1, path="outline.md", content="## 通知\n试行三周。"))
    llm = ScriptedLLM([*steps, answer])
    tools = {tool.name: tool for tool in (WriteTool(str(tmp_path)), EditTool(str(tmp_path)))}
    _, events = await run_with_engine(llm, tools, tmp_path, [Message(role="user", content=request_text)])
    results = [event for event in events if isinstance(event, ToolCallResult)]
    assert len(llm.requests) == 1 + len(steps)
    assert len(results) == len(steps) and all(event.success for event in results)
    assert not any(isinstance(event, InjectedMessageEvent) for event in events)
    assert not any(word in str(llm.requests) for word in
                   ("check_motion.py", "数字复核", "时区复核", "getPointAtLength", "--sweep"))
    if action == "code":
        assert (tmp_path / "sum.py").read_text() == "total = sum(items)\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["bash", "execute_code"])
@pytest.mark.parametrize("retry", [False, True])
async def test_unsuccessful_recheck_revokes_only_its_target_until_success(tmp_path, tool_name, retry):
    from box_agent.tools.file_tools import WriteTool

    async def run(version):
        if version == 3:
            return ToolResult(success=False, error="browser exited")
        return ToolResult(success=True, content="checked")

    pages = ["primary.html", "secondary.html"]
    actions = [call("write_file", i, path=name, content="<p>Ready</p>") for i, name in enumerate(pages)]
    checks = [*pages, pages[0]]
    if retry:
        checks.append(pages[0])
    for i, name in enumerate(checks, start=1):
        key = "command" if tool_name == "bash" else "code"
        actions.append(call(tool_name, i, version=i, **{key: f"playwright {name}"}))
    tools = {"write_file": WriteTool(str(tmp_path)), tool_name: ScriptTool(tool_name, tmp_path, handler=run)}
    engine, events = await run_with_engine(ScriptedLLM([*actions, "Done."]), tools, tmp_path)
    assert [e.success for e in events if isinstance(e, ToolCallResult)] == [True] * 4 + [False] + [True] * retry
    assert engine._budget.deliverable_verified_since_write == {
        str(tmp_path / pages[0]): retry, str(tmp_path / pages[1]): True,
    }
    revised = tmp_path / pages[0]
    revised.write_text("<p>Revised after check</p>")
    engine._budget.observe_generated_files({revised: file_signature(revised)}, workspace_dir=str(tmp_path))
    assert engine._budget.deliverable_repair_rounds[str(revised)] == int(retry)


@pytest.mark.parametrize("content", ['{"ok":false}', '[{"issues":["failed"]}]', "TypeError: failed"])
def test_explicit_failure_revokes_only_the_checked_file(tmp_path, content):
    state = budget()
    names = [str(tmp_path / f"{name}.html") for name in ("invoice", "summary")]
    state.deliverable_verified_since_write = dict.fromkeys(names, True)
    state.observe_completed_call("bash", {"command": "playwright invoice.html"},
                                 ToolResult(success=True, content=content), workspace_dir=str(tmp_path))
    assert state.deliverable_verified_since_write == {names[0]: False, names[1]: True}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [
    "rows", "structure", "invalid", "unverified", "workbook_changed", "source_changed",
    "other_workbook", "text_check", "no_tool",
])
async def test_script_content_never_triggers_a_workbook_verdict(tmp_path, monkeypatch, case):
    from box_agent.tools.file.verify_excel_tool import VerifyExcelTool

    output, source = tmp_path / "sales.xlsx", tmp_path / "orders.csv"
    source.write_bytes(b"id,qty\n1,3\n")
    tool = VerifyExcelTool(str(tmp_path), allow_full_access=False, python=sys.executable)
    executed = []

    async def worker(directory):
        if case in ("invalid", "unverified"):
            return {"status": case, "issues": [{"code": "failed_comparison"}]}
        return {"status": "valid", "issues": [],
                "business": "not_requested" if case == "structure" else {"rows": 1, "fields": ["net"]}}

    monkeypatch.setattr(tool, "_run", worker)

    async def script(version):
        executed.append(version)
        if version == 0:
            output.write_bytes(b"original")
            return ToolResult(success=True, content="Saved sales.xlsx")
        if version == 1 and case in ("workbook_changed", "source_changed"):
            changed = output if case == "workbook_changed" else source
            changed.write_bytes(b"changed!")
        return ToolResult(success=True, content="ok")

    tools = {"bash": ScriptTool("bash", tmp_path, handler=script)}
    args = {"path": output.name}
    if case != "structure":
        args.update(source=source.name, sheet="Orders", key="id", rules={"net": "qty * 2"})
    steps = [call("bash", 0, version=0, command="python create.py")]
    if case != "no_tool":
        tools[tool.name] = tool
        steps.append(call(tool.name, 1, **args))
    target = "other.xlsx" if case == "other_workbook" else output.name
    cmd = f"book = load_workbook('{target}'); rows = csv.DictReader(open('orders.csv')); assert book['Orders']['B2'].value == 6"
    if case == "text_check":
        cmd = "print(load_workbook('sales.xlsx')['Notes']['A1'].value)"
    steps.extend(call("bash", index+1, version=index, command=cmd) for index in (1, 2))
    from box_agent.tools.execution_result_tool import ReportExecutionResultTool

    receipt = ReportExecutionResultTool()
    tools[receipt.name] = receipt
    fallback = case in ("workbook_changed", "source_changed", "invalid", "unverified")
    steps.append("Done.")
    if fallback:
        steps.append(call(receipt.name, 5, outcome="partial", summary="Draft",
                          changes=[{"reference": output.name, "summary": "Created"}],
                          known_limitations=["Not verified"]))
    llm = ScriptedLLM(steps)
    engine, events = await run_with_engine(llm, tools, tmp_path)
    assert len(llm.requests) == len(steps)
    if fallback:
        assert "WORKBOOK_" in str(llm.requests[-1])
        assert events[-1].final_content == "Draft"
    assert executed == [0, 1, 2] and events[-1].stop_reason == "end_turn"
    assert "已保存 Excel" not in str(llm.requests[1])
    if case != "no_tool":
        assert str(output) in engine._budget.generated_paths
    notices = [msg for msg in llm.requests[-1] if "本轮已按原始数据" in str(msg.content)]
    assert not notices


def test_jupyter_retry_ignores_only_the_execution_number(tmp_path):
    from box_agent.tools.engine.call_contracts import ToolCallRecord

    state = budget()
    tool = ScriptTool("execute_code", tmp_path)
    args = {"code": "audit_log(data)", "version": 1}
    attempted = ToolCallRecord("first", tool.name, tool.name, args, tool)
    for number in (108, 111, 114):
        assert state.reserve(tool.name, args)[0]
        assert state.reject_repeated_failure(attempted) is None
        original = f"TypeError  Traceback (most recent call last)\nCell In[{number}], line 9\nTypeError: invalid column"
        failure = ToolResult(success=False, error=original)
        assert state.record_outcome(attempted, failure).error == original
        state.observe_completed_call(tool.name, args, failure, workspace_dir=str(tmp_path))
    assert state.reserve(tool.name, args)[0]
    skipped = state.reject_repeated_failure(attempted)
    assert skipped and "REPEATED_TOOL_FAILURE" in skipped.error
    assert len(state.pending_deliverable_guidance) == 1

    changed = replace(attempted, arguments={**args, "code": "audit_log(fixed)"})
    assert state.reserve(tool.name, changed.arguments)[0]
    assert state.reject_repeated_failure(changed) is None
    state.record_outcome(changed, ToolResult(success=True, content="corrected"))
    assert state.reserve(tool.name, args)[0]
    assert state.reject_repeated_failure(attempted) is None


@pytest.mark.parametrize("name,frame", [
    ("execute_code", "Cell In[8], line {}"),
    ("execute_code", "ValueError: invalid In[{}]"),
    ("bash", "Cell In[{}], line 9"),
])
def test_distinct_error_lines_messages_and_shell_output_do_not_merge(name, frame):
    from box_agent.tools.engine.call_contracts import ToolCallRecord

    state = budget()
    args = {"code": "audit()"} if name == "execute_code" else {"command": "audit"}
    operation = ToolCallRecord("probe", name, name, args, None)
    for number in range(4):
        assert state.reserve(name, args)[0]
        assert state.reject_repeated_failure(operation) is None
        error = "ValueError  Traceback (most recent call last)\n" + frame.format(number)
        state.record_outcome(operation, ToolResult(success=False, error=error))
