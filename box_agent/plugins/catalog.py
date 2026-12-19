"""Application composition root for the explicitly bundled plugin catalog.

Only this registration list knows the concrete plugin packages. Configuration,
MCP loading, lifecycle orchestration and the kernel depend on generic contracts.
"""

from .descriptors import PluginDescriptor
from .registries import CapabilityBinding


def bundled_plugin_descriptors(*, include_self_evolve: bool = True) -> tuple[PluginDescriptor, ...]:
    from .analytics import plugin_descriptors as analytics_descriptors
    from .cua import plugin_descriptors
    from .repl import plugin_descriptors as repl_descriptors

    descriptors = plugin_descriptors() + repl_descriptors() + analytics_descriptors()
    if include_self_evolve:
        from .self_evolve.bootstrap import plugin_descriptors as experience_descriptors

        descriptors += experience_descriptors(with_analytics=True)
    return descriptors


def bundled_plugin_bindings() -> tuple[CapabilityBinding, ...]:
    from .analytics import ANALYTICS_BINDING
    from .self_evolve.bootstrap import EXPERIENCE_BINDINGS

    return (*EXPERIENCE_BINDINGS, ANALYTICS_BINDING)
