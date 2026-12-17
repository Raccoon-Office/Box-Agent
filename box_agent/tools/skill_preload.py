"""Deterministic skill preloading shared by ACP and CLI entry points."""

from __future__ import annotations

import re
from dataclasses import dataclass
from hashlib import sha256
from typing import Any, Literal, Mapping

from box_agent.config import ToolLimitsConfig
from box_agent.execution_profile import ExecutionProfile
from box_agent.tools.skill_loader import Skill, SkillLoader

AUTO_LOADED_SKILLS_HEADING = "## Auto-Loaded Skill Instructions"
ACTIVE_SKILLS_HEADING = "## Active Skill Instructions"

DOCUMENT_SKILL_ARTIFACT_SUFFIXES: dict[str, tuple[str, ...]] = {
    "pptx": (".pptx", ".ppt"),
    "docx": (".docx",),
    "xlsx": (".xlsx", ".xls"),
    "pdf": (".pdf",),
}
MATCHED_PRELOAD_SKILLS: frozenset[str] = frozenset(
    {*DOCUMENT_SKILL_ARTIFACT_SUFFIXES, "research-synthesis"}
)
_DOCUMENT_ARTIFACT_SIGNALS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "pptx",
        re.compile(
            r"(?<![a-z0-9])(?:pptx?|powerpoint|slide[\s-]+deck|presentation)(?![a-z0-9])|"
            r"演示文稿|幻灯片",
            re.IGNORECASE,
        ),
    ),
    (
        "docx",
        re.compile(r"(?<![a-z0-9])(?:docx?|word)(?![a-z0-9])|文档", re.IGNORECASE),
    ),
    (
        "xlsx",
        re.compile(r"(?<![a-z0-9])(?:xlsx?|excel)(?![a-z0-9])|电子表格", re.IGNORECASE),
    ),
    ("pdf", re.compile(r"(?<![a-z0-9])pdf(?![a-z0-9])", re.IGNORECASE)),
)
_DOCUMENT_TASK_INTENT_RE = re.compile(
    r"\b(?:analy[sz]e|build|convert|create|edit|export|extract|generate|inspect|"
    r"make|modify|open|output|read|render|review|summarize|translate|update)\b|"
    r"(?:制作|创建|生成|输出|导出|转换|转成|编辑|修改|更新|读取|打开|检查|"
    r"审阅|分析|总结|翻译|做一|做个|帮我)",
    re.IGNORECASE,
)
_EXPLICIT_SKILL_RE = re.compile(
    r"(?<![\w/])/(?P<name>[a-z0-9][a-z0-9._-]*)(?![\w/])",
    re.IGNORECASE,
)
HOST_RUNTIME_PRELOAD_SKILLS: frozenset[str] = frozenset(
    {"browser-use", "hyperframes-video"}
)
_BROWSER_OPERATION_SIGNAL_RE = re.compile(
    r"https?://|"
    r"\b(?:browser|chrome|cookie|current[\s-]+tab|headless|headed|playwright|"
    r"scrape|crawl|webpage|website)\b|"
    r"(?:浏览器|网页|网站|页面|标签页|当前页|网址|登录态|无头|有头|带头|"
    r"真实浏览器|系统浏览器|默认浏览器|网页抓取|网页自动化|公开检索|批量抓取|"
    r"爬虫|表单|人工接管|让我检查|我最后提交|内网)",
    re.IGNORECASE,
)
_ROADMAP_SIGNAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("roadmap", re.compile(r"\broadmap\b|路线图", re.IGNORECASE)),
    (
        "schedule",
        re.compile(r"\b(?:schedule|planning)\b|排期|项目计划|实施计划", re.IGNORECASE),
    ),
    ("swimlane", re.compile(r"\bswim[\s-]?lane\b|泳道", re.IGNORECASE)),
    (
        "calendar-scale",
        re.compile(
            r"\b(?:monthly|by\s+month|month(?:ly)?[\s-]+(?:scale|axis)|half[\s-]?month)\b|"
            r"月份?刻度|月度刻度|按月|半月|上下旬|上旬|下旬",
            re.IGNORECASE,
        ),
    ),
    ("gantt", re.compile(r"\bgantt\b|甘特", re.IGNORECASE)),
    ("milestone", re.compile(r"\bmilestones?\b|里程碑", re.IGNORECASE)),
)
_ROADMAP_STRONG_DELIVERABLE_EN_PATTERN = (
    r"build|create|design|draft|generate|make|output|produce|render|turn"
)
_ROADMAP_STRONG_DELIVERABLE_ZH_PATTERN = (
    r"生成|创建|制作|做一|做个|"
    r"(?<!怎么)(?<!如何)做(?=(?:未来|接下来|今后|\d|[一二三四五六七八九十]))|"
    r"画一|绘制|设计|输出|整理成|转成|转换为"
)
_ROADMAP_STRONG_DELIVERABLE_INTENT_RE = re.compile(
    rf"\b(?:{_ROADMAP_STRONG_DELIVERABLE_EN_PATTERN})\b|"
    rf"(?:{_ROADMAP_STRONG_DELIVERABLE_ZH_PATTERN})",
    re.IGNORECASE,
)
_ROADMAP_DELIVERABLE_INTENT_RE = re.compile(
    rf"\b(?:{_ROADMAP_STRONG_DELIVERABLE_EN_PATTERN}|need|want)\b|"
    rf"(?:{_ROADMAP_STRONG_DELIVERABLE_ZH_PATTERN}|帮我|给我|需要|想要)",
    re.IGNORECASE,
)
_ROADMAP_INFORMATION_REQUEST_RE = re.compile(
    r"\b(?:advice|analy[sz]e|analysis|compare|define|difference|evaluate|explain|recommend|what\s+is)\b|"
    r"(?:建议|分析|评估|解释|说明|原则|区别|差异|是什么|什么意思|含义|怎么|如何|介绍一下)",
    re.IGNORECASE,
)
_ROADMAP_NEGATED_ACTION_CLAUSE_RE = re.compile(
    r"(?:\b(?:do\s+not|don't|dont)\s+"
    r"(?:build|create|design|draft|generate|make|output|produce|render)\b|"
    r"(?:不要|别|无需|不需要|禁止)(?:再)?(?:生成|创建|制作|做|画|绘制|设计|输出))"
    r"[^,，.;；。!！?？\n]*",
    re.IGNORECASE,
)
_ROADMAP_SINGLE_GANTT_RE = re.compile(
    r"\b(?:single(?:[\s-]+project)?|one)[\s-]+gantt\b|"
    r"(?:单张|单个|单项目|单泳道)[^,，.;；。!！?？\n]{0,20}(?:甘特|gantt)",
    re.IGNORECASE,
)
_VIDEO_DELIVERABLE_SIGNAL_RE = re.compile(
    r"(?<![a-z0-9])(?:videos?|mp4|gifs?|hyperframes)(?![a-z0-9])|"
    r"\bmotion[\s-]+graphics?\b|"
    r"\bexplainer[\s-]+clips?\b|视频(?!模型)|短片|动图|成片|宣传片",
    re.IGNORECASE,
)
_ANIMATION_3D_RE = re.compile(
    r"(?:(?<![a-z0-9])(?:3[ -]?d|blender|three\.?js)(?![a-z0-9])|三维)"
    r".{0,32}?(?:动画|(?<![a-z])animations?\b)",
    re.IGNORECASE,
)
_ANIMATION_OTHER_OUTPUT_RE = re.compile(
    r"不做|不制作|不想做|网页|网站|交互|界面|控件|组件|按钮|编辑器|工具|教程|代码|原理|动画模型|"
    r"(?<![a-z0-9])(?:web(?:site|page)?|html|css|ui|interactive|editor|tutorial|code|component)(?![a-z0-9])",
    re.IGNORECASE,
)
_ANIMATION_NEGATED_RE = re.compile(
    r"(?:不需要|不想要?|不要|不必|无需|不用|别)(?:再)?(?:做|制作|生成|渲染)?\s*(?:任何|一?[段条个部])?$|"
    r"\b(?:no|without|not)(?:\s+(?:a|an|any))?$",
    re.IGNORECASE,
)
_ANIMATION_FROM_SOURCE_RE = re.compile(
    r"转(?:换)?[为成]|制作|生成|渲染|创建|做|\b(?:into|to|make|create|produce|generate|render)\b",
    re.IGNORECASE,
)
_VIDEO_DELIVERABLE_INTENT_RE = re.compile(
    r"\b(?:animate|build|convert|create|export|generate|make|need|output|preview|"
    r"produce|record|render|save|turn|use|want)\b",
    re.IGNORECASE,
)
_VIDEO_NON_DELIVERY_RE = re.compile(
    r"(?:不要|不用|无需|不需要|别)(?:再)?(?:做|制作|生成|渲染|导出|输出|剪辑)|"
    r"如何|怎么|^\s*(?:请|麻烦)?(?:帮我|给我)?(?:讲解|分析|总结|解释|翻译|看一下)|"
    r"\b(?:how (?:to|do|can)|do not|don't|explain|summari[sz]e)\b",
    re.IGNORECASE,
)
_VIDEO_OTHER_OUTPUT_RE = re.compile(
    r"文案|脚本|分镜|方案|海报|封面|(?<![a-z0-9])(?:pptx?|docx?|pdf|xlsx?|script|storyboard)(?![a-z0-9])",
    re.IGNORECASE,
)
_ANIMATION_ARTIFACT_RE = re.compile(
    _VIDEO_OTHER_OUTPUT_RE.pattern + r"|幻灯片|演示文稿|(?<![a-z0-9])(?:powerpoint|presentations?|slides?)(?![a-z0-9])",
    re.IGNORECASE,
)
_VIDEO_DELIVERABLE_ZH_INTENTS = (
    "做一",
    "做个",
    "做条",
    "做段",
    "做视频",
    "剪辑",
    "剪成",
    "交付",
    "制作",
    "生成",
    "创建",
    "渲染",
    "导出",
    "输出",
    "转换",
    "转成",
    "转为",
    "转视频",
    "做成",
    "录制",
    "预览",
    "保存",
    "给我",
    "帮我",
    "需要",
    "想要",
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


def resolve_explicit_skill_invocation(
    skill_loader: SkillLoader | None,
    user_text: str,
) -> Skill | None:
    """Resolve an installed, enabled Skill named by a standalone slash token."""
    if skill_loader is None:
        return None
    match = _EXPLICIT_SKILL_RE.search(user_text)
    if match is None:
        return None
    requested = match.group("name")
    canonical = next(
        (
            name
            for name in skill_loader.list_skills()
            if name.casefold() == requested.casefold()
        ),
        None,
    )
    if canonical is None:
        return None
    skill = skill_loader.get_skill(canonical)
    if skill is None or skill.broken:
        return None
    return skill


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


def has_explicit_video_deliverable_intent(user_text: str | None) -> bool:
    """Return whether the current turn clearly requests a video artifact workflow."""
    if not user_text or not user_text.strip():
        return False
    # Qualify each clause independently. A script or slide deck can be
    # the source ("turn this PPT into a video") or the requested output.
    for part in re.split(r"[,，。;；!?！？\n]", user_text):
        signal = _VIDEO_DELIVERABLE_SIGNAL_RE.search(part)
        make_animation = False
        if not signal:
            # A standalone 3D animation can be the deliverable without a file
            # extension. Don't promote UI effects or requests for source code.
            signal = _ANIMATION_3D_RE.search(part)
            if not signal or _ANIMATION_OTHER_OUTPUT_RE.search(part):
                continue
            prefix = part[:signal.start()].rstrip()
            if _ANIMATION_NEGATED_RE.search(prefix):
                continue
            # "Make a PPT about 3D animation" asks for slides. In "turn a
            # PPT into a 3D animation", the action after PPT makes it input.
            other = _ANIMATION_ARTIFACT_RE.search(prefix)
            if other and not _ANIMATION_FROM_SOURCE_RE.search(prefix, other.end()):
                continue
            if _ANIMATION_ARTIFACT_RE.search(part, signal.end()):
                continue
            make_animation = prefix.endswith("做")
        elif _VIDEO_OTHER_OUTPUT_RE.search(part, signal.end()):
            continue
        if _VIDEO_NON_DELIVERY_RE.search(part):
            continue
        if make_animation or _VIDEO_DELIVERABLE_INTENT_RE.search(part) or any(
            intent in part for intent in _VIDEO_DELIVERABLE_ZH_INTENTS
        ):
            return True
    return False


def has_browser_operation_intent(user_text: str | None) -> bool:
    """Return whether the current turn requests or configures browser use."""
    if not user_text or not user_text.strip():
        return False
    return bool(_BROWSER_OPERATION_SIGNAL_RE.search(user_text))


def roadmap_artifact_intent_signals(user_text: str | None) -> tuple[str, ...]:
    """Return ordered semantic signals for a dedicated roadmap artifact."""
    if not user_text or not user_text.strip():
        return ()
    return tuple(
        name
        for name, pattern in _ROADMAP_SIGNAL_PATTERNS
        if pattern.search(user_text)
    )


def has_roadmap_artifact_intent(user_text: str | None) -> bool:
    """Distinguish schedule swimlanes from plain processes and Gantt tables."""
    if not user_text:
        return False
    positive_text = _ROADMAP_NEGATED_ACTION_CLAUSE_RE.sub("", user_text)
    if not _ROADMAP_DELIVERABLE_INTENT_RE.search(positive_text):
        return False
    if (
        _ROADMAP_INFORMATION_REQUEST_RE.search(positive_text)
        and not _ROADMAP_STRONG_DELIVERABLE_INTENT_RE.search(positive_text)
    ):
        return False
    signals = set(roadmap_artifact_intent_signals(positive_text))
    if (
        _ROADMAP_SINGLE_GANTT_RE.search(positive_text)
        and "roadmap" not in signals
        and "swimlane" not in signals
    ):
        return False
    if len(signals) < 2:
        return False
    has_dedicated_geometry = bool(signals & {"swimlane", "calendar-scale"})
    has_roadmap_schedule_pair = "roadmap" in signals and bool(
        signals & {"schedule", "gantt"}
    )
    return has_dedicated_geometry or has_roadmap_schedule_pair


def semantic_artifact_preload_skill_names(
    matched_skill_names: tuple[str, ...],
    user_text: str | None,
) -> list[str]:
    """Preload entry-independent artifact skills on strong semantic intent."""
    if user_text and _DOCUMENT_TASK_INTENT_RE.search(user_text):
        document_matches = [
            skill_name
            for skill_name, pattern in _DOCUMENT_ARTIFACT_SIGNALS
            if pattern.search(user_text)
        ]
        if document_matches:
            return document_matches
    if (
        "roadmap" in matched_skill_names
        and has_roadmap_artifact_intent(user_text)
    ):
        return ["roadmap"]
    return []


def host_runtime_preload_skill_names(
    matched_skill_names: tuple[str, ...],
    env_context: Any | None,
    user_text: str | None,
) -> list[str]:
    preload: list[str] = []

    if (
        "browser-use" in matched_skill_names
        and has_browser_operation_intent(user_text)
    ):
        preload.append("browser-use")

    hyperframes = getattr(env_context, "hyperframes", None)
    if (
        "hyperframes-video" in matched_skill_names
        and hyperframes is not None
        and getattr(hyperframes, "available", None) is True
        and has_explicit_video_deliverable_intent(user_text)
    ):
        preload.append("hyperframes-video")

    return [name for name in preload if name in HOST_RUNTIME_PRELOAD_SKILLS]


def turn_preload_skill_names(
    matched_skill_names: tuple[str, ...],
    env_context: Any | None,
    user_text: str | None,
    *,
    selected_skill_names: tuple[str, ...] = (),
) -> list[str]:
    preload: list[str] = []
    _unique_append(preload, selected_skill_names)
    if selected_skill_names:
        return preload
    _unique_append(
        preload,
        tuple(
            skill_name
            for skill_name in matched_skill_names
            if skill_name in MATCHED_PRELOAD_SKILLS
        ),
    )
    for skill_name in semantic_artifact_preload_skill_names(
        matched_skill_names,
        user_text,
    ):
        if skill_name not in preload:
            preload.append(skill_name)
    for skill_name in host_runtime_preload_skill_names(
        matched_skill_names,
        env_context,
        user_text,
    ):
        if skill_name not in preload:
            preload.append(skill_name)
    return preload


def _unique_append(target: list[str], values: list[str] | tuple[str, ...]) -> None:
    for value in values:
        if value and value not in target:
            target.append(value)


def expand_required_skill_names(
    skill_loader: SkillLoader,
    skill_names: list[str] | tuple[str, ...],
    *,
    existing_skill_names: list[str] | tuple[str, ...] = (),
    include_disabled: bool = False,
) -> list[str]:
    requested_names: list[str] = []
    _unique_append(requested_names, tuple(existing_skill_names))
    _unique_append(requested_names, tuple(skill_names))

    expanded_names: list[str] = []
    for skill_name in requested_names:
        if skill_name not in expanded_names:
            expanded_names.append(skill_name)
        skill = skill_loader.get_skill(skill_name, include_disabled=include_disabled)
        if skill is None:
            continue
        for required_skill_name in skill.required_skills or []:
            if required_skill_name not in expanded_names:
                expanded_names.append(required_skill_name)
    return expanded_names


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

    explicit_names: list[str] = []
    _unique_append(explicit_names, tuple(skill_names))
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
