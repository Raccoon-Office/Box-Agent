"""Cloud handoff uses the normal prompt, stream and durable history."""

import asyncio
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest
from acp import PromptRequest, text_block

from box_agent.acp import BoxACPAgent
from box_agent.cloud_handoff import cloud_handoff_instruction, cloud_handoff_template, validate_cloud_handoff
from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.schema import FunctionCall, StreamEvent, ToolCall
from tests.test_acp import DoneLLM, DummyConn
from tests.acp_helpers import acp_params
from tests.test_core import CountingEchoTool
from tests.test_validate_table_tool import FIELDS, setup_gate


class HandoffLLM(DoneLLM):
    def __init__(self, output):
        super().__init__()
        self.output = output

    async def generate_stream(self, messages, tools=None, **kwargs):
        self.last_messages = messages
        yield StreamEvent(type="text", delta=self.output)
        yield StreamEvent(type="finish", finish_reason="stop")


@pytest.fixture
async def handoff_session(tmp_path):
    config = Config(
        llm=LLMConfig(api_key="test-key"),
        agent=AgentConfig(
            max_steps=2, workspace_dir=str(tmp_path), enable_memory=False,
            enable_memory_extraction=False, goal_autopilot_enabled=False,
        ),
        tools=ToolsConfig(
            enable_file_tools=False, enable_bash=False, enable_mcp=False,
            enable_sub_agent=False, enable_skills=False,
        ),
    )
    llm = HandoffLLM('{"instruction":"Continue the analysis","dependency_paths":[]}')
    adapter = BoxACPAgent(DummyConn(), config, llm, [], "system")
    session_id = (await adapter.new_session(**acp_params(SimpleNamespace(
        cwd=str(tmp_path), field_meta={"session_id": "handoff-test"},
    )))).session_id
    try:
        yield adapter, session_id, llm
    finally:
        await adapter.aclose()


async def send(adapter, session_id, marker=True, text="Switch to cloud"):
    return await adapter.prompt(**acp_params(PromptRequest(
        sessionId=session_id, prompt=[text_block(text)],
        field_meta={"cloudHandoff": marker},
    )))


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["ui_language", "uiLanguage"])
@pytest.mark.parametrize("language", ["zh", "ZH", "zh-TW", "en", "ja", "fr", ""])
async def test_handoff_persists_instruction_in_chinese_or_english(
    handoff_session, key, language,
):
    adapter, session_id, llm = handoff_session
    response = await adapter.prompt(**acp_params(PromptRequest(
        sessionId=session_id, prompt=[],
        field_meta={"cloudHandoff": True, key: language},
    )))
    assert response.field_meta["cloudHandoff"] is True
    user_text = next(
        m.content for m in reversed(adapter._sessions[session_id].agent.messages)
        if m.role == "user" and m.input_facts
    )
    if language.lower() in {"zh", "zh-tw"}:
        assert "已完成" in user_text and "不调用工具" in user_text
        assert "询问用户的下一步指令" in user_text and "可以给出建议" in user_text
        assert "部分完成" in user_text and "只做剩余工作" in user_text
        assert "等待用户" in user_text and "Complete." not in user_text
    else:
        assert "Complete." in user_text and "Do not call tools" in user_text
        assert "ask the user what to do next" in user_text and "may suggest next steps" in user_text
        assert "Partially complete." in user_text and "only the remaining work" in user_text
        assert "Waiting for the user." in user_text and "已完成" not in user_text
    assert '"dependency_paths":["..."],"instruction":"..."' in user_text
    assert "{{" not in user_text and "## en" not in user_text and "## zh" not in user_text
    assert repr(str(adapter._sessions[session_id].agent.workspace_dir)) in user_text
    projected = [m.content for m in llm.last_messages if m.role == "user"]
    assert sum(str(content).count(user_text) for content in projected) == 1
    assert not any("Deliverable language:" in str(content) for content in projected)


@pytest.mark.asyncio
@pytest.mark.parametrize("button", ["", "Prepare an independent cloud task"])
async def test_handoff_keeps_scheduled_outputs_without_sending_the_button_request(handoff_session, button):
    adapter, session_id, llm = handoff_session
    outputs = json.dumps({"task_output_files": ["report.xlsx"], "paths_relative_to": "current_workspace"})
    blocks = [text_block(button)] if button else []
    response = await adapter.prompt(
        session_id=session_id, prompt=[*blocks, text_block(outputs)], cloudHandoff=True,
        inputContext={"schemaVersion": 1, "userRequest": button},
    )
    assert response.field_meta["cloudHandoff"] is True
    contents = [str(m.content) for m in llm.last_messages if m.role == "user"]
    assert sum(content.count(outputs) for content in contents) == 1
    assert not any("Prepare an independent cloud task" in content for content in contents)


@pytest.mark.asyncio
async def test_handoff_persists_expanded_request_and_answer_and_local_chat_continues(handoff_session):
    adapter, session_id, llm = handoff_session
    llm.output = '{"dependency_paths":[],"instruction":"Continue the analysis"}'
    response = await send(adapter, session_id)
    assert response.field_meta["cloudHandoff"] is True
    assert response.field_meta["ok"] is True
    state = adapter._sessions[session_id]
    messages = state.agent.messages
    expected_instruction = cloud_handoff_instruction(cloud_handoff_template("en"), state.agent.workspace_dir)
    assert any(m.role == "user" and m.content == expected_instruction for m in messages)
    assert not any("Switch to cloud" in str(m.content) for m in llm.last_messages)
    assert any(m.role == "assistant" and m.content == llm.output for m in messages)
    # Restore from the actual Session Log, not the adapter's in-memory messages.
    expected = [(m.role, m.content) for m in messages]
    await adapter.load_session(
        cwd=str(state.agent.workspace_dir), session_id=session_id, mcp_servers=[],
    )
    restored = adapter._sessions[session_id].agent.messages
    assert [(m.role, m.content) for m in restored] == expected
    llm.output = "Continue locally"
    response = await send(adapter, session_id, marker=False, text="Follow up locally")
    assert "cloudHandoff" not in response.field_meta
    assert response.field_meta["ok"] is True
    assert expected_instruction not in [
        m.content for m in adapter._sessions[session_id].agent.messages if m.role == "user"
    ][-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [
    {"text": "Next question"},
    {"prompt": [{"type": "text", "text": "Next question"}]},
])
async def test_handoff_leaves_new_supplements_for_next_local_turn(handoff_session, monkeypatch, payload):
    adapter, session_id, llm = handoff_session
    request = {"sessionId": session_id, "injectionId": "next", **payload}
    receipts = []

    async def stream(messages, tools=None, **kwargs):
        if len(receipts) < 2:
            receipts.append(await adapter.ext_method("inject", request))
        yield StreamEvent(type="text", delta=llm.output)
        yield StreamEvent(type="finish", finish_reason="stop")

    monkeypatch.setattr(llm, "generate_stream", stream)
    handoff = await send(adapter, session_id)
    assert handoff.field_meta["cloudHandoff"] is True
    assert receipts == [{"error": "no_active_turn", "injectionId": "next"}]
    state = adapter._sessions[session_id]
    assert state.inject_queue.empty()
    assert not any("Next question" in str(m.content) for m in state.agent.messages)

    llm.output = "Local answer."
    local = await send(adapter, session_id, marker=False)
    assert receipts[-1] == {"ok": True, "injectionId": "next", "status": "pending"}
    assert len(local.field_meta["messageDisplay"]["finalMessageIds"]) == 2
    assert sum(m.content == "Next question" for m in state.agent.messages) == 1


@pytest.mark.asyncio
async def test_handoff_receipt_only_selects_validated_json_even_with_internal_input(handoff_session, monkeypatch):
    adapter, session_id, llm = handoff_session
    outputs = ['{"instruction":"First","dependency_paths":[]}', llm.output]

    async def stream(messages, tools=None, **kwargs):
        if len(outputs) == 2:
            # Exercise the receipt independently of the ACP input guard.
            adapter._sessions[session_id].inject_queue.submit("Regenerate")
        yield StreamEvent(type="text", delta=outputs.pop(0))
        yield StreamEvent(type="finish", finish_reason="stop")

    monkeypatch.setattr(llm, "generate_stream", stream)
    response = await send(adapter, session_id)
    assert response.field_meta["cloudHandoff"] is True and not outputs
    ids = response.field_meta["messageDisplay"]["finalMessageIds"]
    assert len(ids) == 1
    body = "".join(
        update.content.text for n in adapter._conn.updates
        if (update := n.update).session_update == "agent_message_chunk"
        and ((update.field_meta or {}).get("messageDisplay") or {}).get("messageId") in ids
    )
    assert body == llm.output
    validate_cloud_handoff(body)


@pytest.mark.asyncio
@pytest.mark.parametrize("marker", [False, "true", 1, None])
async def test_only_boolean_true_expands_handoff(handoff_session, marker):
    adapter, session_id, _ = handoff_session
    response = await send(adapter, session_id, marker)
    assert "cloudHandoff" not in response.field_meta
    assert any(m.content == "Switch to cloud"
               for m in adapter._sessions[session_id].agent.messages if m.role == "user")


@pytest.mark.asyncio
async def test_handoff_preserves_ordered_attachments_and_projects_instruction(
    handoff_session, tmp_path,
):
    adapter, session_id, llm = handoff_session
    path = tmp_path / "reference.txt"
    path.write_text("known dependency", encoding="utf-8")
    blocks = [
        {"type": "text", "text": "Use this reference"},
        {"type": "resource_link", "uri": path.as_uri(), "name": path.name},
        {"type": "text", "text": "Keep the existing constraints"},
    ]
    response = await adapter.prompt(
        session_id=session_id, prompt=blocks, cloudHandoff=True, turnId="handoff-turn",
    )
    assert response.field_meta["cloudHandoff"] is True
    state = adapter._sessions[session_id]
    saved = next(message for _, message, _ in state.agent.session_log.history_messages()
                 if message.role == "user" and message.input_facts)
    assert saved.input_facts["blocks"][1:] == blocks
    instruction = cloud_handoff_instruction(cloud_handoff_template("en"), state.agent.workspace_dir)
    assert saved.input_facts["blocks"][0]["text"] == instruction
    assert saved.input_facts["id"] == "handoff-turn"
    assert any(
        message.role == "user" and isinstance(message.content, list)
        and {"type": "text", "text": instruction} in message.content
        for message in llm.last_messages
    )
    # The action is part of the accepted input identity, not only transient metadata.
    with pytest.raises(ValueError, match="TURN_IDEMPOTENCY_CONFLICT"):
        await adapter.prompt(session_id=session_id, prompt=blocks, turnId="handoff-turn")


@pytest.mark.asyncio
@pytest.mark.parametrize("output", ["done", "```json\n{}\n```", '{"instruction":"x","dependency_paths":["missing.txt"]}'])
async def test_invalid_handoff_is_not_acknowledged(handoff_session, output):
    adapter, session_id, llm = handoff_session
    llm.output = output
    response = await send(adapter, session_id)
    assert response.field_meta["cloudHandoff"] is False
    assert response.field_meta["ok"] is False
    assert response.field_meta["errorCode"] == "invalid_cloud_handoff"
    assert response.field_meta["messageDisplay"]["finalMessageIds"] == []
    state = adapter._sessions[session_id]
    record_path = (
        state.agent.workspace_dir / ".box-agent/task-registry/tasks"
        / f"{state.current_task_id}.json"
    )
    assert json.loads(record_path.read_text(encoding="utf-8"))["execution_status"] == "error"
    assert response.field_meta["lastStopReason"] == "error"


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["error", "cancelled", "interrupted", "max_tokens", "max_steps", "waiting_for_user"])
async def test_non_success_stop_never_acknowledges_handoff(handoff_session, monkeypatch, reason):
    adapter, session_id, _ = handoff_session
    async def stopped(*args, **kwargs):
        return reason
    monkeypatch.setattr(adapter, "_run_turn", stopped)
    response = await send(adapter, session_id)
    assert response.field_meta["cloudHandoff"] is False


@pytest.mark.asyncio
async def test_exception_never_returns_handoff_success_and_prompt_can_resume(handoff_session, monkeypatch):
    adapter, session_id, _ = handoff_session
    original = adapter._run_turn
    async def fail(*args, **kwargs):
        raise RuntimeError("test failure")
    monkeypatch.setattr(adapter, "_run_turn", fail)
    with pytest.raises(RuntimeError, match="test failure"):
        await send(adapter, session_id)
    monkeypatch.setattr(adapter, "_run_turn", original)
    assert (await send(adapter, session_id)).field_meta["cloudHandoff"] is True


@pytest.mark.asyncio
async def test_cancelled_request_has_no_success_response_and_can_resume(handoff_session, monkeypatch):
    adapter, session_id, _ = handoff_session
    started = asyncio.Event()
    original = adapter._run_turn
    async def blocked(*args, **kwargs):
        started.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(adapter, "_run_turn", blocked)
    task = asyncio.create_task(send(adapter, session_id))
    await asyncio.wait_for(started.wait(), 10)
    adapter._sessions[session_id].cancelled = True
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    monkeypatch.setattr(adapter, "_run_turn", original)
    assert (await send(adapter, session_id)).field_meta["cloudHandoff"] is True


@pytest.mark.asyncio
async def test_cancel_notification_during_model_stream_never_acknowledges(handoff_session, monkeypatch):
    adapter, session_id, llm = handoff_session
    started = asyncio.Event()
    original = llm.generate_stream
    async def blocked(*args, **kwargs):
        started.set()
        yield StreamEvent(type="text", delta=llm.output)
        await asyncio.Event().wait()
    monkeypatch.setattr(llm, "generate_stream", blocked)
    task = asyncio.create_task(send(adapter, session_id))
    await asyncio.wait_for(started.wait(), 10)
    await adapter.cancel(**acp_params(SimpleNamespace(sessionId=session_id)))
    response = await asyncio.wait_for(task, 10)
    assert response.stop_reason == "cancelled"
    assert response.field_meta["cloudHandoff"] is False
    monkeypatch.setattr(llm, "generate_stream", original)
    assert (await send(adapter, session_id)).field_meta["cloudHandoff"] is True


@pytest.mark.asyncio
async def test_handoff_preserves_pending_plan_on_resume(handoff_session, tmp_path):
    adapter, session_id, _ = handoff_session
    await send(adapter, session_id, marker=False, text="Please plan first.")
    pending = adapter._sessions[session_id].pending_plan_approval
    assert pending
    assert (await send(adapter, session_id)).field_meta["cloudHandoff"] is True
    await adapter.resume_session(str(tmp_path), session_id)
    assert adapter._sessions[session_id].pending_plan_approval == pending


@pytest.mark.asyncio
async def test_handoff_preserves_pending_plan_without_requiring_approval(
    handoff_session, monkeypatch,
):
    adapter, session_id, _ = handoff_session
    state = adapter._sessions[session_id]
    pending = {
        "required": True, "state": "pending", "request_id": "existing-request",
        "plan_id": "existing-plan", "title": "Original task",
    }
    state.pending_plan_approval = pending.copy()
    state.force_plan_start = True
    response = await adapter.prompt(**acp_params(PromptRequest(
        sessionId=session_id, prompt=[text_block("Switch to cloud")],
        field_meta={"cloudHandoff": True, "autoApprovePlan": True},
    )))
    assert response.field_meta["cloudHandoff"] is True
    assert response.field_meta["messageDisplay"]["finalMessageIds"]
    assert state.pending_plan_approval == pending
    assert state.force_plan_start is True
    assert not any("Call `plan_write`" in m.content for m in state.agent.messages)

    async def next_local_turn(*args, **kwargs):
        assert kwargs["require_plan_approval"] is False
        assert state.pending_plan_approval is None
        return "end_turn"
    monkeypatch.setattr(adapter, "_run_turn", next_local_turn)
    response = await send(adapter, session_id, marker=False, text="Summarize this paragraph")
    assert response.field_meta["runStatus"] == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("pending_plan", [False, True])
@pytest.mark.parametrize("parallel", [False, True])
async def test_handoff_blocks_tools_without_changing_next_local_turn(
    tmp_path, pending_plan, parallel,
):
    class CallingLLM(HandoffLLM):
        async def generate_stream(self, messages, tools=None, **kwargs):
            self.calls += 1
            if self.calls % 2:
                yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[
                    ToolCall(id=f"echo-{self.calls}-{index}", type="function", function=FunctionCall(
                        name="echo", arguments={"text": f"action-{index}"},
                    )) for index in range(2)
                ])
            else:
                async for event in super().generate_stream(messages, tools, **kwargs):
                    yield event

    config = Config(
        llm=LLMConfig(api_key="test-key"),
        agent=AgentConfig(
            max_steps=2, workspace_dir=str(tmp_path), enable_memory=False,
            enable_memory_extraction=False, goal_autopilot_enabled=False,
        ),
        tools=ToolsConfig(
            enable_file_tools=False, enable_bash=False, enable_mcp=False,
            enable_sub_agent=False, enable_skills=False,
        ),
    )
    tool = CountingEchoTool()
    tool.parallel_safe = parallel
    llm = CallingLLM('{"instruction":"Continue the analysis","dependency_paths":[]}')
    adapter = BoxACPAgent(DummyConn(), config, llm, [tool], "system")
    try:
        session_id = (await adapter.new_session(cwd=str(tmp_path), mcp_servers=[])).session_id
        state = adapter._sessions[session_id]
        pending = (
            {"required": True, "state": "pending", "request_id": "original-plan"}
            if pending_plan else None
        )
        state.pending_plan_approval = pending
        original_budget = state.agent.default_run_options().max_tool_calls

        response = await send(adapter, session_id)
        assert tool.calls == 0
        assert state.pending_plan_approval == pending
        assert response.field_meta["cloudHandoff"] is True
        assert state.agent.default_run_options().max_tool_calls == original_budget

        # The handoff restriction ends with this run. Explicit local approval
        # still enables the ordinary execution path on the same session.
        response = await adapter.prompt(
            session_id=session_id, prompt=[text_block("Execute the approved local task")],
            autoApprovePlan=True,
        )
        assert tool.calls == 2
        assert state.pending_plan_approval is None
        assert response.field_meta["ok"] is True
        assert "cloudHandoff" not in response.field_meta
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_handoff_cannot_rewrite_the_pending_plan(handoff_session, monkeypatch):
    adapter, session_id, llm = handoff_session
    state = adapter._sessions[session_id]
    pending = {"required": True, "state": "pending", "request_id": "original-plan"}
    state.pending_plan_approval = pending.copy()
    assert "plan_write" not in state.agent.tools
    original_stream = llm.generate_stream

    async def call_plan(messages, tools=None, **kwargs):
        llm.calls += 1
        if llm.calls == 1:
            yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[
                ToolCall(id="rewrite-plan", type="function", function=FunctionCall(
                    name="plan_write", arguments={"action": "set", "title": "Replacement"},
                )),
            ])
        else:
            async for event in original_stream(messages, tools, **kwargs):
                yield event

    monkeypatch.setattr(llm, "generate_stream", call_plan)
    response = await send(adapter, session_id)
    assert state.pending_plan_approval == pending
    assert response.field_meta["cloudHandoff"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "invalid_json", "cancelled", "error"])
@pytest.mark.parametrize(("pause_tool", "resume"), [
    (tool, mode)
    for tool in ("proposal", "request_user_input")
    for mode in ("memory", "reload", "validate")
] + [("proposal", "new_task")])
async def test_handoff_preserves_paused_table_checks_for_local_resume(
    tmp_path, monkeypatch, pause_tool, outcome, resume,
):
    from box_agent.tools.request_user_input_tool import RequestUserInputTool

    validation, _, path = await setup_gate(tmp_path)
    llm = HandoffLLM(json.dumps({"instruction": "Continue the table task", "dependency_paths": [str(path)]}))
    phase = "pause"
    started = asyncio.Event()

    async def generate(messages, tools=None, **kwargs):
        nonlocal phase
        if phase == "pause":
            if pause_tool == "proposal":
                yield StreamEvent(type="text", delta="I will validate the table after confirmation. Proceed?")
                yield StreamEvent(type="finish", finish_reason="stop")
                return
            arguments = {"question": "Continue?", "missing_fields": ["decision"]}
            yield StreamEvent(type="finish", finish_reason="tool_calls", tool_calls=[
                ToolCall(id="pause-original", type="function", function=FunctionCall(
                    name=pause_tool, arguments=arguments,
                )),
            ])
        elif phase == "cancelled":
            started.set()
            yield StreamEvent(type="text", delta=llm.output)
            await asyncio.Event().wait()
        elif phase == "error":
            raise RuntimeError("handoff provider failed")
        elif phase == "validate":
            phase = "resume"
            yield StreamEvent(type="finish", finish_reason="tool_calls", tool_calls=[
                ToolCall(id="validate-original", type="function", function=FunctionCall(
                    name="validate_table", arguments={"path": str(path), "fields": FIELDS},
                )),
            ])
        else:
            yield StreamEvent(type="text", delta=llm.output)
            yield StreamEvent(type="finish", finish_reason="stop")

    monkeypatch.setattr(llm, "generate_stream", generate)
    config = Config(
        llm=LLMConfig(api_key="test-key"),
        agent=AgentConfig(
            max_steps=4, workspace_dir=str(tmp_path), enable_memory=False,
            enable_memory_extraction=False, goal_autopilot_enabled=False,
            tool_interface_version=1,
        ),
        tools=ToolsConfig(
            enable_file_tools=False, enable_bash=False, enable_mcp=False,
            enable_sub_agent=False, enable_skills=False,
        ),
    )
    adapter = BoxACPAgent(
        DummyConn(), config, llm, [validation, RequestUserInputTool()], "system",
    )
    try:
        session_id = (await adapter.new_session(cwd=str(tmp_path), mcp_servers=[])).session_id
        original_request = (
            f"Plan first, then process {path} completely"
            if pause_tool == "proposal" else f"Process {path} completely"
        )
        await adapter.prompt(session_id=session_id, prompt=[text_block(original_request)])
        state = adapter._sessions[session_id]
        paused_events = deepcopy([
            event for event in state.agent.session_log.events if event["type"].startswith("completion.")
        ])
        assert paused_events[-1]["type"] == "completion.paused"
        assert "validate_table" in paused_events[-1]["data"]["checks"]
        validation = state.agent.tools["validate_table"]
        pending_checks = deepcopy(validation._pending_completion_states[id(state.agent.messages)][1])
        pending_plan = deepcopy(state.pending_plan_approval)

        phase = outcome
        if outcome == "invalid_json":
            llm.output = "Not JSON"
        if outcome == "cancelled":
            task = asyncio.create_task(send(adapter, session_id))
            await asyncio.wait_for(started.wait(), 10)
            await adapter.cancel(session_id=session_id)
            response = await asyncio.wait_for(task, 10)
            assert response.stop_reason == "cancelled"
        else:
            response = await send(adapter, session_id, text=f"Summarize the task using {path}")
        assert [
            event for event in state.agent.session_log.events if event["type"].startswith("completion.")
        ] == paused_events
        assert validation._pending_completion_states[id(state.agent.messages)][1] == pending_checks
        assert state.pending_plan_approval == pending_plan
        assert response.field_meta["cloudHandoff"] is (outcome == "success")
        if outcome == "invalid_json":
            assert response.field_meta["errorCode"] == "invalid_cloud_handoff"

        if resume == "new_task":
            phase = "resume"
            llm.output = "The new task is complete."
            response = await adapter.prompt(
                session_id=session_id, prompt=[text_block("Summarize this paragraph")],
            )
            assert response.field_meta["ok"] is True
            assert state.pending_plan_approval is None
            new_completion_events = [
                event for event in state.agent.session_log.events if event["type"].startswith("completion.")
            ][len(paused_events):]
            assert new_completion_events[0]["type"] == "completion.closed"
            # Session-wide gates may check the new task after the old one closes.
            assert all(
                event["type"] == "completion.check"
                and event["data"]["passed"] is True
                and "validate_table" not in event["data"]["checks"]
                for event in new_completion_events[1:]
            )
            assert id(state.agent.messages) not in validation._pending_completion_states
            return

        if resume != "memory":
            await adapter.load_session(cwd=str(tmp_path), session_id=session_id, mcp_servers=[])
        phase = "validate" if resume == "validate" else "resume"
        llm.output = "Done"
        approval = {"planApproval": {"decision": "approved"}} if pause_tool == "proposal" else {}
        response = await adapter.prompt(
            session_id=session_id, prompt=[text_block("Continue the original task")], autoApprovePlan=True,
            **approval,
        )
        resumed_checks = [
            event["data"] for event in adapter._sessions[session_id].agent.session_log.events
            if event["type"] == "completion.check"
        ]
        if resume == "validate":
            assert response.field_meta["ok"] is True
            assert resumed_checks[-1]["passed"] is True
        else:
            # The reply stands; the unmet check is reported beside it.
            assert response.field_meta["ok"] is True
            assert "TABLE_VALIDATION_MISSING" in response.field_meta["completionUnverified"]
            assert "errorCode" not in response.field_meta
            assert any(
                issue["code"] == "TABLE_VALIDATION_MISSING"
                and str(path) in json.loads(issue["message"].rsplit("Inputs: ", 1)[-1])
                for check in resumed_checks for issue in check["issues"]
            )
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("valid_body", [False, True])
async def test_handoff_validates_complete_body_after_text_continuation(
    handoff_session, monkeypatch, valid_body,
):
    adapter, session_id, llm = handoff_session
    parts = (
        ['{"instruction":"Con', 'tinue the analysis","dependency_paths":[]}']
        if valid_body else ['{"instruction":"Partial', llm.output]
    )

    async def continued(messages, tools=None, **kwargs):
        index = llm.calls
        llm.calls += 1
        yield StreamEvent(type="text", delta=parts[index])
        yield StreamEvent(type="finish", finish_reason="length" if index == 0 else "stop")

    monkeypatch.setattr(llm, "generate_stream", continued)
    response = await send(adapter, session_id)
    assert llm.calls == 2
    chunks = [
        notification.update for notification in adapter._conn.updates
        if getattr(notification.update, "session_update", "") == "agent_message_chunk"
        and (getattr(notification.update, "field_meta", None) or {}).get("messageDisplay")
    ]
    assert "".join(chunk.content.text for chunk in chunks) == "".join(parts)
    assert len({chunk.field_meta["messageDisplay"]["messageId"] for chunk in chunks}) == 1
    assert response.field_meta["cloudHandoff"] is valid_body
    assert response.field_meta["ok"] is valid_body
    assert response.field_meta["completed"] is valid_body
    final_ids = response.field_meta["messageDisplay"]["finalMessageIds"]
    if valid_body:
        assert final_ids == [chunks[0].field_meta["messageDisplay"]["messageId"]]
        assert json.loads("".join(parts))["instruction"] == "Continue the analysis"
    else:
        assert final_ids == []
        assert response.field_meta["errorCode"] == "invalid_cloud_handoff"


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["begin_task", "finish_task"])
async def test_task_persistence_failure_preserves_valid_handoff(handoff_session, monkeypatch, operation):
    adapter, session_id, _ = handoff_session
    def fail(*args, **kwargs):
        raise OSError("cannot persist task")
    monkeypatch.setattr(f"box_agent.acp.{operation}", fail)
    response = await send(adapter, session_id)
    assert response.field_meta["cloudHandoff"] is True
    assert response.field_meta["ok"] is True
    assert response.field_meta["messageDisplay"]["finalMessageIds"]


@pytest.mark.asyncio
async def test_success_receipt_accepts_existing_dependency_without_autopilot(handoff_session, tmp_path, monkeypatch):
    adapter, session_id, llm = handoff_session
    path = tmp_path / "资料 input.txt"
    path.write_text("known input", encoding="utf-8")
    llm.output = json.dumps({"instruction": "Analyze the known input", "dependency_paths": [str(path)]})
    adapter._sessions[session_id].config.agent.goal_autopilot_enabled = True
    def unexpected(*args):
        pytest.fail("handoff must not continue the local goal")
    monkeypatch.setattr("box_agent.acp.should_continue_goal_autopilot", unexpected)
    response = await send(adapter, session_id)
    assert response.field_meta["cloudHandoff"] is True
    assert response.field_meta["messageDisplay"]["finalMessageIds"]
    messages = adapter._sessions[session_id].agent.messages
    assert not any(getattr(m, "tool_calls", None) for m in messages)


def test_handoff_accepts_known_absolute_file_with_unicode_and_spaces(tmp_path):
    path = tmp_path / "资料 file.txt"
    path.write_text("input", encoding="utf-8")
    validate_cloud_handoff(json.dumps({"instruction": "Analyze", "dependency_paths": [str(path)]}))


def test_handoff_limits_distinct_files_after_resolving_paths(tmp_path):
    paths = [tmp_path / str(i) for i in range(21)]
    for path in paths:
        path.touch()

    def validate(names):
        validate_cloud_handoff(json.dumps({"instruction": "Analyze", "dependency_paths": names}))

    validate([str(paths[0])] * 21)
    validate([str(path) for path in paths[:20]] + [str(tmp_path) + "/./0"])
    with pytest.raises(ValueError, match="at most 20 distinct files"):
        validate([str(path) for path in paths])


@pytest.mark.parametrize("value", [None, [], {}, {"instruction": "", "dependency_paths": []},
    {"instruction": "x", "dependency_paths": "file"},
    {"instruction": "x", "dependency_paths": [None]},
    {"instruction": "x", "dependency_paths": ["https://example.com/file"]},
    {"instruction": "x", "dependency_paths": [], "name": "extra"}])
def test_handoff_rejects_wrong_shape(value):
    with pytest.raises(ValueError):
        validate_cloud_handoff(json.dumps(value))


def test_handoff_rejects_directory_and_duplicate_fields(tmp_path):
    with pytest.raises(ValueError):
        validate_cloud_handoff(json.dumps({"instruction": "x", "dependency_paths": [str(tmp_path)]}))
    with pytest.raises(ValueError):
        validate_cloud_handoff('{"instruction":"x","instruction":"y","dependency_paths":[]}')


@pytest.mark.asyncio
async def test_malformed_empty_dependencies_preserve_text_and_log_position(handoff_session, caplog):
    adapter, session_id, llm = handoff_session
    llm.output = r'{"instruction":"请等待用户补充\n\ndependency_paths":[]}'
    with pytest.raises(json.JSONDecodeError) as error:
        json.loads(llm.output)

    response = await send(adapter, session_id)

    assert response.field_meta["cloudHandoff"] is False
    assert response.field_meta["errorCode"] == "invalid_cloud_handoff"
    assert adapter._sessions[session_id].agent.messages[-1].content == llm.output
    assert "".join(
        item.update.content.text for item in adapter._conn.updates
        if getattr(item.update, "session_update", "") == "agent_message_chunk"
    ) == llm.output
    warning = next(msg for msg in caplog.messages if "Invalid cloud handoff" in msg)
    assert f"json_offset={error.value.pos}, chars={len(llm.output)}" in warning
    assert "请等待用户补充" not in warning


@pytest.mark.asyncio
async def test_invalid_handoff_warning_omits_dependency_path(handoff_session, tmp_path, caplog):
    adapter, session_id, llm = handoff_session
    missing = tmp_path / "private-handoff-report.xlsx"
    llm.output = json.dumps({"dependency_paths": [str(missing)], "instruction": "Continue"})

    response = await send(adapter, session_id)

    assert response.field_meta["cloudHandoff"] is False
    assert response.field_meta["errorCode"] == "invalid_cloud_handoff"
    warning = next(msg for msg in caplog.messages if "Invalid cloud handoff" in msg)
    assert f"json_offset=None, chars={len(llm.output)}" in warning
    assert str(missing) not in warning
    assert missing.name not in warning
