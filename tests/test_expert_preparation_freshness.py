"""Expert sessions resolve external dependencies on demand."""
import asyncio
import json
import socket
import threading
from pathlib import Path

import pytest
from acp.schema import SessionNotification

from box_agent.acp import BoxACPAgent
from box_agent.config import AgentConfig, Config, LLMConfig, ToolsConfig
from box_agent.schema import FunctionCall, StreamEvent, ToolCall
from box_agent.tools.skill_loader import SKILL_SLOT_SENTINEL, SkillLoader
from box_agent.tools.skill_tool import GetSkillTool, create_skill_tools


class Connection:
    async def ext_method(self, method, payload):
        raise AssertionError(f"Skill preparation must not dispatch device requests: {method}")

    async def session_update(self, session_id, update, **meta):
        SessionNotification(session_id=session_id, update=update, field_meta=meta or None)


class DoneLLM:
    async def generate_stream(self, *args, **kwargs):
        yield StreamEvent(type="text", delta="done")
        yield StreamEvent(type="finish", finish_reason="stop")


def write_skill(root: Path, name: str, *, required=(), broken=False):
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    fields = f"name: {name}\n" + ("" if broken else "description: User expert method\n")
    if required:
        fields += "required_skills: " + json.dumps(list(required)) + "\n"
    (directory / "SKILL.md").write_text(f"---\n{fields}---\n{name} method body\n", encoding="utf-8")
    return directory


def expert(name="review", **fields):
    return {"id": "user-editor", "name": "User editor", "instructions": ["Use the selected method."],
            "defaultSkills": [name], "requiredSkills": [name], **fields}


@pytest.fixture
async def host(tmp_path, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_HOME", str(tmp_path / "profile"))
    root = tmp_path / "user-skills"
    root.mkdir()
    tools, loader = create_skill_tools(sources=[(root, "user")])
    config = Config(
        llm=LLMConfig(api_key="test"),
        agent=AgentConfig(workspace_dir="workspace", max_steps=1,
                          enable_memory=False, enable_memory_extraction=False, goal_autopilot_enabled=False),
        tools=ToolsConfig(enable_file_tools=False, enable_bash=False, enable_sub_agent=False, enable_mcp=False),
    )
    agent = BoxACPAgent(Connection(), config, DoneLLM(), tools,
                        f"system\n{SKILL_SLOT_SENTINEL}", skill_loader=loader)
    try:
        yield agent
    finally:
        await agent.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["new_session", "load_session", "resume_session"])
async def test_same_process_retries_uploaded_skill_for_each_session_entry(host, tmp_path, entry):
    cwd = str(tmp_path / "workspace")
    first = await host.new_session(cwd=cwd)
    original = host._sessions[first.sessionId]
    call = getattr(host, entry)
    params = {} if entry == "new_session" else {"session_id": first.sessionId}

    response = await call(cwd=cwd, **params, expert=expert())
    current = host._sessions[response.sessionId if entry == "new_session" else first.sessionId]
    assert current is not original
    assert current.expert_context.expert.id == "user-editor"
    assert response.field_meta["expertContext"]["expert"]["id"] == "user-editor"
    missing = await current.agent.tools["get_skill"].execute("review")
    assert not missing.success and "review" in missing.error

    directory = write_skill(tmp_path / "user-skills", "review")
    (directory / "references").mkdir()
    (directory / "references/style.txt").write_text("UPLOAD_REFERENCE_OK", encoding="utf-8")
    assert host._skill_loader.get_skill("review") is None
    result = await current.agent.tools["get_skill"].execute("review")
    assert result.success and "review method body" in result.content
    assert current.skill_loader.get_skill("review").skill_path == directory / "SKILL.md"


@pytest.mark.asyncio
async def test_broken_external_skill_can_be_repaired_without_reopening_chat(host, tmp_path):
    root = tmp_path / "user-skills"
    write_skill(root, "review", broken=True)
    host._skill_loader.discover_skills()
    assert host._skill_loader.get_skill("review").broken
    response = await host.new_session(cwd=str(tmp_path / "workspace"), expert=expert())
    reader = host._sessions[response.sessionId].agent.tools["get_skill"]
    assert not (await reader.execute("review")).success
    write_skill(root, "review")
    assert (await reader.execute("review")).success


@pytest.mark.asyncio
async def test_uploading_a_reported_child_dependency_allows_same_process_retry(host, tmp_path):
    write_skill(tmp_path / "user-skills", "review", required=["evidence"])
    params = {"cwd": str(tmp_path / "workspace"), "expert": expert()}
    response = await host.new_session(**params)
    state = host._sessions[response.sessionId]
    missing = await state.agent.tools["get_skill"].execute("review")
    assert not missing.success and "evidence" in missing.error
    assert missing.raw_output["code"] == "SKILL_NOT_FOUND"
    write_skill(tmp_path / "user-skills", "evidence")
    result = await state.agent.tools["get_skill"].execute("review")
    assert result.success and "review method body" in result.content
    assert state.skill_loader.get_skill("evidence") is not None


@pytest.mark.asyncio
async def test_initialize_catalog_does_not_hide_later_uploads_from_expert_preparation(host, tmp_path):
    initial = await host.initialize(protocol_version=1)
    assert initial.field_meta["skills"] == []
    write_skill(tmp_path / "user-skills", "review")
    response = await host.new_session(cwd=str(tmp_path / "workspace"), expert=expert())
    state = host._sessions[response.sessionId]
    assert (await state.agent.tools["get_skill"].execute("review")).success


@pytest.mark.asyncio
async def test_initialize_does_not_wait_for_first_skill_discovery(host):
    gate = asyncio.Event()
    task = asyncio.create_task(gate.wait())
    host._skill_task = task
    host._skills_loaded = False
    try:
        response = await asyncio.wait_for(host.initialize(protocol_version=1), timeout=0.25)
        assert "skills" not in response.field_meta
        assert not task.done()
    finally:
        gate.set()
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["new_session", "load_session", "resume_session"])
async def test_expert_preparation_never_waits_for_shared_discovery(host, tmp_path, monkeypatch, entry):
    cwd = str(tmp_path / "workspace")
    first = await host.new_session(cwd=cwd)
    gate = asyncio.Event()
    host._skills_loaded = False
    host._skill_task = asyncio.create_task(gate.wait())

    async def unexpected(*args, **kwargs):
        raise AssertionError("Expert preparation refreshed the shared catalog")

    monkeypatch.setattr(host._skill_loader, "avalidate_references", unexpected)
    try:
        params = {} if entry == "new_session" else {"session_id": first.sessionId}
        response = await asyncio.wait_for(getattr(host, entry)(cwd=cwd, **params, expert=expert()), 3)
        session_id = response.sessionId if entry == "new_session" else first.sessionId
        reply = await asyncio.wait_for(host.prompt(
            session_id=session_id, prompt=[{"type": "text", "text": "continue"}],
        ), 3)
        assert reply.stopReason == "end_turn"
        assert not host._skill_task.done()
    finally:
        gate.set()
        await host._skill_task


def test_cold_package_binding_does_not_add_a_duplicate_builtin_root(tmp_path):
    builtin = tmp_path / "builtin"
    write_skill(builtin, "pptx")
    package = write_skill(tmp_path / "package", "pptx")
    loader = SkillLoader(sources=[(builtin, "builtin"), (tmp_path / "user", "user")])
    scoped = loader.with_expert_skill_sources(
        ["pptx"], skill_directories=[package], defer_external=True,
        skill_bindings_by_path={package / "SKILL.md": "pptx"},
    )
    assert scoped.get_skill("pptx").skill_path == package / "SKILL.md"
    assert [s.directory for s in scoped._sources if s.source == "builtin"] == [builtin]
    assert loader.get_skill("pptx") is None


@pytest.fixture
async def wire_client(host):
    from acp.agent.connection import AgentSideConnection
    from acp.client.connection import ClientSideConnection
    from box_agent.acp.stdio_compat import StdioTransport

    local, remote = socket.socketpair()
    client_reader, client_writer = await asyncio.open_connection(sock=local)
    agent_reader, agent_writer = await asyncio.open_connection(sock=remote)
    server = AgentSideConnection(host, StdioTransport(agent_reader, agent_writer))
    host._conn = server
    client = ClientSideConnection(Connection(), StdioTransport(client_reader, client_writer))
    try:
        await client.initialize(protocol_version=1)
        yield client
    finally:
        await client.close()
        await server.close()
        client_writer.close()
        agent_writer.close()
        await asyncio.gather(client_writer.wait_closed(), agent_writer.wait_closed())


@pytest.mark.asyncio
@pytest.mark.parametrize("location", ["local", "cloud"])
async def test_external_scan_cannot_hold_local_skills_or_other_acp_conversations(
    host, tmp_path, monkeypatch, location, wire_client,
):
    monkeypatch.setenv("BOX_AGENT_RUNTIME_LOCATION", location)
    builtin, external = tmp_path / "builtin", tmp_path / "user-skills"
    write_skill(builtin, "slides")
    write_skill(builtin, "pptx")
    package = tmp_path / "package"
    bundled = write_skill(package, "pptx")
    resource = bundled / "template.txt"
    resource.write_text("package template")
    selected = expert("pptx", skillBindings=[{"key": "method", "slug": "pptx", "source": "BUNDLED"}],
                      packageSnapshot={"directory": str(package), "skills": [
                          {"key": "method", "slug": "pptx", "directory": str(bundled)},
                      ]})
    host._base_tools[:], host._skill_loader = create_skill_tools(sources=[(builtin, "builtin"), (external, "user")])
    write_skill(external, "review")
    entered, release = threading.Event(), threading.Event()
    signature = SkillLoader._source_signature

    def blocked_signature(loader, source):
        if source.source == "user" and loader is not host._skill_loader:
            entered.set()
            assert release.wait(15)
        return signature(loader, source)

    monkeypatch.setattr(SkillLoader, "_source_signature", blocked_signature)
    cwd = str(tmp_path / "workspace")

    async def prompt(session_id, text):
        reply = await asyncio.wait_for(wire_client.prompt(
            session_id=session_id, prompt=[{"type": "text", "text": text}],
        ), 3)
        assert reply.stopReason == "end_turn"

    try:
        session = await asyncio.wait_for(wire_client.new_session(cwd=cwd, expert=selected), 3)
        state = host._sessions[session.sessionId]
        await prompt(session.sessionId, "Read https://example.org/test and use /PPTX")
        assert "pptx" in state.explicitly_allowed_skill_names
        await prompt(session.sessionId, "use /SLIDES")
        assert not entered.is_set()
        state.skill_loader.validation_timeout_seconds = 0.2
        reader = state.agent.tools["get_skill"]
        failed = await asyncio.wait_for(reader.execute("review"), 2)
        assert entered.is_set() and not failed.success
        assert failed.raw_output["code"] == "SKILL_VALIDATION_TIMEOUT"
        assert (await reader.execute("slides")).success
        assert (await reader.execute("pptx")).success
        assert state.skill_loader.get_skill("pptx").skill_path == bundled / "SKILL.md"
        assert (await state.agent.tools["list_skills"].execute(query="pptx")).success
        assert state.skill_loader.get_bound_expert_resource("pptx", "template.txt") == resource
        await prompt(session.sessionId, "continue")
        second = await asyncio.wait_for(wire_client.new_session(cwd=cwd), 3)
        await prompt(second.sessionId, "continue")
        assert not state.skill_loader._validation_task.done()
        (bundled / "SKILL.md").unlink()
        assert state.skill_loader.get_trusted_skill_resource("pptx", "template.txt") is None
        release.set()
        await asyncio.wait_for(asyncio.shield(state.skill_loader._validation_task), 2)
        assert (await reader.execute("review")).success
    finally:
        release.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("team", [False, True])
async def test_missing_skill_returns_to_model_and_another_skill_runs_in_same_turn(
    host, tmp_path, monkeypatch, team, wire_client,
):
    monkeypatch.setenv("BOX_AGENT_RUNTIME_LOCATION", "cloud")
    write_skill(tmp_path / "user-skills", "alternate")
    calls = []

    class ReadThenContinue:
        async def generate_stream(self, messages, tools, **kwargs):
            calls.append([m.content for m in messages if m.role == "tool"])
            if len(calls) <= 2:
                name = "review" if len(calls) == 1 else "alternate"
                yield StreamEvent(type="finish", finish_reason="tool", tool_calls=[ToolCall(
                    id=f"read-{name}", type="function",
                    function=FunctionCall(name="get_skill", arguments={"skill_name": name}),
                )])
            else:
                yield StreamEvent(type="text", delta="done")
                yield StreamEvent(type="finish", finish_reason="stop")

    host._config.agent.max_steps = 4
    host._llm = ReadThenContinue()
    profile = expert(skillBindings=[{"slug": "review", "source": "BUILTIN"}])
    selection = {"expertTeam": {"id": "team", "name": "Team", "members": [profile]}} if team else {"expert": profile}
    response = await wire_client.new_session(cwd=str(tmp_path / "workspace"), **selection)
    result = await wire_client.prompt(session_id=response.sessionId, prompt=[{"type": "text", "text": "review"}])
    assert result.stopReason == "end_turn"
    assert "Use get_skill directly" in host._sessions[response.sessionId].agent.system_prompt
    assert len(calls) == 3
    assert "review" in str(calls[1]) and "not found" in str(calls[1])
    assert "alternate method body" in str(calls[2])


@pytest.mark.asyncio
@pytest.mark.parametrize("team", [False, True])
@pytest.mark.parametrize("child", [False, True])
async def test_cloud_missing_skill_only_fails_read_then_upload_in_same_session(
    host, tmp_path, monkeypatch, team, child, wire_client,
):
    monkeypatch.setenv("BOX_AGENT_RUNTIME_LOCATION", "cloud")
    root = tmp_path / "user-skills"
    if child:
        write_skill(root, "review", required=["evidence"])
    profile = expert()
    selection = {"expertTeam": {"id": "editors", "name": "Editors",
                                "leader": {"id": "lead", "name": "Lead"},
                                "members": [profile]}} if team else {"expert": profile}
    cwd = str(tmp_path / "workspace")
    response = await wire_client.new_session(cwd=cwd, **selection)
    state = host._sessions[response.sessionId]
    reader = state.agent.tools["get_skill"]
    missing = await reader.execute("review")
    assert not missing.success and missing.raw_output["code"] == "SKILL_NOT_FOUND"
    name = "evidence" if child else "review"
    assert name in missing.error
    reply = await wire_client.prompt(session_id=response.sessionId, prompt=[{"type": "text", "text": "continue"}])
    assert reply.stopReason == "end_turn"
    write_skill(root, name)
    assert (await reader.execute("review")).success
    assert host._sessions[response.sessionId] is state


@pytest.mark.asyncio
@pytest.mark.parametrize("location", ["local", "cloud"])
@pytest.mark.parametrize("team", [False, True])
async def test_desktop_plugin_activation_matches_ordinary_session(
    host, tmp_path, monkeypatch, location, team, wire_client,
):
    from box_agent.plugins import installed
    from box_agent.plugins.desktop_components import SKILLS
    from tests.test_managed_plugin_loading import install_builtin

    monkeypatch.setenv("BOX_AGENT_RUNTIME_LOCATION", location)
    home = tmp_path / "profile"
    monkeypatch.setenv("BOX_AGENT_VIDEO_RUNTIME_READY", "1")
    for component, methods in SKILLS.items():
        install_builtin(home, component, methods)
    names = [name for methods in SKILLS.values() for name in methods]
    with installed.builtin_change(home, "browser", enabled=False):
        pass
    host._base_tools[:], host._skill_loader = create_skill_tools(
        sources=[(home / "plugins/packages", "plugin"), (tmp_path / "user-skills", "user")],
    )
    profile = expert(defaultSkills=names, requiredSkills=names,
                     skillBindings=[{"slug": name, "source": "BUILTIN"} for name in names])
    selection = {"expertTeam": {"id": "team", "name": "Team",
                                "leader": {"id": "lead", "name": "Lead"},
                                "members": [profile]}} if team else {"expert": profile}
    cwd = str(tmp_path / "workspace")
    with installed.builtin_change(home, "browser", enabled=True):
        pass
    # A previously published plugin and a newly enabled one must both skip session-time scans.
    def reject_user_scan(loader, source):
        if source.source == "user":
            raise AssertionError("Session creation scanned unrelated user skills")
        return signature(loader, source)

    signature = SkillLoader._source_signature
    with monkeypatch.context() as patch:
        patch.setattr(SkillLoader, "_source_signature", reject_user_scan)
        response = await wire_client.new_session(cwd=cwd, **selection)
    ordinary = await wire_client.new_session(cwd=cwd)
    readers = [host._sessions[r.sessionId].agent.tools["get_skill"] for r in (response, ordinary)]
    for reader in readers:
        for name in names:
            result = await reader.execute(name)
            assert result.success and "Body" in result.content, result.error
    for enabled in (False, True):
        with installed.builtin_change(home, "browser", enabled=enabled):
            pass
        for reader in readers:
            result = await reader.execute("browser-use")
            assert result.success is enabled, result.error
            if enabled:
                assert "Body" in result.content
            else:
                assert "Body" not in (result.content or "")


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["user", "builtin", "plugin"])
@pytest.mark.parametrize("binding", ["BUILTIN", "MARKET", "TOOL", "unknown", None])
async def test_skill_hints_leave_normal_lookup_unchanged(host, tmp_path, monkeypatch, source, binding):
    monkeypatch.setenv("BOX_AGENT_RUNTIME_LOCATION", "cloud")
    root = tmp_path / "methods"
    write_skill(root, "review")
    host._base_tools[:], host._skill_loader = create_skill_tools(sources=[(root, source)])
    hints = [{"slug": "review", "source": binding}] if binding else [
        {"slug": "review", "source": "MARKET", "skillId": []},
        {"slug": "review", "source": "TOOL"},
    ]
    for selection in ({}, {"expert": expert(skillBindings=hints)}):
        response = await host.new_session(cwd=str(tmp_path / "workspace"), **selection)
        state = host._sessions[response.sessionId]
        assert "review" not in state.agent.tools
        read = await state.agent.tools["get_skill"].execute("review")
        assert read.success and "review method body" in read.content
        assert state.skill_loader.get_skill("review").source == source


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["load_session", "resume_session"])
async def test_cloud_restore_does_not_require_missing_user_skill(host, tmp_path, monkeypatch, entry):
    monkeypatch.setenv("BOX_AGENT_RUNTIME_LOCATION", "cloud")
    cwd = str(tmp_path / "workspace")
    first = await host.new_session(cwd=cwd)
    await getattr(host, entry)(cwd=cwd, session_id=first.sessionId, expert=expert())
    state = host._sessions[first.sessionId]
    missing = await state.agent.tools["get_skill"].execute("review")
    assert not missing.success and missing.raw_output["code"] == "SKILL_NOT_FOUND"
    reply = await host.prompt(session_id=first.sessionId, prompt=[{"type": "text", "text": "continue"}])
    assert reply.stopReason == "end_turn"


@pytest.mark.asyncio
@pytest.mark.parametrize("location", ["local", "cloud"])
async def test_builtin_hint_keeps_ordinary_precedence_after_refresh(host, tmp_path, monkeypatch, location):
    monkeypatch.setenv("BOX_AGENT_RUNTIME_LOCATION", location)
    user, builtin = tmp_path / "user-skills", tmp_path / "builtin"
    write_skill(user, "review")
    method = write_skill(builtin, "review") / "SKILL.md"
    method.write_text(method.read_text().replace("review method body", "OFFICIAL_REVIEW"))
    host._base_tools[:], host._skill_loader = create_skill_tools(sources=[(user, "user"), (builtin, "builtin")])
    selected = expert(skillBindings=[{"slug": "review", "source": "BUILTIN"}], optionalSkills=["absent"])
    response = await host.new_session(cwd=str(tmp_path / "workspace"), expert=selected)
    state = host._sessions[response.sessionId]
    for refresh in (False, True):
        if refresh:
            await state.skill_loader.areload()
        read = await state.agent.tools["get_skill"].execute("review")
        assert read.success and "OFFICIAL_REVIEW" not in read.content
        assert state.skill_loader.get_skill("review").source == "user"
        assert host._skill_loader.get_skill("review").source == "user"


@pytest.mark.asyncio
async def test_ordinary_empty_sessions_do_not_force_expert_refresh(host, tmp_path, monkeypatch):
    validate = host._skill_loader.avalidate_references
    calls = []

    async def record(names, **kwargs):
        calls.append((names, kwargs.get("allow_stale")))
        return await validate(names, **kwargs)

    monkeypatch.setattr(host._skill_loader, "avalidate_references", record)
    response = await host.new_session(cwd=str(tmp_path / "workspace"))
    assert host._sessions[response.sessionId].expert_context is None
    # Main skips source validation when there are no restored Skill references.
    # Ordinary sessions must not gain the strict expert-preparation refresh.
    assert calls == []


@pytest.mark.parametrize("child_state", ["missing", "disabled", "broken", "cycle"])
@pytest.mark.asyncio
async def test_transitive_dependency_errors_are_tool_results(tmp_path, child_state):
    write_skill(tmp_path, "review", required=["evidence"])
    settings = tmp_path / "skill-settings.json"
    if child_state != "missing":
        write_skill(tmp_path, "evidence", broken=child_state == "broken",
                    required=["review"] if child_state == "cycle" else [])
    if child_state == "disabled":
        settings.write_text(json.dumps({"disabledSkillNames": ["evidence"]}))
    loader = SkillLoader(sources=[(tmp_path, "user")], skill_settings_path=settings)
    loader.discover_skills()
    result = await GetSkillTool(loader).execute("review")
    assert not result.success
    code = {"missing": "SKILL_NOT_FOUND", "disabled": "SKILL_DISABLED",
            "broken": "SKILL_BROKEN", "cycle": "SKILL_DEPENDENCY_CYCLE"}[child_state]
    assert result.raw_output["code"] == code
    assert not result.content


@pytest.mark.asyncio
@pytest.mark.parametrize("location", ["local", "cloud"])
@pytest.mark.parametrize("binding, child", [
    ("BUILTIN", False),
    (None, False),
    (None, True),
])
async def test_expert_skill_survives_discovery_and_refresh(
    host, tmp_path, monkeypatch, location, binding, child,
):
    monkeypatch.setenv("BOX_AGENT_RUNTIME_LOCATION", location)
    user, builtin = tmp_path / "user-skills", tmp_path / "builtin"
    for root, version in ((builtin, "1.0"), (user, "2.0")):
        path = write_skill(root, "review", required=["missing"] if root == user and child else []) / "SKILL.md"
        path.write_text(path.read_text().replace("name:", f"version: {version}\nname:") + f"BODY_{version}")
    # Recommended methods ship on disk but are absent from the ordinary catalog.
    (builtin / "_manifest.json").write_text('{"skills":[]}')
    tools, shared = create_skill_tools(sources=[(user, "user"), (builtin, "builtin")], defer_discovery=True)
    host._base_tools[:], host._skill_loader = tools, shared
    selected = expert(skillBindings=[{"slug": "review", "source": binding}] if binding else [])
    for cold in (True, False):
        response = await host.new_session(cwd=str(tmp_path / "workspace"), expert=selected)
        state = host._sessions[response.sessionId]
        if cold:
            shared.discover_skills()
        for refresh in (False, True):
            if refresh:
                await state.skill_loader.areload()
            read = await state.agent.tools["get_skill"].execute("review")
            if child:
                assert not read.success and read.raw_output["code"] == "SKILL_NOT_FOUND"
                assert "missing" in read.error
            else:
                assert read.success and "BODY_2.0" in read.content
            assert state.skill_loader.get_skill("review").source == "user"
            assert shared.get_skill("review").source == "user"


@pytest.mark.asyncio
@pytest.mark.parametrize("team", [False, True])
@pytest.mark.parametrize("change", ["deleted", "updated", "dependency_deleted"])
async def test_first_read_refreshes_external_skills_from_shared_catalog(
    host, tmp_path, monkeypatch, team, change,
):
    monkeypatch.setenv("BOX_AGENT_RUNTIME_LOCATION", "cloud")
    user = tmp_path / "user-skills"
    builtin = tmp_path / "builtin"
    if change == "dependency_deleted":
        write_skill(builtin, "review", required=["evidence"])
        path = write_skill(user, "evidence") / "SKILL.md"
    else:
        path = write_skill(user, "review") / "SKILL.md"
    host._base_tools[:], host._skill_loader = create_skill_tools(
        sources=[(user, "user"), (builtin, "builtin")],
    )
    assert host._skill_loader.get_skill(path.parent.name) is not None
    if change == "updated":
        path.write_text(path.read_text() + "UPDATED_BODY")
    else:
        path.unlink()

    selection = {"expertTeam": {"id": "editors", "name": "Editors", "members": [expert()]}} if team else {
        "expert": expert(),
    }
    response = await host.new_session(cwd=str(tmp_path / "workspace"), **selection)
    reader = host._sessions[response.sessionId].agent.tools["get_skill"]
    result = await reader.execute("review")
    if change == "updated":
        assert result.success and "UPDATED_BODY" in result.content
    else:
        assert not result.success and result.raw_output["code"] == "SKILL_NOT_FOUND"
        assert path.parent.name in result.error
        write_skill(user, path.parent.name)
        assert (await reader.execute("review")).success


@pytest.mark.asyncio
async def test_cloud_expert_reuses_catalog_until_refresh(host, tmp_path, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_RUNTIME_LOCATION", "cloud")
    builtin = tmp_path / "builtin"
    path = write_skill(builtin, "review") / "SKILL.md"
    host._base_tools[:], host._skill_loader = create_skill_tools(
        sources=[(tmp_path / "user-skills", "user"), (builtin, "builtin")],
    )
    path.write_text(path.read_text() + "UPDATED_BODY")
    selected = expert(skillBindings=[{"slug": "review", "source": "BUILTIN"}])
    session = await host.new_session(cwd=str(tmp_path / "workspace"), expert=selected)
    state = host._sessions[session.sessionId]
    first = await state.agent.tools["get_skill"].execute("review")
    assert first.success and "UPDATED_BODY" not in first.content
    await state.skill_loader.areload()
    read = await host._sessions[session.sessionId].agent.tools["get_skill"].execute("review")
    assert read.success and "UPDATED_BODY" in read.content


@pytest.mark.asyncio
async def test_cloud_builtin_remains_readable_while_user_catalog_stalls(host, tmp_path, monkeypatch):
    monkeypatch.setenv("BOX_AGENT_RUNTIME_LOCATION", "cloud")
    builtin = tmp_path / "builtin"
    write_skill(builtin, "review")
    host._base_tools[:], host._skill_loader = create_skill_tools(
        sources=[(tmp_path / "user-skills", "user"), (builtin, "builtin")], defer_discovery=True,
    )
    release = threading.Event()
    original = SkillLoader._source_signature

    def blocked(loader, source):
        if source.source == "user":
            assert release.wait(5)
        return original(loader, source)

    monkeypatch.setattr(SkillLoader, "_source_signature", blocked)
    try:
        session = await asyncio.wait_for(host.new_session(cwd=str(tmp_path / "workspace"), expert=expert()), 2)
        state = host._sessions[session.sessionId]
        state.skill_loader.validation_timeout_seconds = 0.1
        read = await asyncio.wait_for(state.agent.tools["get_skill"].execute("review"), 1)
        assert read.success and "review method body" in read.content
    finally:
        release.set()
