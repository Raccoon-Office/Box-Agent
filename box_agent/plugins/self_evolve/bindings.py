"""Bind Skill result projection and recall to the main Agent's run stream."""

from dataclasses import replace

from box_agent.events import DoneEvent, StepEnd, StepStart

from .history import discard_history
from .models import digest
from .request_observer import RequestObserver
from .skill_delivery import SkillDeliveryEngine

_MISSING = object()


class ExperienceBindings:
    def __init__(self, runtime, run, owner=None):
        self.runtime, self.run, self.owner = runtime, run, owner
        self.agent = None
        self.log = getattr(run.agent, 'session_log', None)
        self.turn = self.log.next_turn_number() if self.log is not None else None
        self.qa_id = ('QA-' + digest(runtime.scope.key, self.log.header['id'], self.turn)
                      if self.log is not None else None)
        self.step = None
        self._original = _MISSING

    def append(self, event, data):
        return self.log.append(event, data, ignorable=True)

    def install_agent(self, agent):
        if self.agent is not None or not self.runtime.config.enabled or self.log is None:
            return
        self.runtime.history_agent = self.agent = agent
        discard_history(agent, query_context=True)
        original = agent.run_events
        self._original = vars(agent).get('run_events', _MISSING)

        async def bound_run_events(*args, **kwargs):
            options = kwargs.get('options')
            if options is None or not await self.runtime.start(options.llm, self.log):
                self.runtime.revoke()
                async for event in original(*args, **kwargs):
                    yield event
                return
            observer = RequestObserver(options.llm, self)
            engine = SkillDeliveryEngine(options.kernel_services, self.runtime.operation_context)
            services = replace(options.kernel_services, llm=observer, tool_engine=engine)
            kwargs['options'] = replace(options, llm=observer, kernel_services=services)
            self.append('experience/subjects', {'turn': self.turn, 'scope': self.runtime.scope.__dict__,
                        'external_qa': True, 'conditions': self.runtime.conditions})
            if self.runtime.learn:
                self.runtime.launch(self.runtime.recover())

            events = original(*args, **kwargs)
            try:
                async for event in events:
                    if isinstance(event, (StepStart, StepEnd)):
                        new_turn = self.step is None
                        self.step = event.step
                        await self.runtime.operation_context.collect(
                            agent.skill_runtime.selected_names, new_turn=new_turn)
                    elif isinstance(event, DoneEvent):
                        await self.runtime.operation_context.collect(agent.skill_runtime.selected_names)
                    yield event
            finally:
                try:
                    await events.aclose()
                finally:
                    self.runtime.after_run(agent, self.owner)

        agent.run_events = bound_run_events

    def close(self):
        if self.agent is not None:
            if self._original is _MISSING:
                del self.agent.run_events
            else:
                self.agent.run_events = self._original
            self.agent = None
