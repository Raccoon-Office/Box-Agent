"""Regression tests for post-deliverable loop convergence, anti-bot domain
breakers, closeout tool reserves, ImageContext stale-snapshot eviction /
upload retention, and explicit write_file transaction cancellation.
"""

from __future__ import annotations

import base64
from copy import deepcopy
import hashlib
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

from PIL import Image
import pytest

from box_agent.agent_session import AgentSession
from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.core import run_agent_loop
from box_agent.events import ErrorEvent, InjectedMessageEvent, ToolCallResult
from box_agent.image_context import ImageContext
from box_agent.schema import FunctionCall, Message, StreamEvent, ToolCall
from box_agent.session_log import SessionLog
from box_agent.tool_result_storage import ToolResultStorage
from box_agent.tools.argument_limits import (
    RECOMMENDED_GENERATED_BODY_CHARS,
    RECOMMENDED_WRITE_FILE_CHUNK_CHARS,
)
from box_agent.tools.base import Tool, ToolInvocationContext, ToolResult
from box_agent.tools.bash_tool import BackgroundShell, BackgroundShellManager, BashOutputResult, BashOutputTool
from box_agent.tools.completion_checks import CompletionChecks, CompletionContext
from box_agent.tools.delegated_budget import DelegatedBudget, bind_budgets
from box_agent.tools.engine.budget import ToolBudgetState
from box_agent.tools.engine.wait_guidance import WaitGuidance
from box_agent.tools.engine.convergence import (
    DELIVERABLE_REPAIR_ROUND_LIMIT,
    TOOL_CALL_CLOSEOUT_RESERVE,
    deliverable_target_path,
    extract_blocked_external_domain,
    extract_non_input_inspect_paths,
)
from box_agent.tools.file_tools import WriteTool
from box_agent.tools.image_inspection_tool import ImageInspectionTool


def _png_bytes(width: int = 80, height: int = 60, color: str = "red") -> bytes:
    buf = BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def _image_block(width: int = 80, height: int = 60, color: str = "red") -> dict:
    raw = _png_bytes(width, height, color)
    return {
        "type": "input_image",
        "media_type": "image/png",
        "width": width,
        "height": height,
        "data": base64.b64encode(raw).decode("ascii"),
    }


def _extract_overlay_texts(messages: list[Message]) -> list[str]:
    texts: list[str] = []
    for msg in messages:
        if isinstance(msg.content, list):
            for block in msg.content:
                if isinstance(block, dict) and block.get("type") == "text":
                    texts.append(str(block.get("text", "")))
    return texts


def _extract_image_blocks(messages: list[Message]) -> list[dict]:
    return [
        block
        for msg in messages
        if isinstance(msg.content, list)
        for block in msg.content
        if isinstance(block, dict) and block.get("type") == "input_image"
    ]


class _ScriptedVisionLLM:
    model = "test-vision"
    capabilities = {"image_input": True}
    max_output_tokens = 1024

    def __init__(self, responses: list[ToolCall | list[ToolCall] | str]):
        self.responses = list(responses)
        self.requests: list[list[Message]] = []

    async def generate_stream(self, *, messages, **kwargs):
        self.requests.append(deepcopy(messages))
        nxt = self.responses.pop(0) if self.responses else "All done."
        if isinstance(nxt, list):
            yield StreamEvent(
                type="finish", finish_reason="tool_calls", tool_calls=nxt
            )
        elif isinstance(nxt, ToolCall):
            yield StreamEvent(
                type="finish", finish_reason="tool_calls", tool_calls=[nxt]
            )
        else:
            yield StreamEvent(type="text", delta=str(nxt))
            yield StreamEvent(type="finish", finish_reason="stop")


class _StubTool(Tool):
    parallel_safe = False

    def __init__(self, name: str, handler):
        super().__init__()
        self._name = name
        self._handler = handler

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return f"Stub tool {self._name}"

    @property
    def parameters(self) -> dict:
        return {"type": "object", "properties": {}, "additionalProperties": True}

    async def execute(self, **kwargs) -> ToolResult:
        return await self._handler(**kwargs)


@pytest.mark.asyncio
async def test_repeated_waits_prompt_the_next_request_once_and_allow_more_work(tmp_path):
    async def run(**kwargs):
        return ToolResult(success=True, content="(No output)" if "code" in kwargs else "(no output)")

    calls = [
        ("bash", {"command": "sleep 60"}),
        ("execute_code", {"code": "import time\ntime.sleep(285)"}),
        ("bash", {"command": "sleep 900"}),
        ("bash", {"command": "make preview"}),
    ]
    llm = _ScriptedVisionLLM([
        ToolCall(id=f"wait-{i}", type="function", function=FunctionCall(name=name, arguments=args))
        for i, (name, args) in enumerate(calls)
    ] + ["Done."])
    events = [event async for event in run_agent_loop(
        llm=llm, tools={name: _StubTool(name, run) for name, _ in calls},
        messages=[Message(role="user", content="Make a preview.")],
        workspace_dir=str(tmp_path), max_steps=8, no_progress_limit=1,
    )]
    notices = [e.content for e in events if isinstance(e, InjectedMessageEvent) and "重新评估等待策略" in e.content]
    assert len(notices) == 1
    assert "先做能独立推进的工作" in notices[0] and "单独调用 bash_output" in notices[0]
    assert not any(notices[0] in str(m.content) for m in llm.requests[1])
    assert any(notices[0] in str(m.content) for m in llm.requests[2])
    assert len([e for e in events if isinstance(e, ToolCallResult) and e.success]) == len(calls)
    assert events[-1].stop_reason == "end_turn"


@pytest.mark.asyncio
@pytest.mark.parametrize("size,error_size", [(0, 0), (12_000, 0), (60_000, 0), (12_000, 4_096)])
async def test_background_read_error_preserves_output_and_exit_code_for_next_request(
    tmp_path, monkeypatch, size, error_size,
):
    shell = BackgroundShell("render", "render", SimpleNamespace(returncode=7), 0, owner_id="owner")
    output = "preview saved\n" + "x" * size + "\nlast frame"
    shell.add_output(output)
    shell.output_error = "Failed to read background output: " + "y" * error_size + "pipe closed"
    shell.update_status(False, 7)
    monkeypatch.setattr(BackgroundShellManager, "_shells", {shell.bash_id: shell})
    reader = BashOutputTool("owner")
    call = ToolCall(id="wait", type="function", function=FunctionCall(
        name="bash_output", arguments={"bash_id": shell.bash_id, "wait_seconds": 30, "wait_for": "completion"},
    ))
    llm = _ScriptedVisionLLM([call, "Use the saved preview."])
    events = [event async for event in run_agent_loop(
        llm=llm, tools={reader.name: reader}, messages=[Message(role="user", content="Check render.")],
        workspace_dir=str(tmp_path), tool_result_storage=ToolResultStorage(tmp_path), max_steps=3,
    )]
    message = next(m.content for m in llm.requests[1] if m.tool_call_id == "wait")
    assert "pipe closed" in message and "[status]:\nerror" in message
    assert "preview saved" in message and "last frame" in message and "[exit_code]:\n7" in message
    assert len(message) < 10_000
    assert message.count("pipe closed") == 1
    if size:
        saved = Path(message.split("Full output saved to: ", 1)[1].splitlines()[0])
        full = saved.read_text(encoding="utf-8")
        assert output in full
        if error_size:
            assert shell.output_error in full
    else:
        assert "Full output saved to:" not in message
    assert not next(event for event in events if isinstance(event, ToolCallResult)).success
    assert events[-1].stop_reason == "end_turn"
    assert (await reader.execute(shell.bash_id)).stdout == ""


def test_unchanged_queries_notice_once_and_reset_when_progress_resumes():
    guidance = WaitGuidance()

    def check(command, output="12%"):
        guidance.observe("bash", {"command": command}, ToolResult(success=True, content=output))
        return guidance.take()

    assert not check("ps -p 10")
    assert not check("ps -p 10")
    assert not check("ps -p 20")
    assert not check("tail -1 render.log")
    assert not check("sleep 10; tail -1 render.log")
    notice = check("sleep 20 && tail -1 render.log")
    assert "结果没有变化" in notice and "render.log" not in notice and "12%" not in notice
    assert not check("tail -1 render.log")
    assert not check("tail -1 render.log", "13%")
    assert not check("tail -1 render.log", "13%")
    assert check("tail -1 render.log", "13%")


def test_background_polling_distinguishes_new_lines_even_when_text_repeats():
    guidance = WaitGuidance()

    def check(shell="a", line="", status="running"):
        result = BashOutputResult(success=True, bash_id=shell, status=status, stdout=line,
                                  stderr="", exit_code=None if status == "running" else 0)
        guidance.observe("bash_output", {"bash_id": shell}, result)
        return guidance.take()

    assert not check() and not check() and not check("b")
    assert not check() and not check() and check()
    assert not check()
    for _ in range(4):
        assert not check(line="working")
    assert not check() and not check() and check()
    for _ in range(4):
        assert not check(status="completed")


def test_fixed_sleeps_between_file_queries_do_not_mask_stale_output():
    guidance = WaitGuidance()
    for _ in range(2):
        guidance.observe("read_file", {"path": "render.log"}, ToolResult(success=True, content="10%"))
        assert not guidance.take()
        guidance.observe("bash", {"command": "Start-Sleep -Seconds 10"}, ToolResult(success=True))
        assert not guidance.take()
    guidance.observe("read_file", {"path": "render.log"}, ToolResult(success=True, content="10%"))
    assert "结果没有变化" in guidance.take()
    guidance.observe("read_file", {"path": "render.log"}, ToolResult(success=False, error="missing"))
    for _ in range(2):
        guidance.observe("read_file", {"path": "render.log"}, ToolResult(success=True, content="10%"))
        assert not guidance.take()


@pytest.mark.parametrize("name, args", [
    ("bash", {"command": "sleep 1 && make preview"}),
    ("bash", {"command": "tail render.log > copy.log"}),
    ("bash", {"command": "echo sleep 100"}),
    ("bash", {"command": "sleep 30", "run_in_background": True}),
    ("execute_code", {"code": "import time; time.sleep(1); render()"}),
    ("execute_code", {"code": "print('time.sleep(60)')"}),
    ("write_file", {"path": "render.log"}),
])
def test_repeated_work_with_identical_output_is_not_a_wait(name, args):
    guidance = WaitGuidance()
    for _ in range(4):
        guidance.observe(name, args, ToolResult(success=True, content="(no output)"))
        assert guidance.take() is None


# ── 1. Deliverable QA-repair convergence & visual QA soft/hard caps ──────────


def test_deliverable_target_path_supports_tmp_workspaces_and_filters_scratch_staging(
    tmp_path,
):
    ws = str(tmp_path)
    ok_res = SimpleNamespace(
        success=True, raw_output={"transaction_state": "committed"}
    )

    # Linux CI / container workspaces under /tmp/pytest-of-runner/... must work!
    linux_tmp_ws = "/tmp/pytest-of-runner/pytest-0/test_case0"
    linux_res = SimpleNamespace(
        success=True,
        raw_output={
            "path": f"{linux_tmp_ws}/slides/slide_01.html",
            "transaction_state": "committed",
        },
    )
    assert deliverable_target_path(
        "write_file",
        {"path": "slides/slide_01.html"},
        linux_res,
        workspace_dir=linux_tmp_ws,
    ) == str(Path(f"{linux_tmp_ws}/slides/slide_01.html").resolve(strict=False))

    # Scratch, staging, temporary, intermediate image assets, and outside-/tmp paths are filtered.
    assert (
        deliverable_target_path(
            "write_file",
            {"path": "app.html", "chunk_index": 0, "final": False},
            SimpleNamespace(success=True, raw_output={"transaction_state": "active"}),
            workspace_dir=ws,
        )
        is None
    )
    assert (
        deliverable_target_path(
            "write_file",
            {"path": "app.html"},
            SimpleNamespace(success=True, raw_output={"temporary": True}),
            workspace_dir=ws,
        )
        is None
    )
    assert (
        deliverable_target_path(
            "write_file",
            {"path": ".box-agent-staging/artifact-1/report.html"},
            ok_res,
            workspace_dir=ws,
        )
        is None
    )
    assert (
        deliverable_target_path(
            "generate_image",
            {"path": "hero.png", "publish_artifact": False},
            SimpleNamespace(
                success=True,
                raw_output={"type": "intermediate_asset", "path": f"{ws}/hero.png"},
            ),
            workspace_dir=ws,
        )
        is None
    )
    assert (
        deliverable_target_path(
            "write_file", {"path": "/tmp/outside_preview.html"}, ok_res, workspace_dir=ws
        )
        is None
    )
    assert (
        deliverable_target_path(
            "write_file", {"path": "qa/render.png"}, ok_res, workspace_dir=ws
        )
        is None
    )
    assert (
        deliverable_target_path(
            "write_file", {"path": "outline.md"}, ok_res, workspace_dir=ws
        )
        is None
    )
    for module_js in (
        "build/calc.js",
        "scripts/export.mjs",
        "src/c2.js",
        "lib/helper.mjs",
        "components/chart.js",
        "modules/deck.js",
    ):
        assert (
            deliverable_target_path(
                "write_file", {"path": module_js}, ok_res, workspace_dir=ws
            )
            is None
        )

    # Committed staged_file_write and publish_artifact register deliverables.
    expected = str((tmp_path / "report.html").resolve(strict=False))
    assert (
        deliverable_target_path(
            "publish_artifact",
            {"action": "commit", "path": "report.html"},
            SimpleNamespace(success=True, raw_output={"abs_path": expected}),
            workspace_dir=ws,
        )
        == expected
    )


def test_deliverable_repair_convergence_matches_specific_slides_and_batches_edits(
    tmp_path,
):
    ws = str(tmp_path)
    budget = ToolBudgetState(
        tool_call_limits={},
        max_tool_calls=200,
        max_delegated_tool_calls=None,
        search_files_empty_result_limit=3,
    )
    ok = SimpleNamespace(success=True, content="ok", error="", raw_output={})
    committed = SimpleNamespace(
        success=True, raw_output={"transaction_state": "committed"}
    )

    # Writing non-visual CSV/MD files + scraping external pages via browser must NOT
    # inflate visual QA counters or exhaust visual QA caps.
    budget.observe_completed_call("write_file", {"path": "extracted.csv"}, committed, workspace_dir=ws)
    budget.observe_completed_call(
        "managed_browser_navigate", {"url": "https://example.com/data"}, ok, workspace_dir=ws
    )
    for _ in range(40):
        budget.observe_completed_call("managed_browser_snapshot", {}, ok, workspace_dir=ws)
        budget.observe_completed_call(
            "inspect_images", {"image_paths": ["inputs/scan_01.png"]}, ok, workspace_dir=ws
        )
    assert budget.reserve("inspect_images", {"image_paths": ["shot.png"]}, workspace_dir=ws) == (
        True,
        None,
    )

    # Batch-create multiple slides upfront before per-slide QA.
    for s in (1, 2):
        budget.observe_completed_call(
            "write_file", {"path": f"slides/slide_0{s}.html"}, committed, workspace_dir=ws
        )
    s1_key = str((tmp_path / "slides/slide_01.html").resolve(strict=False))
    s2_key = str((tmp_path / "slides/slide_02.html").resolve(strict=False))

    # Inspecting renders/slide_01.png marks ONLY slide_01 as verified, NOT slide_02!
    budget.observe_completed_call(
        "inspect_images", {"image_paths": ["renders/slide_01.png"]}, ok, workspace_dir=ws
    )
    assert budget.deliverable_verified_since_write[s1_key] is True
    assert budget.deliverable_verified_since_write[s2_key] is False

    # Multiple consecutive edit_file calls on slide_01 before next QA count as 1 repair round.
    budget.observe_completed_call("edit_file", {"path": "slides/slide_01.html"}, ok, workspace_dir=ws)
    budget.observe_completed_call("edit_file", {"path": "slides/slide_01.html"}, ok, workspace_dir=ws)
    assert budget.deliverable_repair_rounds[s1_key] == 1
    assert budget.pending_deliverable_guidance == []

    # Second QA + repair on slide_01 -> round 2, still no nudge.
    budget.observe_completed_call(
        "inspect_images", {"image_paths": ["renders/slide_01.png"]}, ok, workspace_dir=ws
    )
    budget.observe_completed_call("edit_file", {"path": "slides/slide_01.html"}, ok, workspace_dir=ws)
    assert budget.deliverable_repair_rounds[s1_key] == DELIVERABLE_REPAIR_ROUND_LIMIT
    assert budget.pending_deliverable_guidance == []

    # Now inspecting slide_02.png must NOT prematurely fire slide_01's convergence guidance!
    budget.observe_completed_call(
        "inspect_images", {"image_paths": ["renders/slide_02.png"]}, ok, workspace_dir=ws
    )
    assert budget.pending_deliverable_guidance == []

    # Re-inspecting slide_01.png after round 2 triggers one-shot convergence guidance for slide_01.
    budget.observe_completed_call(
        "inspect_images", {"image_paths": ["renders/slide_01.png"]}, ok, workspace_dir=ws
    )
    assert len(budget.pending_deliverable_guidance) == 1
    assert "slides/slide_01.html" in budget.pending_deliverable_guidance[0]


@pytest.mark.asyncio
async def test_run_agent_loop_allows_unrestricted_visual_qa_without_soft_or_hard_caps(
    tmp_path,
):
    async def _write_exec(**kwargs):
        out = tmp_path / kwargs.get("path", "index.html")
        out.write_text("<h1>ok</h1>", encoding="utf-8")
        return ToolResult(
            success=True,
            content="written",
            raw_output={"path": str(out), "transaction_state": "committed"},
        )

    async def _ok_exec(**kwargs):
        return ToolResult(success=True, content="ok")

    tools = {
        "write_file": _StubTool("write_file", _write_exec),
        "inspect_images": _StubTool("inspect_images", _ok_exec),
        "publish_artifact": _StubTool("publish_artifact", _ok_exec),
    }

    total_qa_calls = 24
    script: list[ToolCall | str] = [
        ToolCall(
            id="w-0",
            type="function",
            function=FunctionCall(name="write_file", arguments={"path": "index.html"}),
        )
    ]
    # 24 inspect_images calls on a single-file multi-slide deck (including revisiting the same path)
    # neither emit file-count-based soft-threshold warnings nor hard-block visual inspection.
    for idx in range(total_qa_calls):
        target_img = "shot_repeat.png" if idx >= 20 else f"shot_{idx}.png"
        script.append(
            ToolCall(
                id=f"qa-{idx}",
                type="function",
                function=FunctionCall(
                    name="inspect_images", arguments={"image_paths": [target_img]}
                ),
            )
        )
    script.append(
        ToolCall(
            id="input-img",
            type="function",
            function=FunctionCall(
                name="inspect_images",
                arguments={"image_paths": ["input_images/ref.png"]},
            ),
        )
    )
    script.append(
        ToolCall(
            id="pub-final",
            type="function",
            function=FunctionCall(
                name="publish_artifact", arguments={"path": "index.html"}
            ),
        )
    )
    script.append("Delivered final artifact.")

    llm = _ScriptedVisionLLM(script)
    msgs = [Message(role="system", content="sys"), Message(role="user", content="build")]
    events = [
        ev
        async for ev in run_agent_loop(
            llm=llm,
            tools=tools,
            messages=msgs,
            workspace_dir=str(tmp_path),
            max_steps=total_qa_calls + 10,
            max_tool_calls=200,
        )
    ]

    injected = [ev.content for ev in events if isinstance(ev, InjectedMessageEvent)]
    assert not any("软阈值" in text for text in injected)

    results_by_id = {
        ev.tool_call_id: ev for ev in events if isinstance(ev, ToolCallResult)
    }
    for idx in range(total_qa_calls):
        assert results_by_id[f"qa-{idx}"].success is True
    assert results_by_id["input-img"].success is True
    assert results_by_id["pub-final"].success is True


@pytest.mark.asyncio
async def test_run_agent_loop_allows_repeated_local_screenshots_without_soft_or_hard_caps(
    tmp_path,
):
    async def _write_exec(**kwargs):
        out = tmp_path / kwargs.get("path", "index.html")
        out.write_text("<h1>ok</h1>", encoding="utf-8")
        return ToolResult(
            success=True,
            content="written",
            raw_output={"path": str(out), "transaction_state": "committed"},
        )

    async def _ok_exec(**kwargs):
        return ToolResult(success=True, content="ok")

    tools = {
        "write_file": _StubTool("write_file", _write_exec),
        "managed_browser_navigate": _StubTool("managed_browser_navigate", _ok_exec),
        "managed_browser_take_screenshot": _StubTool(
            "managed_browser_take_screenshot", _ok_exec
        ),
        "publish_artifact": _StubTool("publish_artifact", _ok_exec),
    }

    total_screenshots = 20
    script: list[ToolCall | str] = [
        ToolCall(
            id="w-0",
            type="function",
            function=FunctionCall(name="write_file", arguments={"path": "index.html"}),
        ),
        ToolCall(
            id="nav-0",
            type="function",
            function=FunctionCall(
                name="managed_browser_navigate",
                arguments={"url": "http://127.0.0.1:8000/index.html"},
            ),
        ),
    ]
    # Repeated screenshots on the same local page without re-navigating or DOM inspection
    # neither emit file-count-based soft-threshold warnings nor hard-block screenshots.
    for idx in range(total_screenshots):
        script.append(
            ToolCall(
                id=f"shot-{idx}",
                type="function",
                function=FunctionCall(
                    name="managed_browser_take_screenshot",
                    arguments={"filename": f"shot_{idx}.png"},
                ),
            )
        )
    script.append(
        ToolCall(
            id="pub-final",
            type="function",
            function=FunctionCall(
                name="publish_artifact", arguments={"path": "index.html"}
            ),
        )
    )
    script.append("Delivered after screenshot checks.")

    llm = _ScriptedVisionLLM(script)
    msgs = [Message(role="system", content="sys"), Message(role="user", content="build")]
    events = [
        ev
        async for ev in run_agent_loop(
            llm=llm,
            tools=tools,
            messages=msgs,
            workspace_dir=str(tmp_path),
            max_steps=total_screenshots + 10,
            max_tool_calls=200,
        )
    ]

    injected = [ev.content for ev in events if isinstance(ev, InjectedMessageEvent)]
    assert not any("软阈值" in text for text in injected)

    results_by_id = {
        ev.tool_call_id: ev for ev in events if isinstance(ev, ToolCallResult)
    }
    assert results_by_id["nav-0"].success is True
    for idx in range(total_screenshots):
        assert results_by_id[f"shot-{idx}"].success is True
    assert results_by_id["pub-final"].success is True


def test_visual_qa_budget_exempts_root_and_user_referenced_inputs_and_separates_browser_dom_budget(
    tmp_path,
):
    ws = tmp_path / "workspace"
    ws.mkdir()
    outside = tmp_path / "outside_refs"
    outside.mkdir()

    # Pre-existing user images in workspace root (NOT under inputs/) and outside workspace:
    root_photo = ws / "photo.png"
    root_photo.write_bytes(_png_bytes(64, 64, "blue"))
    overwritten_target = ws / "overwritten.png"
    overwritten_target.write_bytes(_png_bytes(64, 64, "gray"))
    external_ref = outside / "external_ref.png"
    external_ref.write_bytes(_png_bytes(64, 64, "orange"))

    budget = ToolBudgetState(
        tool_call_limits={},
        max_tool_calls=300,
        max_delegated_tool_calls=None,
        search_files_empty_result_limit=3,
    )
    ok = SimpleNamespace(success=True, content="ok", error="", raw_output={})
    committed = SimpleNamespace(
        success=True, raw_output={"transaction_state": "committed"}
    )

    # First tool reservation snapshots workspace baseline before deliverable writes.
    assert budget.reserve("write_file", {"path": "index.html"}, workspace_dir=str(ws)) == (
        True,
        None,
    )
    budget.observe_completed_call(
        "write_file", {"path": "index.html"}, committed, workspace_dir=str(ws)
    )
    index_key = str((ws / "index.html").resolve(strict=False))

    # Inspecting pre-existing root photo.png or external_ref.png does NOT falsely mark
    # index.html as verified!
    for img_arg in ("photo.png", str(external_ref)):
        assert budget.reserve(
            "inspect_images", {"image_paths": [img_arg]}, workspace_dir=str(ws)
        ) == (True, None)
        budget.observe_completed_call(
            "inspect_images", {"image_paths": [img_arg]}, ok, workspace_dir=str(ws)
        )
    assert budget.deliverable_verified_since_write[index_key] is False

    # Local browser navigate/snapshot/evaluate calls mark the deliverable verified.
    budget.observe_completed_call(
        "managed_browser_navigate",
        {"url": "http://127.0.0.1:8000/index.html"},
        ok,
        workspace_dir=str(ws),
    )
    for _ in range(19):
        budget.observe_completed_call(
            "managed_browser_snapshot", {}, ok, workspace_dir=str(ws)
        )
        budget.observe_completed_call(
            "managed_browser_evaluate", {"function": "() => 1"}, ok, workspace_dir=str(ws)
        )
    assert budget.deliverable_verified_since_write[index_key] is True

    # Repeated local browser screenshots on the SAME URL (e.g. SPA / interactive deck slides)
    # are never hard-blocked.
    for shot_idx in range(15):
        budget.observe_completed_call(
            "managed_browser_navigate",
            {"url": f"http://localhost:8000/index.html?r={shot_idx}"},
            ok,
            workspace_dir=str(ws),
        )
        assert budget.reserve(
            "managed_browser_take_screenshot", {}, workspace_dir=str(ws)
        ) == (True, None)
        budget.observe_completed_call(
            "managed_browser_take_screenshot", {}, ok, workspace_dir=str(ws)
        )

    # Newly user-referenced supplement_chart.png stays classified as an input asset,
    # whereas an overwritten pre-existing image is classified as a non-input render output.
    supplement_img = ws / "supplement_chart.png"
    supplement_img.write_bytes(_png_bytes(80, 60, "green"))
    budget.sync_user_messages(
        [Message(role="user", content="请对照 supplement_chart.png 检查配色")],
        workspace_dir=str(ws),
    )
    for allowed_input in ("photo.png", str(external_ref), "supplement_chart.png"):
        assert (
            extract_non_input_inspect_paths(
                {"image_paths": [allowed_input]},
                workspace_dir=str(ws),
                known_input_paths=budget.known_input_paths,
                input_file_signatures=budget.input_file_signatures,
                preexisting_images=budget.preexisting_images,
                generated_paths=budget.generated_paths,
                run_started_ns=budget.run_started_ns,
            )
            == ()
        )

    overwritten_target.write_bytes(_png_bytes(120, 90, "black"))
    assert (
        len(
            extract_non_input_inspect_paths(
                {"image_paths": ["overwritten.png"]},
                workspace_dir=str(ws),
                known_input_paths=budget.known_input_paths,
                input_file_signatures=budget.input_file_signatures,
                preexisting_images=budget.preexisting_images,
                generated_paths=budget.generated_paths,
                run_started_ns=budget.run_started_ns,
            )
        )
        == 1
    )

    # Linux /tmp/pytest-of-runner/... path structure: leading /tmp mount component must not
    # be mistaken for a workspace "tmp/" scratch directory on sibling reference folders.
    linux_ws = "/tmp/pytest-of-runner/pytest-0/case0/workspace"
    assert (
        extract_non_input_inspect_paths(
            {"image_paths": ["/tmp/pytest-of-runner/pytest-0/case0/outside_refs/ref.png"]},
            workspace_dir=linux_ws,
            run_started_ns=budget.run_started_ns,
        )
        == ()
    )
    assert (
        len(
            extract_non_input_inspect_paths(
                {"image_paths": ["/tmp/qa_shot.png"]},
                workspace_dir=linux_ws,
                run_started_ns=budget.run_started_ns,
            )
        )
        == 1
    )

    # Non-temp paths outside the workspace in ordinary user folders named qa/tmp/build/screenshots
    # must remain classified as user input assets, while .box-agent* scratch folders are non-inputs.
    home_ws = "/Users/alice/project/workspace"
    for ext_user_img in (
        "/Users/alice/Pictures/photo.png",
        "/Users/alice/qa/photo.png",
        "/Users/alice/work/tmp/photo.png",
        "/Users/alice/Documents/build/photo.png",
        "/Users/alice/Documents/screenshots/photo.png",
    ):
        assert (
            extract_non_input_inspect_paths(
                {"image_paths": [ext_user_img]},
                workspace_dir=home_ws,
                run_started_ns=budget.run_started_ns,
            )
            == ()
        )
    for internal_scratch_img in (
        "/Users/alice/.box-agent-scratch/s1/photo.png",
        "/Users/alice/.box-agent/tool-results/photo.png",
        "/Users/alice/qa/qa_render.png",
    ):
        assert (
            len(
                extract_non_input_inspect_paths(
                    {"image_paths": [internal_scratch_img]},
                    workspace_dir=home_ws,
                    run_started_ns=budget.run_started_ns,
                )
            )
            == 1
        )


# ── 2. External anti-bot / 403 circuit breaker & closeout tool reserve ───────


def test_blocked_external_domain_breaker_handles_verification_required_tech_docs_and_proxies():
    # Local/loopback/non-global URLs must never count as external domains.
    for local_url in (
        "http://127.0.0.1:8000/index.html",
        "http://127.0.1.1:8000/",
        "http://0.0.0.0:5173/app",
        "http://[::1]:3000/",
        "http://preview.localhost:4173/",
    ):
        assert extract_blocked_external_domain(
            "managed_browser_navigate",
            {"url": local_url},
            SimpleNamespace(success=False, content="", error="403 Forbidden"),
        ) == (None, "ignore")

    # Successful web_extract on technical docs mentioning "403 Forbidden" / "Turnstile" is clean!
    assert extract_blocked_external_domain(
        "web_extract",
        {"url": "https://developers.cloudflare.com/turnstile/"},
        SimpleNamespace(
            success=True,
            content="Returns 403 Forbidden or Access Denied when captcha Turnstile token fails.",
            error="",
        ),
    ) == ("developers.cloudflare.com", "clean")

    # WebExtractTool's native WEB_VERIFICATION_REQUIRED error is recognized as blocked.
    assert extract_blocked_external_domain(
        "web_extract",
        {"url": "https://www.ebay.com/itm/123"},
        SimpleNamespace(
            success=False,
            content="",
            error="WEB_VERIFICATION_REQUIRED: The page is a verification challenge",
            raw_output={"status": "verification_required"},
        ),
    ) == ("ebay.com", "blocked")

    # Transient non-403 network timeout returns "ignore" so prior block counts are not wiped.
    budget = ToolBudgetState(
        tool_call_limits={},
        max_tool_calls=150,
        max_delegated_tool_calls=None,
        search_files_empty_result_limit=3,
    )
    blocked = SimpleNamespace(
        success=False, content="", error="HTTP 403 Forbidden - Verify you are human"
    )
    budget.observe_completed_call(
        "web_extract", {"url": "https://www.ebay.com/itm/1"}, blocked
    )
    budget.observe_completed_call(
        "bash",
        {"command": "(curl -x http://127.0.0.1:7890 -i https://www.ebay.com/itm/2)"},
        SimpleNamespace(success=True, content="HTTP/2 403\ncf-chl", error=""),
    )
    assert budget.blocked_domain_counts["ebay.com"] == 2

    # Timeout does not reset count to 0.
    budget.observe_completed_call(
        "web_extract",
        {"url": "https://ebay.com/itm/40391"},
        SimpleNamespace(success=False, content="", error="ReadTimeout: timed out"),
    )
    assert budget.blocked_domain_counts["ebay.com"] == 2

    # Third block trips guidance; clean success resets count.
    budget.observe_completed_call(
        "managed_browser_navigate",
        {"url": "https://ebay.com/itm/3"},
        SimpleNamespace(success=False, content="", error="BROWSER_WEBVIEW_REQUEST_REJECTED"),
    )
    assert len(budget.pending_blocked_domain_guidance) == 1
    assert "ebay.com" in budget.pending_blocked_domain_guidance[0]


@pytest.mark.asyncio
async def test_closeout_tool_reserve_guidance_respects_ancestor_budget_and_exhaustion(
    tmp_path,
):
    async def _noop(**kwargs):
        return ToolResult(success=True, content="ok")

    tools = {"ping": _StubTool("ping", _noop)}

    # When max_tool_calls (100) is completely exhausted in one step, do NOT emit
    # conflicting closeout_tool_reserve_guidance alongside total_tool_call_budget_wrapup_text.
    exhaust_calls = [
        ToolCall(
            id=f"e-{i}",
            type="function",
            function=FunctionCall(name="ping", arguments={"i": i}),
        )
        for i in range(100)
    ]
    exhaust_llm = _ScriptedVisionLLM([exhaust_calls, "final synthesis"])
    exhaust_events = [
        ev
        async for ev in run_agent_loop(
            llm=exhaust_llm,
            tools=tools,
            messages=[Message(role="system", content="s"), Message(role="user", content="u")],
            workspace_dir=str(tmp_path),
            max_steps=5,
            max_tool_calls=100,
        )
    ]
    injected_texts = [
        ev.content for ev in exhaust_events if isinstance(ev, InjectedMessageEvent)
    ]
    assert any("总预算已达到上限" in t for t in injected_texts)
    assert any("旧版" in t and "未验证" in t for t in injected_texts)
    assert not any("工具调用额度仅剩" in t for t in injected_texts)

    # Sub-agent bound to an ancestor DelegatedBudget(limit=110, used=80) has 30 remaining;
    # after 6 calls (24 remaining), reserve guidance fires without mentioning publish_artifact.
    ancestor = DelegatedBudget(110, used=80)
    sub_calls = [
        ToolCall(
            id=f"sub-{i}",
            type="function",
            function=FunctionCall(name="ping", arguments={"i": i}),
        )
        for i in range(6)
    ]
    sub_llm = _ScriptedVisionLLM([sub_calls, "sub done"])
    with bind_budgets((ancestor,)):
        sub_events = [
            ev
            async for ev in run_agent_loop(
                llm=sub_llm,
                tools=tools,
                messages=[Message(role="system", content="s"), Message(role="user", content="u")],
                workspace_dir=str(tmp_path),
                max_steps=5,
                max_tool_calls=48,
            )
        ]
    sub_reserve = [
        ev.content
        for ev in sub_events
        if isinstance(ev, InjectedMessageEvent) and "工具调用额度仅剩 24 次" in ev.content
    ]
    assert len(sub_reserve) == 1
    assert "publish_artifact" not in sub_reserve[0]


# ── 3. ImageContext stale-snapshot eviction, restore, same-round & upload retention ──


@pytest.mark.asyncio
async def test_image_context_evicts_modified_file_across_followup_and_session_log_restore_py310(
    tmp_path, monkeypatch
):
    # Enforce Python 3.10 stdlib compatibility (hashlib.file_digest is Python 3.11+).
    monkeypatch.delattr(hashlib, "file_digest", raising=False)

    ws = tmp_path / "ws"
    ws.mkdir()
    slide_path = ws / "slide.png"
    slide_path.write_bytes(_png_bytes(2200, 1400, "navy"))

    llm = _ScriptedVisionLLM([])
    tool = ImageInspectionTool(
        llm, workspace_dir=str(ws), native_capability_llm=llm
    )

    log1 = SessionLog.create(tmp_path / "sessions", session_id="s-img-restore", cwd=ws)
    try:
        ctx1 = ImageContext(session_log=log1)
        user_msg = Message(role="user", content="check slide")
        res = await tool.execute(
            image_paths=["slide.png"], question="Inspect slide"
        )
        tool_msg = Message(
            role="tool",
            tool_call_id="inspect-1",
            name="inspect_images",
            content=res.content,
        )
        ctx1.register(tool_msg, res.image_content, source="image_inspect")
        log1.append_unlogged_messages([user_msg, tool_msg], turn=1, step=1)
        proj1 = ctx1.prepare([user_msg, tool_msg], llm=llm)
        assert len(_extract_image_blocks(proj1.messages)) == 1
        log1.append("request/context", {"turn": 1, "step": 1, "imageContext": proj1.manifest})
        asst_msg = Message(role="assistant", content="Checked.")
        ctx1.mark_response(asst_msg)
        log1.append_unlogged_messages([user_msg, tool_msg, asst_msg], turn=1, step=1)
        log1.flush()

        # Live follow-up request in the same session after delivery (without file_digest):
        follow_proj = ctx1.prepare([user_msg, tool_msg, asst_msg], llm=llm)
        assert follow_proj.manifest["evicted"] == []
        assert len(_extract_image_blocks(follow_proj.messages)) == 1
    finally:
        log1.close()

    # Reopen SessionLog in a fresh ImageContext (_live_source_paths is empty!).
    log2 = SessionLog.open(tmp_path / "sessions", session_id="s-img-restore", cwd=ws)
    try:
        ctx2 = ImageContext(session_log=log2)
        assert ctx2._live_source_paths == {}
        assert ctx2.images[0]["delivered"]
        assert ctx2.images[0]["sourceLabel"] == str(slide_path)
        history = [user_msg, tool_msg, asst_msg]

        # Untouched on disk: retained with historical_snapshot label.
        proj2 = ctx2.prepare(history, llm=llm)
        assert proj2.manifest["evicted"] == []
        assert any(
            "status=historical_snapshot" in t for t in _extract_overlay_texts(proj2.messages)
        )
        ctx2.mark_response(Message(role="assistant", content="Still valid."))

        # Overwrite slide.png on disk -> restored ref is evicted via sourceFileSha256!
        slide_path.write_bytes(_png_bytes(2200, 1400, "crimson"))
        proj3 = ctx2.prepare(history, llm=llm)
        assert _extract_image_blocks(proj3.messages) == []
        assert any(
            ev["reason"] == "source_file_modified" for ev in proj3.manifest["evicted"]
        )
    finally:
        log2.close()


@pytest.mark.asyncio
async def test_image_context_same_round_and_dot_segment_superseding_emits_no_error_notice(
    tmp_path,
):
    (tmp_path / "sub").mkdir()
    render_path = tmp_path / "render.png"
    render_path.write_bytes(_png_bytes(120, 90, "green"))

    llm = _ScriptedVisionLLM([])
    tool = ImageInspectionTool(
        llm, workspace_dir=str(tmp_path), native_capability_llm=llm
    )
    ctx = ImageContext()

    # Two inspections in the SAME model_round, using "sub/../render.png" then "render.png".
    res1 = await tool.execute(
        image_paths=["sub/../render.png"], question="First"
    )
    msg1 = Message(role="tool", tool_call_id="i-1", name="inspect_images", content=res1.content)
    refs1 = ctx.register(msg1, res1.image_content, source="image_inspect")

    render_path.write_bytes(_png_bytes(120, 90, "purple"))
    res2 = await tool.execute(
        image_paths=["render.png"], question="Second"
    )
    msg2 = Message(role="tool", tool_call_id="i-2", name="inspect_images", content=res2.content)
    refs2 = ctx.register(msg2, res2.image_content, source="image_inspect")

    proj = ctx.prepare([Message(role="user", content="u"), msg1, msg2], llm=llm)
    selected_ids = {item["imageId"] for item in proj.manifest["selected"]}
    assert selected_ids == {refs2[0]["imageId"]}
    assert any(
        ev["imageId"] == refs1[0]["imageId"]
        and ev["reason"] == "superseded_by_newer_inspection"
        for ev in proj.manifest["evicted"]
    )
    # Superseded pre-delivery snapshot must NOT emit false IMAGE_NOT_DELIVERED notices!
    assert proj.notices == ()


@pytest.mark.asyncio
async def test_deep_session_keeps_upload_across_supplement_and_later_turn_when_body_fits(
    tmp_path,
):
    async def _step_exec(**kwargs):
        return ToolResult(success=True, content="step ok")

    step_tool = _StubTool("step_work", _step_exec)
    turn1_script: list[ToolCall | str] = [
        ToolCall(
            id=f"t1-{i}",
            type="function",
            function=FunctionCall(name="step_work", arguments={"step": i}),
        )
        for i in range(5)
    ] + ["Turn 1 complete."]
    turn2_script: list[ToolCall | str] = [
        ToolCall(
            id=f"t2-{i}",
            type="function",
            function=FunctionCall(name="step_work", arguments={"step": i}),
        )
        for i in range(4)
    ] + ["Turn 2 complete."]

    llm = _ScriptedVisionLLM(turn1_script + turn2_script)
    cfg = Config(
        llm=LLMConfig(api_key="test-key"),
        agent=AgentConfig(
            workspace_dir=str(tmp_path),
            max_steps=12,
            goal_autopilot_enabled=False,
            enable_memory_extraction=False,
        ),
        tools=ToolsConfig(
            enable_mcp=False,
            enable_skills=False,
            enable_bash=False,
            enable_file_tools=False,
            enable_todo=False,
            enable_sub_agent=False,
        ),
    )
    session = AgentSession.create(
        config=cfg,
        llm_client=llm,
        system_prompt="system",
        tools=[step_tool],
        execution_profile="standard",
    )
    agent = session.agent
    # Prebuilt options and later profile changes use the same image retention policy.
    prebuilt_opts = session.build_run_options(logger=None)
    session.execution_profile = "deep"

    upload_turn1 = _image_block(96, 96, "teal")
    agent.add_user_message("Reconstruct this slide", image_content=[upload_turn1])
    turn1_img_id = agent.image_context.images[0]["imageId"]

    # Queue a mid-turn text user_supplement ("Use darker blue") before starting Turn 1!
    session.inject_queue.put_nowait("Use darker blue")
    turn1_events = [ev async for ev in session.run_events(options=prebuilt_opts)]
    assert not any(isinstance(ev, ErrorEvent) for ev in turn1_events)
    assert len(llm.requests) == 6
    assert [len(_extract_image_blocks(req)) for req in llm.requests] == [1, 1, 1, 1, 1, 1]

    # The original upload is still visible on subsequent plain-text turns.
    agent.messages.append(Message(role="user", content="Now summarize in plain text"))
    _ = [
        ev
        async for ev in session.run_events(
            options=session.build_run_options(logger=None)
        )
    ]
    first_ref = next(r for r in agent.image_context.images if r["imageId"] == turn1_img_id)
    assert first_ref["active"] and first_ref["delivered"]
    assert len(llm.requests) == 11
    assert all(len(_extract_image_blocks(req)) == 1 for req in llm.requests[6:])


def test_compaction_keeps_visible_uploads_and_omits_uploads_outside_the_retained_history():
    llm = _ScriptedVisionLLM([])

    def _new_upload_msg(ctx: ImageContext, text: str, color: str) -> tuple[Message, str]:
        msg = Message(role="user", content=text, input_facts={})
        refs = ctx.register(msg, [_image_block(64, 64, color)], source="user_upload")
        msg.input_facts = {
            "images": [
                {
                    "imageId": refs[0]["imageId"],
                    "base64Bytes": refs[0]["base64Bytes"],
                }
            ]
        }
        return msg, refs[0]["imageId"]

    # Case A: Prior turn already compacted (summary_head + compaction_notice before Turn 2).
    # Only Turn 2's upload is still represented in the compacted history.
    ctx_a = ImageContext(pin_small_turn_uploads=True)
    _, old_turn1_img_id = _new_upload_msg(ctx_a, "Turn 1 omitted upload", "gray")
    prior_summary = Message(
        role="user",
        source="runtime",
        compaction_node="summary_head",
        content="[Earlier conversation summary]\nTurn 1 summary.",
    )
    prior_notice = Message(
        role="user",
        source="runtime",
        runtime_kind="compaction_notice",
        compaction_node="appended",
        content="Earlier conversation was omitted from context.",
    )
    turn2_user, turn2_img_id = _new_upload_msg(
        ctx_a, "Turn 2: reconstruct this chart", "teal"
    )
    history_a: list[Message] = [
        Message(role="system", content="sys"),
        prior_summary,
        prior_notice,
        turn2_user,
    ]
    for step_idx in range(5):
        if step_idx == 2:
            # A schema update can also be appended between image requests.
            history_a.append(
                Message(
                    role="user",
                    source="runtime",
                    runtime_kind="tool_descriptions",
                    compaction_node="appended",
                    content="Loaded MCP tool schema.",
                )
            )
        proj = ctx_a.preview(history_a, llm=llm)
        assert proj.on_committed is not None
        proj.on_committed()
        selected_ids = {item["imageId"] for item in proj.manifest["selected"]}
        assert selected_ids == {turn2_img_id}
        assert old_turn1_img_id not in selected_ids
        asst = Message(role="assistant", content=f"step {step_idx}")
        ctx_a.mark_response(asst)
        history_a.append(asst)

    # Fallback compaction can append a notice while retaining the owning input.
    history_a.append(
        Message(
            role="user",
            source="runtime",
            runtime_kind="compaction_notice",
            compaction_node="appended",
            content="Mid-turn compaction notice.",
        )
    )
    proj_after_compact = ctx_a.prepare(history_a, llm=llm)
    assert [ref["imageId"] for ref in proj_after_compact.manifest["selected"]] == [turn2_img_id]
    assert len(_extract_image_blocks(proj_after_compact.messages)) == 1

    # Case B: Mid-turn summary compaction rewrites the summary before the upload.
    ctx_b = ImageContext(pin_small_turn_uploads=True)
    turn2_b, img_b = _new_upload_msg(ctx_b, "Turn 2 B", "purple")
    history_b: list[Message] = [
        Message(role="system", content="sys"),
        prior_summary,
        turn2_b,
    ]
    for step_idx in range(4):
        proj_b = ctx_b.prepare(history_b, llm=llm)
        assert len(_extract_image_blocks(proj_b.messages)) == 1
        asst_b = Message(role="assistant", content=f"b-{step_idx}")
        ctx_b.mark_response(asst_b)
        history_b.append(asst_b)

    # Rewrite summary_head at index 1 with updated summary content mid-turn:
    history_b[1] = Message(
        role="user",
        source="runtime",
        compaction_node="summary_head",
        content="[Earlier conversation summary]\nUpdated mid-turn summary.",
    )
    proj_b_compacted = ctx_b.prepare(history_b, llm=llm)
    assert [ref["imageId"] for ref in proj_b_compacted.manifest["selected"]] == [img_b]
    assert len(_extract_image_blocks(proj_b_compacted.messages)) == 1

    # Once compaction drops the owning upload, its archived pixels stay out of the request.
    history_b.remove(turn2_b)
    without_owner = ctx_b.prepare(history_b, llm=llm)
    assert without_owner.manifest["selected"] == []
    assert _extract_image_blocks(without_owner.messages) == []


# ── 4. write_file chunk threshold, multi-file completion gate & explicit cancel ──


def test_write_file_chunk_guidance_uses_24000_while_preserving_5500_for_staged_recovery():
    assert RECOMMENDED_WRITE_FILE_CHUNK_CHARS == 24_000
    assert RECOMMENDED_GENERATED_BODY_CHARS == 5_500


@pytest.mark.asyncio
async def test_write_completion_check_blocks_uncommitted_multi_file_deliveries_and_pause_resume(
    tmp_path,
):
    tool = WriteTool(str(tmp_path))

    # Case A: Different filenames in the same directory (index.html uncommitted + about.html committed)
    # MUST NOT infer replacement from same .html suffix, and MUST survive suspend/resume!
    scope_a: list = []
    ctx_a = CompletionContext((), lambda: False, resume_scope=scope_a)
    checks_a = await CompletionChecks.create({tool.name: tool}, ctx_a)
    gate_a = checks_a.gates[tool.name]
    await tool.invoke(
        {"path": "index.html", "content": "<main>part 1", "chunk_index": 0, "final": False},
        context=ToolInvocationContext(completion_gate=gate_a),
    )
    pending_index = tool._pending[(tmp_path / "index.html").resolve()].temporary
    await tool.invoke(
        {"path": "about.html", "content": "<main>about complete</main>"},
        context=ToolInvocationContext(completion_gate=gate_a),
    )
    issues_a = await checks_a.check()
    assert len(issues_a) == 1 and issues_a[0].code == "WRITE_FILE_UNCOMMITTED"
    assert "index.html: continue with chunk_index=1" in issues_a[0].message
    assert pending_index.exists()

    # Pause & resume: uncommitted index.html remains tracked and blocks completion until committed.
    checks_a.suspend()
    tool.cleanup_pending_writes()
    assert not pending_index.exists()
    resumed_a = await CompletionChecks.create({tool.name: tool}, ctx_a)
    resumed_issues_a = await resumed_a.check()
    assert len(resumed_issues_a) == 1 and resumed_issues_a[0].code == "WRITE_FILE_UNCOMMITTED"
    assert "index.html: continue with chunk_index=0" in resumed_issues_a[0].message
    await tool.invoke(
        {"path": "index.html", "content": "<main>part 1 + part 2</main>"},
        context=ToolInvocationContext(completion_gate=resumed_a.gates[tool.name]),
    )
    assert await resumed_a.check() == []
    resumed_a.close()

    # Case B: Same filename in different directories (en/index.html uncommitted + zh/index.html committed)
    # MUST block both live and across suspend/resume!
    scope_b: list = []
    ctx_b = CompletionContext((), lambda: False, resume_scope=scope_b)
    checks_b = await CompletionChecks.create({tool.name: tool}, ctx_b)
    gate_b = checks_b.gates[tool.name]
    await tool.invoke(
        {"path": "en/index.html", "content": "<h1>EN", "chunk_index": 0, "final": False},
        context=ToolInvocationContext(completion_gate=gate_b),
    )
    for other_args in (
        {"path": "_probe.js", "content": "1", "temporary": True},
        {"path": "zh/index.html", "content": "<h1>ZH</h1>"},
        {"path": "slides/slide_02.html", "content": "<section>2</section>"},
    ):
        await tool.invoke(other_args, context=ToolInvocationContext(completion_gate=gate_b))

    issues_b = await checks_b.check()
    assert len(issues_b) == 1 and issues_b[0].code == "WRITE_FILE_UNCOMMITTED"
    assert "en/index.html: continue with chunk_index=1" in issues_b[0].message

    # Continuing chunk_index=1 live succeeds because check() did not discard _pending.
    res_en = await tool.invoke(
        {"path": "en/index.html", "content": "</h1>", "chunk_index": 1, "final": True},
        context=ToolInvocationContext(completion_gate=gate_b),
    )
    assert res_en.success is True
    assert (tmp_path / "en/index.html").read_text(encoding="utf-8") == "<h1>EN</h1>"
    assert await checks_b.check() == []
    checks_b.close()


@pytest.mark.asyncio
async def test_write_file_explicit_cancel_discards_only_targeted_uncommitted_write_live_and_after_resume(
    tmp_path,
):
    tool = WriteTool(str(tmp_path))
    existing = tmp_path / "existing.html"
    existing.write_text("<h1>kept</h1>", encoding="utf-8")

    # 1. Live explicit cancel preserves existing file on disk and rejects invalid cancel options.
    ctx_live = CompletionContext((), lambda: False)
    checks_live = await CompletionChecks.create({tool.name: tool}, ctx_live)
    gate_live = checks_live.gates[tool.name]

    # Cancelling a path with no uncommitted write fails without marking that path uncommitted.
    missing_cancel = await tool.invoke(
        {"path": "never_started.html", "content": "", "cancel": True},
        context=ToolInvocationContext(completion_gate=gate_live),
    )
    assert missing_cancel.success is False
    assert "WRITE_FILE_TRANSACTION_NOT_FOUND" in (missing_cancel.error or "")
    assert await checks_live.check() == []

    await tool.invoke(
        {"path": "existing.html", "content": "<h1>draft", "chunk_index": 0, "final": False},
        context=ToolInvocationContext(completion_gate=gate_live),
    )
    temp_part = tool._pending[existing.resolve()].temporary
    assert temp_part.exists()

    bad_content = await tool.invoke(
        {"path": "existing.html", "content": "non-empty", "cancel": True},
        context=ToolInvocationContext(completion_gate=gate_live),
    )
    assert bad_content.success is False
    assert "WRITE_FILE_CANCEL_WITH_CONTENT" in (bad_content.error or "")
    assert temp_part.exists()

    bad_temp = await tool.invoke(
        {"path": "existing.html", "content": "", "temporary": True, "cancel": True},
        context=ToolInvocationContext(completion_gate=gate_live),
    )
    assert bad_temp.success is False
    assert "WRITE_FILE_CANCEL_INVALID_OPTIONS" in (bad_temp.error or "")
    assert temp_part.exists()

    ok_cancel = await tool.invoke(
        {"path": "existing.html", "content": "", "cancel": True},
        context=ToolInvocationContext(completion_gate=gate_live),
    )
    assert ok_cancel.success is True
    assert ok_cancel.raw_output["transaction_state"] == "cancelled"
    assert not temp_part.exists()
    assert existing.read_text(encoding="utf-8") == "<h1>kept</h1>"
    assert await checks_live.check() == []

    # 2. Pause + resume explicit cancel clears restored uncommitted checkpoint cleanly.
    scope_resume: list = []
    ctx_resume = CompletionContext((), lambda: False, resume_scope=scope_resume)
    checks_1 = await CompletionChecks.create({tool.name: tool}, ctx_resume)
    await tool.invoke(
        {"path": "draft_v1.html", "content": "<div>abandoned", "chunk_index": 0, "final": False},
        context=ToolInvocationContext(completion_gate=checks_1.gates[tool.name]),
    )
    await tool.invoke(
        {"path": "final_app.html", "content": "<div>delivered</div>"},
        context=ToolInvocationContext(completion_gate=checks_1.gates[tool.name]),
    )
    # Committing final_app.html alone does NOT clear draft_v1.html!
    assert (await checks_1.check())[0].code == "WRITE_FILE_UNCOMMITTED"

    checks_1.suspend()
    tool.cleanup_pending_writes()
    resumed = await CompletionChecks.create({tool.name: tool}, ctx_resume)
    assert (await resumed.check())[0].code == "WRITE_FILE_UNCOMMITTED"

    resumed_cancel = await tool.invoke(
        {"path": "./draft_v1.html", "content": "", "cancel": True},
        context=ToolInvocationContext(completion_gate=resumed.gates[tool.name]),
    )
    assert resumed_cancel.success is True
    assert await resumed.check() == []
    resumed.suspend()
    resumed_again = await CompletionChecks.create({tool.name: tool}, ctx_resume)
    assert await resumed_again.check() == []
    resumed_again.close()


def test_near_limit_reserves_verification_before_the_actual_tool_cutoff():
    from box_agent.loop_guards import near_limit_wrapup_text

    near = near_limit_wrapup_text(290, 300)
    assert "停止调用任何工具" not in near
    assert "最后一次修改" in near and "未验证" in near
    exhausted = near_limit_wrapup_text(300, 300)
    assert "停止调用任何工具" in exhausted
    assert "旧版" in exhausted and "未验证" in exhausted


def test_recurrent_script_evidence_survives_successful_intervening_work():
    budget = ToolBudgetState({}, None, None, 3)
    evidence = "Category totals and monthly figures\n" + "Sales   17.00\n" * 8
    for index in range(3):
        budget.observe_completed_call("bash", {"command": f"make preview-{index}"}, ToolResult(success=True))
        budget.observe_completed_call(
            "execute_code", {"code": f"fitz.open('preview-{index}.pdf')"},
            ToolResult(success=True, content=evidence + f"\npage {index}"),
        )
    assert len(budget.pending_deliverable_guidance) == 1
    assert "开头" in budget.pending_deliverable_guidance[0]
    assert not budget.deliverable_verified_since_write
    budget.pending_deliverable_guidance.clear()
    for _ in range(8):
        budget.observe_completed_call("execute_code", {"code": "fitz.open('old.pdf')"},
                                      ToolResult(success=True, content=evidence))
    assert not budget.pending_deliverable_guidance
    budget.sync_user_messages([Message(role="user", content="Now check another file")])
    for _ in range(2):
        budget.observe_completed_call("execute_code", {"code": "fitz.open('new.pdf')"},
                                      ToolResult(success=True, content=evidence))
    assert not budget.pending_deliverable_guidance
    budget.observe_completed_call("execute_code", {"code": "fitz.open('new.pdf')"},
                                  ToolResult(success=True, content=evidence))
    assert len(budget.pending_deliverable_guidance) == 1


def test_distinct_checks_and_short_success_messages_do_not_trigger_loop_feedback():
    budget = ToolBudgetState({}, None, None, 3)
    for index in range(40):
        for text in ("OK", f"page {index}: " + "content" * 30):
            budget.observe_completed_call("execute_code", {"code": "fitz.open('new.pdf')"},
                                          ToolResult(success=True, content=text))
    assert not budget.pending_deliverable_guidance


def test_same_failing_probe_across_edits_warns_without_blocking_or_reusing_stale_failures():
    budget = ToolBudgetState({}, None, None, 3)
    probe = {"command": "python verify.py"}
    failed = ToolResult(success=False, content="invalid range", error="exit 1")
    success = ToolResult(success=True, content="ok")
    for step in range(5):
        budget.observe_completed_call("bash", probe, ToolResult(success=False, content=f"error {step}"))
    assert not budget.pending_deliverable_guidance
    for _ in range(2):
        budget.observe_completed_call("bash", probe, failed)
    budget.observe_completed_call("bash", probe, success)
    for _ in range(2):
        budget.observe_completed_call("bash", probe, failed)
        budget.observe_completed_call("apply_patch", {}, success)
    assert not budget.pending_deliverable_guidance
    budget.observe_completed_call("bash", probe, failed)
    assert "失败" in budget.pending_deliverable_guidance.pop()
    assert budget.reserve("bash", probe) == (True, None)


def test_changing_script_errors_across_repairs_prompt_one_strategy_review():
    budget = ToolBudgetState({}, None, None, 3)
    args = {"command": "python build.py"}
    for attempt in range(4):
        assert not budget.pending_deliverable_guidance
        budget.observe_completed_call("apply_patch", {}, ToolResult(success=True))
        budget.observe_completed_call("bash", args, ToolResult(success=False, content=f"line {attempt} failed"))
    assert "四次" in budget.pending_deliverable_guidance.pop()
    assert budget.reserve("bash", args) == (True, None)


def test_success_or_different_commands_do_not_accumulate_repair_errors():
    budget = ToolBudgetState({}, None, None, 3)
    for attempt in range(6):
        budget.observe_completed_call("apply_patch", {}, ToolResult(success=True))
        budget.observe_completed_call("bash", {"command": f"run {attempt}"}, ToolResult(success=False, content="error"))
        budget.observe_completed_call("bash", {"command": "run"}, ToolResult(success=attempt == 3, content=str(attempt)))
    assert not budget.pending_deliverable_guidance


def _shell_feedback(budget, job, status, text="", command="python build.py"):
    start = status == "start"
    result = BashOutputResult(
        success=True, bash_id=job, status="running" if start else status,
        stdout=text, stderr="", exit_code={"completed": 0, "failed": 1}.get(status),
    )
    budget.observe_completed_call(
        "bash" if start else "bash_output",
        {"command": command, "run_in_background": True} if start else {"bash_id": job}, result,
    )
    assert result.success


def test_background_failure_counts_each_finished_job_once_without_blocking():
    budget = ToolBudgetState({}, None, None, 3)
    for job in ("one", "two", "three"):
        _shell_feedback(budget, job, "start")
        _shell_feedback(budget, job, "running")
        assert not budget.pending_deliverable_guidance
        for _ in range(3):
            _shell_feedback(budget, job, "failed", "bad sheet")
    assert "失败" in budget.pending_deliverable_guidance.pop()
    assert budget.reserve("bash", {"command": "python build.py"}) == (True, None)


def test_background_repairs_with_changing_errors_and_interleaved_jobs():
    budget = ToolBudgetState({}, None, None, 3)
    for i in range(4):
        _shell_feedback(budget, str(i), "start")
        _shell_feedback(budget, f"other{i}", "start", command="python unrelated.py")
        _shell_feedback(budget, f"other{i}", "completed")
        budget.observe_completed_call("edit_file", {}, ToolResult(success=True))
        assert not budget.pending_deliverable_guidance
        _shell_feedback(budget, str(i), "failed", f"error {i}")
    assert "四次" in budget.pending_deliverable_guidance.pop()


def test_background_success_resets_failures_and_stale_receipts_are_ignored():
    budget = ToolBudgetState({}, None, None, 3)
    for i, status in enumerate(("failed", "failed", "completed", "failed", "failed", "terminated")):
        _shell_feedback(budget, str(i), "start")
        _shell_feedback(budget, str(i), status)
    _shell_feedback(budget, "unknown", "failed")
    assert not budget.pending_deliverable_guidance
    _shell_feedback(budget, "stale", "start")
    budget.sync_user_messages([Message(role="user", content="New task")])
    _shell_feedback(budget, "stale", "failed")
    for job in ("a", "b"):
        _shell_feedback(budget, job, "start")
        _shell_feedback(budget, job, "failed")
    assert not budget.pending_deliverable_guidance


def test_numeric_probe_results_survive_changing_labels_but_not_changing_values():
    budget = ToolBudgetState({}, None, None, 3)
    for n in range(6):
        budget.observe_completed_call(
            "execute_code", {"code": f"check({n})"},
            ToolResult(success=True, content=f"run {n}: [4, 12, 1, 5] changed [1, 2, {n}]"),
        )
    for n in range(3):
        assert not budget.pending_deliverable_guidance
        budget.observe_completed_call(
            "execute_code", {"code": f"recheck({n})"},
            ToolResult(success=True, content=f"variant {n} [4,12,1,5]\nother [4, 12, 1, 5]"),
        )
    assert "数值" in budget.pending_deliverable_guidance.pop()
    assert not budget.deliverable_verified_since_write
    assert budget.reserve("execute_code", {"code": "recheck(4)"}) == (True, None)


def test_short_check_reports_are_compared_across_scripts_and_reset_each_turn():
    budget = ToolBudgetState({}, None, None, 3)
    for n in range(5):
        if n == 2:
            budget.sync_user_messages([Message(role="user", content="Check again")])
        assert not budget.pending_deliverable_guidance
        budget.observe_completed_call(
            "execute_code", {"code": f"check({n})"},
            ToolResult(success=True, content='{"expected": 30, "actual": 7}'),
        )
    assert "检查结果" in budget.pending_deliverable_guidance.pop()


def test_generated_output_still_resolves_prior_failures_without_counting_as_a_check():
    budget = ToolBudgetState({}, None, None, 3)
    args = {"command": "python build.py"}
    failed = ToolResult(success=False, error="broken")
    generated = ToolResult(success=True, content='{"issues": []}')
    for result in (failed, failed, generated, generated, generated, failed, failed):
        budget.observe_completed_call("bash", args, result, allow_render_check=False)
    assert not budget.pending_deliverable_guidance
    budget.observe_completed_call("bash", args, failed, allow_render_check=False)
    assert "三次失败" in budget.pending_deliverable_guidance.pop()


@pytest.mark.parametrize("failure_first", [False, True])
def test_repeated_checks_and_failures_have_independent_history_and_cooldown(failure_first):
    budget = ToolBudgetState({}, None, None, 3)
    failed = ToolResult(success=False, content="bad sheet")
    report = ToolResult(success=True, content='{"expected": 1, "actual": 0}')
    first, second = (failed, report) if failure_first else (report, failed)
    for result in (first, second, first, second, first, second, first, second):
        command = "python build.py" if result is failed else "python check.py"
        budget.observe_completed_call("bash", {"command": command}, result, allow_render_check=result.success)
    notices = budget.pending_deliverable_guidance
    assert len(notices) == 2
    assert "三次失败" in notices[0 if failure_first else 1]
    assert "检查结果" in notices[1 if failure_first else 0]
    assert budget.reserve("bash", {"command": "python build.py"}) == (True, None)


@pytest.mark.parametrize("recovery", [False, True])
def test_reminder_cooldown_mutes_messages_but_keeps_recent_observations(recovery):
    budget = ToolBudgetState({}, None, None, 3)
    args = {"command": "python verify.py"}
    for _ in range(3):
        budget.observe_completed_call("bash", args, ToolResult(success=False, content="first error"))
    assert len(budget.pending_deliverable_guidance) == 1
    budget.pending_deliverable_guidance.clear()
    failed = ToolResult(success=False, content="another issue")
    for _ in range(13):
        budget.observe_completed_call("bash", args, failed)
    budget.observe_completed_call("bash", args, ToolResult(success=True))
    for _ in range(2):
        budget.observe_completed_call("bash", args, failed)
    assert not budget.pending_deliverable_guidance  # All 16 calls were muted.
    if recovery:
        budget.observe_completed_call("bash", args, ToolResult(success=True))
        for _ in range(2):
            budget.observe_completed_call("bash", args, failed)
        assert not budget.pending_deliverable_guidance
    budget.observe_completed_call("bash", args, failed)
    assert "三次失败" in budget.pending_deliverable_guidance.pop()
    assert budget.reserve("bash", args) == (True, None)
