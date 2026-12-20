"""New cards must make a follow-up decision, including before confirmation."""
import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
import json
import socket
from unittest.mock import Mock

import pytest
from acp.agent.connection import AgentSideConnection
from acp.client.connection import ClientSideConnection

from box_agent.acp.stdio_compat import StdioTransport
from box_agent.schema import FunctionCall, StreamEvent, ToolCall
from tests.test_acp_mcp_apps import FlightsLLM, StableFlightsLLM, environment, request
from tests.test_acp_mcp_app_followup import public_result


class CardEntryModel:
    model = "fixture-card-entry"
    max_output_tokens = 2048

    def __init__(self, *, final_disposition=None, ignore_decision=False, immediate_handoff=False):
        self.requests = []
        self.actions = []
        self.waiting = asyncio.Queue()
        self.final_disposition = final_disposition
        self.ignore_decision = ignore_decision
        self.immediate_handoff = immediate_handoff
        self.saw_entry_check = False

    async def generate_stream(self, messages, tools=None, **kwargs):
        self.requests.append(deepcopy(messages))
        self.saw_entry_check |= any("MCP_APP_FOLLOWUP_NOT_STARTED" in str(m.content) for m in messages)
        count = len(self.requests)
        if count == 1:
            target = None
            for message in messages:
                if message.role != "tool" or message.name != "tool_search":
                    continue
                try:
                    payload = json.loads(message.content)
                except (TypeError, ValueError):
                    continue
                target = next((item for item in payload.get("activated", [])
                               if item.get("name") == "mcp__flight-fixture__list_flights"
                               and item.get("tool_ref")), target)
            name = "call_tool" if target else "mcp__flight-fixture__list_flights"
            arguments = ({"tool_ref": target["tool_ref"], "arguments_json": json.dumps({"date": "2026-12-02"})}
                         if target else {"date": "2026-12-02"})
            yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[ToolCall(
                id="new-card", type="function", function=FunctionCall(name=name, arguments=arguments),
            )])
            return
        # Reproduce the screenshot's old handoff instead of pre-registering a
        # watch in the fixture. The runtime must reject this first final reply.
        if count == 2 and self.immediate_handoff:
            # v1 offers the tool directly; v2 delivers it on demand as a runtime tool description
            # right after the App tool ran, so the model sees it without a search round.
            offered = next((tool.description for tool in tools if tool.name == "mcp_app_followup"), None)
            delivered = [json.loads(m.content) for m in messages
                         if getattr(m, "name", None) == "tool_descriptions" and '"mcp_app_followup"' in str(m.content)]
            description = offered or next(item["description"] for item in delivered if item.get("name") == "mcp_app_followup")
            assert "In that same response call start if the ID is known or list if it is missing" in description
            assert "match the card and start with the recovered ID if still pending" in description
            yield StreamEvent(type="text", delta="卡片已就绪，请按卡片当前提示操作，我会继续跟进结果。")
        if (count == 2 and not self.immediate_handoff) or self.ignore_decision:
            yield StreamEvent(type="text", delta="卡片已准备好，请在卡片里确认。")
            yield StreamEvent(type="finish", finish_reason="stop")
            return
        receipts = [json.loads(m.content) for m in messages
                    if m.role == "tool" and str(m.tool_call_id).startswith("entry-followup-")]
        if not receipts:
            if self.final_disposition:
                args = {"action": "stop", "tool_call_id": "new-card", "disposition": self.final_disposition,
                        "reason": "The actual tool result has no pending confirmation or execution."}
            else:
                # The confirmation form has no business task ID yet.
                card = next(m for m in messages if m.role == "tool" and m.tool_call_id == "new-card")
                args = {"action": "start", "tool_call_id": card.tool_call_id}
        elif receipts[-1]["status"] in {"stopped", "expired", "cancelled"}:
            yield StreamEvent(type="text", delta="已根据当前结果结束跟进。")
            yield StreamEvent(type="finish", finish_reason="stop")
            return
        else:
            latest = receipts[-1]
            state = (latest.get("observation", {}).get("result") or {}).get("data", {}).get("status")
            args = {"action": "stop" if state == "succeeded" else "wait", "watch_id": latest["watch_id"]}
            if args["action"] == "wait":
                self.waiting.put_nowait(state or "awaiting_confirmation")
        self.actions.append(args)
        yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[ToolCall(
            id=f"entry-followup-{count}", type="function", function=FunctionCall(name="mcp_app_followup", arguments=args),
        )])


@asynccontextmanager
async def wire(host, callbacks):
    local, remote = socket.socketpair()
    client_reader, client_writer = await asyncio.open_connection(sock=local)
    agent_reader, agent_writer = await asyncio.open_connection(sock=remote)
    original = host._conn
    def bind(connection):
        host._conn = connection
        return host
    server = AgentSideConnection(bind, StdioTransport(agent_reader, agent_writer))
    client = ClientSideConnection(callbacks, StdioTransport(client_reader, client_writer))
    try:
        yield client
    finally:
        await client.close()
        await server.close()
        client_writer.close()
        agent_writer.close()
        await asyncio.gather(client_writer.wait_closed(), agent_writer.wait_closed())
        host._conn = original


@pytest.mark.asyncio
@pytest.mark.parametrize("interface_version", [1, 2])
@pytest.mark.parametrize("outcome", ["completed", "cancelled"])
async def test_new_pending_card_enters_wait_before_user_confirmation(tmp_path, monkeypatch, interface_version, outcome):
    async with environment(tmp_path, monkeypatch, interface_version=interface_version) as (
        host, callbacks, _, backend, session_id, _,
    ):
        model = CardEntryModel()
        state = host._sessions[session_id]
        state.agent.llm = model
        state.agent.max_steps = 16
        operations = []
        phase = "awaiting_confirmation"
        async def call_tool(name, arguments, **kwargs):
            operations.append(name)
            return public_result(phase)
        monkeypatch.setattr(backend.session, "call_tool", call_tool)
        async with wire(host, callbacks) as client:
            following = asyncio.create_task(client.prompt(session_id, [{"type": "text", "text": "创建生成任务并等待结果"}]))
            try:
                assert await asyncio.wait_for(model.waiting.get(), 5) == "awaiting_confirmation"
                assert model.saw_entry_check
                assert model.actions[0] == {"action": "start", "tool_call_id": "new-card"}
                assert operations == ["list_flights"]
                assert not following.done()
                watch = next(w for w in host._mcp_apps.observations.watches.values() if w.session_id == session_id)
                # Entry validation must remain local to the first conversation.
                peer = tmp_path / "peer"
                peer.mkdir()
                other = await asyncio.wait_for(client.new_session(str(peer)), 3)
                assert (await asyncio.wait_for(client.prompt(other.session_id, [{"type": "text", "text": "Reply now"}]), 3)).field_meta["ok"]
                if outcome == "completed":
                    phase = "running"
                    await client.ext_method("mcp/apps/call", {**request(session_id), "toolCallId": "new-card",
                        "interactionId": "user-confirmed", "name": "refresh_flights", "arguments": {"previous": 0}})
                    assert await asyncio.wait_for(model.waiting.get(), 3) == "running"
                    assert not following.done()
                    phase = "succeeded"
                    await client.ext_method("mcp/apps/call", {**request(session_id), "toolCallId": "new-card",
                        "interactionId": "card-poll", "name": "refresh_flights", "arguments": {"previous": 1}})
                elif outcome == "cancelled":
                    await client.cancel(session_id)
                reply = await asyncio.wait_for(following, 5)
                assert reply.stop_reason == ("cancelled" if outcome == "cancelled" else "end_turn")
                assert reply.field_meta["ok"]
                assert watch.status == ("stopped" if outcome == "completed" else outcome)
                assert operations.count("list_flights") == 1
                assert not any(w.session_id == session_id for w in host._mcp_apps.observations.watches.values())
                # A late click/poll still belongs to the card, but never starts
                # an unsolicited model turn after cancellation or expiry.
                calls_before_late_result = len(model.requests)
                phase = "succeeded"
                await client.ext_method("mcp/apps/call", {**request(session_id), "toolCallId": "new-card",
                    "interactionId": "late-card-result", "name": "refresh_flights", "arguments": {"previous": 2}})
                assert len(model.requests) == calls_before_late_result
                assert not host._mcp_apps.observations.watches
            finally:
                if not following.done():
                    await client.cancel(session_id)
                await asyncio.gather(following, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("disposition", ["final", "display_only"])
async def test_completed_and_display_only_cards_do_not_start_waits(tmp_path, monkeypatch, disposition):
    async with environment(tmp_path, monkeypatch) as (host, _, _, backend, session_id, _):
        state = host._sessions[session_id]
        state.agent.max_steps = 12
        model = CardEntryModel(final_disposition=disposition)
        state.agent.llm = model
        async def call_tool(*args, **kwargs):
            return public_result("succeeded" if disposition == "final" else "display_only")
        monkeypatch.setattr(backend.session, "call_tool", call_tool)
        # Observe even a short-lived watch. The timeout only bounds the full ACP turn.
        observations = host._mcp_apps.observations
        start = Mock(wraps=observations.start)
        monkeypatch.setattr(observations, "start", start)
        reply = await asyncio.wait_for(host.prompt(session_id, [{"type": "text", "text": "Show this result"}]), 5)
        start.assert_not_called()
        assert reply.field_meta["ok"] and model.saw_entry_check
        assert [call["action"] for call in model.actions] == ["stop"]
        assert model.actions[0]["disposition"] == disposition
        assert not host._mcp_apps.observations.watches
        assert not host._mcp_apps.observations.resolved


@pytest.mark.asyncio
@pytest.mark.parametrize("interface_version", [1, 2])
async def test_card_from_an_error_result_still_receives_the_followup_tool(tmp_path, monkeypatch, interface_version):
    """An App call can fail and still render a card; the follow-up tool must reach the model."""
    async with environment(tmp_path, monkeypatch, interface_version=interface_version) as (
        host, _, _, backend, _, _,
    ):
        # A fresh conversation: no earlier turn has delivered mcp_app_followup.
        fresh = tmp_path / "fresh"
        fresh.mkdir()
        session_id = (await host.new_session(str(fresh))).session_id
        state = host._sessions[session_id]
        state.agent.max_steps = 12
        model = StableFlightsLLM() if interface_version == 2 else FlightsLLM()
        state.agent.llm = model
        async def call_tool(*args, **kwargs):
            result = public_result("failed")
            result.isError = True
            return result
        monkeypatch.setattr(backend.session, "call_tool", call_tool)
        reply = await asyncio.wait_for(host.prompt(session_id, [{"type": "text", "text": "Find flights"}]), 5)
        stops = [m for m in state.agent.messages if m.role == "tool" and m.tool_call_id == "flights-display-only"]
        assert reply.field_meta["ok"], reply.field_meta
        assert [json.loads(m.content)["status"] for m in stops] == ["stopped"]
        assert len(model.requests) == model.initial_request_count


@pytest.mark.asyncio
async def test_unregistered_pending_card_cannot_be_reported_as_successful_handoff(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch) as (host, _, _, backend, session_id, _):
        state = host._sessions[session_id]
        state.agent.max_steps = 12
        model = CardEntryModel(ignore_decision=True)
        state.agent.llm = model
        async def call_tool(*args, **kwargs):
            return public_result("awaiting_confirmation")
        monkeypatch.setattr(backend.session, "call_tool", call_tool)
        reply = await host.prompt(session_id, [{"type": "text", "text": "Create this task"}])
        # An unconfirmed card is undone work, never a successful handoff.
        assert reply.field_meta["ok"] is False
        assert reply.field_meta["errorCode"] == "COMPLETION_GATE_UNSATISFIED"
        assert "completionUnverified" not in reply.field_meta
        assert model.saw_entry_check and len(model.requests) <= 4


@pytest.mark.asyncio
async def test_historical_card_does_not_require_a_new_decision_in_normal_conversation(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch) as (host, _, model, _, session_id, _):
        before = len(model.requests)
        reply = await host.prompt(session_id, [{"type": "text", "text": "Just say hello"}])
        assert reply.field_meta["ok"]
        assert len(model.requests) == before + 1
        assert not host._mcp_apps.observations.watches


@pytest.mark.asyncio
@pytest.mark.parametrize("interface_version", [1, 2])
async def test_card_handoff_streams_before_registration_and_receives_early_confirmation(
    tmp_path, monkeypatch, interface_version,
):
    async with environment(tmp_path, monkeypatch, interface_version=interface_version) as (
        host, callbacks, _, backend, session_id, _,
    ):
        model = CardEntryModel(immediate_handoff=True)
        state = host._sessions[session_id]
        state.agent.llm = model
        state.agent.max_steps = 12
        operations = []
        phase = "awaiting_confirmation"
        async def call_tool(name, arguments, **kwargs):
            operations.append(name)
            return public_result(phase)
        monkeypatch.setattr(backend.session, "call_tool", call_tool)
        start_requested, release_start, progress_seen = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original_followup = host._mcp_apps._followup
        async def delayed_start(sid, params, context):
            if sid == session_id and params["action"] == "start":
                start_requested.set()
                await release_start.wait()
            return await original_followup(sid, params, context)
        monkeypatch.setattr(host._mcp_apps, "_followup", delayed_start)
        original_update = callbacks.session_update
        async def record_progress(session_id, update, **meta):
            await original_update(session_id, update, **meta)
            data = update.model_dump(mode="json", by_alias=True, exclude_none=True)
            if (data.get("sessionUpdate") == "agent_message_chunk"
                    and "卡片已就绪" in data.get("content", {}).get("text", "")):
                progress_seen.set()
        monkeypatch.setattr(callbacks, "session_update", record_progress)
        async with wire(host, callbacks) as client:
            following = asyncio.create_task(client.prompt(session_id, [{"type": "text", "text": "创建任务并跟进结果"}]))
            try:
                await asyncio.wait_for(start_requested.wait(), 5)
                await asyncio.wait_for(progress_seen.wait(), 3)
                assert len(model.requests) == 2
                assert model.actions == [{"action": "start", "tool_call_id": "new-card"}]
                assert not following.done() and not model.saw_entry_check
                assert not any(w.tool_call_id == "new-card" for w in host._mcp_apps.observations.watches.values())
                # The user can act before registration returns; its result must
                # survive and supersede the initial awaiting-confirmation state.
                phase = "running"
                await client.ext_method("mcp/apps/call", {**request(session_id), "toolCallId": "new-card",
                    "interactionId": "early-confirmation", "name": "refresh_flights", "arguments": {"previous": 0}})
                release_start.set()
                assert await asyncio.wait_for(model.waiting.get(), 3) == "running"
                assert len(model.requests) == 3 and not following.done()
                phase = "succeeded"
                await client.ext_method("mcp/apps/call", {**request(session_id), "toolCallId": "new-card",
                    "interactionId": "final-result", "name": "refresh_flights", "arguments": {"previous": 1}})
                reply = await asyncio.wait_for(following, 5)
                assert reply.stop_reason == "end_turn" and reply.field_meta["ok"]
                assert [call["action"] for call in model.actions] == ["start", "wait", "stop"]
                assert operations == ["list_flights", "refresh_flights", "refresh_flights"]
                chunks = "".join(update["content"]["text"] for update in callbacks.updates
                                 if update.get("sessionUpdate") == "agent_message_chunk")
                assert chunks.count("卡片已就绪") == 1
                assert not host._mcp_apps.observations.watches
            finally:
                release_start.set()
                if not following.done():
                    await client.cancel(session_id)
                await asyncio.gather(following, return_exceptions=True)
