from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from acp import RequestError
from acp.agent.connection import AgentSideConnection
from acp.schema import AgentMessageChunk, TextContentBlock

from box_agent.acp.wire_fields import permission_input, request_metadata, response_metadata
from tests.test_acp_history_edit import CaptureLLM, adapter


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
        "connectorDiscovery": {"schemaVersion": 1, "entries": [{"executionReady": True}]},
        "envContext": {"cli": {"my_tool": "/bin/tool"}},
        "sessionContinuation": {"messages": [{"imageRefs": [{"mediaType": "image/png"}]}]},
        "inputContext": {"userRequest": "use file_name"},
        "vendor": options,
    })
    assert meta == {
        "filesystem_policy": {"session_workspace_root": "/home", "allowed_directories": []},
        "connector_discovery": {"schema_version": 1, "entries": [{"execution_ready": True}]},
        "env_context": {"cli": {"my_tool": "/bin/tool"}},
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


def test_plan_and_activity_use_canonical_fields_only_at_owned_paths():
    from box_agent.acp.wire_fields import activity_output, plan_snapshot, tool_receipt

    plan = {"type": "plan_snapshot", "approval": {"plan_id": "p", "request_id": "r"},
            "plan": {"updated_at": "now", "extension": {"created_at": "opaque"}}}
    expected = {"type": "plan_snapshot", "approval": {"planId": "p", "requestId": "r"},
                "plan": {"updatedAt": "now", "extension": {"created_at": "opaque"}}}
    assert plan_snapshot(plan) == tool_receipt(plan) == expected
    assert activity_output({"tool_name": "write", "argument_chars": 2, "seconds_since_provider_chunk": 1}) == {
        "toolName": "write", "argumentChars": 2, "secondsSinceProviderChunk": 1,
    }
