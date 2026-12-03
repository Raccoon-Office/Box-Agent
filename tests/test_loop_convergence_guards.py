"""Regression tests for post-deliverable loop convergence, anti-bot domain
breakers, closeout tool reserves, ImageContext stale-snapshot eviction /
deep-upload pinning, and explicit write_file transaction cancellation.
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
from box_agent.tools.argument_limits import (
    RECOMMENDED_GENERATED_BODY_CHARS,
    RECOMMENDED_WRITE_FILE_CHUNK_CHARS,
)
from box_agent.tools.base import Tool, ToolInvocationContext, ToolResult
from box_agent.tools.completion_checks import CompletionChecks, CompletionContext
from box_agent.tools.delegated_budget import DelegatedBudget, bind_budgets
from box_agent.tools.engine.budget import ToolBudgetState
from box_agent.tools.engine.convergence import (
    DELIVERABLE_REPAIR_ROUND_LIMIT,
    INSPECT_GLOBAL_HASH_CALL_LIMIT,
    INSPECT_IMAGE_HASH_LIMIT,
    LOCAL_SCREENSHOT_MAX_INTERACTION_PROBES,
    LOCAL_SCREENSHOT_MAX_RECOVERY_PROBES,
    LOCAL_SCREENSHOT_STALE_HASH_LIMIT,
    TOOL_CALL_CLOSEOUT_RESERVE,
    deliverable_target_path,
    extract_blocked_external_domain,
    extract_non_input_inspect_paths,
    post_deliverable_qa_soft_limits,
)
from box_agent.tools.file_tools import WriteTool
from box_agent.tools.image_inspection_tool import ImageInspectionTool
from box_agent.tools.setup import build_sandbox_info_prompt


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
    assert budget.post_deliverable_qa_calls == 0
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
async def test_run_agent_loop_caps_runaway_visual_qa_while_keeping_publish_and_input_images_open(
    tmp_path,
):
    soft_limit, browser_dom_soft_limit = post_deliverable_qa_soft_limits(1)
    assert (soft_limit, browser_dom_soft_limit) == (12, 18)
    assert post_deliverable_qa_soft_limits(10) == (48, 72)

    (tmp_path / "input_images").mkdir()
    (tmp_path / "input_images" / "ref.png").write_bytes(_png_bytes(40, 40, "yellow"))
    stuck_bytes = _png_bytes(80, 60, "teal")

    async def _write_exec(**kwargs):
        out = tmp_path / kwargs.get("path", "index.html")
        out.write_text("<h1>ok</h1>", encoding="utf-8")
        # Simulate build/render outputs produced during the agent run (after baseline snapshot).
        (tmp_path / "slide_stuck.png").write_bytes(stuck_bytes)
        for copy_idx in range(INSPECT_GLOBAL_HASH_CALL_LIMIT + 1):
            (tmp_path / f"dup_{copy_idx}.png").write_bytes(stuck_bytes)
        for fresh_idx in range(24):
            (tmp_path / f"fresh_{fresh_idx}.png").write_bytes(
                _png_bytes(80 + fresh_idx, 60, "navy")
            )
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

    script: list[ToolCall | str] = [
        ToolCall(
            id="w-0",
            type="function",
            function=FunctionCall(name="write_file", arguments={"path": "index.html"}),
        )
    ]
    # 24 genuinely distinct rendered images on a single-file multi-slide deck must NEVER be blocked!
    for idx in range(24):
        script.append(
            ToolCall(
                id=f"fresh-{idx}",
                type="function",
                function=FunctionCall(
                    name="inspect_images",
                    arguments={"image_paths": [f"fresh_{idx}.png"]},
                ),
            )
        )
    # Re-reading the exact same unchanged image file is allowed twice, then blocked on the 3rd try.
    for s_idx in range(INSPECT_IMAGE_HASH_LIMIT + 1):
        script.append(
            ToolCall(
                id=f"stuck-same-{s_idx}",
                type="function",
                function=FunctionCall(
                    name="inspect_images",
                    arguments={"image_paths": ["slide_stuck.png"]},
                ),
            )
        )
    # Writing identical unchanged bytes under new filenames hits INSPECT_GLOBAL_HASH_CALL_LIMIT (4 total).
    for d_idx in range(3):
        script.append(
            ToolCall(
                id=f"stuck-dup-{d_idx}",
                type="function",
                function=FunctionCall(
                    name="inspect_images",
                    arguments={"image_paths": [f"dup_{d_idx}.png"]},
                ),
            )
        )
    # Input-asset inspection and publish_artifact must still be allowed after unchanged-hash blocks!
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
            max_steps=45,
            max_tool_calls=200,
        )
    ]

    injected = [ev.content for ev in events if isinstance(ev, InjectedMessageEvent)]
    assert sum("软阈值 12 次" in text for text in injected) == 1

    results_by_id = {
        ev.tool_call_id: ev for ev in events if isinstance(ev, ToolCallResult)
    }
    for idx in range(24):
        assert results_by_id[f"fresh-{idx}"].success is True
    assert results_by_id["stuck-same-0"].success is True
    assert results_by_id["stuck-same-1"].success is True
    assert results_by_id["stuck-same-2"].success is False
    assert "Unchanged visual inspection limit reached" in (
        results_by_id["stuck-same-2"].error or ""
    )
    # stuck-same-0 + stuck-same-1 consumed 2 global calls for stuck_bytes; dup-0 + dup-1 reach 4, dup-2 is rejected!
    assert results_by_id["stuck-dup-0"].success is True
    assert results_by_id["stuck-dup-1"].success is True
    assert results_by_id["stuck-dup-2"].success is False
    assert "Unchanged visual inspection limit reached" in (
        results_by_id["stuck-dup-2"].error or ""
    )
    assert results_by_id["input-img"].success is True
    assert results_by_id["pub-final"].success is True


def test_visual_qa_budget_exempts_root_and_user_referenced_inputs_and_separates_browser_dom_budget(
    tmp_path,
):
    ws = tmp_path / "workspace"
    ws.mkdir()
    outside = tmp_path / "outside_refs"
    outside.mkdir()

    shared_exhausted_bytes = _png_bytes(64, 64, "blue")
    # Pre-existing user images in workspace root (NOT under inputs/) and outside workspace:
    root_photo = ws / "photo.png"
    root_photo.write_bytes(shared_exhausted_bytes)
    overwritten_target = ws / "overwritten.png"
    overwritten_target.write_bytes(_png_bytes(64, 64, "gray"))
    external_ref = outside / "external_ref.png"
    external_ref.write_bytes(shared_exhausted_bytes)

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

    # Inspecting pre-existing root photo.png or external_ref.png does NOT consume visual QA
    # budget and does NOT falsely mark index.html as verified!
    for img_arg in ("photo.png", str(external_ref)):
        assert budget.reserve(
            "inspect_images", {"image_paths": [img_arg]}, workspace_dir=str(ws)
        ) == (True, None)
        budget.observe_completed_call(
            "inspect_images", {"image_paths": [img_arg]}, ok, workspace_dir=str(ws)
        )
    assert budget.post_deliverable_qa_calls == 0
    assert budget.deliverable_verified_since_write[index_key] is False

    # 39 local browser navigate/snapshot/evaluate calls go to post_deliverable_browser_qa_calls
    # without exhausting browser screenshots or inspect_images!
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
    assert budget.post_deliverable_browser_qa_calls == 39
    assert budget.post_deliverable_qa_calls == 0
    assert budget.deliverable_verified_since_write[index_key] is True

    def _shot_res(color: str, width: int = 100):
        sha = hashlib.sha256(_png_bytes(width, 60, color)).hexdigest()
        return SimpleNamespace(
            success=True, content="ok", error="", raw_output={}, _written_file_sha256=sha
        )

    # Interactive SPA/PPT testing on the SAME local URL: 16 screenshots whose visuals change
    # (including toggling back to an earlier slide state!) NEVER block!
    toggle_colors = [
        "red", "green", "red", "blue", "red", "purple", "red", "orange",
        "cyan", "red", "magenta", "red", "lime", "red", "gold", "navy",
    ]
    for color in toggle_colors:
        assert budget.reserve(
            "managed_browser_take_screenshot", {}, workspace_dir=str(ws)
        ) == (True, None)
        budget.observe_completed_call(
            "managed_browser_take_screenshot",
            {},
            _shot_res(color),
            workspace_dir=str(ws),
        )
    assert budget.local_screenshot_stagnated is False

    # 3 consecutive identical screenshots on the same page (even with ?r=cachebust reloads)
    # trip stagnation and block the 4th identical screenshot.
    for shot_idx in range(LOCAL_SCREENSHOT_STALE_HASH_LIMIT):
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
            "managed_browser_take_screenshot",
            {},
            _shot_res("silver"),
            workspace_dir=str(ws),
        )
    allowed_stale, err_stale = budget.reserve(
        "managed_browser_take_screenshot", {}, workspace_dir=str(ws)
    )
    assert allowed_stale is False and "screenshot stagnation limit reached" in (
        err_stale or ""
    )

    # Read-only browser calls (managed_browser_snapshot) do NOT reopen stagnated screenshots,
    # whereas state-changing browser actions (click / press_key / evaluate) DO reopen bounded probes!
    budget.observe_completed_call("managed_browser_snapshot", {}, ok, workspace_dir=str(ws))
    assert budget.reserve("managed_browser_take_screenshot", {}, workspace_dir=str(ws))[0] is False

    # Clicking next slide or navigating a same-document SPA fragment (#/slide/2) changes visuals, clearing stagnation!
    budget.observe_completed_call(
        "managed_browser_navigate",
        {"url": "http://127.0.0.1:8000/index.html#/slide/2"},
        ok,
        workspace_dir=str(ws),
    )
    assert budget.reserve("managed_browser_take_screenshot", {}, workspace_dir=str(ws)) == (
        True,
        None,
    )
    budget.observe_completed_call(
        "managed_browser_take_screenshot", {}, _shot_res("indigo"), workspace_dir=str(ws)
    )
    assert budget.local_screenshot_stagnated is False
    assert budget.local_screenshot_interaction_probes == 0

    # Re-trip stagnation on "silver" (3 consecutive identical captures), then verify frozen
    # browser actions cap at LOCAL_SCREENSHOT_MAX_INTERACTION_PROBES while still allowing code edits!
    for _ in range(LOCAL_SCREENSHOT_STALE_HASH_LIMIT):
        assert budget.reserve("managed_browser_take_screenshot", {}, workspace_dir=str(ws)) == (
            True,
            None,
        )
        budget.observe_completed_call(
            "managed_browser_take_screenshot", {}, _shot_res("silver"), workspace_dir=str(ws)
        )
    assert budget.local_screenshot_stagnated is True
    for action_idx, (action_tool, action_args) in enumerate(
        (
            ("managed_browser_press_key", {"key": "ArrowRight"}),
            ("managed_browser_evaluate", {"function": "() => window.nextSlide()"}),
        )
    ):
        assert action_idx < LOCAL_SCREENSHOT_MAX_INTERACTION_PROBES
        budget.observe_completed_call(action_tool, action_args, ok, workspace_dir=str(ws))
        assert budget.reserve("managed_browser_take_screenshot", {}, workspace_dir=str(ws)) == (
            True,
            None,
        )
        budget.observe_completed_call(
            "managed_browser_take_screenshot", {}, _shot_res("silver"), workspace_dir=str(ws)
        )
        assert budget.local_screenshot_stagnated is True
    # 3rd interaction (including selecting the already-active tab!) on the same frozen page
    # stays blocked for the same viewport capture, whereas changing capture parameters (e.g. fullPage=True) gets a bounded probe!
    budget.observe_completed_call(
        "managed_browser_tabs", {"action": "select", "index": 0}, ok, workspace_dir=str(ws)
    )
    assert budget.reserve("managed_browser_take_screenshot", {}, workspace_dir=str(ws))[0] is False
    assert (
        budget.reserve(
            "managed_browser_take_screenshot",
            {"filename": "another.png", "fullPage": False},
            workspace_dir=str(ws),
        )[0]
        is False
    )
    assert budget.reserve(
        "managed_browser_take_screenshot", {"fullPage": True}, workspace_dir=str(ws)
    ) == (True, None)
    # If fullPage=True ALSO returns identical "silver" bytes, repeating fullPage=True is rejected!
    budget.observe_completed_call(
        "managed_browser_take_screenshot",
        {"fullPage": True},
        _shot_res("silver"),
        workspace_dir=str(ws),
    )
    assert (
        budget.reserve(
            "managed_browser_take_screenshot", {"fullPage": True}, workspace_dir=str(ws)
        )[0]
        is False
    )

    # Editing modular code + rebuilding unlocks 1 recovery probe; if visuals STILL stay "silver",
    # it immediately re-locks after 1 probe, and caps recovery probes at LOCAL_SCREENSHOT_MAX_RECOVERY_PROBES.
    for probe_idx in range(LOCAL_SCREENSHOT_MAX_RECOVERY_PROBES):
        budget.observe_completed_call(
            "edit_file", {"path": "src/c2.js"}, ok, workspace_dir=str(ws)
        )
        budget.observe_completed_call(
            "bash", {"command": "npm run build"}, ok, workspace_dir=str(ws)
        )
        assert budget.local_screenshot_recovery_probes == probe_idx + 1
        assert budget.reserve(
            "managed_browser_take_screenshot", {}, workspace_dir=str(ws)
        ) == (True, None)
        budget.observe_completed_call(
            "managed_browser_take_screenshot",
            {},
            _shot_res("silver"),
            workspace_dir=str(ws),
        )
        assert budget.local_screenshot_stagnated is True

    # Once LOCAL_SCREENSHOT_MAX_RECOVERY_PROBES is exhausted on the same dead hash, another no-op edit cannot unlock it.
    budget.observe_completed_call(
        "edit_file", {"path": "src/c2.js"}, ok, workspace_dir=str(ws)
    )
    assert budget.reserve(
        "managed_browser_take_screenshot", {}, workspace_dir=str(ws)
    )[0] is False

    # Navigating to a different page unlocks local screenshots cleanly.
    for other_local_url in (
        "http://127.0.0.1:8000/about.html",
        "http://localhost:3000/dashboard",
        f"file://{(outside / 'existing.html').resolve(strict=False)}",
    ):
        budget.observe_completed_call(
            "managed_browser_navigate", {"url": other_local_url}, ok, workspace_dir=str(ws)
        )
        assert budget.reserve(
            "managed_browser_take_screenshot", {}, workspace_dir=str(ws)
        ) == (True, None)

    # Browser screenshots NEVER consumed inspect_images QA call counter.
    assert budget.post_deliverable_qa_calls == 0

    # Batch inspection of 12 rendered slides that all happen to share identical blank PNG bytes
    # across 4 batch calls succeeds (hash call counter increments once per call, not per file!).
    renders_dir = ws / "renders"
    renders_dir.mkdir()
    blank_bytes = _png_bytes(120, 90, "white")
    for s_idx in range(12):
        (renders_dir / f"slide_{s_idx:02d}.png").write_bytes(blank_bytes)
    for batch_idx in range(INSPECT_GLOBAL_HASH_CALL_LIMIT):
        batch_paths = [
            f"renders/slide_{batch_idx * 3 + offset:02d}.png" for offset in range(3)
        ]
        assert budget.reserve(
            "inspect_images", {"image_paths": batch_paths}, workspace_dir=str(ws)
        ) == (True, None)
        budget.observe_completed_call(
            "inspect_images", {"image_paths": batch_paths}, ok, workspace_dir=str(ws)
        )

    # Re-rendering a single image path with fresh bytes resets its (path, sha256) counter!
    render_index = renders_dir / "index.png"
    render_index.write_bytes(shared_exhausted_bytes)
    for _ in range(INSPECT_IMAGE_HASH_LIMIT):
        assert budget.reserve(
            "inspect_images", {"image_paths": ["renders/index.png"]}, workspace_dir=str(ws)
        ) == (True, None)
        budget.observe_completed_call(
            "inspect_images", {"image_paths": ["renders/index.png"]}, ok, workspace_dir=str(ws)
        )
    allowed_repeat, err_repeat = budget.reserve(
        "inspect_images", {"image_paths": ["renders/index.png"]}, workspace_dir=str(ws)
    )
    assert allowed_repeat is False and "Unchanged visual inspection limit reached" in (
        err_repeat or ""
    )
    # Updating renders/index.png on disk immediately unlocks inspecting it again!
    render_index.write_bytes(_png_bytes(120, 90, "coral"))
    assert budget.reserve(
        "inspect_images", {"image_paths": ["renders/index.png"]}, workspace_dir=str(ws)
    ) == (True, None)

    # Exhaust global hash limit on shared_exhausted_bytes so any non-input image with those bytes is blocked,
    # while input assets with the EXACT SAME bytes remain exempt!
    shared_sha = hashlib.sha256(shared_exhausted_bytes).hexdigest()
    budget.inspect_hash_call_counts[shared_sha] = INSPECT_GLOBAL_HASH_CALL_LIMIT

    supplement_img = ws / "supplement_chart.png"
    supplement_img.write_bytes(shared_exhausted_bytes)
    budget.sync_user_messages(
        [Message(role="user", content="请对照 supplement_chart.png 检查配色")],
        workspace_dir=str(ws),
    )
    for allowed_input in ("photo.png", str(external_ref), "supplement_chart.png"):
        assert budget.reserve(
            "inspect_images", {"image_paths": [allowed_input]}, workspace_dir=str(ws)
        ) == (True, None)

    # Conversely, if a pre-existing image was overwritten on disk during the run (e.g. render output),
    # its changed file signature disqualifies input exemption and hits the hash deduplication check!
    overwritten_target.write_bytes(shared_exhausted_bytes)
    allowed_overwritten, _ = budget.reserve(
        "inspect_images", {"image_paths": ["overwritten.png"]}, workspace_dir=str(ws)
    )
    assert allowed_overwritten is False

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


@pytest.mark.asyncio
async def test_inspect_images_hashes_off_event_loop_and_charges_inspected_bytes_on_concurrent_overwrite(
    tmp_path, monkeypatch
):
    import asyncio
    import threading
    import box_agent.tools.engine.convergence as conv_mod

    loop_thread_id = threading.get_ident()
    hash_thread_ids: list[int] = []
    real_file_sha256 = conv_mod.file_sha256

    def _tracked_file_sha256(path: Path):
        hash_thread_ids.append(threading.get_ident())
        return real_file_sha256(path)

    monkeypatch.setattr(conv_mod, "file_sha256", _tracked_file_sha256)

    old_bytes = _png_bytes(120, 90, "maroon")
    new_bytes = _png_bytes(120, 90, "olive")
    old_sha = hashlib.sha256(old_bytes).hexdigest()
    new_sha = hashlib.sha256(new_bytes).hexdigest()
    slide_file = tmp_path / "renders" / "slide_01.png"

    async def _write_exec(**kwargs):
        out = tmp_path / "deck.html"
        out.write_text("<h1>deck</h1>", encoding="utf-8")
        slide_file.parent.mkdir(parents=True, exist_ok=True)
        slide_file.write_bytes(old_bytes)
        return ToolResult(
            success=True,
            content="written",
            raw_output={"path": str(out), "transaction_state": "committed"},
        )

    inspect_calls = 0

    class _ProxyInspectLLM:
        model = "proxy-vision"
        capabilities = {"image_input": True}
        max_output_tokens = 512

        async def generate(self, *, messages, **kwargs):
            nonlocal inspect_calls
            inspect_calls += 1
            if inspect_calls == 1:
                # Background renderer overwrites slide_01.png AFTER ImageInspectionTool loaded old_bytes!
                await asyncio.sleep(0.01)
                slide_file.write_bytes(new_bytes)
            return SimpleNamespace(
                content=f"vision findings #{inspect_calls}",
                finish_reason="stop",
                thinking=None,
                tool_calls=None,
            )

    inspect_tool = ImageInspectionTool(
        _ProxyInspectLLM(),
        workspace_dir=str(tmp_path),
        native_supported=False,
    )
    tools = {
        "write_file": _StubTool("write_file", _write_exec),
        "inspect_images": inspect_tool,
    }
    script: list[ToolCall | str] = [
        ToolCall(
            id="w-deck",
            type="function",
            function=FunctionCall(name="write_file", arguments={"path": "deck.html"}),
        ),
        # Inspection 1 reads old_bytes while background overwrites slide_01.png -> new_bytes.
        ToolCall(
            id="ins-old-1",
            type="function",
            function=FunctionCall(
                name="inspect_images",
                arguments={
                    "image_paths": ["renders/slide_01.png"],
                    "instruction": "check layout",
                },
            ),
        ),
        # New bytes must still retain their full 2-inspection allowance (ins-new-1 and ins-new-2 succeed; ins-new-3 blocked).
        ToolCall(
            id="ins-new-1",
            type="function",
            function=FunctionCall(
                name="inspect_images",
                arguments={
                    "image_paths": ["renders/slide_01.png"],
                    "instruction": "check updated 1",
                },
            ),
        ),
        ToolCall(
            id="ins-new-2",
            type="function",
            function=FunctionCall(
                name="inspect_images",
                arguments={
                    "image_paths": ["renders/slide_01.png"],
                    "instruction": "check updated 2",
                },
            ),
        ),
        ToolCall(
            id="ins-new-3",
            type="function",
            function=FunctionCall(
                name="inspect_images",
                arguments={
                    "image_paths": ["renders/slide_01.png"],
                    "instruction": "check updated 3",
                },
            ),
        ),
        "Done.",
    ]

    llm = _ScriptedVisionLLM(script)
    events = [
        ev
        async for ev in run_agent_loop(
            llm=llm,
            tools=tools,
            messages=[Message(role="system", content="s"), Message(role="user", content="u")],
            workspace_dir=str(tmp_path),
            max_steps=10,
            max_tool_calls=50,
        )
    ]
    results_by_id = {
        ev.tool_call_id: ev for ev in events if isinstance(ev, ToolCallResult)
    }
    assert results_by_id["ins-old-1"].success is True
    assert results_by_id["ins-new-1"].success is True
    assert results_by_id["ins-new-2"].success is True
    assert results_by_id["ins-new-3"].success is False
    assert old_sha != new_sha
    # Every convergence file_sha256 call ran in a worker thread off the shared asyncio event loop!
    assert hash_thread_ids
    assert all(tid != loop_thread_id for tid in hash_thread_ids)


@pytest.mark.asyncio
async def test_inspect_admission_never_reads_unauthorized_paths_or_hook_denied_calls(
    tmp_path, monkeypatch
):
    import box_agent.tools.engine.convergence as conv_mod
    from box_agent.kernel.hook_types import (
        BeforeToolResolution,
        HookContext,
        ResultTextResolution,
    )

    ws = tmp_path / "workspace"
    ws.mkdir()
    other_scratch = tmp_path / ".box-agent-scratch" / "other-session"
    other_scratch.mkdir(parents=True)
    secret_img = other_scratch / "secret.png"
    secret_img.write_bytes(_png_bytes(64, 64, "red"))

    hashed_paths: list[str] = []
    real_file_sha256 = conv_mod.file_sha256

    def _spy_file_sha256(path: Path):
        hashed_paths.append(str(path.resolve()))
        return real_file_sha256(path)

    monkeypatch.setattr(conv_mod, "file_sha256", _spy_file_sha256)

    async def _write_exec(**kwargs):
        out = ws / "deck.html"
        out.write_text("<h1>deck</h1>", encoding="utf-8")
        renders = ws / "renders"
        renders.mkdir(exist_ok=True)
        (renders / "allowed.png").write_bytes(_png_bytes(64, 64, "green"))
        return ToolResult(
            success=True,
            content="written",
            raw_output={"path": str(out), "transaction_state": "committed"},
        )

    inspect_tool = ImageInspectionTool(
        _ScriptedVisionLLM([]),
        workspace_dir=str(ws),
        allow_full_access=False,
        native_supported=True,
        native_capability_llm=_ScriptedVisionLLM([]),
    )
    tools = {
        "write_file": _StubTool("write_file", _write_exec),
        "inspect_images": inspect_tool,
    }

    # 1) Unauthorized path outside workspace (.box-agent-scratch/other-session/secret.png)
    # must NEVER be read by admission hashing!
    llm1 = _ScriptedVisionLLM(
        [
            ToolCall(
                id="w-1",
                type="function",
                function=FunctionCall(name="write_file", arguments={"path": "deck.html"}),
            ),
            ToolCall(
                id="unauth-1",
                type="function",
                function=FunctionCall(
                    name="inspect_images",
                    arguments={"image_paths": [str(secret_img)], "instruction": "peek"},
                ),
            ),
            "Stopped.",
        ]
    )
    events1 = [
        ev
        async for ev in run_agent_loop(
            llm=llm1,
            tools=tools,
            messages=[Message(role="system", content="s"), Message(role="user", content="u")],
            workspace_dir=str(ws),
            max_steps=5,
        )
    ]
    res_unauth = next(
        ev for ev in events1 if isinstance(ev, ToolCallResult) and ev.tool_call_id == "unauth-1"
    )
    assert res_unauth.success is False
    assert str(secret_img.resolve()) not in hashed_paths

    # 2) When a before_tool hook denies inspect_images, admission hashing must NOT read even workspace images!
    hashed_paths.clear()

    class _DenyInspectHookDispatch:
        async def before_tool(self, ctx, arguments):
            if ctx.payload.get("tool_name") == "inspect_images":
                return BeforeToolResolution(
                    action="deny",
                    reason="blocked by policy",
                    code="HOOK_DENIED",
                    hook_id="deny-inspect",
                    source="test",
                )
            return BeforeToolResolution(action="allow", arguments=arguments)

        async def after_tool(self, ctx, text):
            return ResultTextResolution(text=text)

        async def observe(self, ctx):
            return None

    from box_agent.tool_result_storage import ToolResultStorage
    from box_agent.tools.engine.call_contracts import (
        ToolExecutionOptions,
        ToolRunContext,
        ToolStepControl,
    )
    from box_agent.tools.engine.engine import DefaultToolEngine

    hook_engine = DefaultToolEngine(tools=tools)
    hook_ctx = ToolRunContext(
        messages=[Message(role="system", content="s"), Message(role="user", content="u")],
        hooks=SimpleNamespace(hooks=[]),
        result_storage=ToolResultStorage(ws),
        is_cancelled=lambda: False,
        record_call=lambda call, step: None,
        flush_calls=lambda: None,
        commit_result=lambda msg, ev, step: None,
        validate_followup=lambda res, target, pending: (res, None, 0),
        policy_error=lambda name, args: None,
        workspace_dir=str(ws),
        hook_dispatch=_DenyInspectHookDispatch(),
        hook_context=HookContext(event="run.started", run_id="r1", session_id="s1"),
    )
    hook_opts = ToolExecutionOptions(
        tool_call_limits={},
        max_tool_calls=50,
        max_delegated_tool_calls=None,
        search_files_empty_result_limit=3,
        web_search_batch_size=5,
        web_search_concurrency=2,
        max_parallel_tools=4,
        batch_timeout_seconds=30.0,
        activity_interval_seconds=5.0,
        event_poll_interval_seconds=0.05,
        cancel_grace_seconds=1.0,
    )
    await hook_engine.aconfigure_run(hook_ctx, hook_opts)
    hook_prepared = hook_engine.prepare_tools()
    events2 = [
        ev
        async for ev in hook_engine.execute_calls(
            hook_prepared,
            [
                ToolCall(
                    id="w-2",
                    type="function",
                    function=FunctionCall(name="write_file", arguments={"path": "deck.html"}),
                ),
                ToolCall(
                    id="hook-denied",
                    type="function",
                    function=FunctionCall(
                        name="inspect_images",
                        arguments={"image_paths": ["renders/allowed.png"], "instruction": "check"},
                    ),
                ),
            ],
            ToolStepControl(step=1),
        )
    ]
    res_hook = next(
        ev
        for ev in events2
        if isinstance(ev, ToolCallResult) and ev.tool_call_id == "hook-denied"
    )
    assert res_hook.success is False
    assert "HOOK_DENIED" in (res_hook.error or "")
    assert hashed_paths == []

    # 3) Schema-invalid inspect_images calls (>20 images or missing instruction) must NOT pre-hash files!
    renders = ws / "renders"
    renders.mkdir(exist_ok=True)
    many_paths = []
    for idx in range(25):
        p = renders / f"bulk_{idx:02d}.png"
        p.write_bytes(_png_bytes(40, 40, "blue"))
        many_paths.append(f"renders/bulk_{idx:02d}.png")
    hashed_paths.clear()
    llm_invalid = _ScriptedVisionLLM(
        [
            ToolCall(
                id="w-3",
                type="function",
                function=FunctionCall(name="write_file", arguments={"path": "deck.html"}),
            ),
            ToolCall(
                id="too-many",
                type="function",
                function=FunctionCall(
                    name="inspect_images",
                    arguments={"image_paths": many_paths, "instruction": "scan"},
                ),
            ),
            ToolCall(
                id="no-inst",
                type="function",
                function=FunctionCall(
                    name="inspect_images",
                    arguments={"image_paths": ["renders/bulk_00.png"]},
                ),
            ),
            "Done.",
        ]
    )
    events_invalid = [
        ev
        async for ev in run_agent_loop(
            llm=llm_invalid,
            tools=tools,
            messages=[Message(role="system", content="s"), Message(role="user", content="u")],
            workspace_dir=str(ws),
            max_steps=6,
        )
    ]
    by_id = {ev.tool_call_id: ev for ev in events_invalid if isinstance(ev, ToolCallResult)}
    assert by_id["too-many"].success is False
    assert by_id["no-inst"].success is False
    assert hashed_paths == []

    # 4) Corrupt/missing CUA persisted sidecar raising ValueError in read_persisted_mcp_image
    # is contained as a normal tool failure without aborting the agent turn!
    import box_agent.tools.mcp_result_hooks as mcp_hooks

    def _broken_persisted_reader(file_path):
        if file_path.name == "corrupt_sidecar.png":
            raise ValueError("session image is missing or unreadable")
        return None

    monkeypatch.setattr(mcp_hooks, "read_persisted_mcp_image", _broken_persisted_reader)
    llm_sidecar = _ScriptedVisionLLM(
        [
            ToolCall(
                id="w-4",
                type="function",
                function=FunctionCall(name="write_file", arguments={"path": "deck.html"}),
            ),
            ToolCall(
                id="bad-sidecar",
                type="function",
                function=FunctionCall(
                    name="inspect_images",
                    arguments={
                        "image_paths": ["renders/corrupt_sidecar.png"],
                        "instruction": "inspect",
                    },
                ),
            ),
            "Recovered cleanly.",
        ]
    )
    events_sidecar = [
        ev
        async for ev in run_agent_loop(
            llm=llm_sidecar,
            tools=tools,
            messages=[Message(role="system", content="s"), Message(role="user", content="u")],
            workspace_dir=str(ws),
            max_steps=5,
        )
    ]
    res_sidecar = next(
        ev
        for ev in events_sidecar
        if isinstance(ev, ToolCallResult) and ev.tool_call_id == "bad-sidecar"
    )
    assert res_sidecar.success is False
    assert "IMAGE_INPUT_INVALID" in (res_sidecar.error or "")

    # 5) ImageInspectionTool configured with a nested relative_root_dir resolves relative paths
    # consistently during both admission hashing and completion accounting!
    sub_root = ws / "subproject"
    (sub_root / "renders").mkdir(parents=True, exist_ok=True)
    (sub_root / "renders" / "sub_slide.png").write_bytes(_png_bytes(90, 60, "plum"))
    sub_inspect_tool = ImageInspectionTool(
        _ScriptedVisionLLM([]),
        workspace_dir=str(ws),
        relative_root_dir=str(sub_root),
        allow_full_access=False,
        native_supported=True,
        native_capability_llm=_ScriptedVisionLLM([]),
    )
    sub_tools = {
        "write_file": _StubTool("write_file", _write_exec),
        "inspect_images": sub_inspect_tool,
    }
    llm_sub = _ScriptedVisionLLM(
        [
            ToolCall(
                id="w-sub",
                type="function",
                function=FunctionCall(name="write_file", arguments={"path": "deck.html"}),
            ),
            *[
                ToolCall(
                    id=f"sub-ins-{i}",
                    type="function",
                    function=FunctionCall(
                        name="inspect_images",
                        arguments={
                            "image_paths": ["renders/sub_slide.png"],
                            "instruction": f"pass {i}",
                        },
                    ),
                )
                for i in range(INSPECT_IMAGE_HASH_LIMIT + 1)
            ],
            "Done.",
        ]
    )
    events_sub = [
        ev
        async for ev in run_agent_loop(
            llm=llm_sub,
            tools=sub_tools,
            messages=[Message(role="system", content="s"), Message(role="user", content="u")],
            workspace_dir=str(ws),
            max_steps=8,
        )
    ]
    sub_by_id = {ev.tool_call_id: ev for ev in events_sub if isinstance(ev, ToolCallResult)}
    assert sub_by_id["sub-ins-0"].success is True
    assert sub_by_id["sub-ins-1"].success is True
    assert sub_by_id["sub-ins-2"].success is False
    assert "Unchanged visual inspection limit reached" in (sub_by_id["sub-ins-2"].error or "")

    # 6) Embedded NUL byte in inspect_images path must be contained cleanly as a structured tool
    # error without escaping _start_call preprocessing!
    llm_nul = _ScriptedVisionLLM(
        [
            ToolCall(
                id="nul-1",
                type="function",
                function=FunctionCall(
                    name="inspect_images",
                    arguments={"image_paths": ["renders/bad\x00path.png"], "instruction": "check"},
                ),
            ),
            "Handled NUL cleanly.",
        ]
    )
    events_nul = [
        ev
        async for ev in run_agent_loop(
            llm=llm_nul,
            tools=sub_tools,
            messages=[Message(role="system", content="s"), Message(role="user", content="u")],
            workspace_dir=str(ws),
            max_steps=4,
        )
    ]
    res_nul = next(
        ev for ev in events_nul if isinstance(ev, ToolCallResult) and ev.tool_call_id == "nul-1"
    )
    assert res_nul.success is False
    assert "IMAGE_INPUT_INVALID" in (res_nul.error or "")

    # 7) Native inspect_images occurrences evicted by ImageContext BEFORE delivery (e.g. batch
    # shrinking 4 -> 2 -> 1 under a tight encoded-byte budget) are refunded so the final single
    # image call succeeds and is actually delivered!
    from box_agent.config import ImageContextConfig

    shrink_ws = tmp_path / "shrink_ws"
    (shrink_ws / "renders").mkdir(parents=True)
    for k in range(4):
        (shrink_ws / "renders" / f"big_{k}.png").write_bytes(
            _png_bytes(160 + k * 10, 120, "navy")
        )

    async def _write_shrink_deck(**kwargs):
        out = shrink_ws / "deck.html"
        out.write_text("<h1>deck</h1>", encoding="utf-8")
        return ToolResult(
            success=True,
            content="written",
            raw_output={"path": str(out), "transaction_state": "committed"},
        )

    # Measure one encoded image's base64 size and set max_encoded_bytes to ~1.5x one image
    # (exact miniature of four 6 MiB images under a 10 MiB ImageContext budget!).
    probe_tool = ImageInspectionTool(
        _ScriptedVisionLLM([]),
        workspace_dir=str(shrink_ws),
        allow_full_access=False,
        native_supported=True,
        native_capability_llm=_ScriptedVisionLLM([]),
    )
    probe_res = await probe_tool.execute(
        image_paths=["renders/big_0.png"], instruction="size", strategy="native"
    )
    one_b64_bytes = max(
        len(b.get("data", ""))
        for b in (probe_res.image_content or [])
        if isinstance(b, dict) and b.get("type") == "input_image"
    )
    shrink_llm = _ScriptedVisionLLM(
        [
            ToolCall(
                id="w-sh",
                type="function",
                function=FunctionCall(name="write_file", arguments={"path": "deck.html"}),
            ),
            ToolCall(
                id="b4",
                type="function",
                function=FunctionCall(
                    name="inspect_images",
                    arguments={
                        "image_paths": [f"renders/big_{k}.png" for k in range(4)],
                        "instruction": "batch of 4",
                    },
                ),
            ),
            ToolCall(
                id="b2",
                type="function",
                function=FunctionCall(
                    name="inspect_images",
                    arguments={
                        "image_paths": ["renders/big_0.png", "renders/big_1.png"],
                        "instruction": "batch of 2",
                    },
                ),
            ),
            ToolCall(
                id="b1",
                type="function",
                function=FunctionCall(
                    name="inspect_images",
                    arguments={
                        "image_paths": ["renders/big_0.png"],
                        "instruction": "single image",
                    },
                ),
            ),
            "Inspected big_0 successfully.",
        ]
    )
    from box_agent.agent import Agent

    shrink_agent = Agent(
        llm_client=shrink_llm,
        system_prompt="s",
        tools=[_StubTool("write_file", _write_shrink_deck), probe_tool],
        workspace_dir=str(shrink_ws),
        max_steps=8,
        enable_builtin_tools=False,
        image_context=ImageContextConfig(max_encoded_bytes=int(one_b64_bytes * 1.5)),
    )
    shrink_agent.add_user_message("u")
    shrink_events = [ev async for ev in shrink_agent.run_events()]
    shrink_by_id = {
        ev.tool_call_id: ev for ev in shrink_events if isinstance(ev, ToolCallResult)
    }
    assert shrink_by_id["b4"].success is True
    assert shrink_by_id["b2"].success is True
    assert shrink_by_id["b1"].success is True
    assert any(
        ref.get("toolCallId") == "b1" and ref.get("delivered") is True
        for ref in shrink_agent.image_context.images
    )

    # 8) Equivalent path spellings in one native call (["renders/big_0.png", "renders/./big_0.png"])
    # where the first occurrence is superseded and the second IS delivered must NOT refund the charge!
    import os as _os
    from box_agent.tools.engine.budget import PreparedInspectTargets

    alias_budget = ToolBudgetState(
        tool_call_limits={},
        max_tool_calls=50,
        max_delegated_tool_calls=None,
        search_files_empty_result_limit=3,
    )
    alias_budget.observe_completed_call(
        "write_file",
        {"path": "deck.html"},
        SimpleNamespace(success=True, raw_output={"transaction_state": "committed"}),
        workspace_dir=str(shrink_ws),
    )
    big0_resolved = str((shrink_ws / "renders" / "big_0.png").resolve(strict=False))
    big0_key = _os.path.normcase(big0_resolved)
    big0_sha = hashlib.sha256((shrink_ws / "renders" / "big_0.png").read_bytes()).hexdigest()
    alias_res = await probe_tool.execute(
        image_paths=["renders/big_0.png", "renders/./big_0.png"],
        instruction="alias check",
        strategy="native",
    )
    alias_budget.observe_completed_call(
        "inspect_images",
        {"image_paths": ["renders/big_0.png", "renders/./big_0.png"]},
        alias_res,
        workspace_dir=str(shrink_ws),
        execution_result=alias_res,
        prepared_inspect_targets=PreparedInspectTargets(
            (big0_resolved,), {big0_key: big0_sha}, {}
        ),
        call_id="alias-1",
    )
    fake_ctx = SimpleNamespace(
        images=[
            {
                "toolCallId": "alias-1",
                "imageId": "occ-1",
                "sourceFileSha256": big0_sha,
                "evicted": True,
                "delivered": False,
                "evictionReason": "superseded_by_newer_inspection",
            },
            {
                "toolCallId": "alias-1",
                "imageId": "occ-2",
                "sourceFileSha256": big0_sha,
                "evicted": False,
                "delivered": True,
            },
        ],
        _live_source_paths={"occ-1": big0_key, "occ-2": big0_key},
    )
    alias_budget.reconcile_native_image_deliveries(fake_ctx)
    assert alias_budget.inspect_path_hash_counts[(big0_key, big0_sha)] == 1
    assert alias_budget.inspect_hash_call_counts[big0_sha] == 1
    assert alias_budget.post_deliverable_qa_calls == 1

    # 9) Pre-deliverable image loaded after interactive permission approval (empty prehash input_signatures)
    # still records its disk signature so a later overwrite is NOT permanently exempt!
    approved_budget = ToolBudgetState(
        tool_call_limits={},
        max_tool_calls=50,
        max_delegated_tool_calls=None,
        search_files_empty_result_limit=3,
    )
    approved_img = shrink_ws / "approved_input.png"
    approved_img.write_bytes(_png_bytes(50, 50, "cyan"))
    approved_res = await probe_tool.execute(
        image_paths=["approved_input.png"],
        instruction="read input",
        strategy="native",
    )
    # Simulate prehash having skipped signature before approval (input_signatures={}):
    approved_budget.observe_completed_call(
        "inspect_images",
        {"image_paths": ["approved_input.png"]},
        approved_res,
        workspace_dir=str(shrink_ws),
        execution_result=approved_res,
        prepared_inspect_targets=PreparedInspectTargets((), {}, {}),
        call_id="ap-1",
    )
    exact_ap = str(approved_img.resolve(strict=False))
    assert exact_ap in approved_budget.input_file_signatures
    # Overwrite approved_input.png on disk -> no longer classified as an untouched input image!
    approved_img.write_bytes(_png_bytes(90, 90, "magenta"))
    assert (
        len(
            extract_non_input_inspect_paths(
                {"image_paths": ["approved_input.png"]},
                workspace_dir=str(shrink_ws),
                known_input_paths=approved_budget.known_input_paths,
                input_file_signatures=approved_budget.input_file_signatures,
                run_started_ns=approved_budget.run_started_ns,
            )
        )
        == 1
    )


@pytest.mark.asyncio
async def test_completed_tool_result_is_committed_when_cancelled_right_after_execution_and_screenshot_prefers_inline_bytes(
    tmp_path, monkeypatch
):
    import asyncio
    from box_agent.tools.browser_result_adapter import _persist_browser_screenshot_output
    from box_agent.tools.engine.convergence import extract_browser_screenshot_sha256

    # Part A: Cancelling the run task during _finish_call (right before budget observation)
    # must NOT drop an already-executed tool result before process_tool_result commits it!
    from box_agent.tool_result_storage import ToolResultStorage
    from box_agent.tools.engine.call_contracts import (
        ToolCallRecord,
        ToolExecutionOptions,
        ToolRunContext,
        ToolStepControl,
        ToolStepSummary,
    )
    from box_agent.tools.engine.engine import DefaultToolEngine
    from box_agent.tools.web_search_policy import SearchBatch

    committed_messages: list[Message] = []
    runner_task: asyncio.Task | None = None

    def _validate_followup_then_cancel(res, target, pending):
        assert runner_task is not None
        asyncio.get_running_loop().call_soon(runner_task.cancel)
        return res, None, 0

    stub_mutate = _StubTool(
        "mutate_state",
        lambda **kw: None,
    )
    engine = DefaultToolEngine(tools={"mutate_state": stub_mutate})
    run_ctx = ToolRunContext(
        messages=committed_messages,
        hooks=SimpleNamespace(hooks=[]),
        result_storage=ToolResultStorage(tmp_path),
        is_cancelled=lambda: False,
        record_call=lambda call, step: None,
        flush_calls=lambda: None,
        commit_result=lambda msg, ev, step: committed_messages.append(msg),
        validate_followup=_validate_followup_then_cancel,
        policy_error=lambda name, args: None,
        workspace_dir=str(tmp_path),
    )
    opts = ToolExecutionOptions(
        tool_call_limits={},
        max_tool_calls=50,
        max_delegated_tool_calls=None,
        search_files_empty_result_limit=3,
        web_search_batch_size=5,
        web_search_concurrency=2,
        max_parallel_tools=4,
        batch_timeout_seconds=30.0,
        activity_interval_seconds=5.0,
        event_poll_interval_seconds=0.05,
        cancel_grace_seconds=1.0,
    )
    await engine.aconfigure_run(run_ctx, opts)
    prepared = engine.prepare_tools()
    rec = ToolCallRecord(
        call_id="c-1",
        requested_name="mutate_state",
        name="mutate_state",
        arguments={},
        target=stub_mutate,
        allowed=True,
        user_visible=True,
    )
    rec.invoked = True

    async def _finish_probe():
        async for _ in engine._finish_call(
            rec,
            ToolResult(success=True, content="committed-side-effect"),
            prepared,
            ToolStepControl(step=1),
            ToolStepSummary(),
            SearchBatch(),
            set(),
        ):
            pass

    runner_task = asyncio.create_task(_finish_probe())
    try:
        await runner_task
    except asyncio.CancelledError:
        pass
    assert any(
        m.role == "tool" and m.tool_call_id == "c-1" and "committed-side-effect" in str(m.content)
        for m in committed_messages
    )

    # Part B: When screenshot persistence fails to overwrite an existing readable file,
    # extract_browser_screenshot_sha256 must hash the NEW inline screenshot bytes, NOT the stale file!
    stale_target = tmp_path / "existing_shot.png"
    stale_bytes = _png_bytes(60, 60, "gray")
    stale_target.write_bytes(stale_bytes)

    real_write_bytes = Path.write_bytes

    def _fail_write_bytes(self, data):
        if self == stale_target:
            raise OSError("read-only target")
        return real_write_bytes(self, data)

    monkeypatch.setattr(Path, "write_bytes", _fail_write_bytes)

    budget = ToolBudgetState(
        tool_call_limits={},
        max_tool_calls=100,
        max_delegated_tool_calls=None,
        search_files_empty_result_limit=3,
    )
    budget.observe_completed_call(
        "write_file",
        {"path": "index.html"},
        SimpleNamespace(success=True, raw_output={"transaction_state": "committed"}),
        workspace_dir=str(tmp_path),
    )
    budget.observe_completed_call(
        "managed_browser_navigate",
        {"url": "http://127.0.0.1:8000/index.html"},
        SimpleNamespace(success=True, content="ok", error="", raw_output={}),
        workspace_dir=str(tmp_path),
    )

    for distinct_color in ("red", "green", "blue"):
        inline_bytes = _png_bytes(80, 60, distinct_color)
        raw_res = ToolResult(
            success=True,
            content="captured",
            raw_output={
                "mcp_inline_images": [
                    {
                        "mime_type": "image/png",
                        "data": base64.b64encode(inline_bytes).decode("ascii"),
                    }
                ]
            },
        )
        persisted_res = _persist_browser_screenshot_output(raw_res, stale_target)
        assert persisted_res.success is True
        assert getattr(persisted_res, "_written_file_sha256", None) is None
        extracted = extract_browser_screenshot_sha256(
            persisted_res,
            screenshot_target=stale_target,
            workspace_dir=str(tmp_path),
        )
        assert extracted == hashlib.sha256(inline_bytes).hexdigest()
        budget.observe_completed_call(
            "managed_browser_take_screenshot",
            {},
            persisted_res,
            workspace_dir=str(tmp_path),
            screenshot_target=stale_target,
        )
    assert budget.local_screenshot_stagnated is False
    assert str(stale_target.resolve(strict=False)) not in budget.generated_paths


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


# ── 3. ImageContext stale-snapshot eviction, restore, same-round & deep pin ──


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
        llm, workspace_dir=str(ws), native_supported=True, native_capability_llm=llm
    )

    log1 = SessionLog.create(tmp_path / "sessions", session_id="s-img-restore", cwd=ws)
    try:
        ctx1 = ImageContext(session_log=log1)
        user_msg = Message(role="user", content="check slide")
        res = await tool.execute(
            image_paths=["slide.png"], instruction="Inspect slide", strategy="native"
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
        llm, workspace_dir=str(tmp_path), native_supported=True, native_capability_llm=llm
    )
    ctx = ImageContext()

    # Two inspections in the SAME model_round, using "sub/../render.png" then "render.png".
    res1 = await tool.execute(
        image_paths=["sub/../render.png"], instruction="First", strategy="native"
    )
    msg1 = Message(role="tool", tool_call_id="i-1", name="inspect_images", content=res1.content)
    refs1 = ctx.register(msg1, res1.image_content, source="image_inspect")

    render_path.write_bytes(_png_bytes(120, 90, "purple"))
    res2 = await tool.execute(
        image_paths=["render.png"], instruction="Second", strategy="native"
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
async def test_deep_session_keeps_pinned_upload_across_user_supplement_and_unpins_on_plain_next_turn(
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
            enable_plan=False,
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
    # Even when options are prebuilt before toggling execution_profile, run_events syncs it.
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

    # Turn 2: plain user message with input_facts=None must unpin Turn 1's image!
    agent.messages.append(Message(role="user", content="Now summarize in plain text"))
    _ = [
        ev
        async for ev in session.run_events(
            options=session.build_run_options(logger=None)
        )
    ]
    first_ref = next(r for r in agent.image_context.images if r["imageId"] == turn1_img_id)
    assert first_ref["evicted"] is True
    assert first_ref["evictionReason"] == "round_limit"


def test_deep_upload_pinning_ignores_prior_turn_compaction_and_unpins_on_active_turn_compaction():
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
    # Turn 2 uploads a new small image -> stays pinned across 5 rounds (> keep_rounds=3),
    # including across non-compaction runtime appends (e.g. tool_descriptions), and only
    # unpins once active-turn compaction appends a compaction_notice!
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
            # Post-compaction non-compaction runtime updates must NOT break pinning.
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

    # Active-turn fallback compaction appends a new compaction_notice after turn2_user -> unpins!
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
    assert _extract_image_blocks(proj_after_compact.messages) == []
    assert any(
        ev["imageId"] == turn2_img_id and ev["reason"] == "round_limit"
        for ev in proj_after_compact.manifest["evicted"]
    )

    # Case B: Mid-turn summary compaction rewrites messages[1] (summary_head before turn_start)
    # without appending any message after turn_start -> also detected and unpinned!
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
    assert _extract_image_blocks(proj_b_compacted.messages) == []
    assert any(
        ev["imageId"] == img_b and ev["reason"] == "round_limit"
        for ev in proj_b_compacted.manifest["evicted"]
    )


# ── 4. write_file chunk threshold, multi-file completion gate & explicit cancel ──


def test_write_file_chunk_guidance_uses_24000_while_preserving_5500_for_staged_recovery():
    assert RECOMMENDED_WRITE_FILE_CHUNK_CHARS == 24_000
    assert RECOMMENDED_GENERATED_BODY_CHARS == 5_500
    sandbox_prompt = build_sandbox_info_prompt(
        {"execute_code", "write_file", "read_file", "bash"}
    )
    assert "24,000" in sandbox_prompt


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
