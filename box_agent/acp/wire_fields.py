"""Translate Box-owned ACP metadata at the host boundary.

Only declared object paths have a schema. Map keys, content blocks, arbitrary tool
arguments/results and extension data pass through unchanged.
"""

from __future__ import annotations

from typing import Any

from acp import RequestError


_POLICY_FIELDS = "tool_name retry_count requested_scope temporary_supported persistent_supported persistent_label"
_TOKEN_FIELDS = "prompt_tokens completion_tokens total_tokens cached_tokens"

_FIELDS = {
    "toolContext": "task_id turn_id policy_decision",
    "toolContext.policyDecision": _POLICY_FIELDS,
    "toolReceipt": "session_id task_id turn_id policy_decision file_changes_version file_changes",
    "planSnapshot.approval": "request_id plan_id",
    "planSnapshot.plan": "created_at updated_at",
    "activity": "tool_name argument_chars seconds_since_provider_chunk",
    "toolReceipt.fileChanges": "before_sha256 after_sha256",
    "toolReceipt.policyDecision": _POLICY_FIELDS,
    "artifact.policyDecision": _POLICY_FIELDS,
    "llmUsage": _TOKEN_FIELDS,
    "expertProgress": "visible_rules",
    "expertProgress.team": "execution_mode",
    "expertProgress.members": "source_expert_id",
    "expertProgress.leader": "source_expert_id",
    "expertProgress.orchestration": "review_checklist",
    "expertProgress.orchestration.workstreams": "member_id",
    "request": (
        "task_id turn_id session_mode expert_team llm_binding reasoning_effort "
        "raccoon_thinking_level deep_think execution_profile host_client_info host_capabilities "
        "permission_mode filesystem_policy officev3_permissions_override artifact_mode workspace_layout "
        "env_context session_continuation history_edit input_context selection_context database_context "
        "change_checkpoint selected_skill_names selected_connector_ids connector_discovery self_evolve "
        "connector_statuses connector_status_unavailable connector_continuation component_continuation "
        "user_decision billing_resume memory_preload_receipt browser_host_binding goal_objective "
        "ui_language session_title image_attachment_paths plan_approval plan_approval_decision "
        "plan_approval_request_id desktop_request_id auto_recovery force_occupy recovery_turn_id artifact_scope_new "
        "incomplete_source_run_id writing_skill change_tracking source_client_platform idle_session_resume "
        "force_plan_start require_plan_approval follow_up_suggestions auto_approve_plan skip_plan_approval"
    ),
    "request.selfEvolve": "use_experience",
    "request.hostClientInfo": "os_version device_id",
    "request.hostCapabilities": (
        "skillhub_install skillhub_search connector_discovery connector_recommendation connector_search "
        "runtime_environment managed_mcp_config execution_result_partial"
    ),
    "request.filesystemPolicy": "session_workspace_root allowed_directories filesystem_scope",
    "request.workspaceLayout": (
        "selected_root_dir selected_root_kind project_root_dir session_workspace_dir artifact_root_dir "
        "artifact_mode upgrade_reason fallback_applied"
    ),
    "request.envContext": "skills_dir browser_tools browser_connector image_service memory_configured",
    "request.envContext.obsidian": (
        "vault_name vault_path vault_root cli_path app_path cli_available app_running"
    ),
    "request.envContext.hyperframes": "setup_supported",
    "request.envContext.runtimes.python": "shell_path sandbox_path",
    "request.envContext.runtimes.node": "node_modules",
    "request.llmBinding": "max_tokens context_window routing_mode profile_id profile_revision auto_routing",
    "request.planApproval": "request_id plan_id",
    "request.historyEdit": "target_turn_id expected_revision_id",
    "request.sessionContinuation": (
        "schema_version product_session_id source_session_id source_task_id target_task_id"
    ),
    "request.sessionContinuation.messages": "image_refs",
    "request.changeCheckpoint": "checkpoint_dir max_file_bytes",
    "request.userDecision": (
        "task_id request_id decision_kind tool_call_id request_type selected_option_id "
        "selected_option_label custom_text missing_fields"
    ),
    "request.connectorDiscovery": "schema_version catalog_revision state_revision",
    "request.connectorDiscovery.entries": "auth_mode reason_code execution_ready",
    "request.componentContinuation": "request_id tool_call_id component_id skip_component_id",
    "request.connectorContinuation": "request_id tool_call_id connector_id skip_connector_id skip_connector_ids",
    "request.memory": "tenant_id user_id",
    "response": (
        "history_revision_id expert_package_download raccoon_thinking connector_discovery session_replay "
        "history_import history_import_control desktop_memory expert_context self_evolve"
    ),
    "response.raccoonThinking": "protocol_version",
    "response.historyImportControl": "protocol_version",
    "response.historyImport": "protocol_version",
    "response.sessionReplay": "protocol_version",
    "response.selfEvolve": "protocol_version",
    "response.selfEvolve.defaults": "use_experience",
    "response.desktopMemory": "protocol_version attempt_log_v1",
    "response.capabilities": (
        "session_continuation_versions history_revision_versions managed_mcp_config_versions "
        "change_checkpoint_versions execution_result_partial_versions skillhub_search_versions skillhub_install_versions "
        "runtime_environment_versions connector_discovery_versions"
    ),
    "response.expertContext": "expert_team unavailable_optional_skills",
    "request.llmBinding.autoRouting.models": "ability_level context_window max_tokens",
    "request.sessionContinuation.messages.imageRefs": "media_type",
    "response.skills": "user_visible allow_override allowed_tools required_skills related_skills broken_reason",
    "response.expertContext.expertTeam": "execution_mode",
    "response.expertContext.expertTeam.members": "source_expert_id",
    "response.expertContext.expertTeam.leader": "source_expert_id",
    "response.expertContext.expertTeam.orchestration": "stage_count workstream_count required_workstreams",
    "response.expertContext.expertTeam.orchestration.requiredWorkstreams": "member_id",
    "artifact": (
        "rel_path abs_path absolute_path produced_at tool_call_id layout_id edit_mode session_id task_id "
        "turn_id artifact_id artifact_revision_id manifest_path artifact_type artifact_rel_path mime_type size_bytes "
        "requested_width requested_height image_mode reference_images alt_text aigc_metadata_applied output_dir "
        "transaction_state backup_path policy_decision file_changes_version file_changes"
    ),
    "artifact.fileChanges": "before_sha256 after_sha256",
    "permission": (
        "requested_scope temporary_supported persistent_supported persistent_label grant_directory turn_id invocation_id"
    ),
}


def _wire_name(field: str) -> str:
    first, *parts = field.split("_")
    return first + "".join(word.capitalize() for word in parts)


_ENCODE = {
    path: {name: _wire_name(name) for name in fields.split()}
    for path, fields in _FIELDS.items()
}
_HOST_PERMISSION_FIELDS = {
    "type", "scope", "reason", "command", "risk", "path", "operation", "blocked", "prohibited",
    "deviceApprovalTurnId", *_ENCODE["permission"],
}
_DECODE = {path: {wire: local for local, wire in names.items()} for path, names in _ENCODE.items()}
_PATHS = {path.rsplit(".", 1)[0] for path in _FIELDS} | set(_FIELDS)


def _translate(value: Any, path: str, *, encode: bool) -> Any:
    if path not in _PATHS:
        return value
    if isinstance(value, list):
        return [_translate(item, path, encode=encode) for item in value]
    if not isinstance(value, dict):
        return value
    names = (_ENCODE if encode else _DECODE).get(path, {})
    converted = {}
    for key, item in value.items():
        if not encode and key in _ENCODE.get(path, {}):
            raise RequestError(-32602, f"Expected ACP field {_ENCODE[path][key]} at {path}")
        target = names.get(key, key)
        wire = target if encode else _ENCODE.get(path, {}).get(target, key)
        item = _translate(item, f"{path}.{wire}", encode=encode)
        if target in converted and converted[target] != item:
            raise RequestError(-32602, f"Conflicting ACP metadata field: {wire}")
        converted[target] = item
    return converted


def request_metadata(meta: dict) -> dict:
    return _translate(meta, "request", encode=False)


def response_metadata(meta: dict) -> dict:
    return _translate(meta, "response", encode=True)


def permission_input(raw: dict) -> dict:
    return _translate({key: value for key, value in raw.items() if key in _HOST_PERMISSION_FIELDS}, "permission", encode=True)


def artifact_output(raw: dict) -> dict:
    return _translate(raw, "artifact", encode=True)


def tool_receipt(raw: dict) -> dict:
    if raw.get("type") == "plan_snapshot":
        raw = plan_snapshot(raw)
    path = "toolReceipt" if raw.get("file_changes_version") in (1, 2) else "toolContext"
    return _translate(raw, path, encode=True)


def plan_snapshot(raw: dict) -> dict:
    return _translate(raw, "planSnapshot", encode=True)


def activity_output(raw: dict) -> dict:
    return _translate(raw, "activity", encode=True)


def llm_usage(usage: dict | None) -> dict | None:
    return _translate(usage, "llmUsage", encode=True)


def expert_progress(raw: dict) -> dict:
    return _translate(raw, "expertProgress", encode=True)
