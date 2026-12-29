"""Connector receipts select exactly one immutable Skill version for the Agent."""

import json
from pathlib import Path

import pytest

from box_agent.tools.skill_catalog_tool import ListSkillsTool
from box_agent.tools.skill_loader import SkillLoader
from box_agent.tools.skill_tool import GetSkillTool


@pytest.mark.asyncio
async def test_connector_name_reads_current_revision_when_a_regular_skill_shares_its_name(tmp_path):
    root = tmp_path / "connectors" / "skills"
    receipt = root / ".installations" / "tencent-meeting.json"
    receipt.parent.mkdir(parents=True)
    folder = "connector-tencent-meeting"
    revision = "v-2.0-" + "a" * 32
    old = root / folder / "connector-guide" / "SKILL.md"
    new = root.parent / "skill-versions" / folder / revision / "connector-guide" / "SKILL.md"
    regular = tmp_path / "user" / "meeting-guide" / "SKILL.md"
    for file, body in [(regular, "PERSONAL"), (old, "PACKAGE_V1"), (new, "PACKAGE_V2")]:
        file.parent.mkdir(parents=True)
        file.write_text(f"---\nname: meeting-guide\ndescription: Meetings\n---\n{body}", encoding="utf-8")
    loader = SkillLoader(sources=[(regular.parent.parent, "user"), (root, "connector")])
    listing, reader = ListSkillsTool(loader), GetSkillTool(loader)
    rows = (await listing.invoke({"query": "meeting-guide"})).raw_output["skills"]
    personal, package = [row["skill_name"] for row in rows]
    assert (personal, package) == ("meeting-guide", "connector:tencent-meeting:meeting-guide")
    assert loader.list_skills() == [personal, package]
    assert "PACKAGE_V1" in (await reader.invoke({"skill_name": package})).content
    receipt.write_text(json.dumps({"connectorId": "tencent-meeting", "entries": [
        {"scope": "connector", "directory": folder, "revision": revision}
    ]}))
    assert "PACKAGE_V1" in (await reader.invoke({"skill_name": package})).content
    await loader.areload()
    assert "PACKAGE_V2" in (await reader.invoke({"skill_name": package})).content
    assert "PERSONAL" in (await reader.invoke({"skill_name": personal})).content
    denied = GetSkillTool(loader, blocked_skill_names={"meeting-guide"})
    assert not (await denied.invoke({"skill_name": package})).success
    scoped = GetSkillTool(loader, allowed_skill_names=frozenset({personal}))
    assert not (await scoped.invoke({"skill_name": package})).success
    selected = GetSkillTool(loader, skill_access_filter=lambda skill: skill.source != "connector")
    assert not (await selected.invoke({"skill_name": package})).success

    # ACP grants the selector returned by the catalog, including its connector owner.
    from box_agent.acp import _connector_skill_is_granted

    grants = {personal, "connector:other:meeting-guide"}

    def allowed(skill):
        return _connector_skill_is_granted(skill, grants)

    scoped_reader = GetSkillTool(loader, skill_access_filter=allowed)
    scoped_list = ListSkillsTool(loader, skill_access_filter=allowed)
    assert not (await scoped_reader.invoke({"skill_name": package})).success
    grants.clear()
    grants.add(package)
    visible = (await scoped_list.invoke({"query": "meeting-guide"})).raw_output["skills"]
    assert any(row["skill_name"] == package and row["available"] for row in visible)
    assert "PACKAGE_V2" in (await scoped_reader.invoke({"skill_name": package})).content
    assert "PERSONAL" in (await scoped_reader.invoke({"skill_name": personal})).content


def test_same_name_connector_selectors_share_neither_rows_nor_grants(tmp_path):
    root = tmp_path / "skills"
    for owner in ("first", "second"):
        directory = root / f"connector-{owner}" / "guide"
        directory.mkdir(parents=True)
        directory.joinpath("SKILL.md").write_text(
            f"---\nname: guide\ndescription: Reference guide {owner}\n---\n{owner}", encoding="utf-8"
        )
    loader = SkillLoader(sources=[(root, "connector")])
    loader.discover_skills()
    names = [skill.name for skill in loader.filter_by_query("guide", max_skills=2)]
    assert set(names) == {"connector:first:guide", "connector:second:guide"}
    for owner in ("first", "second"):
        assert [skill.name for skill in loader.filter_by_query(owner)] == [f"connector:{owner}:guide"]
    reader = GetSkillTool(loader, skill_access_filter=lambda skill: skill.name == names[0])
    assert reader.check_access(names[0]) is None
    assert reader.check_access(names[1]) is not None


@pytest.mark.parametrize("active", ["first", "second"])
def test_disabled_connector_does_not_hide_another_owners_enabled_method(tmp_path, active):
    root = tmp_path / "skills"
    for owner in ("first", "second"):
        folder = root / f"connector-{owner}"
        folder.mkdir(parents=True)
        disabled = "disable: true\n" if owner != active else ""
        (folder / "SKILL.md").write_text(
            f"---\nname: guide\ndescription: Guide\n{disabled}---\n{owner}", encoding="utf-8"
        )
    loader = SkillLoader(sources=[(root, "connector")])
    loader.discover_skills()
    for include_disabled in (False, True):
        assert loader.get_skill("guide", include_disabled=include_disabled).owner_id == active
    assert loader.get_skill(f"connector:{active}:guide") is not None
    disabled = "first" if active == "second" else "second"
    assert loader.get_skill(f"connector:{disabled}:guide") is None
    assert loader.get_skill(f"connector:{disabled}:guide", include_disabled=True).disabled


def test_switching_receipts_reloads_only_the_published_version(tmp_path: Path) -> None:
    root = tmp_path / "skills"
    receipts = root / ".installations"
    receipts.mkdir(parents=True)
    legacy = root / "connector-kdocs" / "kdocs" / "SKILL.md"
    revision = "v-2.0.0-" + "a" * 32
    current = tmp_path / "skill-versions" / "connector-kdocs" / revision / "kdocs" / "SKILL.md"
    for file, version in [(legacy, "v1"), (current, "v2")]:
        file.parent.mkdir(parents=True)
        file.write_text(f"---\nname: kdocs\ndescription: Docs\n---\n{version}", encoding="utf-8")
    loader = SkillLoader(sources=[(root, "connector")])
    loader.discover_skills()
    assert loader.get_skill("kdocs").skill_path == legacy

    receipt = receipts / "kdocs.json"
    entry = {"scope": "connector", "directory": "connector-kdocs", "revision": revision}
    receipt.write_text(json.dumps({"connectorId": "kdocs", "entries": [entry]}), encoding="utf-8")
    loader.maybe_reload()
    skill = loader.get_skill("kdocs")
    assert (skill.skill_path, skill.owner_id) == (current, "kdocs")
    assert "v2" in skill.content
    assert "v1" in legacy.read_text(encoding="utf-8")

    # Even a broken or retired publication cannot silently resurrect the v1 directory.
    invalid_path = {**entry, "revision": "../../outside"}
    for bad in [
        b"{",
        json.dumps({"connectorId": "kdocs", "entries": [invalid_path]}).encode(),
        json.dumps({"connectorId": "kdocs", "entries": [entry, entry]}).encode(),
        b'{"connectorId":"kdocs","entries":[]}',
    ]:
        receipt.write_bytes(bad)
        loader.maybe_reload()
        assert loader.get_skill("kdocs") is None
