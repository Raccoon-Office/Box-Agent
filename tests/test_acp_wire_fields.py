import pytest

from acp import RequestError

from box_agent.acp.wire_fields import permission_input, request_metadata, response_metadata
from tests.test_acp_history_edit import CaptureLLM, adapter


@pytest.mark.asyncio
async def test_business_id_survives_restart_and_is_distinct_from_acp_handle(tmp_path):
    host = adapter(tmp_path, CaptureLLM())
    try:
        created = await host.new_session(str(tmp_path), businessSessionId="product-42")
        handle = created.session_id
        assert handle != "product-42"
        result = await host.prompt(handle, [{"type": "text", "text": "hello"}], turnId="caller-turn")
        assert result.field_meta["turnId"] == "caller-turn"
        assert result.field_meta["historyRevisionId"] == "initial"
    finally:
        await host.aclose()

    host = adapter(tmp_path, CaptureLLM())
    try:
        with pytest.raises(RequestError, match="SESSION_ID_MISMATCH"):
            await host.resume_session(str(tmp_path), handle, businessSessionId="different")
        await host.resume_session(str(tmp_path), handle, businessSessionId="product-42")
        assert host._sessions[handle].agent.session_log.header["id"] == "product-42"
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
