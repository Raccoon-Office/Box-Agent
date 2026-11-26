"""Read-only observation through the existing HookProviderPort."""

from box_agent.kernel.hook_types import copy_data
from box_agent.plugins.descriptors import PluginDescriptor, PluginScope
from box_agent.plugins.hooks import HookSpec, HookProviderPort


class ExperienceHooks:
    def __init__(self, binding):
        self.binding = binding

    def get_hooks(self):
        return (HookSpec('self-evolve.observe', ('step.started', 'llm.responded',
                                               'tool.finished', 'step.finished'),
                         'observer', self, priority=100),)

    async def handle(self, context):
        if context.event == 'step.started':
            self.binding.step_started(context.step)
        elif context.event == 'llm.responded':
            self.binding.llm_responded(copy_data(context.payload)['response'])
        elif context.event == 'tool.finished':
            await self.binding.tool_finished(copy_data(context.payload), context.tool_call_id, context.step)
        elif context.event == 'step.finished':
            self.binding.step_finished(context.step)


def hook_descriptor(binding):
    return PluginDescriptor('run.self-evolve-observers', '3.0.0', (HookProviderPort,),
                            scope=PluginScope.RUN, factory=lambda: ExperienceHooks(binding))
