import asyncio
import json
import re
import socket
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from acp import RequestError
from acp.agent.connection import AgentSideConnection
from acp.schema import AgentMessageChunk, TextContentBlock

from box_agent.acp.wire_fields import permission_input, request_metadata, response_metadata
from tests.test_acp_history_edit import CaptureLLM, adapter


def test_expert_handoff_examples_use_canonical_metadata_and_returned_session_id():
    document = Path(__file__).resolve().parents[1] / "docs/integration/expert-packages.md"
    examples = [json.loads(block) for block in re.findall(r"```json\n(.*?)\n```", document.read_text(encoding="utf-8"), re.S)]
    requests = [example for example in examples if "method" in example]
    for request in requests:
        meta = request["params"].get("_meta", {})
        assert "session_id" not in meta and "sessionId" not in meta
        decoded = request_metadata(meta)
        if "expertTeam" in meta:
            assert decoded["expert_team"] == meta["expertTeam"]

    created = next(example["result"] for example in examples if "sessionId" in example.get("result", {}))
    assert UUID(created["sessionId"]).version == 7
    expert = next(request["params"]["_meta"]["expert"] for request in requests
                  if request["method"] == "session/new" and "expert" in request["params"]["_meta"])
    assert created["_meta"]["expertContext"]["expert"]["id"] == expert["id"]
    followups = [request for request in requests if request["method"] in ("session/prompt", "session/resume")]
    assert {request["method"] for request in followups} == {"session/prompt", "session/resume"}
    assert all(request["params"]["sessionId"] == created["sessionId"] for request in followups)


@asynccontextmanager
async def _wire_host(tmp_path):
    from acp.connection import Connection
    from box_agent.acp.stdio_compat import StdioTransport

    updates = []

    async def on_message(method, params, notification):
        if method == "session/update":
            updates.append(params)

    host = adapter(tmp_path, CaptureLLM())
    local, remote = socket.socketpair()
    client_reader, client_writer = await asyncio.open_connection(sock=local)
    agent_reader, agent_writer = await asyncio.open_connection(sock=remote)
    server = AgentSideConnection(host, StdioTransport(agent_reader, agent_writer), use_unstable_protocol=True)
    host._conn = server
    client = Connection(on_message, StdioTransport(client_reader, client_writer))

    async def call(method, params):
        return await asyncio.wait_for(client.send_request(method, params), 10)

    try:
        yield host, call, updates
    finally:
        await host.aclose()
        await client.close()
        await server.close()
        client_writer.close()
        agent_writer.close()
        await asyncio.gather(client_writer.wait_closed(), agent_writer.wait_closed())


_DESKTOP = {
    "clientInfo": {"name": "@raccoon/office-desktop", "version": "1.3.8"},
    "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
    "_meta": {
        "hostClientInfo": {"name": "@raccoon/office-desktop", "platform": "desktop-macos-arm64",
                           "version": "v1.3.8", "channel": "official"},
        "deviceDelegationReceiver": {"version": 1},
    },
}
_CLOUD = {
    "clientInfo": {"name": "raccoon-work-desktop", "version": "1.3.8"},
    "clientCapabilities": {},
    "_meta": {"deviceApprovalRelay": True},
}


def _display_capability(value):
    return {"clientCapabilities": {"_meta": {"boxAgentDisplayUpdates": value}}}


@pytest.mark.asyncio
@pytest.mark.parametrize("params, enabled", [
    ({}, False),
    ({"clientCapabilities": {}}, False),
    ({"clientInfo": _DESKTOP["clientInfo"], "clientCapabilities": {"terminal": True}}, False),
    ({"_meta": {"deviceApprovalRelay": True, "hostClientInfo": {"platform": "web"}}}, False),
    ({"_meta": {"hostClientInfo": {"platform": "desktop-macos-arm64"}}}, False),
    (_DESKTOP, True),
    ({"clientInfo": {"name": "custom-enterprise", "version": "1.3.8"},
      "_meta": {"hostClientInfo": {"name": "custom-enterprise", "platform": "desktop-windows-x64",
                                   "channel": "official"}}}, True),
    (_CLOUD, True),
    (_display_capability({"version": 1}), True),
    (_DESKTOP | _display_capability(False), False),
    (_DESKTOP | _display_capability({"version": 1, "enabled": False}), False),
    (_CLOUD | _display_capability({"version": 2}), False),
    (_DESKTOP | _display_capability({"version": True}), False),
    (_display_capability({"version": 1.0}), False),
    (_display_capability({"version": "1"}), False),
    (_display_capability(None), False),
])
async def test_display_updates_are_negotiated_during_initialize(tmp_path, params, enabled):
    async with _wire_host(tmp_path) as (host, call, updates):
        response = await call("initialize", {"protocolVersion": 1, **params})
        assert response["agentCapabilities"]["_meta"]["boxAgentDisplayUpdates"] == {
            "version": 1, "enabled": enabled,
        }
        session = await call("session/new", {
            "cwd": str(tmp_path), "mcpServers": [],
            "_meta": {"followUpSuggestions": not enabled},
        })
        # A session flag cannot enable unnegotiated background model requests.
        assert not host._sessions[session["sessionId"]].follow_up_suggestions_enabled
        result = await call("session/prompt", {
            "sessionId": session["sessionId"], "prompt": [{"type": "text", "text": "hello"}],
        })
        assert result["stopReason"] == "end_turn"
        messages = [item["update"] for item in updates]
        assert "".join(u["content"]["text"] for u in messages
                       if u["sessionUpdate"] == "agent_message_chunk") == "generated-answer"
        notices = [u for u in messages if u["sessionUpdate"] == "tool_call_update"]
        if enabled:
            assert {"llm_output", "turn_usage"} <= {u["rawOutput"]["type"] for u in notices}
        else:
            assert notices == []


@pytest.mark.asyncio
async def test_display_negotiation_is_connection_local_for_embedded_callers(tmp_path):
    first = adapter(tmp_path, CaptureLLM())
    second = adapter(tmp_path, CaptureLLM())
    try:
        opted_in = await first.initialize(1, client_capabilities=_display_capability({"version": 1})["clientCapabilities"])
        standard = await second.initialize(1, client_capabilities={})
        assert opted_in.agent_capabilities.field_meta["boxAgentDisplayUpdates"]["enabled"] is True
        assert standard.agent_capabilities.field_meta["boxAgentDisplayUpdates"]["enabled"] is False
        assert first._display_updates_enabled and not second._display_updates_enabled
    finally:
        await asyncio.gather(first.aclose(), second.aclose())


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_display_capability_never_filters_real_tool_results(tmp_path, monkeypatch, enabled):
    from box_agent.agent import Agent
    from box_agent.events import (
        ContentEvent, DoneEvent, LLMActivityEvent, ProgressEvent, StopReason, SubAgentEvent,
        SummarizationEvent, ToolCallResult, ToolCallStart, WebSearchEvent,
    )

    async def run(self, **kwargs):
        yield LLMActivityEvent(step=1, payload={"phase": "provider_stream"})
        yield ProgressEvent(step=1, content="working")
        yield SummarizationEvent(estimated_tokens=100, api_tokens=100, token_limit=90)
        # IDs and third-party results may look exactly like display payloads.
        yield ToolCallStart("agent-progress-1", "echo", {"text": "ping"})
        yield SubAgentEvent("agent-progress-1", "nested", ProgressEvent(step=1, content="child"))
        yield WebSearchEvent("agent-progress-1", {"results": []})
        yield ToolCallResult("agent-progress-1", "echo", True, "pong", raw_output={"type": "turn_usage"})
        yield ToolCallStart("error", "echo", {})
        yield ToolCallResult("error", "echo", False, "", error="tool failed")
        yield ContentEvent(content="done")
        yield DoneEvent(stop_reason=StopReason.END_TURN, final_content="done")

    monkeypatch.setattr(Agent, "run_events", run)
    async with _wire_host(tmp_path) as (_, call, updates):
        await call("initialize", {"protocolVersion": 1, **(_DESKTOP if enabled else {})})
        session = await call("session/new", {"cwd": str(tmp_path), "mcpServers": []})
        reply = await call("session/prompt", {
            "sessionId": session["sessionId"], "prompt": [{"type": "text", "text": "start"}],
        })
        assert reply["stopReason"] == "end_turn"
        messages = [item["update"] for item in updates]
        assert [u["toolCallId"] for u in messages if u["sessionUpdate"] == "tool_call"] == ["agent-progress-1", "error"]
        results = [u for u in messages if u["sessionUpdate"] == "tool_call_update"]
        if enabled:
            types = {u["rawOutput"]["type"] for u in results if not u.get("content")}
            assert {"agent_activity_v1", "agent_progress", "context_compaction",
                    "sub_agent_progress", "web_search", "turn_usage"} <= types
            results = [u for u in results if u.get("content")]
        assert [(u["toolCallId"], u["status"]) for u in results] == [
            ("agent-progress-1", "completed"), ("error", "failed"),
        ]
        assert results[0]["rawOutput"]["type"] == "turn_usage"
        assert "tool failed" in results[1]["content"][0]["content"]["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_child_write_receipt_survives_display_negotiation(tmp_path, monkeypatch, enabled):
    import hashlib

    from box_agent.agent import Agent
    from box_agent.events import DoneEvent, StopReason, SubAgentEvent, ToolCallResult, ToolCallStart
    from box_agent.tools.file_tools import AppendTool

    target = tmp_path / "report.txt"
    target.write_bytes(b"old")

    async def run(self, **kwargs):
        yield ToolCallStart("parent", "sub_agent", {})
        result = await AppendTool(workspace_dir=str(tmp_path)).invoke({"path": target.name, "content": "-new"})
        assert result.success
        inner = ToolCallResult("child-write", "append_file", True, result.content, raw_output=result.raw_output)
        yield SubAgentEvent("parent", "report", inner, sub_agent_id="child")
        yield ToolCallResult("parent", "sub_agent", True, "done")
        yield DoneEvent(stop_reason=StopReason.END_TURN, final_content="done")

    monkeypatch.setattr(Agent, "run_events", run)
    async with _wire_host(tmp_path) as (_, call, updates):
        await call("initialize", {"protocolVersion": 1, **(_DESKTOP if enabled else {})})
        session = await call("session/new", {"cwd": str(tmp_path), "mcpServers": []})
        result = await call("session/prompt", {
            "sessionId": session["sessionId"], "prompt": [{"type": "text", "text": "write"}],
        })
        assert result["stopReason"] == "end_turn" and target.read_bytes() == b"old-new"
        parent = [n["update"] for n in updates if n["update"].get("toolCallId") == "parent"]
        receipt, = [u["rawOutput"] for u in parent if isinstance(u.get("rawOutput"), dict)
                    and u["rawOutput"].get("fileChangesVersion") == 2]
        assert receipt["sessionId"] == session["sessionId"]
        assert receipt["parentToolCallId"] == "parent" and receipt["subAgentId"] == "child"
        assert receipt["taskId"] == parent[0]["_meta"]["taskId"]
        assert receipt["turnId"] == parent[0]["_meta"]["turnId"]
        assert receipt["fileChanges"] == [{
            "path": target.name, "beforeSha256": hashlib.sha256(b"old").hexdigest(),
            "afterSha256": hashlib.sha256(b"old-new").hexdigest(),
        }]
        assert parent[-1]["status"] == "completed"


@pytest.mark.asyncio
async def test_expert_wire_contract_rejects_old_team_field_without_disrupting_peer_session(tmp_path):
    async with _wire_host(tmp_path) as (host, call, updates):
        initialized = await call("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        assert initialized["_meta"]["expertPackageDownload"] == 1
        assert "expert_package_download" not in initialized["_meta"]
        peer = await call("session/new", {"cwd": str(tmp_path), "mcpServers": []})
        original = host._sessions[peer["sessionId"]]
        team = {"id": "review-team", "name": "Review team", "leader": {"id": "lead", "name": "Lead"}}
        with pytest.raises(RequestError, match="Expected ACP field expertTeam") as error:
            await call("session/new", {"cwd": str(tmp_path), "mcpServers": [], "_meta": {"expert_team": team}})
        assert error.value.code == -32602
        with pytest.raises(RequestError, match="INVALID_DEVICE_EXPERT") as error:
            await call("session/new", {"cwd": str(tmp_path), "mcpServers": [], "_meta": {
                "device": {"version": 1}, "deviceExpert": {"id": "local"}, "expertTeam": team,
            }})
        assert error.value.code == -32602
        assert host._sessions[peer["sessionId"]] is original
        reply = await call("session/prompt", {
            "sessionId": peer["sessionId"], "prompt": [{"type": "text", "text": "continue"}],
            "_meta": {"turnId": "peer-turn"},
        })
        assert reply["stopReason"] == "end_turn"
        assert any(update["sessionId"] == peer["sessionId"] and
                   update["update"]["sessionUpdate"] == "agent_message_chunk" for update in updates)

        created = await call("session/new", {
            "cwd": str(tmp_path), "mcpServers": [], "_meta": {"expertTeam": team, "hostCapabilities": {}},
        })
        assert UUID(created["sessionId"]).version == 7
        assert created["_meta"]["expertContext"]["expertTeam"]["id"] == team["id"]
        assert "expert_context" not in created["_meta"]
        assert "expert_team" not in created["_meta"]["expertContext"]
        resumed = await call("session/resume", {
            "sessionId": created["sessionId"], "cwd": str(tmp_path), "mcpServers": [],
            "_meta": {"expertTeam": team},
        })
        assert resumed["_meta"]["expertContext"]["expertTeam"]["id"] == team["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("reopen", [False, True])
async def test_restored_device_expert_excludes_team_without_losing_session(tmp_path, reopen):
    host = adapter(tmp_path, CaptureLLM())
    host._conn.ext_method = AsyncMock()
    device = {"version": 1}
    try:
        created = await host.new_session(str(tmp_path), [], device=device, deviceExpert={"id": "local"})
        sid = created.session_id
        original = host._sessions[sid]
        if reopen:
            await host.aclose()
            host = adapter(tmp_path, CaptureLLM())
            host._conn.ext_method = AsyncMock()
        team = {"id": "team", "name": "Team", "leader": {"id": "lead", "name": "Lead"}}
        with pytest.raises(RequestError, match="INVALID_DEVICE_EXPERT"):
            await host.resume_session(str(tmp_path), sid, device=device, expertTeam=team)
        if not reopen:
            assert host._sessions[sid] is original
        restored = await host.resume_session(str(tmp_path), sid, device=device,
                                             deviceExpert={"id": "local"}, expertTeam=None)
        assert restored.field_meta["deviceExpert"] == {"id": "local"}
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_device_tool_requirements_match_enabled_session_tools(tmp_path):
    host = adapter(tmp_path, CaptureLLM())
    host._conn.ext_method = AsyncMock()
    names = ["device_list", "session_start"]
    expert = {"id": "team-helper", "name": "Helper", "requiredSkills": names,
              "skillBindings": [{"source": "TOOL", "slug": name} for name in names]}
    try:
        ordinary = await host.new_session(str(tmp_path), [], expert=expert, device=None)
        assert not set(names).intersection(host._sessions[ordinary.session_id].agent.tools)
        created = await host.new_session(str(tmp_path), [], expert=expert, device={"version": 1})
        assert set(names) <= host._sessions[created.session_id].agent.tools.keys()
        host._conn.ext_method.assert_not_called()
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_running_resume_returns_original_turn_and_preserves_peer_and_final_delivery(tmp_path, monkeypatch):
    from acp.connection import Connection
    from box_agent.acp.stdio_compat import StdioTransport

    monkeypatch.chdir(tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()
    updates = []

    class BlockingLLM(CaptureLLM):
        calls = 0

        async def generate_stream(self, *args, **kwargs):
            self.calls += 1
            if self.calls == 1:
                entered.set()
                await release.wait()
            async for event in super().generate_stream(*args, **kwargs):
                yield event

    async def on_message(method, params, notification):
        if method == "session/update":
            updates.append(params)

    llm = BlockingLLM()
    host = adapter(tmp_path, llm)
    local, remote = socket.socketpair()
    client_reader, client_writer = await asyncio.open_connection(sock=local)
    agent_reader, agent_writer = await asyncio.open_connection(sock=remote)
    server = AgentSideConnection(host, StdioTransport(agent_reader, agent_writer), use_unstable_protocol=True)
    host._conn = server
    client = Connection(on_message, StdioTransport(client_reader, client_writer))

    async def call(method, params):
        return await asyncio.wait_for(client.send_request(method, params), 10)

    first = None
    try:
        await call("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        created = await call("session/new", {"cwd": str(tmp_path), "mcpServers": []})
        slow = created["sessionId"]
        peer = (await call("session/new", {"cwd": str(tmp_path), "mcpServers": []}))["sessionId"]
        state = host._sessions[slow]
        log = state.agent.session_log
        writer = log._handle
        first = asyncio.create_task(call("session/prompt", {
            "sessionId": slow, "prompt": [{"type": "text", "text": "original task"}],
            "_meta": {"turnId": "original-turn"},
        }))
        await asyncio.wait_for(entered.wait(), 5)
        for cwd in (str(tmp_path), "."):
            resumed = await call("session/resume", {"sessionId": slow, "cwd": cwd, "mcpServers": []})
            assert resumed["_meta"]["runStatus"] == "running"
            assert resumed["_meta"]["turnId"] == "original-turn"
            assert resumed["_meta"]["historyRevisionId"] == "initial"
            assert resumed["_meta"]["capabilities"] == created["_meta"]["capabilities"]
            assert "run_status" not in resumed["_meta"]
            assert host._sessions[slow] is state
            assert state.agent.session_log is log and log._handle is writer
            assert not writer.closed and not first.done()
            assert llm.calls == 1

        with pytest.raises(RequestError) as mismatch:
            await call("session/resume", {"sessionId": slow, "cwd": str(tmp_path / "other"), "mcpServers": []})
        assert mismatch.value.code == -32012
        assert mismatch.value.data["code"] == "SESSION_WORKSPACE_MISMATCH"
        for method, meta in (("session/resume", {"replayFromTurnId": "original-turn"}), ("session/load", {})):
            with pytest.raises(RequestError) as busy:
                await call(method, {"sessionId": slow, "cwd": str(tmp_path), "mcpServers": [], "_meta": meta})
            assert busy.value.code == -32010
            assert busy.value.data["code"] == "SESSION_BUSY"

        response = await call("session/prompt", {
            "sessionId": peer, "prompt": [{"type": "text", "text": "independent task"}],
            "_meta": {"turnId": "peer-turn"},
        })
        assert response["stopReason"] == "end_turn" and not first.done()
        assert llm.calls == 2
        release.set()
        response = await first
        assert response["stopReason"] == "end_turn"
        assert response["_meta"]["turnId"] == "original-turn"
        assert host._sessions[slow] is state and not state.cancelled
        assert llm.calls == 2
        assert sum(event["type"] == "turn/end" for event in log.events) == 1
        assert log.replay().messages[-1].content == "generated-answer"
        for session_id, turn in ((slow, "original-turn"), (peer, "peer-turn")):
            assert any(item["sessionId"] == session_id and
                       item["update"]["sessionUpdate"] == "agent_message_chunk" and
                       item["update"]["content"]["text"] == "generated-answer" and
                       item["update"]["_meta"]["turnId"] == turn for item in updates)
    finally:
        release.set()
        if first is not None:
            await asyncio.gather(first, return_exceptions=True)
        await host.aclose()
        await client.close()
        await server.close()
        client_writer.close()
        agent_writer.close()
        await asyncio.gather(client_writer.wait_closed(), agent_writer.wait_closed())


@pytest.mark.asyncio
async def test_session_update_serializes_matching_turn_ids_and_preserves_replay_metadata(tmp_path):
    host = adapter(tmp_path, CaptureLLM())
    connection = AgentSideConnection.__new__(AgentSideConnection)
    transport = AsyncMock()
    connection._conn = transport
    host._conn = connection
    update = AgentMessageChunk(
        session_update="agent_message_chunk",
        content=TextContentBlock(type="text", text="hello"),
        field_meta={"replay": True, "eventId": "1:0"},
    )

    try:
        assert await host._send("session", "caller-turn", update)
        transport.send_notification.assert_awaited_once_with(
            "session/update",
            {
                "sessionId": "session",
                "_meta": {"turnId": "caller-turn"},
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "hello"},
                    "_meta": {"replay": True, "eventId": "1:0", "turnId": "caller-turn"},
                },
            },
        )
    finally:
        await host.aclose()


@pytest.mark.asyncio
async def test_new_session_returns_distinct_uuid7_and_resumes_its_log_after_restart(tmp_path):
    host = adapter(tmp_path, CaptureLLM())
    try:
        created = await host.new_session(str(tmp_path))
        handle = created.session_id
        assert UUID(handle).version == 7 and str(UUID(handle)) == handle
        assert (await host.new_session(str(tmp_path))).session_id != handle
        result = await host.prompt(handle, [{"type": "text", "text": "hello"}], turnId="caller-turn")
        assert result.field_meta["turnId"] == "caller-turn"
        assert result.field_meta["historyRevisionId"] == "initial"
    finally:
        await host.aclose()

    host = adapter(tmp_path, CaptureLLM())
    try:
        await host.resume_session(str(tmp_path), handle)
        assert host._sessions[handle].agent.session_log.header["id"] == handle
    finally:
        await host.aclose()


def test_named_fields_do_not_rewrite_user_maps_or_tool_arguments():
    options = {"custom_flag": {"turnId": "opaque", "file_name": "README.md"}}
    meta = request_metadata({
        "filesystemPolicy": {"sessionWorkspaceRoot": "/home", "allowedDirectories": []},
        "hostCapabilities": {"connectorDiscovery": 1, "connectorRecommendation": 1, "connectorSearch": 1},
        "connectorContinuation": {"skipConnectorIds": ["first", "second"]},
        "connectorDiscovery": {"schemaVersion": 1, "entries": [{"executionReady": True}]},
        "connectorCli": [{"id": "paper", "commands": ["pcx"]}],
        "envContext": {"cli": {"my_tool": "/bin/tool"}, "cliOwners": [{"id": "paper", "command": "my_tool"}]},
        "sessionContinuation": {"messages": [{"imageRefs": [{"mediaType": "image/png"}]}]},
        "inputContext": {"userRequest": "use file_name"},
        "vendor": options,
    })
    assert meta == {
        "filesystem_policy": {"session_workspace_root": "/home", "allowed_directories": []},
        "host_capabilities": {"connector_discovery": 1, "connector_recommendation": 1, "connector_search": 1},
        "connector_continuation": {"skip_connector_ids": ["first", "second"]},
        "connector_discovery": {"schema_version": 1, "entries": [{"execution_ready": True}]},
        "connector_cli": [{"id": "paper", "commands": ["pcx"]}],
        "env_context": {"cli": {"my_tool": "/bin/tool"}, "cli_owners": [{"id": "paper", "command": "my_tool"}]},
        "session_continuation": {"messages": [{"image_refs": [{"media_type": "image/png"}]}]},
        "input_context": {"userRequest": "use file_name"},
        "vendor": options,
    }
    assert response_metadata({"capabilities": {"history_revision_versions": [1]}, "vendor": options}) == {
        "capabilities": {"historyRevisionVersions": [1]}, "vendor": options,
    }
    assert permission_input({
        "grant_directory": "/home", "arguments": options, "chat_reference_delete": {"fingerprints": {}},
        "skill_id": "sample", "requested_scope": "install:sample", "deviceApprovalTurnId": "t",
        "prohibited": True,
    }) == {
        "grantDirectory": "/home", "requestedScope": "install:sample", "deviceApprovalTurnId": "t",
        "prohibited": True,
    }
    with pytest.raises(RequestError, match="Expected ACP field targetTurnId"):
        request_metadata({"historyEdit": {"targetTurnId": "a", "target_turn_id": "b"}})


@pytest.mark.parametrize("raw", [
    {"turn_id": "obsolete"},
    {"self_evolve": {"learn": True}},
    {"selfEvolve": {"use_experience": True}},
    {"turnId": "same", "turn_id": "same"},
    {"historyEdit": {"target_turn_id": "old", "expectedRevisionId": "initial"}},
    {"userDecision": {"decision_kind": "choice"}},
])
def test_declared_snake_case_request_fields_are_rejected(raw):
    with pytest.raises(RequestError, match="Expected ACP field"):
        request_metadata(raw)

def test_plan_approval_decodes_only_canonical_plan_id():
    assert request_metadata({"planApproval": {"planId": "p"}}) == {"plan_approval": {"plan_id": "p"}}
    with pytest.raises(RequestError):
        request_metadata({"planApproval": {"planId": "p", "plan_id": "stale"}})


def test_receipt_translates_owned_keys_and_preserves_tool_payload():
    from box_agent.acp import _tool_result_raw_output

    vendor = {"turn_id": "opaque", "after_sha256": "vendor", "tool_calls": []}
    raw = {"file_changes_version": 2, "file_changes": [{"before_sha256": None, "after_sha256": "h"}],
           "vendor_key": vendor}
    policy = {"type": "policy_decision", "tool_name": "write", "retry_count": 1, "requested_scope": "fs"}
    assert _tool_result_raw_output(raw, "", policy, session_id="s", task_id="k", turn_id="t") == {
        "fileChangesVersion": 2, "fileChanges": [{"beforeSha256": None, "afterSha256": "h"}],
        "vendor_key": vendor, "sessionId": "s", "taskId": "k", "turnId": "t",
        "policyDecision": {"type": "policy_decision", "toolName": "write", "retryCount": 1, "requestedScope": "fs"},
    }

    opaque = {"file_changes": [{"before_sha256": "vendor"}]}
    assert _tool_result_raw_output(opaque, "", None, turn_id="t") == {**opaque, "turnId": "t"}
    device_result = {"turnId": "child", "taskId": "child-task", "options": {"turn_id": "custom"}}
    assert _tool_result_raw_output(device_result, "", None, task_id="parent-task", turn_id="parent") == device_result


def test_activity_uses_canonical_fields_only_at_owned_paths():
    from box_agent.acp.wire_fields import activity_output

    assert activity_output({"tool_name": "write", "argument_chars": 2, "seconds_since_provider_chunk": 1}) == {
        "toolName": "write", "argumentChars": 2, "secondsSinceProviderChunk": 1,
    }
