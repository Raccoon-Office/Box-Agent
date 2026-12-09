"""Explicit SDK entry; the shared bundled catalog remains unchanged."""

from box_agent.plugins.builtins import AgentRunBindingPort, SessionInitializerPort
from box_agent.plugins.descriptors import PluginDescriptor, PluginScope
from box_agent.plugins.registries import CapabilityBinding, CapabilityPolicy
from box_agent.plugins.runtime import PluginRuntime

from .bindings import ExperienceBindings
from .image_generation import ImageToolInitializer
from .runtime import ExperienceRuntime


def create_runtime(*, plugins=(), bindings=(),
                   include_bundled_plugins: bool = True, conditions=None, project_id=None) -> PluginRuntime:
    """Create an opt-in runtime for local QA learning and Skill publication."""
    def session_factory(context):
        return ExperienceRuntime(context.context, resources=context.dependencies["session.resources"],
                                 conditions=conditions, project_id=project_id)

    def run_factory(context):
        return ExperienceBindings(context.dependencies["session.self-evolve"])

    descriptors = (
        PluginDescriptor("session.self-evolve-image-tools", "3.0.0", (SessionInitializerPort,),
                         scope=PluginScope.SESSION, dependencies=("session.resources", "session.tools"),
                         context_factory=lambda context: ImageToolInitializer(
                             context.dependencies["session.resources"])),
        PluginDescriptor("session.self-evolve", "4.0.0", (ExperienceRuntime, SessionInitializerPort),
                         scope=PluginScope.SESSION, dependencies=("session.resources", "session.tools"),
                         context_factory=session_factory, disposer=lambda runtime: runtime.aclose()),
        PluginDescriptor("run.self-evolve", "4.0.0", (AgentRunBindingPort,),
                         scope=PluginScope.RUN, dependencies=("run.services", "session.self-evolve"),
                         context_factory=run_factory, disposer=lambda binding: binding.close()),
    )
    return PluginRuntime(
        plugins=descriptors + tuple(plugins),
        bindings=(CapabilityBinding(ExperienceRuntime, CapabilityPolicy.REQUIRED_SINGLE),) + tuple(bindings),
        include_bundled_plugins=include_bundled_plugins,
    )
