"""Native background controls at the OpenAI SDK request boundary."""

import json
import re

import httpx
from openai import AsyncOpenAI
import pytest

from box_agent.agent import Agent
from box_agent.events import DoneEvent, StopReason, ToolCallResult
from box_agent.llm.openai_client import OpenAIClient
from box_agent.retry import RetryConfig
from box_agent.tools.bash_tool import BashTool
from box_agent.tools.jobs import BackgroundJobRegistry, JobKillTool, JobListTool, JobOutputTool


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [1, 2])
async def test_native_background_calls_are_declared_and_execute_without_discovery(tmp_path, version):
    requests = []
    owner = f"native-background-v{version}"
    registry = BackgroundJobRegistry(owner_id=owner)
    bash = BashTool(workspace_dir=str(tmp_path), process_owner_id=owner, job_registry=registry)
    shell_id = None

    async def handle(request):
        nonlocal shell_id
        body = json.loads(request.content)
        requests.append(body)
        assert body["stream"] is True
        schemas = {t["function"]["name"]: t["function"]["parameters"] for t in body["tools"]}
        assert set(schemas["bash"]["properties"]) == {"command", "run_in_background", "service", "lifetime"}
        assert schemas["bash"]["required"] == ["run_in_background", "command"]
        assert "default" not in schemas["bash"]["properties"]["run_in_background"]
        assert schemas["bash"]["properties"]["service"]["default"] is False
        assert set(schemas["job_output"]["properties"]) == {"job_id", "wait", "timeout_ms"}
        assert schemas["job_list"]["properties"] == {}
        assert set(schemas["job_kill"]["properties"]) == {"job_id", "reason"}
        assert body["tools"] == requests[0]["tools"]
        assert not any('"name": "job_output"' in str(message.get("content"))
                       or '"name": "job_kill"' in str(message.get("content"))
                       for message in body["messages"] if message["role"] == "user")
        step = len(requests)
        if step == 1:
            name, arguments = "bash", {"command": "echo native-background", "run_in_background": True}
        elif step == 2:
            result = next(message for message in body["messages"] if message["role"] == "tool")
            shell_id = re.search(r"Background job started with ID: (\S+)", result["content"])[1]
            assert f"[job_id]:\n{shell_id}" in result["content"] and "bash_id" not in result["content"]
            assert "[status]:\nrunning" in result["content"]
            assert "[exit_code]" not in result["content"]
            name, arguments = "job_output", {"job_id": shell_id, "wait": True, "timeout_ms": 5000}
        elif step == 3:
            result = next(message for message in body["messages"]
                          if message.get("tool_call_id") == "native-2")
            assert "native-background" in result["content"]
            assert "status: completed" in result["content"]
            assert "exit_code: 0" in result["content"]
            name, arguments = "job_kill", {"job_id": shell_id}
        else:
            assert step == 4
            name = None
        if name is None:
            delta, finish = {"content": "Background check completed."}, "stop"
        else:
            delta = {"tool_calls": [{
                "index": 0, "id": f"native-{step}", "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }]}
            finish = "tool_calls"
        chunk = {
            "id": f"background-{step}", "object": "chat.completion.chunk",
            "created": 0, "model": body["model"],
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
        }
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              text=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n")

    client = OpenAIClient(api_key="test", api_base="https://inference.example/v1", model="test-model",
                          retry_config=RetryConfig(enabled=False))
    await client.client.close()
    client.client = AsyncOpenAI(
        api_key="test", base_url=client.api_base, max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
    )
    try:
        agent = Agent(
            llm_client=client,
            system_prompt="Test background controls.",
            tools=[
                bash,
                JobOutputTool(job_registry=registry, process_owner_id=owner),
                JobListTool(job_registry=registry, process_owner_id=owner),
                JobKillTool(job_registry=registry, process_owner_id=owner),
            ],
            workspace_dir=str(tmp_path),
            tool_interface_version=version,
            max_steps=6,
        )
        agent.add_user_message("Start a background command, read its output and stop it.")
        events = [event async for event in agent.run_events()]
        results = [event for event in events if isinstance(event, ToolCallResult)]
        assert [(event.tool_name, event.success) for event in results] == [
            ("bash", True), ("job_output", True), ("job_kill", True),
        ]
        done = [event for event in events if isinstance(event, DoneEvent)][-1]
        assert done.stop_reason == StopReason.END_TURN
        assert done.final_content == "Background check completed."
        assert len(requests) == 4
    finally:
        await bash.cleanup_background_processes()
        await client.client.close()


def test_bash_requires_model_choice_but_accepts_legacy_foreground_calls():
    bash = BashTool()
    schema = bash.to_schema()["input_schema"]
    assert bash.to_openai_schema()["function"]["parameters"] == schema
    assert list(schema["properties"])[0] == "run_in_background"
    assert schema["required"] == ["run_in_background", "command"]
    assert "default" not in schema["properties"]["run_in_background"]
    legacy = {"command": "echo hello"}
    assert bash.prepare_arguments(legacy) == (legacy, None)
    assert not bash.is_concurrency_safe(legacy)
    assert bash.parameters["properties"]["run_in_background"]["default"] is False
    assert bash.prepare_arguments({**legacy, "run_in_background": "true"})[1] is not None
