import importlib.util
import json
from pathlib import Path

import pytest


SCRIPTS = Path(__file__).resolve().parents[1] / "box_agent/skills/presentation-design/skills/sn-ppt-dsl/scripts"
IDENTITY = {
    "schema_version": "box-agent-session-trace/v1",
    "session_id": "host-session", "acp_session_id": "acp-session", "turn_id": "active-turn",
}
REVIEW_ID = "current-review"
PASS = {"review_id": REVIEW_ID, "decision": "pass", "findings": []}
FIX = {"review_id": REVIEW_ID, "decision": "fix", "findings": [
    {"page": 2, "problem": "阈值符号写反", "source": "材料第二条", "correction": "保留原符号"},
]}


def append(trace, *events):
    with trace.open("a", encoding="utf-8") as stream:
        for event in events:
            stream.write(json.dumps(event, ensure_ascii=False) + "\n")


def request(deck, *, call="review-call", task=REVIEW_ID):
    return {
        **IDENTITY, "event": "tool.request", "tool_call_id": call,
        "data": {"tool_name": "sub_agent", "allowed_to_execute": True, "arguments": {
            "task": f"审核内容 {task}", "required_tools": ["read_file"],
            "files": [str(deck / "qa" / "semantic-review-bundle.json")],
        }},
    }


def response(report=PASS, *, call="review-call", fenced=False):
    content = json.dumps(report, ensure_ascii=False)
    if fenced:
        content = "```json\n" + content + "\n```"
    return {
        **IDENTITY, "event": "tool.response", "tool_call_id": call,
        "data": {"tool_name": "sub_agent", "success": True, "content": content},
    }


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    spec = importlib.util.spec_from_file_location("semantic_review_under_test", SCRIPTS / "semantic_review.py")
    review = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(review)
    workspace = tmp_path / "workspace"
    deck = workspace / "deck"
    (deck / "qa").mkdir(parents=True)
    (deck / "task_pack.json").write_text(
        json.dumps({"task_contract": {"authoring_mode": "semantic-pages-v1"}}), encoding="utf-8",
    )
    (deck / "qa" / "semantic-review-bundle.json").write_text("{}", encoding="utf-8")
    trace_dir = tmp_path / "host"
    trace_dir.mkdir()
    trace = trace_dir / "session.jsonl"
    monkeypatch.setenv("BOX_AGENT_SESSION_TRACE_DIR", str(trace_dir))
    monkeypatch.setenv("BOX_AGENT_SESSION_TRACE_FILE", str(trace))
    monkeypatch.setenv("BOX_AGENT_VISUAL_REVIEW_MODE", "automatic")
    append(
        trace,
        {**IDENTITY, "event": "session.start", "data": {"workspace": str(workspace)}},
        {**IDENTITY, "event": "turn.input", "data": {
            "task_id": "ppt-task", "prompt": [{"type": "text", "text": "制作报告"}],
        }},
    )
    return review, deck, trace


def test_latest_receipt_uses_completion_order_and_retains_fix_report(host):
    review, deck, trace = host
    append(trace, request(deck, call="first"), request(deck, call="second"),
           response(PASS, call="second"), response(FIX, call="first", fenced=True))

    assert review.latest_host_report(deck, REVIEW_ID) == FIX
    assert review.require_host_report(deck, FIX) == "host_sub_agent_trace"
    with pytest.raises(ValueError, match="completed read-only"):
        review.require_host_report(deck, PASS)

    append(trace, request(deck, call="retry"), response(PASS, call="retry"))
    assert review.latest_host_report(deck, REVIEW_ID) == PASS
    assert review.require_host_report(deck, PASS) == "host_sub_agent_trace"
    assert not (deck / "qa" / "semantic-review.json").exists()


def test_a4_pass_receipt_can_include_review_explanation(host):
    review, deck, trace = host
    res = response()
    res["data"]["content"] = json.dumps(PASS, separators=(",", ":")) + (
        "\n\n复核说明（不改稿）：逐页将可见文字、表格行、讲稿与 forecast.csv、context.md 核对。"
        "\n\n- 数字与符号：旧版合计 811、新版合计 814、净 +3。"
        "\n- 预警按 |变化|≥10 判定，最大未触发格为 6 月青榆 +9（<10），高亮行与\"是/否\"标注正确。"
        "\n- 日期与责任：2026-03-16，采购与产线计划共同核对库存、替代料和订单变化。"
        "\n\n未发现会改变理解的事实或逻辑问题，判定 pass，findings 为空。"
    )
    append(trace, request(deck), res)

    assert review.latest_host_report(deck, REVIEW_ID) == PASS
    assert review.require_host_report(deck, PASS) == "host_sub_agent_trace"


@pytest.mark.parametrize("fence", ["```", "````"])
def test_receipt_accepts_a_fenced_fix_report_between_explanations(host, fence):
    review, deck, trace = host
    finding = {**FIX["findings"][0], "source": '材料原句含有符号 {、] 和 "等号"'}
    expected = {**FIX, "findings": [finding]}
    res = response(expected, fenced=True)
    res["data"]["content"] = (
        "已校对[原表](forecast.csv)。\n\n"
        + res["data"]["content"].replace("```", fence)
        + "\n\n说明：仅修改阈值符号。"
    )
    append(trace, request(deck), res)

    assert review.latest_host_report(deck, REVIEW_ID) == expected


def test_only_a_top_level_report_with_the_expected_id_is_used(host):
    review, deck, trace = host
    res = response()
    res["data"]["content"] = "\n".join([
        "另一个批次的参考结果",
        json.dumps({**FIX, "review_id": "other-review"}),
        json.dumps({"example": [FIX]}),
        json.dumps(PASS),
    ])
    append(trace, request(deck), res)

    assert review.latest_host_report(deck, REVIEW_ID) == PASS


@pytest.mark.parametrize("fault", [
    "old_request_turn", "old_response_turn", "other_session", "other_acp_session",
    "request_tool", "response_tool", "remote_tool", "unapproved", "extra_tool", "wrong_bundle",
    "extra_file", "request_review_id", "response_review_id", "failed_response", "unpaired_call",
    "missing_call", "json_in_model_content_only",
])
def test_receipt_requires_a_matching_successful_native_read_only_call(host, fault):
    review, deck, trace = host
    req = request(deck)
    res = response()
    args = req["data"]["arguments"]
    if fault == "old_request_turn":
        req["turn_id"] = "previous-turn"
    elif fault == "old_response_turn":
        res["turn_id"] = "previous-turn"
    elif fault == "other_session":
        res["session_id"] = "other-session"
    elif fault == "other_acp_session":
        res["acp_session_id"] = "other-acp-session"
    elif fault == "request_tool":
        req["data"]["tool_name"] = "bash"
    elif fault == "response_tool":
        res["data"]["tool_name"] = "bash"
    elif fault == "remote_tool":
        res["data"]["server_name"] = "mcp-server"
    elif fault == "unapproved":
        req["data"]["allowed_to_execute"] = False
    elif fault == "extra_tool":
        args["required_tools"].append("write_file")
    elif fault == "wrong_bundle":
        args["files"] = [str(deck / "content.json")]
    elif fault == "extra_file":
        args["files"].append(str(deck / "content.json"))
    elif fault == "request_review_id":
        args["task"] = "另一个审稿任务"
    elif fault == "response_review_id":
        res = response({**PASS, "review_id": "other-review"})
    elif fault == "failed_response":
        res["data"]["success"] = False
    elif fault == "unpaired_call":
        res["tool_call_id"] = "different-call"
    elif fault == "missing_call":
        del req["tool_call_id"], res["tool_call_id"]
    elif fault == "json_in_model_content_only":
        res["data"]["model_content"] = res["data"].pop("content")
    append(trace, req, res)

    with pytest.raises(ValueError, match="completed read-only"):
        review.latest_host_report(deck, REVIEW_ID)


@pytest.mark.parametrize("content", [
    "",
    "完成，建议通过",
    '{"review_id":"current-review","decision":"pass"}',
    '{"review_id":"current-review","decision":"pass","findings":[{}]}',
    '{"review_id":"current-review","decision":"fix","findings":[]}',
    '{"review_id":"current-review","decision":"fix","findings":[{"page":1,"problem":"缺来源"}]}',
    '{"review_id":"current-review","decision":"fix","findings":[{"page":true,"problem":"A","source":"B","correction":"C"}]}',
    '{"review_id":"current-review","decision":"pass","decision":"pass","findings":[]}',
    '{"review_id":"current-review","decision":"pass","findings":[],"score":NaN}',
    '{"review_id":"current-review","decision":"pass","findings":[]',
    json.dumps({"unrelated": PASS}),
    json.dumps([PASS]),
    '{"unclosed": ' + json.dumps(PASS),
    json.dumps(PASS) + "\n" + json.dumps(FIX),
    json.dumps(PASS) + "\n\n说明\n```json\n" + json.dumps(PASS) + "\n```",
    json.dumps(PASS) + '\n{"review_id":"current-review","decision":"fix","findings":[]}',
    json.dumps(PASS) + '\n{"review_id":"current-review","decision":"pass","decision":"fix","findings":[]}',
    "```json\n" + json.dumps(PASS),
    "````json\n" + json.dumps(PASS) + "\n```",
    json.dumps(PASS) + "\n```json\n",
    "```python\n" + json.dumps(PASS) + "\n```",
    "<tool_call>" + json.dumps(PASS) + "</tool_call>",
    json.dumps(PASS) + "\n<tool_call",
    json.dumps(PASS) + "\n<tool_call>\n<function=read_file>",
])
def test_response_must_contain_one_complete_and_consistent_report(host, content):
    review, deck, trace = host
    res = response()
    res["data"]["content"] = content
    append(trace, request(deck), res)

    with pytest.raises(ValueError, match="completed read-only"):
        review.latest_host_report(deck, REVIEW_ID)


def test_incomplete_trace_tail_and_closed_turn_cannot_authorize_review(host):
    review, deck, trace = host
    append(trace, request(deck))
    with trace.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(response()))

    with pytest.raises(ValueError, match="completed read-only"):
        review.latest_host_report(deck, REVIEW_ID)

    with trace.open("a", encoding="utf-8") as stream:
        stream.write("\n")
    assert review.latest_host_report(deck, REVIEW_ID) == PASS
    append(trace, {**IDENTITY, "event": "turn.end"})

    with pytest.raises(ValueError):
        review.latest_host_report(deck, REVIEW_ID)


def test_saved_manual_report_keeps_manual_compatibility(host, monkeypatch):
    review, deck, trace = host
    # When BOX_AGENT_VISUAL_REVIEW_MODE is unset, an active host session trace STILL enforces receipt verification
    monkeypatch.delenv("BOX_AGENT_VISUAL_REVIEW_MODE")
    with pytest.raises(ValueError, match="completed read-only"):
        review.require_host_report(deck, PASS)
    append(trace, request(deck), response(PASS))
    assert review.require_host_report(deck, PASS) == "host_sub_agent_trace"

    # Manual fallback is allowed when BOX_AGENT_SESSION_TRACE_FILE is unset (even if BOX_AGENT_SESSION_TRACE_DIR is set for CLI diagnostics)
    monkeypatch.delenv("BOX_AGENT_SESSION_TRACE_FILE")
    assert review.require_host_report(deck, PASS) == "manual"
    monkeypatch.delenv("BOX_AGENT_SESSION_TRACE_DIR")
    assert review.require_host_report(deck, PASS) == "manual"

    # Resumed ACP session appending a second session.start for the same session_id + acp_session_id + workspace succeeds cleanly
    monkeypatch.setenv("BOX_AGENT_SESSION_TRACE_DIR", str(trace.parent))
    monkeypatch.setenv("BOX_AGENT_SESSION_TRACE_FILE", str(trace))
    append(
        trace,
        {**IDENTITY, "event": "turn.end"},
        {**IDENTITY, "event": "session.start", "data": {"workspace": str(deck.parent)}},
        {**IDENTITY, "turn_id": "resumed-turn-2", "event": "turn.input", "data": {
            "task_id": "ppt-task-2", "prompt": [{"type": "text", "text": "继续修订报告"}],
        }},
        {**request(deck, call="resumed-call"), "turn_id": "resumed-turn-2"},
        {**response(PASS, call="resumed-call"), "turn_id": "resumed-turn-2"},
    )
    assert review.latest_host_report(deck, REVIEW_ID) == PASS
    assert review.require_host_report(deck, PASS) == "host_sub_agent_trace"


@pytest.mark.asyncio
async def test_bash_tool_injects_active_acp_trace_and_blocks_forged_semantic_review(tmp_path, monkeypatch):
    import sys
    from box_agent.session_trace import SessionTraceWriter, reset_session_trace_writer, set_session_trace_writer
    from box_agent.tools.bash_tool import BashTool

    monkeypatch.delenv("BOX_AGENT_VISUAL_REVIEW_MODE", raising=False)
    monkeypatch.delenv("BOX_AGENT_SESSION_TRACE_DIR", raising=False)
    monkeypatch.delenv("BOX_AGENT_SESSION_TRACE_FILE", raising=False)
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path / "home"))

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "facts.md").write_text("首轮覆盖 12 个站点，良率 96.4%。\n", encoding="utf-8")

    writer = SessionTraceWriter(session_id="prod-office-1", acp_session_id="acp-live-1", enabled=True)
    writer.write("session.start", data={"workspace": str(workspace)})
    writer.write(
        "turn.input",
        turn_id="turn-live-1",
        data={"task_id": "task-live-1", "prompt": [{"type": "text", "text": "制作两页试行汇报"}]},
    )

    bash = BashTool(workspace_dir=str(workspace))
    py_exe = sys.executable
    wf_script = SCRIPTS / "workflow.py"

    req_spec = workspace / "req.json"
    req_spec.write_text(
        json.dumps(
            {
                "workspace": str(workspace),
                "topic": "live_acp",
                "pages": 2,
                "query": "制作两页试行汇报",
                "audience": "评审组",
                "depth": "draft",
                "sources": ["facts.md"],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    def _py_cmd(*args: str) -> str:
        if bash.is_windows and bash._bundled_win_bash is None:
            quoted = " ".join("'" + str(a).replace("'", "''") + "'" for a in args)
            return f"& '{py_exe}' {quoted}"
        import shlex
        return shlex.join([py_exe, *[str(a) for a in args]])

    token = set_session_trace_writer(writer, turn_id="turn-live-1")
    try:
        prep_res = await bash.execute(command=_py_cmd(str(wf_script), "prepare", "--spec", str(req_spec)))
        assert prep_res.success, prep_res.error or prep_res.content
        deck = Path(json.loads(prep_res.content)["deck_dir"])

        (deck / "outline.md").write_text(
            "# 试行汇报\n\n## 整体思路\n核对站点良率。\n\n## 第 1 页：站点覆盖总览\n说明 12 个站点。\n\n## 第 2 页：复核安排\n说明 96.4% 良率。\n",
            encoding="utf-8",
        )
        (deck / "visual-plan.json").write_text(
            json.dumps(
                {
                    "style_id": "wine-editorial",
                    "page_visuals": [{"page": 1, "recipe": "statement"}, {"page": 2, "recipe": "statement"}],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        commit_res = await bash.execute(command=_py_cmd(str(wf_script), "commit-plan", str(deck), "--approve-current"))
        assert commit_res.success, commit_res.error or commit_res.content

        skel = json.loads((deck / "content-skeleton.json").read_text(encoding="utf-8"))
        for page in skel["pages"]:
            page["subtitle"] = "首轮覆盖 12 个站点，良率 96.4%。"
            page["notes"] = ["保留材料给出的 12 个站点与 96.4% 良率。"]
        (deck / "content.json").write_text(json.dumps(skel, ensure_ascii=False), encoding="utf-8")

        ri_res = await bash.execute(command=_py_cmd(str(wf_script), "review-input", str(deck)))
        assert ri_res.success, ri_res.error or ri_res.content
        ri_payload = json.loads(ri_res.content)
        rid = ri_payload["review_id"]

        # Hand-written qa/semantic-review.json MUST be rejected because active ACP trace has no sub_agent receipt!
        (deck / "qa" / "semantic-review.json").write_text(
            json.dumps({"review_id": rid, "decision": "pass", "findings": []}),
            encoding="utf-8",
        )
        check_code = (
            f"import sys; sys.path.insert(0, {str(SCRIPTS)!r}); "
            f"import workflow, pathlib; workflow.require_semantic_review(pathlib.Path({str(deck)!r}))"
        )
        forged_res = await bash.execute(command=_py_cmd("-c", check_code))
        assert not forged_res.success
        assert "completed read-only" in (forged_res.content + (forged_res.error or ""))
        (deck / "qa" / "semantic-review.json").unlink()

        # Once the host records the completed read-only sub_agent pass receipt, require_semantic_review auto-saves it!
        sub_call = ri_payload["sub_agent_call"]
        writer.write(
            "tool.request",
            turn_id="turn-live-1",
            tool_call_id="call-rev-1",
            data={
                "tool_name": "sub_agent",
                "server_name": None,
                "allowed_to_execute": True,
                "arguments": {
                    "task": sub_call["task"],
                    "required_tools": sub_call["required_tools"],
                    "files": sub_call["files"],
                },
            },
        )
        writer.write(
            "tool.response",
            turn_id="turn-live-1",
            tool_call_id="call-rev-1",
            data={
                "tool_name": "sub_agent",
                "server_name": None,
                "success": True,
                "content": json.dumps({"review_id": rid, "decision": "pass", "findings": []}),
            },
        )
        real_res = await bash.execute(command=_py_cmd("-c", check_code))
        assert real_res.success, real_res.error or real_res.content
        saved_report = json.loads((deck / "qa" / "semantic-review.json").read_text(encoding="utf-8"))
        assert saved_report == {"review_id": rid, "decision": "pass", "findings": []}
    finally:
        reset_session_trace_writer(token)
