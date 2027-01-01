"""Expert declarations guide the Agent without changing ordinary Skill access."""
import json
from pathlib import Path

import pytest

from box_agent.experts import ExpertSessionContext
from box_agent.tools.skill_loader import RESERVED_BUILTIN_SKILL_NAMES, SkillLoader
from box_agent.tools.skill_tool import GetSkillTool


def _write_skill(root: Path, name="review", *, body="Use the review method."):
    directory = root / name
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Expert dependency test method\n---\n{body}\n",
        encoding="utf-8",
    )
    return directory


def _loader(*sources, settings=None):
    loader = SkillLoader(sources=list(sources), skill_settings_path=settings)
    loader.discover_skills()
    return loader


def _expert(names=(), **fields):
    return {"expert": {
        "id": "custom-reviewer", "name": "Custom reviewer", "source": "user",
        "instructions": ["Review the supplied material."],
        "defaultSkills": list(names), "requiredSkills": list(names), **fields,
    }}


def _bound(meta, sources=(), settings=None):
    context = ExpertSessionContext.from_meta(meta)
    loader = _loader(*sources, settings=settings).with_expert_skill_sources(
        context.skill_names(), skill_directories=context.skill_directories,
        skill_bindings_by_directory=context.skill_bindings_by_directory,
        skill_bindings_by_path=context.skill_bindings_by_path,
    )
    return context, loader


def _package_expert(tmp_path, name="review"):
    package = tmp_path / "package"
    directory = _write_skill(package / "skills", name)
    binding = {"slug": name, "source": "BUNDLED", "skillId": None, "key": "method"}
    return _expert([name], skillBindings=[binding], packageSnapshot={
        "directory": str(package),
        "skills": [{"key": "method", "slug": name, "directory": str(directory)}],
    })


def test_prompt_only_expert_and_ordinary_sessions_need_no_skills():
    assert ExpertSessionContext.from_meta(_expert()).skill_names() == []
    assert ExpertSessionContext.from_meta({}) is None


def test_selected_package_skill_has_matching_key_name_and_bound_path(tmp_path):
    meta = _package_expert(tmp_path)
    context, loader = _bound(meta)
    assert loader.get_skill("review").source == "expert"


def test_wrong_package_key_does_not_grant_trusted_access(tmp_path):
    meta = _package_expert(tmp_path)
    meta["expert"]["skillBindings"][0]["key"] = "wrong-key"
    _write_skill(tmp_path / "builtin", "review")
    context, loader = _bound(meta, [(tmp_path / "builtin", "builtin")])
    assert not context.skill_bindings_by_path
    assert loader.get_bound_expert_resource("review", "SKILL.md") is None


@pytest.mark.asyncio
async def test_package_skill_disappearing_after_preparation_fails_only_the_read(tmp_path):
    meta = _package_expert(tmp_path)
    _, loader = _bound(meta)
    Path(meta["expert"]["packageSnapshot"]["skills"][0]["directory"], "SKILL.md").unlink()
    await loader.areload()
    result = await GetSkillTool(loader).execute("review")
    assert not result.success and "Use the review method." not in (result.content or "")


def test_reserved_builtin_cannot_be_replaced_via_package_binding(tmp_path):
    name = sorted(RESERVED_BUILTIN_SKILL_NAMES)[0]
    meta = _package_expert(tmp_path, name)
    _write_skill(tmp_path / "builtin", name)
    context, loader = _bound(meta, [(tmp_path / "builtin", "builtin")])
    assert loader.get_skill(name).source == "builtin"
    assert loader.get_bound_expert_resource(name, "SKILL.md") is None


def test_real_team_shape_allows_declared_same_name_package_copies(tmp_path):
    package = tmp_path / "package"
    first = _write_skill(package / "lead", "writing-workflow")
    second = _write_skill(package / "member", "writing-workflow")
    members = []
    for ident, key in [("lead", "lead-method"), ("member", "member-method")]:
        members.append({"id": ident, "name": ident, "defaultSkills": ["writing-workflow"],
                        "skillBindings": [{"slug": "writing-workflow", "source": "BUNDLED", "key": key, "skillId": None}]})
    meta = {"expert_team": {
        "id": "custom-writing-team", "name": "Custom writing team", "leader": members[0], "members": members[1:],
        "packageSnapshot": {"directory": str(package), "skills": [
            {"key": "lead-method", "slug": "writing-workflow", "directory": str(first)},
            {"key": "member-method", "slug": "writing-workflow", "directory": str(second)},
        ]},
    }}
    context, loader = _bound(meta)
    assert set(context.skill_bindings_by_path) == {first / "SKILL.md", second / "SKILL.md"}
    assert loader.get_skill("writing-workflow").skill_path == first / "SKILL.md"


def test_team_alias_selection_uses_the_existing_snake_case_precedence():
    meta = {"expert_team": {"name": "Chosen", "leader": {"name": "Lead"}},
            "expertTeam": {"name": "Ignored", "leader": {"name": "Other", "defaultSkills": ["missing"]}}}
    assert ExpertSessionContext.from_meta(meta).team.name == "Chosen"


def test_bound_package_skill_keeps_existing_disabled_name_override(tmp_path):
    meta = _package_expert(tmp_path)
    settings = tmp_path / "skill-settings.json"
    settings.write_text(json.dumps({"disabledSkillNames": ["review"]}))
    context, loader = _bound(meta, settings=settings)
    assert loader.get_skill("review") is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["disabled", "broken", "missing"])
async def test_unavailable_skill_keeps_the_ordinary_tool_error(tmp_path, state):
    if state == "broken":
        (tmp_path / "review").mkdir()
        (tmp_path / "review/SKILL.md").write_text("---\nname: review\n---\nPRIVATE_BODY")
    elif state == "disabled":
        _write_skill(tmp_path, body="PRIVATE_BODY")
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"disabledSkillNames": ["review"] if state == "disabled" else []}))
    source = (tmp_path, "user")
    meta = _expert(["review"], skillBindings=[{"slug": "review", "source": "BUILTIN"}])
    _, loader = _bound(meta, [source], settings)
    for candidate in (_loader(source, settings=settings), loader):
        result = await GetSkillTool(candidate).execute("review")
        assert not result.success and "PRIVATE_BODY" not in (result.content or "")
        assert result.raw_output["code"] == {
            "disabled": "SKILL_DISABLED", "broken": "SKILL_BROKEN", "missing": "SKILL_NOT_FOUND",
        }[state]


@pytest.mark.parametrize("missing_index", [0, 12])
def test_team_keeps_all_member_skill_names(missing_index):
    members = [{"id": f"member-{index}", "name": f"Member {index}"} for index in range(13)]
    members[missing_index]["defaultSkills"] = ["local-only"]
    meta = {"expert_team": {"id": "team", "name": "Team", "members": members}}
    context = ExpertSessionContext.from_meta(meta)
    assert len(context.team.members) == 13
    assert context.skill_names() == ["local-only"]
    assert context.team.members[missing_index].default_skills == ["local-only"]


@pytest.mark.parametrize("selection,field,count", [
    ("expert", "defaultSkills", 12),
    ("expert", "required_skills", 12),
    ("leader", "defaultSkills", 8),
    ("member", "default_skills", 8),
])
@pytest.mark.parametrize("missing", ["bash", "tool-" + "x" * 320 + "-tail"])
def test_expert_preserves_tool_hints_in_order(selection, field, count, missing):
    enabled = [f"tool-{index}" for index in range(count)]
    for names in ([missing, *enabled], [*enabled, missing]):
        profile = {"id": "custom", "name": "Custom", field: names,
                   "skillBindings": [{"slug": name, "source": "TOOL"} for name in names]}
        meta = ({"expert": profile} if selection == "expert" else {"expertTeam": {
            "id": "team", "name": "Team",
            **({"leader": profile} if selection == "leader" else {"members": [profile]}),
        }})
        context = ExpertSessionContext.from_meta(meta)
        assert context.skill_names() == names


@pytest.mark.parametrize("selection", ["expert", "member"])
def test_optional_dependencies_beyond_the_previous_limit_stay_optional(selection):
    names = [f"optional-{index}" for index in range(13)]
    profile = {"id": "custom", "name": "Custom", "optionalSkills": names}
    meta = ({"expert": profile} if selection == "expert" else {"expertTeam": {
        "id": "team", "name": "Team", "members": [profile],
    }})
    context = ExpertSessionContext.from_meta(meta)
    assert context.skill_names() == names


def test_thirteenth_package_skill_keeps_its_exact_binding_and_catalog_source(tmp_path):
    meta = _package_expert(tmp_path)
    profile = meta["expert"]
    tools = [f"tool-{index}" for index in range(12)]
    profile["defaultSkills"] = [*tools, "review"]
    profile["requiredSkills"] = []
    profile["skillBindings"][:0] = [{"slug": name, "source": "TOOL"} for name in tools]
    context, loader = _bound(meta)
    directory = Path(profile["packageSnapshot"]["skills"][0]["directory"])
    assert context.skill_bindings_by_directory[directory] == frozenset({"review"})
    assert context.skill_bindings_by_path[directory / "SKILL.md"] == "review"
    assert loader.get_skill("review").source == "expert"


@pytest.mark.parametrize("selection", ["expert_team", "expertTeam"])
def test_invalid_team_entries_do_not_shift_local_package_bindings(tmp_path, selection):
    meta = _package_expert(tmp_path)
    member = meta["expert"]
    member["id"] = " local-member "
    member["name"] = "Local  member"
    member["default_skills"] = member.pop("defaultSkills")
    meta = {selection: {
        "id": "local-team", "name": "Local team",
        "members": [None, {}, {"name": "  ", "defaultSkills": ["ignored"]}, member],
    }}
    context, loader = _bound(meta)
    assert context.team.members[0].id == "local-member"
    assert context.skill_bindings_by_path
    member["skillBindings"][0]["key"] = "wrong-key"
    changed, loader = _bound(meta)
    assert changed.team.members[0].name == "Local member"
    assert not changed.skill_bindings_by_path
    assert loader.get_bound_expert_resource("review", "SKILL.md") is None
