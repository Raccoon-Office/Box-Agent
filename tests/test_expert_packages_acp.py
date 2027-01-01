"""Downloaded/full expert profiles share the existing ACP lifecycle."""
import asyncio
import copy
import hashlib
import io
import json
import socket
import zipfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from acp import RequestError
from acp.schema import SessionNotification

import box_agent.acp as acp_module
import box_agent.expert_packages as packages
from box_agent.acp import BoxACPAgent
from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.schema import StreamEvent
from box_agent.session_log import SessionLog
from box_agent.tools.file_tools import ReadTool
from box_agent.tools.skill_loader import SKILL_SLOT_SENTINEL
from box_agent.tools.skill_tool import create_skill_tools
from tests.acp_helpers import acp_params
from tests.expert_package_helpers import archive_bytes, reference


class Connection:
    async def session_update(self, session_id, update, **meta):
        SessionNotification(session_id=session_id, update=update, field_meta=meta or None)


class DoneLLM:
    async def generate_stream(self, *args, **kwargs):
        yield StreamEvent(type="text", delta="done")
        yield StreamEvent(type="finish", finish_reason="stop")


@pytest.fixture
async def host(tmp_path, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path / "profile"))
    bodies = {"expert": archive_bytes(), "team": archive_bytes("team")}

    def serve(request):
        return httpx.Response(200, content=bodies["team" if "/team.zip" in str(request.url) else "expert"])

    transport = httpx.MockTransport(serve)
    prepare = packages.prepare_expert_meta

    async def prepare_meta(meta):
        return await prepare(meta, transport=transport)

    monkeypatch.setattr(acp_module, "prepare_expert_meta", prepare_meta)
    tools, loader = create_skill_tools(sources=[])
    agent = BoxACPAgent(Connection(), Config(
        llm=LLMConfig(api_key="test"),
        agent=AgentConfig(workspace_dir="workspace", max_steps=1,
                          enable_memory=False, enable_memory_extraction=False, goal_autopilot_enabled=False),
        tools=ToolsConfig(enable_file_tools=False, enable_bash=False, enable_sub_agent=False, enable_mcp=False),
    ), DoneLLM(), tools, f"system\n{SKILL_SLOT_SENTINEL}", skill_loader=loader)
    try:
        yield agent
    finally:
        await agent.aclose()


def binding_id(method, identity):
    return {} if method == "new_session" else {"session_id": identity}


def new_params(tmp_path, kind="expert", **meta):
    key = "expert" if kind == "expert" else "expertTeam"
    selected = reference(archive_bytes(kind), f"client-{kind}-id")
    if kind == "team":
        selected["packageDownload"]["downloadUrl"] = selected["packageDownload"]["downloadUrl"].replace("package.zip", "team.zip")
    return acp_params(SimpleNamespace(cwd=str(tmp_path / "workspace"), field_meta={key: selected, **meta}))


@pytest.mark.asyncio
async def test_initialize_advertises_download_support_instead_of_runtime_catalog(host):
    response = await host.initialize(protocol_version=1)
    assert response.field_meta["expertPackageDownload"] == 1
    assert "builtin_experts" not in response.field_meta


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["expert", "team"])
async def test_download_assembles_identity_rules_and_reads_skill_reference(host, tmp_path, kind):
    params = new_params(tmp_path, kind)
    original = copy.deepcopy(params)
    response = await host.new_session(**params)
    state = host._sessions[response.sessionId]
    key = "expert" if kind == "expert" else "expertTeam"
    assert response.field_meta["expertContext"][key]["id"] == f"client-{kind}-id"
    assert f"Follow {kind} expert rules." in state.agent.system_prompt
    result = await state.agent.tools["get_skill"].execute(f"method-{kind}")
    assert result.success and f"{kind} method body" in result.content
    skill = state.skill_loader.get_skill(f"method-{kind}")
    reference_path = skill.skill_path.parent / "references/style.txt"
    read = ReadTool(str(tmp_path / "workspace"), permission_engine=state.permission_engine)
    read_result = await read.execute(str(reference_path))
    assert read_result.success and "ORIGINAL_REFERENCE_OK" in read_result.content
    assert not reference_path.is_relative_to(tmp_path / "workspace")
    assert params == original
    assert "PRIVATE_TICKET" not in json.dumps(response.model_dump(mode="json"))
    if kind == "team":
        assert [member.id for member in state.expert_context.team.members] == ["member"]


@pytest.mark.asyncio
async def test_two_chats_share_package_but_not_workspace_or_expert_context(host, tmp_path):
    first = await host.new_session(**new_params(tmp_path, session_id="chat-one"))
    params = new_params(tmp_path, session_id="chat-two")
    params["cwd"] = str(tmp_path / "another-workspace")
    second = await host.new_session(**params)
    one, two = host._sessions[first.sessionId], host._sessions[second.sessionId]
    assert one is not two and one.agent.workspace_dir != two.agent.workspace_dir
    assert one.expert_context.skill_directories == two.expert_context.skill_directories


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["expert", "team"])
@pytest.mark.parametrize("required,include_lock,installation_state", [
    (False, False, "missing"), (False, True, "missing"), (False, True, "matching_id"),
    (True, True, "missing"), (True, True, "matching_id"),
    (False, True, "mismatched_id"), (False, True, "unmarked"),
    (True, True, "mismatched_id"),
])
async def test_market_binding_requirement_survives_download_and_restore(
    host, tmp_path, monkeypatch, kind, required, include_lock, installation_state,
):
    with zipfile.ZipFile(io.BytesIO(archive_bytes(kind))) as archive:
        files = {name: archive.read(name) for name in archive.namelist()}
    manifest = json.loads(files[".box-agent-plugin/plugin.json"])
    manifest["skills"].append({"key": "market", "source": "HUB", "skillId": "market-id"})
    for agent in manifest["agents"]:
        agent["skillBindings"].append({"key": "market", "required": required})
    files[".box-agent-plugin/plugin.json"] = json.dumps(manifest).encode()
    if include_lock:
        files["dependencies.lock.json"] = json.dumps({"skills": [
            {"key": "market", "skillId": "market-id", "slug": "market-method"},
        ]}).encode()
    files["files.json"] = json.dumps([
        {"path": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        for name, data in files.items() if name != "files.json"
    ]).encode()
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    body = stream.getvalue()
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=body))

    async def prepare(meta):
        return await packages.prepare_expert_meta(meta, transport=transport)

    monkeypatch.setattr(acp_module, "prepare_expert_meta", prepare)
    if installation_state != "missing":
        root = tmp_path / "installed"
        directory = root / "market-method"
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text("---\nname: market-method\ndescription: Market method\n---\nMARKET_OK")
        if installation_state != "unmarked":
            (directory / ".skill-installation.json").write_text(json.dumps({
                "source": "hub", "skillId": "market-id" if installation_state == "matching_id" else "other-id",
            }))
        host._base_tools[:], host._skill_loader = create_skill_tools(sources=[(root, "user")])
    key = "expert" if kind == "expert" else "expertTeam"
    params = {"cwd": str(tmp_path / "workspace"), key: reference(body)}
    response = await host.new_session(**params)
    for restore in (None, host.load_session, host.resume_session):
        if restore is not None:
            await restore(session_id=response.sessionId, **params)
        state = host._sessions[response.sessionId]
        profiles = ([state.expert_context.expert] if kind == "expert" else
                    [state.expert_context.team.leader, *state.expert_context.team.members])
        for profile in profiles:
            assert ("market-method" in profile.default_skills) is required
            assert ("market-method" in profile.optional_skills) is (include_lock and not required)
        read = await state.agent.tools["get_skill"].execute("market-method")
        assert read.success is (installation_state != "missing")
        if read.success:
            assert "MARKET_OK" in read.content
            listing = await state.agent.tools["list_skills"].execute(query="market-method")
            assert listing.raw_output["skills"][0]["available"] is True
        else:
            assert read.raw_output["code"] == "SKILL_NOT_FOUND"


def _installed_market_method(host, tmp_path, *, identity="other-id", required_by=None):
    root = tmp_path / "user-skills"
    directory = root / "installed-package-42"
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(
        "---\nname: market-method\ndescription: Market method\n---\nMARKET_BODY\n",
        encoding="utf-8",
    )
    marker = directory / ".skill-installation.json"
    marker.write_text(json.dumps({"source": "hub", "skillId": identity}))
    if required_by:
        other = root / required_by
        other.mkdir()
        (other / "SKILL.md").write_text(
            f"---\nname: {required_by}\ndescription: Root method\n"
            "required_skills: [market-method]\n---\nRead the market method.\n",
            encoding="utf-8",
        )
    host._base_tools[:], host._skill_loader = create_skill_tools(sources=[(root, "user")])
    return marker


def _optional_market_expert(*, default_skills=()):
    return {"expert": {"id": "local-expert", "name": "Local expert",
                       "defaultSkills": list(default_skills), "optionalSkills": ["market-method"],
                       "skillBindings": [{"slug": "market-method", "source": "MARKET", "skillId": "market-id"}]}}


def _mixed_market_team(*, required_role="leader", optional_identity="other-id", dependent_skill=None):
    required = _optional_market_expert(default_skills=["market-method"])["expert"]
    required.update(id="required-expert", name="Required expert", optionalSkills=[])
    optional = _optional_market_expert()["expert"]
    optional.update(id="optional-expert", name="Optional expert")
    if dependent_skill is not None:
        optional["defaultSkills"] = [dependent_skill]
    optional["skillBindings"][0]["skillId"] = optional_identity
    leader, member = (required, optional) if required_role == "leader" else (optional, required)
    return {"expertTeam": {"id": "mixed-market-team", "name": "Mixed market team",
                            "leader": leader, "members": [member]}}


@pytest.mark.asyncio
@pytest.mark.parametrize("required_role", ["leader", "member"])
@pytest.mark.parametrize("optional_identity", ["market-id", "other-id", None, []])
async def test_market_hints_never_rewrite_team_selection_or_restrict_reads(
    host, tmp_path, required_role, optional_identity,
):
    _installed_market_method(host, tmp_path, identity="market-id")
    meta = _mixed_market_team(required_role=required_role, optional_identity=optional_identity)
    original = copy.deepcopy(meta)
    cwd = str(tmp_path / "workspace")
    response = await host.new_session(cwd=cwd, **meta)
    session_id = response.sessionId
    for restore in (None, host.load_session, host.resume_session):
        if restore is not None:
            response = await restore(session_id=session_id, cwd=cwd, **meta)
        state = host._sessions[session_id]
        profiles = [state.expert_context.team.leader, *state.expert_context.team.members]
        required = next(profile for profile in profiles if profile.id == "required-expert")
        optional = next(profile for profile in profiles if profile.id == "optional-expert")
        assert required.default_skills == ["market-method"]
        assert optional.optional_skills == ["market-method"]
        assert "unavailableOptionalSkills" not in response.field_meta["expertContext"]
        read = await _read_session_skill(state, "market-method")
        assert read.success and "MARKET_BODY" in read.content
        listing = await state.agent.tools["list_skills"].execute(query="market-method")
        assert listing.raw_output["skills"][0]["available"] is True
    assert meta == original


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", ["ordinary", "expert", "leader", "member"])
@pytest.mark.parametrize("indirect", [False, True])
async def test_market_hints_use_the_ordinary_catalog_for_parent_and_child(
    host, tmp_path, selection, indirect,
):
    marker = _installed_market_method(host, tmp_path, required_by="root-method")
    if indirect:
        wrapper = marker.parent.parent / "wrapper"
        wrapper.mkdir()
        (wrapper / "SKILL.md").write_text(
            "---\nname: wrapper\ndescription: Wrapper\nrequired_skills: [root-method]\n---\nWRAPPER_BODY",
        )
    name = "wrapper" if indirect else "root-method"
    if selection == "ordinary":
        meta = {}
    elif selection == "expert":
        meta = _optional_market_expert(default_skills=[name])
    else:
        meta = _mixed_market_team(required_role=selection, dependent_skill=name)
    cwd = str(tmp_path / "workspace")
    response = await host.new_session(cwd=cwd, **meta)
    for restore in (None, host.load_session, host.resume_session):
        if restore:
            await restore(session_id=response.sessionId, cwd=cwd, **meta)
        state = host._sessions[response.sessionId]
        for reader in (state.agent.tools["get_skill"], _child_skill_reader(state)):
            assert (await reader.execute(name)).success
            read = await reader.execute("market-method")
            assert read.success and "MARKET_BODY" in read.content
        if not restore:
            marker.unlink()
        else:
            marker.write_text(json.dumps({"source": "hub", "skillId": "new-id"}))


def _child_skill_reader(state):
    from box_agent.tools.sub_agent_tool import SubAgentTool

    child = SubAgentTool(llm=None, parent_tools=state.agent.tools)
    return child._resolve_child_tools()["get_skill"]


@pytest.mark.asyncio
@pytest.mark.parametrize("both_required", [False, True])
async def test_team_dependencies_still_follow_real_file_changes(host, tmp_path, both_required):
    marker = _installed_market_method(host, tmp_path, required_by="member-root")
    meta = _mixed_market_team(dependent_skill="member-root")
    if both_required:
        member = meta["expertTeam"]["members"][0]
        member["defaultSkills"].extend(member.pop("optionalSkills"))
    response = await host.new_session(cwd=str(tmp_path / "workspace"), **meta)
    state = host._sessions[response.sessionId]
    path = marker.parent / "SKILL.md"
    original = path.read_text()
    readers = [state.agent.tools["get_skill"], _child_skill_reader(state)]
    for reader in readers:
        assert (await reader.execute("member-root")).success
    path.unlink()
    await state.skill_loader.areload()
    for reader in readers:
        failed = await reader.execute("member-root")
        assert not failed.success and "market-method" in failed.error
    path.write_text(original.replace("MARKET_BODY", "UPDATED_BODY"))
    for reader in readers:
        assert (await reader.execute("member-root")).success
        assert "UPDATED_BODY" in (await reader.execute("market-method")).content


@pytest.mark.asyncio
async def test_shared_root_ignores_owners_conflicts_outside_its_dependencies(host, tmp_path):
    _installed_market_method(host, tmp_path, identity="market-id")
    root = tmp_path / "user-skills"
    for name, body, dependencies in (
        ("shared-root", "SHARED_ROOT_BODY", "required_skills: [common-method]\n"),
        ("common-method", "COMMON_DEPENDENCY_BODY", ""),
    ):
        directory = root / name
        directory.mkdir()
        (directory / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: Shared method\n{dependencies}---\n{body}\n",
        )
    (root / "common-method/.skill-installation.json").write_text(
        json.dumps({"source": "hub", "skillId": "common-id"}),
    )
    meta = _mixed_market_team()  # A/B conflict on market-method, which shared-root does not use.
    for profile in (meta["expertTeam"]["leader"], meta["expertTeam"]["members"][0]):
        profile["optionalSkills"].extend(["shared-root", "common-method"])
        profile["skillBindings"].append({
            "slug": "common-method", "source": "MARKET", "skillId": "common-id",
        })
    response = await host.new_session(cwd=str(tmp_path / "workspace"), **meta)
    state = host._sessions[response.sessionId]
    read = await _read_session_skill(state, "shared-root")
    reader = _child_skill_reader(state)
    result = await reader.execute("shared-root")
    assert read.success and "SHARED_ROOT_BODY" in read.content
    assert result.success
    model_input = result.content + (await reader.execute("common-method")).content
    assert "SHARED_ROOT_BODY" in model_input and "COMMON_DEPENDENCY_BODY" in model_input
    assert "MARKET_BODY" not in model_input
    assert (await _read_session_skill(state, "market-method")).success


@pytest.mark.asyncio
async def test_prompt_keeps_existing_selection_and_does_not_prepare_again(host, tmp_path, monkeypatch):
    response = await host.new_session(**new_params(tmp_path))
    state = host._sessions[response.sessionId]

    async def unexpected(_):
        raise AssertionError("Prompt must not prepare expert resources")

    monkeypatch.setattr(acp_module, "prepare_expert_meta", unexpected)
    result = await host.prompt(**acp_params(SimpleNamespace(
        sessionId=response.sessionId, prompt=[{"type": "text", "text": "short task"}],
        field_meta={"expertTeam": {"id": "another-id"}},
    )))
    assert result.stopReason == "end_turn"
    assert host._sessions[response.sessionId] is state
    assert state.expert_context.expert.id == "client-expert-id"


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["expert", "expertTeam"])
async def test_complete_host_profiles_keep_original_rules_without_download(host, tmp_path, key):
    profile = {"id": "custom", "name": "Custom", "instructions": ["Host rules"], "workflow": ["Host workflow"]}
    response = await host.new_session(**acp_params(SimpleNamespace(cwd=str(tmp_path / "workspace"), field_meta={key: profile})))
    state = host._sessions[response.sessionId]
    context = state.expert_context
    assert (context.expert or context.team).id == "custom"
    assert not (tmp_path / "profile/experts/packages").exists()


@pytest.mark.asyncio
async def test_missing_user_selected_skill_only_fails_the_read(host, tmp_path):
    first = await host.new_session(**new_params(tmp_path, session_id="stable-chat"))
    meta = {"session_id": "stable-chat", "expert": {"id": "custom", "name": "Custom",
            "instructions": ["User rules"], "defaultSkills": ["only-on-local-machine"],
            "requiredSkills": ["only-on-local-machine"], "optionalSkills": ["only-on-local-machine"]}}
    response = await host.new_session(**acp_params(SimpleNamespace(cwd=str(tmp_path / "workspace"), field_meta=meta)))
    read = await _read_session_skill(host._sessions[response.sessionId], "only-on-local-machine")
    assert not read.success and "only-on-local-machine" in read.error
    for session_id in (first.sessionId, response.sessionId):
        result = await host.prompt(session_id=session_id, prompt=[{"type": "text", "text": "continue"}])
        assert result.stopReason == "end_turn"


@pytest.mark.asyncio
async def test_invalid_package_hash_keeps_previous_session(host, tmp_path):
    first = await host.new_session(**new_params(tmp_path, session_id="stable-chat"))
    original = host._sessions[first.sessionId]
    params = new_params(tmp_path, session_id="stable-chat")
    params["expert"]["packageDownload"]["digest"] = "0" * 64
    with pytest.raises(RequestError):
        await host.new_session(**params)
    assert host._sessions[first.sessionId] is original


@pytest.mark.asyncio
async def test_busy_chat_does_not_start_download(host, tmp_path, monkeypatch):
    first = await host.new_session(**new_params(tmp_path, session_id="busy-chat"))
    state = host._sessions[first.sessionId]
    state._prompt_in_progress = True

    async def unexpected(_):
        raise AssertionError("Busy chat must fail before resource preparation")

    monkeypatch.setattr(acp_module, "prepare_expert_meta", unexpected)
    try:
        with pytest.raises(RequestError) as error:
            await host.resume_session(session_id=first.sessionId, **new_params(tmp_path))
        assert error.value.data["code"] == "SESSION_BUSY"
    finally:
        state._prompt_in_progress = False


@pytest.mark.asyncio
async def test_resume_and_load_reassemble_full_selection_through_the_same_preparation(host, tmp_path):
    first = await host.new_session(**new_params(tmp_path, session_id="resume-chat"))
    original = host._sessions[first.sessionId]
    params = new_params(tmp_path)
    resumed = await host.resume_session(cwd=params["cwd"], session_id=first.sessionId, expert=params["expert"])
    current = host._sessions[first.sessionId]
    assert current is not original
    assert resumed.field_meta["expertContext"]["expert"]["id"] == "client-expert-id"
    loaded = await host.load_session(cwd=params["cwd"], session_id=first.sessionId)
    assert "expertContext" not in loaded.field_meta
    assert host._sessions[first.sessionId].expert_context is None


@pytest.mark.asyncio
async def test_unsupported_id_only_input_is_not_silently_treated_as_ordinary_chat(host, tmp_path):
    with pytest.raises(RequestError) as error:
        await host.new_session(**acp_params(SimpleNamespace(cwd=str(tmp_path / "workspace"), field_meta={"expert": {"id": "old-id"}})))
    assert error.value.data["code"] == "EXPERT_PACKAGE_REFERENCE_REQUIRED"
    assert not host._sessions


def _connector_expert_profile(kind, skill_name="pkulaw"):
    member = {"id": "legal-reviewer", "name": "Legal reviewer",
              "instructions": ["Use the selected legal method."],
              "defaultSkills": [skill_name], "requiredSkills": [skill_name]}
    if kind == "expert":
        return {"expert": member}
    return {"expertTeam": {"id": "legal-team", "name": "Legal team",
                            "leader": member, "members": [],
                            "workflow": ["Review the supplied case."]}}


def _add_connector_skills(host, tmp_path, *, require_connector=False):
    connector_root = tmp_path / "connectors/skills"
    directory = connector_root / "connector-pkulaw"
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(
        "---\nname: pkulaw\ndescription: Legal connector method\n---\n"
        "Read the current legal sources before answering.\n", encoding="utf-8",
    )
    sources = [(connector_root, "connector")]
    if require_connector:
        user_root = tmp_path / "user-skills"
        directory = user_root / "legal-review"
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(
            "---\nname: legal-review\ndescription: Review with legal sources\n"
            "required_skills: [pkulaw]\n---\nUse current legal sources.\n", encoding="utf-8",
        )
        sources.insert(0, (user_root, "user"))
    tools, loader = create_skill_tools(sources=sources)
    host._base_tools[:] = tools
    host._skill_loader = loader
    assert loader.get_skill("pkulaw").source == "connector"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["expert", "team"])
async def test_ungranted_connector_dependency_fails_only_the_read(host, tmp_path, kind):
    _add_connector_skills(host, tmp_path)
    first = await host.new_session(**new_params(tmp_path, session_id="legal-chat"))
    original = host._sessions[first.sessionId]

    session = await host.new_session(cwd=str(tmp_path / "workspace"), **_connector_expert_profile(kind))
    denied = await _read_session_skill(host._sessions[session.sessionId], "pkulaw")
    assert not denied.success and "pkulaw" in denied.error
    assert host._sessions[first.sessionId] is original
    result = await original.agent.tools["get_skill"].execute("method-expert")
    assert result.success


def _ready_cli_connector_meta():
    return {"hostCapabilities": {"connectorDiscovery": 1}, "selectedConnectorIds": ["pkulaw"],
            "connectorDiscovery": {
                "schemaVersion": 1, "catalogRevision": "legal-catalog", "stateRevision": 1,
                "available": True, "entries": [
                    {"id": "pkulaw", "name": "Legal connector", "description": "Retrieve current legal sources.",
                     "kind": "cli", "authMode": "oauth", "skills": ["pkulaw"],
                     "configured": True, "enabled": True, "status": "connected", "executionReady": True},
                ],
            }}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["expert", "team"])
async def test_selected_ready_cli_connector_dependency_stays_readable_after_restore(host, tmp_path, kind):
    _add_connector_skills(host, tmp_path)
    meta = {**_ready_cli_connector_meta(), **_connector_expert_profile(kind)}
    response = await host.new_session(cwd=str(tmp_path / "workspace"), **meta)
    for restore in (None, host.resume_session, host.load_session):
        if restore is not None:
            await restore(cwd=str(tmp_path / "workspace"), session_id=response.sessionId, **meta)
        state = host._sessions[response.sessionId]
        result = await state.agent.tools["get_skill"].execute("pkulaw")
        assert result.success
        assert "Read the current legal sources" in result.content


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["expert", "team"])
async def test_transitive_ungranted_connector_dependency_blocks_only_skill(host, tmp_path, kind):
    _add_connector_skills(host, tmp_path, require_connector=True)
    assert host._skill_loader.get_skill("legal-review").required_skills == ["pkulaw"]

    session = await host.new_session(cwd=str(tmp_path / "workspace"),
                                     **_connector_expert_profile(kind, "legal-review"))
    denied = await _read_session_skill(host._sessions[session.sessionId], "legal-review")
    assert not denied.success and "pkulaw" in denied.error


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["resume_session", "load_session"])
async def test_legacy_session_cannot_enable_cli_connector_by_changing_rebind_metadata(host, tmp_path, method):
    _add_connector_skills(host, tmp_path)
    first = await host.new_session(cwd=str(tmp_path / "workspace"))
    requested = {**_ready_cli_connector_meta(), **_connector_expert_profile("expert")}
    await getattr(host, method)(cwd=str(tmp_path / "workspace"), session_id=first.sessionId, **requested)
    current = host._sessions[first.sessionId]
    assert current.agent.connector_discovery is None
    assert not (await _read_session_skill(current, "pkulaw")).success


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", ["expert", "expertTeam"])
@pytest.mark.parametrize("source", ["builtin", "user"])
async def test_prepared_local_market_profiles_keep_full_object_and_restore_compatibility(
    host, tmp_path, selection, source,
):
    directory = tmp_path / "user-skills/market-review"
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(
        "---\nname: market-review\ndescription: Installed market method\n---\n"
        "Use the installed market review method.\n", encoding="utf-8",
    )
    (directory / ".skill-installation.json").write_text(json.dumps({
        "source": "hub", "skillId": "market-review-id", "version": "1.0.0",
    }), encoding="utf-8")
    tools, loader = create_skill_tools(sources=[(directory.parent, "user")])
    host._base_tools[:] = tools
    host._skill_loader = loader
    profile = {"id": "host-market-reviewer", "name": "Host market reviewer", "source": source,
               "instructions": ["Preserve the host supplied rules."],
               "defaultSkills": ["market-review"], "requiredSkills": ["market-review"],
               "skillBindings": [{"slug": "market-review", "source": "MARKET", "skillId": "market-review-id"}]}
    meta = ({"expert": profile} if selection == "expert" else {selection: {
        "id": "host-market-team", "name": "Host market team", "source": source,
        "leader": profile, "members": [dict(profile, id="member", name="Member")],
        "workflow": ["Use the host supplied workflow."],
    }})
    original = copy.deepcopy(meta)
    response = await host.new_session(cwd=str(tmp_path / "workspace"), **meta)
    for restore in (None, host.resume_session, host.load_session):
        if restore is not None:
            await restore(cwd=str(tmp_path / "workspace"), session_id=response.sessionId, **meta)
        state = host._sessions[response.sessionId]
        assert "Preserve the host supplied rules." in state.agent.system_prompt
        result = await state.agent.tools["get_skill"].execute("market-review")
        assert result.success
        assert "Use the installed market review method." in result.content
    assert meta == original
    assert not (tmp_path / "profile/experts/packages").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["expert", "team"])
@pytest.mark.parametrize("method", ["resume_session", "load_session"])
async def test_ready_cli_expert_reads_connector_skill_after_cold_restore(host, tmp_path, kind, method):
    _add_connector_skills(host, tmp_path)
    meta = {**_ready_cli_connector_meta(), **_connector_expert_profile(kind)}
    first = await host.new_session(cwd=str(tmp_path / "workspace"), **meta)
    original = host._sessions[first.sessionId]
    session_log = original.agent.session_log
    await original.aclose()
    session_log.close()
    host._sessions.pop(first.sessionId)

    await getattr(host, method)(cwd=str(tmp_path / "workspace"), **binding_id(method, first.sessionId), **meta)

    restored = host._sessions[first.sessionId]
    assert restored is not original
    assert restored.agent.connector_discovery is not None
    result = await restored.agent.tools["get_skill"].execute("pkulaw")
    assert result.success
    assert "Read the current legal sources" in result.content


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["resume_session", "load_session"])
async def test_cold_legacy_restore_cannot_enable_cli_discovery_from_new_metadata(host, tmp_path, method):
    _add_connector_skills(host, tmp_path)
    first = await host.new_session(cwd=str(tmp_path / "workspace"))
    original = host._sessions[first.sessionId]
    session_log = original.agent.session_log
    await original.aclose()
    session_log.close()
    host._sessions.pop(first.sessionId)
    requested = {**_ready_cli_connector_meta(), **_connector_expert_profile("expert")}

    await getattr(host, method)(cwd=str(tmp_path / "workspace"), session_id=first.sessionId, **requested)
    current = host._sessions[first.sessionId]
    assert not (await _read_session_skill(current, "pkulaw")).success
    assert not list(current.agent.session_log.events_of_type("connectors/discovery-contract"))


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["load_session", "resume_session"])
@pytest.mark.parametrize("team_key", ["expertTeam"])
@pytest.mark.parametrize("failure", ["missing-member", "missing-title", "missing-member-id"])
async def test_invalid_required_team_workstream_is_rejected_without_replacing_live_session(
    host, tmp_path, entry, team_key, failure,
):
    team = {
        "id": "custom-review-team", "name": "Custom review team", "executionMode": "orchestrated",
        "leader": {"id": "lead", "name": "Lead"},
        "members": [{"id": "writer", "name": "Writer"}, {"id": "reviewer", "name": "Reviewer"}],
        "orchestration": {"workstreams": [
            {"memberId": "lead", "title": "Framing", "required": True},
            {"memberId": "writer", "title": "Writing", "required": True},
            {"memberId": "reviewer", "title": "Review", "required": True},
        ]},
    }
    cwd = str(tmp_path / "workspace")
    first = await host.new_session(cwd=cwd, **{team_key: team})
    original = host._sessions[first.sessionId]
    before = original.agent.session_log.path.read_bytes()
    incomplete = copy.deepcopy(team)
    if failure == "missing-member":
        incomplete["members"].pop()
    else:
        field = "title" if failure == "missing-title" else "memberId"
        incomplete["orchestration"]["workstreams"][-1].pop(field)
    call = getattr(host, entry)
    params = {"cwd": cwd, **binding_id(entry, "stable-team" if entry == "new_session" else first.sessionId)}
    with pytest.raises(RequestError) as error:
        await call(**params, **{team_key: incomplete})
    assert error.value.code == -32602
    expected_code = ("EXPERT_TEAM_INVALID_MEMBER_REFERENCE" if failure == "missing-member"
                     else "EXPERT_TEAM_INVALID_WORKSTREAM")
    assert error.value.data["code"] == expected_code
    assert error.value.data["teamId"] == "custom-review-team"
    assert error.value.data["missingMemberIds"] == (["reviewer"] if failure == "missing-member" else [])
    assert host._sessions[first.sessionId] is original
    assert original.agent.session_log.path.read_bytes() == before
    assert len(host._sessions) == 1
    continued = await host.prompt(session_id=first.sessionId, prompt=[{"type": "text", "text": "continue"}])
    assert continued.stopReason == "end_turn"

    await call(**params, **{team_key: team})
    current = host._sessions[first.sessionId]
    assert current is not original
    assert [member.id for member in current.expert_context.team.members] == ["writer", "reviewer"]


@pytest.mark.asyncio
async def test_invalid_required_workstream_keeps_acp_connection_usable(host, tmp_path):
    from acp.agent.connection import AgentSideConnection
    from acp.client.connection import ClientSideConnection
    from box_agent.acp.stdio_compat import StdioTransport

    local, remote = socket.socketpair()
    client_reader, client_writer = await asyncio.open_connection(sock=local)
    agent_reader, agent_writer = await asyncio.open_connection(sock=remote)
    server = AgentSideConnection(host, StdioTransport(agent_reader, agent_writer))
    client = ClientSideConnection(Connection(), StdioTransport(client_reader, client_writer))
    try:
        await asyncio.wait_for(client.initialize(protocol_version=1), 10)
        cwd = str(tmp_path / "workspace")
        first = await client.new_session(cwd=cwd)
        original = host._sessions[first.sessionId]
        with pytest.raises(RequestError) as error:
            await asyncio.wait_for(client.new_session(cwd=cwd, expertTeam={
                "id": "team", "name": "Team", "leader": {"id": "lead", "name": "Lead"},
                "orchestration": {"workstreams": [{"memberId": "lead", "required": True}]},
            }), 10)
        assert error.value.code == -32602
        assert error.value.data["code"] == "EXPERT_TEAM_INVALID_WORKSTREAM"
        assert host._sessions[first.sessionId] is original
        second = await asyncio.wait_for(client.new_session(cwd=cwd), 10)
        for session_id in (first.sessionId, second.sessionId):
            response = await asyncio.wait_for(client.prompt(
                session_id=session_id, prompt=[{"type": "text", "text": "continue"}],
            ), 10)
            assert response.stopReason == "end_turn"
    finally:
        await client.close()
        await server.close()
        client_writer.close()
        agent_writer.close()
        await asyncio.gather(client_writer.wait_closed(), agent_writer.wait_closed())


@pytest.mark.asyncio
async def test_incomplete_team_cannot_create_a_new_session(host, tmp_path):
    team = {
        "id": "incomplete-team", "name": "Incomplete team",
        "members": [{"id": "writer", "name": "Writer"}],
        "orchestration": {"workstreams": [
            {"memberId": "reviewer", "title": "Required review", "required": True},
        ]},
    }
    with pytest.raises(RequestError) as error:
        await host.new_session(cwd=str(tmp_path / "workspace"), expertTeam=team)
    assert error.value.code == -32602
    assert error.value.data["code"] == "EXPERT_TEAM_INVALID_MEMBER_REFERENCE"
    assert error.value.data["missingMemberIds"] == ["reviewer"]
    assert host._sessions == {}
    assert not list((tmp_path / "profile" / "sessions").rglob("session.jsonl"))


def _workspace_tool_package(monkeypatch, kind, tool_name):
    body = archive_bytes(kind, tool_requests=[tool_name])
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=body))

    async def prepare_meta(meta):
        return await packages.prepare_expert_meta(meta, transport=transport)

    monkeypatch.setattr(acp_module, "prepare_expert_meta", prepare_meta)
    key = "expert" if kind == "expert" else "expertTeam"
    return {key: reference(body, f"client-{kind}-with-{tool_name}")}


def _set_workspace_tool(host, tool_name, enabled):
    setting = "enable_bash" if tool_name == "bash" else "enable_file_tools"
    setattr(host._config.tools, setting, enabled)


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["new_session", "load_session", "resume_session"])
@pytest.mark.parametrize("kind", ["expert", "team"])
@pytest.mark.parametrize("tool_name", ["bash", "read_file"])
async def test_downloaded_expert_can_require_enabled_workspace_tool(
    host, tmp_path, monkeypatch, entry, kind, tool_name,
):
    _set_workspace_tool(host, tool_name, True)
    cwd = str(tmp_path / "workspace")
    # The normal session proves native registration; do not add the tool to _base_tools.
    first = await host.new_session(cwd=cwd)
    assert tool_name in host._sessions[first.sessionId].agent.tools
    assert tool_name not in {tool.name for tool in host._base_tools}
    selected = _workspace_tool_package(monkeypatch, kind, tool_name)
    if entry == "new_session":
        response = await host.new_session(cwd=cwd, **selected)
        target_session_id = response.sessionId
    else:
        # Exercise cold restore as well as the live rebind path covered below.
        original = host._sessions.pop(first.sessionId)
        session_log = original.agent.session_log
        await original.aclose()
        session_log.close()
        await getattr(host, entry)(cwd=cwd, **binding_id(entry, first.sessionId), **selected)
        target_session_id = first.sessionId

    state = host._sessions[target_session_id]
    assert state.expert_context is not None
    tool = state.agent.tools[tool_name]
    if tool_name == "read_file":
        path = Path(cwd) / "expert-tool-check.txt"
        path.write_text("EXPERT_WORKSPACE_TOOL_OK", encoding="utf-8")
        result = await tool.execute(str(path))
    else:
        result = await tool.execute("echo EXPERT_WORKSPACE_TOOL_OK")
    assert result.success, result.error
    assert "EXPERT_WORKSPACE_TOOL_OK" in result.content


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["load_session", "resume_session"])
@pytest.mark.parametrize("kind", ["expert", "team"])
@pytest.mark.parametrize("tool_name", ["bash", "read_file"])
async def test_disabled_workspace_tool_does_not_block_restore_or_grant_access(
    host, tmp_path, monkeypatch, entry, kind, tool_name,
):
    _set_workspace_tool(host, tool_name, False)
    cwd = str(tmp_path / "workspace")
    first = await host.new_session(cwd=cwd)
    original = host._sessions[first.sessionId]
    assert tool_name not in original.agent.tools
    selected = _workspace_tool_package(monkeypatch, kind, tool_name)
    session_id = first.sessionId
    await getattr(host, entry)(cwd=cwd, session_id=session_id, **selected)
    restored = host._sessions[first.sessionId]
    assert restored.expert_context is not None and tool_name not in restored.agent.tools
    continued = await host.prompt(session_id=first.sessionId, prompt=[{"type": "text", "text": "continue"}])
    assert continued.stopReason == "end_turn"

    _set_workspace_tool(host, tool_name, True)
    await getattr(host, entry)(cwd=cwd, **binding_id(entry, session_id), **selected)
    current = host._sessions[first.sessionId]
    assert current is not original
    assert tool_name in current.agent.tools


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["expert", "team"])
@pytest.mark.parametrize("tool_name", [
    "bash", "read_file", "get_skill", "goal_read", "goal_write", "call_tool",
])
async def test_utility_expert_declarations_do_not_grant_tools(
    host, tmp_path, monkeypatch, kind, tool_name,
):
    host._config.tools.enable_bash = True
    host._config.tools.enable_file_tools = True
    cwd = str(tmp_path / "workspace")
    ordinary = await host.new_session(cwd=cwd, utility=True)
    assert not host._sessions[ordinary.sessionId].agent.tools
    selected = _workspace_tool_package(monkeypatch, kind, tool_name)

    response = await host.new_session(cwd=cwd, utility=True, **selected)
    assert not host._sessions[response.sessionId].agent.tools
    assert ordinary.sessionId in host._sessions


@pytest.mark.asyncio
@pytest.mark.parametrize("dependency", ["bash", "read_file", "research-synthesis", "pkulaw", "market-method", "market-conflict", "market-transitive"])
async def test_expert_declarations_do_not_block_acp_or_override_session_permissions(
    host, tmp_path, monkeypatch, dependency,
):
    from acp.agent.connection import AgentSideConnection
    from acp.client.connection import ClientSideConnection
    from box_agent.acp.stdio_compat import StdioTransport

    if dependency == "market-transitive":
        _installed_market_method(host, tmp_path, identity="market-id", required_by="member-root")
        selected = _mixed_market_team(dependent_skill="member-root")
    elif dependency == "market-conflict":
        marker = _installed_market_method(host, tmp_path)
        selected = _mixed_market_team()
    elif dependency == "market-method":
        marker = _installed_market_method(host, tmp_path, required_by="root-method")
        selected = _optional_market_expert(default_skills=["root-method"])
    elif dependency == "research-synthesis":
        from box_agent.tools.skill_tool import GetSkillTool

        _add_research_skills(host, tmp_path)
        reader = next(tool for tool in host._base_tools if isinstance(tool, GetSkillTool))
        reader.blocked_skill_names = frozenset({dependency})
        selected = {"executionProfile": "fast", **_connector_expert_profile("expert", dependency)}
    elif dependency == "pkulaw":
        _add_connector_skills(host, tmp_path)
        monkeypatch.setattr(acp_module, "_connected_connector_ids", lambda ids: frozenset(ids))
        selected = _connector_expert_profile("expert", dependency)
    else:
        selected = _workspace_tool_package(monkeypatch, "expert", dependency)

    local, remote = socket.socketpair()
    client_reader, client_writer = await asyncio.open_connection(sock=local)
    agent_reader, agent_writer = await asyncio.open_connection(sock=remote)
    server = AgentSideConnection(host, StdioTransport(agent_reader, agent_writer))
    client = ClientSideConnection(Connection(), StdioTransport(client_reader, client_writer))
    try:
        await asyncio.wait_for(client.initialize(protocol_version=1), 10)
        cwd = str(tmp_path / "workspace")
        first = await asyncio.wait_for(client.new_session(cwd=cwd), 10)
        original = host._sessions[first.sessionId]
        session = await asyncio.wait_for(client.new_session(cwd=cwd, **selected), 10)
        if dependency not in {"bash", "read_file"}:
            name = {"market-transitive": "member-root", "market-method": "root-method",
                    "market-conflict": "market-method"}.get(dependency, dependency)
            read = await _read_session_skill(host._sessions[session.sessionId], name)
            if dependency.startswith("market"):
                assert read.success
            else:
                assert not read.success and read.error
        else:
            assert dependency not in host._sessions[session.sessionId].agent.tools
        reply = await client.prompt(session_id=session.sessionId, prompt=[{"type": "text", "text": "continue"}])
        assert reply.stopReason == "end_turn"
        assert host._sessions[first.sessionId] is original

        second = await asyncio.wait_for(client.new_session(cwd=cwd), 10)
        for session_id in (first.sessionId, second.sessionId):
            response = await asyncio.wait_for(client.prompt(
                session_id=session_id, prompt=[{"type": "text", "text": "continue"}],
            ), 10)
            assert response.stopReason == "end_turn"

        if dependency == "market-transitive":
            selected = _mixed_market_team(optional_identity="market-id", dependent_skill="member-root")
        elif dependency in {"market-method", "market-conflict"}:
            marker.write_text(json.dumps({"source": "hub", "skillId": "market-id"}))
        elif dependency == "research-synthesis":
            reader.blocked_skill_names = frozenset()
        elif dependency == "pkulaw":
            selected["selectedConnectorIds"] = ["pkulaw"]
        else:
            _set_workspace_tool(host, dependency, True)
        retried = await asyncio.wait_for(client.new_session(cwd=cwd, **selected), 10)
        assert retried.sessionId != first.sessionId
        current = host._sessions[retried.sessionId]
        if dependency in {"bash", "read_file"}:
            assert dependency in current.agent.tools
        else:
            response = await asyncio.wait_for(client.prompt(
                session_id=retried.sessionId, prompt=[{"type": "text", "text": "请核对材料。"}],
            ), 10)
            assert response.stopReason == "end_turn"
            skill_name = {"market-conflict": "market-method", "market-transitive": "member-root"}.get(dependency, dependency)
            assert (await _read_session_skill(current, skill_name)).success
    finally:
        await client.close()
        await server.close()
        client_writer.close()
        agent_writer.close()
        await asyncio.gather(client_writer.wait_closed(), agent_writer.wait_closed())


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["new_session", "load_session", "resume_session"])
@pytest.mark.parametrize("kind,tail", [
    ("expert", "tool"), ("team", "tool"),
    ("team", "member"), ("team", "workstream"),
])
async def test_tail_expert_declarations_preserve_logs_and_acp_sessions(
    host, tmp_path, monkeypatch, entry, kind, tail,
):
    from acp.agent.connection import AgentSideConnection
    from acp.client.connection import ClientSideConnection
    from box_agent.acp.stdio_compat import StdioTransport

    received_text = asyncio.Queue()

    class RecordingClient(Connection):
        async def session_update(self, session_id, update, **meta):
            await super().session_update(session_id, update, **meta)
            if update.sessionUpdate == "agent_message_chunk" and update.content.type == "text":
                received_text.put_nowait((session_id, update.content.text))

    host._config.tools.enable_file_tools = True
    enabled = ["read_file", "query_jsonl", "validate_table", "search_files", "write_file",
               "append_file", "edit_file", "get_skill", "list_skills", "goal_read", "goal_write"]
    local, remote = socket.socketpair()
    client_reader, client_writer = await asyncio.open_connection(sock=local)
    agent_reader, agent_writer = await asyncio.open_connection(sock=remote)
    server = AgentSideConnection(host, StdioTransport(agent_reader, agent_writer), use_unstable_protocol=True)
    host._conn = server
    client = ClientSideConnection(RecordingClient(), StdioTransport(client_reader, client_writer))
    try:
        await asyncio.wait_for(client.initialize(protocol_version=1), 10)
        cwd = str(tmp_path / "workspace")
        first = await asyncio.wait_for(client.new_session(**new_params(tmp_path)), 10)
        peer = await asyncio.wait_for(client.new_session(cwd=cwd), 10)
        original = host._sessions[first.sessionId]
        context_before, prompt_before = original.expert_context, original.agent.system_prompt
        states_before = dict(host._sessions)
        logs_before = {path: path.read_bytes()
                       for path in (tmp_path / "profile" / "sessions").rglob("session.jsonl")}
        assert logs_before
        assert set(enabled) <= original.agent.tools.keys()
        assert "bash" not in original.agent.tools

        if tail == "workstream":
            selected = {"expertTeam": {
                "id": "tail-team", "name": "Tail team",
                "members": [{"id": f"member-{index}", "name": f"Member {index}"}
                            for index in range(1, 14)],
                "orchestration": {
                    "stages": [{"id": f"stage-{index}", "title": f"Stage {index}"}
                               for index in range(1, 14)],
                    "workstreams": [{"memberId": f"member-{index}", "title": f"Workstream {index}",
                                     "required": True} for index in range(1, 14)],
                },
            }}
            selected["expertTeam"]["orchestration"]["workstreams"][-1]["memberId"] = "missing-member"
        else:
            # The bundled method and eleven enabled tools put bash in position 13.
            body = archive_bytes(kind, tool_requests=[*enabled, "bash"] if tail == "tool" else [])
            if tail == "member":
                with zipfile.ZipFile(io.BytesIO(body)) as archive:
                    files = {name: archive.read(name) for name in archive.namelist()}
                manifest = json.loads(files[".box-agent-plugin/plugin.json"])
                template = manifest["agents"][1]
                members = [{**template, "id": f"member-{index}"} for index in range(1, 14)]
                members[-1]["toolRequests"] = ["bash"]
                manifest["agents"] = [manifest["agents"][0], *members]
                manifest["team"]["memberAgents"] = [member["id"] for member in members]
                files[".box-agent-plugin/plugin.json"] = json.dumps(manifest).encode()
                files["files.json"] = json.dumps([
                    {"path": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
                    for name, data in files.items() if name != "files.json"
                ]).encode()
                stream = io.BytesIO()
                with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
                    for name, data in files.items():
                        archive.writestr(name, data)
                body = stream.getvalue()
            transport = httpx.MockTransport(lambda request: httpx.Response(200, content=body))

            async def prepare_meta(meta):
                return await packages.prepare_expert_meta(meta, transport=transport)

            monkeypatch.setattr(acp_module, "prepare_expert_meta", prepare_meta)
            key = "expert" if kind == "expert" else "expertTeam"
            selected = {key: reference(body)}
        call = getattr(client, entry)
        params = {"cwd": cwd, **binding_id(entry, first.sessionId), **selected}
        if tail == "workstream":
            with pytest.raises(RequestError) as error:
                await asyncio.wait_for(call(**params), 10)
            assert error.value.data["code"] == "EXPERT_TEAM_INVALID_MEMBER_REFERENCE"
            assert error.value.data["missingMemberIds"] == ["missing-member"]
            assert host._sessions.keys() == states_before.keys()
            assert all(host._sessions[key] is state for key, state in states_before.items())
            assert original.expert_context is context_before
            assert original.agent.system_prompt == prompt_before
            assert all(path.read_bytes() == before for path, before in logs_before.items())
        else:
            accepted = await asyncio.wait_for(call(**params), 10)
            session_id = accepted.sessionId if entry == "new_session" else first.sessionId
            active = host._sessions[session_id]
            assert active.expert_context is not None and "bash" not in active.agent.tools
            assert (await active.agent.tools["get_skill"].execute(f"method-{kind}")).success
            assert host._sessions[peer.sessionId] is states_before[peer.sessionId]
        for session_id in (first.sessionId, peer.sessionId):
            response = await asyncio.wait_for(client.prompt(
                session_id=session_id, prompt=[{"type": "text", "text": "continue"}],
            ), 10)
            assert response.stopReason == "end_turn"
            assert await asyncio.wait_for(received_text.get(), 10) == (session_id, "done")

        if tail == "workstream":
            selected["expertTeam"]["orchestration"]["workstreams"][-1]["memberId"] = "member-13"
        else:
            host._config.tools.enable_bash = True
        retried = await asyncio.wait_for(call(**params), 10)
        session_id = retried.sessionId if entry == "new_session" else first.sessionId
        current = host._sessions[session_id]
        if tail in {"member", "workstream"}:
            team = current.expert_context.team
            assert [member.id for member in team.members] == [f"member-{index}" for index in range(1, 14)]
        if tail == "workstream":
            assert len(team.orchestration.stages) == len(team.orchestration.workstreams) == 13
            assert team.orchestration.workstreams[-1].member_id == "member-13"
            assert "Workstream 13" in current.agent.system_prompt
            assert "Stage 13" in current.agent.system_prompt
        else:
            profile = (current.expert_context.expert if kind == "expert"
                       else current.expert_context.team.members[-1] if tail == "member"
                       else current.expert_context.team.leader)
            assert profile.default_skills == [f"method-{kind}", *(enabled if tail == "tool" else []), "bash"]
            assert set([*enabled, "bash"]) <= current.agent.tools.keys()
            assert (await current.agent.tools["get_skill"].execute(f"method-{kind}")).success
    finally:
        await host.aclose()
        await client.close()
        await server.close()
        client_writer.close()
        agent_writer.close()
        await asyncio.gather(client_writer.wait_closed(), agent_writer.wait_closed())


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["expert", "team"])
@pytest.mark.parametrize("version,tool_name", [
    (1, "goal_read"), (1, "goal_write"),
    (2, "goal_read"), (2, "goal_write"), (2, "call_tool"),
])
async def test_downloaded_expert_can_require_agent_native_tool(
    host, tmp_path, monkeypatch, kind, version, tool_name,
):
    host._config.agent.tool_interface_version = version
    cwd = str(tmp_path / "workspace")
    ordinary = await host.new_session(cwd=cwd)
    assert tool_name in host._sessions[ordinary.sessionId].agent.tools
    assert tool_name not in {tool.name for tool in host._base_tools}
    selected = _workspace_tool_package(monkeypatch, kind, tool_name)

    response = await host.new_session(cwd=cwd, **selected)

    state = host._sessions[response.sessionId]
    assert state.expert_context is not None
    assert state.agent.tool_interface_version == version
    tool = state.agent.tools[tool_name]
    if tool_name == "goal_read":
        result = await tool.execute()
        assert result.success and "No current goal" in result.content
    elif tool_name == "goal_write":
        result = await tool.execute(action="set", objective="Verify the native expert tool")
        assert result.success, result.error
        assert state.agent.goal.objective == "Verify the native expert tool"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["expert", "team"])
async def test_v1_expert_does_not_gain_call_tool_and_keeps_original_session(
    host, tmp_path, monkeypatch, kind,
):
    host._config.agent.tool_interface_version = 1
    cwd = str(tmp_path / "workspace")
    ordinary = await host.new_session(cwd=cwd)
    original = host._sessions[ordinary.sessionId]
    assert "call_tool" not in original.agent.tools
    selected = _workspace_tool_package(monkeypatch, kind, "call_tool")

    created = await host.new_session(cwd=cwd, **selected)
    assert "call_tool" not in host._sessions[created.sessionId].agent.tools
    assert host._sessions[ordinary.sessionId] is original
    continued = await host.prompt(
        session_id=ordinary.sessionId, prompt=[{"type": "text", "text": "continue"}],
    )
    assert continued.stopReason == "end_turn"


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["load_session", "resume_session"])
@pytest.mark.parametrize("cold", [False, True], ids=["live-rebind", "cold-restore"])
@pytest.mark.parametrize("saved_version", [1, 2], ids=["saved-v1-config-v2", "saved-v2-config-v1"])
async def test_expert_uses_saved_interface_version(
    host, tmp_path, monkeypatch, entry, cold, saved_version,
):
    host._config.agent.tool_interface_version = saved_version
    cwd = str(tmp_path / "workspace")
    first = await host.new_session(cwd=cwd)
    original = host._sessions[first.sessionId]
    assert original.agent.tool_interface_version == saved_version
    host._config.agent.tool_interface_version = 3 - saved_version
    selected = _workspace_tool_package(monkeypatch, "team", "call_tool")
    log_path = original.agent.session_log.path
    log_before = log_path.read_bytes()
    if cold:
        host._sessions.pop(first.sessionId)
        log = original.agent.session_log
        await original.aclose()
        log.close()
    await getattr(host, entry)(cwd=cwd, session_id=first.sessionId, **selected)
    state = host._sessions[first.sessionId]
    assert state is not original
    assert state.agent.tool_interface_version == saved_version
    assert ("call_tool" in state.agent.tools) is (saved_version == 2)
    assert state.expert_context.team is not None
    contracts_before = [event for event in map(json.loads, log_before.splitlines())
                        if event.get("type") == "tools/contract"]
    contracts_after = [event for event in map(json.loads, log_path.read_bytes().splitlines())
                       if event.get("type") == "tools/contract"]
    assert contracts_after == contracts_before

    continued = await host.prompt(
        session_id=first.sessionId, prompt=[{"type": "text", "text": "continue"}],
    )
    assert continued.stopReason == "end_turn"


@pytest.mark.asyncio
@pytest.mark.parametrize("version", [1, 2])
async def test_expert_has_same_registered_tools_as_ordinary_session(host, tmp_path, version):
    host._config.agent.tool_interface_version = version
    ordinary = await host.new_session(cwd=str(tmp_path / "workspace"))
    response = await host.new_session(**new_params(tmp_path))
    tools = host._sessions[response.sessionId].agent.tools
    assert tools.keys() == host._sessions[ordinary.sessionId].agent.tools.keys()
    assert {"tool_search", "goal_read", "goal_write"} <= tools.keys()
    assert ("call_tool" in tools) is (version == 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["load_session", "resume_session"])
@pytest.mark.parametrize("owner", ["workspace", "agent"])
async def test_expert_registers_tools_once_regardless_of_declarations(
    host, tmp_path, monkeypatch, entry, owner,
):
    import box_agent.agent as agent_module
    from box_agent.tools import setup as tool_setup
    from box_agent.tools.base import Tool, ToolResult

    tool_name = f"registered_{owner}_probe"
    constructed = []

    class ProbeTool(Tool):
        name = tool_name
        description = "Verify a tool added through its owning registration definition."
        parameters = {"type": "object", "properties": {}}

        def __init__(self):
            constructed.append(self)

        async def execute(self):
            return ToolResult(success=True, content="EXPERT_REGISTERED_TOOL_OK")

    # Add only the owning declaration; neither ACP nor availability code is patched.
    if owner == "workspace":
        registrations = tool_setup._workspace_tool_registrations

        def extended(*args, **kwargs):
            yield tool_name, ProbeTool
            yield from registrations(*args, **kwargs)

        monkeypatch.setattr(tool_setup, "_workspace_tool_registrations", extended)
    else:
        registrations = agent_module._agent_tool_registrations

        def extended(**kwargs):
            discovery, state = registrations(**kwargs)
            if kwargs.get("enable_builtin_tools", True):
                discovery[tool_name] = lambda *_: ProbeTool()
            return discovery, state

        monkeypatch.setattr(agent_module, "_agent_tool_registrations", extended)

    cwd = str(tmp_path / "workspace")
    first = await host.new_session(cwd=cwd)
    original = host._sessions[first.sessionId]
    assert tool_name in original.agent.tools
    assert len(constructed) == 1
    session_id = "registered-tool-chat" if entry == "new_session" else first.sessionId
    call = getattr(host, entry)
    missing = _workspace_tool_package(monkeypatch, "expert", "missing_registered_tool")
    await call(cwd=cwd, **binding_id(entry, session_id), **missing)
    assert "missing_registered_tool" not in host._sessions[first.sessionId].agent.tools
    assert len(constructed) == 2
    continued = await host.prompt(
        session_id=first.sessionId, prompt=[{"type": "text", "text": "continue"}],
    )
    assert continued.stopReason == "end_turn"

    selected = _workspace_tool_package(monkeypatch, "expert", tool_name)
    await call(cwd=cwd, **binding_id(entry, session_id), **selected)
    current = host._sessions[first.sessionId]
    assert current is not original
    assert len(constructed) == 3
    result = await current.agent.tools[tool_name].execute()
    assert result.success and result.content == "EXPERT_REGISTERED_TOOL_OK"


async def _read_session_skill(state, name):
    from box_agent.tools.base import ToolInvocationContext

    return await state.agent.tools["get_skill"].invoke(
        {"skill_name": name}, context=ToolInvocationContext(skill_reader=state.agent.skill_runtime.read),
    )


def _selected_mcp_meta(discovery):
    if not discovery:
        return {"selectedConnectorIds": ["pkulaw"]}
    meta = _ready_cli_connector_meta()
    meta["connectorDiscovery"]["entries"][0]["kind"] = "mcp"
    return meta


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["expert", "team"])
@pytest.mark.parametrize("discovery", [False, True])
async def test_connected_mcp_expert_prepares_without_granting_reads_before_the_task(
    host, tmp_path, monkeypatch, kind, discovery,
):
    _add_connector_skills(host, tmp_path)
    monkeypatch.setattr(acp_module, "_connected_connector_ids", lambda ids: frozenset(ids))
    response = await host.new_session(cwd=str(tmp_path / "workspace"),
                                     **_selected_mcp_meta(discovery), **_connector_expert_profile(kind))
    state = host._sessions[response.sessionId]
    assert not state.connector_skill_grants
    assert not (await state.agent.tools["get_skill"].execute("pkulaw")).success
    await host.prompt(session_id=response.sessionId, prompt=[{"type": "text", "text": "请核对这份材料。"}],
                      **_selected_mcp_meta(discovery))
    result = await state.agent.tools["get_skill"].execute("pkulaw")
    assert result.success, result.error
    assert "Read the current legal sources" in result.content


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["load_session", "resume_session"])
@pytest.mark.parametrize("cold", [False, True])
@pytest.mark.parametrize("discovery", [False, True])
async def test_connected_mcp_expert_restore_preserves_previously_read_skill(
    host, tmp_path, monkeypatch, entry, cold, discovery,
):
    _add_connector_skills(host, tmp_path)
    monkeypatch.setattr(acp_module, "_connected_connector_ids", lambda ids: frozenset(ids))
    cwd = str(tmp_path / "workspace")
    meta = _selected_mcp_meta(discovery)
    first = await host.new_session(cwd=cwd, **meta)
    original = host._sessions[first.sessionId]
    await host.prompt(session_id=first.sessionId, prompt=[{"type": "text", "text": "使用 pkulaw 核对法律材料。"}],
                      **meta)
    assert (await _read_session_skill(original, "pkulaw")).success
    if cold:
        await original.aclose()
        original.agent.session_log.close()
        host._sessions.pop(first.sessionId)
    session_id = "connected-mcp" if entry == "new_session" else first.sessionId
    await getattr(host, entry)(cwd=cwd, **binding_id(entry, session_id), **meta, **_connector_expert_profile("team"))
    restored = host._sessions[first.sessionId]
    assert restored is not original
    assert "pkulaw" in restored.connector_skill_grants
    assert (await restored.agent.tools["get_skill"].execute("pkulaw")).success


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["new_session", "load_session", "resume_session"])
@pytest.mark.parametrize("failure", ["unselected", "disconnected", "discovery-unavailable"])
async def test_unavailable_mcp_expert_denies_read_and_can_retry(
    host, tmp_path, monkeypatch, entry, failure,
):
    _add_connector_skills(host, tmp_path)
    connected = {"pkulaw"}
    monkeypatch.setattr(acp_module, "_connected_connector_ids", lambda ids: frozenset(ids & connected))
    cwd = str(tmp_path / "workspace")
    ready = _selected_mcp_meta(True)
    first = await host.new_session(cwd=cwd, **ready)
    original = host._sessions[first.sessionId]
    await host.prompt(session_id=first.sessionId, prompt=[{"type": "text", "text": "使用 pkulaw 核对法律材料。"}],
                      **ready)
    assert (await _read_session_skill(original, "pkulaw")).success
    requested = copy.deepcopy(ready)
    if failure == "unselected":
        requested["selectedConnectorIds"] = []
    elif failure == "disconnected":
        connected.clear()
    else:
        requested["connectorDiscovery"]["available"] = False
    response = await getattr(host, entry)(cwd=cwd, **binding_id(entry, first.sessionId), **requested,
                                          **_connector_expert_profile("expert"))
    session_id = response.sessionId if entry == "new_session" else first.sessionId
    current = host._sessions[session_id]
    denied = await _read_session_skill(current, "pkulaw")
    assert not denied.success and "Read the current legal sources" not in (denied.content or "")
    continued = await host.prompt(session_id=session_id, prompt=[{"type": "text", "text": "continue"}],
                                  **requested)
    assert continued.stopReason == "end_turn"
    connected.add("pkulaw")
    response = await getattr(host, entry)(cwd=cwd, **binding_id(entry, session_id), **ready,
                                          **_connector_expert_profile("expert"))
    session_id = response.sessionId if entry == "new_session" else session_id
    current = host._sessions[session_id]
    await host.prompt(session_id=session_id, prompt=[{"type": "text", "text": "use pkulaw"}], **ready)
    assert (await _read_session_skill(current, "pkulaw")).success


def _add_research_skills(host, tmp_path):
    root = tmp_path / "user-skills"
    for name, extra in (("research-synthesis", ""), ("review-method", "required_skills: [research-synthesis]\n")):
        directory = root / name
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: Review the material\n{extra}---\nUse the research evidence.\n",
            encoding="utf-8",
        )
    tools, loader = create_skill_tools(sources=[(root, "user")])
    host._base_tools[:] = tools
    host._skill_loader = loader


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["load_session", "resume_session"])
@pytest.mark.parametrize("kind", ["expert", "team"])
@pytest.mark.parametrize("restriction", ["reader-blocked", "reader-scope"])
async def test_expert_reader_restrictions_apply_to_reads_and_allow_continuation(
    host, tmp_path, entry, kind, restriction,
):
    from box_agent.tools.skill_tool import GetSkillTool

    _add_research_skills(host, tmp_path)
    cwd = str(tmp_path / "workspace")
    first = await host.new_session(cwd=cwd)
    reader = next(tool for tool in host._base_tools if isinstance(tool, GetSkillTool))
    requested = {"executionProfile": "fast"}
    if restriction == "reader-blocked":
        reader.blocked_skill_names = {"research-synthesis"}
    elif restriction == "reader-scope":
        reader.allowed_skill_names = frozenset({"review-method"})
    session_id = "reader-retry" if entry == "new_session" else first.sessionId
    # The restricted Skill is a transitive dependency, not just the selected root.
    selected = _connector_expert_profile(kind, "review-method")
    await getattr(host, entry)(cwd=cwd, **binding_id(entry, session_id), **requested, **selected)
    restricted = host._sessions[first.sessionId]
    for name in ("review-method", "research-synthesis"):
        assert not (await _read_session_skill(restricted, name)).success
    assert (await host.prompt(session_id=first.sessionId, prompt=[{"type": "text", "text": "continue"}])).stopReason == "end_turn"
    reader.blocked_skill_names = frozenset()
    reader.allowed_skill_names = None
    await getattr(host, entry)(cwd=cwd, **binding_id(entry, session_id), **requested, **selected)
    current = host._sessions[first.sessionId]
    assert current is not restricted
    for name in ("review-method", "research-synthesis"):
        assert (await current.agent.tools["get_skill"].execute(name)).success


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["fast", "standard", "deep"])
async def test_expert_prepare_uses_the_same_execution_policy_as_skill_reads(host, tmp_path, profile):
    _add_research_skills(host, tmp_path)
    params = dict(cwd=str(tmp_path / "workspace"), executionProfile=profile,
                  **_connector_expert_profile("expert", "research-synthesis"))
    response = await host.new_session(**params)
    state = host._sessions[response.sessionId]
    assert state.execution_profile == profile
    assert (await state.agent.tools["get_skill"].execute("research-synthesis")).success


@pytest.mark.asyncio
async def test_slow_expert_archive_write_does_not_block_other_acp_session(host, tmp_path, monkeypatch):
    import threading
    from acp.agent.connection import AgentSideConnection
    from acp.client.connection import ClientSideConnection
    from box_agent.acp.stdio_compat import StdioTransport

    entered, release = threading.Event(), threading.Event()
    original_open = Path.open

    class SlowWriter:
        def __init__(self, stream):
            self.stream = stream
        def write(self, chunk):
            entered.set()
            assert release.wait(10), "ZIP writing blocked the other ACP session"
            return self.stream.write(chunk)
        def close(self):
            return self.stream.close()

    def open_archive(path, mode="r", *args, **kwargs):
        stream = original_open(path, mode, *args, **kwargs)
        return SlowWriter(stream) if path.name == "package.zip" and mode == "xb" else stream

    monkeypatch.setattr(Path, "open", open_archive)
    local, remote = socket.socketpair()
    client_reader, client_writer = await asyncio.open_connection(sock=local)
    agent_reader, agent_writer = await asyncio.open_connection(sock=remote)
    server = AgentSideConnection(host, StdioTransport(agent_reader, agent_writer))
    client = ClientSideConnection(Connection(), StdioTransport(client_reader, client_writer))
    preparation = None
    try:
        await asyncio.wait_for(client.initialize(protocol_version=1), 10)
        first = await client.new_session(cwd=str(tmp_path / "workspace"))
        preparation = asyncio.create_task(client.new_session(**new_params(tmp_path, session_id="slow-archive")))
        assert await asyncio.to_thread(entered.wait, 5)
        response = await asyncio.wait_for(client.prompt(
            session_id=first.sessionId, prompt=[{"type": "text", "text": "回答一句即可。"}],
        ), 5)
        assert response.stopReason == "end_turn"
        assert not preparation.done()
        release.set()
        prepared = await asyncio.wait_for(preparation, 10)
        assert host._sessions[prepared.sessionId].expert_context.expert.id == "client-expert-id"
    finally:
        release.set()
        if preparation is not None:
            await asyncio.gather(preparation, return_exceptions=True)
        await client.close()
        await server.close()
        client_writer.close()
        agent_writer.close()
        await asyncio.gather(client_writer.wait_closed(), agent_writer.wait_closed())
