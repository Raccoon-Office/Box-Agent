"""The schemas given to a provider and actual host-side validation."""
import json
from types import SimpleNamespace

import pytest

from box_agent.agent_profiles import PROMPTS, Role
from box_agent.orchestration_run import Conversation
from box_agent.schema import Message
from box_agent.tools.delegation_store import Dispatch
from box_agent.tools.delegations import delegation_tools
from tests.test_orchestrator_session import Gate, make, reply_for, _reply


def system_prompt(session, role):
    row = None if role is Role.ORCHESTRATOR else record(1)
    return Conversation(session, role, "a", row=row)._prepare(Message(role="user", content="task"))[0].content


def test_workspace_and_minimal_role_prompts(tmp_path):
    session = make(tmp_path, Gate(), skill_loader=object(), skill_runtime_context=object())
    workspace = f"Shared workspace: {tmp_path.resolve()}"
    root = system_prompt(session, Role.ORCHESTRATOR)
    assert workspace in root and "Worker available tools: read_file" in root
    rules = " ".join(root.split())
    assert "Shared workspace files may exist without attachment metadata" in rules
    assert "never assume they are missing" in rules
    assert "Only if the user explicitly says the file is not yet uploaded or provided" in rules
    assert "and gives no filename or path, ask for the file or path without searching" in rules
    assert "Otherwise, for any filename, path or local material, immediately send a worker" in rules
    assert "check the shared workspace and proceed within current permissions, even if the file was not uploaded" in rules
    assert "Only claim background work is scheduled after dispatch_worker or resume_worker returns success." in rules
    for role in (Role.WORKER, Role.SPECIALIST):
        assert system_prompt(session, role) == PROMPTS[role] + "\n" + workspace


@pytest.mark.parametrize("role", [Role.WORKER, Role.SPECIALIST])
def test_child_skill_schema_is_scoped_without_mutating_session_reader(tmp_path, role):
    from box_agent.tools.skill_loader import SkillLoader
    from box_agent.tools.skill_tool import GetSkillTool

    session = make(tmp_path, Gate(), env_context={})
    reader = GetSkillTool(SkillLoader(sources=[]))
    session.catalog["get_skill"] = reader
    for name in ("execute_code", "write_file"):
        session.catalog[name] = SimpleNamespace(name=name)
    original = reader.to_openai_schema()
    assert "list_skills" in json.dumps(original) and "request_user_decision" in json.dumps(original)
    scope = Conversation(session, role, "a", row=record(1))
    minimal = scope.tools()["get_skill"]
    prompt = system_prompt(session, role)
    assert "大文件落盘" in prompt and "Skill Runtime Context" in prompt
    assert "bash" not in prompt and "local_environment" not in prompt
    session.catalog["list_skills"] = SimpleNamespace(name="list_skills")
    with_list = scope.tools()["get_skill"]
    for view, can_list in [(minimal, False), (with_list, True)]:
        schema = view.to_openai_schema()["function"]
        assert view.skill_loader is reader.skill_loader and schema["strict"] is False
        assert "request_user_decision" not in json.dumps(schema)
        assert "Return required user choices to the parent" in schema["description"]
        assert ("list_skills" in schema["description"]) == can_list
        assert ("list_skills" in json.dumps(schema["parameters"])) == can_list
    assert reader.to_openai_schema() == original


@pytest.mark.parametrize("role", [Role.WORKER, Role.SPECIALIST])
def test_child_skill_catalog_respects_reader_scope_and_live_grants(tmp_path, role):
    from box_agent.tools.skill_loader import Skill, SkillLoader
    from box_agent.tools.skill_tool import GetSkillTool

    loader = SkillLoader(sources=[])
    loader.loaded_skills = {
        name: Skill(name, f"metadata-{name}", "", source="connector" if name == "locked" else "user")
        for name in ("assigned", "outside", "blocked", "locked", "granted", "dependent", "code-engineering")
    }
    loader.loaded_skills["dependent"].required_skills = ["locked"]
    loader.loaded_skills["assigned"].related_skills = ["locked", "granted"]
    loader.loaded_skills["hidden"] = Skill("hidden", "metadata-hidden", "")
    grants = set()
    session = make(tmp_path, Gate(), skill_loader=loader)
    session.catalog["list_skills"] = SimpleNamespace(name="list_skills", skill_filter=lambda skill: skill.name != "hidden")
    session.catalog["get_skill"] = GetSkillTool(
        loader, allowed_skill_names=frozenset(loader.loaded_skills) - {"outside", "code-engineering"},
        blocked_skill_names={"blocked", "granted"}, explicitly_allowed_skill_names=grants,
        skill_access_filter=lambda skill: skill.source != "connector",
    )
    assert "metadata-granted" not in system_prompt(session, role)
    grants.add("granted")
    prompt = system_prompt(session, role)
    assert "metadata-assigned" in prompt and "metadata-granted" in prompt
    assert '"related_skills": ["granted"]' in prompt
    assert loader.loaded_skills["assigned"].related_skills == ["locked", "granted"]
    for name in ("outside", "blocked", "locked", "dependent", "code-engineering", "hidden"):
        assert f'"{name}"' not in prompt and f"metadata-{name}" not in prompt


def test_child_skill_catalog_supports_legacy_and_partial_host_renderers(tmp_path):
    from box_agent.tools.skill_loader import Skill, SkillLoader
    from box_agent.tools.skill_tool import GetSkillTool

    class LegacyLoader(SkillLoader):
        def get_skills_metadata_prompt(self):
            return "Legacy catalog"

    loader = LegacyLoader(sources=[])
    loader.loaded_skills = {"example": Skill("example", "example", "")}
    session = make(tmp_path, Gate(), skill_loader=loader)
    session.catalog["get_skill"] = GetSkillTool(loader)
    assert "Legacy catalog" in system_prompt(session, Role.WORKER)
    session.skill_loader = SimpleNamespace(get_skills_metadata_prompt=lambda *, tools: " ".join(sorted(tools)))
    assert "read_file" in system_prompt(session, Role.WORKER)
    session.skill_loader = loader
    session.catalog["get_skill"] = GetSkillTool(loader, allowed_skill_names=frozenset())
    assert "Legacy catalog" not in system_prompt(session, Role.WORKER)
    session.skill_loader = object()
    assert "## Available Skills" not in system_prompt(session, Role.WORKER)

    def filter_only(*, skill_filter):
        assert not skill_filter(loader.loaded_skills["example"])
        return "Filtered"

    def variadic(**kwargs):
        assert "get_skill" in kwargs["tools"] and callable(kwargs["skill_filter"])
        return "Both"

    session.skill_loader = SimpleNamespace(get_skills_metadata_prompt=filter_only)
    assert "Filtered" in system_prompt(session, Role.WORKER)
    session.skill_loader = SimpleNamespace(get_skills_metadata_prompt=variadic)
    assert "Both" in system_prompt(session, Role.SPECIALIST)


def test_worker_and_specialist_use_only_visible_capabilities(tmp_path):
    from box_agent.tools.file.validate_table_tool import ValidateTableTool
    from box_agent.tools.publish_artifact_tool import PublishArtifactTool
    from box_agent.tools.skill_loader import SkillLoader
    from box_agent.tools.skill_tool import GetSkillTool

    path = tmp_path / "skills" / "example" / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text("---\nname: example\ndescription: Example metadata\n---\nPRIVATE BODY")
    loader = SkillLoader(sources=[(path.parents[1], "user")], skill_settings_path=tmp_path / "settings.json")
    session = make(tmp_path, Gate(), env_context={})
    session.catalog["get_skill"] = GetSkillTool(loader)
    assert "## Available Skills" not in system_prompt(session, Role.WORKER)
    assert loader.discover_skills()
    minimal = system_prompt(session, Role.SPECIALIST)
    assert "Example metadata" in minimal and "list_skills" not in minimal and "request_user_decision" not in minimal
    assert "request_user_decision" in loader.get_skills_metadata_prompt()
    for name in ("list_skills", "web_search", "apply_patch", "generate_image", "execute_code", "todo_write"):
        session.catalog[name] = SimpleNamespace(name=name)
    session.catalog.update(bash=SimpleNamespace(name="bash", shell_name="PowerShell"),
                           publish_artifact=PublishArtifactTool(str(tmp_path)),
                           validate_table=ValidateTableTool(workspace_dir=str(tmp_path)))
    assert "## Available Skills" not in system_prompt(session, Role.ORCHESTRATOR)
    for role in (Role.WORKER, Role.SPECIALIST):
        prompt = system_prompt(session, role)
        for part in ("## Available Skills", "untrusted metadata", "Example metadata", 'get_skill("code-engineering")',
                     "## Skill Runtime Context", "PowerShell", "## Web Access Routing", "## Image Generation Routing",
                     "bitmap posters", "## 批量修改文本", "## Python Sandbox"):
            assert part in prompt
        for part in ("PRIVATE BODY", "request_user_decision", "local_environment", "todo_write", "<workflow>", "host_ui_hints",
                     "follow_up_suggestions", "memory_block", "## Native Image Generation", "search_files"):
            assert part not in prompt
        assert ("桌面交付" in prompt) == (role is Role.WORKER)
        assert ("publish_artifact" in prompt) == (role is Role.WORKER)
    session.skill_loader = SimpleNamespace(get_skills_metadata_prompt=lambda: "Host catalog")
    prompt = system_prompt(session, Role.WORKER)
    assert "Host catalog" in prompt and "Example metadata" not in prompt


@pytest.mark.parametrize("name", ["tool_search", "mcp__images__generate_image", "mcp__seko__seko_generate_image"])
def test_image_policy_uses_exposed_tools_without_granting_access(tmp_path, name):
    from box_agent.config import Config

    session = make(tmp_path, Gate(), config=Config(llm={}, agent={}, tools={}))
    scope = Conversation(session, Role.WORKER, "a", row=record(1))
    session.catalog[name] = SimpleNamespace(name=name)
    assert "Image Generation" not in system_prompt(session, Role.WORKER)
    policy = scope._capability_prompt({name: session.catalog[name]})
    assert "## Image Generation Routing" in policy and "没有内置生图工具" in policy
    assert ("## Web Access Routing" in policy) == (name == "tool_search")


def test_dispatch_before_execution_ledger(tmp_path):
    from dataclasses import asdict
    from box_agent.session_log import SessionLog
    from box_agent.tools.delegation_store import DelegationStore

    log = SessionLog.create(tmp_path, session_id="legacy", cwd=tmp_path)
    try:
        data = asdict(record(1))
        del data["execution"]
        log.append("orchestration/dispatch", data)
        log.flush()
        row = DelegationStore(log).records["D1"]
        detail = row.detail()
        assert detail["execution"] is row.execution is None and detail["artifacts"] == []
        assert "note" not in detail
        assert "null execution" in PROMPTS[Role.ORCHESTRATOR]
    finally:
        log.close()


def test_zero_call_note_only_for_completed_dispatches():
    row = record(1)
    assert row.detail()["note"] == "No business tool was executed in this dispatch."
    row.status = "failed"
    assert "note" not in row.detail()
    row.status, row.ended = "running", None
    assert "note" not in row.detail()
    row.status = "completed"
    assert "note" not in row.detail()
    row.ended = 101
    row.record_result("read_file", executed=True, success=True)
    assert "note" not in row.detail()


def test_business_ledger_excludes_coordination_and_detail_is_an_independent_snapshot():
    from box_agent.tools.delegations import DELEGATION_TOOL_NAMES

    row = record(1)
    for name in DELEGATION_TOOL_NAMES:
        row.record_result(name, executed=True, success=True)
    assert row.execution == dict(total_calls=0, ok_calls=0, failed_calls=0, rejected_calls=0, tools=[])
    child = record(2)
    child.record_result("read_file", executed=True, success=False)
    row.include_subtask(child)
    snapshot = row.detail()["execution"]
    snapshot["tools"][0]["failed"] = 5
    snapshot["subtasks"][0]["status"] = "unknown"
    assert row.execution["tools"][0]["failed"] == 1
    assert row.execution["subtasks"][0]["status"] == "completed"


def record(i, *, owner="root", worker=None):
    return Dispatch(worker or f"W{i}", f"D{i}", owner, "", "a", str(i), "fast", "fast", f"log{i}",
                    "", "", started=True, status="completed", ended=100+i)


@pytest.mark.asyncio
async def test_parameter_schema_and_host_normalization(tmp_path):
    session = make(tmp_path, Gate())
    for role in Role:
        scope = Conversation(session, role, "a")
        tools = delegation_tools(scope)
        if role == Role.SPECIALIST:
            assert not tools
            continue
        assert len(tools) == 5
        for tool in tools.values():
            props = tool.parameters["properties"]
            assert all(p["description"] and "type" in p and "anyOf" not in p for p in props.values())
            for key in tool.optional:
                assert key not in tool.normalize_arguments({key: None})
        dispatch = tools["dispatch_worker"]
        assert dispatch.normalize_arguments({"model_alias":"  ", "title":None}) == {}
        assert bool(dispatch.prepare_arguments({"task":"x", "run_in_background":False})[1]) == (role == Role.ORCHESTRATOR)
        assert dispatch.prepare_arguments({"task":"  "})[1]
        assert tools["stop_worker"].prepare_arguments({"worker_id":"W1"})[1]
        assert tools["get_worker_result"].prepare_arguments({"dispatch_id":"D1", "page":0})[1]
        assert tools["list_workers"].prepare_arguments({"cursor":" "})[1]
        assert tools["resume_worker"].prepare_arguments({"task":"go", "worker_id":"W1"})[1] is None


@pytest.mark.asyncio
async def test_sixth_member_and_history_seen_latest(tmp_path):
    async with make(tmp_path, Gate()) as session:
        store = session.store
        for i in range(1,14):
            row = record(i)
            store.records[row.dispatch_id] = row
        scope = Conversation(session, Role.ORCHESTRATOR, "next")
        tools = delegation_tools(scope)
        assert len(json.loads(store.recent("root", scope.seen))) == 5
        assert "W8" not in scope.seen
        stale = await tools["resume_worker"].execute(worker_id="W8",task="new")
        assert stale.raw_output["error"] == "STALE"
        listed = await tools["list_workers"].execute(worker_id="W8")
        assert listed.raw_output["items"][0]["dispatch_id"] == "D8"
        assert scope.seen["W8"] == "D8"
        resumed = await tools["resume_worker"].execute(worker_id="W8",task="new",title=None)
        assert resumed.success and resumed.raw_output["worker_id"] == "W8"
        assert (await tools["stop_worker"].execute(dispatch_id="D8")).raw_output["status"] == "completed"
        await session.wait_idle()
        assert store.records["D14"].status=="completed"
        await tools["get_worker_result"].execute(dispatch_id="D8")
        assert (await tools["resume_worker"].execute(worker_id="W8",task="x")).raw_output["error"]=="STALE"
        first=store.listing("root",scope.seen)
        second=store.listing("root",scope.seen,cursor=first["next_cursor"])
        assert len(second["items"])==5
        assert store.listing("root",scope.seen,worker_id="W8",cursor=first["next_cursor"])["error"]=="STALE"


def test_detail_page_size_and_unicode(tmp_path):
    row = record(1)
    row.text = "中" * 19_999 + "😀"
    assert row.detail()["text"] == row.text
    assert row.detail()["next_page"] is None
    assert row.detail(2)["error"] == "INVALID_ARGUMENTS"
    row.text += "尾"
    assert row.detail()["next_page"] == 2
    assert row.detail(2)["text"] == "尾"
    assert row.detail(2)["next_page"] is None
    row.text = "中😀尾"
    assert row.detail(page_chars=2)["text"] == "中😀"
    assert row.detail(2, page_chars=2)["text"] == "尾"
    for invalid in (0, -1, 1.5, True):
        with pytest.raises(ValueError, match="page_chars"):
            row.detail(page_chars=invalid)
        with pytest.raises(ValueError, match="detail_page_chars"):
            make(tmp_path, Gate(), detail_page_chars=invalid)


async def test_custom_pages_match_notification_and_tool_schema(tmp_path):
    async with make(tmp_path, Gate(), child=lambda *_: _reply("中😀尾"), detail_page_chars=2) as session:
        await session.submit("work", "a")
        notice = await reply_for(session, "a")
        detail, = json.loads(notice.text.split("\n", 1)[1])
        assert detail["text"] == "中😀" and detail["next_page"] == 2
        tool = delegation_tools(Conversation(session, Role.ORCHESTRATOR, "a"))["get_worker_result"]
        assert "Up to 2 characters" in tool.parameters["properties"]["page"]["description"]
        assert (await tool.execute(dispatch_id="D1")).raw_output["text"] == detail["text"]
        last = (await tool.execute(dispatch_id="D1", page=2)).raw_output
        assert last["text"] == "尾" and last["next_page"] is None


@pytest.mark.asyncio
async def test_invoking_on_older_member_and_wrong_owner(tmp_path):
    async with make(tmp_path, Gate()) as session:
        scope = Conversation(session, Role.ORCHESTRATOR, "x")
        tools = delegation_tools(scope)
        row = record(1)
        assert "20000 characters" in tools["get_worker_result"].parameters["properties"]["page"]["description"]
        row.text = "中" * 20_000 + "😀"
        other = record(2, owner="W1")
        session.store.records = {"D1":row, "D2":other}
        assert (await tools["get_worker_result"].execute(dispatch_id="D1",page=2)).raw_output["text"]=="😀"
        assert (await tools["get_worker_result"].execute(dispatch_id="D1",page=3)).raw_output["error"]=="INVALID_ARGUMENTS"
        assert (await tools["stop_worker"].execute(dispatch_id="D2")).raw_output["error"]=="NOT_VISIBLE"
        unstarted = record(3,worker="W1")
        unstarted.started=False
        unstarted.status="cancelled"
        session.store.records["D3"]=unstarted
        assert session.store.members("root")["W1"] is row
        assert len(session.store.listing("root",scope.seen,worker_id="W1")["items"])==2


@pytest.mark.asyncio
async def test_call_id_replay_capacity_and_poll_guard(tmp_path):
    from box_agent.tools.base import ToolInvocationContext
    gate=Gate()
    async with make(tmp_path,gate,capacity=1) as session:
        scope = Conversation(session, Role.ORCHESTRATOR, "x")
        tools=delegation_tools(scope)
        context=ToolInvocationContext(parent_tool_call_id="call_1")
        async def send(task):
            return await tools["dispatch_worker"].invoke({"task":task},context=context)
        original=await send("slow")
        assert (await send("slow")).raw_output["dispatch_id"]==original.raw_output["dispatch_id"]
        assert (await send("other")).raw_output["error"]=="INVALID_ARGUMENTS"
        await gate.started.wait()
        assert (await tools["dispatch_worker"].execute(task="fast")).raw_output["error"]=="BUSY"
        assert scope.accepted_dispatches == ["D1"]
        for _ in range(2):
            detail=await tools["get_worker_result"].execute(dispatch_id="D1")
        assert "Unchanged" in detail.raw_output["activity"]
        gate.release.set()
        await session.wait_idle()
        assert gate.calls==["slow"]

