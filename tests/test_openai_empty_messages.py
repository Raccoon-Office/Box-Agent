"""Empty message compatibility at the OpenAI SDK HTTP boundary."""

import json

import httpx
from openai import AsyncOpenAI
import pytest

from box_agent.events import DoneEvent, ErrorEvent, StopReason, ToolCallResult
from box_agent.llm.openai_client import OpenAIClient
from box_agent.retry import RetryConfig
from box_agent.runtime import run_agent_loop
from box_agent.schema import Message
from box_agent.tools.file_tools import ReadTool


PLACEHOLDER = "（该轮模型未返回可见回复。）"


@pytest.fixture
async def wire_client():
    requests = []
    stream_replies = []

    def handle(request):
        body = json.loads(request.content)
        requests.append(body)
        common = {"id": "empty-message-test", "created": 0, "model": body["model"]}
        if body.get("stream"):
            delta, finish = stream_replies.pop(0) if stream_replies else (
                {"content": "Completed."}, "stop",
            )
            chunk = {
                **common, "object": "chat.completion.chunk",
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"},
                text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n",
            )
        return httpx.Response(200, json={
            **common, "object": "chat.completion",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": '{"continue":false}',
            }}],
        })

    client = OpenAIClient(
        api_key="test", api_base="https://inference.example/v1", model="test-model",
        retry_config=RetryConfig(enabled=False),
    )
    await client.client.close()
    client.client = AsyncOpenAI(
        api_key="test", base_url=client.api_base, max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
    )
    try:
        yield client, requests, stream_replies
    finally:
        await client.client.close()


@pytest.mark.asyncio
async def test_file_reference_omits_empty_user_text_on_first_send_and_followup(wire_client):
    client, requests, _ = wire_client
    empty = {"type": "text", "text": ""}
    reference = {"type": "text", "text": "[File reference] sample.pdf"}
    whitespace = {"type": "text", "text": " \n"}
    blocks = [empty, reference, whitespace, empty]
    message = Message(role="user", content=blocks)

    await client.generate([message])
    _ = [event async for event in client.generate_stream([message, Message(role="user", content="continue")])]

    assert [req["messages"][0]["content"] for req in requests] == [[reference, whitespace]] * 2
    assert requests[1]["messages"][1]["content"] == "continue"
    assert message.content == blocks


@pytest.mark.parametrize(("role", "content"), [
    ("user", ""),
    ("user", []),
    ("user", [{"type": "text", "text": ""}, {"type": "text", "text": ""}]),
    ("assistant", [{"type": "text", "text": ""}, {"type": "text", "text": "answer"}]),
    ("tool", [{"type": "text", "text": ""}, {"type": "text", "text": "result"}]),
])
def test_content_outside_mixed_user_blocks_keeps_its_representation(role, content):
    assert Message(role=role, content=content).model_content() == content


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(("content", "thinking"), [
    ("", None),
    (" \n\t", None),
    ([], None),
    ([{"type": "text", "text": ""}], None),
    ([{"type": "text", "text": " "}, {"type": "text", "text": "\t"}], None),
    ("", " \n\t"),
])
async def test_pure_empty_assistant_gets_placeholder_only_on_wire(
    wire_client, stream, content, thinking,
):
    client, requests, _ = wire_client
    messages = [
        Message(role="user", content="First request."),
        Message(role="assistant", content=content, thinking=thinking, tool_calls=[]),
        Message(role="user", content="Continue."),
    ]
    before = [message.model_copy(deep=True) for message in messages]

    if stream:
        _ = [event async for event in client.generate_stream(messages)]
    else:
        await client.generate(messages)

    assert len(requests) == 1
    assert [message["role"] for message in requests[0]["messages"]] == [
        "user", "assistant", "user",
    ]
    assert requests[0]["messages"][1]["content"] == PLACEHOLDER
    assert messages == before


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("content", ["", " \n\t"])
async def test_empty_text_with_tool_call_keeps_content_and_tool_pair(wire_client, stream, content):
    client, requests, _ = wire_client
    messages = [
        Message(role="user", content="Look up the answer."),
        Message(role="assistant", content=content, tool_calls=[{
            "id": "lookup-1", "type": "function",
            "function": {"name": "lookup", "arguments": {"query": "answer"}},
        }]),
        Message(role="tool", content="42", tool_call_id="lookup-1"),
    ]
    before = [message.model_copy(deep=True) for message in messages]

    if stream:
        _ = [event async for event in client.generate_stream(messages)]
    else:
        await client.generate(messages)

    assert requests[0]["messages"][1:] == [
        {"role": "assistant", "content": content, "tool_calls": [{
            "id": "lookup-1", "type": "function",
            "function": {"name": "lookup", "arguments": '{"query": "answer"}'},
        }]},
        {"role": "tool", "content": "42", "tool_call_id": "lookup-1"},
    ]
    assert messages == before


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_ids", [(None, "second"), ("same", "same"), (" ", "second")])
@pytest.mark.parametrize("recovers", [True, False])
async def test_invalid_tool_ids_are_rejected_before_execution(wire_client, tmp_path, invalid_ids, recovers):
    client, requests, stream_replies = wire_client
    path = tmp_path / "answer.txt"
    path.write_text("42", encoding="utf-8")

    def reply(ids):
        calls = []
        for index, call_id in enumerate(ids):
            call = {"index": index, "type": "function", "function": {
                "name": "read_file", "arguments": json.dumps({"path": str(path)}),
            }}
            if call_id is not None:
                call["id"] = call_id
            calls.append(call)
        return {"tool_calls": calls}, "tool_calls"

    stream_replies.extend([reply(invalid_ids), reply(("recovered",) if recovers else invalid_ids)])
    messages = [Message(role="user", content="Read answer.txt.")]
    tool = ReadTool(workspace_dir=str(tmp_path))
    events = [event async for event in run_agent_loop(
        llm=client, messages=messages, tools={tool.name: tool}, max_steps=5,
        workspace_dir=str(tmp_path), artifact_detection_enabled=False, max_truncated_tool_call_retries=1,
    )]
    retry_messages = requests[1]["messages"]
    assert all(message["role"] != "tool" and not message.get("tool_calls") for message in retry_messages)
    assert "missing or repeated tool call IDs" in retry_messages[-1]["content"]
    results = [event.tool_call_id for event in events if isinstance(event, ToolCallResult)]
    if recovers:
        assert results == ["recovered"]
        assert any(isinstance(event, DoneEvent) and event.stop_reason is StopReason.END_TURN for event in events)
    else:
        assert results == []
        assert len(requests) == 2
        assert any(isinstance(event, ErrorEvent) and event.error_code == "LLM_INVALID_TOOL_CALL_IDS"
                   for event in events)


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [
    "  Visible answer.\n",
    [{"type": "text", "text": " "}, {"type": "text", "text": "Answer."}],
    [{"type": "refusal", "refusal": "Unable to help."}],
    [{"type": "extension", "payload": "Keep unknown blocks."}],
])
async def test_assistant_payload_is_not_replaced(wire_client, content):
    client, requests, _ = wire_client
    messages = [Message(role="assistant", content=content)]
    before = [message.model_copy(deep=True) for message in messages]

    await client.generate(messages)

    assert requests[0]["messages"] == [{"role": "assistant", "content": content}]
    assert messages == before


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(("api_base", "replay_field"), [
    ("https://xiaohuanxiong.com/api/web/llm/v2", "reasoning_content"),
    ("https://inference.example/v1", "reasoning_details"),
])
async def test_thinking_only_assistant_is_not_replaced(wire_client, stream, api_base, replay_field):
    client, requests, _ = wire_client
    client.api_base = api_base
    client.model = "sn-glm-5-2"
    thinking = "  Original reasoning.\nKeep whitespace.\n"
    messages = [Message(role="assistant", content="", thinking=thinking)]
    before = [message.model_copy(deep=True) for message in messages]

    if stream:
        _ = [event async for event in client.generate_stream(messages)]
    else:
        await client.generate(messages)

    assert requests[0]["messages"] == [{
        "role": "assistant", "content": "",
        replay_field: thinking if replay_field == "reasoning_content" else [{"text": thinking}],
    }]
    assert messages == before


@pytest.mark.asyncio
@pytest.mark.parametrize("placeholder", ["", "…"])
async def test_tool_empty_final_retry_excludes_the_discarded_empty_response(wire_client, tmp_path, placeholder):
    client, requests, stream_replies = wire_client
    path = tmp_path / "answer.txt"
    path.write_text("42", encoding="utf-8")
    stream_replies.extend([
        ({"tool_calls": [{
            "index": 0, "id": "read-1", "type": "function", "function": {
                "name": "read_file", "arguments": json.dumps({"path": str(path)}),
            },
        }]}, "tool_calls"),
        ({"content": placeholder}, "stop"),
        ({"content": "The answer is 42."}, "stop"),
    ])
    messages = [Message(role="user", content="Read answer.txt and report the answer.")]
    tool = ReadTool(workspace_dir=str(tmp_path))

    events = [event async for event in run_agent_loop(
        llm=client, messages=messages, tools={tool.name: tool}, max_steps=5,
        workspace_dir=str(tmp_path), artifact_detection_enabled=False,
    )]

    assert len(requests) == 3  # Tool call, empty final, retry.
    # An empty attempt is not an accepted inference round. Keep the tool
    # protocol group, but do not commit a synthetic empty assistant reply.
    assert requests[2]["messages"][3]["role"] == "user"
    assert all(message.get("content") != PLACEHOLDER for request in requests[2:]
               for message in request["messages"])
    for request in requests[1:]:
        assert request["messages"][1]["content"] == ""
        assert request["messages"][1]["tool_calls"][0]["id"] == "read-1"
        assert request["messages"][2]["tool_call_id"] == "read-1"
    assert len([event for event in events if isinstance(event, ToolCallResult)]) == 1
    assert not any(message.role == "assistant" and not message.content and not message.tool_calls
                   for message in messages)
    assert all(message.content != PLACEHOLDER for message in messages)
    done = [event for event in events if isinstance(event, DoneEvent)]
    assert done[-1].stop_reason == StopReason.END_TURN
    assert done[-1].final_content == "The answer is 42."
