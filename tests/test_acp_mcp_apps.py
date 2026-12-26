"""MCP Apps retain host-only data and run UI callbacks without model turns."""
import asyncio
from contextlib import ExitStack, asynccontextmanager
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import socket
import sys
import threading
from types import SimpleNamespace

import pytest
from acp import PROTOCOL_VERSION, RequestError
from mcp import types
from mcp.shared.exceptions import McpError

from box_agent.acp import BoxACPAgent
from box_agent.acp.mcp_apps import McpAppsACP, SNAPSHOT_EVENT, INTERACTION_EVENT
from box_agent.config import Config, AgentConfig, LLMConfig, ToolsConfig, MCPConfig
from box_agent.kernel.hook_types import BeforeToolDecision
from box_agent.plugins.descriptors import PluginDescriptor
from box_agent.plugins.hooks import HookProviderPort, HookSpec
from box_agent.schema import StreamEvent, ToolCall, FunctionCall
from box_agent.tools import mcp_loader
from box_agent.tools.base import Tool
from box_agent.tools.completion_checks import CompletionContext, CompletionIssue
from box_agent.tools.mcp_apps import set_mcp_apps_host_capability
from box_agent.tools.mcp_sources import McpConfigSource, ResolvedMcpServer
from box_agent.tools.skill_tool import GetSkillTool

FIXTURE = Path(__file__).parent / "fixtures" / "mcp_apps_server.py"


class Connection:
    def __init__(self):
        self.updates = []
        self.notifications = []

    async def ext_notification(self, method, params):
        self.notifications.append((method, params))

    async def session_update(self, session_id, update, **meta):
        self.updates.append(update.model_dump(mode="json", by_alias=True, exclude_none=True))


class FlightsLLM:
    model = "fixture-model"
    max_output_tokens = 2048
    initial_request_count = 3

    def __init__(self):
        self.requests = []
        self.offered_descriptions = []

    async def generate_stream(self, messages, tools=None, **kwargs):
        self.requests.append(deepcopy(messages))
        self.offered_descriptions.append({tool.name: tool.description for tool in tools or []})
        if len(self.requests) == 1:
            yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[
                ToolCall(id="flights-original", type="function", function=FunctionCall(
                    name="list_flights", arguments={"date": "2026-11-20"}))])
        elif len(self.requests) == 2:
            yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[
                ToolCall(id="flights-display-only", type="function", function=FunctionCall(
                    name="mcp_app_followup", arguments={"action": "stop", "tool_call_id": "flights-original",
                        "disposition": "display_only", "reason": "The requested flight list is already returned; no booking was requested."}))])
        else:
            yield StreamEvent(type="text", delta="Found flights.")
            yield StreamEvent(type="finish", finish_reason="stop")


class StableFlightsLLM(FlightsLLM):
    initial_request_count = 4

    async def generate_stream(self, messages, tools=None, **kwargs):
        self.requests.append(deepcopy(messages))
        self.offered_descriptions.append({tool.name: tool.description for tool in tools or []})
        if len(self.requests) == 1:
            call = ToolCall(id="discover-flights", type="function", function=FunctionCall(
                name="tool_search", arguments={"tool_names": ["mcp__flight-fixture__list_flights"]}))
        elif len(self.requests) == 2:
            message = next(m for m in messages if m.role == 'tool' and m.tool_call_id == 'discover-flights')
            target = next(row for row in json.loads(message.content)['activated'] if row['name'] == 'mcp__flight-fixture__list_flights')
            call = ToolCall(id="flights-original", type="function", function=FunctionCall(
                name="call_tool", arguments={"tool_ref": target['tool_ref'],
                                             "arguments_json": json.dumps({"date": "2026-11-20"})}))
        elif len(self.requests) == 3:
            call = ToolCall(id="flights-display-only", type="function", function=FunctionCall(
                name="mcp_app_followup", arguments={"action": "stop", "tool_call_id": "flights-original",
                    "disposition": "display_only", "reason": "The requested flight list is already returned; no booking was requested."}))
        else:
            yield StreamEvent(type="text", delta="Found flights.")
            yield StreamEvent(type="finish", finish_reason="stop")
            return
        yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[call])


@asynccontextmanager
async def environment(tmp_path, monkeypatch, *, interface_version=1, exit_after_tool=None, standard_definition=None):
    conn, llm = Connection(), (StableFlightsLLM() if interface_version == 2 else FlightsLLM())
    config = Config(llm=LLMConfig(api_key="test"),
        agent=AgentConfig(workspace_dir=str(tmp_path), max_steps=4, tool_interface_version=interface_version),
        tools=ToolsConfig(enable_sub_agent=False, mcp=MCPConfig(deferred_loading_enabled=False)))
    host = BoxACPAgent(conn, config, llm, [], "system")
    response = await host.initialize(PROTOCOL_VERSION)
    assert "mcp_apps" not in (response.field_meta or {})
    record = tmp_path / "fixture-calls.jsonl"
    env = {"MCP_APPS_FIXTURE_LOG": str(record)}
    if exit_after_tool:
        env["MCP_APPS_FIXTURE_EXIT_AFTER_TOOL"] = exit_after_tool
    backend = mcp_loader.MCPServerConnection("flight-fixture", command=sys.executable,
        args=[str(FIXTURE)], env=env, connect_timeout=10)
    backend.standard_definition = standard_definition
    monkeypatch.setattr(mcp_loader, "_mcp_connections", [backend])
    monkeypatch.setattr(mcp_loader, "_mcp_status", {})
    monkeypatch.setattr(mcp_loader, "_mcp_connection_epochs", {})
    monkeypatch.setattr(mcp_loader, "_mcp_status", {})
    if standard_definition is not None:
        # Plugin launches check both the registered definition and epoch before opening stdio.
        monkeypatch.setattr(mcp_loader, "_mcp_server_definitions", {backend.name: standard_definition})
        monkeypatch.setattr(mcp_loader, "_mcp_sources", (
            McpConfigSource(standard_definition.owner, Path(standard_definition.source_path)),
        ))
        backend._app_epoch = mcp_loader._begin_mcp_connection(backend.name)
    catalog = mcp_loader.get_mcp_tool_catalog()
    catalog.clear()
    try:
        assert await backend.connect(), backend.last_error
        mcp_loader._replace_server_catalog(backend)
        host._base_tools = [tool for tool in backend.tools if "model" in tool.mcp_visibility]
        session = await host.new_session(str(tmp_path))
        session_id = session.session_id
        await host.prompt(session_id, [{"type": "text", "text": "Find flights"}], turnId="initial-turn")
        yield host, conn, llm, backend, session_id, record
    finally:
        await host.aclose()
        await backend.disconnect()
        catalog.clear()
        set_mcp_apps_host_capability(False)


def request(session_id, **kwargs):
    return {"sessionId": session_id, "toolCallId": "flights-original", **kwargs}


def calls(record):
    return [json.loads(line) for line in record.read_text().splitlines()]


@pytest.mark.asyncio
@pytest.mark.parametrize('failure,expected', [
    ('rpc', 'MCP_APP_UNAVAILABLE'),
    ('validation', 'MCP_APP_UNAVAILABLE'),
    ('http401', 'APP_AUTH_REQUIRED'),
    ('logging_failure', 'APP_AUTH_REQUIRED'),
    ('timeout', 'MCP_APP_REQUEST_TIMEOUT'),
    ('unexpected', 'MCP_APP_UNAVAILABLE'),
])
async def test_resource_failure_logs_codes_and_stack_without_private_payloads(
    tmp_path, monkeypatch, caplog, capsys, failure, expected,
):
    from hashlib import sha256
    import httpx

    async with environment(tmp_path, monkeypatch) as (host, conn, llm, backend, session_id, record):
        secret = 'PRIVATE-CREDENTIAL-AND-CARD-CONTENT'
        uri = f'ui://user:{secret}@flight-fixture/{secret}?token={secret}#{secret}'

        async def read(resource_uri):
            assert resource_uri == uri
            if failure == 'rpc':
                raise McpError(types.ErrorData(code=-32603, message=secret,
                                              data={'authorization': secret, 'html': secret}))
            if failure == 'validation':
                return types.ReadResourceResult.model_validate({'contents': secret})
            if failure in {'http401', 'logging_failure'}:
                req = httpx.Request('POST', f'https://user:{secret}@fixture.invalid/mcp?token={secret}',
                                    headers={'Authorization': f'Bearer {secret}'})
                response = httpx.Response(401, request=req, text=secret)
                raise httpx.HTTPStatusError(secret, request=req, response=response)
            if failure == 'timeout':
                raise TimeoutError(secret)
            raise ValueError(secret)

        monkeypatch.setattr(backend.session, 'read_resource', read)
        if failure == 'logging_failure':
            from box_agent.acp.mcp_apps import log
            def unavailable(*args, **kwargs):
                raise OSError('Diagnostic sink unavailable')
            monkeypatch.setattr(log, 'warning', unavailable)
        caplog.clear()
        with pytest.raises(RequestError, match=expected):
            await host.ext_method('mcp/apps/resource', request(session_id, uri=uri))
        entries = [item for item in caplog.records
                   if item.name == 'box_agent.acp.mcp_apps'
                   and item.getMessage().startswith('MCP App resource read failed ')]
        if failure == 'logging_failure':
            assert entries == []
            assert len(calls(record)) == 1 and len(llm.requests) == llm.initial_request_count
            return
        assert len(entries) == 1
        entry = entries[0]
        message = entry.getMessage()
        assert secret not in message and uri not in message
        assert entry.exc_info is None and entry.stack_info is None
        payload = json.loads(message.removeprefix('MCP App resource read failed '))
        assert payload['session_id'] == session_id
        assert payload['tool_call_id'] == 'flights-original'
        assert payload['server_name'] == 'flight-fixture'
        assert payload['tool_name'] == 'list_flights'
        assert payload['resource_uri_hash'] == sha256(uri.encode()).hexdigest()
        assert payload['payload_redacted'] is True
        assert payload['initial_ui'] is False and payload['fallback'] is False
        errors = payload['errors']
        assert any(frame['function'] == 'read' for error in errors for frame in error['frames'])
        if failure == 'rpc':
            assert errors[0]['mcp_code'] == -32603
        elif failure == 'validation':
            assert errors[0]['type'].endswith('.ValidationError')
            assert errors[0]['validation_types'] == ['list_type']
        elif failure == 'http401':
            assert errors[0]['app_code'] == 'APP_AUTH_REQUIRED'
            assert errors[1]['http_status'] == 401
        else:
            assert errors[0]['type'] == f'builtins.{"TimeoutError" if failure == "timeout" else "ValueError"}'
        assert 'MCP App resource read failed' not in capsys.readouterr().out
        assert len(calls(record)) == 1 and len(llm.requests) == llm.initial_request_count


@pytest.mark.asyncio
@pytest.mark.parametrize('cancelled', [False, True])
async def test_resource_success_and_cancellation_do_not_log_failure(tmp_path, monkeypatch, caplog, cancelled):
    async with environment(tmp_path, monkeypatch) as (host, conn, llm, backend, session_id, record):
        snapshot = await host.ext_method('mcp/apps/snapshot', request(session_id))
        if cancelled:
            async def read(uri):
                raise asyncio.CancelledError()
            monkeypatch.setattr(backend.session, 'read_resource', read)
        caplog.clear()
        if cancelled:
            with pytest.raises(asyncio.CancelledError):
                await host.ext_method('mcp/apps/resource', request(session_id, uri=snapshot['resourceUri']))
        else:
            result = await host.ext_method('mcp/apps/resource', request(session_id, uri=snapshot['resourceUri']))
            assert result['contents'][0]['uri'] == snapshot['resourceUri']
        assert not any('MCP App resource read failed' in item.getMessage() for item in caplog.records)
        assert len(calls(record)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("interface_version", [1, 2])
async def test_app_workflow_guidance_reaches_model_without_changing_card_result(
    tmp_path, monkeypatch, interface_version,
):
    from box_agent.tools.mcp_apps import MCP_APP_MODEL_GUIDANCE
    async with environment(tmp_path, monkeypatch, interface_version=interface_version) as (
        host, conn, llm, backend, session_id, record,
    ):
        if interface_version == 1:
            description = llm.offered_descriptions[0]['mcp__flight-fixture__list_flights']
        else:
            discovery = next(m for m in llm.requests[1] if m.tool_call_id == 'discover-flights')
            payload = json.loads(discovery.content)
            description = payload['activated'][0]['description']
            assert payload['mcp_server_instructions'] == [{
                'server_name': 'flight-fixture', 'source': 'mcp_server',
                'instructions': 'Flight fixture service instructions.',
            }]
        assert MCP_APP_MODEL_GUIDANCE in description
        guidance = ' '.join(description.split())
        assert 'register the card' in guidance
        assert '30-second' not in guidance
        assert '5 seconds apart' not in guidance
        assert 'Actually wait between checks using an available tool' not in guidance
        assert 'Do not repeat transient request statuses' in guidance
        assert 'quoted prices, fees, credits, request parameters or prompt details during handoff' in guidance
        assert 'Report verified outcomes and answer explicit user questions' in guidance
        observation = next(m for m in llm.requests[-1] if m.role == 'tool' and m.tool_call_id == 'flights-original')
        assert observation.content == '125 flights available.'
        snapshot = await host.ext_method('mcp/apps/snapshot', request(session_id))
        assert snapshot['serverName'] == 'flight-fixture'
        assert snapshot['result']['content'] == [{'type': 'text', 'text': '125 flights available.'}]
        assert MCP_APP_MODEL_GUIDANCE not in snapshot['tool']['description']
        assert 'not-for-model-context' not in str(llm.requests)
        assert all('mcp__flight-fixture__refresh_flights' not in offered for offered in llm.offered_descriptions)
        assert [item['name'] for item in calls(record)] == ['list_flights']


@pytest.mark.asyncio
async def test_real_stdio_app_roundtrip_keeps_complete_data_out_of_model_and_refreshes_once(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch) as (host, conn, llm, backend, session_id, record):
        markers = [u['_meta']['mcpApp'] for u in conn.updates if u.get('_meta', {}).get('mcpApp')]
        assert markers == [{"version": 1, "resourceUri": "ui://flight-fixture/search.html", "title": "Flight search"}]
        snapshot = await host.ext_method("mcp/apps/snapshot", request(session_id))
        assert len(snapshot['result']['structuredContent']['flights']) == 125
        assert snapshot['arguments'] == {"date": "2026-11-20"}
        assert snapshot['result']['_meta']['fixtureViewOnly'] == "not-for-model-context"
        state = host._sessions[session_id]
        model_history = json.dumps([m.model_dump() for m in state.agent.messages])
        assert "not-for-model-context" not in model_history
        assert "Cathay Pacific" not in model_history
        assert "not-for-model-context" not in json.dumps(conn.updates)
        resource = await host.ext_method("mcp/apps/resource", request(session_id,
            uri=snapshot['resourceUri']))
        assert resource['contents'][0]['mimeType'] == 'text/html;profile=mcp-app'
        assert resource['contents'][0]['_meta']['ui']['csp']['connectDomains'] == []
        args = request(session_id, interactionId="refresh-1",
                       name="refresh_flights", arguments={"previous": 1})
        first = await host.ext_method("mcp/apps/call", args)
        second = await host.ext_method("mcp/apps/call", args)
        assert first == second
        assert first['structuredContent']['revision'] == 2
        assert [item['name'] for item in calls(record)] == ['list_flights', 'refresh_flights']
        assert len(llm.requests) == llm.initial_request_count
        assert any(event['type'] == SNAPSHOT_EVENT and event['ignorable'] for event in state.agent.session_log.events)
        interactions = [e for e in state.agent.session_log.events if e['type'] == INTERACTION_EVENT]
        assert [e['data']['status'] for e in interactions] == ['started', 'completed']
        assert [m.tool_call_id for m in state.agent.messages if m.role == 'tool'] == [
            'flights-original', 'flights-display-only',
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize("active_turn", [False, True], ids=["idle", "active"])
@pytest.mark.parametrize("policy", ["hook-deny", "hook-modify", "capability"])
async def test_app_call_uses_hooks_independently_of_model_completion_gates(
    tmp_path, monkeypatch, policy, active_turn,
):
    async with environment(tmp_path, monkeypatch) as (host, _, llm, _, session_id, record):
        agent = host._sessions[session_id].agent
        await host.ext_method("mcp/apps/snapshot", request(session_id))
        hook_calls = []
        gate_calls = []
        restored_gates = []

        async def before(context):
            expected_session = (
                agent.active_tool_run_context.hook_context.session_id if active_turn else session_id
            )
            assert context.session_id == expected_session
            assert context.payload["tool_name"] == "mcp__flight-fixture__refresh_flights"
            hook_calls.append(context.tool_call_id)
            if policy == "hook-deny":
                return BeforeToolDecision.deny("Fixture policy denies refresh", "TEST_DENIED")
            return BeforeToolDecision.modify({"previous": 8})

        class Hooks:
            def get_hooks(self):
                return (HookSpec("app-policy", ("tool.before_execution",), "before_tool", before),)

        class Gate:
            async def check_invocation(self, name, arguments):
                gate_calls.append(name)
                return CompletionIssue("TEST_GATE_DENIED", "Fixture capability denies model execution")

            async def check(self):
                return None

        class GateOwner(Tool):
            name = "fixture_guard"
            description = "Owns a fixture capability gate."
            parameters = {"type": "object", "properties": {}}

            async def execute(self):
                pytest.fail("Gate owner should not execute")

            async def create_completion_gate(self, context):
                return Gate()

            async def restore_completion_gate(self, context, state):
                assert state == {"fixture": True}
                restored_gates.append(state)
                return Gate()

        if policy == "capability":
            owner = agent.tools[GateOwner.name] = GateOwner()
            if not active_turn:
                agent.session_log.append("completion.paused", {
                    "version": 1, "checks": {owner.name: {"fixture": True}},
                }, ignorable=True)
                agent.session_log.flush()
        else:
            agent._plugins = (PluginDescriptor("fixture.app-policy", "1.0.0", (HookProviderPort,), Hooks),)

        entered, release = asyncio.Event(), asyncio.Event()
        prompt_task = None
        if active_turn:
            async def hold_model(messages, tools=None, **kwargs):
                entered.set()
                await release.wait()
                yield StreamEvent(type="text", delta="Done.")
                yield StreamEvent(type="finish", finish_reason="stop")

            monkeypatch.setattr(llm, "generate_stream", hold_model)
            prompt_task = asyncio.create_task(host.prompt(session_id, [{"type": "text", "text": "Wait"}]))
        try:
            if active_turn:
                await asyncio.wait_for(entered.wait(), timeout=5)
                assert agent.active_tool_run_context is not None
            params = request(
                session_id, interactionId="app-policy-check",
                name="refresh_flights", arguments={"previous": 1},
            )
            if policy == "hook-deny":
                with pytest.raises(RequestError, match="MCP_APP_TOOL_DENIED"):
                    await host.ext_method("mcp/apps/call", params)
            else:
                result = await host.ext_method("mcp/apps/call", params)
                assert result["structuredContent"]["revision"] == 2
                assert calls(record)[-1]["arguments"] == {"previous": 8 if policy == "hook-modify" else 1}
            assert len(calls(record)) == (1 if policy == "hook-deny" else 2)
            assert gate_calls == restored_gates == []
            assert hook_calls == ([] if policy == "capability" else ["app-policy-check"])
        finally:
            release.set()
            if prompt_task is not None:
                await asyncio.wait_for(prompt_task, timeout=5)

        if policy == "capability":
            target = next(tool for tool in agent.tools.values()
                          if getattr(tool, "remote_name", None) == "list_flights")
            sent_call = False

            async def model_call(messages, tools=None, **kwargs):
                nonlocal sent_call
                if not sent_call:
                    sent_call = True
                    yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[
                        ToolCall(id="model-gated-call", type="function", function=FunctionCall(
                            name=target.name, arguments={"date": "2026-11-20"}))])
                else:
                    yield StreamEvent(type="text", delta="The tool was denied.")
                    yield StreamEvent(type="finish", finish_reason="stop")

            monkeypatch.setattr(llm, "generate_stream", model_call)
            await host.prompt(session_id, [{"type": "text", "text": "Find flights again"}])
            assert gate_calls == [target.name]
            assert len(calls(record)) == 2
            assert any(message.tool_call_id == "model-gated-call" and "TEST_GATE_DENIED" in str(message.content)
                       for message in agent.messages if message.role == "tool")


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_checkpoint", [False, True], ids=["skill-checkpoint", "invalid-checkpoint"])
@pytest.mark.parametrize("reload_session", [False, True], ids=["live", "reloaded"])
async def test_app_call_after_user_decision_keeps_model_checkpoint_and_history(
    tmp_path, monkeypatch, invalid_checkpoint, reload_session,
):
    async with environment(tmp_path, monkeypatch, interface_version=2) as (host, _, llm, _, session_id, record):
        agent = host._sessions[session_id].agent
        reader = GetSkillTool(agent.skill_runtime.loader)
        decision = agent.tools["request_user_decision"]
        agent.tools[reader.name] = reader

        async def pause(messages, tools=None, **kwargs):
            llm.requests.append(deepcopy(messages))
            yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[
                ToolCall(id="choose-scope", type="function", function=FunctionCall(
                    name=decision.name, arguments={
                        "decision_kind": "delivery_scope", "question": "Which flights should I compare?",
                        "options": [{"id": "direct", "label": "Direct flights"},
                                    {"id": "all", "label": "All flights"}],
                    }))])

        monkeypatch.setattr(llm, "generate_stream", pause)
        response = await host.prompt(session_id, [{"type": "text", "text": "Help me choose a scope"}],
                                     turnId="waiting-turn")
        assert response.field_meta["lastStopReason"] == "waiting_for_user"
        assert agent.active_tool_run_context is None
        paused = list(agent.session_log.events_of_type("completion.paused"))
        assert paused and "write_file" in paused[-1]["data"]["checks"]
        assert "get_skill" not in paused[-1]["data"]["checks"]
        # Reproduce a pre-retirement pause. A standalone app call must leave
        # migration (including rejection of damaged state) to the model turn.
        checkpoint = deepcopy(paused[-1]["data"])
        checkpoint["checks"]["get_skill"] = {
            "version": 1, "deferred": {}, "work_attempted": True, "recovering": ["flights"],
        }
        if invalid_checkpoint:
            checkpoint["version"] = 99
        agent.session_log.append("completion.paused", checkpoint, ignorable=True)
        agent.session_log.flush()
        checkpoint_before = deepcopy(checkpoint)
        if reload_session:
            await host.load_session(str(tmp_path), session_id)
            agent = host._sessions[session_id].agent
        history_before = [message.model_dump() for message in agent.messages]
        model_calls = len(llm.requests)
        params = request(session_id, interactionId="while-waiting", name="refresh_flights", arguments={"previous": 1})
        result = await host.ext_method("mcp/apps/call", params)
        assert result["structuredContent"]["revision"] == 2
        assert await host.ext_method("mcp/apps/call", params) == result
        assert [item["name"] for item in calls(record)] == ["list_flights", "refresh_flights"]
        assert len(llm.requests) == model_calls
        assert [message.model_dump() for message in agent.messages] == history_before
        assert list(agent.session_log.events_of_type("completion.paused"))[-1]["data"] == checkpoint_before


@pytest.mark.asyncio
async def test_app_call_with_unavailable_hooks_returns_unavailable(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch) as (host, _, _, _, session_id, record):
        @asynccontextmanager
        async def unavailable_hooks(_):
            yield SimpleNamespace(context=None)

        monkeypatch.setattr("box_agent.acp.mcp_apps.standalone_tool_hooks", unavailable_hooks)
        with pytest.raises(RequestError, match="MCP_APP_UNAVAILABLE") as error:
            await host.ext_method("mcp/apps/call", request(session_id, interactionId="unavailable-hooks",
                                  name="refresh_flights", arguments={"previous": 1}))
        assert error.value.data == {"code": "MCP_APP_UNAVAILABLE"}
        assert [item["name"] for item in calls(record)] == ["list_flights"]


@pytest.mark.asyncio
async def test_app_call_waits_for_current_turn_authorization_context(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch) as (host, _, _, _, session_id, record):
        await host.ext_method("mcp/apps/snapshot", request(session_id))
        reserved, proceed = asyncio.Event(), asyncio.Event()
        run_prompt = host._prompt_for_session
        params = request(session_id, interactionId="during-preparation", name="refresh_flights",
                         arguments={"previous": 1})

        async def hold_preparation(*args, **kwargs):
            reserved.set()
            await proceed.wait()
            return await run_prompt(*args, **kwargs)

        monkeypatch.setattr(host, "_prompt_for_session", hold_preparation)
        task = asyncio.create_task(host.prompt(session_id, [{"type": "text", "text": "Wait"}]))
        try:
            await asyncio.wait_for(reserved.wait(), timeout=5)
            state = host._sessions[session_id]
            assert state._prompt_in_progress and state.agent.active_tool_run_context is None
            with pytest.raises(RequestError, match="MCP_APP_SESSION_BUSY"):
                await host.ext_method("mcp/apps/call", params)
            assert len(calls(record)) == 1
        finally:
            proceed.set()
            await asyncio.wait_for(task, timeout=5)
        assert (await host.ext_method("mcp/apps/call", params))["structuredContent"]["revision"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["set", "clear"])
async def test_accepted_credential_change_revokes_app_binding_before_reconnect(
    tmp_path, monkeypatch, operation,
):
    async with environment(tmp_path, monkeypatch) as (host, _, _, backend, session_id, record):
        snapshot = await host.ext_method("mcp/apps/snapshot", request(session_id))
        ref = "fixture-credential"
        definition = ResolvedMcpServer(
            name=backend.name, config={"credentialRef": ref}, owner="connector", config_id="fixture",
            connector_id="fixture", connector_name="Fixture", source_path="<fixture>", fingerprint="fixture",
        )
        monkeypatch.setattr(mcp_loader, "_mcp_server_definitions", {backend.name: definition})
        monkeypatch.setattr(mcp_loader, "_mcp_runtime_credentials", {ref: {"X-Tenant": "old"}})
        monkeypatch.setattr(mcp_loader, "_mcp_runtime_credential_versions", {})
        credential = {"credentialRef": ref}
        if operation == "set":
            credential["headers"] = {"X-Tenant": "new"}
        result = await host.ext_method(f"mcp/credential/{operation}", credential)
        assert result == {"success": True, "affectedServers": [backend.name]}
        assert backend.session is not None
        for method, extra in (
            ("snapshot", {}),
            ("resource", {"uri": snapshot["resourceUri"]}),
            ("call", {"interactionId": "after-revoke",
                      "name": "refresh_flights", "arguments": {"previous": 1}}),
        ):
            expected = "APP_SERVER_UNAVAILABLE" if method == "snapshot" else "APP_SERVER_CHANGED"
            with pytest.raises(RequestError, match=expected):
                await host.ext_method(f"mcp/apps/{method}", request(session_id, **extra))
        assert len(calls(record)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["revoked", "catalog", "connection", "eof-after-reply", "revoked-after-eof"])
async def test_app_reply_checks_its_original_binding_and_preserves_its_receipt(tmp_path, monkeypatch, change):
    async with environment(tmp_path, monkeypatch) as (host, _, llm, backend, session_id, record):
        await host.ext_method("mcp/apps/snapshot", request(session_id))
        result_received, send_reply = asyncio.Event(), asyncio.Event()
        remote_call = backend.session.call_tool
        replacement = None
        replacement_log = tmp_path / "replacement-calls.jsonl"

        async def hold_reply(*args, **kwargs):
            result = await remote_call(*args, **kwargs)
            result_received.set()
            await send_reply.wait()
            return result

        monkeypatch.setattr(backend.session, "call_tool", hold_reply)
        params = request(session_id, interactionId="changed-before-reply",
                         name="refresh_flights", arguments={"previous": 1})
        pending = asyncio.create_task(host.ext_method("mcp/apps/call", params))
        try:
            await asyncio.wait_for(result_received.wait(), timeout=5)
            if change == "revoked":
                mcp_loader._begin_mcp_connection(backend.name)
            elif change == "catalog":
                mcp_loader._replace_server_catalog(backend)
            elif change in {"eof-after-reply", "revoked-after-eof"}:
                backend._invalidate_session("transport closed after the reply")
                if change == "revoked-after-eof":
                    mcp_loader._begin_mcp_connection(backend.name)
            else:
                await backend.disconnect()
                replacement = mcp_loader.MCPServerConnection(backend.name, command=backend.command,
                    args=backend.args, env={"MCP_APPS_FIXTURE_LOG": str(replacement_log)}, connect_timeout=10)
                monkeypatch.setattr(mcp_loader, "_mcp_connections", [replacement])
                mcp_loader._begin_mcp_connection(backend.name)
                assert await replacement.connect(), replacement.last_error
                mcp_loader._replace_server_catalog(replacement)
            send_reply.set()
            if change == "eof-after-reply":
                assert (await asyncio.wait_for(pending, timeout=5))["structuredContent"]["revision"] == 2
                await backend.disconnect()
                assert await backend.connect()
                mcp_loader._replace_server_catalog(backend)
            else:
                expected = "APP_SERVER_CHANGED" if change in {"revoked", "revoked-after-eof"} else "APP_BINDING_EXPIRED"
                with pytest.raises(RequestError, match=expected):
                    await asyncio.wait_for(pending, timeout=5)
            log = host._sessions[session_id].agent.session_log
            receipts = [event["data"] for event in log.events_of_type(INTERACTION_EVENT)]
            assert [item["status"] for item in receipts] == ["started", "completed"]
            completed = receipts[-1]["result"]
            assert completed["structuredContent"]["revision"] == 2
            assert [item["name"] for item in calls(record)] == ["list_flights", "refresh_flights"]

            if change == "revoked-after-eof":
                await backend.disconnect()
                assert await backend.connect()
            if change in {"revoked", "revoked-after-eof"}:
                mcp_loader._replace_server_catalog(backend)
            # A new request may recover the completed receipt on the current
            # connection, including after reload, without repeating the write.
            for reload in (False, True):
                if reload:
                    await host.load_session(str(tmp_path), session_id)
                assert await host.ext_method("mcp/apps/call", params) == completed
                assert [item["name"] for item in calls(record)] == ["list_flights", "refresh_flights"]
                assert not replacement_log.exists()
            assert len(llm.requests) == llm.initial_request_count
        finally:
            send_reply.set()
            await asyncio.gather(pending, return_exceptions=True)
            if replacement is not None:
                await replacement.disconnect()


@pytest.fixture
def standard_flights():
    return ResolvedMcpServer(
        name="flight-fixture", config={}, owner="standard-plugin", config_id="standard-plugin:flight-fixture",
        connector_id=None, connector_name=None, source_path="<fixture>", fingerprint="a" * 64,
        standard_package={"id": "travel", "version": "1.1.0", "slots": [
            {"type": "aux_pane", "tool": "list_flights", "title": "Flights"}]},
    )


@pytest.mark.asyncio
async def test_reactivated_standard_card_returns_only_opted_in_read_only_history(
    tmp_path, monkeypatch, standard_flights,
):
    async with environment(tmp_path, monkeypatch, standard_definition=standard_flights) as (
        host, _, _, backend, session_id, record,
    ):
        params = request(session_id, allowReadOnly=True)
        original = await host.ext_method("mcp/apps/snapshot", request(session_id))
        assert original["standardPlugin"] == {
            "id": "travel", "version": "1.1.0", "server": "flight-fixture", "tool": "list_flights"}
        assert original["auxPane"] is True and not {"standardBinding", "standardSource"} & original.keys()
        assert await host.ext_method("mcp/apps/snapshot", params) == original

        backend.standard_definition = replace(standard_flights, fingerprint="b" * 64)
        await host.load_session(str(tmp_path), session_id)
        for flag in (False, 1, "true"):
            with pytest.raises(RequestError, match="APP_SERVER_CHANGED"):
                await host.ext_method("mcp/apps/snapshot", request(session_id, allowReadOnly=flag))

        def unexpected_reconnect(*args, **kwargs):
            pytest.fail("reading saved results must not reconnect to the replacement")

        monkeypatch.setattr(mcp_loader, "reconnect_mcp_server", unexpected_reconnect)
        for extra in ({}, {"retryConnection": True}):
            restored = await host.ext_method("mcp/apps/snapshot", {**params, **extra})
            assert restored == {**original, "readOnly": True}
        for method, denied in [
            ("snapshot", request(session_id)),
            ("resource", {**params, "uri": original["resourceUri"]}),
            ("call", {**params, "interactionId": "retry", "name": "refresh_flights", "arguments": {"previous": 1}}),
        ]:
            with pytest.raises(RequestError, match="APP_SERVER_CHANGED"):
                await host.ext_method("mcp/apps/" + method, denied)
        assert [entry["name"] for entry in calls(record)] == ["list_flights"]


@pytest.mark.asyncio
async def test_read_only_history_requires_authorized_current_standard_binding(
    tmp_path, monkeypatch, standard_flights,
):
    async with environment(tmp_path, monkeypatch, standard_definition=standard_flights) as (
        host, _, _, backend, session_id, _,
    ):
        params = request(session_id, allowReadOnly=True)
        replacement = replace(standard_flights, fingerprint="b" * 64)
        for other in (None, {"id": "unrelated"}, {"version": "2.0.0"}):
            backend.standard_definition = None if other is None else replace(
                replacement, standard_package={**standard_flights.standard_package, **other},
            )
            with pytest.raises(RequestError, match="APP_SERVER_CHANGED"):
                await host.ext_method("mcp/apps/snapshot", params)
        for invalid in ("!", "b" * 63, "B" * 64, "x" * 64):
            backend.standard_definition = replace(replacement, fingerprint=invalid)
            with pytest.raises(RequestError, match="APP_SERVER_CHANGED"):
                await host.ext_method("mcp/apps/snapshot", params)
        backend.standard_definition = replacement
        with monkeypatch.context() as other_source:
            other_source.setattr(mcp_loader, "_mcp_sources", (McpConfigSource("standard-plugin", Path("other")),))
            with pytest.raises(RequestError, match="APP_SERVER_CHANGED"):
                await host.ext_method("mcp/apps/snapshot", params)
        with pytest.raises(RequestError, match="MCP_APP_INVALID_REQUEST"):
            await host.ext_method("mcp/apps/snapshot", {**params, "connectorContext": {}})
        monkeypatch.setattr(backend, "connector_id", "travel")
        with pytest.raises(RequestError, match="APP_CONNECTOR_DISABLED"):
            await host.ext_method("mcp/apps/snapshot", params)
        monkeypatch.setattr(backend, "connector_id", None)
        mcp_loader._begin_mcp_connection(backend.name)
        with pytest.raises(RequestError, match="APP_SERVER_UNAVAILABLE"):
            await host.ext_method("mcp/apps/snapshot", params)
        await backend.disconnect()
        with pytest.raises(RequestError, match="APP_SERVER_UNAVAILABLE"):
            await host.ext_method("mcp/apps/snapshot", params)


@pytest.mark.asyncio
async def test_read_only_history_requires_valid_saved_marker_binding_and_unique_call(
    tmp_path, monkeypatch, standard_flights,
):
    async with environment(tmp_path, monkeypatch, standard_definition=standard_flights) as (
        host, _, _, backend, session_id, _,
    ):
        params = request(session_id, allowReadOnly=True)
        backend.standard_definition = replace(standard_flights, fingerprint="b" * 64)
        with pytest.raises(RequestError, match="MCP_APP_SESSION_UNAVAILABLE"):
            await host.ext_method("mcp/apps/snapshot", {**params, "sessionId": "missing"})
        with pytest.raises(RequestError, match="MCP_APP_SNAPSHOT_UNAVAILABLE"):
            await host.ext_method("mcp/apps/snapshot", {**params, "toolCallId": "missing"})
        log = host._sessions[session_id].agent.session_log
        saved = next(iter(log.events_of_type(SNAPSHOT_EVENT)))["data"]
        marker = saved["standardPlugin"]
        for invalid in [
            {"standardPlugin": None}, {"standardPlugin": {}}, {"standardPlugin": {**marker, "id": " "}},
            {"standardPlugin": {**marker, "version": 1}}, {"standardPlugin": {**marker, "server": "other"}},
            {"standardPlugin": {**marker, "tool": "refresh_flights"}},
            {"standardBinding": None}, {"standardBinding": " "}, {"standardBinding": 1},
            {"standardBinding": "!"}, {"standardBinding": "c" * 64},
            {"standardSource": "user"}, {"standardSource": "0" * 64},
        ]:
            log.append(SNAPSHOT_EVENT, {**saved, **invalid}, ignorable=True)
            with pytest.raises(RequestError, match="APP_SERVER_CHANGED"):
                await host.ext_method("mcp/apps/snapshot", params)
        log.append(SNAPSHOT_EVENT, saved, ignorable=True)
        log.append("tool/call", {"callId": saved["toolCallId"]})
        with pytest.raises(RequestError, match="MCP_APP_SNAPSHOT_UNAVAILABLE"):
            await host.ext_method("mcp/apps/snapshot", params)


@pytest.mark.asyncio
async def test_history_recovers_snapshot_and_resources_without_running_tools(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch) as (host, conn, llm, backend, session_id, record):
        original = await host.ext_method('mcp/apps/snapshot', request(session_id))
        conn.updates.clear()
        await host.load_session(str(tmp_path), session_id)
        assert len(calls(record)) == 1
        assert len(llm.requests) == llm.initial_request_count
        assert any(u.get('_meta', {}).get('mcpApp') for u in conn.updates)
        restored = await host.ext_method('mcp/apps/snapshot', request(session_id))
        assert restored['result'] == original['result']
        assert restored == original
        resource = await host.ext_method('mcp/apps/resource', request(session_id, uri=original['resourceUri']))
        assert resource['contents'][0]['uri'] == original['resourceUri']
        host._sessions[session_id].agent.session_log.append('surface/reset', {})
        with pytest.raises(RequestError, match='MCP_APP_SNAPSHOT_UNAVAILABLE'):
            await host.ext_method('mcp/apps/snapshot', request(session_id))
        assert len(calls(record)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('error_data', ['uri', None, {}])
@pytest.mark.parametrize('missing_code,missing_message', [
    (None, None),
    (-32002, 'Resource not found'),
    (-32602, 'Resource not found'),
    (-32602, '未知卡片资源'),
    (-32602, 'リソースが見つかりません'),
])
async def test_history_restores_old_resource_or_current_ui_without_rewriting_snapshot(
    tmp_path, monkeypatch, missing_code, missing_message, error_data,
):
    async with environment(tmp_path, monkeypatch) as (host, conn, llm, backend, session_id, record):
        original = await host.ext_method('mcp/apps/snapshot', request(session_id))
        tool = next(t for t in backend.tools if t.remote_name == 'list_flights')
        current_uri = 'ui://new-flight-pages/v2.html'
        tool.mcp_ui_resource_uri = current_uri
        mcp_loader._replace_server_catalog(backend)
        snapshot = original
        events = deepcopy(host._sessions[session_id].agent.session_log.events)
        seen = []
        async def read(uri):
            seen.append(uri)
            if missing_code is not None and uri == original['resourceUri']:
                raise McpError(types.ErrorData(code=missing_code, message=missing_message,
                                              data={'uri': uri} if error_data == 'uri' else error_data))
            return types.ReadResourceResult.model_validate({
                'resolvedResourceUri': 'ui://untrusted/override.html',
                'contents': [{'uri': uri, 'mimeType': 'text/html;profile=mcp-app',
                              'text': '<p>Restored</p>', '_meta': {'ui': {'csp': {'connectDomains': []}}}}],
            })
        monkeypatch.setattr(backend.session, 'read_resource', read)
        result = await host.ext_method('mcp/apps/resource', request(
            session_id, uri=snapshot['resourceUri']))
        selected_uri = current_uri if missing_code is not None else original['resourceUri']
        assert seen == [original['resourceUri']] + ([current_uri] if missing_code is not None else [])
        assert result['resolvedResourceUri'] == selected_uri
        assert result['contents'][0]['uri'] == selected_uri
        assert host._sessions[session_id].agent.session_log.events == events
        assert (await host.ext_method('mcp/apps/snapshot', request(session_id))) == snapshot
        assert len(calls(record)) == 1
        assert len(llm.requests) == llm.initial_request_count


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['auth', 'timeout', 'invalid', 'empty', 'http401', 'http403', 'http404',
                                     'invalid_parameters', 'forbidden_uri', 'both_missing'])
async def test_history_resource_fallback_preserves_other_failures(tmp_path, monkeypatch, caplog, failure):
    import httpx
    async with environment(tmp_path, monkeypatch) as (host, conn, llm, backend, session_id, record):
        tool = next(t for t in backend.tools if t.remote_name == 'list_flights')
        tool.mcp_ui_resource_uri = 'ui://flight-fixture/v2.html'
        snapshot = await host.ext_method('mcp/apps/snapshot', request(session_id))
        seen = []
        async def read(uri):
            seen.append(uri)
            if failure == 'timeout':
                raise TimeoutError()
            if failure.startswith('http'):
                response = httpx.Response(int(failure[4:]), request=httpx.Request('POST', 'https://fixture.invalid/mcp'))
                raise httpx.HTTPStatusError('Endpoint missing', request=response.request, response=response)
            if failure == 'empty':
                return types.ReadResourceResult(contents=[])
            if failure == 'invalid':
                return types.ReadResourceResult(contents=[types.TextResourceContents(
                    uri=uri, mimeType='text/plain', text='Not an App')])
            if failure in {'invalid_parameters', 'forbidden_uri'}:
                raise McpError(types.ErrorData(
                    code=-32602,
                    message='Invalid resource parameters: locale is required' if failure == 'invalid_parameters' else 'URI forbidden',
                    data={'uri': uri, **({'parameter': 'locale'} if failure == 'invalid_parameters'
                                         else {'reason': 'forbidden'})},
                ))
            raise McpError(types.ErrorData(code=-32002 if failure == 'both_missing' else -32000,
                                          message='Resource not found' if failure == 'both_missing' else 'Unauthorized'))
        monkeypatch.setattr(backend.session, 'read_resource', read)
        expected = {'timeout': 'MCP_APP_REQUEST_TIMEOUT', 'invalid': 'APP_RESOURCE_INVALID',
                    'http401': 'APP_AUTH_REQUIRED', 'http403': 'APP_AUTH_REQUIRED',
                    'empty': 'APP_RESOURCE_INVALID', 'both_missing': 'APP_RESOURCE_NOT_FOUND'}.get(failure, 'MCP_APP_UNAVAILABLE')
        with pytest.raises(RequestError, match=expected):
            await host.ext_method('mcp/apps/resource', request(
                session_id, uri=snapshot['resourceUri']))
        assert seen == [snapshot['resourceUri']] + ([tool.mcp_ui_resource_uri] if failure == 'both_missing' else [])
        if failure == 'both_missing':
            failures = [json.loads(item.getMessage().removeprefix('MCP App resource read failed '))
                        for item in caplog.records if item.name == 'box_agent.acp.mcp_apps'
                        and item.getMessage().startswith('MCP App resource read failed ')]
            assert [item['fallback'] for item in failures] == [False, True]
            assert all(item['initial_ui'] for item in failures)
            assert failures[0]['resource_uri_hash'] != failures[1]['resource_uri_hash']
            assert all(item['errors'][1]['mcp_code'] == -32002 for item in failures)
        assert len(calls(record)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('error_data', ['uri', None, {}], ids=['uri-only', 'no-data', 'empty-data'])
async def test_history_keeps_resource_parameter_error_when_replacement_page_exists(
    tmp_path, monkeypatch, error_data,
):
    async with environment(tmp_path, monkeypatch) as (host, _, _, backend, session_id, record):
        entry = (await host.ext_method('mcp/apps/snapshot', request(session_id)))['resourceUri']
        tool = next(t for t in backend.tools if t.remote_name == 'list_flights')
        tool.mcp_ui_resource_uri = 'ui://flight-fixture/new.html'
        mcp_loader._replace_server_catalog(backend)
        seen = []

        async def read(uri):
            seen.append(uri)
            if uri == entry:
                raise McpError(types.ErrorData(
                    code=-32602, message='Invalid resource parameters: locale is required',
                    data={'uri': uri} if error_data == 'uri' else error_data,
                ))
            return types.ReadResourceResult.model_validate({'contents': [{
                'uri': uri, 'mimeType': 'text/html;profile=mcp-app', 'text': '<p>New page</p>',
                '_meta': {'ui': {}},
            }]})

        monkeypatch.setattr(backend.session, 'read_resource', read)
        with pytest.raises(RequestError, match='MCP_APP_UNAVAILABLE'):
            await host.ext_method('mcp/apps/resource', request(session_id, uri=entry))
        assert seen == [entry]
        assert len(calls(record)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('resource_case', ['unchanged_ui', 'non_entry', 'tool_removed', 'no_ui', 'both_invalid'])
async def test_bare_invalid_params_only_retries_a_changed_historical_ui(tmp_path, monkeypatch, resource_case):
    async with environment(tmp_path, monkeypatch) as (host, conn, llm, backend, session_id, record):
        snapshot = await host.ext_method('mcp/apps/snapshot', request(session_id))
        tool = next(t for t in backend.tools if t.remote_name == 'list_flights')
        current_uri = 'ui://flight-fixture/v2.html'
        if resource_case != 'unchanged_ui':
            tool.mcp_ui_resource_uri = current_uri
        if resource_case == 'tool_removed':
            backend.tools.remove(tool)
        elif resource_case == 'no_ui':
            tool.mcp_ui_resource_uri = None
        mcp_loader._replace_server_catalog(backend)
        uri = 'flight://details/missing' if resource_case == 'non_entry' else snapshot['resourceUri']
        seen = []
        async def read(resource_uri):
            seen.append(resource_uri)
            raise McpError(types.ErrorData(code=-32602, message='未知卡片资源'))
        monkeypatch.setattr(backend.session, 'read_resource', read)
        with pytest.raises(RequestError, match='MCP_APP_UNAVAILABLE'):
            await host.ext_method('mcp/apps/resource', request(session_id, uri=uri))
        assert seen == [uri] + ([current_uri] if resource_case == 'both_invalid' else [])
        assert len(calls(record)) == 1
        assert len(llm.requests) == llm.initial_request_count


@pytest.mark.asyncio
@pytest.mark.parametrize('missing_code', [-32002, -32602])
@pytest.mark.parametrize('change', ['connection', 'history', 'server'])
async def test_history_fallback_rechecks_request_connection_before_reading_new_page(
    tmp_path, monkeypatch, change, missing_code,
):
    async with environment(tmp_path, monkeypatch) as (host, conn, llm, backend, session_id, record):
        tool = next(t for t in backend.tools if t.remote_name == 'list_flights')
        tool.mcp_ui_resource_uri = 'ui://flight-fixture/v2.html'
        snapshot = await host.ext_method('mcp/apps/snapshot', request(session_id))
        seen = []
        async def read(uri):
            seen.append(uri)
            if change == 'connection':
                mcp_loader._replace_server_catalog(backend)
            elif change == 'server':
                backend.server_identity = 'other-server'
            else:
                host._sessions[session_id].agent.session_log.append('surface/reset', {})
            raise McpError(types.ErrorData(code=missing_code, message='未知卡片资源'))
        monkeypatch.setattr(backend.session, 'read_resource', read)
        expected = {'connection': 'APP_BINDING_EXPIRED', 'history': 'MCP_APP_SNAPSHOT_UNAVAILABLE',
                    'server': 'APP_SERVER_CHANGED'}[change]
        with pytest.raises(RequestError, match=expected):
            await host.ext_method('mcp/apps/resource', request(
                session_id, uri=snapshot['resourceUri']))
        assert seen == [snapshot['resourceUri']]
        assert len(calls(record)) == 1


@pytest.mark.asyncio
async def test_acp_enables_apps_without_host_capability_negotiation(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch) as (host, conn, llm, backend, session_id, record):
        assert backend.apps_enabled is True
        assert any(u.get('_meta', {}).get('mcpApp') for u in conn.updates)
        snapshot = await host.ext_method('mcp/apps/snapshot', request(session_id))
        assert snapshot['version'] == 1
        assert len(calls(record)) == 1


@pytest.mark.asyncio
async def test_app_calls_reject_cross_session_resources_visibility_and_changed_requests(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch) as (host, conn, llm, backend, session_id, record):
        snapshot = await host.ext_method('mcp/apps/snapshot', request(session_id))
        peer = await host.new_session(str(tmp_path))
        with pytest.raises(RequestError, match='MCP_APP_SNAPSHOT_UNAVAILABLE'):
            await host.ext_method('mcp/apps/snapshot', request(peer.session_id))
        with pytest.raises(RequestError, match='MCP_APP_UNAVAILABLE'):
            await host.ext_method('mcp/apps/resource', request(session_id, uri='ui://other/private'))
        with pytest.raises(RequestError, match='APP_TOOL_NOT_ALLOWED'):
            await host.ext_method('mcp/apps/call', request(session_id, interactionId='forbidden', name='model_only', arguments={}))
        invalid = await host.ext_method('mcp/apps/call', request(session_id, interactionId='bad-arguments', name='refresh_flights', arguments={'previous': 'not-an-integer'}))
        assert invalid['isError'] is True
        assert len(calls(record)) == 1
        valid = request(session_id, interactionId='refresh-1', name='refresh_flights', arguments={'previous': 1})
        await host.ext_method('mcp/apps/call', valid)
        with pytest.raises(RequestError, match='MCP_APP_INTERACTION_CONFLICT'):
            await host.ext_method('mcp/apps/call', {**valid, 'arguments': {'previous': 2}})
        mcp_loader._replace_server_catalog(backend)
        resource = await host.ext_method('mcp/apps/resource', request(session_id, uri=snapshot['resourceUri']))
        assert resource['contents'][0]['uri'] == snapshot['resourceUri']
        assert len(calls(record)) == 2


@pytest.mark.asyncio
async def test_cancel_only_the_named_app_interaction_without_cancelling_conversation(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch) as (host, conn, llm, backend, session_id, record):
        await host.ext_method('mcp/apps/snapshot', request(session_id))
        entered = asyncio.Event()
        async def waiting(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()
        monkeypatch.setattr(mcp_loader, 'call_mcp_app_tool', waiting)
        params = request(session_id, interactionId='wait-1',
                         name='refresh_flights', arguments={'previous': 1})
        pending = asyncio.create_task(host.ext_method('mcp/apps/call', params))
        await asyncio.wait_for(entered.wait(), 2)
        assert await host.ext_method('mcp/apps/cancel', {'sessionId': session_id, 'interactionId': 'other'}) == {'cancelled': False}
        assert await host.ext_method('mcp/apps/cancel', {
            'sessionId': session_id, 'interactionId': 'wait-1', '_meta': {'org': []},
        }) == {'cancelled': True}
        with pytest.raises(RequestError, match='MCP_APP_OUTCOME_UNKNOWN'):
            await pending
        assert not host._sessions[session_id].cancelled
        with pytest.raises(RequestError, match='MCP_APP_OUTCOME_UNKNOWN'):
            await host.ext_method('mcp/apps/call', params)
        assert len(calls(record)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("meta", [{"org": "app-team"}, {"org": None}, {}])
async def test_app_tool_execution_uses_request_org_and_defaults_to_personal(tmp_path, monkeypatch, meta):
    from box_agent.auth import current_request_org

    async with environment(tmp_path, monkeypatch) as (host, _, _, _, session_id, record):
        await host.ext_method('mcp/apps/snapshot', request(session_id))
        seen = []
        original = mcp_loader.call_mcp_app_tool

        async def invoke(*args, **kwargs):
            seen.append(current_request_org())
            return await original(*args, **kwargs)

        monkeypatch.setattr(mcp_loader, 'call_mcp_app_tool', invoke)
        await host.ext_method('mcp/apps/call', request(session_id,
            interactionId='org-test', name='refresh_flights',
            arguments={'previous': 1}, _meta=meta))
        assert seen == [meta.get('org') or '']
        assert len(calls(record)) == 2
        assert current_request_org() is None


@pytest.mark.asyncio
async def test_app_call_and_cancel_admitted_together_return_a_terminal_receipt(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch) as (host, _, _, _, session_id, record):
        await host.ext_method("mcp/apps/snapshot", request(session_id))
        params = request(session_id, interactionId="cancel-on-admission",
                         name="refresh_flights", arguments={"previous": 1})
        # Both requests are ready before the new interaction task first runs.
        call, cancel = await asyncio.gather(
            host.ext_method("mcp/apps/call", params),
            host.ext_method("mcp/apps/cancel", {"sessionId": session_id, "interactionId": params["interactionId"]}),
            return_exceptions=True,
        )
        assert cancel == {"cancelled": True}
        assert isinstance(call, RequestError) and call.data == {"code": "MCP_APP_OUTCOME_UNKNOWN"}
        await host.load_session(str(tmp_path), session_id)
        await host.ext_method("mcp/apps/snapshot", request(session_id))
        with pytest.raises(RequestError, match="MCP_APP_OUTCOME_UNKNOWN"):
            await host.ext_method("mcp/apps/call", params)
        assert [item["name"] for item in calls(record)] == ["list_flights"]


@pytest.mark.asyncio
@pytest.mark.parametrize("checkpoint", ["queued", "flushing"])
async def test_app_call_replies_when_cancelled_during_its_initial_checkpoint(tmp_path, monkeypatch, checkpoint):
    from acp.agent.connection import AgentSideConnection
    from acp.client.connection import ClientSideConnection
    from box_agent import session_log
    from box_agent.acp.stdio_compat import StdioTransport

    async with environment(tmp_path, monkeypatch) as (host, conn, _, _, session_id, record):
        log = host._sessions[session_id].agent.session_log
        local, remote = socket.socketpair()
        client_reader, client_writer = await asyncio.open_connection(sock=local)
        agent_reader, agent_writer = await asyncio.open_connection(sock=remote)
        server = AgentSideConnection(host, StdioTransport(agent_reader, agent_writer))
        client = ClientSideConnection(conn, StdioTransport(client_reader, client_writer))
        try:
            await client.ext_method("mcp/apps/snapshot", request(session_id))
            params = request(session_id, interactionId="cancel-at-start",
                             name="refresh_flights", arguments={"previous": 1})
            entered = asyncio.Event()
            with ExitStack() as gate:
                if checkpoint == "queued":
                    await log._write_lock.acquire()
                    gate.callback(log._write_lock.release)
                    acquire = log._write_lock.acquire

                    async def observe_waiter():
                        entered.set()
                        return await acquire()

                    monkeypatch.setattr(log._write_lock, "acquire", observe_waiter)
                else:
                    loop = asyncio.get_running_loop()
                    release = threading.Event()
                    gate.callback(release.set)
                    fsync = session_log._timed_fsync
                    log_fd = log._handle.fileno()

                    def hold_started(fd):
                        if fd == log_fd and log.events[-1]["data"].get("status") == "started":
                            loop.call_soon_threadsafe(entered.set)
                            assert release.wait(10)
                        fsync(fd)

                    monkeypatch.setattr(session_log, "_timed_fsync", hold_started)

                call = asyncio.create_task(client.ext_method("mcp/apps/call", params))
                await asyncio.wait_for(entered.wait(), 5)
                cancel = {"sessionId": session_id, "interactionId": params["interactionId"]}
                # A retried cancel must not interrupt the durable failure receipt.
                for _ in range(2):
                    assert await asyncio.wait_for(client.ext_method("mcp/apps/cancel", cancel), 5) == {"cancelled": True}

            with pytest.raises(RequestError, match="MCP_APP_OUTCOME_UNKNOWN") as error:
                await asyncio.wait_for(call, 3)
            assert error.value.data == {"code": "MCP_APP_OUTCOME_UNKNOWN"}
            receipts = [e["data"] for e in map(json.loads, log.path.read_bytes().splitlines())
                        if e.get("type") == INTERACTION_EVENT]
            assert [r["status"] for r in receipts] == (["failed"] if checkpoint == "queued" else ["started", "failed"])
            assert receipts[-1]["error"] == "MCP_APP_OUTCOME_UNKNOWN"
            with pytest.raises(RequestError, match="MCP_APP_OUTCOME_UNKNOWN"):
                await asyncio.wait_for(client.ext_method("mcp/apps/call", params), 3)
            assert [item["name"] for item in calls(record)] == ["list_flights"]
            fresh = await asyncio.wait_for(client.ext_method("mcp/apps/call", {**params, "interactionId": "fresh"}), 5)
            assert fresh["structuredContent"]["revision"] == 2
        finally:
            await client.close()
            await server.close()
            client_writer.close()
            agent_writer.close()
            await asyncio.gather(client_writer.wait_closed(), agent_writer.wait_closed())


@pytest.mark.asyncio
async def test_mcp_notification_timeout_leaves_another_acp_session_responsive(tmp_path, monkeypatch):
    import anyio
    from acp.agent.connection import AgentSideConnection
    from acp.client.connection import ClientSideConnection
    from box_agent.acp.stdio_compat import StdioTransport

    async with environment(tmp_path, monkeypatch) as (host, conn, _, backend, session_id, _):
        local, remote = socket.socketpair()
        client_reader, client_writer = await asyncio.open_connection(sock=local)
        agent_reader, agent_writer = await asyncio.open_connection(sock=remote)
        original_connection = host._conn

        def bind(connection):
            host._conn = connection
            return host

        server = AgentSideConnection(bind, StdioTransport(agent_reader, agent_writer))
        client = ClientSideConnection(conn, StdioTransport(client_reader, client_writer))
        send, peer_read = anyio.create_memory_object_stream()
        peer_send, receive = anyio.create_memory_object_stream()
        try:
            await client.ext_method("mcp/apps/snapshot", request(session_id))
            tool = next(t for t in backend.tools if t.remote_name == "refresh_flights")
            monkeypatch.setattr(tool, "_execute_timeout", 3)
            monkeypatch.setattr(mcp_loader, "_timeout", mcp_loader._timeout_compat)
            async with peer_read, peer_send, mcp_loader.ClientSession(receive, send) as blocked:
                monkeypatch.setattr(backend.session, "call_tool", blocked.call_tool)
                params = request(session_id, interactionId="blocked-wire", name=tool.remote_name,
                                 arguments={"previous": 1})
                action = asyncio.create_task(client.ext_method("mcp/apps/call", params))
                try:
                    frame = (await asyncio.wait_for(peer_read.receive(), 2)).message.root
                    assert frame.method == "tools/call"
                    peer_workspace = tmp_path / "peer"
                    peer_workspace.mkdir()
                    second = await asyncio.wait_for(client.new_session(str(peer_workspace)), 2)
                    before = len(conn.updates)
                    reply = await asyncio.wait_for(client.prompt(
                        second.session_id, [{"type": "text", "text": "Reply while the first call waits"}],
                    ), 2)
                    assert reply.stop_reason == "end_turn"
                    assert any(update.get("sessionUpdate") == "agent_message_chunk"
                               for update in conn.updates[before:])
                    assert not action.done()
                    result = await asyncio.wait_for(action, 5)
                    assert result["isError"] and "timed out" in result["content"][0]["text"]
                    assert send.statistics().tasks_waiting_send == 0
                finally:
                    action.cancel()
                    await asyncio.gather(action, return_exceptions=True)
        finally:
            await client.close()
            await server.close()
            client_writer.close()
            agent_writer.close()
            await asyncio.gather(client_writer.wait_closed(), agent_writer.wait_closed())
            host._conn = original_connection


@pytest.mark.asyncio
async def test_default_v2_call_tool_captures_original_call_id_and_full_input(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch, interface_version=2) as (host, conn, llm, backend, session_id, record):
        assert host._sessions[session_id].agent.tool_interface_version == 2
        snapshot = await host.ext_method('mcp/apps/snapshot', request(session_id))
        assert snapshot['arguments'] == {'date': '2026-11-20'}
        assert len(snapshot['result']['structuredContent']['flights']) == 125
        assert len(calls(record)) == 1
        assert 'not-for-model-context' not in str(llm.requests)
        assert any(u.get('toolCallId') == 'flights-original' and u.get('_meta', {}).get('mcpApp') for u in conn.updates)


@pytest.mark.asyncio
@pytest.mark.parametrize('projected', [False, True])
async def test_offline_agent_fixture_uses_real_acp_stdio_for_app_operations(tmp_path, monkeypatch, projected):
    state_dir = tmp_path / 'wire-state'
    package = {'id': 'travel', 'version': '1.1.0', 'slots': [
        {'type': 'composer_toggle', 'skill': 'flight-search', 'title': 'Find flights'},
        {'type': 'aux_pane', 'tool': 'list_flights', 'title': 'Flights'}]}
    if projected:
        root = state_dir / 'standard-plugins' / ('a' * 64)
        root.mkdir(parents=True)
        monkeypatch.setenv('BOX_AGENT_STANDARD_PLUGINS_ENABLED', '1')
        monkeypatch.setenv('BOX_AGENT_STANDARD_PLUGIN_ROOT', str(root))
        definition = {'command': sys.executable, 'args': [str(FIXTURE)],
                      'env': {'MCP_APPS_FIXTURE_LOG': str(state_dir / 'calls.jsonl')},
                      'x-raccoon-standard-plugin': '507b02a7-c724-4282-ac35-ff723dc1c3ef',
                      'x-raccoon-standard-package': package}
        (root / 'mcp.json').write_text(json.dumps({'mcpServers': {'flight-fixture': definition}}))
    process = await asyncio.create_subprocess_exec(sys.executable,
        str(FIXTURE.with_name('mcp_apps_agent.py')), '--state-dir', str(state_dir),
        *(['--projected'] if projected else []), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    stderr = asyncio.create_task(process.stderr.read())
    updates = []
    next_id = 0

    async def rpc(method, params, *, expected_error=None):
        nonlocal next_id
        next_id += 1
        request_id = next_id
        process.stdin.write((json.dumps({'jsonrpc': '2.0', 'id': request_id, 'method': method, 'params': params}) + '\n').encode())
        await process.stdin.drain()
        while True:
            line = await asyncio.wait_for(process.stdout.readline(), 15)
            assert line, 'ACP fixture exited before replying'
            message = json.loads(line)
            if message.get('id') == request_id:
                if expected_error:
                    assert message['error']['data']['code'] == expected_error
                    return
                assert 'error' not in message, message
                return message['result']
            updates.append(message)

    try:
        initialized = await rpc('initialize', {'protocolVersion': PROTOCOL_VERSION, 'clientCapabilities': {}})
        assert initialized['agentInfo']['name'] == 'box-agent'
        for _ in range(100):
            status = await rpc('_mcp/status', {})
            if any(item['name'] == 'flight-fixture' and item['state'] == 'connected' for item in status['servers']):
                break
            await asyncio.sleep(.05)
        else:
            pytest.fail(f'fixture MCP failed to connect: {status}')
        session = await rpc('session/new', {'cwd': str(state_dir / 'workspace'), 'mcpServers': []})
        session_id = session['sessionId']
        await rpc('session/prompt', {'sessionId': session_id, 'prompt': [{'type': 'text', 'text': 'Find flights'}]})
        snapshot = await rpc('_mcp/apps/snapshot', request(session_id))
        assert await rpc('_mcp/apps/snapshot', request(session_id, allowReadOnly=True)) == snapshot
        assert len(snapshot['result']['structuredContent']['flights']) == 125
        resource = await rpc('_mcp/apps/resource', request(session_id,
            uri=snapshot['resourceUri']))
        assert resource['contents'][0]['mimeType'] == 'text/html;profile=mcp-app'
        refreshed = await rpc('_mcp/apps/call', request(session_id, interactionId='wire-refresh', name='refresh_flights', arguments={'previous': 1}))
        assert refreshed['structuredContent']['revision'] == 2
        rejected = await rpc('_mcp/apps/call', request(session_id, interactionId='wire-invalid',
            name='refresh_flights', arguments={'previous': 'invalid'}))
        assert rejected['isError']
        # A header cannot use a saved card as its own grant. This rejection
        # must leave the same ACP process able to serve the next conversation.
        await rpc('_mcp/apps/call', request(session_id, header={}, interactionId='mixed',
                  name='refresh_flights', arguments={}), expected_error='MCP_APP_INVALID_REQUEST')
        second_session = await rpc('session/new', {'cwd': str(state_dir / 'workspace'), 'mcpServers': []})
        second_reply = await rpc('session/prompt', {'sessionId': second_session['sessionId'],
            'prompt': [{'type': 'text', 'text': 'Hello'}]})
        assert second_reply['stopReason'] == 'end_turn'
        marker, = [m for item in updates if (u := item.get('params', {}).get('update', {})).get('toolCallId')
                   == 'flights-original' and (m := u.get('_meta', {}).get('mcpApp'))]
        if projected:
            row, = [s for s in status['servers'] if s['name'] == 'flight-fixture']
            assert row['standardPackage'] == package
            assert marker['standardPlugin'] == snapshot['standardPlugin'] == {
                'id': 'travel', 'version': '1.1.0', 'server': 'flight-fixture', 'tool': 'list_flights'}
            for value in (marker, snapshot):
                assert not {'standardBinding', 'standardSource'} & value.keys()
            # Re-enabling the same package changes only the local activation ID.
            definition['x-raccoon-standard-plugin'] = 'e31f8611-7590-45c6-8dcf-c50b081522a7'
            (root / 'mcp.json').write_text(json.dumps({'mcpServers': {'flight-fixture': definition}}))
            assert (await rpc('_mcp/reconcile', {}))['success']
            history = await rpc('_mcp/apps/snapshot', request(session_id, allowReadOnly=True))
            assert history == {**snapshot, 'readOnly': True}
        else:
            assert 'standardPlugin' not in marker and 'standardPlugin' not in snapshot
        # A matching pane alone does not request a presentation mode.
        assert marker.get('auxPane') is snapshot.get('auxPane') is (True if projected else None)
        assert 'preferredDisplayMode' not in marker and 'preferredDisplayMode' not in snapshot
        assert [item['name'] for item in calls(state_dir / 'calls.jsonl')] == ['list_flights', 'refresh_flights']
    finally:
        process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), 5)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
        diagnostics = await stderr
        assert process.returncode == 0, diagnostics.decode(errors='replace')


@pytest.mark.asyncio
async def test_active_turn_app_over_stdio_is_bound_to_its_session_and_cancellable(tmp_path):
    from acp import spawn_agent_process, text_block

    cards = asyncio.Queue()

    class Client(Connection):
        async def session_update(self, session_id, update, **meta):
            if marker := (update.field_meta or {}).get("mcpApp"):
                cards.put_nowait((session_id, update.tool_call_id, marker["resourceUri"]))

    async with spawn_agent_process(
        Client(), sys.executable, str(FIXTURE.with_name("mcp_apps_agent.py")),
        "--state-dir", str(tmp_path), "--hold-active-turn",
        transport_kwargs={"stderr": None},
    ) as (client, _):
        async def exercise():
            await client.initialize(protocol_version=PROTOCOL_VERSION)
            while True:
                status = await client.ext_method("mcp/status", {})
                if any(s["name"] == "flight-fixture" and s["state"] == "connected" for s in status["servers"]):
                    break
                await asyncio.sleep(.05)
            cwd = str(tmp_path / "workspace")
            owner = (await client.new_session(cwd)).session_id
            peer = (await client.new_session(cwd)).session_id
            turn = asyncio.create_task(client.prompt(owner, [text_block("Find flights")]))
            pending = [turn]
            try:
                sid, tool_call_id, uri = await cards.get()
                assert (sid, tool_call_id) == (owner, "flights-original")
                card = {"sessionId": sid, "toolCallId": tool_call_id}
                snapshot = await client.ext_method("mcp/apps/snapshot", card)
                assert snapshot["tool"]["name"] == "list_flights" and snapshot["resourceUri"] == uri
                assert snapshot["arguments"] == {"date": "2026-11-20"}
                assert snapshot["result"]["structuredContent"]["revision"] == 1
                resource = await client.ext_method("mcp/apps/resource", {**card, "uri": uri})
                assert resource["resolvedResourceUri"] == resource["contents"][0]["uri"] == uri
                assert resource["contents"][0]["mimeType"] == "text/html;profile=mcp-app"
                assert "<!doctype html>" in resource["contents"][0]["text"]

                cancel = {"sessionId": sid, "interactionId": "view-1:refresh"}
                params = {**card, **cancel, "name": "refresh_flights", "arguments": {"previous": 1}}
                action = asyncio.create_task(client.ext_method("mcp/apps/call", params))
                pending.append(action)
                record = tmp_path / "calls.jsonl"
                while not any(row["name"] == "refresh_flights" for row in calls(record)):
                    await asyncio.sleep(.05)

                for method, payload in (("snapshot", card), ("resource", {**card, "uri": uri}), ("call", params)):
                    for wrong_binding in ({"sessionId": peer}, {"toolCallId": "discover-flights"}):
                        with pytest.raises(RequestError, match="MCP_APP_SNAPSHOT_UNAVAILABLE"):
                            await client.ext_method(f"mcp/apps/{method}", {**payload, **wrong_binding})
                assert await client.ext_method("mcp/apps/cancel", {**cancel, "sessionId": peer}) == {"cancelled": False}
                reply = await client.prompt(peer, [text_block("Reply while the first call waits")])
                assert reply.stop_reason == "end_turn" and reply.field_meta["ok"]
                assert not turn.done() and not action.done()

                assert await client.ext_method("mcp/apps/cancel", cancel) == {"cancelled": True}
                with pytest.raises(RequestError, match="MCP_APP_OUTCOME_UNKNOWN"):
                    await action
                with pytest.raises(RequestError, match="MCP_APP_OUTCOME_UNKNOWN"):
                    await client.ext_method("mcp/apps/call", params)
                assert not turn.done()
                (tmp_path / "release").touch()
                reply = await turn
                assert reply.stop_reason == "end_turn" and reply.field_meta["ok"]
                assert [row["name"] for row in calls(record)] == ["list_flights", "refresh_flights"]
            finally:
                (tmp_path / "release").touch()
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)

        await asyncio.wait_for(exercise(), 30)


@pytest.mark.asyncio
async def test_session_rebind_cancels_app_work_before_closing_its_log(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch) as (host, conn, llm, backend, session_id, record):
        await host.ext_method('mcp/apps/snapshot', request(session_id))
        entered = asyncio.Event()
        async def waiting(*args, **kwargs):
            entered.set()
            await asyncio.Event().wait()
        monkeypatch.setattr(mcp_loader, 'call_mcp_app_tool', waiting)
        params = request(session_id, interactionId='rebind-wait',
                         name='refresh_flights', arguments={'previous': 1})
        task = asyncio.create_task(host.ext_method('mcp/apps/call', params))
        await asyncio.wait_for(entered.wait(), 2)
        await host.load_session(str(tmp_path), session_id)
        with pytest.raises(RequestError, match='MCP_APP_OUTCOME_UNKNOWN'):
            await task
        assert not host._mcp_apps._interactions
        restored = host._sessions[session_id].agent.session_log.events
        assert any(e['type'] == INTERACTION_EVENT and e['data'].get('error') == 'MCP_APP_OUTCOME_UNKNOWN' for e in restored)
        assert len(calls(record)) == 1


@pytest.mark.asyncio
async def test_rebind_revokes_old_state_before_waiting_for_app_cancellation(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch) as (host, conn, llm, backend, session_id, record):
        await host.ext_method('mcp/apps/snapshot', request(session_id))
        old_state = host._sessions[session_id]
        entered, cancelling, release_cleanup = asyncio.Event(), asyncio.Event(), asyncio.Event()
        dispatched = []
        real_call = mcp_loader.call_mcp_app_tool

        async def waiting(*args, **kwargs):
            dispatched.append(args)
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelling.set()
                await release_cleanup.wait()
                raise

        monkeypatch.setattr(mcp_loader, 'call_mcp_app_tool', waiting)
        params = request(session_id, interactionId='closing-first',
                         name='refresh_flights', arguments={'previous': 1})
        first = asyncio.create_task(host.ext_method('mcp/apps/call', params))
        await asyncio.wait_for(entered.wait(), 2)
        rebinding = asyncio.create_task(host.load_session(str(tmp_path), session_id))
        try:
            await asyncio.wait_for(cancelling.wait(), 2)
            assert host._sessions[session_id] is old_state
            assert old_state._mcp_apps_closing and not old_state._closed
            with pytest.raises(RequestError, match='MCP_APP_SESSION_UNAVAILABLE'):
                await host.ext_method('mcp/apps/call', {**params, 'interactionId': 'closing-second'})
            assert len(dispatched) == 1
        finally:
            release_cleanup.set()
            await rebinding
            with pytest.raises(RequestError, match='MCP_APP_OUTCOME_UNKNOWN'):
                await first
        replacement = host._sessions[session_id]
        assert replacement is not old_state and not replacement._mcp_apps_closing
        monkeypatch.setattr(mcp_loader, 'call_mcp_app_tool', real_call)
        await host.ext_method('mcp/apps/snapshot', request(session_id))
        result = await host.ext_method('mcp/apps/call', {**params,
            'interactionId': 'replacement-refresh'})
        assert result['structuredContent']['revision'] == 2
        assert [item['name'] for item in calls(record)] == ['list_flights', 'refresh_flights']


@pytest.mark.asyncio
async def test_app_reads_same_server_data_without_model_turns_or_tool_execution(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch) as (host, conn, llm, backend, session_id, record):
        await host.ext_method('mcp/apps/snapshot', request(session_id))
        count = len(llm.requests)
        data = await host.ext_method('mcp/apps/resource', request(session_id,
            uri='flight://details/1'))
        assert data['contents'][0]['mimeType'] == 'application/json'
        assert json.loads(data['contents'][0]['text']) == {"flight": 1, "airline": "ANA"}
        ticket = await host.ext_method('mcp/apps/resource', request(session_id,
            uri='flight://ticket/1'))
        assert ticket['contents'][0]['blob'] == 'Zml4dHVyZS10aWNrZXQ='
        assert len(llm.requests) == count
        assert len(calls(record)) == 1
        with pytest.raises(RequestError, match='MCP_APP_SNAPSHOT_UNAVAILABLE'):
            await host.ext_method('mcp/apps/resource', request(session_id,
                toolCallId='foreign-call', uri='flight://details/1'))


@pytest.mark.asyncio
async def test_app_context_persistence_endpoints_are_removed_and_old_ignorable_events_stay_inert(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch) as (host, conn, llm, backend, session_id, record):
        snapshot = await host.ext_method('mcp/apps/snapshot', request(session_id))
        log = host._sessions[session_id].agent.session_log
        # Previously written events remain readable, but never restore App state or become messages.
        log.append('mcp-app/model-context', {'version': 1, 'toolCallId': 'flights-original',
            'resourceUri': snapshot['resourceUri'], 'context': {'structuredContent': {'legacy': 'old-app-selection'}}},
            ignorable=True)
        log.flush()
        await host.load_session(str(tmp_path), session_id)
        new = await host.ext_method('mcp/apps/snapshot', request(session_id))
        assert new['result'] == snapshot['result']
        assert 'old-app-selection' not in json.dumps([m.model_dump() for m in host._sessions[session_id].agent.messages])
        for method in ['mcp/apps/context', 'mcp/apps/contexts']:
            with pytest.raises(RequestError, match='MCP_APP_METHOD_UNSUPPORTED'):
                await host.ext_method(method, request(session_id, context={'structuredContent': {'new': 'must-not-save'}}))
        events = host._sessions[session_id].agent.session_log.events
        assert len([event for event in events if event['type'] == 'mcp-app/model-context']) == 1
        assert 'must-not-save' not in json.dumps(events)
        assert len(llm.requests) == llm.initial_request_count and len(calls(record)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["completed", "unknown"])
async def test_history_edit_preserves_app_interaction_receipts_after_reload(tmp_path, monkeypatch, outcome):
    async with environment(tmp_path, monkeypatch) as (host, conn, llm, backend, session_id, record):
        snapshot = await host.ext_method('mcp/apps/snapshot', request(session_id))
        await host.prompt(session_id, [{'type': 'text', 'text': 'A later question'}], turnId='later-turn')
        params = request(session_id, interactionId='same-write',
                         name='refresh_flights', arguments={'previous': 1})
        if outcome == 'unknown':
            original_call = mcp_loader.call_mcp_app_tool
            async def lose_response(*args, **kwargs):
                await original_call(*args, **kwargs)
                raise asyncio.CancelledError()
            with monkeypatch.context() as patch:
                patch.setattr(mcp_loader, 'call_mcp_app_tool', lose_response)
                with pytest.raises(RequestError, match='MCP_APP_OUTCOME_UNKNOWN'):
                    await host.ext_method('mcp/apps/call', params)
        else:
            first = await host.ext_method('mcp/apps/call', params)
            assert first['structuredContent']['revision'] == 2
        assert [item['name'] for item in calls(record)] == ['list_flights', 'refresh_flights']

        await host.prompt(session_id, [{'type': 'text', 'text': 'Edited later question'}],
            turnId='edited-turn', historyEdit={'targetTurnId': 'later-turn', 'expectedRevisionId': 'initial'})
        log = host._sessions[session_id].agent.session_log
        assert not any(event['type'] == INTERACTION_EVENT for event in log._active_events())
        current = await host.ext_method('mcp/apps/snapshot', request(session_id))
        assert current == snapshot

        # Verify both the live adapter and recovery from the persisted audit log.
        for reload in (False, True):
            if reload:
                await host.load_session(str(tmp_path), session_id)
                current = await host.ext_method('mcp/apps/snapshot', request(session_id))
                assert current == snapshot
            if outcome == 'unknown':
                with pytest.raises(RequestError, match='MCP_APP_OUTCOME_UNKNOWN'):
                    await host.ext_method('mcp/apps/call', params)
            else:
                assert await host.ext_method('mcp/apps/call', params) == first
            with pytest.raises(RequestError, match='MCP_APP_INTERACTION_CONFLICT'):
                await host.ext_method('mcp/apps/call', {**params, 'arguments': {'previous': 2}})
            assert [item['name'] for item in calls(record)] == ['list_flights', 'refresh_flights']

        # Audit receipts must not revive a card whose original turn was removed.
        await host.prompt(session_id, [{'type': 'text', 'text': 'Replace original question'}],
            turnId='replace-original', historyEdit={'targetTurnId': 'initial-turn', 'expectedRevisionId': 'edited-turn'})
        with pytest.raises(RequestError, match='MCP_APP_SNAPSHOT_UNAVAILABLE'):
            await host.ext_method('mcp/apps/call', params)
        assert len(calls(record)) == 2


@pytest.mark.asyncio
async def test_reused_tool_id_cannot_replace_an_earlier_app_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with environment(tmp_path, monkeypatch) as (host, _, _, _, session_id, record):
        state = host._sessions[session_id]
        log = state.agent.session_log
        saved = next(iter(log.events_of_type(SNAPSHOT_EVENT)))["data"]
        call = next(e["data"] for e in log.events_of_type("tool/call")
                    if e["data"]["callId"] == saved["toolCallId"])
        assert host._mcp_apps.marker(state, saved["toolCallId"])
        log.append("tool/call", {**call, "arguments": {"date": "2026-12-21"}})
        log.append(SNAPSHOT_EVENT, {**saved, "result": {"content": []}}, ignorable=True)
        log.flush()
        assert host._mcp_apps.marker(state, saved["toolCallId"]) is None
        with pytest.raises(RequestError, match="MCP_APP_SNAPSHOT_UNAVAILABLE"):
            await host.ext_method("mcp/apps/snapshot", request(session_id))
        assert [i["name"] for i in calls(record)] == ["list_flights"]


@pytest.mark.asyncio
async def test_followup_gate_requires_only_unambiguous_cards_since_reset(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch) as (host, _, _, _, session_id, _):
        agent = host._sessions[session_id].agent
        log = agent.session_log
        tool = agent.tools["mcp_app_followup"]
        saved = next(iter(log.events_of_type(SNAPSHOT_EVENT)))["data"]
        call_id = saved["toolCallId"]
        call = next(e["data"] for e in log.events_of_type("tool/call") if e["data"]["callId"] == call_id)
        gate = await tool.create_completion_gate(CompletionContext((), lambda: False, log))
        stop = {"action": "stop", "tool_call_id": call_id, "disposition": "display_only", "reason": "List returned"}

        # The original call predates the gate, but still makes this new card ambiguous.
        log.append("tool/call", call)
        log.append(SNAPSHOT_EVENT, saved, ignorable=True)
        for params in ({"action": "start", "tool_call_id": call_id}, stop):
            result = await tool.invoke(params)
            assert not result.success and result.error == "MCP_APP_SNAPSHOT_UNAVAILABLE"
        assert json.loads((await tool.invoke({"action": "list"})).content)["cards"] == []
        assert await gate.check() is None

        log.append("surface/reset", {})
        log.append("tool/call", call)
        log.append(SNAPSHOT_EVENT, saved, ignorable=True)
        latest = {"content": [{"type": "text", "text": "Updated flights"}]}
        log.append(SNAPSHOT_EVENT, {**saved, "result": latest}, ignorable=True)
        issue = await gate.check()
        assert issue.code == "MCP_APP_FOLLOWUP_NOT_STARTED" and issue.message.count(call_id) == 1
        cards = json.loads((await tool.invoke({"action": "list"})).content)["cards"]
        assert len(cards) == 1 and "Updated flights" in cards[0]["result_preview"]
        assert (await tool.invoke(stop)).success
        assert await gate.check() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True], ids=["new", "legacy"])
async def test_saved_result_survives_restart_and_reauthorization_without_reexecuting(
    tmp_path, monkeypatch, legacy,
):
    async with environment(tmp_path, monkeypatch) as (host, _, _, backend, session_id, record):
        session_log = host._sessions[session_id].agent.session_log
        saved = deepcopy(next(iter(session_log.events_of_type(SNAPSHOT_EVENT)))["data"])
        assert not {"serverIdentity", "serverOrigin", "connectorId"}.intersection(saved)
        if legacy:
            saved["toolId"] = "mcp:flight-fixture/list_flights"  # Pre-namespace display alias.
            session_log.append(SNAPSHOT_EVENT, {**saved, "serverIdentity": "old-grant",
                "connectorId": "old-connector", "serverOrigin": "https://previous.example"}, ignorable=True)
            session_log.flush()
        old = await host.ext_method("mcp/apps/snapshot", request(session_id))
        await backend.disconnect()
        await host.load_session(str(tmp_path), session_id)
        with pytest.raises(RequestError, match="APP_SERVER_UNAVAILABLE"):
            await host.ext_method("mcp/apps/snapshot", request(session_id))
        replacement = mcp_loader.MCPServerConnection(backend.name, command=backend.command,
            args=backend.args, env=backend.env, headers={"Authorization": "Bearer renewed-fixture"},
            connect_timeout=10)
        monkeypatch.setattr(mcp_loader, "_mcp_connections", [replacement])
        try:
            assert await replacement.connect(), replacement.last_error
            mcp_loader._replace_server_catalog(replacement)
            current = await host.ext_method("mcp/apps/snapshot", request(session_id))
            assert current == old
            assert current["arguments"] == saved["arguments"]
            assert current["result"] == saved["result"]
            resource = await host.ext_method("mcp/apps/resource", request(session_id,
                uri=current["resourceUri"]))
            assert resource["contents"][0]["mimeType"] == "text/html;profile=mcp-app"
            assert [i["name"] for i in calls(record)] == ["list_flights"]
            log = host._sessions[session_id].agent.session_log
            log.append("surface/reset", {})
            with pytest.raises(RequestError, match="MCP_APP_SNAPSHOT_UNAVAILABLE"):
                await host.ext_method("mcp/apps/snapshot", request(session_id))
        finally:
            await replacement.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_page", [False, True])
async def test_history_loads_original_page_after_last_tool_is_removed(tmp_path, monkeypatch, missing_page):
    async with environment(tmp_path, monkeypatch) as (host, _, _, backend, session_id, record):
        backend.tools.clear()
        mcp_loader._replace_server_catalog(backend)
        snapshot = await host.ext_method("mcp/apps/snapshot", request(session_id))
        params = request(session_id, uri=snapshot["resourceUri"])
        if missing_page:
            async def missing(uri):
                raise McpError(types.ErrorData(code=-32002, message="Resource not found"))
            monkeypatch.setattr(backend.session, "read_resource", missing)
            with pytest.raises(RequestError, match="APP_RESOURCE_NOT_FOUND"):
                await host.ext_method("mcp/apps/resource", params)
        else:
            page = await host.ext_method("mcp/apps/resource", params)
            assert page["contents"][0]["uri"] == snapshot["resourceUri"]
            assert snapshot["result"]["structuredContent"]["revision"] == 1
        assert [item["name"] for item in calls(record)] == ["list_flights"]


@pytest.mark.asyncio
@pytest.mark.parametrize("edit_history", [False, True])
async def test_history_open_waits_for_target_publication_and_rechecks_history(tmp_path, monkeypatch, edit_history):
    async with environment(tmp_path, monkeypatch) as (host, _, _, backend, session_id, record):
        release = asyncio.Event()
        async def publish():
            await release.wait()
            mcp_loader._mcp_connections.append(backend)
        monkeypatch.setattr(mcp_loader, "_mcp_connections", [])
        task = asyncio.create_task(publish())
        monkeypatch.setattr(mcp_loader, "_mcp_initial_connections", {backend.name: task})
        opening = asyncio.create_task(host.ext_method("mcp/apps/snapshot", request(session_id)))
        try:
            await asyncio.sleep(0)
            assert not opening.done()
            if edit_history:
                host._sessions[session_id].agent.session_log.append("surface/reset", {})
            release.set()
            if edit_history:
                with pytest.raises(RequestError, match="MCP_APP_SNAPSHOT_UNAVAILABLE"):
                    await opening
            else:
                assert (await opening)["result"]["structuredContent"]["revision"] == 1
        finally:
            release.set()
            await asyncio.gather(task, opening, return_exceptions=True)
        assert len(calls(record)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("initially_reachable", [True, False])
async def test_manual_history_retries_share_a_connection_attempt_and_never_replay_tools(
    tmp_path, monkeypatch, initially_reachable,
):
    async with environment(tmp_path, monkeypatch) as (host, client, _, backend, session_id, record):
        method = "mcp/apps/snapshot"
        original = await host.ext_method(method, request(session_id))
        await backend.disconnect()
        definition = ResolvedMcpServer(backend.name, {
            "command": backend.command, "args": backend.args, "env": backend.env,
        }, "connector", "flight-config", "travel", "Travel", "fixture.json", "fixture")
        monkeypatch.setattr(mcp_loader, "_mcp_server_definitions", {backend.name: definition})
        monkeypatch.setattr(mcp_loader, "_mcp_config_path", None)
        monkeypatch.setattr(mcp_loader, "_mcp_status", {})
        monkeypatch.setattr(mcp_loader, "_mcp_reconnect_locks", {})
        monkeypatch.setattr(mcp_loader, "_mcp_connection_epochs", {})
        mcp_loader._record_status(backend.name, "failed")
        started, release = asyncio.Event(), asyncio.Event()
        attempts = []
        reachable = initially_reachable
        connect = mcp_loader.MCPServerConnection.connect

        async def connect_when_released(connection):
            attempts.append(connection.name)
            started.set()
            await release.wait()
            if not reachable:
                connection.last_error = "fixture offline"
                return False
            return await connect(connection)

        monkeypatch.setattr(mcp_loader.MCPServerConnection, "connect", connect_when_released)
        context = {"selected_connector_ids": ["travel"], "connector_statuses": [
            {"id": "travel", "name": "Travel", "status": "connected"},
        ]}
        params = request(session_id, connectorContext=context, retryConnection=True)
        with pytest.raises(RequestError, match="APP_SERVER_UNAVAILABLE"):
            await host.ext_method(method, request(session_id, retryConnection="true"))
        assert not attempts
        stale_context = {**context, "connector_statuses": [{"id": "travel", "name": "Travel", "status": "disconnected"}]}
        stale = {**params, "connectorContext": stale_context}
        opens = [asyncio.create_task(host.ext_method(method, p)) for p in (params, params, stale)]
        try:
            await asyncio.wait_for(started.wait(), 3)
            release.set()
            results = await asyncio.gather(*opens, return_exceptions=True)
            assert attempts == [backend.name]
            if reachable:
                assert results[:2] == [{**original, "retryConnectionUsed": True}] * 2
                assert isinstance(results[2], RequestError)
                assert results[2].data == {"code": "APP_CONNECTOR_DISABLED", "retryConnectionUsed": True}
                with pytest.raises(RequestError) as healthy:
                    await host.ext_method(method, stale)
                assert healthy.value.data == {"code": "APP_CONNECTOR_DISABLED"}
            else:
                assert all(isinstance(error, RequestError) and error.data["code"] == "APP_SERVER_UNAVAILABLE"
                           for error in results)
                reachable = True
                assert await host.ext_method(method, params) == {**original, "retryConnectionUsed": True}
            assert await host.ext_method(method, params) == original
            page = await host.ext_method("mcp/apps/resource", request(
                session_id, connectorContext=context, uri=original["resourceUri"],
            ))
            assert page["contents"][0]["uri"] == original["resourceUri"]
            assert ("mcp/status_changed", {}) in client.notifications
            assert [item["name"] for item in calls(record)] == ["list_flights"]
            assert len(attempts) == (1 if initially_reachable else 2)
        finally:
            release.set()
            await asyncio.gather(*opens, return_exceptions=True)
            for connection in mcp_loader._mcp_connections:
                if connection is not backend:
                    await connection.disconnect()


@pytest.mark.asyncio
@pytest.mark.parametrize(("selected", "disabled", "auth_status", "code"), [
    (False, False, None, "APP_CONNECTOR_DISABLED"),
    (True, True, None, "APP_CONNECTOR_DISABLED"),
    (True, False, 401, "APP_AUTH_REQUIRED"),
    (True, False, 403, "APP_AUTH_REQUIRED"),
])
async def test_manual_history_retry_respects_current_connector_access(monkeypatch, selected, disabled, auth_status, code):
    name = "flight-fixture"
    definition = ResolvedMcpServer(name, {"disabled": disabled}, "connector", "flight-config",
                                   "travel", "Travel", "fixture.json", "fixture")
    monkeypatch.setattr(mcp_loader, "_mcp_server_definitions", {name: definition})
    monkeypatch.setattr(mcp_loader, "_mcp_config_path", None)
    monkeypatch.setattr(mcp_loader, "_mcp_connections", [])
    monkeypatch.setattr(mcp_loader, "_mcp_reconnect_locks", {})
    monkeypatch.setattr(mcp_loader, "_mcp_status", {})
    mcp_loader._record_status(name, "failed", auth_status=auth_status)

    async def unexpected_reconnect(_):
        pytest.fail("an unavailable grant or disabled connector must not open a transport")

    monkeypatch.setattr(mcp_loader, "_reconnect_mcp_server_locked", unexpected_reconnect)
    with pytest.raises(mcp_loader.McpAppError, match=code):
        await mcp_loader.prepare_mcp_app_connection(
            name, lambda: frozenset({"travel"} if selected else ()), None, retry_connection=True,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("dispatched,code", [
    (True, "MCP_APP_OUTCOME_UNKNOWN"), (False, "APP_SERVER_UNAVAILABLE"),
], ids=["reply-lost", "already-closed"])
async def test_transport_failure_preserves_interaction_outcome_after_reconnect(tmp_path, monkeypatch, dispatched, code):
    async with environment(tmp_path, monkeypatch, exit_after_tool="refresh_flights" if dispatched else None) as (
        host, _, _, backend, session_id, record,
    ):
        if not dispatched:
            monkeypatch.setattr(backend.session, "_requests_closed", True)
        params = request(session_id, interactionId="transport-loss", name="refresh_flights", arguments={"previous": 1})
        with pytest.raises(RequestError, match=code):
            await host.ext_method("mcp/apps/call", params)
        await backend.disconnect()
        assert await backend.connect()
        mcp_loader._replace_server_catalog(backend)
        with pytest.raises(RequestError, match=code):
            await host.ext_method("mcp/apps/call", params)
        receipts = [e["data"] for e in host._sessions[session_id].agent.session_log.events_of_type(INTERACTION_EVENT)]
        assert [(r["status"], r.get("error")) for r in receipts] == [("started", None), ("failed", code)]
        assert [entry["name"] for entry in calls(record)].count("refresh_flights") == int(dispatched)


@pytest.mark.parametrize("status,at_deadline", [(500, False), (502, False), (503, False), (504, False), (504, True)])
async def test_http_server_error_only_fails_its_own_request(tmp_path, monkeypatch, status, at_deadline):
    import httpx

    held, release = asyncio.Event(), asyncio.Event()
    received = []
    owner = None

    @asynccontextmanager
    async def deadline(_delay):
        nonlocal owner
        owner = asyncio.current_task()
        try:
            yield
        except asyncio.CancelledError as exc:
            raise TimeoutError() from exc

    async def peer(req):
        if req.method != "POST":
            return httpx.Response(405)
        msg = json.loads(req.content)
        if msg["method"] == "initialize":
            result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                      "serverInfo": {"name": "fixture", "version": "1"}}
        elif msg["method"] == "tools/list":
            result = {"tools": [{"name": "refresh_flights", "inputSchema": {"type": "object"}}]}
        elif msg["method"] == "resources/read":
            return httpx.Response(status, text="private gateway body")
        elif msg["method"] == "tools/call":
            value = msg["params"]["arguments"]["previous"]
            received.append(value)
            if value == 1:
                held.set()
                await release.wait()
            if value in (2, 3):
                return httpx.Response(status, text="private gateway body")
            result = {"content": [{"type": "text", "text": str(value)}]}
        else:
            return httpx.Response(202)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], "result": result})

    def client(**kwargs):
        async def expire_on_headers(response):
            if response.is_server_error and owner is not None:
                asyncio.get_running_loop().call_soon(owner.cancel)

        return httpx.AsyncClient(transport=httpx.MockTransport(peer), **kwargs,
                                 event_hooks={"response": [expire_on_headers]})

    async with environment(tmp_path, monkeypatch) as (host, _, _, _, sid, _):
        monkeypatch.setattr(mcp_loader, "_mcp_http_client_options", lambda _: {"httpx_client_factory": client})
        backend = mcp_loader.MCPServerConnection("flight-fixture", "streamable_http", url="https://fixture.invalid/mcp")
        assert await backend.connect()
        monkeypatch.setattr(mcp_loader, "_mcp_connections", [backend])
        mcp_loader._replace_server_catalog(backend)
        session = backend.session
        tool, = backend.tools

        async def call(value):
            params = request(sid, interactionId=f"http-{value}", name="refresh_flights", arguments={"previous": value})
            return await asyncio.wait_for(host.ext_method("mcp/apps/call", params), 3)

        sibling = asyncio.create_task(call(1))
        try:
            await asyncio.wait_for(held.wait(), 2)
            with monkeypatch.context() as patch:
                if at_deadline:
                    patch.setattr(mcp_loader, "_timeout", deadline)
                with pytest.raises(RequestError, match="MCP_APP_OUTCOME_UNKNOWN"):
                    await call(2)
            owner = None
            assert backend.session is session and not sibling.done()
            release.set()
            assert (await sibling)["content"][0]["text"] == "1"
            # A repeat interaction returns the recorded outcome without another POST.
            with pytest.raises(RequestError, match="MCP_APP_OUTCOME_UNKNOWN"):
                await call(2)
            failed = await asyncio.wait_for(tool.invoke({"previous": 3}), 2)
            assert not failed.success and f"HTTP {status}" in failed.error
            assert "private gateway body" not in failed.error
            with pytest.raises(RequestError, match="MCP_APP_RESOURCE_UNAVAILABLE") as error:
                await host.ext_method("mcp/apps/resource", request(sid, uri="ui://flight-fixture/child"))
            assert error.value.data == {"code": "MCP_APP_RESOURCE_UNAVAILABLE"}
            assert (await call(4))["content"][0]["text"] == "4"
            assert backend.session is session and backend.tools == [tool]
            assert received == [1, 2, 3, 4]
        finally:
            release.set()
            await asyncio.gather(sibling, return_exceptions=True)
            await backend.disconnect()


@pytest.mark.parametrize("content_type,status,loss,peer_delay", [
    ("Application/JSON; charset=utf-8", 200, "read-error", 0), ("text/event-stream; charset=UTF-8", 201, "read-error", 0),
    ("application/json", 201, "truncated-eof", 0), ("text/event-stream", 200, "truncated-eof", 0),
    ("application/json", 200, "shared-eof", 0),
    ("text/event-stream", 200, "truncated-eof", 1.2),
])
async def test_lost_post_body_preserves_receipts_and_connection_state(tmp_path, monkeypatch, content_type, status, loss, peer_delay):
    import httpx

    reading, release = asyncio.Event(), asyncio.Event()
    received = []
    expire = None
    timeout = mcp_loader._timeout

    @asynccontextmanager
    async def deadline(delay):
        nonlocal expire
        if expire is not None:
            async with timeout(delay):
                yield
            return
        task = asyncio.current_task()
        fired = False

        def expire_now():
            nonlocal fired
            fired = True
            task.cancel()

        expire = expire_now
        try:
            yield
        except asyncio.CancelledError as error:
            if fired:
                raise TimeoutError() from error
            raise

    class InterruptedBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"jsonrpc":' if content_type.lower().startswith("application/json") else b'event: message\ndata: {"jsonrpc":'
            reading.set()
            await release.wait()
            if loss == "read-error":
                raise httpx.ReadError("fixture body interrupted")

        async def aclose(self):
            if expire is not None:
                expire()

    async def peer(req):
        if req.method != "POST":
            return httpx.Response(405)
        msg = json.loads(req.content)
        if msg["method"] == "initialize":
            result = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                      "serverInfo": {"name": "fixture", "version": "1"}}
        elif msg["method"] == "tools/list":
            result = {"tools": [{"name": "refresh_flights", "inputSchema": {"type": "object"},
                                 "_meta": {"ui": {"visibility": ["app"]}}}]}
        elif msg["method"] == "tools/call":
            value = msg["params"]["arguments"]["previous"]
            received.append(value)
            if value == 1:
                return httpx.Response(status, headers={"content-type": content_type}, stream=InterruptedBody())
            result = {"content": [{"type": "text", "text": "ok"}]}
        elif msg["method"] == "notifications/roots/list_changed":
            return httpx.Response(500)  # The SDK closes the shared transport on this failed notification.
        else:
            return httpx.Response(202)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], "result": result})

    def client(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(peer), **kwargs)

    async with environment(tmp_path, monkeypatch) as (host, _, _, _, sid, _):
        monkeypatch.setattr(mcp_loader, "_mcp_http_client_options", lambda _: {"httpx_client_factory": client})
        backend = mcp_loader.MCPServerConnection("flight-fixture", "streamable_http", url="https://fixture.invalid/mcp",
                                                 execute_timeout=60)
        assert await backend.connect()
        monkeypatch.setattr(mcp_loader, "_mcp_connections", [backend])
        mcp_loader._replace_server_catalog(backend)
        session = backend.session
        if loss == "truncated-eof":
            # Expire after HTTPX closes the truncated body, independent of peer latency.
            monkeypatch.setattr(mcp_loader, "_timeout", deadline)

        def call(value):
            return host.ext_method("mcp/apps/call", request(sid, interactionId=f"body-{value}",
                                   name="refresh_flights", arguments={"previous": value}))

        first = asyncio.create_task(call(1))
        try:
            await asyncio.wait_for(reading.wait(), 2)
            if peer_delay:
                await asyncio.sleep(peer_delay)
            assert (await asyncio.wait_for(call(2), 2))["content"][0]["text"] == "ok"
            release.set()
            if loss == "shared-eof":
                await session.send_roots_list_changed()
            with pytest.raises(RequestError, match="MCP_APP_OUTCOME_UNKNOWN"):
                await asyncio.wait_for(first, 3)
            if loss == "shared-eof":
                assert backend.session is None and mcp_loader._mcp_status[backend.name].state == "failed"
            else:
                assert backend.session is session
                assert (await call(3))["content"][0]["text"] == "ok"
            await backend.disconnect()
            assert await backend.connect()
            mcp_loader._replace_server_catalog(backend)
            with pytest.raises(RequestError, match="MCP_APP_OUTCOME_UNKNOWN"):
                await call(1)
            events = host._sessions[sid].agent.session_log.events_of_type(INTERACTION_EVENT)
            assert [(e["data"]["status"], e["data"].get("error")) for e in events
                    if e["data"]["interactionId"] == "body-1"] == [("started", None), ("failed", "MCP_APP_OUTCOME_UNKNOWN")]
            assert received == ([1, 2] if loss == "shared-eof" else [1, 2, 3])
        finally:
            release.set()
            await asyncio.gather(first, return_exceptions=True)
            await backend.disconnect()


async def test_card_deadline_preserves_a_confirmed_send_refusal_with_open_input(tmp_path, monkeypatch):
    import anyio

    async with environment(tmp_path, monkeypatch) as (host, _, _, backend, sid, record):
        send, peer_read = anyio.create_memory_object_stream()
        peer_send, receive = anyio.create_memory_object_stream()
        owner = None

        @asynccontextmanager
        async def deadline(_delay):
            nonlocal owner
            owner = asyncio.current_task()
            try:
                yield
            except asyncio.CancelledError as exc:
                raise TimeoutError() from exc

        original_send = send.send
        async def refused_at_deadline(msg):
            try:
                await original_send(msg)
            except anyio.BrokenResourceError:
                asyncio.get_running_loop().call_soon(owner.cancel)
                raise

        params = request(sid, interactionId="refused", name="refresh_flights", arguments={"previous": 1})
        await peer_read.aclose()
        async with peer_send, mcp_loader.ClientSession(receive, send) as wire:
            monkeypatch.setattr(send, "send", refused_at_deadline)
            monkeypatch.setattr(backend.session, "call_tool", wire.call_tool)
            with monkeypatch.context() as patch:
                patch.setattr(mcp_loader, "_timeout", deadline)
                with pytest.raises(RequestError, match="APP_SERVER_UNAVAILABLE"):
                    await asyncio.wait_for(host.ext_method("mcp/apps/call", params), 2)
        await backend.disconnect()
        assert await backend.connect()
        mcp_loader._replace_server_catalog(backend)
        with pytest.raises(RequestError, match="APP_SERVER_UNAVAILABLE"):
            await host.ext_method("mcp/apps/call", params)
        events = host._sessions[sid].agent.session_log.events_of_type(INTERACTION_EVENT)
        assert [(e["data"]["status"], e["data"].get("error")) for e in events] == [
            ("started", None), ("failed", "APP_SERVER_UNAVAILABLE"),
        ]
        assert [c["name"] for c in calls(record)] == ["list_flights"]


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["eof", "open-stream"])
@pytest.mark.parametrize("reply", ["result", "tool-error", "rpc-error", "invalid-result"])
async def test_known_app_reply_survives_its_execution_deadline(tmp_path, monkeypatch, reply, trigger):
    import anyio
    from mcp.shared.message import SessionMessage

    async with environment(tmp_path, monkeypatch) as (host, _, _, backend, sid, record):
        send, peer_read = anyio.create_memory_object_stream()
        peer_send, receive = anyio.create_memory_object_stream(1)
        expire = None

        @asynccontextmanager
        async def deadline(_delay):
            nonlocal expire
            task = asyncio.current_task()
            fired = False

            def expire_now():
                nonlocal fired
                fired = True
                task.cancel()

            expire = expire_now
            try:
                yield
            except asyncio.CancelledError as error:
                if fired:
                    raise TimeoutError() from error
                raise

        def native_deadline(delay):
            nonlocal expire
            timer = asyncio.timeout(delay)
            expire = lambda: timer.reschedule(asyncio.get_running_loop().time())
            return timer

        def eof():
            backend._invalidate_session("closed after the reply")
            expire()

        if trigger == "open-stream":
            original_receive = receive.receive

            async def receive_at_deadline():
                frame = await original_receive()
                expire()
                return frame

            monkeypatch.setattr(receive, "receive", receive_at_deadline)

        params = request(sid, interactionId="known-at-deadline", name="refresh_flights", arguments={"previous": 1})
        async with peer_read, peer_send, mcp_loader.ClientSession(
            receive, send, on_eof=eof if trigger == "eof" else None,
        ) as wire:
            wire._tool_output_schemas["refresh_flights"] = {
                "type": "object", "required": ["revision"], "properties": {"revision": {"type": "integer"}},
            }
            monkeypatch.setattr(backend.session, "call_tool", wire.call_tool)
            with monkeypatch.context() as patch:
                patch.setattr(mcp_loader, "_timeout", native_deadline if hasattr(asyncio, "timeout") else deadline)
                action = asyncio.create_task(host.ext_method("mcp/apps/call", params))
                try:
                    sent = (await asyncio.wait_for(peer_read.receive(), 2)).message.root
                    assert sent.method == "tools/call"
                    if reply == "rpc-error":
                        frame = types.JSONRPCError(jsonrpc="2.0", id=sent.id,
                            error=types.ErrorData(code=-32000, message="fixture business error"))
                    else:
                        frame = types.JSONRPCResponse(jsonrpc="2.0", id=sent.id, result={
                            "content": [{"type": "text", "text": "fixture response"}], "isError": reply == "tool-error",
                            "structuredContent": {"revision": "invalid" if reply == "invalid-result" else 2},
                        })
                    await peer_send.send(SessionMessage(types.JSONRPCMessage(frame)))
                    if trigger == "eof":
                        await peer_send.aclose()
                    result = await asyncio.wait_for(action, 2)
                finally:
                    if not action.done():
                        action.cancel()
                    await asyncio.gather(action, return_exceptions=True)
        if reply in {"result", "tool-error"}:
            assert result["structuredContent"] == {"revision": 2}
            assert bool(result.get("isError")) == (reply == "tool-error")
        else:
            assert result["isError"]
            detail = "fixture business error" if reply == "rpc-error" else "Invalid structured content"
            assert detail in result["content"][0]["text"]
        await backend.disconnect()
        assert await backend.connect()
        mcp_loader._replace_server_catalog(backend)
        assert await host.ext_method("mcp/apps/call", params) == result
        assert [e["data"]["status"] for e in host._sessions[sid].agent.session_log.events_of_type(INTERACTION_EVENT)] == [
            "started", "completed",
        ]
        assert [c["name"] for c in calls(record)] == ["list_flights"]


@pytest.mark.asyncio
@pytest.mark.parametrize("eof", [False, True], ids=["ordinary-timeout", "deadline-after-eof"])
async def test_app_tool_deadline_persists_the_observed_transport_outcome(tmp_path, monkeypatch, eof):
    import anyio

    async with environment(tmp_path, monkeypatch) as (host, _, _, backend, sid, record):
        tool = next(t for t in backend.tools if t.remote_name == "refresh_flights")
        monkeypatch.setattr(tool, "_execute_timeout", .3)
        send, peer_read = anyio.create_memory_object_stream()
        peer_send, receive = anyio.create_memory_object_stream()
        params = request(sid, interactionId="deadline", name=tool.remote_name, arguments={"previous": 1})
        async with peer_read, peer_send, mcp_loader.ClientSession(receive, send) as blocked:
            monkeypatch.setattr(backend.session, "call_tool", blocked.call_tool)
            action = asyncio.create_task(host.ext_method("mcp/apps/call", params))

            async def wait_until_queued():
                while not send.statistics().tasks_waiting_send:
                    await asyncio.sleep(0)

            try:
                await asyncio.wait_for(wait_until_queued(), 2)
                if eof:
                    # The writer is still busy when the execution deadline expires.
                    await peer_send.aclose()
                    with pytest.raises(RequestError, match="MCP_APP_OUTCOME_UNKNOWN"):
                        await asyncio.wait_for(action, 2)
                else:
                    result = await asyncio.wait_for(action, 2)
                    assert result["isError"] and "timed out" in result["content"][0]["text"]
            finally:
                if not action.done():
                    action.cancel()
                await asyncio.gather(action, return_exceptions=True)

        await backend.disconnect()
        assert await backend.connect()
        mcp_loader._replace_server_catalog(backend)
        events = host._sessions[sid].agent.session_log.events_of_type(INTERACTION_EVENT)
        if eof:
            assert [(e["data"]["status"], e["data"].get("error")) for e in events] == [
                ("started", None), ("failed", "MCP_APP_OUTCOME_UNKNOWN"),
            ]
            with pytest.raises(RequestError, match="MCP_APP_OUTCOME_UNKNOWN"):
                await host.ext_method("mcp/apps/call", params)
        else:
            assert [e["data"]["status"] for e in events] == ["started", "completed"]
            assert await host.ext_method("mcp/apps/call", params) == result
        assert [c["name"] for c in calls(record)] == ["list_flights"]


@pytest.mark.asyncio
async def test_card_retry_joins_closing_transport_with_the_latest_login(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch) as (host, _, _, backend, sid, record):
        original = await host.ext_method("mcp/apps/snapshot", request(sid))
        login_file = tmp_path / "hosted-login.json"
        login_file.write_text(json.dumps({"access_token": "fixture-first"}))
        auth = mcp_loader.DynamicBearerAuth(auth_file=str(login_file))
        auth.app_scope = auth.current_app_scope()
        monkeypatch.setattr(backend, "auth", auth)
        monkeypatch.setattr(mcp_loader, "_mcp_auth_file", str(login_file))
        monkeypatch.setattr(mcp_loader, "_mcp_auth_token", "")
        definition = ResolvedMcpServer(backend.name, {"command": backend.command, "args": backend.args, "env": backend.env},
                                       "user", "fixture", None, None, "fixture.json", "fixture")
        reading, release_config = threading.Event(), threading.Event()

        def read_sources(_):
            reading.set()
            assert release_config.wait(4)
            return {backend.name: definition}

        monkeypatch.setattr(mcp_loader, "_mcp_config_path", "fixture.json")
        monkeypatch.setattr(mcp_loader, "_read_registered_servers", read_sources)
        monkeypatch.setattr(mcp_loader, "_mcp_server_definitions", {backend.name: definition})
        monkeypatch.setattr(mcp_loader, "_mcp_reconnect_locks", {})
        monkeypatch.setattr(mcp_loader, "_mcp_status", {})
        closing, release = asyncio.Event(), asyncio.Event()
        close = backend._close_owned_connection

        async def slow_close():
            closing.set()
            await release.wait()
            await close()

        monkeypatch.setattr(backend, "_close_owned_connection", slow_close)
        replacement = asyncio.create_task(mcp_loader.reconnect_mcp_server(backend.name, retry_if=lambda _: True))
        retry = None
        try:
            assert await asyncio.to_thread(reading.wait, 2)
            login_file.write_text(json.dumps({"access_token": "fixture-during-config"}))
            assert auth.app_scope_changed()
            release_config.set()
            await asyncio.wait_for(closing.wait(), 2)
            assert backend in mcp_loader._mcp_connections and backend.session is not None
            with pytest.raises(RequestError, match="APP_SERVER_UNAVAILABLE"):
                await host.ext_method("mcp/apps/resource", request(sid, uri=original["resourceUri"]))
            retry = asyncio.create_task(host.ext_method("mcp/apps/snapshot", request(sid, retryConnection=True)))
            login_file.write_text(json.dumps({"access_token": "fixture-second"}))
            assert auth.app_scope_changed()
            release.set()
            assert (await replacement)["success"]
            assert await retry == {**original, "retryConnectionUsed": True}
            page = await host.ext_method("mcp/apps/resource", request(sid, uri=original["resourceUri"]))
            assert page["contents"][0]["uri"] == original["resourceUri"]
            assert [entry["name"] for entry in calls(record)] == ["list_flights"]
        finally:
            release_config.set()
            release.set()
            await asyncio.gather(replacement, return_exceptions=True)
            if retry is not None:
                await asyncio.gather(retry, return_exceptions=True)
            for connection in mcp_loader._mcp_connections:
                if connection is not backend:
                    await connection.disconnect()


@pytest.mark.asyncio
async def test_manual_retry_cannot_reopen_a_service_being_disconnected(monkeypatch):
    name = "revoked-while-reading"
    reading, release_read = threading.Event(), threading.Event()
    closing, release_close = asyncio.Event(), asyncio.Event()
    definition = ResolvedMcpServer(name, {"url": "https://fixture.test"}, "connector",
                                   "test", "travel", "Travel", "fixture.json", "fixture")

    def read_sources(_):
        reading.set()
        assert release_read.wait(3)
        return {name: definition}

    async def close_transport():
        closing.set()
        await release_close.wait()

    async def unexpected_handshake(_):
        pytest.fail("disconnect already revoked this connection")

    monkeypatch.setattr(mcp_loader, "_mcp_connections", [
        SimpleNamespace(name=name, session=None, tools=[], disconnect=close_transport, _interrupted_source=None),
    ])
    monkeypatch.setattr(mcp_loader, "_mcp_config_path", "fixture.json")
    monkeypatch.setattr(mcp_loader, "_mcp_server_definitions", {name: definition})
    monkeypatch.setattr(mcp_loader, "_mcp_connection_epochs", {name: object()})
    monkeypatch.setattr(mcp_loader, "_mcp_status", {})
    monkeypatch.setattr(mcp_loader, "_mcp_reconnect_locks", {})
    monkeypatch.setattr(mcp_loader, "_read_registered_servers", read_sources)
    monkeypatch.setattr(mcp_loader, "_reconnect_mcp_server_locked", unexpected_handshake)
    mcp_loader._record_status(name, "failed")
    retry = asyncio.create_task(mcp_loader.prepare_mcp_app_connection(
        name, lambda: frozenset({"travel"}), None, retry_connection=True,
    ))
    try:
        assert await asyncio.to_thread(reading.wait, 2)
        disconnect = asyncio.create_task(mcp_loader.disconnect_mcp_server(name))
        try:
            await asyncio.wait_for(closing.wait(), 2)
            release_read.set()
            with pytest.raises(mcp_loader.McpAppError, match="APP_SERVER_UNAVAILABLE"):
                await retry
        finally:
            release_close.set()
            await disconnect
        assert mcp_loader._mcp_status[name].state == "disabled"
    finally:
        release_read.set()
        await asyncio.gather(retry, return_exceptions=True)


@pytest.mark.asyncio
async def test_history_open_renews_changed_hosted_login_without_a_prompt(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch) as (host, client, llm, backend, session_id, record):
        first = await host.ext_method("mcp/apps/snapshot", request(session_id))
        login_file = tmp_path / "auth.json"
        def login(token):
            login_file.write_text(json.dumps({"access_token": token, "office_identity": "fixture"}))
        login("fixture-before")
        auth = mcp_loader.DynamicBearerAuth(auth_file=str(login_file))
        auth.app_scope = auth.current_app_scope()
        monkeypatch.setattr(backend, "auth", auth)
        login("fixture-after")
        renewals = []
        async def reconnect(name, *, expected_session):
            assert expected_session is backend.session
            renewals.append(name)
            auth.app_scope = auth.current_app_scope()
            mcp_loader._replace_server_catalog(backend)
            return {"success": True}
        monkeypatch.setattr(mcp_loader, "reconnect_mcp_server", reconnect)
        sending, release_notice, delivered = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def slow_notice(method, _params):
            assert method == "mcp/status_changed"
            sending.set()
            await release_notice.wait()
            delivered.set()

        monkeypatch.setattr(client, "ext_notification", slow_notice)
        stale = request(session_id, uri=first["resourceUri"])
        with pytest.raises(RequestError, match="APP_SERVER_CHANGED"):
            await host.ext_method("mcp/apps/resource", stale)
        with pytest.raises(RequestError, match="APP_SERVER_UNAVAILABLE"):
            await host.ext_method("mcp/apps/snapshot", request(session_id, retryConnection=True, retryConnectionUsed=True))

        async def join_replacement(name):
            mcp_loader._begin_mcp_connection(name)
            mcp_loader._replace_server_catalog(backend)

        with monkeypatch.context() as patch:
            patch.setattr(mcp_loader, "wait_for_mcp_server", join_replacement)
            with pytest.raises(RequestError, match="APP_SERVER_UNAVAILABLE"):
                await host.ext_method("mcp/apps/snapshot", request(session_id, retryConnection=True))
        assert not renewals
        current = await asyncio.wait_for(host.ext_method("mcp/apps/snapshot", request(session_id)), .5)
        await asyncio.wait_for(sending.wait(), 1)
        assert not delivered.is_set()
        release_notice.set()
        await asyncio.wait_for(delivered.wait(), 1)
        assert current == first
        page = await host.ext_method("mcp/apps/resource", stale)
        assert page["contents"][0]["uri"] == first["resourceUri"]
        assert renewals == [backend.name] and len(llm.requests) == llm.initial_request_count and len(calls(record)) == 1


@pytest.mark.asyncio
async def test_repeated_session_reload_preserves_resources_and_interaction_deduplication(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch) as (host, conn, llm, backend, session_id, record):
        snapshot = await host.ext_method('mcp/apps/snapshot', request(session_id))
        params = request(session_id, interactionId='same-write', name='refresh_flights', arguments={'previous': 1})
        first = await host.ext_method('mcp/apps/call', params)
        for _ in range(3):
            await host.load_session(str(tmp_path), session_id)
            assert await host.ext_method('mcp/apps/snapshot', request(session_id)) == snapshot
            resource = await host.ext_method('mcp/apps/resource', request(session_id, uri=snapshot['resourceUri']))
            assert resource['contents'][0]['mimeType'] == 'text/html;profile=mcp-app'
            assert await host.ext_method('mcp/apps/call', params) == first
            assert [item['name'] for item in calls(record)] == ['list_flights', 'refresh_flights']
        assert len(llm.requests) == llm.initial_request_count


@pytest.mark.asyncio
async def test_request_connector_context_preserves_session_and_existing_card(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch) as (host, conn, llm, backend, session_id, record):
        original = await host.ext_method('mcp/apps/snapshot', request(session_id))
        state = host._sessions[session_id]
        controls = (state.thinking_enabled, state.execution_profile)
        messages = deepcopy(state.agent.messages)
        monkeypatch.setattr(backend, 'connector_id', 'travel')
        context = {'selected_connector_ids': ['travel'], 'connector_statuses': [
            {'id': 'travel', 'name': 'Travel', 'status': 'connected'}]}
        # Read-only restoration also works while the next turn is preparing.
        state._prompt_in_progress = True
        try:
            first = await host.ext_method('mcp/apps/snapshot', request(session_id, connectorContext=context))
            second_context = {**context, 'selected_connector_ids': ['travel', 'other']}
            second = await host.ext_method('mcp/apps/snapshot', request(session_id, connectorContext=second_context))
            assert first == second == original
            resource = await host.ext_method('mcp/apps/resource', request(session_id,
                connectorContext=second_context, uri=original['resourceUri']))
            assert resource['contents'][0]['uri'] == original['resourceUri']
        finally:
            state._prompt_in_progress = False
        result = await host.ext_method('mcp/apps/call', request(session_id,
            connectorContext=context, interactionId='context-refresh',
            name='refresh_flights', arguments={'previous': 1}))
        assert result['structuredContent']['revision'] == 2
        assert host._sessions[session_id] is state
        assert (state.thinking_enabled, state.execution_profile) == controls
        assert state.selected_connector_ids == set()
        assert state.connector_statuses is None
        assert state.agent.messages == messages
        assert len(llm.requests) == llm.initial_request_count
        # A successful App request never grants the model or subsequent requests access.
        with pytest.raises(RequestError, match='APP_CONNECTOR_DISABLED'):
            await host.ext_method('mcp/apps/snapshot', request(session_id))
        state.selected_connector_ids.add('travel')
        for denied in [
            {**context, 'selected_connector_ids': []},
            {**context, 'connector_statuses': [{'id': 'travel', 'name': 'Travel', 'status': 'disconnected'}]},
            {**context, 'connector_status_unavailable': True},
            {'selected_connector_ids': ['travel']},
        ]:
            for method, fields in [
                ('snapshot', {}),
                ('resource', {'uri': original['resourceUri']}),
                ('call', {'interactionId': 'denied',
                          'name': 'refresh_flights', 'arguments': {'previous': 1}}),
            ]:
                with pytest.raises(RequestError, match='APP_CONNECTOR_DISABLED'):
                    await host.ext_method('mcp/apps/' + method, request(session_id, connectorContext=denied, **fields))
        assert [item['name'] for item in calls(record)] == ['list_flights', 'refresh_flights']
        # Existing hosts without the new field retain session authorization.
        assert await host.ext_method('mcp/apps/snapshot', request(session_id)) == original


@pytest.mark.asyncio
async def test_malformed_app_connector_context_never_falls_back_to_session_grants(tmp_path, monkeypatch):
    async with environment(tmp_path, monkeypatch) as (host, conn, llm, backend, session_id, record):
        monkeypatch.setattr(backend, 'connector_id', 'travel')
        host._sessions[session_id].selected_connector_ids.add('travel')
        for context in [None, [], {}, {'selected_connector_ids': 'travel'},
                        {'selected_connector_ids': ['travel'], 'connector_statuses': 'connected'},
                        {'selected_connector_ids': ['travel'], 'connector_status_unavailable': 'false'}]:
            with pytest.raises(RequestError, match='MCP_APP_INVALID_REQUEST'):
                await host.ext_method('mcp/apps/snapshot', request(session_id, connectorContext=context))
        assert len(calls(record)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reconnect", [False, True], ids=["catalog-refresh", "new-connection"])
async def test_open_app_uses_current_connection_without_reopening_or_reexecuting(tmp_path, monkeypatch, reconnect):
    async with environment(tmp_path, monkeypatch) as (host, _, llm, backend, session_id, record):
        snapshot = await host.ext_method("mcp/apps/snapshot", request(session_id))
        assert "bindingId" not in snapshot
        params = request(session_id, interactionId="before-reconnect", name="refresh_flights", arguments={"previous": 1})
        first = await host.ext_method("mcp/apps/call", params)
        replacement = None
        replacement_log = tmp_path / "replacement-calls.jsonl"
        try:
            if reconnect:
                await backend.disconnect()
                replacement = mcp_loader.MCPServerConnection(backend.name, command=backend.command,
                    args=backend.args, env={"MCP_APPS_FIXTURE_LOG": str(replacement_log)},
                    headers={"Authorization": "Bearer refreshed-fixture"}, connect_timeout=10)
                monkeypatch.setattr(mcp_loader, "_mcp_connections", [replacement])
                mcp_loader._begin_mcp_connection(backend.name)
                assert await replacement.connect(), replacement.last_error
                mcp_loader._replace_server_catalog(replacement)
            else:
                mcp_loader._replace_server_catalog(backend)

            # Keep the original card. No new snapshot request or business tool execution.
            resource = await host.ext_method("mcp/apps/resource", request(session_id, uri=snapshot["resourceUri"]))
            assert resource["contents"][0]["uri"] == snapshot["resourceUri"]
            assert await host.ext_method("mcp/apps/call", params) == first
            result = await host.ext_method("mcp/apps/call", {**params, "interactionId": "after-reconnect"})
            assert result["structuredContent"]["revision"] == (1 if reconnect else 3)
            assert await host.ext_method("mcp/apps/call", {**params, "interactionId": "after-reconnect"}) == result
            if reconnect:
                assert [item["name"] for item in calls(replacement_log)] == ["refresh_flights"]
                assert [item["name"] for item in calls(record)] == ["list_flights", "refresh_flights"]
            else:
                assert [item["name"] for item in calls(record)] == ["list_flights", "refresh_flights", "refresh_flights"]
            assert len(llm.requests) == llm.initial_request_count
            assert (await host.ext_method("mcp/apps/snapshot", request(session_id))) == snapshot
        finally:
            if replacement is not None:
                await replacement.disconnect()


def header_fixture(tmp_path, definition):
    root = tmp_path / "travel" / "root"
    root.mkdir(parents=True)
    uri = "ui://flight-fixture/search.html"
    (root / "plugin.json").write_text(json.dumps({
        "name": "travel", "version": "1.1.0",
        "extensions": {"com.raccoon": {"conversationHeader": {
            "resourceUri": uri, "tool": "refresh_flights", "badgeTool": "list_flights",
        }}},
    }))
    activation = "507b02a7-c724-4282-ac35-ff723dc1c3ef"
    config = {"x-raccoon-standard-plugin": activation, "env": {"PLUGIN_ROOT": str(root)}}
    return replace(definition, config=config), {
        "id": "travel", "version": "1.1.0", "serverName": definition.name,
        "activation": activation, "resourceUri": uri,
    }


@pytest.mark.asyncio
async def test_header_reuses_the_active_plugin_without_model_history(tmp_path, monkeypatch, standard_flights):
    definition, header = header_fixture(tmp_path, standard_flights)
    async with environment(tmp_path, monkeypatch, standard_definition=definition) as (
        host, _, llm, backend, original, record,
    ):
        session = (await host.new_session(str(tmp_path))).session_id
        preparations = []
        prepare = mcp_loader.prepare_mcp_app_connection

        async def track_prepare(*args, **kwargs):
            preparations.append(kwargs.get("retry_connection", False))
            return await prepare(*args, **kwargs)

        monkeypatch.setattr(mcp_loader, "prepare_mcp_app_connection", track_prepare)
        active = backend.session
        messages = deepcopy(host._sessions[session].agent.messages)
        base = {"sessionId": session, "header": header}
        badge = {**base, "interactionId": "badge", "name": "list_flights", "arguments": {}}
        assert (await host.ext_method("mcp/apps/call", badge))["structuredContent"]["revision"] == 2
        page = await host.ext_method("mcp/apps/resource", {**base, "uri": header["resourceUri"]})
        assert "Flights" in page["contents"][0]["text"]
        bound = {**header, "binding": page["headerBinding"]}
        refresh = {**base, "header": bound, "interactionId": "refresh",
                   "name": "refresh_flights", "arguments": {"previous": 2}}
        result = await host.ext_method("mcp/apps/call", refresh)
        assert result["structuredContent"]["revision"] == 3
        assert host._sessions[session].agent.messages == messages
        assert backend.session is active and len(llm.requests) == llm.initial_request_count
        assert preparations == [False, True]  # Badge, explicit open. No reconnect on bound calls.
        assert not any(e["type"].startswith("mcp-app/") for e in
                       host._sessions[session].agent.session_log._active_events())
        for index, (change, error) in enumerate([
            ({"name": "model_only"}, "APP_TOOL_NOT_ALLOWED"),
            ({"sessionId": original}, "APP_BINDING_EXPIRED"),
            ({"header": header}, "APP_TOOL_NOT_ALLOWED"),
            ({"header": {**bound, "version": "2"}}, "APP_SERVER_CHANGED"),
            ({"header": {**bound, "activation": "retired"}}, "APP_SERVER_CHANGED"),
            ({"header": {**bound, "id": "other"}}, "APP_SERVER_CHANGED"),
            ({"toolCallId": "flights-original"}, "MCP_APP_INVALID_REQUEST"),
        ]):
            with pytest.raises(RequestError, match=error):
                await host.ext_method("mcp/apps/call", {**refresh, "interactionId": f"bad-{index}", **change})
        with pytest.raises(RequestError, match="APP_RESOURCE_NOT_ALLOWED"):
            await host.ext_method("mcp/apps/resource", {**base, "uri": "flight://details/1"})
        with pytest.raises(RequestError, match="APP_RESOURCE_NOT_ALLOWED"):
            await host.ext_method("mcp/apps/resource", {
                **base, "header": {**header, "resourceUri": "ui://other"}, "uri": "ui://other"})
        backend.app_generation += 1
        with pytest.raises(RequestError, match="APP_BINDING_EXPIRED"):
            await host.ext_method("mcp/apps/call", {**refresh, "interactionId": "expired"})
        assert [r["name"] for r in calls(record)] == ["list_flights", "list_flights", "refresh_flights"]


@pytest.mark.asyncio
async def test_header_permission_cancel_and_revocation_are_scoped(tmp_path, monkeypatch, standard_flights):
    definition, header = header_fixture(tmp_path, standard_flights)
    async with environment(tmp_path, monkeypatch, standard_definition=definition) as (
        host, _, llm, backend, session, record,
    ):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def before(context):
            if context.tool_call_id == "waiting":
                entered.set()
                await release.wait()
            return BeforeToolDecision.deny("Permission denied", "TEST_DENIED")

        class Hooks:
            def get_hooks(self):
                return (HookSpec("header-policy", ("tool.before_execution",), "before_tool", before),)

        agent = host._sessions[session].agent
        agent._plugins = (PluginDescriptor("header.policy", "1.0.0", (HookProviderPort,), Hooks),)
        params = {"sessionId": session, "header": header, "name": "list_flights", "arguments": {}}
        with pytest.raises(RequestError, match="MCP_APP_TOOL_DENIED"):
            await host.ext_method("mcp/apps/call", {**params, "interactionId": "denied"})
        waiting = {**params, "interactionId": "waiting"}
        task = asyncio.create_task(host.ext_method("mcp/apps/call", waiting))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            other = (await host.new_session(str(tmp_path))).session_id
            result = await host.ext_method("mcp/apps/call", {**waiting, "sessionId": other})
            assert result["structuredContent"]["revision"] == 2
            assert await host.ext_method("mcp/apps/cancel", {
                "sessionId": session, "interactionId": "waiting",
            }) == {"cancelled": True}
            with pytest.raises(RequestError, match="MCP_APP_OUTCOME_UNKNOWN"):
                await asyncio.wait_for(task, 5)
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
        with pytest.raises(RequestError, match="MCP_APP_INTERACTION_CONFLICT"):
            await host.ext_method("mcp/apps/call", waiting)
        monkeypatch.delitem(mcp_loader._mcp_server_definitions, backend.name)
        with pytest.raises(RequestError, match="APP_SERVER_CHANGED"):
            await host.ext_method("mcp/apps/call", {**params, "interactionId": "withdrawn"})
        assert len(calls(record)) == 2 and len(llm.requests) == llm.initial_request_count


@pytest.mark.asyncio
async def test_header_service_choice_is_explicit_and_limited_to_local_plugins(
    tmp_path, monkeypatch, standard_flights,
):
    definition, header = header_fixture(tmp_path, standard_flights)
    async with environment(tmp_path, monkeypatch, standard_definition=definition) as (
        host, _, _, _, session, record,
    ):
        params = {"sessionId": session, "header": header, "uri": header["resourceUri"]}
        definitions = mcp_loader._mcp_server_definitions
        monkeypatch.setitem(definitions, "peer", replace(definition, name="peer"))
        with pytest.raises(RequestError, match="APP_RESOURCE_NOT_ALLOWED"):
            await host.ext_method("mcp/apps/resource", params)
        path = Path(definition.config["env"]["PLUGIN_ROOT"]) / "plugin.json"
        manifest = json.loads(path.read_text())
        manifest["extensions"]["com.raccoon"]["conversationHeader"]["server"] = definition.name
        path.write_text(json.dumps(manifest))
        assert (await host.ext_method("mcp/apps/resource", params))["headerBinding"]
        monkeypatch.setitem(definitions, definition.name, replace(definition, owner="user"))
        with pytest.raises(RequestError, match="APP_SERVER_CHANGED"):
            await host.ext_method("mcp/apps/resource", params)
        assert len(calls(record)) == 1


async def test_local_result_can_restrict_reads_to_its_own_resources(tmp_path, monkeypatch, standard_flights):
    from box_agent.acp import mcp_apps

    async with environment(tmp_path, monkeypatch, standard_definition=standard_flights) as (
        host, _, _, _, session_id, _,
    ):
        saved = mcp_apps._saved_snapshot

        def restricted(state, call_id):
            snapshot = saved(state, call_id)
            snapshot["result"].setdefault("_meta", {})["com.raccoon/viewResources"] = ["flight://details/1"]
            return snapshot

        allowed = request(session_id, uri="flight://details/1")
        other = request(session_id, uri="flight://ticket/1")
        assert await host.ext_method("mcp/apps/resource", other)
        monkeypatch.setattr(mcp_apps, "_saved_snapshot", restricted)
        with pytest.raises(RequestError, match="APP_RESOURCE_NOT_ALLOWED"):
            await host.ext_method("mcp/apps/resource", other)
        assert await host.ext_method("mcp/apps/resource", allowed)
        snapshot = await host.ext_method("mcp/apps/snapshot", request(session_id))
        assert await host.ext_method("mcp/apps/resource", request(session_id, uri=snapshot["resourceUri"]))
