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


def plugin_descriptors(*, conditions=None, project_id=None, with_analytics=False) -> tuple[PluginDescriptor, ...]:
    dependencies = ("session.resources", "session.tools", "process.self-evolve")
    if with_analytics:
        dependencies += ("process.analytics",)

    def session_factory(context):
        analytics = context.dependencies.get("process.analytics")
        tracker = analytics.bind(context.context.config.plugins.get("analytics")) if analytics else None
        return ExperienceRuntime(context.context, resources=context.dependencies["session.resources"],
                                 manager=context.dependencies["process.self-evolve"],
                                 conditions=conditions, project_id=project_id, tracker=tracker)

    def run_factory(context):
        return ExperienceBindings(context.dependencies["session.self-evolve"])

    return (
        PluginDescriptor("process.self-evolve", "4.0.0", (LearningManager,),
                         scope=PluginScope.PROCESS, factory=LearningManager,
                         disposer=lambda manager: manager.aclose()),
        PluginDescriptor("session.self-evolve", "4.0.0", (ExperienceRuntime, SessionInitializerPort),
                         scope=PluginScope.SESSION,
                         dependencies=dependencies,
                         context_factory=session_factory, disposer=lambda runtime: runtime.aclose()),
        PluginDescriptor("run.self-evolve", "4.0.0", (AgentRunBindingPort,),
                         scope=PluginScope.RUN, dependencies=("run.services", "session.self-evolve"),
                         context_factory=run_factory, disposer=lambda binding: binding.close()),
    )


def create_runtime(*, plugins=(), bindings=(),
                   include_bundled_plugins: bool = True, conditions=None, project_id=None) -> PluginRuntime:
    """Create a shared runtime with optional learning conditions and project identity."""
    from box_agent.plugins.catalog import bundled_plugin_bindings, bundled_plugin_descriptors

    bundled = bundled_plugin_descriptors(include_self_evolve=False) if include_bundled_plugins else ()
    builtin_bindings = bundled_plugin_bindings() if include_bundled_plugins else EXPERIENCE_BINDINGS
    descriptors = plugin_descriptors(conditions=conditions, project_id=project_id,
                                     with_analytics=include_bundled_plugins)
    return PluginRuntime(
        plugins=bundled + descriptors + tuple(plugins),
        bindings=builtin_bindings + tuple(bindings),
        include_bundled_plugins=False,
    )
