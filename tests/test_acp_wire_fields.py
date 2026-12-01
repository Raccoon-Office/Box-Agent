from uuid import UUID

import pytest

from acp import RequestError

from box_agent.acp.wire_fields import permission_input, request_metadata, response_metadata
from tests.test_acp_history_edit import CaptureLLM, adapter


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
    assert permission_input({"grant_directory": "/home", "arguments": options}) == {
        "grantDirectory": "/home", "arguments": options,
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
