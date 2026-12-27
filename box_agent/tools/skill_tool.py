"""
Skill Tool - Tool for Agent to load Skills on-demand

Implements Progressive Disclosure (Level 2): Load full skill content when needed
"""

from pathlib import Path
from contextlib import nullcontext
import inspect
from typing import Any, Callable, Dict, List, Mapping, MutableSet, Optional, Tuple

from ..session_log import run_session_write
from ..execution_profile import is_skill_blocked
from ..skill_dependencies import SkillDependencyError
from .base import Tool, ToolResult, ToolInvocationContext
from .skill_loader import SKILL_USAGE_GUIDANCE, Skill, SkillLoader, SkillSource, SkillValidation


class GetSkillTool(Tool):
    """Tool to get detailed information about a specific skill"""

    aliases = ("skill_view",)
    uses_invocation_context = True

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
            "Read with skill_name alone first. See list_skills for availability. Page with next_offset "
            "and revision. Read required_skills before use, related_skills are optional. "
            "Skills grant no tools or permissions. After compaction reread missing methods before "
            "resuming their work, even with a summary. "
            "Check every required deliverable, including separate receipts and sidecars. Embedded "
            "values cannot replace required files. Reuse passed checks only for unchanged inputs, "
            "files and requirements. Confirm the checklist before finishing. "
            + SKILL_USAGE_GUIDANCE
        )

    @property
    def parameters(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "skill_name": {
                    "type": "string",
                    "description": "Name of the skill to retrieve (use list_skills to view available skills)",
                },
                "offset": {"type": "integer", "minimum": 0, "description": "Zero-based line offset; omit to read the whole Skill when it fits."},
                "limit": {"type": "integer", "minimum": 1, "description": "Maximum lines for a bounded page."},
                "revision": {"type": "string", "description": "Version returned by a previous page; restart if it changed."},
            },
            "required": ["skill_name"],
            "additionalProperties": False,
        }

    def to_openai_schema(self) -> dict[str, Any]:
        # Responses bridges can otherwise make every optional field required.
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

    def _filter_allows(self, skill: Skill) -> bool:
        if self.skill_access_filter is None:
            return True
        try:
            return self.skill_access_filter(skill)
        except Exception:
            # A failed host policy check withholds only this Skill.
            return False

    def check_access(self, skill_name: str, *, catalog=None, refresh: bool = True,
                     caller: bool = False) -> ToolResult | None:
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
        if caller and declared is None:
            # A host reference has no local graph, but still needs a session grant.
            skill = Skill(name=name, description="", content="", source="caller", skill_path=None)
            if not self._filter_allows(skill):
                return ToolResult(success=False, error=f"Skill '{name}' is not enabled for this conversation.")
            return None
        loader = catalog or self.skill_loader
        requirement = self.component_requirement(name, catalog=loader)
        if requirement is not None:
            return requirement
        if self.allowed_skill_names is not None or self.skill_access_filter is not None or self.blocked_skill_names:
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
                if not self._filter_allows(skill):
                    return ToolResult(success=False, error=(
                        f"Skill '{skill.name}' is not enabled for this conversation. "
                        "Connector Skills can only be enabled through the conversation connector picker."
                    ))
        return None

    def _reader_runtime(self, reader):
        from ..skill_runtime import SkillRuntime

        owner = getattr(reader, "__self__", None)
        references = getattr(owner, "references", None)
        return (getattr(references, "runtime", None) or getattr(owner, "runtime", None)
                or (owner if isinstance(owner, SkillRuntime) else None)
                or SkillRuntime(self.skill_loader))

    def _read(self, skill_name: str, *, reader=None, **kwargs: Any) -> ToolResult:
        name = skill_name.strip()
        runtime = self._reader_runtime(reader)
        caller = any(record.name == name and record.source == "caller" for record in getattr(runtime, "read_facts", ()))
        denied = check_skill_reader_access(self, name, caller=caller)
        if denied is not None:
            return denied
        # Legacy preload hashes are not evidence that text survives in this
        # request. Only the session reader can issue a verified reuse receipt.
        read = reader or runtime.read
        return read(name, **kwargs)

    async def execute(self, skill_name: str, offset: int = 0, limit: int | None = None,
                      revision: str | None = None) -> ToolResult:
        return await self._aread(skill_name, offset=offset, limit=limit, revision=revision)

    async def _aread(self, skill_name: str, *, reader=None, **arguments: Any) -> ToolResult:
        from ..skill_runtime import SkillRuntime

        name = skill_name.strip()
        runtime = self._reader_runtime(reader)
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
        denied = check_skill_reader_access(
            self, name, catalog=validation.catalog, refresh=False, caller=bool(callers),
        )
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
        return await self._aread(**arguments, reader=context.skill_reader if context is not None else None)


def check_skill_reader_access(
    reader: GetSkillTool, skill_name: str, *, caller: bool = False, catalog=None, refresh: bool = True,
) -> ToolResult | None:
    """Keep directory reads on the original host policy hook."""
    check = reader.check_access
    if caller:
        try:
            inspect.signature(check).bind_partial(caller=True)
        except (TypeError, ValueError):
            # Legacy overrides only know catalog Skills. A memory-only reference
            # still needs the reader's scope, execution profile and host filter.
            if refresh:
                reader.skill_loader.maybe_reload()
            declared = (catalog or reader.skill_loader).get_skill(skill_name.strip(), include_disabled=True)
            if declared is None:
                return GetSkillTool.check_access(reader, skill_name, catalog=catalog, refresh=False, caller=True)
        else:
            return check(skill_name, catalog=catalog, refresh=refresh, caller=True)
    return check(skill_name, catalog=catalog, refresh=refresh)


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
