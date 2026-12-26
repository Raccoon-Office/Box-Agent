"""Direct and discoverable local tools read their original state owners."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from box_agent.agent import Agent
from box_agent.tools.bash_tool import BashTool
from box_agent.tools.jobs import BackgroundJobRegistry, JobKillTool, JobListTool, JobOutputTool
from box_agent.tools.engine.engine import DefaultToolEngine
from box_agent.tools.todo_tool import TodoStore, TodoReadTool, TodoWriteTool
from tests.test_local_tool_search import LocalTool


def visible(agent):
    return agent.mcp_tool_exposure.prepare_tools(list(agent.tools.values())).offered_names


@pytest.mark.parametrize("version,on_demand", [(1, True), (2, False), (2, True)])
def test_workspace_image_and_delegation_exposure(tmp_path, version, on_demand):
    from box_agent.config import AgentConfig, Config, ImageGenerationConfig, LLMConfig, ToolsConfig
    from box_agent.tools.setup import add_workspace_tools

    config = Config(
        agent=AgentConfig(workspace_dir=str(tmp_path)),
        llm=LLMConfig(api_key="test"),
        tools=ToolsConfig(on_demand_tool_exposure=on_demand),
        image_generation=ImageGenerationConfig(endpoint="https://example.invalid/images"),
    )
    tools = []
    add_workspace_tools(tools, config, tmp_path, llm=object(), output=lambda *_: None)
    agent = Agent(llm_client=object(), system_prompt="test", tools=tools, workspace_dir=str(tmp_path),
                  tool_interface_version=version)
    exposure = agent.mcp_tool_exposure
    prepared = DefaultToolEngine(tools=agent.tools, tool_exposure=exposure).prepare_tools()
    deferred = version == 2 and on_demand
    assert {"request_user_input", "request_user_decision"} <= prepared.targets.keys()
    for name in ("generate_image", "sub_agent"):
        assert name in agent.tools
        assert (name in prepared.targets) is not deferred
        assert (f"→ {name}" in agent.system_prompt) is deferred
    assert not exposure.pending_bootstrap_descriptions()


def test_background_delegation_delivers_current_controls_without_changing_prefix(tmp_path):
    from box_agent.tools.background_delegation import JOB_FIELDS, TurnJobs
    from box_agent.tools.model_tool_context import reset_model_tool_context, set_model_tool_context
    from box_agent.tools.plugin_progress import TurnActivity
    from box_agent.tools.sub_agent_tool import SubAgentTool

    child = SubAgentTool(llm=None, parent_tools={}, workspace_dir=str(tmp_path))
    agent = Agent(llm_client=object(), system_prompt="test", tools=[child],
                  workspace_dir=str(tmp_path), tool_interface_version=2)
    manager = agent.mcp_tool_exposure
    engine = DefaultToolEngine(tools=agent.tools, tool_exposure=manager)
    initial = engine.prepare_tools()
    assert "sub_agent" not in initial.targets
    assert not manager.pending_bootstrap_descriptions()
    activity = TurnActivity()
    activity.has_progress_channels = True
    activity.jobs = TurnJobs()
    token = set_model_tool_context(model="test", max_output_tokens=512, activity=activity)
    try:
        assert engine.prepare_tools().definitions == initial.definitions
        pending = manager.pending_bootstrap_descriptions()
        item, = map(json.loads, pending)
        assert item["name"] == "plugin_delegate"
        assert set(child.parameters["properties"]) == {"task", "run_in_background"}
        assert JOB_FIELDS.keys() <= item["input_schema"]["properties"].keys()
        manager.ack_bootstrap_descriptions(pending)
        assert not manager.pending_bootstrap_descriptions()
        enabled = engine.prepare_tools()
        assert enabled.route_refs[item["tool_ref"]] == "plugin_delegate"
        assert enabled.validate_routed_call("plugin_delegate") is None
        assert enabled.definitions == initial.definitions
    finally:
        reset_model_tool_context(token)
    expired = engine.prepare_tools()
    assert item["tool_ref"] not in expired.route_refs
    assert not manager.pending_bootstrap_descriptions()
    assert expired.definitions == initial.definitions


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred_mcp", [False, True])
async def test_agent_without_mcp_can_discover_local_tools_without_losing_child_capabilities(tmp_path, deferred_mcp):
    append = LocalTool("append_file", "Append text")
    read = LocalTool("read_file", "Read text")
    agent = Agent(llm_client=object(), system_prompt="test", tools=[read, append],
                  workspace_dir=str(tmp_path), deferred_mcp_loading_enabled=deferred_mcp,
                  tool_interface_version=1)
    assert visible(agent) == frozenset({"read_file", "tool_search"})
    assert agent._inherited_tools()[append.name] is append
    result = await agent.tools["tool_search"].invoke({"tool_names": ["append_file"]})
    assert result.success
    assert "append_file" in visible(agent)
    assert "goal_read" not in visible(agent)


@pytest.mark.asyncio
async def test_v1_todo_state_makes_both_tools_direct_and_preserves_store(tmp_path):
    todo = TodoStore()
    tools = [TodoReadTool(todo), TodoWriteTool(todo)]
    agent = Agent(llm_client=object(), system_prompt="test", tools=tools,
                  workspace_dir=str(tmp_path), tool_interface_version=1)
    assert visible(agent) == frozenset({"tool_search"})
    result = await agent.tools["todo_write"].invoke({"action": "create", "todos": [{"task": "Verify", "status": "pending"}]})
    assert result.success
    assert {"todo_read", "todo_write"} <= visible(agent)
    assert agent.tools["todo_read"]._store is todo
    assert todo.list()[0]["status"] == "pending"


@pytest.mark.parametrize("status", ["active", "paused", "blocked", "completed"])
def test_any_restored_goal_status_keeps_goal_management_direct(tmp_path, status):
    agent = Agent(llm_client=object(), system_prompt="test", tools=[], workspace_dir=str(tmp_path))
    assert "goal_read" not in visible(agent)
    agent.goal = SimpleNamespace(status=status)
    assert {"goal_read", "goal_write"} <= visible(agent)


def test_trusted_requirement_and_skill_hints_only_expose_allowed_real_tools(tmp_path):
    tools = [LocalTool("mcp_config"), LocalTool("append_file"), LocalTool("sandbox_status")]
    agent = Agent(llm_client=object(), system_prompt="test", tools=tools,
                  workspace_dir=str(tmp_path), tool_interface_version=1)
    assert visible(agent) == frozenset({"tool_search"})
    agent.local_tool_exposure.require_tools(["append_file", "sandbox_status", "not_allowed"])
    agent.activate_skill_instructions("browser-use", "Original loaded guidance")
    assert visible(agent) == frozenset({"tool_search", "mcp_config", "append_file", "sandbox_status"})
    assert "not_allowed" not in agent.tools


@pytest.mark.parametrize(("skill_name", "expected"), [
    ("obsidian", {"obsidian_create_note", "obsidian_update_note", "obsidian_daily_note"}),
    ("hyperframes-video", {"append_file"}),
    ("hyperframes-video-director", {"append_file"}),
    ("roadmap", set()),
    ("ppt-fast", {"append_file", "query_jsonl"}),
])
def test_skill_hints_expose_only_declared_tools(tmp_path, skill_name, expected):
    available = {
        "append_file", "obsidian_create_note", "obsidian_update_note", "obsidian_daily_note",
        "sandbox_status", "todo_read", "todo_write", "query_jsonl", "report_execution_result",
    }
    agent = Agent(llm_client=object(), system_prompt="test",
                  tools=[LocalTool(name) for name in sorted(available)], workspace_dir=str(tmp_path),
                  tool_interface_version=1)
    original_method = "Use append_file and sandbox_status if allowed."
    if skill_name == "ppt-fast":
        skill_path = Path(__file__).parents[1] / "box_agent/skills/document-skills/pptx/SKILL.md"
        original_method = skill_path.read_text(encoding="utf-8")
    agent.activate_skill_instructions(skill_name, original_method)
    assert visible(agent) == frozenset({"tool_search", "report_execution_result", *expected})


@pytest.mark.parametrize("version", [1, 2])
def test_background_shell_tools_are_offered_from_first_request_in_stable_order(tmp_path, version):
    registry = BackgroundJobRegistry(owner_id="mine")
    tools = [
        BashTool(workspace_dir=str(tmp_path), process_owner_id="mine", job_registry=registry),
        JobOutputTool(job_registry=registry, process_owner_id="mine"),
        JobListTool(job_registry=registry, process_owner_id="mine"),
        JobKillTool(job_registry=registry, process_owner_id="mine"),
    ]
    agent = Agent(llm_client=object(), system_prompt="test", tools=tools,
                  workspace_dir=str(tmp_path), tool_interface_version=version)
    engine = DefaultToolEngine(tools=agent.tools, tool_exposure=agent.mcp_tool_exposure)
    first = engine.prepare_tools()
    assert {"bash", "job_output", "job_list", "job_kill"} <= first.targets.keys()

    job = registry.register_job(kind="bash", label="command", owner_id="mine", job_id="shell-1")
    job.append_output(b"unread result\n")
    registry.settle("shell-1", status="completed", cause="producer", exit_code=0)
    assert engine.prepare_tools().definitions == first.definitions
    job.take_new_lines()
    registry._jobs.pop("shell-1", None)
    assert engine.prepare_tools().definitions == first.definitions


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", [None, "my-session"])
async def test_v2_background_controls_remain_native_across_process_lifecycle(tmp_path, owner):
    registry = BackgroundJobRegistry(owner_id=owner)
    bash = BashTool(workspace_dir=str(tmp_path), process_owner_id=owner, job_registry=registry)
    controls = ["job_output", "job_list", "job_kill"]
    agent = Agent(
        llm_client=object(),
        system_prompt="test",
        workspace_dir=str(tmp_path),
        tools=[
            bash,
            JobOutputTool(job_registry=registry, process_owner_id=owner),
            JobListTool(job_registry=registry, process_owner_id=owner),
            JobKillTool(job_registry=registry, process_owner_id=owner),
        ],
        tool_interface_version=2,
    )
    manager = agent.mcp_tool_exposure
    engine = DefaultToolEngine(tools=agent.tools, tool_exposure=manager)
    peer = BashTool(workspace_dir=str(tmp_path), process_owner_id="another-session", job_registry=registry)
    other = await peer.execute(command="echo peer", run_in_background=True)
    try:
        assert other.success
        assert (await bash.execute(command="echo foreground")).success
        first = engine.prepare_tools()
        assert set(controls) <= first.targets.keys()
        assert manager.pending_bootstrap_descriptions() == ()
        for name in ("job_output", "job_kill"):
            assert first.validate_call(name) is None
            missing = await first.targets[name].invoke({"job_id": "missing"})
            assert not missing.success and "Job not found" in missing.error
            if owner is not None:
                foreign = await first.targets[name].invoke({"job_id": other.bash_id})
                assert not foreign.success and "Job not found" in foreign.error

        started = await bash.execute(command="echo buffered", run_in_background=True)
        assert started.success
        try:
            assert engine.prepare_tools().definitions == first.definitions
            assert manager.pending_bootstrap_descriptions() == ()
            prepared = engine.prepare_tools()
            assert set(controls) <= prepared.targets.keys()
            assert prepared.routed_targets.keys().isdisjoint(controls)
            assert prepared.definitions == first.definitions
            for name in ("job_output", "job_kill"):
                assert (await prepared.targets[name].invoke({"job_id": started.bash_id})).success
        finally:
            await bash.cleanup_background_processes()
    finally:
        await peer.cleanup_background_processes()
    assert engine.prepare_tools().definitions == first.definitions


@pytest.mark.parametrize("heading", ["## Deferred MCP tools", "## Discoverable tools"])
def test_child_prompt_does_not_inherit_parent_discovery_instructions(heading):
    from box_agent.tools.sub_agent_tool import _child_safe_parent_prompt

    prompt = f"Parent constraints.\n\n{heading}\nUse `tool_search` to activate anything.\n\n## Safety\nKeep this boundary."
    child_prompt = _child_safe_parent_prompt(prompt)
    assert "Use `tool_search` to activate anything." not in child_prompt
    assert "Parent constraints." in child_prompt
    assert "Keep this boundary." in child_prompt
    assert "`tool_search` is not available here" in child_prompt


@pytest.mark.parametrize("version", [1, 2])
def test_discovered_interface_maps_workflow_apis_without_relaxing_user_constraints(tmp_path, version):
    user_policy = "Only read the account; wait for the user to approve any changes."
    agent = Agent(llm_client=object(), system_prompt=user_policy, tools=[],
                  workspace_dir=str(tmp_path), tool_interface_version=version)
    assert agent.system_prompt.startswith(user_policy)
    mapping = "Workflow documents and Skills may name tools or APIs from another environment"
    if version == 1:
        assert mapping not in agent.system_prompt
    else:
        assert mapping in agent.system_prompt
        assert "keep their business steps, constraints and approvals" in agent.system_prompt
        assert "Use an already delivered tool_ref" in agent.system_prompt
        assert "if no equivalent exists, identify the exact gap" in agent.system_prompt
