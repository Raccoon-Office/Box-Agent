"""Bind the browser's execution and model transports to ACP's managed session."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager
from functools import partial
from typing import Any

from box_agent.agent_runtime import build_memory_manager
from box_agent.agent_session import AgentSession
from box_agent.config import Config
from box_agent.env_context import EnvContext
from box_agent.events import AgentEvent, ToolCallResult, ToolCallStart
from box_agent.hooks import load_hooks
from box_agent.llm import SessionBoundLLM
from box_agent.llm.model_routing import bind_context_summary_llm
from box_agent.schema import LLMResponse, Message, StreamEvent
from box_agent.session_context import HostBindings, SessionOptions
from box_agent.session_log import SessionLog
from box_agent.tools.memory_tool import create_memory_tools
from box_agent.tools.skill_catalog_tool import ListSkillsTool
from box_agent.tools.skill_tool import GetSkillTool
from box_agent.user_paths import configured_box_agent_home


class WorkerSession(AgentSession):
    """Hold the producer at tool boundaries until IndexedDB confirms delivery."""

    def __post_init__(self) -> None:
        super().__post_init__()
        self.checkpoint = asyncio.Event()

    async def run_events(self, *, options=None) -> AsyncIterator[AgentEvent]:
        async with aclosing(super().run_events(options=options)) as events:
            async for event in events:
                if isinstance(event, (ToolCallStart, ToolCallResult)):
                    self.checkpoint.clear()
                    yield event
                    await self.checkpoint.wait()
                else:
                    yield event


class BrowserModel:
    """Use the same model binding for streamed, summary and nested calls."""

    def __init__(self, browser, model: str, max_output_tokens: int) -> None:
        self.browser = browser
        self.model = model
        self.max_output_tokens = max_output_tokens

    def for_model(self, model: str, *, max_output_tokens: int | None = None) -> BrowserModel:
        if model != self.model:
            raise ValueError("当前轮次只能使用准备时选择的模型。")
        return BrowserModel(self.browser, model, max_output_tokens or self.max_output_tokens)

    async def generate_stream(
        self, messages: list[Message], tools: list | None = None, **kwargs: Any,
    ) -> AsyncIterator[StreamEvent]:
        schemas = [
            {"name": tool.name, "description": tool.description, "parameters": tool.parameters}
            for tool in tools or ()
        ]
        async for row in self.browser.request(
            "model/stream",
            messages=[message.model_dump(mode="json", exclude={"input_facts"}) for message in messages],
            tools=schemas, callKind=kwargs.get("call_kind", ""),
            thinking=kwargs.get("thinking_enabled", False),
            maxOutputTokens=kwargs.get("max_output_tokens") or self.max_output_tokens,
        ):
            if row.get("type") == "thinking_summary":
                self.browser.emit("thinking", delta=row.get("delta", ""))
            else:
                yield StreamEvent.model_validate(row)

    async def generate(self, messages: list[Message], tools: list | None = None, **kwargs: Any) -> LLMResponse:
        content, thinking = [], []
        async with aclosing(self.generate_stream(messages, tools, **kwargs)) as events:
            async for event in events:
                if event.type == "text":
                    content.append(event.delta)
                elif event.type == "thinking":
                    thinking.append(event.delta)
                elif event.type == "finish":
                    return LLMResponse(
                        content="".join(content), thinking="".join(thinking) or None,
                        **event.model_dump(include=set(LLMResponse.model_fields)),
                    )
        raise RuntimeError("模型连接中断，未收到完整结果。")


def browser_config(browser) -> Config:
    # No local profile files, credentials, plugin import paths or API URLs cross
    # this boundary. Resolve model capabilities using the shared Config defaults.
    facts = browser.prepared

    def select(*keys: tuple[str, str]) -> dict:
        return {field: facts[key] for key, field in keys if facts.get(key) is not None}

    return Config(
        llm=dict(model=browser.model, provider="openai", **select(
            ("contextWindow", "context_window"), ("maxOutputTokens", "max_output_tokens"),
        )),
        agent=select(
            ("enableMemory", "enable_memory"), ("enableMemoryExtraction", "enable_memory_extraction"),
            ("toolInterfaceVersion", "tool_interface_version"), ("subAgentTokenLimit", "sub_agent_token_limit"),
        ),
        tools=dict(mcp=select(("deferredMcpLoadingEnabled", "deferred_loading_enabled")), **select(
            ("onDemandToolExposure", "on_demand_tool_exposure"), ("enableTodo", "enable_todo"),
            ("enableSubAgent", "enable_sub_agent"), ("enableMcp", "enable_mcp"),
        )),
        tool_limits=facts.get("toolLimits") or {},
    )


@asynccontextmanager
async def open_browser_session(browser) -> AsyncIterator[WorkerSession]:
    if __package__:
        from .browser_tools import add_browser_tools, browser_skill_loader, browser_skill_runtime
    else:
        from browser_tools import add_browser_tools, browser_skill_loader, browser_skill_runtime

    home = configured_box_agent_home()
    if home is None:
        raise RuntimeError("浏览器会话目录未初始化。")
    config = browser_config(browser)
    browser.permissions.bind_config(config)
    model = BrowserModel(browser, browser.model, config.llm.max_output_tokens)
    llm = SessionBoundLLM(model)
    llm.context_window = config.llm.context_window
    llm.set_request_context(session_id=browser.session_id, turn_id=browser.turn_id)
    summary_llm, _ = bind_context_summary_llm(llm, session_id=browser.session_id, title="Box-Agent")
    memory = None
    if config.agent.enable_memory:
        memory = build_memory_manager(
            memory_dir=config.agent.memory_dir,
            dedup_jaccard_threshold=config.agent.memory_dedup_jaccard,
            settings=config.agent,
        )
    loader = browser_skill_loader(browser.prepared)
    tools = create_memory_tools(memory, llm)
    if loader is not None:
        tools.extend([ListSkillsTool(loader), GetSkillTool(loader)])

    opened = SessionLog.open_or_create(
        home / "sessions", session_id=browser.session_id, cwd=browser.workspace,
        origin="browser", prepare_resume=False,
    )
    log = opened.log
    try:
        if not opened.resumed and browser.history:
            log.append_unlogged_messages(
                [Message.model_validate(row) for row in browser.history], turn=0, step=None,
            )
            log.flush()
        mode = browser.permissions.mode
        # PermissionEngine uses encoded remote grant keys. Only the workspace
        # identity belongs in the model-facing filesystem guidance.
        policy = browser.permissions.policy.model_copy(update={
            "session_workspace_root": config.agent.workspace_dir,
        }) if mode == "default" else None
        session = await WorkerSession.open(
            config=config,
            options=SessionOptions(
                profile="acp", workspace_dir=config.agent.workspace_dir,
                resume_session_log=opened.resumed, permission_mode=mode,
                sandbox_mode=True, allow_full_access=mode != "default", effective_policy=policy,
                process_owner_id=browser.session_id,
            ),
            host=HostBindings(
                llm_client=llm, summary_llm=summary_llm, base_tools=tools,
                system_prompt=(Config.get_bundled_config_dir() / "system_prompt.md").read_text(encoding="utf-8"),
                prompt_suffix=browser.permissions.system_prompt(browser.prepared),
                workspace_tools_factory=partial(add_browser_tools, browser),
                skill_loader=loader, session_log=log, memory_manager=memory,
                hooks=load_hooks(config.hooks.hooks),
            ),
            session_id=browser.session_id, session_llm=llm,
            thinking_enabled=browser.settings.get("thinkingEnabled") is True,
            skill_runtime_context=browser_skill_runtime(browser.prepared),
            env_context=EnvContext.from_meta({"platform": browser.prepared.get("platform")}),
            grant_store=browser.permissions.grants, permission_engine=browser.permissions.engine,
        )
        try:
            # The Agent owns a private workspace on the Worker filesystem.
            # Present only the executor's actual cwd in the shared prompt.
            absolute = str(session.agent.workspace_dir.absolute())
            if absolute != browser.workspace:
                agent = session.agent
                agent.set_system_prompt(
                    agent.system_prompt.replace(absolute, browser.workspace), preserve_child_prompt=True,
                )
                if agent._child_system_prompt:
                    agent.set_child_system_prompt(agent._child_system_prompt.replace(absolute, browser.workspace))
            yield session
        finally:
            await session.aclose()
    finally:
        log.close()
