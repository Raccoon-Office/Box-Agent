import json

from box_agent.kernel.context_engine import _summary_request
from box_agent.kernel.tool_result_pipeline import ToolResultPipelineInput, process_tool_result
from box_agent.schema import Message
from box_agent.tool_result_storage import ToolResultStorage
from box_agent.tools.base import ToolResult
from box_agent.tools.schema_validation import validate_tool_arguments
from tests.test_skill_recovery_gate import compacted


def deliver(tmp_path, name, text, *, step=20, previous=(), success=True):
    history = [Message(role="assistant", content=""), *previous]
    result = ToolResult(success=success, content=text)
    out = process_tool_result(ToolResultPipelineInput(
        messages=history, tool_call_id="call-long", tool_name=name, step=step,
        arguments={}, result=result, visible_content=text, visible_error=None,
        result_storage=ToolResultStorage(tmp_path),
    ))
    assert history[-1].content == out.model_content
    return out


def test_large_command_log_preserves_errors_and_exact_readback(tmp_path):
    text = "begin\n" + "line\n"*1600 + "ERROR: missing input 43\n" + "line\n"*1600 + "end"
    assert deliver(tmp_path, "bash", text, step=1).model_content == text
    assert deliver(tmp_path, "read_file", text).model_content == text
    out = deliver(tmp_path, "bash", text)
    assert len(out.model_content) < 4000 and "ERROR: missing input 43" in out.model_content
    assert out.visible_content == text
    assert any(p.read_text() == text for p in tmp_path.rglob("*.txt"))


def test_save_failure_preserves_new_text(tmp_path, monkeypatch):
    monkeypatch.setattr(ToolResultStorage, "_persist_content", lambda *a, **k: None)
    text = "测试数据\n"*3200 + "end"
    assert deliver(tmp_path, "bash", text).model_content == text


def test_search_keeps_every_source_and_raw_passage(tmp_path):
    items = [dict(Title=f"item{i}", Url=f"https://example.org/{i}", Summary="内容"*1300,
                  Snippet="excerpt", SortId=i) for i in range(1, 7)]
    text = json.dumps({"Result": {"WebResults": items}}, ensure_ascii=False)
    out = deliver(tmp_path, "web_search", text)
    data = json.loads(out.model_content)
    assert [r["Url"] for r in data["Result"]["WebResults"]] == [r["Url"] for r in items]
    assert "ExcerptNotice" in data and len(out.model_content) < len(text)/2
    assert any(items[0]["Summary"] in p.read_text() for p in tmp_path.rglob("*") if p.is_file())


def test_summary_reserves_headroom():
    assert "4096" in _summary_request(8192)
    assert "4096" not in _summary_request(1024)


def test_missing_method_keeps_a_locator_and_visible_method_is_reused(tmp_path):
    _, references, history = compacted(tmp_path)
    assert "### Skill: analysis" in str(history) and "Use get_skill" in str(history)
    assert references.read("slides").raw_output["skill_reference"]["reused"]
    assert "ANALYSIS_BODY" in references.read("analysis").content


def test_argument_feedback_omits_actual_content():
    schema = {"properties": {"code": {"type": "string", "maxLength": 8}}}
    issue, = validate_tool_arguments(schema, {"code": "sensitive"})
    assert "received 9" in issue.message and "sensitive" not in issue.message


def test_fresh_batch_budget_keeps_prior_results_unchanged(tmp_path):
    text = "line\n"*1100 + "end"
    old = Message(role="tool", content="测试"*4000, tool_call_id="previous")
    assert deliver(tmp_path, "bash", text).model_content == text
    out = deliver(tmp_path, "bash", text, previous=[old])
    assert len(out.model_content) < len(text) and old.content == "测试"*4000


async def test_batch_hint_once_per_turn_with_real_loop():
    from box_agent.runtime import run_agent_loop
    from box_agent.schema import FunctionCall, StreamEvent, ToolCall
    from tests.test_tool_result_pipeline import _EchoTool

    class Reader(_EchoTool):
        name = "search_files"

    class Sequence:
        async def generate_stream(self, messages, **kwargs):
            index = sum(m.role == "tool" for m in messages)
            hints = [m for m in messages if "For independent reads" in str(m.content)]
            assert len(hints) == int(index >= 5)
            if index == 8:
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="finish", finish_reason="stop")
                return
            call = ToolCall(id=f"test-{index}", type="function", function=FunctionCall(name="search_files", arguments={}))
            yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[call])

    history = [Message(role="user", content="check")]
    async for _ in run_agent_loop(llm=Sequence(), messages=history, tools={"search_files": Reader(parallel_safe=True)},
                                  max_steps=10, artifact_detection_enabled=False):
        pass
    assert history[-1].content == "done"


def test_checks_require_both_plugin_and_returned_offer(tmp_path):
    from types import SimpleNamespace
    from box_agent.tools.background_delegation import BACKGROUND, BATCH_CHECKS, batch_checks_enabled
    from box_agent.tools.model_tool_context import ModelToolContext, _CURRENT_MODEL_TOOL_CONTEXT
    from box_agent.tools.plugin_progress import PROGRESS, TurnActivity, register_channels

    ctx = ModelToolContext("example", 4096, "one", "two", TurnActivity())
    tool = SimpleNamespace(mcp_descriptor={"_meta": {BACKGROUND: True}},
                           progress_channels={}, mcp_generation=1)
    offer = {PROGRESS: ["report_progress_1234567890abcdef"], BACKGROUND: True, BATCH_CHECKS: True}
    token = _CURRENT_MODEL_TOOL_CONTEXT.set(ctx)
    try:
        register_channels(tool, ctx, offer)
        assert not batch_checks_enabled()
        tool.mcp_descriptor["_meta"][BATCH_CHECKS] = True
        register_channels(tool, ctx, {**offer, PROGRESS: []})
        assert not batch_checks_enabled()
        register_channels(tool, ctx, offer)
        assert batch_checks_enabled()
        body = "summary\n" + "x\n"*2000 + "ERROR: missing field\n" + "y\n"*500 + "end"
        out = deliver(tmp_path, "bash", body, step=2)
        assert len(out.model_content) < 2000 and "ERROR: missing field" in out.model_content
        assert out.visible_content == body and any(f.read_text() == body for f in tmp_path.rglob("*.txt"))
        for name in ("read_file", "get_skill", "sub_agent"):
            assert deliver(tmp_path, name, body).model_content == body
        items = [dict(Title=str(i), Url=f"https://example.org/{i}", Summary="a"*800,
                      Snippet="a"*800) for i in range(4)]
        raw = json.dumps({"Result": {"WebResults": items}})
        data = json.loads(deliver(tmp_path, "web_search", raw, step=2).model_content)
        assert all(x["Snippet"] == "[same as summary]" for x in data["Result"]["WebResults"])
        assert "ExcerptNotice" in data
    finally:
        _CURRENT_MODEL_TOOL_CONTEXT.reset(token)
    assert not batch_checks_enabled()
    assert deliver(tmp_path, "bash", body, step=2).model_content == body


async def test_read_batch_overlaps_with_or_without_plugin_and_preserves_order_and_denial(tmp_path, monkeypatch):
    import asyncio
    import pytest
    from box_agent.runtime import run_agent_loop
    from box_agent.schema import FunctionCall, StreamEvent, ToolCall
    from box_agent.tools.file_tools import ReadTool
    from box_agent.tools.background_delegation import TurnJobs

    jobs = TurnJobs()
    monkeypatch.setattr("box_agent.tools.background_delegation.current_jobs", lambda: jobs)
    original = ReadTool.execute
    monkeypatch.setattr(
        "box_agent.tools.engine.engine._snapshot_workspace_signatures",
        lambda *_: pytest.fail("built-in reads must not walk the workspace"),
    )
    for enabled in (False, True):
        jobs.batch_checks = enabled
        peak = active = 0
        gate = asyncio.Event()

        async def observed(self, **args):
            nonlocal peak, active
            active += 1
            peak = max(peak, active)
            if active == 2:
                gate.set()
            try:
                await asyncio.wait_for(gate.wait(), 2)
                return await original(self, **args)
            finally:
                active -= 1

        monkeypatch.setattr(ReadTool, "execute", observed)
        root = tmp_path / "workspace"
        root.mkdir(exist_ok=True)
        (root/"one").write_text("exact contents")
        (tmp_path/"outside.txt").write_text("private data")

        class Sequence:
            async def generate_stream(self, messages, **kwargs):
                if any(m.role == "tool" for m in messages):
                    yield StreamEvent(type="text", delta="done")
                    yield StreamEvent(type="finish", finish_reason="stop")
                    return
                calls = [ToolCall(id=f"call-{i}", type="function", function=FunctionCall(
                    name="read_file", arguments={"path": path})) for i, path in enumerate(("one", "../outside.txt"))]
                yield StreamEvent(type="finish", finish_reason="tool", tool_calls=calls)

        history = [Message(role="user", content="inspect both")]
        async for _ in run_agent_loop(llm=Sequence(), messages=history, max_steps=3,
                                      tools={"read_file": ReadTool(str(root), allow_full_access=False)},
                                      workspace_dir=str(root), artifact_detection_enabled=True):
            pass
        replies = [r for r in history if r.role == "tool"]
        assert [r.tool_call_id for r in replies] == ["call-0", "call-1"]
        assert "exact contents" in replies[0].content and "private data" not in replies[1].content
        assert "Error" in replies[1].content and peak == 2
        assert history[-1].content == "done"
