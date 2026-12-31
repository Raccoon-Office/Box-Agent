"""Apply per-QA settings before native Skill selection and collect opted-in closures."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager
from contextvars import ContextVar
from dataclasses import replace
from inspect import unwrap
from typing import TYPE_CHECKING

from box_agent.events import AgentEvent, DoneEvent
from box_agent.llm import SessionBoundLLM
from box_agent.session_log import run_session_write

from .config import SelfEvolveConfig
from .runtime import ExperienceRuntime

if TYPE_CHECKING:
    from box_agent.agent import AgentRunOptions
    from box_agent.agent_session import AgentSession
    from box_agent.api.input import UserInput


# AgentService schedules the run after input preparation. The new task inherits
# this marker even after start() returns and releases the submission guard.
_prepared_run: ContextVar[ExperienceRuntime | None] = ContextVar("self_evolve_prepared_run", default=None)


@asynccontextmanager
async def qa_scope(session: AgentSession, runtime: ExperienceRuntime, settings: SelfEvolveConfig,
                   *, llm=None, start_runner: bool = False) -> AsyncIterator[None]:
    """Keep selection and all inner runs of one host submission on the same settings."""
    if session._closed or session._closing:
        raise RuntimeError("agent session is closed")
    if runtime.submitting_qa or session.turn_active or session.run_handle.is_active:
        raise RuntimeError("session already has an active run")
    runtime.submitting_qa = True
    try:
        model = llm if llm is not None else runtime.resources.llm_client
        await runtime.begin_qa(session.agent, model, settings)
        if runtime.skill_loader is not None:
            session.skill_loader = runtime.skill_loader
        token = _prepared_run.set(runtime) if start_runner else None
        try:
            yield
        finally:
            if token is not None:
                _prepared_run.reset(token)
            if runtime.prompt_turn is not None:
                first, runtime.prompt_turn = runtime.prompt_turn, None
                log = session.agent.session_log

                def close_prompt():
                    log.append("experience/prompt_end", {"turn": first, "scope": runtime.scope.__dict__},
                               ignorable=True)
                    log.flush()

                try:
                    await run_session_write(log, close_prompt)
                    await runtime.enqueue_closed(log.path)
                except Exception as error:
                    runtime.diagnose("close_prompt", error)
    finally:
        runtime.submitting_qa = False


def run_qa(session: AgentSession, prompt: str | UserInput, *, learn: bool | None = None,
           use_experience: bool | None = None, options: AgentRunOptions | None = None) -> AsyncIterator[AgentEvent]:
    """Snapshot the two switches at submission and stream one native user turn."""
    plugins = session.plugin_session
    runtime = plugins.activation.registry.get(ExperienceRuntime) if plugins is not None else None
    if runtime is None:
        raise ValueError("run_qa requires a session opened with the self-evolve runtime")
    settings = SelfEvolveConfig.for_session(runtime.context, learn=learn, use_experience=use_experience)

    async def stream() -> AsyncIterator[AgentEvent]:
        run_options = options if options is not None else session.build_run_options()
        async with qa_scope(session, runtime, settings, llm=run_options.llm):
            await session.add_user_input(prompt)
            async with aclosing(session.run_events(options=run_options)) as events:
                async for event in events:
                    yield event

    return stream()


class ExperienceBindings:
    def __init__(self, runtime):
        self.runtime = runtime
        self.agent = self.bound = self.original = None

    def install_agent(self, agent):
        if self.agent is not None:
            return
        # Existing SDK callers can also use add_user_message + run_events.
        settings = None
        if self.runtime.submitting_qa or _prepared_run.get() is self.runtime:
            if not self.runtime.qa_settings().learn:
                return
        else:
            settings = SelfEvolveConfig.for_session(self.runtime.context)
            if not (settings.learn or settings.use_experience or self.runtime.enabled()):
                return
        self.agent = agent
        original = agent.run_events
        self.original = vars(agent).get("run_events")

        async def stream(*args, **kwargs):
            options = kwargs.get("options")
            if settings is not None and options is not None:
                original_log = agent.session_log
                await self.runtime.begin_qa(agent, options.llm, settings)
                if original_log is None and agent.session_log is not None:
                    # The split SDK entry has already assembled this run's services.
                    services = replace(options.kernel_services, session_store=agent.session_log)
                    kwargs["options"] = replace(options, kernel_services=services)
            log = agent.session_log
            route = None
            if self.runtime.qa_settings().learn and log is not None and options is not None:
                try:
                    # Use the binding of this run, including a deferred ACP
                    # context-window switch behind the streaming decorators.
                    llm = unwrap(options.llm) if self.runtime.context.options.profile == "acp" else options.llm
                    route = await self.runtime.start(llm, log)
                except Exception as error:
                    self.runtime.diagnose("learning_route", error)
            if route is None:
                async with aclosing(original(*args, **kwargs)) as events:
                    async for event in events:
                        yield event
                return

            context = self.runtime.context
            defer = (self.runtime.submitting_qa and context.options.profile == "acp"
                     and context.config.agent.goal_autopilot_enabled)

            # A host can reuse one log for runs with different upstream IDs.
            request_session_id = options.session_id.strip() if isinstance(options.session_id, str) else ""
            if not request_session_id and isinstance(llm, SessionBoundLLM):
                request_session_id = llm._session_id

            def mark_owner():
                turn = log.next_turn_number()
                owner = {"turn": turn, "scope": self.runtime.scope.__dict__, "external_qa": True,
                         "backend": "local-json", "learning_route": route, "conditions": self.runtime.conditions,
                         "request_session_id": request_session_id}
                if self.runtime.tracker is not None:
                    owner["analytics_route"] = self.runtime.tracker.route
                if defer:
                    self.runtime.prompt_turn = self.runtime.prompt_turn or turn
                    owner["prompt_turn"] = self.runtime.prompt_turn
                log.append("experience/subjects", owner, ignorable=True)

            try:
                await run_session_write(log, mark_owner)
            except Exception as error:
                self.runtime.diagnose("mark_owner", error)
            events = original(*args, **kwargs)
            collected = defer
            try:
                async for event in events:
                    if not collected and isinstance(event, DoneEvent):
                        await self.runtime.enqueue_closed(log.path)
                        collected = True
                    yield event
            finally:
                await events.aclose()
                if not collected:
                    await self.runtime.enqueue_closed(log.path)

        self.bound = agent.run_events = stream

    def close(self):
        if self.agent is not None and self.agent.run_events is self.bound:
            if self.original is None:
                del self.agent.run_events
            else:
                self.agent.run_events = self.original
        self.agent = None
