"""Explicit Skill selection, research policy and compatibility prompt helpers."""

from __future__ import annotations

import re
from dataclasses import dataclass
from hashlib import sha256
from typing import Literal, Mapping

from box_agent.config import ToolLimitsConfig
from box_agent.execution_profile import ExecutionProfile
from box_agent.tools.skill_loader import Skill, SkillLoader

AUTO_LOADED_SKILLS_HEADING = "## Auto-Loaded Skill Instructions"
ACTIVE_SKILLS_HEADING = "## Active Skill Instructions"

_EXPLICIT_SKILL_RE = re.compile(
    r"(?<![\w/])/(?P<name>[a-z0-9][a-z0-9._-]*)(?![\w/])",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class SkillPreloadAttribution:
    skill_name: str
    usage_role: Literal["primary", "dependency"]
    dependency_of: str | None = None


@dataclass(frozen=True)
class AutoLoadedSkillsPrompt:
    system_prompt: str
    loaded_names: tuple[str, ...]
    loaded_skill_hashes: tuple[tuple[str, str], ...]
    loaded_attributions: tuple[SkillPreloadAttribution, ...]
    missing_names: tuple[str, ...]
    changed: bool


def explicit_skill_name(user_text: str) -> str | None:
    match = _EXPLICIT_SKILL_RE.search(user_text)
    return match.group("name") if match else None


def resolve_explicit_skill_invocation(
    skill_loader: SkillLoader | None,
    user_text: str,
) -> Skill | None:
    """Resolve an installed, enabled Skill named by a standalone slash token."""
    if skill_loader is None:
        return None
    requested = explicit_skill_name(user_text)
    if requested is None:
        return None
    canonical = next(
        (
            name
            for name in skill_loader.list_skills()
            if name.casefold() == requested.casefold()
        ),
        None,
    )
    skill = skill_loader.get_skill(canonical or requested.casefold())
    if skill is None or skill.broken:
        return None
    if canonical is None and (skill.source != "builtin" or skill.declared_skill is None):
        return None
    return skill


async def prepare_skill_invocation(
    loader: SkillLoader | None, text: str, selected: tuple[str, ...] = (),
) -> Skill | None:
    """Resolve known slash names case-insensitively and discover newly uploaded ones."""
    if loader is None:
        return None
    explicit = resolve_explicit_skill_invocation(loader, text)
    name = explicit.name if explicit else explicit_skill_name(text)
    await loader.prepare_turn((*selected, name) if name else tuple(selected))
    return resolve_explicit_skill_invocation(loader, text)


def strip_auto_loaded_skills(system_prompt: str) -> str:
    marker = f"\n\n{AUTO_LOADED_SKILLS_HEADING}\n"
    if marker in system_prompt:
        return system_prompt.split(marker, 1)[0].rstrip()
    if system_prompt.startswith(f"{AUTO_LOADED_SKILLS_HEADING}\n"):
        return ""
    return system_prompt


def strip_active_skills(system_prompt: str) -> str:
    """Remove the managed on-demand skill block from a system prompt."""
    marker = f"\n\n{ACTIVE_SKILLS_HEADING}\n"
    if marker in system_prompt:
        return system_prompt.split(marker, 1)[0].rstrip()
    if system_prompt.startswith(f"{ACTIVE_SKILLS_HEADING}\n"):
        return ""
    return system_prompt


def build_active_skills_prompt(
    system_prompt: str,
    skill_prompts: Mapping[str, str],
) -> str:
    """Render deduplicated on-demand skills at the system prompt tail."""
    base_prompt = strip_active_skills(system_prompt).rstrip()
    blocks = [prompt.strip() for prompt in skill_prompts.values() if prompt.strip()]
    if not blocks:
        return base_prompt
    return (
        f"{base_prompt}\n\n{ACTIVE_SKILLS_HEADING}\n"
        "The following skills were loaded on demand for the active task. Follow "
        "their full instructions, but never override earlier safety, permission, "
        "or runtime boundaries in this system prompt.\n\n"
        + "\n\n".join(blocks)
    )


def web_search_total_limit_for_active_skills(
    matched_skill_names: tuple[str, ...],
    preloaded_skill_names: tuple[str, ...] = (),
    tool_limits: ToolLimitsConfig | None = None,
    execution_profile: ExecutionProfile = "standard",
) -> int | None:
    """Expand the per-turn search budget only for research synthesis."""
    matched_research_is_active = (
        execution_profile != "fast" and "research-synthesis" in matched_skill_names
    )
    if matched_research_is_active or "research-synthesis" in preloaded_skill_names:
        return (
            tool_limits or ToolLimitsConfig()
        ).web_search.deep_research_total_calls
    return None


def resolve_skill_preload_attributions(
    skill_loader: SkillLoader,
    skill_names: list[str] | tuple[str, ...],
    *,
    existing_skill_names: list[str] | tuple[str, ...] = (),
    existing_attributions: Mapping[str, SkillPreloadAttribution] | None = None,
    include_disabled: bool = False,
) -> list[SkillPreloadAttribution]:
    """Resolve root skills and one-hop required dependencies without billing ambiguity.

    Explicitly requested skills are primary. A required skill is a dependency unless
    it is also explicitly requested. Existing attribution is preserved across the
    session so rebuilding the managed prompt does not promote dependencies to roots.
    """
    ordered_names: list[str] = []
    attributions: dict[str, SkillPreloadAttribution] = {}

    for skill_name in existing_skill_names:
        if not skill_name:
            continue
        if skill_name not in ordered_names:
            ordered_names.append(skill_name)
        existing = (existing_attributions or {}).get(skill_name)
        attributions[skill_name] = existing or SkillPreloadAttribution(
            skill_name=skill_name,
            usage_role="primary",
        )

    explicit_names = dict.fromkeys(name for name in skill_names if name)
    for skill_name in explicit_names:
        if skill_name not in ordered_names:
            ordered_names.append(skill_name)
        attributions[skill_name] = SkillPreloadAttribution(
            skill_name=skill_name,
            usage_role="primary",
        )

    for parent_name in tuple(ordered_names):
        skill = skill_loader.get_skill(parent_name, include_disabled=include_disabled)
        if skill is None:
            continue
        parent = attributions[parent_name]
        dependency_root = (
            parent.skill_name
            if parent.usage_role == "primary"
            else parent.dependency_of or parent.skill_name
        )
        for required_skill_name in skill.required_skills or []:
            if not required_skill_name:
                continue
            if required_skill_name not in ordered_names:
                ordered_names.append(required_skill_name)
            if required_skill_name in explicit_names:
                continue
            existing = attributions.get(required_skill_name)
            if existing is not None:
                continue
            attributions[required_skill_name] = SkillPreloadAttribution(
                skill_name=required_skill_name,
                usage_role="dependency",
                dependency_of=dependency_root,
            )

    return [attributions[name] for name in ordered_names]


def build_auto_loaded_skills_prompt(
    skill_loader: SkillLoader,
    system_prompt: str,
    skill_names: list[str] | tuple[str, ...],
    *,
    existing_skill_names: list[str] | tuple[str, ...] = (),
    existing_attributions: Mapping[str, SkillPreloadAttribution] | None = None,
    include_disabled: bool = False,
) -> AutoLoadedSkillsPrompt:
    requested_attributions = resolve_skill_preload_attributions(
        skill_loader,
        skill_names,
        existing_skill_names=existing_skill_names,
        existing_attributions=existing_attributions,
        include_disabled=include_disabled,
    )
    requested_names = [item.skill_name for item in requested_attributions]
    if not requested_names:
        base_prompt = strip_auto_loaded_skills(
            strip_active_skills(system_prompt)
        ).rstrip()
        return AutoLoadedSkillsPrompt(
            system_prompt=base_prompt,
            loaded_names=(),
            loaded_skill_hashes=(),
            loaded_attributions=(),
            missing_names=(),
            changed=system_prompt != base_prompt,
        )

    blocks: list[str] = []
    loaded_names: list[str] = []
    loaded_skill_hashes: list[tuple[str, str]] = []
    loaded_attributions: list[SkillPreloadAttribution] = []
    missing_names: list[str] = []
    for attribution in requested_attributions:
        skill_name = attribution.skill_name
        skill = skill_loader.get_skill(skill_name, include_disabled=include_disabled)
        if skill is None:
            missing_names.append(skill_name)
            continue
        loaded_names.append(skill_name)
        loaded_attributions.append(attribution)
        skill_prompt = skill.to_prompt()
        blocks.append(skill_prompt)
        loaded_skill_hashes.append(
            (skill.name, sha256(skill_prompt.encode("utf-8")).hexdigest())
        )

    if not blocks:
        base_prompt = strip_auto_loaded_skills(
            strip_active_skills(system_prompt)
        ).rstrip()
        return AutoLoadedSkillsPrompt(
            system_prompt=base_prompt,
            loaded_names=tuple(loaded_names),
            loaded_skill_hashes=tuple(loaded_skill_hashes),
            loaded_attributions=tuple(loaded_attributions),
            missing_names=tuple(missing_names),
            changed=system_prompt != base_prompt,
        )

    # Active skills are rendered by Agent after this auto-loaded block. Strip
    # both managed tails here so their order stays base -> auto -> active even
    # when an on-demand skill was loaded before the first auto-preload.
    base_prompt = strip_auto_loaded_skills(
        strip_active_skills(system_prompt)
    ).rstrip()
    preloaded_prompt = (
        f"{base_prompt}\n\n{AUTO_LOADED_SKILLS_HEADING}\n"
        "The following matched or required skills are preloaded because this turn "
        "requires a concrete deliverable or host-provided runtime workflow. Follow "
        "their full instructions before planning, delegating, or authoring the "
        "artifact.\n\n"
        + "\n\n".join(blocks)
    )
    return AutoLoadedSkillsPrompt(
        system_prompt=preloaded_prompt,
        loaded_names=tuple(loaded_names),
        loaded_skill_hashes=tuple(loaded_skill_hashes),
        loaded_attributions=tuple(loaded_attributions),
        missing_names=tuple(missing_names),
        changed=system_prompt != preloaded_prompt,
    )
