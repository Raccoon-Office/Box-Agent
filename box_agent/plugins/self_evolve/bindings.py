"""Enqueue durable QA closures without altering native tool results or model requests."""

from box_agent.events import DoneEvent
from box_agent.session_log import run_session_write


class ExperienceBindings:
    def __init__(self, runtime):
        self.runtime = runtime
        self.agent = self.bound = self.original = None

    def install_agent(self, agent):
        log = getattr(agent, "session_log", None)
        if self.agent is not None or not self.runtime.enabled() or log is None or log.header.get("parentSession"):
            return
        self.agent = agent
        original = agent.run_events
        self.original = vars(agent).get("run_events")

        async def stream(*args, **kwargs):
            options = kwargs.get("options")
            if options is None or not await self.runtime.start(options.llm, log):
                async for event in original(*args, **kwargs):
                    yield event
                return

            def mark_owner():
                log.append("experience/subjects", {"turn": log.next_turn_number(), "scope": self.runtime.scope.__dict__,
                           "external_qa": True, "backend": "local-json", "conditions": self.runtime.conditions},
                           ignorable=True)

            await run_session_write(log, mark_owner)
            events = original(*args, **kwargs)
            collected = False
            try:
                async for event in events:
                    if isinstance(event, DoneEvent):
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
