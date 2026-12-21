"""C1 characterization of the pre-Engine setup and Agent tool contract.

The fixed C1/C5 fixtures remain intact. Enumerated C5 changes, session-cwd
descriptions, PPT entry contracts, tool handoffs, child execution, background
retention, connector search, managed runtimes and schedule frequency descriptions
apply before exact comparisons.
Network/runtime discovery is isolated; setup, tools, stores and Agent are real.
"""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from box_agent.agent import Agent
from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.memory import MemoryManager
from box_agent.plugins.cua import driver as cua_driver
from box_agent.tools import bash_tool, image_generation_tool, mcp_loader, mcp_tool_catalog
from box_agent.tools import setup as tool_setup
from box_agent.tools import skill_loader as skill_loader_module
from box_agent.tools.base import build_tool_name_index
from box_agent.tools.mcp_loader import MCPTool
from box_agent.tools.runtime import SkillRuntimeContext


_ALWAYS_BASE = {"create_scheduled_task", "mcp_config"}
_SKILLS = {"get_skill", "list_skills"}
_ENSURE_CUA_READY_SCHEMA = {
    "aliases": [],
    "schema": {
        "name": "ensure_cua_ready",
        "description": (
            "Prepare native desktop computer-use, then discover its actions with tool_search. "
            "Only for native apps, OS dialogs and desktop screenshots; not browser readiness. "
            "Never downloads drivers, grants OS permissions or enables local JavaScript."
        ),
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
}
_LIST_SKILLS_SCHEMA = {
    "aliases": [],
    "schema": {
        "name": "list_skills",
        "description": (
            "List or search locally installed Skill names, descriptions and availability. "
            "Use an empty query to browse all available Skills, or an exact name to "
            "diagnose an unavailable Skill. This does not load instructions or access "
            "SkillHub. Follow next_offset for more results; if revision changes, restart "
            "from offset 0. Use get_skill to read a chosen Skill."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "default": ""},
                "offset": {"type": "integer", "minimum": 0, "default": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
            },
            "additionalProperties": False,
        },
    },
}
_ALWAYS_WORKSPACE = {
    "request_user_input", "request_user_decision", "report_execution_result",
    "obsidian_create_note", "obsidian_update_note", "obsidian_daily_note",
    "publish_artifact", "read_video",
}
_FILES = {
    "read_file", "query_jsonl", "validate_table", "search_files", "write_file", "append_file", "edit_file", "apply_patch",
    "read_email", "extract_email_attachment",
}
_JOB_CONTROLS = {"job_output", "job_list", "job_kill"}
_BASH = {"bash"} | _JOB_CONTROLS
_TODO = {"todo_read", "todo_write"}
_MEMORY = {"memory_read", "memory_write", "memory_search", "memory_list_corrections", "memory_write_correction", "memory_supersede_correction", "memory_delete_correction"}
_SANDBOX = {"execute_code", "sandbox_status", "install_python_packages"}
_GOALS = {"goal_read", "goal_write"}
_FLAGS_OFF = {
    "enable_file_tools": False,
    "enable_bash": False,
    "enable_todo": False,
    "enable_sub_agent": False,
    "enable_skills": False,
    "enable_mcp": False,
}
_IMAGE_LABEL_SCHEMA_CHANGES = json.loads(
    (Path(__file__).parent / "fixtures/tool_engine/image_label_schema_changes.json").read_text(encoding="utf-8")
)
_TODO_SCHEMAS = json.loads(
    (Path(__file__).parent / "fixtures/tool_engine/todo_schemas.json").read_text(encoding="utf-8")
)
_SCHEMA_FIXTURE = Path(__file__).parent / "fixtures/tool_engine/c1_schemas.json"
_LEAN_TOOL_PROMPT_CHANGES = json.loads(
    (Path(__file__).parent / "fixtures/tool_engine/lean_tool_prompt_changes.json").read_text(encoding="utf-8")
)
_COMPACT_TOOL_DESCRIPTION_CHANGES = json.loads(
    (Path(__file__).parent / "fixtures/tool_engine/compact_tool_description_changes.json").read_text(
        encoding="utf-8"
    )
)
_PUBLISH_ARTIFACT_SCHEMA = {
    "aliases": [],
    "schema": {
        "name": "publish_artifact",
        "description": (
            "After creating and checking a main user-facing file, declare it as "
            "a primary user-facing artifact. Call once for each requested deliverable. "
            "Already published builder outputs and images "
            "do not need this call. Use it to promote selected intermediate files. "
            "For a self-contained single-file script deliverable with verifiable ownership, first call "
            "action=begin with its final path; generate and check the file at the returned "
            "staging_path, then action=commit with the returned write_id. Only commit "
            "replaces the final path and records generation. Plain publication never "
            "proves who generated an existing file. HTML with relative assets and directory "
            "builders must keep their existing generation/publication flow. Use action=abort to discard staging."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string",
                         "description": "Required for publish/begin: final file path inside the session workspace."},
                "action": {"type": "string", "enum": ["publish", "begin", "commit", "abort"],
                           "default": "publish"},
                "write_id": {"type": "string",
                             "description": "Required for commit/abort: exact transaction ID from begin."},
            },
            "additionalProperties": False,
        },
    },
}

_C5_SCHEMA_CHANGES = json.loads(
    (Path(__file__).parent / "fixtures/tool_engine/c5_schema_changes.json").read_text()
)
_CWD_SCHEMA_CHANGES = json.loads(
    (Path(__file__).parent / "fixtures/tool_engine/session_cwd_schema_changes.json").read_text()
)
_CWD_SCHEMA_CHANGES["write_file"][0]["after"] = (
    "Prefer a path relative to the active file root (the configured working root). "
    "Absolute paths are used exactly as supplied."
)
_PPTX_ENTRY_SCHEMA_CHANGES = json.loads(
    (Path(__file__).parent / "fixtures/tool_engine/pptx_entry_schema_changes.json").read_text()
)
_TOOL_HANDOFF_SCHEMA_CHANGES = json.loads(
    (Path(__file__).parent / "fixtures/tool_engine/tool_handoff_schema_changes.json").read_text()
)
_BROWSER_MODE_SCHEMA_CHANGES = {
    "mcp_config": (
        {
            "path": ["input_schema", "properties", "mode", "description"],
            "before": (
                "Required for set_browser_mode. Switching resets this session's tabs, "
                "login and form state; other sessions are unaffected."
            ),
            "after": (
                "Session launch mode. A switch may discard tabs and unsaved form edits. "
                "Embedded hosts control panel visibility and may retain profile cookies."
            ),
        },
    ),
}
_IMAGE_CONTEXT_SCHEMA_CHANGES = {
    "inspect_images": (
        {
            "path": ["description"],
            "before": "Inspect 1-6 local PNG/JPEG images. proxy returns a vision model's written analysis; native shows image pixels to you in your next request, so you must record your findings before reading another batch. Never modifies files.",
            "after": "Inspect 1-20 local PNG, JPEG, or WebP images (first frame for animated WebP). Ask a question about the images. The runtime delivers pixels to an image-capable main model or returns a vision model's written answer. Never modifies files.",
        },
        {
            "path": ["input_schema", "properties", "image_paths", "maxItems"],
            "before": 6, "after": 20,
        },
        {
            "path": ["input_schema", "properties", "image_paths", "description"],
            "before": "Local PNG/JPEG paths. Relative paths resolve from the active session cwd.",
            "after": "Local PNG, JPEG, or WebP paths. Relative paths resolve from the active session cwd.",
        },
        {
            "path": ["input_schema", "properties", "strategy"],
            "before": {"type": "string", "enum": ["proxy", "native"], "default": "proxy",
                       "description": "proxy asks the configured vision utility model and returns text; native attaches canonical image blocks transiently to the active main model's next request."},
            "remove": True,
        },
        {
            "path": ["input_schema", "required"],
            "before": ["image_paths", "instruction"], "after": ["image_paths", "question"],
        },
    ),
}
_BACKGROUND_OUTPUT_SCHEMA_CHANGES = json.loads(
    (Path(__file__).parent / "fixtures/tool_engine/background_output_schema_changes.json").read_text()
)
_JSONL_DESCRIPTION_CHANGES = json.loads(
    (Path(__file__).parent / "fixtures/tool_engine/jsonl_description_changes.json").read_text()
)
_SCHEDULE_SCHEMA_CHANGES = json.loads(
    (Path(__file__).parent / "fixtures/tool_engine/schedule_schema_changes.json").read_text(encoding="utf-8")
)
_CONNECTOR_SEARCH_SCHEMA = json.loads(
    (Path(__file__).parent / "fixtures/tool_engine/connector_search_schema.json").read_text(
        encoding="utf-8"
    )
)
_EMAIL_SCHEMAS = json.loads(
    (Path(__file__).parent / "fixtures/tool_engine/email_schemas.json").read_text(encoding="utf-8")
)
_VIDEO_SCHEMA = json.loads(
    (Path(__file__).parent / "fixtures/tool_engine/video_schema.json").read_text(encoding="utf-8")
)
_BASH_LIFETIME_PARAMETER = (
    "Optional background-process lifetime. 'turn' (default) is for the agent's own checks, such as "
    "previewing a page it built: bash_kill it as soon as the check is done; anything left is reclaimed "
    "when the turn ends. Use 'runtime' only when the user explicitly wants to use the service or command "
    "after the final response (e.g. 'start it so I can look'): after validating, close only the automation "
    "browser and keep the shell running; the final response gives the URL and bash_id and says it runs "
    "until bash_kill, a Box-Agent restart or client exit. Fully consumed, completed shell history is "
    "limited to the most recent 128 records per runtime."
)
_COMPACT_EXECUTOR_DESCRIPTIONS = json.loads(
    (Path(__file__).parent / "fixtures/tool_engine/compact_executor_descriptions.json").read_text(encoding="utf-8")
)
_C5_DISCOVERABLE = {
    "append_file", "query_jsonl", "sandbox_status",
    "mcp_config", "report_execution_result",
    "todo_read", "todo_write", "goal_read", "goal_write",
    "memory_read", "memory_search", "memory_write", "memory_list_corrections", "memory_write_correction", "memory_supersede_correction", "memory_delete_correction", "obsidian_create_note",
    "obsidian_update_note", "obsidian_daily_note", "search_skillhub", "install_skillhub_skill",
    "validate_table",
}


def _c5_names(names):
    return {_C5_SCHEMA_CHANGES["renames"].get(name, name) for name in names}


@pytest.fixture
async def isolated_setup(tmp_path, monkeypatch):
    """Keep profile files and host/runtime discovery inside this test boundary."""
    profile = tmp_path / "profile"
    profile.mkdir()
    monkeypatch.setenv("BOX_AGENT_HOME", str(profile))
    monkeypatch.delenv("BOX_AGENT_CUA_RUNTIME_CONFIG", raising=False)
    monkeypatch.setattr(cua_driver, "installed_driver", lambda: None)
    monkeypatch.setattr(mcp_loader, "_cua_service", None)
    # The fixture loader does not own process-wide MCP startup state.
    monkeypatch.setattr(mcp_loader, "_mcp_initial_connections_ready", None)
    monkeypatch.setattr(mcp_loader, "_mcp_initial_connections", {})
    monkeypatch.setenv("BOX_AGENT_OBSIDIAN_CONFIG", str(profile / "obsidian.json"))
    monkeypatch.setattr(
        skill_loader_module, "SKILL_SETTINGS_PATH", profile / "skill-settings.json"
    )
    for key in (
        *image_generation_tool._ENDPOINT_ENV,
        *image_generation_tool._API_KEY_ENV,
        image_generation_tool._TIMEOUT_ENV,
        image_generation_tool._MAX_DIM_ENV,
    ):
        monkeypatch.delenv(key, raising=False)

    # Probe boundaries only: do not replace Tool constructors or setup branches.
    monkeypatch.setattr(bash_tool.platform, "system", lambda: "Linux")
    monkeypatch.setattr(bash_tool, "_resolve_login_shell", lambda: "/bin/bash")
    monkeypatch.setattr(
        tool_setup, "build_skill_runtime_context",
        lambda **kwargs: SkillRuntimeContext({}, sandbox_mode=kwargs["sandbox_mode"]),
    )
    monkeypatch.setattr(
        tool_setup, "build_skill_execution_env",
        lambda context: {"BOX_AGENT_HOME": str(profile)},
    )
    monkeypatch.setattr(
        tool_setup, "SandboxEnvironment",
        lambda: SimpleNamespace(venv_dir=profile / "sandbox-venv"),
    )

    catalog = mcp_tool_catalog.MCPToolCatalog()
    monkeypatch.setattr(mcp_tool_catalog, "_CATALOG", catalog)
    mcp_path = profile / "config/mcp.json"
    mcp_path.parent.mkdir()
    mcp_path.write_text('{"mcpServers": {}}', encoding="utf-8")
    monkeypatch.setattr(
        tool_setup, "bootstrap_managed_mcp_config",
        lambda path: SimpleNamespace(path=mcp_path, warning=""),
    )
    # Timeout configuration is process-global; its behavior has dedicated tests.
    monkeypatch.setattr(tool_setup, "set_mcp_timeout_config", lambda **kwargs: None)
    remote = MCPTool(
        name="fixture_lookup", description="Look up a fixture record.",
        parameters={
            "type": "object",
            "properties": {"record_id": {"type": "string"}},
            "required": ["record_id"],
        },
        session=object(), server_name="fixture-server",
    )
    load_calls = []

    async def load_mcp(config_path, **kwargs):
        load_calls.append((config_path, kwargs))
        catalog.replace_server("fixture-server", [remote])
        catalog.mark_ready()
        return [remote]

    monkeypatch.setattr(tool_setup, "load_mcp_tools_async", load_mcp)
    yield SimpleNamespace(
        profile=profile, catalog=catalog, remote=remote, load_calls=load_calls,
    )
    if mcp_loader._cua_service is not None:
        await mcp_loader._cua_service.close()


def _config(env, flags=None, *, defaults=False):
    return Config(
        llm=LLMConfig(api_key="fixture-key", auth_file=str(env.profile / "auth.json")),
        agent=AgentConfig(
            workspace_dir=str(env.profile / "workspace"),
            memory_dir=str(env.profile / "memory"),
        ),
        tools=ToolsConfig(
            **({} if defaults else _FLAGS_OFF) | (flags or {}),
            skills_dir=str(env.profile / "skills"),
            mcp_config_path=str(env.profile / "config/mcp.json"),
        ),
    )


def _llm(mode):
    if mode == "none":
        return None
    capabilities = {} if mode == "unknown" else {"image_input": mode == "vision"}
    return SimpleNamespace(model="fixture-model", capabilities=capabilities)


async def _assemble(env, *, flags=None, defaults=False, llm_mode="none",
                    memory=False, sandbox=False, image_endpoint=False,
                    defer_skills=False, process_owner_id=None,
                    workspace_name="workspace"):
    config = _config(env, flags, defaults=defaults)
    if image_endpoint:
        config.image_generation.endpoint = "https://image.invalid/generate"
    llm = _llm(llm_mode)
    manager = MemoryManager(str(env.profile / "memory")) if memory else None
    tools, loader, mcp_task, skill_task = await tool_setup.initialize_base_tools(
        config, output=lambda *_: None, memory_manager=manager,
        llm=llm, defer_skills=defer_skills,
    )
    base_tools = list(tools)
    await tool_setup.await_skill_discovery(skill_task)
    loaded = await tool_setup.await_mcp_tools(mcp_task)
    tool_setup.merge_mcp_tools(tools, loaded)
    workspace = env.profile / workspace_name
    tool_setup.add_workspace_tools(
        tools, config, workspace,
        sandbox_mode=sandbox, allow_full_access=False, non_interactive=True,
        output=lambda *_: None, llm=llm, skill_loader=loader,
        process_owner_id=process_owner_id,
        env_context={"obsidian": {"enabled": False}},
    )
    return SimpleNamespace(
        config=config, tools=tools, base_tools=base_tools, loader=loader,
        mcp_task=mcp_task, skill_task=skill_task, manager=manager, llm=llm,
        workspace=workspace,
    )


def _agent(assembly, *, deferred=False):
    # This fixture compares the pre-stable tool registry and schema snapshots.
    return Agent(
        tool_interface_version=1,
        llm_client=assembly.llm, system_prompt="Fixture system prompt.",
        tools=assembly.tools, workspace_dir=str(assembly.workspace),
        deferred_mcp_loading_enabled=deferred,
    )


def _normalized_schema(schema, profile):
    # Only the isolated workspace prefix changes between test runs. Preserve
    # descriptions, parameter types, bounds, enums, defaults and array ordering.
    serialized = json.dumps(schema, ensure_ascii=False)
    serialized = serialized.replace(json.dumps(str(profile / "workspace"), ensure_ascii=False)[1:-1], "<PROFILE>/workspace")
    return json.loads(serialized.replace(json.dumps(str(profile), ensure_ascii=False)[1:-1], "<PROFILE>"))


def _apply_schedule_schema_changes(schema):
    expected = deepcopy(schema)
    for change in _SCHEDULE_SCHEMA_CHANGES["create_scheduled_task"]:
        target = expected
        *parents, field = change["path"]
        for key in parents:
            target = target[key]
        assert target[field] == change["before"], change["path"]
        target[field] = change["after"]
    return expected


def _assert_schema_contract(tools, profile):
    expected = json.loads(_SCHEMA_FIXTURE.read_text(encoding="utf-8"))["tools"]
    expected["create_scheduled_task"]["schema"] = _apply_schedule_schema_changes(
        expected["create_scheduled_task"]["schema"],
    )
    # Only the model's input is shorter. Keep the C1 snapshot and pin the
    # conditional requirements independently of the tool implementation.
    receipt = expected["report_execution_result"]["schema"]["input_schema"]
    fields = receipt["properties"]
    del fields["outcome"]["description"], fields["summary"]["description"], receipt["anyOf"]
    fields["changes"]["items"]["required"] = ["summary", "reference"]
    fields["checks"]["items"]["required"] = ["name", "status"]
    fields["criteria_evaluations"]["description"] = (
        "Use zero-based task criteria and actual evidence. Use needs_human for judgments requiring human review."
    )
    receipt["required"] = ["outcome", "summary"]
    receipt["allOf"] = [
        {
            "if": {"properties": {"outcome": {"const": outcome}}, "required": ["outcome"]},
            "then": {"required": required, "properties": {name: {"minItems": 1} for name in required}},
        }
        for outcome, required in (
            ("completed", ["changes", "checks", "criteria_evaluations"]),
            ("partial", ["changes", "known_limitations"]),
            ("needs_input", ["questions"]),
        )
    ]
    expected.update(_TODO_SCHEMAS)
    # Preserve the old fixture and enumerate the Skill Engine's public additions.
    expected["install_python_packages"] = {
        "aliases": [],
        "schema": {
            "name": "install_python_packages",
            "description": (
                "Install missing Python distributions for execute_code. Use PyPI names, "
                "e.g. python-slugify for import slugify. Does not rerun code. "
                "After success, retry the import and continue from the failed step."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "packages": {
                        "type": "array", "minItems": 1,
                        "items": {"type": "string"},
                        "description": "Distribution names only, without pip options, URLs or paths.",
                    },
                },
                "required": ["packages"],
                "additionalProperties": False,
            },
        },
    }
    expected["apply_patch"] = {
        "aliases": [],
        "schema": {
            "name": "apply_patch",
            "description": (
                "Use one patch to update multiple regions in one or more existing workspace text files. "
                "Match complete original lines. Partial lines fail even if unique. "
                "write_verified=true means the written bytes were verified."
            ),
            "input_schema": {
                "type": "object",
                "properties": {
                    "patch": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": 24_000,
                        "description": (
                            "Start with *** Begin Patch and end with *** End Patch. "
                            "Use *** Update File: path for each file and @@ for each hunk. "
                            "Prefix every content line with a space (context), - (remove) or + (add). "
                            "Copy removal and context lines in full, including indentation and unchanged text.\n\n"
                            "*** Begin Patch\n"
                            "*** Update File: orders.md\n"
                            "@@\n"
                            " ## 订单 42\n"
                            "-| 状态 | 待办 | 张三 |\n"
                            "+| 状态 | 完成 | 张三 |\n"
                            "*** Update File: summary.md\n"
                            "@@\n"
                            "-待办订单：2\n"
                            "+待办订单：1\n"
                            "*** End Patch"
                        ),
                    },
                },
                "required": ["patch"],
                "additionalProperties": False,
            },
        },
    }
    expected["list_skills"] = deepcopy(_LIST_SKILLS_SCHEMA)
    expected["publish_artifact"] = deepcopy(_PUBLISH_ARTIFACT_SCHEMA)
    expected["ensure_cua_ready"] = deepcopy(_ENSURE_CUA_READY_SCHEMA)
    expected.update(deepcopy(_EMAIL_SCHEMAS))
    expected["read_video"] = deepcopy(_VIDEO_SCHEMA)
    expected.update(json.loads(
        (Path(__file__).parent / "fixtures/tool_engine/table_validation_schema.json").read_text(encoding="utf-8")
    ))
    expected["get_skill"]["schema"]["description"] = (
        "Read a Skill's method and resource paths. Follow next_offset with the returned revision "
        "when paged. Read required_skills before their steps; related_skills are optional. "
        "Skill guidance does not grant tools or permission. Use list_skills for names and availability. "
        "When using a Skill, follow its applicable workflow, required reference files and verification, "
        "consistent with the user request and permissions. If a required step is blocked, use an "
        "available permitted recovery or report it as incomplete; do not treat required steps as optional."
    )
    expected["get_skill"]["schema"]["input_schema"]["additionalProperties"] = False
    expected["get_skill"]["schema"]["input_schema"]["properties"].update({
        "offset": {"type": "integer", "minimum": 0, "description": "Zero-based line offset; omit to read the whole Skill when it fits."},
        "limit": {"type": "integer", "minimum": 1, "description": "Maximum lines for a bounded page."},
        "revision": {"type": "string", "description": "Version returned by a previous page; restart if it changed."},
    })
    index = build_tool_name_index(tools)
    expected_call_names = set()
    for tool in tools:
        if tool.name in _JOB_CONTROLS:
            expected_call_names.update((tool.name, tool.name.replace("_", "-")))
            continue
        baseline_name = next(
            (old for old, new in _C5_SCHEMA_CHANGES["renames"].items() if new == tool.name),
            tool.name,
        )
        entry = expected[baseline_name]
        entry["schema"]["name"] = tool.name
        if tool.name in _C5_SCHEMA_CHANGES["aliases"]:
            entry["aliases"] = _C5_SCHEMA_CHANGES["aliases"][tool.name]
        if tool.name in _C5_SCHEMA_CHANGES["descriptions"]:
            entry["schema"]["description"] = _C5_SCHEMA_CHANGES["descriptions"][tool.name]
        for change in (
            *_CWD_SCHEMA_CHANGES.get(tool.name, ()),
            *_PPTX_ENTRY_SCHEMA_CHANGES.get(tool.name, ()),
            *_TOOL_HANDOFF_SCHEMA_CHANGES.get(tool.name, ()),
            *_BROWSER_MODE_SCHEMA_CHANGES.get(tool.name, ()),
            *_IMAGE_CONTEXT_SCHEMA_CHANGES.get(tool.name, ()),
            *_IMAGE_LABEL_SCHEMA_CHANGES.get(tool.name, ()),
            *_BACKGROUND_OUTPUT_SCHEMA_CHANGES.get(tool.name, ()),
            *_JSONL_DESCRIPTION_CHANGES.get(tool.name, ()),
        ):
            target = entry["schema"]
            *parents, field = change["path"]
            for key in parents:
                target = target[key]
            assert target[field] == change["before"], (tool.name, change["path"])
            if change.get("remove"):
                del target[field]
            else:
                target[field] = change["after"]
        if tool.name == "inspect_images":
            properties = entry["schema"]["input_schema"]["properties"]
            properties["question"] = properties.pop("instruction")
            properties["overview"] = {
                "type": "boolean",
                "description": (
                    "Omit for ordinary inspection, including clear text. Native inspection uses a "
                    "smaller same-size JPEG view of opaque PNGs when possible. "
                    "Set false for exact pixels or to reread text that is unclear in a preview. "
                    "Set true to opt into JPEG previews for proxy inspection."
                ),
            }
        if tool.name == "tool_search":
            entry["schema"] = _CONNECTOR_SEARCH_SCHEMA
        if tool.name == "get_skill":
            anchor = "Use list_skills for names and availability. "
            entry["schema"]["description"] = entry["schema"]["description"].replace(anchor, anchor + (
                "After compaction, reread a missing method before resuming its work; a summary is insufficient. "
                "Only for an unrelated method, set not_needed_reason to explicitly defer it for this turn. "
                "Track every required deliverable in the method and verify each once, including separate audit "
                "receipts and sidecar files; values embedded in another report do not replace required files. "
                "Reuse successful checks for unchanged inputs and files only when they cover the same requirements; "
                "confirm the delivery checklist before finishing without repeating those checks. "
            ))
            entry["schema"]["input_schema"]["properties"]["not_needed_reason"] = {
                "type": "string", "minLength": 1,
                "description": "Only when a previously read method is missing after compaction AND unrelated to this turn: explain why it is not needed instead of reading it. Do not use this for a method the user asks to resume.",
            }
        if tool.name == "query_jsonl":
            items = entry["schema"]["input_schema"]["properties"]["fields"]["items"]
            assert items.pop("pattern") == "^/"
            before = (
                "If a one-line read exceeds that limit, use another permitted file-copy "
                "method without printing the record, or report the limit; do not reserialize query "
                "data as the original text. "
            )
            assert entry["schema"]["description"].count(before) == 1
            entry["schema"]["description"] = entry["schema"]["description"].replace(before, (
                "Larger source lines return bounded fragments: follow read_file's "
                "next_byte_offset as byte_offset with the same path to read toward EOF. "
                "Do not reserialize query data as the original text. "
            ))
        if tool.name in {"read_file", "edit_file"}:
            entry["schema"]["input_schema"]["properties"]["encoding"] = {
                "type": "string", "enum": ["auto", "gbk"], "default": "auto",
                "description": "Use gbk only for known GBK files when automatic detection is ambiguous.",
            }
        if tool.name == "edit_file":
            entry["schema"]["description"] = (
                "Read first. Replace a non-empty, exact substring (old_str) within or across lines. "
                "Preserve whitespace. Include context for a unique match or set replace_all=true to "
                "change every occurrence. Trust write_verified=true for the exact edit and remaining "
                "old_str count. Do not repeat these checks with shell commands or rereads. "
                "Verify other requirements separately."
            )
            properties = entry["schema"]["input_schema"]["properties"]
            properties["old_str"].update({
                "minLength": 1,
                "description": "Exact text to replace, unique unless replace_all is true",
            })
            properties["replace_all"] = {
                "type": "boolean", "default": False,
                "description": "Replace every non-overlapping occurrence.",
            }
        if tool.name == "read_file":
            anchor = "Read a text file with line numbers and bounded pagination. "
            assert entry["schema"]["description"].count(anchor) == 1
            entry["schema"]["description"] = entry["schema"]["description"].replace(
                anchor,
                anchor + "For Word .docx files, use an available Python execution tool (prefer execute_code) "
                "with python-docx (from docx import Document) to read paragraphs and tables directly; "
                "do not try read_file first. ",
            )
            anchor = "For JSONL logs, especially those with large records, use query_jsonl to filter "
            assert entry["schema"]["description"].count(anchor) == 1
            entry["schema"]["description"] = entry["schema"]["description"].replace(
                anchor,
                "For CSV/TSV calculations, start with a small header/sample page (e.g. limit=10), "
                "then use available execution tools for full-file processing and validation "
                "instead of dumping large raw pages into the conversation. A preview does not "
                "prove full processing; explicit full-text or semantic-review requests still "
                "require all relevant records. " + anchor,
            )
            anchor = "Binary and structured document files are rejected with an actionable error. "
            assert entry["schema"]["description"].count(anchor) == 1
            entry["schema"]["description"] = entry["schema"]["description"].replace(
                anchor,
                "For .eml emails use read_email to decode MIME bodies and attachments. " + anchor,
            )
            entry["schema"]["description"] += (
                " For large text or long lines, set byte_offset (zero-based) to read up to 16 KiB "
                "without line numbering. Continue with next_byte_offset until it is null. "
                "Byte mode overrides offset/limit and reads toward EOF. Oversized line pages "
                "automatically return the first byte chunk from their starting line. "
                "Numbered output normalizes line endings; EOF newline metadata identifies "
                "the original final terminator. Use byte_offset=0 to preserve original "
                "line endings when copying text."
            )
            entry["schema"]["input_schema"]["properties"]["byte_offset"] = {
                "type": "integer", "minimum": 0,
                "description": (
                    "Starting byte (zero-based) for a text chunk of up to 16 KiB. "
                    "Use the returned next_byte_offset to continue, including mid-line. "
                    "Overrides offset/limit."
                ),
            }
        if tool.name == "sub_agent":
            read_tools = "read/search tools (`read_file`, `query_jsonl`, "
            assert entry["schema"]["description"].count(read_tools) == 1
            entry["schema"]["description"] = entry["schema"]["description"].replace(
                read_tools, "read/search tools (`read_file`, `read_email`, `query_jsonl`, ",
            )
            anchor = (
                "`bash` is available only when named explicitly and every delegated "
                "command requires one-shot parent-session approval. "
            )
            description = entry["schema"]["description"]
            assert description.count(anchor) == 1
            entry["schema"]["description"] = description.replace(
                anchor,
                "`bash` and `execute_code` may be named explicitly when the parent has them. "
                "Bash uses the parent's existing permissions and approval rules; Python "
                "uses a child-isolated kernel with the parent's runtime and workspace. "
                "`sandbox_status` reports only this child's kernels. ",
            )
            entry["schema"]["description"] += (
                " For long multi-item work, supply distinct `work_items` so the child can checkpoint "
                "finished items. Reuse the completed results in a timeout handoff. "
                "If it supplies `resume_from`, pass that value with `task: 'Continue pending items'` "
                "to resume only the checkpoint's pending items, once."
            )
            entry["schema"]["input_schema"]["properties"].update({
                "work_items": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 12,
                    "description": (
                        "Independently verifiable items for long multi-item work. Give each item a stable, distinct ID "
                        "and a self-contained brief so the child can checkpoint it and only pending items can be resumed."
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string", "minLength": 1, "maxLength": 64},
                            "task": {"type": "string", "minLength": 1, "maxLength": 800},
                        },
                        "required": ["id", "task"],
                        "additionalProperties": False,
                    },
                },
                "resume_from": {
                    "type": "string",
                    "maxLength": 80,
                    "description": (
                        "One-use reference from a sub-agent handoff. Pass this with a task placeholder; "
                        "the original permissions and pending work items are restored by the runtime."
                    ),
                },
            })
        if tool.name == "bash":
            properties = entry["schema"]["input_schema"]["properties"]
            properties["temporary_files"] = {
                "type": "array", "items": {"type": "string"}, "maxItems": 64,
                "description": "New disposable output files this foreground command will create, relative to the workspace (not inline cd). Parents must exist. Runtime reserves absent paths; existing files cannot be adopted. Write reserved files in place. Later exact rm is approval-free only while unchanged and unpublished.",
            }
            properties["command"]["description"] = (
                "Command in the active shell's syntax. "
                "Quote file paths with spaces using double quotes."
            )
        if tool.name == "write_file":
            entry["schema"]["input_schema"]["properties"]["temporary"] = {
                "type": "boolean", "default": False,
                "description": "On the final chunk, explicitly mark a new disposable file for later approval-free exact rm. Does not grant cleanup rights over existing files or published deliverables.",
            }
            entry["schema"]["input_schema"]["properties"]["cancel"] = {
                "type": "boolean", "default": False,
                "description": (
                    "Discard an uncommitted transaction for path when that target "
                    "was intentionally abandoned; pass content=''."
                ),
            }
        if tool.name == "bash":
            lifetime = entry["schema"]["input_schema"]["properties"]["lifetime"]
            assert lifetime["description"].startswith("Optional background-process lifetime. 'turn' (default) is automatically")
            lifetime["description"] = tool.parameters["properties"]["lifetime"]["description"]
            entry["schema"]["input_schema"]["properties"]["timeout"]["description"] = tool.parameters["properties"]["timeout"]["description"]
            entry["schema"]["input_schema"]["properties"]["run_in_background"]["description"] = tool.parameters["properties"]["run_in_background"]["description"]
        if tool.name == "sub_agent":
            entry["schema"]["input_schema"]["properties"]["run_in_background"] = deepcopy(
                tool.parameters["properties"]["run_in_background"]
            )
        if tool.name == "execute_code":
            properties = entry["schema"]["input_schema"]["properties"]
            assert "python_path" not in properties
            properties["python_path"] = {
                "type": "string",
                "description": (
                    "Optional absolute path to a verified application-managed Python with ipykernel. "
                    "Prefer omitting this to use the default managed environment. Do not use this "
                    "parameter to switch to a system, project or third-party runtime. Retained for "
                    "this kernel session; a path change requires a new session_id."
                ),
            }
            properties["run_in_background"] = deepcopy(
                tool.parameters["properties"]["run_in_background"]
            )
        if tool.name in _COMPACT_EXECUTOR_DESCRIPTIONS:
            entry["schema"]["description"] = (
                tool.description if tool.name == "bash" else _COMPACT_EXECUTOR_DESCRIPTIONS[tool.name]
            )
        if tool.name == "execute_code":
            anchor = "Use only application-managed Python."
            assert entry["schema"]["description"].count(anchor) == 1
            entry["schema"]["description"] = entry["schema"]["description"].replace(anchor, (
                "Read selected originals before editing. Their writable handles are closed at the end of each execute_code call, including on errors. "
                "Open, write and close an original in the same call; do not reuse its writable handles across cells. "
                "Before another save, close all writers and read the completed content again, even in the same call.\n" + anchor
            ))
        if tool.name == "request_user_decision":
            anchor = "yourself. Do not use it for missing facts; use request_user_input instead. "
            assert entry["schema"]["description"].count(anchor) == 1
            entry["schema"]["description"] = entry["schema"]["description"].replace(
                anchor, anchor +
                "Do not use this tool for command-execution or image-generation/editing authorization; "
                "call the operation tool and let its runtime handle approval. "
                "Clarify unresolved content, targets, or scope only. ",
            )
        if tool.name == "generate_image":
            anchor = "Standard Box-Agent image tool shared by CLI and ACP. "
            assert entry["schema"]["description"].count(anchor) == 1
            entry["schema"]["description"] = entry["schema"]["description"].replace(
                anchor, anchor +
                "This is the default image tool; use it unless the user explicitly selects another image service "
                "for the current image task, including that task's follow-up edits. ",
            )
            anchor = "`generate`. "
            assert entry["schema"]["description"].count(anchor) == 1
            entry["schema"]["description"] = entry["schema"]["description"].replace(
                anchor, anchor +
                "When this service is selected and the image request is clear, including an explicit request to continue, "
                "call this tool directly; the runtime handles billing confirmation. Do not ask separately for authorization. ",
            )
        for change in _COMPACT_TOOL_DESCRIPTION_CHANGES.get(tool.name, ()):
            assert change["path"][-1] == "description"
            target = entry["schema"]
            *parents, field = change["path"]
            for key in parents:
                target = target[key]
            assert target[field] == change["before"], (tool.name, change["path"])
            target[field] = change["after"]
        for change in _LEAN_TOOL_PROMPT_CHANGES.get(tool.name, ()):
            assert change["path"][-1] == "description"
            target = entry["schema"]
            *parents, field = change["path"]
            for key in parents:
                target = target[key]
            assert target[field] == change["before"], (tool.name, change["path"])
            target[field] = change["after"]
        if tool.name == "execute_code":
            properties = entry["schema"]["input_schema"]["properties"]
            del properties["session_id"]
            properties["code"]["description"] = "Python code to execute."
            properties["timeout"] = {
                "type": "integer", "minimum": 1, "maximum": 600, "default": 300,
                "description": "Execution timeout in seconds.",
            }
        if tool.name == "sub_agent":
            scope = entry["schema"]["input_schema"]["properties"]["write_scope"]
            scope["description"] = scope["description"].replace(
                "edit_file, and append_file", "edit_file, apply_patch, and append_file",
            )
        assert list(tool.aliases) == entry["aliases"], tool.name
        assert _normalized_schema(tool.to_schema(), profile) == entry["schema"], tool.name
        schema = entry["schema"]
        assert _normalized_schema(tool.to_openai_schema(), profile) == {
            "type": "function",
            "function": {
                "name": schema["name"], "description": schema["description"],
                "parameters": schema["input_schema"],
                **({"strict": False} if tool.name == "get_skill" else {}),
            },
        }, tool.name
        for declared in (tool.name, *entry["aliases"]):
            for call_name in (declared, declared.replace("_", "-")):
                expected_call_names.add(call_name)
                assert index[call_name] is tool
    assert set(index) == expected_call_names


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "options, added",
    [
        pytest.param({}, set(), id="all-flags-disabled"),
        pytest.param({"flags": {"enable_file_tools": True}}, _FILES, id="files"),
        pytest.param({"flags": {"enable_bash": True}}, _BASH, id="bash"),
        pytest.param({"flags": {"enable_todo": True}}, _TODO, id="todo"),
        pytest.param({"memory": True}, _MEMORY, id="memory-manager"),
        pytest.param({"flags": {"enable_skills": True}}, _SKILLS, id="empty-skills"),
        pytest.param(
            {"flags": {"enable_skills": True}, "defer_skills": True},
            _SKILLS, id="deferred-empty-skills",
        ),
        pytest.param({"flags": {"enable_mcp": True}}, {"fixture_lookup", "ensure_cua_ready"}, id="mcp"),
        pytest.param({"flags": {"enable_sub_agent": True}}, set(), id="subagent-no-llm"),
        pytest.param(
            {"flags": {"enable_sub_agent": True}, "llm_mode": "text"},
            {"sub_agent"} | _JOB_CONTROLS, id="subagent-text-llm",
        ),
        pytest.param({"llm_mode": "text"}, set(), id="text-only-llm"),
        pytest.param({"llm_mode": "vision"}, {"inspect_images"}, id="vision-llm"),
        pytest.param({"llm_mode": "unknown"}, {"inspect_images"}, id="unknown-vision-support"),
        pytest.param({"sandbox": True}, _SANDBOX | _JOB_CONTROLS, id="sandbox"),
        pytest.param({"image_endpoint": True}, {"generate_image"}, id="image-service"),
        pytest.param(
            {"defaults": True, "llm_mode": "text"},
            _FILES | _BASH | _TODO | _SKILLS | {"sub_agent", "fixture_lookup", "ensure_cua_ready"},
            id="config-defaults",
        ),
        pytest.param(
            {"defaults": True, "llm_mode": "vision", "memory": True,
             "sandbox": True, "image_endpoint": True, "process_owner_id": "fixture-session"},
            _FILES | _BASH | _TODO | _MEMORY | _SANDBOX | _SKILLS
            | {"sub_agent", "fixture_lookup", "ensure_cua_ready", "inspect_images", "generate_image"},
            id="all-capabilities-session-owned",
        ),
    ],
)
async def test_setup_capability_matrix_preserves_exact_tools_and_schemas(
    isolated_setup, options, added,
):
    assembly = await _assemble(isolated_setup, **options)
    expected = _c5_names(_ALWAYS_BASE | _ALWAYS_WORKSPACE | added)
    assert {tool.name for tool in assembly.tools} == expected
    assert (assembly.mcp_task is not None) == ("fixture_lookup" in added)
    assert len(isolated_setup.load_calls) == int("fixture_lookup" in added)
    assert (assembly.loader is not None) == ("get_skill" in added)
    assert (assembly.skill_task is not None) == options.get("defer_skills", False)
    agent = _agent(assembly)
    assert set(agent.tools) == expected | _GOALS | {"tool_search"}
    expected_direct = (expected - _C5_DISCOVERABLE) | {"tool_search"}
    if "read_file" in expected:
        expected_direct.add("query_jsonl")
    # Host-owned processes now receive the receipt on demand (on_demand_tool_exposure).
    assert agent.mcp_tool_exposure.prepare_tools(list(agent.tools.values())).offered_names == expected_direct
    # Agent must retain each actual setup object, including last-wins helpers.
    assembled_by_name = {tool.name: tool for tool in assembly.tools}
    assert all(agent.tools[name] is tool for name, tool in assembled_by_name.items())
    _assert_schema_contract(
        list(agent.tools.values()), isolated_setup.profile,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", [False, True], ids=["eager", "deferred"])
async def test_utility_agent_keeps_goal_tools_and_session_local_state(isolated_setup, deferred):
    agents = [
        Agent(
            llm_client=_llm("text"), system_prompt="Utility.", tools=[], tool_interface_version=1,
            workspace_dir=str(isolated_setup.profile / f"utility-{index}"),
            deferred_mcp_loading_enabled=deferred,
        )
        for index in range(2)
    ]
    expected = _GOALS | {"tool_search"}
    for agent in agents:
        assert set(agent.tools) == expected
        assert agent.goal is None
        assert agent.mcp_tool_exposure.prepare_tools(list(agent.tools.values())).offered_names == {"tool_search"}
        assert agent.tools["goal_read"]._agent is agent
        assert agent.tools["goal_write"]._agent is agent
        _assert_schema_contract(list(agent.tools.values()), isolated_setup.profile)
    assert agents[0].activated_mcp_tools is not agents[1].activated_mcp_tools
    assert agents[0].tool_result_storage is not agents[1].tool_result_storage
    result = await agents[0].tools["goal_write"].execute(action="set", objective="Fixture goal")
    assert result.success
    assert agents[0].goal.objective == "Fixture goal"
    assert agents[1].goal is None
    assert agents[0].mcp_tool_exposure.prepare_tools(list(agents[0].tools.values())).offered_names == expected
    assert agents[1].mcp_tool_exposure.prepare_tools(list(agents[1].tools.values())).offered_names == {"tool_search"}


@pytest.mark.asyncio
@pytest.mark.parametrize("defer_skills", [False, True], ids=["inline", "deferred"])
async def test_setup_preserves_shared_resources_and_session_owners(isolated_setup, defer_skills):
    skill_path = isolated_setup.profile / "skills/fixture-skill/SKILL.md"
    skill_path.parent.mkdir(parents=True)
    skill_path.write_text(
        "---\nname: fixture-skill\ndescription: A local fixture skill.\n---\nFixture instructions.\n",
        encoding="utf-8",
    )
    assembly = await _assemble(
        isolated_setup, defaults=True, llm_mode="vision", memory=True,
        sandbox=True, image_endpoint=True, defer_skills=defer_skills,
        process_owner_id="session-a",
    )
    agent = _agent(assembly)
    tools = agent.tools
    for name in _MEMORY:
        assert tools[name]._mgr is assembly.manager
    assert tools["memory_write"]._llm is assembly.llm
    assert tools["todo_write"]._store is tools["todo_read"]._store
    assert tools["get_skill"].skill_loader is assembly.loader
    assert tools["list_skills"].skill_loader is assembly.loader
    assert set(assembly.loader.loaded_skills) == {"fixture-skill"}
    assert tools["sub_agent"]._resolve_skill_loader() is assembly.loader
    assert tools["sandbox_status"]._bound_sandbox_tool is tools["execute_code"]
    assert tools["execute_code"].process_owner_id == "session-a"
    for name in ("job_output", "job_list", "job_kill"):
        base = next(tool for tool in assembly.base_tools if tool.name == name)
        assert base.process_owner_id is None
        assert tools[name] is not base
        assert tools[name].process_owner_id == tools["bash"].process_owner_id == "session-a"
        assert sum(tool.name == name for tool in assembly.tools) == 2

    other = await _assemble(
        isolated_setup, flags={"enable_bash": True, "enable_todo": True},
        sandbox=True, process_owner_id="session-b", workspace_name="workspace-b",
    )
    other_tools = _agent(other).tools
    assert other_tools["todo_read"]._store is not tools["todo_read"]._store
    assert other_tools["sandbox_status"]._bound_sandbox_tool is other_tools["execute_code"]
    assert other_tools["execute_code"] is not tools["execute_code"]
    assert other_tools["execute_code"].process_owner_id == "session-b"


@pytest.mark.asyncio
async def test_setup_agent_discovery_keeps_live_child_tools_and_session_activation(isolated_setup):
    assembly = await _assemble(
        isolated_setup, flags={"enable_mcp": True, "enable_sub_agent": True}, llm_mode="text",
    )
    agent = _agent(assembly, deferred=True)
    other = Agent(
        llm_client=assembly.llm, system_prompt="Second session.", tools=[], tool_interface_version=1,
        workspace_dir=str(isolated_setup.profile / "other"),
    )
    child = agent.tools["sub_agent"]
    assert "fixture_lookup" not in agent.tools
    assert "fixture_lookup" not in child._resolve_child_tools()
    assert "tool_search" not in child._resolve_child_tools()
    assert child._resolve_child_tools()["goal_read"] is agent.tools["goal_read"]

    result = await agent.tools["tool_search"].execute(queries=["fixture_lookup"], top_k=1)
    assert result.success
    assert child._resolve_child_tools()["fixture_lookup"] is isolated_setup.remote
    assert "fixture_lookup" not in other._inherited_tools()
    assert "sub_agent" not in child._resolve_child_tools()
    assert "tool_search" not in child._resolve_child_tools()
    # Exposure borrows the Agent's activation store, which survives preparation.
    activated = agent.activated_mcp_tools
    first = agent.mcp_tool_exposure.prepare_tools(list(agent.tools.values()))
    second = agent.mcp_tool_exposure.prepare_tools(list(agent.tools.values()))
    assert agent.activated_mcp_tools is activated
    assert first.tools[-1] is second.tools[-1] is isolated_setup.remote
    _assert_schema_contract(first.tools, isolated_setup.profile)


@pytest.mark.asyncio
@pytest.mark.parametrize("existing_output_child", [False, True], ids=["empty-cwd", "ordinary-output-child"])
async def test_workspace_root_is_shared_by_file_shell_and_image_tools(isolated_setup, existing_output_child):
    if existing_output_child:
        (isolated_setup.profile / "workspace" / "output").mkdir(parents=True)
    assembly = await _assemble(
        isolated_setup, flags={"enable_file_tools": True, "enable_bash": True},
        llm_mode="vision", image_endpoint=True,
    )
    agent = _agent(assembly)
    tools = agent.tools
    assert "append_file" not in agent.mcp_tool_exposure.prepare_tools(list(tools.values())).offered_names
    expected_root = assembly.workspace
    assert Path(tools["bash"].workspace_dir) == expected_root
    assert Path(tools["bash"].scope_root_dir) == assembly.workspace
    assert tools["generate_image"].output_dir == expected_root
    for name in _FILES | {"inspect_images"}:
        assert Path(tools[name].workspace_dir) == assembly.workspace
        assert Path(tools[name].relative_root_dir) == expected_root
    for relative_path in ("report.txt", "output/report.txt"):
        result = await tools["write_file"].execute(path=relative_path, content="report")
        assert result.success
        assert (expected_root / relative_path).read_text(encoding="utf-8") == "report"
        assert tools["generate_image"]._resolve_output_path(relative_path) == expected_root / relative_path


@pytest.mark.asyncio
async def test_image_endpoint_environment_enables_registered_tool(isolated_setup, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_IMAGE_GENERATION_ENDPOINT", "https://image.invalid/env")
    assembly = await _assemble(isolated_setup)
    tools = _agent(assembly).tools
    assert set(tools) == _c5_names(_ALWAYS_BASE | _ALWAYS_WORKSPACE | _GOALS) | {"generate_image", "tool_search"}
    assert tools["generate_image"].endpoint == "https://image.invalid/env"
