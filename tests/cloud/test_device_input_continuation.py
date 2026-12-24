"""Exercise both ACP endpoints with an in-process stand-in for 2c's device gateway."""
import asyncio

import pytest
from acp import RequestError, text_block

from box_agent.acp import BoxACPAgent
from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.schema import FunctionCall, StreamEvent, ToolCall
from examples.device_parent_demo import DeterministicLLM
from tests.cloud.conftest import directory
from test_acp_exchange import packets, send
from test_delegated_ask import questions, service, submit
from test_reverse_acp import answer, callback, outbound
from test_runtime import discover


@pytest.mark.asyncio
async def test_assistant_choice_resumes_the_real_delegated_acp_turn_exactly_once(db, scope, service, tmp_path):
    worker, assistant = service
    updates, inputs = [], []

    class Connection:
        async def session_update(self, session_id, update, **meta):
            updates.append((session_id, update.model_dump(mode="json", by_alias=True, exclude_none=True)))

    class DeviceModel(DeterministicLLM):
        async def generate_stream(self, messages, *args, **kwargs):
            facts = next(m.input_facts for m in reversed(messages) if m.input_facts)
            inputs.append(facts)
            if len(inputs) == 1:
                yield self._tool_call("request_user_decision", {
                    "question": "Which format?", "decision_kind": "delivery_format",
                    "options": [{"id": "pdf", "label": "PDF"}, {"id": "doc", "label": "Word"}],
                })
                return
            yield StreamEvent(type="text", delta="Decision applied.")
            yield StreamEvent(type="finish", finish_reason="stop")

    config = Config(tools=ToolsConfig(), llm=LLMConfig(api_key="test"),
                    agent=AgentConfig(workspace_dir=str(tmp_path)))
    device = BoxACPAgent(Connection(), config, DeviceModel(), [], "test")
    runs = []
    try:
        await device.initialize(1, deviceDelegationReceiver={"version": 1})
        session = await device.new_session(str(tmp_path), [], user_decision_mode="interactive")
        sid, root = session.session_id, "device-root"
        send(db, scope, 1)
        assistant.responses = [discover(), [ToolCall(id="start", type="function", function=FunctionCall(
            name="session_start", arguments={"deviceName": "办公电脑", "title": "Report preparation", "instruction": "Prepare report"}))], "accepted"]
        runs.append(asyncio.create_task(worker.once()))
        answer(db, scope, 2, await outbound(db, "_device/request"), directory())
        start = await outbound(db, "_device/request", 1)
        parent = start["params"]
        origin = dict(parentSessionId=parent["sessionId"], parentTurnId=parent["parentTurnId"],
                      operationId=parent["operationId"])
        answer(db, scope, 3, start, dict(deviceId=parent["deviceId"], sessionId=sid, turnId=root, status="accepted"))
        assert await runs[-1]

        waiting = await device.prompt(sid, [text_block(parent["args"]["instruction"])],
                                      turnId=root, title=parent["args"]["title"], deviceDelegation=origin)
        assert waiting.field_meta["runStatus"] == "waiting_for_user"
        await asyncio.gather(*device._session_title_tasks.values())
        assert [u["title"] for _, u in updates if u["sessionUpdate"] == "session_info_update"] == ["Report preparation"]
        assert not device._sessions[sid].auto_title_pending
        [local] = [u for session_id, u in updates if session_id == sid
                   and u.get("rawOutput", {}).get("type") == "user_decision_request"]
        raw = local["rawOutput"]
        callback(db, scope, 4, start, 1, "waiting_input", sessionId=sid, turnId=root, inputRequest={
            "question": raw["question"], "toolCallId": local["toolCallId"],
            "continuationOfTurnId": root, "rawOutput": raw})
        assert await worker.once()
        [card] = questions(db)
        assert card["rawOutput"]["requestId"] != raw["requestId"]
        assert card["rawOutput"]["options"] == raw["options"]
        submit(db, scope, 5, card, selectedOptionId="pdf")
        runs.append(asyncio.create_task(worker.once()))
        command = await outbound(db, "_device/request", 2)
        params = command["params"]
        assert params["operation"] == "input.respond" and params["deviceId"] == parent["deviceId"]
        args = params["args"]
        assert args["turnId"] == root and args["sessionId"] == sid
        binding = dict(parentSessionId=params["sessionId"], parentTurnId=origin["parentTurnId"],
                       operationId=args["parentOperationId"], continuationOfTurnId=args["continuationOfTurnId"])
        decision = args["userDecision"]
        assert decision["requestId"] == raw["requestId"] and decision["toolCallId"] == local["toolCallId"]
        prompt = [text_block("Apply the selected format")]
        resumed = await device.prompt(args["sessionId"], prompt, turnId="reply",
                                      deviceDelegation=binding, userDecision=decision)
        assert resumed.field_meta["runStatus"] == "completed"
        assert inputs[-1]["kind"] == "device_delegation_continuation"
        assert inputs[-1]["deviceDelegation"] == {**origin, "continuationOfTurnId": root}
        assert inputs[-1]["policy"]["user_decision_response"]["selected_option_id"] == "pdf"
        answer(db, scope, 6, command, {"applied": True})
        assert await runs[-1]
        assert packets(db)[-1]["id"] == "web/5" and packets(db)[-1]["result"]["stopReason"] == "end_turn"

        # Independent deduplication at the assistant and the original device.
        submit(db, scope, 7, card, selectedOptionId="doc")
        assert packets(db)[-1]["error"]["code"] == -32602 and not await worker.once()
        with pytest.raises(RequestError, match="CONTINUATION_MISMATCH"):
            await device.prompt(sid, prompt, turnId="replay", deviceDelegation=binding, userDecision=decision)
        assert len(inputs) == 2 and len(assistant.requests) == 3
    finally:
        for task in runs:
            task.cancel()
        await asyncio.gather(*runs, return_exceptions=True)
        await device.aclose()
