"""
Skill Tool - Tool for Agent to load Skills on-demand

Implements Progressive Disclosure (Level 2): Load full skill content when needed
"""

from contextlib import nullcontext
from copy import copy
import inspect
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, MutableSet, Optional, Tuple

from ..session_log import run_session_write
from ..execution_profile import is_skill_blocked
from ..skill_dependencies import SkillDependencyError
from .base import Tool, ToolResult, ToolInvocationContext
from .completion_checks import CompletionCheck, CompletionContext
from .skill_loader import SkillLoader, SkillSource, SkillValidation, skill_usage_guidance


class GetSkillTool(Tool):
    """Tool to get detailed information about a specific skill"""

    aliases = ("skill_view",)
    uses_invocation_context = True
    _visible_tools: frozenset[str] | None = None

    def for_tools(self, tools: frozenset[str]) -> "GetSkillTool":
        """Scope only the model-facing text, retaining the session reader and live grants."""
        view = copy(self)
        view._visible_tools = tools
        return view

    @property
    def _can_list(self) -> bool:
        return self._visible_tools is None or "list_skills" in self._visible_tools

    def __init__(
        self,
        skill_loader: SkillLoader,
        *,
        include_disabled: bool = False,
        allowed_skill_names: frozenset[str] | None = None,
        preloaded_skill_hashes: Mapping[str, str] | None = None,
        blocked_skill_names: set[str] | frozenset[str] | None = None,
        explicitly_allowed_skill_names: MutableSet[str] | None = None,
        skill_access_filter: Callable[[Any], bool] | None = None,
        allow_component_setup: bool = True,
        skip_video_generation: bool = False,
    ):
        self.skill_loader = skill_loader
        self.include_disabled = include_disabled
        self.allowed_skill_names = allowed_skill_names
        self.preloaded_skill_hashes = preloaded_skill_hashes
        self.blocked_skill_names = blocked_skill_names or frozenset()
        self.explicitly_allowed_skill_names = explicitly_allowed_skill_names
        self.skill_access_filter = skill_access_filter
        self.allow_component_setup = allow_component_setup
        self.skip_video_generation = skip_video_generation

    @property
    def name(self) -> str:
        return "get_skill"

    @property
    def description(self) -> str:
        return (
            "Read with skill_name alone first. "
            + ("See list_skills for availability. " if self._can_list else "")
            + "Page with next_offset "
            "and revision. Read required_skills before use, related_skills are optional. "
            "Skills grant no tools or permissions. After compaction reread missing methods before "
            "resuming, even with a summary. Defer unrelated ones with not_needed_reason. "
            "Check every required deliverable, including separate receipts and sidecars. Embedded "
            "values cannot replace required files. Reuse passed checks only for unchanged inputs, "
            "files and requirements. Confirm the checklist before finishing. "
            + skill_usage_guidance(self._visible_tools)
        )

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "skill_name": {
                    "type": "string",
                    "description": "Name of the skill to retrieve"
                    + (" (use list_skills to view available skills)" if self._can_list else ""),
                },
                "offset": {"type": "integer", "minimum": 0, "description": "Zero-based line offset; omit to read the whole Skill when it fits."},
                "limit": {"type": "integer", "minimum": 1, "description": "Maximum lines for a bounded page."},
                "revision": {"type": "string", "description": "Version returned by a previous page; restart if it changed."},
                "not_needed_reason": {"type": "string", "minLength": 1, "description": "Only with skill_name alone: explain why a missing method is unrelated. Omit for reads."},
            },
            "required": ["skill_name"],
            "additionalProperties": False,
        }

    def to_openai_schema(self) -> dict[str, Any]:
        # Responses bridges can otherwise make every optional field required,
        # including the mutually exclusive page and deferral arguments.
        schema = super().to_openai_schema()
        schema["function"]["strict"] = False
        return schema

    def normalize_arguments(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(arguments, dict):
            return arguments  # Leave malformed inputs to the schema validator.
        # Some providers populate the whole schema. A fully specified page
        # requests a real read, never permission to skip a missing method.
        page = {"offset", "limit", "revision"} <= arguments.keys()
        if page and isinstance(arguments.get("not_needed_reason"), str):
            arguments = {k: v for k, v in arguments.items() if k != "not_needed_reason"}
        if (arguments.get("revision") == "" and arguments.get("offset", 0) == 0
                and "not_needed_reason" not in arguments):
            arguments = {k: v for k, v in arguments.items() if k != "revision"}
        return arguments

    def component_requirement(self, skill_name: str, *, catalog=None) -> ToolResult | None:
        """Apply this reader's setup policy to a Skill with a host component."""
        from .runtime_components import plugin_skill_requirement

        return plugin_skill_requirement(
            skill_name, catalog or self.skill_loader,
            allow_setup=self.allow_component_setup, skip_video=self.skip_video_generation,
        )

    @property
    def has_access_restrictions(self) -> bool:
        return (self.allowed_skill_names is not None or self.skill_access_filter is not None
                or bool(self.blocked_skill_names))

    def check_access(self, skill_name: str, *, catalog=None, refresh: bool = True) -> ToolResult | None:
        """Check this reader's current scope without reading or recording a body."""
        from ..skill_dependencies import resolve_required_skills, SkillDependencyError

        name = skill_name.strip()
        if self.allowed_skill_names is not None and name not in self.allowed_skill_names:
            return ToolResult(success=False, error="Skill is outside this task's assigned scope.")
        if refresh:
            self.skill_loader.maybe_reload()
        declared = (catalog or self.skill_loader).get_skill(name, include_disabled=True)
        policy_name = (declared.declared_skill or declared).name if declared else name
        if is_skill_blocked(policy_name, self.blocked_skill_names, self.explicitly_allowed_skill_names):
            return ToolResult(success=False, error=(
                f"Skill '{name}' is disabled by the active execution profile unless the user explicitly requests it. "
                "Continue with bounded direct work and do not retry loading this Skill."))
        loader = catalog or self.skill_loader
        requirement = self.component_requirement(name, catalog=loader)
        if requirement is not None:
            return requirement
        if self.has_access_restrictions:
            try:
                dependencies = resolve_required_skills(loader, [name])
            except SkillDependencyError as exc:
                return ToolResult(success=False, error=str(exc), raw_output={"code": exc.code})
            if self.allowed_skill_names is not None and any(skill.name not in self.allowed_skill_names for skill in dependencies):
                return ToolResult(success=False, error="Required Skill is outside this task's assigned scope.")
            for skill in dependencies:
                if is_skill_blocked((skill.declared_skill or skill).name, self.blocked_skill_names,
                                    self.explicitly_allowed_skill_names):
                    return ToolResult(success=False, error=f"Required Skill '{skill.name}' is disabled by the active execution profile.")
                # Session grants use the exact selector, even when two Skills share a declared name.
                if self.skill_access_filter is not None and not self.skill_access_filter(skill):
                    return ToolResult(success=False, error=(
                        f"Skill '{skill.name}' is not enabled for this conversation. "
                        "Connector Skills can only be enabled through the conversation connector picker."
                    ))
        return None

    def _read(self, skill_name: str, *, reader=None, **kwargs: Any) -> ToolResult:
        from ..skill_runtime import SkillRuntime

        denied = self.check_access(skill_name)
        if denied is not None:
            return denied
        name = skill_name.strip()
        # Legacy preload hashes are not evidence that text survives in this
        # request. Only the session reader can issue a verified reuse receipt.
        read = reader or SkillRuntime(self.skill_loader).read
        return read(name, **kwargs)

    async def execute(self, skill_name: str, offset: int = 0, limit: int | None = None,
                      revision: str | None = None, not_needed_reason: str | None = None) -> ToolResult:
        if not_needed_reason is not None:
            return ToolResult(success=False, error="Skill deferral requires an active recovery checkpoint.")
        return await self._aread(skill_name, offset=offset, limit=limit, revision=revision)

    async def create_completion_gate(self, context: CompletionContext) -> CompletionCheck | None:
        from .skill_recovery import SkillRecoveryGate

        return SkillRecoveryGate.create(context)

    async def restore_completion_gate(self, context: CompletionContext, state: dict) -> CompletionCheck:
        from .skill_recovery import SkillRecoveryGate

        return SkillRecoveryGate.restore(context, state)

    async def _aread(self, skill_name: str, *, reader=None, **arguments: Any) -> ToolResult:
        from ..skill_runtime import SkillRuntime

        name = skill_name.strip()
        owner = getattr(reader, "__self__", None)
        references = getattr(owner, "references", None)
        runtime = (getattr(references, "runtime", None) or getattr(owner, "runtime", None)
                   or (owner if isinstance(owner, SkillRuntime) else None)
                   or SkillRuntime(self.skill_loader))
        callers = runtime._caller_references((name,)) if isinstance(runtime, SkillRuntime) else {}
        validation = await self.skill_loader.avalidate_references(() if callers else (name,), allow_stale=False)
        if validation.timed_out and self.skill_loader.defer_external and not callers:
            return ToolResult(success=False, error=f"Skill '{name}' validation did not finish; retry later.",
                              raw_output={"code": "SKILL_VALIDATION_TIMEOUT"})
        if callers:
            if validation.timed_out and (self.allowed_skill_names is not None or self.skill_access_filter is not None):
                return ToolResult(success=False, error="Skill scope validation did not finish; retry later.",
                                  raw_output={"code": "SKILL_VALIDATION_TIMEOUT"})
            validation = SkillValidation(callers, validation.catalog, validation.timed_out)
        denied = self.check_access(name, catalog=validation.catalog, refresh=False)
        if denied is not None:
            return denied
        try:
            validation.resolve(name)
        except SkillDependencyError as exc:
            return ToolResult(success=False, error=str(exc), raw_output={"code": exc.code})
        # Borrow the default reader's session runtime only for synchronous
        # projection. Worker validation never records observations/delivery.
        scope = runtime.reference_scope(validation) if hasattr(runtime, "reference_scope") else nullcontext()
        with scope:
            result = await run_session_write(
                getattr(runtime, "session_log", None), reader or runtime.read, name, **arguments,
            )
        return await result if inspect.isawaitable(result) else result

    async def _invoke_validated(self, arguments: dict[str, Any], *,
                                context: ToolInvocationContext | None) -> ToolResult:
        if "not_needed_reason" in arguments:
            from .skill_recovery import SkillRecoveryGate

            gate = context.completion_gate if context is not None else None
            if not isinstance(gate, SkillRecoveryGate):
                return ToolResult(success=False, error="Skill deferral requires an active recovery checkpoint.")
            if any(key in arguments for key in ("offset", "limit", "revision")):
                return ToolResult(success=False, error=(
                    "To read, call get_skill with skill_name alone first. To defer an unrelated "
                    "missing method, send only skill_name and not_needed_reason."
                ))
            return await run_session_write(
                gate.context.session_log, gate.defer, arguments["skill_name"], arguments["not_needed_reason"],
            )
        return await self._aread(**arguments, reader=context.skill_reader if context is not None else None)


def create_skill_tools(
    skills_dir: Optional[str] = None,
    sources: Optional[List[Tuple[str | Path, SkillSource]]] = None,
    defer_discovery: bool = False,
    *,
    standard_plugin_skills: Path | None = None,
) -> tuple[List[Tool], Optional[SkillLoader]]:
    """Create skill tool for Progressive Disclosure.

    Args:
        skills_dir: Legacy single-directory entry (treated as builtin).
        sources: Ordered list of (directory, source_label) tuples. Earlier entries
            win on name conflicts (e.g. user → connector → builtin).
        defer_discovery: If True, skip the inline ``discover_skills()`` call
            and let the caller schedule discovery on a background task. The
            returned ``GetSkillTool`` still binds to the loader — once the
            background task fills ``loaded_skills``, the tool sees the
            catalog. Used by the ACP path to keep stdio setup off the skill
            file-parse critical path.

    Returns:
        Tuple of (list of tools, skill loader).
    """
    loader = SkillLoader(sources=sources, skills_dir=skills_dir, standard_plugin_skills=standard_plugin_skills)

    if not defer_discovery:
        skills = loader.discover_skills()
        import sys as _sys

        _sys.stderr.write(f"✅ Discovered {len(skills)} Claude Skills\n")

    from .skill_catalog_tool import ListSkillsTool

    tools: List[Tool] = [GetSkillTool(loader), ListSkillsTool(loader)]
    return tools, loader
