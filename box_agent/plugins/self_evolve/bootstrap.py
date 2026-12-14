"""Local learning bindings shared by managed sessions and the dedicated SDK."""

from box_agent.plugins.builtins import AgentRunBindingPort, SessionInitializerPort
from box_agent.plugins.descriptors import PluginDescriptor, PluginScope
from box_agent.plugins.registries import CapabilityBinding, CapabilityPolicy
from box_agent.plugins.runtime import PluginRuntime

from .background import LearningManager
from .bindings import ExperienceBindings
from .runtime import ExperienceRuntime

EXPERIENCE_BINDING = CapabilityBinding(ExperienceRuntime, CapabilityPolicy.REQUIRED_SINGLE)
EXPERIENCE_BINDINGS = (EXPERIENCE_BINDING, CapabilityBinding(LearningManager, CapabilityPolicy.REQUIRED_SINGLE))


def plugin_descriptors(*, conditions=None, project_id=None) -> tuple[PluginDescriptor, ...]:
    def session_factory(context):
        return ExperienceRuntime(context.context, resources=context.dependencies["session.resources"],
                                 manager=context.dependencies["process.self-evolve"],
                                 conditions=conditions, project_id=project_id)

    def run_factory(context):
        return ExperienceBindings(context.dependencies["session.self-evolve"])

    return (
        PluginDescriptor("process.self-evolve", "4.0.0", (LearningManager,),
                         scope=PluginScope.PROCESS, factory=LearningManager,
                         disposer=lambda manager: manager.aclose()),
        PluginDescriptor("session.self-evolve", "4.0.0", (ExperienceRuntime, SessionInitializerPort),
                         scope=PluginScope.SESSION,
                         dependencies=("session.resources", "session.tools", "process.self-evolve"),
                         context_factory=session_factory, disposer=lambda runtime: runtime.aclose()),
        PluginDescriptor("run.self-evolve", "4.0.0", (AgentRunBindingPort,),
                         scope=PluginScope.RUN, dependencies=("run.services", "session.self-evolve"),
                         context_factory=run_factory, disposer=lambda binding: binding.close()),
    )


def create_runtime(*, plugins=(), bindings=(),
                   include_bundled_plugins: bool = True, conditions=None, project_id=None) -> PluginRuntime:
    """Create a shared runtime with optional learning conditions and project identity."""
    from box_agent.plugins.catalog import bundled_plugin_descriptors

    bundled = bundled_plugin_descriptors(include_self_evolve=False) if include_bundled_plugins else ()
    descriptors = plugin_descriptors(conditions=conditions, project_id=project_id)
    return PluginRuntime(
        plugins=bundled + descriptors + tuple(plugins),
        bindings=EXPERIENCE_BINDINGS + tuple(bindings),
        include_bundled_plugins=False,
    )
