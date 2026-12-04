"""Observe host Skill selections and experience sections in actual main requests."""

from box_agent.llm.base import closing_llm_stream

from .attribution import SkillVersion
from .history import recorded_section
from .models import log_source_id
from .skill_usage import HOST_REFERENCE_PREFIX, reference_skill

AUXILIARY_CALLS = {'utility', 'context_summary', 'memory_extract', 'turn_continuation_judge'}


def auxiliary(kwargs):
    kind = kwargs.get('call_kind') or ''
    return kind in AUXILIARY_CALLS or kind.startswith('experience_')


def delivered_host_skills(messages, selected: tuple[str, ...]) -> tuple[SkillVersion, ...]:
    skills = {}
    for message in messages:
        if message.role != 'user':
            continue
        if isinstance(message.content, str):
            if message.source == 'runtime':
                skill = reference_skill(message.content, materialized=True)
                if skill and skill.name in selected:
                    skills.setdefault(skill, None)
            continue
        for block in message.content:
            content = block.get('text', '')
            if isinstance(content, str) and content.startswith(HOST_REFERENCE_PREFIX):
                skill = reference_skill(content.partition('\n')[2])
                if skill and skill.name in selected:
                    skills.setdefault(skill, None)
    return tuple(skills)


class RequestObserver:
    def __init__(self, client, binding):
        self.client, self.binding = client, binding
        self.attempt = 0

    def __getattr__(self, name):
        return getattr(self.client, name)

    def for_model(self, *args, **kwargs):
        return RequestObserver(self.client.for_model(*args, **kwargs), self.binding)

    def record_request(self, args, kwargs) -> None:
        binding, runtime = self.binding, self.binding.runtime
        context = runtime.operation_context
        messages = kwargs.get('messages', args[0] if args else ())
        selected = binding.agent.skill_runtime.selected_names
        dispatched = delivered_host_skills(messages, selected) if selected else ()
        context.scan(selected, dispatched=dispatched)
        self.attempt += 1
        for message in messages:
            if message.role != 'tool':
                continue
            section = context.tool_sections.get(message.tool_call_id)
            if section is None or not recorded_section(message, context.tool_sections):
                continue
            event = binding.append('experience/operation_context', {
                'scope': runtime.scope.__dict__, 'turn': binding.turn, 'step': binding.step,
                'application_qa_id': binding.qa_id, 'run_id': binding.run.run_id,
                'request_attempt': self.attempt, 'request_context_seq': context.request_sequence,
                'carrier': 'tool', 'delivery': 'actual_request_attempt',
                'tool_call_id': message.tool_call_id, **section,
            })
            runtime.store.record_deliveries(binding.qa_id, section['observations'], {
                'source_id': log_source_id(runtime.scope.__dict__, binding.log.header['id']),
                'session_id': binding.log.header['id'], 'event_seq': event['seq'],
                'tool_call_id': message.tool_call_id, 'skill': section['skill'],
            })
        binding.log.flush()

    async def generate(self, *args, **kwargs):
        if not auxiliary(kwargs):
            self.record_request(args, kwargs)
        return await self.client.generate(*args, **kwargs)

    async def generate_stream(self, *args, **kwargs):
        if not auxiliary(kwargs):
            self.record_request(args, kwargs)
        async with closing_llm_stream(self.client.generate_stream(*args, **kwargs)) as stream:
            async for event in stream:
                yield event
