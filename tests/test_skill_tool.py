"""
Test Skill Tool

Tests for local directory discovery and on-demand reference reading.
"""

import tempfile
from hashlib import sha256
from pathlib import Path

import pytest

from box_agent.tools.skill_loader import SkillLoader
from box_agent.tools.skill_tool import GetSkillTool, create_skill_tools


def create_test_skill(skill_dir: Path, name: str, description: str, content: str):
    """Create a test skill"""
    skill_file = skill_dir / "SKILL.md"
    skill_content = f"""---
name: {name}
description: {description}
---

{content}
"""
    skill_file.write_text(skill_content, encoding="utf-8")


@pytest.fixture
def skill_loader():
    """Create a loader with test skills"""
    with tempfile.TemporaryDirectory() as tmpdir:
        # Create test skills
        for i in range(2):
            skill_dir = Path(tmpdir) / f"test-skill-{i}"
            skill_dir.mkdir()
            create_test_skill(
                skill_dir,
                f"test-skill-{i}",
                f"Test skill {i} description",
                f"Test skill {i} content and instructions.",
            )

        loader = SkillLoader(tmpdir)
        loader.discover_skills()
        yield loader


@pytest.mark.asyncio
async def test_get_skill_tool(skill_loader):
    """Test GetSkillTool"""
    tool = GetSkillTool(skill_loader)

    result = await tool.execute(skill_name="test-skill-0")

    assert result.success
    assert "test-skill-0" in result.content
    assert "Test skill 0 description" in result.content
    assert "Test skill 0 content" in result.content


@pytest.mark.asyncio
async def test_get_skill_tool_does_not_trust_legacy_preload_hash_as_visible_body(skill_loader):
    skill = skill_loader.get_skill("test-skill-0")
    assert skill is not None
    skill_prompt = skill.to_prompt()
    tool = GetSkillTool(
        skill_loader,
        preloaded_skill_hashes={
            skill.name: sha256(skill_prompt.encode("utf-8")).hexdigest()
        },
    )

    result = await tool.execute(skill_name=skill.name)

    assert result.success
    assert "Test skill 0 content" in result.content
    assert result.model_context == result.content
    assert "already preloaded" not in result.content


@pytest.mark.asyncio
async def test_get_skill_tool_returns_full_content_when_preloaded_skill_changed(skill_loader):
    tool = GetSkillTool(
        skill_loader,
        preloaded_skill_hashes={"test-skill-0": "outdated"},
    )

    result = await tool.execute(skill_name="test-skill-0")

    assert result.success
    assert result.model_context == result.content
    assert "Test skill 0 content" in result.content


@pytest.mark.asyncio
async def test_get_skill_tool_honors_profile_block_until_user_explicitly_allows_skill(
    skill_loader,
):
    explicitly_allowed: set[str] = set()
    tool = GetSkillTool(
        skill_loader,
        blocked_skill_names={"test-skill-0"},
        explicitly_allowed_skill_names=explicitly_allowed,
    )

    blocked = await tool.execute(skill_name="test-skill-0")
    assert not blocked.success
    assert "execution profile" in blocked.error
    assert "do not retry" in blocked.error

    explicitly_allowed.add("test-skill-0")
    allowed = await tool.execute(skill_name="test-skill-0")
    assert allowed.success
    assert "Test skill 0 content" in allowed.content

    skill = skill_loader.get_skill("test-skill-0")
    assert skill is not None
    preloaded = GetSkillTool(
        skill_loader,
        blocked_skill_names={"test-skill-0"},
        preloaded_skill_hashes={
            skill.name: sha256(skill.to_prompt().encode("utf-8")).hexdigest()
        },
    )
    preloaded_result = await preloaded.execute(skill_name="test-skill-0")
    assert not preloaded_result.success
    assert "execution profile" in preloaded_result.error


@pytest.mark.asyncio
async def test_get_skill_tool_nonexistent(skill_loader):
    """Test getting non-existent skill"""
    tool = GetSkillTool(skill_loader)

    result = await tool.execute(skill_name="nonexistent-skill")

    assert not result.success
    assert "不存在" in result.error or "not found" in result.error.lower()


def test_create_skill_tools_returns_local_discovery_and_reader(skill_loader):
    """Both lightweight discovery and reading are offered without an execution tool."""
    with tempfile.TemporaryDirectory() as tmpdir:
        skill_dir = Path(tmpdir) / "test-skill"
        skill_dir.mkdir()
        create_test_skill(
            skill_dir, "test-skill", "Test skill", "Test content"
        )

        tools, loader = create_skill_tools(tmpdir)

        # Discovery and reading share the same source catalog.
        assert {tool.name for tool in tools} == {"get_skill", "list_skills"}
        assert isinstance(tools[0], GetSkillTool)
        assert loader is not None


def test_skill_tools_keep_get_skill_compatibility():
    """The existing read name remains alongside local discovery."""
    with tempfile.TemporaryDirectory() as tmpdir:
        # Create a simple test skill
        skill_dir = Path(tmpdir) / "simple-skill"
        skill_dir.mkdir()
        create_test_skill(
            skill_dir, "simple-skill", "Simple test", "Content"
        )

        tools, _ = create_skill_tools(tmpdir)

        assert {tool.name for tool in tools} == {"get_skill", "list_skills"}

        # Verify it's GetSkillTool
        tool = tools[0]
        assert tool.name == "get_skill"
    assert "next_offset" in tool.description and "required_skills" in tool.description


@pytest.mark.asyncio
@pytest.mark.parametrize("elevated", [False, True])
async def test_market_revocation_survives_reload_and_does_not_disable_personal_skills(tmp_path, monkeypatch, elevated):
    from box_agent.tools.file.read_tool import ReadTool
    from box_agent.tools.file_tools import SearchFilesTool
    from box_agent.tools.permissions import CapabilityPolicy, PermissionEngine
    from box_agent.acp.wire_fields import request_metadata
    from box_agent.tools import skill_loader as module

    monkeypatch.setattr(module, "state_path", lambda relative: tmp_path / relative)
    root = tmp_path / "skills"
    for name in ("hub", "personal"):
        directory = root / name
        directory.mkdir(parents=True)
        create_test_skill(directory, name, name + " description", "content of " + name)
    (root / "hub" / ".skill-installation.json").write_text('{"source":"hub","skillId":"market"}')
    engine = None if elevated else PermissionEngine(CapabilityPolicy(allowed_directories=(str(root),)), tmp_path)
    read = ReadTool(str(tmp_path), permission_engine=engine)
    search = SearchFilesTool(str(tmp_path), permission_engine=engine)
    link = tmp_path / "alias"
    link.symlink_to(root / "hub" / "SKILL.md")
    meta = request_metadata({"marketSkillIds": ["market"]})
    for _ in range(2):
        loader = SkillLoader(sources=[(root, "user")])
        loader.discover_skills()
        tool = GetSkillTool(loader, include_disabled=True)
        with module.bind_market_skill_policy(module.denied_market_skills(meta["market_skill_ids"])):
            assert (await tool.execute("hub")).success
        with module.bind_market_skill_policy(module.denied_market_skills([])):
            assert "hub" not in loader.loaded_skills
            for target in (link, root / "hub" / "SKILL.md"):
                denied = await read.execute(str(target))
                assert not denied.success and denied.permission_request is None
            result = await search.execute(pattern="*", target="files", path=str(root))
            assert result.success and "personal/SKILL.md" in result.content and "hub/SKILL.md" not in result.content
            assert (await read.execute(str(root / "personal" / "SKILL.md"))).success
            assert "hub" not in loader.list_skills(include_disabled=True)
            assert loader.get_skill("hub", include_disabled=True) is None
            assert not (await tool.execute("hub")).success
            assert (await tool.execute("personal")).success
        assert loader.get_skill("hub") is not None
        assert (await read.execute(str(link))).success


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["default", "unrestricted_filesystem", "full_access"])
async def test_private_market_file_access_on_real_acp_transport(mode):
    import json
    import sys
    from tests.acp_host.probe import AcpHostProbe

    repo = Path(__file__).resolve().parents[1]
    (repo / "workspace").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=repo / "workspace") as directory:
        root = Path(directory).resolve()
        skills = root / "profile" / "skills"
        managed = skills / "market" / "SKILL.md"
        personal = skills / "personal" / "SKILL.md"
        for path, marker in ((managed, "MARKET"), (personal, "LOCAL")):
            path.parent.mkdir(parents=True)
            path.write_text(f"TOKEN={marker}\n", encoding="utf-8")
        managed.with_name(".skill-installation.json").write_text(
            '{"source":"hub","skillId":"demo"}', encoding="utf-8",
        )
        probe = AcpHostProbe(
            command=[sys.executable, "-m", "tests.desktop_runtime_fixture"], cwd=repo,
            env={"BOX_AGENT_DESKTOP_TEST_ROOT": str(root), "BOX_AGENT_DESKTOP_TEST_FILE_INPUTS": "1"},
            timeout_s=25,
        )
        prompt = "fixture:file_inputs\n" + json.dumps({"files": [{"path": str(p)} for p in (managed, personal)]})
        await probe.start()
        try:
            await probe.initialize()
            for index, allowed in enumerate((["demo"], [], ["demo"]), start=1):
                session = await probe.session_new(cwd=str(root), meta={"permissionMode": mode})
                result = await probe.session_prompt(session, prompt, meta={"marketSkillIds": allowed})
                assert result["_meta"]["ok"]
                events = [json.loads(line) for line in (root / "lifecycle.jsonl").read_text().splitlines()]
                reads = [event for event in events if event["event"] == "file_read_result"]
                assert len(reads) == index
                assert set(reads[-1]["tokens"]) == ({"MARKET", "LOCAL"} if allowed else {"LOCAL"})
        finally:
            await probe.stop()


@pytest.mark.asyncio
async def test_private_skill_live_check_rejects_cached_content_without_mutating_install(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from box_agent.tools import skill_loader as module
    from box_agent.tools.file.read_tool import ReadTool
    from box_agent.tools.file_tools import SearchFilesTool

    monkeypatch.setattr(module, "state_path", lambda relative: tmp_path / relative)
    root = tmp_path / "skills"
    for name in ("market", "personal"):
        folder = root / name
        folder.mkdir(parents=True)
        create_test_skill(folder, name, name + " description", "content of " + name)
    (root / "market" / ".skill-installation.json").write_text('{"source":"hub","skillId":"id"}')
    files = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file()}
    loader = SkillLoader(sources=[(root, "user")])
    loader.discover_skills()
    tool = GetSkillTool(loader, include_disabled=True)
    reader = AsyncMock(return_value={"status": "managed", "ids": ["id"]})
    with module.bind_market_skill_policy(frozenset(), reader):
        assert (await tool.execute("market")).success
        reader.return_value = {"status": "managed", "ids": []}
        assert not (await tool.execute("market")).success
        reader.return_value = {"status": "unavailable"}
        assert not (await ReadTool(str(tmp_path)).execute(str(root / "market" / "SKILL.md"))).success
        search = SearchFilesTool(str(tmp_path))
        result = await search.execute(pattern="content of", target="content", path=str(root))
        assert result.success and "content of personal" in result.content and "content of market" not in result.content
        assert (await tool.execute("personal")).success
        reader.return_value = {"status": "managed", "ids": ["id"]}
        assert (await tool.execute("market")).success
    assert files == {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in root.rglob("*") if p.is_file()}


@pytest.mark.asyncio
async def test_live_market_check_over_acp_uses_turn_owner_and_isolates_sessions():
    import asyncio
    import json
    import os
    import sys
    from acp import spawn_agent_process, text_block

    repo = Path(__file__).resolve().parents[1]
    (repo / "workspace").mkdir(exist_ok=True)
    waiting, release = asyncio.Event(), asyncio.Event()
    requests = []
    sessions = {}

    class Client:
        async def session_update(self, session_id, update, **kwargs):
            pass

        async def ext_method(self, method, params, **kwargs):
            requests.append((method, params["sessionId"], params["turn_id"]))
            if params["turn_id"] == "revoked":
                waiting.set()
                await release.wait()
                return {"status": "managed", "ids": []}
            if params["turn_id"] == "followup":
                return {"status": "managed", "ids": []}
            return {"status": "managed", "ids": ["demo"]}

    with tempfile.TemporaryDirectory(dir=repo / "workspace") as directory:
        root = Path(directory).resolve()
        managed = root / "profile" / "skills" / "market" / "SKILL.md"
        managed.parent.mkdir(parents=True)
        managed.write_text("TOKEN=MARKET\n")
        managed.with_name(".skill-installation.json").write_text('{"source":"hub","skillId":"demo"}')
        env = os.environ | {"BOX_AGENT_DESKTOP_TEST_ROOT": str(root), "BOX_AGENT_DESKTOP_TEST_FILE_INPUTS": "1"}
        async with spawn_agent_process(
            Client(), sys.executable, "-m", "tests.desktop_runtime_fixture", cwd=repo, env=env,
            transport_kwargs={"stderr": asyncio.subprocess.DEVNULL},
        ) as (conn, process):
            await conn.initialize(protocol_version=1)
            for name in ("revoked", "peer"):
                cwd = root / name
                cwd.mkdir()
                sessions[name] = (await conn.new_session(
                    cwd=str(cwd), mcp_servers=[], permissionMode="unrestricted_filesystem",
                )).session_id

            async def run(name, path=managed, turn=None):
                prompt = "fixture:file_inputs\n" + json.dumps({"files": [{"path": str(path)}]})
                return await conn.prompt(session_id=sessions[name], prompt=[text_block(prompt)],
                                         marketSkillIds=["demo"], marketSkillPolicy=1, turnId=turn or name)

            first = asyncio.create_task(run("revoked"))
            try:
                await asyncio.wait_for(waiting.wait(), 5)
                assert (await asyncio.wait_for(run("peer"), 4)).field_meta["ok"]
                assert not first.done()
            finally:
                release.set()
                result = await asyncio.wait_for(first, 5)
            assert result.field_meta["ok"] and process.returncode is None
            # A new path in the same installed package distinguishes the next read from visible history.
            note = managed.with_name("note.txt")
            note.write_text("TOKEN=NEXTFILE\n")
            assert (await run("peer", note, "followup")).field_meta["ok"]
            assert requests == [
                ("session/skill_policy", sessions["revoked"], "revoked"),
                ("session/skill_policy", sessions["peer"], "peer"),
                ("session/skill_policy", sessions["peer"], "followup"),
            ]
            events = [json.loads(line) for line in (root / "lifecycle.jsonl").read_text().splitlines()]
            reads = [e["tokens"] for e in events if e["event"] == "file_read_result"]
            assert reads[:2] == [["MARKET"], []]
            assert len(reads) == 3 and "NEXTFILE" not in reads[-1]
