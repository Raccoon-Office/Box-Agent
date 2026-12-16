"""Follow-up uses real ACP dispatch and the existing model tool loop."""
import asyncio
from copy import deepcopy
from dataclasses import replace
import json
import socket

import pytest
from acp.agent.connection import AgentSideConnection
from acp.client.connection import ClientSideConnection
from mcp import types

from box_agent.acp.stdio_compat import StdioTransport
from box_agent.schema import FunctionCall, StreamEvent, ToolCall
from box_agent.tools import mcp_loader
from box_agent.tools.base import ToolInvocationContext
from box_agent.tools.completion_checks import CompletionIssue
from box_agent.tools.mcp_sources import ResolvedMcpServer
from tests.test_acp_mcp_apps import environment, request, calls, FIXTURE
from tests.test_mcp_app_followup import batch_paths, large_batch_result


@pytest.mark.asyncio
@pytest.mark.parametrize("interface_version", [1, 2])
async def test_large_card_batch_reaches_model_and_finishes_without_extra_queries(tmp_path, monkeypatch, interface_version):
    async with environment(tmp_path, monkeypatch, interface_version=interface_version) as (
        host, _, _, backend, session_id, record,
    ):
        requests, operations = [], []
        waiting = asyncio.Queue()
        response = large_batch_result(("running", "running", "succeeded", "succeeded"))
        async def card_call(name, arguments, **kwargs):
            operations.append(name)
            return types.CallToolResult.model_validate(response)
        monkeypatch.setattr(backend.session, "call_tool", card_call)
        async def poll(index):
            return await host.ext_method("mcp/apps/call", request(session_id, interactionId=f"large-{index}",
                name="refresh_flights", arguments={"previous": 0}))
        await poll(0)

        class Model:
            model = "fixture-large-batch"
            max_output_tokens = 2048

            async def generate_stream(self, messages, tools=None, **kwargs):
                requests.append(deepcopy(messages))
                receipts = [json.loads(message.content) for message in messages
                            if message.role == "tool" and str(message.tool_call_id).startswith("large-batch-")]
                if not receipts:
                    args = {"action": "start", "tool_call_id": "flights-original", "compare_paths": batch_paths()}
                elif receipts[-1]["status"] == "stopped":
                    yield StreamEvent(type="text", delta="All four batch tasks succeeded.")
                    yield StreamEvent(type="finish", finish_reason="stop")
                    return
                else:
                    receipt = receipts[-1]
                    items = receipt["observation"]["result"]["data"]["batch"]["items"]
                    states = [item["task"]["status"] for item in items]
                    waiting.put_nowait(states)
                    args = {"action": "stop" if states == ["succeeded"] * 4 else "wait", "watch_id": receipt["watch_id"]}
                yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[ToolCall(
                    id=f"large-batch-{len(requests)}", type="function",
                    function=FunctionCall(name="mcp_app_followup", arguments=args),
                )])

        state = host._sessions[session_id]
        state.agent.llm = Model()
        state.agent.max_steps = 12
        following = asyncio.create_task(host.prompt(session_id, [{"type": "text", "text": "Wait for the four card results"}]))
        try:
            assert await asyncio.wait_for(waiting.get(), 5) == ["running", "running", "succeeded", "succeeded"]
            count = len(requests)
            response = large_batch_result(("running", "running", "succeeded", "succeeded"), timestamp=2)
            await poll(1)
            await asyncio.sleep(0.02)
            assert len(requests) == count and not following.done()
            response = large_batch_result(("succeeded", "running", "succeeded", "succeeded"))
            await poll(2)
            assert await asyncio.wait_for(waiting.get(), 3) == ["succeeded", "running", "succeeded", "succeeded"]
            response = large_batch_result(("succeeded",) * 4)
            card_response = await poll(3)
            assert card_response["structuredContent"]["private"] == "card-only-batch"
            assert await asyncio.wait_for(waiting.get(), 3) == ["succeeded"] * 4
            reply = await asyncio.wait_for(following, 5)
            assert reply.stop_reason == "end_turn" and reply.field_meta["ok"]
            assert operations == ["refresh_flights"] * 4
            assert [entry["name"] for entry in calls(record)] == ["list_flights"]
            assert "card-only-batch" not in str(requests) and "host-only-token" not in str(requests)
            assert not host._mcp_apps.observations.watches
        finally:
            if not following.done():
                await host.cancel(session_id)
            await asyncio.gather(following, return_exceptions=True)


class BatchedFollowupModel:
    model = "fixture-batched-followup"
    max_output_tokens = 2048

    def __init__(self):
        self.requests = []
        self.waiting = asyncio.Queue()

    async def generate_stream(self, messages, tools=None, **kwargs):
        self.requests.append(deepcopy(messages))
        receipts = [json.loads(m.content) for m in messages
                    if m.role == "tool" and str(m.tool_call_id).startswith("batched-follow-")]
        count = len(self.requests)
        if not receipts:
            args = {"action": "start", "tool_call_id": "flights-original",
                    "query_name": "list_flights", "compare_paths": ["/data/status"]}
        elif receipts[-1]["status"] == "stopped":
            yield StreamEvent(type="text", delta="结果已生成。")
            yield StreamEvent(type="finish", finish_reason="stop")
            return
        else:
            receipt = receipts[-1]
            status = receipt["observation"]["result"]["data"]["status"]
            args = {"action": "stop" if status == "succeeded" else "wait", "watch_id": receipt["watch_id"]}
            if status == "succeeded":
                yield StreamEvent(type="text", delta="已收到生成结果，正在整理。")
                report = {"outcome": "completed", "summary": "The card returned a generated result.",
                          "changes": [{"kind": "other", "summary": "Generated the requested asset.",
                                       "reference": "flights-original"}],
                          "checks": [{"name": "card result", "status": "passed",
                                      "summary": "Observed succeeded from the card query."}],
                          "criteria_evaluations": [{"criterion_index": 0, "status": "passed",
                                                    "summary": "The requested result is ready.",
                                                    "evidence": ["Card task status: succeeded"]}],
                          "known_limitations": [], "questions": []}
                yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[
                    ToolCall(id=f"batched-follow-{count}", type="function",
                             function=FunctionCall(name="mcp_app_followup", arguments=args)),
                    ToolCall(id="batched-report", type="function",
                             function=FunctionCall(name="report_execution_result", arguments=report)),
                ])
                return
            if status == "running":
                yield StreamEvent(type="text", delta="已提交，正在生成。")
            self.waiting.put_nowait(status)
        yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[ToolCall(
            id=f"batched-follow-{count}", type="function",
            function=FunctionCall(name="mcp_app_followup", arguments=args),
        )])


@pytest.mark.asyncio
@pytest.mark.parametrize("interface_version", [1, 2])
async def test_progress_streams_and_stop_and_report_share_one_model_response(tmp_path, monkeypatch, interface_version):
    async with environment(tmp_path, monkeypatch, interface_version=interface_version) as (
        host, conn, _, backend, session_id, _,
    ):
        model = BatchedFollowupModel()
        state = host._sessions[session_id]
        state.agent.llm = model
        state.agent.max_steps = 12
        assert "report_execution_result" in state.agent.tools
        store = host._mcp_apps.observations
        store.observe(session_id, "flights-original", "list_flights", {},
                      public_result("pending").model_dump(mode="json", by_alias=True))
        phase = "running"
        operations = []
        async def card_call(name, arguments, **kwargs):
            operations.append(name)
            return public_result(phase)
        monkeypatch.setattr(backend.session, "call_tool", card_call)
        following = asyncio.create_task(host.prompt(session_id, [{"type": "text", "text": "等待卡片结果"}]))
        try:
            assert await asyncio.wait_for(model.waiting.get(), 5) == "pending"
            await host.ext_method("mcp/apps/call", request(session_id, interactionId="confirmed",
                name="refresh_flights", arguments={"previous": 0}))
            assert await asyncio.wait_for(model.waiting.get(), 3) == "running"
            chunks = [item["content"]["text"] for item in conn.updates if item["sessionUpdate"] == "agent_message_chunk"]
            assert "已提交，正在生成。" in "".join(chunks)
            before_terminal = len(model.requests)
            phase = "succeeded"
            await host.ext_method("mcp/apps/call", request(session_id, interactionId="completed",
                name="list_flights", arguments={"date": "fixture"}))
            reply = await asyncio.wait_for(following, 5)
            assert reply.field_meta["ok"]
            assert len(model.requests) - before_terminal == 2
            final_tools = [m for m in model.requests[-1] if m.role == "tool"]
            assert sum(m.tool_call_id == "batched-report" for m in final_tools) == 1
            assert "error" not in next(m.content for m in final_tools if m.tool_call_id == "batched-report").lower()
            stopped = [json.loads(m.content) for m in final_tools if str(m.tool_call_id).startswith("batched-follow-")]
            assert stopped[-1]["status"] == "stopped" and "observation" not in stopped[-1]
            started = [item for item in conn.updates if item["sessionUpdate"] == "tool_call"
                       and item.get("toolCallId", "").startswith("batched-follow-")]
            assert started and all(item["kind"] == "other" for item in started)
            markers = [item["_meta"]["mcpAppFollowup"] for item in conn.updates
                       if item.get("_meta", {}).get("mcpAppFollowup")
                       and item.get("toolCallId", "").startswith("batched-follow-")]
            assert markers and markers[0]["active"] is True and markers[-1]["active"] is False
            assert all(item["toolCallId"] == "flights-original" for item in markers)
            assert all(set(item) == {"type", "toolCallId", "active"} for item in markers)
            assert operations == ["refresh_flights", "list_flights"]
            assert not store.watches
        finally:
            if not following.done():
                await host.cancel(session_id)
            await asyncio.gather(following, return_exceptions=True)


async def invoke(tool, action, **kwargs):
    value = await tool.invoke({"action": action, **kwargs})
    assert value.success, value.error
    return json.loads(value.content)


def public_result(state="running", timestamp=1):
    return types.CallToolResult.model_validate({
        "content": [{"type": "text", "text": json.dumps({"status": state, "timestamp": timestamp})}],
        "structuredContent": {"private": "card-only-payload"}, "_meta": {"secret": "host-only-payload"},
    })


@pytest.mark.asyncio
async def test_app_callbacks_reuse_results_coalesce_changes_and_keep_private_data_out(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch) as (host, _, llm, backend, session_id, record):
        tool = host._sessions[session_id].agent.tools["mcp_app_followup"]
        assert (await invoke(tool, "list"))["cards"][0]["tool_call_id"] == "flights-original"
        watch = await invoke(tool, "start", tool_call_id="flights-original", query_name="refresh_flights",
                             match_arguments={"previous": 0}, compare_paths=["/status"])
        await host.ext_method("mcp/apps/view", request(session_id, viewId="view", open=True))
        response = public_result()
        async def query(name, arguments, **kwargs):
            return response
        monkeypatch.setattr(backend.session, "call_tool", query)
        async def callback(index):
            return await host.ext_method("mcp/apps/call", request(session_id,
                interactionId=f"poll-{index}", name="refresh_flights", arguments={"previous": 0}))
        waiting = asyncio.create_task(invoke(tool, "wait", watch_id=watch["watch_id"]))
        original = await callback(1)
        assert original["_meta"]["secret"] == "host-only-payload"
        first = await asyncio.wait_for(waiting, 2)
        assert first["observation"]["result"]["data"]["status"] == "running"
        waiting = asyncio.create_task(invoke(tool, "wait", watch_id=watch["watch_id"]))
        response = public_result(timestamp=2)
        await callback(2)
        await asyncio.sleep(0)
        assert not waiting.done()
        response = public_result("succeeded", 3)
        await callback(3)
        last = await asyncio.wait_for(waiting, 2)
        assert last["observation"]["result"]["data"]["status"] == "succeeded"
        assert "payload" not in json.dumps(last)
        assert len(llm.requests) == llm.initial_request_count  # No unsolicited model turns from App callbacks.
        await invoke(tool, "stop", watch_id=watch["watch_id"])
        assert (await invoke(tool, "wait", watch_id=watch["watch_id"]))["status"] == "stopped"
        assert len(calls(record)) == 1  # Monitoring added no network query of its own.


@pytest.mark.asyncio
@pytest.mark.parametrize("rejection", ["open-card", "app-only", "mutation", "task-mismatch", "completion-gate"])
async def test_takeover_rechecks_visibility_read_only_task_and_existing_gates(tmp_path, monkeypatch, rejection):
    async with environment(tmp_path, monkeypatch) as (host, _, _, backend, session_id, record):
        tool = host._sessions[session_id].agent.tools["mcp_app_followup"]
        watch = await invoke(tool, "start", tool_call_id="flights-original", match_arguments={"id": "owned"})
        await host.ext_method("mcp/apps/view", request(session_id, viewId="view", open=True))
        if rejection != "open-card":
            await host.ext_method("mcp/apps/view", request(session_id, viewId="view", open=False))
        target = next(t for t in backend.tools if t.remote_name == ("refresh_flights" if rejection == "app-only" else "model_only"))
        if rejection != "mutation":
            target._mcp_descriptor["annotations"] = {"readOnlyHint": True}
        # Match the fixture tool's empty input schema for its model-only query.
        target._parameters = {"type": "object", "properties": {"id": {"type": "string"}}}
        class Gate:
            async def check_invocation(self, name, arguments):
                return CompletionIssue("QUERY_GATE_DENIED", "fixture denies the query")
        value = await tool.invoke({"action": "query", "watch_id": watch["watch_id"],
            "query_name": target.remote_name, "arguments": {"id": "other" if rejection == "task-mismatch" else "owned"},
            "poll_interval_seconds": 1}, context=ToolInvocationContext(
                capability_gates=(Gate(),) if rejection == "completion-gate" else (),
            ))
        if rejection == "completion-gate":
            assert value.success
            assert "QUERY_GATE_DENIED" in value.content
            assert json.loads(value.content)["observation"]["result"]["is_error"] is True
        else:
            assert not value.success
        assert len(calls(record)) == 1


@pytest.mark.asyncio
async def test_saved_card_query_does_not_reach_reactivated_standard_server(tmp_path, monkeypatch):
    definition = ResolvedMcpServer(
        name="flight-fixture", config={}, owner="standard-plugin", config_id="standard-plugin:flight-fixture",
        connector_id=None, connector_name=None, source_path="<fixture>", fingerprint="activation-a",
        standard_package={"id": "travel", "version": "1.1.0", "slots": [
            {"type": "composer_toggle", "skill": "flight-search", "title": "Find flights"}]},
    )
    async with environment(tmp_path, monkeypatch, standard_definition=definition) as (
        host, _, _, backend, session_id, record,
    ):
        tool = host._sessions[session_id].agent.tools["mcp_app_followup"]
        watch = await invoke(tool, "start", tool_call_id="flights-original", query_name="model_only")
        for opened in (True, False):
            await host.ext_method("mcp/apps/view", request(session_id, viewId="view", open=opened))

        await backend.disconnect()
        backend.standard_definition = replace(definition, fingerprint="activation-b")
        mcp_loader._mcp_server_definitions[backend.name] = backend.standard_definition
        backend._app_epoch = mcp_loader._begin_mcp_connection(backend.name)
        assert await backend.connect(), backend.last_error
        mcp_loader._replace_server_catalog(backend)
        target = next(t for t in backend.tools if t.remote_name == "model_only")
        target._mcp_descriptor["annotations"] = {"readOnlyHint": True}
        result = await tool.invoke({"action": "query", "watch_id": watch["watch_id"],
                                    "arguments": {}, "poll_interval_seconds": 1})
        assert not result.success and result.error == "APP_SERVER_CHANGED"
        assert [entry["name"] for entry in calls(record)] == ["list_flights"]


@pytest.mark.asyncio
@pytest.mark.parametrize("retry", [{}, {"compare_paths": ["/status"]}])
async def test_retrying_start_keeps_omitted_takeover_task_selection(tmp_path, monkeypatch, retry):
    async with environment(tmp_path, monkeypatch) as (host, _, _, backend, session_id, _):
        tool = host._sessions[session_id].agent.tools["mcp_app_followup"]
        first = await invoke(tool, "start", tool_call_id="flights-original", query_name="model_only",
                             match_arguments={"id": "owned"})
        repeated = await invoke(tool, "start", tool_call_id="flights-original", **retry)
        assert repeated["watch_id"] == first["watch_id"]
        watch = host._mcp_apps.observations.get(session_id, first["watch_id"])
        assert watch.match_arguments == {"id": "owned"} and watch.query_name == "model_only"
        await host.ext_method("mcp/apps/view", request(session_id, viewId="view", open=True))
        await host.ext_method("mcp/apps/view", request(session_id, viewId="view", open=False))
        target = next(t for t in backend.tools if t.remote_name == "model_only")
        target._mcp_descriptor["annotations"] = {"readOnlyHint": True}
        target._parameters = {"type": "object", "properties": {"id": {"type": "string"}}}
        queries = []
        async def query(name, arguments, **kwargs):
            queries.append(arguments)
            return public_result("succeeded")
        monkeypatch.setattr(backend.session, "call_tool", query)
        rejected = await tool.invoke({"action": "query", "watch_id": watch.id,
                                      "arguments": {"id": "other"}, "poll_interval_seconds": 1})
        assert not rejected.success and "MCP_APP_INVALID_QUERY" in rejected.error
        assert queries == []
        accepted = await invoke(tool, "query", watch_id=watch.id, arguments={"id": "owned"}, poll_interval_seconds=1)
        assert accepted["observation"]["result"]["data"]["status"] == "succeeded"
        assert queries == [{"id": "owned"}]
        await invoke(tool, "stop", watch_id=watch.id)
        assert (await invoke(tool, "start", tool_call_id="flights-original"))["status"] == "stopped"
        assert watch.match_arguments == {"id": "owned"}


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", [{"id": "updated"}, {}])
async def test_retrying_start_can_explicitly_update_or_clear_takeover_selection(tmp_path, monkeypatch, selection):
    async with environment(tmp_path, monkeypatch) as (host, _, _, _, session_id, _):
        tool = host._sessions[session_id].agent.tools["mcp_app_followup"]
        first = await invoke(tool, "start", tool_call_id="flights-original", match_arguments={"id": "owned"})
        updated = await invoke(tool, "start", tool_call_id="flights-original", match_arguments=selection)
        assert updated["watch_id"] == first["watch_id"]
        assert host._mcp_apps.observations.get(session_id, first["watch_id"]).match_arguments == selection


@pytest.mark.asyncio
async def test_takeover_waits_until_explicit_stop_without_a_separate_deadline(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch) as (host, _, _, backend, session_id, record):
        tool = host._sessions[session_id].agent.tools["mcp_app_followup"]
        target = next(t for t in backend.tools if t.remote_name == "model_only")
        target._mcp_descriptor["annotations"] = {"readOnlyHint": True}
        watch = await invoke(tool, "start", tool_call_id="flights-original")
        await host.ext_method("mcp/apps/view", request(session_id, viewId="view", open=True))
        await host.ext_method("mcp/apps/view", request(session_id, viewId="view", open=False))
        args = {"watch_id": watch["watch_id"], "query_name": "model_only", "arguments": {}, "poll_interval_seconds": 1}
        first = await invoke(tool, "query", **args)
        assert first["status"] == "changed"
        waiting = asyncio.create_task(invoke(tool, "query", **args))
        await asyncio.sleep(0.02)
        assert not waiting.done()
        await invoke(tool, "stop", watch_id=watch["watch_id"])
        assert (await asyncio.wait_for(waiting, 2))["status"] == "stopped"
        assert [item["name"] for item in calls(record)] == ["list_flights", "model_only"]


@pytest.mark.asyncio
async def test_reopening_card_during_takeover_wait_prevents_another_query(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch) as (host, _, _, backend, session_id, record):
        tool = host._sessions[session_id].agent.tools["mcp_app_followup"]
        target = next(t for t in backend.tools if t.remote_name == "model_only")
        target._mcp_descriptor["annotations"] = {"readOnlyHint": True}
        watch = await invoke(tool, "start", tool_call_id="flights-original")
        await host.ext_method("mcp/apps/view", request(session_id, viewId="view", open=True))
        await host.ext_method("mcp/apps/view", request(session_id, viewId="view", open=False))
        args = {"watch_id": watch["watch_id"], "query_name": "model_only", "arguments": {}, "poll_interval_seconds": 1}
        await invoke(tool, "query", **args)
        waiting = asyncio.create_task(invoke(tool, "query", **args))
        await asyncio.sleep(0.02)
        await host.ext_method("mcp/apps/view", request(session_id, viewId="new", open=True))
        assert (await asyncio.wait_for(waiting, 2))["status"] == "card_active"
        assert [item["name"] for item in calls(record)] == ["list_flights", "model_only"]


@pytest.mark.asyncio
async def test_wait_can_refine_change_fields_on_the_same_watch(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch) as (host, _, _, _, session_id, _):
        tool = host._sessions[session_id].agent.tools["mcp_app_followup"]
        registered = await invoke(tool, "start", tool_call_id="flights-original")
        watch = host._mcp_apps.observations.get(session_id, registered["watch_id"])
        host._mcp_apps.observations.observe(session_id, "flights-original", "refresh_flights", {},
                                            public_result().model_dump(mode="json", by_alias=True))
        await invoke(tool, "wait", watch_id=watch.id, compare_paths=["/status"])
        assert watch.compare_paths == ("/status",)


@pytest.mark.asyncio
async def test_optional_observation_failure_cannot_change_card_response_or_receipt(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch) as (host, _, _, _, session_id, record):
        def broken(*args, **kwargs):
            raise RuntimeError("optional observation unavailable")
        monkeypatch.setattr(host._mcp_apps.observations, "observe", broken)
        response = await host.ext_method("mcp/apps/call", request(session_id, interactionId="raw-result",
            name="refresh_flights", arguments={"previous": 0}))
        assert response["structuredContent"]["revision"] == 2
        log = host._sessions[session_id].agent.session_log
        receipt = next(event["data"] for event in reversed(list(log.events_of_type("mcp-app/interaction")))
                       if event["data"]["interactionId"] == "raw-result")
        assert receipt["status"] == "completed" and receipt["result"] == response
        assert len(calls(record)) == 2


@pytest.mark.asyncio
async def test_start_returns_cached_state_once_then_waits_for_a_real_change(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch) as (host, _, _, _, session_id, _):
        tool = host._sessions[session_id].agent.tools["mcp_app_followup"]
        store = host._mcp_apps.observations
        store.observe(session_id, "flights-original", "refresh_flights", {},
                      public_result().model_dump(mode="json", by_alias=True))
        started = await invoke(tool, "start", tool_call_id="flights-original", compare_paths=["/status"])
        assert started["observation"]["result"]["data"]["status"] == "running"
        pending = asyncio.create_task(invoke(tool, "wait", watch_id=started["watch_id"]))
        await asyncio.sleep(0.02)
        assert not pending.done()
        store.observe(session_id, "flights-original", "refresh_flights", {},
                      public_result("succeeded").model_dump(mode="json", by_alias=True))
        assert (await asyncio.wait_for(pending, 2))["observation"]["result"]["data"]["status"] == "succeeded"


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["start", "wait"])
async def test_received_independent_task_results_are_returned_together_once(tmp_path, monkeypatch, action):
    async with environment(tmp_path, monkeypatch) as (host, _, llm, backend, session_id, record):
        tool = host._sessions[session_id].agent.tools["mcp_app_followup"]
        started = await invoke(tool, "start", tool_call_id="flights-original", compare_paths=["/status"]) if action == "wait" else None
        async def query(name, arguments, **kwargs):
            task = "a" if arguments["previous"] == 0 else "b"
            value = public_result("succeeded").model_dump(mode="json", by_alias=True)
            value["content"][0]["text"] = json.dumps({"task_id": task, "status": "succeeded"})
            return types.CallToolResult.model_validate(value)
        monkeypatch.setattr(backend.session, "call_tool", query)
        for index in (0, 1):
            await host.ext_method("mcp/apps/call", request(session_id, interactionId=f"independent-{index}",
                name="refresh_flights", arguments={"previous": index}))
        receipt = await invoke(tool, action, **({"watch_id": started["watch_id"]} if started else
            {"tool_call_id": "flights-original", "compare_paths": ["/status"]}))
        observations = [receipt["observation"], *receipt["additional_observations"]]
        assert {item["result"]["data"]["task_id"] for item in observations} == {"a", "b"}
        assert "payload" not in json.dumps(receipt)
        assert len(llm.requests) == llm.initial_request_count
        assert [item["name"] for item in calls(record)] == ["list_flights"]
        store = host._mcp_apps.observations
        watch = store.get(session_id, receipt["watch_id"])
        assert store.consume_update(watch) is None
        pending = asyncio.create_task(invoke(tool, "wait", watch_id=watch.id))
        try:
            await asyncio.sleep(0.02)
            assert not pending.done()
            await invoke(tool, "stop", watch_id=watch.id)
            assert (await asyncio.wait_for(pending, 2))["status"] == "stopped"
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("interface_version", [1, 2])
async def test_independent_tasks_need_one_model_response_to_read_all_received_results(tmp_path, monkeypatch, interface_version):
    async with environment(tmp_path, monkeypatch, interface_version=interface_version) as (host, _, _, _, session_id, _):
        state = host._sessions[session_id]
        store = host._mcp_apps.observations
        for index, task in enumerate(("a", "b")):
            value = public_result("succeeded").model_dump(mode="json", by_alias=True)
            value["content"][0]["text"] = json.dumps({"task_id": task, "status": "succeeded"})
            store.observe(session_id, "flights-original", "get_task", {"task_id": task}, value, started_at=index + 1)
        seen = []
        class Model:
            model = "fixture-independent-tasks"
            max_output_tokens = 2048
            calls = 0

            async def generate_stream(self, messages, tools=None, **kwargs):
                self.calls += 1
                if self.calls == 1:
                    args = {"action": "start", "tool_call_id": "flights-original", "compare_paths": ["/status"]}
                elif self.calls == 2:
                    receipt = json.loads(next(m.content for m in reversed(messages) if m.tool_call_id == "independent-follow-1"))
                    values = [receipt["observation"], *receipt["additional_observations"]]
                    seen.extend(item["result"]["data"]["task_id"] for item in values)
                    assert set(seen) == {"a", "b"}
                    assert "payload" not in json.dumps(receipt)
                    args = {"action": "stop", "watch_id": receipt["watch_id"]}
                else:
                    yield StreamEvent(type="text", delta="Both tasks completed.")
                    yield StreamEvent(type="finish", finish_reason="stop")
                    return
                yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[ToolCall(
                    id=f"independent-follow-{self.calls}", type="function",
                    function=FunctionCall(name="mcp_app_followup", arguments=args),
                )])
        model = Model()
        state.agent.llm = model
        state.agent.max_steps = 5
        reply = await asyncio.wait_for(host.prompt(session_id, [{"type": "text", "text": "Report both task results"}]), 5)
        assert reply.field_meta["ok"] and model.calls == 3
        assert set(seen) == {"a", "b"}
        assert not store.watches


class FollowupLLM:
    model = "fixture-followup-model"
    max_output_tokens = 2048

    def __init__(self, early_final=False):
        self.requests = []
        self.waiting = asyncio.Event()
        self.early_final = early_final

    async def generate_stream(self, messages, tools=None, **kwargs):
        self.requests.append(deepcopy(messages))
        if self.early_final and len(self.requests) == 2:
            yield StreamEvent(type="text", delta="I will monitor in the background.")
            yield StreamEvent(type="finish", finish_reason="stop")
            return
        receipts = []
        for message in messages:
            if message.role == "tool" and str(message.tool_call_id).startswith("follow-"):
                receipts.append(json.loads(message.content))
        if not receipts:
            arguments = {"action": "start", "tool_call_id": "flights-original", "query_name": "refresh_flights",
                         "match_arguments": {"previous": 0}, "compare_paths": ["/status"]}
        elif receipts[-1]["status"] in {"stopped", "expired", "cancelled"}:
            yield StreamEvent(type="text", delta="Task follow-up finished.")
            yield StreamEvent(type="finish", finish_reason="stop")
            return
        else:
            state = receipts[-1].get("observation", {}).get("result", {}).get("data", {}).get("status")
            arguments = {"action": "stop" if state == "succeeded" else "wait", "watch_id": receipts[-1]["watch_id"]}
            if arguments["action"] == "wait":
                self.waiting.set()
        yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[ToolCall(
            id=f"follow-{len(self.requests)}", type="function",
            function=FunctionCall(name="mcp_app_followup", arguments=arguments),
        )])


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["terminal", "early-final", "cancel", "disconnect"])
@pytest.mark.parametrize("interface_version", [1, 2])
async def test_waiting_followup_allows_second_conversation_over_same_real_acp_connection(
    tmp_path, monkeypatch, outcome, interface_version,
):
    async with environment(tmp_path, monkeypatch, interface_version=interface_version) as (host, conn, _, backend, session_id, _):
        model = FollowupLLM(early_final=outcome == "early-final")
        state = host._sessions[session_id]
        state.agent.llm = model
        state.agent.max_steps = 12
        local, remote = socket.socketpair()
        client_reader, client_writer = await asyncio.open_connection(sock=local)
        agent_reader, agent_writer = await asyncio.open_connection(sock=remote)
        previous_connection = host._conn
        def bind(connection):
            host._conn = connection
            return host
        server = AgentSideConnection(bind, StdioTransport(agent_reader, agent_writer))
        client = ClientSideConnection(conn, StdioTransport(client_reader, client_writer))
        following = None
        try:
            following = asyncio.create_task(client.prompt(session_id, [{"type": "text", "text": "Follow this task"}]))
            await asyncio.wait_for(model.waiting.wait(), 5)
            peer = tmp_path / "peer"
            peer.mkdir()
            other = await asyncio.wait_for(client.new_session(str(peer)), 3)
            reply = await asyncio.wait_for(client.prompt(other.session_id, [{"type": "text", "text": "Reply now"}]), 3)
            assert reply.stop_reason == "end_turn"
            assert not following.done()
            if outcome in {"terminal", "early-final"}:
                async def query(*args, **kwargs):
                    return public_result("succeeded")
                monkeypatch.setattr(backend.session, "call_tool", query)
                response = await client.ext_method("mcp/apps/call", request(session_id,
                    interactionId="complete-task", name="refresh_flights", arguments={"previous": 0}))
                assert response["_meta"]["secret"] == "host-only-payload"
                finished = await asyncio.wait_for(following, 5)
                assert finished.stop_reason == "end_turn"
                assert "payload" not in str(model.requests)
            elif outcome == "cancel":
                await client.cancel(session_id)
                await asyncio.wait_for(following, 5)
            else:
                await client.close()
                await host.aclose()
                await asyncio.gather(following, return_exceptions=True)
            assert not any(w.session_id == session_id for w in host._mcp_apps.observations.watches.values())
        finally:
            if following is not None and not following.done():
                following.cancel()
                await asyncio.gather(following, return_exceptions=True)
            await client.close()
            await server.close()
            client_writer.close()
            agent_writer.close()
            await asyncio.gather(client_writer.wait_closed(), agent_writer.wait_closed())
            host._conn = previous_connection


@pytest.mark.asyncio
@pytest.mark.parametrize("initial_source", ["model_only", "refresh_flights"])
async def test_unchanged_takeover_results_wait_after_the_query_source_is_observed(tmp_path, monkeypatch, initial_source):
    async with environment(tmp_path, monkeypatch) as (host, _, _, backend, session_id, _):
        tool = host._sessions[session_id].agent.tools["mcp_app_followup"]
        target = next(t for t in backend.tools if t.remote_name == "model_only")
        target._mcp_descriptor["annotations"] = {"readOnlyHint": True}
        store = host._mcp_apps.observations
        store.observe(session_id, "flights-original", initial_source, {},
                      public_result().model_dump(mode="json", by_alias=True))
        started = await invoke(tool, "start", tool_call_id="flights-original", compare_paths=["/status"])
        await host.ext_method("mcp/apps/view", request(session_id, viewId="view", open=True))
        await host.ext_method("mcp/apps/view", request(session_id, viewId="view", open=False))
        calls = []
        async def query(name, arguments, **kwargs):
            calls.append(name)
            return public_result("running" if len(calls) == 1 else "succeeded", len(calls))
        monkeypatch.setattr(backend.session, "call_tool", query)
        waiting = asyncio.create_task(invoke(tool, "query", watch_id=started["watch_id"],
                                             query_name="model_only", arguments={}, poll_interval_seconds=1))
        if initial_source != "model_only":
            # A different tool is not proof of the same business task, even if
            # its status text matches. Deliver its first result exactly once.
            first = await asyncio.wait_for(waiting, 2)
            assert first["observation"]["tool_name"] == "model_only"
            assert first["observation"]["result"]["data"]["status"] == "running"
            waiting = asyncio.create_task(invoke(tool, "query", watch_id=started["watch_id"],
                                                 query_name="model_only", arguments={}, poll_interval_seconds=1))
        await asyncio.sleep(0.05)
        assert calls == ["model_only"] and not waiting.done()
        completed = await asyncio.wait_for(waiting, 3)
        assert completed["observation"]["result"]["data"]["status"] == "succeeded"
        assert calls == ["model_only", "model_only"]
        assert "payload" not in json.dumps(completed)


@pytest.mark.asyncio
async def test_changing_compare_paths_does_not_redeliver_state_or_drop_pending_changes(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch) as (host, _, _, _, session_id, _):
        tool = host._sessions[session_id].agent.tools["mcp_app_followup"]
        store = host._mcp_apps.observations
        def publish(state="running", timestamp=1):
            store.observe(session_id, "flights-original", "refresh_flights", {},
                          public_result(state, timestamp).model_dump(mode="json", by_alias=True))
        publish()
        started = await invoke(tool, "start", tool_call_id="flights-original")
        pending = asyncio.create_task(invoke(tool, "wait", watch_id=started["watch_id"], compare_paths=["/status"]))
        try:
            await asyncio.sleep(0.02)
            assert not pending.done()
            publish(timestamp=2)
            await asyncio.sleep(0.02)
            assert not pending.done()
            publish("succeeded", 3)
            assert (await asyncio.wait_for(pending, 2))["observation"]["result"]["data"]["status"] == "succeeded"
            # A second change received during model processing must survive a
            # later adjustment of comparison fields.
            publish("archived", 4)
            changed = await asyncio.wait_for(invoke(tool, "wait", watch_id=started["watch_id"],
                                                    compare_paths=["/status", "/timestamp"]), 2)
            assert changed["observation"]["result"]["data"]["status"] == "archived"
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("argument_size", [5000, 200_000])
async def test_large_valid_card_arguments_still_deliver_small_public_results(tmp_path, monkeypatch, argument_size):
    async with environment(tmp_path, monkeypatch) as (host, _, _, backend, session_id, _):
        target = next(t for t in backend.tools if t.remote_name == "refresh_flights")
        target._parameters = {"type": "object", "properties": {
            "previous": {"type": "integer"}, "read_context": {"type": "string"},
        }}
        async def query(*args, **kwargs):
            return public_result("succeeded")
        monkeypatch.setattr(backend.session, "call_tool", query)
        tool = host._sessions[session_id].agent.tools["mcp_app_followup"]
        started = await invoke(tool, "start", tool_call_id="flights-original", query_name="refresh_flights",
                               match_arguments={"previous": 0}, compare_paths=["/status"])
        pending = asyncio.create_task(invoke(tool, "wait", watch_id=started["watch_id"]))
        try:
            card = await host.ext_method("mcp/apps/call", request(session_id, interactionId="large-arguments",
                name="refresh_flights", arguments={"previous": 0, "read_context": "x" * argument_size}))
            assert json.loads(card["content"][0]["text"])["status"] == "succeeded"
            observed = await asyncio.wait_for(pending, 2)
            assert observed["observation"]["result"]["data"]["status"] == "succeeded"
            assert len(json.dumps(observed)) < 2000
            assert "read_context" not in json.dumps(observed)
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.asyncio
async def test_completed_card_result_is_delivered_even_if_transport_then_closes(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch) as (host, _, _, backend, session_id, _):
        tool = host._sessions[session_id].agent.tools["mcp_app_followup"]
        started = await invoke(tool, "start", tool_call_id="flights-original", query_name="refresh_flights")
        pending = asyncio.create_task(invoke(tool, "wait", watch_id=started["watch_id"]))
        try:
            await asyncio.sleep(0.02)
            async def query(*args, **kwargs):
                monkeypatch.setattr(backend, "session", None)
                return public_result("succeeded")
            monkeypatch.setattr(backend.session, "call_tool", query)
            card = await host.ext_method("mcp/apps/call", request(session_id, interactionId="completed-before-eof",
                name="refresh_flights", arguments={"previous": 0}))
            assert json.loads(card["content"][0]["text"])["status"] == "succeeded"
            assert (await asyncio.wait_for(pending, 2))["observation"]["result"]["data"]["status"] == "succeeded"
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.asyncio
async def test_passive_start_and_wait_need_no_live_connection_or_catalog(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch) as (host, _, _, backend, session_id, _):
        tool = host._sessions[session_id].agent.tools["mcp_app_followup"]
        store = host._mcp_apps.observations
        store.observe(session_id, "flights-original", "refresh_flights", {"previous": 0},
                      public_result("running").model_dump(mode="json", by_alias=True))
        await backend.disconnect()
        monkeypatch.setattr(mcp_loader, "_mcp_connections", [])
        mcp_loader.get_mcp_tool_catalog().clear()
        started = await invoke(tool, "start", tool_call_id="flights-original", query_name="refresh_flights",
                               match_arguments={"previous": 0})
        assert started["observation"]["result"]["data"]["status"] == "running"
        pending = asyncio.create_task(invoke(tool, "wait", watch_id=started["watch_id"]))
        try:
            await asyncio.sleep(0.02)
            assert not pending.done()
            await invoke(tool, "stop", watch_id=started["watch_id"])
            assert (await asyncio.wait_for(pending, 2))["status"] == "stopped"
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.asyncio
async def test_existing_watch_receives_card_results_after_real_mcp_reconnect(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch) as (host, _, _, backend, session_id, _):
        tool = host._sessions[session_id].agent.tools["mcp_app_followup"]
        await host.ext_method("mcp/apps/call", request(session_id, interactionId="before-reconnect",
            name="refresh_flights", arguments={"previous": 1}))
        started = await invoke(tool, "start", tool_call_id="flights-original", query_name="refresh_flights",
                               match_arguments={"previous": 1})
        original_identity = backend.server_identity
        pending = asyncio.create_task(invoke(tool, "wait", watch_id=started["watch_id"]))
        replacement = mcp_loader.MCPServerConnection(backend.name, command=backend.command,
            args=[str(FIXTURE)], env={"MCP_APPS_FIXTURE_PUBLIC_STATUS": "succeeded"}, connect_timeout=10)
        try:
            await asyncio.sleep(0.02)
            await backend.disconnect()
            monkeypatch.setattr(mcp_loader, "_mcp_connections", [replacement])
            mcp_loader._begin_mcp_connection(backend.name)
            assert await replacement.connect(), replacement.last_error
            mcp_loader._replace_server_catalog(replacement)
            assert replacement.server_identity != original_identity
            card = await host.ext_method("mcp/apps/call", request(session_id, interactionId="after-reconnect",
                name="refresh_flights", arguments={"previous": 1}))
            assert json.loads(card["content"][0]["text"])["status"] == "succeeded"
            observed = await asyncio.wait_for(pending, 2)
            assert observed["observation"]["result"]["data"]["status"] == "succeeded"
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            await replacement.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["reopen", "stop"])
async def test_card_lifecycle_event_interrupts_long_takeover_wait(tmp_path, monkeypatch, event):
    async with environment(tmp_path, monkeypatch) as (host, _, _, backend, session_id, _):
        tool = host._sessions[session_id].agent.tools["mcp_app_followup"]
        target = next(t for t in backend.tools if t.remote_name == "model_only")
        target._mcp_descriptor["annotations"] = {"readOnlyHint": True}
        started = await invoke(tool, "start", tool_call_id="flights-original")
        await host.ext_method("mcp/apps/view", request(session_id, viewId="first", open=True))
        await host.ext_method("mcp/apps/view", request(session_id, viewId="first", open=False))
        queries = []
        async def query(name, arguments, **kwargs):
            queries.append(name)
            return public_result("running")
        monkeypatch.setattr(backend.session, "call_tool", query)
        args = {"watch_id": started["watch_id"], "query_name": "model_only", "arguments": {},
                "poll_interval_seconds": 300}
        await invoke(tool, "query", **args)
        pending = asyncio.create_task(invoke(tool, "query", **args))
        try:
            await asyncio.sleep(0.02)
            assert not pending.done()
            if event == "reopen":
                await host.ext_method("mcp/apps/view", request(session_id, viewId="second", open=True))
            else:
                await invoke(tool, "stop", watch_id=started["watch_id"])
            receipt = await asyncio.wait_for(pending, 0.5)
            assert receipt["status"] == ("card_active" if event == "reopen" else "stopped")
            assert queries == ["model_only"]
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.asyncio
async def test_acp_cancel_interrupts_already_dispatched_takeover_query(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch) as (host, _, _, backend, session_id, _):
        state = host._sessions[session_id]
        tool = state.agent.tools["mcp_app_followup"]
        target = next(t for t in backend.tools if t.remote_name == "model_only")
        target._mcp_descriptor["annotations"] = {"readOnlyHint": True}
        started = await invoke(tool, "start", tool_call_id="flights-original")
        await host.ext_method("mcp/apps/view", request(session_id, viewId="view", open=True))
        await host.ext_method("mcp/apps/view", request(session_id, viewId="view", open=False))
        entered, interrupted = asyncio.Event(), asyncio.Event()
        release = asyncio.Event()
        async def blocked_query(*args, **kwargs):
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                interrupted.set()
                raise
            return public_result("running")
        monkeypatch.setattr(backend.session, "call_tool", blocked_query)
        class QueryLLM:
            model = "fixture-query-cancellation"
            max_output_tokens = 2048
            calls = 0

            async def generate_stream(self, messages, tools=None, **kwargs):
                self.calls += 1
                yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[ToolCall(
                    id="inflight-query", type="function", function=FunctionCall(name="mcp_app_followup", arguments={
                        "action": "query", "watch_id": started["watch_id"], "query_name": "model_only",
                        "arguments": {}, "poll_interval_seconds": 1,
                    }),
                )])
        model = QueryLLM()
        state.agent.llm = model
        following = asyncio.create_task(host.prompt(session_id, [{"type": "text", "text": "Follow this task"}]))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            await host.cancel(session_id)
            await asyncio.wait_for(interrupted.wait(), 2)
            assert (await asyncio.wait_for(following, 2)).stop_reason == "cancelled"
            assert model.calls == 1
            assert not any(w.session_id == session_id for w in host._mcp_apps.observations.watches.values())
        finally:
            release.set()
            if not following.done():
                following.cancel()
            await asyncio.gather(following, return_exceptions=True)
