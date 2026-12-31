"""Shared session capability preparation, invoked by configured plugins.

Factories create lightweight objects. These asynchronous preparation functions
run outside the Host activation lock, within the runtime initialization lease.
"""

from __future__ import annotations

import asyncio
import inspect
import os
from contextlib import AbstractAsyncContextManager, nullcontext
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .config import Config
from .composition import (
    _attach_cleanup_error as attach_cleanup_error,
    _combined_cleanup_error as combine_cleanup_errors,
)
from .env_context import EnvContext, build_env_context_prompt
from .experts import ExpertSessionContext
from .tools.permissions import CapabilityPolicy
from .skill_paths import managed_builtin_skills_dir
from .tools.bash_tool import BashTool
from .tools.runtime import (
    SkillRuntimeContext, build_skill_runtime_context, build_skill_runtime_prompt,
)
from .tools.execution_result_tool import build_execution_result_prompt
from .tools.setup import (
    build_file_delivery_prompt, build_image_generation_prompt, build_sandbox_info_prompt,
    render_system_prompt_template,
)
from .prompt_capabilities import (
    render_apply_patch_guidance, render_image_generation_policy, render_web_access_policy,
    resolve_capability_placeholders, uses_script_first_prompt,
)
from .project_context import (
    WORKSPACE_STATEMENT_PREFIX, append_prompt_segment, build_project_workspace_mode_prompt, compose_prompt_segments,
    build_project_startup_context_prompt,
)
from .session_prompts import (
    GENERAL_DIRECTORY_ORGANIZATION_PROMPT,
    build_action_hints_prompt, build_follow_up_suggestions_prompt,
    is_memory_scarce, is_playwright_unavailable,
    is_playwright_unavailable_from_env_context,
)
from .user_paths import state_path

if TYPE_CHECKING:
    from .agent import AgentRunOptions
    from .agent_session import AgentSession
    from .api import RunRequest
    from .plugins.builtins import SessionResources
    from .session_context import AgentIdentity


def _prepared(resources: SessionResources) -> bool:
    host = resources.context.host
    return host.tools is not None and host.system_prompt is not None


async def _stop_task(task: asyncio.Task) -> None:
    if not task.done():
        task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


async def prepare_model(resources: SessionResources) -> None:
    context = resources.context
    resources.llm_client = context.host.llm_client
    if resources.llm_client is None:
        from .agent_runtime import build_llm_client
        from .retry import RetryConfig
        from .schema import LLMProvider

        llm = context.config.llm
        retry = llm.retry
        resources.llm_client = build_llm_client(
            api_key=llm.api_key,
            provider=(LLMProvider.ANTHROPIC if llm.provider.lower() == "anthropic"
                      else LLMProvider.OPENAI),
            api_base=llm.api_base, model=llm.model,
            retry_config=RetryConfig(
                enabled=retry.enabled, max_retries=retry.max_retries,
                initial_delay=retry.initial_delay, max_delay=retry.max_delay,
                exponential_base=retry.exponential_base,
                retryable_exceptions=(Exception,),
            ) if retry.enabled else None,
            max_output_tokens=llm.max_output_tokens, auth_file=llm.auth_file,
            context_window=llm.context_window,
            max_request_body_bytes=llm.max_request_body_bytes,
            timeout=llm.timeout,
            reasoning_effort_when_disabled=llm.reasoning_effort_when_disabled,
            image_input=llm.image_input,
        )
        resources.cleanup.push_async_callback(resources.llm_client.aclose)
    if context.host.summary_llm is not None:
        resources.state.setdefault("summary_llm", context.host.summary_llm)


async def prepare_memory(resources: SessionResources) -> None:
    from .memory import ExternalMemoryBackend, memory_identity, uses_local_memory

    context = resources.context
    config = context.config
    resources.memory_manager = context.host.memory_manager
    if context.options.utility:
        # 保留 local 宿主的引导信息；远端后端不进入 utility 会话。
        if isinstance(resources.memory_manager, ExternalMemoryBackend):
            resources.memory_manager = None
        resources.state.update(memory_manager=None, memory_runtime=None, memory_extractor=None)
        return
    if not config.agent.enable_memory and not uses_local_memory(resources.memory_manager):
        # 兼容旧宿主显式借用本地 manager 的约定；配置开关控制自动装配和远端访问。
        resources.memory_manager = None
        resources.state.update(memory_manager=None, memory_runtime=None, memory_extractor=None)
        return
    overrides = {
        name: getattr(context.options, name)
        for name in ("memory_tenant_id", "memory_user_id")
        if getattr(context.options, name) is not None
    }
    should_create = (resources.memory_manager is None
                     and (context.options.profile != "acp" or config.agent.memory_backend_type != "local"))
    if (not _prepared(resources) and should_create) or overrides:
        from .agent_runtime import build_memory_manager

        settings = config.agent.model_copy(update=overrides)
        if isinstance(resources.memory_manager, ExternalMemoryBackend):
            settings.memory_backend_type = resources.memory_manager.backend_type
            settings.memory_external = resources.memory_manager.config
            if settings.memory_backend_type == "desktop":
                settings.memory_desktop = resources.memory_manager.desktop_config
        elif uses_local_memory(resources.memory_manager):
            settings.memory_backend_type = "local"
        settings.memory_tenant_id, settings.memory_user_id = memory_identity(
            settings.memory_tenant_id, settings.memory_user_id,
        )
        resources.memory_manager = build_memory_manager(
            memory_dir=config.agent.memory_dir,
            dedup_jaccard_threshold=config.agent.memory_dedup_jaccard,
            settings=settings,
        )
    elif isinstance(resources.memory_manager, ExternalMemoryBackend):
        # ACP 可借用进程后端配置，但每个会话的请求上下文必须独立。
        manager = resources.memory_manager
        resources.memory_manager = manager.clone_for_session()
    resources.state["memory_manager"] = resources.memory_manager
    if isinstance(resources.memory_manager, ExternalMemoryBackend):
        runtime = resources.memory_manager.create_runtime()
        if resources.memory_manager.backend_type == "memsense" and not context.options.resume_session_log:
            runtime.warm_preload()
        resources.state["memory_runtime"] = runtime
        resources.state["memory_extractor"] = None
        resources.cleanup.push_async_callback(runtime.aclose)
    if _prepared(resources):
        return
    local = uses_local_memory(resources.memory_manager)
    if local and context.options.profile == "cli":
        if memory_identity(config.agent.memory_tenant_id, config.agent.memory_user_id) == ("default", "default") and not overrides:
            try:
                await resources.memory_manager.import_openclaw(resources.llm_client)
            except Exception:
                pass
        if config.agent.memory_maintainer_enabled:
            from .memory_maintainer import MemoryMaintainer
            async def maintain():
                try:
                    await MemoryMaintainer(resources.memory_manager, config.agent, llm=resources.llm_client).run_if_due()
                except Exception:
                    pass
            task = asyncio.create_task(maintain(), name="memory-maintainer")
            resources.cleanup.push_async_callback(_stop_task, task)
    if local and config.agent.enable_memory_extraction:
        from .agent_runtime import build_memory_extractor

        resources.state.setdefault("memory_extractor", build_memory_extractor(
            llm=resources.llm_client, memory_manager=resources.memory_manager,
            cooldown=config.agent.memory_extraction_cooldown,
            step_interval=config.agent.memory_extraction_step_interval,
            session_id=resources.state.get("upstream_session_id"),
        ))


async def _bind_skill_runtime(resources: SessionResources) -> None:
    from .agent_service import AgentService
    from .skill_runtime import SkillRuntime

    options = resources.context.options
    loader = None if options.utility else resources.skill_loader
    if loader is None and not options.utility:
        loader = AgentService.resolve_skill_loader(resources.tools)
    if loader is not None or options.profile == "acp" or options.resume_session_log:
        runtime = resources.state.setdefault("skill_runtime", SkillRuntime(
            loader, session_log=resources.context.host.session_log,
            allow_partial_restore=options.profile == "acp",
        ))
        if options.resume_session_log:
            from .session_log import run_session_io

            session_log = resources.context.host.session_log
            if session_log is None:
                raise ValueError("resume_session_log requires a borrowed SessionLog")
            projection = await run_session_io(session_log.replay)
            await runtime.arestore_records(projection.skills)
            resources.state["session_projection"] = await run_session_io(
                lambda: session_log.prepare_resume_projection(projection)
            )


def _accepts_keyword(func: Any, name: str) -> bool:
    """Whether a host callback accepts ``name`` (keeps older factories working)."""

    try:
        parameters = inspect.signature(func).parameters.values()
    except (TypeError, ValueError):
        return False
    return any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        or (
            parameter.name == name
            and parameter.kind in {
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
                inspect.Parameter.KEYWORD_ONLY,
            }
        )
        for parameter in parameters
    )


async def prepare_tools(resources: SessionResources) -> None:
    context = resources.context
    host, options, config = context.host, context.options, context.config
    resources.skill_loader = host.skill_loader or resources.state.get("skill_loader")
    resources.mcp_task, resources.skill_task = host.mcp_task, host.skill_task
    if host.tools is not None:
        resources.tools = host.tools
        if resources.memory_manager is not host.memory_manager:
            from .tools.memory_tool import rebind_memory_tools

            # 预装配目录只替换已有的记忆工具，不扩大宿主显式提供的工具集合。
            resources.tools = rebind_memory_tools(host.tools, resources.memory_manager, resources.llm_client)
        await _bind_skill_runtime(resources)
        return
    expert = resources.state.get("expert_context")
    if (expert is not None and resources.skill_loader is not None
            and not resources.skill_loader.defer_external):
        resources.skill_loader = await resources.skill_loader.awith_expert_skill_sources(expert.skill_names())
    runtime_context = resources.state.get("skill_runtime_context") or build_skill_runtime_context(
        sandbox_mode=options.sandbox_mode,
        env_context=resources.state.get("env_context"),
        shell_python_path=options.shell_python_path,
    )
    resources.state.update(
        skill_runtime_context=runtime_context, skill_loader=resources.skill_loader,
    )
    if options.utility:
        resources.tools = []
        await _bind_skill_runtime(resources)
        return
    from .tools.setup import add_workspace_tools, initialize_base_tools
    from .tools.permissions import CapabilityPolicy, GrantStore
    from .agent_runtime import build_permission_engine

    if host.base_tools is None:
        (resources.tools, resources.skill_loader, resources.mcp_task,
         resources.skill_task) = await (host.base_tools_factory or initialize_base_tools)(
            config, output=host.output,
            memory_manager=resources.memory_manager, llm=resources.llm_client,
            defer_skills=options.profile == "acp", mcp_start_gate=host.mcp_start_gate,
        )
        for task in (resources.mcp_task, resources.skill_task):
            if task is not None:
                resources.cleanup.push_async_callback(_stop_task, task)
    else:
        resources.tools = list(host.base_tools)
        if resources.memory_manager is not host.memory_manager:
            # 进程工具目录可能绑定其他身份，按本会话替换已有记忆工具。
            from .tools.memory_tool import rebind_memory_tools

            resources.tools = rebind_memory_tools(resources.tools, resources.memory_manager, resources.llm_client)

    grant_store = resources.state.get("grant_store")
    permission_engine = resources.state.get("permission_engine")
    allow_full_access = (
        config.tools.allow_full_access
        if options.allow_full_access is None else options.allow_full_access
    )
    if not options.non_interactive and grant_store is None:
        grant_store = GrantStore()
    if not allow_full_access and permission_engine is None and options.profile != "acp":
        grant_store = grant_store if grant_store is not None else GrantStore()
        policy = (CapabilityPolicy.from_config(config)
                  if getattr(config.officev3, "_present", False)
                  else CapabilityPolicy(
                      session_workspace_root=str(context.workspace),
                      builtin_skills_dir=managed_builtin_skills_dir(config),
                  ))
        if not policy.session_workspace_root:
            policy = policy.model_copy(update={"session_workspace_root": str(context.workspace)})
        permission_engine = await asyncio.to_thread(
            build_permission_engine,
            policy, context.workspace, grant_store=grant_store,
        )
    if resources.skill_loader is not None:
        from .tools.skill_catalog_tool import ListSkillsTool
        from .tools.skill_tool import GetSkillTool

        resources.tools = [
            (ListSkillsTool if isinstance(tool, ListSkillsTool) else GetSkillTool)(
                resources.skill_loader,
                include_disabled=False,
                allowed_skill_names=getattr(tool, "allowed_skill_names", None),
                skill_access_filter=host.skill_access_filter,
                **({"skill_filter": host.skill_catalog_filter}
                   if isinstance(tool, ListSkillsTool) else {}),
                blocked_skill_names=frozenset(tool.blocked_skill_names),
                explicitly_allowed_skill_names=resources.state.setdefault("explicitly_allowed_skill_names", set()),
            )
            if isinstance(tool, (GetSkillTool, ListSkillsTool)) else tool
            for tool in resources.tools
        ]
    workspace_tools_factory = host.workspace_tools_factory or add_workspace_tools
    if workspace_tools_factory is add_workspace_tools:
        # A host-supplied factory (notably ACP) owns its registry across rebinds.
        from .tools.jobs import BackgroundJobRegistry

        jobs = BackgroundJobRegistry()
        resources.cleanup.push_async_callback(jobs.aclose)
        workspace_tools_factory = partial(add_workspace_tools, job_registry=jobs)
    log_path = getattr(host.session_log, "path", None)
    log_header = getattr(host.session_log, "header", None)
    log_id = log_header.get("id") if isinstance(log_header, dict) else None
    scratch = workspace_tools_factory(
        resources.tools, config, context.workspace,
        sandbox_mode=options.sandbox_mode,
        allow_full_access=allow_full_access,
        non_interactive=options.non_interactive, output=host.output,
        llm=resources.llm_client, permission_engine=permission_engine,
        skill_runtime_context=runtime_context, skill_loader=resources.skill_loader,
        env_context=resources.state.get("env_context"),
        **(dict(session_dir=log_path.parent)
           if isinstance(log_path, Path) and _accepts_keyword(workspace_tools_factory, "session_dir") else {}),
        **(dict(session_id=log_id)
           if isinstance(log_id, str) and _accepts_keyword(workspace_tools_factory, "session_id") else {}),
        **(dict(session_mode=options.session_mode)
           if _accepts_keyword(workspace_tools_factory, "session_mode") else {}),
        **(dict(auto_resolve_decisions=True)
           if options.auto_resolve_decisions
           and _accepts_keyword(workspace_tools_factory, "auto_resolve_decisions") else {}),
        **(dict(skill_entry=options.profile)
           if _accepts_keyword(workspace_tools_factory, "skill_entry") else {}),
        # full_access means the same thing for every entry point (ACP _meta,
        # CLI --permission-mode): skip the dangerous-command approval prompt.
        **(dict(bypass_dangerous_command_approval=True)
           if options.permission_mode == "full_access"
           and (options.profile == "acp"
                or _accepts_keyword(workspace_tools_factory, "bypass_dangerous_command_approval"))
           else {}),
        **(dict(process_owner_id=options.process_owner_id)
           if options.profile == "acp" else {}),
    )
    if grant_store is not None:
        # Version protection is independent of filesystem permission mode.
        from .tools import ReadTool, WriteTool, AppendTool, EditTool, ApplyPatchTool, StagedFileWriteTool
        from .tools.bash_tool import BashTool
        from .tools.jupyter_tool import JupyterSandboxTool
        for tool in resources.tools:
            if isinstance(tool, (ReadTool, WriteTool, AppendTool, EditTool, ApplyPatchTool,
                                 StagedFileWriteTool, BashTool, JupyterSandboxTool)):
                tool._attachment_versions = grant_store.attachment_versions
    resources.tools.extend(host.extra_tools)
    from .plugins.repl import prepare_repl

    from .tools.mcp_loader import get_cua_service

    if options.profile in {"acp", "cli"} or allow_full_access:
        # Older ACP hosts omit the mode. Their GUI capabilities use the standard tier.
        mode = (options.permission_mode if options.profile == "acp"
                else "full_access" if allow_full_access or options.permission_mode == "full_access"
                else "default")
        prepare_repl(
            resources, permission_mode=mode,
            cua_service=get_cua_service() if config.tools.enable_mcp else None,
            require_browser_repl=(options.profile == "acp"
                                  and os.environ.get("BOX_AGENT_REQUIRE_CONFIGURED_BROWSER_REPL") == "1"),
        )
    from .plugins.cua.tools import prepare_native_tools

    prepare_native_tools(
        resources, cua_service=get_cua_service() if config.tools.enable_mcp else None,
    )
    resources.state.update(
        permission_engine=permission_engine, grant_store=grant_store,
        skill_runtime_context=runtime_context, skill_loader=resources.skill_loader,
        skill_scratch_dir=scratch,
    )
    await _bind_skill_runtime(resources)
    if scratch is not None:
        from .tools.skill_scratch import SessionSkillScratch, close_skill_scratch_dir, schedule_scratch_expiry

        if isinstance(scratch, SessionSkillScratch):
            if scratch.session_dir is None:
                resources.cleanup.push_async_callback(close_skill_scratch_dir, scratch)
            else:
                schedule_scratch_expiry(scratch.session_dir.parent)


async def _prepare_memory_prompt(resources: SessionResources, prompt: str) -> str:
    """共享槽位装配只负责位置，具体内容仍由现有 memory 能力提供。"""
    from .memory import (
        ExternalMemoryBackend, MEMORY_BLOCK_SLOT, MEMORY_CONTEXT_SLOT, place_memory_block, uses_memory_history,
    )

    manager = resources.memory_manager
    if resources.context.options.utility or manager is None:
        return (place_memory_block(prompt, "") if MEMORY_BLOCK_SLOT in prompt
                else prompt.replace(MEMORY_CONTEXT_SLOT, ""))
    if uses_memory_history(manager):
        # 迁移宿主传入的旧记忆块，避免其留在固定系统前缀中。
        return place_memory_block(prompt, "")
    external = isinstance(manager, ExternalMemoryBackend)
    if _prepared(resources) and not external and not any(
        slot in prompt for slot in (MEMORY_BLOCK_SLOT, MEMORY_CONTEXT_SLOT)
    ):
        # 已装配宿主继续拥有本地提示，仅在显式给出新槽位时填充。
        return prompt
    memory = await asyncio.to_thread(manager.recall)
    resources.state["memory_block"] = memory or None
    return place_memory_block(prompt, memory, reserve=external)


async def prepare_prompt(resources: SessionResources) -> None:
    """Load the profile's template, then compose it with the shared builder.

    Adapters only differ in where the template comes from and in host-provided
    inputs (policy, layout, expert, suffix, UI hints); composition and order
    are owned by ``build_session_prompt`` for CLI, ACP and the Python SDK.
    """
    context = resources.context
    host, options, config = context.host, context.options, context.config
    if _prepared(resources):
        resources.system_prompt = await _prepare_memory_prompt(resources, host.system_prompt)
        return
    from .config import Config

    def status(message: str, *, success: bool = True) -> None:
        if options.profile == "cli" and host.output is not None:
            from .tools.setup import Colors
            color = Colors.GREEN if success else Colors.YELLOW
            host.output(f"{color}{message}{Colors.RESET}")

    template = host.system_prompt
    if template is None and options.profile == "acp":
        template = "You are a helpful AI assistant."
    elif template is None:
        path = Config.find_prompt_file(config.agent.system_prompt_path, "system_prompt.md")
        if path and path.exists():
            template = path.read_text(encoding="utf-8")
            status(f"✅ Loaded system prompt (from: {path})")
        else:
            template = "You are Box-Agent, an intelligent assistant that can help users complete various tasks."
            status("⚠️  System prompt not found, using default", success=False)

    memory_block = None
    from .memory import uses_memory_history

    if resources.memory_manager is not None and not options.utility and not uses_memory_history(resources.memory_manager):
        memory_block = await asyncio.to_thread(resources.memory_manager.recall) or None
        resources.state["memory_block"] = memory_block

    # AgentSession creates normal Agents with builtin discovery enabled. The
    # constructor adds tool_search after this assembly step, while deferred MCP
    # tools stay catalog-only. Include that guaranteed capability now so a cold
    # catalog cannot suppress routing guidance. Utility Agents do not add it.
    available_tools = frozenset(tool.name for tool in resources.tools)
    if not options.utility:
        available_tools |= {"tool_search"}

    shell_tool = next((tool for tool in reversed(resources.tools) if tool.name == "bash"), None)
    runner = next((tool for tool in reversed(resources.tools) if tool.name == "run_code"), None)
    child_segments: list[str] = []
    resources.system_prompt = build_session_prompt(
        config, template,
        child_prompt_segments=child_segments,
        script_first=uses_script_first_prompt(runner),
        session_mode=options.session_mode,
        workspace=context.workspace,
        utility=options.utility,
        sandbox_mode=options.sandbox_mode,
        skills_slot=resources.skill_loader is not None,
        policy=options.effective_policy,
        env_context=resources.state.get("env_context"),
        skill_runtime_context=resources.state.get("skill_runtime_context"),
        shell_name=shell_tool.shell_name if isinstance(shell_tool, BashTool) else None,
        expert_context=resources.state.get("expert_context"),
        workspace_layout=options.workspace_layout,
        follow_up_suggestions_enabled=options.follow_up_suggestions_enabled,
        host_ui_hints=options.profile == "acp",
        memory=resources.memory_manager,
        memory_block=memory_block,
        prompt_suffix=host.prompt_suffix,
        available_tools=available_tools,
        agent_identity=host.agent_identity,
    )

    repl_notice = resources.state.pop("repl_unavailable_notice", None)
    if repl_notice and resources.state.get("require_browser_repl"):
        repl_notice += " The host requires Browser REPL repair before browser actions can resume."
    resources.system_prompt = append_prompt_segment(
        resources.system_prompt, repl_notice,
    )
    resources.state["child_system_prompt"] = compose_prompt_segments(
        child_segments[0], segments=child_segments[1:],
    )


async def prepare_hooks(resources: SessionResources) -> None:
    host = resources.context.host
    resources.hooks = host.hooks
    if host.hooks is None and not _prepared(resources) and resources.context.options.profile != "acp":
        from .hooks import load_hooks

        configured = resources.context.config.hooks.hooks
        resources.hooks = load_hooks(configured) if configured else None


async def finish_session(session: Any, resources: SessionResources) -> None:
    """Restore and bind shared Skills only after the Agent owns its prompt."""
    from .memory import ExternalMemoryBackend

    # 同时关闭 Agent 的旧晋升开关，保持公共运行参数与插件绑定一致。
    # A one-shot CLI task has nobody to answer, yet proposing starts the cooldown
    # and hides the candidate from the next interactive session. ACP and SDK
    # sessions also default to non_interactive but deliver proposals to their host.
    options = resources.context.options
    if isinstance(resources.memory_manager, ExternalMemoryBackend) or (
        options.profile == "cli" and options.non_interactive
    ):
        session.agent.memory_promotion_enabled = False
    if _prepared(resources):
        return
    agent = session.agent
    session_skill_loader = resources.skill_loader
    expert_context = resources.state.get("expert_context")
    grants = resources.state.get("connector_skill_grants")
    if grants is not None and session_skill_loader is not None:
        # Agent has already validated and restored the session's read records.
        # Derive the compatibility grant set without restoring a second time.
        for name in agent.skill_runtime.current_active_names:
            skill = session_skill_loader.get_skill(name)
            if skill is not None and getattr(skill, "source", None) == "connector":
                grants.add(skill.name)
    if session_skill_loader:
        from box_agent.tools.skill_loader import SKILL_SLOT_SENTINEL, SkillSelector, move_skill_slot_to_end

        relocated_prompt = (agent.messages[0].content.replace(SKILL_SLOT_SENTINEL, "")
                            if getattr(agent, "stable_prefix", False)
                            else move_skill_slot_to_end(agent.messages[0].content))
        if relocated_prompt != agent.messages[0].content:
            agent.set_system_prompt(relocated_prompt, preserve_child_prompt=True)
        selector = SkillSelector(
            session_skill_loader,
            include_disabled=False,
            skill_filter=resources.context.host.skill_catalog_filter,
            blocked_skill_names=frozenset(getattr(agent.tools.get("get_skill"), "blocked_skill_names", ())),
            explicitly_allowed_skill_names=resources.state.setdefault("explicitly_allowed_skill_names", set()),
        )
        selector.bind(agent.messages[0].content)
        if expert_context:
            update_catalog = getattr(agent, "update_skill_catalog", None)
            if callable(update_catalog):
                update_catalog(selector, expert_context.skill_query(), refresh=False)
            else:
                expert_skill_prompt = selector.update(expert_context.skill_query(), refresh=False)
                if expert_skill_prompt is not None:
                    agent.set_system_prompt(expert_skill_prompt, preserve_child_prompt=True)
        session.skill_selector = selector


def _workspace_layout_path(
    layout: Any,
    workspace: Path,
    *keys: str,
) -> Path | None:
    if not isinstance(layout, dict):
        return None
    raw = None
    for key in keys:
        value = layout.get(key)
        if isinstance(value, str) and value.strip():
            raw = value.strip()
            break
    if raw is None:
        return None
    try:
        path = Path(raw).expanduser()
        if not path.is_absolute():
            path = workspace / path
        return path.resolve()
    except (OSError, RuntimeError):
        return None


def _workspace_layout_prompt(
    *,
    workspace: Path,
    layout: Any,
) -> str:
    """Describe the selected root only when it differs from the session cwd.

    When they match, File Access Context already states the one workspace.
    """
    selected_root = _workspace_layout_path(
        layout,
        workspace,
        "selected_root_dir",
        "selectedRootDir",
    ) or workspace
    if selected_root.resolve() == workspace.resolve():
        return ""
    return "\n".join([
        "## Workspace Layout",
        f"- 工作区（selected workspace root）：`{selected_root}`",
        f"- 当前会话工作目录（cwd）：`{workspace.absolute()}`。"
        "工具相对路径和 artifact 扫描都从 cwd 开始；会话生命周期内不得改变它。",
    ])


def _filesystem_access_prompt(workspace: Path, policy: CapabilityPolicy | None) -> str:
    """Build per-session filesystem guidance for the model.

    Tools still enforce permissions. This prompt only prevents the model
    from assuming workspace-only access when officev3 has granted extra
    roots such as ~/Documents.
    """
    # The single statement of the session cwd: sandbox/attachment rules point
    # here by name, and Agent skips its own "## Current Workspace" tail when it
    # sees this line (WORKSPACE_STATEMENT_PREFIX).
    workspace_line = (
        f"{WORKSPACE_STATEMENT_PREFIX}{workspace.absolute()}`. This is the stable session cwd: "
        "relative tool paths resolve from it; task subdirectories organize files without changing it.\n"
    )
    if policy is None:
        return (
            "## File Access Context\n"
            + workspace_line
            + "- File tools and bash may access paths allowed by the active runtime policy; outside it the "
            "tool returns a permission error, so try the tool instead of assuming denial."
        )

    allowed_roots = []
    if policy.session_workspace_root:
        allowed_roots.append(Path(policy.session_workspace_root).expanduser())
    for directory in policy.allowed_directories:
        allowed_roots.append(Path(directory).expanduser())

    seen: set[str] = {str(workspace.absolute())}
    root_lines: list[str] = []
    for root in allowed_roots:
        root_s = str(root.absolute())
        if root_s not in seen:
            seen.add(root_s)
            root_lines.append(f"- `{root_s}`")

    if policy.filesystem_scope == "user_home":
        scope_line = "- Active filesystem scope: `user_home`; paths under the user home directory are allowed."
    elif policy.filesystem_scope in ("session_workspace", "custom"):
        scope_line = (
            f"- Active filesystem scope: `{policy.filesystem_scope}`; the workspace, "
            "session workspace root, and configured allowed directories are allowed."
        )
    else:
        scope_line = f"- Active filesystem scope: `{policy.filesystem_scope}`; unknown scopes fail closed in tools."

    roots = (
        "- Allowed filesystem roots for this session include the current workspace and:\n"
        + "\n".join(root_lines)
        if root_lines
        else "- Allowed filesystem roots for this session include the current workspace."
    )
    return (
        "## File Access Context\n"
        + workspace_line
        + f"{scope_line}\n"
        + roots
        + "\n- These are pre-authorized roots, not the complete set of paths that may be requested. "
        "When the task requires it, you may try a specific, narrow path outside them; the runtime will "
        "request permission when appropriate."
        + "\n- A permission denial applies only to the requested path; do not generalize it to other "
        "candidate paths or claim you can only access the workspace. Prefer absolute paths when the user "
        "names a location such as ~/Documents."
    )


def _build_action_hints_prompt(config, memory, env_context: EnvContext | None = None) -> str:
    """Detect onboarding / browser-tools scenarios and build the hint contract."""
    from .memory import ExternalMemoryBackend

    memory_scarce = (not isinstance(memory, ExternalMemoryBackend)
                     and is_memory_scarce(memory.read_core() if memory else None))

    try:
        _host_mcp = os.environ.get("BOX_AGENT_MCP_CONFIG_PATH", "").strip()
        _user_mcp = (
            state_path("config/mcp.json", Path(_host_mcp).expanduser())
            if _host_mcp
            else state_path("config/mcp.json")
        )
        # A host may provide only system/connector files before creating mcp.json.
        mcp_path = _user_mcp if _user_mcp.exists() else (
            Config.find_config_file(config.tools.mcp_config_path) or _user_mcp
        )
    except Exception:
        mcp_path = None
    playwright_unavailable = is_playwright_unavailable(
        mcp_path,
        mcp_globally_enabled=config.tools.enable_mcp,
    ) or is_playwright_unavailable_from_env_context(env_context)

    return build_action_hints_prompt(
        memory_scarce=memory_scarce,
        playwright_unavailable=playwright_unavailable,
    )


# code_agent shares the general template; its engineering method is the
# on-demand ``code-engineering`` Skill (see prompt_capabilities.render_skill_routing).
_MODE_PROMPT_MAP = {
    "data_analysis": "analysis_prompt_path",
}


def _child_prompt_template(template: str) -> str:
    """Project only the packaged template before mixing in caller content."""
    from .memory import MEMORY_BLOCK_SLOT, MEMORY_CONTEXT_SLOT, place_memory_block
    from .tools.skill_loader import SKILL_SLOT_SENTINEL

    packaged = (Config.get_bundled_config_dir() / "system_prompt.md").read_text(encoding="utf-8")
    template = template.replace(SKILL_SLOT_SENTINEL, "{SKILLS_METADATA}")
    # Older copies of the default template have the default identity filled in.
    packaged = render_system_prompt_template(packaged, current_date="{{.CurrentDate}}")
    candidate = render_system_prompt_template(template, current_date="{{.CurrentDate}}")
    if candidate in (packaged, packaged.replace("{SKILLS_METADATA}", "")):
        template = template[template.index("## Working Guidelines\n"):]
        start = template.index("<workflow>\n")
        end = template.index("</workflow>", start) + len("</workflow>")
        template = template[:start] + template[end:]
    # These are builder-owned insertion slots, never a search over user data.
    template = template.replace("{SKILLS_METADATA}", "").replace(MEMORY_CONTEXT_SLOT, "")
    return place_memory_block(template, "") if MEMORY_BLOCK_SLOT in template else template


def _compose_session_prompt(
    config, template: str, memory,
    session_mode: str | None,
    *,
    workspace: Path | None,
    sandbox_mode: bool,
    skills_slot: bool,
    policy: CapabilityPolicy | None,
    env_context: EnvContext | None,
    skill_runtime_context: SkillRuntimeContext | None,
    expert_context: ExpertSessionContext | None,
    workspace_layout: Any,
    enable_general_directory_policy: bool,
    follow_up_suggestions_enabled: bool,
    host_ui_hints: bool,
    available_tools: frozenset[str] | None = None,
    shell_name: str | None = None,
    child_prompt_segments: list[str] | None = None,
    script_first: bool | None = None,
    skill_sourcing_provided: bool = False,
    agent_identity: AgentIdentity | None = None,
) -> str:
    """Template plus the ordered session overlays shared by every adapter.

    ``available_tools`` (the session's registered tool names, ``None`` when
    unknown) gates tool-specific guidance so the prompt never instructs the
    model to call a tool this session lacks.
    """
    from .memory import MEMORY_BLOCK_SLOT, place_memory_block

    # Name-only builders have no tool instance. Never infer availability from config alone.
    if script_first is None:
        script_first = getattr(getattr(config, "tools", None), "run_code_exposure_mode", None) == "hide_all_eligible"
    script_first = script_first and bool(available_tools and "run_code" in available_tools)
    child_template = _child_prompt_template(template) if child_prompt_segments is not None else ""
    if MEMORY_BLOCK_SLOT in template:
        # 组装基础提示时先渲染规则。实际模型请求再填入当天记忆正文。
        template = place_memory_block(template, "")
    if skills_slot:
        from .tools.skill_loader import SKILL_SLOT_SENTINEL

        template = template.replace("{SKILLS_METADATA}", SKILL_SLOT_SENTINEL)
    else:
        template = template.replace("{SKILLS_METADATA}", "")

    def render_base(text: str) -> str:
        return compose_prompt_segments(
            resolve_capability_placeholders(
                render_system_prompt_template(text, agent_identity=agent_identity), available_tools,
                skill_sourcing_provided=skill_sourcing_provided, script_first=script_first,
            ),
            replacements={
                "{SANDBOX_INFO}": build_sandbox_info_prompt(
                    available_tools, script_first=script_first,
                ) if sandbox_mode else "",
                "{FILE_DELIVERY_INFO}": (
                    build_file_delivery_prompt(available_tools, script_first=True)
                    if script_first else build_file_delivery_prompt(available_tools)
                ),
            },
            segments=(build_project_workspace_mode_prompt(available_tools)
                      if session_mode == "code_agent" else None,),
        )

    base_prompt = render_base(template)
    if child_prompt_segments is not None:
        child_prompt_segments.append(render_base(child_template))

    def append(segment: str | None, *, inherit: bool = True, skip_empty: bool = True) -> str:
        if child_prompt_segments is not None and inherit and (segment or not skip_empty):
            child_prompt_segments.append(segment or "")
        return append_prompt_segment(base_prompt, segment, skip_empty=skip_empty)

    base_prompt = append(render_web_access_policy(available_tools))
    base_prompt = append(render_image_generation_policy(available_tools))
    base_prompt = append(render_apply_patch_guidance(available_tools, script_first=script_first), inherit=False)

    if workspace is not None:
        base_prompt = append(
            _filesystem_access_prompt(workspace, policy),
        )
        layout_prompt = _workspace_layout_prompt(
            workspace=workspace,
            layout=workspace_layout,
        )
        base_prompt = append(layout_prompt)

    if enable_general_directory_policy:
        base_prompt = append(
            GENERAL_DIRECTORY_ORGANIZATION_PROMPT,
        )

    if session_mode == "code_agent" and workspace is not None:
        base_prompt = append(
            build_project_startup_context_prompt(workspace),
        )

    env_prompt = build_env_context_prompt(env_context)
    if env_prompt:
        base_prompt = append(env_prompt)

    runtime_context = skill_runtime_context or build_skill_runtime_context(
        sandbox_mode=sandbox_mode,
        env_context=env_context,
    )
    base_prompt = append(
        build_skill_runtime_prompt(runtime_context, shell_name=shell_name),
    )

    # Action hints steer the user to host settings UI (e.g. officev3 tabs);
    # only hosts that render ``action_hint`` blocks opt in.
    if host_ui_hints:
        hints_prompt = _build_action_hints_prompt(config, memory, env_context)
        if hints_prompt:
            base_prompt = append(hints_prompt, inherit=False)

    if follow_up_suggestions_enabled:
        base_prompt = append(
            build_follow_up_suggestions_prompt(), inherit=False,
        )

    attr = _MODE_PROMPT_MAP.get(session_mode or "")
    if attr:
        prompt_filename = getattr(config.agent, attr, None)
        if prompt_filename:
            template_name = {"analysis_prompt_path": "analysis_prompt.md"}[attr]
            mode_path = Config.find_prompt_file(prompt_filename, template_name)
            if mode_path and mode_path.exists():
                mode_prompt = resolve_capability_placeholders(
                    mode_path.read_text(encoding="utf-8").strip(), available_tools, script_first=script_first,
                )
                base_prompt = append(
                    mode_prompt,
                    skip_empty=False,
                )

    if expert_context:
        expert_prompt = expert_context.render_prompt()
        if expert_prompt:
            base_prompt = append(expert_prompt)
    return base_prompt


def build_session_prompt(
    config, template: str,
    *,
    session_mode: str | None,
    workspace: Path | None,
    utility: bool = False,
    sandbox_mode: bool = True,
    skills_slot: bool = False,
    policy: CapabilityPolicy | None = None,
    env_context: EnvContext | None = None,
    skill_runtime_context: SkillRuntimeContext | None = None,
    expert_context: ExpertSessionContext | None = None,
    workspace_layout: Any = None,
    follow_up_suggestions_enabled: bool = False,
    host_ui_hints: bool = False,
    memory=None,
    memory_block: str | None = None,
    prompt_suffix: str | None = None,
    available_tools: frozenset[str] | None = None,
    shell_name: str | None = None,
    child_prompt_segments: list[str] | None = None,
    script_first: bool | None = None,
    agent_identity: AgentIdentity | None = None,
) -> str:
    """The one system-prompt builder for CLI, ACP and Python SDK sessions."""
    from .tools.skillhub_search_tool import SKILL_SOURCE_DISCOVERY_PROMPT

    prompt = _compose_session_prompt(
        config, template, memory, session_mode,
        workspace=workspace,
        sandbox_mode=sandbox_mode,
        skills_slot=skills_slot,
        policy=policy,
        env_context=env_context,
        skill_runtime_context=skill_runtime_context,
        expert_context=expert_context,
        workspace_layout=workspace_layout,
        enable_general_directory_policy=(
            not utility and session_mode in {None, "general", "code_agent"}
        ),
        follow_up_suggestions_enabled=follow_up_suggestions_enabled,
        host_ui_hints=host_ui_hints,
        available_tools=available_tools,
        shell_name=shell_name,
        child_prompt_segments=child_prompt_segments,
        script_first=script_first,
        skill_sourcing_provided=SKILL_SOURCE_DISCOVERY_PROMPT in (prompt_suffix or ""),
        agent_identity=agent_identity,
    )
    from .memory import ExternalMemoryBackend, MEMORY_CONTEXT_SLOT, place_memory_block, uses_memory_history

    # 统一装配器使用后端已有的槽位规则，避免各入口重复召回或追加记忆。
    if utility or (memory is None and not memory_block):
        prompt = prompt.replace(MEMORY_CONTEXT_SLOT, "")
    elif uses_memory_history(memory):
        prompt = place_memory_block(prompt, "")
    else:
        prompt = place_memory_block(
            prompt, memory_block or "", reserve=isinstance(memory, ExternalMemoryBackend),
        )
    if not utility:
        prompt = append_prompt_segment(
            prompt, build_image_generation_prompt(config, tools=available_tools),
        )
        # Parent-only: a sub-agent's result returns to its caller, not the host.
        receipt_prompt = build_execution_result_prompt(available_tools)
        if receipt_prompt:
            prompt = append_prompt_segment(prompt, receipt_prompt)
    if prompt_suffix and prompt_suffix.strip():
        prompt = append_prompt_segment(prompt, prompt_suffix.strip())
        if child_prompt_segments is not None:
            child_prompt_segments.append(prompt_suffix.strip())
    return prompt


def build_acp_session_prompt(
    config, system_prompt, memory,
    session_mode: str | None,
    workspace: Path | None = None,
    policy: CapabilityPolicy | None = None,
    env_context: EnvContext | None = None,
    skill_runtime_context: SkillRuntimeContext | None = None,
    expert_context: ExpertSessionContext | None = None,
    workspace_layout: Any = None,
    enable_general_directory_policy: bool = False,
    follow_up_suggestions_enabled: bool = False,
    available_tools: frozenset[str] | None = None,
    agent_identity: AgentIdentity | None = None,
) -> str:
    """Compatibility view: the ACP overlays without memory/image/suffix tails."""
    return _compose_session_prompt(
        config, system_prompt, memory, session_mode,
        workspace=workspace,
        sandbox_mode=True,
        skills_slot=False,
        policy=policy,
        env_context=env_context,
        skill_runtime_context=skill_runtime_context,
        expert_context=expert_context,
        workspace_layout=workspace_layout,
        enable_general_directory_policy=enable_general_directory_policy,
        follow_up_suggestions_enabled=follow_up_suggestions_enabled,
        host_ui_hints=True,
        available_tools=available_tools,
        agent_identity=agent_identity,
    )


def create_application_runtime():
    """Create the application scope without exposing plugin internals to adapters."""
    from .plugins.runtime import PluginRuntime
    return PluginRuntime()


def self_evolve_defaults(config: Config) -> dict[str, bool]:
    """Expose only the two user preferences to hosts, never local storage settings."""
    from .plugins.self_evolve.config import SelfEvolveConfig

    settings = SelfEvolveConfig.model_validate(config.plugins.get("self_evolve", {}))
    return {"learn": settings.learn, "use_experience": settings.use_experience}


def self_evolve_overrides(raw: object) -> dict[str, bool]:
    """Accept only the public turn switches. Other metadata cannot change local policy."""
    if not isinstance(raw, dict):
        raise ValueError("self_evolve must be an object")
    overrides = {}
    for name in ("learn", "use_experience"):
        if name in raw:
            if not isinstance(raw[name], bool):
                raise ValueError(f"self_evolve.{name} must be a boolean")
            overrides[name] = raw[name]
    return overrides


def user_submission_scope(session: AgentSession, request: RunRequest,
                          options: AgentRunOptions | None) -> AbstractAsyncContextManager[None]:
    """Prepare CLI and SDK user inputs before validating their selected Skills."""
    if request.user_message is None and request.user_input is None:
        # An outer host (ACP) owns the prompt, including its continuations.
        return nullcontext()
    switches = self_evolve_overrides(request.metadata.get("self_evolve", {}))
    return self_evolve_turn(session, **switches, llm=getattr(options, "llm", None), start_runner=True)


def self_evolve_turn(session: AgentSession, *, learn: bool | None = None, use_experience: bool | None = None,
                     llm=None, start_runner: bool = False) -> AbstractAsyncContextManager[None]:
    """Apply host overrides before Skill selection, without mutating shared Config."""
    plugins = getattr(session, "plugin_session", None)
    if plugins is None:
        return nullcontext()

    from .plugins.self_evolve.bindings import qa_scope
    from .plugins.self_evolve.config import SelfEvolveConfig
    from .plugins.self_evolve.runtime import ExperienceRuntime

    runtime = plugins.activation.registry.get(ExperienceRuntime)
    if runtime is None:
        return nullcontext()
    settings = SelfEvolveConfig.for_session(runtime.context, learn=learn, use_experience=use_experience)
    return qa_scope(session, runtime, settings, llm=llm, start_runner=start_runner)


def build_session_permission_policy(config, workspace, permission_mode, filesystem_policy):
    """Compose normalized host filesystem context with configured capabilities."""
    policy = (CapabilityPolicy.from_config(config) if getattr(config.officev3, "_present", False)
              else CapabilityPolicy(builtin_skills_dir=managed_builtin_skills_dir(config)))
    if permission_mode == "default":
        policy = policy.with_filesystem_overrides(
            session_workspace_root=str(workspace), allowed_directories=[],
            filesystem_scope="session_workspace", replace_allowed_directories=True,
        )
    if filesystem_policy is not None:
        policy = policy.with_filesystem_overrides(
            **filesystem_policy, replace_allowed_directories=permission_mode == "default",
        )
    if not policy.session_workspace_root:
        policy = policy.model_copy(update={"session_workspace_root": str(workspace)})
    return policy


async def close_owned_clients(clients) -> None:
    """Release each process-owned model transport once, even if another fails."""
    import sys

    primary_error = sys.exc_info()[1]
    errors = []
    unique = {id(client): client for client in clients if client is not None}
    for client in reversed(list(unique.values())):
        close = getattr(client, "aclose", None)
        if close is not None:
            try:
                await close()
            except BaseException as error:
                errors.append(error)
    if errors:
        cleanup_error = combine_cleanup_errors(errors)
        if primary_error is not None:
            attach_cleanup_error(primary_error, cleanup_error)
        else:
            raise cleanup_error
